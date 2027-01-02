"""A project's seams: `.lanefather.toml` at the repository top, and the environment settings.

Every key is optional; a repository without `.lanefather.toml` gets defaults suitable for a project with a `verify.sh`
or declarative `[[checks.steps]]`. Environment overrides use `LANEFATHER_<NAME>`, with optional `legacy_env_prefix`
and `[env]` aliases.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import math
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tomllib
from typing import Any, cast
import unicodedata

from .errors import LaneError
from .globs import check_glob

CONFIG_NAME = ".lanefather.toml"
PRIORITIES = ("interactive", "normal", "batch")
SLOT_PHASES = ("check", "gate", "perf")
PRE_PUSH_DEFAULT_SLOTS = 2
DEFAULT_STEP_TIMEOUT = 900.0
REPORT_FORMATS = ("junit", "vitest-json")
TICKET_OUTCOMES = ("off", "warn", "required")
# The ledger of trees only the short gate passed: a name of its own, so that no reader of `stamp_file` finds them.
FAST_STAMP_FILE = "fast-verified-trees"
DEAD_TICKET_KEYS = ("integrated_label", "land_comment", "fixes_trailer", "preview")


@dataclass(frozen=True)
class Lease:
    """An execution's machine budget and request fields for Slotfather."""
    slots: int | str
    priority: str | None = None
    ticket: str | None = None


@dataclass(frozen=True)
class Step:
    """One install or deploy step: argv run in the gate worktree, with extra environment. `{sha}`, `{short}` (its
    first 10 characters), `{host}` and `{package}` in either are replaced."""
    name: str
    argv: tuple[str, ...]
    env: tuple[tuple[str, str], ...] = ()
    lease: Lease | None = None


@dataclass(frozen=True)
class Tickets:
    """Ticket rules (`[tickets]`): the outcome gate of a push, and release comments."""
    outcomes: str = "off"
    release_comment: bool = False
    repo: str = ""
    umbrella: tuple[str, ...] = ()
    dead_keys: tuple[str, ...] = ()

    def deprecation(self) -> str | None:
        """One warning for every key that configured the removed `land` command, or None without one."""
        if not self.dead_keys:
            return None
        return (f"{CONFIG_NAME} [tickets] {', '.join(self.dead_keys)}: no longer used since `land` was removed; "
                "delete them, a later version refuses them as unknown")


@dataclass(frozen=True)
class StepReport:
    """The test report a verification step writes: its path in the worktree and one of `REPORT_FORMATS`."""
    path: str
    format: str


@dataclass(frozen=True)
class VerifyStep:
    """One declarative verification step from `[[checks.steps]]`."""
    name: str
    command: tuple[str, ...]
    inputs: tuple[str, ...] = ("**",)
    needs: tuple[str, ...] = ()
    not_with: tuple[str, ...] = ()
    cheap: bool = False
    memory: float | None = None
    timeout: float = DEFAULT_STEP_TIMEOUT
    suite: str = ""
    per_push: bool = False
    report: StepReport | None = None


@dataclass(frozen=True)
class Config:
    path: Path | None = None
    project: str = "this project"
    command: str = "lanefather"
    state_dir: str = "~/.local/state/lanefather/lanes"
    legacy_env_prefix: str = ""
    shared_env: tuple[str, ...] = ()
    env_aliases: tuple[tuple[str, str], ...] = ()
    verify: str = "verify.sh"
    verify_explicit: bool = False
    check_steps: tuple[VerifyStep, ...] = ()
    check_inert: tuple[str, ...] = ()
    check_runner: tuple[str, ...] = ()
    check_canary: tuple[str, ...] = ()
    check_smoke: tuple[str, ...] = ()
    check_fast: tuple[str, ...] = ()
    check_no_rerun: tuple[str, ...] = ()
    check_slots: int | None = None
    check_worker_memory: float | None = None
    check_prepare: tuple[str, ...] = ()
    slot_env: str = "LANEFATHER_SLOT"
    min_slots: tuple[tuple[str, int], ...] = ()
    review_required: bool = False
    review_dispositions: bool = False
    review_ticket_repos: tuple[str, ...] = ()
    slot_priority: tuple[tuple[str, str], ...] = ()
    stamp_tool: str = "builtin"
    stamp_file: str = "verified-trees"
    review_stamp_file: str = "reviewed-trees"
    review_ui_stamp_file: str = "reviewed-ui-trees"
    review_ui_paths: tuple[str, ...] = ()
    md_source: tuple[str, ...] = ()
    pre_push_hook: str = ".githooks/pre-push"
    promoted: tuple[str, ...] = ("dev", "main")
    ship_refuses: str = ""
    ship_refusal: str = "fold it into a release first"
    install: tuple[Step, ...] = ()
    deploy: tuple[Step, ...] = ()
    install_env_drop: tuple[str, ...] = ("LANDING_TOKEN",)
    after_promote: tuple[str, ...] = ()
    tickets: Tickets = Tickets()

    def names(self, name: str) -> list[str]:
        """The variables of setting `name`, first wins: LANEFATHER_<name>, an [env] alias, the legacy prefix's."""
        found = [f"LANEFATHER_{name}"]
        found += [legacy for key, legacy in self.env_aliases if key == f"LANEFATHER_{name}"]
        if self.legacy_env_prefix:
            found.append(self.legacy_env_prefix + name)
        return list(dict.fromkeys(found))

    def lookup(self, name: str) -> tuple[str, str] | None:
        """The first set variable of setting `name` and its value, or None."""
        names = self.names(name)
        found = [(key, os.environ[key]) for key in names if key in os.environ]
        if not found:
            return None
        if len({value for _, value in found}) > 1:
            raise LaneError(" and ".join(f"{key}={value!r}" for key, value in found)
                            + f" differ: give setting {name} one value")
        if name in self.shared_env and len(names) > 1 and [key for key, _ in found] == [names[0]]:
            raise LaneError(f"{names[0]} is set, but {' or '.join(names[1:])} is not: set it there (or both, equal)")
        return found[0]

    def env(self, name: str) -> str | None:
        found = self.lookup(name)
        return found[1] if found else None

    def env_names(self, name: str) -> str:
        return " or ".join(self.names(name))

    @property
    def uses_builtin_verify(self) -> bool:
        """Whether this project uses Lanefather's built-in declarative verify runner."""
        return bool(self.check_steps) and not self.verify_explicit

    @property
    def tree_steps(self) -> tuple[VerifyStep, ...]:
        """The steps that verify a tree: what a full run runs and a verified-tree stamp covers."""
        return tuple(step for step in self.check_steps if not step.per_push)

    @property
    def push_steps(self) -> tuple[VerifyStep, ...]:
        """The `per_push` steps: they check the commits of one push, which no tree stamp speaks for."""
        return tuple(step for step in self.check_steps if step.per_push)

    @property
    def released(self) -> tuple[str, ...]:
        """The promoted branches that only a full stamp made on this platform opens: all but the first of several."""
        return self.promoted[1:] or self.promoted

    @property
    def min_slots_floor(self) -> int:
        return max((count for _, count in self.min_slots), default=0)

    @property
    def pre_push_slots(self) -> int:
        return max(self.check_slots or PRE_PUSH_DEFAULT_SLOTS, self.min_slots_floor)


def _strings(data: dict[str, Any], key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    value = data.get(key, default)
    if isinstance(value, str):
        return (value,)
    if not isinstance(value, (list, tuple)):
        raise LaneError(f"{CONFIG_NAME}: {key} must be a string or a list of strings")
    items = cast(list[Any] | tuple[Any, ...], value)
    if not all(isinstance(v, str) for v in items):
        raise LaneError(f"{CONFIG_NAME}: {key} must be a string or a list of strings")
    return tuple(str(v) for v in items)


def _string(data: dict[str, Any], key: str, default: str) -> str:
    value = data.get(key, default)
    if not isinstance(value, str):
        raise LaneError(f"{CONFIG_NAME}: {key} must be a string")
    return value


def _nonempty(data: dict[str, Any], key: str, default: str, section: str = "") -> str:
    value = _string(data, key, default).strip()
    if not value:
        where = f"[{section}] " if section else ""
        raise LaneError(f"{CONFIG_NAME}: {where}{key} must be a non-empty string")
    return value


def _known(table: dict[str, Any], name: str, keys: tuple[str, ...]) -> None:
    unknown = sorted(set(table) - set(keys))
    if unknown:
        where = f"[{name}] " if name else ""
        raise LaneError(f"{CONFIG_NAME}: {where}has unknown keys {', '.join(unknown)}; known: {', '.join(keys)}")


def _step_lease(table: dict[str, Any], name: str) -> Lease | None:
    if "lease" not in table:
        return None
    raw = table["lease"]
    if not isinstance(raw, dict):
        raise LaneError(f"{CONFIG_NAME}: step {name}: lease must be a table with slots")
    lease = cast(dict[str, Any], raw)
    _known(lease, f"step {name} lease", ("slots", "priority", "ticket"))
    count = lease.get("slots")
    if not ((type(count) is int and count > 0) or count == "all"):
        raise LaneError(f"{CONFIG_NAME}: step {name}: lease slots must be a positive integer or 'all'")
    priority = _string(lease, "priority", "") if "priority" in lease else None
    if priority is not None and priority not in PRIORITIES:
        raise LaneError(f"{CONFIG_NAME}: step {name}: lease priority must be interactive, normal or batch")
    ticket = _string(lease, "ticket", "") if "ticket" in lease else None
    if ticket is not None and (not ticket or len(ticket) > 200 or not ticket.isprintable()):
        raise LaneError(f"{CONFIG_NAME}: step {name}: lease ticket must be a short printable identifier")
    return Lease(count, priority, ticket)


def _slot_priority(slots: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    raw = slots.get("priority", {})
    if not isinstance(raw, dict):
        raise LaneError(f"{CONFIG_NAME}: [slots.priority] must be a table of phase = priority")
    table = cast(dict[str, Any], raw)
    _known(table, "slots.priority", (*SLOT_PHASES, "post-merge", "rerun", "default"))
    for key, value in table.items():
        if value not in PRIORITIES:
            raise LaneError(f"{CONFIG_NAME}: [slots.priority] {key} = {value!r} is not a Slotfather priority; "
                            f"use {', '.join(PRIORITIES)}")
    return tuple(sorted((key, str(value)) for key, value in table.items() if key in (*SLOT_PHASES, "default")))


def _steps(data: dict[str, Any], key: str) -> tuple[Step, ...]:
    raw = data.get(key, [])
    if not isinstance(raw, list):
        raise LaneError(f"{CONFIG_NAME}: {key} must be an array of tables, [[promote.{key}]]")
    steps: list[Step] = []
    for item in cast(list[Any], raw):
        if not isinstance(item, dict) or not isinstance(cast(dict[str, Any], item).get("name"), str):
            raise LaneError(f"{CONFIG_NAME}: each {key} step needs a name and an argv")
        table = cast(dict[str, Any], item)
        _known(table, f"promote.{key}", ("name", "argv", "env", "lease"))
        env = table.get("env", {})
        if not isinstance(env, dict) or not all(isinstance(v, str) for v in cast(dict[str, Any], env).values()):
            raise LaneError(f"{CONFIG_NAME}: {key} step {table['name']}: env must map names to strings")
        env_items = cast(dict[str, str], env)
        argv = _strings(table, "argv", ())
        if not table["name"].strip() or not argv or not argv[0]:
            raise LaneError(f"{CONFIG_NAME}: each {key} step needs a nonempty name and argv")
        steps.append(Step(table["name"], argv, tuple(sorted(env_items.items())), _step_lease(table, table["name"])))
    return tuple(steps)


TOP_KEYS = (
    "project", "command", "state_dir", "legacy_env_prefix", "shared_env",
    "checks", "gate", "promote", "env", "tickets", "slots", "review",
    # Accepted legacy top-level keys (ignored cleanly during migration):
    "report_doc", "queue_name", "coding_standards", "rules_dir", "steering", "unclaimed", "merge_config",
    "lane", "hooks", "gc", "admission", "done",
)
DECLARATIVE_CHECK_KEYS = ("steps", "inert", "runner", "canary", "smoke", "slots", "worker_memory", "prepare")
DECLARATIVE_ONLY_KEYS = tuple(k for k in DECLARATIVE_CHECK_KEYS if k != "slots")
_STEP_NAME_RE = re.compile(r"^[A-Za-z0-9_.:/][A-Za-z0-9_.:/-]*$")
_STEP_KEYS = (
    "name", "command", "inputs", "needs", "not_with", "cheap", "memory", "timeout", "suite", "per_push", "report",
)

TABLE_KEYS = {
    "checks": ("verify", "plan_module", "triage", "toolchain", "toolchain_pin", "toolchain_name",
               "slot_env", "gate_only", "min_slots", "fast", "no_rerun", *DECLARATIVE_CHECK_KEYS),
    "gate": ("stamp_tool", "stamp_file", "review_stamp_file", "review_ui_stamp_file", "review_ui_paths",
             "md_source", "pre_push_hook"),
    "promote": ("branches", "ship_refuses", "ship_refusal", "install", "deploy", "install_env_drop", "after"),
    "tickets": ("outcomes", "release_comment", "repo", "umbrella", *DEAD_TICKET_KEYS),
    "slots": ("priority",),
    "review": ("required", "dispositions", "ticket_repos", "blocks", "panel", "panel_required", "classes", "start"),
}


def _positive_float(table: dict[str, Any], key: str, section: str) -> float | None:
    raw = table.get(key)
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(float(raw)) or float(raw) <= 0:
        raise LaneError(f"{CONFIG_NAME}: [{section}] {key} must be a positive number")
    return float(raw)


def _argv(table: dict[str, Any], key: str, section: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    raw = table.get(key)
    if raw is None:
        if allow_empty:
            return ()
        raise LaneError(f"{CONFIG_NAME}: [{section}] {key} must be a non-empty list of strings")
    if not isinstance(raw, list):
        raise LaneError(f"{CONFIG_NAME}: [{section}] {key} must be a list of strings")
    items = cast(list[Any], raw)
    if not all(isinstance(v, str) for v in items):
        raise LaneError(f"{CONFIG_NAME}: [{section}] {key} must be a list of strings")
    if not items:
        if allow_empty:
            return ()
        raise LaneError(f"{CONFIG_NAME}: [{section}] {key} must be a non-empty list of strings")
    if not str(items[0]).strip():
        raise LaneError(f"{CONFIG_NAME}: [{section}] {key}[0] must be a non-empty executable")
    return tuple(str(v) for v in items)


def _patterns(table: dict[str, Any], key: str, default: tuple[str, ...], section: str = "checks") -> tuple[str, ...]:
    found = _strings(table, key, default)
    if not all(found):
        raise LaneError(f"{CONFIG_NAME}: [{section}] {key} takes non-empty patterns")
    for pattern in found:
        try:
            check_glob(pattern, char_classes=True)
        except LaneError as exc:
            raise LaneError(f"{CONFIG_NAME}: [{section}] {key}: {exc}") from exc
    return found


def _step_report(table: dict[str, Any], section: str) -> StepReport | None:
    if "report" not in table:
        return None
    raw = table["report"]
    if not isinstance(raw, dict):
        raise LaneError(f"{CONFIG_NAME}: [{section}] report must be a table with path and format")
    report = cast(dict[str, Any], raw)
    _known(report, f"{section} report", ("path", "format"))
    path = _nonempty(report, "path", "", f"{section} report")
    pure = PurePosixPath(path)
    if pure.is_absolute() or not pure.parts or ".." in pure.parts or "\\" in path or not path.isprintable():
        raise LaneError(f"{CONFIG_NAME}: [{section}] report path must be a file inside the worktree, not {path!r}")
    kind = _string(report, "format", "")
    if kind not in REPORT_FORMATS:
        raise LaneError(f"{CONFIG_NAME}: [{section}] report format must be one of {', '.join(REPORT_FORMATS)}")
    return StepReport(str(pure), kind)


def _find_cycle(steps: list[VerifyStep]) -> list[str]:
    deps = {s.name: s.needs for s in steps}
    state: dict[str, int] = {}
    trail: list[str] = []

    def dfs(node: str) -> list[str] | None:
        state[node] = 1
        trail.append(node)
        for nxt in deps.get(node, ()):
            nxt_state = state.get(nxt, 0)
            if nxt_state == 1:
                idx = trail.index(nxt)
                return [*trail[idx:], nxt]
            if nxt_state == 0:
                found = dfs(nxt)
                if found is not None:
                    return found
        trail.pop()
        state[node] = 2
        return None

    for step in steps:
        if state.get(step.name, 0) == 0:
            found = dfs(step.name)
            if found is not None:
                return found
    return [steps[0].name, steps[0].name]


def _check_not_with(steps: Sequence[VerifyStep]) -> None:
    """Refuse a `not_with` on an unknown step, on the step itself, or on one a direct `needs` already keeps apart.

    A pair joined only through other steps may say it: `verify --checks` can select the two without what joins them.
    """
    needs = {step.name: step.needs for step in steps}
    for step in steps:
        where = f"{CONFIG_NAME}: [[checks.steps]] {step.name}"
        for other in step.not_with:
            if other == step.name:
                raise LaneError(f"{where}: not_with cannot name the step itself")
            if other not in needs:
                raise LaneError(f"{where}: not_with unknown step {other!r}")
            for one, dep in ((step.name, other), (other, step.name)):
                if dep in needs[one]:
                    raise LaneError(f"{where}: not_with {other!r} adds nothing: {one} needs {dep}, which already "
                                    "keeps them apart")


def _verify_steps(checks: dict[str, Any]) -> tuple[VerifyStep, ...]:
    if "steps" not in checks:
        return ()
    raw = checks["steps"]
    if not isinstance(raw, list) or not raw:
        raise LaneError(f"{CONFIG_NAME}: [checks] steps must be a non-empty array of tables, [[checks.steps]]")
    parsed: list[VerifyStep] = []
    seen_names: set[str] = set()
    reports: dict[str, str] = {}
    for index, item in enumerate(cast(list[Any], raw)):
        if not isinstance(item, dict):
            raise LaneError(f"{CONFIG_NAME}: [[checks.steps]] entry #{index + 1} must be a table")
        table = cast(dict[str, Any], item)
        _known(table, "checks.steps", _STEP_KEYS)
        raw_name = table.get("name")
        if not isinstance(raw_name, str) or not _STEP_NAME_RE.fullmatch(raw_name):
            raise LaneError(
                f"{CONFIG_NAME}: [[checks.steps]] entry #{index + 1} name must match ^[A-Za-z0-9_.:/-]+$"
            )
        if raw_name in seen_names:
            raise LaneError(f"{CONFIG_NAME}: [[checks.steps]] duplicate step name {raw_name!r}")
        seen_names.add(raw_name)
        command = _argv(table, "command", f"checks.steps:{raw_name}", allow_empty=False)
        inputs = _patterns(table, "inputs", (), f"checks.steps:{raw_name}") if "inputs" in table else ("**",)
        needs = _strings(table, "needs", ())
        if any(not dep or not _STEP_NAME_RE.fullmatch(dep) for dep in needs):
            raise LaneError(f"{CONFIG_NAME}: [[checks.steps]] {raw_name}: needs entries must be valid step names")
        not_with = _strings(table, "not_with", ())
        if any(not _STEP_NAME_RE.fullmatch(other) for other in not_with):
            raise LaneError(f"{CONFIG_NAME}: [[checks.steps]] {raw_name}: not_with entries must be valid step names")
        cheap = table.get("cheap", False)
        if type(cheap) is not bool:
            raise LaneError(f"{CONFIG_NAME}: [[checks.steps]] {raw_name}: cheap must be a boolean")
        per_push = table.get("per_push", False)
        if type(per_push) is not bool:
            raise LaneError(f"{CONFIG_NAME}: [[checks.steps]] {raw_name}: per_push must be a boolean")
        if per_push and "inputs" in table:
            raise LaneError(f"{CONFIG_NAME}: [[checks.steps]] {raw_name}: a per_push step takes no inputs: it runs on "
                            "every push, since a path changed and changed back is in no diff")
        memory = _positive_float(table, "memory", f"checks.steps:{raw_name}")
        timeout = _positive_float(table, "timeout", f"checks.steps:{raw_name}") or DEFAULT_STEP_TIMEOUT
        if "suite" in table:
            suite = _nonempty(table, "suite", "", f"checks.steps:{raw_name}")
            if not _STEP_NAME_RE.fullmatch(suite):
                raise LaneError(
                    f"{CONFIG_NAME}: [[checks.steps]] {raw_name}: suite must match ^[A-Za-z0-9_.:/][A-Za-z0-9_.:/-]*$"
                )
        else:
            suite = raw_name
        report = _step_report(table, f"checks.steps:{raw_name}")
        if report is not None:
            other = reports.setdefault(_folded(report.path), raw_name)
            if other != raw_name:
                raise LaneError(f"{CONFIG_NAME}: [[checks.steps]] {raw_name}: report path {report.path!r} is also "
                                f"the one of {other}; each step needs its own")
        parsed.append(VerifyStep(
            name=raw_name, command=command, inputs=inputs, needs=tuple(dict.fromkeys(needs)),
            not_with=tuple(dict.fromkeys(not_with)), cheap=cheap, memory=memory, timeout=timeout, suite=suite,
            per_push=per_push, report=report,
        ))
    if all(s.per_push for s in parsed):
        raise LaneError(f"{CONFIG_NAME}: [[checks.steps]] needs a step without per_push: nothing else verifies a tree")
    per_push_names = {s.name for s in parsed if s.per_push}
    dependents: dict[str, list[str]] = {s.name: [] for s in parsed}
    in_degree: dict[str, int] = {s.name: 0 for s in parsed}
    for step in parsed:
        for dep in step.needs:
            if dep == step.name:
                raise LaneError(f"{CONFIG_NAME}: [[checks.steps]] {step.name}: step cannot depend on itself")
            if dep not in seen_names:
                raise LaneError(f"{CONFIG_NAME}: [[checks.steps]] {step.name}: needs unknown step {dep!r}")
            if step.per_push != (dep in per_push_names):
                raise LaneError(f"{CONFIG_NAME}: [[checks.steps]] {step.name}: needs {dep!r}, but a per_push step and "
                                "one that verifies the tree never run together")
            dependents[dep].append(step.name)
            in_degree[step.name] += 1
    ready = [s.name for s in parsed if in_degree[s.name] == 0]
    visited = 0
    while ready:
        current = ready.pop(0)
        visited += 1
        for nxt in dependents[current]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                ready.append(nxt)
    if visited < len(parsed):
        cycle = _find_cycle(parsed)
        raise LaneError(f"{CONFIG_NAME}: [[checks.steps]] dependency cycle: {' -> '.join(cycle)}")
    _check_not_with(parsed)
    return tuple(parsed)


def _step_refs(checks: dict[str, Any], key: str, known_names: set[str]) -> tuple[str, ...]:
    refs = _strings(checks, key, ())
    for name in refs:
        if name not in known_names:
            raise LaneError(f"{CONFIG_NAME}: [checks] {key} references unknown step {name!r}")
    return tuple(dict.fromkeys(refs))


def _check_names(checks: dict[str, Any], key: str, steps: Sequence[VerifyStep]) -> tuple[str, ...]:
    """Steps or suites of `[[checks.steps]]`, or the suites a `verify` script takes as `--suites`."""
    names = tuple(dict.fromkeys(_strings(checks, key, ())))
    known = {name for step in steps if not step.per_push for name in (step.name, step.suite)}
    for name in names:
        if not _STEP_NAME_RE.fullmatch(name):
            raise LaneError(f"{CONFIG_NAME}: [checks] {key} takes step or suite names, not {name!r}")
        if steps and name not in known:
            raise LaneError(f"{CONFIG_NAME}: [checks] {key} names no step or suite that verifies a tree: {name!r}")
    return names


def _no_rerun(checks: dict[str, Any], steps: Sequence[VerifyStep]) -> tuple[str, ...]:
    """Steps or suites of `[[checks.steps]]`, or the ids and suites that a `verify` script reports, in any form."""
    if steps:
        return _check_names(checks, "no_rerun", steps)
    names = tuple(dict.fromkeys(_strings(checks, "no_rerun", ())))
    if any(name != name.strip() or not name for name in names):
        raise LaneError(f"{CONFIG_NAME}: [checks] no_rerun takes check ids or suites, not blanks: {names!r}")
    return names


def _min_slots(checks: dict[str, Any]) -> tuple[tuple[str, int], ...]:
    raw = checks.get("min_slots", {})
    if not isinstance(raw, dict):
        raise LaneError(f"{CONFIG_NAME}: [checks.min_slots] must be a table of pattern = positive integer")
    table = cast(dict[str, Any], raw)
    for key, value in table.items():
        if not key or not key.strip() or type(value) is not int or value < 1:
            raise LaneError(f"{CONFIG_NAME}: [checks.min_slots] {key!r} = {value!r} must map a non-empty pattern "
                            "to a positive integer")
    return tuple(sorted((str(key), int(value)) for key, value in table.items()))


def _stamp_file(gate: dict[str, Any], key: str, default: str) -> str:
    value = _string(gate, key, default)
    if not value or "/" in value or "\\" in value or ".." in value or value.startswith("."):
        raise LaneError(
            f"{CONFIG_NAME}: [gate] {key} must be a plain filename without path separators, '..' or leading '.'"
        )
    return value


def _path_globs(gate: dict[str, Any], key: str, example: str) -> tuple[str, ...]:
    raw: Any = gate.get(key, [])
    items = cast(list[Any], raw) if isinstance(raw, list) else [raw]
    for item in items:
        if not isinstance(item, str):
            raise LaneError(f"{CONFIG_NAME}: [gate] {key} must be a string or a list of strings")
        segments = [part for part in item.split("/") if part]
        if (not segments or item != item.strip() or item.startswith("!") or "\\" in item
                or any(part in (".", "..") for part in segments) or item.count("{") != item.count("}")):
            raise LaneError(f"{CONFIG_NAME}: [gate] {key} takes path globs relative to the repository top, such as "
                            f"\"{example}\", not {item!r}")
    return tuple(str(item) for item in items)


def _folded(name: str) -> str:
    """A file name as macOS compares it (APFS): neither case nor Unicode composition tells two apart."""
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", name).casefold())


def _stamp_files(gate: dict[str, Any], default: Config) -> dict[str, str]:
    """The ledger file of each stamp kind, all different files: a stamp of one kind is never another's."""
    files = {
        "stamp_file": _stamp_file(gate, "stamp_file", default.stamp_file),
        "review_stamp_file": _stamp_file(gate, "review_stamp_file", default.review_stamp_file),
        "review_ui_stamp_file": _stamp_file(gate, "review_ui_stamp_file", default.review_ui_stamp_file),
    }
    seen: dict[str, str] = {}
    for key, value in files.items():
        folded = _folded(value)
        if folded == _folded(FAST_STAMP_FILE):
            raise LaneError(f"{CONFIG_NAME}: [gate] {key} ({value!r}) is the ledger of the short gate's stamps")
        if folded in seen:
            other = seen[folded]
            raise LaneError(
                f"{CONFIG_NAME}: [gate] {key} ({value!r}) must differ from {other} ({files[other]!r}) in more than "
                "case: each kind of stamp has its own ledger, and one never stands in for another"
            )
        seen[folded] = key
    return files


def _promoted(table: dict[str, Any], default: tuple[str, ...]) -> tuple[str, ...]:
    found = _strings(table, "branches", default)
    if not found or any(not b.strip() or b.startswith("-") or any(c.isspace() for c in b) for b in found):
        raise LaneError(f"{CONFIG_NAME}: [promote] branches takes one or more valid branch names")
    return found


_UMBRELLA_OWNER = r"[A-Za-z0-9][A-Za-z0-9-]{0,38}"
_REPO_NAME = r"[A-Za-z0-9_.-]{1,100}"
_UMBRELLA_REPO = rf"(?!\.\.?/|\.\.?#){_REPO_NAME}"
_UMBRELLA_FOREIGN = re.compile(rf"^({_UMBRELLA_OWNER})/({_UMBRELLA_REPO})#([1-9]\d*)$")
_UMBRELLA_URL = re.compile(rf"^https://github\.com/({_UMBRELLA_OWNER})/({_UMBRELLA_REPO})/issues/([1-9]\d*)/?$")
_UMBRELLA_LOCAL = re.compile(r"^#?([1-9]\d*)$")


def _umbrella_ref(value: Any) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        if value < 1:
            raise LaneError(
                f"{CONFIG_NAME}: [tickets] umbrella entry {value!r} must be a positive integer or ticket reference"
            )
        return f"{value}"
    if isinstance(value, str):
        given = value.strip()
        found = _UMBRELLA_FOREIGN.match(given) or _UMBRELLA_URL.match(given)
        if found:
            owner, name, number = found.groups()
            return f"{owner}/{name}#{number}"
        local = _UMBRELLA_LOCAL.match(given)
        if local:
            return local.group(1)
        raise LaneError(
            f"{CONFIG_NAME}: [tickets] umbrella entry {value!r} must be a positive integer, #N, owner/repo#N, "
            "or GitHub issue URL"
        )
    raise LaneError(
        f"{CONFIG_NAME}: [tickets] umbrella entry {value!r} must be a positive integer or ticket reference string"
    )


def _umbrella(table: dict[str, Any]) -> tuple[str, ...]:
    raw = table.get("umbrella")
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise LaneError(f"{CONFIG_NAME}: [tickets] umbrella must be a list of ticket numbers or owner/repo#N strings")
    items = cast(list[Any] | tuple[Any, ...], raw)
    parsed: list[str] = []
    seen: set[str] = set()
    for item in items:
        normalized = _umbrella_ref(item)
        key = normalized.lower()
        if key not in seen:
            seen.add(key)
            parsed.append(normalized)
    return tuple(parsed)


def _tickets(table: dict[str, Any]) -> Tickets:
    outcomes = table.get("outcomes", "off")
    if not isinstance(outcomes, str) or outcomes not in TICKET_OUTCOMES:
        raise LaneError(f"{CONFIG_NAME}: [tickets] outcomes must be one of {', '.join(TICKET_OUTCOMES)}")
    release_comment = table.get("release_comment", False)
    if type(release_comment) is not bool:
        raise LaneError(f"{CONFIG_NAME}: [tickets] release_comment must be a boolean")
    repo = _string(table, "repo", "")
    if repo and not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise LaneError(f"{CONFIG_NAME}: [tickets] repo must be owner/name")
    return Tickets(
        outcomes=outcomes,
        release_comment=release_comment,
        repo=repo,
        umbrella=_umbrella(table),
        dead_keys=tuple(key for key in DEAD_TICKET_KEYS if key in table),
    )


def parse(data: dict[str, Any], path: Path | None = None) -> Config:
    """The config of a parsed `.lanefather.toml`."""
    checks: dict[str, Any] = data.get("checks", {})
    gate: dict[str, Any] = data.get("gate", {})
    promote: dict[str, Any] = data.get("promote", {})
    env: dict[str, Any] = data.get("env", {})
    tickets: dict[str, Any] = data.get("tickets", {})
    slot_table: dict[str, Any] = data.get("slots", {})
    review: dict[str, Any] = data.get("review", {})
    for name, table in (("checks", checks), ("gate", gate), ("promote", promote), ("env", env),
                        ("tickets", tickets), ("slots", slot_table), ("review", review)):
        if not isinstance(table, dict):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise LaneError(f"{CONFIG_NAME}: [{name}] must be a table")
    if not all(isinstance(v, str) for v in env.values()):
        raise LaneError(f"{CONFIG_NAME}: [env] maps LANEFATHER_<NAME> to the project's variable name")
    _known(data, "", TOP_KEYS)
    for name, table in (("checks", checks), ("gate", gate), ("promote", promote),
                        ("tickets", tickets), ("slots", slot_table), ("review", review)):
        _known(table, name, TABLE_KEYS[name])
    default = Config()
    review_required = review.get("required", default.review_required)
    if type(review_required) is not bool:
        raise LaneError(f"{CONFIG_NAME}: [review] required must be a boolean")
    review_dispositions = review.get("dispositions", default.review_dispositions)
    if type(review_dispositions) is not bool:
        raise LaneError(f"{CONFIG_NAME}: [review] dispositions must be a boolean")
    if review_dispositions and not review_required:
        raise LaneError(f"{CONFIG_NAME}: [review] dispositions = true needs required = true")
    review_ticket_repos = _strings(review, "ticket_repos", default.review_ticket_repos)
    for repo in review_ticket_repos:
        if not re.fullmatch(rf"{_UMBRELLA_OWNER}/(?!\.\.?$){_REPO_NAME}", repo):
            raise LaneError(f"{CONFIG_NAME}: [review] ticket_repos takes owner/name entries, not {repo!r}")
    verify_explicit = "verify" in checks
    has_declarative = any(key in checks for key in DECLARATIVE_ONLY_KEYS)
    if verify_explicit and has_declarative:
        raise LaneError(
            f"{CONFIG_NAME}: [checks] cannot combine custom 'verify' with declarative '[[checks.steps]]' settings"
        )
    if has_declarative and "steps" not in checks:
        raise LaneError(
            f"{CONFIG_NAME}: [checks] declarative keys require at least one [[checks.steps]] entry"
        )
    check_steps = _verify_steps(checks)
    step_names = {s.name for s in check_steps}
    check_inert = _patterns(checks, "inert", default.check_inert, "checks") if "inert" in checks else ()
    check_runner = _patterns(checks, "runner", default.check_runner, "checks") if "runner" in checks else ()
    check_canary = _step_refs(checks, "canary", step_names) if "canary" in checks else ()
    check_smoke = _step_refs(checks, "smoke", step_names) if "smoke" in checks else ()
    for key, refs in (("canary", check_canary), ("smoke", check_smoke)):
        for step in check_steps:
            if step.per_push and step.name in refs:
                raise LaneError(f"{CONFIG_NAME}: [checks] {key} cannot name the per_push step {step.name!r}")
    raw_check_slots = checks.get("slots")
    if raw_check_slots is not None and (type(raw_check_slots) is not int or raw_check_slots < 1):
        raise LaneError(f"{CONFIG_NAME}: [checks] slots must be a positive integer")
    check_slots: int | None = raw_check_slots
    min_slots = _min_slots(checks)
    if check_slots is not None and min_slots:
        pattern, floor = max(min_slots, key=lambda item: item[1])
        if check_slots < floor:
            raise LaneError(
                f"{CONFIG_NAME}: [checks] slots = {check_slots} is below the [checks.min_slots] floor "
                f"{floor} ({pattern!r})"
            )
    check_fast = _check_names(checks, "fast", check_steps)
    check_no_rerun = _no_rerun(checks, check_steps)
    stamp_tool = _string(gate, "stamp_tool", default.stamp_tool)
    if check_fast and stamp_tool not in ("", default.stamp_tool):
        raise LaneError(f"{CONFIG_NAME}: [checks] fast needs the built-in [gate] stamp_tool, not {stamp_tool!r}")
    check_worker_memory = _positive_float(checks, "worker_memory", "checks")
    check_prepare = _argv(checks, "prepare", "checks", allow_empty=True) if "prepare" in checks else ()
    stamp_files = _stamp_files(gate, default)
    return Config(
        path=path,
        project=_string(data, "project", default.project),
        command=_string(data, "command", default.command),
        state_dir=_string(data, "state_dir", default.state_dir),
        legacy_env_prefix=_string(data, "legacy_env_prefix", default.legacy_env_prefix),
        shared_env=_strings(data, "shared_env", default.shared_env),
        env_aliases=tuple(sorted((k, str(v)) for k, v in env.items())),
        verify=_string(checks, "verify", default.verify),
        verify_explicit=verify_explicit,
        check_steps=check_steps,
        check_inert=check_inert,
        check_runner=check_runner,
        check_canary=check_canary,
        check_smoke=check_smoke,
        check_fast=check_fast,
        check_no_rerun=check_no_rerun,
        check_slots=check_slots,
        check_worker_memory=check_worker_memory,
        check_prepare=check_prepare,
        slot_env=_string(checks, "slot_env", default.slot_env),
        min_slots=min_slots,
        review_required=review_required,
        review_dispositions=review_dispositions,
        review_ticket_repos=review_ticket_repos,
        slot_priority=_slot_priority(slot_table),
        stamp_tool=stamp_tool,
        stamp_file=stamp_files["stamp_file"],
        review_stamp_file=stamp_files["review_stamp_file"],
        review_ui_stamp_file=stamp_files["review_ui_stamp_file"],
        review_ui_paths=_path_globs(gate, "review_ui_paths", "apps/web/**"),
        md_source=_path_globs(gate, "md_source", "release-notes/**"),
        pre_push_hook=_string(gate, "pre_push_hook", default.pre_push_hook),
        promoted=_promoted(promote, default.promoted),
        ship_refuses=_string(promote, "ship_refuses", default.ship_refuses),
        ship_refusal=_string(promote, "ship_refusal", default.ship_refusal),
        install=_steps(promote, "install"),
        deploy=_steps(promote, "deploy"),
        install_env_drop=_strings(promote, "install_env_drop", default.install_env_drop),
        after_promote=_strings(promote, "after", default.after_promote),
        tickets=_tickets(tickets),
    )


def find(cwd: str | os.PathLike[str]) -> Path | None:
    """LANEFATHER_CONFIG, else `.lanefather.toml` at the top of the repository `cwd` is in."""
    configured = os.environ.get("LANEFATHER_CONFIG")
    if configured:
        return Path(os.path.expanduser(configured))
    try:
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True)
    except FileNotFoundError:
        return None
    if top.returncode:
        return None
    path = Path(top.stdout.strip()) / CONFIG_NAME
    return path if path.is_file() else None


def load(path: Path | None) -> Config:
    if path is None:
        return Config()
    try:
        data = tomllib.loads(path.read_text())
    except FileNotFoundError:
        raise LaneError(f"no config at {path}") from None
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise LaneError(f"{path}: {error}") from None
    return parse(data, path.resolve())


def loads(text: str) -> Config:
    """The config of `.lanefather.toml` text that is no file here, such as the one a commit holds."""
    try:
        return parse(tomllib.loads(text))
    except tomllib.TOMLDecodeError as error:
        raise LaneError(f"{CONFIG_NAME}: {error}") from None


DEFAULT = Config()
