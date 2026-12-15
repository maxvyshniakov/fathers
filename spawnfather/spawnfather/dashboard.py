"""What Spawnfather shows a dashboard (Godfather; docs/reference.md, Dashboard contract): a row per entry
(`list --json`), the snapshot (`status --json`) and the capabilities (`capabilities --json`). Their shapes only ever
gain fields."""
from __future__ import annotations

from collections.abc import Sequence
import math
import os
import time
from typing import Any, TypedDict, cast

from . import __version__
from . import browser as _browser
from . import cpu as _cpu
from . import entry as _entry
from . import events as _events
from . import owner as _owner
from . import procs as _procs
from . import reap as _reap
from . import release as _release
from . import resources as _resources
from . import settings as _settings
from .entry import Entry
from .state import Store, as_dict, as_list, read_json
from .text import duration, iso

STATUS_VERSION = 2  # 2: `cpu`, the last sweep's CPU report (fathers#98)


class DaemonRow(TypedDict):
    """One detached daemon owned by an entry (`list --json` and `status --json`)."""
    pid: int
    started: float


class _Row(TypedDict):
    """One entry as `list --json` and `status --json` show it."""
    id: str
    state: str | None
    owner: str
    session: str | None
    agent: str | None
    agent_type: str | None
    lane: str | None
    owner_kind: str | None  # claude, codex, shell or lane (fathers#171)
    lane_project: str | None  # a lane owner's project, or the project a tagged entry's lane names
    owner_alive: bool | None
    age: float
    ttl: float | None
    ttl_left: float
    keep: str | None
    pid: int | None
    pgid: int | None
    started: float | None
    group: bool
    daemons: list[DaemonRow]
    processes: int | None
    label: str | None
    mode: str | None
    cwd: str | None
    argv: list[str] | None
    log: str | None
    end: dict[str, Any] | None
    exit: int | None
    resource: dict[str, Any] | None  # {kind, id, name} for a resource entry
    auto: str | None  # "background" or "browser"
    no_ttl: bool  # no TTL: a main-session background call's, which the session's end ends


class Row(_Row, total=False):
    browser_session: str  # present on auto-owned foreground agent-browser daemon entries (fathers#276)


class UnownedProcess(TypedDict):
    pid: Any
    start: Any
    cmd: Any
    cwd: Any
    root: Any
    why: Any
    age: float | None
    alive: bool | None


class _UnownedResource(TypedDict):
    kind: Any
    id: Any
    name: Any
    why: Any


class UnownedResource(_UnownedResource, total=False):
    repo: Any  # a worktree's: its main checkout, branch, age (seconds idle) and size (bytes)
    branch: Any
    age: Any
    size: Any


class LastSweep(TypedDict):
    time: str | None
    result: Any


class Status(TypedDict):
    """`status --json` (docs/reference.md, Dashboard contract). Values read back from unowned.json and sweep.json
    are as the last sweep wrote them, hence Any."""
    v: int
    host: str
    time: str
    entries: list[Row]
    unowned: list[UnownedProcess]
    unowned_resources: list[UnownedResource]
    sweep: LastSweep
    cpu: Any  # the last sweep's CPU report (cpu.py), None before a sweep wrote one
    errors: list[str]


def _daemon_rows(
    entry: Entry,
    table: _procs.Table | None,
    member_pids: set[int] | None,
) -> list[DaemonRow]:
    raw_daemons: Any = entry.get("daemons")
    if not isinstance(raw_daemons, list):
        return []
    found: list[DaemonRow] = []
    seen: set[int] = set()
    for raw_item in cast(list[Any], raw_daemons):
        if not isinstance(raw_item, (list, tuple)):
            continue
        item = cast(Sequence[Any], raw_item)
        if len(item) < 2:
            continue
        d_pid: Any = item[0]
        d_start: Any = item[1]
        if not isinstance(d_pid, int) or isinstance(d_pid, bool) or d_pid <= 1 or d_pid in seen:
            continue
        if not isinstance(d_start, str) or not d_start:
            continue
        d_started = _procs.started_at(d_start)
        if d_started is None or not math.isfinite(d_started):
            continue
        if table is not None and member_pids is not None:
            if d_pid not in member_pids:
                continue
            proc = table.get(d_pid)
            if proc is None or proc.start != _procs.norm(d_start):
                continue
            d_cmd: Any = item[2] if len(item) >= 3 else None
            if isinstance(d_cmd, str) and d_cmd and not _procs.command_matches(proc.cmd, d_cmd):
                continue
        seen.add(d_pid)
        found.append({"pid": d_pid, "started": d_started})
    return found


def row(entry: Entry, table: _procs.Table | None, now: float, survey: _browser.Survey | None = None) -> Row:
    """One entry as `list --json` and `status --json` show it."""
    alive = None
    state = entry.get("state")
    is_resource = entry.get("mode") == "resource"
    resource = entry.get("resource") if is_resource else None
    effective = entry
    member_pids: set[int] | None = None
    if table is not None and state in _entry.ACTIVE and not is_resource:
        members = _reap.members(entry, table)[0]
        if survey is not None and state != _entry.STARTING and members:
            extra = survey.daemons_below(members)
            if extra:
                effective = _entry.with_daemons(entry, extra)
                members = _reap.members(effective, table)[0]
        alive = len(members)
        member_pids = {p.pid for p in members}
    raw_start = entry.get("start")
    started = (
        _procs.started_at(raw_start)
        if not is_resource and state != _entry.STARTING and isinstance(raw_start, str) and raw_start
        else None
    )
    if started is not None and not math.isfinite(started):
        started = None
    raw_group: Any = entry.get("group")
    group = False if is_resource else (isinstance(raw_group, bool) and raw_group)
    if is_resource or state == _entry.STARTING:
        daemons: list[DaemonRow] = []
    elif table is not None and state in _entry.ACTIVE:
        daemons = _daemon_rows(effective, table, member_pids)
    else:
        daemons = _daemon_rows(entry, None, None)
    owner = entry.get("owner") or {}
    found: Row = {
        "id": entry["id"], "state": state, "owner": _owner.describe(owner),
        "session": owner.get("session"), "agent": owner.get("agent"), "agent_type": owner.get("agent_type"),
        "lane": owner.get("lane"), "owner_kind": owner.get("kind"), "lane_project": owner.get("lane_project"),
        "owner_alive": _owner.alive(owner, table) if state in _entry.ACTIVE else None,
        "age": now - float(entry.get("created") or now), "ttl": entry.get("ttl"),
        "ttl_left": float(entry.get("expires") or now) - now, "keep": entry.get("keep"),
        "pid": entry.get("pid"), "pgid": entry.get("pgid"), "started": started, "group": group, "daemons": daemons,
        "processes": alive, "label": entry.get("label"),
        "mode": entry.get("mode"), "cwd": entry.get("cwd"), "argv": entry.get("argv"), "log": entry.get("log"),
        "end": entry.get("end"), "exit": entry.get("exit"),
        "resource": {k: resource.get(k) for k in ("kind", "id", "name")} if isinstance(resource, dict) else None,
        "auto": entry.get("auto"), "no_ttl": bool(entry.get("no_ttl")),
    }
    browser_session = entry.get("browser_session")
    if isinstance(browser_session, str) and browser_session:
        found["browser_session"] = browser_session
    return found


def rows(store: Store, table: _procs.Table | None, now: float, everything: bool = False) -> list[Row]:
    """The active entries' rows (with `everything`, finished ones too)."""
    selected = [e for e in store.entries() if everything or e.get("state") in _entry.ACTIVE]
    survey: _browser.Survey | None = None
    if (
        table is not None
        and any(e.get("state") in _entry.ACTIVE and e.get("mode") != "resource" for e in selected)
        and any(_browser.is_browser(p) for p in table.procs.values())
    ):
        survey = _browser.Survey(table, cached=True, socket_reader=lambda _: {})
    return [row(e, table, now, survey=survey) for e in selected]


def listing(store: Store, everything: bool = False) -> dict[str, Any]:
    """`list --json`."""
    now = time.time()
    return {"v": 1, "at": now, "entries": rows(store, _procs.read_or_none(), now, everything)}


def status(store: Store) -> Status:
    """`status --json`: the active entries, the last sweep's unowned processes and resources, and its time and
    result."""
    now = time.time()
    table = _procs.read_or_none()
    last = _record(store, "sweep.json")
    listed = _record(store, "unowned.json")
    unowned: list[UnownedProcess] = []
    for found in as_list(listed.get("items")):
        if not isinstance(found, dict):
            continue
        item = as_dict(found)
        started = _procs.started_at(str(item.get("start") or ""))
        alive = table.alive(item.get("pid"), item.get("start")) if table is not None else None
        unowned.append({"pid": item.get("pid"), "start": item.get("start"), "cmd": item.get("cmd"),
                        "cwd": item.get("cwd"), "root": item.get("root"), "why": item.get("why"),
                        "age": None if started is None else max(0.0, now - started), "alive": alive})
    resources: list[UnownedResource] = [resource_row(item)
                                        for item in map(as_dict, filter(_is_dict, as_list(listed.get("resources"))))]
    return {"v": STATUS_VERSION, "host": _events.host(), "time": _events.now(), "entries": rows(store, table, now),
            "unowned": unowned, "unowned_resources": resources,
            "sweep": {"time": iso(last.get("at")), "result": last.get("result")}, "cpu": last.get("cpu"),
            "errors": [] if table is not None else ["the process table cannot be read"]}


def resource_row(item: dict[str, Any]) -> UnownedResource:
    """An unowned resource as status shows it: kind, id, name, why, and for a worktree its repo, branch, age and
    size too."""
    row: UnownedResource = {"kind": item.get("kind"), "id": item.get("id"), "name": item.get("name"),
                            "why": item.get("why")}
    if item.get("kind") == "worktree":
        row.update({"repo": item.get("repo"), "branch": item.get("branch"), "age": item.get("age"),
                    "size": item.get("size")})
    return row


def _is_dict(value: Any) -> bool:
    return isinstance(value, dict)


def _record(store: Store, name: str) -> dict[str, Any]:
    return as_dict(read_json(store.root / name))


def capabilities(store: Store) -> dict[str, Any]:
    """`capabilities --json`: what this Spawnfather offers a dashboard."""
    dashboard: dict[str, Any] = {
        "v": 1, "tag": "spwn", "snapshot": {"argv": ["status", "--json"], "versions": [STATUS_VERSION], "poll": 5},
        "events": {"path": str((store.root / "events.jsonl").resolve()), "versions": [_events.VERSION],
                   "kinds": list(_events.KINDS)},
        "settings": {"versions": [_settings.VERSION]}, "actions": ["reap", "extend"]}
    changelog = _release.changelog_path()
    if os.path.isfile(changelog):
        dashboard["changelog"] = changelog
    # What a requester that owns lifetimes through Spawnfather negotiates (Lanefather, fathers#171).
    lifetimes = {"v": 1, "owners": ["lane"], "kinds": ["worktree", "dir"],
                 "reap": ["owner", "worktree", "base", "disposable", "override", "stop-inside", "keep-branch",
                          "identity", "t3-thread-guard", "allow-integration"],
                 "hand": ["owner", "kind"]}
    return {"v": 1, "tool": "spawnfather", "version": __version__, "commit": _release.commit().strip(" ()"),
            "dashboard": dashboard, "lifetimes": lifetimes}


# For people (without --json)

def rows_text(found: list[Row]) -> str:
    """Rows as the `list` table."""
    lines = [f"{'ID':8} {'STATE':8} {'OWNER':34} {'AGE':>7} {'TTL':>7} {'KEEP':7} {'PID':>6} {'PROCS':>5}  COMMAND"]
    for r in found:
        ttl = duration(r["ttl_left"]) if r["state"] in _entry.ACTIVE and not r.get("no_ttl") else "-"
        owner = r["owner"] + ("" if r["owner_alive"] is not False else " (gone)")
        what = _resources.describe(r["resource"]) if r["resource"] else " ".join(r["argv"] or [])
        command = (f"[{r['label']}] " if r["label"] else "") + what
        count = "-" if r["processes"] is None else str(r["processes"])
        lines.append(f"{r['id']:8} {r['state']!s:8} {owner[:34]:34} {duration(r['age']):>7} {ttl:>7} "
                     f"{r['keep']!s:7} {r['pid'] or '-'!s:>6} {count:>5}  {command[:80]}")
    return "\n".join(lines)


def status_text(snapshot: Status) -> str:
    """The snapshot as `status` prints it: the list table, the unowned processes and resources, a summary line."""
    lines = [rows_text(snapshot["entries"])] if snapshot["entries"] else []
    lines += [f"unowned pid {item['pid']} ({item['why']}): {str(item['cmd'])[:120]}" for item in snapshot["unowned"]]
    lines += [f"unowned {_resources.describe(item)}: {item['why']}" for item in snapshot["unowned_resources"]]
    lines += _cpu.text(as_dict(snapshot.get("cpu")))[:1]
    lines += [f"error: {error}" for error in snapshot["errors"]]
    lines.append(f"{len(snapshot['entries'])} running, {len(snapshot['unowned'])} unowned, "
                 f"{len(snapshot['unowned_resources'])} unowned resources; last sweep "
                 f"{snapshot['sweep']['time'] or 'never'}")
    return "\n".join(lines)


def capabilities_text(found: dict[str, Any]) -> str:
    board = found["dashboard"]
    return (f"spawnfather {found['version']} ({found['commit']}): snapshot `spawnfather "
            f"{' '.join(board['snapshot']['argv'])}` every {board['snapshot']['poll']} s; events "
            f"{board['events']['path']}; actions {', '.join(board['actions'])}; changelog "
            f"{board.get('changelog') or 'none'}")
