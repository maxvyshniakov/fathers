"""Streamlined verification runner, report/stamp parser, and append-only verify-history/flake log.

Appends one JSONL line per executed check to `<state>/verify-history.jsonl`:
  {"v": 1, "ts": "...", "tree": "...", "check": "...", "status": "passed|failed|...",
   "seconds": 1.23, "failed_tests": [...], "flake": false}

`failed_tests` is null, with the reason in `failed_tests_unknown`, when the report a red step declares names none.

When a check passes on a clean `tree` whose *most recent* prior result for the same `(tree, check)` was a failure,
`"flake": true` is set on the new green record, with the `failed_tests` of the red runs before it. A cancelled, skipped,
blocked or unrun check has no result: it neither makes a flake nor hides one. A red run that timed out has
`"cause": "infra"`, and so does a flake whose red runs all did. Dirty trees record `tree="dirty"` and never trigger
false-positive same-tree flake flags.
"""
from __future__ import annotations

from collections.abc import Collection, Generator, Sequence
import contextlib
from dataclasses import dataclass, field
import datetime
import fcntl
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from types import FrameType
from typing import Any, cast
import uuid

from . import builtin_verify, config, failures, gitops, slots, stamp, state
from .errors import LaneError

HISTORY_VERSION = 1
REPORT_SUMMARY_VERSION = 1
MAX_ARCHIVED_REPORTS = 500
DIRTY_TREE = "dirty"
CAUSE_INFRA = "infra"
RED_STATUSES = ("failed", "error", "timed_out")
_FLAKE_TESTS_SHOWN = 5
_LABEL_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_ARCHIVED_REPORT_RE = re.compile(r"^\d{8}T\d{6}_\d{6}Z-.+-[0-9a-f]{8}\.json$")
REPORT_LINE = re.compile(r"^\s*Verification report:\s*(.+?)\s*$", re.MULTILINE)
STAMPED = re.compile(r"Verified tree ([0-9a-f]{40,64}) stamped\.")
NOT_STAMPED = re.compile(r"Verified tree not stamped:\s*(.+)")
GRANTED = re.compile(r"^lane: verifying with (\d+) jobs$", re.MULTILINE)
# Runs "$@" with `--jobs`: the slots of the lease it is in (as `slots.lease_count` reads them), at most $2; else $1.
_GRANTED_JOBS = """jobs=$1 max=$2; shift 2
if [ -n "$SLOTFATHER_LEASE" ]; then
  for held in "$SLOTFATHER_SLOTS" "$SLOTFATHER_COUNT"; do
    case $held in ""|*[!0-9]*) continue ;; esac
    if [ "$held" -gt 0 ]; then jobs=$held; break; fi
  done
fi
if [ "$jobs" -gt "$max" ]; then jobs=$max; fi
echo "lane: verifying with $jobs jobs"
exec "$@" --jobs "$jobs"
"""
# A verifier stops its own steps first (5 s and more, then SIGKILL), and `slotfather run` the rest of its group.
_STOP_SECONDS = 30.0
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


def _unknown_tests(names: Sequence[str], reason: str) -> dict[str, Any]:
    """The fields that say no name is known and why, instead of an empty list; none with a name or without a reason."""
    return {"failed_tests": None, "failed_tests_unknown": reason} if reason and not names else {}


def tree_flakes(store: state.Store, trees: Collection[str]) -> list[dict[str, Any]]:
    """The recorded flakes of `trees`, the newest of each check, with `failed_tests` a list of names (None when
    unknown, with the reason as `failed_tests_unknown`) and `cause` present only when it is a known one."""
    found: dict[str, dict[str, Any]] = {}
    for entry in read_verify_history(store):
        check, tree, tests = (entry.get(key) for key in ("check", "tree", "failed_tests"))
        if entry.get("flake") is not True or not isinstance(check, str) or not isinstance(tree, str) \
                or tree not in trees:
            continue
        names = failures.clean_names(cast(list[Any], tests)) if isinstance(tests, list) else []
        flake = {**entry, "failed_tests": names}
        flake.pop("failed_tests_unknown", None)
        flake.update(_unknown_tests(names, failures.unknown_reason(entry)))
        if flake.get("cause") != CAUSE_INFRA:
            flake.pop("cause", None)
        found[check] = flake
    return list(found.values())


def flake_line(entry: dict[str, Any]) -> str:
    """One line for a flake as `tree_flakes` or `record_verify_history` returns it."""
    names: list[str] = entry["failed_tests"] or []
    unknown = failures.unknown_reason(entry)
    none = f"failing tests unknown: {unknown}" if unknown else "no failing test named in its log"
    shown = "; ".join(names[:_FLAKE_TESTS_SHOWN])
    if len(names) > _FLAKE_TESTS_SHOWN:
        shown += f"; ... {len(names) - _FLAKE_TESTS_SHOWN} more"
    how = "timed out (infra)" if entry.get("cause") == CAUSE_INFRA else "failed"
    return (f"lane: flake: {entry['check']} {how}, then passed on the same tree {entry['tree'][:10]}: "
            f"{shown or none}")


@dataclass
class _Red:
    """The red runs of one check on one tree since it last passed there."""
    tests: list[str] = field(default_factory=lambda: [])
    infra: bool = True
    unknown: str = ""

    def add(self, tests: Sequence[Any], infra: bool, unknown: str) -> None:
        self.unknown = unknown or self.unknown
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

        def note(check: str, status: str, tests: Sequence[Any], infra: bool, unknown: str) -> None:
            if status == "passed":
                reds.pop(check, None)
            elif status in RED_STATUSES:
                reds.setdefault(check, _Red()).add(tests, infra, unknown)

        if detect_flakes:
            for existing in read_verify_history(store):
                ex_check, ex_status, ex_tests = (existing.get(key) for key in ("check", "status", "failed_tests"))
                if existing.get("tree") == recorded_tree and isinstance(ex_check, str) and isinstance(ex_status, str):
                    note(ex_check, ex_status, cast(list[Any], ex_tests) if isinstance(ex_tests, list) else [],
                         existing.get("cause") == CAUSE_INFRA, failures.unknown_reason(existing))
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
            unknown = failures.unknown_reason(row) if status in RED_STATUSES else ""
            red = reds.get(check_id) if status == "passed" else None
            if red is not None:
                tests, infra, unknown = red.tests, red.infra, red.unknown
            if detect_flakes:
                note(check_id, status, tests, infra, unknown)
            entry: dict[str, Any] = {
                "v": HISTORY_VERSION,
                "ts": moment,
                "tree": recorded_tree,
                "check": check_id,
                "status": status,
                "seconds": seconds,
                "failed_tests": tests,
                "flake": red is not None,
                **_unknown_tests(tests, unknown),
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
    report_summary: Path | None = None
    jobs: int | None = None


def _summary_stamp(ts: str | None) -> tuple[str, str]:
    """Return `(iso_utc, filename_stamp)` with fixed-width microsecond precision for chronological sorting."""
    if ts is None:
        now = datetime.datetime.now(datetime.UTC)
        return now.strftime("%Y-%m-%dT%H:%M:%SZ"), now.strftime("%Y%m%dT%H%M%S_%fZ")
    try:
        parsed = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(datetime.UTC)
        return ts, parsed.strftime("%Y%m%dT%H%M%S_%fZ")
    except ValueError:
        return ts, datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%S_%fZ")


def _safe_label(label: str) -> str:
    cleaned = _LABEL_SAFE_RE.sub("_", label).strip("._-")
    return cleaned[:64] if cleaned else "verify"


def _valid_seconds(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    val = float(raw)
    return round(val, 3) if math.isfinite(val) and val >= 0 else None


def _compact_check_row(row: dict[str, Any]) -> dict[str, Any] | None:
    """Extract compact per-check timing/status fields from a report row without coercing bad types."""
    check_id = row.get("id")
    if not isinstance(check_id, str) or not check_id:
        return None
    raw_status = row.get("status")
    status = raw_status if isinstance(raw_status, str) and raw_status else "unknown"
    compact: dict[str, Any] = {
        "id": check_id,
        "status": status,
    }
    sec = _valid_seconds(row.get("seconds"))
    if sec is not None:
        compact["seconds"] = sec
    raw_suite = row.get("suite")
    if isinstance(raw_suite, str) and raw_suite:
        compact["suite"] = raw_suite
    if row.get("timed_out") is True:
        compact["timed_out"] = True
    if row.get("reused") is True:
        compact["reused"] = True
    raw_failed = row.get("failed_tests")
    if isinstance(raw_failed, list):
        cleaned = failures.clean_names(cast(list[Any], raw_failed))
        if cleaned:
            compact["failed_tests"] = cleaned
    if status in RED_STATUSES:
        compact.update(_unknown_tests(compact.get("failed_tests", []), failures.unknown_reason(row)))
    raw_blocked = row.get("blocked_by")
    if isinstance(raw_blocked, list):
        blocked = [item for item in cast(list[Any], raw_blocked) if isinstance(item, str) and item]
        if blocked:
            compact["blocked_by"] = blocked
    return compact


def archive_report_summary(
    store: state.Store,
    report: dict[str, Any],
    *,
    phase: str,
    label: str,
    tree: str,
    clean: bool,
    exit_code: int,
    seconds: float,
    jobs: int | None = None,
    sha: str | None = None,
    mode: str | None = None,
    log: Path | None = None,
    report_errors: Sequence[str] = (),
    ts: str | None = None,
    max_reports: int = MAX_ARCHIVED_REPORTS,
) -> Path | None:
    """Archive a compact per-check timing/status summary under `<state>/reports/` with bounded retention.

    Writes atomically via `state.write_json` (which uses `fathers_common.atomic`) under the `reports` lock so
    per-check timing and failure rates survive worktree GC without growing unboundedly. Best-effort: an `OSError`
    or symlinked `reports/` directory emits a warning to stderr and returns `None` rather than failing a green run.
    """
    compact_checks: list[dict[str, Any]] = []
    raw_checks = report.get("checks")
    if isinstance(raw_checks, list):
        for raw_row in cast(list[Any], raw_checks):
            if not isinstance(raw_row, dict):
                continue
            compact = _compact_check_row(cast(dict[str, Any], raw_row))
            if compact is not None:
                compact_checks.append(compact)

    resolved_jobs: int | None = None
    raw_jobs = report.get("jobs")
    if isinstance(raw_jobs, int) and not isinstance(raw_jobs, bool) and raw_jobs > 0:
        resolved_jobs = raw_jobs
    elif isinstance(jobs, int) and not isinstance(jobs, bool) and jobs > 0:
        resolved_jobs = jobs

    total_seconds = _valid_seconds(seconds)
    iso_ts, file_ts = _summary_stamp(ts)
    summary: dict[str, Any] = {
        "v": REPORT_SUMMARY_VERSION,
        "ts": iso_ts,
        "phase": phase,
        "label": label,
        "tree": tree if clean else DIRTY_TREE,
        "clean": clean,
        "exit": exit_code,
        "checks": compact_checks,
    }
    if total_seconds is not None:
        summary["seconds"] = total_seconds
    if resolved_jobs is not None:
        summary["jobs"] = resolved_jobs
    if isinstance(sha, str) and sha:
        summary["sha"] = sha
    if isinstance(mode, str) and mode:
        summary["mode"] = mode
    if log is not None:
        summary["log"] = str(log)
    raw_env = report.get("environment")
    if isinstance(raw_env, dict):
        env_class = cast(dict[str, Any], raw_env).get("class")
        if isinstance(env_class, str) and env_class:
            summary["environment"] = env_class
    if report_errors:
        summary["report_errors"] = list(report_errors)

    try:
        with store.locked("reports"):
            reports_dir = store.reports_dir
            if reports_dir.is_symlink():
                print(
                    f"lanefather: warning: refusing to archive report summary into symlink {reports_dir}",
                    file=sys.stderr,
                )
                return None
            reports_dir.mkdir(parents=True, exist_ok=True)
            target = reports_dir / f"{file_ts}-{_safe_label(label)}-{uuid.uuid4().hex[:8]}.json"
            state.write_json(target, summary)
            if max_reports > 0:
                archived = sorted(
                    entry for entry in reports_dir.iterdir()
                    if _ARCHIVED_REPORT_RE.fullmatch(entry.name)
                    and not entry.is_symlink()
                    and entry.is_file()
                )
                if len(archived) > max_reports:
                    evict_count = len(archived) - max_reports
                    evictable = [entry for entry in archived if entry != target]
                    for stale in evictable[:evict_count]:
                        with contextlib.suppress(OSError):
                            stale.unlink()
    except OSError as error:
        print(f"lanefather: warning: could not archive report summary: {error}", file=sys.stderr)
        return None
    return target


def read_report_summaries(store: state.Store) -> list[dict[str, Any]]:
    """Read archived per-check report summaries from `<state>/reports/`, oldest to newest, skipping malformed files."""
    reports_dir = store.reports_dir
    if not reports_dir.is_dir() or reports_dir.is_symlink():
        return []
    try:
        entries = sorted(
            entry for entry in reports_dir.iterdir()
            if _ARCHIVED_REPORT_RE.fullmatch(entry.name)
            and not entry.is_symlink()
            and entry.is_file()
        )
    except OSError:
        return []
    summaries: list[dict[str, Any]] = []
    for entry in entries:
        parsed = state.read_json(entry)
        if parsed is not None:
            summaries.append(parsed)
    return summaries


def parse_report_checks(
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


@contextlib.contextmanager
def exit_on_signal() -> Generator[None]:
    """Make the first SIGINT, SIGTERM or SIGHUP a `SystemExit`, so that what this block started and made is cleaned up,
    and ignore later ones: a second would end that cleanup half done. Only the main thread can."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    received: list[int] = []

    def stop(signum: int, _frame: FrameType | None) -> None:
        if not received:
            received.append(signum)
            os.write(2, f"lane: stopping on signal {signum}; the verifier gets up to {_STOP_SECONDS:g} s\n".encode())
            raise SystemExit(128 + signum)

    previous = {signum: signal.signal(signum, stop) for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _run_captured(
    argv: Sequence[str], root: Path, env: dict[str, str], pass_fds: Sequence[int] = (),
) -> tuple[int, str, str]:
    """Run `argv` in a process group of its own: its exit code, stdout and stderr. An interrupted run stops the group,
    and lets `slotfather run` pass the signal on and wait for the verifier, which has a session of its own."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(argv, cwd=root, env=env, stdout=out, stderr=err, start_new_session=True,
                                pass_fds=pass_fds)
        try:
            proc.wait()
        except BaseException:
            builtin_verify.kill_process_groups([proc], grace=_STOP_SECONDS)
            raise
        texts: list[str] = []
        for stream in (out, err):
            stream.seek(0)
            texts.append(stream.read().decode("utf-8", errors="replace"))
        return proc.returncode, texts[0], texts[1]


def run_verify(
    cwd: str | Path,
    *,
    label: str,
    phase: str,
    store: state.Store,
    jobs: int | None = None,
    min_jobs: int | None = None,
    suites: Sequence[str] = (),
    checks: Sequence[str] = (),
    fast: bool = False,
    background: bool = False,
    extra_args: Sequence[str] = (),
    pass_fds: Sequence[int] = (),
    meta: dict[str, Any] | None = None,
    banner: str | None = None,
) -> Outcome:
    """Run verification (built-in or configured script) in `cwd`, capturing logs, stamping clean full runs, and
    recording verify-history.

    `checks` runs only those check ids, which stamps nothing. `background` queues at batch priority and may yield its
    slots, whatever priority the phase has. `extra_args` go to the verifier as they are, and
    it keeps the locks `pass_fds` until it ends, also when this process is killed.

    `fast` runs only the `[checks] fast` of the checkout, which must have one, and stamps the ledger of short gates.

    With `min_jobs`, the run is leased here for `min_jobs` to `jobs` slots and the verifier's `--jobs` is the number
    granted: a verifier that leases for itself reads `--jobs` before its lease, and may cap it. Without, the verifier
    leases."""
    root = Path(cwd)
    project = builtin_verify.checkout_config(root, store.project)
    log_path = store.log_path(label)
    if banner:
        print(banner.format(log=log_path), flush=True)

    priority, source = (("batch", "the full run in the background") if background
                        else slots.phase_priority(phase, project=project))
    slot_meta: dict[str, Any] = {**slots.priority_meta(priority, source), "phase": phase, **(meta or {})}
    env = gitops.normalize_tmpdir(dict(os.environ))
    env.update(slots.queue_environment(label, priority=priority, yieldable=background, project=project, **slot_meta))

    if project.uses_builtin_verify:
        argv: list[str] = [sys.executable, "-P", "-m", "lanefather"]
        local_cfg = root / config.CONFIG_NAME
        if local_cfg.is_file():
            argv.extend(["--config", str(local_cfg)])
        elif project.path is not None:
            argv.extend(["--config", str(project.path)])
        argv.append("verify")
        env = builtin_verify.python_module_env(env)
        env[builtin_verify.SKIP_REPORT_ARCHIVE_ENV] = "1"
    else:
        verify_script = root / project.verify
        if not verify_script.is_file():
            raise LaneError(f"verify command not found: {verify_script}")
        argv = [str(verify_script)]

    if fast and project.uses_builtin_verify:
        argv.extend(["--checks", ",".join(builtin_verify.fast_step_names(project))])
    elif checks:
        argv.extend(["--checks", ",".join(checks)])
    elif fast or suites:
        argv.extend(["--suites", ",".join(project.check_fast if fast else suites)])
    env.pop(stamp.PARTIAL_RUN_ENV, None)
    if fast or suites or checks:
        env[stamp.PARTIAL_RUN_ENV] = gitops.common_dir(root)
    argv.extend(["--keep-going", *extra_args])
    wait = slots.queue_wait(project)
    if jobs is not None and min_jobs is not None:
        argv = slots.wrap(jobs, label, ["sh", "-c", _GRANTED_JOBS, "sh", str(min_jobs), str(jobs), *argv],
                          wait=wait, meta=slot_meta, priority=priority, yieldable=background, min_count=min_jobs)
    elif jobs is not None and jobs > 0:
        argv.extend(["--jobs", str(jobs)])

    start_tree, start_state = stamp.snapshot(str(root))
    start_snap = f"{start_tree} {start_state}"
    started = _utc_now()
    t0 = time.monotonic()
    try:
        returncode, stdout, stderr = _run_captured(argv, root, env, pass_fds)
    except OSError as error:
        raise LaneError(f"failed to run verify command {argv[0]}: {error}") from None
    seconds = time.monotonic() - t0
    combined = stdout + (("\n" + stderr) if stderr else "")
    log_path.write_text(combined, encoding="utf-8")

    granted = GRANTED.search(stdout) if min_jobs is not None else None
    if min_jobs is not None and granted is None and wait is not None and returncode == slots.TIMED_OUT:
        raise LaneError(f"no slots for {label} within {wait:g} s ({project.slot_env}_WAIT); nothing was verified")
    if granted:
        jobs = int(granted.group(1))

    _, report = report_of(combined)
    stamp_info = stamp_of(combined)
    checks_rows, failed_checks, blocked_checks, report_errors = parse_report_checks(report)

    end_tree, end_state = stamp.snapshot(str(root))
    is_clean_unchanged = (
        start_state == "clean"
        and end_state == "clean"
        and start_tree == end_tree
        and bool(stamp.TREE_RE.fullmatch(start_tree))
    )

    if fast:
        stamp_info = {"stamped": False, "tree": None, "reason": "the short gate is red"}
    # Who stamps a green run: the built-in verifier and a custom stamp tool stamp their own full ones.
    stamps_here = fast or (not suites and not checks and not project.uses_builtin_verify
                           and project.stamp_tool in ("", stamp.BUILTIN))
    if report_errors:
        stamp_info = {
            "stamped": False,
            "tree": None,
            "reason": f"malformed verification report ({'; '.join(report_errors)})",
        }
    elif (
        stamps_here
        and returncode == 0
        and not failed_checks
        and not blocked_checks
        and not stamp_info["stamped"]
    ):
        common = gitops.common_dir(root)
        ok, reason, entry = stamp.finish(
            str(root), common, start_snap, stamp_file=config.FAST_STAMP_FILE if fast else project.stamp_file
        )
        if ok and entry is not None:
            stamp_info = {"stamped": True, "tree": entry.tree, "reason": None}
        else:
            stamp_info = {"stamped": False, "tree": None, "reason": reason}

    if checks_rows and not project.uses_builtin_verify:
        failures.name_failed_tests(checks_rows, root)
        recorded = start_tree if is_clean_unchanged else DIRTY_TREE
        record_verify_history(store, recorded, checks_rows, clean=is_clean_unchanged)

    summary_path: Path | None = None
    if report is not None:
        raw_sha = meta.get("sha") if meta else None
        summary_path = archive_report_summary(
            store,
            report,
            phase=phase,
            label=label,
            tree=start_tree if is_clean_unchanged else DIRTY_TREE,
            clean=is_clean_unchanged,
            exit_code=returncode,
            seconds=seconds,
            jobs=jobs,
            sha=raw_sha if isinstance(raw_sha, str) and raw_sha else None,
            mode="fast" if fast else "checks" if checks else None,
            log=log_path,
            report_errors=report_errors,
        )

    return Outcome(
        exit=returncode,
        seconds=seconds,
        log=log_path,
        stamp=stamp_info,
        report=report,
        failed_checks=failed_checks,
        blocked_checks=blocked_checks,
        started=started,
        report_errors=report_errors,
        report_summary=summary_path,
        jobs=jobs,
    )
