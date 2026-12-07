"""PID-scoped process environment readers (`/proc/<pid>/environ` on Linux, `ps -E` on macOS) (fathers#295).

Imports only os, subprocess, sys and typing, matching fathers_common.proc's fast-path invariant.
"""
from __future__ import annotations

import os
import subprocess
import sys
from typing import Mapping, Sequence

from ._ps import ProcTableError, Runner, environment, run


def _run(
    argv: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    timeout: float,
    ok: Sequence[int] | None = None,
    runner: Runner | None = None,
) -> subprocess.CompletedProcess[str]:
    if runner is not None:
        return run(argv, env=env, timeout=timeout, ok=ok, runner=runner)
    pkg = sys.modules.get(__package__ or "")
    pkg_run = getattr(pkg, "run", run) if pkg is not None else run
    result: subprocess.CompletedProcess[str] = pkg_run(argv, env=env, timeout=timeout, ok=ok)
    return result


def environments(
    cmds: Mapping[int, str],
    names: Sequence[str],
    *,
    timeout: float = 10,
    verify_cmd: bool = True,
    use_proc: bool | None = None,
    proc_root: str = "/proc",
    runner: Runner | None = None,
) -> dict[int, dict[str, list[str]] | None]:
    """pid -> the values each of `names` has in that process's environment (a name it lacks is left out), for the
    processes of `cmds` (pid -> its command as the table read it); None for one whose environment cannot be read.

    Linux (or `use_proc=True`): `/proc/<pid>/environ`; when `verify_cmd=True`, read only while `/proc/<pid>/cmdline`
    matches `cmd`. macOS: one `ps -E` call over `cmds`; when `verify_cmd=True`, a line that does not start with `cmd`
    is treated as unreadable (None). Elsewhere none can be read.
    """
    if not cmds:
        return {}
    wanted = frozenset(names)
    if sys.platform.startswith("linux") if use_proc is None else use_proc:
        found: dict[int, dict[str, list[str]] | None] = {}
        for pid, cmd in cmds.items():
            if verify_cmd:
                if not cmd:
                    found[pid] = None
                    continue
                try:
                    with open(os.path.join(proc_root, str(pid), "cmdline"), "rb") as handle:
                        raw_cmd = handle.read()
                except OSError:
                    found[pid] = None
                    continue
                live_cmd = " ".join(part.decode("utf-8", "replace") for part in raw_cmd.split(b"\0") if part).strip()
                if live_cmd != cmd:
                    found[pid] = None
                    continue
            try:
                with open(os.path.join(proc_root, str(pid), "environ"), "rb") as handle:
                    data = handle.read()
            except OSError:
                found[pid] = None
                continue
            values: dict[str, list[str]] = {}
            for item in data.split(b"\0"):
                name, equals, value = item.decode("utf-8", "replace").partition("=")
                if equals and name in wanted:
                    values.setdefault(name, []).append(value)
            found[pid] = values
        return found
    if sys.platform != "darwin":
        return {pid: None for pid in cmds}
    try:
        result = _run(
            ["ps", "-E", "-ww", "-o", "pid=,command=", "-p", ",".join(map(str, sorted(cmds)))],
            env=environment("utc"),
            timeout=timeout,
            ok=(0, 1),
            runner=runner,
        )
    except ProcTableError:
        return {pid: None for pid in cmds}
    lines: dict[int, str] = {}
    for line in result.stdout.splitlines():
        first, _, rest = line.strip().partition(" ")
        if first.isdigit():
            lines[int(first)] = rest.strip()
    found = {}
    for pid, cmd in cmds.items():
        line = lines.get(pid)
        if line is None:
            found[pid] = None
            continue
        matches = bool(cmd) and (line == cmd or line.startswith(cmd + " "))
        if verify_cmd and not matches:
            found[pid] = None
            continue
        tail = line[len(cmd):] if matches else line
        values = {}
        for word in tail.split(" ") if verify_cmd else tail.split():
            name, equals, value = word.partition("=")
            if equals and name in wanted:
                values.setdefault(name, []).append(value)
        found[pid] = values
    return found
