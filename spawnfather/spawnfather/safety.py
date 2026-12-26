"""Which processes Spawnfather may adopt, signal or report: one policy for `adopt`, a reap, `reap --pid --force`, the
sweep's unowned report and its unowned resources (docs/reference.md, Ending an entry and Sweep).

Never touched, nor anything below them: a process with a terminal and an agent session (Claude Code, Codex) are
`unsafe`; pid 0 and 1, Spawnfather itself and its ancestors are `protected`; another user's process is not ours.
An unowned process is only reported, and stopped only by `reap --pid --force` when the last sweep listed it and it
is still that process, by `reap --pid --started --cmd` when it is still the process the caller names by its
identity (Slotfather's live sweep, fathers#171), or by the sweep when its Claude Code session is certainly gone and
nothing holds it (leftovers.py, fathers#168; never one reported only for a T3 Code worktree, fathers#325); an
unowned resource is only ever reported.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
import os
import re
from typing import Any

from fathers_common import agents as _agents

from . import procs as _procs
from .state import Store, as_dict, as_list, read_json

CLAUDE = _agents.CLAUDE
CODEX = _agents.CODEX
ANTIGRAVITY = re.compile(
    r"(^|/)(antigravity(?:-[\w-]+)?|agy|language_server_(?:macos|linux)(?:_[\w-]+)?)$"
    r"|/Antigravity\.app/Contents/",
    re.IGNORECASE,
)
T3 = re.compile(
    r"(^|/)(t3-code|t3code|t3-acp|acp-mcp)$|/T3[ -]Code(?: \([^/()]+\))?\.app/Contents/",
    re.IGNORECASE,
)
T3_CHANNEL = re.compile(r"/T3[ -]Code \([^/()]+\)\.app/Contents/", re.IGNORECASE)
_APP_BUNDLE = re.compile(r"(/(?:[^ ]| (?![-/]))*?\.app/Contents/\S*)")
_INTERPRETER = re.compile(r"^(?:python(?:\d+(?:\.\d+)*)?|Python|node|bun|deno)$")
_ENV_VALUE_FLAGS = frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"})
_INLINE_CODE_FLAGS = frozenset({"-c", "-m", "-e", "--eval", "-p", "--print"})
_INTERPRETER_VALUE_FLAGS = frozenset({"-W", "-X", "-r", "--require", "--import", "--loader", "--conditions", "-C"})


AGENT_LOCK = re.compile(r"^claude agent\b.*\(pid (\d+)\)")


def _script_arg(rest: list[str]) -> str | None:
    """First non-option script argument passed to an interpreter, or None for inline code / no script."""
    index = 0
    while index < len(rest):
        word = rest[index]
        if word == "--":
            return rest[index + 1] if index + 1 < len(rest) else None
        if word in _INLINE_CODE_FLAGS:
            return None
        if word in _INTERPRETER_VALUE_FLAGS:
            index += 2
            continue
        if word.startswith("-"):
            index += 1
            continue
        return word
    return None


def _cmd_targets(cmd: str) -> tuple[str, ...]:
    """Executable (and script arg when run via an interpreter, mirroring `fathers_common.agents._targets`)."""
    stripped = cmd.strip()
    if not stripped:
        return ()
    matched = _APP_BUNDLE.match(stripped)
    if matched:
        exe, rest = matched[1], stripped[matched.end():].split()
    else:
        words = stripped.split()
        exe, rest = words[0], words[1:]
    if os.path.basename(exe) == "env":
        idx = 0
        while idx < len(rest):
            word = rest[idx]
            if word == "--":
                idx += 1
                break
            if word in _ENV_VALUE_FLAGS:
                idx += 2
                continue
            if word.startswith("-") or ("=" in word and not word.startswith("=")):
                idx += 1
                continue
            break
        if idx < len(rest):
            return _cmd_targets(" ".join(rest[idx:]))
        return (exe,)
    if _INTERPRETER.match(os.path.basename(exe)):
        script = _script_arg(rest)
        if script:
            return (exe, script)
    return (exe,)


def agent_lock_pid(lock: str) -> int | None:
    """The pid a Claude Code agent's worktree lock (`claude agent ... (pid N)`) names, or None."""
    found = AGENT_LOCK.search(lock)
    return int(found[1]) if found else None


def claude(cmd: str) -> bool:
    """A Claude Code session's process, by its command."""
    return _agents.is_claude(cmd)


def codex(cmd: str) -> bool:
    """A Codex session's process, by its command."""
    return _agents.is_codex(cmd)


def antigravity(cmd: str) -> bool:
    """An Antigravity session's process, by its command."""
    return any(ANTIGRAVITY.search(target) for target in _cmd_targets(cmd))


def t3(cmd: str) -> bool:
    """A T3 Code session's process, by its command."""
    return any(T3.search(target) for target in _cmd_targets(cmd))


def t3_channel(cmd: str) -> bool:
    """T3 Code's app of a named release channel (`T3 Code (Nightly).app`), by its command."""
    return any(T3_CHANNEL.search(target) for target in _cmd_targets(cmd))


def agent_kind(cmd: str) -> str | None:
    """The agent kind ('claude', 'codex', 'antigravity', or 't3') for `cmd`, else None."""
    common = _agents.agent_kind(cmd)
    if common is not None:
        return common
    if antigravity(cmd):
        return "antigravity"
    if t3(cmd):
        return "t3"
    return None


def agent(proc: _procs.Proc) -> bool:
    """An agent session's process (Claude Code, Codex, Antigravity or T3 Code)."""
    return agent_kind(proc.cmd) is not None


def protected(table: _procs.Table) -> set[int]:
    """pid 0 and 1, this process and its ancestors."""
    me = os.getpid()
    return {0, 1, me, *table.ancestors(me)}


def unsafe(proc: _procs.Proc) -> bool:
    """A process no reap may touch, nor anything below it: a terminal's or an agent session."""
    return bool(proc.tty) or agent(proc)


def untouchable_tree(pid: int, table: _procs.Table) -> bool:
    """Whether anything below `pid` is unsafe (a tmux server and its panes, an agent started from it)."""
    return any(unsafe(p) for p in table.descendants(pid))


def below_session(pid: int, table: _procs.Table, sessions_alive: Mapping[int, bool]) -> bool:
    """Whether `pid` runs below a live agent session (its shells, MCP and language servers at work)."""
    return any(sessions_alive.get(ancestor) for ancestor in table.ancestors(pid))


def signallable(found: Iterable[_procs.Proc], table: _procs.Table, uid: int | None = None) -> list[_procs.Proc]:
    """Those of `found` a reap may signal: this user's, not protected, neither unsafe nor below an unsafe one of
    them."""
    uid = os.getuid() if uid is None else uid
    found = list(found)
    skip = protected(table)
    excluded = {p.pid for p in found if unsafe(p)}
    for pid in excluded:
        excluded = excluded | {p.pid for p in table.descendants(pid)}
    return [p for p in found if p.uid == uid and p.pid not in skip and p.pid not in excluded]


def listed_unowned(store: Store, pid: int) -> dict[str, Any] | None:
    """The last sweep's report of this unowned pid (unowned.json), or None: what `reap --pid --force` may stop."""
    for item in as_list(as_dict(read_json(store.root / "unowned.json")).get("items")):
        if isinstance(item, dict) and as_dict(item).get("pid") == pid:
            return as_dict(item)
    return None


def adopt_refusal(pid: int, table: _procs.Table, owned: Callable[[int], bool], own_parent: bool = False
                  ) -> str | None:
    """Why `adopt` may not own this running pid, or None. `owned` tells whether an entry holds it already.
    `own_parent`: `pid` may be this process's parent, the one ancestor `background` owns (the shell that runs it,
    background.py)."""
    proc = table.get(pid)
    if proc is None:
        return "no such process"
    if proc.uid != os.getuid():
        return "another user's process"
    if pid in protected(table) and not (own_parent and pid == os.getppid() > 1):
        return "spawnfather itself or one of its ancestors"
    if agent(proc):
        return "an agent session"
    if proc.tty:
        return f"a process with a terminal ({proc.tty})"
    if untouchable_tree(pid, table):
        return "its tree holds a terminal's process or an agent session"
    if owned(pid):
        return "already owned"
    return None


def held_below(pid: int, table: _procs.Table, holders: Mapping[int, Sequence[str]]) -> list[str]:
    """The sorted active entry ids holding any descendant of `pid`."""
    return sorted({entry_id for proc in table.descendants(pid) for entry_id in holders.get(proc.pid, ())})


def force_refusal(pid: int, table: _procs.Table, store: Store, holders: Mapping[int, Sequence[str]],
                  identity: tuple[float, str] | None = None) -> str | None:
    """Why `reap --pid --force` may not stop this unowned pid, or None: the last sweep must have listed it, and it
    must still be that process and neither owned itself nor above an active entry (`holders`: pid -> entry ids).
    With `identity` (`reap --pid --started --cmd`: the epoch second it started and its command, as the caller saw
    it) that identity takes the place of the sweep's listing: the start within EPOCH_SLACK and the command must
    both match."""
    proc = table.get(pid)
    if identity is None:
        listed = listed_unowned(store, pid)
        if listed is None:
            return "the last sweep did not list it (run spawnfather sweep)"
        if proc is None:
            return "it no longer runs"
        if proc.start != _procs.norm(listed.get("start") or ""):
            return "the pid now belongs to another process (its start time changed)"
        if listed.get("cmd") is not None and not _procs.command_matches(proc.cmd, str(listed["cmd"])):
            return "the pid now belongs to another process (its command changed)"
    else:
        started, cmd = identity
        if proc is None:
            return "it no longer runs"
        if not _procs.same_process(started, None, proc):
            return "the pid now belongs to another process (its start time changed)"
        if not _procs.command_matches(proc.cmd, cmd):
            return "the pid now belongs to another process (its command changed)"
    if proc.uid != os.getuid() or unsafe(proc) or pid in protected(table):
        return "not a process spawnfather may stop"
    if untouchable_tree(pid, table):
        return "its tree holds a terminal's process or an agent session"
    if holders.get(pid):
        return "an entry owns it now (reap that entry)"
    below = held_below(pid, table, holders)
    if len(below) == 1:
        return f"its tree holds entry {below[0]} (reap that entry)"
    if below:
        return f"its tree holds entries {', '.join(below)} (reap those entries)"
    return None


def forced_targets(pid: int, table: _procs.Table) -> list[_procs.Proc]:
    """What `reap --pid --force` stops once `force_refusal` let it: the process and its descendants that are this user's
    and not protected, leaving out unsafe ones with their subtrees."""
    proc = table.get(pid)
    if proc is None:
        return []
    skip = protected(table)
    return [proc] + [p for p in table.descendants(pid, prune=unsafe) if p.uid == os.getuid() and p.pid not in skip]


def reportable(proc: _procs.Proc, uid: int, skip: set[int], owned: set[int]) -> bool:
    """Whether the sweep may report this process as unowned at all: this user's, not protected, not owned, and
    neither a terminal's process nor an agent session (its tree is checked separately)."""
    return proc.uid == uid and proc.pid not in skip and proc.pid not in owned and not unsafe(proc)


def unowned_resource(resource: Mapping[str, Any], key: str, owned: Mapping[str, str]) -> dict[str, Any] | None:
    """The report item for a running resource no entry owns, or None when one does. It is only ever reported: no
    command stops a resource that no entry owns."""
    if key in owned:
        return None
    return {**resource, "key": key, "why": f"a running {resource.get('kind')} no entry owns"}
