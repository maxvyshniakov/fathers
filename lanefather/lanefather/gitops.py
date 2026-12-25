"""Git calls: one subprocess each, refusing with the command and its error."""
from __future__ import annotations

from collections.abc import Mapping
import os
import subprocess
from typing import Any

from fathers_common.worktrees import PORCELAIN_Z_ARGS, parse_worktree_porcelain_z

from . import config
from .errors import LaneError

MAX_TMPDIR_BYTES = 60


def normalize_tmpdir(env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of `env` (defaulting to `os.environ`) with `TMPDIR=/tmp` when `TMPDIR` exceeds 60 bytes,
    preventing Unix domain socket path-length failures in subprocesses."""
    result = dict(os.environ if env is None else env)
    tmpdir = result.get("TMPDIR", "")
    if len(os.fsencode(tmpdir)) > MAX_TMPDIR_BYTES:
        result["TMPDIR"] = "/tmp"
    return result


def normalize_process_tmpdir() -> None:
    """Normalize `os.environ["TMPDIR"]` in-place when it exceeds 60 bytes so every child subprocess inherits it."""
    tmpdir = os.environ.get("TMPDIR", "")
    if len(os.fsencode(tmpdir)) > MAX_TMPDIR_BYTES:
        os.environ["TMPDIR"] = "/tmp"


def _git_env() -> dict[str, str] | None:
    tmpdir = os.environ.get("TMPDIR", "")
    return normalize_tmpdir() if len(os.fsencode(tmpdir)) > MAX_TMPDIR_BYTES else None


def git(cwd: Any, *args: str, check: bool = True, env: Mapping[str, str] | None = None) -> str:
    """Run Git in `cwd`; `env` replaces the process environment (a hook passes one without Git's `GIT_*`)."""
    run_env = _git_env() if env is None else normalize_tmpdir(dict(env))
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, env=run_env)
    if check and result.returncode:
        raise LaneError(f"git {' '.join(args)} in {cwd}: {result.stderr.strip()}")
    return result.stdout.strip()


def git_ok(cwd: Any, *args: str) -> bool:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, env=_git_env()).returncode == 0


def common_dir(cwd: Any) -> str:
    return os.path.realpath(git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"))


def main_checkout(common: str) -> str:
    return os.path.dirname(common) if os.path.basename(common) == ".git" else common


def current_branch(worktree: Any) -> str:
    return git(worktree, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)


def worktree_list(cwd: Any) -> list[dict[str, str]]:
    result = subprocess.run(
        ["git", *PORCELAIN_Z_ARGS],
        cwd=cwd, capture_output=True, text=True, env=_git_env(),
    )
    if result.returncode:
        raise LaneError(
            f"git {' '.join(PORCELAIN_Z_ARGS)} in {cwd}: {result.stderr.strip()}"
        )
    entries: list[dict[str, str]] = []
    for item in parse_worktree_porcelain_z(result.stdout):
        entry: dict[str, str] = {
            "listed": item.listed,
            "path": os.path.realpath(item.listed),
        }
        if item.head:
            entry["head"] = item.head
        if item.branch is not None:
            entry["branch"] = item.branch
        if item.locked is not None:
            entry["locked"] = item.locked or "no reason given"
        if item.prunable is not None:
            entry["prunable"] = item.prunable or "prunable"
        entries.append(entry)
    return entries


def worktree_lock(cwd: Any, worktree: str) -> str | None:
    """The lock reason of a locked worktree (the Agent harness locks its worktrees while it runs), else None."""
    path = os.path.realpath(worktree)
    return next((w.get("locked") for w in worktree_list(cwd) if w["path"] == path), None)


def dirty(worktree: Any) -> str:
    return git(worktree, "status", "--porcelain")


def resolve(cwd: Any, ref: str) -> str | None:
    """The commit `ref` names here, or None."""
    return git(cwd, "rev-parse", "--verify", "--quiet", ref + "^{commit}", check=False) or None


def commits(count: int) -> str:
    return f"{count} commit" + ("" if count == 1 else "s")


def tracking(cwd: str, remote: str, branch: str) -> tuple[str | None, str | None]:
    """Local <branch> and <remote>/<branch>, each None when absent."""
    local = git(cwd, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}", check=False) or None
    upstream = git(cwd, "rev-parse", "--verify", "--quiet", f"refs/remotes/{remote}/{branch}^{{commit}}",
                   check=False) or None
    return local, upstream


def ahead_lines(cwd: str, remote: str = "origin", *, project: config.Config = config.DEFAULT) -> list[str]:
    """A warning for each promoted branch that has commits <remote> lacks, as last fetched."""
    lines: list[str] = []
    for branch in project.promoted:
        local, upstream = tracking(cwd, remote, branch)
        if local and upstream and local != upstream:
            count = int(git(cwd, "rev-list", "--count", f"{upstream}..{local}", check=False) or 0)
            if count:
                lines.append(f"local {branch} is {commits(count)} ahead of {remote}; `{project.command} sync "
                             "--drop-local` drops them with a backup")
    return lines


def move_branch(
    cwd: str,
    branch: str,
    old: str,
    new: str,
    env: dict[str, str] | None,
    reason: str,
    *,
    checked_out: dict[str, str] | None = None,
    reset: bool = False,
) -> str | None:
    """Move local `branch` from `old` to `new` (ff-only merge or reset --keep in its worktree, else update-ref).

    Returns None on success or an error line on failure."""
    if checked_out is None:
        checked_out = {w["branch"]: w["path"] for w in worktree_list(cwd) if w.get("branch")}
    where = checked_out.get(branch)
    if where:
        argv = ["git", "reset", "-q", "--keep", new] if reset else ["git", "merge", "--ff-only", "-q", new]
    else:
        argv = ["git", "update-ref", "-m", reason, f"refs/heads/{branch}", new, old or ""]
    moved = subprocess.run(argv, cwd=where or cwd, env=env, capture_output=True, text=True)
    if moved.returncode:
        return f"local {branch} in {where or cwd}: {(moved.stdout + moved.stderr).strip()}"
    return None
