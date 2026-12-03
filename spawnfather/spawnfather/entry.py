"""The entry lifecycle: its states and every allowed transition (docs/reference.md, Entry).

  starting --started--> running --begin_reap--> reaping --end_reap--> reaped
     |                  |  ^  ^                    |  |
     +--failed--> failed|  |  +----end_reap--------+  +--release_stuck--> running (its reaper died)
                        |  +--revived-- gone (the supervisor's child still runs)
                        +--exited--> exited, +--gone--> gone

Process entries and resource entries (`mode: "resource"`) go through the same transitions. Each one reads, checks and
writes the entry under the store's lock, and returns the entry as written, or None when its precondition no longer
held (someone else moved the entry first), in which case nothing is written. No other module writes a state.
"""
from __future__ import annotations

import os
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, TypedDict, cast

from . import procs as _procs
from .state import Store, VERSION


class _Written(TypedDict):
    """The keys `new` writes into every entry (docs/reference.md, Entry)."""
    v: int
    id: str
    label: Optional[str]
    argv: List[str]
    cwd: str
    created: float
    ttl: float
    expires: float
    keep: str  # owner | session
    owner: Dict[str, Any]  # owner.py: kind, session, agent, agent_type, pid, pid_start, lane
    mode: str  # attached | detached | adopted | resource
    state: str  # STATES
    pid: Optional[int]
    pgid: Optional[int]
    start: Optional[str]
    seen: Optional[str]
    group: bool
    known: List[List[Any]]  # [pid, start]
    supervisor: Optional[Dict[str, Any]]  # {pid, start}
    log: Optional[str]


class Entry(_Written, total=False):
    """An entry as `entries/<id>.json` holds it. The keys below are absent from entries older releases wrote
    (`known_seen`, `handed`, `claim_note`) or appear with the state that sets them. A file is read as it is
    (state.entry_of): code that cannot rule out an older or damaged file reads with `.get`, as it always did."""
    known_seen: List[List[Any]]  # [pid, start, command]
    handed: List[Dict[str, Any]]  # {at, from, to}
    claim_note: str
    resource: Dict[str, Any]  # resource entries: {kind, id, name, ...}
    reaping: Dict[str, Any]  # {reason, at, by, by_start} while reaping
    ended: Optional[float]
    exit: Optional[int]
    end: Optional[Dict[str, Any]]  # {reason, result, how, pids} once reaped
    error: str  # why it failed
    last_error: Dict[str, Any]  # the last reap that failed: {at, ...}
    daemons: List[List[Any]]  # [pid, start, command]: detached daemons its processes started (browser.py)
    auto: str  # "background" (background.py) or "browser" (foreground agent-browser daemon, browser.py)
    tool_use_id: str  # the background call's
    no_ttl: bool  # a main-session background call's: `expires` is far away (defaults.NO_TTL), the session ends it
    browser_session: str  # the agent-browser session name for an auto-owned foreground daemon (browser.py)
    browser_dir: str  # the ~/.agent-browser (or $SPAWNFATHER_AGENT_BROWSER) directory holding that session


STARTING = "starting"
RUNNING = "running"
REAPING = "reaping"
EXITED = "exited"
REAPED = "reaped"
GONE = "gone"
FAILED = "failed"
AUTO_BACKGROUND = "background"
AUTO_BROWSER = "browser"

STATES = (STARTING, RUNNING, REAPING, EXITED, REAPED, GONE, FAILED)
LIVE = (RUNNING, REAPING)  # a resource is held: no second entry may own it
OPEN = (RUNNING, STARTING)  # reap, hand and extend take it
ACTIVE = (RUNNING, STARTING, REAPING)  # list and status show it; the supervisor keeps watching it


def new(store: Store, argv: List[str], ttl: float, keep: str, label: Optional[str], owner: Dict[str, Any],
        mode: str, cwd: str, now: Optional[float] = None) -> Entry:
    """A starting entry, not yet saved. `owner["claim_note"]` moves to the entry."""
    now = time.time() if now is None else now
    return {"v": VERSION, "id": store.new_id(), "label": label, "argv": argv, "cwd": cwd, "created": now,
            "ttl": ttl, "expires": now + ttl, "keep": keep, "owner": owner, "mode": mode, "state": STARTING,
            "pid": None, "pgid": None, "start": None, "seen": None, "group": True, "known": [], "known_seen": [],
            "handed": [],
            "supervisor": None, "log": None, "claim_note": owner.pop("claim_note", "")}


def set_known(entry: Entry, found: Sequence[_procs.Proc]) -> None:
    """An entry's `known` members (pid, start) and, beside them, the command each showed (`known_seen`)."""
    entry["known"] = [[p.pid, p.start] for p in found]
    entry["known_seen"] = [[p.pid, p.start, p.cmd] for p in found]


def _move(store: Store, entry_id: str, allowed: Callable[[Entry], bool], change: Callable[[Entry], None]
          ) -> Optional[Entry]:
    """Apply `change` when `allowed` holds for the entry as read under the lock; the entry, or None."""
    applied: List[bool] = []

    def step(e: Entry) -> Optional[bool]:
        if not allowed(e):
            return False
        change(e)
        applied.append(True)
        return None

    entry = store.update(entry_id, step)
    return entry if applied else None


def _from(*states: str) -> Callable[[Entry], bool]:
    return lambda e: e.get("state") in states


# Starting

def save_starting(store: Store, entry: Entry) -> None:
    """Record a new entry (from `new`) before its command starts."""
    with store.lock():
        store.save(entry)


def started(store: Store, entry_id: str, leader: _procs.Proc, supervisor: Dict[str, Any]) -> Optional[Entry]:
    """starting -> running, with the leader's identity: it leads a group of its own, and is its only known member."""
    def change(e: Entry) -> None:
        e.update({"state": RUNNING, "pid": leader.pid, "pgid": leader.pid, "start": leader.start,
                  "seen": leader.cmd, "supervisor": supervisor})
        set_known(e, [leader])
    return _move(store, entry_id, _from(STARTING), change)


def failed(store: Store, entry_id: str, error: str, now: Optional[float] = None, start_error: bool = False
           ) -> Optional[Entry]:
    """starting -> failed: its command could not start, its identity could not be read, or it never started.
    `start_error`: the command's own start failed, whose error replaces a failure the sweep recorded meanwhile
    ("never started"), as it always did."""
    at = time.time() if now is None else now
    allowed = _from(STARTING, FAILED) if start_error else _from(STARTING)
    return _move(store, entry_id, allowed, lambda e: e.update({"state": FAILED, "ended": at, "error": error}))


def adopted(store: Store, entry: Entry, leader: _procs.Proc, members: Sequence[_procs.Proc]) -> Entry:
    """A new entry (from `new`) for a process that already runs, saved as running: its group when it leads one."""
    entry.update({"state": RUNNING, "pid": leader.pid, "pgid": leader.pgid, "start": leader.start,
                  "seen": leader.cmd, "group": leader.pgid == leader.pid})
    set_known(entry, members)
    with store.lock():
        store.save(entry)
    return entry


def resource_owned(store: Store, entry: Entry, resource: Dict[str, Any], holds: Callable[[Entry], bool]
                   ) -> Tuple[Optional[Entry], Optional[str]]:
    """A new entry (from `new`) for a resource that runs now, saved as running; refused (None and the id of the
    holder) when a live entry holds that resource already."""
    entry.update({"state": RUNNING, "group": False, "resource": resource})
    with store.lock():
        holder = next((e["id"] for e in store.entries() if e.get("state") in LIVE and holds(e)), None)
        if holder:
            return None, holder
        store.save(entry)
    return entry, None


# Running

def refreshed(store: Store, entry_id: str, members_of: Callable[[Entry], List[_procs.Proc]],
              code: Optional[int], now: Optional[float] = None) -> Tuple[Optional[Entry], bool, int]:
    """The supervisor's refresh of a running entry: its `known` members as `members_of` finds them now; with none
    left and its command's exit `code` known, running -> exited. Returns (the entry, whether it exited, how many
    members remain); the entry is None when it was not running or nothing was written."""
    result: Dict[str, int] = {"done": 0, "left": 0}

    def step(e: Entry) -> Optional[bool]:
        if e.get("state") != RUNNING:
            return False
        members = members_of(e)
        result["left"] = len(members)
        if members:
            set_known(e, members)
            return None
        if code is None:
            return False
        e.update({"state": EXITED, "ended": time.time() if now is None else now, "exit": code, "known": [],
                  "known_seen": []})
        result["done"] = 1
        return None

    entry = store.update(entry_id, step)
    return entry, bool(result["done"]), int(result["left"])


def known(store: Store, entry_id: str, members: Sequence[_procs.Proc]) -> Optional[Entry]:
    """A running entry's `known` members, refreshed (by a sweep when no supervisor does it)."""
    return _move(store, entry_id, _from(RUNNING), lambda e: set_known(e, members))


def add_daemons(entry: Entry, found: Sequence[_procs.Proc]) -> None:
    """`found` joins the entry's `daemons` ([pid, start, command]), each once."""
    have = {(item[0], item[1]) for item in entry.get("daemons") or [] if len(item) >= 2}
    entry["daemons"] = list(entry.get("daemons") or []) + [[p.pid, p.start, p.cmd] for p in found
                                                            if (p.pid, p.start) not in have]


def with_daemons(entry: Entry, found: Sequence[_procs.Proc]) -> Entry:
    """A copy of the entry with `found` among its daemons, not saved (a dry run)."""
    copy: Entry = cast(Entry, dict(entry))
    add_daemons(copy, found)
    return copy


def daemons(store: Store, entry_id: str, found: Sequence[_procs.Proc]) -> Optional[Entry]:
    """A running entry's detached daemons (agent-browser's, which launchd adopted) join its `daemons`, which a reap
    takes with its members (reap.members)."""
    return _move(store, entry_id, _from(RUNNING), lambda e: add_daemons(e, found))


def gone(store: Store, entry_id: str, now: Optional[float] = None) -> Optional[Entry]:
    """running -> gone: nothing of it runs any more (a process entry also forgets its known members)."""
    at = time.time() if now is None else now

    def change(e: Entry) -> None:
        if e.get("mode") == "resource":
            e.update({"state": GONE, "ended": at})
        else:
            e.update({"state": GONE, "ended": at, "known": []})
    return _move(store, entry_id, _from(RUNNING), change)


def revived(store: Store, entry_id: str) -> Optional[Entry]:
    """gone -> running: a sweep took it for ended while the supervisor's own child still runs."""
    return _move(store, entry_id, _from(GONE), lambda e: e.update({"state": RUNNING, "ended": None}))


def extended(store: Store, entry_id: str, ttl: float, now: Optional[float] = None) -> Optional[Entry]:
    """A new TTL from now, for a running or starting entry."""
    at = time.time() if now is None else now

    def change(e: Entry) -> None:
        e.update({"ttl": ttl, "expires": at + ttl})
        e.pop("no_ttl", None)
    return _move(store, entry_id, _from(*OPEN), change)


def touch(store: Store, entry_id: str, now: Optional[float] = None) -> Optional[Entry]:
    """Refresh an open entry's `expires` to `now + ttl` without shortening it or changing `no_ttl`."""
    at = time.time() if now is None else now

    def change(e: Entry) -> None:
        if e.get("no_ttl"):
            return
        ttl = float(e.get("ttl") or 0)
        if ttl > 0:
            e["expires"] = max(float(e.get("expires") or 0), at + ttl)
    return _move(store, entry_id, _from(*OPEN), change)


def no_ttl(store: Store, entry_id: str) -> Optional[Entry]:
    """A running or starting entry now has no TTL (a lane owner's, once handed to one, fathers#171)."""
    from .defaults import NO_TTL
    return _move(store, entry_id, _from(*OPEN),
                 lambda e: e.update({"no_ttl": True, "ttl": NO_TTL, "expires": float(e.get("created") or 0) + NO_TTL}))


def due(entry: Entry, now: Optional[float] = None) -> bool:
    """Whether `entry` has a finite TTL whose deadline has passed."""
    at = time.time() if now is None else now
    return not entry.get("no_ttl") and at >= float(entry.get("expires") or 0)


def handed(store: Store, entry_id: str, target: Dict[str, Any], now: Optional[float] = None
           ) -> Optional[Tuple[Entry, Dict[str, Any]]]:
    """A running or starting entry now belongs to a copy of `target` (kept for that owner), which takes the entry's
    lane when it has none; `handed` records the move. Returns the entry (its new owner in `owner`) and the previous
    owner."""
    at = time.time() if now is None else now
    before: Dict[str, Any] = {}

    def change(e: Entry) -> None:
        before.update(e.get("owner") or {})
        owner = {**target, "lane": target.get("lane") or before.get("lane")}
        e.setdefault("handed", []).append({"at": at, "from": dict(before), "to": dict(owner)})
        e["owner"], e["keep"] = owner, "owner"
    entry = _move(store, entry_id, _from(*OPEN), change)
    return None if entry is None else (entry, before)


def noted_error(store: Store, entry_id: str, error: Dict[str, Any], now: Optional[float] = None) -> Optional[Entry]:
    """A running entry's `last_error`: a reap that could not start (an unreadable process table)."""
    at = time.time() if now is None else now
    return _move(store, entry_id, _from(RUNNING), lambda e: e.update({"last_error": {"at": at, **error}}))


# Reaping

Clock = float | Callable[[], float] | None
Guard = Callable[[Entry], bool | str | None]


def require_due(now: Clock = None) -> Guard:
    """A `begin_reap` guard requiring `entry` to be past its finite TTL (at `now`, a clock callable, or now)."""
    def check(entry: Entry) -> Optional[str]:
        at = now() if callable(now) else now
        return None if due(entry, at) else "not expired"
    return check


def all_of(*guards: Optional[Guard]) -> Optional[Guard]:
    """Compose non-None guards left-to-right; the first refusal wins."""
    active = tuple(g for g in guards if g is not None)
    if not active:
        return None
    if len(active) == 1:
        return active[0]

    def check(entry: Entry) -> bool | str | None:
        for guard in active:
            verdict = guard(entry)
            if verdict is not None and verdict is not True:
                return verdict
        return None
    return check


def guard_why(guard: Optional[Guard], entry: Entry, reason: str = "") -> Optional[str]:
    """Why `guard` refuses `entry`, or None when it allows the reap."""
    if guard is None:
        return None
    verdict = guard(entry)
    if verdict is None or verdict is True:
        return None
    if verdict is False:
        return "not expired" if reason.startswith("ttl expired") and not due(entry) else "guard refused"
    return verdict


def begin_reap(store: Store, entry_id: str, reason: str, table: Optional[_procs.Table] = None,
               allowed: Optional[Guard] = None) -> Tuple[Optional[int], str]:
    """running -> reaping, held by this process; (its pid, "") when claimed, or (None, why) as seen under the store
    lock when the entry no longer runs, `allowed` refuses it, or another reaper has it. `allowed` is checked under
    the store lock with the state, so a predicate on the owner (a lifecycle reap's, fathers#189) and a handoff
    (`handed`) cannot interleave: whichever writes first wins, and `handed` refuses an entry already reaping."""
    me = os.getpid()
    if table is None:
        try:
            table = _procs.Table.read()
        except _procs.ProcError:
            table = None
    mine = ((table.get(me) if table is not None else None) or _procs.Proc(me, 0, 0, 0, "", "", "")).start
    why: List[str] = []

    def step(e: Entry) -> Optional[bool]:
        state = e.get("state")
        if state == REAPING:
            why.append("another reaper has it")
            return False
        if state == STARTING:
            why.append("still starting")
            return False
        if state != RUNNING:
            why.append(f"already {state}")
            return False
        refused = guard_why(allowed, e, reason)
        if refused is not None:
            why.append(refused)
            return False
        e.update({"state": REAPING, "reaping": {"reason": reason, "at": time.time(), "by": me, "by_start": mine}})
        return None

    marked = store.update(entry_id, step)
    if marked is None:
        return None, (why[0] if why else "no such entry")
    if why:
        return None, why[0]
    if (marked.get("reaping") or {}).get("by") != me:
        return None, "another reaper has it"
    return me, ""


def end_reap(store: Store, entry_id: str, me: int, done: bool, end: Dict[str, Any], error: Dict[str, Any]
             ) -> Optional[Entry]:
    """reaping -> reaped (with `end`) when done, else back to running (with `last_error`); only for the reaper that
    holds it."""
    def change(e: Entry) -> None:
        e["state"] = REAPED if done else RUNNING
        e.pop("reaping", None)
        if done:
            e["ended"] = time.time()
            e["end"] = end
        else:
            e["last_error"] = {"at": time.time(), **error}
    return _move(store, entry_id, lambda e: e.get("state") == REAPING and (e.get("reaping") or {}).get("by") == me,
                 change)


def release_stuck(store: Store, entry_id: str) -> Optional[Entry]:
    """reaping -> running: its reaper died before it finished (the sweep decides that)."""
    return _move(store, entry_id, _from(REAPING), lambda e: e.update({"state": RUNNING}))
