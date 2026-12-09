"""The waiting client (fathers#37): a request's lease (Lease), acquire() that queues it and waits for its grant,
held_again() that waits for a yielded lease to be granted again, and yield_now(). Their waits share wait_until(),
which reads config.poll_settings() once. The queue transactions live in `leases` and the command runner in `runner`."""
from __future__ import annotations

from collections.abc import Callable
import contextlib
import math
import os
from pathlib import Path
import signal
import sys
import threading
import time
from typing import Any, TypeVar, cast

from . import config as _config
from . import entry as _entry
from . import labels as _labels
from . import leases as _leases
from . import lineage as _lineage
from . import process as _process
from . import queue as _queue
from . import settings as _settings
from . import state as _state

T = TypeVar("T")


def _check_nonneg_finite(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _config.SlotError(f"{name} must be a non-negative finite number")
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise _config.SlotError(f"{name} must be a non-negative finite number")
    return result


def read(path: Path) -> dict[str, Any]:
    """The request's entry as written (whole, by rename: no lock needed); SlotError when it is gone."""
    current = _state.read_entry(path)
    if current is None or "state" not in current:
        raise _config.SlotError("the lease vanished from the queue")
    return current


def wait_until(ready: Callable[[], T | None], *, refresh: Callable[[], str | None] | None = None,
               deadline: float | None = None, between: Callable[[str | None], None] | None = None,
               changed: Callable[[str | None], bool | None] | None = None, back_off: bool = False,
               polling: tuple[float, float] | None = None) -> T | None:
    """Poll a readiness check. Queue refreshes grow apart while the reason stays the same. A waiter can report
    or give up between checks. A deadline bounds pauses, runs one final check at expiry, and returns None if the
    condition is still unmet."""
    poll, poll_max = polling or _config.poll_settings()
    said: str | None = None
    seen: str | None = None
    interval, look, waiting = poll, 0.0, None
    while True:
        if refresh is not None and time.monotonic() >= look:
            waiting = refresh()
            interval = min(interval * 1.5, poll_max) if back_off or waiting == seen else poll
            seen = waiting
            look = time.monotonic() + interval
        found = ready()
        if found is not None:
            return found
        if deadline is not None and time.monotonic() >= deadline:
            if refresh is not None:
                waiting = refresh()
            return ready()
        if between is not None:
            between(waiting)
        if not back_off and waiting != said:
            emitted = True if changed is None else changed(waiting) is not False
            if emitted:
                said = waiting
        now = time.monotonic()
        if deadline is not None and now >= deadline:
            if refresh is not None:
                waiting = refresh()
            return ready()  # another process could have granted the request while we reported its wait
        pause = poll if refresh is None else min(poll, max(0.0, look - now))
        time.sleep(pause if deadline is None else min(pause, deadline - now))


def wait_held(path: Path, again: bool = False, deadline: float | None = None,
              between: Callable[[str | None], None] | None = None,
              changed: Callable[[str | None], bool | None] | None = None, *,
              admit: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
              timeout_error: Callable[[str | None], _config.SlotTimeout] | None = None) -> dict[str, Any]:
    """Wait for the request to hold its slots. Queue refreshes grant and reap only with a trusted process table.
    A yielded lease is settled under the lock, including one an older client granted. A session run supplies
    `admit` so observing a hold and recording the run can be rechecked together. On expiry, `timeout_error`
    can include the most recent queue reason in the caller's diagnostic."""
    directory = path.parent.parent
    reason = None

    def refresh() -> str | None:
        nonlocal reason
        with _state.locked(directory), contextlib.suppress(_config.SlotError if again else _config.ProcessTableError):
            reason = _leases.grant(directory, _queue.process_table(directory))
        return reason

    def ready() -> dict[str, Any] | None:
        current = read(path)
        if admit is not None:
            return admit(current)
        if not _entry.is_held(current):
            return None
        if not again:
            return current
        with _state.editing(path) as latest:
            if latest is None:
                raise _config.SlotError("the lease vanished from the queue")
            if not _entry.is_held(latest):
                return None
            if _entry.stage_of(latest) == _entry.Stage.UNSETTLED:  # an older client granted it
                effect = _entry.settle(latest)
                _state.commit(path, latest, effect)
            return latest

    found = wait_until(ready, refresh=refresh, deadline=deadline, between=between, changed=changed, back_off=again)
    if found is None:
        if timeout_error is not None:
            raise timeout_error(reason)
        raise _config.SlotTimeout("the lease did not get its slots before the deadline")
    return found


def held_again(path: Path) -> None:
    """Waits until the yielded lease at `path` is granted again, looking at the queue as a waiter does."""
    wait_held(path, again=True)


def yield_now(path: Path, out: Any = sys.stderr, *, quiet: bool | None = None) -> bool:
    """Yields the held lease at `path` if it was asked to (leases.yield_lease()) and waits until it is held again:
    True then; False at once when nothing asked."""
    found = _leases.yield_lease(path)
    if found is None:
        return False
    entry, asker = found
    is_quiet = _config.quiet() if quiet is None else quiet
    if not is_quiet:
        print(f"slot: {entry.get('label')} yielded {entry['count']} slot(s) to {asker.get('label')}; it resumes when "
              f"they are free", file=out, flush=True)
    held_again(path)
    if not is_quiet:
        print(f"slot: {entry.get('label')} resumes with {entry['count']} slot(s)", file=out, flush=True)
    return True


class Lease:
    """A held lease, an inherited one, or none (bypass). Release it once the work has finished."""

    def __init__(self, count: int, path: Path | None = None, inherited: bool = False, yieldable: bool = False,
                 *, held: bool | None = None):
        self.count, self.path, self.inherited, self.yieldable = count, path, inherited, yieldable
        self.held: bool | None = held  # whether this client ever observed the lease as held (fathers#10)
        self.status: int | None = None  # the command's exit status, for the history, where the holder knows it
        # what the command's process tree used (TreeUsage.result), where the holder measured it
        self.usage: dict[str, Any] | None = None

    def environment(self) -> dict[str, str]:
        if self.path is None:
            return {}
        env: dict[str, str] = {}
        for prefix in _config.LEASE_ENV_PREFIXES:
            env.update({prefix + "LEASE": str(self.path), prefix + "COUNT": str(self.count),
                        prefix + "SLOTS": str(self.count)})
            if self.yieldable and not self.inherited:
                env[prefix + "YIELD"] = str(_state.marker(self.path))
        return env

    def yield_requested(self) -> dict[str, Any] | None:
        """The yield request for this lease, or None: {"by", "label", "class", "count", "at"} of the waiter that
        asked. Cheap (one stat and a small read); call it between steps."""
        return None if self.path is None or self.inherited else _state.asked(self.path)

    def yield_slots(self, out: Any = sys.stderr, *, quiet: bool | None = None) -> bool:
        """Yields the lease if it was asked to: back among the waiters, just behind the waiter that asked, until it is
        granted again; returns True then, False at once when nothing asked (or the asker no longer waits). Call it
        only between steps, with none of the lease's own work running."""
        if self.path is None or self.inherited:
            return False
        return yield_now(self.path, out=out, quiet=quiet)

    def release(self, *, left_reason: str | None = None) -> None:
        if self.path is not None and not self.inherited:
            _leases.release(self.path, self.count, self.status, self.usage, held=self.held, left_reason=left_reason)
            self.path = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.release()


def inherited(table: _queue.Table) -> Lease | None:
    """The lease this process runs under, here or in an earlier queue, as one it does not hand on or release; a
    yielded one is waited for first."""
    found = _queue.inherited_lease(table)
    if found is None:
        return None
    path, entry, count = found
    resume_lock_yield(path, entry)
    if "yielded_at" in entry:
        held_again(path)  # it yielded: what runs under it waits until it is granted again
    # A lease in an earlier queue is honoured but not handed on: nested runs find its holder among their ancestors.
    return Lease(count, path if path.parent.parent == _config.state_dir() else None, inherited=True)


def resume_lock_yield(path: Path, entry: dict[str, Any]) -> None:
    """New work under a lease that gave up its slots while its command waits on a lock (fathers#159 review): the
    lease takes the yield back (its lock mark goes, `why` "resumed") so that it is granted again in its place; the
    work then waits for that grant as under any yielded lease (held_again()). Without this a nested run in the
    lease's tree would wait for a grant the mark forbids, while the lock it waits behind may be its own tree's."""
    if path.parent.parent == _config.state_dir() and _entry.stage_of(entry) == _entry.Stage.LOCK_YIELDED:
        _leases.lock_taken(path, "resumed")


def policy() -> str:
    value = _config.setting("POLICY") or "normal"
    if value not in _config.POLICIES:
        raise _config.SlotError(f"invalid SLOTFATHER_POLICY {value!r}: use {', '.join(_config.POLICIES)}")
    return value


def acquire(count: int | str, label: str, command: str = "", out: Any = sys.stderr, wait: float | None = None,
            note: str = "", meta: dict[str, str] | None = None, yieldable: bool = False, *,
            priority: str | None = None, ticket: str | int | None = None,
            session: dict[str, Any] | None = None, naming: dict[str, str] | None = None,
            max_count: int | None = None, quiet: bool | None = None,
            progress_interval: float | None = None) -> Lease:
    """Wait in the queue for `count` slots (at most the total); the lease is held by this process until released.
    Raises SlotTimeout, having left the queue, when `wait` seconds pass first. `note` follows the first word that
    the request waits. `meta` (key -> text) goes on the queue entry and the history line; a process that inherits
    a lease keeps that lease's metadata and adds none. A `yieldable` lease may be asked to yield for interactive
    waiters (see Lease.yield_slots(); the README's client protocol); it never is otherwise. `session` makes the
    lease a measurement session's (session.py): {"name", "idle", and "expect" where given}; a live request of the
    same session name refuses it. With `quiet` (or SLOTFATHER_QUIET=1), routine wait-progress and grant lines are
    suppressed on `out`; otherwise repeated reason-change dumps are bounded by `progress_interval` (default
    SLOTFATHER_PROGRESS_INTERVAL / config.PROGRESS_INTERVAL; fathers#306)."""
    if count != "all" and (type(count) is not int or count < 1):
        raise _config.SlotError("count must be a positive integer or all")
    if max_count is not None and (count == "all" or type(max_count) is not int or max_count < int(count)):
        raise _config.SlotError("max_count must be an integer at least count")
    if progress_interval is None:
        interval = _config.progress_interval()
    else:
        interval = _check_nonneg_finite(progress_interval, "progress_interval")
    meta = _entry.checked_meta(meta)
    if priority is not None and priority not in _config.PRIORITIES:
        raise _config.SlotError(f"priority is one of {', '.join(_config.PRIORITIES)}")
    selected_priority = priority if priority is not None else "normal"
    selected_ticket = _entry.checked_ticket(ticket)
    if policy() == "bypass":
        return Lease(_settings.total())
    directory = _config.state_dir()
    table = _process.processes()
    found = inherited(table)
    if found:
        return found
    try:
        cwd = os.getcwd()
    except OSError:
        cwd = ""
    _state.require_own(directory, "a lease")
    git = _labels.git(cwd)  # before the queue lock: git may take a moment in a large repository
    path, count = _leases.enqueue(directory, count, table, label, command, cwd, selected_priority, selected_ticket,
                                  meta, naming, session, git, yieldable, wait, max_count=max_count)
    lease = Lease(count, path, yieldable=yieldable, held=False)
    deadline = None if wait is None else time.monotonic() + wait
    # A terminated waiter leaves the queue at once rather than at the next reap.
    main_thread = threading.current_thread() is threading.main_thread()
    previous_term = signal.signal(signal.SIGTERM, terminate) if main_thread else None
    queued = time.monotonic()
    warned: list[float] = []  # when it last said it waits long (WARN_REPEAT)
    said: list[str | None] = [None]  # the reason it last emitted
    is_quiet = _config.quiet() if quiet is None else quiet
    last_report: list[float] = []

    def timeout_error(waiting: str | None) -> _config.SlotTimeout:
        assert wait is not None  # a deadline exists only for a bounded wait
        return _config.SlotTimeout(f"no {count} slot(s) within {wait:g} s: {waiting or 'earlier requests first'}")

    def between(_waiting: str | None) -> None:
        warn = float(_settings.order_settings(directory).get("warn_wait") or 0)
        if warn and time.monotonic() - queued >= warn and (not warned or
                                                          time.monotonic() - warned[-1] >= _config.WARN_REPEAT):
            warned.append(time.monotonic())
            with contextlib.suppress(Exception):  # a display must never cost the request its place
                from . import query as _query  # only a request that waits loads the views
                report = _query.long_wait_report(directory, path)
                if report:  # the client's own stderr, and queue.log (EVENTS): a long wait does not go unnoticed
                    line, facts = report
                    if not is_quiet:
                        print(f"slot: {line}", file=out, flush=True)
                    _leases.waiting_long(directory, path, read(path), line, facts)

    def changed(waiting: str | None) -> bool:
        if is_quiet:
            said[0] = waiting or "earlier requests first"
            return True
        now_mono = time.monotonic()
        if last_report and interval > 0 and now_mono - last_report[-1] < interval:
            return False  # defer until interval elapses so a persistent reason change is never lost
        first = said[0] is None
        said[0] = waiting or "earlier requests first"
        print(f"slot: {label} waits for {count} slot(s): {said[0]}", file=out, flush=True)
        from . import query as _query  # only a request that waits loads the views
        with contextlib.suppress(_config.ProcessTableError):  # a display must never cost the request its place
            for line in _query.status_lines(directory):
                print(f"  {line}", file=out, flush=True)
        last_report.append(now_mono)
        if note and first:
            print(f"slot: {note}", file=out, flush=True)
        return True

    try:
        current = wait_held(path, deadline=deadline, between=between, changed=changed, timeout_error=timeout_error)
        lease.held = True
        if isinstance(current.get("count"), int) and current["count"] >= 1:
            count = lease.count = current["count"]  # the capacity changed while it waited (plan())
        if last_report and not is_quiet:
            print(f"slot: granted {count} slot(s) to {label}", file=out, flush=True)
        return lease
    except BaseException as exc:
        if isinstance(exc, _config.SlotTimeout):
            why = "timeout"
        elif isinstance(exc, (KeyboardInterrupt, SystemExit)):
            why = "signal"
        else:
            why = "error"
        lease.release(left_reason=why)
        raise
    finally:
        if previous_term is not None:
            signal.signal(signal.SIGTERM, previous_term)


def terminate(signum: int, _frame: Any) -> None:
    raise SystemExit(128 + signum)


class WaitTimeout(_config.SlotTimeout):
    """Raised by wait_for_queue() when the deadline passes before the condition is met; carries the JSON payload."""

    def __init__(self, message: str, result: dict[str, Any]):
        super().__init__(message)
        self.result = result


def _pid_matching_leases(snap: Any, pid: int, expected_start: str | None) -> list[tuple[str, str]]:
    """Return `(lease_path, lease_id)` pairs in `snap.found`, `snap.reserved`, and `snap.legacy` that `pid`
    belongs to, respecting `expected_start` so a recycled PID never matches."""
    live_start = snap.table[pid][1] if pid in snap.table else None
    if expected_start is not None and live_start is not None and live_start != expected_start:
        return []
    all_entries: list[tuple[Path, dict[str, Any], bool]] = [
        *((path, entry, True) for path, entry in snap.found),
        *((path, entry, True) for path, entry, _ in snap.reserved),
        *((path, entry, False) for path, entry, _ in snap.legacy),
    ]
    if not all_entries:
        return []
    lease_specs = [
        _process.Lease(str(path), entry.get("pid") if type(entry.get("pid")) is int else None, is_current)
        for path, entry, is_current in all_entries
    ]
    parents = _lineage.parents_of(snap.table)
    membership = _process.lease_membership(parents, lease_specs, [pid])
    matched_indices = {idx for idx, _via in membership.leases.get(pid, [])}
    matched: list[tuple[str, str]] = []
    for idx, (path, entry, _is_current) in enumerate(all_entries):
        direct = entry.get("pid") == pid
        if idx not in matched_indices and not direct:
            continue
        if direct and expected_start is not None and entry.get("start") not in (None, expected_start):
            continue
        matched.append((str(path), _entry.lease_id(path.stem, entry)))
    return matched


def wait_for_queue(*, slots: int | str | None = None, pid: int | None = None, start: str | None = None,
                   label: str | None = None, drain: bool = False, timeout: float | None = None,
                   quiet: bool | None = None, out: Any = sys.stderr) -> dict[str, Any]:
    """Block until a queue condition is met without polling `status` in a loop or spamming heartbeat lines
    (fathers#306): `--pid PID [--start START]` (no live/legacy/reserved lease for that PID), `--label L` (no live
    entry with `label` or `label_given` matching L), `--drain` (no held or waiting entries; includes an outer lease
    when called nested), or `-n N|all` (at least N gated slots available, default 1). Raises WaitTimeout (a
    SlotTimeout subclass carrying the JSON result payload) when `timeout` elapses first."""
    from . import query as _query

    if type(drain) is not bool:
        raise _config.SlotError("drain must be a boolean")
    modes = (slots is not None) + (pid is not None) + (label is not None) + bool(drain)
    if modes > 1:
        raise _config.SlotError("wait takes at most one of slots, pid, label, or drain")
    if start is not None:
        if pid is None:
            raise _config.SlotError("start requires pid")
        if type(cast(object, start)) is not str or not start.strip():
            raise _config.SlotError("start must be a non-empty string")
    if slots is not None and slots != "all" and (type(slots) is not int or slots < 1):
        raise _config.SlotError("slots must be a positive integer or 'all'")
    if pid is not None and (type(pid) is not int or pid <= 0):
        raise _config.SlotError("pid must be a positive integer")
    if label is not None and (type(cast(object, label)) is not str or not label):
        raise _config.SlotError("label must be a non-empty string")
    if timeout is not None:
        timeout = _check_nonneg_finite(timeout, "timeout")

    directory = _config.state_dir()
    is_quiet = _config.quiet() if quiet is None else quiet
    started = time.monotonic()
    deadline = None if timeout is None else started + timeout
    latest: list[dict[str, Any] | None] = [None]
    last_snap: list[tuple[int, int, int, int]] = [(0, 0, 0, 0)]
    last_reason: list[str] = ["queue busy"]
    announced: list[bool] = []
    saw_busy: list[bool] = [False]
    pinned_start: list[str | None] = [start]
    pinned_leases: list[set[tuple[str, str]] | None] = [None]
    checked_capacity: list[bool] = [False]

    def build_result(ready_flag: bool, slots_total: int, held_count: int, waiting_count: int, avail: int,
                     reason: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "v": 1,
            "ready": ready_flag,
            "matched": saw_busy[0],
            "waited": round(max(0.0, time.monotonic() - started), 2),
            "slots": slots_total,
            "held": held_count,
            "waiting": waiting_count,
            "available": avail,
        }
        if not ready_flag and reason is not None:
            payload["reason"] = reason
        return payload

    def refresh() -> str | None:
        try:
            snap = _query.pid_look(directory, pid) if pid is not None else _query.look(directory)
        except _config.ProcessTableError:
            return last_reason[0]
        _, waiting_entries = _entry.split(snap.live)
        waiting_count = len(waiting_entries)
        avail = snap.admission().room("", "", gated=True)
        last_snap[0] = (snap.slots, snap.held, waiting_count, avail)
        if pid is not None:
            matches = _pid_matching_leases(snap, pid, pinned_start[0])
            if pinned_leases[0] is not None:
                matches = [item for item in matches if item in pinned_leases[0]]
            elif matches:
                pinned_leases[0] = set(matches)
                if pinned_start[0] is None and pid in snap.table:
                    pinned_start[0] = snap.table[pid][1]
            satisfied = not matches
            reason = f"pid {pid} still in queue"
        elif label is not None:
            satisfied = not any(label in (e.get("label"), e.get("label_given")) for e in snap.live)
            reason = f"{label} still in queue"
        elif drain:
            satisfied = snap.held == 0 and waiting_count == 0
            reason = f"{snap.held} held, {waiting_count} waiting"
        else:
            if not checked_capacity[0]:
                checked_capacity[0] = True
                if type(slots) is int and slots > snap.slots:
                    raise _config.SlotError(
                        f"requested {slots} slot(s), but machine capacity is {snap.slots}"
                    )
            needed = snap.slots if slots == "all" else (1 if slots is None else min(int(slots), snap.slots))
            satisfied = avail >= needed
            reason = f"{avail}/{needed} slot(s) available"
        if satisfied:
            latest[0] = build_result(True, snap.slots, snap.held, waiting_count, avail)
            return None
        saw_busy[0] = True
        latest[0] = None
        last_reason[0] = reason
        if not is_quiet and not announced:
            print(f"slot: waiting: {reason}", file=out, flush=True)
            announced.append(True)
        return reason

    def ready() -> dict[str, Any] | None:
        return latest[0]

    found = wait_until(ready, refresh=refresh, deadline=deadline, back_off=True)
    if found is None:
        assert timeout is not None
        slots_total, held_count, waiting_count, avail = last_snap[0]
        payload = build_result(False, slots_total, held_count, waiting_count, avail, reason=last_reason[0])
        raise WaitTimeout(f"wait timed out after {timeout:g} s: {last_reason[0]}", payload)
    return found
