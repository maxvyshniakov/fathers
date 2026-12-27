"""The command runner (fathers#37): execute() runs a command in its own process group with its lease's environment,
forwarding SIGINT, SIGTERM and SIGHUP to the group, measuring its process tree (usage.Watch), reaping it with wait4,
and ending any process left in the group after it exits (fathers#275); run() is `slotfather run`: a label, a lease
(client.acquire()) and the command under it."""
from __future__ import annotations

from collections.abc import Callable, Mapping
import contextlib
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from typing import Any

from . import client as _client
from . import config as _config
from . import entry as _entry
from . import platform as _platform
from . import process as _process
from . import settings as _settings


def lease_cores(count: int, cores: int | None = None, total: int | None = None) -> int:
    """The lease's exported core share (SLOTFATHER_LEASE_CORES, fathers#11):
    `max(1, floor(min(count, total) * cores / total))`."""
    machine = _config.cores() if cores is None else cores
    capacity = _settings.total() if total is None else total
    effective = min(max(1, count), max(1, capacity))
    return max(1, math.floor(effective * max(1, machine) / max(1, capacity)))


def cores_count(label: str, cores: float | str, *, command: str | None = None,
                meta: Mapping[str, str] | None = None, quiet: bool = False) -> int:
    """`run --cores`' slot count: the slots that hold `cores` cores now, or for "auto" those that hold the median
    use of `label`/`meta`'s family (or a calibrated built-in profile, runtype.weight()), saying so on stderr unless
    `quiet`; one slot when that is unknown."""
    from . import runtype as _runtype
    if cores != "auto":
        width = _runtype.machine_width()
        return 1 if width is None else _runtype.slots_for(float(cores), *width)
    try:
        found = _runtype.weight(_config.state_dir(), label, command=command, meta=meta)
    except Exception:
        return 1
    if not quiet:
        if found["source"] == "history":
            print(f"slot: --cores auto: {found['family']} requests used a median {found['cores_p50']:.1f} cores over "
                  f"their last {found['measured']} runs; asking {found['slots']} slot(s)", file=sys.stderr, flush=True)
        elif found["source"] == "calibrated":
            print(f"slot: --cores auto: calibrated {found['cores']:.1f} cores; asking {found['slots']} slot(s)",
                  file=sys.stderr, flush=True)
        else:
            print(f"slot: --cores auto: too few measured {found['family']} runs; asking 1 slot", file=sys.stderr,
                  flush=True)
    return int(found["slots"])


GroupMembers = Callable[[int, int | None, float | None], Mapping[int, str]]
LookStarts = Callable[[list[int]], Mapping[int, tuple[str, bool]]]


def _group_alive(pgid: int) -> bool:
    """Whether any process (live or zombie) still belongs to process group `pgid`."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # macOS (XNU) returns EPERM when only unreaped zombies remain in the group
    return True


def _group_members(pgid: int, uid: int | None, since: float | None) -> dict[int, str]:
    return _process.group_starts(pgid, uid=uid, since=since)


def _look_starts(pids: list[int]) -> dict[int, tuple[str, bool]]:
    return _process.starts(pids, strict=True)


def stop_group(
    pgid: int,
    *,
    leader: int,
    since: float,
    grace: float | None = None,
    now: Callable[[], float] = time.monotonic,
    pause: Callable[[float], None] = time.sleep,
    members: GroupMembers = _group_members,
    look: LookStarts = _look_starts,
    kill: Callable[[int, int], None] = os.kill,
    group_alive: Callable[[int], bool] = _group_alive,
) -> None:
    """End live processes remaining in `pgid` after `leader` was reaped: SIGTERM, wait up to `grace` seconds
    (default SLOTFATHER_GROUP_GRACE / config.GROUP_GRACE), then SIGKILL, verifying each pid's start time before
    every signal. Aborts if `leader` reappears in the group (PGID recycled) or ps is unavailable."""
    if pgid <= 1 or not group_alive(pgid):
        return
    uid = os.geteuid()
    me = os.getpid()
    wait_grace = (
        max(0.0, _config.number_setting("GROUP_GRACE", _config.GROUP_GRACE))
        if grace is None else max(0.0, grace)
    )

    def scan() -> tuple[dict[int, str] | None, bool]:
        try:
            found = members(pgid, uid, since)
        except _process.PsError:
            return None, False
        if leader in found:
            return None, True
        return {pid: start for pid, start in found.items() if pid > 1 and pid != me}, False

    def alive_targets(expected: Mapping[int, str]) -> list[int] | None:
        if not expected:
            return []
        try:
            here = look(list(expected))
        except _process.PsError:
            return None
        return [pid for pid, start in expected.items() if pid in here and here[pid][0] == start and not here[pid][1]]

    def wait_for_exit(expected_map: Mapping[int, str], deadline: float) -> list[int]:
        checked = alive_targets(expected_map)
        left = list(expected_map) if checked is None else checked
        while left and now() < deadline:
            pause(0.05)
            checked = alive_targets({pid: expected_map[pid] for pid in left})
            if checked is not None:
                left = checked
            elif not group_alive(pgid):
                return []
        return left

    expected, recycled = scan()
    if recycled or not expected:
        return
    targets = alive_targets(expected)
    if not targets:
        return
    for pid in targets:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            kill(pid, signal.SIGTERM)
    watched = {pid: expected[pid] for pid in targets}
    deadline = now() + wait_grace
    left = wait_for_exit(watched, deadline)
    if not left and not group_alive(pgid):
        return
    kill_map: dict[int, str] = {pid: watched[pid] for pid in left}
    if group_alive(pgid):
        fresh, recycled = scan()
        if recycled:
            return
        if fresh:
            new_members = {pid: start for pid, start in fresh.items() if pid not in watched}
            if new_members:
                new_targets = alive_targets(new_members)
                if new_targets is None:
                    return
                if new_targets:
                    for pid in new_targets:
                        with contextlib.suppress(ProcessLookupError, PermissionError):
                            kill(pid, signal.SIGTERM)
                    new_watched = {pid: new_members[pid] for pid in new_targets}
                    new_left = wait_for_exit(new_watched, max(deadline, now() + wait_grace))
                    for pid in new_left:
                        kill_map[pid] = new_watched[pid]
    to_kill = alive_targets(kill_map)
    if not to_kill:
        return
    for pid in to_kill:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            kill(pid, signal.SIGKILL)
    wait_for_exit({pid: kill_map[pid] for pid in to_kill}, now() + 2.0)


def execute(argv: list[str], environment: dict[str, str], background: bool = False, marker: Path | None = None,
            directory: Path | None = None, *, over_limit: float | None = None,
            cores_budget: float | None = None) -> tuple[int, dict[str, Any] | None]:
    """Runs argv in its own process group with `environment` added and waits for it, forwarding SIGINT, SIGTERM and
    SIGHUP to the group and ending any remaining group members after the command exits (fathers#275): (its exit
    status, 128 + the signal when one ended it; what its process tree used, where measured). With `marker`, a held
    lease's entry, its tree is measured with the processes that carry that lease and its idleness recorded beside
    the entry; with only `directory`, the tree alone is measured (a run inside a session, which shares its lease
    with others)."""
    from . import usage as _usage
    if background:
        prefix = ["/usr/sbin/taskpolicy", "-b", "/usr/bin/nice", "-n", "10"] if os.access(
            "/usr/sbin/taskpolicy", os.X_OK) else ["/usr/bin/nice", "-n", "10"]
        argv = prefix + argv
    on_main = threading.current_thread() is threading.main_thread()
    child_pid: int | None = None
    reaped = False
    pending: list[int] = []
    previous: dict[int, Any] = {}
    forwarded_signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

    def forward(signum: int, _frame: Any) -> None:
        # os.killpg rather than child.send_signal, which polls and could reap the child before wait4 sees it;
        # until wait4 returns the child (a zombie at worst) keeps its pid and pins its process group.
        if reaped:
            return
        if child_pid is None:
            pending.append(signum)
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(child_pid, signum)

    if on_main:
        for signum in forwarded_signals:
            if signal.getsignal(signum) != signal.SIG_IGN:
                previous[signum] = signal.signal(signum, forward)
    try:
        began = time.monotonic()
        started = time.time() - 1
        try:
            # start_new_session gives the command its own process group (sid == pgid == child.pid) without
            # leaving it as a background group of the caller's controlling terminal (where SIGTTIN/SIGTTOU
            # would stop interactive children; slotfather imports no termios/tty).
            child = subprocess.Popen(argv, env={**os.environ, **environment}, start_new_session=True)
        except OSError as error:
            print(f"slot: {error}", file=sys.stderr)
            return 127, None
        child_pid = child.pid
        while pending:
            signum = pending.pop(0)
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(child_pid, signum)
        watch = None
        attributed = None
        if _platform.macos():
            def _attributed(pids: list[int], table: dict[int, tuple[Any, ...]]) -> set[int]:
                return _process.attributed_browser_helpers(pids, table, child.pid, started)
            attributed = _attributed
        if marker is not None:
            text = str(marker)
            def carrying(pids: list[int]) -> set[int]:
                return _process.carrying(pids, text)
            watch = _usage.Watch(_usage.TreeUsage(child.pid, started, carrying, attributed=attributed),
                                 marker.parent.parent, entry=marker, over_limit=over_limit,
                                 cores_budget=cores_budget)
        elif directory is not None:
            watch = _usage.Watch(_usage.TreeUsage(child.pid, started, attributed=attributed), directory)
        watch_started = False
        if watch is not None:
            with contextlib.suppress(RuntimeError):
                watch.start()
                watch_started = True
        try:
            _, raw, rusage = os.wait4(child.pid, 0)  # the rusage holds every descendant reaped inside the tree
            status = os.waitstatus_to_exitcode(raw)
        except ChildProcessError:
            status, rusage = child.wait(), None
        reaped = True
        if watch is not None:
            watch.usage.root_gone = True  # before any later look: the pid may be reused from now on
            if watch_started:
                watch.stop()  # observe surviving group members before stop_group() tears them down
        child.returncode = status
        stop_group(child.pid, leader=child.pid, since=started)
        usage: dict[str, Any] | None = None
        if watch is not None and watch_started:
            usage = watch.finish(rusage, time.monotonic() - began)
        return (128 - status if status < 0 else status), usage
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def run(count: int | str, label: str, argv: list[str], wait: float | None = None, meta: dict[str, str] | None = None,
        yieldable: bool = False, *, priority: str | None = None, ticket: str | int | None = None,
        labelled: bool = True, max_count: int | None = None, cores: float | str | None = None,
        counted: bool = True, quiet: bool | None = None) -> int:
    """Run argv under a lease of `count` slots; the command's exit status. Without `labelled` (no --label), `label`
    (the directory's name) gives way to one derived from the project, the command and the metadata (labels.py); a
    label that says little gets the derived parts appended, with a hint. With `cores` (`run --cores`, fathers#148)
    the lease takes the slots that hold that many cores instead of `count`: "auto" is the label family's median
    measured use, or a calibrated built-in profile, or one slot while it has too few measured runs. Without an
    explicit `-n` (`counted=False`) or `--cores`, calibrated CPU-heavy commands size their slot ask automatically
    (clamped to machine capacity; fathers#306). With `quiet` (or SLOTFATHER_QUIET=1), routine wait progress and
    advisory hints on stderr are suppressed."""
    meta = _entry.checked_meta(meta)
    naming: dict[str, Any] = {}
    nested = _client.policy() == "bypass" or bool(_config.setting("LEASE"))
    is_quiet = _config.quiet() if quiet is None else quiet
    command_str = " ".join(argv)
    if not nested:  # a nested run takes no lease and names none
        try:
            cwd = os.getcwd()
        except OSError:
            cwd = ""
        with contextlib.suppress(Exception):  # auto-tagging must never cost the run
            from . import labels as _labels
            meta, tag_warnings = _labels.auto_tags(cwd, meta)
            if not is_quiet:
                for warning in tag_warnings:
                    print(f"slot: {warning}", file=sys.stderr, flush=True)
        with contextlib.suppress(Exception):  # a name must never cost the run
            from . import labels as _labels
            naming = _labels.choose(label if labelled else None, cwd, argv, meta,
                                    None if ticket is None else str(ticket))
            label = naming["label"] or label
            if naming.get("hint") and not is_quiet:
                print(f"slot: {naming['hint']}", file=sys.stderr, flush=True)
    if cores is not None and not nested:
        count = cores_count(label, cores, command=command_str, meta=meta, quiet=is_quiet)
    elif not counted and not nested:
        with contextlib.suppress(Exception):
            from . import runtype as _runtype
            found_weight = _runtype.weight(_config.state_dir(), label, command=command_str, meta=meta)
            if found_weight["source"] == "history":
                count = int(found_weight["slots"])
            elif found_weight["source"] == "calibrated":
                calibrated_slots = int(found_weight["slots"])
                count = calibrated_slots
                profile = _runtype.calibrated_profile(label, command_str)
                if calibrated_slots > 1 and not is_quiet and profile is not None:
                    print(f"slot: calibrated {profile[0]} (~{profile[1]:g} cores): asking {calibrated_slots} "
                          f"slot(s)", file=sys.stderr, flush=True)
    try:
        background = _client.policy() == "background"
        note = _config.BATCH_NOTE if priority == "batch" else _config.ALL_NOTE if count == "all" else ""
        lease = _client.acquire(count, label, command_str, wait=wait, note=note, meta=meta,
                        yieldable=yieldable, priority=priority, ticket=ticket,
                        naming={k: naming[k] for k in ("given", "derived", "project")
                                if naming.get(k) and (k != "given" or naming[k] != label)} if naming else None,
                        max_count=max_count, quiet=is_quiet)
    except _config.SlotTimeout as error:
        print(f"slot: {label}: {error}", file=sys.stderr)
        return _config.TIMED_OUT
    except KeyboardInterrupt:
        return 130
    except SystemExit as stop:
        return int(stop.code or 1)
    if count != "all" and lease.path is not None and not lease.inherited and not is_quiet:
        with contextlib.suppress(Exception):  # a hint must never cost the run
            from . import runtype as _runtype
            found = _runtype.hint(lease.path.parent.parent, label, lease.count, command=command_str, meta=meta)
            if found:
                print(f"slot: {found}", file=sys.stderr, flush=True)
    with lease:
        marker = lease.path if lease.path is not None and not lease.inherited else None
        over_limit: float | None = None
        cores_budget: float | None = None
        if marker is not None:
            with contextlib.suppress(_config.SlotError):
                capacity = _settings.total()
                machine_cores = _config.cores()
                if capacity >= 1 and lease.count >= 1:
                    effective_slots = capacity if count == "all" or lease.count >= capacity else lease.count
                    cores_budget = effective_slots * machine_cores / capacity
                    if count != "all" and capacity > 1 and lease.count < capacity:
                        over_limit = _config.CORES_OVER * cores_budget
        child_env = lease.environment()
        child_env["SLOTFATHER_SLOTS"] = str(lease.count)
        child_env["SLOTFATHER_LEASE_CORES"] = str(lease_cores(lease.count))
        lease.status, lease.usage = execute(
            argv, child_env, background, marker, over_limit=over_limit, cores_budget=cores_budget,
        )
    return lease.status
