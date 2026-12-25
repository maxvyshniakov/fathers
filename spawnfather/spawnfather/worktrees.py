"""Git worktrees as resources (fathers#112): the `worktree` kind's one guarded removal (`plan`), its guards, and
what the sweep's pass over the repositories' worktrees reads.

A worktree is removed only by `git worktree remove` (never `rm -rf`), and only when every guard passes, all read
again by `plan` right before the removal (the git listing, the repository's identity, the process table and the
working directories). This is the one worktree remover: Lanefather's done, drop and gc ask for it (fathers#171). The
process table and working directories come from the shared reader (`fathers_common.proc`, vendored with every
command). The guards come in two tiers. Integrity guards are never lifted:

- listed by `git worktree list` as a linked worktree of the repository whose common git dir the entry recorded (a
  repository replaced at the same path owns nothing of the old one);
- not the main worktree, not bare, not missing or a symbolic link (as git lists it);
- spawnfather itself is not running inside it;
- not dev, main, master or an integrate/* branch checked out; `reap --worktree --allow-integration` and the sweep
  lift the last for an integrate/* worktree, whose branch always stays;
- no other worktree and no Git repository inside it, and no submodule in its index (`git worktree remove` refuses
  those without --force, which would lose their work);
- the process table and the working directories can be read, and no process of this user's has a working directory
  that cannot be read (one that started after lsof read them, or one lsof could not read).

Work guards are where the requester's evidence counts (`Evidence`: `--base`, `--disposable`); `--override REASON`
lifts every one of them (the removal then uses `git worktree remove --force`, twice for a locked one) and the stop
event names the reason and what it lifted:

- not locked (a `claude agent ... (pid N)` lock whose process no longer runs is unlocked first, as Lanefather's gc
  did), no `.keep` (of any kind, readable or not);
- no uncommitted or untracked change (`git status --porcelain`);
- no ignored file outside the disposable build output (DISPOSABLE, and the requester's `--disposable` patterns);
- HEAD merged into a base: an ancestor of it, or, for a squash or a rebase, no merge commit beyond the base (a
  merge can carry its own conflict resolution, which `git cherry` does not see) and either every commit's patch is in
  it (`git cherry`) or its combined net change from the merge-base matches a single squash commit there (checked with
  `git cherry` against a deterministic, unreferenced virtual commit from `git commit-tree`). The bases are origin's
  default and dev branches (origin/HEAD, origin/main, origin/master, origin/dev) when the repository has an origin,
  else its local main, master or dev, and the requester's `--base` refs (a lane landed on an integration branch that
  is not promoted yet): work merged only locally into another branch is not merged;
- no process inside: none whose working directory is in it or whose command names it. Not seen: a process that
  started inside and changed directory, or one that only holds files open in it;
- for multi-repo T3 Code thread worktrees (`<T3 root>/<project>/t3-<id>/<repo>`, fathers#310): every sibling Git
  repository in the same `t3-<id>/` folder must be readable, unlocked (dead agent locks excepted), free of `.keep`,
  clean, merged into its own bases, and (when `idle` is set) idle, and no process may work anywhere under `t3-<id>/`;
- for the sweep's unowned worktrees only: idle for WORKTREE_IDLE, 24 h (its folder, HEAD, index and HEAD log
  unchanged; an integrate/* worktree for INTEGRATION_IDLE, 7 days, and not while Lanefather's landing lock is
  held), and no Lanefather lane that is not done names it (lanes from Lanefather's project registry; when that
  cannot be read, no worktree under a `.claude/worktrees/` folder is removed). That read of Lanefather's files stays
  one release for lanes started before Lanefather registered its worktrees with Spawnfather (fathers#171); a
  registered lane's worktree is an owned entry, which the sweep leaves alone.

Its branch goes after it only when its tip, as checked, is merged the same way and no other worktree has it, and
only that tip: `git update-ref --no-deref -d refs/heads/BRANCH SHA` fails when the branch moved meanwhile, and the
worktree is then removed with a warning.

The sweep also deletes a branch no worktree has (`orphan_branches`, `delete_branch`): only one whose tip is a strict
ancestor of an origin base, by the same compare-and-swap; and a T3 Code thread folder left empty
(`empty_thread_dirs`, `remove_empty_dir`), by `os.rmdir`.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import contextlib
import fnmatch
import json
import os
from pathlib import Path
import re
import stat
import time
from typing import Any, NamedTuple

from fathers_common.worktrees import (
    PORCELAIN_Z_ARGS,
    inspect_t3_multi_repo_thread,
    nested_repository,
    parse_worktree_porcelain_z,
    t3_thread_sibling_refusal,
    t3_worktrees_root,
    worktree_activity,
)

from . import procs as _procs
from . import safety as _safety
from .defaults import RESOURCE_TIMEOUT
from .resources import Refused, run
from .state import as_dict, as_list

DISPOSABLE = ("node_modules", "__pycache__", "target", ".build", "dist", "build", ".venv", ".turbo", ".next",
              "storybook-static", "coverage", ".pytest_cache", ".ruff_cache", ".DS_Store",
              "artifacts")  # Lanefather's gc
PROTECTED = ("dev", "main", "master")
BASES = ("refs/remotes/origin/HEAD", "refs/remotes/origin/main", "refs/remotes/origin/master",
         "refs/remotes/origin/dev")
LOCAL_BASES = ("refs/heads/main", "refs/heads/master", "refs/heads/dev")
ORIGIN_BASES = ("refs/remotes/origin/dev", "refs/remotes/origin/main", "refs/remotes/origin/master")
LITTER = (".DS_Store",)  # what Finder leaves in a folder: a folder that holds only this is empty
LANDING_LOCK_TTL = 2 * 3600.0  # Lanefather's landing lock (<git common dir>/landing.lock) holds this long
OPERATIONS = ("rebase-merge/head-name", "rebase-apply/head-name", "BISECT_START")


class Evidence:
    """What the requester of a removal vouches for (fathers#171, fathers#283): `bases`, refs (or commits) its work
    may be merged into besides origin's default branch; `disposable`, ignored-file patterns that may go besides
    DISPOSABLE; `override`, a reason that lifts every work guard; `keep_branch`, leave the worktree's branch ref in
    place instead of deleting it when merged. `lifted` collects the work guards an override lifted, for the stop
    event."""

    def __init__(self, bases: Sequence[str] = (), disposable: Sequence[str] = (), override: str | None = None,
                 keep_branch: bool = False, allow_integration: bool = False):
        self.bases = tuple(str(b) for b in bases if b)
        self.disposable = tuple(str(d) for d in disposable if d)
        self.override = override or None
        self.keep_branch = bool(keep_branch)
        self.allow_integration = bool(allow_integration)
        self.lifted: list[str] = []

    @classmethod
    def of(cls, given: Any) -> Evidence:
        if isinstance(given, Evidence):
            return given
        data = as_dict(given)
        return cls([str(b) for b in as_list(data.get("bases"))], [str(d) for d in as_list(data.get("disposable"))],
                   str(data["override"]) if data.get("override") else None,
                   data.get("keep_branch") is True,
                   data.get("allow_integration") is True)

    def as_dict(self) -> dict[str, Any]:
        return {"bases": list(self.bases), "disposable": list(self.disposable), "override": self.override,
                "keep_branch": self.keep_branch, "allow_integration": self.allow_integration}


NONE = Evidence()


def git(where: str, *args: str, timeout: float = RESOURCE_TIMEOUT, both: bool = False,
        env: Mapping[str, str] | None = None, stdin: str | None = None) -> tuple[int | None, str]:
    """`git -C where ARGS` without a shell: (exit code, stdout; with `both` stdout and stderr), code None when git
    could not run or timed out; on a failure its stderr."""
    ran = run(["git", "--no-optional-locks", "-C", where, *args], timeout=timeout, env=env, stdin=stdin)
    if ran.code != 0:
        return ran.code, ran.err or ran.error
    return ran.code, ran.out + ran.err if both else ran.out


def common_dir(path: str) -> str | None:
    code, out = git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return os.path.realpath(out.strip()) if code == 0 and out.strip() else None


def listing(repo: str) -> list[dict[str, Any]] | None:
    """`git -c core.quotePath=false worktree list --porcelain -z` of the repository at `repo` (any of its worktrees
    or its common dir), each {path (resolved), listed (as git has it), head, branch, bare, detached, locked,
    prunable, main}; None when git cannot list it."""
    code, out = git(repo, *PORCELAIN_Z_ARGS)
    if code != 0:
        return None
    found: list[dict[str, Any]] = []
    for index, w in enumerate(parse_worktree_porcelain_z(out)):
        item: dict[str, Any] = {
            "listed": w.listed,
            "path": os.path.realpath(w.listed) if os.path.exists(w.listed) else w.listed,
            "branch": w.branch,
            "bare": w.bare,
            "detached": w.detached,
            "locked": (w.locked or "locked") if w.locked is not None else None,
            "prunable": (w.prunable or "prunable") if w.prunable is not None else None,
            "main": index == 0,
        }
        if w.head:
            item["head"] = w.head
        found.append(item)
    return found


def bases(repo: str, extra: Sequence[str] = ()) -> list[str]:
    """The refs a worktree's work must be in: origin's default and dev branches, or without an origin the local main,
    master or dev, and the requester's `extra` refs or commits that name a commit here."""
    found = default_bases(repo)
    for given in extra:
        code, out = git(repo, "rev-parse", "--verify", "-q", f"{given}^{{commit}}")
        if code == 0 and out.strip() and given not in found:
            found.append(given)
    return found


def default_bases(repo: str) -> list[str]:
    code, out = git(repo, "for-each-ref", "--format=%(refname)", "refs/remotes/origin/", "refs/heads/")
    refs: set[str] = set(out.split()) if code == 0 else set()
    if not any(ref.startswith("refs/remotes/origin/") for ref in refs):
        return [ref for ref in LOCAL_BASES if ref in refs]
    found: list[str] = []
    for name in BASES:
        target = name
        if name.endswith("/HEAD"):  # origin's default branch, by the ref it points to
            code, out = git(repo, "symbolic-ref", "-q", name)
            target = out.strip() if code == 0 else ""
        if target in refs and target not in found:
            found.append(target)
    return found


def short(ref: str) -> str:
    if re.fullmatch(r"[0-9a-f]{40}([0-9a-f]{24})?", ref):
        return ref[:10]
    return ref.removeprefix("refs/remotes/").removeprefix("refs/heads/")


def _patch_ids(repo: str, diff_text: str) -> set[str] | None:
    if not diff_text.strip():
        return set()
    code, out = git(repo, "patch-id", "--stable", stdin=diff_text)
    if code != 0:
        return None
    return {line.split()[0] for line in out.splitlines() if line.strip()}


def _squashed_into(repo: str, commit: str, target: str) -> bool:
    """Whether `commit`'s net tree change since its merge-base with `target` matches a single non-merge commit on
    `target` (a multi-commit squash-merge). Caller has already ruled out ancestry and merge commits in
    `target..commit`. Purely read-only (writes nothing to `.git/objects` and mutates no refs); fails safe on any
    git error. Rejects branches whose tip tree already appeared on an earlier commit in `base..commit` (e.g.
    trailing `--allow-empty` or net-reverted commits)."""
    code, out = git(repo, "merge-base", target, commit)
    base_lines = out.splitlines() if code == 0 else []
    if len(base_lines) != 1 or not base_lines[0].strip():
        return False
    base = base_lines[0].strip()
    code_b, tree_b = git(repo, "rev-parse", "--verify", "-q", f"{base}^{{tree}}")
    base_tree = tree_b.strip() if code_b == 0 else ""
    code_t, trees_out = git(repo, "log", "--format=%T", f"{base}..{commit}")
    trees = [t.strip() for t in trees_out.splitlines() if t.strip()] if code_t == 0 else []
    if len(trees) < 2 or not base_tree or trees[0] == base_tree or trees[0] in trees[1:]:
        return False
    code, net_diff = git(repo, "diff-tree", "-M", "--no-ext-diff", "-p", base, commit)
    if code != 0 or not net_diff.strip():
        return False
    net_ids = _patch_ids(repo, net_diff)
    if not net_ids or len(net_ids) != 1:
        return False
    net_id = next(iter(net_ids))
    code, revs = git(repo, "rev-list", "--no-merges", f"{base}..{target}")
    if code != 0 or not revs.strip():
        return False
    code, target_diffs = git(repo, "diff-tree", "--stdin", "-M", "--no-ext-diff", "-p", stdin=revs)
    if code != 0 or not target_diffs.strip():
        return False
    target_ids = _patch_ids(repo, target_diffs)
    return target_ids is not None and net_id in target_ids


def merged(repo: str, commit: str, targets: Sequence[str]) -> bool:
    """Whether `commit`'s work is in one of `targets`: an ancestor of it, or (a squash or a rebase) no merge commit
    beyond it and either every patch of it is there (`git cherry`, which passes over merge commits and so over a
    merge's own conflict resolution) or its combined net change from the merge-base matches a single squash commit
    on `target`."""
    for target in targets:
        code, _ = git(repo, "merge-base", "--is-ancestor", commit, target)
        if code == 0:
            return True
        code, out = git(repo, "rev-list", "--merges", f"{target}..{commit}")
        if code != 0 or out.strip():
            continue
        code, out = git(repo, "cherry", target, commit)
        if code != 0:
            continue
        lines = out.splitlines()
        if not any(line.startswith("+") for line in lines):
            return True
        if len(lines) >= 2 and _squashed_into(repo, commit, target):
            return True
    return False


def activity(path: str) -> float:
    """The last change of the worktree's folder, HEAD, index and HEAD log (Lanefather's gc)."""
    code, out = git(path, "rev-parse", "--absolute-git-dir")
    gitdir = out.strip() if code == 0 else ""
    return worktree_activity(path, gitdir=gitdir)


def nested(path: str) -> str | None:
    """The first Git repository or worktree below the worktree's top (ignored folders included)."""
    return nested_repository(path)


def ignored(path: str, extra: Sequence[str] = ()) -> list[str] | None:
    """Ignored paths that are not disposable build output (DISPOSABLE and the requester's `extra` patterns, each
    matched against every path component); None when git cannot say."""
    # --ignored=matching: the paths an ignore pattern names (desktop/node_modules/), not the folder that holds only
    # ignored files (desktop/), whose name says nothing of what is in it.
    code, out = git(path, "status", "--porcelain", "--ignored=matching")
    if code != 0:
        return None
    patterns = (*DISPOSABLE, *extra)
    return [line[3:] for line in out.splitlines() if line.startswith("!! ")
            and not any(fnmatch.fnmatchcase(part, p) for part in line[3:].rstrip("/").split("/") for p in patterns)]


def submodules(path: str) -> list[str] | None:
    """The submodules (gitlinks) in the worktree's index: `git worktree remove` refuses a worktree with any, and its
    --force would delete their checkouts. None when git cannot say."""
    code, out = git(path, "ls-files", "--stage")
    if code != 0:
        return None
    return [line.split("\t", 1)[-1] for line in out.splitlines() if line.startswith("160000 ")]


def dead_agent_lock(lock: str | None) -> bool:
    """A `claude agent ... (pid N)` lock whose process no longer runs (Lanefather's gc rule): it holds nothing."""
    pid = _safety.agent_lock_pid(lock or "")
    if pid is None:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except (PermissionError, OverflowError, ValueError):
        return False
    return False


def zombie(proc: _procs.Proc) -> bool:
    """A process that exited and waits for its parent (ps shows `<defunct>` or its name in parentheses)."""
    return "<defunct>" in proc.cmd or (proc.cmd.startswith("(") and proc.cmd.endswith(")"))


SYSTEM_BIN_PREFIXES = ("/usr/bin/", "/bin/", "/usr/sbin/", "/sbin/")


def _setuid_binary(cmd: str) -> bool:
    """True when `cmd`'s executable is an absolute path under a system bin directory with the setuid/setgid bit set
    (such as macOS `/usr/bin/top`), so non-root `lsof` / `/proc/PID/cwd` is structurally unable to read its working
    directory. Relative names are never resolved via PATH."""
    words = cmd.split()
    if not words or not os.path.isabs(words[0]):
        return False
    exe = os.path.realpath(words[0])
    if not exe.startswith(SYSTEM_BIN_PREFIXES):
        return False
    try:
        return bool(os.stat(exe).st_mode & (stat.S_ISUID | stat.S_ISGID))
    except OSError:
        return False


def inside(path: str, table: _procs.Table | None, cwds: Mapping[int, str] | None,
           exclude: Sequence[int] = ()) -> list[str] | None:
    """The processes working in the worktree or naming it in their command, and this user's processes whose working
    directory is unknown (one that started after lsof read them, or one lsof could not read); None when that cannot
    be told at all. `exclude`: processes that do not count (an ending owner's own)."""
    split = users(path, table, cwds, exclude)
    return None if split is None else split[0] + split[1]


def users(path: str, table: _procs.Table | None, cwds: Mapping[int, str] | None,
          exclude: Sequence[int] = ()) -> tuple[list[str], list[str]] | None:
    """`inside` in two parts: (the processes seen working inside, this user's processes whose working directory is
    unknown); None when that cannot be told at all."""
    if table is None or cwds is None:
        return None
    prefix = path.rstrip("/") + "/"
    me = os.getuid()
    found: list[str] = []
    unknown: list[_procs.Proc] = []
    for proc in table.procs.values():
        if proc.pid in exclude or proc.pid == os.getpid():
            continue
        cwd = cwds.get(proc.pid)
        named = any(word == path or word.startswith(prefix) for word in proc.cmd.split())
        if named or (cwd is not None and (cwd == path or cwd.startswith(prefix))):
            found.append(f"pid {proc.pid} ({proc.cmd[:80]})")
        elif cwd is None and proc.uid == me and not zombie(proc) and not _setuid_binary(proc.cmd):
            unknown.append(proc)
    unseen: list[str] = []
    if unknown:  # those that ended between ps and lsof do not count; one that still runs unseen does
        try:
            running = _procs.identities([p.pid for p in unknown])
        except _procs.ProcError:
            return None
        unseen = [f"pid {p.pid} ({p.cmd[:80]}; its working directory is unknown)" for p in unknown
                  if running.get(p.pid) == p.start]
    return found, unseen


class Lanes(NamedTuple):
    """Worktrees of Lanefather lanes that are not done; `known` False when Lanefather's registry cannot be read."""
    paths: list[str]
    known: bool

    def holds(self, path: str) -> str | None:
        if path in self.paths:
            return "a Lanefather lane that is not done names it"
        if not self.known and "/.claude/worktrees/" in path + "/":
            return "Lanefather's project registry cannot be read, and its lanes live under .claude/worktrees"
        return None


def lane_worktrees(root: str | None = None) -> Lanes:
    """Worktrees of Lanefather lanes that are not done: the lane records (`*.json` with `worktree` and `status`) in
    every state directory Lanefather's project registry names (`$LANEFATHER_REGISTRY`, else projects.json in its
    state folder: `$SPAWNFATHER_LANEFATHER_STATE`, default ~/.local/state/lanefather), and in that folder's lanes/ and
    */lanes/. Without that folder Lanefather is not installed and there are none; with it but no readable registry,
    `known` is False, and Lanes.holds protects every .claude/worktrees folder."""
    configured = os.environ.get("SPAWNFATHER_LANEFATHER_STATE") or os.environ.get("JUNKFATHER_LANEFATHER_STATE")
    base = Path(root or configured or Path.home() / ".local/state/lanefather")
    if not base.is_dir():
        return Lanes([], True)
    registry = Path(os.path.expanduser(os.environ.get("LANEFATHER_REGISTRY") or str(base / "projects.json")))
    directories: list[Path] = [base / "lanes", *base.glob("*/lanes")]
    known = True
    try:
        data = as_dict(json.loads(registry.read_text()))
        projects = data.get("projects")
        if data.get("v") != 1 or not isinstance(projects, list):
            raise ValueError("not a version 1 registry")
        for project in as_list(projects):
            state = as_dict(project).get("state_dir")
            if isinstance(state, str):
                directories.append(Path(os.path.expanduser(state)))
    except (OSError, ValueError):
        known = False
    found: list[str] = []
    for directory in dict.fromkeys(directories):
        for record in directory.glob("*.json"):
            try:
                lane = as_dict(json.loads(record.read_text()))
            except (OSError, ValueError):
                continue
            worktree = lane.get("worktree")
            if isinstance(worktree, str) and lane.get("status") != "done":
                found.append(os.path.realpath(worktree))
    return Lanes(found, known)


def keep_file(path: str) -> str | None:
    """What a `.keep` says, when there is one (of any kind, readable or not)."""
    keep = os.path.join(path, ".keep")
    if not os.path.lexists(keep):
        return None
    try:
        return ".keep: " + Path(keep).read_text(errors="replace").strip()[:120]
    except OSError:
        return ".keep (unreadable)"


def refusal(item: Mapping[str, Any], repo: str, table: _procs.Table | None, cwds: Mapping[int, str] | None,
            entries: Sequence[Mapping[str, Any]], idle: float | None = None, now: float | None = None,
            lanes: Lanes | None = None, exclude: Sequence[int] = (), evidence: Evidence = NONE,
            t3_root_dir: str | os.PathLike[str] | None = None) -> str | None:
    """Why this worktree (a `listing` item) must be kept, or None when it may be removed. `idle`: the sweep's
    unowned worktrees must also be idle that long; `lanes`: worktrees of live Lanefather lanes; `exclude`: processes
    that do not count as using it; `evidence`: the requester's bases, disposable patterns and override. The cheap
    checks come first; with an override every work guard that holds is recorded in `evidence.lifted` instead."""
    path = str(item.get("path"))
    branch = str(item.get("branch") or "")
    lifted: list[str] = []
    found: dict[str, tuple[list[str], list[str]]] = {}

    def git_status() -> str | None:
        code, out = git(path, "status", "--porcelain")
        if code != 0:
            return f"git status failed: {out.strip()[:200]}"
        return "uncommitted or untracked changes" if out.strip() else None

    def ignored_files() -> str | None:
        held = ignored(path, evidence.disposable)
        if held is None:
            return "its ignored files cannot be listed"
        if held:
            more = " ..." if len(held) > 3 else ""
            return f"ignored files: {', '.join(held[:3])}{more} (not disposable build output)"
        return None

    def merged_into_base() -> str | None:
        targets = bases(repo, evidence.bases)
        if not targets:
            return ("no base to compare with (no origin/HEAD, origin/main, origin/master, origin/dev, "
                    "main, master or dev)")
        if not merged(path, "HEAD", targets):
            return f"commits not in {' or '.join(short(t) for t in targets)}"
        return None

    def quiet() -> str | None:
        if idle is None:
            return None
        since = max(0.0, (time.time() if now is None else now) - activity(path))
        return f"active {since / 3600:.1f} h ago (under {idle / 3600:.0f} h)" if since < idle else None

    def lock() -> str | None:
        held = item.get("locked")
        if not held or dead_agent_lock(str(held)):
            return None
        return f"locked: {held}"

    def other_worktree() -> str | None:
        other = next(
            (
                str(e.get("path"))
                for e in entries
                if str(e.get("path")).startswith(path + "/")
                and not (
                    e.get("prunable")
                    and not e.get("locked")
                    and not os.path.lexists(str(e.get("listed") or e.get("path") or ""))
                    and not os.path.lexists(str(e.get("path") or ""))
                )
            ),
            None,
        )
        return f"it holds the worktree {other}" if other else None

    def repository() -> str | None:
        nested_at = nested(path)
        return f"it holds a Git repository at {nested_at}" if nested_at else None

    def submodule() -> str | None:
        held = submodules(path)
        if held is None:
            return "its submodules cannot be listed"
        if held:
            return (f"it has submodules ({', '.join(held[:3])}{' ...' if len(held) > 3 else ''}): git worktree remove "
                    "refuses them, and forcing it would lose their checkouts; remove it by hand")
        return None

    listed = str(item.get("listed") or path)
    effective_t3_root = _effective_t3_root(t3_root_dir)
    t3_thread = inspect_t3_multi_repo_thread(listed, t3_root=effective_t3_root)
    if t3_thread is None and listed != path:
        t3_thread = inspect_t3_multi_repo_thread(path, t3_root=effective_t3_root)

    def t3_siblings() -> str | None:
        if t3_thread is None:
            return None
        return t3_thread_sibling_refusal(
            t3_thread,
            idle_seconds=idle,
            now=now,
            is_merged=merged,
            is_dead_lock=dead_agent_lock,
        )

    def processes() -> str | None:
        split = users(path, table, cwds, exclude)
        if split is None:
            return "whether a process works inside it cannot be told"
        found["users"] = split
        if split[1]:
            return f"in use by {'; '.join(split[1][:3])}"
        if t3_thread is not None:
            scopes = [t3_thread.thread_dir]
            listed_parent = os.path.dirname(listed.rstrip("/"))
            if listed_parent and listed_parent not in scopes:
                scopes.append(listed_parent)
            hits: list[str] = []
            for scope in scopes:
                t3_split = users(scope, table, cwds, exclude)
                if t3_split is None:
                    return "whether a process works inside the multi-repo T3 thread cannot be told"
                if t3_split[1]:
                    return f"in use by {'; '.join(t3_split[1][:3])}"
                for proc_desc in t3_split[0]:
                    if proc_desc not in hits:
                        hits.append(proc_desc)
            found["t3_hits"] = (hits, [])
        return None

    def in_use() -> str | None:
        split = found.get("users", ([], []))
        return f"in use by {'; '.join(split[0][:3])}" if split[0] else None

    def t3_thread_in_use() -> str | None:
        hits = found.get("t3_hits", ([], []))[0]
        return f"multi-repo T3 thread has process {'; '.join(hits[:3])}" if hits else None

    here = os.path.realpath(os.getcwd())
    checks: list[tuple[bool, Callable[[], str | None]]] = [
        (True, lambda: "the main worktree" if item.get("main") or item.get("bare") else None),
        (True, lambda: "missing or a symbolic link" if os.path.islink(str(item.get("listed") or path))
         or os.path.islink(path) or not os.path.isdir(path) else None),
        (False, lock),
        (True, lambda: "spawnfather runs inside it" if here == path or here.startswith(path + "/") else None),
        (True, lambda: f"it has {branch} checked out"
         if branch in PROTECTED or (branch.startswith("integrate/") and not evidence.allow_integration)
         else None),
        (False, lambda: keep_file(path)),
        (False, lambda: lanes.holds(path) if lanes is not None else None),
        (True, other_worktree),
        (False, quiet),
        (False, git_status),
        (False, ignored_files),
        (False, merged_into_base),
        (False, t3_siblings),
        (True, submodule),
        (True, repository),
        (True, processes),
        (False, in_use),
        (False, t3_thread_in_use),
    ]
    for integrity, check in checks:
        why = check()
        if why is None:
            continue
        if integrity or not evidence.override:
            return why
        lifted.append(why)
    evidence.lifted[:] = lifted
    return None


def branch_tip(repo: str, branch: str | None, entries: Sequence[Mapping[str, Any]], path: str,
               extra: Sequence[str] = ()) -> tuple[str, str] | None:
    """(the branch, its tip) when it may go with the worktree: not protected, not the repository's HEAD, no other
    worktree on it, and that tip merged into the base. The deletion names that tip, so a branch that moved since is
    left alone."""
    if not branch or branch in PROTECTED or branch.startswith("integrate/"):
        return None
    if any(e.get("branch") == branch and e.get("path") != path for e in entries):
        return None
    main = next((e for e in entries if e.get("main") or e.get("bare")), None)
    head_ok, head = _head_branch(str(main["path"]) if main and main.get("path") else repo)
    if not head_ok or branch == head:
        return None
    code, out = git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}")
    sha = out.strip() if code == 0 else ""
    targets = bases(repo, extra)
    if not sha or not targets or not merged(repo, sha, targets):
        return None
    return branch, sha


def plan(resource: Mapping[str, Any], idle: float | None = None, now: float | None = None,
         lanes: Lanes | None = None, exclude: Sequence[int] = (), evidence: Evidence = NONE,
         t3_root_dir: str | os.PathLike[str] | None = None) -> list[list[str]]:
    """The one guarded removal of a worktree, for an owned entry's stop (resources.Worktree), the sweep's unowned
    ones and a requester's one-shot removal (`reap --worktree`) alike: everything read again now (the git listing,
    the repository's identity, the process table, the working directories), then the steps to run; Refused, saying
    which guard keeps it, otherwise. A dead agent's lock is unlocked first; an override that lifted a dirty tree or
    a lock removes with --force (twice for the lock), and its branch then goes only when merged."""
    path = str(resource.get("id"))
    items = listing(str(resource.get("repo") or path))
    item = next((i for i in items or [] if i.get("path") == path), None)
    if items is None or item is None:
        raise Refused("git does not list the worktree; nothing was removed")
    repo = str(items[0]["path"])
    recorded = resource.get("common")
    if recorded and common_dir(repo) != recorded:
        raise Refused(f"its repository is not the one recorded ({recorded}); nothing was removed")
    why = refusal(item, repo, _procs.read_or_none(), _procs.working_dirs_or_none(os.getuid()), items, idle, now,
                  lanes, exclude, evidence, t3_root_dir=t3_root_dir)
    if why:
        raise Refused(f"kept: {why}")
    # The sweep's own collection of an integration worktree (`idle` set) asks Lanefather's landing lock here, at
    # the removal, not only at its first look; a requester's `reap --worktree --allow-integration` may hold it.
    if idle is not None and evidence.allow_integration and str(item.get("branch") or "").startswith("integrate/"):
        held = landing_lock(common_dir(repo), now)
        if held:
            raise Refused(f"kept: {held}")
    steps: list[list[str]] = []
    locked = item.get("locked")
    if locked and dead_agent_lock(str(locked)):
        steps.append(["git", "-C", repo, "worktree", "unlock", path])
        locked = None
    force: list[str] = []
    forced = ("uncommitted", "locked:", "in use by", "git status")
    if evidence.override and any(w.startswith(forced) for w in evidence.lifted):
        force = ["--force", "--force"] if locked else ["--force"]
    steps.append(["git", "-C", repo, "worktree", "remove", *force, path])
    if not evidence.keep_branch:
        tip = branch_tip(repo, item.get("branch"), items, path, evidence.bases)
        if tip:
            steps.append(["git", "-C", repo, "update-ref", "--no-deref", "-d", f"refs/heads/{tip[0]}", tip[1]])
    return steps


def deletes_branch(steps: Sequence[Sequence[str]]) -> bool:
    """Whether a plan's steps delete the worktree's branch (a dead lock's unlock is a step too)."""
    return any("update-ref" in step for step in steps)


def landing_lock(common: str | None, now: float | None = None) -> str | None:
    """What Lanefather's landing lock says while a landing may be moving refs: `<git common dir>/landing.lock`,
    written less than LANDING_LOCK_TTL ago (Lanefather itself takes an older one over). A common dir that cannot be
    told keeps the worktree: the lock cannot be asked."""
    if not common:
        return "its repository's git common dir cannot be read, so neither can Lanefather's landing lock"
    try:
        taken = os.lstat(os.path.join(common, "landing.lock")).st_mtime
    except FileNotFoundError:
        return None
    except OSError:
        return "Lanefather's landing lock cannot be read"
    if (time.time() if now is None else now) - taken < LANDING_LOCK_TTL:
        return "Lanefather's landing lock is held"
    return None


def operating(common: str) -> set[str] | None:
    """The branches a rebase or a bisect in any of the repository's worktrees will come back to (`git worktree
    list` shows such a worktree as detached); None when one of them cannot be read."""
    found: set[str] = set()
    gitdirs = [common]
    try:
        with os.scandir(os.path.join(common, "worktrees")) as entries:
            gitdirs += [entry.path for entry in entries]
    except FileNotFoundError:
        pass
    except OSError:
        return None
    for gitdir in gitdirs:
        for name in OPERATIONS:
            try:
                words = Path(gitdir, name).read_text(errors="replace").split()
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                return None
            if words:
                found.add(words[0].removeprefix("refs/heads/"))
    return found


def branch_touched(repo: str, common: str, branch: str) -> float | None:
    """When the branch last moved: its reflog's newest entry, else (a reflog that expired or was never kept) the
    change of its loose ref or of packed-refs, which is not older than the branch's last move; None when nothing
    says."""
    code, out = git(repo, "log", "-g", "-1", "--date=unix", "--format=%gd", f"refs/heads/{branch}", "--")
    stamp = re.search(r"@\{(\d+)\}\s*$", out.strip()) if code == 0 else None
    if stamp:
        return float(stamp.group(1))
    for candidate in (os.path.join(common, "refs", "heads", *branch.split("/")), os.path.join(common, "packed-refs")):
        with contextlib.suppress(OSError):
            return os.lstat(candidate).st_mtime
    return None


def _head_branch(repo: str) -> tuple[bool, str | None]:
    """The local branch `HEAD` points to, for bare repositories whose `git worktree list` entry omits `branch`.
    Returns `(True, branch)` when `HEAD` is a symbolic ref to `refs/heads/<branch>`, `(True, None)` when `HEAD` is
    detached or points outside `refs/heads/`, and `(False, None)` when `git symbolic-ref` fails unexpectedly."""
    code, out = git(repo, "symbolic-ref", "-q", "HEAD")
    if code == 0:
        ref = out.strip()
        return True, ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else None
    if code == 1:
        return True, None
    return False, None


def orphan_branches(repo: str, common: str, idle: float, now: float | None = None) -> list[dict[str, str]] | None:
    """Local branches that are provably finished and that nothing uses, each {branch, sha, base}; None when git
    cannot list the repository's refs, worktrees or operations. One qualifies only when all of these hold:

    - not dev, main, master or integrate/*, and neither a symbolic ref nor what one (including HEAD) points to;
    - no worktree (main or linked, missing ones included) has it checked out, and no rebase or bisect in one will
      come back to it;
    - origin has no branch of that name (a long-lived branch that trails the base is not finished work);
    - its tip is a strict ancestor of origin/dev, origin/main or origin/master as fetched: a branch at the base's
      tip may be new and empty, and a squash or a rebase is not proof here, since nothing else holds its commits;
    - it has not moved for `idle` seconds.

    `sha` is the tip all of that was checked for: `delete_branch` deletes only that."""
    code, out = git(repo, "for-each-ref", "--format=%(objectname) %(refname) %(symref)", "refs/heads/",
                    "refs/remotes/origin/")
    items = listing(repo)
    busy = operating(common)
    head_ok, head = _head_branch(repo)
    if code != 0 or items is None or busy is None or not head_ok:
        return None
    heads: list[tuple[str, str, bool]] = []
    origin: dict[str, str] = {}
    aliased: set[str] = set()
    for line in out.splitlines():
        words = line.split(" ")
        if len(words) < 2:
            continue
        symref = words[2] if len(words) > 2 else ""
        aliased.add(symref.removeprefix("refs/heads/"))
        if words[1].startswith("refs/heads/"):
            heads.append((words[1].removeprefix("refs/heads/"), words[0], bool(symref)))
        else:
            origin[words[1]] = words[0]
    targets = [(ref, origin[ref]) for ref in ORIGIN_BASES if ref in origin]
    used = {str(item.get("branch")) for item in items if item.get("branch")} | busy | aliased
    if head:
        used.add(head)
    moment = time.time() if now is None else now
    found: list[dict[str, str]] = []
    for branch, sha, symbolic in heads:
        if symbolic or branch in PROTECTED or branch.startswith("integrate/") or branch in used:
            continue
        if f"refs/remotes/origin/{branch}" in origin:
            continue
        base = next((ref for ref, tip in targets if tip != sha
                     and git(repo, "merge-base", "--is-ancestor", sha, tip)[0] == 0), None)
        if base is None:
            continue
        touched = branch_touched(repo, common, branch)
        if touched is None or moment - touched < idle:
            continue
        found.append({"branch": branch, "sha": sha, "base": short(base)})
    return found


def delete_branch(repo: str, common: str, branch: str, sha: str) -> tuple[list[str], str | None]:
    """Delete an orphan branch at the tip `orphan_branches` checked: (the command, why it stays or None). The
    worktrees and operations are read again right before, and `git update-ref --no-deref -d refs/heads/BRANCH SHA`
    compares and swaps, so a commit made on the branch meanwhile keeps it; `--no-deref` so that a symbolic ref's
    target is never what goes. A protected branch is refused here too, whoever asks."""
    argv = ["git", "-C", repo, "update-ref", "--no-deref", "-d", f"refs/heads/{branch}", sha]
    if branch in PROTECTED or branch.startswith("integrate/"):
        return argv, "a protected branch"
    items = listing(repo)
    busy = operating(common)
    head_ok, head = _head_branch(repo)
    if items is None or busy is None:
        return argv, "its repository's worktrees cannot be listed"
    if not head_ok:
        return argv, "its repository's HEAD cannot be read"
    if branch in busy or any(item.get("branch") == branch for item in items):
        return argv, "a worktree has it checked out"
    if branch == head:
        return argv, "HEAD points to it"
    ran = run(argv, timeout=RESOURCE_TIMEOUT)
    return argv, None if ran.code == 0 else f"it moved meanwhile, or git refused: {ran.why()}"


def remove_empty_dir(path: str, dry_run: bool = False) -> bool:
    """Remove a folder that holds nothing, or nothing but Finder's `.DS_Store` (a regular file, unlinked first):
    True when it went (a dry run: when it would). Only `os.rmdir`, never a recursive removal, so a folder that
    holds, or just got, anything else stays as it is. A symbolic link is never followed, with a trailing slash or
    swapped in meanwhile: the folder is opened once without following one, and read and emptied through that."""
    cleaned = path.rstrip("/")
    if not cleaned:
        return False
    try:
        dfd = os.open(cleaned, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        litter: list[str] = []
        with os.scandir(dfd) as entries:
            for entry in entries:
                if entry.name not in LITTER or entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    return False
                litter.append(entry.name)
        if dry_run:
            return True
        for name in litter:
            os.unlink(name, dir_fd=dfd)
    except OSError:
        return False
    finally:
        os.close(dfd)
    try:
        os.rmdir(cleaned)
    except OSError:
        return False
    return True


def empty_thread_dirs(root: Path | None, older: float, now: float | None = None) -> list[str]:
    """T3 Code thread folders (`<root>/<project>/t3-<id>`) that hold nothing but at most a `.DS_Store` and did not
    change for `older` seconds: what is left of a multi-repo thread whose worktrees are gone. Symbolic links are
    never followed."""
    if root is None or root.is_symlink() or not root.is_dir():
        return []
    moment = time.time() if now is None else now
    found: list[str] = []
    with contextlib.suppress(OSError):
        for project in sorted(root.iterdir()):
            if project.is_symlink() or not project.is_dir():
                continue
            with contextlib.suppress(OSError):
                for thread in sorted(project.iterdir()):
                    if not thread.name.startswith("t3-") or thread.name == "t3-" or thread.is_symlink() \
                            or not thread.is_dir():
                        continue
                    try:
                        changed = max(os.lstat(path).st_mtime for path in (thread, *thread.iterdir()))
                    except OSError:
                        continue
                    if moment - changed >= older and remove_empty_dir(str(thread), dry_run=True):
                        found.append(str(thread))
    return found


def size(path: str) -> int | None:
    """Bytes the worktree takes (du), None when du cannot say in time."""
    ran = run(["du", "-sk", path], timeout=RESOURCE_TIMEOUT)
    words = ran.out.split()
    return int(words[0]) * 1024 if ran.code == 0 and words and words[0].isdigit() else None


def t3_root(override: str | os.PathLike[str] | None = None) -> Path | None:
    """T3 Code's worktrees root: explicit `override`, else `$T3_WORKTREES_DIR` (empty disables), else
    `$T3_HOME/worktrees` or `~/.t3/worktrees`."""
    if override is not None:
        raw = os.fsdecode(override).strip()
        return Path(raw).expanduser() if raw else None
    if "T3_WORKTREES_DIR" in os.environ:
        raw = os.environ["T3_WORKTREES_DIR"].strip()
        return Path(raw).expanduser() if raw else None
    return t3_worktrees_root()


def _effective_t3_root(override: str | os.PathLike[str] | None = None) -> Path | None:
    """T3 root passed to `inspect_t3_multi_repo_thread` (falls back to `t3_worktrees_root()` even if scanning is
    disabled via empty `T3_WORKTREES_DIR`, so multi-repo sibling safety still holds)."""
    if override is not None:
        raw = os.fsdecode(override).strip()
        if raw:
            return Path(raw).expanduser()
    env_dir = os.environ.get("T3_WORKTREES_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return None


def discover_t3_worktrees(root: Path | None) -> list[tuple[str, str]]:
    """Discover linked Git worktrees under a T3 worktrees root (`<root>/<project>/<wt>` and multi-repo
    `<root>/<project>/t3-<id>/<repo>`), returning sorted `(main_repo_path, worktree_realpath)` pairs."""
    if root is None or root.is_symlink() or not root.is_dir():
        return []
    candidates: list[str] = []

    def _is_worktree_dir(path: Path) -> bool:
        git_marker = path / ".git"
        return not git_marker.is_symlink() and git_marker.is_file()

    try:
        projects = sorted(root.iterdir())
    except OSError:
        return []
    for project_dir in projects:
        if project_dir.is_symlink() or not project_dir.is_dir():
            continue
        try:
            entries = sorted(project_dir.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_symlink() or not entry.is_dir():
                continue
            if _is_worktree_dir(entry):
                candidates.append(os.path.realpath(entry))
            elif entry.name.startswith("t3-") and entry.name != "t3-":
                try:
                    siblings = sorted(entry.iterdir())
                except OSError:
                    continue
                for sibling in siblings:
                    if not sibling.is_symlink() and sibling.is_dir() and _is_worktree_dir(sibling):
                        candidates.append(os.path.realpath(sibling))
    found: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for wt_path in candidates:
        items = listing(wt_path)
        if not items:
            continue
        main = str(items[0]["path"])
        pair = (main, wt_path)
        if pair not in seen:
            seen.add(pair)
            found.append(pair)
    return sorted(found)


def repositories() -> list[str]:
    """The repositories whose worktrees the sweep looks at: `$SPAWNFATHER_REPOS` (or legacy `$JUNKFATHER_REPOS`;
    colon-separated; empty: none), else every folder in the home folder that holds a `.git` directory (a main
    checkout)."""
    if "SPAWNFATHER_REPOS" in os.environ:
        given: str | None = os.environ["SPAWNFATHER_REPOS"]
    else:
        given = os.environ.get("JUNKFATHER_REPOS")
    if given is not None:
        return [os.path.realpath(os.path.expanduser(p)) for p in given.split(":") if p]
    home = Path.home()
    found: list[str] = []
    with contextlib.suppress(OSError):
        for child in sorted(home.iterdir()):
            if not child.name.startswith(".") and (child / ".git").is_dir():
                found.append(str(child.resolve()))
    return found
