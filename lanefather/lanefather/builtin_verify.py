"""Built-in declarative verification planner and step runner (`[[checks.steps]]`, fathers#303).

Repositories without a custom `verify.sh` declare their verification steps directly in `.lanefather.toml`.
This module implements (its path globs are `lanefather.globs`, with character classes):
- Changed-path planning (`build_plan`) with `inert`, `runner`, fail-closed `unowned`, and transitive `needs` closure
- Parallel DAG execution with wave-0 `canary` barrier, `cheap`-first ordering, `worker_memory` admission throttling,
  `not_with` exclusion between steps (fathers#332), the longest wait of a ready step and its reason (fathers#334),
  per-step process-group timeouts, optional `prepare` command, Slotfather self-leasing, `report.json` output, and
  verified-tree stamping on full runs.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import contextlib
from dataclasses import dataclass
import datetime
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from types import FrameType
from typing import IO, Any, cast
import uuid

from . import config, failures, gitops, slots, stamp, state, step_reports
from .errors import LaneError, LaneUsageError
from .globs import matches_any, normalize_relpath

CAPABILITIES: tuple[str, ...] = ("base",)
_POLL_INTERVAL = 0.02
_KILL_GRACE_SECONDS = 5.0
_LONG_WAIT_SECONDS = 30.0
_HOLD_TEXT = {
    "memory": "memory (worker_memory)",
    "not_with": "{step} (not_with)",
    "canary": "the canary steps",
    "jobs": "a free job",
    "yield": "the slots it yielded to another run",
}
YIELD_ENV = "SLOTFATHER_YIELD"
_ADDED_PYTHONPATH_ENV = "_LANEFATHER_ADDED_PYTHONPATH"
SKIP_REPORT_ARCHIVE_ENV = "_LANEFATHER_SKIP_REPORT_ARCHIVE"
PUSH_BASE_ENV = "LANEFATHER_PUSH_BASE"
PUSH_HEAD_ENV = "LANEFATHER_PUSH_HEAD"
PUSH_RANGE_ENV = "LANEFATHER_PUSH_RANGE"
_OID_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def checkout_config(root: Path, fallback: config.Config) -> config.Config:
    """Load `<root>/.lanefather.toml` when present so a checkout plans and runs its own tree's rules."""
    local = root / config.CONFIG_NAME
    if local.is_file():
        return config.load(local)
    return fallback


def python_module_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return an environment with this `lanefather` package root on `PYTHONPATH` for `python3 -P -m lanefather`."""
    pkg_root = str(Path(__file__).resolve().parent.parent)
    out = dict(os.environ if env is None else env)
    existing = out.get("PYTHONPATH", "")
    parts = [p for p in existing.split(os.pathsep) if p]
    if pkg_root not in parts:
        out["PYTHONPATH"] = os.pathsep.join([pkg_root, *parts]) if parts else pkg_root
        out[_ADDED_PYTHONPATH_ENV] = pkg_root
    return out


def step_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return an environment for child steps with any Lanefather-injected internal variables stripped.

    The pushed range goes too: a step whose result stamps a tree must not depend on one push (`push_env` adds it back).
    So does the yield request: only the runner that holds the lease knows when none of its steps runs.
    """
    out = dict(os.environ if env is None else env)
    added = out.pop(_ADDED_PYTHONPATH_ENV, "")
    for name in (SKIP_REPORT_ARCHIVE_ENV, YIELD_ENV, PUSH_BASE_ENV, PUSH_HEAD_ENV, PUSH_RANGE_ENV):
        out.pop(name, None)
    if added and "PYTHONPATH" in out:
        parts = [p for p in out["PYTHONPATH"].split(os.pathsep) if p and p != added]
        if parts:
            out["PYTHONPATH"] = os.pathsep.join(parts)
        else:
            out.pop("PYTHONPATH", None)
    return out


def push_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """The pushed range a `per_push` step reads, from the `LANEFATHER_PUSH_BASE` and `LANEFATHER_PUSH_HEAD` in `env`.

    A base of zeros, as Git writes it, means the remote is known to have none of the commits. `LANEFATHER_PUSH_RANGE`
    is then the head alone, which `git log` reads as its whole history: `..<head>` would silently be no commit at all.
    """
    source = os.environ if env is None else env
    base, head = source.get(PUSH_BASE_ENV, ""), source.get(PUSH_HEAD_ENV, "")
    if not _OID_RE.fullmatch(base) or not _OID_RE.fullmatch(head) or not head.strip("0"):
        raise LaneError(f"verify: a per_push step needs the pushed range: set {PUSH_BASE_ENV} (zeros when the remote "
                        f"has none of it) and {PUSH_HEAD_ENV} to full commit ids")
    return {PUSH_BASE_ENV: base, PUSH_HEAD_ENV: head, PUSH_RANGE_ENV: f"{base}..{head}" if base.strip("0") else head}


def _matches_any(patterns: Sequence[str], path: str) -> bool:
    return matches_any(patterns, path, char_classes=True)


def default_base(root: Path, project: config.Config) -> str:
    """Default comparison base: merge-base with `origin/<promoted[0]>`, `<promoted[0]>`, or `HEAD~1`."""
    candidates: list[str] = []
    if project.promoted:
        primary = project.promoted[0]
        candidates.extend([f"origin/{primary}", primary])
    for ref in candidates:
        base = gitops.git(root, "merge-base", "HEAD", ref, check=False)
        if base:
            return base
    prev = gitops.git(root, "rev-parse", "--verify", "--quiet", "HEAD~1", check=False)
    if prev:
        return prev
    raise LaneError("verify: cannot determine comparison base; pass --base REF")


def _git_paths(root: Path, *args: str) -> list[str]:
    result = subprocess.run(
        ["git", "-C", str(root), "-c", "core.quotePath=false", *args],
        capture_output=True,
    )
    if result.returncode != 0:
        err = result.stderr.decode("utf-8", errors="replace").strip()
        raise LaneError(f"git {' '.join(args)} in {root}: {err}")
    return [
        normalize_relpath(part.decode("utf-8", errors="surrogateescape"))
        for part in result.stdout.split(b"\x00")
        if part
    ]


def changed_paths(root: Path, base: str, *, include_working_tree: bool = False) -> list[str]:
    """Repo-relative changed paths since `base` (optionally including dirty tracked and untracked files)."""
    found: set[str] = set(_git_paths(root, "diff", "--no-renames", "--name-only", "-z", base, "HEAD", "--"))
    if include_working_tree:
        found.update(_git_paths(root, "diff", "--no-renames", "--name-only", "-z", "HEAD", "--"))
        found.update(_git_paths(root, "ls-files", "--others", "--exclude-standard", "-z"))
    return sorted(p for p in found if p)


def _needs_closure(steps: Sequence[config.VerifyStep], initial: Iterable[str]) -> set[str]:
    """Transitive `needs` closure for `initial` step names."""
    by_name = {s.name: s for s in steps}
    selected = {name for name in initial if name in by_name}
    changed = True
    while changed:
        changed = False
        for name in list(selected):
            for dep in by_name[name].needs:
                if dep in by_name and dep not in selected:
                    selected.add(dep)
                    changed = True
    return selected


def _exclusions(steps: Sequence[config.VerifyStep]) -> dict[str, set[str]]:
    """For each of `steps`, those of them it never runs beside: `not_with`, read from either side."""
    excluded: dict[str, set[str]] = {step.name: set() for step in steps}
    for step in steps:
        for other in step.not_with:
            if other in excluded:
                excluded[step.name].add(other)
                excluded[other].add(step.name)
    return excluded


def _plan_rows(
    steps: Sequence[config.VerifyStep], step_paths: Mapping[str, Sequence[str]] | None = None
) -> list[dict[str, Any]]:
    """The plan's row for each of `steps`, which names only steps of the same plan."""
    excluded = _exclusions(steps)
    return [
        {
            "id": step.name,
            "suite": step.suite,
            "paths": list(step_paths[step.name]) if step_paths is not None else [],
            "producer": False,
            "depends_on": [dep for dep in step.needs if dep in excluded],
            "not_with": [other.name for other in steps if other.name in excluded[step.name]],
        }
        for step in steps
    ]


def _plan_text(rows: Sequence[Mapping[str, Any]]) -> str:
    """The checks of a plan on one line, then one line for each pair of them that never runs together."""
    names = [str(row["id"]) for row in rows]
    lines = [" ".join(names) if names else "(no checks selected)"]
    for index, row in enumerate(rows):
        lines.extend(f"never together: {row['id']}, {other}" for other in names[index + 1:] if other in row["not_with"])
    return "\n".join(lines)


def smoke_step_names(project: config.Config) -> list[str]:
    """Configured `[checks] smoke` step names with transitive `needs` closure, in step definition order."""
    if not project.check_smoke:
        return []
    closure = _needs_closure(project.check_steps, project.check_smoke)
    return [step.name for step in project.check_steps if step.name in closure]


def fast_step_names(project: config.Config) -> list[str]:
    """The steps of the short gate: those `[checks] fast` names by step or suite, and what they need."""
    steps = project.tree_steps
    return with_needs(project, [s.name for s in steps if {s.name, s.suite} & set(project.check_fast)])


def with_needs(project: config.Config, names: Sequence[str]) -> list[str]:
    """The steps `names` and what they need, in step definition order."""
    steps = project.tree_steps
    closure = _needs_closure(steps, names)
    return [step.name for step in steps if step.name in closure]


def runner_globs(project: config.Config) -> tuple[str, ...]:
    """Globs whose modification triggers a full verification run."""
    patterns: list[str] = [config.CONFIG_NAME]
    if project.pre_push_hook:
        patterns.append(normalize_relpath(project.pre_push_hook))
    patterns.extend(project.check_runner)
    return tuple(dict.fromkeys(patterns))


def build_plan(
    root: Path,
    project: config.Config,
    *,
    base: str | None = None,
    smoke: bool = False,
    include_working_tree: bool = False,
) -> dict[str, Any]:
    """Compute the Lanefather check-contract plan JSON for declarative `[[checks.steps]]`."""
    steps = project.tree_steps
    if smoke:
        smoke_ids = set(smoke_step_names(project))
        rows = _plan_rows([s for s in steps if s.name in smoke_ids])
        suites = list(dict.fromkeys(str(r["suite"]) for r in rows))
        return {
            "full": False,
            "paths": [],
            "unowned": [],
            "checks": rows,
            "suites": suites,
            "reasons": {suite: [] for suite in suites},
            "capabilities": list(CAPABILITIES),
        }

    resolved_base = base if base is not None else default_base(root, project)
    paths = changed_paths(root, resolved_base, include_working_tree=include_working_tree)
    if not paths:
        return {
            "full": False,
            "paths": [],
            "unowned": [],
            "checks": [],
            "suites": [],
            "reasons": {},
            "capabilities": list(CAPABILITIES),
        }

    r_globs = runner_globs(project)
    runner_hit = any(_matches_any(r_globs, p) for p in paths)
    step_paths: dict[str, list[str]] = {s.name: [] for s in steps}
    unowned: list[str] = []
    for path in paths:
        matched_step = False
        for step in steps:
            if step.inputs and _matches_any(step.inputs, path):
                step_paths[step.name].append(path)
                matched_step = True
        if not runner_hit and not matched_step and not _matches_any(project.check_inert, path):
            unowned.append(path)

    full = runner_hit or bool(unowned)
    if full:
        selected = {s.name for s in steps}
    else:
        direct = {s.name for s in steps if step_paths[s.name]}
        selected = _needs_closure(steps, direct)

    rows = _plan_rows([s for s in steps if s.name in selected], step_paths)
    suites = list(dict.fromkeys(str(r["suite"]) for r in rows))
    full_why = list(unowned or paths)
    reasons: dict[str, list[str]] = {}
    for suite in suites:
        suite_matched = sorted({p for r in rows if r["suite"] == suite for p in cast(list[str], r["paths"])})
        reasons[suite] = suite_matched if suite_matched else (full_why if full else [])
    return {
        "full": full,
        "paths": paths,
        "unowned": unowned,
        "checks": rows,
        "suites": suites,
        "reasons": reasons,
        "capabilities": list(CAPABILITIES),
    }


def _safe_log_name(name: str, used: set[str]) -> str:
    base = re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_") or "step"
    candidate = f"{base}.log"
    index = 2
    while candidate in used:
        candidate = f"{base}_{index}.log"
        index += 1
    used.add(candidate)
    return candidate


def kill_process_groups(procs: Sequence[subprocess.Popen[bytes]], *, grace: float = _KILL_GRACE_SECONDS) -> None:
    """Terminate all process groups in `procs` with SIGTERM, share one `grace` period, then SIGKILL every group."""
    if not procs:
        return
    for proc in procs:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError:
            if proc.poll() is None:
                proc.terminate()
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        # Check if any process group still has live members via killpg(..., 0).
        any_alive = False
        for proc in procs:
            if proc.poll() is None:
                any_alive = True
                break
            try:
                os.killpg(proc.pid, 0)
                any_alive = True
                break
            except ProcessLookupError:
                pass
            except OSError:
                pass
        if not any_alive:
            break
        time.sleep(_POLL_INTERVAL)
    for proc in procs:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            if proc.poll() is None:
                proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5)


def _kill_process_group(proc: subprocess.Popen[bytes], *, grace: float = _KILL_GRACE_SECONDS) -> None:
    """Terminate `proc`'s process group (including grandchildren) with SIGTERM, then SIGKILL after `grace`."""
    kill_process_groups([proc], grace=grace)


@dataclass
class _RunningStep:
    step: config.VerifyStep
    proc: subprocess.Popen[bytes]
    handle: IO[bytes]
    log_path: Path
    started: float
    memory: float
    report_before: step_reports.FileState | None = None


@dataclass(frozen=True)
class _Hold:
    """What keeps a step whose `needs` have passed from starting: a key of `_HOLD_TEXT`, and the `not_with` step."""
    reason: str
    step: str | None = None


class _Waits:
    """How long each step waited after its `needs` had passed, by what held it (fathers#334)."""

    def __init__(self) -> None:
        self._seconds: dict[str, dict[_Hold, float]] = {}
        self._held: Mapping[str, _Hold] = {}
        self._since = 0.0

    def mark(self, held: Mapping[str, _Hold]) -> None:
        """Charge the time since the last mark to what held each step then; `held` holds them from now on."""
        now = time.monotonic()
        for name, hold in self._held.items():
            by_hold = self._seconds.setdefault(name, {})
            by_hold[hold] = by_hold.get(hold, 0.0) + now - self._since
        self._held, self._since = held, now

    def longest(self) -> dict[str, Any] | None:
        """The report's `longest_wait`, or None when no step waited."""
        if not self._seconds:
            return None
        name, by_hold = max(self._seconds.items(), key=lambda item: sum(item[1].values()))
        return {
            "id": name,
            "seconds": round(sum(by_hold.values()), 3),
            "reasons": [
                {"reason": hold.reason, **({"step": hold.step} if hold.step else {}), "seconds": round(seconds, 3)}
                for hold, seconds in sorted(by_hold.items(), key=lambda item: -item[1])
            ],
        }


def _longest_wait_line(wait: Mapping[str, Any]) -> str:
    parts = [f"{row['seconds']:.0f} s for {_HOLD_TEXT[row['reason']].format(step=row.get('step'))}"
             for row in wait["reasons"] if row["seconds"] >= 0.5]
    return f"verify: longest wait: {wait['id']}, {wait['seconds']:.0f} s after its needs passed: {', '.join(parts)}"


def _run_prepare(
    root: Path,
    command: tuple[str, ...],
    log_path: Path,
    *,
    received_signal: list[int],
    child_env: Mapping[str, str],
) -> int:
    """Run `[checks] prepare` once in `root`, streaming output to `log_path`."""
    print(f"Preparing: {' '.join(command)}", flush=True)
    with open(log_path, "wb") as handle:
        try:
            proc = subprocess.Popen(
                list(command),
                cwd=root,
                env=dict(child_env),
                stdout=handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as error:
            handle.write(f"failed to start prepare command {command[0]}: {error}\n".encode())
            return 127
        try:
            while True:
                rc = proc.poll()
                if rc is not None:
                    return rc
                if received_signal:
                    _kill_process_group(proc)
                    return 128 + received_signal[0]
                time.sleep(_POLL_INTERVAL)
        except BaseException:
            _kill_process_group(proc)
            raise


def _step_result_row(
    step: config.VerifyStep,
    outcome: str,
    seconds: float,
    log: str,
    blocked_by: list[str] | None = None,
    *,
    timed_out: bool = False,
) -> dict[str, Any]:
    return {
        "id": step.name,
        "suite": step.suite,
        "status": outcome,
        "seconds": round(seconds, 3),
        "timed_out": timed_out,
        "log": log,
        "blocked_by": list(blocked_by) if blocked_by else [],
    }


def _name_reported_tests(
    row: dict[str, Any], step: config.VerifyStep, root: Path, before: step_reports.FileState | None
) -> dict[str, Any]:
    """`row` of a red step with the failed tests its declared report names, or with why they are unknown."""
    if step.report is not None:
        names, unknown = step_reports.failed_tests(root, step.report, before)
        row["failed_tests"] = names or None
        if unknown:
            row["failed_tests_unknown"] = unknown
    return row


def _make_run_dir(store: state.Store) -> Path:
    utc = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")
    run_id = uuid.uuid4().hex[:12]
    run_dir = store.directory / "logs" / f"verify-{utc}-{run_id}"
    run_dir.mkdir(parents=True, exist_ok=True)
    return run_dir


def _write_report(
    run_dir: Path,
    checks: list[dict[str, Any]],
    *,
    jobs: int,
    longest_wait: dict[str, Any] | None = None,
    stopped_by: int | None = None,
    environment: dict[str, Any] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Write and name `<run_dir>/report.json`, with every key however early the run ended."""
    report: dict[str, Any] = {
        "v": 1,
        "checks": checks,
        "longest_wait": longest_wait,
        "jobs": jobs,
        "lease": os.environ.get("SLOTFATHER_LEASE") or None,
        "stopped": {"signal": stopped_by} if stopped_by is not None else None,
        "environment": environment,
        "capabilities": list(CAPABILITIES),
    }
    report_path = run_dir / "report.json"
    state.atomic_write(report_path, json.dumps(report, indent=2) + "\n")
    print(f"Verification report: {report_path}", flush=True)
    return report_path, report


def _yield_slots(received_signal: list[int]) -> bool:
    """Give the lease's slots to the waiter that asked and wait until they are back. False when a signal ended the wait
    or the lease is gone."""
    print("verify: a waiting run asked for this lease's slots; yielding between steps", flush=True)
    try:
        proc = subprocess.Popen(["slotfather", "yield"])
    except OSError as error:
        print(f"verify: slotfather yield failed ({error}); stopping", flush=True)
        return False
    try:
        while (rc := proc.poll()) is None:
            if received_signal:
                return False
            time.sleep(_POLL_INTERVAL)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait()
    if rc:
        print(f"verify: slotfather yield failed (exit {rc}); the lease is gone, stopping", flush=True)
    return rc == 0


def run_steps(
    root: Path,
    project: config.Config,
    store: state.Store,
    selected: Sequence[config.VerifyStep],
    *,
    granted_jobs: int,
    keep_going: bool = False,
    is_full: bool = False,
) -> tuple[int, Path, dict[str, Any]]:
    """Run `selected` steps in `root` within `needs`, `not_with`, `canary`, `cheap`, `worker_memory` and `timeout`.

    Under a yieldable lease whose slots a waiter asked for, no step starts until the running ones have ended and the
    lease has yielded and is held again."""
    yield_request = os.environ.get(YIELD_ENV, "")
    child_env = step_env()
    range_env = {**child_env, **push_env()} if any(s.per_push for s in selected) else child_env
    run_dir = _make_run_dir(store)
    received_signal: list[int] = []

    def _on_signal(signum: int, _frame: FrameType | None) -> None:
        if not received_signal:
            received_signal.append(signum)

    prev_term = signal.signal(signal.SIGTERM, _on_signal)
    prev_int = signal.signal(signal.SIGINT, _on_signal)
    prev_hup = signal.signal(signal.SIGHUP, _on_signal)
    running: dict[str, _RunningStep] = {}

    try:
        start_snapshot = stamp.snapshot(str(root)) if is_full else None

        # `prepare` readies the tree; a per_push step reads commits, also of a tree that is already verified.
        if project.check_prepare and any(not s.per_push for s in selected):
            prep_log = run_dir / "prepare.log"
            prep_rc = _run_prepare(
                root, project.check_prepare, prep_log, received_signal=received_signal, child_env=child_env
            )
            if prep_rc != 0:
                rows = [_step_result_row(s, "unrun", 0.0, "") for s in selected]
                report_path, report = _write_report(
                    run_dir, rows, jobs=granted_jobs, stopped_by=received_signal[0] if received_signal else None,
                    environment={"class": "prepare-failed", "exit": prep_rc, "log": str(prep_log)},
                )
                return (128 + received_signal[0] if received_signal else 1), report_path, report

        active_names = {s.name for s in selected}
        step_index = {s.name: idx for idx, s in enumerate(selected)}
        active_needs = {s.name: [d for d in s.needs if d in active_names] for s in selected}
        excluded = _exclusions(selected)
        # Close canary set over transitive `needs` within active steps so a canary never deadlocks waiting on a
        # non-canary prerequisite.
        canary_set = _needs_closure(selected, set(project.check_canary) & active_names)
        worker_mem = project.check_worker_memory
        mem_cap = (granted_jobs * worker_mem) if worker_mem is not None else None
        default_step_mem = worker_mem if worker_mem is not None else 1.0

        pending: dict[str, config.VerifyStep] = {s.name: s for s in selected}
        results: dict[str, dict[str, Any]] = {}
        passed: set[str] = set()
        failed_or_blocked: set[str] = set()
        used_log_names: set[str] = set()
        stop_dispatching = False
        waits = _Waits()

        def ready_steps() -> list[config.VerifyStep]:
            return [step for step in pending.values() if all(dep in passed for dep in active_needs[step.name])]

        def step_memory(step: config.VerifyStep) -> float:
            return step.memory if step.memory is not None else default_step_mem

        def held_by(step: config.VerifyStep) -> _Hold | None:
            """The limit that keeps ready `step` from starting now, one that more jobs would not lift before `jobs`."""
            if step.name not in canary_set and not canary_set.isdisjoint([*pending, *running]):
                return _Hold("canary")
            partner = next((name for name in running if name in excluded[step.name]), None)
            if partner is not None:
                return _Hold("not_with", partner)
            if len(running) >= granted_jobs:
                return _Hold("jobs")
            if running and mem_cap is not None:
                used = sum(active.memory for active in running.values())
                if used + step_memory(step) > mem_cap + 1e-9:
                    return _Hold("memory")
            return None

        def held_steps(*, yielding: bool) -> dict[str, _Hold]:
            holds = {step.name: held_by(step) or (_Hold("yield") if yielding else None) for step in ready_steps()}
            return {name: hold for name, hold in holds.items() if hold is not None}

        def block_dependents() -> None:
            """Take every pending step that needs a failed or blocked one out of the run, to a fixed point."""
            propagated = True
            while propagated:
                propagated = False
                for name in list(pending):
                    blockers = [d for d in active_needs[name] if d in failed_or_blocked]
                    if blockers:
                        step = pending.pop(name)
                        results[name] = _step_result_row(step, "blocked", 0.0, "", blocked_by=blockers)
                        failed_or_blocked.add(name)
                        print(f"[BLOCKED] {name} (blocked by {', '.join(blockers)})", flush=True)
                        propagated = True

        while pending or running:
            # 1. Block what needs a step that ended red in the last round.
            block_dependents()

            # 2. Handle signals or fail-fast cancellation.
            if received_signal:
                stop_dispatching = True
                if running:
                    active_list = list(running.values())
                    kill_process_groups([a.proc for a in active_list])
                    now_sig = time.monotonic()
                    for active in active_list:
                        active.handle.close()
                        results[active.step.name] = _step_result_row(
                            active.step, "cancelled", now_sig - active.started, str(active.log_path)
                        )
                    running.clear()
            if stop_dispatching:
                for name in list(pending):
                    step = pending.pop(name)
                    results[name] = _step_result_row(step, "cancelled", 0.0, "")

            # 3. Answer a yield request once nothing runs; until then it holds the next steps back.
            yield_asked = bool(yield_request) and bool(pending) and os.path.exists(yield_request)
            if yield_asked and not running:
                waits.mark(held_steps(yielding=True))
                if not _yield_slots(received_signal):
                    stop_dispatching = True
                    continue
                yield_asked = False

            # 4. Launch ready steps, canaries first and then cheap ones. A step that a limit holds back is passed over,
            # not waited for; `not_with` and memory hold none back while nothing runs.
            if not stop_dispatching and not yield_asked:
                ready = sorted(
                    ready_steps(),
                    key=lambda s: (
                        0 if s.name in canary_set else 1,
                        0 if s.cheap else 1,
                        step_index[s.name],
                    ),
                )
                for step in ready:
                    if held_by(step) is not None:
                        continue
                    log_path = run_dir / _safe_log_name(step.name, used_log_names)
                    handle = open(log_path, "wb")  # noqa: SIM115 - closed when child exits or on error
                    before = step_reports.file_state(root, step.report) if step.report is not None else None
                    try:
                        proc = subprocess.Popen(
                            list(step.command),
                            cwd=root,
                            env=range_env if step.per_push else child_env,
                            stdout=handle,
                            stderr=subprocess.STDOUT,
                            start_new_session=True,
                        )
                    except OSError as error:
                        handle.write(f"failed to start {step.command[0]}: {error}\n".encode())
                        handle.close()
                        pending.pop(step.name)
                        results[step.name] = _name_reported_tests(
                            _step_result_row(step, "failed", 0.0, str(log_path)), step, root, before
                        )
                        failed_or_blocked.add(step.name)
                        print(f"[FAIL] {step.name} (0.0s)", flush=True)
                        block_dependents()  # before the next step: a blocked canary holds nothing back
                        if not keep_going:
                            stop_dispatching = True
                            break
                        continue
                    pending.pop(step.name)
                    running[step.name] = _RunningStep(
                        step=step,
                        proc=proc,
                        handle=handle,
                        log_path=log_path,
                        started=time.monotonic(),
                        memory=step_memory(step),
                        report_before=before,
                    )
                    print(f"Running check: {step.name}", flush=True)
            waits.mark(held_steps(yielding=yield_asked))

            if not running:
                if pending and not stop_dispatching:
                    raise LaneError(
                        f"verify: scheduler deadlock — no runnable steps among {', '.join(sorted(pending))}"
                    )
                continue

            # 5. Poll running steps and enforce per-step timeouts.
            progressed = False
            now = time.monotonic()
            for name in list(running):
                active = running[name]
                rc = active.proc.poll()
                if rc is not None:
                    active.handle.close()
                    elapsed = now - active.started
                    outcome = "passed" if rc == 0 else "failed"
                    results[name] = _step_result_row(active.step, outcome, elapsed, str(active.log_path))
                    del running[name]
                    progressed = True
                    if rc == 0:
                        passed.add(name)
                        print(f"[PASS] {name} ({elapsed:.1f}s)", flush=True)
                    else:
                        _name_reported_tests(results[name], active.step, root, active.report_before)
                        failed_or_blocked.add(name)
                        print(f"[FAIL] {name} ({elapsed:.1f}s)", flush=True)
                        if not keep_going:
                            stop_dispatching = True
                elif now - active.started >= active.step.timeout:
                    elapsed = now - active.started
                    _kill_process_group(active.proc)
                    active.handle.write(f"\nlanefather verify: timed out after {active.step.timeout:g}s\n".encode())
                    active.handle.close()
                    results[name] = _name_reported_tests(
                        _step_result_row(active.step, "failed", elapsed, str(active.log_path), timed_out=True),
                        active.step, root, active.report_before,
                    )
                    del running[name]
                    failed_or_blocked.add(name)
                    progressed = True
                    print(f"[FAIL] {name} ({elapsed:.1f}s, timeout)", flush=True)
                    if not keep_going:
                        stop_dispatching = True

            if running and not progressed:
                time.sleep(_POLL_INTERVAL)

        ordered_rows = [results[s.name] for s in selected]
        failures.name_failed_tests(ordered_rows, root)
        longest_wait = waits.longest()
        if longest_wait is not None and longest_wait["seconds"] >= _LONG_WAIT_SECONDS:
            print(_longest_wait_line(longest_wait), flush=True)
        report_path, report = _write_report(
            run_dir, ordered_rows, jobs=granted_jobs, longest_wait=longest_wait,
            stopped_by=received_signal[0] if received_signal else None,
        )

        if received_signal:
            exit_code = 128 + received_signal[0]
        elif any(row["status"] != "passed" for row in ordered_rows):
            exit_code = 1
        else:
            exit_code = 0

        if is_full and exit_code == 0 and start_snapshot is not None:
            try:
                common = gitops.common_dir(str(root))
            except LaneError:
                print(stamp.not_stamped_line("not in a Git repository"), flush=True)
            else:
                ok, reason, entry = stamp.finish(
                    str(root),
                    common,
                    f"{start_snapshot[0]} {start_snapshot[1]}",
                    stamp_file=project.stamp_file,
                )
                print(
                    stamp.stamp_line(entry.tree) if ok and entry is not None else stamp.not_stamped_line(reason),
                    flush=True,
                )

        return exit_code, report_path, report
    finally:
        if running:
            kill_process_groups([a.proc for a in running.values()])
            for active in running.values():
                with contextlib.suppress(OSError):
                    active.handle.close()
            running.clear()
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGHUP, prev_hup)


def _split_csv(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def _lease_self(
    root: Path,
    project: config.Config,
    requested_slots: int,
    reexec_args: Sequence[str],
) -> int | None:
    """Wrap and re-exec `lanefather verify` under Slotfather when unleased and Slotfather is on PATH."""
    if slots.leased() or slots.command() is None:
        return None
    prefix = project.slot_env
    label = os.environ.get(f"{prefix}_LABEL") or f"{project.project} verify"
    raw_priority = os.environ.get(f"{prefix}_PRIORITY") or "normal"
    priority = raw_priority if raw_priority in slots.PRIORITIES else "normal"
    ticket = os.environ.get(f"{prefix}_TICKET") or None
    meta: dict[str, Any] = {}
    raw_meta = os.environ.get(f"{prefix}_META")
    if raw_meta:
        try:
            parsed = json.loads(raw_meta)
            if isinstance(parsed, dict):
                meta = cast(dict[str, Any], parsed)
        except ValueError:
            pass
    # `slots.queue_environment` of a gate or perf run says no; a run nobody sized or queued for is a lane check.
    yieldable = os.environ.get(f"{prefix}_YIELDABLE", "1") == "1"
    raw_min = os.environ.get(f"{prefix}_MIN_JOBS", "")
    min_jobs = int(raw_min) if raw_min.isdigit() and int(raw_min) > 0 else None

    inner: list[str] = [sys.executable, "-P", "-m", "lanefather"]
    if project.path is not None:
        inner.extend(["--config", str(project.path)])
    inner.extend(["verify", *reexec_args])
    wrapped = slots.wrap(
        requested_slots,
        label,
        inner,
        wait=slots.queue_wait(project),
        meta=meta,
        priority=priority,
        yieldable=yieldable,
        ticket=ticket,
        min_count=min_jobs,
    )
    child = subprocess.Popen(wrapped, cwd=root, env=python_module_env())

    def _forward(signum: int, _frame: FrameType | None) -> None:
        if child.poll() is None:
            child.send_signal(signum)

    prev_term = signal.signal(signal.SIGTERM, _forward)
    prev_int = signal.signal(signal.SIGINT, _forward)
    try:
        return child.wait()
    finally:
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGINT, prev_int)


def _rebuild_verify_args(args: Any) -> list[str]:
    rebuilt: list[str] = []
    if args.changed:
        rebuilt.append("--changed")
    if args.base:
        rebuilt.extend(["--base", str(args.base)])
    if args.smoke:
        rebuilt.append("--smoke")
    if args.checks:
        rebuilt.extend(["--checks", str(args.checks)])
    if args.suites:
        rebuilt.extend(["--suites", str(args.suites)])
    if args.keep_going:
        rebuilt.append("--keep-going")
    if args.jobs is not None:
        rebuilt.extend(["--jobs", str(args.jobs)])
    return rebuilt


def command(args: Any, store: state.Store) -> int:
    """CLI handler for `lanefather verify`."""
    cwd = Path.cwd()
    top = gitops.git(cwd, "rev-parse", "--show-toplevel", check=False)
    root = Path(top) if top else cwd
    project = checkout_config(root, store.project)
    if not project.uses_builtin_verify:
        raise LaneError(
            f"verify requires declarative [[checks.steps]] in {config.CONFIG_NAME} "
            f"(this project uses [checks] verify = {project.verify!r})"
        )

    has_changed = bool(args.changed)
    has_smoke = bool(args.smoke)
    check_ids = _split_csv(args.checks)
    suite_names = _split_csv(args.suites)
    if (check_ids or suite_names) and (has_changed or has_smoke):
        raise LaneUsageError("--checks/--suites cannot be combined with --changed or --smoke")
    if check_ids and suite_names:
        raise LaneUsageError("pass either --checks or --suites, not both")
    if has_changed and has_smoke:
        raise LaneUsageError("pass either --changed or --smoke, not both")
    if args.base and not (has_changed or check_ids):
        raise LaneUsageError("--base goes with --changed or --checks")
    if args.json and not args.plan:
        raise LaneUsageError("--json goes with --plan")
    if args.jobs is not None and args.jobs < 1:
        raise LaneUsageError("--jobs must be a positive integer")

    step_by_name = {s.name: s for s in project.check_steps}

    if args.plan:
        if check_ids:
            unknown = [c for c in check_ids if c not in step_by_name]
            if unknown:
                raise LaneError(f"verify: unknown check(s): {', '.join(unknown)}")
            chosen_set = set(check_ids)
            rows = _plan_rows([s for s in project.check_steps if s.name in chosen_set])
            suites = list(dict.fromkeys(str(r["suite"]) for r in rows))
            plan_doc: dict[str, Any] = {
                "full": False,
                "paths": [],
                "unowned": [],
                "checks": rows,
                "suites": suites,
                "reasons": {suite: [] for suite in suites},
                "capabilities": list(CAPABILITIES),
            }
        elif suite_names:
            known_suites = {s.suite for s in project.tree_steps}
            unknown_s = [s for s in suite_names if s not in known_suites]
            if unknown_s:
                raise LaneError(f"verify: unknown suite(s): {', '.join(unknown_s)}")
            chosen_suites = set(suite_names)
            chosen_set = {s.name for s in project.tree_steps if s.suite in chosen_suites}
            rows = _plan_rows([s for s in project.check_steps if s.name in chosen_set])
            suites = list(dict.fromkeys(str(r["suite"]) for r in rows))
            plan_doc = {
                "full": False,
                "paths": [],
                "unowned": [],
                "checks": rows,
                "suites": suites,
                "reasons": {suite: [] for suite in suites},
                "capabilities": list(CAPABILITIES),
            }
        elif has_changed or has_smoke:
            plan_doc = build_plan(root, project, base=args.base, smoke=has_smoke, include_working_tree=False)
        else:
            rows = _plan_rows(project.tree_steps)
            suites = list(dict.fromkeys(str(r["suite"]) for r in rows))
            plan_doc = {
                "full": True,
                "paths": [],
                "unowned": [],
                "checks": rows,
                "suites": suites,
                "reasons": {suite: [] for suite in suites},
                "capabilities": list(CAPABILITIES),
            }
        if args.json:
            print(json.dumps(plan_doc))
        else:
            print(_plan_text(plan_doc["checks"]))
        return 0

    is_full = False
    if check_ids:
        mode = "checks"
        unknown = [c for c in check_ids if c not in step_by_name]
        if unknown:
            raise LaneError(f"verify: unknown check(s): {', '.join(unknown)}")
        chosen_set = set(check_ids)
        selected = [s for s in project.check_steps if s.name in chosen_set]
    elif suite_names:
        mode = "suites"
        known_suites = {s.suite for s in project.tree_steps}
        unknown_s = [s for s in suite_names if s not in known_suites]
        if unknown_s:
            raise LaneError(f"verify: unknown suite(s): {', '.join(unknown_s)}")
        chosen_suites = set(suite_names)
        selected = [s for s in project.tree_steps if s.suite in chosen_suites]
    elif has_smoke:
        mode = "smoke"
        smoke_ids = set(smoke_step_names(project))
        selected = [s for s in project.check_steps if s.name in smoke_ids]
    elif has_changed:
        mode = "changed"
        plan_doc = build_plan(root, project, base=args.base, smoke=False, include_working_tree=True)
        selected_ids = {str(r["id"]) for r in plan_doc["checks"]}
        selected = [s for s in project.check_steps if s.name in selected_ids]
    else:
        mode = "full"
        is_full = True
        selected = list(project.tree_steps)

    if any(s.per_push for s in selected):
        push_env()  # refuse a missing range before waiting for a slot
    active_store = state.Store(project) if project is not store.project else store
    archive_label = "verify" if mode == "full" else f"verify-{mode}"

    if not selected:
        empty_jobs = args.jobs or project.check_slots or 1
        report_path, empty_report = _write_report(_make_run_dir(active_store), [], jobs=empty_jobs)
        if not os.environ.get(SKIP_REPORT_ARCHIVE_ENV):
            from . import verify as _verify
            empty_tree, empty_state = stamp.snapshot(str(root))
            empty_clean = empty_state == "clean" and bool(stamp.TREE_RE.fullmatch(empty_tree))
            _verify.archive_report_summary(
                active_store,
                empty_report,
                phase="verify",
                label=archive_label,
                tree=empty_tree if empty_clean else _verify.DIRTY_TREE,
                clean=empty_clean,
                exit_code=0,
                seconds=0.0,
                jobs=empty_jobs,
                mode=mode,
                log=report_path,
            )
        return 0

    requested_slots = args.jobs or project.check_slots or min(max(1, len(selected)), 2)
    leased_rc = _lease_self(root, project, requested_slots, _rebuild_verify_args(args))
    if leased_rc is not None:
        return leased_rc

    leased_count = slots.lease_count()
    if leased_count is not None:
        granted_jobs = min(args.jobs, leased_count) if args.jobs is not None else leased_count
    else:
        granted_jobs = requested_slots

    start_tree, start_state = stamp.snapshot(str(root))
    t0 = time.monotonic()
    exit_code, report_path, report = run_steps(
        root,
        project,
        active_store,
        selected,
        granted_jobs=granted_jobs,
        keep_going=bool(args.keep_going),
        is_full=is_full,
    )
    elapsed = time.monotonic() - t0
    end_tree, end_state = stamp.snapshot(str(root))
    is_clean = (
        start_state == "clean"
        and end_state == "clean"
        and start_tree == end_tree
        and bool(stamp.TREE_RE.fullmatch(start_tree))
    )
    from . import verify as _verify
    checks_rows = report.get("checks")
    if isinstance(checks_rows, list) and checks_rows:
        rows = cast(list[dict[str, Any]], checks_rows)
        push_names = {s.name for s in selected if s.per_push}
        recorded = _verify.record_verify_history(
            active_store,
            start_tree if is_clean else _verify.DIRTY_TREE,
            [row for row in rows if row["id"] not in push_names],
            clean=is_clean,
        )
        # A per_push result belongs to its commits: squashing a secret away leaves the tree as it was, and is no flake.
        _verify.record_verify_history(
            active_store, _verify.DIRTY_TREE, [row for row in rows if row["id"] in push_names], clean=False,
        )
        for entry in recorded:
            if entry["flake"]:
                print(_verify.flake_line(entry), flush=True)
    if not os.environ.get(SKIP_REPORT_ARCHIVE_ENV):
        _verify.archive_report_summary(
            active_store,
            report,
            phase="verify",
            label=archive_label,
            tree=start_tree if is_clean else _verify.DIRTY_TREE,
            clean=is_clean,
            exit_code=exit_code,
            seconds=elapsed,
            jobs=granted_jobs,
            mode=mode,
            log=report_path,
        )
    return exit_code
