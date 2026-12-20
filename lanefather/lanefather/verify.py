"""Streamlined verification runner, report/stamp parser, and append-only verify-history/flake log.

Appends one JSONL line per executed check to `<state>/verify-history.jsonl`:
  {"v": 1, "ts": "...", "tree": "...", "check": "...", "status": "passed|failed|...",
   "seconds": 1.23, "failed_tests": [...], "flake": false}

When a check passes on a clean `tree` whose *most recent* prior executed status for the same `(tree, check)` was a
failure, `"flake": true` is set on the new green record. Dirty trees record `tree="dirty"` and never trigger
false-positive same-tree flake flags.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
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

from . import builtin_verify, config, gitops, slots, stamp, state
from .errors import LaneError

HISTORY_VERSION = 1
DIRTY_TREE = "dirty"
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
    status = str(row.get("status") or "").lower()
    if status in ("passed", "skipped", "blocked"):
        return False
    return status in ("failed", "cancelled", "canceled", "error", "timed_out") or bool(row.get("timed_out"))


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
        lines = path.read_text(encoding="utf-8").splitlines()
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
    *most recent* prior executed status for `(tree, check)` was a failure.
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
        last_status: dict[tuple[str, str], str] = {}
        if detect_flakes:
            for existing in read_verify_history(store):
                ex_tree = existing.get("tree")
                ex_check = existing.get("check")
                ex_status = existing.get("status")
                if (
                    isinstance(ex_tree, str)
                    and isinstance(ex_check, str)
                    and isinstance(ex_status, str)
                    and ex_status not in ("skipped", "blocked")
                ):
                    last_status[(ex_tree, ex_check)] = ex_status
        lines: list[str] = []
        for row in checks:
            check_id = row.get("id")
            if not isinstance(check_id, str) or not check_id:
                continue
            status = str(row.get("status") or "unknown")
            raw_sec = row.get("seconds", 0.0)
            is_num = isinstance(raw_sec, (int, float)) and not isinstance(raw_sec, bool)
            seconds = round(float(raw_sec), 3) if is_num else 0.0
            raw_failed = row.get("failed_tests")
            failed_tests = [str(item) for item in cast(list[Any], raw_failed)] if isinstance(raw_failed, list) else []
            prev = last_status.get((recorded_tree, check_id)) if detect_flakes else None
            failed_statuses = ("failed", "cancelled", "canceled", "error", "timed_out")
            flake = detect_flakes and status == "passed" and prev in failed_statuses
            if detect_flakes and status not in ("skipped", "blocked"):
                last_status[(recorded_tree, check_id)] = status
            entry: dict[str, Any] = {
                "v": HISTORY_VERSION,
                "ts": moment,
                "tree": recorded_tree,
                "check": check_id,
                "status": status,
                "seconds": seconds,
                "failed_tests": failed_tests,
                "flake": flake,
            }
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
    checks_rows: list[dict[str, Any]] = []
    failed_checks: list[str] = []
    blocked_checks: list[str] = []
    if report and isinstance(report.get("checks"), list):
        for raw_row in cast(list[Any], report["checks"]):
            if not isinstance(raw_row, dict):
                continue
            row = cast(dict[str, Any], raw_row)
            checks_rows.append(row)
            row_id = str(row.get("id") or "")
            if not row_id:
                continue
            if str(row.get("status") or "").lower() == "blocked":
                blocked_checks.append(row_id)
            elif is_executed_failure(row):
                failed_checks.append(row_id)

    end_tree, end_state = stamp.snapshot(str(root))
    is_clean_unchanged = (
        start_state == "clean"
        and end_state == "clean"
        and start_tree == end_tree
        and bool(stamp.TREE_RE.fullmatch(start_tree))
    )

    is_full = not suites
    if (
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
    )
