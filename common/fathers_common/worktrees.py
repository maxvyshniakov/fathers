"""Shared Git worktree helpers: NUL-delimited porcelain parser (fathers#283) and scoped `.git/worktrees/<admin>`
pruner (fathers#300).

Used by Spawnfather, Lanefather, and `tools/prepush.py` so lock/prunable reasons, non-UTF-8 or weird paths, symlink
and FIFO guards, and isolation invariants behave identically across tools.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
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
_T3_ORIGIN_BASES: tuple[str, ...] = (
    "refs/remotes/origin/HEAD",
    "refs/remotes/origin/main",
    "refs/remotes/origin/master",
    "refs/remotes/origin/dev",
)
_T3_LOCAL_BASES: tuple[str, ...] = ("refs/heads/main", "refs/heads/master", "refs/heads/dev")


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


def t3_worktrees_root() -> Path:
    """T3 Code's managed worktrees root (`$T3_HOME/worktrees` or `~/.t3/worktrees`, fathers#278)."""
    raw = os.environ.get("T3_HOME")
    base = Path(raw).expanduser() if raw else Path.home() / ".t3"
    return base / "worktrees"


@dataclass(frozen=True, slots=True)
class T3MultiRepoThread:
    """One multi-repo T3 Code thread directory (`<T3 root>/<project>/t3-<id>/<repo>`) and its sibling repos."""

    thread_dir: str
    repo_dir: str
    siblings: tuple[str, ...] = ()
    unreadable: tuple[str, ...] = ()


def t3_multi_repo_thread_dir(
    path: str | os.PathLike[str],
    *,
    t3_root: str | os.PathLike[str] | None = None,
) -> str | None:
    """Return the anchored `<T3 root>/<project>/t3-<id>` directory when `path` has the exact multi-repo T3
    worktree shape `<T3 root>/<project>/t3-<id>/<repo>`, else `None` (fathers#310).

    Pure path-structure check (safe for missing/prunable worktrees and avoids `fnmatch` globs across `/`).
    Handles both a normal `<project>` directory and a symlinked `<project>` directory under `<T3 root>`, and
    respects `$T3_HOME` when `t3_root` is omitted.
    """
    raw = os.fsdecode(path).rstrip("/")
    if not raw:
        return None
    parent_dir, repo_name = os.path.split(raw)
    if not parent_dir or repo_name in ("", ".", ".."):
        return None
    gp_dir, thread_name = os.path.split(parent_dir.rstrip("/"))
    if not gp_dir or not thread_name.startswith("t3-") or thread_name == "t3-":
        return None
    root_path = Path(os.fsdecode(t3_root)) if t3_root is not None else t3_worktrees_root()
    root_real = os.path.realpath(os.fsdecode(root_path))
    gp_clean = gp_dir.rstrip("/")
    gp_real = os.path.realpath(gp_clean)
    try:
        rel = Path(gp_real).relative_to(root_real)
    except ValueError:
        rel = None
    if rel is not None and len(rel.parts) == 1 and rel.parts[0] not in ("", ".", ".."):
        return os.path.join(gp_real, thread_name)
    # Lexical match when `<project>` itself is a symlink under `<T3 root>` (e.g. moved to another disk).
    gp_parent, project_name = os.path.split(gp_clean)
    if gp_parent and project_name not in ("", ".", "..") and os.path.realpath(gp_parent) == root_real:
        lex_thread = os.path.join(root_real, project_name, thread_name)
        if os.path.islink(lex_thread) or not os.path.isdir(gp_real):
            return lex_thread
        return os.path.join(gp_real, thread_name)
    # Reverse symlink match: `<project>` symlink existed before `git worktree add`, so git recorded the resolved target.
    if os.path.isdir(root_real):
        with contextlib.suppress(OSError), os.scandir(root_real) as entries:
            for entry in entries:
                with contextlib.suppress(OSError):
                    if entry.is_symlink() and os.path.realpath(entry.path) == gp_real:
                        return os.path.join(gp_real, thread_name)
    return None


def inspect_t3_multi_repo_thread(
    path: str | os.PathLike[str],
    *,
    t3_root: str | os.PathLike[str] | None = None,
) -> T3MultiRepoThread | None:
    """Inspect a multi-repo T3 Code thread worktree and enumerate sibling Git repo/worktree directories inside
    the same `t3-<id>/` folder (fathers#310).

    Fails closed via `unreadable` when `thread_dir` is a symlink/unreadable, when any sibling entry is a symlink,
    or when probing a sibling directory's `.git` raises an unexpected `OSError`. Regular files directly in
    `thread_dir` (such as `.DS_Store`) and non-Git subdirectories are skipped.
    """
    thread_dir = t3_multi_repo_thread_dir(path, t3_root=t3_root)
    if thread_dir is None:
        return None
    raw = os.fsdecode(path).rstrip("/")
    repo_name = os.path.basename(raw)
    repo_candidate = os.path.join(thread_dir, repo_name)
    repo_dir = os.path.realpath(repo_candidate) if os.path.exists(repo_candidate) else repo_candidate
    if os.path.islink(thread_dir) or not os.path.isdir(thread_dir):
        return T3MultiRepoThread(thread_dir=thread_dir, repo_dir=repo_dir, unreadable=(thread_dir,))
    try:
        with os.scandir(thread_dir) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError:
        return T3MultiRepoThread(thread_dir=thread_dir, repo_dir=repo_dir, unreadable=(thread_dir,))

    siblings: list[str] = []
    unreadable: list[str] = []
    for entry in entries:
        if entry.name == repo_name:
            continue
        try:
            is_link = entry.is_symlink()
            is_dir = False if is_link else entry.is_dir(follow_symlinks=False)
        except OSError:
            unreadable.append(entry.path)
            continue
        if is_link:
            unreadable.append(entry.path)
            continue
        if not is_dir:
            continue
        git_marker = os.path.join(entry.path, ".git")
        try:
            os.lstat(git_marker)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                continue
            unreadable.append(entry.path)
            continue
        siblings.append(os.path.realpath(entry.path))
    return T3MultiRepoThread(
        thread_dir=thread_dir,
        repo_dir=repo_dir,
        siblings=tuple(siblings),
        unreadable=tuple(unreadable),
    )


def _run_git_readonly(repo: str, *args: str, timeout: float = 10.0) -> tuple[int | None, str]:
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", repo, *args],
            capture_output=True,
            encoding="utf-8",
            errors="surrogateescape",
            timeout=timeout,
        )
        return proc.returncode, proc.stdout
    except (OSError, subprocess.SubprocessError):
        return None, ""


def _sibling_default_bases(repo: str) -> list[str] | None:
    code, out = _run_git_readonly(repo, "for-each-ref", "--format=%(refname)", "refs/remotes/origin/", "refs/heads/")
    if code != 0:
        return None
    refs = set(out.split())
    if not any(ref.startswith("refs/remotes/origin/") for ref in refs):
        return [ref for ref in _T3_LOCAL_BASES if ref in refs]
    found: list[str] = []
    for name in _T3_ORIGIN_BASES:
        target = name
        if name.endswith("/HEAD"):
            sym_code, sym_out = _run_git_readonly(repo, "symbolic-ref", "-q", name)
            target = sym_out.strip() if sym_code == 0 else ""
        if target in refs and target not in found:
            found.append(target)
    return found


def _default_is_merged(repo: str, commit: str, targets: Sequence[str]) -> bool:
    for target in targets:
        code, _ = _run_git_readonly(repo, "merge-base", "--is-ancestor", commit, target)
        if code == 0:
            return True
    return False


def t3_thread_sibling_refusal(
    thread: T3MultiRepoThread,
    *,
    idle_seconds: float | None = None,
    now: float | None = None,
    is_merged: Callable[[str, str, Sequence[str]], bool] | None = None,
    is_dead_lock: Callable[[str], bool] | None = None,
) -> str | None:
    """Return a refusal reason if any sibling repo in `thread` is unreadable, locked, marked `.keep`, dirty,
    unmerged into its own repo's bases, or active within `idle_seconds`; else `None` (fathers#310)."""
    if thread.unreadable:
        bad = os.path.basename(thread.unreadable[0]) or thread.unreadable[0]
        return f"multi-repo T3 thread has unreadable sibling {bad}"
    now_ts = time.time() if now is None else now
    merged_fn = is_merged or _default_is_merged
    for sib in thread.siblings:
        name = os.path.basename(sib) or sib
        if os.path.lexists(os.path.join(sib, ".keep")):
            return f"multi-repo T3 sibling {name} has .keep"
        top_code, top_out = _run_git_readonly(sib, "rev-parse", "--show-toplevel")
        top = top_out.strip() if top_code == 0 else ""
        if not top or os.path.realpath(top) != os.path.realpath(sib):
            return f"multi-repo T3 sibling {name} is unreadable"
        code, out = _run_git_readonly(sib, "rev-parse", "--absolute-git-dir")
        gitdir = out.strip() if code == 0 else ""
        if not gitdir:
            return f"multi-repo T3 sibling {name} is unreadable"
        lock_path = os.path.join(gitdir, "locked")
        if os.path.lexists(lock_path):
            dead = False
            if is_dead_lock is not None:
                try:
                    reason = Path(lock_path).read_text(encoding="utf-8", errors="replace").strip()
                    dead = bool(reason) and is_dead_lock(reason)
                except OSError:
                    dead = False
            if not dead:
                return f"multi-repo T3 sibling {name} is locked"
        if idle_seconds is not None:
            since = max(0.0, now_ts - worktree_activity(sib, gitdir=gitdir))
            if since < idle_seconds:
                return (
                    f"multi-repo T3 sibling {name} active {since / 3600:.1f} h ago "
                    f"(under {idle_seconds / 3600:.0f} h)"
                )
        st_code, st_out = _run_git_readonly(sib, "status", "--porcelain", "-z")
        if st_code != 0:
            return f"multi-repo T3 sibling {name} git status failed"
        if st_out:
            return f"multi-repo T3 sibling {name} has uncommitted or untracked changes"
        sib_bases = _sibling_default_bases(sib)
        if sib_bases is None:
            return f"multi-repo T3 sibling {name} is unreadable"
        if not sib_bases:
            return f"multi-repo T3 sibling {name} has no base to compare with"
        head_code, _ = _run_git_readonly(sib, "rev-parse", "--verify", "-q", "HEAD^{commit}")
        if head_code != 0 or not merged_fn(sib, "HEAD", sib_bases):
            return f"multi-repo T3 sibling {name} has unmerged commits"
    return None
