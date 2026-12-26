"""The periodic pass: end owned entries whose TTL passed or whose owner is gone, and report unowned processes that
live in an agent's scratchpad or worktree, stopping only those of a Claude Code session that is certainly gone.

Owned entries:
- `expired`  its TTL passed: reaped.
- `orphaned` its owner session is gone (owner.alive is False; unknown is never gone): reaped.
- an entry whose processes all ended is marked `gone`; one stuck in `reaping` (a reaper that died) runs again.
- finished entries and their logs go after KEEP_FINISHED.

Unowned report: this user's processes, outside every running entry, whose working directory or a path in their
command is under a scratch root (`/private/tmp/claude-<uid>/`, `/tmp/claude-<uid>/`, `$SPAWNFATHER_SCRATCH_ROOTS`)
or a `.claude/worktrees/` or `.codex/worktrees/` directory. Not reported: agent sessions themselves, processes with
a terminal, spawnfather and its ancestors, anything below a live agent session (its shells, MCP and language servers
at work) and any process whose tree holds a terminal's process or an agent session (a tmux server and its panes).
A browser or server left behind has been adopted by launchd, so it is reported. Each is reported once per tree, with
the commands to own or end it; the list goes to unowned.json, which `spawnfather reap --pid PID --force` checks.
One whose environment ties it to a Claude Code session that is gone, and that no entry or Slotfather lease holds, is
stopped instead (leftovers.py, fathers#168); anything uncertain stays in the report with the reason.
A process that only points into T3 Code's worktrees (worktrees.t3_root) is reported the same way, unless a Slotfather
lease holds part of its tree, and never stopped by the sweep, whatever its session (t3_unowned, fathers#325).

Resource entries (resources.py) are marked gone when their kind says so, reaped past their TTL or when their owner
is gone, and left alone while whether they run cannot be told. Booted simulators, running containers and serve
routes no entry owns are reported in unowned.json's `resources`, never stopped.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
import contextlib
import os
from pathlib import Path
import plistlib
import re
import stat
import sys
import time
from typing import Any

from fathers_common.worktrees import (
    inspect_t3_multi_repo_thread,
    prune_worktree_admin_entries,
    t3_multi_repo_thread_dir,
)

from . import browser as _browser
from . import cpu as _cpu
from . import entry as _entry
from . import events as _events
from . import leftovers as _leftovers
from . import owner as _owner
from . import procs as _procs
from . import reap as _reap
from . import resources as _resources
from . import safety as _safety
from . import settings as _settings
from . import worktrees as _worktrees
from .defaults import (
    GONE_LOG_BYTES,
    GONE_LOG_LINE_MAX,
    GONE_LOG_LINES,
    INTEGRATION_IDLE,
    KEEP_FINISHED,
    REAPING_STUCK,
    STARTING_STUCK,
    THREAD_DIR_IDLE,
    WORKTREE_IDLE,
)
from .entry import Entry
from .state import VERSION, Store, as_dict, as_list, read_json, write_atomic
from .text import duration

LABEL = "com.spawnfather.sweep"
WORKTREES = ("/.claude/worktrees/", "/.codex/worktrees/")
SPLIT = re.compile(r"[\s=:,]+")


def scratch_roots(uid: int | None = None) -> list[str]:
    uid = os.getuid() if uid is None else uid
    roots = [f"/private/tmp/claude-{uid}/", f"/tmp/claude-{uid}/"]
    extra = os.environ.get("SPAWNFATHER_SCRATCH_ROOTS") or os.environ.get("JUNKFATHER_SCRATCH_ROOTS") or ""
    roots += [r.rstrip("/") + "/" for r in extra.split(":") if r]
    return roots


def t3_roots() -> list[str]:
    """T3 Code's worktrees root as configured and as the kernel names it (a working directory has its links
    resolved, a command does not); none when it is turned off, relative (it would follow the sweep's own working
    directory) or the whole disk (every process would be an agent's, and `reap --pid --force` could stop it)."""
    root = _worktrees.t3_root()
    if root is None or not root.is_absolute():
        return []
    roots = [os.path.abspath(root).rstrip("/"), os.path.realpath(root).rstrip("/")]
    return [r + "/" for r in dict.fromkeys(roots)] if all(roots) else []


def points_into(path: str, roots: list[str], markers: Sequence[str] = WORKTREES) -> str | None:
    """Why a path is in an agent's space: the root or worktree marker it is under, or None."""
    if not path.startswith("/"):
        return None
    candidate = path if path.endswith("/") else path + "/"
    for root in roots:
        if candidate.startswith(root):
            return root
    for marker in markers:
        if marker in candidate:
            return marker.strip("/")
    return None


def unowned(table: _procs.Table, cwds: dict[int, str], owned: set[int], roots: list[str],
            sessions_alive: dict[int, bool], uid: int | None = None, markers: Sequence[str] = WORKTREES
            ) -> list[dict[str, Any]]:
    uid = os.getuid() if uid is None else uid
    skip = _safety.protected(table)
    found: dict[int, dict[str, Any]] = {}
    for proc in table.procs.values():
        if not _safety.reportable(proc, uid, skip, owned):
            continue
        why = root = None
        cwd = cwds.get(proc.pid)
        if cwd and points_into(cwd, roots, markers):
            root = points_into(cwd, roots, markers)
            why = f"working directory in {root}"
        else:
            for word in SPLIT.split(proc.cmd):
                root = points_into(word, roots, markers)
                if root:
                    why = f"command names a path in {root}"
                    break
        if why is None:
            continue
        if _safety.below_session(proc.pid, table, sessions_alive) or _safety.untouchable_tree(proc.pid, table):
            continue
        below = table.descendants(proc.pid)
        found[proc.pid] = {"pid": proc.pid, "start": proc.start, "ppid": proc.ppid, "pgid": proc.pgid,
                           "age": table.age(proc), "cwd": cwd, "cmd": proc.cmd, "why": why, "root": root,
                           "tree": [proc.pid] + [p.pid for p in below]}
    # One item per tree (drop those whose ancestor is reported too) and per process group (a browser's helpers).
    tops = [item for pid, item in found.items() if not any(a in found for a in table.ancestors(pid))]
    groups: dict[int, dict[str, Any]] = {}
    for item in sorted(tops, key=lambda i: i["pid"]):
        first = groups.get(item["pgid"])
        if first is None:
            item["also"] = []
            groups[item["pgid"]] = item
        else:
            first["also"].append(item["pid"])
            first["tree"] += item["tree"]
    return sorted(groups.values(), key=lambda item: -(item["age"] or 0))


def no_longer_running(pids: dict[int, str]) -> set[int]:
    """Those of `pids` (pid -> start time) that run no more; none when that cannot be read."""
    if not pids:
        return set()
    try:
        here = _procs.identities(list(pids))
    except _procs.ProcError:
        return set()
    return {pid for pid, start in pids.items() if here.get(pid) != start}


def without_ended(ended: set[int], find: Callable[[set[int]], list[dict[str, Any]]]
                  ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The report items `find` lists while leaving out what this pass's own reaps ended (`ended`), in two parts:
    those that do not depend on it, which may be stopped, and those that show only without it (a process that ran
    below an ended one, or beside it in its group), which this pass only reports. An ended process has no
    environment left to tie its item to a session, so none of the second part could be stopped before either."""
    items = find(set())
    if not ended:
        return items, []
    apart = [item for item in items if ended.isdisjoint(_leftovers.tops_of(item))]
    known = {item["pid"] for item in apart}
    return apart, [item for item in find(ended) if item["pid"] not in known]


def t3_unowned(table: _procs.Table, cwds: dict[int, str], owned: set[int], listed: Sequence[dict[str, Any]],
               leases: set[int] | None, sessions_alive: dict[int, bool]) -> list[dict[str, Any]]:
    """Unowned processes in T3 Code's worktrees: only ever reported. `listed` are the other report items, which may
    be stopped: found apart from these, so that a T3 process never joins one of them nor hides it."""
    roots = t3_roots()
    if not roots:
        return []
    leases = leases or set()  # unreadable: reported all the same
    covered = {pid for item in listed for pid in item["tree"]}
    found = unowned(table, cwds, owned | covered | leases, roots, sessions_alive, markers=())
    return [item for item in found if leases.isdisjoint(item["tree"])]


def agent_sessions(table: _procs.Table) -> dict[int, bool]:
    """Agent session processes in the table (Claude Code, Codex): each is alive by being there."""
    return {p.pid: True for p in table.procs.values() if _safety.agent(p)}


Leases = Callable[[], tuple[list[dict[str, Any]] | None, str]]


def sweep(store: Store, dry_run: bool = False, table: _procs.Table | None = None,
          cwds: dict[int, str] | None = None, sessions: list[dict[str, Any]] | None = None,
          now: float | None = None, grace: float | None = None, leases: Leases | None = None,
          environ: _leftovers.Environments | None = None, stopper: _reap.Stopper | None = None
          ) -> dict[str, Any]:
    """One pass. `leases` reads Slotfather's queue (cpu.leases, `slotfather status --json`); `environ` reads the
    unowned processes' session variables (procs.environments) and `stopper` stops those whose session is gone
    (reap.stop; leftovers.py)."""
    now = time.time() if now is None else now
    grace = _settings.value("reap.grace", store.root) if grace is None else grace
    report: dict[str, Any] = {"v": VERSION, "at": now, "dry_run": dry_run, "reaped": [], "gone": [], "pruned": 0,
                              "running": 0, "unowned": [], "stopped_unowned": [], "unowned_resources": [],
                              "notes": [], "errors": []}
    members_of: dict[str, tuple[str | None, Sequence[_procs.Proc]]] = {}
    try:
        table = table or _procs.Table.read()
    except _procs.ProcError as error:
        report["errors"].append(str(error))
        return report
    if sessions is None:
        sessions = _owner.registry()
    owned: set[int] = set()
    reaped: dict[int, str] = {}  # pid -> start time of what this pass's own reaps were to end
    snapshot = _resources.Snapshot(table)
    survey = _browser.Survey(table)
    for entry in store.entries():
        state = entry.get("state")
        reaping = entry.get("reaping") or {}
        if state == _entry.REAPING and now - float(reaping.get("at") or 0) > REAPING_STUCK \
                and not table.alive(reaping.get("by"), reaping.get("by_start")):
            if not dry_run:
                _entry.release_stuck(store, entry["id"])
            state = _entry.RUNNING
        if state == _entry.REAPING:
            if entry.get("mode") != "resource":
                members, _ = _reap.members(entry, table)
                daemons = survey.daemons_below(members)
                if daemons:
                    members, _ = _reap.members(_entry.with_daemons(entry, daemons), table)
                owned.update(p.pid for p in members)
                if members:
                    members_of[entry["id"]] = (entry.get("label"), members)
                supervisor = entry.get("supervisor") or {}
                if table.alive(supervisor.get("pid"), supervisor.get("start")):
                    owned.add(supervisor["pid"])
            continue
        if state not in _entry.OPEN:
            ended = entry.get("ended")
            if ended and now - float(ended) > KEEP_FINISHED and not dry_run:
                prune(store, entry)
                report["pruned"] += 1
            continue
        if state == _entry.STARTING:
            if now - float(entry.get("created") or now) > STARTING_STUCK and not dry_run:
                _entry.failed(store, entry["id"], "never started", now)
            continue
        if entry.get("mode") == "resource":
            sweep_resource(store, entry, snapshot, report, now, sessions, grace, dry_run)
            continue
        members, how = _reap.members(entry, table)
        daemons = survey.daemons_below(members)
        if daemons:  # agent-browser daemons its processes started: they join it, and are reaped with it
            joined = None if dry_run else _entry.daemons(store, entry["id"], daemons)
            members, how = _reap.members(joined or _entry.with_daemons(entry, daemons), table)
        supervisor = entry.get("supervisor") or {}
        supervised = table.alive(supervisor.get("pid"), supervisor.get("start"))
        if not members:
            if supervised:  # the supervisor marks its own entry when the command ends
                report["running"] += 1
                owned.add(supervisor["pid"])
                continue
            if not dry_run:
                updated = _entry.gone(store, entry["id"], now)
                event_details, report_details = _gone_details(updated or entry, how)
                if updated is not None:
                    _events.write(store.root, "entry.gone", _events.subject(updated), _events.tool("sweep"),
                                  event_details)
            else:
                _, report_details = _gone_details(entry, how)
            report["gone"].append({"id": entry["id"], **report_details})
            continue
        result = reap_due_or_orphaned(store, entry, now, table, sessions, grace, dry_run)
        if result is not None:
            report["reaped"].append(result)
            if result["result"] in _reap.STOPPED:
                reaped.update({p.pid: p.start for p in members})
                reaped.update({p.pid: p.start for p in map(table.get, result["pids"]) if p is not None})
                if supervised:
                    reaped[supervisor["pid"]] = table.procs[supervisor["pid"]].start
                continue
        report["running"] += 1
        owned.update(p.pid for p in members)
        members_of[entry["id"]] = (entry.get("label"), members)
        if supervised:
            owned.add(supervisor["pid"])  # and it keeps `known` fresh itself
        elif not dry_run:
            _entry.known(store, entry["id"], members)
    if cwds is None:
        cwds = _procs.working_dirs(os.getuid())
        if not cwds:
            report["errors"].append("lsof listed no working directory; paths in commands only")
    live_sessions = agent_sessions(table)
    ended = no_longer_running(reaped)
    found_unowned, survivors = without_ended(
        ended, lambda gone: unowned(table, cwds, owned | gone, scratch_roots(), live_sessions))
    queue, queue_why = (leases or _cpu.leases)()
    report["cpu"], lease_rule = cpu_report(table, cwds, members_of, sessions, (queue, queue_why), survey)
    entry_pids, entry_groups = _leftovers.entry_holds(store, table)
    holders = _leftovers.Holders(
        entry_pids | owned, entry_groups,
        None if queue is None else _leftovers.lease_holds(queue, table, [*lease_rule.claims,
                                                                         *survey.rule(lease_rule).claims]),
        queue_why)
    found_t3 = t3_unowned(table, cwds, owned | ended, found_unowned + survivors, holders.leases, live_sessions)
    report["unowned"], report["stopped_unowned"] = _leftovers.stop_gone(
        store, found_unowned, table, sessions, holders, grace, dry_run, now, environ=environ, stopper=stopper)
    report["unowned"] = sorted(report["unowned"] + survivors + found_t3, key=lambda item: -(item["age"] or 0))
    report["agent_browser"] = {"leftovers": _browser.clean(survey, now, dry_run),
                               "idle": survey.idle(owned, lease_rule, now)}
    found, unknown = _resources.unowned(snapshot, _resources.owned_keys(store))
    report["worktrees"] = sweep_worktrees(store, table, cwds or None, now, dry_run, _resources.owned_keys(store), grace)
    found += report["worktrees"].pop("kept")
    report["unowned_resources"] = found
    report["unlisted"] = unknown
    report["notes"] += [f"{kind}: cannot be listed, so its unowned resources are not reported" for kind in unknown]
    if not dry_run:
        record(store, report)
    return report


def _prune_stale_worktrees(main: str, common: str | None, owned: dict[str, str], lanes: _worktrees.Lanes,
                           dry_run: bool, extra_roots: Sequence[Path] = (),
                           include_repo_worktrees: bool = True) -> tuple[list[str], list[str]]:
    """Remove stale `.git/worktrees/<name>` admin entries only for unowned, unlocked, missing worktrees under
    `main`'s managed agent worktree roots (`.claude/worktrees/`, `.codex/worktrees/`, and any `extra_roots` such as
    the T3 worktrees root), never running repo-wide `git worktree prune` so broken symlinks and external unlocked
    missing worktrees stay intact (fathers#286)."""
    if not common:
        return [], []
    real_main = os.path.realpath(main)
    real_common = os.path.realpath(common)

    def _safe_resolved_root(raw_root: str) -> str | None:
        try:
            resolved = os.path.realpath(raw_root)
        except OSError:
            return None
        if resolved in ("", "/") or real_main == resolved or real_main.startswith(resolved + "/"):
            return None
        return resolved

    managed_roots: list[tuple[str, bool]] = []
    if include_repo_worktrees:
        for rel, is_claude in (((".claude", "worktrees"), True), ((".codex", "worktrees"), False)):
            resolved = _safe_resolved_root(os.path.join(real_main, *rel))
            if resolved is not None:
                managed_roots.append((resolved, is_claude))
    for extra in extra_roots:
        resolved = _safe_resolved_root(os.fsdecode(extra))
        if resolved is not None and all(r != resolved for r, _ in managed_roots):
            managed_roots.append((resolved, False))
    if not managed_roots:
        return [], []

    anchored_bases: tuple[str, ...] = tuple(dict.fromkeys((
        main.rstrip("/"),
        real_main.rstrip("/"),
        common.rstrip("/"),
        real_common.rstrip("/"),
        *(root.rstrip("/") for root, _ in managed_roots),
    )))

    def is_managed_unowned(_admin_name: str, wt_path: str) -> bool:
        if not any(wt_path.startswith(base + "/") for base in anchored_bases if base):
            return False
        wt_p = Path(wt_path)
        parent = os.fsdecode(wt_p.parent)
        try:
            real_parent = os.path.realpath(parent)
        except OSError:
            return False
        matched_is_claude: bool | None = None
        for root, is_claude in managed_roots:
            if real_parent == root or real_parent.startswith(root + "/"):
                matched_is_claude = is_claude
                break
        if matched_is_claude is None:
            return False
        if not os.path.isdir(real_parent):
            return False
        resolved_wt = os.path.join(real_parent, wt_p.name)
        if f"worktree:{resolved_wt}" in owned or f"worktree:{wt_path}" in owned:
            return False
        if matched_is_claude and not lanes.known:
            return False
        return not (lanes.holds(resolved_wt) or lanes.holds(wt_path))

    res = prune_worktree_admin_entries(common, is_managed_unowned, dry_run=dry_run)
    pruned = [f"{main}: Removing worktrees/{p.admin_name}: gitdir file points to non-existent location"
              for p in res.pruned]
    notes = [f"{main}: cannot prune worktrees/{e.admin_name}: {e.error}" for e in res.errors]
    return pruned, notes


def sweep_worktrees(store: Store, table: _procs.Table, cwds: dict[int, str] | None, now: float, dry_run: bool,
                    owned: dict[str, str], grace: float) -> dict[str, Any]:
    """Every repository's linked worktrees (worktrees.repositories). One no entry and no live Lanefather lane owns
    goes through worktrees.plan, the guarded removal an owned worktree's stop uses, with 24 h of quiet required, and
    resources.stop runs it; the others are reported. A merged integrate/* worktree goes the same way after 7 days of
    quiet while Lanefather's landing lock is free, and its branch always stays (fathers#312). A first look with the
    sweep's process table picks the candidates; plan reads everything again right before. Stale
    `.git/worktrees/*` admin entries for missing managed agent worktrees are removed individually without
    repo-wide `git worktree prune`. Then a local branch that no worktree has and whose tip is a strict ancestor of
    an origin base is deleted (`sweep_branches`), and a T3 Code thread folder left empty is removed
    (`sweep_thread_dirs`). A dry run removes, prunes and deletes nothing."""
    found: dict[str, Any] = {"removed": [], "pruned": [], "kept": [], "notes": [], "branches": [],
                             "thread_dirs": []}
    t3_root = _worktrees.t3_root()
    emptied: set[str] = set()
    lanes = _worktrees.lane_worktrees()
    if not lanes.known:
        found["notes"].append("Lanefather's project registry cannot be read: no worktree under .claude/worktrees is "
                              "removed")
    # A size is measured (du) when a worktree is first reported, then kept from the last report: du over every
    # kept worktree's node_modules each hour would cost minutes.
    sizes = {str(i.get("key")): i.get("size") for i in map(as_dict, as_list(as_dict(
        read_json(store.root / "unowned.json")).get("resources"))) if i.get("kind") == "worktree"}
    actor = _events.tool("sweep")
    for repo in _worktrees.repositories():
        items = _worktrees.listing(repo)
        if items is None:
            found["notes"].append(f"{repo}: git cannot list its worktrees")
            continue
        main = str(items[0]["path"])
        common = _worktrees.common_dir(main)
        for item in items[1:]:
            path = str(item["path"])
            if item.get("prunable") or not os.path.isdir(path) or f"worktree:{path}" in owned or path in lanes.paths:
                continue
            branch = item.get("branch")
            resource: dict[str, Any] = {"kind": "worktree", "id": path, "repo": main, "common": common,
                                        "branch": branch}
            key = _resources.key(resource)
            # An integration worktree: only its checked-out-branch guard is lifted, its branch is never deleted, and
            # it must have been quiet for a week with no landing under way (fathers#312).
            integration = str(branch or "").startswith("integrate/")
            evidence = _worktrees.Evidence(keep_branch=True, allow_integration=True) if integration \
                else _worktrees.NONE
            idle = INTEGRATION_IDLE if integration else WORKTREE_IDLE
            why = _worktrees.landing_lock(common, now) if integration else None
            if why is None:
                why = _worktrees.refusal(item, main, table, cwds, items, idle=idle, now=now, lanes=lanes,
                                         evidence=evidence)
            steps: list[list[str]] = []
            measured: int | None = None
            if why is None:
                # du is slow: it runs before the plan, so that nothing stands between the plan's fresh read of
                # every guard (a landing lock taken meanwhile among them) and the removal.
                measured = _worktrees.size(path)
                try:
                    steps = _worktrees.plan(resource, idle=idle, now=now, lanes=lanes, evidence=evidence)
                except _resources.Refused as refused:
                    why = str(refused).removeprefix("kept: ")
            if why is not None:
                found["kept"].append({**resource, "name": branch, "age": max(0.0, now - _worktrees.activity(path)),
                                      "size": sizes[key] if key in sizes
                                      else measured if measured is not None else _worktrees.size(path), "key": key,
                                      "why": f"an unowned worktree, kept: {why}"})
                continue
            removed: dict[str, Any] = {**resource, "size": measured,
                                       "delete_branch": branch if _worktrees.deletes_branch(steps) else None,
                                       "result": "would-remove" if dry_run else "removed"}
            if not dry_run:
                outcome = _resources.stop(resource, grace, _resources.Snapshot(None).bound(resource), commands=steps)
                done = outcome["result"] in _reap.STOPPED
                subject = {"type": "resource", "id": key, "kind": "worktree", **({"label": str(branch)} if branch
                                                                                 else {})}
                _resources.stopped_event(store, subject, actor, "unowned, clean, merged and idle", resource, outcome,
                                         done)
                if not done:
                    found["kept"].append({**resource, "name": branch, "key": key,
                                          "why": f"an unowned worktree, kept: {outcome.get('error')}"})
                    continue
                if outcome.get("warning"):
                    removed["warning"] = outcome["warning"]
                thread_dir = _thread_dir(item, t3_root)
                if thread_dir is not None:
                    emptied.add(thread_dir)
            found["removed"].append(removed)
        pruned, prune_notes = _prune_stale_worktrees(main, common, owned, lanes, dry_run)
        found["pruned"] += pruned
        found["notes"] += prune_notes
        if common:
            branches, branch_notes = sweep_branches(store, main, common, now, dry_run)
            found["branches"] += branches
            found["notes"] += branch_notes
    found["thread_dirs"] = sweep_thread_dirs(t3_root, emptied, now, dry_run)
    return found


def _thread_dir(item: dict[str, Any], t3_root: Path | None) -> str | None:
    """The multi-repo T3 Code thread folder (`<T3 root>/<project>/t3-<id>`) a listed worktree is in, or None."""
    if t3_root is None:
        return None
    path = str(item["path"])
    listed = str(item.get("listed") or path)
    return t3_multi_repo_thread_dir(listed, t3_root=t3_root) or (
        t3_multi_repo_thread_dir(path, t3_root=t3_root) if listed != path else None)


def sweep_branches(store: Store, main: str, common: str, now: float, dry_run: bool
                   ) -> tuple[list[dict[str, Any]], list[str]]:
    """Delete the repository's merged orphan branches (worktrees.orphan_branches: no worktree, not protected, not
    on origin, the tip a strict ancestor of an origin base, quiet for 24 h), each by a compare-and-swap on the tip
    that was checked, with a `resource.stopped` event (`kind: "branch"`). Returns (`[{repo, branch, sha, base,
    result: deleted | would-delete | kept, why}]`, notes); one that moved or was checked out meanwhile is kept."""
    candidates = _worktrees.orphan_branches(main, common, WORKTREE_IDLE, now)
    if candidates is None:
        return [], [f"{main}: git cannot list its branches; none was deleted"]
    found: list[dict[str, Any]] = []
    for candidate in candidates:
        branch, sha = candidate["branch"], candidate["sha"]
        row: dict[str, Any] = {"repo": main, **candidate, "result": "would-delete" if dry_run else "deleted"}
        if not dry_run:
            argv, why = _worktrees.delete_branch(main, common, branch, sha)
            if why is not None:
                found.append({**row, "result": "kept", "why": why})
                continue
            resource = {"kind": "branch", "id": branch, "repo": main, "common": common, "sha": sha,
                        "base": candidate["base"]}
            _resources.stopped_event(
                store, {"type": "resource", "id": f"branch:{main}:{branch}", "kind": "branch", "label": branch},
                _events.tool("sweep"), f"no worktree, merged into {candidate['base']} and idle", resource,
                {"result": "stopped", "steps": [{"argv": argv, "exit": 0}]}, True)
        found.append(row)
    return found, []


def sweep_thread_dirs(t3_root: Path | None, emptied: set[str], now: float, dry_run: bool) -> list[dict[str, Any]]:
    """Remove the T3 Code thread folders (`<T3 root>/<project>/t3-<id>`) left empty: those in `emptied`, whose last
    worktree this pass just removed, at once, and any other that held nothing but at most a `.DS_Store` for an hour
    (THREAD_DIR_IDLE). `os.rmdir` only (worktrees.remove_empty_dir): a folder that holds anything else stays.
    `[{path, result: removed | would-remove}]`."""
    found: list[dict[str, Any]] = []
    old = _worktrees.empty_thread_dirs(t3_root, THREAD_DIR_IDLE, now)
    for path in sorted({*emptied, *old}):
        if _worktrees.remove_empty_dir(path, dry_run):
            found.append({"path": path, "result": "would-remove" if dry_run else "removed"})
    return found


def gc_worktrees(store: Store, *, dry_run: bool = False, repos: Sequence[str] | None = None,
                 t3_root_dir: str | None = None, idle: float = WORKTREE_IDLE,
                 table: _procs.Table | None = None, cwds: dict[int, str] | None = None,
                 now: float | None = None, grace: float | None = None) -> dict[str, Any]:
    """Standalone GC of stale merged, clean, idle worktrees under `~/.t3/worktrees` (`$T3_WORKTREES_DIR` /
    `--t3-root`) and `.claude/worktrees/` inside given/discovered repos. Works without Lanefather installed (when
    Lanefather state is absent, proceeds cleanly; when present, respects active lanes) and preserves multi-repo T3
    sibling unit safety."""
    now = time.time() if now is None else now
    grace = _settings.value("reap.grace", store.root) if grace is None else grace
    resolved_t3_root = _worktrees.t3_root(t3_root_dir)
    report: dict[str, Any] = {
        "v": VERSION,
        "at": now,
        "dry_run": dry_run,
        "t3_root": str(resolved_t3_root) if resolved_t3_root is not None else None,
        "repos": [],
        "removed": [],
        "kept": [],
        "pruned": [],
        "notes": [],
        "thread_dirs": [],
    }
    try:
        table = table or _procs.Table.read()
    except _procs.ProcError as error:
        report["notes"].append(f"process table cannot be read: {error}")
        return report
    if cwds is None:
        cwds = _procs.working_dirs_or_none(os.getuid())
    lanes = _worktrees.lane_worktrees()
    if not lanes.known:
        report["notes"].append(
            "Lanefather's project registry cannot be read: no worktree under .claude/worktrees is removed"
        )
    owned = _resources.owned_keys(store)

    explicit_repos = (
        [os.path.realpath(os.path.expanduser(r)) for r in repos]
        if repos
        else _worktrees.repositories()
    )
    t3_pairs = _worktrees.discover_t3_worktrees(resolved_t3_root)
    t3_root_real = os.path.realpath(os.fsdecode(resolved_t3_root)) if resolved_t3_root is not None else None
    t3_prefix = (t3_root_real.rstrip("/") + "/") if t3_root_real else ""

    # Deduplicate by resolved `main` repo and track which mains are explicitly enabled for `.claude/worktrees` GC
    # separately from repos discovered only via `t3_root`.
    repo_order: list[str] = []
    repo_listings: dict[str, tuple[str | None, list[dict[str, Any]]]] = {}
    claude_enabled_mains: set[str] = set()
    targets_by_main: dict[str, set[str]] = {}

    def _register_repo(repo_path: str, *, enable_claude: bool) -> str | None:
        items = _worktrees.listing(repo_path)
        if items is None:
            report["notes"].append(f"{repo_path}: git cannot list its worktrees")
            return None
        main = str(items[0]["path"])
        if main not in repo_listings:
            repo_listings[main] = (_worktrees.common_dir(main), items)
            repo_order.append(main)
            targets_by_main[main] = set()
        if enable_claude:
            claude_enabled_mains.add(main)
        return main

    for repo_path in explicit_repos:
        _register_repo(repo_path, enable_claude=True)
    for t3_main, t3_wt in t3_pairs:
        main = _register_repo(t3_main, enable_claude=False)
        if main is not None:
            targets_by_main[main].add(t3_wt)

    report["repos"] = list(repo_order)

    # Phase 1: Plan every candidate worktree across all repos before removing anything, so multi-repo `t3-<id>/`
    # threads are evaluated atomically (if ANY sibling is kept for any reason, EVERY sibling in that thread is kept).
    planned: list[dict[str, Any]] = []
    seen_candidates: set[str] = set()
    for main in repo_order:
        common, items = repo_listings[main]
        allow_claude = main in claude_enabled_mains
        claude_prefix = os.path.join(main, ".claude", "worktrees").rstrip("/") + "/"
        wanted_paths = targets_by_main.get(main, set())

        for item in items[1:]:
            path = str(item["path"])
            if path in seen_candidates:
                continue
            listed = str(item.get("listed") or path)
            in_claude = allow_claude and (path.startswith(claude_prefix) or listed.startswith(claude_prefix))
            in_t3 = bool(t3_prefix) and (path.startswith(t3_prefix) or listed.startswith(t3_prefix))
            if not (in_claude or in_t3 or path in wanted_paths):
                continue
            if item.get("prunable") or not os.path.isdir(path):
                continue
            seen_candidates.add(path)
            branch = item.get("branch")
            resource: dict[str, Any] = {
                "kind": "worktree", "id": path, "repo": main, "common": common, "branch": branch,
            }
            key = _resources.key(resource)
            t3_thread = (
                inspect_t3_multi_repo_thread(listed, t3_root=resolved_t3_root)
                or (inspect_t3_multi_repo_thread(path, t3_root=resolved_t3_root) if listed != path else None)
            )
            thread_dir = t3_thread.thread_dir if t3_thread is not None else None
            why: str | None = None
            steps: list[list[str]] = []
            if f"worktree:{path}" in owned:
                why = "owned by an active spawnfather entry"
            elif path in lanes.paths:
                why = "a Lanefather lane that is not done names it"
            else:
                why = _worktrees.refusal(
                    item, main, table, cwds, items, idle=idle, now=now, lanes=lanes, t3_root_dir=resolved_t3_root,
                )
                if why is None:
                    try:
                        steps = _worktrees.plan(
                            resource, idle=idle, now=now, lanes=lanes, t3_root_dir=resolved_t3_root,
                        )
                    except _resources.Refused as refused:
                        why = str(refused).removeprefix("kept: ")
            planned.append({
                "resource": resource,
                "key": key,
                "branch": branch,
                "steps": steps,
                "why": why,
                "thread_dir": thread_dir,
            })

    # Propagate any kept/refused sibling across its entire multi-repo `t3-<id>/` thread before executing removals.
    kept_threads: dict[str, tuple[str, str]] = {}
    for cand in planned:
        td = cand["thread_dir"]
        if td is not None and cand["why"] is not None and td not in kept_threads:
            kept_threads[td] = (str(cand["resource"]["id"]), str(cand["why"]))
    for cand in planned:
        td = cand["thread_dir"]
        if td is not None and cand["why"] is None and td in kept_threads:
            sib_id, sib_why = kept_threads[td]
            cand["why"] = f"multi-repo T3 thread sibling {os.path.basename(sib_id)} kept: {sib_why}"
            cand["steps"] = []

    # Phase 2: Execute removals for candidates that passed every guard (and whose T3 thread had zero kept siblings).
    actor = _events.tool("gc")
    extra_prune_roots = (resolved_t3_root,) if resolved_t3_root is not None else ()
    removed_thread_dirs: set[str] = set()

    for cand in planned:
        resource = cand["resource"]
        path = str(resource["id"])
        branch = cand["branch"]
        key = cand["key"]
        why = cand["why"]
        steps = cand["steps"]
        if why is not None:
            report["kept"].append({
                **resource, "name": branch, "age": max(0.0, now - _worktrees.activity(path)),
                "key": key, "why": why,
            })
            continue
        removed: dict[str, Any] = {
            **resource, "size": _worktrees.size(path),
            "delete_branch": branch if _worktrees.deletes_branch(steps) else None,
            "result": "would-remove" if dry_run else "removed",
        }
        if not dry_run:
            outcome = _resources.stop(resource, grace, _resources.Snapshot(None).bound(resource), commands=steps)
            done = outcome["result"] in _reap.STOPPED
            subject = {
                "type": "resource", "id": key, "kind": "worktree",
                **({"label": str(branch)} if branch else {}),
            }
            _resources.stopped_event(store, subject, actor, "stale, clean, merged and idle", resource, outcome, done)
            if not done:
                report["kept"].append({
                    **resource, "name": branch, "key": key,
                    "why": str(outcome.get("error") or "remove failed"),
                })
                continue
            if outcome.get("warning"):
                removed["warning"] = outcome["warning"]
            if cand["thread_dir"] is not None:
                removed_thread_dirs.add(cand["thread_dir"])
        report["removed"].append(removed)

    for main in repo_order:
        common, _items = repo_listings[main]
        pruned, prune_notes = _prune_stale_worktrees(
            main, common, owned, lanes, dry_run,
            extra_roots=extra_prune_roots,
            include_repo_worktrees=(main in claude_enabled_mains),
        )
        report["pruned"] += pruned
        report["notes"] += prune_notes

    report["thread_dirs"] = sweep_thread_dirs(resolved_t3_root, removed_thread_dirs, now, dry_run)
    return report


def gc_text(report: dict[str, Any]) -> str:
    dry_run = bool(report.get("dry_run"))
    lines = worktrees_text(report, dry_run)
    for item in map(as_dict, as_list(report.get("kept"))):
        lines.append(f"kept worktree {item.get('id')}: {item.get('why')}")
    lines.append(
        f"{len(as_list(report.get('removed')))} {'would remove' if dry_run else 'removed'}, "
        f"{len(as_list(report.get('kept')))} kept, {len(as_list(report.get('pruned')))} pruned"
        + (" (dry run)" if dry_run else "")
    )
    return "\n".join(lines)


def cpu_report(table: _procs.Table, cwds: dict[int, str],
               members_of: dict[str, tuple[str | None, Sequence[_procs.Proc]]],
               sessions: list[dict[str, Any]] | None, leases: tuple[list[dict[str, Any]] | None, str],
               survey: _browser.Survey) -> tuple[dict[str, Any], _cpu.Rule]:
    """Whose processes the busy cores belong to (cpu.py): entries, Slotfather leases (`leases`: the queue Leases
    read, or None and why not; and the agent-browser daemons their processes started), agent sessions. Also the
    lease rule, empty without Slotfather."""
    notes: list[str] = []
    rules = [_cpu.entry_rule(members_of)]
    queue, why = leases
    lease_rule = _cpu.Rule("lease", {})
    if queue is None:
        notes.append(f"Slotfather leases are left out: {why}")
    else:
        lease_rule = _cpu.lease_rule(queue, table)
        rules += [lease_rule, survey.rule(lease_rule)]
    rules.append(_cpu.session_rule(table, sessions))
    return _cpu.report(table, rules, cwds, notes), lease_rule


def reap_due_or_orphaned(store: Store, entry: Entry, now: float, table: _procs.Table | None,
                         sessions: list[dict[str, Any]] | None, grace: float, dry_run: bool
                         ) -> dict[str, Any] | None:
    """Reap `entry` if its TTL passed or its owner is gone; returns the reap result row, or None."""
    reason: str | None = None
    guard: _entry.Guard | None = None
    if _entry.due(entry, now):
        reason = "ttl expired"
        guard = _entry.require_due(now)
    elif _owner.alive(entry.get("owner") or {}, table, sessions) is False:
        reason = f"owner gone ({_owner.describe(entry.get('owner') or {})})"
    if not reason:
        return None
    use_table = table if (dry_run or entry.get("mode") == "resource") else None
    return _reap.reap(store, entry["id"], reason, grace=grace, dry_run=dry_run,
                      table=use_table, actor=_events.tool("sweep"), allowed=guard)


def sweep_resource(store: Store, entry: Entry, snapshot: _resources.Snapshot, report: dict[str, Any],
                   now: float, sessions: list[dict[str, Any]] | None, grace: float, dry_run: bool) -> None:
    """A resource entry: gone when its kind says so, reaped past its TTL or when its owner is gone, left alone while
    whether it runs cannot be told."""
    resource: dict[str, Any] = entry.get("resource") or {}
    alive = snapshot.alive(resource)
    if alive is False:
        if not dry_run:
            _entry.gone(store, entry["id"], now)
        report["gone"].append({"id": entry["id"], "how": _resources.describe(resource)})
        return
    if alive is None:
        report["running"] += 1
        report["notes"].append(f"{entry['id']}: whether {_resources.describe(resource)} runs cannot be told")
        return
    result = reap_due_or_orphaned(store, entry, now, snapshot.table, sessions, grace, dry_run)
    if result is not None:
        report["reaped"].append(result)
        snapshot.listed.pop(str(resource.get("kind")), None)  # the report lists that kind again, after the stop
        if result["result"] in _reap.STOPPED:
            return
    report["running"] += 1


def record(store: Store, report: dict[str, Any]) -> None:
    """unowned.json, sweep.json and the sweep's events: one unowned.reported per process not reported before."""
    before = as_dict(read_json(store.root / "unowned.json"))
    items: list[dict[str, Any]] = [as_dict(i) for i in as_list(before.get("items"))]
    resources: list[dict[str, Any]] = [as_dict(i) for i in as_list(before.get("resources"))]
    seen = {(i.get("pid"), i.get("start")) for i in items}
    seen_resources = {i.get("key") for i in resources}
    # A kind that could not be listed keeps its last report, so the next sweep does not report it as new again.
    kept = [i for i in resources if i and i.get("kind") in (report.get("unlisted") or [])]
    write_atomic(store.root / "unowned.json", {"v": VERSION, "at": report["at"], "items": report["unowned"],
                                                "resources": report["unowned_resources"] + kept})
    actor = _events.tool("sweep")
    for item in report["unowned"]:
        if (item["pid"], item["start"]) not in seen:
            _events.write(store.root, "unowned.reported", {"type": "process", "id": str(item["pid"]),
                                                           "pid": item["pid"]}, actor,
                          {"cmd": item["cmd"], "cwd": item["cwd"], "root": item["root"], "why": item["why"],
                           "start": item["start"], "age": item["age"], "also": item.get("also") or [],
                           **({"session": item["session"]} if item.get("session") else {})}, "warn")
    for item in report["unowned_resources"]:
        if item["key"] not in seen_resources:
            subject = {"type": "resource", "id": item["key"], "kind": item["kind"]}
            if item.get("name"):
                subject["label"] = str(item["name"])
            _events.write(store.root, "unowned.reported", subject, actor,
                          {k: v for k, v in item.items() if k != "key"}, "warn")
    summary = result_of(report)
    write_atomic(store.root / "sweep.json", {"v": VERSION, "at": report["at"], "result": summary,
                                              "gone": report["gone"], "cpu": report.get("cpu"),
                                              "agent_browser": report.get("agent_browser"),
                                              "worktrees": report.get("worktrees")})
    _events.write(store.root, "sweep.finished", {"type": "sweep", "id": _events.now()}, actor, summary,
                  "error" if report["errors"] else None)


def result_of(report: dict[str, Any]) -> dict[str, Any]:
    return {"reaped": [r["id"] for r in report["reaped"] if r["result"] in _reap.STOPPED],
            "failed": [r["id"] for r in report["reaped"] if r["result"] == "failed"],
            "gone": [g["id"] for g in report["gone"]], "running": report["running"],
            "unowned": len(report["unowned"]),
            "stopped_unowned": [as_dict(r).get("pid") for r in as_list(report.get("stopped_unowned"))
                                if as_dict(r).get("result") in _reap.STOPPED],
            "unowned_resources": len(report.get("unowned_resources") or []),
            "pruned": report["pruned"], "errors": report["errors"], "notes": report.get("notes") or []}


def prune(store: Store, entry: Entry) -> None:
    with contextlib.suppress(OSError):
        store.path(entry["id"]).unlink()
    log = entry.get("log")
    if isinstance(log, str) and log.startswith(str(store.logs_dir) + "/"):
        with contextlib.suppress(OSError):
            Path(log).unlink()


def text(report: dict[str, Any], quiet: bool = False) -> str:
    lines: list[str] = []
    for result in report["reaped"]:
        verbs = {"would-stop": "would reap", "would-fail": "would keep"}  # text, not a state
        verb = verbs.get(result["result"], "reaped")  # text, not a state
        lines.append(f"{verb} {result['id']}: "
                     f"{result['reason']} -> {result['result']} (pids {', '.join(map(str, result['pids'])) or '-'})")
    lines += _leftovers.text(as_list(report.get("stopped_unowned")), bool(report.get("dry_run")))
    for error in report["errors"]:
        lines.append(f"error: {error}")
    if quiet:
        return "\n".join(lines)
    for item in report["unowned"]:
        age = _age(item.get("age"))
        under = ""
        also = f", {len(item['also'])} more in its group" if item.get("also") else ""
        lines.append(f"unowned pid {item['pid']} ({age}{under}{also}; {item['why']}): {item['cmd'][:160]}")
        session = as_dict(item.get("session"))
        if session:
            verdict = "is gone" if session.get("gone") is True else "runs" if session.get("gone") is False \
                else "cannot be told"
            name = str(session.get("id") or "?")[:8]
            lines.append(f"  its Claude Code session {name} {verdict} ({session.get('why')})"
                         + (f"; kept: {session['kept']}" if session.get("kept") else ""))
        lines.append(f"  own it: spawnfather adopt {item['pid']} --ttl 1h   end it: spawnfather reap --pid "
                     f"{item['pid']} --force")
    for item in as_list(report.get("unowned_resources")):
        lines.append(f"unowned {_resources.describe(item)}: {item['why']}")
        lines.append(f"  own it: spawnfather own-resource --kind {item['kind']} --id {item['id']} --ttl 1h")
    for note in as_list(report.get("notes")):
        lines.append(f"note: {note}")
    lines += _browser.text(as_dict(report.get("agent_browser")), bool(report.get("dry_run")))
    lines += worktrees_text(as_dict(report.get("worktrees")), bool(report.get("dry_run")))
    lines += _cpu.text(as_dict(report.get("cpu")))
    lines.append(f"{report['running']} running, {len([r for r in report['reaped'] if r['result'] in _reap.STOPPED])} "
                 f"reaped, {len(report['gone'])} gone, {len(report['unowned'])} unowned reported, "
                 f"{len(report.get('unowned_resources') or [])} unowned resources"
                 + (" (dry run)" if report["dry_run"] else ""))
    return "\n".join(lines)


def worktrees_text(found: dict[str, Any], dry_run: bool) -> list[str]:
    lines: list[str] = []
    for item in map(as_dict, as_list(found.get("removed"))):
        branch = f" and its branch {item['delete_branch']}" if item.get("delete_branch") else ""
        lines.append(f"{'would remove' if dry_run else 'removed'} worktree {item.get('id')}{branch}")
    lines += [f"{'would prune' if dry_run else 'pruned'} {line}" for line in as_list(found.get("pruned"))]
    for item in map(as_dict, as_list(found.get("branches"))):
        if item.get("result") == "kept":
            lines.append(f"kept branch {item.get('branch')} in {item.get('repo')}: {item.get('why')}")
        else:
            lines.append(f"{'would delete' if dry_run else 'deleted'} branch {item.get('branch')} in "
                         f"{item.get('repo')} (no worktree, merged into {item.get('base')})")
    lines += [f"{'would remove' if dry_run else 'removed'} empty folder {item.get('path')}"
              for item in map(as_dict, as_list(found.get("thread_dirs")))]
    lines += [f"note: {note}" for note in as_list(found.get("notes"))]
    return lines


def _read_log_info(path: Any) -> tuple[int, float, list[str] | None] | None:
    """Safe metadata (size, mtime) and bounded trailing lines for an entry's log file.

    Returns None if `path` is missing, not a regular file, or unreadable. Checks `stat` before opening (and
    rechecks `fstat` after opening with O_NONBLOCK | O_NOCTTY) so FIFOs and devices are never blocked on or
    acquired as a controlling terminal.
    """
    if not isinstance(path, str) or not path:
        return None
    try:
        pre = os.stat(path)
    except OSError:
        return None
    if not stat.S_ISREG(pre.st_mode):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        handle = os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        return None
    try:
        with handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode):
                return None
            if st.st_size <= 0:
                return st.st_size, st.st_mtime, None
            truncated = st.st_size > GONE_LOG_BYTES
            if truncated:
                handle.seek(st.st_size - GONE_LOG_BYTES)
            chunk = handle.read(GONE_LOG_BYTES)
    except OSError:
        return None
    lines = chunk.decode("utf-8", errors="replace").splitlines()
    if truncated and len(lines) > 1:
        lines = lines[1:]  # drop the partial line at the seek boundary
    lines = [line[:GONE_LOG_LINE_MAX] for line in lines[-GONE_LOG_LINES:]]
    return st.st_size, st.st_mtime, (lines or None)


def _gone_details(entry: Entry, how: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return `(event_details, report_details)` for an owned entry found gone.

    `event_details` (written to `events.jsonl`) carries only safe metadata (`how`, `exit`, `log`, `log_size`,
    `log_mtime`) and never raw log lines; `report_details` (local `sweep --json` and `sweep.json`) adds `log_tail`.
    """
    event_details: dict[str, Any] = {"how": how}
    code = entry.get("exit")
    if isinstance(code, int) and not isinstance(code, bool):
        event_details["exit"] = code
    report_details: dict[str, Any] = dict(event_details)
    log = entry.get("log")
    if isinstance(log, str) and log:
        info = _read_log_info(log)
        if info is not None:
            size, mtime, tail = info
            event_details["log"] = log
            event_details["log_size"] = size
            event_details["log_mtime"] = mtime
            report_details["log"] = log
            report_details["log_size"] = size
            report_details["log_mtime"] = mtime
            if tail is not None:
                report_details["log_tail"] = tail
    return event_details, report_details


def _age(seconds: float | None) -> str:
    return "age ?" if seconds is None else f"age {duration(seconds)}"


def plist(command: list[str], interval: int, directory: Path) -> str:
    environment = {"PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")}
    for primary, legacy in (
        ("SPAWNFATHER_STATE", "JUNKFATHER_STATE"),
        ("SPAWNFATHER_SCRATCH_ROOTS", "JUNKFATHER_SCRATCH_ROOTS"),
        ("SPAWNFATHER_CLAUDE_SESSIONS", "JUNKFATHER_CLAUDE_SESSIONS"),
    ):
        value = os.environ.get(primary) or os.environ.get(legacy)
        if value:
            environment[primary] = value
    t3_home = os.environ.get("T3_HOME")
    if t3_home:
        environment["T3_HOME"] = os.path.abspath(os.path.expanduser(t3_home))
    t3_worktrees = os.environ.get("T3_WORKTREES_DIR")
    if t3_worktrees is not None:  # set but empty turns the T3 worktrees off (worktrees.t3_root)
        t3_worktrees = t3_worktrees.strip()
        environment["T3_WORKTREES_DIR"] = os.path.abspath(os.path.expanduser(t3_worktrees)) if t3_worktrees else ""
    data = {"Label": LABEL, "ProgramArguments": command, "StartInterval": interval, "RunAtLoad": True,
            "ProcessType": "Background", "LowPriorityIO": True, "Nice": 10, "EnvironmentVariables": environment,
            "StandardOutPath": str(directory / "sweep.out"), "StandardErrorPath": str(directory / "sweep.out")}
    return plistlib.dumps(data).decode()


def default_command() -> list[str]:
    launcher = os.path.expanduser("~/.local/bin/spawnfather")
    if os.path.isfile(launcher):
        return [sys.executable, launcher, "sweep", "--quiet"]
    from .launch import self_command
    return self_command("sweep", "--quiet")
