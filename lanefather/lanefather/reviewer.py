"""The configured reviewer: model choice, real CLI adapters and the fallback, without lane state or GitHub writes.

Review receipts and their lifecycle belong to review.py. This module needs a Project config, the frozen checkout
and a request; it owns how Claude and Antigravity receive that request and how their answer is interpreted.

One pipeline serves a single review and a panel (fathers#151, fathers#272): `Conditions` says whether a model may
review now (Mastack's `role` answer when present, fathers#150, else the review role's own conditions), `_candidates`
orders the review role's choices whose conditions hold (fathers#155), and `_execute` runs every member's next
candidate at once, each on the same prompt, until each has an answer or no candidate left. A single review is a panel
of one whose candidates are its primary choice and the next ones, its fallbacks.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from typing import Any, cast

from .config import Config
from .errors import LaneError
from .gitops import git, normalize_tmpdir
from .review_class import is_oracle_test_path

ROLE_TIMEOUT = 15
REVIEW_TIMEOUT = 30 * 60
# The git subcommands every reviewer may run; nothing else in a shell.
REVIEW_GIT = ("diff", "log", "show")
REFUSED_PERMISSION = "a tool permission was refused"
OPUS_TOOLS = ",".join(("Read", "Grep", "Glob", *(f"Bash(git {name}:*)" for name in REVIEW_GIT)))
MAX_INLINE_DIFF = 400_000
DIFF_PATH_BATCH = 500
MAX_FINDINGS = 8
SEVERITIES = ("P0", "P1", "P2", "P3")
# package-misuse: a use of a dependency package against its documented API; the friction journal counts these.
# design: a change bolted on beside the structure it lands in, or a copy of behaviour the repository already has.
CATEGORIES = ("bug", "standards", "docs", "package-misuse", "design")
MISSED_BY = ("lint", "types", "test", "browser", "api-design", "docs-spec", "process", "none")
FIX_LAYERS = ("app", "owned-pkg", "third-party")
# `agy --print-timeout`: the turn ends with a result a minute before Lanefather stops the run (fathers#201).
AGY_PRINT_TIMEOUT = REVIEW_TIMEOUT - 60

# Provider/CLI option names and known model presets matching Mastack's two-family models.toml (fathers#272).
CLI_OPTIONS: dict[str, str] = {
    "claude": "effort",
    "antigravity": "thought_level",
}
PROVIDER_OPTIONS: dict[str, str] = {
    "anthropic": "effort",
    "google": "thought_level",
    "antigravity": "thought_level",
}
CLI_FAMILIES: dict[str, str] = {
    "claude": "anthropic",
    "antigravity": "google",
}


@dataclass(frozen=True)
class Request:
    standards: str
    subject: str
    base: str
    tip: str
    # `review --reviewer` (fathers#155): the reviewers this review must run; () chooses.
    reviewers: tuple[str, ...] = ()
    # `review --overall --paths/--areas` (fathers#155): restrict the diff to matched repo-relative file paths.
    paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class Answer:
    evidence: dict[str, Any]
    error: str | None = None


@dataclass(frozen=True)
class Model:
    """One review choice: the model's alias in the models file, its id, CLI (claude or antigravity) and effort,
    its family, the choice's optional `note` for the person reading the review, its provider option name (`effort`,
    `thought_level`; the receipt's `options` key, which for Antigravity is Mastack's `thought_level` while `agy`
    takes `--effort`), and an optional `[cli.antigravity].review` command template."""
    alias: str
    id: str
    cli: str
    effort: str
    family: str | None = None
    note: str | None = None
    option: str | None = None
    review_argv: tuple[str, ...] = ()

    @property
    def provider(self) -> str:
        return self.family or CLI_FAMILIES.get(self.cli, self.cli)

    @property
    def option_name(self) -> str:
        return (self.option
                or CLI_OPTIONS.get(self.cli)
                or (PROVIDER_OPTIONS.get(self.family) if self.family else None)
                or "effort")

    @property
    def options(self) -> dict[str, str]:
        return {self.option_name: self.effort}


DEFAULTS = (
    Model("carbon", "gemini-4-carbon", "antigravity", "medium", "google", option="thought_level"),
    Model("fable", "claude-fable-5-2", "claude", "high", "anthropic", option="effort"),
)
KNOWN_MODELS: tuple[Model, ...] = (
    *DEFAULTS,
    Model("opus", "claude-opus-5-5", "claude", "medium", "anthropic", option="effort"),
    Model("sonnet", "claude-sonnet-5-5", "claude", "medium", "anthropic", option="effort"),
    Model("neon", "gemini-4-neon", "antigravity", "medium", "google", option="thought_level"),
    Model("argon", "gemini-4-argon", "antigravity", "medium", "google", option="thought_level"),
    Model("flash", "gemini-3.8-flash", "antigravity", "medium", "google", option="thought_level"),
)
REVIEWER_ALIASES: dict[str, str] = {
    "antigravity": "carbon",
    "google": "carbon",
    "agy": "carbon",
    "claude": "fable",
    "anthropic": "fable",
}


def _normalize_cli(cli: str) -> str:
    cleaned = cli.strip().lower()
    return "antigravity" if cleaned in ("antigravity", "agy", "google") else cleaned


def _resolve_reviewer(spec: str, models: dict[str, Model], choices: list[Model]) -> Model | None:
    """Resolve an explicit reviewer alias, provider/CLI name (`antigravity`, `google`, `agy`), or model id/spec
    (`gemini-4-neon`, `gemini-4-argon:high`, `antigravity:gemini-4-carbon`) to a Model (fathers#201)."""
    raw = spec.strip()
    if not raw:
        return None
    if raw in models:
        return models[raw]
    lower = raw.lower()
    if lower in models:
        return models[lower]

    # For provider/CLI shorthand (`antigravity`, `google`, `agy`, `claude`, `anthropic`), prefer the first matching
    # review choice in the loaded table, else the first matching model in the table, else the built-in default.
    if lower in ("antigravity", "google", "agy"):
        for choice in choices:
            if choice.cli == "antigravity" or choice.family == "google":
                return choice
        for candidate in models.values():
            if candidate.cli == "antigravity" or candidate.family == "google":
                return candidate
    if lower in ("claude", "anthropic"):
        for choice in choices:
            if choice.cli == "claude" or choice.family == "anthropic":
                return choice
        for candidate in models.values():
            if candidate.cli == "claude" or candidate.family == "anthropic":
                return candidate
    mapped = REVIEWER_ALIASES.get(lower)
    if mapped and mapped in models:
        return models[mapped]

    # Match by model id in the loaded table or KNOWN_MODELS.
    for candidate in (*models.values(), *KNOWN_MODELS):
        if candidate.id == raw or candidate.id.lower() == lower or candidate.alias == lower:
            return candidate

    # Support `<provider-or-model>:<model-or-effort>` or `<provider>/<model>[:<effort>]` specs.
    effort_override: str | None = None
    target = raw
    if ":" in target:
        head, tail = target.rsplit(":", 1)
        if tail.lower() in ("minimal", "low", "medium", "high", "xhigh", "max"):
            target, effort_override = head, tail.lower()
    provider_prefix: str | None = None
    for sep in ("/", ":"):
        if sep in target:
            left, right = target.split(sep, 1)
            if left.lower() in ("antigravity", "google", "agy", "claude", "anthropic"):
                provider_prefix, target = left.lower(), right
                break

    base = (_resolve_reviewer(target, models, choices) if target != raw else None)
    if base is not None:
        return Model(base.alias, base.id, base.cli, effort_override or base.effort,
                     base.family, base.note, base.option, base.review_argv)

    if provider_prefix in ("antigravity", "google", "agy") or target.lower().startswith("gemini-"):
        model_id = target if target.lower() not in ("antigravity", "google", "agy") else "gemini-4-neon"
        alias = next((m.alias for m in (*models.values(), *KNOWN_MODELS) if m.id == model_id),
                     "neon" if model_id == "gemini-4-neon" else model_id)
        return Model(alias, model_id, "antigravity", effort_override or "medium", "google",
                     option="thought_level")
    if provider_prefix in ("claude", "anthropic") or target.lower().startswith("claude-"):
        model_id = target if target.lower() not in ("claude", "anthropic") else "claude-opus-5-5"
        alias = next((m.alias for m in (*models.values(), *KNOWN_MODELS) if m.id == model_id), model_id)
        return Model(alias, model_id, "claude", effort_override or "medium", "anthropic",
                     option="effort")
    return None


@dataclass(frozen=True)
class Role:
    """Mastack's `role review` answer: its choice (id and effort as role gives them) and the models it skipped with
    the reason (a model it chose at a later choice is not skipped)."""
    chosen: Model
    skipped: dict[str, str]


class Conditions:
    """Whether a model may review now, the one evaluation of the single reviewer and every panel member: its CLI,
    then (unless forced) `active_families` and role's skip reason."""

    def __init__(
        self,
        project: Config,
        role: Role | None,
        active_families: tuple[str, ...] | None = None,
    ):
        self.project, self.role = project, role
        self.active_families = active_families
        self.claude = _claude_cli(project)
        self.antigravity = _antigravity_cli(project)

    def reason(self, model: Model, forced: bool = False, panel: bool = False) -> str | None:
        """Why the model may not review now, or None. For a panel member (`panel`), only its CLI and
        `active_families` count, so role's single-reviewer skip reasons are not read for it."""
        if model.cli == "claude" and not self.claude:
            return f"no claude CLI on PATH ({self.project.env_names('CLAUDE')})"
        if model.cli == "antigravity" and not self.antigravity and not model.review_argv:
            return (f"no Antigravity CLI ({self.project.env_names('ANTIGRAVITY')}, "
                    f"{self.project.env_names('AGY')}, ANTIGRAVITY_CLI_PATH, AGY_CLI_PATH, "
                    "agy or antigravity on PATH, ~/.gemini/bin/agy, T3 Code's bundled antigravity)")
        if model.cli not in ("claude", "antigravity"):
            return f"{model.alias} runs on {model.cli}, which Lanefather cannot start"
        if forced:
            return None
        if self.active_families is not None and (not model.family or model.family not in self.active_families):
            return f"family {model.family or 'unknown'} is not in active_families"
        if not panel and self.role is not None and model.alias in self.role.skipped:
            return self.role.skipped[model.alias]
        return None


@dataclass
class Slot:
    """One reviewer of a review: the receipt entry, the candidates still to try, in order, and for a panel member
    (unless forced) the panel's shared pool of stand-ins it may take one from when its run fails (fathers#201)."""
    entry: dict[str, Any]
    candidates: list[Model]
    pool: list[Model] | None = None


@dataclass(frozen=True)
class Decoded:
    """A reviewer's answer read from its structured output: the review text, the run's own error (Antigravity's
    `status: ERROR`), whether the output had no result at all, the session and token usage it reported, and whether
    a tool permission nobody could grant ended the turn early (fathers#307)."""
    text: str
    error: str | None = None
    missing: bool = False
    session: str | None = None
    usage: dict[str, Any] | None = None
    cut_off: bool = False


@dataclass(frozen=True)
class Job:
    """One reviewer process: its command line, the file it reads on stdin, where its stdout and stderr go (the same
    file for a CLI that writes its answer itself), and the decoder that turns its stdout into the answer, if any."""
    argv: list[str]
    stdin: Path
    stdout: Path
    log: Path
    decode: Callable[[str], Decoded] | None = None


class Reviewer:
    """One project's reviewer. run returns complete selection evidence on success or failure."""

    def __init__(self, project: Config):
        self.project = project
        self.models, self.choices, self.active_families = _models(project)

    @property
    def effort(self) -> str:
        """The effort a running receipt names before the reviewer is chosen: the first choice's."""
        return self.choices[0].effort

    def run(self, label: str, checkout: str, request: Request, output: Path, log: Path) -> Answer:
        panel = request.reviewers or self.project.review_panel
        evidence: dict[str, Any] = {"effort": self.effort}
        if request.reviewers:
            evidence["forced"] = {"by": "flag", "reviewers": list(request.reviewers)}
        try:
            forced = bool(request.reviewers)
            role = None if forced else _role(self.project, evidence)
            conditions = Conditions(self.project, role, self.active_families)
            models = dict(self.models)
            if role is not None:
                models[role.chosen.alias] = role.chosen
            # A forced panel takes no stand-in, so it needs no choice evaluated.
            ordered, skipped = ([], []) if forced else _candidates(self.choices, conditions, role, bool(panel))
            slots = (self._panel(panel, models, ordered, conditions, forced) if panel
                     else [Slot({"member": None, "reason": "; ".join(skipped) or None}, ordered[:3])])
            for slot in slots:
                if slot.entry["member"] and (slot.entry.get("reason") or slot.entry.get("error")):
                    print(f"lane: review {label}: panel member {slot.entry['member']}: "
                          f"{slot.entry.get('reason') or slot.entry.get('error')}", flush=True)
            answer = self._execute(label, checkout, request, slots, output, log, evidence)
            if not panel:
                entry = slots[0].entry
                evidence.update(
                    {k: entry.get(k) for k in ("reviewer", "model", "effort", "provider", "cli", "options")},
                    **{k: entry[k] for k in ("session", "usage") if entry.get(k)},
                    fallback=entry.get("fallback") or entry.get("reason"),
                )
            else:
                evidence["panel"] = [s.entry for s in slots]
            return answer
        except Exception as error:
            return Answer(evidence, str(error))

    def _panel(self, panel: tuple[str, ...], models: dict[str, Model], ordered: list[Model],
               conditions: Conditions, forced: bool) -> list[Slot]:
        """Each member, or what reviews in its place. A configured member reviews on its first choice whose
        conditions hold (_pick); one with none (no CLI or inactive family) is replaced by the first
        candidate (role's choice when role answered), or skipped when that is on the panel already (fathers#151). A
        forced member (`--reviewer`) runs directly, or fails. Each entry's note is its actual reviewer's.
        Unless forced, the members that run share one pool of stand-ins, the candidates not on the panel, in order: a
        member whose run fails takes the next one nobody else reviews with (fathers#201)."""
        slots: list[Slot] = []
        stand_in = ordered[0] if ordered else None
        role_choice = ordered[0] if ordered and conditions.role is not None else None
        for alias in panel:
            known = models.get(alias) or _resolve_reviewer(alias, models, self.choices)
            resolved_alias = known.alias if known is not None else alias
            if known is None:
                model: Model | None = None
                why: str | None = (f"{alias} is not a model of the models file "
                                   f"({_models_path(self.project) or 'the defaults'})")
            elif forced:
                model, why = known, conditions.reason(known, forced=True)
            elif role_choice is not None and role_choice.alias == resolved_alias:
                model, why = role_choice, None
            else:
                model, why = _pick(self.choices, known, conditions, panel=True)
            entry: dict[str, Any] = {"member": alias, "reviewer": resolved_alias, "status": "pending", "reason": None}
            if why is None and model is not None:
                slots.append(Slot(_noted(entry, model), [model]))
                continue
            taken = set(panel) | {s.entry["reviewer"] for s in slots}
            if forced:
                entry.update(status="failed", error=why, numbers=[])
            elif stand_in is not None and stand_in.alias not in taken:
                entry.update(reviewer=stand_in.alias, reason=f"{why}: {stand_in.alias} reviews in its place")
                slots.append(Slot(_noted(entry, stand_in), [stand_in]))
                continue
            else:
                entry.update(status="skipped", numbers=[],
                             reason=(f"{why}; its fallback {stand_in.alias} is already on the panel" if stand_in
                                     else f"{why}; no other choice can review"))
            if known is not None:
                entry.update(model=known.id, effort=known.effort, provider=known.provider, cli=known.cli,
                             options=known.options)
            slots.append(Slot(entry, []))
        if not forced:
            taken = set(panel) | {s.entry["reviewer"] for s in slots}
            pool = [m for m in ordered if m.alias not in taken]
            for slot in slots:
                if slot.candidates:
                    slot.pool = pool
        return slots

    def _execute(self, label: str, checkout: str, request: Request, slots: list[Slot], output: Path, log: Path,
                 evidence: dict[str, Any]) -> Answer:
        """Run each slot's next candidate, all at once on the same prompt file, until every slot has an answer or
        none left; answers stay in a private directory until every member finished, then move beside the receipt
        (no member can read another's). Numbers the findings across the slots."""
        project = self.project
        pending = [s for s in slots if s.candidates]
        if not pending:
            entry0 = slots[0].entry
            if len(slots) == 1 and entry0.get("member") is None:
                for candidate in self.choices[:1]:
                    entry0.setdefault("reviewer", candidate.alias)
                    entry0.setdefault("model", candidate.id)
                    entry0.setdefault("effort", candidate.effort)
                    entry0.setdefault("provider", candidate.provider)
                    entry0.setdefault("cli", candidate.cli)
                    entry0.setdefault("options", candidate.options)
            return Answer(evidence, "no reviewer can review: " + "; ".join(
                f"{s.entry['member'] or 'review'}: {s.entry.get('error') or s.entry.get('reason')}" for s in slots))
        changed_paths = _changed_paths(checkout, request)
        oracle_files = tuple(p for p in changed_paths if is_oracle_test_path(p))
        oracle_review_doc = _oracle_review_doc(checkout) if (oracle_files or changed_paths) else None
        prompt = _review_prompt(
            project,
            request,
            _inline_diff(checkout, request),
            oracle_files=oracle_files,
            oracle_review_doc=oracle_review_doc,
        )
        evidence["prompt_sha256"] = hashlib.sha256(prompt.encode()).hexdigest()
        private = Path(tempfile.mkdtemp(prefix=f"lanefather-review-{label}-"))
        texts: dict[int, str] = {}
        try:
            prompt_path = private / "prompt.md"
            prompt_path.write_text(prompt)
            attempt = 0
            while pending:
                runs: list[tuple[Slot, Job, Path]] = []
                for slot in pending:
                    model = slot.candidates.pop(0)
                    attempt += 1
                    for stale in ("session", "usage"):
                        slot.entry.pop(stale, None)
                    slot.entry.update(reviewer=model.alias, model=model.id, effort=model.effort,
                                      provider=model.provider, cli=model.cli, options=model.options)
                    if slot.entry.get("member"):
                        _noted(slot.entry, model)
                    why = slot.entry.get("fallback") or slot.entry.get("reason")
                    print(f"lane: review {label}: {model.id} {model.effort}"
                          + (f" ({why})" if why else "")
                          + f" on {request.base[:10]}...{request.tip[:10]}", flush=True)
                    job, answer_path = self._job(model, checkout, prompt_path, private / f"{attempt}-{model.alias}")
                    runs.append((slot, job, answer_path))
                # An Antigravity run may not change the frozen checkout (fathers#201): its permission rules and the
                # sandbox should hold it read-only, and this says so when they do not.
                guarded = any(s.entry["cli"] == "antigravity" for s, _, _ in runs)
                before = _checkout_state(checkout) if guarded else ""
                results = _run_together([job for _, job, _ in runs], checkout)
                changed = _checkout_state(checkout) if guarded else before
                if changed != before and not before:
                    _restore_checkout(checkout)
                retry: list[Slot] = []
                for (slot, job, answer_path), (status, seconds) in zip(runs, results, strict=True):
                    entry = slot.entry
                    raw = job.stdout.read_text(errors="replace") if job.stdout.exists() else ""
                    decoded = job.decode(raw) if job.decode else None
                    if decoded is not None:
                        answer_path.write_text(decoded.text)
                        entry.update({k: v for k, v in (("session", decoded.session), ("usage", decoded.usage)) if v})
                    text = answer_path.read_text(errors="replace") if answer_path.exists() else ""
                    with open(log, "a") as combined:
                        combined.write(f"== {entry['reviewer']} ({entry['model']}): exit {status}\n"
                                       + _with_newline(job.log.read_text(errors="replace"))
                                       + ("" if job.stdout == job.log else _with_newline(raw)))
                    entry["seconds"] = round(entry.get("seconds", 0) + seconds, 1)
                    name = entry["reviewer"].capitalize()
                    if changed != before and entry["cli"] == "antigravity":
                        failure = f"the {name} run changed the review checkout: {changed[:300] or 'files removed'}"
                    elif decoded is not None and decoded.error:
                        exit_text = f" (exit {status})" if status else ""
                        failure = f"the {name} run failed{exit_text}: {decoded.error}"
                    elif status:
                        failure = f"the {name} run failed (exit {status}): {_reason(job) or 'it gave no reason'}"
                    elif not text.strip():
                        reason = _last_lines(job.log) or (
                            REFUSED_PERMISSION if decoded is not None and decoded.cut_off else "")
                        failure = f"{name} returned an empty review" + (
                            " (no result in its output)" if decoded is not None and decoded.missing else "") + (
                            f": {reason}" if reason else "")
                    elif decoded is not None and decoded.cut_off and not _extract_json_block(text)[1]:
                        failure = (f"the {name} run ended before its findings: "
                                   f"{_last_lines(job.log) or REFUSED_PERMISSION}")
                    else:
                        entry["status"] = "finished"
                        texts[id(slot)] = text
                        continue
                    print(f"lane: review {label}: {entry['reviewer']} failed: {failure} (raw output: {log})",
                          flush=True)
                    spare = None if slot.candidates else _spare(slot, slots)
                    if slot.candidates:
                        entry["fallback"] = failure + (f": {spare.alias} reviews in its place" if spare else "")
                        retry.append(slot)
                    else:
                        entry.update(status="failed", error=failure, numbers=[])
                pending = retry
        finally:
            findings: list[dict[str, Any]] = []
            sections: list[str] = []
            for slot in slots:
                entry = slot.entry
                text = texts.get(id(slot))
                if text is None:
                    continue
                numbers: list[int] = []
                entry["numbers"] = numbers
                for finding in _parse_findings(text):
                    finding["n"] = len(findings) + 1
                    if entry.get("member"):
                        finding["reviewer"] = entry["reviewer"]
                    findings.append(finding)
                    numbers.append(finding["n"])
                if entry.get("member"):
                    final = output.with_name(f"{output.stem}.{entry['reviewer']}.md")
                    final.write_text(text)
                    entry["output"] = str(final)
                    sections.append(f"# {entry['reviewer']} ({entry['model']} {entry['effort']})\n\n{text.rstrip()}\n")
                else:
                    sections.append(text)
            output.write_text("\n".join(sections))
            shutil.rmtree(private, ignore_errors=True)
        members = [s.entry for s in slots if s.entry.get("member")]
        answered = [s.entry for s in slots if s.entry.get("status") == "finished"]
        if members:
            efforts = sorted({str(e["effort"]) for e in answered})
            providers = [str(e["provider"]) for e in answered if e.get("provider")]
            clis = [str(e["cli"]) for e in answered if e.get("cli")]
            combined_options: dict[str, str] = {}
            for e in answered:
                raw_opts: Any = e.get("options")
                if isinstance(raw_opts, dict):
                    for opt_k, opt_v in cast(dict[str, Any], raw_opts).items():
                        combined_options[str(opt_k)] = str(opt_v)
            evidence.update(reviewer="+".join(str(e["reviewer"]) for e in answered) or None,
                            model=", ".join(str(e["model"]) for e in answered) or None,
                            effort="/".join(efforts) or evidence["effort"],
                            provider="+".join(dict.fromkeys(providers)) or None,
                            cli="+".join(dict.fromkeys(clis)) or None,
                            options=combined_options or None,
                            fallback="; ".join(
                                f"{e['member']}: {e.get('error') or e.get('reason') or e.get('fallback')}"
                                for e in members
                                if e.get("status") != "finished" or e.get("reason") or e.get("fallback")) or None)
        if not answered:
            entry = slots[0].entry
            return Answer(evidence, entry.get("error") if not members else "no panel member answered: " + "; ".join(
                f"{e['member']}: {e.get('error') or e.get('reason')}" for e in members))
        evidence["findings"] = findings
        return Answer(evidence)

    def claude(self) -> str:
        return _claude_cli(self.project) or "claude"

    def antigravity(self) -> str:
        return _antigravity_cli(self.project) or "agy"

    def _job(self, model: Model, checkout: str, prompt: Path, stem: Path) -> tuple[Job, Path]:
        """The process that runs one candidate, and the file its answer ends in. Claude reads the prompt on stdin
        and writes the answer to stdout; Antigravity reads it as one stream-json message and its answer is decoded
        from the stream (fathers#201), unless `[cli.antigravity].review` names a command."""
        answer, log = Path(f"{stem}.md"), Path(f"{stem}.log")
        log.write_text("")
        if model.cli == "claude":
            return Job(_claude_argv(self.claude(), model), prompt, answer, log), answer
        if model.review_argv:
            argv, writes_output = _antigravity_template_argv(self.antigravity(), model, checkout, answer, prompt)
            return Job(argv, prompt, log if writes_output else answer, log), answer
        message = Path(f"{stem}.stdin.ndjson")
        message.write_text(_agy_message(prompt.read_text()))
        return Job(_agy_argv(self.antigravity(), model), message, Path(f"{stem}.ndjson"), log, _agy_result), answer


def _pick(
    choices: list[Model], model: Model, conditions: Conditions, panel: bool = False
) -> tuple[Model | None, str | None]:
    """The model's first review choice whose conditions hold, in the review role's order (the model itself when the
    role lists it nowhere), and else why its choices do not hold."""
    own = [c for c in choices if c.alias == model.alias] or [model]
    why: str | None = None
    for choice in own:
        reason = conditions.reason(choice, panel=panel)
        if reason is None:
            return choice, None
        why = why or reason
    return None, why


def _noted(entry: dict[str, Any], model: Model) -> dict[str, Any]:
    """The entry with the explicit note of the choice that actually reviews, if any."""
    entry.pop("note", None)
    if model.note:
        entry["note"] = model.note
    return entry


def _spare(slot: Slot, slots: list[Slot]) -> Model | None:
    """The next stand-in of the panel's shared pool that no other member reviews with, now queued as the slot's
    candidate and gone from the pool, so two failing members never take the same one; None without one."""
    if slot.pool is None:
        return None
    busy = {s.entry.get("reviewer") for s in slots}
    while slot.pool:
        model = slot.pool.pop(0)
        if model.alias not in busy:
            slot.candidates.append(model)
            return model
    return None


def _candidates(choices: list[Model], conditions: Conditions, role: Role | None,
                panel: bool = False) -> tuple[list[Model], list[str]]:
    """The review role's choices whose conditions hold, in order and one per model: role's choice first when role
    answered (it stays authoritative), then the choices after it; and why each choice before the first was skipped
    (fathers#155). When `role` chose a model whose local CLI cannot run (e.g. `role` evaluated cooldowns/pins without
    checking the reviewer's binary), its reason is recorded in `skipped` and the choices after it in the table take
    over. For a panel (`panel`), choices skipped only by single-reviewer `role` reasons may still stand in (_pick),
    after every model the strict conditions admit."""
    ordered: list[Model] = []
    skipped: list[str] = []
    start = 0
    if role is not None:
        skipped = list(role.skipped.values())
        role_why = conditions.reason(role.chosen)
        if role_why is None:
            ordered.append(role.chosen)
        else:
            skipped.append(f"{role.chosen.alias}: {role_why}")
        start = next((i + 1 for i, c in enumerate(choices) if c.alias == role.chosen.alias), len(choices))
    for choice in choices[start:]:
        if any(c.alias == choice.alias for c in ordered):
            continue
        why = conditions.reason(choice)
        if why is None:
            ordered.append(choice)
        elif not ordered:
            skipped.append(why)
    if panel:
        for choice in choices:
            if not any(c.alias == choice.alias for c in ordered):
                found, _ = _pick(choices, choice, conditions, panel=True)
                if found is not None:
                    ordered.append(found)
    return ordered, skipped


def _claude_argv(claude: str, model: Model) -> list[str]:
    return [claude, "-p", "--model", model.id, "--effort", model.effort, "--allowedTools", OPUS_TOOLS]


def _antigravity_template_argv(antigravity: str, model: Model, checkout: str, output: Path,
                               prompt: Path) -> tuple[list[str], bool]:
    """`[cli.antigravity].review` from `models.toml` expanded for one run, the escape hatch beside the built-in
    `agy` contract (fathers#201): the raw prompt on stdin, the answer as text on stdout or in `{output}`. Returns
    `(argv, writes_output_file)`."""
    substitutions = {
        "{cli}": antigravity,
        "{id}": model.id,
        "{model}": model.id,
        "{effort}": model.effort,
        "{thought_level}": model.effort,
        "{option}": model.option_name,
        "{checkout}": checkout,
        "{output}": str(output),
        "{prompt}": str(prompt),
    }
    argv: list[str] = []
    writes_output = False
    for index, token in enumerate(model.review_argv):
        if "{output}" in token:
            writes_output = True
        expanded = token
        for key, value in substitutions.items():
            expanded = expanded.replace(key, value)
        if index == 0 and expanded in ("antigravity", "agy") and antigravity:
            expanded = antigravity
        argv.append(expanded)
    return argv, writes_output


def _other_word(words: list[str]) -> str:
    """A regular expression for a word that is none of `words`, without lookahead, which `agy`'s engine (RE2) lacks:
    it leaves the words' common spelling at the first different letter, or stops short of them."""
    heads = sorted({word[0] for word in words if word})
    if not heads:
        return ".+"
    branches = [f"[^{''.join(heads)}].*"]
    branches += [head + _other_word([word[1:] for word in words if word.startswith(head)]) for head in heads]
    return f"({'|'.join(branches)})" + ("" if "" in words else "?")


def agy_settings() -> str:
    """The session's `agy --settings`: read-only permissions that leave no shell command, write or fetch to a prompt
    (fathers#307). Headless `agy` cannot prompt: a tool call no rule covers is refused and ends the turn with an empty
    answer and status SUCCESS, while one a deny rule matches is a tool error the model works around. A deny rule wins
    over an allow rule, so `command(*)` cannot close the list; each deny pattern matches word by word instead: a
    first word other than `git`, a subcommand other than REVIEW_GIT's, and a line `agy` compares whole because it
    holds a substitution (only such a line is one "word" with a space in it). Reading outside the checkout stays a
    prompt: no rule can refuse that alone, so the prompt warns of it."""
    return json.dumps({"permissions": {
        "allow": [f"command(git {name})" for name in REVIEW_GIT],
        "deny": [f"command(regex:{_other_word(['git'])})", f"command(regex:git {_other_word(list(REVIEW_GIT))})",
                 r"command(regex:(?s).+\s.+)", "write_file(*)", "read_url(*)", "execute_url(*)", "mcp(*)"],
    }})


def _agy_argv(antigravity: str, model: Model) -> list[str]:
    """The headless `agy` review (fathers#201): read-only permissions (agy_settings) in the sandbox, no slash
    commands or skills, one stream-json message in (the prompt can exceed one argument's limit) and the event stream
    out, and a time limit that ends the turn with a result before Lanefather's own. Without slash commands `--mode
    plan` restricts nothing (`agy` warns so); it keeps the session out of `auto` mode, the default."""
    base = shlex.split(antigravity) if " " in antigravity and not os.path.exists(antigravity) else [antigravity]
    # `agy --effort` takes low, medium, high, xhigh or max: Mastack's `minimal` runs as `low`.
    effort = "low" if model.effort == "minimal" else model.effort
    return [*base, "--model", model.id, "--effort", effort, "--mode", "plan", "--sandbox",
            "--settings", agy_settings(), "--disable-slash-commands", "--print-timeout", f"{AGY_PRINT_TIMEOUT}s",
            "--input-format", "stream-json", "--output-format", "stream-json", "-p="]


def _agy_message(prompt: str) -> str:
    """The prompt as the one stream-json user message `agy --input-format stream-json` reads on stdin."""
    return json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"


def _agy_result(stream: str) -> Decoded:
    """The answer of an `agy --output-format stream-json` run: the `response` of its last `result` event. A result
    whose status is ERROR (a used-up quota) is the run's error; no result event at all is an empty answer. Lines
    that are not JSON events are skipped. The conversation id and token usage go to the receipt."""
    result: dict[str, Any] | None = None
    for line in stream.splitlines():
        try:
            event: Any = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or cast(dict[str, Any], event).get("event") != "result":
            continue
        payload: Any = cast(dict[str, Any], event).get("result")
        result = cast(dict[str, Any], payload) if isinstance(payload, dict) else cast(dict[str, Any], event)
    if result is None:
        return Decoded("", missing=True)
    session = result.get("conversation_id")
    raw_usage: Any = result.get("usage")
    usage = ({str(k): v for k, v in cast(dict[Any, Any], raw_usage).items()
              if isinstance(v, (int, float)) and not isinstance(v, bool)}
             if isinstance(raw_usage, dict) else None)
    response = result.get("response")
    error: str | None = None
    if str(result.get("status") or "").upper() == "ERROR":
        raw_error = result.get("error")
        error = (str(raw_error).strip() if raw_error else "") or "Antigravity reported an error"
    return Decoded("" if error else (response if isinstance(response, str) else ""), error,
                   session=session if isinstance(session, str) and session else None, usage=usage or None,
                   cut_off=bool(result.get("denied_actions")))


def _checkout_state(checkout: str) -> str:
    """The frozen checkout's `git status --porcelain`, untracked files included: empty while nothing changed it."""
    return git(checkout, "status", "--porcelain", "--untracked-files=all", check=False)


def _restore_checkout(checkout: str) -> None:
    """Put a changed review checkout back at its commit, so the next candidate reviews the change itself."""
    git(checkout, "reset", "--quiet", "--hard", check=False)
    git(checkout, "clean", "-fdq", check=False)


def _inline_diff(checkout: str, request: Request) -> str:
    """The diff itself, for a reviewer without a shell beyond git (Claude, Antigravity) and for every panel member."""
    if request.paths:
        chunks: list[str] = []
        total = 0
        truncated = False
        batch_size = max(1, DIFF_PATH_BATCH)
        for offset in range(0, len(request.paths), batch_size):
            batch = request.paths[offset : offset + batch_size]
            pathspecs = [f":(literal){p}" for p in batch]
            part = git(checkout, "diff", "--no-renames", f"{request.base}...{request.tip}", "--", *pathspecs)
            if part:
                if chunks and not chunks[-1].endswith("\n"):
                    chunks.append("\n")
                    total += 1
                chunks.append(part)
                total += len(part)
                if total > MAX_INLINE_DIFF:
                    truncated = True
                    break
        diff = "".join(chunks)
        if truncated or len(diff) > MAX_INLINE_DIFF:
            diff = diff[:MAX_INLINE_DIFF] + "\n[diff truncated: read the rest with git diff]"
        return diff
    diff = git(checkout, "diff", f"{request.base}...{request.tip}")
    if len(diff) > MAX_INLINE_DIFF:
        diff = diff[:MAX_INLINE_DIFF] + "\n[diff truncated: read the rest with git diff]"
    return diff


def _models_path(project: Config) -> Path | None:
    """LANEFATHER_MODELS, else mastack's models.toml where mastack keeps it."""
    configured = project.env("MODELS")
    candidates = [configured] if configured else ["~/.config/mastack/models.toml", "~/mastack/models.toml"]
    for candidate in candidates:
        path = Path(os.path.expanduser(candidate))
        if path.is_file():
            return path
    return None


def _cli_option(data: dict[str, Any], cli: str, family: str | None) -> str:
    cli_table = data.get("cli")
    if isinstance(cli_table, dict):
        cli_entry = cast(dict[str, Any], cli_table).get(cli)
        if isinstance(cli_entry, dict):
            opt = cast(dict[str, Any], cli_entry).get("option")
            if isinstance(opt, str) and opt:
                return opt
    providers_table = data.get("providers")
    if family and isinstance(providers_table, dict):
        prov_entry = cast(dict[str, Any], providers_table).get(family)
        if isinstance(prov_entry, dict):
            opt = cast(dict[str, Any], prov_entry).get("option")
            if isinstance(opt, str) and opt:
                return opt
    return CLI_OPTIONS.get(cli) or (PROVIDER_OPTIONS.get(family) if family else None) or "effort"


def _cli_review_template(data: dict[str, Any], cli: str) -> tuple[str, ...]:
    cli_table = data.get("cli")
    if not isinstance(cli_table, dict):
        return ()
    cli_entry = cast(dict[str, Any], cli_table).get(cli)
    if not isinstance(cli_entry, dict):
        return ()
    entry = cast(dict[str, Any], cli_entry)
    # Only `review`: a `run` command implements and need not be read-only (fathers#201).
    raw = entry.get("review")
    if isinstance(raw, list) and raw and all(isinstance(item, str) for item in raw):  # pyright: ignore[reportUnknownVariableType]
        return tuple(str(item) for item in cast(list[Any], raw))
    return ()


def _models(project: Config) -> tuple[dict[str, Model], list[Model], tuple[str, ...] | None]:
    """The models file: every model by alias (with the effort and limit of its first review choice), the review
    role's choices in their order, a priority list (fathers#155), and optional `active_families`; the two-family
    defaults, Carbon then Fable (with Known models registered for explicit `--reviewer`), when no file is found or
    it has no readable review role."""
    default_models: dict[str, Model] = {m.alias: m for m in KNOWN_MODELS}
    default_choices: list[Model] = list(DEFAULTS)
    path = _models_path(project)
    if path is None:
        return default_models, default_choices, None
    try:
        data = tomllib.loads(path.read_text())
        raw_active = data.get("active_families")
        active_families: tuple[str, ...] | None = None
        if raw_active is not None:
            if (
                not isinstance(raw_active, list)
                or not raw_active
                or not all(isinstance(item, str) and item.strip() for item in raw_active)  # pyright: ignore[reportUnknownVariableType]
            ):
                raise ValueError("active_families must be a non-empty list of strings")
            active_families = tuple(str(item).strip() for item in cast(list[Any], raw_active))
        table: dict[str, Any] = data["models"]
        found: dict[str, Model] = dict(default_models)
        for alias, model in table.items():
            entry = cast(dict[str, Any], model) if isinstance(model, dict) else {}
            if isinstance(entry.get("id"), str) and isinstance(entry.get("cli"), str):
                cli = _normalize_cli(entry["cli"])
                raw_family = entry.get("family")
                family = raw_family if isinstance(raw_family, str) else CLI_FAMILIES.get(cli)
                option = _cli_option(data, cli, family)
                review_argv = _cli_review_template(data, cli) if cli == "antigravity" else ()
                found[alias] = Model(alias, entry["id"], cli, "medium", family, option=option, review_argv=review_argv)
        choices: list[Model] = []
        for choice in data["roles"]["review"]["choices"]:
            base = found[choice["model"]]
            note = choice.get("note")
            choices.append(Model(base.alias, base.id, base.cli, str(choice.get("effort", "medium")),
                                 base.family, note if isinstance(note, str) else None,
                                 base.option, base.review_argv))
        if not choices:
            raise ValueError("the review role lists no choices")
        for model in reversed(choices):
            found[model.alias] = model
        return found, choices, active_families
    except (OSError, KeyError, TypeError, ValueError, tomllib.TOMLDecodeError) as error:
        print(f"lane: warning: {path}: no review role ({error}); reviewing with the defaults", file=sys.stderr)
        return default_models, default_choices, None


def _role_command(project: Config) -> tuple[str, Path] | None:
    """Mastack's `bin/role` beside the models file (fathers#150), and that file, or None (no Mastack)."""
    path = _models_path(project)
    if path is None:
        return None
    command = path.parent / "bin" / "role"
    return (str(command), path) if command.is_file() and os.access(command, os.X_OK) else None


def _role(project: Config, evidence: dict[str, Any]) -> Role | None:
    """`role review --json` (fathers#150): its choice and its skip reasons, also in evidence["role"]; None without
    the command, or when it gives no choice (evidence["role_error"] says why), so the review role read here decides."""
    found = _role_command(project)
    if found is None:
        return None
    command, models = found
    argv = [command, "review", "--json"]
    env = normalize_tmpdir(dict(os.environ, MASTACK_MODELS=str(models)))
    try:
        done = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=ROLE_TIMEOUT,
                              stdin=subprocess.DEVNULL)
        answer: Any = json.loads(done.stdout) if done.returncode in (0, 1) else None
    except subprocess.TimeoutExpired:
        answer, done = None, None
    except (OSError, ValueError) as error:
        evidence["role_error"] = f"{command}: {error}"
        print(f"lane: warning: {evidence['role_error']}; choosing the reviewer from {models}", file=sys.stderr)
        return None
    if not isinstance(answer, dict) or not isinstance(answer.get("id"), str):  # pyright: ignore[reportUnknownMemberType]
        why = (f"no answer within {ROLE_TIMEOUT} s" if done is None
               else f"exit {done.returncode}: {(done.stderr or done.stdout).strip()[:300]}")
        evidence["role_error"] = f"{command} review: {why}"
        print(f"lane: warning: {evidence['role_error']}; choosing the reviewer from {models}", file=sys.stderr)
        return None
    chosen = cast(dict[str, Any], answer)
    alias = str(chosen.get("model"))
    raw: list[Any] = chosen.get("skipped") or []
    skips = [cast(dict[str, Any], s) for s in raw if isinstance(s, dict)]
    skipped = {str(s.get("model")): str(s.get("reason")) for s in skips if s.get("model") != alias}
    reasons = [str(s.get("reason")) for s in skips]
    evidence["role"] = {"command": command, "chose": alias, "skipped": reasons, "note": chosen.get("note")}
    if skips:
        print(f"lane: review: role review chose {alias}; skipped {'; '.join(reasons)}", flush=True)
    note = chosen.get("note")
    cli = _normalize_cli(str(chosen.get("cli") or ""))
    chosen_family = chosen.get("family") if isinstance(chosen.get("family"), str) else CLI_FAMILIES.get(cli)
    chosen_option = chosen.get("option") if isinstance(chosen.get("option"), str) else None
    review_argv: tuple[str, ...] = ()
    raw_argv = chosen.get("argv")
    if cli == "antigravity" and isinstance(raw_argv, dict):
        argv_map = cast(dict[str, Any], raw_argv)
        candidate = argv_map.get("review")
        if isinstance(candidate, list) and candidate and all(isinstance(x, str) for x in candidate):  # pyright: ignore[reportUnknownVariableType]
            review_argv = tuple(str(x) for x in cast(list[Any], candidate))
    model = Model(alias, str(chosen["id"]), cli, str(chosen.get("effort") or "medium"),
                  chosen_family, note=note if isinstance(note, str) else None,
                  option=chosen_option, review_argv=review_argv)
    return Role(model, skipped)



def _claude_cli(project: Config) -> str | None:
    explicit = project.env("CLAUDE")
    if explicit is not None:
        return explicit if explicit and os.access(explicit, os.X_OK) else None
    return shutil.which("claude")


def _antigravity_cli(project: Config) -> str | None:
    """The Antigravity CLI the review runs (fathers#201): LANEFATHER_ANTIGRAVITY or LANEFATHER_AGY; else
    ANTIGRAVITY_CLI_PATH or AGY_CLI_PATH from the environment; else `agy` or `antigravity` on PATH; else where the
    Antigravity installer puts it (~/.gemini/bin/agy); else the one T3 Code bundles. A set but empty override
    disables Antigravity."""
    for setting in ("ANTIGRAVITY", "AGY"):
        explicit = project.env(setting)
        if explicit is not None:
            stripped = explicit.strip()
            if not stripped:
                return None
            if " " in stripped and not os.path.exists(stripped):
                try:
                    parts = shlex.split(stripped)
                except ValueError:
                    return None
                if not parts:
                    return None
                first = parts[0]
            else:
                first = stripped
            return stripped if (os.access(first, os.X_OK) or shutil.which(first)) else None
    for env_var in ("ANTIGRAVITY_CLI_PATH", "AGY_CLI_PATH"):
        candidate = os.environ.get(env_var)
        if candidate is not None:
            return candidate if candidate and os.access(candidate, os.X_OK) else None
    found = shutil.which("agy") or shutil.which("antigravity")
    if found:
        return found
    home = Path(os.path.expanduser("~"))
    installed = home / ".gemini" / "bin" / "agy"
    if installed.is_file() and os.access(installed, os.X_OK):
        return str(installed)
    return _t3_antigravity(home)


def _t3_platform() -> str:
    """T3 Code's name for this machine's platform (darwin-arm64, linux-x64, ...)."""
    system = sys.platform if sys.platform in ("darwin", "win32") else sys.platform.split("-")[0]
    machine = platform.machine().lower()
    arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(machine, machine)
    return f"{system}-{arch}"


def _t3_antigravity(home: Path) -> str | None:
    """The antigravity binary T3 Code bundles: the release `active.json` names under
    ~/.t3/tools/antigravity-acp/<platform>/versions/; None when any part is missing or unreadable."""
    root = home / ".t3" / "tools" / "antigravity-acp" / _t3_platform()
    try:
        active: Any = json.loads((root / "active.json").read_text())
    except (OSError, ValueError):
        return None
    release = cast(dict[str, Any], active).get("releaseId") if isinstance(active, dict) else None
    if not isinstance(release, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", release) or release in (".", ".."):
        return None
    binary = root / "versions" / release / ("antigravity.exe" if sys.platform == "win32" else "antigravity")
    return str(binary) if binary.is_file() and os.access(binary, os.X_OK) else None


def _changed_paths(checkout: str, request: Request) -> tuple[str, ...]:
    """Repo-relative changed paths for `request`, using NUL-delimited unquoted git output when not pre-filtered."""
    if request.paths:
        return request.paths
    proc = subprocess.run(
        [
            "git",
            "-c",
            "core.quotePath=false",
            "diff",
            "--no-renames",
            "--name-only",
            "-z",
            f"{request.base}...{request.tip}",
            "--",
        ],
        cwd=checkout,
        capture_output=True,
    )
    if proc.returncode != 0 or not proc.stdout:
        return ()
    return tuple(
        part.decode("utf-8", errors="replace")
        for part in proc.stdout.split(b"\0")
        if part
    )


def _package_declares_oracles(package_json: Path) -> bool:
    """Whether `package_json` declares `@tanstack/oracles` in dependencies, devDependencies, or peerDependencies."""
    try:
        data: Any = json.loads(package_json.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    table = cast(dict[str, Any], data)
    for section in ("dependencies", "devDependencies", "peerDependencies"):
        deps: Any = table.get(section)
        if isinstance(deps, dict) and "@tanstack/oracles" in cast(dict[str, Any], deps):
            return True
    return False


def _oracle_review_doc(checkout: str) -> str | None:
    """Repo-relative path to an installed `@tanstack/oracles` review skill in `checkout`, or None."""
    root = Path(checkout)
    direct_candidates = (
        ".agents/skills/oracles-review/SKILL.md",
        ".claude/skills/oracles-review/SKILL.md",
        "node_modules/@tanstack/oracles/skills/oracles-review/SKILL.md",
    )
    for rel in direct_candidates:
        if (root / rel).is_file():
            return rel
    try:
        children = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        children = []
    for child in children:
        if child.name.startswith(".") or child.name == "node_modules" or not child.is_dir():
            continue
        candidate = child / "node_modules" / "@tanstack" / "oracles" / "skills" / "oracles-review" / "SKILL.md"
        if candidate.is_file():
            return f"{child.name}/node_modules/@tanstack/oracles/skills/oracles-review/SKILL.md"
    if _package_declares_oracles(root / "package.json"):
        return "node_modules/@tanstack/oracles/skills/oracles-review/SKILL.md"
    for child in children:
        if child.name.startswith(".") or child.name == "node_modules" or not child.is_dir():
            continue
        if _package_declares_oracles(child / "package.json"):
            return f"{child.name}/node_modules/@tanstack/oracles/skills/oracles-review/SKILL.md"
    return None


def _review_prompt(
    cfg: Config,
    request: Request,
    diff: str | None,
    *,
    oracle_files: tuple[str, ...] = (),
    oracle_review_doc: str | None = None,
) -> str:
    """The reviewer gets the diff, the accepted scope and the coding standards; never the lane's report."""
    standards, subject, base, tip = request.standards, request.subject, request.base, request.tip
    if request.paths:
        shown = ", ".join(request.paths[:30]) + (
            f" (+{len(request.paths) - 30} more)" if len(request.paths) > 30 else ""
        )
        change_lines = [
            f"The change is `git diff {base}...{tip} -- <paths>` in this checkout (HEAD is {tip}), restricted to "
            f"{len(request.paths)} matching file(s): {shown}.",
            "Review only these paths and the code around them; do not modify files.",
        ]
    else:
        change_lines = [
            f"The change is `git diff {base}...{tip}` in this checkout (HEAD is {tip}). Read it and the code "
            "around it;",
            "do not modify files.",
        ]
    commands = ", ".join(f"`git {name}`" for name in REVIEW_GIT)
    change_lines += [
        "",
        f"Your tools: read and search files inside this checkout, and run {commands}, each as one plain command",
        "without a pipe, redirect or substitution. Do not try anything else, a path outside this checkout included:",
        "it is refused, and may end the review without your answer.",
    ]
    lines = [
        f"You review one change to the {cfg.project} repository before it reaches the owner's machine. Report",
        "correctness bugs and breaks of the coding standards below; no style nits and no praise.",
        "",
        f"## Coding standards ({cfg.coding_standards})",
        "",
        standards,
        "",
        "## What the change is for",
        "",
        subject,
        "",
        "## The change",
        "",
        *change_lines,
        "",
        "## Design",
        "",
        "Besides bugs and the standards, answer two questions about the change, each as a finding when the answer",
        "is not a plain yes and no:",
        "",
        "1. Does the change fit the structure it lands in, or is it bolted on beside it, and which refactor would",
        "   make it fit?",
        "2. Does it add a copy of behaviour the repository already has? Name the existing code.",
    ]
    if oracle_files or oracle_review_doc:
        lines += ["", "## Oracle laws", ""]
        if oracle_files:
            listed = ", ".join(oracle_files[:15]) + (
                f" (+{len(oracle_files) - 15} more)" if len(oracle_files) > 15 else ""
            )
            lines += [
                f"This diff modifies oracle law file(s): {listed}.",
                "Weakening, narrowing, skipping, or altering an adopted oracle law or generator domain without",
                "explicit owner approval is a blocking violation (P0/P1, category standards or bug). Refactoring",
                "owned production code while keeping its oracle laws intact and green is allowed.",
            ]
            if oracle_review_doc:
                lines.append(f"Read `{oracle_review_doc}` in this checkout for the repository's oracle review rules.")
        elif oracle_review_doc:
            lines += [
                f"This repository uses `@tanstack/oracles` (`{oracle_review_doc}`). If this diff modifies production",
                "code owned by an oracle suite, verify no adopted oracle law is weakened, bypassed, or invalidated.",
            ]
    if diff is not None:
        lines += ["", "```diff", diff.rstrip("\n"), "```"]
    lines += [
        "",
        "## Answer",
        "",
        f"List at most {MAX_FINDINGS} findings, most severe first: P0 critical/blocking, P1 a bug, P2 a risk, "
        "P3 minor. For each give",
        "file:line, the concrete failure scenario and the fix, and a category: bug (wrong behavior), standards (a",
        "break of the coding standards), docs (a stale or wrong doc or changelog), design (an answer to one of",
        "the design questions: name the structure or the existing code) or package-misuse (a use of a",
        "dependency package against its documented API: a selector or DOM query into its internals such as",
        "data-slot or data-dg-* parts, a restyle its lint forbids, an invented or wrong prop or export, or a",
        "workaround for something the package already provides; name the package). Also classify missed_by (earliest",
        "layer that should have caught it: lint, types, test, browser, api-design, docs-spec, process, or none) and",
        "fix_layer (where the real fix belongs: app, owned-pkg, or third-party). End the answer with one",
        "fenced json block that holds",
        "the same findings in the same order:",
        "",
        "```json",
        '{"findings": [{"severity": "P1", "category": "bug", "file": "path/in/repo", "line": 123,',
        '               "title": "one line", "detail": "the failure scenario and the fix",',
        '               "missed_by": "lint | types | test | browser | api-design | docs-spec | process | none",',
        '               "fix_layer": "app | owned-pkg | third-party",',
        '               "package": "npm name for package-misuse or owned-pkg/third-party",',
        '               "component": "optional for package-misuse: exported symbol"}]}',
        "```",
        "",
        'With nothing to report, end with {"findings": []}.',
    ]
    return "\n".join(lines) + "\n"



_FENCE_LINE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")


def _extract_json_block(text: str) -> tuple[str | None, bool]:
    """Return `(raw_json, had_json_source)`: the last CommonMark fenced `json` block (backtick or tilde, >=3 chars,
    case-insensitive info string), else the whole trimmed body if it starts with `{`. Never falls back past an
    unclosed or malformed JSON block."""
    closed: list[str] = []
    open_fence: tuple[str, int, bool] | None = None
    open_buf: list[str] | None = None
    for line in re.split(r"\r?\n", text):
        matched = _FENCE_LINE.match(line)
        if open_fence is None:
            if matched is None:
                continue
            ticks, info = matched.group(1), matched.group(2)
            fence_char = ticks[0]
            if fence_char == "`" and "`" in info:
                continue
            is_json = info.strip().lower() == "json"
            open_fence = (fence_char, len(ticks), is_json)
            open_buf = [] if is_json else None
            continue
        open_char, open_len, open_is_json = open_fence
        if (
            matched is not None
            and matched.group(1)[0] == open_char
            and len(matched.group(1)) >= open_len
            and not matched.group(2).strip()
        ):
            if open_is_json:
                assert open_buf is not None
                closed.append("\n".join(open_buf))
            open_fence = None
            open_buf = None
        elif open_is_json:
            assert open_buf is not None
            open_buf.append(line)
    if open_fence is not None and open_fence[2]:
        assert open_buf is not None
        return "\n".join(open_buf), True
    if closed:
        return closed[-1], True
    stripped = text.strip()
    if stripped.startswith("{"):
        return stripped, True
    return None, False


def parse_report_metadata(text: str) -> tuple[str | None, str | None]:
    """Extract optional `tip` and `tree` strings from a report's JSON block if present and valid."""
    block, has_json = _extract_json_block(text)
    if not has_json or block is None:
        return None, None
    try:
        data: Any = json.loads(block)
    except ValueError:
        return None, None
    if not isinstance(data, dict):
        return None, None
    table = cast(dict[str, Any], data)
    raw_tip = table.get("tip")
    raw_tree = table.get("tree")
    tip = raw_tip.strip() if isinstance(raw_tip, str) and raw_tip.strip() else None
    tree = raw_tree.strip() if isinstance(raw_tree, str) and raw_tree.strip() else None
    return tip, tree


def _parse_findings(text: str, *, strict: bool = False) -> list[dict[str, Any]]:
    """The findings of the last json block (or raw JSON body). Fails closed on malformed JSON or wrong-typed
    `findings`; when `strict=True` (used by `--record`), raises `LaneError` instead of returning an unreadable
    placeholder finding."""
    block, has_json = _extract_json_block(text)
    if has_json:
        assert block is not None
        try:
            data: Any = json.loads(block)
        except ValueError as error:
            if strict:
                raise LaneError(f"report JSON block is invalid: {error}") from None
            return _unreadable_answer(text)
        if not isinstance(data, dict) or "findings" not in data:
            if strict:
                raise LaneError("report JSON block must be an object with a 'findings' list")
            return _unreadable_answer(text)
        items: Any = cast(dict[str, Any], data).get("findings")
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):  # pyright: ignore[reportUnknownVariableType]
            if strict:
                raise LaneError("report JSON 'findings' must be a list of objects")
            return _unreadable_answer(text)
        found: list[dict[str, Any]] = []
        for item in cast(list[Any], items):
            entry = cast(dict[str, Any], item)
            raw_sev = entry.get("severity")
            severity = raw_sev.strip().upper() if isinstance(raw_sev, str) else ""
            raw_cat = entry.get("category")
            category = raw_cat.strip().lower() if isinstance(raw_cat, str) else ""
            raw_missed_by = entry.get("missed_by")
            missed_by = raw_missed_by.strip().lower() if isinstance(raw_missed_by, str) else ""
            raw_fix_layer = entry.get("fix_layer")
            fix_layer = raw_fix_layer.strip().lower() if isinstance(raw_fix_layer, str) else ""
            valid_fix_layer = fix_layer if fix_layer in FIX_LAYERS else None
            keep_package = category == "package-misuse" or valid_fix_layer in ("owned-pkg", "third-party")
            raw_pkg = entry.get("package") if keep_package else None
            pkg_clean = raw_pkg.strip()[:214] if isinstance(raw_pkg, str) else ""
            if (
                not pkg_clean
                or " " in pkg_clean
                or "<" in pkg_clean
                or ">" in pkg_clean
                or pkg_clean.lower() in ("none", "n/a", "null")
            ):
                pkg_clean = ""
            raw_component = entry.get("component") if category == "package-misuse" else None
            line = entry.get("line")
            raw_title = entry.get("title")
            if not isinstance(raw_title, str) or not raw_title.strip():
                raw_title = entry.get("summary")
            raw_detail = entry.get("detail")
            raw_id = entry.get("id")
            raw_falsifier = entry.get("falsifier")
            finding: dict[str, Any] = {
                "n": len(found) + 1,
                "severity": severity if severity in SEVERITIES else "P2",
                "category": category if category in CATEGORIES else None,
                # An npm name is at most 214 characters.
                "package": pkg_clean or None,
                "file": entry.get("file") if isinstance(entry.get("file"), str) else None,
                "line": line if isinstance(line, int) and not isinstance(line, bool) else None,
                "title": raw_title.strip()[:300] if isinstance(raw_title, str) else "",
                "detail": raw_detail.strip()[:4000] if isinstance(raw_detail, str) else "",
                "mark": None,
            }
            if isinstance(raw_component, str) and raw_component.strip():
                finding["component"] = raw_component.strip()[:200]
            if isinstance(raw_id, str) and raw_id.strip():
                finding["id"] = raw_id.strip()[:120]
            if isinstance(raw_falsifier, str) and raw_falsifier.strip():
                finding["falsifier"] = raw_falsifier.strip()[:1000]
            if missed_by in MISSED_BY:
                finding["missed_by"] = missed_by
            if valid_fix_layer is not None:
                finding["fix_layer"] = valid_fix_layer
            found.append(finding)
        return found
    if not strict and re.search(r"\bno findings\b", text, re.I) and len(text) < 400:
        return []
    if strict:
        raise LaneError("report has no readable JSON findings block")
    return _unreadable_answer(text)


parse_findings = _parse_findings


def resolve_reviewer(spec: str, project: Config) -> Model | None:
    """Resolve a reviewer alias or model spec against the project's models table."""
    models, choices, _ = _models(project)
    return _resolve_reviewer(spec, models, choices)



def _unreadable_answer(text: str) -> list[dict[str, Any]]:
    from .review_record import UNREADABLE_FINDING_TITLE

    return [{"n": 1, "severity": "P2", "category": None, "package": None, "file": None, "line": None, "mark": None,
             "title": UNREADABLE_FINDING_TITLE,
             "detail": text.strip()[:4000]}]



def _run_together(jobs: list[Job], cwd: str) -> list[tuple[int, float]]:
    """Start every job at once, each reading its own stdin file, and wait for all: each one's exit (124 on the
    timeout, 127 when it cannot start) and its seconds. Stopping this process stops them all."""
    children: list[subprocess.Popen[str] | None] = []
    results: list[tuple[int, float]] = [(124, 0.0)] * len(jobs)
    clock = time.monotonic()

    def wait(index: int, child: subprocess.Popen[str]) -> None:
        try:
            child.wait(timeout=REVIEW_TIMEOUT)
            results[index] = (child.returncode, time.monotonic() - clock)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
            results[index] = (124, time.monotonic() - clock)

    try:
        for index, job in enumerate(jobs):
            try:
                with open(job.stdin) as stdin, open(job.stdout, "a") as out, open(job.log, "a") as err:
                    children.append(subprocess.Popen(job.argv, cwd=cwd, stdin=stdin, stdout=out,
                                                     stderr=err if job.stdout != job.log else subprocess.STDOUT,
                                                     text=True))
            except OSError as error:
                with open(job.log, "a") as err:
                    err.write(f"{job.argv[0]} did not start: {error}\n")
                children.append(None)
                results[index] = (127, 0.0)
        waiters = [threading.Thread(target=wait, args=(i, c), daemon=True) for i, c in enumerate(children) if c]
        for waiter in waiters:
            waiter.start()
        for waiter in waiters:
            waiter.join()
    except BaseException:
        running = [c for c in children if c is not None and c.poll() is None]
        for child in running:
            child.terminate()
        for child in running:
            try:
                child.wait(timeout=30)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        raise
    return results



def _with_newline(text: str) -> str:
    return text if not text or text.endswith("\n") else text + "\n"


def _reason(job: Job) -> str:
    """Why a run failed, in the CLI's words: its stderr, else its stdout, where `claude -p` reports a used-up limit
    (fathers#307)."""
    return _last_lines(job.log) or _last_lines(job.stdout)


def _last_lines(path: Path, count: int = 3) -> str:
    """The last lines a CLI printed, without its own warnings when it said anything else."""
    try:
        lines = [line for line in path.read_text(errors="replace").splitlines() if line.strip()]
    except OSError:
        return ""
    lines = [line for line in lines if not line.lower().startswith("warning:")] or lines
    return " / ".join(lines[-count:])[:500]
