"""Promote and sync.

`promote <sha>` checks that the pushed commits name an outcome for each ticket (`[tickets] outcomes`), runs the
commit's `per_push` steps on the commits the remote lacks, runs the batch gate (if `<sha>`'s tree is not stamped;
without `--ship` only the commit's `[checks] fast`, when it has one),
checks the review stamp when `[review] required = true` and that every recorded review finding has a disposition
(unless `--skip-review <reason>` is given), and the UI review stamp when the commit changes `[gate] review_ui_paths`
(unless `--skip-review-ui <reason>` is given), runs the perf suite on `--ship`,
atomically pushes to `origin/dev` (and `origin/main` with `--ship`) under the landing lock, fast-forwards local
promoted branches, and runs configured `[[promote.install]]` / `[[promote.deploy]]` steps. `--ship` of a commit that
`dev` has passed, before the promote or during its gate, moves `main` alone. A push that only the short gate opened is
followed by the full run in the background (`fullrun`), whose red, or five promotes without a result, hold the next one.

`sync` fetches and fast-forwards local promoted branches to the remote under the landing lock; a branch with commits
the remote lacks is refused unless `--drop-local` is passed (which saves a `backup/<branch>-<date>[-N]` branch first).
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
import datetime
from functools import cached_property
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

from . import config, dispositions, fullrun, github, hooks, journal, slots, stamp, state, verify
from .errors import LaneError, LaneUsageError
from .gate import (
    batch_gate,
    commit_config,
    find_stamp,
    main_base,
    perf_suite,
    remove_gate_worktree,
    stamped_trees,
    temp_worktree,
    verified,
    verified_why,
)
from .gitops import (
    ahead_lines,
    commits,
    common_dir,
    git,
    git_ok,
    main_checkout,
    move_branch,
    normalize_tmpdir,
    tracking,
    worktree_list,
)
from .landing import landing

__all__ = [
    "PromoteRun",
    "after_promote",
    "batch_gate",
    "main_base",
    "perf_suite",
    "promote",
    "promote_sha",
    "stamped_trees",
    "step_priority",
    "sync",
    "sync_plan",
    "verified",
    "verified_why",
]


def substitute(text: str, values: dict[str, str]) -> str:
    for key, value in values.items():
        text = text.replace("{" + key + "}", value)
    return text


def step_priority(step: config.Step, project: config.Config = config.DEFAULT) -> tuple[str, str]:
    if step.lease and step.lease.priority:
        return step.lease.priority, f"{config.CONFIG_NAME} [promote] {step.name}"
    return slots.phase_priority("gate", project=project)


def _run_config_step(
    store: state.Store,
    common: str,
    sha: str,
    step: config.Step,
    project: config.Config,
    *,
    host: str = "",
) -> None:
    wt = temp_worktree(common, sha, prefix=f"lanefather-{step.name}-")
    values = {"sha": sha, "short": sha[:10], "host": host, "package": store.project.project}
    argv = [substitute(part, values) for part in step.argv]
    env = normalize_tmpdir(dict(os.environ))
    for dropped in project.install_env_drop:
        env.pop(dropped, None)
    for key, value in step.env:
        env[key] = substitute(value, values)

    if step.lease is not None:
        priority, source = step_priority(step, project)
        meta = {**slots.priority_meta(priority, source), "phase": "promote", "step": step.name, "sha": sha[:10]}
        try:
            argv = slots.wrap(
                step.lease.slots,
                f"promote {step.name} {sha[:10]}",
                argv,
                meta=meta,
                priority=priority,
                ticket=step.lease.ticket,
                required=True,
            )
        except slots.Unavailable as error:
            remove_gate_worktree(common, wt)
            raise LaneError(f"promote step {step.name} refused: {error}") from None

    try:
        proc = subprocess.run(argv, cwd=wt, env=env)
    finally:
        remove_gate_worktree(common, wt)

    journal.ledger(
        f"promote-step {step.name} {sha[:10]} exit={proc.returncode}",
        kind="promote.step",
        level="info" if proc.returncode == 0 else "error",
        subject={"type": "commit", "id": sha},
        details={"step": step.name, "exit": proc.returncode, "host": host or None},
        store=store,
    )
    if proc.returncode != 0:
        raise LaneError(f"promote step {step.name!r} failed (exit {proc.returncode}) on {sha[:10]}")


def has_remote(cwd: str, remote: str) -> bool:
    return git_ok(cwd, "remote", "get-url", remote)


def fetch(cwd: str, remote: str, verb: str) -> None:
    proc = subprocess.run(["git", "fetch", "--prune", remote], cwd=cwd, capture_output=True, text=True)
    if proc.returncode:
        raise LaneError(f"{verb} refused: git fetch {remote} failed: {(proc.stderr or proc.stdout).strip()}")


def backup_name(cwd: str, branch: str) -> str:
    today = datetime.date.today().strftime("%Y%m%d")
    base = f"backup/{branch}-{today}"
    if not git_ok(cwd, "show-ref", "--verify", "--quiet", f"refs/heads/{base}"):
        return base
    index = 2
    while git_ok(cwd, "show-ref", "--verify", "--quiet", f"refs/heads/{base}-{index}"):
        index += 1
    return f"{base}-{index}"


def sync_plan(
    cwd: str,
    args: Any,
    verb: str,
    *,
    project: config.Config = config.DEFAULT,
) -> tuple[list[tuple[str, str | None, str, bool]], list[str]]:
    """Return `(moves, refusals)` where each move is `(branch, local_sha, upstream_sha, reset)`."""
    remote = args.remote
    drop_local = bool(getattr(args, "drop_local", False))
    moves: list[tuple[str, str | None, str, bool]] = []
    refusals: list[str] = []
    for branch in project.promoted:
        local, upstream = tracking(cwd, remote, branch)
        if not upstream:
            continue
        if local == upstream:
            continue
        if local and not git_ok(cwd, "merge-base", "--is-ancestor", local, upstream):
            count = int(git(cwd, "rev-list", "--count", f"{upstream}..{local}", check=False) or 0)
            if not drop_local:
                refusals.append(
                    f"local {branch} is {commits(count)} ahead of {remote}/{branch}; "
                    f"re-run `{project.command} {verb} --drop-local` to reset after saving a backup branch"
                )
                continue
            moves.append((branch, local, upstream, True))
        else:
            moves.append((branch, local, upstream, False))
    return moves, refusals


def sync(args: Any, store: state.Store) -> int:
    """Fetch `args.remote` and fast-forward local promoted branches under the landing lock."""
    cwd = os.getcwd()
    common = common_dir(cwd)
    if not has_remote(cwd, args.remote):
        raise LaneError(f"sync refused: remote {args.remote!r} does not exist")
    fetch(cwd, args.remote, "sync")
    moves, refusals = sync_plan(cwd, args, "sync", project=store.project)
    if refusals:
        raise LaneError("sync refused:\n  " + "\n  ".join(refusals))
    if not moves:
        print(f"lane: local {', '.join(store.project.promoted)} already match {args.remote}")
        return 0
    errors: list[str] = []
    moved: list[str] = []
    backups: list[str] = []
    with landing(common, f"sync {args.remote}", float(args.wait), store=store) as env:
        checked_out = {w["branch"]: w["path"] for w in worktree_list(cwd) if w.get("branch")}
        for branch, local, upstream, reset in moves:
            if reset and local:
                bname = backup_name(cwd, branch)
                git(cwd, "branch", bname, local)
                backups.append(f"{bname} ({local[:10]})")
            err = move_branch(
                main_checkout(common),
                branch,
                local or "",
                upstream,
                env,
                f"lanefather sync {args.remote}/{branch}",
                checked_out=checked_out,
                reset=reset,
            )
            if err:
                errors.append(err)
            else:
                moved.append(f"{branch} -> {upstream[:10]}")
    journal.ledger(
        f"sync {args.remote}: {', '.join(moved) or 'none'}" + (f" errors={len(errors)}" if errors else ""),
        kind="sync.finished",
        level="warn" if errors else "info",
        details={"remote": args.remote, "moved": moved, "backups": backups, "errors": errors, "failed": errors},
        store=store,
    )
    if backups:
        print("lane: saved local commits on " + ", ".join(backups))
    if moved:
        print("lane: synced " + ", ".join(moved))
    if errors:
        raise LaneError("sync could not move:\n  " + "\n  ".join(errors))
    return 0


def after_promote(cwd: str, sha: str, project: config.Config, *, package: str) -> None:
    if not project.after_promote:
        return
    values = {"sha": sha, "short": sha[:10], "package": package}
    argv = [substitute(part, values) for part in project.after_promote]
    proc = subprocess.run(argv, cwd=cwd)
    if proc.returncode != 0:
        raise LaneError(f"promote [promote] after hook exited {proc.returncode}")


@dataclass
class PromoteRun:
    store: state.Store
    cwd: str
    common: str
    sha: str
    remote: str
    ship: bool = False
    no_push: bool = False
    jobs: int | None = None
    wait: float = 30.0
    install: bool = False
    deploy: str | None = None
    skip_review: str | None = None
    skip_review_ui: str | None = None
    force_reason: str | None = None
    as_json: bool = False
    branches: list[str] = field(default_factory=lambda: [])
    pushed: bool = False
    full_run_pid: int | None = None
    moved_local: list[str] = field(default_factory=lambda: [])
    local_errors: list[str] = field(default_factory=lambda: [])
    steps_run: list[str] = field(default_factory=lambda: [])
    rejected_follow_ups: list[dict[str, str]] = field(default_factory=lambda: [])

    @cached_property
    def rules(self) -> config.Config:
        """The config the promoted commit is held to: its own, or the checkout's when that is unreadable, which the
        review gates hold. `store.project` is this checkout: its name, state and ledger commands, no rule."""
        try:
            return _commit_config(self)
        except LaneError:
            return self.store.project


def _target_branches(run: PromoteRun) -> list[str]:
    """The branches this promote moves. A ship leaves out each one that holds the commit on the remote and has moved
    past it, there or here; the last branch stays, and never goes back."""
    cfg = run.rules
    if not run.ship:
        return [cfg.promoted[0]]

    def holds(tip: str | None) -> bool:
        return tip is not None and git_ok(run.cwd, "merge-base", "--is-ancestor", run.sha, tip)

    def passed(branch: str) -> bool:
        local, upstream = tracking(run.cwd, run.remote, branch)
        return holds(upstream) and any(tip != run.sha and holds(tip) for tip in (local, upstream))

    return [branch for branch in cfg.promoted if branch == cfg.promoted[-1] or not passed(branch)]


def _needs_full(run: PromoteRun) -> bool:
    return any(branch in run.rules.released for branch in run.branches)


def _commit_config(run: PromoteRun) -> config.Config:
    """`.lanefather.toml` as `run.sha` commits it, falling back to the checkout's config when absent."""
    return commit_config(run.cwd, run.sha, run.store.project)


def _check_review_stamp(run: PromoteRun) -> None:
    try:
        cfg = _commit_config(run)
    except LaneError as error:
        problem = str(error)
        if not run.skip_review:
            raise LaneError(f"promote refused: {problem}; fix that, or pass `--skip-review <reason>`") from None
        journal.ledger(
            f"promote {run.sha[:10]} skipped review stamp: {run.skip_review}",
            kind="override",
            level="warn",
            subject={"type": "commit", "id": run.sha},
            details={"command": "promote", "reason": run.skip_review, "flag": "--skip-review", "skipped": problem},
            store=run.store,
        )
        print(f"lane: review stamp skipped ({run.skip_review}): {problem}")
        return
    if not cfg.review_required:
        return
    if run.skip_review:
        journal.ledger(
            f"promote {run.sha[:10]} skipped review stamp: {run.skip_review}",
            kind="override",
            level="warn",
            subject={"type": "commit", "id": run.sha},
            details={"command": "promote", "reason": run.skip_review, "flag": "--skip-review"},
            store=run.store,
        )
        print(f"lane: review stamp skipped ({run.skip_review})")
        return
    checked = stamp.check_review(
        run.cwd,
        run.common,
        run.sha,
        stamp_file=cfg.review_stamp_file,
        md_source=cfg.md_source,
    )
    if checked.verified:
        if checked.match == "md-only" and checked.matched_tree is not None:
            print(f"lane: review stamp ok (tree {checked.tree[:10]} matches {checked.matched_tree[:10]}, .md-only)")
        else:
            print(f"lane: review stamp ok (tree {checked.tree[:10]})")
        return
    cmd = stamp.stamp_command(stamp.KIND_REVIEW, run.sha, cfg, run.store.project)
    raise LaneError(
        f"promote refused: {run.sha[:10]} has no review stamp in {cfg.review_stamp_file}; "
        f"run `{cmd}` after review, or pass `--skip-review <reason>`"
    )


def _new_reviews(run: PromoteRun, held: list[dispositions.Review]) -> list[dispositions.Review]:
    """The reviews among `held`, the promoted commit's, that do not hold yet for every branch it moves."""
    tips = [tracking(run.cwd, run.remote, branch)[1] for branch in run.branches]
    if not held or not all(tips):
        return held
    published = [dispositions.reviews_of(run.cwd, held, tip) for tip in tips if tip]
    return [review for review in held if not all(any(review is old for old in there) for there in published)]


def _check_dispositions(run: PromoteRun) -> None:
    """Refuse while a recorded review finding of this commit is open or its fix is missing; print the follow-ups its
    reviews rejected."""
    try:
        cfg = _commit_config(run)
        recorded = dispositions.read_reviews(run.common)
    except LaneError as error:
        problem = str(error)
    else:
        held = dispositions.reviews_of(run.cwd, recorded, run.sha)
        run.rejected_follow_ups = [item for review in _new_reviews(run, held) for item in review.rejected_follow_ups]
        for item in run.rejected_follow_ups:
            print(f"lane: rejected follow-up {item['label']}/{item['id']}: {item['reason']}")
        unsettled = [f"{name} ({why})" if why else name
                     for review in held for name, why in dispositions.unsatisfied(run.cwd, review, run.sha)]
        reported = not cfg.review_dispositions or _has_report(run, recorded, cfg)
        if not unsettled and reported:
            return
        cmd = stamp.stamp_command(stamp.KIND_REVIEW, run.sha, cfg, run.store.project)
        problem = (f"review findings without a valid disposition: {', '.join(unsettled)}" if unsettled
                   else f"no reviewer's report is recorded for {run.sha[:10]}")
        problem += (f"; run `{cmd} "
                    + ("--disposition LABEL/ID=..." if unsettled else "--report <file>") + "`")
    if not run.skip_review:
        raise LaneError(f"promote refused: {problem}, or pass `--skip-review <reason>`")
    journal.ledger(
        f"promote {run.sha[:10]} skipped review dispositions: {run.skip_review}",
        kind="override",
        level="warn",
        subject={"type": "commit", "id": run.sha},
        details={"command": "promote", "reason": run.skip_review, "flag": "--skip-review", "skipped": problem},
        store=run.store,
    )
    print(f"lane: review dispositions skipped ({run.skip_review}): {problem}")


def _has_report(run: PromoteRun, recorded: list[dispositions.Review], cfg: config.Config) -> bool:
    """Whether a report covers the reviewed tree this commit is stamped by."""
    checked = stamp.check_review(
        run.cwd, run.common, run.sha, stamp_file=cfg.review_stamp_file, md_source=cfg.md_source
    )
    return dispositions.has_report(recorded, {checked.tree, checked.matched_tree})


def _tree_flakes(run: PromoteRun) -> list[dict[str, Any]]:
    """The flakes recorded for the promoted tree, also by an earlier run whose stamp this promote used."""
    checked = find_stamp(run.cwd, run.common, run.sha, run.rules, full=_needs_full(run))
    return verify.tree_flakes(run.store, {checked.tree, checked.matched_tree or checked.tree})


_FLAKE_KEYS = ("check", "failed_tests", "failed_tests_unknown", "cause")


def _print_flakes(run: PromoteRun) -> list[dict[str, Any]]:
    flakes = _tree_flakes(run)
    for entry in flakes:
        print(verify.flake_line(entry), flush=True)
    return flakes


def _check_review_ui_stamp(run: PromoteRun) -> None:
    """Hold a promote that changes `[gate] review_ui_paths` on a remote branch until its screens were looked at.

    The rule of `lanefather hooks pre-push` (`hooks.review_ui_stamps`), which the `--no-verify` push does not run.
    """
    checkout = run.store.project
    # Git lists a tree from the folder it runs in: read the commit's config and paths from the top.
    top = git(run.cwd, "rev-parse", "--show-toplevel", check=False) or run.cwd
    ranges = [(run.sha, tracking(run.cwd, run.remote, branch)[1] or "") for branch in run.branches]
    try:
        reviews = hooks.review_ui_stamps(Path(top), run.common, checkout, ranges, run.remote, os.environ)
    except LaneError as error:
        problem, remedy = str(error), "fix that"
    else:
        missing = next((review for review in reviews if not review.checked.verified), None)
        if missing is None:
            for review in reviews:
                print(f"lane: {review.stamped_line()}")
            return
        problem = missing.missing_line()
        remedy = f"look at the changed screens, then run `{missing.stamp_command(checkout)}`"
    if not run.skip_review_ui:
        raise LaneError(f"promote refused: {problem}; {remedy}, or pass `--skip-review-ui <reason>`")
    journal.ledger(
        f"promote {run.sha[:10]} skipped UI review stamp: {run.skip_review_ui}",
        kind="override",
        level="warn",
        subject={"type": "commit", "id": run.sha},
        details={"command": "promote", "reason": run.skip_review_ui, "flag": "--skip-review-ui", "skipped": problem},
        store=run.store,
    )
    print(f"lane: UI review stamp skipped ({run.skip_review_ui})")


def _replaces_push_steps(run: PromoteRun, top: Path, tips: list[str], env: dict[str, str]) -> bool:
    """Whether the checkout, or a branch tip this promote replaces, has `per_push` steps to miss."""
    found = [run.store.project]
    for tip in tips:
        # An unreadable tip names no step; the review gates hold the unreadable commit that follows it.
        with contextlib.suppress(LaneError):
            found.append(hooks.commit_config(top, tip, run.store.project, env))
    return any(project.push_steps for project in found)


def _check_push_steps(run: PromoteRun) -> None:
    """Run the commit's `per_push` steps on what each remote branch lacks, stamped tree or not.

    The rule of `lanefather hooks pre-push` (`hooks.push_ranges`), which the `--no-verify` push does not run.
    """
    top = Path(git(run.cwd, "rev-parse", "--show-toplevel", check=False) or run.cwd)
    ranges = [(run.sha, tracking(run.cwd, run.remote, branch)[1] or "") for branch in run.branches]
    env = hooks.clean_git_env()
    try:
        pending = hooks.push_ranges(top, run.store.project, ranges, run.remote, env)
    except LaneError as error:
        if not _replaces_push_steps(run, top, [tip for _, tip in ranges if tip], env):
            return  # there are none to miss; the review gates below hold an unreadable config, with their skips
        raise LaneError(f"promote refused: {error}; nothing moved") from None
    if not pending:
        return
    try:
        priority, source = slots.phase_priority("gate", project=run.rules)
        meta: dict[str, Any] = {**slots.priority_meta(priority, source), "phase": "gate", "sha": run.sha[:10]}
        for pushed in pending:
            queue = slots.queue_environment(
                f"promote per-push {run.sha[:10]}", priority, project=pushed.project, **meta,
            )
            print(f"lane: per-push steps on {pushed.text()}", flush=True)
            rc = hooks.run_push_steps(top, run.common, pushed, env, queue)
            if rc >= 128:
                raise SystemExit(rc)
            if rc != 0:
                raise LaneError(f"the per-push steps failed on {pushed.text()}")
    except LaneError as error:
        raise LaneError(f"promote refused: {error}; nothing moved") from None


def _ticket_outcomes(run: PromoteRun, branch: str) -> hooks.TicketOutcomes:
    top = git(run.cwd, "rev-parse", "--show-toplevel", check=False) or run.cwd
    upstream = tracking(run.cwd, run.remote, branch)[1] or ""
    return hooks.ticket_outcomes(Path(top), run.common, run.rules, run.sha, f"refs/heads/{branch}",
                                 upstream, run.remote, hooks.clean_git_env())


def _check_tickets(run: PromoteRun) -> None:
    """Refuse a push whose commits mention a ticket without an outcome, or close an umbrella ticket.

    The rule of `lanefather hooks pre-push` (`hooks.ticket_outcomes`), which the `--no-verify` push does not run.
    """
    rule = run.rules.tickets
    deprecation = rule.deprecation()
    if deprecation:
        print(f"lane: warning: {deprecation}", file=sys.stderr)
    if rule.outcomes == "off" or (run.no_push and not has_remote(run.cwd, run.remote)):
        return
    for branch in run.branches:
        checked = _ticket_outcomes(run, branch)
        if checked.problem is None:
            continue
        if checked.mode == "required":
            raise LaneError(f"promote refused: {checked.problem}")
        print(f"lane: warning: {checked.problem}", file=sys.stderr)


def _ticket_summary(run: PromoteRun) -> str | None:
    """The line to print once the push is through; read before it, since the push moves the tracking refs."""
    if run.no_push:
        return None
    default = github.default_branch(run.cwd, run.remote)
    reached = default in run.branches
    branch = default if default and reached else run.branches[0]
    with contextlib.suppress(LaneError):  # a summary never holds a push
        return github.outcome_summary(_ticket_outcomes(run, branch).found, default, reached=reached)
    return None


def _check_ship_refusal(run: PromoteRun) -> None:
    cfg = run.rules
    if not run.ship or not cfg.ship_refuses:
        return
    if git_ok(run.cwd, "cat-file", "-e", f"{run.sha}:{cfg.ship_refuses}"):
        if run.force_reason:
            journal.ledger(
                f"promote --ship {run.sha[:10]} overrode ship_refuses ({cfg.ship_refuses}): {run.force_reason}",
                kind="override",
                level="warn",
                subject={"type": "commit", "id": run.sha},
                details={"command": "promote", "reason": run.force_reason, "path": cfg.ship_refuses},
                store=run.store,
            )
            return
        raise LaneError(f"promote --ship refused: {cfg.ship_refuses} exists in {run.sha[:10]}; {cfg.ship_refusal}")


def _check_fast_forward(run: PromoteRun) -> None:
    if run.no_push:
        return
    for branch in run.branches:
        _, upstream = tracking(run.cwd, run.remote, branch)
        if upstream and not git_ok(run.cwd, "merge-base", "--is-ancestor", upstream, run.sha):
            raise LaneError(
                f"promote refused: {run.sha[:10]} is not a fast-forward of {run.remote}/{branch} ({upstream[:10]}); "
                "rebase or merge first"
            )


def _leaves_full_run(run: PromoteRun) -> bool:
    """Whether this push is opened by the short gate alone."""
    return not run.no_push and not _needs_full(run) and bool(run.rules.check_fast)


def _admit(run: PromoteRun, *, reserve: bool) -> None:
    fullrun.admit(run.common, run.remote, run.branches[0], run.sha, reserve=reserve, project=run.rules)


def _publish(run: PromoteRun) -> None:
    """Push, and see to the full run of what was pushed."""
    if not _leaves_full_run(run):
        _publish_refs(run)
        promoted = run.rules.promoted
        # Also without a short gate, when one was there before and left a result.
        if run.pushed and len(promoted) > 1 and promoted[0] in run.branches and (
                run.rules.check_fast or fullrun.book_path(run.common).exists()):
            fullrun.record_green(run.store, run.cwd, run.common, run.sha)
        return
    _admit(run, reserve=True)
    try:
        _publish_refs(run)
    finally:
        if not run.pushed:
            fullrun.withdraw(run.cwd, run.common, run.remote, run.branches[0], run.sha)
    try:
        run.full_run_pid = fullrun.let_go(
            fullrun.start(run.common, run.remote, run.branches[0], run.rules))
    except OSError as error:  # the push is done; the next promote starts the run that this one could not
        print(f"lane: warning: the full run did not start: {error}; start it with "
              f"`{run.store.project.command} full run`", file=sys.stderr)
        return
    print(f"lane: the full run of {run.branches[0]} goes on in the background (pid {run.full_run_pid}, "
          f"`{run.store.project.command} status`; log {Path(run.common) / 'full-run.log'})", flush=True)


def _publish_refs(run: PromoteRun) -> None:
    if run.no_push:
        print(f"lane: --no-push: {run.sha[:10]} passed checks; nothing pushed")
        return
    with landing(run.common, f"promote {run.sha[:10]}", run.wait, store=run.store) as env:
        if run.ship:  # the gate may have taken long, and `dev` moved on
            fetch(run.cwd, run.remote, "promote")
            run.branches = _target_branches(run)
            _check_fast_forward(run)
        for branch in run.branches:
            local, _ = tracking(run.cwd, run.remote, branch)
            if local and local != run.sha and not git_ok(run.cwd, "merge-base", "--is-ancestor", local, run.sha):
                raise LaneError(
                    f"promote refused: local {branch} ({local[:10]}) has commits not in {run.sha[:10]}; "
                    f"merge, rebase, or run `{run.store.project.command} sync --drop-local` before promoting"
                )
        refspecs = [f"{run.sha}:refs/heads/{branch}" for branch in run.branches]
        push_argv = ["git", "push", "--atomic", "--no-verify", run.remote, *refspecs]
        pushed = subprocess.run(push_argv, cwd=run.cwd, env=env, capture_output=True, text=True)
        if pushed.returncode != 0:
            raise LaneError(
                f"promote refused: git push --atomic {run.remote} failed: "
                f"{(pushed.stderr or pushed.stdout).strip()}"
            )
        run.pushed = True
        checked_out = {w["branch"]: w["path"] for w in worktree_list(run.cwd) if w.get("branch")}
        for branch in run.branches:
            local, _ = tracking(run.cwd, run.remote, branch)
            if local == run.sha:
                continue
            err = move_branch(
                main_checkout(run.common),
                branch,
                local or "",
                run.sha,
                env,
                f"lanefather promote {run.sha[:10]}",
                checked_out=checked_out,
            )
            if err:
                run.local_errors.append(err)
            else:
                run.moved_local.append(branch)
    print(f"lane: promoted {run.sha[:10]} to {run.remote} ({', '.join(run.branches)})")
    if run.local_errors:
        print("lane: warning: could not fast-forward local branch(es):\n  " + "\n  ".join(run.local_errors),
              file=sys.stderr)


def promote_sha(run: PromoteRun) -> int:
    cfg = run.rules
    if not run.no_push:
        if not has_remote(run.cwd, run.remote):
            raise LaneError(f"promote refused: remote {run.remote!r} does not exist (pass --no-push to verify only)")
        fetch(run.cwd, run.remote, "promote")
    if not run.branches:
        run.branches = _target_branches(run)
    _check_fast_forward(run)

    for warning in ahead_lines(run.cwd, run.remote, project=cfg):
        print(f"lane: warning: {warning}", file=sys.stderr)

    _check_ship_refusal(run)

    # Ticket outcomes first: they read only commit messages, and the remedy changes no tree.
    _check_tickets(run)

    # A red full run, or too many promotes without one, before anything that costs time.
    if _leaves_full_run(run):
        _admit(run, reserve=False)

    # Per-push steps before the batch gate: a stamp says nothing about them, and they are the cheaper refusal.
    _check_push_steps(run)

    # Batch gate: verify & stamp tree if not already verified, in full for a released branch.
    full = _needs_full(run)
    if verified(run.cwd, run.common, run.sha, cfg, full=full):
        print(f"lane: batch gate skipped ({verified_why(run.cwd, run.sha, cfg, full=full)})")
    else:
        batch_gate(run.store, run.cwd, run.common, run.sha, cfg, run.jobs, full=full)

    # Review stamp gate when [review] required = true.
    _check_review_stamp(run)
    _check_dispositions(run)

    # UI review gate when the commit changes `[gate] review_ui_paths`.
    _check_review_ui_stamp(run)

    # Optional perf suite on --ship.
    if run.ship:
        perf_suite(run.store, run.cwd, run.common, run.sha, cfg, ship=True, remote=run.remote)

    # Record previous main tip for release comments before moving refs.
    prev_main = main_base(run.cwd, run.remote, project=cfg) if run.ship else None

    # Atomic push + local branch fast-forward under landing lock.
    summary = _ticket_summary(run)
    _publish(run)
    if run.pushed and summary:
        print(f"lane: {summary}")

    # Post-promote hooks & release comments.
    if run.pushed:
        after_promote(run.cwd, run.sha, cfg, package=run.store.project.project)
        if run.ship and prev_main and prev_main != run.sha:
            github.release_comments(run.store, run.cwd, run.common, prev_main, run.sha, rule=cfg.tickets)

    # Configured install / deploy steps.
    if run.install:
        if not cfg.install:
            raise LaneError(f"promote --install refused: no [[promote.install]] steps in {config.CONFIG_NAME}")
        for step in cfg.install:
            _run_config_step(run.store, run.common, run.sha, step, cfg)
            run.steps_run.append(step.name)
    if run.deploy:
        if not cfg.deploy:
            raise LaneError(f"promote --deploy refused: no [[promote.deploy]] steps in {config.CONFIG_NAME}")
        for step in cfg.deploy:
            _run_config_step(run.store, run.common, run.sha, step, cfg, host=run.deploy)
            run.steps_run.append(step.name)

    journal.ledger(
        f"promote {run.sha[:10]} branches={','.join(run.branches)} pushed={run.pushed}",
        kind="promote.finished",
        level="warn" if run.local_errors else "info",
        subject={"type": "commit", "id": run.sha},
        details={
            "branches": run.branches,
            "ship": run.ship,
            "pushed": run.pushed,
            "moved_local": run.moved_local,
            "local_errors": run.local_errors,
            "failed": run.local_errors,
            "steps_run": run.steps_run,
        },
        store=run.store,
    )
    if run.local_errors:
        raise LaneError(
            "promote pushed to remote, but could not fast-forward local branch(es):\n  "
            + "\n  ".join(run.local_errors)
        )
    return 0


def promote(args: Any, store: state.Store) -> int:
    cwd = os.getcwd()
    if args.deploy and not args.install:
        raise LaneUsageError("--deploy requires --install")
    sha = git(cwd, "rev-parse", "--verify", "--quiet", args.sha + "^{commit}", check=False)
    if not sha:
        raise LaneError(f"promote refused: {args.sha} is not a commit here")
    run = PromoteRun(
        store=store,
        cwd=cwd,
        common=common_dir(cwd),
        sha=sha,
        remote=args.remote,
        ship=bool(args.ship),
        no_push=bool(args.no_push),
        jobs=args.slots,
        wait=float(args.wait),
        install=bool(args.install),
        deploy=args.deploy,
        skip_review=args.skip_review,
        skip_review_ui=args.skip_review_ui,
        force_reason=args.force_reason,
        as_json=bool(args.json),
    )
    if run.as_json:
        with state.quiet_stdout():
            try:
                rc = promote_sha(run)
            finally:
                flakes = _print_flakes(run)
        print(json.dumps({
            "v": 1,
            "sha": run.sha,
            "branches": run.branches,
            "ship": run.ship,
            "pushed": run.pushed,
            "moved_local": run.moved_local,
            "local_errors": run.local_errors,
            "steps_run": run.steps_run,
            "rejected_follow_ups": run.rejected_follow_ups,
            "full_run": {"pid": run.full_run_pid} if run.full_run_pid else None,
            "flakes": [{"cause": None, **{key: entry[key] for key in _FLAKE_KEYS if key in entry}} for entry in flakes],
        }, sort_keys=True))
        return rc
    try:
        return promote_sha(run)
    finally:
        _print_flakes(run)
