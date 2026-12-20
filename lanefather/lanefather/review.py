"""The independent review (#570): one review per lane beside its land, gating the move of dev; one overall review on
promote --ship, whose findings become one ticket.

The reviewer is the `review` role of the shared models.toml (mastack): today Carbon (`gemini-4-carbon`) on
Antigravity (`agy`) or Fable (`claude-fable-5-2`) on `claude -p`. The lane
review gets the lane's diff against the last integration commit it merged, its accepted scope (fathers#192: its
tickets without their comments, its decisions, its specs at the base) and the coding standards, never the lane's
report, in a checkout detached at the lane tip. A failed reviewer run or an empty answer falls back to the next
choice in `roles.review.choices`. A lane that changes only *.md and docs/**, none of them a steering file, and a
fix lane are exempt. Manual review start is the default (land and promote --ship print the review command instead of
starting it); `[review] start = "auto"`, `lanefather settings set review.start auto`, or `LANEFATHER_REVIEW_START=auto`
opts into background spawning. Mastack's `role` command, beside the models file, chooses the reviewer when present
(fathers#150); `[review] panel` runs several reviewers at once, their findings numbered in one list for marks and the
gate (fathers#151, fathers#272).
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Sequence
import contextlib
import dataclasses
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import shlex
import subprocess
import sys
import time
import tomllib
from typing import Any, cast

from fathers_common.reviews import delta_label

from . import (
    claims,
    config,
    done,
    friction,
    github,
    journal,
    lanes,
    lifecycle,
    postmerge,
    review_class,
    review_gate,
    review_record,
    review_recover,
    reviewer,
    scope,
    settings,
    state,
    worktrees,
)
from .errors import LaneError, LaneUsageError
from .gitops import common_dir, current_branch, dirty, git, git_ok, main_checkout, normalize_tmpdir
from .state import Record
from .verify import terminable

SEVERITIES = review_record.SEVERITIES
LaneFinding = tuple[Record, dict[str, Any]]


def asked_reviewers(args: Any, project: config.Config = config.DEFAULT) -> tuple[str, ...]:
    """`--reviewer ALIAS|both` (fathers#155): the reviewers this one review runs; `both` is the configured panel, else
    Carbon and Fable. () lets the panel or the models file choose."""
    asked: str | None = getattr(args, "reviewer", None)
    if not asked:
        return ()
    if asked == "both":
        return project.review_panel or ("carbon", "fable")
    return (asked,)


def steering(project: config.Config = config.DEFAULT) -> tuple[str, ...]:
    return review_class.steering_globs(project)


def documentation_only(paths: list[str], project: config.Config = config.DEFAULT) -> bool:
    """Whether a merge changes only documentation, *.md and docs/**, and none of the steering files."""
    return review_class.documentation_only(paths, project)


def valid_fix_parents(record: Record, store: state.Store) -> Iterator[str]:
    return review_class.valid_fix_parents(record, store)


def review_exemption(record: Record, store: state.Store | None = None) -> str | None:
    effective_cls: str | None = None
    if not isinstance(record.get("landed"), dict) and review_class.declared_class(record) in ("none", "evidence"):
        effective_cls = _effective_lane_review_class(record, store)
    ex = review_class.exemption(record, store, effective_class=effective_cls)
    return ex.message if ex is not None else None


def review_range(record: Record) -> tuple[str, str]:
    """The lane's tip and the base to diff it against: the last integration commit the lane merged, never the
    integration branch, which already holds the landed lane."""
    main = main_checkout(record["common_dir"])
    landed = record.get("landed")
    if landed:
        tip, against = landed["tip"], landed["previous"]
    else:
        tip = git(main, "rev-parse", "--verify", record["branch"] + "^{commit}")
        against = (
            git(main, "rev-parse", "--verify", "--quiet", record["base"] + "^{commit}", check=False)
            or record["base_sha"]
        )
    return tip, git(main, "merge-base", against, tip)


def coding_standards(main: str, tip: str, project: config.Config = config.DEFAULT) -> str:
    """The coding standards of the reviewed tree, else of the project the config belongs to."""
    name = project.coding_standards
    shown = subprocess.run(["git", "show", f"{tip}:{name}"], cwd=main, capture_output=True, text=True)
    if shown.returncode == 0:
        return shown.stdout.strip()
    path = project.path
    try:
        return (path.parent / name).read_text().strip() if path else f"(no {name})"
    except OSError:
        return f"(no {name})"


def ticket_text(record: Record, project: config.Config = config.DEFAULT, base: str | None = None) -> str:
    """What the change is for: the lane's whole accepted scope as the reviewer reads it (lanefather.scope)."""
    return scope.prompt_text(scope.resolve(record, base, project))


def review_about(label: str, fields: dict[str, Any]) -> dict[str, Any]:
    """The subject of a review's events: its lane's for a lane review, else the review itself (an overall one)."""
    if fields.get("kind") == "lane" and fields.get("lane"):
        return {"lane": str(fields["lane"])}
    return {"subject": {"type": "review", "id": label, **({"kind": fields["kind"]} if fields.get("kind") else {})}}


def perform_review(
    store: state.Store,
    label: str,
    fields: dict[str, Any],
    main: str,
    base: str,
    tip: str,
    subject: str,
    finalize: Callable[[dict[str, Any]], None] | None = None,
    reviewers: tuple[str, ...] = (),
    *,
    force: bool = False,
    project_override: config.Config | None = None,
    paths: Sequence[str] = (),
    record: Record | None = None,
) -> review_record.ReviewRecord:
    """Review base...tip with the configured reviewer; write and return the ReviewRecord.
    `finalize` completes a finished receipt before anyone can read it as finished."""
    runner = reviewer.Reviewer(project_override or store.project)
    pid = os.getpid()
    pid_start = review_record.process_start(pid)
    started_rev = review_record.ReviewRecord.begin(
        store,
        label,
        {**fields, "base": base, "tip": tip, "tree": git(main, "rev-parse", tip + "^{tree}")},
        pid=pid,
        pid_start=pid_start,
        log=store.project.env("REVIEW_LOG"),
        effort=runner.effort,
        force=force,
        record=record,
    )
    reviews = store.reviews_dir
    reviews.mkdir(parents=True, exist_ok=True)
    output, log = reviews / f"{label}.md", reviews / f"{label}.log"
    log.write_text("")
    clock = time.monotonic()
    evidence: dict[str, Any] = {}
    error_text: str | None = None
    finished_payload: dict[str, Any] = {}
    try:
        with terminable(), worktrees.review_checkout(store, main, label, tip) as checkout:
            standards = coding_standards(main, tip, store.project)
            answer = runner.run(
                label,
                checkout,
                reviewer.Request(standards, subject, base, tip, reviewers, tuple(paths)),
                output,
                log,
            )
            evidence.update(answer.evidence)
            if answer.error is not None:
                raise LaneError(answer.error)
        finished_payload = {
            **(started_rev.raw or {}),
            **evidence,
            "status": "finished",
            "output": str(output),
        }
        if finalize:
            latest_raw = review_record.ReviewRecord.load(store, label).raw
            if latest_raw is None or not review_record.matches_run_owner(latest_raw, pid, pid_start):
                raise review_record.StaleReviewRunError(
                    f"review {label!r} is owned by pid {latest_raw.get('pid') if latest_raw else None}, not {pid}"
                )
            finalize(finished_payload)
    except review_record.StaleReviewRunError:
        raise
    except Exception as error:  # any failure leaves a failed receipt, not a running one
        error_text = str(error)

    seconds = round(time.monotonic() - clock, 1)
    finished_at = journal.now()
    if error_text is None:
        outcome_status = "finished"
        completed = review_record.ReviewRecord.finish(
            store,
            label,
            {**finished_payload, "seconds": seconds, "finished": finished_at},
            owner_pid=pid,
            owner_start=pid_start,
            finished=finished_at,
        )
        raw_reviewer = (completed.raw or {}).get("reviewer")
        friction.log_review_findings(
            completed.findings,
            label=label,
            tip=tip,
            main=main,
            reviewer_name=raw_reviewer if isinstance(raw_reviewer, str) else None,
            store=store,
        )
    else:
        outcome_status = "failed"
        completed = review_record.ReviewRecord.fail(
            store,
            label,
            error_text,
            extra={**evidence, "output": str(output), "seconds": seconds, "finished": finished_at},
            owner_pid=pid,
            owner_start=pid_start,
            finished=finished_at,
        )
    raw = completed.raw or {}
    findings = completed.findings
    counts = " ".join(f"{s.lower()}={sum(1 for f in findings if f['severity'] == s)}" for s in SEVERITIES)
    raw_panel: Any = raw.get("panel")
    panel_entries = (
        [cast(dict[str, Any], e) for e in cast(list[Any], raw_panel) if isinstance(e, dict)]
        if isinstance(raw_panel, list)
        else []
    )
    journal.ledger(
        f"review {label} {outcome_status} reviewer={raw.get('reviewer', '-')} "
        f"model={raw.get('model', '-')} effort={raw['effort']} "
        f"seconds={raw['seconds']:.0f} findings={len(findings)} {counts}"
        + (f" fallback: {raw['fallback']}" if raw["fallback"] else ""),
        kind="review.finished",
        level="info" if outcome_status == "finished" else "warn",
        **review_about(label, fields),
        details={
            "status": outcome_status,
            "reviewer": raw.get("reviewer"),
            "provider": raw.get("provider"),
            "cli": raw.get("cli"),
            "model": raw.get("model"),
            "effort": raw["effort"],
            "options": raw.get("options"),
            "seconds": raw["seconds"],
            "findings": len(findings),
            "severities": {s.lower(): sum(1 for f in findings if f["severity"] == s) for s in SEVERITIES},
            "fallback": raw["fallback"],
            "error": raw.get("error"),
            **(
                {
                    "panel": [
                        {
                            "member": e.get("member"),
                            "reviewer": e.get("reviewer"),
                            "provider": e.get("provider"),
                            "cli": e.get("cli"),
                            "status": e.get("status"),
                            "model": e.get("model"),
                            "options": e.get("options"),
                            "seconds": e.get("seconds"),
                            "findings": len(e.get("numbers") or []),
                        }
                        for e in panel_entries
                    ]
                }
                if panel_entries
                else {}
            ),
        },
        store=store,
    )
    return completed


def scope_lines(raw: dict[str, Any], record: Record | None, label: str, prog: str) -> list[str]:
    """`Scope reviewed:` from a lane receipt's `scope`, and a warning when the lane's scope changed since."""
    raw_scope: Any = raw.get("scope")
    if raw.get("kind") != "lane" or not isinstance(raw_scope, list):
        return []
    raw_entries = cast(list[Any], raw_scope)
    if not all(isinstance(e, dict) for e in raw_entries):
        return ["Scope reviewed: the receipt's scope is unreadable (entry is not an object)"]
    entries = [cast(dict[str, Any], e) for e in raw_entries]
    try:
        items = scope.from_json([e.get("item") for e in entries])
    except (ValueError, LaneError) as error:
        return [f"Scope reviewed: the receipt's scope is unreadable ({error})"]
    unseen = [f"{scope.label(item)} {e.get('status')}"
              for item, e in zip(items, entries, strict=True) if e.get("status") not in scope.READ]
    lines = [f"Scope reviewed: {scope.describe(items)}" + (f" (not seen: {'; '.join(unseen)})" if unseen else "")]
    if record is not None:
        now = scope.of(record)
        if now != items:
            lines.append(f"Warning: scope changed since the review: now {scope.describe(now)}; "
                         f"{prog} review {label} --force-reason <why> reviews it again")
    return lines


def _format_finding_lines(findings: Iterable[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for f in findings:
        where = f"{f['file']}:{f['line']}" if f.get("file") and f.get("line") else f.get("file") or "-"
        raw_mark: Any = f.get("mark")
        mark = cast(dict[str, Any], raw_mark) if isinstance(raw_mark, dict) else None
        raw_merge = mark.get("merge") if mark is not None else None
        merge_short = raw_merge[:10] if isinstance(raw_merge, str) else ""
        marked = (
            ""
            if not mark
            else f"  [fixed: {merge_short}]"
            if mark.get("kind") == "fixed"
            else f"  [rejected: {mark.get('reason')}]"
        )
        category = f" [{f['category']}]" if f.get("category") else ""
        by = f" ({f['reviewer']})" if f.get("reviewer") else ""
        severity = f["severity"] if isinstance(f.get("severity"), str) else "?"
        lines.append(f"  {f.get('n', '?')}. {severity}{category} {where} {f.get('title', '')}{by}{marked}")
        raw_detail = f.get("detail")
        if isinstance(raw_detail, str) and raw_detail:
            lines += [f"     {line}" for line in raw_detail.splitlines()[:6]]
    return lines


def _delta_review_lines(
    label: str,
    delta_raw: dict[str, Any],
    *,
    prog: str,
) -> list[str]:
    raw_base = delta_raw.get("base")
    raw_tip = delta_raw.get("tip")
    base = raw_base[:10] if isinstance(raw_base, str) else ""
    tip = raw_tip[:10] if isinstance(raw_tip, str) else ""
    delta_verdict = review_record.derive_verdict(delta_raw)
    if isinstance(delta_verdict, review_record.Running):
        return [
            f"Delta review of {label} ({base}...{tip}): running since {delta_verdict.started} "
            f"(pid {delta_verdict.pid}, log {delta_verdict.log})"
        ]
    if isinstance(delta_verdict, review_record.Died):
        return [
            f"Delta review of {label} ({base}...{tip}): died "
            f"(pid {delta_verdict.pid}, log {delta_verdict.log}): rerun {prog} review {label}"
        ]
    if isinstance(delta_verdict, review_record.Failed):
        return [f"Delta review of {label} ({base}...{tip}): failed: {delta_verdict.error}"]
    delta_findings = review_record.extract_findings(delta_raw)
    raw_seconds = delta_raw.get("seconds")
    seconds_val = (
        float(raw_seconds)
        if isinstance(raw_seconds, (int, float)) and not isinstance(raw_seconds, bool)
        else 0.0
    )
    head = (
        f"Delta review of {label} ({base}...{tip}) by "
        f"{delta_raw.get('model')} {delta_raw.get('effort')}"
        + f", {seconds_val:.0f} s: {len(delta_findings)} findings  ({delta_raw.get('output')})"
    )
    return [head, *_format_finding_lines(delta_findings)]


def _overall_recovery_target(raw: dict[str, Any], label: str, *, for_rerun: bool = False) -> str:
    """CLI target for recovering a died overall review or retrying its ticket filing."""
    sha = raw.get("sha") or raw.get("tip")
    base = f"--overall {sha[:10]}" if isinstance(sha, str) and sha else f"--overall {label}"
    raw_area = raw.get("area")
    if isinstance(raw_area, str) and raw_area:
        return f"{base} --areas <file>" if for_rerun else f"{base} --area {raw_area}"
    raw_paths: Any = raw.get("paths")
    if isinstance(raw_paths, list) and raw_paths:
        path_args = " ".join(f"--paths {shlex.quote(str(p))}" for p in cast(list[Any], raw_paths))
        return f"{base} {path_args}"
    return base


def _recovered_review_lines(
    label: str,
    raw: dict[str, Any],
    verdict: review_record.ReviewVerdict,
    *,
    prog: str,
) -> list[str]:
    is_partial = isinstance(verdict, review_record.PartialEvidence)
    state_word = "partial — does not satisfy review gate" if is_partial else "complete"
    lines = [f"Recovered historical review evidence of {label} ({state_word})"]
    recovered_by = raw.get("recovered_by")
    recovered_at = raw.get("recovered_at")
    if recovered_by or recovered_at:
        lines.append(f"  recovered by: {recovered_by or '-'} at {recovered_at or '-'}")
    raw_sources: Any = raw.get("sources")
    if isinstance(raw_sources, list) and raw_sources:
        lines.append("  sources: " + ", ".join(str(s) for s in cast(list[Any], raw_sources)))
    raw_unavail: Any = raw.get("unavailable_sources")
    if isinstance(raw_unavail, list) and raw_unavail:
        for item in cast(list[Any], raw_unavail):
            if isinstance(item, dict):
                entry = cast(dict[str, Any], item)
                lines.append(f"  unavailable source: {entry.get('url')} ({entry.get('error')})")
    raw_rscope: Any = raw.get("reviewed_scope")
    if isinstance(raw_rscope, dict):
        rs = cast(dict[str, Any], raw_rscope)
        lines.append(
            f"  reviewed scope: {str(rs.get('base', ''))[:10]}..{str(rs.get('tip', ''))[:10]} "
            f"({'verified' if rs.get('verified') else 'unverified'})"
        )
    raw_lscope: Any = raw.get("landed_scope")
    if isinstance(raw_lscope, dict):
        ls = cast(dict[str, Any], raw_lscope)
        parts = [f"{k}={str(v)[:10]}" for k, v in ls.items() if isinstance(v, str) and v]
        if parts:
            lines.append("  landed scope: " + ", ".join(parts))
    raw_disps: Any = raw.get("dispositions")
    if isinstance(raw_disps, list) and raw_disps:
        lines.append("  dispositions:")
        for item in cast(list[Any], raw_disps):
            if not isinstance(item, dict):
                continue
            d = cast(dict[str, Any], item)
            sev = d.get("severity") if isinstance(d.get("severity"), str) else "?"
            kind = str(d.get("kind") or "unmarked")
            if kind == "fixed":
                commit = str(d.get("commit") or d.get("raw_commit") or "")[:10]
                anc = "in target history" if d.get("in_target_history") else "NOT in target history"
                ver = "verified" if d.get("verified") else "unverified"
                detail = f"fixed: {commit} ({anc}, {ver})"
            elif kind == "rejected":
                ver = "verified" if d.get("verified") else "unverified"
                detail = f"rejected: {d.get('reason') or '-'} ({ver})"
            else:
                detail = "unmarked (unverified)"
            lines.append(f"    {d.get('n', '?')}. {sev} {d.get('title', '')}  [{detail}]")
    raw_missing: Any = raw.get("missing_facts")
    if isinstance(raw_missing, list) and raw_missing:
        lines.append("  missing facts (not fabricated): " + ", ".join(str(m) for m in cast(list[Any], raw_missing)))
    raw_preserved: Any = raw.get("preserved_artifacts")
    if isinstance(raw_preserved, list) and raw_preserved:
        lines.append(f"  preserved artifacts: {len(cast(list[Any], raw_preserved))} prior review receipt(s) kept")
    if is_partial:
        for reason in verdict.reasons:
            lines.append(f"  incomplete: {reason}")
        lines.append(
            f"  Recover complete evidence with {prog} review {label} --recover --source <url>, "
            f"or run a fresh review with {prog} review {label} --force-reason <why>"
        )
    return lines


def review_lines(
    rev: review_record.ReviewRecord,
    *,
    record: Record | None = None,
    prog: str | None = None,
) -> list[str]:
    cmd_prog = prog or rev.prog
    raw = rev.raw or {}
    label = str(raw.get("label") or rev.label)
    verdict = rev.verdict
    if rev.is_recovered:
        return _recovered_review_lines(label, raw, verdict, prog=cmd_prog)
    if isinstance(verdict, review_record.Exempt):
        return [f"Review of {label}: exempt ({verdict.reason})"]
    if isinstance(verdict, review_record.Running):
        return [f"Review of {label}: running since {verdict.started} (pid {verdict.pid}, log {verdict.log})"]
    if isinstance(verdict, review_record.Died):
        if raw.get("kind") == "overall" or label.startswith(("ship-", "batch-", "paths-")):
            target = _overall_recovery_target(raw, label, for_rerun=True)
            return [f"Review of {label}: died (pid {verdict.pid}, log {verdict.log}): rerun {cmd_prog} review {target}"]
        hint = (
            f" (or recover historical evidence: {cmd_prog} review {label} --recover)"
            if record is not None and lifecycle.landed(record)
            else ""
        )
        return [
            f"Review of {label}: died (pid {verdict.pid}, log {verdict.log}): "
            f"rerun {cmd_prog} review {label}{hint}"
        ]
    left = raw.get("codex_left")
    raw_forced: Any = raw.get("forced")
    forced = cast(dict[str, Any], raw_forced) if isinstance(raw_forced, dict) else {}
    head = (
        f"Review of {label} ({str(raw.get('base', ''))[:10]}...{str(raw.get('tip', ''))[:10]}) by "
        f"{raw.get('model')} {raw.get('effort')}"
        + (f", {left}% of the weekly Codex limit left" if left is not None else "")
        + (f"; fallback: {raw['fallback']}" if raw.get("fallback") else "")
        + (f"; forced by --reviewer {', '.join(forced['reviewers'])}" if forced.get("by") == "flag" else "")
        + f", {raw.get('seconds', 0):.0f} s"
    )
    scoped = scope_lines(raw, record, label, cmd_prog)
    raw_area = raw.get("area")
    raw_paths: Any = raw.get("paths")
    path_globs = [str(p) for p in cast(list[Any], raw_paths)] if isinstance(raw_paths, list) else []
    if isinstance(raw_area, str) and raw_area:
        scoped.append(
            f"Area: {raw_area}" + (f" (paths: {', '.join(path_globs)})" if path_globs else "")
        )
    elif path_globs:
        scoped.append(f"Paths: {', '.join(path_globs)}")
    if not rev.has_finished_receipt:
        error = verdict.error if isinstance(verdict, review_record.Failed) else None
        return [head, *scoped, f"review failed: {error}"]
    primary_findings = review_record.extract_findings(raw)
    lines = [head + f": {len(primary_findings)} findings  ({raw.get('output')})", *scoped]
    raw_panel: Any = raw.get("panel")
    panel = (
        [cast(dict[str, Any], e) for e in cast(list[Any], raw_panel) if isinstance(e, dict)]
        if isinstance(raw_panel, list)
        else []
    )
    for entry in panel:
        lines.append(
            f"  panel {entry.get('member')}: "
            + (
                f"{entry.get('reviewer')} {entry.get('model')} {entry.get('effort')}, "
                f"{entry.get('seconds', 0):.0f} s, {len(entry.get('numbers') or [])} findings"
                if entry.get("status") == "finished"
                else f"failed: {entry.get('error')}"
                if entry.get("status") == "failed"
                else f"skipped: {entry.get('reason')}"
            )
            + (f" ({entry.get('reason') or entry.get('fallback')})"
               if entry.get("status") == "finished" and (entry.get("reason") or entry.get("fallback")) else "")
            + (f"; note: {entry['note']}" if entry.get("note") else "")
        )
    lines += _format_finding_lines(primary_findings)
    delta_raw = rev.matching_delta(record)
    if delta_raw is not None:
        lines += _delta_review_lines(label, delta_raw, prog=cmd_prog)
    if isinstance(verdict, review_record.Stale):
        lines.append(f"Stale review: {rev.summary(prog=cmd_prog)[1]}")
    if raw.get("issue"):
        lines.append(f"Ticket: {raw['issue']}")
    elif raw.get("issue_error"):
        lines.append(
            f"Ticket not filed: {raw['issue_error']}; {cmd_prog} review "
            f"{_overall_recovery_target(raw, label)} files it again"
        )
    pre_land = rev.pre_land_fix(record)
    if pre_land is not None:
        lines.append(
            f"Pre-land fix round: reviewed commit {pre_land.reviewed_sha[:10]} on "
            f"{pre_land.branch} ({pre_land.worktree})"
        )
    if raw.get("kind") == "lane" and rev.open_findings:
        if pre_land is not None or (rev.is_pre_land and (record is None or lifecycle.active(record))):
            lines.append(
                "Mark each finding: "
                + review_record.mark_help(label, prog=cmd_prog).replace("<merge>", "<fix-commit>|" + label)
            )
        else:
            lines.append(
                "Mark each finding: "
                + review_record.mark_help(label, prog=cmd_prog)
                + "; the fix round runs in the lane's worktree on a follow-up lane: "
                + f"{cmd_prog} review {label} --fix-lane"
            )
    return lines


def _review_start_env(project: config.Config) -> str | None:
    """Validated `REVIEW_START` env value (`"auto"` or `"manual"`), or None when unset, blank, or invalid."""
    raw = project.env("REVIEW_START")
    if not raw or not raw.strip():
        return None
    try:
        parsed = settings.parse(settings.BY_KEY["review.start"], raw, environment=True)
    except settings.SettingError:
        return None
    return str(parsed)


def review_start_manual(project: config.Config = config.DEFAULT) -> bool:
    """LANEFATHER_REVIEW_START when valid, else `[review] start`, else this machine's `review.start` setting."""
    found = _review_start_env(project)
    if found is not None:
        return found == "manual"
    if project.review_start is not None:
        return project.review_start == "manual"
    saved = settings.value("review.start")
    if saved is not None:
        return saved == "manual"
    return settings.BY_KEY["review.start"].default == "manual"


def review_start_source(project: config.Config = config.DEFAULT) -> str:
    """What made land skip the review, for its message."""
    if _review_start_env(project) == "manual":
        return f"{project.env_names('REVIEW_START')}=manual"
    if project.review_start == "manual":
        return f"{config.CONFIG_NAME} [review] start=manual"
    return "lanefather settings review.start=manual"


def self_argv(project: config.Config = config.DEFAULT) -> list[str]:
    """This lanefather, run again with the same config."""
    path = project.path
    return [sys.executable, "-m", "lanefather", *(("--config", str(path)) if path else ())]


def self_env(**extra: str) -> dict[str, str]:
    package_parent = str(Path(__file__).resolve().parent.parent)
    python_path = os.environ.get("PYTHONPATH")
    return normalize_tmpdir(
        dict(os.environ, PYTHONPATH=package_parent + (os.pathsep + python_path if python_path else ""), **extra)
    )


def spawn_review(
    store: state.Store, label: str, fields: dict[str, Any], argv: list[str], cwd: str
) -> review_record.ReviewRecord:
    """Start `lanefather review ...` detached, with its own log, and record it as running; nobody waits for it."""
    log = store.log_path(f"review-{label}")
    rev = review_record.ReviewRecord.spawn_and_begin(
        store,
        label,
        fields,
        cmd=[*self_argv(store.project), "review", *argv],
        cwd=cwd,
        env=self_env(LANEFATHER_REVIEW_LOG=str(log)),
        log=log,
        effort=reviewer.Reviewer(store.project).effort,
    )
    raw = rev.raw or {}
    journal.ledger(
        f"review-start {label} pid={raw.get('pid')} log={log}",
        kind="review.started",
        **review_about(label, fields),
        details={"pid": raw.get("pid"), "log": str(log)},
        store=store,
    )
    return rev


def _lane_review_fields(record: Record, **extra: Any) -> dict[str, Any]:
    created = state.lane_created_of(record)
    return {
        "kind": "lane",
        "lane": record["id"],
        "ticket": record["ticket"],
        **({"lane_created": created} if created else {}),
        **extra,
    }


def _can_delta_review(record: Record, reviewed_tip: str, landed_tip: str) -> bool:
    """Whether `reviewed_tip..landed_tip` is a valid forward git range for a delta review."""
    if not (review_record.OID_RE.fullmatch(reviewed_tip) and review_record.OID_RE.fullmatch(landed_tip)):
        return False
    common = record.get("common_dir")
    if not isinstance(common, str) or not common or not os.path.isdir(common):
        return False
    main = main_checkout(common)
    return (
        git_ok(main, "cat-file", "-e", reviewed_tip)
        and git_ok(main, "cat-file", "-e", landed_tip)
        and git_ok(main, "merge-base", "--is-ancestor", reviewed_tip, landed_tip)
    )


def spawn_delta_review(
    store: state.Store,
    record: Record,
    reviewed_tip: str,
    landed_tip: str,
) -> review_record.ReviewRecord:
    """Start `lanefather review <id>` detached for a delta review of `reviewed_tip..landed_tip`."""
    lane_id = str(record["id"])
    main = main_checkout(record["common_dir"])
    tree = git(main, "rev-parse", landed_tip + "^{tree}")
    log = store.log_path(f"review-{delta_label(lane_id)}")
    rev = review_record.ReviewRecord.spawn_and_begin_delta(
        store,
        lane_id,
        {},
        base=reviewed_tip,
        tip=landed_tip,
        tree=tree,
        cmd=[*self_argv(store.project), "review", lane_id],
        cwd=main,
        env=self_env(LANEFATHER_REVIEW_LOG=str(log)),
        log=log,
        effort=reviewer.Reviewer(store.project).effort,
        record=record,
    )
    delta_raw = rev.delta_raw or {}
    journal.ledger(
        f"review-start {lane_id} delta {reviewed_tip[:10]}..{landed_tip[:10]} "
        f"pid={delta_raw.get('pid')} log={log}",
        kind="review.started",
        lane=record,
        details={
            "kind": "delta",
            "base": reviewed_tip,
            "tip": landed_tip,
            "pid": delta_raw.get("pid"),
            "log": str(log),
        },
        store=store,
    )
    return rev


def perform_delta_review(
    store: state.Store,
    record: Record,
    reviewed_tip: str,
    landed_tip: str,
    *,
    reviewers: tuple[str, ...] = (),
    force: bool = False,
) -> review_record.ReviewRecord:
    """Review `reviewed_tip..landed_tip` as a delta review stored under `delta` in `<id>.review.json`."""
    lane_id = str(record["id"])
    main = main_checkout(record["common_dir"])
    tree = git(main, "rev-parse", landed_tip + "^{tree}")
    resolved = scope.resolve(record, reviewed_tip, store.project)
    subject = (
        f"Delta review of lane {lane_id} ({reviewed_tip[:10]}..{landed_tip[:10]}): "
        "review only the post-review commits added after the earlier review.\n\n"
        + scope.prompt_text(resolved)
    )
    runner = reviewer.Reviewer(store.project)
    pid = os.getpid()
    pid_start = review_record.process_start(pid)
    review_record.ReviewRecord.begin_delta(
        store,
        lane_id,
        {
            "scope": [scope.receipt_entry(entry) for entry in resolved],
            "scope_complete": scope.complete(resolved),
        },
        base=reviewed_tip,
        tip=landed_tip,
        tree=tree,
        pid=pid,
        pid_start=pid_start,
        log=store.project.env("REVIEW_LOG"),
        effort=runner.effort,
        force=force,
        record=record,
    )
    reviews = store.reviews_dir
    reviews.mkdir(parents=True, exist_ok=True)
    output, log = reviews / f"{lane_id}.delta.md", reviews / f"{lane_id}.delta.log"
    log.write_text("")
    clock = time.monotonic()
    evidence: dict[str, Any] = {}
    error_text: str | None = None
    try:
        d_label = delta_label(lane_id)
        with terminable(), worktrees.review_checkout(store, main, d_label, landed_tip) as checkout:
            standards = coding_standards(main, landed_tip, store.project)
            answer = runner.run(
                d_label,
                checkout,
                reviewer.Request(
                    standards,
                    subject,
                    reviewed_tip,
                    landed_tip,
                    reviewers,
                ),
                output,
                log,
            )
            evidence.update(answer.evidence)
            if answer.error is not None:
                raise LaneError(answer.error)
    except review_record.StaleReviewRunError:
        raise
    except Exception as error:
        error_text = str(error)

    seconds = round(time.monotonic() - clock, 1)
    finished_at = journal.now()
    if error_text is None:
        outcome_status = "finished"
        completed = review_record.ReviewRecord.finish_delta(
            store,
            lane_id,
            {**evidence, "output": str(output), "seconds": seconds, "finished": finished_at},
            owner_pid=pid,
            owner_start=pid_start,
            finished=finished_at,
            record=record,
        )
        finished_delta_raw = completed.delta_raw or {}
        delta_reviewer = finished_delta_raw.get("reviewer")
        friction.log_review_findings(
            review_record.extract_findings(finished_delta_raw),
            label=delta_label(lane_id),
            tip=landed_tip,
            main=main,
            reviewer_name=delta_reviewer if isinstance(delta_reviewer, str) else None,
            store=store,
        )
    else:
        outcome_status = "failed"
        completed = review_record.ReviewRecord.fail_delta(
            store,
            lane_id,
            error_text,
            extra={**evidence, "output": str(output), "seconds": seconds, "finished": finished_at},
            owner_pid=pid,
            owner_start=pid_start,
            finished=finished_at,
            record=record,
        )
    delta_raw = completed.delta_raw or {}
    delta_findings = review_record.extract_findings(delta_raw)
    counts = " ".join(
        f"{s.lower()}={sum(1 for f in delta_findings if f.get('severity') == s)}" for s in SEVERITIES
    )
    raw_delta_seconds = delta_raw.get("seconds")
    delta_seconds = (
        float(raw_delta_seconds)
        if isinstance(raw_delta_seconds, (int, float)) and not isinstance(raw_delta_seconds, bool)
        else seconds
    )
    journal.ledger(
        f"review {lane_id} delta {outcome_status} reviewer={delta_raw.get('reviewer', '-')} "
        f"model={delta_raw.get('model', '-')} effort={delta_raw.get('effort', '-')} "
        f"seconds={delta_seconds:.0f} findings={len(delta_findings)} {counts}"
        + (f" fallback: {delta_raw['fallback']}" if delta_raw.get("fallback") else ""),
        kind="review.finished",
        level="info" if outcome_status == "finished" else "warn",
        lane=record,
        details={
            "kind": "delta",
            "base": reviewed_tip,
            "tip": landed_tip,
            "status": outcome_status,
            "reviewer": delta_raw.get("reviewer"),
            "provider": delta_raw.get("provider"),
            "cli": delta_raw.get("cli"),
            "model": delta_raw.get("model"),
            "effort": delta_raw.get("effort"),
            "options": delta_raw.get("options"),
            "seconds": delta_seconds,
            "findings": len(delta_findings),
            "severities": {
                s.lower(): sum(1 for f in delta_findings if f.get("severity") == s) for s in SEVERITIES
            },
            "fallback": delta_raw.get("fallback"),
            "error": delta_raw.get("error"),
        },
        store=store,
    )
    return completed


def start_lane_review(store: state.Store, record: Record, *, force_fresh: bool = False) -> str:
    """At land: an exempt receipt, a delta review when the prior review is stale, or the review in the background.
    The line land prints."""
    lane_id = record["id"]
    rev = review_record.ReviewRecord.load(store, lane_id, record=record)
    verdict = rev.verdict
    needs_double = _effective_lane_review_class(record, store) == "double"
    insufficient_double = (
        needs_double
        and rev.has_finished_receipt
        and review_class.double_review_problem(rev.raw, label=lane_id, prog=store.prog) is not None
    )
    if not insufficient_double and isinstance(verdict, review_record.Stale):
        if _can_delta_review(record, verdict.reviewed_tip, verdict.landed_tip):
            if isinstance(verdict.delta, review_record.Running):
                return f"delta review kept: {rev.summary()[1]}"
            if review_start_manual(store.project):
                return (
                    f"delta review not started ({review_start_source(store.project)}): "
                    f"run {store.prog} review {lane_id} or "
                    f"{store.prog} review {lane_id} --record <file> --reviewer <alias>"
                )
            started = spawn_delta_review(store, record, verdict.reviewed_tip, verdict.landed_tip)
            delta_raw = started.delta_raw or {}
            return (
                f"delta review started in the background "
                f"(pid {delta_raw.get('pid')}, log {delta_raw.get('log')})"
            )
        if not force_fresh:
            return (
                f"review stale (cannot delta): run {store.prog} review {lane_id} --force-reason <why>"
            )
    if (
        (insufficient_double and rev.exists and not isinstance(verdict, review_record.Exempt))
        or (force_fresh and rev.exists and not isinstance(verdict, (review_record.Exempt, review_record.Unmarked)))
    ):
        review_record.ReviewRecord.clear_stale(store, lane_id, lane_created=state.lane_created_of(record))
        rev = review_record.ReviewRecord.load(store, lane_id, record=record)
        verdict = rev.verdict
    if isinstance(
        verdict,
        (
            review_record.Running,
            review_record.Exempt,
            review_record.PartialPanel,
            review_record.Unmarked,
            review_record.Complete,
        ),
    ):
        raw = rev.raw or {}
        kept_status = (
            "running"
            if isinstance(verdict, review_record.Running)
            else "exempt"
            if isinstance(verdict, review_record.Exempt)
            else "finished"
        )
        # Reviewed before landing (onto dev or main), or by hand: one review per lane, kept as it is.
        journal.ledger(
            f"review {lane_id} kept at land: {kept_status} since {raw.get('started') or raw.get('finished')}",
            kind="review.kept",
            lane=record,
            details={"status": kept_status, "since": raw.get("started") or raw.get("finished")},
            store=store,
        )
        return f"review kept: {rev.summary()[1]}"
    exempt = review_exemption(record, store)
    if exempt:
        raw_landed: Any = record.get("landed")
        landed_info = cast(dict[str, Any], raw_landed) if isinstance(raw_landed, dict) else {}
        eff_cls = landed_info.get("review_class")
        eff_why = landed_info.get("review_class_reason")
        extra_fields: dict[str, Any] = {}
        if isinstance(eff_cls, str) and eff_cls in review_class.CLASS_RANK:
            extra_fields["review_class"] = eff_cls
        if isinstance(eff_why, str) and eff_why:
            extra_fields["review_reason"] = eff_why
        review_record.ReviewRecord.exempt(
            store,
            lane_id,
            exempt,
            fields=_lane_review_fields(record, **extra_fields),
        )
        journal.ledger(
            f"review {lane_id} exempt: {exempt}",
            kind="review.exempted",
            lane=record,
            details={"exempt": exempt},
            store=store,
        )
        return f"review exempt: {exempt}"
    if review_start_manual(store.project):
        return f"review not started ({review_start_source(store.project)}): run {store.prog} review {lane_id}"
    started = spawn_review(
        store,
        lane_id,
        _lane_review_fields(record),
        [lane_id],
        main_checkout(record["common_dir"]),
    )
    started_raw = started.raw or {}
    return f"review started in the background (pid {started_raw.get('pid')}, log {started_raw.get('log')})"


def _audit_review_override(
    store: state.Store,
    record: Record | None,
    force_reason: str | None,
    reasons: list[str] | None = None,
) -> None:
    journal.override("review", record, force_reason, reasons or ["reviewed again"], audited=False, store=store)


def _effective_lane_review_class(record: Record, store: state.Store | None = None) -> str | None:
    raw_landed: Any = record.get("landed")
    if isinstance(raw_landed, dict):
        cls = cast(dict[str, Any], raw_landed).get("review_class")
        if isinstance(cls, str) and cls in review_class.CLASS_RANK:
            return cls
    declared = review_class.declared_class(record)
    if store is not None and lifecycle.active(record):
        try:
            tip, base = review_range(record)
            main = main_checkout(record["common_dir"])
            if tip != base:
                stats = review_class.diff_stats(main, base, tip)
                req = review_class.required_class(
                    stats.paths, lines=stats.lines, files=stats.files,
                    binary_files=stats.binary_files, project=store.project, root=main,
                )
                if declared is None:
                    return "full" if req.min_class == "evidence" else req.min_class
                return (
                    declared
                    if review_class.CLASS_RANK[declared] >= review_class.CLASS_RANK[req.min_class]
                    else req.min_class
                )
        except (LaneError, KeyError):
            pass
    return declared


RECORD_VERDICTS = ("approve", "changes_requested")
# A reviewer name lanefather does not know becomes part of a file name (`<label>.<reviewer>.md` in a panel).
EXTERNAL_REVIEWER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}")
MAX_REF = 500
MAX_NOTE = 4000


@dataclasses.dataclass(frozen=True)
class RecordedVerdict:
    """`review --record`'s `--verdict`, `--ref` and `--note` (fathers#256): what a delegated reviewer concluded and
    where its review lives."""

    verdict: str | None = None
    ref: str | None = None
    note: str | None = None

    def fields(self) -> dict[str, str]:
        return {key: value for key, value in (("verdict", self.verdict), ("ref", self.ref), ("note", self.note))
                if value is not None}


def recorded_verdict(args: Any) -> RecordedVerdict:
    """The verdict flags of `args`, validated: a single-line `--ref`, a non-blank `--note`, and `--note` for
    `changes_requested` without a report file, since that note becomes the finding to mark."""
    verdict: str | None = getattr(args, "verdict", None)
    raw_ref: str | None = getattr(args, "ref", None)
    raw_note: str | None = getattr(args, "note", None)
    if verdict is not None and verdict not in RECORD_VERDICTS:
        raise LaneUsageError(f"--verdict {verdict!r}: use {' or '.join(RECORD_VERDICTS)}")
    ref = raw_ref.strip() if raw_ref is not None else None
    if ref is not None and (not ref or len(ref) > MAX_REF or any(not c.isprintable() for c in ref)):
        raise LaneUsageError(f"--ref: give one printable line of at most {MAX_REF} characters (a URL or thread link)")
    note = raw_note.strip() if raw_note is not None else None
    if note is not None and (not note or len(note) > MAX_NOTE):
        raise LaneUsageError(f"--note: give a non-blank summary of at most {MAX_NOTE} characters")
    if note is not None and any(not c.isprintable() for c in note.splitlines()[0]):
        raise LaneUsageError("--note: first line must contain only printable characters")
    record_file: Any = getattr(args, "record", None)
    if record_file is True and verdict is None:
        raise LaneUsageError("--record without a report FILE requires --verdict approve|changes_requested")
    if record_file is True and verdict == "changes_requested" and note is None:
        raise LaneUsageError(
            "--verdict changes_requested without a report FILE requires --note <the requested changes>"
        )
    return RecordedVerdict(verdict, ref, note)


def _external_meta(alias: str, project: config.Config) -> dict[str, Any]:
    cleaned_alias = alias.strip()
    if not cleaned_alias or cleaned_alias.lower() == "both":
        raise LaneUsageError("--record requires a concrete --reviewer <alias> (not blank or 'both')")
    resolved = reviewer.resolve_reviewer(cleaned_alias, project)
    if resolved is not None:
        return {
            "reviewer": resolved.alias,
            "model": resolved.id,
            "effort": resolved.effort,
            "provider": resolved.provider,
            "cli": resolved.cli,
            "options": resolved.options,
        }
    if not EXTERNAL_REVIEWER.fullmatch(cleaned_alias):
        raise LaneUsageError(
            f"--reviewer {cleaned_alias!r}: an external reviewer's name is letters, digits and . _ + - "
            "(at most 64), such as claude-fable-5-2"
        )
    return {
        "reviewer": cleaned_alias,
        "model": cleaned_alias,
        "effort": "external",
        "provider": None,
        "cli": "external",
        "options": None,
    }


def _verdict_report(given: RecordedVerdict, meta: dict[str, Any], *, tip: str, tree: str
                    ) -> tuple[str, list[dict[str, Any]]]:
    """The report of a verdict recorded without a file: `approve` has no findings; `changes_requested` has one P1
    finding, the note, which holds the gate until it is marked fixed or rejected like any other finding."""
    findings: list[dict[str, Any]] = []
    if given.verdict == "changes_requested":
        note = given.note or ""
        title = note.splitlines()[0].strip()[:300] if note else "changes requested"
        detail = note + (f"\n\nReview: {given.ref}" if given.ref else "")
        findings.append({"n": 1, "severity": "P1", "category": None, "package": None, "file": None, "line": None,
                         "title": title, "detail": detail[:4000], "mark": None})
    lines = [f"Review recorded from {meta['reviewer']}: {given.verdict}.", ""]
    if given.ref:
        lines += [f"Review: {given.ref}", ""]
    if given.note:
        lines += [given.note, ""]
    block = {"tip": tip, "tree": tree, "verdict": given.verdict,
             "findings": [{k: f[k] for k in ("severity", "title", "detail")} for f in findings]}
    text = "\n".join([*lines, "```json", json.dumps(block, indent=2), "```", ""])
    return text, findings


def _read_external_report(
    report_path: str | bool, alias: str, project: config.Config, *, expected_tip: str = "", expected_tree: str = "",
    given: RecordedVerdict | None = None,
) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
    given = given or RecordedVerdict()
    meta = _external_meta(alias, project)
    if report_path is True or not report_path:
        if given.verdict is None:
            raise LaneUsageError("--record without a report FILE requires --verdict approve|changes_requested")
        text, findings = _verdict_report(given, meta, tip=expected_tip, tree=expected_tree)
        return text, findings, meta
    if report_path == "-":
        try:
            text = sys.stdin.read()
        except (OSError, UnicodeDecodeError) as error:
            raise LaneError(f"--record -: could not read UTF-8 report from stdin ({error})") from None
        if not text.strip():
            raise LaneError("--record -: report from stdin is empty")
    else:
        path = Path(report_path)
        if not path.is_file():
            raise LaneError(f"--record {report_path}: file does not exist")
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            raise LaneError(f"--record {report_path}: could not read UTF-8 report ({error})") from None
        if not text.strip():
            raise LaneError(f"--record {report_path}: report file is empty")
    findings = reviewer.parse_findings(text, strict=True)
    report_tip, report_tree = reviewer.parse_report_metadata(text)
    if report_tip and expected_tip and not expected_tip.startswith(report_tip) and report_tip != expected_tip:
        raise LaneError(
            f"--record {report_path}: report tip {report_tip[:10]} does not match target commit {expected_tip[:10]}"
        )
    if report_tree and expected_tree and not expected_tree.startswith(report_tree) and report_tree != expected_tree:
        raise LaneError(
            f"--record {report_path}: report tree {report_tree[:10]} does not match target tree {expected_tree[:10]}"
        )
    blocking = [f for f in findings if review_class.blocks_gate(f["severity"], project.review_blocks)]
    if given.verdict == "approve" and blocking:
        raise LaneError(f"--verdict approve: {report_path} has {len(blocking)} blocking finding(s) "
                        f"({', '.join('#' + str(f['n']) for f in blocking)}); record it without --verdict, or "
                        "--verdict changes_requested")
    if given.verdict == "changes_requested" and not findings:
        raise LaneError(f"--verdict changes_requested: {report_path} has no findings to mark")
    return text, findings, meta


def _parse_lanes_option(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    return list(dict.fromkeys(
        name
        for value in cast(list[Any], raw)
        if isinstance(value, str)
        for name in value.replace(",", " ").split()
        if name
    ))


def _record_external_review(
    store: state.Store,
    label: str,
    fields: dict[str, Any],
    *,
    base: str,
    tip: str,
    tree: str,
    report_path: str | bool,
    alias: str,
    force: bool = False,
    merge_panel: bool = False,
    given: RecordedVerdict | None = None,
    record: Record | None = None,
    main: str | None = None,
) -> review_record.ReviewRecord:
    given = given or RecordedVerdict()
    text, findings, meta = _read_external_report(
        report_path, alias, store.project, expected_tip=tip, expected_tree=tree, given=given,
    )
    source_file = (
        str(Path(report_path).resolve())
        if isinstance(report_path, str) and report_path and report_path != "-"
        else None
    )
    reviews = store.reviews_dir
    reviews.mkdir(parents=True, exist_ok=True)
    output_name = f"{label}.{meta['reviewer']}.md" if merge_panel else f"{label}.md"
    output = reviews / output_name
    output.write_text(text, encoding="utf-8")
    finished_at = journal.now()
    payload: dict[str, Any] = {
        **fields,
        **meta,
        "base": base,
        "tip": tip,
        "tree": tree,
        "output": str(output),
        "source_file": source_file,
        **given.fields(),
        "findings": findings,
        "seconds": 0.0,
        "fallback": None,
        "finished": finished_at,
    }
    completed = review_record.ReviewRecord.record_external(
        store, label, payload, force=force, merge_panel=merge_panel, finished=finished_at, record=record,
    )
    meta_reviewer = meta.get("reviewer")
    friction.log_review_findings(
        findings,
        label=label,
        tip=tip,
        main=main,
        reviewer_name=meta_reviewer if isinstance(meta_reviewer, str) else None,
        store=store,
    )
    raw = completed.raw or {}
    counts = " ".join(f"{s.lower()}={sum(1 for f in findings if f['severity'] == s)}" for s in SEVERITIES)
    journal.ledger(
        f"review {label} finished reviewer={raw.get('reviewer', '-')} "
        f"model={raw.get('model', '-')} effort={raw.get('effort', '-')} "
        f"left=- seconds=0 findings={len(findings)} {counts} (recorded)",
        kind="review.finished",
        level="info",
        **review_about(label, fields),
        details={
            "status": "finished",
            "recorded": True,
            "source_file": payload["source_file"],
            **given.fields(),
            "reviewer": raw.get("reviewer"),
            "provider": raw.get("provider"),
            "cli": raw.get("cli"),
            "model": raw.get("model"),
            "effort": raw.get("effort"),
            "options": raw.get("options"),
            "seconds": 0.0,
            "findings": len(findings),
            "severities": {s.lower(): sum(1 for f in findings if f["severity"] == s) for s in SEVERITIES},
            "fallback": None,
            "error": None,
        },
        store=store,
    )
    return completed


def _record_external_delta_review(
    store: state.Store,
    record: Record,
    *,
    reviewed_tip: str,
    landed_tip: str,
    report_path: str | bool,
    alias: str,
    given: RecordedVerdict | None = None,
) -> review_record.ReviewRecord:
    lane_id = str(record["id"])
    main = main_checkout(record["common_dir"])
    tree = git(main, "rev-parse", landed_tip + "^{tree}")
    given = given or RecordedVerdict()
    text, findings, meta = _read_external_report(
        report_path, alias, store.project, expected_tip=landed_tip, expected_tree=tree, given=given,
    )
    source_file = (
        str(Path(report_path).resolve())
        if isinstance(report_path, str) and report_path and report_path != "-"
        else None
    )
    reviews = store.reviews_dir
    reviews.mkdir(parents=True, exist_ok=True)
    output = reviews / f"{lane_id}.delta.md"
    output.write_text(text, encoding="utf-8")
    finished_at = journal.now()
    payload: dict[str, Any] = {
        **meta,
        "output": str(output),
        "source_file": source_file,
        **given.fields(),
        "findings": findings,
        "seconds": 0.0,
        "fallback": None,
        "finished": finished_at,
    }
    completed = review_record.ReviewRecord.record_external_delta(
        store,
        lane_id,
        payload,
        base=reviewed_tip,
        tip=landed_tip,
        tree=tree,
        finished=finished_at,
        record=record,
    )
    delta_raw = completed.delta_raw or {}
    delta_findings = review_record.extract_findings(delta_raw)
    meta_reviewer = meta.get("reviewer")
    friction.log_review_findings(
        delta_findings,
        label=delta_label(lane_id),
        tip=landed_tip,
        main=main,
        reviewer_name=meta_reviewer if isinstance(meta_reviewer, str) else None,
        store=store,
    )
    counts = " ".join(
        f"{s.lower()}={sum(1 for f in delta_findings if f.get('severity') == s)}" for s in SEVERITIES
    )
    journal.ledger(
        f"review {lane_id} delta finished reviewer={delta_raw.get('reviewer', '-')} "
        f"model={delta_raw.get('model', '-')} effort={delta_raw.get('effort', '-')} "
        f"seconds=0 findings={len(delta_findings)} {counts} (recorded)",
        kind="review.finished",
        level="info",
        lane=record,
        details={
            "kind": "delta",
            "base": reviewed_tip,
            "tip": landed_tip,
            "status": "finished",
            "recorded": True,
            "source_file": payload["source_file"],
            **given.fields(),
            "reviewer": delta_raw.get("reviewer"),
            "provider": delta_raw.get("provider"),
            "cli": delta_raw.get("cli"),
            "model": delta_raw.get("model"),
            "effort": delta_raw.get("effort"),
            "options": delta_raw.get("options"),
            "seconds": 0.0,
            "findings": len(delta_findings),
            "severities": {
                s.lower(): sum(1 for f in delta_findings if f.get("severity") == s) for s in SEVERITIES
            },
            "fallback": None,
            "error": None,
        },
        store=store,
    )
    return completed


def _report_audit_findings(
    store: state.Store,
    record: Record,
    completed: review_record.ReviewRecord,
    cls: str,
    reason: str,
) -> list[dict[str, Any]]:
    severe = [f for f in completed.findings if f.get("severity") in review_class.AUDIT_SEVERITIES]
    if not severe:
        return []
    lane_id = str(record["id"])
    for finding in severe:
        print(
            f"Audit alert: lane {lane_id} (allowed through by review class {cls!r}: {reason}) "
            f"has {finding['severity']} finding #{finding['n']}: {finding.get('title', '')}",
            file=sys.stderr,
        )
    journal.ledger(
        f"audit-alert {lane_id} class={cls} findings={len(severe)}",
        kind="review.audit_alert",
        level="warn",
        lane=record,
        details={
            "lane": lane_id,
            "review_class": cls,
            "review_reason": reason,
            "findings": [
                {"n": f.get("n"), "severity": f.get("severity"), "title": f.get("title")}
                for f in severe
            ],
        },
        store=store,
    )
    return severe


def audit_lane(args: Any, store: state.Store) -> int:
    """Non-blocking post-hoc audit review of a `none` or `evidence` lane (fathers#252)."""
    record = store.load(args.id)
    raw_landed: Any = record.get("landed")
    landed_info = cast(dict[str, Any], raw_landed) if isinstance(raw_landed, dict) else {}
    if not lifecycle.landed(record) or record.get("dropped") or not landed_info.get("merge"):
        raise LaneError(f"audit refused: lane {args.id} is not landed")
    label = review_class.audit_label(args.id)
    existing = review_record.ReviewRecord.load(store, label, record=record)
    verdict = existing.verdict
    elsewhere = isinstance(verdict, review_record.Running) and verdict.pid != os.getpid()
    already_finished = isinstance(verdict, (review_record.Unmarked, review_record.Complete, review_record.PartialPanel))
    if (already_finished or elsewhere) and not args.force_reason:
        print("\n".join(review_lines(existing, record=record, prog=store.prog)))
        return 1 if isinstance(verdict, review_record.PartialPanel) else 0
    if already_finished:
        _audit_review_override(store, record, args.force_reason)
    raw_cls = landed_info.get("review_class")
    cls = raw_cls if isinstance(raw_cls, str) and raw_cls in review_class.CLASS_RANK else (
        review_class.declared_class(record) or "none"
    )
    raw_why = landed_info.get("review_class_reason")
    reason = raw_why if isinstance(raw_why, str) and raw_why else (
        review_class.evidence_summary(record) if cls == "evidence" else "no review required"
    )
    tip, base = review_range(record)
    main = main_checkout(record["common_dir"])
    fields: dict[str, Any] = {
        "kind": "audit",
        "lane": args.id,
        "ticket": record["ticket"],
        "review_class": cls,
        "review_reason": reason,
        **({"lane_created": state.lane_created_of(record)} if state.lane_created_of(record) else {}),
    }
    record_file = getattr(args, "record", None)
    if record_file:
        alias = getattr(args, "reviewer", None)
        if not alias:
            raise LaneUsageError("--record requires --reviewer <alias>")
        tree = git(main, "rev-parse", tip + "^{tree}")
        completed = _record_external_review(
            store, label, fields, base=base, tip=tip, tree=tree,
            report_path=record_file, alias=alias, force=bool(args.force_reason), given=recorded_verdict(args),
            main=main,
        )
    else:
        resolved = scope.resolve(record, base, store.project)
        completed = perform_review(
            store, label, fields, main, base, tip, scope.prompt_text(resolved),
            reviewers=asked_reviewers(args, store.project),
            force=bool(args.force_reason),
        )
    print("\n".join(review_lines(completed, record=record, prog=store.prog)))
    if completed.has_finished_receipt:
        _report_audit_findings(store, record, completed, cls, reason)
        return 0
    return 1


def start_audit_reviews(store: state.Store, cwd: str, exempt_lanes: Sequence[dict[str, Any]]) -> list[str]:
    """Deterministically pick 1-in-N `none`/`evidence` lanes for non-blocking post-hoc audit at promote."""
    if not store.project.review_classes.has_rules():
        return []
    every = store.project.review_classes.audit_every
    if every <= 0 or not exempt_lanes:
        return []
    messages: list[str] = []
    for entry in exempt_lanes:
        lane_id = str(entry.get("lane") or "")
        merge_sha = str(entry.get("merge") or "")
        cls = str(entry.get("review_class") or "none")
        reason = str(entry.get("reason") or "")
        if not lane_id or not merge_sha or not review_class.should_audit(lane_id, merge_sha, every):
            continue
        try:
            record = state.read_json(store.record_path(lane_id))
            if record is None:
                continue
            label = review_class.audit_label(lane_id)
            existing = review_record.ReviewRecord.load(store, label, record=record)
            if isinstance(
                existing.verdict,
                (review_record.Running, review_record.Unmarked, review_record.Complete, review_record.PartialPanel),
            ):
                continue
            if review_start_manual(store.project):
                messages.append(
                    f"audit sample (1 in {every}): lane {lane_id} (class={cls}) not started "
                    f"({review_start_source(store.project)}): run {store.prog} review {lane_id} --audit"
                )
                continue
            fields: dict[str, Any] = {
                "kind": "audit",
                "lane": lane_id,
                "ticket": record["ticket"],
                "review_class": cls,
                "review_reason": reason,
                **({"lane_created": state.lane_created_of(record)} if state.lane_created_of(record) else {}),
            }
            started = spawn_review(store, label, fields, [lane_id, "--audit"], cwd)
            started_raw = started.raw or {}
            messages.append(
                f"audit sample (1 in {every}): lane {lane_id} (class={cls}) review started in background "
                f"(pid {started_raw.get('pid')}, log {started_raw.get('log')})"
            )
        except (OSError, LaneError) as exc:
            print(f"lane: warning: audit sample for {lane_id} failed to start: {exc}", file=sys.stderr)
    return messages


def _check_active_worktree_for_review(record: Record, lane_id: str) -> None:
    worktree = record.get("worktree")
    if not isinstance(worktree, str) or not worktree or not os.path.isdir(worktree):
        raise LaneError(f"review refused: lane {lane_id} has no existing worktree ({worktree or 'none'})")
    checked_out = current_branch(worktree)
    if checked_out != record["branch"]:
        raise LaneError(
            f"review refused: {worktree} is on {checked_out or 'detached HEAD'}, not {record['branch']}"
        )
    if dirty(worktree):
        raise LaneError(f"review refused: {worktree} has uncommitted changes; commit them before reviewing")


def record_lane_review(args: Any, store: state.Store) -> int:
    """`lanefather review <id> --record [<report file>] --reviewer <alias> [--verdict ...]` (fathers#252,
    fathers#256). Bound to the lane's tip and tree like a review lanefather ran: a later commit makes it stale."""
    alias = getattr(args, "reviewer", None)
    if not alias or not str(alias).strip():
        raise LaneUsageError("--record requires --reviewer <alias>")
    _external_meta(str(alias), store.project)
    given = recorded_verdict(args)
    record = store.load(args.id)
    if lifecycle.planned(record):
        raise LaneError(f"review refused: lane {args.id} is planned; create its worktree and commit changes first")
    is_pre_land = lifecycle.active(record)
    if is_pre_land:
        _check_active_worktree_for_review(record, args.id)
    existing = review_record.ReviewRecord.load(store, args.id, record=record)
    verdict = existing.verdict
    elsewhere = isinstance(verdict, review_record.Running) and verdict.pid != os.getpid()
    already_finished = isinstance(verdict, (review_record.Unmarked, review_record.Complete))
    incomplete_panel = isinstance(verdict, review_record.PartialPanel)
    eff_cls = _effective_lane_review_class(record, store)
    needs_report_file = eff_cls in ("full", "double") or (
        eff_cls is None and review_exemption(record, store) is None
    )
    fileless_override = False
    if args.record is True and needs_report_file:
        if not args.force_reason:
            cls_label = eff_cls or "full"
            raise LaneError(
                f"review refused: review class {cls_label!r} requires --record <report-file> with a fenced JSON "
                f"findings block (pass --force-reason <why> to record a verdict without a report file)"
            )
        fileless_override = True
    resolved_model = reviewer.resolve_reviewer(str(alias).strip(), store.project)
    new_reviewer_name = resolved_model.alias if resolved_model is not None else str(alias).strip()
    existing_reviewers = review_class.distinct_finished_reviewers(existing.raw)
    merge_panel = (
        eff_cls == "double"
        and already_finished
        and not existing.is_recovered
        and len(existing_reviewers) < 2
        and new_reviewer_name not in existing_reviewers
        and (not args.force_reason or fileless_override)
    )
    has_existing = (
        already_finished
        or incomplete_panel
        or isinstance(verdict, review_record.Exempt)
        or elsewhere
    )
    if isinstance(verdict, review_record.Stale) and not args.force_reason:
        if lifecycle.landed(record) and _can_delta_review(record, verdict.reviewed_tip, verdict.landed_tip):
            if isinstance(verdict.delta, review_record.Running) and verdict.delta.pid != os.getpid():
                raise LaneError(
                    f"review refused: delta review for lane {args.id} is already running (pid {verdict.delta.pid})"
                )
            completed = _record_external_delta_review(
                store,
                record,
                reviewed_tip=verdict.reviewed_tip,
                landed_tip=verdict.landed_tip,
                report_path=args.record,
                alias=str(alias),
                given=given,
            )
            print("\n".join(review_lines(completed, record=record, prog=store.prog)))
            double_ok = (
                eff_cls != "double"
                or review_class.double_review_problem(completed.raw, label=args.id, prog=store.prog) is None
            )
            if completed.allows_promote and double_ok:
                done.settle_lane(store, args.id, mode=postmerge.CompletionMode.AUTO_AFTER_REVIEW)
            return 0
        # The same rule as a review lanefather ran (fathers#256): replacing a review of an older tip is logged.
        raise LaneError(f"review refused: lane {args.id}'s {existing.summary(prog=store.prog)[1]}; record the review "
                        f"of the current tip with {store.prog} review {args.id} --record ... --force-reason <why>")
    if has_existing and not args.force_reason and not merge_panel:
        print("\n".join(review_lines(existing, record=record, prog=store.prog)))
        if existing.is_recovered:
            print(
                f"Lane {args.id} has recovered historical review evidence "
                "(--force-reason replaces it with a recorded review, logged)"
            )
            return 0
        if already_finished:
            print(f"Lane {args.id} is already reviewed: one review per lane (--force-reason reviews again, logged)")
        return 1 if incomplete_panel else 0
    main = main_checkout(record["common_dir"])
    tip, base = review_range(record)
    if is_pre_land and tip == base:
        raise LaneError(f"review refused: lane {args.id} has no commits beyond {record['base']}")
    override_reasons: list[str] = []
    if (
        already_finished
        or incomplete_panel
        or isinstance(verdict, review_record.Stale)
    ) and not merge_panel:
        override_reasons.append("reviewed again")
    if fileless_override:
        override_reasons.append(f"fileless --record on {eff_cls or 'full'} lane")
    if override_reasons:
        _audit_review_override(store, record, args.force_reason, reasons=override_reasons)
    tree = git(main, "rev-parse", tip + "^{tree}")
    fields = _lane_review_fields(record, **({"pre_land": True} if is_pre_land else {}))
    completed = _record_external_review(
        store,
        args.id,
        fields,
        base=base,
        tip=tip,
        tree=tree,
        report_path=args.record,
        alias=alias,
        force=bool(args.force_reason) and not merge_panel,
        merge_panel=merge_panel,
        given=given,
        record=record,
        main=main,
    )
    if record.get("pre_land_fix"):
        record = store.update(args.id, lambda latest: latest.pop("pre_land_fix", None) is not None)
    print("\n".join(review_lines(completed, record=record, prog=store.prog)))
    double_ok = (
        eff_cls != "double"
        or review_class.double_review_problem(completed.raw, label=args.id, prog=store.prog) is None
    )
    if completed.allows_promote and double_ok:
        done.settle_lane(store, args.id, mode=postmerge.CompletionMode.AUTO_AFTER_REVIEW)
    return 0


def _review_json_payload(
    lane_id: str,
    rev: review_record.ReviewRecord,
    *,
    prog: str = "lanefather",
    exempt_reason: str | None = None,
) -> dict[str, Any]:
    """Version-1 JSON summary for `lanefather review <id> [--show] --json`."""
    raw = rev.raw or {}
    verdict = rev.verdict
    _status_word, summary_text = rev.summary(prog=prog)
    verdict_name = type(verdict).__name__.lower()
    allows_promote = rev.allows_promote
    if isinstance(verdict, review_record.Absent):
        if exempt_reason:
            status = "exempt"
            verdict_name = "exempt"
            summary_text = f"exempt ({exempt_reason})"
            allows_promote = True
        else:
            status = "none"
    elif isinstance(verdict, review_record.Exempt):
        status = "exempt"
    elif isinstance(verdict, review_record.Running):
        status = "running"
    elif isinstance(verdict, review_record.Died):
        status = "died"
    elif isinstance(verdict, review_record.Failed):
        status = "failed"
    elif isinstance(verdict, review_record.PartialEvidence):
        status = "partial_evidence"
    elif isinstance(verdict, review_record.PartialPanel):
        status = "partial_panel"
    elif isinstance(verdict, review_record.Stale):
        status = "stale"
    else:
        status = "finished"
    payload: dict[str, Any] = {
        "v": 1,
        "lane": lane_id,
        "status": status,
        "verdict": verdict_name,
        "summary": summary_text,
        "allows_promote": allows_promote,
        "findings": list(rev.findings),
    }
    for key in ("model", "reviewer", "output"):
        value = raw.get(key)
        if isinstance(value, str) and value:
            payload[key] = value
    return payload


def show_review(args: Any, store: state.Store) -> int:
    """`lanefather review <id> --show [--json]`: read-only display of existing review; never launches a run."""
    as_json = getattr(args, "json", False) is True
    record = store.load(args.id)
    existing = review_record.ReviewRecord.load(store, args.id, record=record)
    if as_json:
        exempt = review_exemption(record, store) if isinstance(existing.verdict, review_record.Absent) else None
        print(json.dumps(_review_json_payload(args.id, existing, prog=store.prog, exempt_reason=exempt)))
        return 0
    if isinstance(existing.verdict, review_record.Absent):
        exempt = review_exemption(record, store)
        if exempt:
            print(f"Review of {args.id}: exempt ({exempt})")
        else:
            print(f"Review of {args.id}: none (run {store.prog} review {args.id} to start one)")
        return 0
    print("\n".join(review_lines(existing, record=record, prog=store.prog)))
    return 0


def review_lane(args: Any, store: state.Store) -> int:
    as_json = getattr(args, "json", False) is True
    record = store.load(args.id)
    existing = review_record.ReviewRecord.load(store, args.id, record=record)
    verdict = existing.verdict
    if isinstance(verdict, review_record.Stale):
        if lifecycle.landed(record):
            delta_elsewhere = (
                isinstance(verdict.delta, review_record.Running) and verdict.delta.pid != os.getpid()
            )
            if delta_elsewhere and not args.force_reason:
                if as_json:
                    print(json.dumps(_review_json_payload(args.id, existing, prog=store.prog)))
                else:
                    print("\n".join(review_lines(existing, record=record, prog=store.prog)))
                return 0
            if not args.force_reason:
                if not _can_delta_review(record, verdict.reviewed_tip, verdict.landed_tip):
                    raise LaneError(
                        f"review refused: lane {args.id}'s reviewed commit {verdict.reviewed_tip[:10]} is not an "
                        f"ancestor of landed tip {verdict.landed_tip[:10]}; run {store.prog} review {args.id} "
                        "--force-reason <why> to review the whole lane again"
                    )
                with state.quiet_stdout() if as_json else contextlib.nullcontext():
                    completed = perform_delta_review(
                        store,
                        record,
                        verdict.reviewed_tip,
                        verdict.landed_tip,
                        reviewers=asked_reviewers(args, store.project),
                    )
                if as_json:
                    print(json.dumps(_review_json_payload(args.id, completed, prog=store.prog)))
                else:
                    print("\n".join(review_lines(completed, record=record, prog=store.prog)))
                if isinstance(completed.verdict, review_record.PartialPanel):
                    if not as_json:
                        print(f"Lane {args.id}: {completed.summary()[1]}")
                    return 1
                if not isinstance(completed.verdict, (review_record.Unmarked, review_record.Complete)):
                    return 1
                if completed.allows_promote:
                    with state.quiet_stdout() if as_json else contextlib.nullcontext():
                        done.settle_lane(store, args.id, mode=postmerge.CompletionMode.AUTO_AFTER_REVIEW)
                return 0
        elif not args.force_reason:
            if as_json:
                print(json.dumps(_review_json_payload(args.id, existing, prog=store.prog)))
            else:
                print("\n".join(review_lines(existing, record=record, prog=store.prog)))
                print(
                    f"Lane {args.id}'s pre-land review is stale (--force-reason reviews again, logged)"
                )
            return 0
    # The background run land started finds its own pid in the receipt.
    elsewhere = isinstance(verdict, review_record.Running) and verdict.pid != os.getpid()
    already_finished = isinstance(verdict, (review_record.Unmarked, review_record.Complete, review_record.Stale))
    incomplete_panel = isinstance(verdict, review_record.PartialPanel)
    has_existing = (
        already_finished
        or incomplete_panel
        or isinstance(verdict, review_record.Exempt)
        or elsewhere
    )
    if has_existing and not args.force_reason:
        if as_json:
            print(json.dumps(_review_json_payload(args.id, existing, prog=store.prog)))
            return 1 if incomplete_panel else 0
        print("\n".join(review_lines(existing, record=record, prog=store.prog)))
        if incomplete_panel:
            print(f"Lane {args.id}: {existing.summary()[1]}")
            return 1
        if isinstance(verdict, review_record.Complete) and verdict.recovered:
            print(
                f"Lane {args.id} has recovered historical review evidence "
                "(--force-reason runs a fresh review, logged)"
            )
            return 0
        if already_finished:
            print(f"Lane {args.id} is already reviewed: one review per lane (--force-reason reviews again, logged)")
        return 0
    if lifecycle.planned(record):
        raise LaneError(f"review refused: lane {args.id} is planned; create its worktree and commit changes first")
    is_pre_land = lifecycle.active(record)
    if is_pre_land:
        _check_active_worktree_for_review(record, args.id)
    exempt = review_exemption(record, store)
    if exempt and not args.force_reason:
        start_lane_review(store, record)
        if as_json:
            reloaded = review_record.ReviewRecord.load(store, args.id, record=record)
            print(json.dumps(_review_json_payload(args.id, reloaded, prog=store.prog)))
        else:
            print(f"Review of {args.id}: exempt ({exempt})")
        return 0
    tip, base = review_range(record)
    if is_pre_land and tip == base:
        raise LaneError(f"review refused: lane {args.id} has no commits beyond {record['base']}")
    if already_finished or incomplete_panel:
        _audit_review_override(store, record, args.force_reason)
    chosen_reviewers = asked_reviewers(args, store.project)
    project_override: config.Config | None = None
    if not chosen_reviewers and _effective_lane_review_class(record, store) == "double":
        project_override = dataclasses.replace(
            store.project,
            review_panel=store.project.review_panel or ("carbon", "fable"),
            review_panel_required=True,
        )
    # The accepted scope as the reviewer reads it, once for every panel member; the receipt keeps what was read.
    resolved = scope.resolve(record, base, store.project)
    with state.quiet_stdout() if as_json else contextlib.nullcontext():
        completed = perform_review(
            store,
            args.id,
            _lane_review_fields(
                record,
                scope=[scope.receipt_entry(entry) for entry in resolved],
                scope_complete=scope.complete(resolved),
                **({"pre_land": True} if is_pre_land else {}),
            ),
            main_checkout(record["common_dir"]),
            base,
            tip,
            scope.prompt_text(resolved),
            reviewers=chosen_reviewers,
            force=bool(args.force_reason),
            project_override=project_override,
            record=record,
        )
    if record.get("pre_land_fix"):
        record = store.update(args.id, lambda latest: latest.pop("pre_land_fix", None) is not None)
    if as_json:
        print(json.dumps(_review_json_payload(args.id, completed, prog=store.prog)))
    else:
        print("\n".join(review_lines(completed, record=record, prog=store.prog)))
    if isinstance(completed.verdict, review_record.PartialPanel):
        if not as_json:
            print(f"Lane {args.id}: {completed.summary()[1]}")
        return 1
    if not isinstance(completed.verdict, (review_record.Unmarked, review_record.Complete)):
        return 1
    if completed.allows_promote:
        with state.quiet_stdout() if as_json else contextlib.nullcontext():
            done.settle_lane(store, args.id, mode=postmerge.CompletionMode.AUTO_AFTER_REVIEW)
    return 0


def compare(args: Any, store: state.Store) -> int:
    """`review <id> --compare`: who found what and what held up, one block per reviewer with its marks."""
    record = state.read_json(store.record_path(args.id)) if state.ID.match(args.id) else None
    rev = review_record.ReviewRecord.load(store, args.id, record=record)
    if not rev.has_finished_receipt or rev.raw is None:
        raise LaneError(f"lane {args.id} has no finished review to compare ({rev.summary()[1]})")
    raw = rev.raw
    views = rev.reviewer_views()
    lines = [
        f"Review of {args.id} ({str(raw.get('base', ''))[:10]}...{str(raw.get('tip', ''))[:10]}): "
        f"{len(views)} reviewer{'s' if len(views) != 1 else ''}"
    ]
    width = max(len(str(v.get("reviewer"))) for v in views)
    for view in views:
        counts = review_record.mark_counts(view["findings"])
        lines.append(
            f"  {view.get('reviewer')!s:<{width}}  {view.get('model')} {view.get('effort')}: "
            + (
                f"{counts['findings']} findings "
                f"(p0 {counts['p0']}, p1 {counts['p1']}, p2 {counts['p2']}, p3 {counts['p3']}), "
                f"fixed {counts['fixed']}, rejected {counts['rejected']}, unmarked {counts['unmarked']}"
                if view.get("status") == "finished"
                else f"{view.get('status')}: {view.get('error') or view.get('reason')}"
            )
        )
    for view in views:
        if view.get("status") != "finished":
            continue
        lines += [
            "",
            f"{view.get('reviewer')} ({view.get('model')} {view.get('effort')}, "
            f"{view.get('seconds') or 0:.0f} s)"
            + (f", for {view['member']}: {view.get('reason') or view.get('fallback')}"
               if view.get("member") != view.get("reviewer") else "")
            + (f"; note: {view['note']}" if view.get("note") else ""),
        ]
        if not view["findings"]:
            lines.append("  no findings")
        for f in view["findings"]:
            where = f"{f['file']}:{f['line']}" if f.get("file") and f.get("line") else f.get("file") or "-"
            raw_mark: Any = f.get("mark")
            mark = cast(dict[str, Any], raw_mark) if isinstance(raw_mark, dict) else {}
            held = (
                f"fixed: {mark['merge'][:10]}"
                if mark.get("kind") == "fixed"
                else f"rejected: {mark['reason']}"
                if mark.get("kind") == "rejected"
                else "unmarked"
            )
            lines.append(f"  #{f['n']} {f['severity']} {where} {f['title']}  [{held}]")
    print("\n".join(lines))
    return 0


def mark_review(args: Any, store: state.Store) -> int:
    record = store.load(args.id)
    result = review_record.ReviewRecord.mark(store, record, args.mark)
    for app in result.applied:
        journal.ledger(
            f"review-mark {args.id} {app.finding_n} "
            + (f"fixed:{(app.merge or '')[:10]}" if app.kind == "fixed" else f"rejected: {app.reason}"),
            kind="finding.marked",
            lane=args.id,
            details={"finding": app.finding_n, "mark": app.kind, "merge": app.merge, "reason": app.reason},
            store=store,
        )
    print("\n".join(review_lines(result.review, record=record, prog=store.prog)))
    complete, words = result.review.summary()
    if complete:
        journal.ledger(
            f"review-marked {args.id} fixed={result.fixed_count} rejected={result.rejected_count}",
            kind="review.marked",
            lane=args.id,
            details={"fixed": result.fixed_count, "rejected": result.rejected_count},
            store=store,
        )
        done.settle_lane(store, args.id, mode=postmerge.CompletionMode.AUTO_AFTER_REVIEW)
    else:
        print(f"Lane {args.id}: {words}")
    return 0


def fix_claims(
    store: state.Store,
    source: review_record.ReviewRecord | dict[str, Any],
    fix_id: str,
    common: str | None = None,
) -> tuple[list[str], list[str]]:
    """The fix lane's claims (#586): the repository files the review's findings name, never the landed lane's
    claims, which hold every path its check widened to and so overlap lanes started since. A named file another
    planned or active lane claims stays out, with a line saying so; check widens the claims from the fix's own
    diff and warns if that touches another lane's claim (#574). Returns the claims and those lines."""
    found: list[str] = []
    held: list[str] = []
    lines: list[str] = []
    others = [r for r in state.occupying(state.of_project(store.lanes(), common)) if r["id"] != fix_id]
    findings = source.findings if isinstance(source, review_record.ReviewRecord) else source.get("findings", [])
    for finding in findings:
        path = posixpath.normpath(finding.get("file") or ".")
        if (
            path in (".", "..")
            or path.startswith(("/", "../"))
            or path in found
            or path in held
            or claims.unclaimed(path, store.project)
        ):
            continue
        holders = [
            (other, claim)
            for other in others
            for claim in other["claims"]
            if claims.claims_overlap(path, claim, project=store.project)
        ]
        if holders:
            held.append(path)
            lines.append(
                f"{path} stays out of the fix lane's claims: "
                + ", ".join(f"lane {o['id']} ({scope.display_ticket(o['ticket'])}) claims {c}" for o, c in holders)
                + f"; {store.prog} check warns if the fix changes it"
            )
        else:
            found.append(path)
    return found, lines


def fix_base(record: Record, cwd: str, *, prog: str = "lanefather") -> str:
    """The branch a fix lane starts from (lanefather#1): the one checked out in the worktree the lane landed into,
    else its registration's base when that is a branch; either must hold the landed merge. A lane registered at a
    literal commit keeps that commit as its own base, which lacks what it landed."""
    raw_landed: Any = record.get("landed")
    landed = cast(dict[str, Any], raw_landed) if isinstance(raw_landed, dict) else {}
    merge: str = landed.get("merge") or ""
    integration: str = landed.get("integration") or ""
    into = current_branch(integration) if integration and os.path.isdir(integration) else ""
    for ref in dict.fromkeys(r for r in (into, record["base"]) if r):
        if (
            merge
            and git_ok(cwd, "show-ref", "--verify", "--quiet", f"refs/heads/{ref}")
            and git_ok(cwd, "merge-base", "--is-ancestor", merge, ref)
        ):
            return ref
    lane_id = record["id"]
    if not integration:
        where = "its landed record names no integration worktree"
        todo = "check out the branch it landed on in an integration worktree and give that branch to the fix lane"
    elif not os.path.isdir(integration):
        where = f"its integration worktree {integration} is gone"
        todo = f"recreate it on the branch the lane landed on (git worktree add {integration} <branch>)"
    else:
        where = (
            f"its integration worktree {integration} is on {into}, which does not hold it"
            if into
            else f"its integration worktree {integration} has no branch checked out"
        )
        todo = f"check out the integration branch the lane landed on in {integration}"
    raise LaneError(
        f"hand-over refused: no branch holds lane {lane_id}'s merge {merge[:10]}: {where}, and its base "
        f"{record['base']} is not such a branch; {todo}, then run {prog} review {lane_id} --fix-lane again"
    )


def pre_land_fix_round(store: state.Store, args: Any, record: Record, worktree: str) -> int:
    """One truthful pre-land fix round on a reviewed active candidate (fathers#197, fathers#216): stores the reviewed
    SHA and finding linkage in `<id>.review.json` without landing the defective original or running a second blind
    review."""
    prog = store.prog
    _updated, fix_round = review_record.ReviewRecord.open_pre_land_fix(store, record, worktree)
    unmarked = list(fix_round.findings)
    reviewed_sha = fix_round.reviewed_sha
    journal.ledger(
        f"review-pre-land-fix {args.id} reviewed_sha={reviewed_sha} worktree={worktree}",
        kind="review.pre_land_fix",
        lane=record,
        details={
            "reviewed_sha": reviewed_sha,
            "branch": record["branch"],
            "worktree": worktree,
            "findings": unmarked,
        },
        store=store,
    )
    numbered = ", ".join(f"#{n}" for n in unmarked)
    print(
        f"Pre-land fix round opened for active lane {args.id} in {worktree} "
        f"(reviewed commit {reviewed_sha[:10]} preserved; findings {numbered})."
    )
    print(
        f"Commit the fix on {record['branch']} on top of {reviewed_sha[:10]} (do not amend away the reviewed "
        f"commit), run {prog} check {args.id}, mark each finding ("
        + review_record.mark_help(args.id, prog=prog).replace("<merge>", "<fix-commit>|" + args.id)
        + f"), then {prog} land {args.id} (its review is kept without a second blind review)."
    )
    return 0


def hand_over(args: Any, store: state.Store) -> int:
    """The fix round: for a landed lane, a follow-up lane <id>-review-fixes takes over the landed lane's worktree,
    where the resumed agent keeps its context (a resumed agent is fenced to its own worktree); its land is the fix
    and gets no review of its own. For an active reviewed candidate (fathers#197), opens one truthful pre-land fix
    round on the same active lane, preserving the reviewed SHA and finding linkage."""
    prog = store.prog
    record = store.load(args.id)
    lane_state = record["status"]
    if not (lifecycle.active(record) or lifecycle.awaiting_done(record)):
        raise LaneError(
            f"hand-over refused: lane {args.id} has unsupported status {lane_state!r} "
            "(must be active, landed or released)"
        )
    fix_id = f"{args.id}-review-fixes"
    if isinstance(record.get("worktree_reaped"), dict):
        raise LaneError(
            f"hand-over refused: lane {args.id}'s worktree was reaped by {prog} gc; "
            f"start a fresh fix lane with `{prog} start --fix-of {args.id}`"
        )
    worktree = record.get("worktree")
    if not isinstance(worktree, str) or not worktree:
        worktree = lifecycle.resumable_hand_over_worktree(store, record, fix_id)
    if not worktree:
        raise LaneError(f"hand-over refused: lane {args.id} ({lane_state}) has no worktree to hand over")
    if not os.path.isdir(worktree):
        raise LaneError(f"hand-over refused: lane {args.id}'s worktree {worktree} does not exist")
    if lifecycle.active(record):
        return pre_land_fix_round(store, args, record, worktree)
    parent_rev = review_record.ReviewRecord.fix_parent(store, args.id, record["common_dir"], "hand-over refused")
    main = main_checkout(record["common_dir"])
    fix_paths, held = fix_claims(store, parent_rev, fix_id, record["common_dir"])
    fix, record = lanes.hand_over_fix_lane(
        store, record, fix_id, fix_paths, fix_base(record, main, prog=prog), args.force_reason,
        agent=getattr(args, "agent", None),
    )
    for line in held:
        print(f"lane: {line}")
    print(
        f"The fix round runs in {fix['worktree']}: git checkout -B {fix['branch']} {fix['base']}, fix each finding "
        f"that holds, commit, then {prog} check {fix_id} and report. Its land needs no review. Then mark "
        f"{args.id}'s findings: " + review_record.mark_help(args.id, prog=prog).replace("<merge>", fix_id + "|<merge>")
    )
    return 0


# GitHub caps label names at 50 chars; `area:<name>` leaves 45 chars for `<name>`.
AREA_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,44}$")
AREA_LABEL_COLOR = "1D76DB"


def _validate_area_name(name: str, *, context: str, usage: bool = False) -> str:
    if not AREA_NAME_RE.fullmatch(name) or name in (".", ".."):
        exc_type = LaneUsageError if usage else LaneError
        raise exc_type(
            f"{context}: invalid area name {name!r} "
            "(1-45 chars of letters, digits, '.', '_' or '-', starting with a letter or digit)"
        )
    return name


def ship_review_label(sha: str) -> str:
    return f"ship-{sha[:12]}"


def batch_review_label(sha: str, covered_ids: Sequence[str]) -> str:
    """Distinct receipt label for a batch `--overall --lanes` review so it never collides with `ship-<sha>`."""
    digest = hashlib.sha256(",".join(sorted(covered_ids)).encode()).hexdigest()[:8]
    return f"batch-{sha[:12]}-{digest}"


def area_review_label(sha: str, area: str) -> str:
    """Distinct deterministic receipt label for an `--overall --areas` area review (fathers#155)."""
    return f"ship-{sha[:12]}-{area}"


def paths_review_label(sha: str, globs: Sequence[str]) -> str:
    """Distinct deterministic receipt label for an `--overall --paths` review (fathers#155)."""
    digest = hashlib.sha256("\0".join(sorted(set(globs))).encode()).hexdigest()[:8]
    return f"paths-{sha[:12]}-{digest}"


def _normalize_path_globs(raw: Any, *, context: str) -> list[str]:
    """Validate and deduplicate a non-empty sequence of path globs."""
    if not isinstance(raw, list) or not raw:
        raise LaneError(f"{context}: expected a non-empty list of path globs")
    cleaned: list[str] = []
    for item in cast(list[Any], raw):
        if not isinstance(item, str) or not item.strip() or "\n" in item or "\r" in item or "\x00" in item:
            raise LaneError(f"{context}: invalid path glob {item!r}")
        cleaned.append(item.strip())
    return list(dict.fromkeys(cleaned))


def _load_areas(path_str: str) -> list[tuple[str, list[str]]]:
    """Read named path groups from a TOML (`[areas]` table or top-level) or JSON file (fathers#155)."""
    path = Path(path_str)
    if not path.is_file():
        raise LaneError(f"--areas {path_str}: file does not exist")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise LaneError(f"--areas {path_str}: could not read UTF-8 file ({error})") from None
    if not text.strip():
        raise LaneError(f"--areas {path_str}: areas file is empty")
    if path.suffix.lower() == ".json":
        try:
            parsed: Any = json.loads(text)
        except ValueError as error:
            raise LaneError(f"--areas {path_str}: invalid JSON ({error})") from None
        if not isinstance(parsed, dict):
            raise LaneError(f"--areas {path_str}: JSON areas file must be an object mapping area names to glob lists")
        data = cast(dict[str, Any], parsed)
    else:
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as error:
            raise LaneError(f"--areas {path_str}: invalid TOML ({error})") from None
    if "areas" in data and isinstance(data["areas"], dict):
        extra = [k for k in data if k != "areas"]
        if extra:
            raise LaneError(
                f"--areas {path_str}: unexpected top-level keys beside [areas]: {', '.join(extra)}"
            )
        table = cast(dict[str, Any], data["areas"])
    else:
        table = data
    if not table:
        raise LaneError(f"--areas {path_str}: areas file defines no areas")
    result: list[tuple[str, list[str]]] = []
    seen_lower: set[str] = set()
    for raw_name, raw_globs in table.items():
        name = _validate_area_name(str(raw_name), context=f"--areas {path_str}")
        lowered = name.lower()
        if lowered in seen_lower:
            raise LaneError(f"--areas {path_str}: duplicate area name {name!r} (case-insensitive)")
        seen_lower.add(lowered)
        globs = _normalize_path_globs(raw_globs, context=f"--areas {path_str} area {name!r}")
        result.append((name, globs))
    return result


def _matching_diff_paths(
    main: str, base: str, tip: str, globs: Sequence[str], project: config.Config
) -> list[str]:
    """Changed repo-relative paths in `base...tip` matching at least one glob in `globs`."""
    out = git(main, "diff", "--name-only", "-z", "--no-renames", f"{base}...{tip}")
    changed = [line for line in out.split("\x00") if line]
    if not changed:
        return []
    claims.prefetch_kinds(globs, root=main, project=project)
    return [p for p in changed if any(claims.matches(g, p, root=main, project=project) for g in globs)]


def start_overall_review(store: state.Store, cwd: str, sha: str, base: str) -> str:
    """After promote --ship: the one overall review of base..sha in the background; it never holds the ship."""
    prog = store.prog
    label = ship_review_label(sha)
    rev = review_record.ReviewRecord.load(store, label)
    if rev.exists and rev.raw:
        existing_base = str(rev.raw.get("base") or "")
        if existing_base and base and not git_ok(cwd, "merge-base", "--is-ancestor", existing_base, base):
            # A narrower `dev..sha` overall review already occupies `ship-<sha[:12]>`; keep it intact and
            # track the wider `origin/main..sha` ship review under a range-qualified label.
            label = f"ship-{sha[:12]}-since-{base[:8]}"
            rev = review_record.ReviewRecord.load(store, label)
    verdict = rev.verdict
    if isinstance(verdict, (review_record.Unmarked, review_record.Complete)):
        return (
            f"overall review of {sha[:10]} already ran: "
            + ticket_state(retry_ticket(store, label, common_dir(cwd)))
            + f"; {prog} review --overall {sha[:10]} prints it"
        )
    if isinstance(verdict, review_record.PartialPanel):
        return f"overall review of {sha[:10]} is incomplete: {rev.summary()[1]}"
    if isinstance(verdict, review_record.Running):
        return f"overall review of {sha[:10]} is running (pid {verdict.pid}, log {verdict.log})"
    # A failed or killed review keeps its base: after the push, origin/main is the SHA itself.
    saved_base = str(rev.raw["base"]) if rev.raw and rev.raw.get("base") else ""
    base = saved_base or base
    if git_ok(cwd, "merge-base", "--is-ancestor", sha, base):
        return f"no overall review: {base[:10]} already holds {sha[:10]}"
    argv = ["--overall", sha, "--since", base]
    if review_start_manual(store.project):
        return f"overall review not started ({review_start_source(store.project)}): run {prog} review {' '.join(argv)}"
    started = spawn_review(store, label, {"kind": "overall", "sha": sha, "base": base}, argv, cwd)
    started_raw = started.raw or {}
    return (
        f"overall review of {base[:10]}..{sha[:10]} started in the background (pid {started_raw.get('pid')}, log "
        f"{started_raw.get('log')}); its findings become one ticket"
    )


def file_ticket(store: state.Store, payload: dict[str, Any], common: str) -> None:
    """The overall review's findings as one issue, a checklist, for the queue (owner decision on #570)."""
    findings = payload.get("findings", [])
    if not findings or payload.get("issue"):
        return
    raw_area = payload.get("area")
    area = raw_area if isinstance(raw_area, str) and raw_area else None
    raw_paths: Any = payload.get("paths")
    path_globs = [str(p) for p in cast(list[Any], raw_paths)] if isinstance(raw_paths, list) else []
    items: list[str] = []
    for f in findings:
        where = (
            f" `{f['file']}:{f['line']}`"
            if f.get("file") and f.get("line")
            else f" `{f['file']}`"
            if f.get("file")
            else ""
        )
        category = f" `{f['category']}`" if f.get("category") else ""
        items.append(f"- [ ] **{f['severity']}**{category}{where} {f['title']}")
        items += [f"  {line}" for line in f.get("detail", "").splitlines() if line.strip()]
    scope_note = ""
    if area:
        globs_text = f" (`{', '.join(path_globs)}`)" if path_globs else ""
        scope_note = f" Area: `{area}`{globs_text}."
    elif path_globs:
        scope_note = f" Paths: `{', '.join(path_globs)}`."
    body = (
        f"Found by the overall review before main (`{store.prog} promote --ship`) of "
        f"{payload['base'][:10]}..{payload['tip'][:10]}, by {payload.get('model')} at {payload.get('effort')} "
        f"effort.{scope_note} For {store.project.queue_name}: split what holds into tickets there, and tick each item "
        f"once it is fixed or rejected.\n\n" + "\n".join(items) + "\n"
    )
    title = (
        f"Overall review of {payload['tip'][:10]} ({area}): {len(findings)} findings"
        if area
        else f"Overall review of {payload['tip'][:10]}: {len(findings)} findings"
    )
    area_label = f"area:{area}" if area else None
    labels = (area_label,) if area_label else ()
    issue_url, issue_error = github.issue_create(
        title,
        body,
        labels=labels,
        common=common,
        project=store.project,
    )
    if not issue_url and area_label and issue_error and "not found" in issue_error.lower():
        repo = github.repository(common, store.project.tickets)
        created = github.label_create(
            repo,
            area_label,
            color=AREA_LABEL_COLOR,
            description=f"Overall review findings for area {area}",
            common=common,
            project=store.project,
        )
        if created is None or "already exists" in created:
            issue_url, issue_error = github.issue_create(
                title,
                body,
                labels=labels,
                common=common,
                project=store.project,
            )
    if issue_url:
        payload["issue"] = issue_url
        if area_label:
            payload["issue_label"] = area_label
        payload.pop("issue_error", None)
    else:
        payload["issue_error"] = issue_error
    journal.ledger(
        f"review-ticket {payload['label']} "
        + (f"filed {payload['issue']}" if payload.get("issue") else f"failed: {payload['issue_error']}"),
        kind="review.ticket_filed",
        level="info" if payload.get("issue") else "warn",
        subject={"type": "review", "id": payload["label"]},
        details={
            "issue": payload.get("issue"),
            "error": payload.get("issue_error"),
            **({"area": area, "label": area_label} if area_label else {}),
        },
        store=store,
    )


def retry_ticket(store: state.Store, label: str, common: str) -> review_record.ReviewRecord:
    """File the ticket of a finished overall review whose filing failed, without reviewing again."""
    with store.locked(f"review-{label}"):
        rev = review_record.ReviewRecord.load(store, label)
        if rev.has_finished_receipt and rev.findings and rev.raw is not None and not rev.raw.get("issue"):
            draft = dict(rev.raw)
            file_ticket(store, draft, common)
            return review_record.ReviewRecord.record_ticket(
                store,
                label,
                issue=draft.get("issue"),
                issue_error=draft.get("issue_error"),
            )
        return rev


def ticket_state(rev: review_record.ReviewRecord) -> str:
    raw = rev.raw or {}
    if not rev.findings:
        return "no findings"
    return f"ticket {raw['issue']}" if raw.get("issue") else f"the ticket is not filed ({raw.get('issue_error')})"


def _resolve_overall_mark_label(
    store: state.Store,
    sha: str,
    covered_ids: list[str],
    *,
    paths: Sequence[str] = (),
    area: str | None = None,
) -> str:
    if covered_ids:
        return batch_review_label(sha, covered_ids)
    if area:
        return area_review_label(sha, area)
    if paths:
        return paths_review_label(sha, paths)
    ship_lbl = ship_review_label(sha)
    if review_record.ReviewRecord.load(store, ship_lbl).exists:
        return ship_lbl
    prefix = f"batch-{sha[:12]}-"
    matches = [rev.label for rev in review_record.ReviewRecord.all(store) if rev.label.startswith(prefix)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise LaneError(
            f"multiple batch reviews exist for {sha[:10]}; pass --lanes <id,id> to select which batch review to mark"
        )
    return ship_lbl


def _existing_overall_result(
    args: Any,
    store: state.Store,
    existing: review_record.ReviewRecord,
    *,
    label: str,
    common: str,
    covered_ids: list[str],
    path_globs: Sequence[str] = (),
    area: str | None = None,
) -> int | None:
    """Return an exit code when `existing` already handles the request without starting a new review, else None."""
    if args.force_reason:
        return None
    prog = store.prog
    verdict = existing.verdict
    if isinstance(verdict, (review_record.Unmarked, review_record.Complete)):
        if area and path_globs:
            raw_recorded: Any = (existing.raw or {}).get("paths")
            recorded_paths = [str(p) for p in cast(list[Any], raw_recorded)] if isinstance(raw_recorded, list) else []
            if recorded_paths and recorded_paths != list(path_globs):
                raise LaneError(
                    f"area {area!r} ({label}) was already reviewed with different paths "
                    f"({', '.join(recorded_paths)} vs {', '.join(path_globs)}); "
                    "pass --force-reason <why> to review it again"
                )
        if not covered_ids:
            retried = retry_ticket(store, label, common)
            print("\n".join(review_lines(retried, prog=prog)))
            return 1 if (retried.raw or {}).get("issue_error") else 0
        print("\n".join(review_lines(existing, prog=prog)))
        return 0
    if isinstance(verdict, review_record.PartialPanel):
        print("\n".join(review_lines(existing, prog=prog)))
        print(f"Overall review {label}: {existing.summary()[1]}")
        return 1
    if isinstance(verdict, review_record.Running) and verdict.pid != os.getpid():
        print("\n".join(review_lines(existing, prog=prog)))
        return 0
    return None


def _run_overall_target(
    args: Any,
    store: state.Store,
    *,
    label: str,
    common: str,
    sha: str,
    base: str,
    covered_ids: list[str],
    path_globs: Sequence[str] = (),
    matched_paths: Sequence[str] = (),
    area: str | None = None,
) -> int:
    prog = store.prog
    panel_required = store.project.review_panel_required
    fields: dict[str, Any] = {
        "kind": "overall",
        "sha": sha,
        **({"covers": covered_ids} if covered_ids else {}),
        **({"area": area} if area else {}),
        **({"paths": list(path_globs)} if path_globs else {}),
    }
    record_file = getattr(args, "record", None)
    if record_file:
        alias = getattr(args, "reviewer", None)
        if not alias:
            raise LaneUsageError("--record requires --reviewer <alias>")
        main = main_checkout(common)
        tree = git(main, "rev-parse", sha + "^{tree}")
        completed = _record_external_review(
            store, label, fields, base=base, tip=sha, tree=tree,
            report_path=record_file, alias=alias, force=bool(args.force_reason), given=recorded_verdict(args),
            main=main,
        )
        print("\n".join(review_lines(completed, prog=prog)))
        return 0
    if covered_ids:
        subject = (
            f"Batch review covering lanes {', '.join(covered_ids)}: every change from {base[:10]} to "
            f"{sha[:10]}. Review each covered lane's changes and the seams between them."
        )
    elif area:
        subject = (
            f"Area review '{area}' (paths: {', '.join(path_globs)}) of the overall change from {base[:10]} to "
            f"{sha[:10]}. Look for seams between changes in this area as well as bugs in each."
        )
    elif path_globs:
        subject = (
            f"Path-filtered overall review (paths: {', '.join(path_globs)}) from {base[:10]} to "
            f"{sha[:10]}. Look for seams between changes in these paths as well as bugs in each."
        )
    else:
        subject = (
            f"The overall review before main ({prog} promote --ship): every change from {base[:10]} to "
            f"{sha[:10]}, many lanes at once. Look for seams between them as well as bugs in each."
        )

    def _finalize_overall(finished: dict[str, Any]) -> None:
        if not covered_ids and isinstance(
            review_record.derive_verdict(finished, panel_required=panel_required),
            (review_record.Unmarked, review_record.Complete),
        ):
            file_ticket(store, finished, common)

    completed = perform_review(
        store,
        label,
        fields,
        main_checkout(common),
        base,
        sha,
        subject,
        finalize=_finalize_overall,
        reviewers=asked_reviewers(args, store.project),
        force=bool(args.force_reason),
        paths=matched_paths,
    )
    print("\n".join(review_lines(completed, prog=prog)))
    if isinstance(completed.verdict, review_record.PartialPanel):
        print(f"Overall review {label}: {completed.summary()[1]}")
        return 1
    finished_ok = isinstance(completed.verdict, (review_record.Unmarked, review_record.Complete))
    return 0 if finished_ok and not (completed.raw or {}).get("issue_error") else 1


def overall_review(args: Any, store: state.Store) -> int:
    prog = store.prog
    cwd = os.getcwd()
    common = common_dir(cwd)
    main = main_checkout(common)
    sha = git(cwd, "rev-parse", "--verify", args.overall + "^{commit}")
    covered_ids = _parse_lanes_option(getattr(args, "lanes", None))
    raw_paths = getattr(args, "paths", None)
    path_globs = _normalize_path_globs(raw_paths, context="--paths") if raw_paths else []
    areas_file = getattr(args, "areas", None)
    areas = _load_areas(areas_file) if areas_file else []
    raw_area_flag = getattr(args, "area", None)
    area_flag = _validate_area_name(raw_area_flag, context="--area", usage=True) if raw_area_flag else None

    if args.mark:
        label = _resolve_overall_mark_label(store, sha, covered_ids, paths=path_globs, area=area_flag)
        result = review_record.ReviewRecord.mark_label(store, label, common, args.mark)
        for app in result.applied:
            journal.ledger(
                f"review-mark {label} {app.finding_n} "
                + (f"fixed:{(app.merge or '')[:10]}" if app.kind == "fixed" else f"rejected: {app.reason}"),
                kind="finding.marked",
                subject={"type": "review", "id": label},
                details={"finding": app.finding_n, "mark": app.kind, "merge": app.merge, "reason": app.reason},
                store=store,
            )
        print("\n".join(review_lines(result.review, prog=prog)))
        complete, words = result.review.summary()
        if complete:
            journal.ledger(
                f"review-marked {label} fixed={result.fixed_count} rejected={result.rejected_count}",
                kind="review.marked",
                subject={"type": "review", "id": label},
                details={"fixed": result.fixed_count, "rejected": result.rejected_count},
                store=store,
            )
        else:
            print(f"Overall review {label}: {words}")
        return 0

    if area_flag:
        label = area_review_label(sha, area_flag)
        existing = review_record.ReviewRecord.load(store, label)
        rc = _existing_overall_result(args, store, existing, label=label, common=common, covered_ids=[])
        if rc is not None:
            return rc
        raise LaneError(
            f"no finished or running area review for {area_flag!r} at {sha[:10]}; "
            f"run {prog} review --overall {sha[:10]} --since <base> --areas <file>"
        )

    if areas:
        saved_base: str | None = None
        if not args.since:
            for area_name, _ in areas:
                existing_area = review_record.ReviewRecord.load(store, area_review_label(sha, area_name))
                if existing_area.raw and existing_area.raw.get("base"):
                    saved_base = str(existing_area.raw["base"])
                    break
        since = args.since or saved_base
        if not since:
            raise LaneError(
                "give --since <base>: the overall review covers <base>..<sha> (promote --ship gives origin/main)"
            )
        base = git(cwd, "merge-base", git(cwd, "rev-parse", "--verify", since + "^{commit}"), sha)
        had_error = False
        reviewed_any = False
        for area_name, area_globs in areas:
            matched = _matching_diff_paths(main, base, sha, area_globs, store.project)
            if not matched:
                print(
                    f"Area {area_name}: no matching changes in {base[:10]}..{sha[:10]} "
                    f"(paths: {', '.join(area_globs)}); skipped."
                )
                continue
            reviewed_any = True
            area_label = area_review_label(sha, area_name)
            existing_area = review_record.ReviewRecord.load(store, area_label)
            existing_rc = _existing_overall_result(
                args,
                store,
                existing_area,
                label=area_label,
                common=common,
                covered_ids=[],
                path_globs=area_globs,
                area=area_name,
            )
            if existing_rc is not None:
                if existing_rc != 0:
                    had_error = True
                continue
            rc = _run_overall_target(
                args,
                store,
                label=area_label,
                common=common,
                sha=sha,
                base=base,
                covered_ids=[],
                path_globs=area_globs,
                matched_paths=matched,
                area=area_name,
            )
            if rc != 0:
                had_error = True
        if not reviewed_any:
            print(f"No areas matched any changes in {base[:10]}..{sha[:10]}.")
        return 1 if had_error else 0

    label = (
        batch_review_label(sha, covered_ids)
        if covered_ids
        else paths_review_label(sha, path_globs)
        if path_globs
        else ship_review_label(sha)
    )
    covered_records: list[Record] = []
    for lane_id in covered_ids:
        rec = store.load(lane_id)
        if rec.get("common_dir") != common:
            raise LaneError(f"--lanes {lane_id}: lane belongs to another repository")
        raw_landed: Any = rec.get("landed")
        landed_info = cast(dict[str, Any], raw_landed) if isinstance(raw_landed, dict) else {}
        merge_sha = landed_info.get("merge")
        if not isinstance(merge_sha, str) or not merge_sha:
            raise LaneError(f"--lanes {lane_id}: lane is not landed")
        if not git_ok(cwd, "merge-base", "--is-ancestor", merge_sha, sha):
            raise LaneError(f"--lanes {lane_id}: landed merge {merge_sha[:10]} is not an ancestor of {sha[:10]}")
        covered_records.append(rec)
    existing = review_record.ReviewRecord.load(store, label)
    existing_rc = _existing_overall_result(
        args, store, existing, label=label, common=common, covered_ids=covered_ids
    )
    if existing_rc is not None:
        return existing_rc
    # A rerun of a failed or killed review keeps its base.
    saved_base = str(existing.raw["base"]) if existing.raw and existing.raw.get("base") else None
    since = args.since or saved_base
    if not since and covered_records:
        prevs = [
            str(cast(dict[str, Any], r["landed"]).get("previous") or "")
            for r in covered_records
            if isinstance(r.get("landed"), dict) and cast(dict[str, Any], r["landed"]).get("previous")
        ]
        if prevs:
            since = prevs[0]
            for prev in prevs[1:]:
                mb = git(cwd, "merge-base", since, prev, check=False)
                if mb:
                    since = mb
    if not since:
        raise LaneError(
            "give --since <base>: the overall review covers <base>..<sha> (promote --ship gives origin/main)"
        )
    base = git(cwd, "merge-base", git(cwd, "rev-parse", "--verify", since + "^{commit}"), sha)
    for rec in covered_records:
        landed_info = cast(dict[str, Any], rec["landed"])
        merge_sha = str(landed_info["merge"])
        prev_sha = landed_info.get("previous")
        if git_ok(cwd, "merge-base", "--is-ancestor", merge_sha, base):
            raise LaneError(
                f"--lanes {rec['id']}: landed merge {merge_sha[:10]} is already in base {base[:10]}; "
                "give an earlier --since base"
            )
        if not isinstance(prev_sha, str) or not prev_sha or not git_ok(
            cwd, "merge-base", "--is-ancestor", base, prev_sha
        ):
            raise LaneError(
                f"--lanes {rec['id']}: --since base {base[:10]} is not an ancestor of lane's pre-merge commit "
                f"{str(prev_sha or '')[:10]}; give an earlier --since base"
            )
    matched_paths: list[str] = []
    if path_globs:
        matched_paths = _matching_diff_paths(main, base, sha, path_globs, store.project)
        if not matched_paths:
            print(
                f"No changes in {base[:10]}..{sha[:10]} match --paths {', '.join(path_globs)}; skipping review."
            )
            return 0
    return _run_overall_target(
        args,
        store,
        label=label,
        common=common,
        sha=sha,
        base=base,
        covered_ids=covered_ids,
        path_globs=path_globs,
        matched_paths=matched_paths,
    )


def recover_lane_review(args: Any, store: state.Store) -> int:
    """`lanefather review <id> --recover [--source URL...] [--target REF] [--reviewed-range BASE..TIP]`
    (fathers#179)."""
    record = store.load(args.id)
    raw_sources: Any = getattr(args, "source", None) or ()
    sources = [str(u) for u in cast(Sequence[Any], raw_sources) if isinstance(u, str) and u.strip()]
    completed, is_complete = review_recover.recover_lane(
        store,
        record,
        sources=sources,
        target=getattr(args, "target", None),
        reviewed_range=getattr(args, "reviewed_range", None),
        force_reason=getattr(args, "force_reason", None),
        audit_override=lambda reason: _audit_review_override(store, record, reason),
    )
    print("\n".join(review_lines(completed, record=record, prog=store.prog)))
    if is_complete and completed.allows_promote:
        done.settle_lane(store, args.id, mode=postmerge.CompletionMode.AUTO_AFTER_REVIEW)
        return 0
    return 1


def review(args: Any, store: state.Store) -> int:
    is_show = bool(getattr(args, "show", False))
    record_file = getattr(args, "record", None)
    is_audit = bool(getattr(args, "audit", False))
    is_recover = bool(getattr(args, "recover", False))
    recover_sources = getattr(args, "source", None)
    recover_target = getattr(args, "target", None)
    recover_range = getattr(args, "reviewed_range", None)
    reviewer_flag = getattr(args, "reviewer", None)
    has_lanes = bool(getattr(args, "lanes", None))
    has_paths = bool(getattr(args, "paths", None))
    areas_file = getattr(args, "areas", None)
    area_flag = getattr(args, "area", None)
    if not record_file and any(getattr(args, flag, None) is not None for flag in ("verdict", "ref", "note")):
        raise LaneUsageError("--verdict, --ref and --note go with --record")
    if (recover_sources or recover_target or recover_range) and not is_recover:
        raise LaneUsageError("--source, --target and --reviewed-range go with --recover")
    if has_lanes and not args.overall:
        raise LaneUsageError("--lanes goes with --overall <sha>")
    if has_paths and not args.overall:
        raise LaneUsageError("--paths goes with --overall <sha>")
    if areas_file and not args.overall:
        raise LaneUsageError("--areas goes with --overall <sha>")
    if area_flag and not args.overall:
        raise LaneUsageError("--area goes with --overall <sha>")
    if has_paths and areas_file:
        raise LaneUsageError("--paths and --areas do not combine")
    if area_flag and (has_paths or areas_file or has_lanes):
        raise LaneUsageError("--area does not combine with --paths, --areas or --lanes")
    if (has_paths or areas_file) and has_lanes:
        raise LaneUsageError("--lanes does not combine with --paths or --areas")
    as_json = bool(getattr(args, "json", False))
    if as_json and (
        args.overall
        or args.mark
        or record_file
        or getattr(args, "compare", False)
        or args.fix_lane
        or is_recover
        or is_audit
    ):
        raise LaneUsageError("--json is only supported for `review <id>` and `review <id> --show`")
    if args.overall:
        if args.id:
            raise LaneUsageError("--overall does not take a lane id")
        if is_show or getattr(args, "compare", False) or args.fix_lane or is_audit or is_recover:
            raise LaneUsageError("--overall does not combine with --show, --compare, --fix-lane, --audit or --recover")
        if areas_file and record_file:
            raise LaneUsageError("--areas does not combine with --record")
        if areas_file and args.mark:
            raise LaneUsageError("--areas does not combine with --mark")
        if area_flag and record_file:
            raise LaneUsageError("--area does not combine with --record")
        if record_file and args.mark:
            raise LaneUsageError("--record does not combine with --mark")
        return overall_review(args, store)
    if not args.id:
        raise LaneUsageError("give a lane id, or --overall <sha> --since <base>")
    if is_show:
        if (
            args.mark or getattr(args, "compare", False) or args.fix_lane or record_file
            or is_audit or is_recover or reviewer_flag or getattr(args, "force_reason", None)
        ):
            raise LaneUsageError(
                "--show is read-only and does not combine with --mark, --compare, --fix-lane, "
                "--record, --recover, --audit, --reviewer or --force-reason"
            )
        return show_review(args, store)
    if is_recover and (
        args.mark or getattr(args, "compare", False) or args.fix_lane or record_file or is_audit or reviewer_flag
    ):
        raise LaneUsageError(
            "--recover does not combine with --mark, --compare, --fix-lane, --record, --audit or --reviewer"
        )
    if is_audit and (args.mark or getattr(args, "compare", False) or args.fix_lane):
        raise LaneUsageError("--audit does not combine with --mark, --compare or --fix-lane")
    if record_file and (args.mark or getattr(args, "compare", False) or args.fix_lane):
        raise LaneUsageError("--record does not combine with --mark, --compare or --fix-lane")
    if reviewer_flag and not record_file and (args.mark or getattr(args, "compare", False) or args.fix_lane):
        raise LaneUsageError("--reviewer chooses who reviews; it does not combine with --mark, --compare or --fix-lane")
    if is_recover:
        return recover_lane_review(args, store)
    if is_audit:
        return audit_lane(args, store)
    if record_file:
        return record_lane_review(args, store)
    if getattr(args, "compare", False):
        return compare(args, store)
    if args.mark:
        return mark_review(args, store)
    if args.fix_lane:
        return hand_over(args, store)
    return review_lane(args, store)


def _is_clean_integration_merge(
    main: str, commit: str, int_head: str, reviewed_tip: str
) -> tuple[bool, str]:
    """Delegate to `review_record.is_clean_integration_merge`."""
    return review_record.is_clean_integration_merge(main, commit, [int_head] if int_head else (), reviewed_tip)


def pre_land_review_problem(
    store: state.Store,
    record: Record,
    main: str,
    tip: str,
    tree: str,
    integration: str,
    *,
    prog: str = "lanefather",
    stats: review_class.DiffStats | None = None,
    receipt: dict[str, Any] | None = None,
    is_fix_lane: bool | None = None,
    class_problems: Sequence[str] | None = None,
) -> str | None:
    """Validate a lane's pre-land review before landing (fathers#242, fathers#262); None when nothing blocks land."""
    lane_id = str(record["id"])
    rev = review_record.ReviewRecord.load(store, lane_id, record=record)
    verdict = rev.verdict
    if isinstance(verdict, review_record.Exempt):
        return None
    fix_lane = (
        is_fix_lane
        if is_fix_lane is not None
        else (lifecycle.is_fix_lane(record) and bool(list(valid_fix_parents(record, store))))
    )
    if fix_lane:
        exempt = True
    else:
        if stats is None:
            if not integration or not os.path.isdir(integration):
                raise LaneError(
                    f"lane {lane_id}'s integration worktree {integration or '(none)'} does not exist"
                )
            int_head = git(integration, "rev-parse", "--verify", "--quiet", "HEAD", check=False)
            diff_base = (
                (git(main, "merge-base", int_head, tip, check=False) or int_head)
                if int_head
                else review_range(record)[1]
            )
            lane_stats = review_class.diff_stats(main, diff_base, tip)
        else:
            lane_stats = stats
        cls_problems = (
            list(class_problems)
            if class_problems is not None
            else review_class.land_problems(
                record, lane_stats, store.project, root=main, is_fix_lane=False, receipt=receipt,
            )
        )
        eff_cls, _ = review_class.effective_class(
            record, lane_stats, store.project, root=main, is_fix_lane=False, receipt=receipt,
        )
        exempt = review_class.is_class_exempt(eff_cls, cls_problems)
    if exempt and isinstance(
        verdict, (review_record.Absent, review_record.Failed, review_record.Died, review_record.PartialEvidence)
    ):
        return None
    if isinstance(verdict, review_record.Absent):
        return (
            f"lane {lane_id} has no pre-land review: run {prog} review {lane_id} "
            f"(or {prog} review {lane_id} --record <file> --reviewer <alias>)"
        )
    if isinstance(verdict, review_record.Died):
        return (
            f"lane {lane_id}'s pre-land review died ({rev.summary(prog=prog)[1]}): "
            f"rerun {prog} review {lane_id} (or {prog} review {lane_id} --record <file> --reviewer <alias>)"
        )
    if isinstance(verdict, review_record.Failed):
        return (
            f"lane {lane_id}'s pre-land review failed ({rev.summary(prog=prog)[1]}): "
            f"rerun {prog} review {lane_id} (or {prog} review {lane_id} --record <file> --reviewer <alias>)"
        )
    if isinstance(verdict, review_record.PartialEvidence):
        return (
            f"lane {lane_id}'s pre-land review evidence is incomplete ({rev.summary(prog=prog)[1]}): "
            f"run {prog} review {lane_id} --recover --source <url> or {prog} review {lane_id}"
        )
    if isinstance(verdict, review_record.Running):
        return f"lane {lane_id}'s pre-land review is still running ({rev.summary(prog=prog)[1]})"
    if isinstance(verdict, review_record.PartialPanel):
        return f"lane {lane_id}'s pre-land review is incomplete ({rev.summary(prog=prog)[1]})"
    if isinstance(verdict, (review_record.Unmarked, review_record.Stale)):
        blocks = store.project.review_blocks
        blocking = [f for f in verdict.unmarked if review_class.blocks_gate(f.get("severity", "P2"), blocks)]
        if blocking:
            nums = ", ".join(f"#{f['n']}" for f in blocking)
            shown_blocks = (
                tuple(dict.fromkeys(("P0", *blocks)))
                if any(f.get("severity") == "P0" for f in blocking)
                else blocks
            )
            return (
                f"lane {lane_id}'s pre-land review has unmarked {'/'.join(shown_blocks)} findings ({nums}): "
                f"mark each first ({review_record.mark_help(lane_id, prog=prog)})"
            )
    if _effective_lane_review_class(record, store) == "double":
        double_err = review_class.double_review_problem(rev.raw, label=lane_id, prog=prog)
        if double_err is not None:
            return f"lane {lane_id}'s pre-land review does not satisfy double class: {double_err}"
    reviewed_tip = rev.reviewed_tip
    if not reviewed_tip or not review_record.OID_RE.fullmatch(reviewed_tip):
        return (
            f"lane {lane_id}'s pre-land review receipt has no valid reviewed commit SHA; "
            f"rerun {prog} review {lane_id} --force-reason <why>"
        )
    fixed_shas: set[str] = set()
    for finding in rev.findings:
        raw_mark: Any = finding.get("mark")
        if not isinstance(raw_mark, dict):
            continue
        mark = cast(dict[str, Any], raw_mark)
        if mark.get("kind") != "fixed":
            continue
        merge_sha: Any = mark.get("merge")
        if not isinstance(merge_sha, str) or not review_record.OID_RE.fullmatch(merge_sha):
            return (
                f"lane {lane_id}'s pre-land review finding #{finding.get('n')} has an invalid fixed commit SHA; "
                f"re-mark it or rerun {prog} review {lane_id} --force-reason <why>"
            )
        fixed_shas.add(merge_sha)
    for fix_sha in sorted(fixed_shas):
        if not git_ok(main, "merge-base", "--is-ancestor", fix_sha, tip):
            return (
                f"lane {lane_id} tip {tip[:10]} does not contain fix commit {fix_sha[:10]} from pre-land review; "
                f"restore the fix or rerun {prog} review {lane_id} --force-reason <why>"
            )
    if not git_ok(main, "merge-base", "--is-ancestor", reviewed_tip, tip):
        return (
            f"lane {lane_id} tip {tip[:10]} does not contain pre-land reviewed commit {reviewed_tip[:10]}; "
            f"rerun {prog} review {lane_id} --force-reason <why>"
        )
    reviewed_tree = rev.reviewed_tree or git(
        main, "rev-parse", "--verify", "--quiet", f"{reviewed_tip}^{{tree}}", check=False
    )
    if fixed_shas and (tip == reviewed_tip or (reviewed_tree and tree == reviewed_tree)):
        return (
            f"lane {lane_id} tree at {tip[:10]} matches the unfixed pre-land reviewed commit "
            f"{reviewed_tip[:10]} despite findings marked fixed; commit the fix or rerun "
            f"{prog} review {lane_id} --force-reason <why>"
        )
    if not fixed_shas and (
        tip == reviewed_tip
        or (
            review_record.OID_RE.fullmatch(reviewed_tree)
            and review_record.OID_RE.fullmatch(tree)
            and tree == reviewed_tree
            and not git(main, "rev-list", "--merges", "-n", "1", f"{reviewed_tip}..{tip}", check=False)
        )
    ):
        return None
    int_head = git(integration, "rev-parse", "--verify", "--quiet", "HEAD", check=False)
    covering = review_record.covering_delta(
        rev.raw,
        reviewed_tip,
        tip,
        target_tree=tree,
        main=main,
        integration_heads=[int_head] if int_head else (),
    )
    if covering is not None:
        delta_verdict = review_record.derive_verdict(
            covering, panel_required=store.project.review_panel_required
        )
        if isinstance(delta_verdict, review_record.PartialPanel):
            missing_list = ", ".join(delta_verdict.missing_members)
            return (
                f"lane {lane_id}'s delta review is incomplete (missing panel members: {missing_list}); "
                f"rerun {prog} review {lane_id} --force-reason <why>"
            )
        if isinstance(delta_verdict, review_record.PartialEvidence):
            reasons_text = "; ".join(delta_verdict.reasons)
            return (
                f"lane {lane_id}'s delta review evidence is incomplete ({reasons_text}); "
                f"rerun {prog} review {lane_id} --force-reason <why>"
            )
        if not isinstance(delta_verdict, (review_record.Complete, review_record.Unmarked)):
            return (
                f"lane {lane_id}'s delta review is not complete ({type(delta_verdict).__name__}); "
                f"rerun {prog} review {lane_id} --force-reason <why>"
            )
        if isinstance(delta_verdict, review_record.Unmarked):
            blocks = store.project.review_blocks
            blocking = [
                f for f in delta_verdict.unmarked
                if review_class.blocks_gate(f.get("severity", "P2"), blocks)
            ]
            if blocking:
                nums = ", ".join(f"#{f['n']}" for f in blocking)
                shown_blocks = (
                    tuple(dict.fromkeys(("P0", *blocks)))
                    if any(f.get("severity") == "P0" for f in blocking)
                    else blocks
                )
                return (
                    f"lane {lane_id}'s delta review has unmarked {'/'.join(shown_blocks)} findings ({nums}): "
                    f"mark each first ({review_record.mark_help(lane_id, prog=prog)})"
                )
        raw_delta_tip = covering.get("tip")
        delta_tip = raw_delta_tip if isinstance(raw_delta_tip, str) else ""
        raw_delta_tree = covering.get("tree")
        delta_tree = (
            raw_delta_tree
            if isinstance(raw_delta_tree, str) and raw_delta_tree
            else (
                git(main, "rev-parse", "--verify", "--quiet", f"{delta_tip}^{{tree}}", check=False)
                if delta_tip
                else ""
            )
        )
        delta_fixed_shas: set[str] = set()
        for finding in delta_verdict.findings:
            raw_mark: Any = finding.get("mark")
            if not isinstance(raw_mark, dict):
                continue
            mark = cast(dict[str, Any], raw_mark)
            if mark.get("kind") != "fixed":
                continue
            merge_sha: Any = mark.get("merge")
            if not isinstance(merge_sha, str) or not review_record.OID_RE.fullmatch(merge_sha):
                return (
                    f"lane {lane_id}'s delta review finding #{finding.get('n')} has an invalid fixed commit SHA; "
                    f"re-mark it or rerun {prog} review {lane_id} --force-reason <why>"
                )
            delta_fixed_shas.add(merge_sha)
        for fix_sha in sorted(delta_fixed_shas):
            if not git_ok(main, "merge-base", "--is-ancestor", fix_sha, tip):
                return (
                    f"lane {lane_id} tip {tip[:10]} does not contain fix commit {fix_sha[:10]} from delta review; "
                    f"restore the fix or rerun {prog} review {lane_id} --force-reason <why>"
                )
        if fixed_shas and reviewed_tree and delta_tree and delta_tree == reviewed_tree:
            return (
                f"lane {lane_id} delta-reviewed tree at {delta_tip[:10]} matches the unfixed pre-land reviewed commit "
                f"{reviewed_tip[:10]} despite findings marked fixed; commit the fix or rerun "
                f"{prog} review {lane_id} --force-reason <why>"
            )
        if delta_fixed_shas and (tip == delta_tip or (delta_tree and tree == delta_tree)):
            return (
                f"lane {lane_id} tree at {tip[:10]} matches the unfixed delta-reviewed commit "
                f"{delta_tip[:10]} despite delta findings marked fixed; commit the fix or rerun "
                f"{prog} review {lane_id} --force-reason <why>"
            )
        return None
    visited: set[str] = set()
    queue: list[str] = [tip]
    unreviewed: list[str] = []
    non_integration_merges: list[str] = []
    while queue:
        sha = queue.pop(0)
        if sha in visited:
            continue
        visited.add(sha)
        if sha == reviewed_tip or git_ok(main, "merge-base", "--is-ancestor", sha, reviewed_tip):
            continue
        parents_proc = subprocess.run(
            ["git", "rev-list", "--parents", "-n", "1", sha],
            cwd=main,
            capture_output=True,
            text=True,
        )
        if parents_proc.returncode != 0:
            return (
                f"lane {lane_id}: could not inspect commit {sha[:10]} since pre-land review at "
                f"{reviewed_tip[:10]}; rerun {prog} review {lane_id} --force-reason <why>"
            )
        parts = parents_proc.stdout.strip().split()
        if not parts:
            return (
                f"lane {lane_id}: could not inspect commit {sha[:10]} since pre-land review at "
                f"{reviewed_tip[:10]}; rerun {prog} review {lane_id} --force-reason <why>"
            )
        parents = parts[1:]
        if len(parents) > 1:
            is_clean, p1 = _is_clean_integration_merge(main, sha, int_head, reviewed_tip)
            if is_clean:
                queue.append(p1)
            else:
                non_integration_merges.append(sha)
            continue
        if not any(git_ok(main, "merge-base", "--is-ancestor", sha, fix_sha) for fix_sha in fixed_shas):
            unreviewed.append(sha)
        queue.extend(parents)
    if non_integration_merges:
        shown = ", ".join(sha[:10] for sha in non_integration_merges[:5]) + (
            f" and {len(non_integration_merges) - 5} more" if len(non_integration_merges) > 5 else ""
        )
        return (
            f"lane {lane_id} has unreviewed merge commits since pre-land review at {reviewed_tip[:10]} "
            f"({shown}); rerun {prog} review {lane_id} --force-reason <why>"
        )
    if unreviewed:
        shown = ", ".join(sha[:10] for sha in unreviewed[:5]) + (
            f" and {len(unreviewed) - 5} more" if len(unreviewed) > 5 else ""
        )
        return (
            f"lane {lane_id} has unreviewed commits since pre-land review at {reviewed_tip[:10]} "
            f"({shown}); mark them as fixes or rerun {prog} review {lane_id} --force-reason <why>"
        )
    return None


def landing_findings(record: Record, store: state.Store) -> tuple[list[LaneFinding], list[LaneFinding]]:
    """The open findings of other unshipped lanes here. A valid parent cannot hold the fix that will resolve its
    findings, and lanes already shipped to `origin/main` are excluded."""
    parents = set(valid_fix_parents(record, store))
    blocks = store.project.review_blocks
    common = record["common_dir"]
    cwd = main_checkout(common) if isinstance(common, str) and os.path.isdir(common) else None
    shipped = review_gate.shipped_ref(cwd, store.project) if cwd else None
    other = (
        r for r in store.lanes()
        if r.get("common_dir") == common
        and r["id"] != record["id"]
        and not (cwd and shipped and review_gate.is_shipped(cwd, r, shipped))
    )
    held: list[LaneFinding] = []
    reported: list[LaneFinding] = []
    for lane, findings in review_record.ReviewRecord.unmarked(store, other):
        for finding in findings:
            if review_class.blocks_gate(finding.get("severity", "P2"), blocks):
                if lane["id"] not in parents:
                    held.append((lane, finding))
            else:
                reported.append((lane, finding))
    return held, reported


def fix_round_commands(
    records: Iterable[Record], alongside: Iterable[str] = (), *, prog: str = "lanefather"
) -> list[str]:
    lines: list[str] = []
    landed: list[Record] = []
    for record in records:
        raw_landed: Any = record.get("landed")
        landing = cast(dict[str, Any], raw_landed) if isinstance(raw_landed, dict) else {}
        if landing.get("merge"):
            landed.append(record)
        else:
            lines.append(
                f"Apply the fix on {record['branch']} and mark {record['id']}'s findings before another land."
            )
    if not landed:
        return lines
    parents = list(dict.fromkeys([*alongside, *(record["id"] for record in landed)]))
    ticket = "<ticket>"
    if len(parents) == 1:
        [parent] = landed
        ticket = parent["ticket"]
        if lifecycle.awaiting_done(parent) and parent.get("worktree") and os.path.isdir(parent["worktree"]):
            lines.append(f"{prog} review {parent['id']} --fix-lane")
    lines.append(f"{prog} start <fix-id> --fix-of {','.join(parents)} --ticket {ticket} --claims <paths> --create")
    return lines
