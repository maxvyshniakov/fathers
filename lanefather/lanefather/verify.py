"""Streamlined verification runner, report/stamp parser, and append-only verify-history/flake log.

Appends one JSONL line per executed check to `<state>/verify-history.jsonl`:
  {"v": 1, "ts": "...", "tree": "...", "check": "...", "status": "passed|failed|...",
   "seconds": 1.23, "failed_tests": [...], "flake": false}

When a check passes on a clean `tree` whose *most recent* prior result for the same `(tree, check)` was a failure,
`"flake": true` is set on the new green record, with the `failed_tests` of the red runs before it. A cancelled, skipped,
blocked or unrun check has no result: it neither makes a flake nor hides one. A red run that timed out has
`"cause": "infra"`, and so does a flake whose red runs all did. Dirty trees record `tree="dirty"` and never trigger
false-positive same-tree flake flags.
"""
from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, cast

from . import builtin_verify, config, failures, gitops, slots, stamp, state
from .errors import LaneError

HISTORY_VERSION = 1
DIRTY_TREE = "dirty"
CAUSE_INFRA = "infra"
RED_STATUSES = ("failed", "error", "timed_out")
_FLAKE_TESTS_SHOWN = 5
REPORT_LINE = re.compile(r"^\s*Verification report:\s*(.+?)\s*$", re.MULTILINE)
STAMPED = re.compile(r"Verified tree ([0-9a-f]{40,64}) stamped\.")
NOT_STAMPED = re.compile(r"Verified tree not stamped:\s*(.+)")
checkout_config = builtin_verify.checkout_config


def report_of(output: str) -> tuple[list[Path], dict[str, Any] | None]:
    """Extract `Verification report: <path>` lines and parse the last readable JSON report."""
    paths = [Path(match.group(1).strip()) for match in REPORT_LINE.finditer(output)]
    for candidate in reversed(paths):
        parsed = state.read_json(candidate)
        if parsed is not None:
            return paths, parsed
    return paths, None


def is_executed_failure(row: dict[str, Any]) -> bool:
    """Whether a check row in `report.json` represents a failed/cancelled/errored execution."""
    raw_status = row.get("status")
    status = raw_status.lower() if isinstance(raw_status, str) else ""
    if status in ("passed", "skipped", "blocked"):
        return False
    return status in ("failed", "cancelled", "canceled", "error", "timed_out") or row.get("timed_out") is True


def stamp_of(output: str) -> dict[str, Any]:
    """Parse verified-tree stamp status from verify output."""
    stamped = STAMPED.findall(output)
    if stamped:
        return {"stamped": True, "tree": stamped[-1], "reason": None}
    reasons = NOT_STAMPED.findall(output)
    return {"stamped": False, "tree": None, "reason": reasons[-1].rstrip(".") if reasons else "no stamp line printed"}


def _utc_now() -> str:
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_verify_history(store: state.Store) -> list[dict[str, Any]]:
    """Read entries from `<state>/verify-history.jsonl`, skipping malformed lines."""
    path = store.verify_history_path
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    entries: list[dict[str, Any]] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            parsed: Any = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            entries.append(cast(dict[str, Any], parsed))
    return entries


def tree_flakes(store: state.Store, trees: Collection[str]) -> list[dict[str, Any]]:
    """The recorded flakes of `trees`, the newest of each check, with `failed_tests` a list of names and `cause`
    present only when it is a known one."""
    found: dict[str, dict[str, Any]] = {}
    for entry in read_verify_history(store):
        check, tree, tests = (entry.get(key) for key in ("check", "tree", "failed_tests"))
        if entry.get("flake") is not True or not isinstance(check, str) or not isinstance(tree, str) \
                or tree not in trees:
            continue
        names = failures.clean_names(cast(list[Any], tests)) if isinstance(tests, list) else []
        flake = {**entry, "failed_tests": names}
        if flake.get("cause") != CAUSE_INFRA:
            flake.pop("cause", None)
        found[check] = flake
    return list(found.values())


def flake_line(entry: dict[str, Any]) -> str:
    """One line for a flake as `tree_flakes` or `record_verify_history` returns it."""
    names: list[str] = entry["failed_tests"]
    shown = "; ".join(names[:_FLAKE_TESTS_SHOWN])
    if len(names) > _FLAKE_TESTS_SHOWN:
        shown += f"; ... {len(names) - _FLAKE_TESTS_SHOWN} more"
    how = "timed out (infra)" if entry.get("cause") == CAUSE_INFRA else "failed"
    return (f"lane: flake: {entry['check']} {how}, then passed on the same tree {entry['tree'][:10]}: "
            f"{shown or 'no failing test named in its log'}")


@dataclass
class _Red:
    """The red runs of one check on one tree since it last passed there."""
    tests: list[str] = field(default_factory=lambda: [])
    infra: bool = True

    def add(self, tests: Sequence[Any], infra: bool) -> None:
        self.tests = failures.clean_names([*self.tests, *tests])
        self.infra = self.infra and infra


def record_verify_history(
    store: state.Store,
    tree: str,
    checks: Sequence[dict[str, Any]],
    *,
    ts: str | None = None,
    clean: bool = True,
) -> list[dict[str, Any]]:
    """Append check outcomes to `<state>/verify-history.jsonl`, flagging same-tree red->green flakes.

    Flake detection only runs when `clean=True` and `tree` is a real tree hash (not `"dirty"`), and only when the
    *most recent* prior result for `(tree, check)` was a failure.
    """
    if not tree or not checks:
        return []
    recorded_tree = tree if clean else DIRTY_TREE
    detect_flakes = clean and bool(stamp.TREE_RE.fullmatch(tree))
    moment = ts or _utc_now()
    history_path = store.verify_history_path
    history_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = history_path.with_name(".verify-history.lock")
    written: list[dict[str, Any]] = []
    with open(lock_path, "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        reds: dict[str, _Red] = {}

        def note(check: str, status: str, tests: Sequence[Any], infra: bool) -> None:
            if status == "passed":
                reds.pop(check, None)
            elif status in RED_STATUSES:
                reds.setdefault(check, _Red()).add(tests, infra)

        if detect_flakes:
            for existing in read_verify_history(store):
                ex_check, ex_status, ex_tests = (existing.get(key) for key in ("check", "status", "failed_tests"))
                if existing.get("tree") == recorded_tree and isinstance(ex_check, str) and isinstance(ex_status, str):
                    note(ex_check, ex_status, cast(list[Any], ex_tests) if isinstance(ex_tests, list) else [],
                         existing.get("cause") == CAUSE_INFRA)
        lines: list[str] = []
        for row in checks:
            check_id = row.get("id")
            if not isinstance(check_id, str) or not check_id:
                continue
            raw_status = row.get("status")
            status = raw_status if isinstance(raw_status, str) and raw_status else "unknown"
            raw_sec = row.get("seconds", 0.0)
            is_num = isinstance(raw_sec, (int, float)) and not isinstance(raw_sec, bool)
            seconds = round(float(raw_sec), 3) if is_num else 0.0
            raw_failed = row.get("failed_tests")
            tests = failures.clean_names(cast(list[Any], raw_failed)) if isinstance(raw_failed, list) else []
            infra = status in RED_STATUSES and (status == "timed_out" or row.get("timed_out") is True)
            red = reds.get(check_id) if status == "passed" else None
            if red is not None:
                tests, infra = red.tests, red.infra
            if detect_flakes:
                note(check_id, status, tests, infra)
            entry: dict[str, Any] = {
                "v": HISTORY_VERSION,
                "ts": moment,
                "tree": recorded_tree,
                "check": check_id,
                "status": status,
                "seconds": seconds,
                "failed_tests": tests,
                "flake": red is not None,
            }
            if infra:
                entry["cause"] = CAUSE_INFRA
            written.append(entry)
            lines.append(json.dumps(entry, sort_keys=True) + "\n")
        if lines:
            with open(history_path, "a", encoding="utf-8") as handle:
                handle.writelines(lines)
    return written


@dataclass(frozen=True)
class Outcome:
    exit: int
    seconds: float
    log: Path
    stamp: dict[str, Any]
    report: dict[str, Any] | None
    failed_checks: list[str]
    blocked_checks: list[str]
    started: str
    report_errors: list[str] = field(default_factory=lambda: [])


def _parse_report_checks(
    report: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], list[str], list[str], list[str]]:
    """Parse and validate `report["checks"]` into `(rows, failed, blocked, errors)` without coercing bad types."""
    if not report or "checks" not in report or report["checks"] is None:
        return [], [], [], []
    raw_checks = report["checks"]
    if not isinstance(raw_checks, list):
        return [], [], [], ["report 'checks' is not a list"]
    checks_rows: list[dict[str, Any]] = []
    failed_checks: list[str] = []
    blocked_checks: list[str] = []
    errors: list[str] = []
    for index, raw_row in enumerate(cast(list[Any], raw_checks)):
        if not isinstance(raw_row, dict):
            errors.append(f"check[{index}]: row is not an object")
            continue
        row = cast(dict[str, Any], raw_row)
        checks_rows.append(row)
        row_id = row.get("id")
        raw_status = row.get("status")
        raw_timed_out = row.get("timed_out")
        row_errors: list[str] = []
        if not isinstance(row_id, str) or not row_id:
            row_errors.append("id must be a non-empty string")
        if not isinstance(raw_status, str) or not raw_status:
            row_errors.append("status must be a non-empty string")
        if raw_timed_out is not None and not isinstance(raw_timed_out, bool):
            row_errors.append("timed_out must be a boolean")
        if row_errors:
            label = repr(row_id) if isinstance(row_id, str) and row_id else f"check[{index}]"
            errors.append(f"{label}: {', '.join(row_errors)}")
            continue
        assert isinstance(row_id, str) and isinstance(raw_status, str)
        if raw_status.lower() == "blocked":
            blocked_checks.append(row_id)
        elif is_executed_failure(row):
            failed_checks.append(row_id)
    return checks_rows, failed_checks, blocked_checks, errors


def run_verify(
    cwd: str | Path,
    *,
    label: str,
    phase: str,
    store: state.Store,
    jobs: int | None = None,
    suites: Sequence[str] = (),
    meta: dict[str, Any] | None = None,
    banner: str | None = None,
) -> Outcome:
    """Run verification (built-in or configured script) in `cwd`, capturing logs, stamping clean full runs, and
    recording verify-history."""
    root = Path(cwd)
    project = builtin_verify.checkout_config(root, store.project)
    log_path = store.log_path(label)
    if banner:
        print(banner.format(log=log_path), flush=True)

    priority, source = slots.phase_priority(phase, project=project)
    slot_meta: dict[str, Any] = {**slots.priority_meta(priority, source), "phase": phase, **(meta or {})}
    env = gitops.normalize_tmpdir(dict(os.environ))
    env.update(slots.queue_environment(label, priority=priority, project=project, **slot_meta))

    if project.uses_builtin_verify:
        argv: list[str] = [sys.executable, "-P", "-m", "lanefather"]
        local_cfg = root / config.CONFIG_NAME
        if local_cfg.is_file():
            argv.extend(["--config", str(local_cfg)])
        elif project.path is not None:
            argv.extend(["--config", str(project.path)])
        argv.append("verify")
        env = builtin_verify.python_module_env(env)
    else:
        verify_script = root / project.verify
        if not verify_script.is_file():
            raise LaneError(f"verify command not found: {verify_script}")
        argv = [str(verify_script)]

    if suites:
        argv.extend(["--suites", ",".join(suites)])
    argv.append("--keep-going")
    if jobs is not None and jobs > 0:
        argv.extend(["--jobs", str(jobs)])

    start_tree, start_state = stamp.snapshot(str(root))
    start_snap = f"{start_tree} {start_state}"
    started = _utc_now()
    t0 = time.monotonic()
    try:
        proc = subprocess.run(argv, cwd=root, env=env, capture_output=True, text=True)
    except OSError as error:
        raise LaneError(f"failed to run verify command {argv[0]}: {error}") from None
    seconds = time.monotonic() - t0
    combined = proc.stdout + (("\n" + proc.stderr) if proc.stderr else "")
    log_path.write_text(combined, encoding="utf-8")

    _, report = report_of(combined)
    stamp_info = stamp_of(combined)
    checks_rows, failed_checks, blocked_checks, report_errors = _parse_report_checks(report)

    end_tree, end_state = stamp.snapshot(str(root))
    is_clean_unchanged = (
        start_state == "clean"
        and end_state == "clean"
        and start_tree == end_tree
        and bool(stamp.TREE_RE.fullmatch(start_tree))
    )

    is_full = not suites
    if report_errors:
        stamp_info = {
            "stamped": False,
            "tree": None,
            "reason": f"malformed verification report ({'; '.join(report_errors)})",
        }
    elif (
        is_full
        and not project.uses_builtin_verify
        and project.stamp_tool in ("", stamp.BUILTIN)
        and proc.returncode == 0
        and not failed_checks
        and not blocked_checks
        and not stamp_info["stamped"]
    ):
        common = gitops.common_dir(root)
        ok, reason, entry = stamp.finish(str(root), common, start_snap, stamp_file=project.stamp_file)
        if ok and entry is not None:
            stamp_info = {"stamped": True, "tree": entry.tree, "reason": None}
        else:
            stamp_info = {"stamped": False, "tree": None, "reason": reason}

    if checks_rows and not project.uses_builtin_verify:
        failures.name_failed_tests(checks_rows, root)
        recorded = start_tree if is_clean_unchanged else DIRTY_TREE
        record_verify_history(store, recorded, checks_rows, clean=is_clean_unchanged)

    return Outcome(
        exit=proc.returncode,
        seconds=seconds,
        log=log_path,
        stamp=stamp_info,
        report=report,
        failed_checks=failed_checks,
        blocked_checks=blocked_checks,
        started=started,
        report_errors=report_errors,
    )
