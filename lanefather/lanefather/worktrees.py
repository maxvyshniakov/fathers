"""The worktrees lanefather makes and removes: a base checkout for a red check's rerun, the post-merge smoke's
checkouts, the batch gate's worktree, a review's checkout; and the lane's own build directories under the cache.

  <main checkout>/.claude/worktrees/smoke-<n>     one per running smoke, kept warm between smokes (#573)
  <main checkout>/.claude/worktrees/batch-gate    promote's, one promote at a time (#454)
  <lane scratch>/base-<sha>                       a red check's base rerun (#568), removed on every exit path
  <state>/reviews/<label>-checkout-<pid>          a review's checkout at the lane tip
"""
from __future__ import annotations

from collections.abc import Generator
import contextlib
import fcntl
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any

from fathers_common.reviews import (
    parse_review_checkout_name,
    review_checkout_glob,
    review_checkout_name,
)
from fathers_common.worktrees import prune_worktree_admin_for_paths

from . import config, review_record, state
from .errors import LaneError
from .gitops import common_dir, git, git_ok, main_checkout, normalize_tmpdir, worktree_list

GATE_WORKTREE = "batch-gate"
SMOKE_WORKTREE = "smoke"
RELEASE_WORKTREE_PREFIX = "release-"
_SMOKE_NAME_RE = re.compile(rf"{re.escape(SMOKE_WORKTREE)}-\d+")
BUN_INSTALL_TIMEOUT = 120


def worktrees_root_from_main(main: str, project: config.Config | None = None) -> Path:
    root = Path((project or config.DEFAULT).worktrees_root)
    return root if root.is_absolute() else Path(main) / root


def worktrees_root(common: str, project: config.Config | None = None) -> Path:
    return worktrees_root_from_main(main_checkout(common), project)


def t3_worktrees_root() -> Path:
    """T3 Code's managed worktrees root (`$T3_HOME/worktrees` or `~/.t3/worktrees`, fathers#278)."""
    raw = os.environ.get("T3_HOME")
    base = Path(raw).expanduser() if raw else Path.home() / ".t3"
    return base / "worktrees"


def _root_unsafe_reason(resolved: str, main_real: str, state_real: str | None) -> str | None:
    if resolved == "/":
        return "resolves to '/'"
    if resolved == main_real or main_real.startswith(resolved + "/"):
        return f"equals or contains the main checkout {main_real}"
    if state_real is not None and (
        resolved == state_real
        or state_real.startswith(resolved + "/")
        or resolved.startswith(state_real + "/")
    ):
        return f"overlaps the lane state directory {state_real}"
    return None


def gc_candidate_roots(
    main: str,
    project: config.Config | None = None,
    *,
    state_dir: str | Path | None = None,
) -> tuple[str, ...]:
    """Deduplicated realpath strings of directories under which `gc` may collect linked worktrees (fathers#278):
    `worktrees_root_from_main`, `<main>/.claude/worktrees`, `t3_worktrees_root()`, and `[gc] roots`."""
    cfg = project or config.DEFAULT
    main_real = os.path.realpath(main)
    state_real = os.path.realpath(state_dir) if state_dir is not None else None
    repo_name = os.path.basename(main_real)
    roots: list[str] = []
    for builtin in (
        worktrees_root_from_main(main_real, cfg),
        Path(main_real) / ".claude" / "worktrees",
        t3_worktrees_root(),
    ):
        resolved = os.path.realpath(builtin)
        if _root_unsafe_reason(resolved, main_real, state_real) is None:
            roots.append(resolved)
    for raw_root in cfg.gc_roots:
        expanded = os.path.expanduser(raw_root.replace("{repo}", repo_name))
        candidate = expanded if os.path.isabs(expanded) else os.path.join(main_real, expanded)
        resolved = os.path.realpath(candidate)
        unsafe = _root_unsafe_reason(resolved, main_real, state_real)
        if unsafe is not None:
            raise LaneError(f"{config.CONFIG_NAME}: [gc] roots entry {raw_root!r} {unsafe}")
        roots.append(resolved)
    return tuple(dict.fromkeys(roots))


def ensure_claude_excluded(common: str, worktree_path: str | Path) -> bool:
    """When `worktree_path` lives under `<main>/.claude/worktrees/`, ensure `.claude/worktrees/` is listed in
    `<common>/info/exclude` (unless already ignored by Git) so `git status` and publish checks do not report
    managed worktrees as untracked without hiding `.claude/` files outside `worktrees/`."""
    main = Path(os.path.realpath(main_checkout(common)))
    claude_worktrees = main / ".claude" / "worktrees"
    try:
        Path(os.path.realpath(worktree_path)).relative_to(claude_worktrees)
    except ValueError:
        return False
    if git_ok(str(main), "check-ignore", "-q", ".claude/worktrees/"):
        return False
    exclude = Path(common) / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    entries = {line.strip() for line in existing.splitlines() if line.strip() and not line.lstrip().startswith("#")}
    if entries & {".claude/worktrees/", ".claude/worktrees", "/.claude/worktrees/", "/.claude/worktrees"}:
        return False
    prefix = "" if (not existing or existing.endswith("\n")) else "\n"
    with open(exclude, "a", encoding="utf-8") as handle:
        handle.write(f"{prefix}.claude/worktrees/\n")
    return True


def sync_bun_lock(
    worktree: str,
    old_rev: str | None,
    new_rev: str,
    *,
    bun_cmd: str | None = None,
    timeout: float = BUN_INSTALL_TIMEOUT,
) -> str:
    """When `bun.lock` changed between `old_rev` and `new_rev` in `worktree` and `node_modules/` exists there,
    run `bun install --frozen-lockfile` (or warn if `bun` is absent, fails, or times out) so subsequent builds do not
    fail on stale `node_modules`. All messages go to stderr so `--json` stdout stays clean. Returns `"skipped"`,
    `"installed"`, or `"warned"`."""
    if not old_rev or old_rev == new_rev:
        return "skipped"
    wt = Path(worktree)
    if not (wt / "bun.lock").is_file() or not (wt / "node_modules").is_dir():
        return "skipped"
    changed = git(
        worktree, "-c", "core.quotePath=false", "diff", "--name-only", f"{old_rev}..{new_rev}", "--", "bun.lock",
        check=False,
    )
    if not changed:
        return "skipped"
    bun = bun_cmd or shutil.which("bun")
    if not bun:
        print(
            f"lane: warning: bun.lock changed in {worktree} and node_modules exists, but bun is not on PATH; "
            "run 'bun install --frozen-lockfile' before building",
            file=sys.stderr,
            flush=True,
        )
        return "warned"
    try:
        result = subprocess.run(
            [bun, "install", "--frozen-lockfile"],
            cwd=worktree,
            capture_output=True,
            text=True,
            env=normalize_tmpdir(),
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        print(
            f"lane: warning: bun.lock changed in {worktree}, but 'bun install --frozen-lockfile' failed: {error}",
            file=sys.stderr,
            flush=True,
        )
        return "warned"
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()[:3]
        summary = " | ".join(detail) if detail else f"exit {result.returncode}"
        print(
            f"lane: warning: bun.lock changed in {worktree}, but 'bun install --frozen-lockfile' failed "
            f"(exit {result.returncode}): {summary}",
            file=sys.stderr,
            flush=True,
        )
        return "warned"
    print(f"lane: bun.lock changed in {worktree}; ran bun install --frozen-lockfile", file=sys.stderr, flush=True)
    return "installed"


def linked_worktree_paths(worktree: Any) -> set[str]:
    """Resolved paths of all linked (non-main) worktrees registered in `worktree`'s repository."""
    listed = worktree_list(str(worktree))
    return {os.path.realpath(w["path"]) for w in listed[1:] if w.get("path")}


def _prune_admin_entry(common: str, *target_paths: str | Path) -> None:
    """Remove only the `.git/worktrees/<entry>` admin dir whose `gitdir` points strictly to one of `target_paths`.
    Never `stat()`s unrelated worktree paths and spares locked or live entries."""
    prune_worktree_admin_for_paths(common, *target_paths)


def remove_checkout(worktree: Any, path: Path) -> None:
    git(worktree, "worktree", "remove", "--force", "--force", str(path), check=False)
    if os.path.islink(path):
        with contextlib.suppress(OSError):
            os.unlink(path)
    elif path.exists():
        shutil.rmtree(path, ignore_errors=True)
    with contextlib.suppress(LaneError, OSError):
        _prune_admin_entry(common_dir(str(worktree)), path)


@contextlib.contextmanager
def base_checkout(record: state.Record, worktree: Any, sha: str) -> Generator[str]:
    """A disposable worktree detached at the lane's base, in the lane's scratch directory, removed on every exit
    path; one that a killed check left behind goes first. done drops the cache partitions that name it."""
    scratch = Path(record["scratch"][0])
    scratch.mkdir(parents=True, exist_ok=True)
    for stale in scratch.glob("base-*"):
        remove_checkout(worktree, stale)
    path = scratch / f"base-{sha[:12]}"
    try:
        git(worktree, "worktree", "add", "-q", "--detach", str(path), sha)
        yield str(path)
    finally:
        remove_checkout(worktree, path)


@contextlib.contextmanager
def smoke_checkout(common: str, merge: str, project: config.Config = config.DEFAULT) -> Generator[str]:
    """A worktree detached at the merge for its post-merge smoke (#573): the first free one of
    <main checkout>/.claude/worktrees/smoke-<n>, which its lock file beside it holds while a smoke runs. Smokes
    overlap, each on its own merge, while the integration worktree moves on; the checkouts stay and keep their builds
    warm for the next smokes, as the batch gate's does."""
    main = main_checkout(common)
    root = worktrees_root(common, project)
    root.mkdir(parents=True, exist_ok=True)
    root_real = os.path.realpath(root)
    listed_entries: dict[str, dict[str, str]] = {}
    for w in worktree_list(main):
        w_path = w.get("path")
        if not w_path:
            continue
        w_listed = w.get("listed", w_path)
        w_anchor = os.path.join(os.path.realpath(os.path.dirname(w_listed)), os.path.basename(w_listed))
        listed_entries[w_anchor] = w
        listed_entries.setdefault(w_path, w)
        base_name = os.path.basename(w_anchor)
        if os.path.dirname(w_anchor) != root_real or not _SMOKE_NAME_RE.fullmatch(base_name):
            continue
        if w.get("locked"):
            continue
        if os.path.lexists(w_listed) or os.path.lexists(w_path):
            continue
        stale_lock = open(root / f".{base_name}.lock", "a")  # noqa: SIM115
        try:
            try:
                fcntl.flock(stale_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            git(main, "worktree", "remove", "--force", "--", w_listed, check=False)
            _prune_admin_entry(common, w_listed, w_path)
            listed_entries.pop(w_anchor, None)
            if listed_entries.get(w_path) is w:
                listed_entries.pop(w_path, None)
        finally:
            stale_lock.close()
    index = 0
    while True:
        path = os.path.join(root_real, f"{SMOKE_WORKTREE}-{index}")
        # Held past this loop for the smoke's whole run; the finally below closes it.
        handle = open(root / f".{SMOKE_WORKTREE}-{index}.lock", "a")  # noqa: SIM115
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            index += 1
            continue
        except BaseException:
            handle.close()
            raise
        if os.path.islink(path):
            # Never dereference or remove a symlink at a smoke slot.
            handle.close()
            index += 1
            continue
        entry = listed_entries.get(path)
        if entry is not None:
            if entry.get("locked") and not os.path.lexists(path):
                # Locked missing smoke worktree: preserve its admin entry and skip the slot.
                handle.close()
                index += 1
                continue
            break
        if not os.path.lexists(path):
            break
        # A directory that is not a worktree is someone else's: leave it.
        handle.close()
        index += 1
    try:
        if entry is not None and not os.path.lexists(path):
            w_listed = entry.get("listed", path)
            w_path = entry.get("path", path)
            git(main, "worktree", "remove", "--force", "--", w_listed, check=False)
            _prune_admin_entry(common, w_listed, w_path)
            entry = None
        if entry is not None:
            prev_head = git(path, "rev-parse", "HEAD", check=False) or None
            git(path, "checkout", "-q", "--force", "--detach", merge)
            # Untracked files an earlier smoke left; ignored build output stays warm.
            git(path, "clean", "-fdq")
            sync_bun_lock(path, prev_head, merge)
        else:
            ensure_claude_excluded(common, path)
            git(main, "worktree", "add", "-q", "--detach", path, merge)
        yield path
    finally:
        handle.close()


def gate_worktree(common: str, sha: str, project: config.Config = config.DEFAULT) -> str:
    """The batch gate's own worktree, detached at the SHA, so lanes keep landing on the integration worktree
    while the gate runs and its builds stay warm from batch to batch."""
    main = main_checkout(common)
    path = os.path.realpath(worktrees_root(common, project) / GATE_WORKTREE)
    if path in {w["path"] for w in worktree_list(main)}:
        # The gate worktree belongs to promote: reset whatever a previous run left in tracked files.
        prev_head = git(path, "rev-parse", "HEAD", check=False) or None
        git(path, "checkout", "-q", "--force", "--detach", sha)
        sync_bun_lock(path, prev_head, sha)
    elif os.path.exists(path):
        raise LaneError(f"{path} exists but is not a worktree of {main}; move it aside")
    else:
        ensure_claude_excluded(common, path)
        git(main, "worktree", "add", "-q", "--detach", path, sha)
    return path


def release_worktree(store: state.Store, common: str, sha: str) -> str:
    """Durable promote/release worktree under `<state_dir>/worktrees/release-<sha10>` (fathers#304).
    Reuses a listed worktree at that path, prunes and re-adds a listed-but-missing one, and refuses
    symlinks or non-worktree paths."""
    main = main_checkout(common)
    if store.directory.is_symlink():
        raise LaneError(f"{store.directory} is a symbolic link; refuse to create release worktree")
    root = store.release_worktrees_dir
    if root.is_symlink():
        raise LaneError(f"{root} is a symbolic link; refuse to create release worktree")
    root.mkdir(parents=True, exist_ok=True)
    target = store.release_worktree_path(sha)
    if target.is_symlink():
        raise LaneError(f"{target} is a symbolic link; refuse to use as release worktree")
    path = os.path.realpath(target)
    listed = worktree_list(main)
    entry = next(
        (w for w in listed[1:] if w["path"] == path or os.path.realpath(w.get("listed", w["path"])) == path),
        None,
    )
    if entry is not None:
        if os.path.isdir(path) and not target.is_symlink():
            prev_head = git(path, "rev-parse", "HEAD", check=False) or None
            git(path, "checkout", "-q", "--force", "--detach", sha)
            sync_bun_lock(path, prev_head, sha)
            return path
        w_listed = entry.get("listed", path)
        git(main, "worktree", "remove", "--force", "--", w_listed, check=False)
        _prune_admin_entry(common, w_listed, entry.get("path", path))
    elif os.path.lexists(target):
        raise LaneError(f"{path} exists but is not a worktree of {main}; move it aside")
    git(main, "worktree", "add", "-q", "--detach", str(target), sha)
    return os.path.realpath(target)


def _safe_getcwd() -> str | None:
    try:
        return os.getcwd()
    except OSError:
        return None


def remove_release_worktree(
    store: state.Store,
    common: str,
    sha: str,
    *,
    caller_cwd: str | None = None,
) -> bool:
    """Remove the durable release worktree for `sha` under `<state_dir>/worktrees/`, pruning its Git
    worktree admin entry. Returns True when a worktree or admin entry was removed."""
    main = main_checkout(common)
    if store.directory.is_symlink() or store.release_worktrees_dir.is_symlink():
        return False
    target = store.release_worktree_path(sha)
    if target.is_symlink():
        raise LaneError(f"{target} is a symbolic link; refuse to remove release worktree")
    path = os.path.realpath(target)
    for check_cwd in (caller_cwd, _safe_getcwd()):
        if not check_cwd:
            continue
        cwd_real = os.path.realpath(check_cwd)
        if cwd_real == path or cwd_real.startswith(path + os.sep):
            print(
                f"lane: warning: keeping release worktree {path} because caller cwd is inside it",
                file=sys.stderr,
            )
            return False
    listed = worktree_list(main)
    entry = next(
        (w for w in listed[1:] if w["path"] == path or os.path.realpath(w.get("listed", w["path"])) == path),
        None,
    )
    if entry is None and not os.path.lexists(target):
        return False
    if entry is not None:
        w_listed = entry.get("listed", path)
        git(main, "worktree", "remove", "--force", "--", w_listed, check=False)
        _prune_admin_entry(common, w_listed, entry.get("path", path))
        if os.path.exists(target) and not target.is_symlink():
            shutil.rmtree(target)
        return True
    return False


def _review_checkout_in_use(
    stale: Path,
    label: str,
    *,
    self_pid: int,
    protected: set[Path],
    pid_liveness: dict[int, bool],
) -> bool:
    """Whether `stale` belongs to another live review process and must not be removed (fathers#60)."""
    if Path(os.path.realpath(stale)) in protected:
        return True
    parsed = parse_review_checkout_name(stale.name)
    if parsed is not None and parsed[0] == label:
        other_pid = parsed[1]
        if other_pid == self_pid:
            return False
        if other_pid in pid_liveness:
            return pid_liveness[other_pid]
        return review_record.alive(other_pid)
    return False


@contextlib.contextmanager
def review_checkout(store: state.Store, main: str, label: str, tip: str) -> Generator[str]:
    """A worktree detached at the reviewed tip, removed on every exit path, so landing and done go on meanwhile.
    Skips checkouts owned by live or still-running superseded review processes (fathers#60)."""
    root = store.reviews_dir
    root.mkdir(parents=True, exist_ok=True)
    self_pid = os.getpid()
    path = root / review_checkout_name(label, self_pid)
    self_real = Path(os.path.realpath(path))
    protected, pid_liveness = review_record.live_checkout_info(store, label)
    for stale in root.glob(review_checkout_glob(label)):
        if Path(os.path.realpath(stale)) != self_real and _review_checkout_in_use(
            stale, label, self_pid=self_pid, protected=protected, pid_liveness=pid_liveness
        ):
            continue
        remove_checkout(main, stale)
    try:
        git(main, "worktree", "add", "-q", "--detach", str(path), tip)
        yield str(path)
    finally:
        remove_checkout(main, path)


# The lane's build directories under the project's cache

def cache_root(project: config.Config | None = None) -> Path:
    current = project or config.DEFAULT
    configured = current.env("BUILD_CACHE")
    if configured:
        return Path(configured)
    base = Path.home() / "Library/Caches" if sys.platform == "darwin" else Path(
        os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / current.cache_name


def lane_targets(lane_id: str, project: config.Config | None = None) -> list[str]:
    """The lane's own build directories (`[lane] targets`, `{id}` replaced) under the cache root."""
    cfg = project or config.DEFAULT
    return [str(cache_root(cfg) / pattern.replace("{id}", lane_id)) for pattern in cfg.lane_targets]


def size(path: str) -> int:
    result = subprocess.run(["du", "-sk", path], capture_output=True, text=True)
    return int(result.stdout.split()[0]) * 1024 if result.returncode == 0 and result.stdout else 0


def dir_bytes(path: Path) -> int:
    """Total byte size of non-directory entries under `path`, without following symlinks or failing on races."""
    if path.is_symlink():
        return 0
    total = 0
    stack: list[Path] = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            total += entry.stat(follow_symlinks=False).st_size
                        elif entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def safe_rmtree(path: Path) -> bool:
    """Remove directory tree `path` without following a top-level symlink, tolerating concurrent `FileNotFoundError`.

    Returns True when `path` was removed, False when it was already absent or a symlink; propagates other `OSError`.
    """
    for attempt in range(2):
        if path.is_symlink():
            return False
        try:
            shutil.rmtree(path)
            return True
        except FileNotFoundError:
            if not os.path.lexists(path):
                return attempt > 0
    return not os.path.lexists(path)


def remove_tree(path: str, protected: list[str]) -> int:
    """`rm -rf` of a shared cache partition (done, under its lock). A lane's own worktree, scratch and build
    directories are Spawnfather's to remove (fathers#171); the shared partitions stay here, cache collection rather
    than a lifetime (fathers#171, decision 3)."""
    path = os.path.realpath(path)
    if not os.path.exists(path):
        return 0
    if any(path == p or p.startswith(path + "/") for p in ["/", *protected]):
        raise LaneError(f"refusing to remove {path}: it holds {', '.join(protected)}")
    freed = size(path)
    shutil.rmtree(path)
    return freed


def shared_partitions(*checkouts: str, project: config.Config | None = None) -> list[Path]:
    """Shared cache partitions (`[lane] cache_partitions` under the cache root, 64-hex directories of a build cache
    such as Straylight's cargo-v2) whose dependency files (`[lane] cache_depfiles`) name a path under the
    checkouts."""
    cfg = project or config.DEFAULT
    name = cfg.cache_partitions
    if not name or not cfg.cache_depfiles:
        return []
    found: list[Path] = []
    for partition in (cache_root(cfg) / name).glob("[0-9a-f]" * 64):
        if not partition.is_dir() or partition.is_symlink():
            continue
        depfiles = [path for pattern in cfg.cache_depfiles for path in partition.glob(pattern)]
        for depfile in depfiles:
            try:
                with open(depfile, errors="replace") as handle:
                    text = handle.read(1 << 16)
                    if any(checkout + "/" in text for checkout in checkouts):
                        found.append(partition)
                        break
            except OSError:
                pass
    return found
