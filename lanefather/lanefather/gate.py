"""The batch gate, verified-tree stamps, and the perf suite."""
from __future__ import annotations

from collections.abc import Sequence
import fcntl
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any

from fathers_common.worktrees import prune_worktree_admin_entries, prune_worktree_admin_for_paths

from . import builtin_verify, config, hooks, journal, slots, stamp, state, verify
from .errors import LaneError
from .gitops import common_dir, git

GATE_MIN_SLOTS, GATE_MAX_SLOTS = 2, 4
_HEX_OID_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_GATE_WORKTREE_RE = re.compile(r"^gate-[0-9a-f]{7,40}-(\d+)$")


def _short_oid(sha: str) -> str:
    if not _HEX_OID_RE.fullmatch(sha):
        raise LaneError(f"invalid commit sha: {sha!r}")
    return sha[:10].lower()


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _hold(wt: Path) -> int:
    """A lock on the folder of a gate worktree, for its verifier to inherit: it outlives a gate that is killed."""
    held = os.open(wt, os.O_RDONLY)
    fcntl.flock(held, fcntl.LOCK_EX)
    return held


def _is_left_over(wt: str | Path) -> bool:
    """Whether nobody uses a gate worktree: its gate is dead, and so is the verifier that gate started."""
    match = _GATE_WORKTREE_RE.fullmatch(os.path.basename(wt))
    if match is None or pid_alive(int(match.group(1))):
        return False
    try:
        folder = os.open(wt, os.O_RDONLY)
    except OSError:
        return True
    try:
        fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    finally:
        os.close(folder)
    return True


def _sweep_stale_gate_worktrees(store: state.Store, common: str) -> None:
    """Remove leftover `gate-<sha>-<pid>` worktrees that neither their gate nor its verifier uses any more."""
    root = store.release_worktrees_dir
    if root.is_dir() and not root.is_symlink():
        try:
            entries = list(root.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            if not entry.is_symlink() and _is_left_over(entry):
                remove_gate_worktree(common, entry)

    root_resolved = os.path.realpath(root)

    def _is_dead_gate_admin(_admin_name: str, wt_path: str) -> bool:
        return os.path.realpath(os.path.dirname(wt_path)) == root_resolved and _is_left_over(wt_path)

    prune_worktree_admin_entries(common, _is_dead_gate_admin)


def stamped_trees(common: str, project: config.Config = config.DEFAULT) -> set[str]:
    return stamp.stamped_trees(common, stamp_file=project.stamp_file)


def commit_config(cwd: str, sha: str, project: config.Config) -> config.Config:
    """`.lanefather.toml` as `sha` commits it, or `project` when it has none."""
    # Git lists a tree from the folder it runs in: read the commit's config from the top.
    top = git(cwd, "rev-parse", "--show-toplevel", check=False) or cwd
    return hooks.commit_config(Path(top), sha, project, os.environ)


def find_stamp(cwd: str, common: str, sha: str, project: config.Config, *, full: bool) -> stamp.CheckResult:
    """The stamp that spares `sha` a gate. `full` is the rule of the released branches: a full run on this platform.
    The first promoted branch also takes a full run from elsewhere, or a short gate while the commit has one."""
    found = stamp.check_tree(cwd, common, sha, stamp_file=project.stamp_file, md_source=project.md_source,
                             platform=stamp.PLATFORM if full else None)
    if full or found.verified:
        return found
    short = stamp.check_tree(cwd, common, sha, stamp_file=config.FAST_STAMP_FILE, md_source=project.md_source)
    return short if short.verified and commit_config(cwd, sha, project).check_fast else found


def verified(
    cwd: str, common: str, sha: str, project: config.Config = config.DEFAULT, *, full: bool = True
) -> bool:
    """Whether `sha` needs no gate, by the rule of `find_stamp`."""
    if project.stamp_tool in ("", stamp.BUILTIN):
        return find_stamp(cwd, common, sha, project, full=full).verified
    tree = git(cwd, "rev-parse", sha + "^{tree}")
    made_on = {entry.platform for entry in stamp.read_entries(common, stamp_file=project.stamp_file)
               if entry.tree == tree}
    if made_on:  # only a stamp from elsewhere is no answer to `full`, and the tool may not tell it apart
        return not full or not made_on.isdisjoint({None, stamp.PLATFORM})
    top = git(cwd, "rev-parse", "--show-toplevel")
    script = Path(top) / project.stamp_tool
    if not (Path(top) / project.pre_push_hook).is_file() or not script.is_file():
        return False
    return subprocess.run([str(script), "check", sha], cwd=top, capture_output=True).returncode == 0


def verified_why(cwd: str, sha: str, project: config.Config, *, full: bool = True) -> str:
    tree = git(cwd, "rev-parse", sha + "^{tree}")
    if project.stamp_tool in ("", stamp.BUILTIN):
        checked = find_stamp(cwd, common_dir(cwd), sha, project, full=full)
        if checked.ledger is not None and checked.ledger.name == config.FAST_STAMP_FILE:
            return f"tree {tree[:10]} passed the short gate"
        if checked.verified and checked.match == "md-only" and checked.matched_tree is not None:
            return f"tree {tree[:10]} matches stamped tree {checked.matched_tree[:10]} (.md-only)"
    return f"tree {tree[:10]} is stamped"


def gate_worktree(store: state.Store, common: str, sha: str) -> Path:
    """Create or reset a clean detached worktree for `sha` under `<state>/worktrees/gate-<sha>-<pid>`."""
    short = _short_oid(sha)
    _sweep_stale_gate_worktrees(store, common)
    wt = store.release_worktrees_dir / f"gate-{short}-{os.getpid()}"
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
        raise LaneError(f"gate worktree failed for {short}: {added.stderr.strip()}")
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


def last_full_green(
    cwd: str, common: str, sha: str, project: config.Config, known: str | None = None, *, depth: int = 500,
) -> str | None:
    """The newest commit of `sha`'s first-parent line that `find_stamp(full=True)` would take by a stamp on that line,
    or by `known`, a commit that was green although the ledger may not hold its stamp any more."""
    stamped = stamp.stamped_trees(common, stamp_file=project.stamp_file, platform=stamp.PLATFORM)
    newer: list[str] = []
    for row in git(cwd, "log", "--first-parent", f"-n{depth}", "--format=%H %T", sha).splitlines():
        commit, tree = row.split()
        if commit != known and tree not in stamped:
            newer.append(commit)
            continue
        green = commit
        for later in reversed(newer):
            paths = git(cwd, "diff-tree", "-r", "--name-only", "-z", commit, later).split("\0")
            if not all(stamp.is_md_path(path, project.md_source) for path in paths if path):
                break
            green = later
        return green
    return None


def fewest_slots(project: config.Config) -> int:
    """The fewest slots a batch gate or a full run asks for: 2, or 1 when `[checks] slots` is 1, and never fewer than
    the highest `[checks.min_slots]`."""
    return max(min(GATE_MIN_SLOTS, project.check_slots or GATE_MIN_SLOTS), project.min_slots_floor)


def gate_slots(project: config.Config, pinned: int | None, total: int | None) -> tuple[int, int]:
    """The fewest and the most slots a batch gate leases: `pinned` (`--slots`) exactly, else from `fewest_slots`
    to `[checks] slots` or 4, so that it starts beside a neighbour and takes an idle machine. A fixed count without
    Slotfather's `slot-range`. Never more than the machine's `total`, when it is known (fathers#334)."""
    if pinned:
        return pinned, pinned
    if slots.supports_range():
        most = max(project.check_slots or GATE_MAX_SLOTS, project.min_slots_floor)
        least = fewest_slots(project)
    else:
        least = most = project.pre_push_slots
    return (least, most) if total is None else (min(least, total), min(most, total))


def whole_machine_line(project: config.Config, total: int | None) -> str | None:
    """What `promote` says of a `[checks.min_slots]` floor that takes every slot of a machine with more than two."""
    if total is None or total <= 2 or project.min_slots_floor < total:
        return None
    pattern, floor = max(project.min_slots, key=lambda item: item[1])
    return (f'lane: [checks.min_slots] "{pattern}" = {floor} takes all {total} slots of this machine: '
            "the batch gate starts only when nothing else holds one")


def run_batch_gate(
    store: state.Store, cwd: str, common: str, sha: str, jobs: int | None, *, full: bool = True,
    background: bool = False, again: Sequence[str] = (), extra_args: Sequence[str] = (),
    pass_fds: Sequence[int] = (),
) -> verify.Outcome | None:
    """Verify `sha` in a clean worktree and stamp its tree: with everything, or unless `full` with the commit's own
    `[checks] fast`, when it has one. The outcome, or None for a commit without a verifier; red raises.

    In the `background` it queues behind everything else for the fewest slots and yields them, and returns a red
    outcome too. `again` reruns only those checks, which stamps nothing."""
    short = _short_oid(sha)
    # Each with a log of its own, which is named by the second: a ship and a rerun may start in the same one.
    label = f"{'full-rerun' if again else 'full-run' if background else 'promote'}-{short}"
    with verify.exit_on_signal():
        wt = gate_worktree(store, common, sha)
        held = _hold(wt)
        try:
            tree_cfg = verify.checkout_config(wt, store.project)
            if not tree_cfg.uses_builtin_verify and not tree_cfg.verify_explicit and not tree_cfg.check_fast \
                    and not (wt / tree_cfg.verify).is_file():
                tree = git(cwd, "rev-parse", sha + "^{tree}")
                stamp.add(common, tree, sha, stamp_file=tree_cfg.stamp_file)
                print(f"lane: no verifier configured in {short}; stamped tree {tree[:10]}")
                return None
            fast = not full and bool(tree_cfg.check_fast)
            name = "rerun" if again else "full run" if background else "short gate" if fast else "batch gate"
            total = slots.known_total()
            least, most = gate_slots(tree_cfg, jobs, total)
            if background:
                most = least = min(fewest_slots(tree_cfg), total or least)
            if again and tree_cfg.uses_builtin_verify:
                again = builtin_verify.with_needs(tree_cfg, again)
            whole_machine = whole_machine_line(tree_cfg, total)
            if whole_machine and not jobs and not slots.leased():
                print(whole_machine, flush=True)
            job_range = str(most) if least == most else f"{least}-{most}"
            slots.warn_outer_lease("promote", least, prog=store.prog)
            outcome = verify.run_verify(
                wt,
                label=label,
                phase="gate",
                store=store,
                jobs=most,
                min_jobs=least,
                checks=again,
                fast=fast,
                background=background,
                extra_args=extra_args,
                pass_fds=(*pass_fds, held),
                meta={"sha": short},
                banner=f"lane: {name} on {short} in {wt} with {job_range} jobs (log {{log}})",
            )
        finally:
            remove_gate_worktree(common, wt)
            os.close(held)

    passed = (_passed(outcome, again) if again
              else bool(outcome.stamp["stamped"]) or verified(cwd, common, sha, tree_cfg, full=not fast))
    green = outcome.exit == 0 and passed and not outcome.blocked_checks and not outcome.report_errors
    gate_details: dict[str, Any] = {
        "status": "green" if green else "red",
        "gate": "rerun" if again else "short" if fast else "full",
        "background": background,
        "jobs": outcome.jobs,
        "seconds": round(outcome.seconds, 2),
        "stamped": green and not again,
        "failed_checks": outcome.failed_checks,
        "log": str(outcome.log),
    }
    if outcome.report_summary is not None:
        gate_details["report_summary"] = str(outcome.report_summary)
    journal.ledger(
        f"{'full-run' if background else 'promote-short-gate' if fast else 'promote-gate'}{' rerun' if again else ''} "
        f"{sha} {'green' if green else 'red'} jobs={outcome.jobs} "
        f"seconds={outcome.seconds:.0f}{' stamped' if green and not again else ''}",
        kind="gate.finished",
        level="info" if green else "error",
        subject={"type": "commit", "id": sha},
        details=gate_details,
        store=store,
    )
    if green:
        told = ("no stamp, the first run was red" if again
                else f"{' or '.join(tree_cfg.released)} still needs the full gate" if fast
                else "verified tree stamped")
        print(f"lane: {name} green in {outcome.seconds:.0f} s; {told}", flush=True)
        return outcome
    failed = ", ".join(outcome.failed_checks) or "(see the log)"
    blocked = f"; blocked checks: {', '.join(outcome.blocked_checks)}" if outcome.blocked_checks else ""
    malformed = f"; malformed report: {'; '.join(outcome.report_errors)}" if outcome.report_errors else ""
    print(
        f"lane: {name} red on {sha[:10]} after {outcome.seconds:.0f} s; "
        f"failed checks: {failed}{blocked}{malformed}  {outcome.log}", flush=True
    )
    if background:
        return outcome
    raise LaneError(f"promote refused: the {name} did not stamp {sha[:10]}; nothing moved")


def _passed(outcome: verify.Outcome, names: Sequence[str]) -> bool:
    """Whether the report says that each of `names` ran and passed: a verifier that skipped or reused one has not."""
    rows = verify.parse_report_checks(outcome.report)[0]
    ran = [row for row in rows if row.get("reused") is not True]
    return set(names) <= {row.get("id") for row in ran if row.get("status") == "passed"}


def background_gate(
    store: state.Store, cwd: str, common: str, sha: str, again: Sequence[str] = (), extra_args: Sequence[str] = (),
    *, pass_fds: Sequence[int] = (),
) -> tuple[bool, verify.Outcome | None]:
    """The full run of `sha`, or the rerun of its checks `again`: whether it is green, and the outcome, None when there
    was nothing to run. A promote's full gate of the same commit may go on beside it, as it must not wait for a run that
    everything else goes before; the stamp it leaves spares this one.
    The verifier keeps the locks `pass_fds` until it ends, also when this process is killed."""
    if verified(cwd, common, sha, store.project):
        return True, None
    outcome = run_batch_gate(store, cwd, common, sha, None, background=True, again=again, extra_args=extra_args,
                             pass_fds=pass_fds)
    if outcome is None:
        return True, None
    green = outcome.exit == 0 and not (outcome.failed_checks or outcome.blocked_checks or outcome.report_errors)
    return green and (_passed(outcome, again) if again else verified(cwd, common, sha, store.project)), outcome


def batch_gate(
    store: state.Store, cwd: str, common: str, sha: str, project: config.Config, jobs: int | None, *, full: bool = True
) -> None:
    """`run_batch_gate`, one at a time for a commit, unless another run stamped the tree as `full` asks meanwhile, by
    the rules of `project`, the commit's config."""
    short = _short_oid(sha)
    lock_name = f"promote-{short}"
    waiting = f"lane: waiting for another promote of {short} (lock {store.directory / f'.{lock_name}.lock'})"
    with store.locked(lock_name, waiting):
        if verified(cwd, common, sha, project, full=full):
            print(f"lane: {short}'s tree was verified while this promote waited; no batch gate needed")
            return
        run_batch_gate(store, cwd, common, sha, jobs, full=full)


def main_base(cwd: str, remote: str = "origin", *, project: config.Config = config.DEFAULT) -> str | None:
    branch = project.promoted[-1]
    return (
        git(cwd, "rev-parse", "--verify", "--quiet", f"refs/remotes/{remote}/{branch}^{{commit}}", check=False)
        or git(cwd, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}", check=False)
        or None
    )


def _has_perf_suite(project: config.Config) -> bool:
    if project.uses_builtin_verify:
        return any(step.suite == "perf" for step in project.tree_steps)
    return False


def perf_suite(
    store: state.Store, cwd: str, common: str, sha: str, project: config.Config, ship: bool, remote: str = "origin"
) -> dict[str, Any] | None:
    """Run the perf suite of `sha`, when `project`, the commit's config, has one."""
    short = _short_oid(sha)
    if not _has_perf_suite(project):
        print(f"lane: {short} has no perf suite configured; nothing to measure")
        return None
    tree = git(cwd, "rev-parse", sha + "^{tree}")
    lock_name = f"perf-{short}"
    waiting = f"lane: waiting for another perf run of {short} (lock {store.directory / f'.{lock_name}.lock'})"
    with store.locked(lock_name, waiting), verify.exit_on_signal():
        tmp = Path(tempfile.mkdtemp(prefix="lanefather-perf-"))
        main = Path(common).parent if Path(common).name == ".git" else Path(common)
        try:
            added = subprocess.run(
                ["git", "worktree", "add", "--quiet", "--detach", str(tmp), sha],
                cwd=main, capture_output=True, text=True,
            )
            if added.returncode != 0:
                raise LaneError(f"perf worktree failed for {short}: {added.stderr.strip()}")
            outcome = verify.run_verify(
                tmp,
                label=f"perf-{short}",
                phase="perf",
                store=store,
                jobs=1,
                suites=["perf"],
                meta={"sha": short},
                banner=f"lane: perf suite on {short} in {tmp} (log {{log}})",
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
    if outcome.report_summary is not None:
        result["report_summary"] = str(outcome.report_summary)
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
    project = commit_config(cwd, sha, store.project)
    perf_suite(store, cwd, common_dir(cwd), sha, project, ship=False, remote=args.remote)
    return 0
