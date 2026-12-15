"""Conservative collection of merged idle agent worktrees, unused branches, orphaned scratch dirs and old logs.

The candidates are the worktrees under the main checkout's .claude/worktrees whose name, path or branch matches the
project's [gc] dirs and branches (agent, lane, Claude Code and Codex session worktrees by default, fathers#44); the
branches deleted are the merged ones the branch patterns name that no worktree or lane uses.

Agent and lane worktrees (AGENT_DIRS, AGENT_BRANCHES) are throwaway: merged into origin or a local integrate/*
branch, clean, idle and unused is enough. Any other candidate is a session worktree an owner may come back to, so
it is kept unless its HEAD reached origin/dev or origin/main, it has a commit of its own, and it holds no ignored
file outside [gc] disposable. No candidate that holds another worktree or Git repository is removed.

One Project value owns the configuration and state snapshot for this pass. The policy lives here; worktree removal is
Spawnfather's (fathers#171): `spawnfather reap --worktree PATH`, with the merge targets as --base and [gc]
disposable as --disposable, checks its own guards (processes inside, a lock, ignored files, work not merged) again
and removes the worktree, unlocking a dead agent's lock first. Without Spawnfather every worktree candidate is kept.
Project build caches stay outside this module: [gc] after_remove runs only after a worktree was removed.

In the lane state directory (fathers#259), `gc` also sweeps orphaned or finished-lane `*.scratch` directories
(sparing any non-done lane's scratch and never following symlinks or deleting outside the state directory) and
prunes `logs/` by `[gc]` `log_max_age_days` and `log_max_mb` (oldest first, sparing live lanes' logs).

Stale `landed` lanes older than 7 days whose merge, branch tip and worktree HEAD have all reached `origin/<promoted>`
have their worktree reaped while staying `landed` with their branch ref intact (fathers#311). Integration worktrees
(`integrate/*`) idle for at least 7 days whose HEAD reached `origin/<promoted>` with own work and no blocking planned,
active or unpushed landed lane are collected under a non-blocking landing lock with `--allow-integration --keep-branch`,
always leaving the `integrate/*` branch ref in place (fathers#312).
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
import datetime
import fcntl
import fnmatch
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import time
from typing import Any, cast

from fathers_common.reviews import AUDIT_LABEL_PREFIX, DELTA_LABEL_SUFFIX
from fathers_common.worktrees import (
    inspect_t3_multi_repo_thread,
    nested_repository,
    prune_worktree_admin_for_paths,
    t3_multi_repo_thread_dir,
    t3_thread_sibling_refusal,
    worktree_activity,
)

from . import (
    admission,
    config,
    done,
    journal,
    landing,
    lifecycle,
    lifetimes,
    postmerge,
    receipts,
    review_record,
    state,
    worktrees,
)
from .errors import LandingLockHeld, LaneError
from .gitops import common_dir, git, git_ok, main_checkout, worktree_list

IDLE_SECONDS = 2 * 3600
# The worktrees and branches gc collected before fathers#44, under the rules it had then.
AGENT_DIRS = ("agent-*", "lane-*")
AGENT_BRANCHES = ("worktree-agent-*", "lane/*")
# A HEAD reflog entry that records work done in the worktree, not a checkout or reset.
OWN_WORK = ("commit", "merge", "cherry-pick", "rebase", "pull", "revert", "am")
_LOG_FILE = re.compile(r"(?P<label>.+)-\d{8}T\d{6}\.log")
_SECONDS_PER_DAY = 86400
_BYTES_PER_MIB = 1024 * 1024
RELEASE_WORKTREE_MAX_AGE_SECONDS = 7 * _SECONDS_PER_DAY
LANDED_REAP_AGE_SECONDS = 7 * _SECONDS_PER_DAY
INTEGRATE_IDLE_SECONDS = 7 * _SECONDS_PER_DAY
STALE_KEPT_AGE_SECONDS = 14 * _SECONDS_PER_DAY


@dataclass(frozen=True)
class _LogEntry:
    path: Path
    real: str
    name: str
    is_dir: bool
    size: int
    mtime: float
    protected: bool


class Kept(Exception):
    """Spawnfather keeps a candidate: its guard's reason."""


@dataclass
class Result:
    removed: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    kept: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    errors: list[str] = field(default_factory=list[str])
    freed: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {"v": 1, "removed": self.removed, "kept": self.kept, "errors": self.errors, "freed": self.freed}


class Project:
    """Collect one repository under one explicit configuration; run is the caller's only operation."""

    def __init__(self, root: str, settings: config.Config):
        self._root = main_checkout(common_dir(root))
        self._invoked_from = os.path.realpath(os.getcwd())
        self._settings = settings
        self._store = state.Store(settings)
        self._spawnfather = lifetimes.client()
        self._proof: lifetimes.Evidence | None = None

    def run(self, dry_run: bool = False) -> Result:
        result = Result()
        with self._store.locked("state"):
            all_records = self._store.lanes(strict=True)
            promoted_refs = [f"refs/remotes/origin/{b}" for b in self._settings.promoted]
            targets = git(self._root, "for-each-ref", "--format=%(refname)", *promoted_refs,
                          "refs/heads/integrate/").splitlines()
            if not targets:
                result.kept.append({"path": self._root, "reason": "no merge target refs"})
            else:
                keep_branch_supported = (
                    self._spawnfather is not None and self._spawnfather.supports_reap("keep-branch")
                )
                self._proof = lifetimes.Evidence(bases=tuple(targets), disposable=self._settings.gc_disposable,
                                                 stop_inside=lifetimes.stop_inside(self._settings),
                                                 keep_branch=keep_branch_supported)
                records = [r for r in all_records if not lifecycle.finished(r)]
                reaped_landed, refused_landed = self._reap_old_landed_lanes(
                    all_records, upstream(targets), dry_run, result
                )
                if reaped_landed and not dry_run:
                    all_records = self._store.lanes(strict=True)
                    records = [r for r in all_records if not lifecycle.finished(r)]
                entries = worktree_list(self._root)
                removed: set[str] = set(reaped_landed)
                prunable_entries: list[dict[str, str]] = []
                pruned: set[str] = set()
                live_candidates: list[dict[str, str]] = []
                main_real = os.path.realpath(self._root)
                state_real = os.path.realpath(self._store.directory)
                candidate_roots = worktrees.gc_candidate_roots(
                    self._root, self._settings, state_dir=self._store.directory
                )
                for entry in entries[1:]:
                    path = entry["path"]
                    if path in reaped_landed or path in {main_real, state_real} or path.startswith(state_real + "/"):
                        continue
                    listed = entry.get("listed", path)
                    listed_anchor = os.path.join(os.path.realpath(os.path.dirname(listed)), os.path.basename(listed))
                    if not any(
                        candidate.startswith(root + "/")
                        for root in candidate_roots
                        for candidate in (path, listed_anchor)
                    ):
                        continue
                    if _unlocked_prunable(entry) and self._prunable_eligible(entry, records):
                        prunable_entries.append(entry)
                        pruned.add(path)
                    else:
                        live_candidates.append(entry)
                if prunable_entries and not dry_run:
                    actually_pruned: set[str] = set()
                    for entry in prunable_entries:
                        path = entry["path"]
                        current = next((w for w in worktree_list(self._root) if w["path"] == path), None)
                        if current is None:
                            actually_pruned.add(path)
                            continue
                        if not (_unlocked_prunable(current) and self._prunable_eligible(current, records)):
                            continue
                        target = current.get("listed", path)
                        try:
                            git(self._root, "worktree", "remove", "--force", "--", target)
                        except LaneError as error:
                            with contextlib.suppress(LaneError, OSError):
                                prune_worktree_admin_for_paths(common_dir(self._root), target, path)
                            if any(w["path"] == path for w in worktree_list(self._root)):
                                result.errors.append(f"{path}: {error}")
                                continue
                        actually_pruned.add(path)
                    pruned = actually_pruned
                for entry in live_candidates:
                    path = entry["path"]
                    if path in refused_landed:
                        result.kept.append(self._kept_entry(entry, refused_landed[path], records))
                        continue
                    reason = self._keep(entry, targets, records, ignore_paths=pruned)
                    if reason:
                        result.kept.append(self._kept_entry(entry, reason, records))
                        continue
                    is_integ = (entry.get("branch") or "").startswith("integrate/")
                    lock_ctx: contextlib.AbstractContextManager[Any]
                    if is_integ:
                        common = common_dir(self._root)
                        if dry_run:
                            cur_lock = landing.read_landing(Path(common) / "landing.lock")
                            if cur_lock is not None and not landing.landing_stale(cur_lock):
                                result.kept.append(self._kept_entry(entry, "landing lock is held", records))
                                continue
                            lock_ctx = contextlib.nullcontext()
                        else:
                            lock_ctx = landing.landing(common, "lanefather gc", wait=0, store=self._store)
                    else:
                        lock_ctx = contextlib.nullcontext()
                    try:
                        with lock_ctx:
                            # Read again immediately before removal: don't act on an earlier snapshot if Git changed.
                            current = next((w for w in worktree_list(self._root) if w["path"] == path), None)
                            reason = (
                                self._keep(current, targets, records, ignore_paths=pruned)
                                if current
                                else "worktree disappeared"
                            )
                            if reason:
                                result.kept.append(self._kept_entry(current or entry, reason, records))
                                continue
                            assert current is not None
                            self._remove(current, targets, dry_run, result)
                    except Kept as kept:
                        result.kept.append(self._kept_entry(entry, f"Spawnfather keeps it: {kept}", records))
                        continue
                    except LandingLockHeld:
                        result.kept.append(self._kept_entry(entry, "landing lock is held", records))
                        continue
                    except LaneError as error:
                        result.errors.append(f"{path}: {error}")
                        continue
                    except OSError as error:
                        result.errors.append(f"{path}: {error}")
                        continue
                    removed.add(path)
                    if not dry_run:
                        self._run_after_remove_hook(path, result)
                gone_paths = removed | pruned
                in_use = {e.get("branch") for e in entries if e["path"] not in gone_paths}
                in_use.update(f"worktree-{os.path.basename(e['path'])}" for e in entries if e["path"] not in gone_paths)
                in_use.update(r.get("branch") for r in records)
                for branch in git(self._root, "for-each-ref", "--format=%(refname:short)", "refs/heads/").splitlines():
                    if not self._branch_collected(branch) or branch in in_use:
                        continue
                    agent = any(fnmatch.fnmatchcase(branch, p) for p in AGENT_BRANCHES)
                    if not any(git_ok(self._root, "merge-base", "--is-ancestor", f"refs/heads/{branch}", t)
                               for t in (targets if agent else upstream(targets))):
                        continue
                    try:
                        if not dry_run:
                            git(self._root, "branch", "-D", branch)
                        result.removed.append({"kind": "branch", "path": branch})
                    except LaneError as error:
                        result.errors.append(str(error))
        self._drop_gone(dry_run, result)
        with self._store.locked("state"):
            current_records = self._store.lanes(strict=True)
            self._sweep_scratch(current_records, dry_run, result)
            self._sweep_release_worktrees(dry_run, result)
            self._prune_logs(current_records, dry_run, result)
        # Measure kept worktree sizes outside the global state lock so start/done are never stalled by du (fathers#311).
        for item in result.kept:
            if "code" not in item or item.get("bytes") is not None:
                continue
            kept_path = item.get("path")
            if isinstance(kept_path, str) and os.path.isdir(kept_path) and not os.path.islink(kept_path):
                item["bytes"] = worktrees.size(kept_path)
        return result

    def _run_after_remove_hook(self, path: str, result: Result) -> None:
        hook = self._settings.gc_after_remove
        if not hook:
            return
        project = str(self._settings.path.parent) if self._settings.path else self._root
        argv = [
            s.replace("{worktree}", path).replace("{name}", os.path.basename(path)).replace("{project}", project)
            for s in hook
        ]
        try:
            run = subprocess.run(argv, cwd=self._root, capture_output=True, text=True)
        except OSError as error:
            result.errors.append(f"after_remove {path}: {error}")
            return
        if run.returncode:
            result.errors.append(f"after_remove {path}: exit {run.returncode}: {run.stderr.strip()}")
        elif self._settings.gc_after_remove_report:
            try:
                decoded: Any = json.loads(run.stdout)
                if not isinstance(decoded, dict):
                    raise ValueError("expected an object")
                report = cast(dict[str, Any], decoded)
                if (
                    type(report.get("v")) is not int
                    or report["v"] != 1
                    or type(report.get("freed")) is not int
                    or report["freed"] < 0
                ):
                    raise ValueError("expected {v: 1, freed: non-negative integer}")
                result.freed += report["freed"]
            except ValueError as error:
                result.errors.append(f"after_remove {path}: invalid cleanup report: {error}")

    def _record_landed_worktree_reaped(
        self,
        record: state.Record,
        wt_real: str,
        branch: str | None,
        freed_bytes: int,
        removed_paths: list[str],
        result: Result,
        *,
        run_hook: bool,
    ) -> None:
        lane_id = str(record["id"])
        result.removed.append({
            "kind": "landed_worktree",
            "path": wt_real,
            "lane": lane_id,
            "branch": branch,
            "bytes": freed_bytes,
        })
        result.freed += freed_bytes
        def _mark_reaped(rec: state.Record) -> None:
            rec["worktree"] = None
            rec["worktree_reaped"] = {"at": journal.now(), "bytes": freed_bytes}

        updated = self._store.update(lane_id, _mark_reaped)
        journal.ledger(
            f"gc reaped worktree of landed lane {lane_id} ({freed_bytes // _BYTES_PER_MIB} MiB)",
            kind="lane.worktree_reaped",
            lane=updated,
            details={"worktree": wt_real, "bytes": freed_bytes, "removed": removed_paths},
            store=self._store,
        )
        if run_hook:
            self._run_after_remove_hook(wt_real, result)

    def _reap_old_landed_lanes(
        self,
        all_records: list[state.Record],
        upstream_targets: list[str],
        dry_run: bool,
        result: Result,
    ) -> tuple[set[str], dict[str, str]]:
        """Reap worktrees of >7-day upstream-promoted `landed` lanes while leaving each lane `landed` and keeping
        its branch ref intact (fathers#311)."""
        if (
            not upstream_targets
            or self._spawnfather is None
            or not self._spawnfather.supports_reap("keep-branch")
        ):
            return set(), {}
        common = common_dir(self._root)
        main_real = os.path.realpath(self._root)
        now = datetime.datetime.now(datetime.UTC)
        reaped_paths: set[str] = set()
        refused_reasons: dict[str, str] = {}
        for record in state.of_project(all_records, common):
            if not (lifecycle.awaiting_done(record) and not lifecycle.released(record)) or done.kept(record):
                continue
            lane_id = str(record["id"])
            raw_wt = record.get("worktree")
            if not isinstance(raw_wt, str) or not raw_wt or os.path.islink(raw_wt):
                continue
            raw_landed: Any = record.get("landed")
            if not isinstance(raw_landed, dict):
                continue
            landed_info = cast(dict[str, Any], raw_landed)
            merge = landed_info.get("merge")
            landed_age = journal.age_seconds(landed_info.get("at"), now)
            if landed_age is None or landed_age <= LANDED_REAP_AGE_SECONDS or not isinstance(merge, str) or not merge:
                continue
            if not any(git_ok(self._root, "merge-base", "--is-ancestor", merge, t) for t in upstream_targets):
                continue
            raw_branch = record.get("branch")
            branch = raw_branch if isinstance(raw_branch, str) and raw_branch else None
            if branch:
                tip = git(self._root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False)
                if tip and not any(git_ok(self._root, "merge-base", "--is-ancestor", tip, t) for t in upstream_targets):
                    continue
            smoke_phase, _ = postmerge.live_phase(record)
            if smoke_phase is postmerge.PostMergePhase.RUNNING or _is_review_running(self._store, lane_id, record):
                continue
            wt_real = os.path.realpath(raw_wt)
            if any(
                str(other["id"]) != lane_id
                and not lifecycle.finished(other)
                and isinstance(other.get("worktree"), str)
                and other["worktree"]
                and os.path.realpath(str(other["worktree"])) == wt_real
                for other in all_records
            ):
                continue
            # Heal a previously interrupted/partial reap where the worktree is already gone on disk.
            if not os.path.lexists(raw_wt):
                if not dry_run and not isinstance(record.get("worktree_reaped"), dict):
                    self._record_landed_worktree_reaped(
                        record, wt_real, branch, 0, [], result, run_hook=False,
                    )
                    reaped_paths.add(wt_real)
                continue
            if not os.path.isdir(raw_wt):
                continue
            if wt_real in {main_real, self._invoked_from} or self._invoked_from.startswith(wt_real + "/"):
                continue
            if time.time() - _last_activity(wt_real) < IDLE_SECONDS:
                continue
            head = git(wt_real, "rev-parse", "--verify", "--quiet", "HEAD", check=False)
            if not head or not any(
                git_ok(self._root, "merge-base", "--is-ancestor", head, t) for t in upstream_targets
            ):
                continue
            try:
                dirty_out = git(wt_real, "--no-optional-locks", "status", "--porcelain")
            except LaneError:
                continue
            if dirty_out.strip():
                continue
            t3_thread = inspect_t3_multi_repo_thread(raw_wt)
            if t3_thread is None and raw_wt != wt_real:
                t3_thread = inspect_t3_multi_repo_thread(wt_real)
            if t3_thread is not None:
                if not self._spawnfather.supports_reap("t3-thread-guard"):
                    continue
                if t3_thread_sibling_refusal(
                    t3_thread, idle_seconds=IDLE_SECONDS, is_dead_lock=_dead_agent_lock
                ):
                    continue
            scratch_dirs = [Path(p) for p in lifetimes.record_scratch_paths(record)]
            canonical = lifetimes.canonical_scratch(record, self._store)
            if canonical is not None and canonical not in scratch_dirs:
                scratch_dirs.append(canonical)
            known_bases = done.linked_base_checkouts(scratch_dirs, common)
            unowned = [
                problem
                for problem in lifetimes.register(self._spawnfather, record, store=self._store)
                if not done.is_known_base_refusal(problem, known_bases)
            ]
            if unowned:
                refused_reasons[wt_real] = f"Spawnfather keeps it: {'; '.join(unowned)}"
                continue
            sizes = {p: worktrees.size(p) for _, p in lifetimes.lane_paths(record, store=self._store)}
            wt_bytes = sizes.get(wt_real, 0)
            proof = lifetimes.Evidence(
                bases=tuple(upstream_targets),
                disposable=self._settings.gc_disposable,
                stop_inside=lifetimes.stop_inside(self._settings),
                keep_branch=True,
            )
            reason = f"lanefather gc stale landed lane {lane_id}"
            # Always dry-run first so refused lanes never lose base-* checkouts or get partially reaped.
            try:
                preview = self._spawnfather.reap(lifetimes.owner(record), proof, dry_run=True, reason=reason)
            except (LaneError, OSError) as error:
                result.errors.append(f"{wt_real}: {error}")
                continue
            preview_kept = [msg for msg in preview.kept if not done.is_known_base_refusal(msg, known_bases)]
            if preview_kept:
                refused_reasons[wt_real] = f"Spawnfather keeps it: {'; '.join(preview_kept)}"
                continue
            if dry_run:
                freed_bytes = sum(sizes.get(p, 0) for p in preview.removed) or wt_bytes
                result.removed.append({
                    "kind": "landed_worktree",
                    "path": wt_real,
                    "lane": lane_id,
                    "branch": branch,
                    "bytes": freed_bytes,
                })
                result.freed += freed_bytes
                reaped_paths.add(wt_real)
                continue
            done.clean_stale_base_checkouts(scratch_dirs, common)
            if known_bases:
                unowned_after = lifetimes.register(self._spawnfather, record, store=self._store)
                if unowned_after:
                    refused_reasons[wt_real] = f"Spawnfather keeps it: {'; '.join(unowned_after)}"
                    continue
            reaped_err: Exception | None = None
            reaped: lifetimes.Reaped | None = None
            try:
                reaped = self._spawnfather.reap(lifetimes.owner(record), proof, dry_run=False, reason=reason)
            except (LaneError, OSError) as error:
                reaped_err = error
            if not os.path.exists(wt_real):
                removed_list = reaped.removed if reaped is not None else [wt_real]
                freed_bytes = sum(sizes.get(p, 0) for p in removed_list) or wt_bytes
                self._record_landed_worktree_reaped(
                    record, wt_real, branch, freed_bytes, removed_list, result, run_hook=True,
                )
                reaped_paths.add(wt_real)
                if reaped is not None and reaped.kept:
                    result.errors.append(f"{wt_real}: partial reap kept: {'; '.join(reaped.kept)}")
                elif reaped_err is not None:
                    result.errors.append(f"{wt_real}: {reaped_err}")
                continue
            if reaped_err is not None:
                result.errors.append(f"{wt_real}: {reaped_err}")
            elif reaped is not None and reaped.kept:
                refused_reasons[wt_real] = f"Spawnfather keeps it: {'; '.join(reaped.kept)}"
        return reaped_paths, refused_reasons

    def _kept_code(self, entry: dict[str, str], reason: str, records: list[state.Record]) -> str:
        path, branch = entry["path"], entry.get("branch", "")
        if reason == "a lane record that is not done owns it":
            owner = next(
                (
                    r for r in records
                    if os.path.realpath(str(r.get("worktree") or "/")) == path
                    or (branch and r.get("branch") == branch)
                ),
                None,
            )
            if owner is None:
                return "lane-active"
            is_landed_only = lifecycle.awaiting_done(owner) and not lifecycle.released(owner)
            if done.kept(owner):
                return "landed-kept" if is_landed_only else "lane-kept"
            if is_landed_only:
                phase, _ = postmerge.live_phase(owner)
                if phase is postmerge.PostMergePhase.RED:
                    return "landed-red-smoke"
                verdict = done.effective_review_verdict(self._store, owner)
                if not isinstance(verdict, (review_record.Complete, review_record.Exempt)):
                    return "landed-unreviewed"
                return "landed-other"
            return "lane-active"
        if reason == "uncommitted or untracked changes":
            return "dirty"
        if reason.startswith("HEAD is not merged"):
            return "unmerged"
        if reason.startswith("active "):
            return "young"
        if reason.startswith("no commit of its own"):
            return "no-own-work"
        if reason.startswith("ignored files:"):
            return "ignored-files"
        if reason.startswith("locked"):
            return "locked"
        if reason.startswith(".keep"):
            return "keep-file"
        if reason.startswith("it holds "):
            return "nested"
        if reason.startswith("it has ") and (reason.endswith(" checked out") or " checked out (" in reason):
            return "integrate"
        if reason.startswith("not a collected worktree"):
            return "uncollected"
        if reason.startswith("multi-repo T3 "):
            return "t3-sibling"
        if reason.startswith("Spawnfather keeps it:"):
            return "spawnfather"
        if reason == "missing or symbolic-link worktree":
            return "symlink"
        return "other"

    def _kept_entry(self, entry: dict[str, str], reason: str, records: list[state.Record]) -> dict[str, Any]:
        path = entry["path"]
        listed = entry.get("listed", path)
        code = self._kept_code(entry, reason, records)
        age_seconds: int | None = None
        if os.path.isdir(path) and not os.path.islink(path) and not os.path.islink(listed):
            age_seconds = max(0, int(time.time() - _last_activity(path)))
        return {
            "path": path,
            "reason": reason,
            "code": code,
            "age_seconds": age_seconds,
            "bytes": None,
        }

    def _sweep_scratch(self, all_records: list[state.Record], dry_run: bool, result: Result) -> None:
        """Sweep orphaned or finished-lane `*.scratch` directories under `store.directory` through Spawnfather
        (fathers#259, fathers#171)."""
        store_dir = self._store.directory
        if store_dir.is_symlink() or not store_dir.is_dir():
            return
        live_records = [r for r in all_records if not lifecycle.finished(r)]
        live_ids = {str(r["id"]) for r in live_records}
        live_scratch_reals = _record_scratch_reals(live_records)
        records_by_id = {str(r["id"]): r for r in all_records}
        scratch_proof = lifetimes.Evidence(stop_inside=lifetimes.stop_inside(self._settings))
        fallback_common = common_dir(self._root)
        try:
            with os.scandir(store_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except FileNotFoundError:
            return
        except OSError as error:
            result.errors.append(f"{store_dir}: {error}")
            return
        for entry in entries:
            if not entry.name.endswith(".scratch") or entry.name == ".scratch":
                continue
            entry_path = Path(entry.path)
            try:
                if entry.is_symlink():
                    result.kept.append({"path": str(entry_path), "reason": "symbolic link"})
                    continue
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except FileNotFoundError:
                continue
            except OSError as error:
                result.errors.append(f"{entry_path}: {error}")
                continue
            if not lifetimes.within_dir(entry_path, store_dir):
                result.kept.append({"path": str(entry_path), "reason": "outside state directory"})
                continue
            target_real = os.path.realpath(entry_path)
            if self._invoked_from == target_real or self._invoked_from.startswith(target_real + os.sep):
                result.kept.append({
                    "path": target_real,
                    "reason": "the collector is running inside this scratch directory",
                })
                continue
            lane_id = entry.name.removesuffix(".scratch")
            if lane_id in live_ids or target_real in live_scratch_reals:
                continue
            if not state.ID.match(lane_id):
                result.kept.append({"path": target_real, "reason": "not a lane scratch directory"})
                continue
            if self._spawnfather is None:
                result.kept.append({
                    "path": target_real,
                    "reason": f"{lifetimes.INSTALL_HINT}; scratch directory use is unknown",
                })
                continue
            rec = records_by_id.get(lane_id)
            rec_common = rec.get("common_dir") if rec is not None else None
            owner_common = (
                rec_common
                if isinstance(rec_common, str) and rec_common and os.path.isdir(rec_common)
                else fallback_common
            )
            owner_str = lifetimes.owner({"id": lane_id, "common_dir": owner_common})
            known_bases = done.linked_base_checkouts([entry_path], owner_common)
            size = worktrees.dir_bytes(entry_path)
            try:
                if dry_run:
                    reg_err = self._spawnfather.register(owner_str, "dir", target_real)
                    if reg_err and not done.is_known_base_refusal(reg_err, known_bases):
                        result.kept.append({"path": target_real, "reason": f"Spawnfather keeps it: {reg_err}"})
                        continue
                    if not reg_err:
                        reaped = self._spawnfather.reap(
                            owner_str, scratch_proof, dry_run=True, reason="lanefather gc",
                        )
                        kept_msgs = [k for k in reaped.kept if not done.is_known_base_refusal(k, known_bases)]
                        if kept_msgs:
                            result.kept.append({
                                "path": target_real,
                                "reason": f"Spawnfather keeps it: {'; '.join(kept_msgs)}",
                            })
                            continue
                    result.removed.append({"kind": "scratch", "path": target_real, "bytes": size})
                    result.freed += size
                    continue
                done.clean_stale_base_checkouts([entry_path], owner_common)
                reg_err = self._spawnfather.register(owner_str, "dir", target_real)
                if reg_err:
                    result.kept.append({"path": target_real, "reason": f"Spawnfather keeps it: {reg_err}"})
                    continue
                reaped = self._spawnfather.reap(
                    owner_str, scratch_proof, dry_run=False, reason="lanefather gc",
                )
            except (LaneError, OSError) as error:
                result.errors.append(f"{target_real}: {error}")
                continue
            if reaped.kept:
                result.kept.append({
                    "path": target_real,
                    "reason": f"Spawnfather keeps it: {'; '.join(reaped.kept)}",
                })
                continue
            removed_reals = {os.path.realpath(p) for p in reaped.removed}
            if target_real in removed_reals or not os.path.lexists(entry_path):
                result.removed.append({"kind": "scratch", "path": target_real, "bytes": size})
                result.freed += size

    def _sweep_release_worktrees(
        self,
        dry_run: bool,
        result: Result,
        *,
        now: float | None = None,
    ) -> None:
        """Sweep finished, superseded, expired, or orphaned `release-*` worktrees under `<store.directory>/worktrees`
        (fathers#304). Spares worktrees belonging to active/held promotes and recent non-superseded unfinished
        promotes, fails closed if promote state is a symlink or unreadable, and never follows symlinks."""
        store_dir = self._store.directory
        wt_dir = self._store.release_worktrees_dir
        if store_dir.is_symlink() or wt_dir.is_symlink():
            if wt_dir.is_symlink():
                result.kept.append({"path": str(wt_dir), "reason": "symbolic link"})
            return
        if not wt_dir.is_dir():
            return
        if not lifetimes.within_dir(wt_dir, store_dir):
            result.kept.append({"path": str(wt_dir), "reason": "outside state directory"})
            return
        promote_dir = self._store.promote_dir
        if promote_dir.is_symlink():
            result.kept.append({"path": str(promote_dir), "reason": "symbolic link"})
            return
        held_prefixes: set[str] = set()
        try:
            with os.scandir(store_dir) as it:
                for lock_entry in it:
                    if (
                        lock_entry.name.startswith(".promote-")
                        and lock_entry.name.endswith(".lock")
                        and _lock_held(Path(lock_entry.path))
                    ):
                        lock_sha = lock_entry.name.removeprefix(".promote-").removesuffix(".lock")
                        if lock_sha:
                            held_prefixes.add(lock_sha[:10])
        except OSError as error:
            result.errors.append(f"{store_dir}: {error}")
            return
        promoted_refs = [
            ref
            for b in self._settings.promoted
            for ref in (f"refs/heads/{b}", f"refs/remotes/origin/{b}")
        ]
        promoted_heads = [
            head
            for head in git(self._root, "for-each-ref", "--format=%(objectname)", *promoted_refs).splitlines()
            if head
        ]
        active_prefixes: set[str] = set(held_prefixes)
        active_paths: set[str] = set()
        now_ts = time.time() if now is None else now
        if promote_dir.exists():
            if not promote_dir.is_dir():
                result.errors.append(f"{promote_dir}: not a directory")
                return
            try:
                with os.scandir(promote_dir) as it:
                    rec_entries = sorted(
                        (e for e in it if e.name.startswith("promote-") and e.name.endswith(".json")),
                        key=lambda e: e.name,
                    )
            except OSError as error:
                result.errors.append(f"{promote_dir}: {error}")
                return
            for rec_entry in rec_entries:
                rec_path = Path(rec_entry.path)
                stem_sha = rec_path.stem.removeprefix("promote-")
                if rec_entry.is_symlink():
                    if stem_sha:
                        active_prefixes.add(stem_sha[:10])
                    continue
                try:
                    text = rec_path.read_text(encoding="utf-8")
                    rec_mtime = rec_path.stat().st_mtime
                except OSError as error:
                    result.errors.append(f"{rec_path}: {error}")
                    return
                try:
                    parsed = json.loads(text)
                except ValueError:
                    parsed = None
                if not isinstance(parsed, dict):
                    if stem_sha:
                        active_prefixes.add(stem_sha[:10])
                    continue
                raw = cast(dict[str, Any], parsed)
                if raw.get("status") == "completed":
                    continue
                raw_sha = raw.get("sha")
                sha_str = raw_sha if isinstance(raw_sha, str) and raw_sha else stem_sha
                prefix = sha_str[:10] if sha_str else ""
                if prefix and prefix in held_prefixes:
                    raw_wt = raw.get("worktree")
                    if isinstance(raw_wt, str) and raw_wt:
                        active_paths.add(os.path.realpath(raw_wt))
                    continue
                superseded = bool(sha_str) and any(
                    git_ok(self._root, "merge-base", "--is-ancestor", sha_str, head)
                    for head in promoted_heads
                )
                record_ts = _promote_record_timestamp(raw, rec_mtime)
                expired = (now_ts - record_ts) > RELEASE_WORKTREE_MAX_AGE_SECONDS
                if superseded or expired:
                    continue
                if prefix:
                    active_prefixes.add(prefix)
                raw_wt = raw.get("worktree")
                if isinstance(raw_wt, str) and raw_wt:
                    active_paths.add(os.path.realpath(raw_wt))
        try:
            with os.scandir(wt_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except FileNotFoundError:
            return
        except OSError as error:
            result.errors.append(f"{wt_dir}: {error}")
            return
        common = common_dir(self._root)
        for entry in entries:
            if not entry.name.startswith(worktrees.RELEASE_WORKTREE_PREFIX):
                continue
            entry_path = Path(entry.path)
            try:
                if entry.is_symlink():
                    result.kept.append({"path": str(entry_path), "reason": "symbolic link"})
                    continue
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except FileNotFoundError:
                continue
            except OSError as error:
                result.errors.append(f"{entry_path}: {error}")
                continue
            if not lifetimes.within_dir(entry_path, wt_dir):
                result.kept.append({"path": str(entry_path), "reason": "outside release worktrees directory"})
                continue
            target_real = os.path.realpath(entry_path)
            if self._invoked_from == target_real or self._invoked_from.startswith(target_real + os.sep):
                result.kept.append({
                    "path": target_real,
                    "reason": "the collector is running inside this release worktree",
                })
                continue
            prefix = entry.name.removeprefix(worktrees.RELEASE_WORKTREE_PREFIX)
            if prefix in active_prefixes or target_real in active_paths:
                result.kept.append({"path": target_real, "reason": "unfinished promote"})
                continue
            size = worktrees.dir_bytes(entry_path)
            if dry_run:
                result.removed.append({"kind": "release_worktree", "path": target_real, "bytes": size})
                result.freed += size
                continue
            try:
                git(self._root, "worktree", "remove", "--force", "--", target_real, check=False)
                prune_worktree_admin_for_paths(common, target_real, str(entry_path))
                if entry_path.exists() and not entry_path.is_symlink():
                    shutil.rmtree(entry_path)
            except (LaneError, OSError) as error:
                result.errors.append(f"{target_real}: {error}")
                continue
            result.removed.append({"kind": "release_worktree", "path": target_real, "bytes": size})
            result.freed += size

    def _prune_logs(self, all_records: list[state.Record], dry_run: bool, result: Result,
                    *, now: float | None = None) -> None:
        """Prune old or oversized entries in `<store.directory>/logs`, sparing live lanes' logs (fathers#259)."""
        max_age_days = self._settings.gc_log_max_age_days
        max_mb = self._settings.gc_log_max_mb
        if max_age_days == 0 and max_mb == 0:
            return
        store_dir = self._store.directory
        logs_dir = store_dir / "logs"
        if logs_dir.is_symlink():
            result.kept.append({"path": str(logs_dir), "reason": "symbolic link"})
            return
        if not logs_dir.is_dir():
            return
        if not lifetimes.within_dir(logs_dir, store_dir):
            result.kept.append({"path": str(logs_dir), "reason": "outside state directory"})
            return
        live_ids = {str(r["id"]) for r in all_records if not lifecycle.finished(r)}
        protected_log_reals = _active_review_log_reals(self._store, live_ids)
        promote_active = _lock_held(store_dir / ".promote.lock")
        current_time = time.time() if now is None else now
        try:
            with os.scandir(logs_dir) as it:
                raw_entries = sorted(it, key=lambda e: e.name)
        except FileNotFoundError:
            return
        except OSError as error:
            result.errors.append(f"{logs_dir}: {error}")
            return
        candidates: list[_LogEntry] = []
        for entry in raw_entries:
            entry_path = Path(entry.path)
            try:
                st = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError as error:
                result.errors.append(f"{entry_path}: {error}")
                continue
            if stat.S_ISLNK(st.st_mode):
                result.kept.append({"path": str(entry_path), "reason": "symbolic link"})
                continue
            if not lifetimes.within_dir(entry_path, logs_dir):
                result.kept.append({"path": str(entry_path), "reason": "outside logs directory"})
                continue
            entry_real = os.path.realpath(entry_path)
            if stat.S_ISREG(st.st_mode):
                is_dir = False
                size = st.st_size
                mtime = st.st_mtime
            elif stat.S_ISDIR(st.st_mode):
                is_dir = True
                size = worktrees.dir_bytes(entry_path)
                mtime = _dir_mtime(entry_path, st.st_mtime)
            else:
                continue
            protected = (
                entry_real in protected_log_reals
                or (promote_active and _is_promote_or_perf_log(entry.name))
                or _log_belongs_to_live_lane(entry.name, is_dir, live_ids)
            )
            candidates.append(_LogEntry(
                path=entry_path, real=entry_real, name=entry.name,
                is_dir=is_dir, size=size, mtime=mtime, protected=protected,
            ))
        cutoff = current_time - max_age_days * _SECONDS_PER_DAY if max_age_days > 0 else None
        to_remove: list[_LogEntry] = []
        remaining: list[_LogEntry] = []
        for item in candidates:
            if cutoff is not None and not item.protected and item.mtime < cutoff:
                to_remove.append(item)
            else:
                remaining.append(item)
        if max_mb > 0:
            max_bytes = max_mb * _BYTES_PER_MIB
            total_bytes = sum(item.size for item in remaining)
            if total_bytes > max_bytes:
                evictable = sorted((item for item in remaining if not item.protected),
                                   key=lambda i: (i.mtime, i.name))
                for item in evictable:
                    if total_bytes <= max_bytes:
                        break
                    to_remove.append(item)
                    total_bytes -= item.size
        for item in sorted(to_remove, key=lambda i: (i.mtime, i.name)):
            if dry_run:
                result.removed.append({"kind": "log", "path": item.real, "bytes": item.size})
                result.freed += item.size
                continue
            try:
                if item.is_dir:
                    removed_ok = worktrees.safe_rmtree(item.path)
                else:
                    item.path.unlink()
                    removed_ok = True
            except FileNotFoundError:
                continue
            except OSError as error:
                result.errors.append(f"{item.real}: {error}")
                continue
            if removed_ok:
                result.removed.append({"kind": "log", "path": item.real, "bytes": item.size})
                result.freed += item.size

    def _drop_gone(self, dry_run: bool, result: Result) -> None:
        """Drop this repository's gone lanes (fathers#237): drop's own proof holds for them, so nothing can be lost.
        Outside the state lock, which drop takes for each lane; a lane drop refuses is an error, the others go on."""
        here = common_dir(self._root)
        for record in state.of_project(self._store.lanes(strict=True), here):
            if not admission.gone(record):
                continue
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    done.drop_lane(record["id"], self._store, dry_run=dry_run)
            except LaneError as error:
                result.errors.append(f"lane {record['id']}: {error}")
                continue
            result.removed.append({"kind": "lane", "path": record["id"]})

    def _prunable_eligible(self, entry: dict[str, str], records: list[state.Record]) -> bool:
        """Whether an unlocked prunable worktree entry passes [gc] collection, protection, and lane-ownership guards."""
        path, branch = entry["path"], entry.get("branch", "")
        if self._invoked_from == path or self._invoked_from.startswith(path + "/"):
            return False
        if not (self._dir_collected(path) or self._branch_collected(branch)):
            return False
        if branch in self._settings.promoted or branch.startswith("integrate/"):
            return False
        return not any(
            os.path.realpath(r.get("worktree") or "/") == path or (branch and r.get("branch") == branch)
            for r in records
        )

    def _integration_blocker(
        self,
        path: str,
        branch: str,
        records: list[state.Record],
        upstream_targets: list[str],
    ) -> str | None:
        """Return why an `integrate/*` worktree is still needed by a non-done lane, or None (fathers#312)."""
        for r in records:
            r_id = str(r.get("id") or "?")
            r_base = r.get("base")
            r_integ = r.get("integration")
            raw_landed: Any = r.get("landed")
            landed_info = cast(dict[str, Any], raw_landed) if isinstance(raw_landed, dict) else {}
            landed_integ = landed_info.get("integration")
            matches = (
                r_base == branch
                or (isinstance(r_integ, str) and bool(r_integ) and os.path.realpath(r_integ) == path)
                or (isinstance(landed_integ, str) and bool(landed_integ) and os.path.realpath(landed_integ) == path)
            )
            if not matches:
                continue
            if lifecycle.occupying(r):
                return f"lane {r_id} uses it"
            if lifecycle.awaiting_done(r):
                merge = landed_info.get("merge")
                if not isinstance(merge, str) or not merge or not any(
                    git_ok(self._root, "merge-base", "--is-ancestor", merge, t) for t in upstream_targets
                ):
                    return f"lane {r_id} is not yet upstream"
        return None

    def _keep(
        self,
        entry: dict[str, str],
        targets: list[str],
        records: list[state.Record],
        *,
        ignore_paths: set[str] | None = None,
    ) -> str | None:
        path, branch = entry["path"], entry.get("branch", "")
        if self._invoked_from == path or self._invoked_from.startswith(path + "/"):
            return "the collector is running inside this worktree"
        if not (self._dir_collected(path) or self._branch_collected(branch)):
            return "not a collected worktree: neither [gc] dirs nor [gc] branches names it"
        if branch in self._settings.promoted:
            return f"it has {branch} checked out"
        is_integration = branch.startswith("integrate/")
        if is_integration:
            blocker = self._integration_blocker(path, branch, records, upstream(targets))
            if blocker:
                return f"it has {branch} checked out ({blocker})"
        ignored = ignore_paths or set()
        inside = next(
            (w["path"] for w in worktree_list(self._root)
             if w["path"] not in ignored and w["path"].startswith(path + "/")),
            None,
        )
        if inside:
            return f"it holds the worktree {inside}"
        if any(os.path.realpath(r.get("worktree") or "/") == path or r.get("branch") == branch for r in records):
            return "a lane record that is not done owns it"
        lock = entry.get("locked")
        if lock is not None and not lock.startswith("claude agent"):
            return f"locked: {lock}"
        holder = re.search(r"\(pid (\d+)\)", lock or "")
        if holder and _alive(int(holder[1])):
            return f"locked by a live claude agent (pid {holder[1]})"
        listed = entry.get("listed", path)
        if not os.path.isdir(path) or os.path.islink(listed) or os.path.islink(path):
            return "missing or symbolic-link worktree"
        if Path(path, ".keep").exists():
            return ".keep: " + Path(path, ".keep").read_text(errors="replace").strip()[:120]
        min_idle = INTEGRATE_IDLE_SECONDS if is_integration else IDLE_SECONDS
        activity = _last_activity(path)
        if time.time() - activity < min_idle:
            window = f"{min_idle // _SECONDS_PER_DAY} d" if is_integration else f"{min_idle // 3600} h"
            return f"active {(time.time() - activity) / 3600:.1f} h ago (under {window})"
        session = is_integration or not (
            any(fnmatch.fnmatchcase(os.path.basename(path), p) for p in AGENT_DIRS)
            or any(fnmatch.fnmatchcase(branch, p) for p in AGENT_BRANCHES)
        )
        if session:
            if not any(git_ok(path, "merge-base", "--is-ancestor", "HEAD", t) for t in upstream(targets)):
                return f"HEAD is not merged into {' or '.join(f'origin/{b}' for b in self._settings.promoted)}"
        elif not any(git_ok(path, "merge-base", "--is-ancestor", "HEAD", t) for t in targets):
            return "HEAD is not merged"
        if git(path, "--no-optional-locks", "status", "--porcelain"):
            return "uncommitted or untracked changes"
        if session and (is_integration or not self._settings.gc_collect_uncommitted_sessions) and not _own_work(path):
            return ("no commit of its own: the session may still be open "
                    "([gc] collect_uncommitted_sessions = true collects it)")
        if session:
            held = self._ignored(path)
            if held:
                return f"ignored files: {', '.join(held[:3])}{' ...' if len(held) > 3 else ''} (not [gc] disposable)"
        nested = _nested_repository(path)
        if nested:
            return f"it holds a Git repository at {nested}"
        t3_thread = inspect_t3_multi_repo_thread(listed)
        if t3_thread is None and listed != path:
            t3_thread = inspect_t3_multi_repo_thread(path)
        if t3_thread is not None:
            sib_reason = t3_thread_sibling_refusal(
                t3_thread,
                idle_seconds=IDLE_SECONDS,
                is_dead_lock=_dead_agent_lock,
            )
            if sib_reason:
                return sib_reason
        if self._spawnfather is None:
            return f"{lifetimes.INSTALL_HINT}; worktree use is unknown"
        if is_integration and not self._spawnfather.supports_reap("allow-integration"):
            return f"{lifetimes.INSTALL_HINT}; older Spawnfather refuses integrate/* worktrees"
        if t3_thread is not None and not self._spawnfather.supports_reap("t3-thread-guard"):
            return f"{lifetimes.INSTALL_HINT}; older Spawnfather lacks the multi-repo T3 thread process guard"
        if branch and not self._branch_collected(branch) and not self._spawnfather.supports_reap("keep-branch"):
            return f"{lifetimes.INSTALL_HINT}; older Spawnfather would delete branch {branch}"
        return None

    def _ignored(self, path: str) -> list[str]:
        """The ignored paths in the worktree that no [gc] disposable pattern names a component of."""
        found = git(path, "--no-optional-locks", "status", "--porcelain", "--ignored=matching")
        return [line[3:] for line in found.splitlines() if line.startswith("!! ")
                and not any(fnmatch.fnmatchcase(part, p) for part in line[3:].rstrip("/").split("/")
                            for p in self._settings.gc_disposable)]

    def _dir_collected(self, path: str) -> bool:
        """A pattern without '/' matches the directory's basename; one starting with '~/' or '/' expands '~',
        resolves its static prefix via realpath and matches `path`; a relative pattern with '/' matches the path
        relative to the main checkout only when inside it."""
        main_real = os.path.realpath(self._root)
        relative = os.path.relpath(path, main_real)
        patterns = self._settings.gc_dirs
        default_cfg = config.Config()
        if self._settings.gc_dirs == default_cfg.gc_dirs and t3_multi_repo_thread_dir(path) is not None:
            return True
        if self._settings.worktrees_root != default_cfg.worktrees_root and patterns == default_cfg.gc_dirs:
            patterns = (*patterns, f"{self._settings.worktrees_root.rstrip('/')}/*")
        for pattern in patterns:
            if "/" not in pattern:
                if fnmatch.fnmatchcase(os.path.basename(path), pattern):
                    return True
            elif pattern.startswith(("~/", "/")):
                if _match_absolute_pattern(path, pattern):
                    return True
            elif relative != ".." and not relative.startswith("../") and fnmatch.fnmatchcase(relative, pattern):
                return True
        return False

    def _branch_collected(self, branch: str) -> bool:
        if not branch or branch in self._settings.promoted or branch.startswith("integrate/"):
            return False
        return any(fnmatch.fnmatchcase(branch, p) for p in self._settings.gc_branches)

    def _remove(self, entry: dict[str, str], targets: list[str], dry_run: bool, result: Result) -> None:
        """Spawnfather's guarded removal (or its dry run) of one candidate _keep let through; what it keeps is kept,
        with its reason."""
        path = entry["path"]
        assert self._spawnfather is not None and self._proof is not None
        size = worktrees.size(path)
        branch = entry.get("branch")
        proof = self._proof
        if branch and branch.startswith("integrate/"):
            proof = lifetimes.Evidence(
                bases=tuple(upstream(targets)),
                disposable=self._settings.gc_disposable,
                stop_inside=lifetimes.stop_inside(self._settings),
                keep_branch=True,
                allow_integration=True,
            )
        watch_branch = bool(
            branch
            and not dry_run
            and not proof.keep_branch
            and self._branch_collected(branch)
            and git_ok(self._root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
        )
        reaped = self._spawnfather.remove_worktree(path, proof, dry_run=dry_run, reason="lanefather gc")
        if reaped.kept:
            raise Kept("; ".join(k.removeprefix(f"{path}: ").removeprefix("kept: ") for k in reaped.kept))
        left = reaped.stopped
        result.removed.append({"kind": "worktree", "path": path, "branch": branch, "bytes": size,
                               "stopped": left})
        result.freed += size
        if watch_branch and branch and not git_ok(
            self._root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"
        ):
            result.removed.append({"kind": "branch", "path": branch})


def _unlocked_prunable(entry: dict[str, str]) -> bool:
    """Whether a git worktree entry is prunable, unlocked, and absent on disk (never a symlink)."""
    listed = entry.get("listed", entry["path"])
    return (
        bool(entry.get("prunable"))
        and not entry.get("locked")
        and not os.path.lexists(listed)
        and not os.path.lexists(entry["path"])
    )


def upstream(targets: list[str]) -> list[str]:
    """The targets that are origin's: work merged only into a local integrate/* branch is not yet upstream."""
    return [t for t in targets if t.startswith("refs/remotes/")]


def _match_absolute_pattern(path: str, pattern: str) -> bool:
    expanded = os.path.expanduser(pattern)
    parts = Path(expanded).parts
    static_parts: list[str] = []
    glob_parts: list[str] = []
    for index, part in enumerate(parts):
        if any(ch in part for ch in "*?["):
            glob_parts = list(parts[index:])
            break
        static_parts.append(part)
    resolved_prefix = os.path.realpath(os.path.join(*static_parts)) if static_parts else ""
    resolved_pattern = os.path.join(resolved_prefix, *glob_parts) if glob_parts else resolved_prefix
    return fnmatch.fnmatchcase(path, resolved_pattern)


def _record_scratch_reals(records: list[state.Record]) -> set[str]:
    found: set[str] = set()
    for record in records:
        for path in lifetimes.record_scratch_paths(record):
            with contextlib.suppress(OSError):
                found.add(os.path.realpath(path))
    return found


def _promote_record_timestamp(raw: dict[str, Any], fallback_mtime: float) -> float:
    for key in ("updated", "started"):
        val = raw.get(key)
        if isinstance(val, str) and val:
            try:
                parsed = datetime.datetime.fromisoformat(val)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=datetime.UTC)
                return parsed.timestamp()
            except ValueError:
                continue
    return fallback_mtime


def _lock_held(lock_path: Path) -> bool:
    """Whether another process currently holds an exclusive flock on `lock_path` (without creating it)."""
    if not lock_path.is_file() or lock_path.is_symlink():
        return False
    try:
        with open(lock_path, "r+") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(handle, fcntl.LOCK_UN)
            return False
    except OSError:
        return False


def _is_promote_or_perf_log(name: str) -> bool:
    return name.startswith(("promote-", "perf-"))


def _active_review_log_reals(store: state.Store, live_ids: set[str]) -> set[str]:
    """Resolved paths of logs referenced by any currently running review receipt or batch review covering `live_ids`."""
    found: set[str] = set()
    for rev in review_record.ReviewRecord.all(store):
        data = rev.raw
        if not isinstance(data, dict):
            continue
        raw_lanes: Any = data.get("lanes")
        covers_live = isinstance(raw_lanes, list) and any(
            isinstance(lid, str) and lid in live_ids for lid in cast(list[Any], raw_lanes)
        )
        pid: Any = data.get("pid")
        primary_running = (
            data.get("status") == "running"
            and isinstance(pid, int)
            and not isinstance(pid, bool)
            and review_record.alive(pid)
        )
        if primary_running or covers_live:
            log_val = data.get("log")
            if isinstance(log_val, str) and log_val:
                with contextlib.suppress(OSError):
                    found.add(os.path.realpath(log_val))
        raw_delta: Any = data.get("delta")
        if isinstance(raw_delta, dict):
            delta = cast(dict[str, Any], raw_delta)
            dpid: Any = delta.get("pid")
            delta_running = (
                delta.get("status") == "running"
                and isinstance(dpid, int)
                and not isinstance(dpid, bool)
                and review_record.alive(dpid)
            )
            if delta_running or covers_live:
                dlog = delta.get("log")
                if isinstance(dlog, str) and dlog:
                    with contextlib.suppress(OSError):
                        found.add(os.path.realpath(dlog))
    return found


def _dir_mtime(path: Path, default: float) -> float:
    newest = default
    stack: list[Path] = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        st = entry.stat(follow_symlinks=False)
                        newest = max(newest, st.st_mtime)
                        if not entry.is_symlink() and entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue
    return newest


def _log_belongs_to_live_lane(name: str, is_dir: bool, live_ids: set[str]) -> bool:
    """Whether a file or kept-run directory in `<state>/logs/` belongs to a lane in `live_ids`."""
    if not live_ids:
        return False
    if not is_dir:
        match = _LOG_FILE.fullmatch(name)
        if not match:
            return False
        label = match["label"]
        if label.startswith("post-merge-"):
            return label.removeprefix("post-merge-") in live_ids
        if label.startswith("recheck-"):
            return label.removeprefix("recheck-") in live_ids
        if label.startswith("review-"):
            rest = label.removeprefix("review-")
            if rest.startswith(AUDIT_LABEL_PREFIX):
                rest = rest.removeprefix(AUDIT_LABEL_PREFIX)
            return rest in live_ids or (
                rest.endswith(DELTA_LABEL_SUFFIX) and rest.removesuffix(DELTA_LABEL_SUFFIX) in live_ids
            )
        if label.startswith("lane-"):
            rest = label.removeprefix("lane-")
            return (
                rest in live_ids
                or (rest.endswith("-alone") and rest.removesuffix("-alone") in live_ids)
                or (rest.endswith("-base") and rest.removesuffix("-base") in live_ids)
                or any(rest.startswith(f"{lid}-base-") for lid in live_ids)
            )
        return False
    if name.startswith("lane-"):
        rest = name.removeprefix("lane-")
        return rest in live_ids or any(rest.startswith(f"{lid}-base-") for lid in live_ids)
    for prefix in ("post-merge-", "recheck-", "review-"):
        if name.startswith(prefix):
            rest = name.removeprefix(prefix)
            return rest in live_ids or any(rest.startswith(f"{lid}-") for lid in live_ids)
    return False


def _own_work(path: str) -> bool:
    """Whether the worktree's HEAD reflog records a commit, merge or rebase made in it; without a reflog, no."""
    found = subprocess.run(["git", "-C", path, "reflog", "show", "--format=%gs", "HEAD", "--"],
                           capture_output=True, text=True)
    return found.returncode == 0 and any(line.startswith(OWN_WORK) for line in found.stdout.splitlines())


def _nested_repository(path: str) -> str | None:
    """The first Git repository or worktree (a .git file or directory) below the worktree's top, ignored
    directories included: removing the worktree would delete it."""
    return nested_repository(path)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _dead_agent_lock(lock: str) -> bool:
    if not lock.startswith("claude agent"):
        return False
    holder = re.search(r"\(pid (\d+)\)", lock)
    return holder is not None and not _alive(int(holder[1]))


def _last_activity(path: str) -> float:
    try:
        gitdir = git(path, "rev-parse", "--absolute-git-dir")
    except LaneError:
        gitdir = ""
    return worktree_activity(path, gitdir=gitdir)


def _is_review_running(store: state.Store, lane_id: str, record: state.Record | None = None) -> bool:
    """True when `lane_id` has a live primary or delta review process."""
    raw = receipts.read(store, lane_id, "review", record=record)
    if not isinstance(raw, dict):
        return False
    if review_record.receipt_phase(raw) is review_record.ReceiptPhase.RUNNING:
        return True
    raw_delta: Any = raw.get("delta")
    if isinstance(raw_delta, dict):
        return review_record.receipt_phase(cast(dict[str, Any], raw_delta)) is review_record.ReceiptPhase.RUNNING
    return False


def _stale_kept_summary(kept: list[dict[str, Any]]) -> str | None:
    """One-line summary for worktrees kept longer than 14 days, or None when none exist (fathers#311)."""
    stale = [
        item for item in kept
        if isinstance(item.get("age_seconds"), int) and item["age_seconds"] > STALE_KEPT_AGE_SECONDS
    ]
    if not stale:
        return None
    total_bytes = sum(int(item["bytes"]) for item in stale if isinstance(item.get("bytes"), int))
    counts: dict[str, int] = {}
    for item in stale:
        code = str(item.get("code") or "other")
        counts[code] = counts.get(code, 0) + 1
    breakdown = ", ".join(
        f"{count} {code}" for code, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    )
    noun = "worktree" if len(stale) == 1 else "worktrees"
    return f"{len(stale)} {noun} kept over 14 days, {total_bytes / 1e9:.1f} GB: {breakdown}"


def collect(args: Any, store: state.Store) -> int:
    result = Project(os.getcwd(), store.project).run(args.dry_run)
    if args.json:
        print(json.dumps(result.as_dict()))
    else:
        for item in result.removed:
            if item["kind"] == "lane":
                print(f"{'would drop' if args.dry_run else 'dropped'} lane {item['path']}: its branch and worktree "
                      "are gone")
                continue
            print(f"{'would remove' if args.dry_run else 'removed'} {item['kind']} {item['path']}")
        for item in result.kept:
            print(f"keep {item['path']}: {item['reason']}")
        summary = _stale_kept_summary(result.kept)
        if summary is not None:
            print(summary)
        for error in result.errors:
            print(f"error: {error}")
    return 0
