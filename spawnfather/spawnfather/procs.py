"""The process table: one `ps` read, identities (pid plus start time), trees and process groups.

The reader is the shared one, `fathers_common.proc` (fathers#171); this module fixes Spawnfather's columns and clock.
A process is known by its pid and its start time (`ps -o lstart` in the C locale and UTC, so every caller reads the
same text whatever its TZ). A pid alone can be reused, and so can the pair: lstart has one-second granularity, so a
pid that ends and is taken again within the same second keeps the same pair. The command is therefore the second
factor: every decision to signal a process checks the pid, the start time and the command (command_matches).
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import os
from pathlib import Path
import sys
from typing import Any

from fathers_common import proc as _proc

from .defaults import PS_TIMEOUT

LSTART = _proc.LSTART
FIELDS = "pid=,ppid=,pgid=,uid=,pcpu=,tty=,lstart=,command="

ProcError = _proc.ProcTableError
Proc = _proc.Proc
norm = _proc.norm
command_matches = _proc.command_matches
same_process = _proc.same_process
EPOCH_SLACK = _proc.EPOCH_SLACK


def started_at(lstart: str) -> float | None:
    """Epoch seconds of a UTC lstart; None when it does not parse."""
    found = _proc.parse_lstart(lstart, "utc")
    return None if found is None else float(found)


def run(argv: list[str], ok: tuple[int, ...] = (0,)) -> str:
    """The output of `argv` in the C locale and UTC; ProcError when it cannot run, times out or exits outside `ok`."""
    return _proc.run(argv, env=_proc.environment("utc"), timeout=PS_TIMEOUT, ok=ok).stdout


def parse(text: str) -> dict[int, Proc]:
    """`ps -o FIELDS` lines as Procs; a line that does not read is skipped."""
    return _proc.parse(text, FIELDS, "utc")


class Table(_proc.Table):
    """Every process at one moment. Tests build one from Procs."""

    @classmethod
    def read(cls) -> Table:
        return cls(_proc.read(FIELDS, clock="utc", timeout=PS_TIMEOUT, caller=True).procs)


def read_or_none() -> Table | None:
    """The process table, or None when it cannot be read (for callers to whom unknown is an answer)."""
    try:
        return Table.read()
    except ProcError:
        return None


def identities(pids: list[int], command: bool = False) -> dict[int, Any]:
    """pid -> start time (with `command`, pid -> (start time, command)) for those of `pids` that still run and are
    not zombies. ProcError when ps cannot be asked: an unreadable answer is never "they are gone"."""
    spec = "pid=,stat=,lstart=" + (",command=" if command else "")
    found = _proc.identities(pids, spec, clock="utc", timeout=PS_TIMEOUT, strict=True)
    if not command:
        return {pid: here.start for pid, here in found.items()}
    return {pid: (here.start, here.cmd) for pid, here in found.items()}


LINK_NAMES = ("CLAUDE_CODE_SESSION_ID", "CLAUDE_PID")  # what ties a process to the Claude Code session it came from


def environments(cmds: Mapping[int, str], names: Sequence[str] = LINK_NAMES, proc_root: str = "/proc"
                 ) -> dict[int, dict[str, list[str]] | None]:
    """pid -> the values each of `names` has in that process's environment (a name it lacks is left out), for the
    processes of `cmds` (pid -> its command as the table read it); None for one whose environment cannot be read.

    Linux: /proc/<pid>/environ, read only while /proc/<pid>/cmdline is the command the table read (tests point
    `proc_root` at a fake /proc on any system). macOS: one `ps -E` call, whose line is the command and then the
    environment as words, so a value holding a space reads as more words and a name counts only at a word's start;
    a line that does not start with the command the table read (a process that rewrote its arguments, a reused pid)
    cannot be read. Apple's own programs hide their environment from ps, so theirs reads as empty. Elsewhere none
    can be read.
    """
    if not cmds:
        return {}
    if sys.platform.startswith("linux"):
        return {pid: _proc_environ(pid, cmd, names, proc_root) for pid, cmd in cmds.items()}
    if sys.platform != "darwin":
        return {pid: None for pid in cmds}
    try:
        result = _proc.run(["ps", "-E", "-ww", "-o", "pid=,command=", "-p", ",".join(map(str, sorted(cmds)))],
                           env=_proc.environment("utc"), timeout=PS_TIMEOUT)
    except ProcError:
        return {pid: None for pid in cmds}
    lines: dict[int, str] = {}
    for line in result.stdout.splitlines():
        first, _, rest = line.strip().partition(" ")
        if first.isdigit():
            lines[int(first)] = rest.strip()
    found: dict[int, dict[str, list[str]] | None] = {}
    for pid, cmd in cmds.items():
        line = lines.get(pid)
        if line is None or not cmd or not (line == cmd or line.startswith(cmd + " ")):
            found[pid] = None
            continue
        values: dict[str, list[str]] = {}
        for word in line[len(cmd):].split(" "):
            name, equals, value = word.partition("=")
            if equals and name in names:
                values.setdefault(name, []).append(value)
        found[pid] = values
    return found


def _proc_environ(pid: int, cmd: str, names: Sequence[str], proc_root: str = "/proc"
                  ) -> dict[str, list[str]] | None:
    if not cmd:
        return None
    root = Path(proc_root, str(pid))
    try:
        raw_cmd = (root / "cmdline").read_bytes()
        live_cmd = " ".join(part.decode("utf-8", "replace") for part in raw_cmd.split(b"\0") if part).strip()
        if live_cmd != cmd:
            return None
        data = (root / "environ").read_bytes()
    except OSError:
        return None
    values: dict[str, list[str]] = {}
    for item in data.split(b"\0"):
        name, equals, value = item.decode("utf-8", "replace").partition("=")
        if equals and name in names:
            values.setdefault(name, []).append(value)
    return values


def working_dirs(uid: int, pids: Iterable[int] | None = None) -> dict[int, str]:
    """This user's processes' working directories (one lsof call); {} when lsof cannot be asked."""
    return (working_dirs_or_none(uid) if pids is None else working_dirs_or_none(uid, pids)) or {}


def _lsof_pids(target: list[int]) -> dict[int, str] | None:
    """Query `lsof` for working directories of `target` PIDs; None when `lsof` errors or prints nothing."""
    try:
        result = _proc.run(
            ["lsof", "-w", "-n", "-P", "-Fpn", "-a", "-d", "cwd", "-p", ",".join(map(str, target))],
            env=_proc.environment("utc"), timeout=PS_TIMEOUT, ok=(0, 1),
        )
    except ProcError:
        return None
    if not result.stdout.strip():
        return None
    found: dict[int, str] = {}
    current: int | None = None
    for line in result.stdout.splitlines():
        tag, value = line[:1], line[1:]
        if tag == "p":
            current = int(value) if value.isdigit() else None
        elif tag == "n" and current is not None:
            found[current] = value
    return found or None


def working_dirs_or_none(uid: int, pids: Iterable[int] | None = None) -> dict[int, str] | None:
    """This user's processes' working directories (one lsof call); None when lsof cannot be asked or lists none."""
    older_pids: set[int] = set()
    if pids is None:
        raw_since = os.environ.get("SPAWNFATHER_TEST_SINCE_EPOCH", "").strip()
        if raw_since:
            try:
                since = float(raw_since)
            except ValueError:
                since = None
            if since is not None:
                try:
                    table = Table.read()
                except ProcError:
                    return None
                ancestors: set[int] = {p for p in (os.getpid(), os.getppid()) if p > 0}
                cursor = os.getppid()
                while cursor > 1:
                    proc = table.procs.get(cursor)
                    if proc is None or proc.ppid <= 1 or proc.ppid in ancestors:
                        break
                    ancestors.add(proc.ppid)
                    cursor = proc.ppid
                recent: set[int] = set(ancestors)
                for proc in table.procs.values():
                    if proc.uid != uid:
                        continue
                    if proc.pid in ancestors:
                        recent.add(proc.pid)
                        continue
                    started = started_at(proc.start)
                    if started is None or started >= since:
                        recent.add(proc.pid)
                    else:
                        older_pids.add(proc.pid)
                pids = recent
    if pids is not None:
        target = sorted({int(p) for p in pids if int(p) > 0} | {os.getpid()})
        found = _lsof_pids(target)
        if found is None:
            return None
        for pid in older_pids:
            found.setdefault(pid, "/")
        return found
    listed = _proc.working_dirs({}, uid, timeout=PS_TIMEOUT, use_proc=False)
    if not listed.complete:
        return None
    return {pid: cwd.path for pid, cwd in listed.paths.items()} or None
