"""Shared Git worktree helpers: NUL-delimited porcelain parser (fathers#283) and scoped `.git/worktrees/<admin>`
pruner (fathers#300).

Used by Spawnfather, Lanefather, and `tools/prepush.py` so lock/prunable reasons, non-UTF-8 or weird paths, symlink
and FIFO guards, and isolation invariants behave identically across tools.
"""
from __future__ import annotations

from collections.abc import Callable
import contextlib
from dataclasses import dataclass
import errno
import os
from pathlib import Path
import shutil
import stat
import subprocess
import time

PORCELAIN_Z_ARGS: tuple[str, ...] = ("-c", "core.quotePath=false", "worktree", "list", "--porcelain", "-z")


@dataclass(frozen=True, slots=True)
class PorcelainWorktree:
    """One stanza from `git -c core.quotePath=false worktree list --porcelain -z`."""

    listed: str
    head: str = ""
    branch: str | None = None
    bare: bool = False
    detached: bool = False
    locked: str | None = None
    prunable: str | None = None


def parse_worktree_porcelain_z(text: str) -> list[PorcelainWorktree]:
    """Parse stdout of `git -c core.quotePath=false worktree list --porcelain -z`.

    Splits strictly on NUL (`\\0`) without stripping `text` or individual records, preserving embedded newlines in
    paths and in `locked`/`prunable` reasons. `locked` and `prunable` are `None` when absent, `""` when present
    without a reason, or the exact reason string.
    """
    found: list[PorcelainWorktree] = []
    listed: str | None = None
    head = ""
    branch: str | None = None
    bare = False
    detached = False
    locked: str | None = None
    prunable: str | None = None

    def flush() -> None:
        nonlocal listed, head, branch, bare, detached, locked, prunable
        if listed is not None:
            found.append(
                PorcelainWorktree(
                    listed=listed,
                    head=head,
                    branch=branch,
                    bare=bare,
                    detached=detached,
                    locked=locked,
                    prunable=prunable,
                )
            )
        listed = None
        head = ""
        branch = None
        bare = False
        detached = False
        locked = None
        prunable = None

    for record in text.split("\0"):
        if record == "":
            flush()
        elif record.startswith("worktree "):
            if listed is not None:
                flush()
            listed = record[len("worktree "):]
        elif record.startswith("HEAD "):
            head = record[len("HEAD "):]
        elif record.startswith("branch "):
            branch = record[len("branch "):].removeprefix("refs/heads/")
        elif record == "bare":
            bare = True
        elif record == "detached":
            detached = True
        elif record == "locked":
            locked = ""
        elif record.startswith("locked "):
            locked = record[len("locked "):]
        elif record == "prunable":
            prunable = ""
        elif record.startswith("prunable "):
            prunable = record[len("prunable "):]

    flush()
    return found


WorktreeAdminPredicate = Callable[[str, str], bool]


@dataclass(frozen=True, slots=True)
class PrunedWorktreeAdmin:
    """One stale `.git/worktrees/<admin_name>` entry matched (and removed unless `dry_run=True`)."""

    admin_name: str
    admin_dir: Path
    worktree_path: str


@dataclass(frozen=True, slots=True)
class WorktreeAdminPruneError:
    """An `OSError` raised while removing a matched stale `.git/worktrees/<admin_name>` entry."""

    admin_name: str
    admin_dir: Path
    worktree_path: str
    error: OSError


@dataclass(frozen=True, slots=True)
class WorktreeAdminPruneResult:
    """Outcome of `prune_worktree_admin_entries`."""

    pruned: tuple[PrunedWorktreeAdmin, ...] = ()
    errors: tuple[WorktreeAdminPruneError, ...] = ()


def _confirmed_absent(path: str | os.PathLike[str]) -> bool:
    """True only when `os.lstat` confirms `ENOENT` or `ENOTDIR`; other `OSError`s (`EACCES`, `EIO`, `ELOOP`) fail
    closed so unreadable or circular-symlink paths are never treated as missing."""
    try:
        os.lstat(path)
    except OSError as exc:
        return exc.errno in (errno.ENOENT, errno.ENOTDIR)
    return False


def prune_worktree_admin_entries(
    common_dir: str | os.PathLike[str],
    predicate: WorktreeAdminPredicate,
    *,
    dry_run: bool = False,
) -> WorktreeAdminPruneResult:
    """Inspect `<common_dir>/worktrees/*` and remove stale admin entries matched by `predicate`.

    Never follows symlinked `worktrees/` or `<admin>` directories, honours dangling-symlink `locked` markers,
    reads `gitdir` only when it is a regular file (`lstat` + `S_ISREG`), preserves `symlink/..` segments for
    kernel traversal, and evaluates `predicate(admin_name, wt_path)` before `os.lstat(wt_path)` so unrelated
    external mounts and `ELOOP` loops are never probed.
    """
    worktrees_dir = Path(common_dir) / "worktrees"
    if worktrees_dir.is_symlink() or not worktrees_dir.is_dir():
        return WorktreeAdminPruneResult()
    try:
        entries = sorted(worktrees_dir.iterdir())
    except OSError:
        return WorktreeAdminPruneResult()

    pruned: list[PrunedWorktreeAdmin] = []
    errors: list[WorktreeAdminPruneError] = []
    for admin_dir in entries:
        if admin_dir.is_symlink() or not admin_dir.is_dir():
            continue
        if not _confirmed_absent(admin_dir / "locked"):
            continue
        gitdir_file = admin_dir / "gitdir"
        try:
            st = os.lstat(gitdir_file)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        try:
            raw_gitdir = os.fsdecode(gitdir_file.read_bytes()).rstrip("\r\n")
        except OSError:
            continue
        if not raw_gitdir or "\n" in raw_gitdir or "\r" in raw_gitdir or "\x00" in raw_gitdir:
            continue
        gitdir_path = Path(raw_gitdir) if os.path.isabs(raw_gitdir) else (admin_dir / raw_gitdir)
        if gitdir_path.name != ".git" or gitdir_path.parent.name in ("", ".", ".."):
            continue
        wt_path = os.fsdecode(gitdir_path.parent)
        if not predicate(admin_dir.name, wt_path):
            continue
        if not _confirmed_absent(wt_path):
            continue
        if not dry_run:
            try:
                shutil.rmtree(admin_dir)
            except OSError as exc:
                if not _confirmed_absent(admin_dir):
                    errors.append(WorktreeAdminPruneError(admin_dir.name, admin_dir, wt_path, exc))
                    continue
        pruned.append(PrunedWorktreeAdmin(admin_dir.name, admin_dir, wt_path))
    return WorktreeAdminPruneResult(pruned=tuple(pruned), errors=tuple(errors))


def _build_target_matchers(*target_paths: str | os.PathLike[str]) -> tuple[set[str], set[str]]:
    names: set[str] = set()
    candidates: set[str] = set()
    for target_path in target_paths:
        raw = os.fsdecode(target_path)
        if not raw:
            continue
        p = Path(raw)
        if p.name in ("", ".", ".."):
            continue
        names.add(p.name)
        p_str = os.fsdecode(p)
        candidates.add(p_str)
        try:
            real_parent = os.path.realpath(os.fsdecode(p.parent))
        except OSError:
            continue
        candidates.add(os.path.join(real_parent, p.name))
    return names, candidates


def _predicate_from_matchers(names: set[str], candidates: set[str]) -> WorktreeAdminPredicate:
    def _matches(_admin_name: str, wt_path: str) -> bool:
        wt_p = Path(wt_path)
        if wt_p.name not in names:
            return False
        if wt_path in candidates:
            return True
        try:
            real_parent = os.path.realpath(os.fsdecode(wt_p.parent))
        except OSError:
            return False
        return os.path.join(real_parent, wt_p.name) in candidates

    return _matches


def worktree_target_predicate(*target_paths: str | os.PathLike[str]) -> WorktreeAdminPredicate:
    """Return a `WorktreeAdminPredicate` matching only admin entries whose worktree path equals one of `target_paths`.

    Uses a pure-string basename gate before `realpath` so unrelated `ELOOP` or external entries incur zero syscalls.
    """
    names, candidates = _build_target_matchers(*target_paths)
    return _predicate_from_matchers(names, candidates)


def prune_worktree_admin_for_paths(
    common_dir: str | os.PathLike[str],
    *target_paths: str | os.PathLike[str],
    dry_run: bool = False,
) -> WorktreeAdminPruneResult:
    """Remove stale `.git/worktrees/<admin>` entries pointing to any of `target_paths`."""
    names, candidates = _build_target_matchers(*target_paths)
    if not candidates:
        return WorktreeAdminPruneResult()
    return prune_worktree_admin_entries(common_dir, _predicate_from_matchers(names, candidates), dry_run=dry_run)


def nested_repository(path: str | os.PathLike[str]) -> str | None:
    """The first Git repository or worktree (a `.git` file or directory) below `path`'s top, ignored folders
    included: removing `path` would delete it."""
    root = os.fsdecode(path)
    for folder, directories, files in os.walk(root):
        if folder == root:
            directories[:] = [d for d in directories if d != ".git"]
            continue
        if ".git" in directories or ".git" in files:
            return os.path.relpath(folder, root)
    return None


def worktree_activity(
    path: str | os.PathLike[str],
    *,
    gitdir: str | os.PathLike[str] | None = None,
) -> float:
    """Latest `mtime` across `path` and its Git metadata (`HEAD`, `index`, `logs/HEAD`); when
    `git rev-parse --absolute-git-dir` fails or `gitdir` is empty, falls back to `path`'s `mtime` (or `time.time()`
    if none of the candidate paths can be statted)."""
    root = os.fsdecode(path)
    resolved_gitdir: str
    if gitdir is not None:
        resolved_gitdir = os.fsdecode(gitdir).strip()
    else:
        try:
            proc = subprocess.run(
                ["git", "-C", root, "rev-parse", "--absolute-git-dir"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            resolved_gitdir = proc.stdout.strip() if proc.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            resolved_gitdir = ""
    candidates = [root] + (
        [os.path.join(resolved_gitdir, name) for name in ("HEAD", "index", "logs/HEAD")]
        if resolved_gitdir
        else []
    )
    times: list[float] = []
    for candidate in candidates:
        with contextlib.suppress(OSError):
            times.append(os.stat(candidate).st_mtime)
    return max(times, default=time.time())
