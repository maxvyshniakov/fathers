"""Who owns an entry, and whether that owner still lives.

An owner is the agent session that ran `spawnfather own` (Claude Code or Codex), the subagent inside it when the
PreToolUse hook saw which one ran the command, and the lane, when one is known. Outside an agent the owner is the
process that ran spawnfather (a terminal's shell, a script).

  claude   CLAUDE_CODE_SESSION_ID; the session's process is CLAUDE_PID. Claude Code keeps a registry of live
           sessions, ~/.claude/sessions/<pid>.json ({pid, sessionId, procStart, startedAt}); a session lives while
           its recorded process runs or the registry names it with a running process (a resumed session gets a
           new process). $SPAWNFATHER_CLAUDE_SESSIONS moves the registry (tests).
  codex    CODEX_THREAD_ID (or CODEX_SESSION_ID); the session's process is the nearest `codex` ancestor.
  shell    the nearest ancestor with a terminal (a person's shell); none outside a terminal (a script, cron), and
           then only the TTL ends the entry.
  lane     `--owner lane:<project>/<id>` (fathers#171): a Lanefather lane, which has no process. Its entries have no
           TTL and never end because the owner is gone (alive is always unknown): only a reap that names the lane,
           a person's reap, or the resource disappearing ends them. The project is everything before the last `/`
           (Lanefather names the main checkout's path), so two projects with the same lane id never cross.

The subagent comes from a claim: the PreToolUse hook writes the session, agent id and command of every Bash call
that names spawnfather or legacy junkfather (hook.py); `own` takes the newest claim of its session whose command
holds `own` and every one of its arguments, and marks it used for those arguments; anything less leaves the entry to
the session alone (a session-level entry lives longer, never shorter). Two
agents of one session running the same command within CLAIM_AMBIGUOUS seconds make the claim ambiguous: the entry
then belongs to the session alone, and says so.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import contextlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any, TypeVar

from . import procs as _procs
from . import safety as _safety
from .defaults import CLAIM_AMBIGUOUS, CLAIM_KEEP, CLAIM_WINDOW
from .state import Store, as_dict, read_json, write_atomic

Owner = dict[str, Any]


TOOL_NAMES = ("spawnfather", "junkfather")
AGENT_KINDS: tuple[str, ...] = ("claude", "codex", "antigravity", "t3")

# Antigravity / T3 Code session environment variables, ranked most-specific first so an explicit
# conversation/thread/session id wins over a generic marker when both Antigravity and T3 vars are set.
EXTERNAL_AGENT_VARS: tuple[tuple[str, str], ...] = (
    ("ANTIGRAVITY_CONVERSATION_ID", "antigravity"),
    ("T3_THREAD_ID", "t3"),
    ("T3CODE_THREAD_ID", "t3"),
    ("T3_CODE_THREAD_ID", "t3"),
    ("ANTIGRAVITY_SESSION_ID", "antigravity"),
    ("T3_SESSION_ID", "t3"),
    ("ANTIGRAVITY_AGENT", "antigravity"),
    ("T3_ACP_MCP_ENDPOINT", "t3"),
)


def _external_agent(env: Mapping[str, str]) -> tuple[str, str] | None:
    """Return `(kind, session_id)` for the most specific Antigravity or T3 Code session variable set in `env`."""
    for var, kind in EXTERNAL_AGENT_VARS:
        value = (env.get(var) or "").strip()
        if value:
            return kind, value
    return None


def _t3_owner(cmd: str) -> bool:
    """T3 Code as a process an owner may be pinned to. Not a named channel's app (`T3 Code (Nightly).app`): the end
    of a pinned process reaps the entry, and entries of its threads end by their TTL only (fathers#325)."""
    return _safety.t3(cmd) and not _safety.t3_channel(cmd)


def _nearest_external_ancestor(table: _procs.Table | None, me: int, kind: str,
                               env: Mapping[str, str]) -> _procs.Proc | None:
    """Nearest live Antigravity or T3 Code agent ancestor for a session, or None (TTL-only, like codex).

    Explicit PID env vars (`ANTIGRAVITY_PID`, `T3_PID`, `T3CODE_PID`) are accepted only when `pid > 1` and the
    process is either in `table.ancestors(me)` or matches the agent predicate, so recycled/unrelated PIDs or PID 1
    are never recorded. When no matching agent ancestor exists, returns None rather than pinning transient wrappers
    (`env`, `npm`, `make`, ...) or terminal/system daemons (`tmux`, `sshd`, `Terminal`, PID 1).
    """
    if table is None:
        return None
    primary = _safety.antigravity if kind == "antigravity" else _t3_owner
    secondary = _t3_owner if kind == "antigravity" else _safety.antigravity
    ancestors = set(table.ancestors(me))
    pid_vars = ("ANTIGRAVITY_PID",) if kind == "antigravity" else ("T3_PID", "T3CODE_PID")
    for var in pid_vars:
        raw = (env.get(var) or "").strip()
        if raw.isdigit():
            pid = int(raw)
            if pid <= 1:
                continue
            proc = table.get(pid)
            if proc is not None and (pid in ancestors or primary(proc.cmd) or secondary(proc.cmd)):
                return proc
    return nearest(table, me, primary) or nearest(table, me, secondary)


LANE_PREFIX = "lane:"
LANE_ID = re.compile(r"\A[A-Za-z0-9_.-]{1,128}\Z")


def lane_owner(text: str) -> Owner:
    """The owner `lane:<project>/<id>` names: the project is everything before the last `/`, which may hold `/`
    itself (a path). ValueError when the text is not that form."""
    if not text.startswith(LANE_PREFIX):
        raise ValueError(f"not a lane owner: {text!r} (lane:<project>/<id>)")
    project, slash, lane = text[len(LANE_PREFIX):].rpartition("/")
    if not slash or not project.strip("/") or not LANE_ID.match(lane) or lane in (".", ".."):
        raise ValueError(f"not a lane owner: {text!r} (lane:<project>/<id>, the id letters, digits, '.', '_', '-')")
    if len(project) > 1024 or any(not c.isprintable() for c in project):
        raise ValueError(f"not a lane owner: {text!r} (the project must be printable text)")
    return {"kind": "lane", "session": None, "agent": None, "agent_type": None, "pid": None, "pid_start": None,
            "lane": lane, "lane_project": project}


def is_lane_owner(text: str | None) -> bool:
    return bool(text) and str(text).startswith(LANE_PREFIX)


def lane_key(owner: Mapping[str, Any]) -> str | None:
    """`lane:<project>/<id>` of a lane owner, None for any other owner."""
    if owner.get("kind") != "lane" or not owner.get("lane") or not owner.get("lane_project"):
        return None
    return f"{LANE_PREFIX}{owner['lane_project']}/{owner['lane']}"


def same_lane(owner: Mapping[str, Any], lane: Mapping[str, Any]) -> bool:
    """Whether `owner` is the lane owner `lane` (both its project and its id)."""
    return owner.get("kind") == "lane" and owner.get("lane") == lane.get("lane") \
        and owner.get("lane_project") == lane.get("lane_project")


def registry_dir() -> Path:
    configured = os.environ.get("SPAWNFATHER_CLAUDE_SESSIONS") or os.environ.get("JUNKFATHER_CLAUDE_SESSIONS")
    return Path(configured or Path.home() / ".claude" / "sessions").expanduser()


def lane_of(env: Mapping[str, str], cwd: str) -> str | None:
    """LANEFATHER_LANE or SPAWNFATHER_LANE (or legacy JUNKFATHER_LANE), else the lane whose worktree holds cwd in the
    lane records ($SPAWNFATHER_LANE_RECORDS, or `lane_records` in ~/.config/mastack/hooks.json)."""
    for name in ("SPAWNFATHER_LANE", "JUNKFATHER_LANE", "LANEFATHER_LANE"):
        if env.get(name):
            return env[name]
    records = env.get("SPAWNFATHER_LANE_RECORDS") or env.get("JUNKFATHER_LANE_RECORDS")
    if not records:
        config = as_dict(read_json(Path(env.get("MASTACK_CONFIG") or Path.home() / ".config" / "mastack")
                                   / "hooks.json"))
        records = config.get("lane_records")
    if not isinstance(records, str) or not records:
        return None
    root = os.path.realpath(cwd)
    try:
        names = sorted(os.listdir(os.path.expanduser(records)))
    except OSError:
        return None
    best: tuple[int, str] | None = None
    for name in names:
        data = as_dict(read_json(Path(os.path.expanduser(records)) / name) if name.endswith(".json") else None)
        worktree = data.get("worktree")
        if not isinstance(worktree, str) or not data.get("id"):
            continue
        tree = os.path.realpath(worktree)
        if (
            (root == tree or root.startswith(tree.rstrip("/") + "/"))
            and data.get("status") != "done"
            and (best is None or len(tree) > best[0])
        ):
            best = (len(tree), str(data["id"]))
    return best[1] if best else None


def nearest(table: _procs.Table | None, pid: int, test: Callable[[str], bool]) -> _procs.Proc | None:
    """`pid` or its nearest ancestor whose command passes `test` (safety.claude, safety.codex)."""
    if table is None:
        return None
    for here in [pid, *table.ancestors(pid)]:
        proc = table.get(here)
        if proc is not None and test(proc.cmd):
            return proc
    return None


def detect(env: Mapping[str, str], table: _procs.Table | None, cwd: str, me: int | None = None) -> Owner:
    me = os.getpid() if me is None else me
    owner: Owner = {"kind": "shell", "session": None, "agent": None, "agent_type": None, "pid": None,
                    "pid_start": None, "lane": lane_of(env, cwd)}
    session = env.get("CLAUDE_CODE_SESSION_ID")
    codex = env.get("CODEX_THREAD_ID") or env.get("CODEX_SESSION_ID")
    external = None if (session or codex) else _external_agent(env)
    if session:
        owner.update(kind="claude", session=session)
        pid = int(env["CLAUDE_PID"]) if (env.get("CLAUDE_PID") or "").isdigit() else None
        proc = table.get(pid) if table is not None and pid else None
        if proc is None and table is not None:
            proc = nearest(table, me, _safety.claude)
    elif codex:
        owner.update(kind="codex", session=codex)
        proc = nearest(table, me, _safety.codex)
    elif external is not None:
        ext_kind, ext_session = external
        owner.update(kind=ext_kind, session=ext_session)
        proc = _nearest_external_ancestor(table, me, ext_kind, env)
    else:
        proc = None
        if table is not None and me in table.procs:
            proc = next((table.procs[p] for p in table.ancestors(me) if table.procs[p].tty), None)
    if proc is None and owner["kind"] == "claude" and table is not None:
        for record in registry() or []:
            if record.get("sessionId") == session and registered_alive(record, table):
                proc = table.get(record["pid"])
                break
    if proc is not None:
        owner.update(pid=proc.pid, pid_start=proc.start)
    return owner


def resolve(env: Mapping[str, str], table: _procs.Table | None, cwd: str, store: Store,
            words: Sequence[str] = (), lane: str | None = None, agent: str | None = None,
            claims: bool = True) -> Owner:
    """The owner of what a command starts or adopts: the detected session (`detect`), the --lane and --agent
    overrides, and with `claims` (own, own-resource) the subagent from SPAWNFATHER_AGENT (or legacy JUNKFATHER_AGENT)
    or from the claim holding `words` (spawnfather's own arguments), with `claim_note` saying why there is none.
    `adopt` takes no claim: it names a process that runs already, and keeps its owner to the session and the
    overrides."""
    who = detect(env, table, cwd)
    if lane:
        who["lane"] = lane
    if agent:
        who["agent"] = agent
    elif not claims:
        pass
    elif who["kind"] == "claude" and (env.get("SPAWNFATHER_AGENT") or env.get("JUNKFATHER_AGENT")):
        who["agent"] = env.get("SPAWNFATHER_AGENT") or env["JUNKFATHER_AGENT"]
    elif who["kind"] == "claude" and who.get("session"):
        claim, note = find_claim(store, who["session"], list(words))
        if claim is not None:
            who["agent"], who["agent_type"] = claim.get("agent"), claim.get("agent_type")
        who["claim_note"] = note
    return who


def hand_target(to: str, env: Mapping[str, str], table: _procs.Table | None, cwd: str
                ) -> tuple[Owner | None, str]:
    """The owner `hand --to` names, and a warning ("" when none); (None, why) when it names no owner. `self` is
    this command's session; another id is a Claude Code session with its process when the registry names it live,
    else a session to come (Codex when the registry never named it). The target has no subagent and no lane yet:
    a hand-over keeps the entry's lane when the target has none (entry.handed)."""
    if to == "self":
        target = detect(env, table, cwd)
        if not target.get("session"):
            return None, "--to self needs an agent session (CLAUDE_CODE_SESSION_ID or CODEX_THREAD_ID)"
        target["agent"] = None
        return target, ""
    target = {"kind": "claude", "session": to, "agent": None, "agent_type": None, "pid": None,
              "pid_start": None, "lane": None}
    for record in registry() or []:
        if record.get("sessionId") == to and table is not None and registered_alive(record, table):
            proc = table.get(record["pid"])
            target.update(pid=record["pid"], pid_start=proc.start if proc else None)
            return target, ""
    target["kind"] = "codex" if not any(r.get("sessionId") == to for r in registry() or []) else "claude"
    return target, (f"no live Claude Code session {to} in the registry; the entry ends at its TTL or when swept as "
                    "orphaned if that session never shows up")


def from_env(env: Mapping[str, str], parent: int | None = None) -> Owner:
    """Whoever runs this command, from the environment alone (no process table): an agent session by
    CLAUDE_CODE_SESSION_ID, CODEX_THREAD_ID, Antigravity or T3 Code session variables (with CLAUDE_PID), else this
    process's parent. Event actors use it (events.caller); unlike `detect` it ignores CODEX_SESSION_ID and names a
    Codex caller kind "claude", which only the agent-or-process distinction of an actor reads (fathers#79)."""
    session = env.get("CLAUDE_CODE_SESSION_ID") or env.get("CODEX_THREAD_ID")
    kind = "claude" if session else "shell"
    if not session:
        external = _external_agent(env)
        if external is not None:
            kind, session = external
    pid = env.get("CLAUDE_PID", "")
    return {"kind": kind, "session": session,
            "pid": int(pid) if session and kind == "claude" and pid.isdigit()
            else (os.getppid() if parent is None else parent),
            "lane": env.get("SPAWNFATHER_LANE") or env.get("JUNKFATHER_LANE") or env.get("LANEFATHER_LANE")}


def describe(owner: Owner) -> str:
    if owner.get("kind") == "lane":
        return f"lane {owner.get('lane_project')}/{owner.get('lane')}"
    if owner.get("kind") == "shell":
        text = f"shell pid {owner.get('pid')}"
    else:
        text = f"{owner.get('kind')} {str(owner.get('session') or '?')[:8]}"
        if owner.get("agent"):
            text += f"/{str(owner['agent'])[:8]}"
    return text + (f" lane {owner['lane']}" if owner.get("lane") else "")


# Liveness

def registry(directory: Path | None = None) -> list[dict[str, Any]] | None:
    """Claude Code's live-session records; None when the registry directory does not exist."""
    directory = directory or registry_dir()
    try:
        names = os.listdir(directory)
    except OSError:
        return None
    found: list[dict[str, Any]] = []
    for name in names:
        if name.endswith(".json"):
            data = as_dict(read_json(directory / name))
            if isinstance(data.get("pid"), int):
                found.append(data)
    return found


def registered_alive(record: dict[str, Any], table: _procs.Table) -> bool:
    """Whether a registry record's process still runs: its pid, started when the record says (procStart is UTC;
    startedAt, milliseconds since the epoch, is taken a moment after the process started)."""
    proc = table.get(record.get("pid"))
    if proc is None or proc.started is None:
        return False
    if isinstance(record.get("procStart"), str):
        recorded = _procs.started_at(record["procStart"])
        if recorded is not None:
            return abs(recorded - proc.started) <= 1  # both UTC
    if isinstance(record.get("startedAt"), (int, float)):
        return -2 <= record["startedAt"] / 1000 - proc.started <= 120
    return _safety.claude(proc.cmd)


def alive(owner: Owner, table: _procs.Table | None,
          sessions: list[dict[str, Any]] | None = None) -> bool | None:
    """True: the owner runs; False: it is gone; None: unknown (never a reason to reap). A lane owner is always
    unknown: only a reap that names it ends its entries."""
    if table is None or owner.get("kind") == "lane":
        return None
    if owner.get("pid") and table.alive(owner.get("pid"), owner.get("pid_start")):
        return True
    if owner.get("kind") == "claude" and owner.get("session"):
        if sessions is None:
            sessions = registry()
        if sessions is not None and any(r.get("sessionId") == owner["session"] and registered_alive(r, table)
                                        for r in sessions):
            return True
    # Without a recorded process only a positive answer counts: an unregistered session is unknown, not gone.
    return False if owner.get("pid") else None


# Claims

SAFE_NAME = re.compile(r"\A[\w.-]{1,128}\Z")  # a session or tool-use id that may name a claim's file


def claim_path(store: Store, session: str, tool_use: str) -> Path:
    if not (SAFE_NAME.match(session) and SAFE_NAME.match(tool_use)) or session.startswith(".") \
            or tool_use.startswith("."):
        raise ValueError("unsafe claim name")
    return store.claims_dir / session / f"{tool_use}.json"


def write_claim(store: Store, data: Mapping[str, Any], now: float | None = None, background: bool = False,
                description: str | None = None) -> Path | None:
    """The claim of a Bash call; `background`: one the hook rewrote to own itself (background.py), with the call's
    description."""
    session, tool_use = data.get("session_id"), data.get("tool_use_id")
    command = as_dict(data.get("tool_input")).get("command")
    if not (isinstance(session, str) and isinstance(tool_use, str) and isinstance(command, str)):
        return None
    try:
        path = claim_path(store, session, tool_use)
    except ValueError:
        return None
    now = time.time() if now is None else now
    claim: dict[str, Any] = {"v": 1, "at": now, "session": session, "agent": data.get("agent_id"),
                             "agent_type": data.get("agent_type"), "tool_use_id": tool_use, "command": command}
    if background:
        claim.update(background=True, description=description)
    write_atomic(path, claim)
    prune_claims(store, now)
    return path


def prune_claims(store: Store, now: float) -> None:
    try:
        sessions = os.listdir(store.claims_dir)
    except OSError:
        return
    for session in sessions:
        directory = store.claims_dir / session
        try:
            names = os.listdir(directory)
        except OSError:
            continue
        for name in names:
            path = directory / name
            try:
                if now - path.stat().st_mtime > CLAIM_KEEP:
                    path.unlink()
            except OSError:
                pass
        with contextlib.suppress(OSError):
            directory.rmdir()  # only when empty


def score(command: str, words: list[str]) -> int:
    """How many of `words` (spawnfather's own arguments) the Bash command holds, in order; -1 when it names neither
    spawnfather nor legacy junkfather."""
    positions = [command.find(name) for name in TOOL_NAMES if name in command]
    if not positions:
        return -1
    position, found = min(positions), 0
    for word in words:
        at = command.find(word, position)
        if at >= 0:
            found += 1
            position = at + len(word)
    return found


def find_claim(store: Store, session: str, words: list[str], now: float | None = None
               ) -> tuple[dict[str, Any] | None, str]:
    """The claim of the Bash call that ran this spawnfather, and a note: "" when it is clear, else why the entry
    belongs to the session alone. Only a claim holding every word, not yet used for these words, counts; the one
    taken is marked used for them."""
    now = time.time() if now is None else now
    directory = store.claims_dir / session
    try:
        names = os.listdir(directory)
    except OSError:
        return None, "no claim (is the spawnfather PreToolUse hook installed?)"
    claims: list[dict[str, Any]] = []
    for name in names:
        data = as_dict(read_json(directory / name) if name.endswith(".json") else None)
        if isinstance(data.get("command"), str) \
                and isinstance(data.get("at"), (int, float)) and 0 <= now - data["at"] <= CLAIM_WINDOW \
                and words not in (data.get("used") or []) and score(data["command"], words) == len(words):
            claims.append(data)
    if not claims:
        return None, "no claim names this command (is the spawnfather PreToolUse hook installed?)"
    top = sorted(claims, key=lambda d: d["at"], reverse=True)
    newest = top[0]
    rivals = [d for d in top[1:] if newest["at"] - d["at"] <= CLAIM_AMBIGUOUS and d.get("agent") != newest.get("agent")]
    if rivals:
        return None, "ambiguous: agents of this session ran the same command together"
    newest["used"] = [*(newest.get("used") or []), list(words)]
    with contextlib.suppress(OSError, ValueError):
        write_atomic(claim_path(store, session, str(newest.get("tool_use_id"))), newest)
    return newest, ""


_EntryT = TypeVar("_EntryT", bound=Mapping[str, Any])


def dead_entries(entries: Sequence[_EntryT], table: _procs.Table) -> list[_EntryT]:
    """Entries whose owning session process is confirmed dead against the process table and Claude registry."""
    sessions = registry()
    return [e for e in entries if alive(e.get("owner") or {}, table, sessions) is False]


def dumps(owner: Owner) -> str:
    return json.dumps(owner, sort_keys=True)
