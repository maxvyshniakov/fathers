"""Managed Git hooks (`lanefather hooks sync`, `install`, `pre-push`; fathers#303).

Generates and maintains:
- `<hooks_dir>/reference-transaction`: verbatim canonical one-writer barrier for `main` and `dev`
- `<project.pre_push_hook>` (default `.githooks/pre-push`): POSIX shell wrapper invoking `lanefather hooks pre-push`

`lanefather hooks pre-push` executes each pushed branch commit's verification in a clean detached worktree, with a
zero-lease fast path for already-stamped trees. It first refuses a push that changes one of the pushed commit's
`[gate] review_ui_paths` while the pushed tree has no `review-ui` stamp. The `per_push` steps run on every push, stamped
tree or not, with the pushed commit range (fathers#330). With `[tickets] outcomes`, it also reads the pushed commits'
messages first: each ticket they mention needs an outcome.
"""
from __future__ import annotations

from collections.abc import Generator, Mapping, Sequence
import contextlib
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from types import FrameType
from typing import IO, Any, cast

from fathers_common.atomic import atomic_write
from fathers_common.worktrees import prune_worktree_admin_entries, prune_worktree_admin_for_paths

from . import builtin_verify, config, failures, github, gitops, slots, stamp, state, verify
from .errors import LaneError, LaneUsageError

VERSION = 1
MANAGED_MARKER = "# Managed by lanefather (lanefather hooks sync); do not edit."
CANONICAL_REF_TX_MARKER = "# One writer for main and dev (audit 2026-10-21, barrier B2)."
PACKAGE_KIT_MARKER = "# Managed by @maxvyshniakov/package-kit"

_BARE_COMMAND_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_ZERO_SHA_RE = re.compile(r"^0+$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_UI_PATHS_SHOWN = 5
_GIT_ENV_DROP = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_PREFIX",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_QUARANTINE_PATH",
)


def clean_git_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a copy of `env` stripped of Git hook-injected `GIT_*` repo/index overrides."""
    source = os.environ if env is None else env
    cleaned = {k: v for k, v in source.items() if k not in _GIT_ENV_DROP}
    return gitops.normalize_tmpdir(cleaned)


def _canonical_ref_tx_path() -> Path:
    candidates = (
        Path(__file__).resolve().parent.parent / "hooks" / "reference-transaction",
        Path(__file__).resolve().with_name("hooks") / "reference-transaction",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise LaneError(f"canonical reference-transaction hook not found (checked {candidates[0]})")


def _pre_push_hook_rel(project: config.Config) -> Path | None:
    if not project.pre_push_hook:
        return None
    rel = Path(project.pre_push_hook)
    if rel.is_absolute() or ".." in rel.parts or rel.parent == Path("."):
        raise LaneError(
            f"{config.CONFIG_NAME}: [gate] pre_push_hook ({project.pre_push_hook!r}) must be a repo-relative "
            "path inside a hooks directory (e.g. '.githooks/pre-push')"
        )
    return rel


def _hooks_dir_rel(project: config.Config) -> Path:
    pre_push = _pre_push_hook_rel(project)
    if pre_push is not None:
        return pre_push.parent
    return Path(".githooks")


def _pre_push_command(project: config.Config) -> str:
    cmd = project.command.strip()
    if cmd and _BARE_COMMAND_RE.fullmatch(cmd):
        return cmd
    return "lanefather"


def render_pre_push_hook(project: config.Config) -> str:
    cmd = _pre_push_command(project)
    return (
        "#!/bin/sh\n"
        f"{MANAGED_MARKER}\n"
        "set -eu\n"
        f"if ! command -v {cmd} >/dev/null 2>&1; then\n"
        f'  echo "pre-push: {cmd} is not on PATH; install lanefather or skip once with git push --no-verify" >&2\n'
        "  exit 1\n"
        "fi\n"
        f'exec {cmd} hooks pre-push "$@"\n'
    )


def _is_owned_hook(text: str, *, allow_canonical_ref_tx: bool = False) -> bool:
    if MANAGED_MARKER in text:
        return True
    return allow_canonical_ref_tx and CANONICAL_REF_TX_MARKER in text


def _is_executable(path: Path) -> bool:
    try:
        mode = path.stat().st_mode
    except OSError:
        return False
    return bool(mode & stat.S_IXUSR)


def _repo_root(cwd: Path) -> Path:
    top = gitops.git(cwd, "rev-parse", "--show-toplevel", check=False)
    if not top:
        raise LaneError("hooks: not in a Git repository")
    return Path(top)


def sync_hooks(
    root: Path,
    project: config.Config,
    *,
    check: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Synchronize managed Git hooks in `root`.

    When `check=True`, performs zero filesystem writes and reports drift in the returned dict (`ok=False` on drift).
    Without `force=True`, refuses to overwrite any existing hook lacking a Lanefather ownership marker.
    """
    hooks_rel = _hooks_dir_rel(project)
    pre_push_rel = _pre_push_hook_rel(project)
    ref_tx_content = _canonical_ref_tx_path().read_text(encoding="utf-8")

    targets: list[tuple[Path, str, bool]] = [
        (hooks_rel / "reference-transaction", ref_tx_content, True),
    ]
    if pre_push_rel is not None:
        targets.append((pre_push_rel, render_pre_push_hook(project), False))

    written: list[str] = []
    unchanged: list[str] = []
    drifted: list[str] = []
    unmanaged: list[str] = []
    removed: list[str] = []

    for rel_path, expected, allow_canonical in targets:
        abs_path = root / rel_path
        rel_str = rel_path.as_posix()
        if abs_path.exists() or abs_path.is_symlink():
            if abs_path.is_dir():
                raise LaneError(f"hooks sync refused: {rel_str} is a directory")
            try:
                existing = abs_path.read_text(encoding="utf-8")
            except OSError as error:
                raise LaneError(f"hooks sync refused: cannot read {rel_str}: {error}") from None
            if not _is_owned_hook(existing, allow_canonical_ref_tx=allow_canonical) and not force:
                if check:
                    unmanaged.append(rel_str)
                    drifted.append(rel_str)
                    continue
                raise LaneError(
                    f"hooks sync refused: {rel_str} is not managed by lanefather (pass --force to overwrite)"
                )
            if existing == expected and _is_executable(abs_path) and not abs_path.is_symlink():
                unchanged.append(rel_str)
                continue
            drifted.append(rel_str)
            if not check:
                atomic_write(abs_path, expected, mode=0o755)
                written.append(rel_str)
        else:
            drifted.append(rel_str)
            if not check:
                atomic_write(abs_path, expected, mode=0o755)
                written.append(rel_str)

    # With --force, remove obsolete package-kit `lane-check` shim when no longer used by `[checks] verify`.
    shim_rel = hooks_rel / "lane-check"
    shim_abs = root / shim_rel
    if (
        force
        and not check
        and shim_abs.is_file()
        and not shim_abs.is_symlink()
        and project.verify not in (shim_rel.as_posix(), ".githooks/lane-check")
    ):
        try:
            shim_text = shim_abs.read_text(encoding="utf-8")
        except OSError:
            shim_text = ""
        if PACKAGE_KIT_MARKER in shim_text:
            shim_abs.unlink()
            removed.append(shim_rel.as_posix())

    return {
        "v": VERSION,
        "hooks_dir": hooks_rel.as_posix(),
        "ok": (not drifted) if check else True,
        "check": check,
        "written": written,
        "unchanged": unchanged,
        "drifted": drifted,
        "unmanaged": unmanaged,
        "removed": removed,
    }


def install_hooks(
    root: Path,
    project: config.Config,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Run `sync_hooks` and configure `git config core.hooksPath <hooks_dir>`."""
    result = sync_hooks(root, project, check=False, force=force)
    hooks_dir = str(result["hooks_dir"])
    gitops.git(root, "config", "core.hooksPath", hooks_dir)
    result["hooks_path_configured"] = hooks_dir
    return result


def _pushed_lines(stdin_text: str) -> list[tuple[str, str, str]]:
    """Git pre-push stdin as `(local_sha, remote_ref, remote_sha)` per line, skipping deletions and tags."""
    lines: list[tuple[str, str, str]] = []
    for line in stdin_text.splitlines():
        fields = line.split()
        if len(fields) < 2:
            continue
        local_ref, local_sha = fields[0], fields[1]
        remote_ref = fields[2] if len(fields) > 2 else ""
        remote_sha = fields[3] if len(fields) > 3 else ""
        if _ZERO_SHA_RE.fullmatch(local_sha):
            continue
        if local_ref.startswith("refs/tags/") or remote_ref.startswith("refs/tags/"):
            continue
        lines.append((local_sha, remote_ref, remote_sha))
    return lines


def parse_pushed_refs(stdin_text: str) -> list[tuple[str, set[str]]]:
    """Parse Git pre-push stdin into unique `(sha, remote_refs)` pairs, skipping deletions and tags."""
    order: list[str] = []
    refs_by_sha: dict[str, set[str]] = {}
    for local_sha, remote_ref, _remote_sha in _pushed_lines(stdin_text):
        if local_sha not in refs_by_sha:
            order.append(local_sha)
            refs_by_sha[local_sha] = set()
        if remote_ref:
            refs_by_sha[local_sha].add(remote_ref)
    return [(sha, refs_by_sha[sha]) for sha in order]


def parse_pushed_ranges(stdin_text: str) -> list[tuple[str, str]]:
    """Parse Git pre-push stdin into unique `(sha, remote_sha)` pairs: what is pushed, and what the remote ref has.

    `remote_sha` is empty for a ref the remote does not have yet. Deletions and tags are skipped.
    """
    ranges: list[tuple[str, str]] = []
    for local_sha, _remote_ref, remote_sha in _pushed_lines(stdin_text):
        pair = (local_sha, "" if _ZERO_SHA_RE.fullmatch(remote_sha) else remote_sha)
        if pair not in ranges:
            ranges.append(pair)
    return ranges


def _git_clean(root: Path, env: Mapping[str, str], *args: str) -> str | None:
    proc = subprocess.run(["git", *args], cwd=root, env=dict(env), capture_output=True, text=True)
    return proc.stdout.strip() if proc.returncode == 0 else None


def _git_paths(root: Path, env: Mapping[str, str], *args: str) -> list[str] | None:
    """The NUL-separated paths a `git ... -z` listing prints, or None when Git refuses."""
    proc = subprocess.run(["git", *args], cwd=root, env=dict(env), capture_output=True, text=True)
    if proc.returncode != 0:
        return None
    return [path for path in proc.stdout.split("\0") if path]


def commit_config(root: Path, sha: str, fallback: config.Config, env: Mapping[str, str]) -> config.Config:
    """`.lanefather.toml` as `sha` commits it, or `fallback` when the commit has none.

    The pushed tree's own rules decide: the checkout may be on another branch, or hold an edited file. A config that
    cannot be read raises `LaneError`, since nothing then says which paths the commit names.
    """
    name = config.CONFIG_NAME
    listed = _git_paths(root, env, "ls-tree", "--name-only", "-z", "--end-of-options", sha, name) \
        if _SHA_RE.fullmatch(sha) else None
    if listed is None:
        raise LaneError(f"cannot read {name} of {sha[:10]}: Git does not list that commit's tree")
    if not listed:
        return fallback
    blob = subprocess.run(["git", "cat-file", "blob", f"{sha}:{name}"], cwd=root, env=dict(env), capture_output=True)
    try:
        if blob.returncode != 0:
            raise LaneError(f"{name} is not a file there")
        return config.loads(blob.stdout.decode("utf-8"))
    except (LaneError, UnicodeDecodeError) as error:
        raise LaneError(f"cannot read {name} of {sha[:10]}: {error}") from None


def _promoted_refs(root: Path, remote: str, promoted: Sequence[str], env: Mapping[str, str]) -> list[str]:
    """The tracking refs of `remote`'s promoted branches this clone has."""
    tracking = [f"refs/remotes/{remote}/{branch}" for branch in promoted]
    return [ref for ref in tracking if _git_clean(root, env, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")]


def _fork_point(root: Path, sha: str, remotes: Sequence[str], promoted: Sequence[str],
                env: Mapping[str, str]) -> str | None:
    """The nearest commit `sha` shares with the promoted branches known for the first of `remotes` that shares one.

    Nearest across all of them, not the first branch that shares any: a branch cut from `main` while `dev` is behind
    adds only its own commits to what the remote has.
    """
    for name in dict.fromkeys(remotes):
        known = _promoted_refs(root, name, promoted, env)
        if not known:
            continue
        # `merge-base A B C` is the best ancestor A shares with a merge of B and C: the nearest one of either.
        found = _git_clean(root, env, "merge-base", sha, *known)
        if found:
            return found.splitlines()[0]
    return None


def _push_base(
    root: Path,
    project: config.Config,
    sha: str,
    remote_sha: str,
    remotes: Sequence[str],
    env: Mapping[str, str],
) -> str | None:
    """What the remote has of `sha`: its ref's commit, or the fork point when the ref is new or its commit not here."""
    remote_has = f"{remote_sha}^{{commit}}"
    if _SHA_RE.fullmatch(remote_sha) and _git_clean(root, env, "cat-file", "-e", remote_has) is not None:
        return remote_sha
    return _fork_point(root, sha, remotes, project.promoted, env)


def _pushed_paths(
    root: Path,
    project: config.Config,
    sha: str,
    remote_sha: str,
    remote: str,
    env: Mapping[str, str],
) -> list[str] | None:
    """The paths a push of `sha` changes on the remote ref, or None when Git cannot tell.

    Measured against what the remote ref has. A new ref, or one whose remote commit this clone lacks, is measured
    from its nearest fork point off the promoted branches of `remote` (then of `origin`), and without one every path
    of the tree counts: nothing shows the remote has any of it.
    """
    if not _SHA_RE.fullmatch(sha):
        return None
    base = _push_base(root, project, sha, remote_sha, (remote, "origin"), env)
    if base:
        return _git_paths(root, env, "diff-tree", "-r", "--name-only", "-z", "--end-of-options", base, sha)
    return _git_paths(root, env, "ls-tree", "-r", "--name-only", "-z", "--end-of-options", sha)


@dataclass(frozen=True)
class ReviewUi:
    """A commit whose push changes UI paths: which ones, by whose rules, and whether its screens were looked at."""

    sha: str
    paths: tuple[str, ...]
    project: config.Config
    checked: stamp.CheckResult

    def stamped_line(self) -> str:
        tree, matched = self.checked.tree[:10], self.checked.matched_tree
        if self.checked.match == "ui-unchanged" and matched is not None:
            return f"{self.sha[:10]} UI review stamped (tree {tree} matches {matched[:10]}, no UI path differs)"
        return f"{self.sha[:10]} UI review stamped (tree {tree})"

    def missing_line(self) -> str:
        shown = ", ".join(self.paths[:_UI_PATHS_SHOWN])
        if len(self.paths) > _UI_PATHS_SHOWN:
            shown += f", ... {len(self.paths) - _UI_PATHS_SHOWN} more"
        return (f"{self.sha[:10]} changes UI paths ({shown}) and tree {self.checked.tree[:10]} has no review-ui stamp "
                f"in {self.project.review_ui_stamp_file}")

    def stamp_command(self, checkout: config.Config) -> str:
        """`stamp review-ui` writes to the checkout's ledger: the commit's is named when it is another file."""
        return stamp.stamp_command(stamp.KIND_REVIEW_UI, self.sha, self.project, checkout)


def review_ui_stamps(
    root: Path,
    common: str,
    checkout: config.Config,
    ranges: Sequence[tuple[str, str]],
    remote: str,
    env: Mapping[str, str],
) -> list[ReviewUi]:
    """The UI review state of each commit in `ranges` (`(sha, remote_sha)`) that changes `[gate] review_ui_paths`.

    The one rule of the pre-push hook and `promote`. Each commit is held to the `.lanefather.toml` it commits;
    `checkout` stands in for a commit without one. `root` is the top of the working tree. Raises `LaneError` when a
    config or the changed paths cannot be read: nothing then says the screens are unchanged.
    """
    configs: dict[str, config.Config] = {}
    ui_paths: dict[str, list[str]] = {}
    for sha, remote_sha in ranges:
        if sha not in configs:
            configs[sha] = commit_config(root, sha, checkout, env)
        project = configs[sha]
        if not project.review_ui_paths:
            continue
        changed = _pushed_paths(root, project, sha, remote_sha, remote, env)
        if changed is None:
            raise LaneError(f"cannot list the paths {sha[:10]} changes")
        found = stamp.named_paths(changed, project.review_ui_paths)
        if found:
            seen = ui_paths.setdefault(sha, [])
            seen.extend(path for path in found if path not in seen)
    return [
        ReviewUi(sha, tuple(paths), configs[sha], stamp.check_review_ui(
            str(root), common, sha, stamp_file=configs[sha].review_ui_stamp_file,
            ui_paths=configs[sha].review_ui_paths, md_source=configs[sha].md_source, env=env,
        ))
        for sha, paths in ui_paths.items()
    ]


def _check_review_ui(
    root: Path,
    common: str,
    checkout: config.Config,
    stdin_text: str,
    remote_args: Sequence[str],
    env: Mapping[str, str],
) -> int:
    """Refuse (1) a push that changes `[gate] review_ui_paths` while the pushed tree has no `review-ui` stamp."""
    remote = remote_args[0] if remote_args else "origin"
    try:
        reviews = review_ui_stamps(root, common, checkout, parse_pushed_ranges(stdin_text), remote, env)
    except LaneError as error:
        print(f"pre-push: {error}; nothing was pushed.", file=sys.stderr)
        return 1
    refused = False
    for review in reviews:
        if review.checked.verified:
            print(f"pre-push: {review.stamped_line()}", flush=True)
            continue
        refused = True
        print(
            f"pre-push: {review.missing_line()}; nothing was pushed.\n"
            f"pre-push: look at the changed screens, then run `{review.stamp_command(checkout)}` and push again.",
            file=sys.stderr,
        )
    return 1 if refused else 0


@dataclass(frozen=True)
class TicketOutcomes:
    """What the commits one push adds to a branch say about their tickets, and what is wrong with the new ones."""

    found: github.Outcomes
    mode: str
    problem: str | None


def ticket_outcomes(
    root: Path,
    common: str,
    project: config.Config,
    sha: str,
    remote_ref: str,
    remote_sha: str,
    remote: str,
    env: Mapping[str, str],
) -> TicketOutcomes:
    """The ticket outcomes of pushing `sha` to `remote_ref`, by the `[tickets]` rules of `project`; no network.

    The one rule of the pre-push hook and `promote`. A promoted branch gets what `_push_base` says; any other branch
    is judged as a whole, from its fork point, however often it was pushed or rebased. Commits a promoted branch of the
    remote already has are published: `problem` leaves them out, since no later commit or reword can change them.
    """
    remotes = (remote, "origin")
    branch = remote_ref.removeprefix("refs/heads/")
    base = None if branch in project.promoted else _fork_point(root, sha, remotes, project.promoted, env)
    base = base or _push_base(root, project, sha, remote_sha, remotes, env)
    published = [ref for name in dict.fromkeys(remotes) for ref in _promoted_refs(root, name, project.promoted, env)]
    if not base:
        span = f"the whole history of {sha[:7]}"
    elif base == remote_sha and branch in project.promoted:
        span = f"{remote}/{branch}..{sha[:7]}"
    else:
        span = f"{base[:7]}..{sha[:7]}"
    own = github.repository(common, project.tickets, env)
    found = github.outcomes(github.commit_messages(str(root), base, sha, env), own)
    fresh = github.outcomes(github.commit_messages(str(root), base, sha, env, without=published), own)
    default = github.default_branch(str(root), remote, env) or github.default_branch(str(root), "origin", env)
    problem = github.outcome_problem(fresh, project.tickets, own, span, default or "the default branch")
    return TicketOutcomes(found, project.tickets.outcomes, problem)


def _check_ticket_outcomes(
    root: Path,
    common: str,
    checkout: config.Config,
    stdin_text: str,
    remote_args: Sequence[str],
    env: Mapping[str, str],
) -> int:
    """Refuse (1) a push that mentions a ticket without an outcome when the pushed `[tickets] outcomes` requires one."""
    remote = remote_args[0] if remote_args else "origin"
    refused = False
    try:
        for sha, remote_ref, remote_sha in dict.fromkeys(_pushed_lines(stdin_text)):
            project = commit_config(root, sha, checkout, env)
            if project.tickets.outcomes == "off":
                continue
            checked = ticket_outcomes(root, common, project, sha, remote_ref, remote_sha, remote, env)
            if checked.problem is None:
                continue
            refuses = checked.mode == "required"
            refused = refused or refuses
            print(f"pre-push {'refused' if refuses else 'warning'}: {checked.problem}", file=sys.stderr)
    except LaneError as error:
        print(f"pre-push: {error}; nothing was pushed.", file=sys.stderr)
        return 1
    return 1 if refused else 0


@dataclass(frozen=True)
class PushRange:
    """The commits one push adds to a remote ref, for a commit whose config has `per_push` steps."""

    sha: str
    base: str | None
    project: config.Config

    def text(self) -> str:
        return f"{self.base[:10]}..{self.sha[:10]}" if self.base else f"the whole history of {self.sha[:10]}"

    def jobs(self) -> int:
        """The slots its `per_push` steps can use: one each, within `[checks] slots`."""
        steps = len(self.project.push_steps)
        return min(steps, self.project.check_slots or steps)


def push_ranges(
    root: Path,
    checkout: config.Config,
    ranges: Sequence[tuple[str, str]],
    remote: str,
    env: Mapping[str, str],
) -> list[PushRange]:
    """The distinct commit ranges in `ranges` (`(sha, remote_sha)`) that `per_push` steps have to look at.

    A push that adds no commit to its ref (a new branch at `origin/dev`, a move back) has none.

    The one rule of the pre-push hook and `promote`; each commit's own `.lanefather.toml` decides, as in
    `review_ui_stamps`. A base is only what `remote` itself is known to have, never what `origin` has: a commit can be
    private there and new here. Raises `LaneError` when a config cannot be read.
    """
    found: list[PushRange] = []
    seen: set[tuple[str, str | None]] = set()
    for sha, remote_sha in ranges:
        project = commit_config(root, sha, checkout, env)
        if not project.uses_builtin_verify or not project.push_steps:
            continue
        base = _push_base(root, project, sha, remote_sha, (remote,), env)
        if base and _git_clean(root, env, "merge-base", "--is-ancestor", sha, base) is not None:
            continue
        if (sha, base) not in seen:
            seen.add((sha, base))
            found.append(PushRange(sha, base, project))
    return found


def _prune_prepush_admin(common: str, *, target: Path | None = None) -> None:
    if target is not None:
        prune_worktree_admin_for_paths(common, target)
    else:
        prune_worktree_admin_entries(
            common,
            lambda admin_name, wt_path: (
                admin_name.startswith("lanefather-pre-push-")
                and Path(wt_path).name.startswith("lanefather-pre-push-")
            ),
        )


def _run_subprocess_forwarding(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
) -> tuple[int, int | None]:
    """Run `argv` in `cwd`, forwarding SIGINT/SIGTERM to its process group."""
    received: list[int] = []
    child = subprocess.Popen(list(argv), cwd=cwd, env=dict(env), start_new_session=True)

    def _on_sig(signum: int, _frame: FrameType | None) -> None:
        if not received:
            received.append(signum)
        if child.poll() is None:
            try:
                os.killpg(child.pid, signum)
            except OSError:
                child.terminate()

    prev_term = signal.signal(signal.SIGTERM, _on_sig)
    prev_int = signal.signal(signal.SIGINT, _on_sig)
    try:
        rc = child.wait()
        return rc, (received[0] if received else None)
    finally:
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGINT, prev_int)


def _run_subprocess_tee(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
) -> tuple[int, int | None, str]:
    """Run `argv` in `cwd`, streaming stdout/stderr live while capturing `Verification report:` lines."""
    received: list[int] = []
    report_lines: list[str] = []
    lock = threading.Lock()
    child = subprocess.Popen(
        list(argv),
        cwd=cwd,
        env=dict(env),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )

    def _pump(pipe: IO[bytes] | None, target: IO[str]) -> None:
        if pipe is None:
            return
        try:
            for raw in pipe:
                text = raw.decode("utf-8", errors="replace")
                target.write(text)
                target.flush()
                if verify.REPORT_LINE.match(text):
                    with lock:
                        report_lines.append(text.rstrip("\r\n"))
        finally:
            pipe.close()

    out_thread = threading.Thread(target=_pump, args=(child.stdout, sys.stdout), daemon=True)
    err_thread = threading.Thread(target=_pump, args=(child.stderr, sys.stderr), daemon=True)
    out_thread.start()
    err_thread.start()

    def _on_sig(signum: int, _frame: FrameType | None) -> None:
        if not received:
            received.append(signum)
        if child.poll() is None:
            try:
                os.killpg(child.pid, signum)
            except OSError:
                child.terminate()

    prev_term = signal.signal(signal.SIGTERM, _on_sig)
    prev_int = signal.signal(signal.SIGINT, _on_sig)
    try:
        rc = child.wait()
        out_thread.join()
        err_thread.join()
        return rc, (received[0] if received else None), "\n".join(report_lines)
    finally:
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGINT, prev_int)


def _lease_pre_push(
    root: Path,
    project: config.Config,
    stdin_text: str,
    remote_args: Sequence[str],
    env: Mapping[str, str],
    verifies: Sequence[config.Config],
    per_push_jobs: int,
) -> int | None:
    """Run the hook again under one lease for all it runs in turn, sized by what asks most: the commits to verify,
    whose configs are `verifies`, or the per-push steps, which use `per_push_jobs` and need no tree's floor."""
    if slots.leased() or slots.command() is None:
        return None
    requested = max([per_push_jobs, *(pushed.pre_push_slots for pushed in verifies)])
    floor = max((pushed.min_slots_floor for pushed in verifies), default=0)
    capacity = slots.known_total()
    if capacity is not None:
        requested = min(requested, capacity)
    inner: list[str] = [sys.executable, "-P", "-m", "lanefather"]
    if project.path is not None:
        inner.extend(["--config", str(project.path)])
    inner.extend(["hooks", "pre-push", *remote_args])
    meta: dict[str, Any] = {"phase": "pre-push"}
    if floor:
        meta["min_slots"] = floor
    wrapped = slots.wrap(
        requested,
        f"{project.project} pre-push",
        inner,
        priority="interactive",
        meta=meta,
    )
    child = subprocess.Popen(
        wrapped,
        cwd=root,
        env=builtin_verify.python_module_env(env),
        stdin=subprocess.PIPE,
        start_new_session=True,
    )
    received: list[int] = []

    def _on_sig(signum: int, _frame: FrameType | None) -> None:
        if not received:
            received.append(signum)
        if child.poll() is None:
            try:
                os.killpg(child.pid, signum)
            except OSError:
                child.terminate()

    prev_term = signal.signal(signal.SIGTERM, _on_sig)
    prev_int = signal.signal(signal.SIGINT, _on_sig)
    prev_hup = signal.signal(signal.SIGHUP, _on_sig)
    try:
        assert child.stdin is not None
        try:
            child.stdin.write(stdin_text.encode("utf-8"))
        except BrokenPipeError:
            pass
        finally:
            child.stdin.close()
        rc = child.wait()
        return (128 + received[0]) if received else rc
    finally:
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGHUP, prev_hup)


@contextlib.contextmanager
def _sha_worktree(root: Path, common: str, sha: str, env: Mapping[str, str]) -> Generator[Path, None, None]:
    """A clean detached worktree of `sha`, removed afterwards, also on a signal."""
    _prune_prepush_admin(common)
    tmp = Path(tempfile.mkdtemp(prefix="lanefather-pre-push-"))

    def _abort_signal(signum: int, _frame: FrameType | None) -> None:
        raise SystemExit(128 + signum)

    prev_term = signal.signal(signal.SIGTERM, _abort_signal)
    prev_int = signal.signal(signal.SIGINT, _abort_signal)
    prev_hup = signal.signal(signal.SIGHUP, _abort_signal)
    try:
        added = subprocess.run(
            ["git", "worktree", "add", "--quiet", "--detach", str(tmp), sha],
            cwd=root,
            env=dict(env),
            capture_output=True,
            text=True,
        )
        if added.returncode != 0:
            raise LaneError(f"git worktree add failed: {added.stderr.strip()}")
        yield tmp
    finally:
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGHUP, prev_hup)
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(tmp)],
            cwd=root,
            env=dict(env),
            capture_output=True,
        )
        shutil.rmtree(tmp, ignore_errors=True)
        _prune_prepush_admin(common, target=tmp)


def _builtin_verify_argv(tmp: Path, tree_cfg: config.Config) -> list[str]:
    argv: list[str] = [sys.executable, "-P", "-m", "lanefather"]
    local_cfg = tmp / config.CONFIG_NAME
    if local_cfg.is_file():
        argv.extend(["--config", str(local_cfg)])
    elif tree_cfg.path is not None:
        argv.extend(["--config", str(tree_cfg.path)])
    argv.append("verify")
    return argv


def run_push_steps(
    root: Path,
    common: str,
    pushed: PushRange,
    env: Mapping[str, str],
    queue: Mapping[str, str] | None = None,
) -> int:
    """Run the `per_push` steps of `pushed` in a clean worktree of its head. 0 is green; a signal is 128 + its number.

    They only read a tree as far as they need its files: no stamp is looked up or written. `queue` is the
    `slots.queue_environment` of a caller that holds no lease. Raises `LaneError` when the worktree cannot be made.
    """
    with _sha_worktree(root, common, pushed.sha, env) as tmp:
        argv = _builtin_verify_argv(tmp, pushed.project)
        argv.extend(["--checks", ",".join(step.name for step in pushed.project.push_steps), "--keep-going",
                     "--jobs", str(pushed.jobs())])
        run_env = {**builtin_verify.python_module_env(env), **(queue or {})}
        run_env[builtin_verify.PUSH_BASE_ENV] = pushed.base or "0" * len(pushed.sha)
        run_env[builtin_verify.PUSH_HEAD_ENV] = pushed.sha
        rc, received_sig = _run_subprocess_forwarding(argv, cwd=tmp, env=run_env)
        return 128 + received_sig if received_sig is not None else rc


def _plan_names(value: object, what: str) -> list[str]:
    """`value` as names that can be joined with commas, or ValueError."""
    if not isinstance(value, list):
        raise ValueError(f"{what} is not a list")
    names: list[str] = []
    for name in cast(list[object], value):
        if not isinstance(name, str) or not name or "," in name:
            raise ValueError(f"{what} has {name!r}, not a name")
        names.append(name)
    return names


def _plan_selection(text: str, base: str) -> list[str] | None:
    """The run that the plan `text` (the check contract's JSON) selects: `--checks` or `--suites` with its names,
    nothing when it names neither, or None for the full gate. ValueError when it is no such plan."""
    data: object = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("the plan is not an object")
    plan = cast(dict[str, object], data)
    full, rows = plan.get("full"), plan.get("checks")
    if not isinstance(full, bool):
        raise ValueError("full is not true or false")
    if not isinstance(rows, list):
        raise ValueError("checks is not a list")
    checks = _plan_names([cast(dict[str, object], row).get("id") if isinstance(row, dict) else None
                          for row in cast(list[object], rows)], "checks")
    suites = _plan_names(plan.get("suites", []), "suites")
    unowned = plan.get("unowned", [])
    if not isinstance(unowned, list):
        raise ValueError("unowned is not a list")
    capabilities = plan.get("capabilities")
    takes_base = capabilities is not None and "base" in _plan_names(capabilities, "capabilities")
    if full or unowned:
        return None
    if checks:
        return ["--checks", ",".join(checks), *(["--base", base] if takes_base else [])]
    return ["--suites", ",".join(suites)] if suites else []


def _scoped_verify_argv(verifier: str, base: str, cwd: Path, env: Mapping[str, str]) -> list[str] | None:
    """What a custom verifier runs for the changes since `base`, by its own plan (`_plan_selection`). A verifier that
    answers no usable plan gets the full gate, as for a full plan."""
    rc, out, err = verify.run_captured([verifier, "--changed", "--base", base, "--plan", "--json"], cwd, dict(env))
    try:
        if rc != 0:
            raise ValueError(f"exit {rc}")
        return _plan_selection(out, base)
    except ValueError as error:
        print(f"pre-push: the verifier gave no usable plan ({error}), so the full gate runs\n{err}".rstrip(),
              file=sys.stderr, flush=True)
        return None


def _verify_sha_in_worktree(
    root: Path,
    common: str,
    project: config.Config,
    sha: str,
    target_refs: set[str],
    env: Mapping[str, str],
) -> int:
    with _sha_worktree(root, common, sha, env) as tmp:
        print(f"pre-push: verifying {sha[:10]} in clean worktree {tmp}", flush=True)
        print("pre-push: skip once with git push --no-verify", flush=True)
        tree_cfg = builtin_verify.checkout_config(tmp, project)
        promoted_refs = {f"refs/heads/{b}" for b in tree_cfg.promoted}
        pushing_promoted = bool(target_refs & promoted_refs)
        merge_base: str | None = None
        if not pushing_promoted and tree_cfg.promoted:
            merge_base = _git_clean(root, env, "merge-base", sha, f"origin/{tree_cfg.promoted[0]}")

        full_run = pushing_promoted or not merge_base
        if tree_cfg.uses_builtin_verify:
            verify_argv = _builtin_verify_argv(tmp, tree_cfg)
            if not full_run and merge_base is not None:
                verify_argv.extend(["--changed", "--base", merge_base, "--keep-going"])
            else:
                verify_argv.append("--keep-going")
            run_env = builtin_verify.python_module_env(env)
        else:
            verify_argv = [str(tmp / tree_cfg.verify)]
            run_env = dict(env)
            if not full_run and merge_base is not None:
                partial_env = {**env, stamp.PARTIAL_RUN_ENV: common}
                scope = _scoped_verify_argv(verify_argv[0], merge_base, tmp, partial_env)
                if scope == []:
                    print(f"pre-push: no check covers what {sha[:10]} changes", flush=True)
                    return 0
                full_run = scope is None
                if scope is not None:
                    verify_argv.extend(scope)
                    run_env = partial_env
            verify_argv.append("--keep-going")
        # A custom verifier always gets its `--jobs`: without it a script may take the run for one by hand.
        # The lease may be another commit's, which asked for more.
        if tree_cfg.check_slots or not tree_cfg.uses_builtin_verify:
            jobs = tree_cfg.pre_push_slots
            verify_argv.extend(["--jobs", str(min(jobs, slots.lease_count() or jobs))])

        if tree_cfg.uses_builtin_verify:
            rc, received_sig = _run_subprocess_forwarding(verify_argv, cwd=tmp, env=run_env)
        else:
            t0 = time.monotonic()
            rc, received_sig, report_output = _run_subprocess_tee(verify_argv, cwd=tmp, env=run_env)
            elapsed = time.monotonic() - t0
            _, report = verify.report_of(report_output)
            if report is not None:
                checks_rows, _, _, report_errors = verify.parse_report_checks(report)
                if checks_rows:
                    failures.name_failed_tests(checks_rows, tmp)
                tree = _git_clean(root, env, "rev-parse", sha + "^{tree}") or verify.DIRTY_TREE
                clean = bool(stamp.TREE_RE.fullmatch(tree))
                env_state = next((val for name in tree_cfg.names("STATE") if (val := env.get(name))), None)
                store = state.Store(tree_cfg, Path(os.path.expanduser(env_state)) if env_state else None)
                verify.archive_report_summary(
                    store,
                    report,
                    phase="pre-push",
                    label=f"pre-push-{sha[:10]}",
                    tree=tree,
                    clean=clean,
                    exit_code=(128 + received_sig) if received_sig is not None else rc,
                    seconds=elapsed,
                    sha=sha[:10],
                    mode="full" if full_run else "changed",
                    report_errors=report_errors,
                )
        if received_sig is not None:
            print(f"\npre-push: interrupted (signal {received_sig}); nothing was pushed.", file=sys.stderr)
            return 128 + received_sig
        if rc != 0:
            print(f"\npre-push: verification failed on {sha[:10]}; nothing was pushed.", file=sys.stderr)
            return rc
        return 0


def run_pre_push(
    stdin_text: str,
    remote_args: Sequence[str],
    project: config.Config,
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Execute the clean-worktree pre-push gate for refs read from `stdin_text`."""
    cleaned = clean_git_env(env)
    here = cwd or Path.cwd()
    top = _git_clean(here, cleaned, "rev-parse", "--show-toplevel")
    if not top:
        print("pre-push: not in a Git checkout; nothing was pushed.", file=sys.stderr)
        return 1
    root = Path(top)
    common_raw = _git_clean(root, cleaned, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common_raw:
        print("pre-push: cannot resolve Git common directory; nothing was pushed.", file=sys.stderr)
        return 1
    common = os.path.realpath(common_raw)
    local_project = builtin_verify.checkout_config(root, project)

    pushed = parse_pushed_refs(stdin_text)
    if not pushed:
        return 0

    ui_rc = _check_review_ui(root, common, local_project, stdin_text, remote_args, cleaned)
    if ui_rc != 0:
        return ui_rc
    tickets_rc = _check_ticket_outcomes(root, common, local_project, stdin_text, remote_args, cleaned)
    if tickets_rc != 0:
        return tickets_rc

    remote = remote_args[0] if remote_args else "origin"
    try:
        to_scan = push_ranges(root, local_project, parse_pushed_ranges(stdin_text), remote, cleaned)
        configs = {sha: commit_config(root, sha, local_project, cleaned) for sha, _ in pushed}
    except LaneError as error:
        print(f"pre-push: {error}; nothing was pushed.", file=sys.stderr)
        return 1

    remaining: list[tuple[str, set[str]]] = []
    for sha, target_refs in pushed:
        rules = configs[sha]
        released = {f"refs/heads/{branch}" for branch in rules.released}
        checked = stamp.check_tree(str(root), common, sha, stamp_file=rules.stamp_file, md_source=rules.md_source,
                                   platform=stamp.PLATFORM if target_refs & released else None, env=cleaned)
        if checked.verified:
            print(f"pre-push: {sha[:10]} already verified (stamped)", flush=True)
            continue
        remaining.append((sha, target_refs))

    if not remaining and not to_scan:
        return 0

    leased_rc = _lease_pre_push(
        root, local_project, stdin_text, remote_args, cleaned, [configs[sha] for sha, _ in remaining],
        max((pushed_range.jobs() for pushed_range in to_scan), default=0),
    )
    if leased_rc is not None:
        return leased_rc

    try:
        for pushed_range in to_scan:
            print(f"pre-push: per-push steps on {pushed_range.text()}", flush=True)
            rc = run_push_steps(root, common, pushed_range, cleaned)
            if rc >= 128:
                print(f"\npre-push: interrupted (signal {rc - 128}); nothing was pushed.", file=sys.stderr)
                return rc
            if rc != 0:
                print(f"\npre-push: per-push steps failed on {pushed_range.text()}; nothing was pushed.",
                      file=sys.stderr)
                return rc
        for sha, target_refs in remaining:
            rc = _verify_sha_in_worktree(root, common, local_project, sha, target_refs, cleaned)
            if rc != 0:
                return rc
    except LaneError as error:
        print(f"pre-push: {error}; nothing was pushed.", file=sys.stderr)
        return 1
    return 0


def command(args: Any, project: config.Config = config.DEFAULT) -> int:
    """CLI handler for `lanefather hooks <sync|install|pre-push>`."""
    action: str = args.action
    as_json: bool = bool(getattr(args, "json", False))
    check: bool = bool(getattr(args, "check", False))
    force: bool = bool(getattr(args, "force", False))

    if action == "install" and check:
        raise LaneUsageError("--check goes with 'hooks sync', not 'hooks install'")
    if action == "pre-push" and (check or force or as_json):
        raise LaneUsageError("'hooks pre-push' does not take --check, --force, or --json")
    if action in ("sync", "install") and getattr(args, "remote_args", None):
        raise LaneUsageError(f"'hooks {action}' takes no positional arguments")

    if action == "pre-push":
        stdin_text = sys.stdin.read()
        remote_args = list(getattr(args, "remote_args", None) or ())
        return run_pre_push(stdin_text, remote_args, project)

    root = _repo_root(Path.cwd())
    local_project = builtin_verify.checkout_config(root, project)

    if action == "sync":
        result = sync_hooks(root, local_project, check=check, force=force)
        deprecation = local_project.tickets.deprecation()
        if check and deprecation:
            print(f"hooks: warning: {deprecation}", file=sys.stderr)
        if as_json:
            print(json.dumps(result))
        elif check:
            if result["ok"]:
                print(f"hooks: up to date in {result['hooks_dir']}")
            else:
                print(f"hooks: drift in {', '.join(result['drifted'])}", file=sys.stderr)
        else:
            parts: list[str] = []
            if result["written"]:
                parts.append(f"synced {', '.join(result['written'])}")
            if result["unchanged"]:
                parts.append(f"unchanged {', '.join(result['unchanged'])}")
            if result["removed"]:
                parts.append(f"removed {', '.join(result['removed'])}")
            print("hooks: " + ("; ".join(parts) if parts else "nothing to do"))
        return 0 if result["ok"] or not check else 1

    if action == "install":
        result = install_hooks(root, local_project, force=force)
        if as_json:
            print(json.dumps(result))
        else:
            print(f"hooks: installed in {result['hooks_dir']} (core.hooksPath={result['hooks_path_configured']})")
        return 0

    raise LaneUsageError(f"unknown hooks action {action!r}")
