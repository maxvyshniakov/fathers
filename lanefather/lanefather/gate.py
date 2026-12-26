"""The batch gate, verified-tree stamps, and the perf suite."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any

from fathers_common.worktrees import prune_worktree_admin_for_paths

from . import config, journal, slots, stamp, state, verify
from .errors import LaneError
from .gitops import common_dir, git


def promote_lock_message(store: state.Store) -> str:
    return f"lane: waiting for another promote's gate worktree (lock {store.directory / '.promote.lock'})"


def stamped_trees(common: str, project: config.Config = config.DEFAULT) -> set[str]:
    return stamp.stamped_trees(common, stamp_file=project.stamp_file)


def verified(cwd: str, common: str, sha: str, project: config.Config = config.DEFAULT) -> bool:
    if project.stamp_tool in ("", stamp.BUILTIN):
        return stamp.check_tree(
            cwd, common, sha, stamp_file=project.stamp_file, md_source=project.md_source
        ).verified
    if git(cwd, "rev-parse", sha + "^{tree}") in stamped_trees(common, project):
        return True
    top = git(cwd, "rev-parse", "--show-toplevel")
    script = Path(top) / project.stamp_tool
    if not (Path(top) / project.pre_push_hook).is_file() or not script.is_file():
        return False
    return subprocess.run([str(script), "check", sha], cwd=top, capture_output=True).returncode == 0


def verified_why(store: state.Store, cwd: str, sha: str) -> str:
    tree = git(cwd, "rev-parse", sha + "^{tree}")
    if store.project.stamp_tool in ("", stamp.BUILTIN):
        checked = stamp.check_tree(
            cwd, common_dir(cwd), sha, stamp_file=store.project.stamp_file, md_source=store.project.md_source
        )
        if checked.verified and checked.match == "md-only" and checked.matched_tree is not None:
            return f"tree {tree[:10]} matches stamped tree {checked.matched_tree[:10]} (.md-only)"
    return f"tree {tree[:10]} is stamped"


def gate_worktree(store: state.Store, common: str, sha: str) -> Path:
    """Create or reset a clean detached worktree for `sha` under `<state>/worktrees/gate-<sha>-<pid>`."""
    wt = store.release_worktrees_dir / f"gate-{sha[:10]}-{os.getpid()}"
    wt.parent.mkdir(parents=True, exist_ok=True)
    main = Path(common).parent if Path(common).name == ".git" else Path(common)
    if wt.exists():
        subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=main, capture_output=True)
        shutil.rmtree(wt, ignore_errors=True)
        prune_worktree_admin_for_paths(common, wt)
    added = subprocess.run(
        ["git", "worktree", "add", "--quiet", "--detach", str(wt), sha],
        cwd=main,
        capture_output=True,
        text=True,
    )
    if added.returncode != 0:
        raise LaneError(f"gate worktree failed for {sha[:10]}: {added.stderr.strip()}")
    return wt


def temp_worktree(common: str, sha: str, *, prefix: str = "lanefather-step-") -> Path:
    """Create a unique temporary detached worktree for `sha` without touching `<state>/worktrees/gate`."""
    wt = Path(tempfile.mkdtemp(prefix=prefix))
    main = Path(common).parent if Path(common).name == ".git" else Path(common)
    added = subprocess.run(
        ["git", "worktree", "add", "--quiet", "--detach", str(wt), sha],
        cwd=main,
        capture_output=True,
        text=True,
    )
    if added.returncode != 0:
        shutil.rmtree(wt, ignore_errors=True)
        raise LaneError(f"worktree failed for {sha[:10]}: {added.stderr.strip()}")
    return wt


def remove_gate_worktree(common: str, wt: Path) -> None:
    main = Path(common).parent if Path(common).name == ".git" else Path(common)
    subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=main, capture_output=True)
    shutil.rmtree(wt, ignore_errors=True)
    prune_worktree_admin_for_paths(common, wt)


def bisect_list(
    cwd: str,
    common: str,
    sha: str,
    depth: int = 500,
    *,
    project: config.Config = config.DEFAULT,
) -> tuple[str | None, list[tuple[str, str]], list[tuple[str, str]]]:
    stamped = stamped_trees(common, project)
    green: str | None = None
    merges: list[tuple[str, str]] = []
    direct: list[tuple[str, str]] = []
    for row in git(cwd, "log", "--first-parent", f"-n{depth}", "--format=%H %T %P%x1f%s", sha).splitlines():
        head, _, subject = row.partition("\x1f")
        commit, tree, *parents = head.split()
        if tree in stamped:
            green = commit
            break
        (merges if len(parents) > 1 else direct).append((commit, subject))
    return green, merges[::-1], direct[::-1]


def run_batch_gate(store: state.Store, cwd: str, common: str, sha: str, jobs: int | None) -> None:
    wt = gate_worktree(store, common, sha)
    label = f"promote-{sha[:10]}"
    job_count = jobs or store.project.check_slots or 2
    slots.warn_outer_lease("promote", job_count, prog=store.prog)
    try:
        tree_cfg = verify.checkout_config(wt, store.project)
        if not tree_cfg.uses_builtin_verify and not tree_cfg.verify_explicit and not (wt / tree_cfg.verify).is_file():
            tree = git(cwd, "rev-parse", sha + "^{tree}")
            stamp.add(common, tree, sha, stamp_file=store.project.stamp_file)
            print(f"lane: no verifier configured in {sha[:10]}; stamped tree {tree[:10]}")
            return
        outcome = verify.run_verify(
            wt,
            label=label,
            phase="gate",
            store=store,
            jobs=job_count,
            meta={"sha": sha[:10]},
            banner=f"lane: batch gate on {sha[:10]} in {wt} with {job_count} jobs (log {{log}})",
        )
    finally:
        remove_gate_worktree(common, wt)

    stamped = bool(outcome.stamp["stamped"]) or verified(cwd, common, sha, store.project)
    green = outcome.exit == 0 and stamped and not outcome.blocked_checks and not outcome.report_errors
    journal.ledger(
        f"promote-gate {sha} {'green' if green else 'red'} jobs={job_count} seconds={outcome.seconds:.0f}"
        f"{' stamped' if green else ''}",
        kind="gate.finished",
        level="info" if green else "error",
        subject={"type": "commit", "id": sha},
        details={
            "status": "green" if green else "red",
            "jobs": job_count,
            "seconds": round(outcome.seconds, 2),
            "stamped": bool(green),
            "failed_checks": outcome.failed_checks,
            "log": str(outcome.log),
        },
        store=store,
    )
    if green:
        print(f"lane: batch gate green in {outcome.seconds:.0f} s; verified tree stamped")
        return
    failed = ", ".join(outcome.failed_checks) or "(see the log)"
    blocked = f"; blocked checks: {', '.join(outcome.blocked_checks)}" if outcome.blocked_checks else ""
    malformed = f"; malformed report: {'; '.join(outcome.report_errors)}" if outcome.report_errors else ""
    print(
        f"lane: batch gate red on {sha[:10]} after {outcome.seconds:.0f} s; "
        f"failed checks: {failed}{blocked}{malformed}  {outcome.log}"
    )
    raise LaneError(f"promote refused: the batch gate did not stamp {sha[:10]}; nothing moved")


def batch_gate(store: state.Store, cwd: str, common: str, sha: str, jobs: int | None) -> None:
    lock_name = f"promote-{sha[:10]}"
    waiting = f"lane: waiting for another promote of {sha[:10]} (lock {store.directory / f'.{lock_name}.lock'})"
    with store.locked(lock_name, waiting):
        if verified(cwd, common, sha, store.project):
            print(f"lane: {sha[:10]}'s tree was verified while this promote waited; no batch gate needed")
            return
        run_batch_gate(store, cwd, common, sha, jobs)


def main_base(cwd: str, remote: str = "origin", *, project: config.Config = config.DEFAULT) -> str | None:
    branch = project.promoted[-1]
    return (
        git(cwd, "rev-parse", "--verify", "--quiet", f"refs/remotes/{remote}/{branch}^{{commit}}", check=False)
        or git(cwd, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}", check=False)
        or None
    )


def _has_perf_suite(project: config.Config) -> bool:
    if project.uses_builtin_verify:
        return any(step.suite == "perf" for step in project.check_steps)
    return False


def perf_suite(
    store: state.Store, cwd: str, common: str, sha: str, ship: bool, remote: str = "origin"
) -> dict[str, Any] | None:
    if not _has_perf_suite(store.project):
        print(f"lane: {sha[:10]} has no perf suite configured; nothing to measure")
        return None
    tree = git(cwd, "rev-parse", sha + "^{tree}")
    with store.locked("promote", promote_lock_message(store)):
        tmp = Path(tempfile.mkdtemp(prefix="lanefather-perf-"))
        main = Path(common).parent if Path(common).name == ".git" else Path(common)
        try:
            added = subprocess.run(
                ["git", "worktree", "add", "--quiet", "--detach", str(tmp), sha],
                cwd=main, capture_output=True, text=True,
            )
            if added.returncode != 0:
                raise LaneError(f"perf worktree failed for {sha[:10]}: {added.stderr.strip()}")
            outcome = verify.run_verify(
                tmp,
                label=f"perf-{sha[:10]}",
                phase="perf",
                store=store,
                jobs=1,
                suites=["perf"],
                meta={"sha": sha[:10]},
                banner=f"lane: perf suite on {sha[:10]} in {tmp} (log {{log}})",
            )
        finally:
            remove_gate_worktree(common, tmp)
    perf_status = "red" if outcome.exit or outcome.blocked_checks or outcome.report_errors else "green"
    result: dict[str, Any] = {
        "v": 1,
        "sha": sha,
        "tree": tree,
        "status": perf_status,
        "exit": outcome.exit,
        "seconds": round(outcome.seconds, 2),
        "failed_checks": outcome.failed_checks,
        "log": str(outcome.log),
    }
    journal.ledger(
        f"perf {sha} {perf_status} seconds={outcome.seconds:.0f}",
        kind="perf.finished",
        level="info" if perf_status == "green" else "error",
        subject={"type": "commit", "id": sha},
        details=result,
        store=store,
    )
    if perf_status == "green":
        print(f"lane: perf suite green in {outcome.seconds:.0f} s on {sha[:10]}")
        return result
    prefix = "promote --ship refused" if ship else "perf"
    raise LaneError(f"{prefix}: the perf suite is red on {sha[:10]}; nothing moved")


def perf(args: Any, store: state.Store) -> int:
    cwd = os.getcwd()
    sha = git(cwd, "rev-parse", "--verify", "--quiet", args.sha + "^{commit}", check=False)
    if not sha:
        raise LaneError(f"perf refused: {args.sha} is not a commit here")
    perf_suite(store, cwd, common_dir(cwd), sha, ship=False, remote=args.remote)
    return 0
