"""A project's seams: `.lanefather.toml` at the repository top, and the environment settings.

lanefather keeps the lane workflow; a project names what is its own in `.lanefather.toml`: the verify command and
the plan module that the check contract runs, the stamp tool of the full gate, the install and deploy steps after a
promotion, the rule snippets and coding standards a lane brief and a review read. Every key is optional; a
repository without the file gets the defaults below, which suit a project with a `verify.sh` and nothing else.

The environment overrides a setting as LANEFATHER_<NAME>. A project that ran an older lane tool under another
prefix names it as `legacy_env_prefix` (Straylight: STRAYLIGHT_LANE_), and `[env]` maps single variables
(LANEFATHER_LOAD_WAIT = "STRAYLIGHT_LOAD_WAIT"), so the lanes of an older branch keep their settings.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import os
from pathlib import Path
import re
import subprocess
import tomllib
from typing import Any, cast

from .errors import LaneError

CONFIG_NAME = ".lanefather.toml"
# Slotfather's request priorities, and the runs whose priority `[slots.priority]` and LANEFATHER_PRIORITY[_<PHASE>]
# set (lanefather#24).
PRIORITIES = ("interactive", "normal", "batch")
SLOT_PHASES = ("check", "post-merge", "gate", "rerun", "perf")
PRE_PUSH_DEFAULT_SLOTS = 2


@dataclass(frozen=True)
class Lease:
    """An execution's machine budget and request fields; Slotfather owns admission and nested leases. Without a
    priority of its own the lease takes the gate's (slots.phase_priority("gate"), normal when nothing sets it)."""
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
    """The ticket lifecycle (`[tickets]`, lanefather.tickets): each rule is off unless the project turns it on."""
    integrated_label: bool = False
    land_comment: bool = False
    fixes_trailer: bool = False
    release_comment: bool = False
    # The page to try a landed merge on: `{sha}`, `{short}`, `{branch}`, `{ticket}` and `{lane}` are replaced.
    preview: str = ""
    # owner/name for gh; by default the GitHub repository of the origin remote.
    repo: str = ""
    # Umbrella/epic tickets that never get `Fixes #N`, the `integrated` label, or release comments (fathers#64).
    umbrella: tuple[str, ...] = ()

    def enabled(self) -> bool:
        return self.integrated_label or self.land_comment or self.fixes_trailer or self.release_comment


@dataclass(frozen=True)
class ReviewClasses:
    """`[review.classes]` (fathers#252): risk-class path globs, size bounds and post-hoc audit sampling."""
    none: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()
    full: tuple[str, ...] = ()
    double: tuple[str, ...] = ()
    max_lines: int | None = None
    max_files: int | None = None
    audit_every: int = 5

    def has_rules(self) -> bool:
        return bool(
            self.none or self.evidence or self.full or self.double
            or self.max_lines is not None or self.max_files is not None
        )


@dataclass(frozen=True)
class VerifyStep:
    """One declarative verification step from `[[checks.steps]]` (fathers#303)."""
    name: str
    command: tuple[str, ...]
    inputs: tuple[str, ...] = ("**",)
    needs: tuple[str, ...] = ()
    cheap: bool = False
    memory: float | None = None
    timeout: float | None = None
    suite: str = ""  # normalized to `name` when omitted


@dataclass(frozen=True)
class Config:
    path: Path | None = None
    project: str = "this project"
    # How messages name the command: Straylight's shim keeps `tools/lane`.
    command: str = "lanefather"
    state_dir: str = "~/.local/state/lanefather/lanes"
    legacy_env_prefix: str = ""
    # Settings the project's other tools read by their legacy names only (Straylight's janitor, idle watchdog and
    # hooks read STRAYLIGHT_LANE_STATE): a LANEFATHER_ value the legacy name does not carry is refused, so the tools
    # never read two state directories (review of #648, finding 3).
    shared_env: tuple[str, ...] = ()
    env_aliases: tuple[tuple[str, str], ...] = ()
    report_doc: str = "the implementer brief's report block"
    # Where the overall review's ticket goes, in its body ("the #347 queue").
    queue_name: str = "the queue"
    coding_standards: str = "CODING_STANDARDS.md"
    rules_dir: str = ""
    # What steers agents and the reviewer is reviewed even when it is Markdown.
    steering: tuple[str, ...] = (".agents/**", ".claude/**", "CODING_STANDARDS.md", "**/AGENTS.md", "**/CLAUDE.md")
    # Paths every lane may change, never claimed (release notes that merge by union).
    unclaimed: tuple[str, ...] = ()
    # `git -c` settings for land's merge (a union merge driver).
    merge_config: tuple[str, ...] = ()
    # The check contract (#649): verify --changed --base B --plan --json, --checks, --suites, --keep-going, --jobs.
    verify: str = "verify.sh"
    verify_explicit: bool = False
    check_steps: tuple[VerifyStep, ...] = ()
    check_inert: tuple[str, ...] = ()
    check_runner: tuple[str, ...] = ()
    check_canary: tuple[str, ...] = ()
    check_smoke: tuple[str, ...] = ()
    check_slots: int | None = None
    check_worker_memory: float | None = None
    check_prepare: tuple[str, ...] = ()
    plan_module: str = ""
    triage: tuple[str, ...] = ()
    toolchain: tuple[str, ...] = ()
    toolchain_pin: str = ""
    toolchain_name: str = "Rust toolchain"
    # The variables a verify run that queues itself reads: <slot_env>_LABEL, _PRIORITY, _TICKET, _META, _YIELDABLE.
    slot_env: str = "LANEFATHER_SLOT"
    # Check ids (fnmatch patterns) the post-merge smoke leaves to the batch gate: tooling self-tests (fathers#94).
    gate_only: tuple[str, ...] = ()
    # [checks.min_slots] (fathers#173): fnmatch check/suite pattern -> minimum slots a lane check leases.
    min_slots: tuple[tuple[str, int], ...] = ()
    # The severities of an unmarked review finding that hold the batch gate, promote and a publish (fathers#109).
    review_blocks: tuple[str, ...] = ("P1", "P2")
    # [review] panel (fathers#151): the reviewers (model aliases of the models file) that review every lane at once
    # with one prompt on one checkout; empty, the single reviewer. panel_required: a member that gave no answer
    # holds the gate.
    review_panel: tuple[str, ...] = ()
    review_panel_required: bool = False
    review_classes: ReviewClasses = ReviewClasses()
    review_start: str | None = None
    # [done] auto (fathers#157): a lane that becomes finished runs done by itself, and start below the disk floor
    # runs done on the machine's finished lanes; false leaves both to `done`.
    done_auto: bool = True
    # [done] stop_inside (fathers#171): done, drop and gc have Spawnfather stop the unowned processes the lane left
    # in what they remove; unset, a project that names the deprecated [hooks] process_scan gets it.
    done_stop_inside: bool | None = None
    # [slots.priority]: a phase's (or `default`) Slotfather priority, below the environment's (lanefather#24).
    slot_priority: tuple[tuple[str, str], ...] = ()
    cache_name: str = "lanefather"
    worktrees_root: str = ".claude/worktrees"
    lane_targets: tuple[str, ...] = ()
    target_label: str = "Cargo target"
    cache_partitions: str = ""
    cache_depfiles: tuple[str, ...] = ("debug/*.d", "release/*.d")
    specifier: str = "required"
    stamp_tool: str = ""
    stamp_file: str = "verified-trees"
    # [gate] md_source (fathers#308): the Markdown the project ships or builds from (bundled release notes); a change to
    # it needs its own full gate, where other Markdown reuses the stamp of the tree before it.
    md_source: tuple[str, ...] = ()
    pre_push_hook: str = ".githooks/pre-push"
    promoted: tuple[str, ...] = ("dev", "main")
    ship_refuses: str = ""
    ship_refusal: str = "fold it into a release first"
    install: tuple[Step, ...] = ()
    deploy: tuple[Step, ...] = ()
    install_env_drop: tuple[str, ...] = ("LANDING_TOKEN",)
    after_promote: tuple[str, ...] = ()
    process_scan: str = ""
    project_hooks: tuple[tuple[str, str], ...] = ()
    gc_after_remove: tuple[str, ...] = ()
    gc_after_remove_report: bool = False
    # [gc] roots, dirs and branches (fathers#44, fathers#278): the worktrees under managed roots
    # (.claude/worktrees, ~/.t3/worktrees, and optional [gc] roots) gc may collect, by name (a pattern
    # without '/') or by path, or by branch; and the merged branches it deletes.
    gc_roots: tuple[str, ...] = ()
    gc_dirs: tuple[str, ...] = ("agent-*", "lane-*", "t3-*", ".claude/worktrees/*")
    gc_branches: tuple[str, ...] = ("worktree-agent-*", "lane/*", "claude/*", "codex/*", "t3/*")
    # A session worktree (one the agent and lane patterns do not name) that never had a commit of its own may
    # still be open; gc keeps it unless this is set (fathers#44 review).
    gc_collect_uncommitted_sessions: bool = False
    # Ignored paths a session worktree may hold and still be collected: build output its checkout regenerates. Any
    # other ignored file (.env, .claude/settings.local.json, notes) keeps it. Matched against each path component.
    gc_disposable: tuple[str, ...] = ("node_modules", "__pycache__", "target", ".build", "dist", "build", ".venv",
                                      ".turbo", ".next", "storybook-static", "coverage", ".pytest_cache",
                                      ".ruff_cache", ".DS_Store", "artifacts")
    # [gc] log retention (fathers#259): prune finished-lane and non-lane logs under `<state>/logs/` older than
    # `log_max_age_days` days or over `log_max_mb` MiB total; 0 disables each bound.
    gc_log_max_age_days: int = 14
    gc_log_max_mb: int = 256
    admission_provider: str = "legacy"
    # [admission] cap: this repository's lane cap (fathers#149); LANEFATHER_CAP, when valid, wins over it, and
    # without either the cap is derived.
    lane_cap: int | None = None
    tickets: Tickets = Tickets()

    def names(self, name: str) -> list[str]:
        """The variables of setting `name`, first wins: LANEFATHER_<name>, an [env] alias, the legacy prefix's."""
        found = [f"LANEFATHER_{name}"]
        found += [legacy for key, legacy in self.env_aliases if key == f"LANEFATHER_{name}"]
        if self.legacy_env_prefix:
            found.append(self.legacy_env_prefix + name)
        return list(dict.fromkeys(found))

    def lookup(self, name: str) -> tuple[str, str] | None:
        """The first set variable of setting `name` and its value, or None. Two names of one setting with different
        values are refused, as is a shared setting (`shared_env`) set only as LANEFATHER_<name>."""
        names = self.names(name)
        found = [(key, os.environ[key]) for key in names if key in os.environ]
        if not found:
            return None
        if len({value for _, value in found}) > 1:
            raise LaneError(" and ".join(f"{key}={value!r}" for key, value in found)
                            + f" differ: give setting {name} one value")
        if name in self.shared_env and len(names) > 1 and [key for key, _ in found] == [names[0]]:
            raise LaneError(f"{names[0]} is set, but {' or '.join(names[1:])} is not: the project's other tools read "
                            f"only the latter, so set it there (or both, equal)")
        return found[0]

    def env(self, name: str) -> str | None:
        """The value of setting `name` in the environment, or None."""
        found = self.lookup(name)
        return found[1] if found else None

    def env_names(self, name: str) -> str:
        """The variable names of a setting, for messages."""
        return " or ".join(self.names(name))

    @property
    def uses_builtin_verify(self) -> bool:
        """Whether this project uses Lanefather's built-in declarative verify runner (fathers#303)."""
        return bool(self.check_steps) and not self.verify_explicit

    @property
    def min_slots_floor(self) -> int:
        """Highest slot floor declared under `[checks.min_slots]`, or 0 when none is set (fathers#303)."""
        return max((count for _, count in self.min_slots), default=0)

    @property
    def pre_push_slots(self) -> int:
        """Slots requested by `lanefather hooks pre-push`: at least `[checks] slots` (default 2) and
        `min_slots_floor` (fathers#303)."""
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
    _known(table, "slots.priority", (*SLOT_PHASES, "default"))
    for key, value in table.items():
        if value not in PRIORITIES:
            raise LaneError(f"{CONFIG_NAME}: [slots.priority] {key} = {value!r} is not a Slotfather priority; "
                            f"use {', '.join(PRIORITIES)}")
    return tuple(sorted((key, str(value)) for key, value in table.items()))


def _steps(data: dict[str, Any], key: str) -> tuple[Step, ...]:
    raw = data.get(key, [])
    if not isinstance(raw, list):
        raise LaneError(f"{CONFIG_NAME}: {key} must be an array of tables, [[promote.{key}]]")
    steps: list[Step] = []
    for item in raw:  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):  # pyright: ignore[reportUnknownMemberType]
            raise LaneError(f"{CONFIG_NAME}: each {key} step needs a name and an argv")
        table: dict[str, Any] = item  # pyright: ignore[reportUnknownVariableType]
        env = table.get("env", {})
        if not isinstance(env, dict) or not all(isinstance(v, str) for v in env.values()):  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
            raise LaneError(f"{CONFIG_NAME}: {key} step {table['name']}: env must map names to strings")
        env_items: dict[str, str] = env  # pyright: ignore[reportUnknownVariableType]
        argv = _strings(table, "argv", ())
        if not table["name"].strip() or not argv or not argv[0]:
            raise LaneError(f"{CONFIG_NAME}: each {key} step needs a nonempty name and argv")
        steps.append(Step(table["name"], argv, tuple(sorted(env_items.items())), _step_lease(table, table["name"])))
    return tuple(steps)


TOP_KEYS = ("project", "command", "state_dir", "legacy_env_prefix", "shared_env", "report_doc", "queue_name",
            "coding_standards", "rules_dir", "steering", "unclaimed", "merge_config", "checks", "lane", "gate",
            "promote", "hooks", "env", "gc", "admission", "tickets", "slots", "review", "done")
DECLARATIVE_CHECK_KEYS = ("steps", "inert", "runner", "canary", "smoke", "slots", "worker_memory", "prepare")
DECLARATIVE_ONLY_KEYS = tuple(k for k in DECLARATIVE_CHECK_KEYS if k != "slots")
_STEP_NAME_RE = re.compile(r"^[A-Za-z0-9_.:/][A-Za-z0-9_.:/-]*$")
_STEP_KEYS = ("name", "command", "inputs", "needs", "cheap", "memory", "timeout", "suite")

TABLE_KEYS = {
    "admission": ("provider", "cap"),
    "checks": ("verify", "plan_module", "triage", "toolchain", "toolchain_pin", "toolchain_name",
               "slot_env", "gate_only", "min_slots", *DECLARATIVE_CHECK_KEYS),
    "lane": ("cache_name", "worktrees_root", "targets", "target_label", "cache_partitions", "cache_depfiles",
             "specifier"),
    "gate": ("stamp_tool", "stamp_file", "md_source", "pre_push_hook"),
    "promote": ("branches", "ship_refuses", "ship_refusal", "install", "deploy", "install_env_drop", "after"),
    "hooks": ("process_scan", "project"),
    "gc": ("after_remove", "after_remove_report", "roots", "dirs", "branches", "collect_uncommitted_sessions",
           "disposable", "log_max_age_days", "log_max_mb"),
    "tickets": ("integrated_label", "land_comment", "fixes_trailer", "release_comment", "preview", "repo", "umbrella"),
    "slots": ("priority",),
    "review": ("blocks", "panel", "panel_required", "classes", "start"),
    "done": ("auto", "stop_inside"),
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


def _find_cycle(steps: list[VerifyStep]) -> list[str]:
    """Find a cycle path `[a, b, ..., a]` in `steps` (called when Kahn's sort detects a cycle)."""
    deps = {s.name: s.needs for s in steps}
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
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


def _verify_steps(checks: dict[str, Any]) -> tuple[VerifyStep, ...]:
    """Parse and validate `[[checks.steps]]` including unique IDs, valid `needs` targets, and acyclicity."""
    if "steps" not in checks:
        return ()
    raw = checks["steps"]
    if not isinstance(raw, list) or not raw:
        raise LaneError(f"{CONFIG_NAME}: [checks] steps must be a non-empty array of tables, [[checks.steps]]")
    parsed: list[VerifyStep] = []
    seen_names: set[str] = set()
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
        if "inputs" in table:
            inputs = _patterns(table, "inputs", (), f"checks.steps:{raw_name}")
        else:
            inputs = ("**",)
        needs = _strings(table, "needs", ())
        if any(not dep or not _STEP_NAME_RE.fullmatch(dep) for dep in needs):
            raise LaneError(f"{CONFIG_NAME}: [[checks.steps]] {raw_name}: needs entries must be valid step names")
        cheap = table.get("cheap", False)
        if type(cheap) is not bool:
            raise LaneError(f"{CONFIG_NAME}: [[checks.steps]] {raw_name}: cheap must be a boolean")
        memory = _positive_float(table, "memory", f"checks.steps:{raw_name}")
        timeout = _positive_float(table, "timeout", f"checks.steps:{raw_name}")
        if "suite" in table:
            suite = _nonempty(table, "suite", "", f"checks.steps:{raw_name}")
            if not _STEP_NAME_RE.fullmatch(suite):
                raise LaneError(
                    f"{CONFIG_NAME}: [[checks.steps]] {raw_name}: suite must match ^[A-Za-z0-9_.:/][A-Za-z0-9_.:/-]*$"
                )
        else:
            suite = raw_name
        parsed.append(VerifyStep(
            name=raw_name,
            command=command,
            inputs=inputs,
            needs=tuple(dict.fromkeys(needs)),
            cheap=cheap,
            memory=memory,
            timeout=timeout,
            suite=suite,
        ))
    # Validate needs targets and acyclicity (Kahn's topological sort).
    dependents: dict[str, list[str]] = {s.name: [] for s in parsed}
    in_degree: dict[str, int] = {s.name: 0 for s in parsed}
    for step in parsed:
        for dep in step.needs:
            if dep == step.name:
                raise LaneError(f"{CONFIG_NAME}: [[checks.steps]] {step.name}: step cannot depend on itself")
            if dep not in seen_names:
                raise LaneError(f"{CONFIG_NAME}: [[checks.steps]] {step.name}: needs unknown step {dep!r}")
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
    return tuple(parsed)


def _step_refs(checks: dict[str, Any], key: str, known_names: set[str]) -> tuple[str, ...]:
    refs = _strings(checks, key, ())
    for name in refs:
        if name not in known_names:
            raise LaneError(f"{CONFIG_NAME}: [checks] {key} references unknown step {name!r}")
    return tuple(dict.fromkeys(refs))


def _min_slots(checks: dict[str, Any]) -> tuple[tuple[str, int], ...]:
    """`[checks.min_slots]`: fnmatch check/suite pattern -> minimum slot count (fathers#173)."""
    raw = checks.get("min_slots", {})
    if not isinstance(raw, dict):
        raise LaneError(f"{CONFIG_NAME}: [checks.min_slots] must be a table of pattern = positive integer")
    table = cast(dict[str, Any], raw)
    for key, value in table.items():
        if not key or not key.strip() or type(value) is not int or value < 1:
            raise LaneError(f"{CONFIG_NAME}: [checks.min_slots] {key!r} = {value!r} must map a non-empty pattern "
                            "to a positive integer")
    return tuple(sorted((str(key), int(value)) for key, value in table.items()))


def _severities(table: dict[str, Any]) -> tuple[str, ...]:
    """`[review] blocks`: the unmarked finding severities that block (fathers#109), P1 and P2 by default (P0 always
    blocks)."""
    found = _strings(table, "blocks", Config().review_blocks)
    unknown = [s for s in found if s not in ("P0", "P1", "P2", "P3")]
    if unknown:
        raise LaneError(f"{CONFIG_NAME}: [review] blocks takes P0, P1, P2 and P3, not {', '.join(unknown)}")
    return found


def _panel(table: dict[str, Any]) -> tuple[str, ...]:
    """`[review] panel`: distinct model aliases, at least two, or none for the single reviewer (fathers#151)."""
    found = _strings(table, "panel", ())
    if any(not alias.strip() for alias in found) or len(set(found)) != len(found):
        raise LaneError(f"{CONFIG_NAME}: [review] panel takes distinct model aliases of the models file")
    if len(found) == 1:
        raise LaneError(f"{CONFIG_NAME}: [review] panel takes two reviewers or more; one is the single reviewer, "
                        "which the models file chooses")
    return found


def _review_classes(review_table: dict[str, Any]) -> ReviewClasses:
    """`[review.classes]` (fathers#252): globs for none/evidence/full/double, size bounds, and audit_every."""
    raw = review_table.get("classes")
    if raw is None:
        return ReviewClasses()
    if not isinstance(raw, dict):
        raise LaneError(f"{CONFIG_NAME}: [review.classes] must be a table")
    table = cast(dict[str, Any], raw)
    _known(table, "review.classes", ("none", "evidence", "full", "double", "max_lines", "max_files", "audit_every"))
    none_globs = _patterns(table, "none", (), "review.classes")
    evidence_globs = _patterns(table, "evidence", (), "review.classes")
    full_globs = _patterns(table, "full", (), "review.classes")
    double_globs = _patterns(table, "double", (), "review.classes")
    max_lines = table.get("max_lines")
    if max_lines is not None and (type(max_lines) is not int or max_lines < 1):
        raise LaneError(f"{CONFIG_NAME}: [review.classes] max_lines must be a positive integer")
    max_files = table.get("max_files")
    if max_files is not None and (type(max_files) is not int or max_files < 1):
        raise LaneError(f"{CONFIG_NAME}: [review.classes] max_files must be a positive integer")
    audit_every = table.get("audit_every", 5)
    if type(audit_every) is not int or audit_every < 0:
        raise LaneError(f"{CONFIG_NAME}: [review.classes] audit_every must be a non-negative integer")
    return ReviewClasses(
        none=none_globs,
        evidence=evidence_globs,
        full=full_globs,
        double=double_globs,
        max_lines=max_lines,
        max_files=max_files,
        audit_every=audit_every,
    )


def _patterns(table: dict[str, Any], key: str, default: tuple[str, ...], section: str = "gc") -> tuple[str, ...]:
    found = _strings(table, key, default)
    if not all(found):
        raise LaneError(f"{CONFIG_NAME}: [{section}] {key} takes non-empty patterns")
    return found


def _gc_roots(table: dict[str, Any], default: tuple[str, ...]) -> tuple[str, ...]:
    found = _strings(table, "roots", default)
    if any(not entry.strip() for entry in found):
        raise LaneError(f"{CONFIG_NAME}: [gc] roots takes non-empty path strings")
    return found


def _non_negative_int(table: dict[str, Any], key: str, default: int, section: str) -> int:
    value = table.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise LaneError(f"{CONFIG_NAME}: [{section}] {key} must be a non-negative integer")
    return value


def _stamp_file(gate: dict[str, Any], default: str) -> str:
    value = _string(gate, "stamp_file", default)
    if not value or "/" in value or "\\" in value or ".." in value or value.startswith("."):
        raise LaneError(
            f"{CONFIG_NAME}: [gate] stamp_file must be a plain filename without path separators, '..' or leading '.'"
        )
    return value


def _md_source(gate: dict[str, Any]) -> tuple[str, ...]:
    """`[gate] md_source` (fathers#308). A pattern that could match no path is refused: it would leave the Markdown it
    means to the `.md`-only stamp match without a word."""
    raw: Any = gate.get("md_source", [])
    items = cast(list[Any], raw) if isinstance(raw, list) else [raw]
    for item in items:
        if not isinstance(item, str):
            raise LaneError(f"{CONFIG_NAME}: [gate] md_source must be a string or a list of strings")
        segments = [part for part in item.split("/") if part]
        if (not segments or item != item.strip() or item.startswith("!") or "\\" in item
                or any(part in (".", "..") for part in segments) or item.count("{") != item.count("}")):
            raise LaneError(f"{CONFIG_NAME}: [gate] md_source takes path globs relative to the repository top, such as "
                            f"\"release-notes/**\", not {item!r}")
    return tuple(str(item) for item in items)


def _promoted(table: dict[str, Any], default: tuple[str, ...]) -> tuple[str, ...]:
    found = _strings(table, "branches", default)
    if not found or any(not b.strip() or b.startswith("-") or any(c.isspace() for c in b) for b in found):
        raise LaneError(f"{CONFIG_NAME}: [promote] branches takes one or more valid branch names")
    return found


def _known(table: dict[str, Any], name: str, keys: tuple[str, ...]) -> None:
    """Refuse a key lanefather does not read: a typo (`afer`) would otherwise drop a seam without a word."""
    unknown = sorted(set(table) - set(keys))
    if unknown:
        where = f"[{name}] " if name else ""
        raise LaneError(f"{CONFIG_NAME}: {where}has unknown keys {', '.join(unknown)}; known: {', '.join(keys)}")


_UMBRELLA_OWNER = r"[A-Za-z0-9][A-Za-z0-9-]{0,38}"
_UMBRELLA_REPO = r"(?!\.\.?/|\.\.?#)[A-Za-z0-9_.-]{1,100}"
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
    flags: dict[str, bool] = {}
    for key in ("integrated_label", "land_comment", "fixes_trailer", "release_comment"):
        value = table.get(key, False)
        if type(value) is not bool:
            raise LaneError(f"{CONFIG_NAME}: [tickets] {key} must be a boolean")
        flags[key] = value
    repo = _string(table, "repo", "")
    if repo and not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise LaneError(f"{CONFIG_NAME}: [tickets] repo must be owner/name")
    return Tickets(**flags, preview=_string(table, "preview", ""), repo=repo, umbrella=_umbrella(table))


def parse(data: dict[str, Any], path: Path | None = None) -> Config:
    """The config of a parsed `.lanefather.toml`."""
    checks: dict[str, Any] = data.get("checks", {})
    lane: dict[str, Any] = data.get("lane", {})
    gate: dict[str, Any] = data.get("gate", {})
    promote: dict[str, Any] = data.get("promote", {})
    hooks: dict[str, Any] = data.get("hooks", {})
    env: dict[str, Any] = data.get("env", {})
    gc: dict[str, Any] = data.get("gc", {})
    admission: dict[str, Any] = data.get("admission", {})
    tickets: dict[str, Any] = data.get("tickets", {})
    slot_table: dict[str, Any] = data.get("slots", {})
    review: dict[str, Any] = data.get("review", {})
    finish: dict[str, Any] = data.get("done", {})
    for name, table in (("checks", checks), ("lane", lane), ("gate", gate), ("promote", promote), ("hooks", hooks),
                        ("env", env), ("gc", gc), ("admission", admission), ("tickets", tickets),
                        ("slots", slot_table), ("review", review), ("done", finish)):
        if not isinstance(table, dict):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise LaneError(f"{CONFIG_NAME}: [{name}] must be a table")
    if not all(isinstance(v, str) for v in env.values()):
        raise LaneError(f"{CONFIG_NAME}: [env] maps LANEFATHER_<NAME> to the project's variable name")
    _known(data, "", TOP_KEYS)
    for name, table in (("checks", checks), ("lane", lane), ("gate", gate), ("promote", promote),
                        ("hooks", hooks), ("gc", gc), ("admission", admission), ("tickets", tickets),
                        ("slots", slot_table), ("review", review), ("done", finish)):
        _known(table, name, TABLE_KEYS[name])
    for key in ("install", "deploy"):
        steps: list[Any] = promote.get(key, []) if isinstance(promote.get(key), list) else []
        for step in steps:
            if isinstance(step, dict):
                _known(step, f"promote.{key}", ("name", "argv", "env", "lease"))  # pyright: ignore[reportUnknownArgumentType]
    raw_hooks: Any = hooks.get("project", {})
    if not isinstance(raw_hooks, dict):
        raise LaneError(f"{CONFIG_NAME}: [hooks.project] maps hook names to script paths")
    project_hooks = cast(dict[str, Any], raw_hooks)
    if not all(name and isinstance(script, str) and script for name, script in project_hooks.items()):
        raise LaneError(f"{CONFIG_NAME}: [hooks.project] maps hook names to script paths")
    default = Config()
    gc_report = gc.get("after_remove_report", default.gc_after_remove_report)
    if type(gc_report) is not bool:
        raise LaneError(f"{CONFIG_NAME}: after_remove_report must be a boolean")
    uncommitted = gc.get("collect_uncommitted_sessions", default.gc_collect_uncommitted_sessions)
    if type(uncommitted) is not bool:
        raise LaneError(f"{CONFIG_NAME}: [gc] collect_uncommitted_sessions must be a boolean")
    provider = _string(admission, "provider", default.admission_provider)
    if provider not in ("legacy", "slotfather"):
        raise LaneError(".lanefather.toml: admission provider must be legacy or slotfather")
    panel_required = review.get("panel_required", default.review_panel_required)
    if type(panel_required) is not bool:
        raise LaneError(f"{CONFIG_NAME}: [review] panel_required must be a boolean")
    raw_review_start = review.get("start")
    review_start: str | None = None
    if raw_review_start is not None:
        if not isinstance(raw_review_start, str) or raw_review_start not in ("auto", "manual"):
            raise LaneError(f"{CONFIG_NAME}: [review] start must be 'auto' or 'manual'")
        review_start = raw_review_start
    done_auto = finish.get("auto", default.done_auto)
    if type(done_auto) is not bool:
        raise LaneError(f"{CONFIG_NAME}: [done] auto must be a boolean")
    done_stop_inside = finish.get("stop_inside", default.done_stop_inside)
    if done_stop_inside is not None and type(done_stop_inside) is not bool:
        raise LaneError(f"{CONFIG_NAME}: [done] stop_inside must be a boolean")
    lane_cap = admission.get("cap")
    if lane_cap is not None and (type(lane_cap) is not int or lane_cap < 1):
        raise LaneError(f"{CONFIG_NAME}: [admission] cap must be a positive whole number")
    lane_specifier = _string(lane, "specifier", default.specifier)
    if lane_specifier not in ("optional", "required"):
        raise LaneError(f"{CONFIG_NAME}: [lane] specifier must be 'optional' or 'required'")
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
    check_inert = (
        _patterns(checks, "inert", default.check_inert, "checks") if "inert" in checks else default.check_inert
    )
    check_runner = (
        _patterns(checks, "runner", default.check_runner, "checks") if "runner" in checks else default.check_runner
    )
    check_canary = _step_refs(checks, "canary", step_names) if "canary" in checks else default.check_canary
    check_smoke = _step_refs(checks, "smoke", step_names) if "smoke" in checks else default.check_smoke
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
    check_worker_memory = _positive_float(checks, "worker_memory", "checks")
    check_prepare = _argv(checks, "prepare", "checks", allow_empty=True) if "prepare" in checks else ()
    return Config(
        path=path,
        project=_string(data, "project", default.project),
        command=_string(data, "command", default.command),
        state_dir=_string(data, "state_dir", default.state_dir),
        legacy_env_prefix=_string(data, "legacy_env_prefix", default.legacy_env_prefix),
        shared_env=_strings(data, "shared_env", default.shared_env),
        env_aliases=tuple(sorted((k, str(v)) for k, v in env.items())),
        report_doc=_string(data, "report_doc", default.report_doc),
        queue_name=_string(data, "queue_name", default.queue_name),
        coding_standards=_string(data, "coding_standards", default.coding_standards),
        rules_dir=_string(data, "rules_dir", default.rules_dir),
        steering=_strings(data, "steering", default.steering),
        unclaimed=_strings(data, "unclaimed", default.unclaimed),
        merge_config=_strings(data, "merge_config", default.merge_config),
        verify=_string(checks, "verify", default.verify),
        verify_explicit=verify_explicit,
        check_steps=check_steps,
        check_inert=check_inert,
        check_runner=check_runner,
        check_canary=check_canary,
        check_smoke=check_smoke,
        check_slots=check_slots,
        check_worker_memory=check_worker_memory,
        check_prepare=check_prepare,
        plan_module=_string(checks, "plan_module", default.plan_module),
        triage=_strings(checks, "triage", default.triage),
        toolchain=_strings(checks, "toolchain", default.toolchain),
        toolchain_pin=_string(checks, "toolchain_pin", default.toolchain_pin),
        toolchain_name=_string(checks, "toolchain_name", default.toolchain_name) or default.toolchain_name,
        slot_env=_string(checks, "slot_env", default.slot_env),
        gate_only=_strings(checks, "gate_only", default.gate_only),
        min_slots=min_slots,
        review_blocks=_severities(review),
        review_panel=_panel(review),
        review_panel_required=panel_required,
        review_classes=_review_classes(review),
        review_start=review_start,
        done_auto=done_auto,
        done_stop_inside=done_stop_inside,
        slot_priority=_slot_priority(slot_table),
        cache_name=_string(lane, "cache_name", default.cache_name),
        worktrees_root=_nonempty(lane, "worktrees_root", default.worktrees_root, "lane"),
        lane_targets=_strings(lane, "targets", default.lane_targets),
        target_label=_string(lane, "target_label", default.target_label),
        cache_partitions=_string(lane, "cache_partitions", default.cache_partitions),
        cache_depfiles=_patterns(lane, "cache_depfiles", default.cache_depfiles, "lane"),
        specifier=lane_specifier,
        stamp_tool=_string(gate, "stamp_tool", default.stamp_tool),
        stamp_file=_stamp_file(gate, default.stamp_file),
        md_source=_md_source(gate),
        pre_push_hook=_string(gate, "pre_push_hook", default.pre_push_hook),
        promoted=_promoted(promote, default.promoted),
        ship_refuses=_string(promote, "ship_refuses", default.ship_refuses),
        ship_refusal=_string(promote, "ship_refusal", default.ship_refusal),
        install=_steps(promote, "install"),
        deploy=_steps(promote, "deploy"),
        install_env_drop=_strings(promote, "install_env_drop", default.install_env_drop),
        after_promote=_strings(promote, "after", default.after_promote),
        process_scan=_string(hooks, "process_scan", default.process_scan),
        project_hooks=tuple(sorted((str(name), str(script)) for name, script in project_hooks.items())),
        gc_after_remove=_strings(gc, "after_remove", default.gc_after_remove),
        gc_after_remove_report=gc_report,
        gc_roots=_gc_roots(gc, default.gc_roots),
        gc_dirs=_patterns(gc, "dirs", default.gc_dirs),
        gc_branches=_patterns(gc, "branches", default.gc_branches),
        gc_collect_uncommitted_sessions=uncommitted,
        gc_disposable=_patterns(gc, "disposable", default.gc_disposable),
        gc_log_max_age_days=_non_negative_int(gc, "log_max_age_days", default.gc_log_max_age_days, "gc"),
        gc_log_max_mb=_non_negative_int(gc, "log_max_mb", default.gc_log_max_mb, "gc"),
        admission_provider=provider,
        lane_cap=lane_cap,
        tickets=_tickets(tickets),
    )


def find(cwd: str | os.PathLike[str]) -> Path | None:
    """LANEFATHER_CONFIG, else `.lanefather.toml` at the top of the repository `cwd` is in."""
    configured = os.environ.get("LANEFATHER_CONFIG")
    if configured:
        return Path(os.path.expanduser(configured))
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True)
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


DEFAULT = Config()
