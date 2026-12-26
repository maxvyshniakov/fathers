"""Lane attribution: join RequestRecords to Lanefather lanes via fathers#200 agent metadata or worktree-cwd fallback."""
from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import unquote

from fathers_common.reviews import (
    candidate_lane_ids_from_review_label,
    extract_review_checkout_root,
    parse_review_checkout_name,
)

from .schema import RequestRecord, as_dict, as_list

T3_THREAD_REF_PREFIX = "t3-thread://"
COORDINATOR_LANE_ID = "coordinator"
_REF_SPLIT_RE = re.compile(r"[\s,]+")
_WORKTREE_LANE_RE = re.compile(r"/\.claude/worktrees/lane-([^/]+)(?:/|$)")
_INTEGRATE_WORKTREE_RE = re.compile(r"^(.+)/\.claude/worktrees/integrate[^/]*(?:/|$)")
_WORKTREE_ROOT_SPLIT_RE = re.compile(r"^(.+?)/\.claude/worktrees(?:/.*)?$")
_ANY_WORKTREE_RE = re.compile(r"^(.+?)/\.(?:claude|codex)/worktrees/([^/]+)(?:/|$)")
_T3_PATH_RE = re.compile(r"^(.*?/\.t3/worktrees)/(.+)$")
_GENERIC_DIRS = frozenset({"", "/", "tmp", "private", "var", "Users", "home"})
_COMMON_REPO_SUBDIRS = frozenset({
    "src", "lib", "libs", "app", "apps", "pkg", "pkgs", "packages", "test", "tests",
    "doc", "docs", "script", "scripts", "bin", "cmd", "internal", "config", "configs",
    "tools", "build", "dist", "out", "public", "assets", "static",
})


def _read_git_head_branch(head_file: Path) -> str:
    """Read the checked-out branch name (or short SHA when detached) from a Git HEAD file."""
    try:
        text = head_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return "HEAD"
    if text.startswith("ref:"):
        ref = text[len("ref:") :].strip()
        if ref.startswith("refs/heads/"):
            return ref[len("refs/heads/") :]
        return ref or "HEAD"
    if len(text) >= 7 and all(c in "0123456789abcdefABCDEF" for c in text[:7]):
        return text[:8]
    return "HEAD"


def _resolve_git_repo_and_branch(raw_path: str) -> tuple[str, str] | None:
    """Walk up from `raw_path` to find a Git repo/worktree and return `(repo_name, branch)` without subprocesses."""
    if not raw_path:
        return None
    try:
        current = Path(raw_path)
        if not current.exists():
            return None
        if current.is_file():
            current = current.parent
        current = current.resolve()
    except OSError:
        return None
    for directory in (current, *current.parents):
        dot_git = directory / ".git"
        if dot_git.is_dir():
            return directory.name, _read_git_head_branch(dot_git / "HEAD")
        if dot_git.is_file():
            try:
                content = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                return None
            if not content.startswith("gitdir:"):
                return None
            raw_gitdir = content[len("gitdir:") :].strip()
            gitdir = Path(raw_gitdir)
            if not gitdir.is_absolute():
                gitdir = (directory / gitdir).resolve()
            branch = _read_git_head_branch(gitdir / "HEAD")
            repo_name = directory.name
            commondir_file = gitdir / "commondir"
            if commondir_file.is_file():
                try:
                    raw_common = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                    common = Path(raw_common)
                    if not common.is_absolute():
                        common = (gitdir / common).resolve()
                    common_repo = _project_from_common_dir(str(common))
                    if common_repo:
                        repo_name = common_repo
                except OSError:
                    pass
            return repo_name, branch
    return None


def _t3_worktree_roots() -> list[str]:
    roots: list[str] = []
    raw_dir = os.environ.get("T3_WORKTREES_DIR", "").strip()
    if raw_dir:
        p = str(Path(raw_dir).expanduser()).rstrip("/")
        roots.append(p)
        real = os.path.realpath(p).rstrip("/")
        if real != p:
            roots.append(real)
    raw_home = os.environ.get("T3_HOME", "").strip()
    if raw_home:
        p = str(Path(raw_home).expanduser() / "worktrees").rstrip("/")
        roots.append(p)
        real = os.path.realpath(p).rstrip("/")
        if real != p:
            roots.append(real)
    return list(dict.fromkeys(roots))


def _classify_t3_parts(root: str, parts: list[str]) -> LaneMeta | None:
    """Disambiguate `<root>/<project>/t3-<id>/<child>` between a multi-repo T3 thread and a subdirectory inside a
    single-repo T3 worktree (checking `.git` on disk first, falling back safely when deleted)."""
    if len(parts) < 2:
        return None
    proj_or_ws, wt_or_thread = parts[0], parts[1]
    if len(parts) >= 3 and wt_or_thread.startswith("t3-") and wt_or_thread != "t3-":
        child = parts[2]
        thread_path = Path(root) / proj_or_ws / wt_or_thread
        child_path = thread_path / child
        is_multi: bool | None = None
        if (thread_path / ".git").exists():
            is_multi = False
        elif (child_path / ".git").exists():
            is_multi = True
        elif thread_path.is_dir():
            try:
                is_multi = any(
                    entry.is_dir() and not entry.is_symlink() and (entry / ".git").exists()
                    for entry in thread_path.iterdir()
                )
            except OSError:
                is_multi = False
        else:
            # Deleted from disk: treat common source subdirs as subdirectories of a single-repo T3 worktree.
            is_multi = child.lower() not in _COMMON_REPO_SUBDIRS
        if is_multi:
            return LaneMeta(
                lane_id=wt_or_thread,
                project=child,
                status="t3-thread",
                worktree=f"{root}/{proj_or_ws}/{wt_or_thread}/{child}",
                agents=(),
            )
    return LaneMeta(
        lane_id=wt_or_thread,
        project=proj_or_ws,
        status="t3-thread" if wt_or_thread.startswith("t3-") else "worktree",
        worktree=f"{root}/{proj_or_ws}/{wt_or_thread}",
        agents=(),
    )


def _match_t3_worktree_path(raw_path: str) -> LaneMeta | None:
    """Attribute a T3 worktree path (`~/.t3/worktrees/<project>/t3-<id>/<repo>` or `<project>/<wt>`)."""
    if not raw_path:
        return None
    norm = raw_path.rstrip("/")
    for root in _t3_worktree_roots():
        prefix = root + "/"
        if norm.startswith(prefix):
            parts = [p for p in norm[len(prefix) :].split("/") if p]
            return _classify_t3_parts(root, parts)
    matched = _T3_PATH_RE.match(norm)
    if matched:
        root = matched.group(1)
        parts = [p for p in matched.group(2).split("/") if p]
        return _classify_t3_parts(root, parts)
    return None


def _extract_thread_ids_from_ref(ref: Any) -> list[str]:
    """Extract URL-decoded T3 thread IDs from one or more `t3-thread://<ver>/<ws>/<id>` URIs."""
    if not isinstance(ref, str):
        return []
    stripped = ref.strip()
    if not stripped:
        return []
    ids: list[str] = []
    for token in _REF_SPLIT_RE.split(stripped):
        if not token.startswith(T3_THREAD_REF_PREFIX):
            continue
        tail = token[len(T3_THREAD_REF_PREFIX) :].split("#", 1)[0].split("?", 1)[0].rstrip("/")
        parts = tail.split("/")
        if len(parts) < 3 or not all(parts):
            continue
        tid = unquote(parts[-1]).strip()
        if tid:
            ids.append(tid)
    return ids


@dataclass(frozen=True)
class LaneMeta:
    lane_id: str
    project: str
    status: str
    worktree: str
    agents: tuple[dict[str, Any], ...]
    review_sessions: tuple[str, ...] = ()
    review_checkouts: tuple[str, ...] = ()
    specifier_sessions: tuple[str, ...] = ()
    common_dir: str = ""


def _repo_root_from_common_dir(common_dir: str) -> str:
    if not common_dir:
        return ""
    p = Path(common_dir)
    root = p.parent if p.name == ".git" else p
    return str(root).rstrip("/")


def _project_from_common_dir(common_dir: str) -> str:
    if not common_dir:
        return ""
    p = Path(common_dir)
    return p.parent.name if p.name == ".git" else p.name


def _collect_review_entries(data: dict[str, Any], sessions: list[str], checkouts: list[str]) -> None:
    """Collect reviewer session IDs, T3 thread refs, and checkout paths from a review receipt."""
    for key in ("session", "thread_id"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            sessions.append(val.strip())
    sessions.extend(_extract_thread_ids_from_ref(data.get("ref")))
    co = data.get("checkout")
    if isinstance(co, str) and co.strip():
        checkouts.append(co.strip())
    recorded = as_dict(data.get("recorded"))
    if recorded is not None:
        _collect_review_entries(recorded, sessions, checkouts)
    panel = as_list(data.get("panel"))
    if panel is not None:
        for raw_member in panel:
            member = as_dict(raw_member)
            if member is not None:
                _collect_review_entries(member, sessions, checkouts)
    delta = as_dict(data.get("delta"))
    if delta is not None:
        _collect_review_entries(delta, sessions, checkouts)


def _load_review_sidecars(
    directory: Path,
    known_lane_ids: set[str],
) -> dict[str, tuple[list[str], list[str]]]:
    """Read `<label>.review.json` files in a lane directory, returning lane_id -> (sessions, checkouts)."""
    by_lane: dict[str, tuple[list[str], list[str]]] = {}
    for path in sorted(directory.glob("*.review.json")):
        try:
            data = as_dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
        if data is None:
            continue
        sessions: list[str] = []
        checkouts: list[str] = []
        _collect_review_entries(data, sessions, checkouts)
        if not sessions and not checkouts:
            continue
        lane_ref = data.get("lane")
        target_keys: list[str] = []
        if isinstance(lane_ref, str) and lane_ref.strip():
            target_keys = [lane_ref.strip()]
        else:
            raw_covers = as_list(data.get("covers"))
            if raw_covers is not None:
                target_keys = [c.strip() for c in raw_covers if isinstance(c, str) and c.strip()]
            if not target_keys:
                stem = path.name[: -len(".review.json")]
                candidates = candidate_lane_ids_from_review_label(stem)
                fallback = next((c for c in candidates if c in known_lane_ids), candidates[0] if candidates else "")
                if fallback:
                    target_keys = [fallback]
        for target_key in target_keys:
            bucket = by_lane.setdefault(target_key, ([], []))
            bucket[0].extend(sessions)
            bucket[1].extend(checkouts)
    return by_lane


def discover_lane_dirs(home: Path | None = None, extra_dirs: list[Path] | None = None) -> list[Path]:
    """Find Lanefather state directories from LANEFATHER_STATE, extra_dirs, and projects.json."""
    root_home = home or Path.home()
    dirs: list[Path] = []
    if extra_dirs:
        dirs.extend(extra_dirs)
    env_state = os.environ.get("LANEFATHER_STATE", "").strip()
    if env_state:
        dirs.append(Path(os.path.expanduser(env_state)))
    machine = root_home / ".local" / "state" / "lanefather"
    if machine.is_dir():
        dirs.append(machine)
        registry = machine / "projects.json"
        if registry.is_file():
            try:
                data = json.loads(registry.read_text(encoding="utf-8"))
                data_dict = as_dict(data)
                projects = data_dict.get("projects") if data_dict is not None else data
                proj_list = as_list(projects)
                proj_dict = as_dict(projects)
                if proj_list is not None:
                    for raw_entry in proj_list:
                        entry = as_dict(raw_entry)
                        if entry is not None and isinstance(entry.get("state_dir"), str):
                            dirs.append(Path(os.path.expanduser(entry["state_dir"])))
                elif proj_dict is not None:
                    for raw_entry in proj_dict.values():
                        entry = as_dict(raw_entry)
                        if entry is not None and isinstance(entry.get("state_dir"), str):
                            dirs.append(Path(os.path.expanduser(entry["state_dir"])))
            except (OSError, ValueError):
                pass
    unique: list[Path] = []
    seen: set[str] = set()
    for d in dirs:
        key = str(d)
        if key not in seen and d.is_dir():
            seen.add(key)
            unique.append(d)
    return unique


def load_lanes(lane_dirs: list[Path]) -> list[LaneMeta]:
    """Read lane JSON records and sibling `<label>.review.json` receipts from Lanefather state directories."""
    found: list[LaneMeta] = []
    for directory in lane_dirs:
        raw_lanes: list[dict[str, Any]] = []
        known_ids: set[str] = set()
        for path in sorted(directory.glob("*.json")):
            if path.name.count(".") != 1 or path.name in {"projects.json", "settings.json"}:
                continue
            try:
                data = as_dict(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
            if data is None or not isinstance(data.get("id"), str):
                continue
            raw_lanes.append(data)
            known_ids.add(data["id"])
        reviews = _load_review_sidecars(directory, known_ids)
        for data in raw_lanes:
            lane_id = data["id"]
            worktree = str(data.get("worktree") or "")
            if worktree:
                worktree = os.path.realpath(worktree)
            raw_agents = as_list(data.get("agents"))
            agents = (
                tuple(a for item in raw_agents if (a := as_dict(item)) is not None)
                if raw_agents is not None
                else ()
            )
            common_dir = str(data.get("common_dir") or "")
            project = str(data.get("project") or _project_from_common_dir(common_dir))
            rev_sessions, rev_checkouts = reviews.get(lane_id, ([], []))
            spec_sessions: list[str] = []
            spec_dict = as_dict(data.get("specifier"))
            if spec_dict is not None:
                for key in ("session", "session_id", "thread_id"):
                    val = spec_dict.get(key)
                    if isinstance(val, str) and val.strip():
                        stripped_val = val.strip()
                        if stripped_val.startswith(T3_THREAD_REF_PREFIX):
                            spec_sessions.extend(_extract_thread_ids_from_ref(stripped_val))
                        else:
                            spec_sessions.append(stripped_val)
                spec_sessions.extend(_extract_thread_ids_from_ref(spec_dict.get("ref")))
            unique_sessions = tuple(dict.fromkeys(rev_sessions))
            unique_checkouts = tuple(dict.fromkeys(rev_checkouts))
            unique_spec_sessions = tuple(dict.fromkeys(spec_sessions))
            found.append(LaneMeta(
                lane_id=lane_id,
                project=project,
                status=str(data.get("status") or ""),
                worktree=worktree,
                agents=agents,
                review_sessions=unique_sessions,
                review_checkouts=unique_checkouts,
                specifier_sessions=unique_spec_sessions,
                common_dir=common_dir,
            ))
    return found


def _coordinator_lane(project: str) -> LaneMeta:
    return LaneMeta(lane_id=COORDINATOR_LANE_ID, project=project, status="coordinator", worktree="", agents=())


class LaneIndex:
    """Fast lookup from a RequestRecord to its attributed LaneMeta."""

    def __init__(
        self,
        lanes: list[LaneMeta],
        *,
        session_aliases: Mapping[str, Iterable[str]] | None = None,
        coordinator_sessions: Mapping[str, str] | None = None,
        session_parents: Mapping[str, str] | None = None,
        session_worktrees: Mapping[str, str] | None = None,
    ):
        self.lanes = lanes
        self.by_id: dict[tuple[str, str], LaneMeta] = {(lane.project, lane.lane_id): lane for lane in lanes}
        self._by_bare_id: dict[str, list[LaneMeta]] = {}
        self.by_transcript: dict[str, LaneMeta] = {}
        self.by_subagent: dict[str, LaneMeta] = {}
        self.by_session: dict[str, LaneMeta] = {}
        self.session_roles: dict[str, str] = {}
        self.review_checkout_paths: set[str] = set()
        self.by_worktree: list[tuple[str, LaneMeta]] = []
        self.known_projects: set[str] = {lane.project for lane in lanes if lane.project}
        self._realpath_cache: dict[str, str] = {}
        self._lane_path_cache: dict[tuple[str, str], tuple[LaneMeta | None, bool]] = {}
        self._git_info_cache: dict[str, tuple[str, str] | None] = {}
        self._fallback_lanes: dict[tuple[str, str], LaneMeta] = {}
        known_roots_map: dict[str, str] = {}
        self._project_roots_by_project: dict[str, set[str]] = {}
        self.coordinator_sessions: dict[str, str] = {}
        self._session_parents: dict[str, str] = dict(session_parents) if session_parents else {}
        self._session_worktrees: dict[str, str] = dict(session_worktrees) if session_worktrees else {}

        if coordinator_sessions:
            for sid, ws in coordinator_sessions.items():
                if not sid:
                    continue
                self.coordinator_sessions[sid] = ws
                if session_aliases:
                    for alias in session_aliases.get(sid, ()):
                        if alias and alias not in self.coordinator_sessions:
                            self.coordinator_sessions[alias] = ws

        transcript_claims: dict[str, dict[tuple[str, str], LaneMeta]] = {}
        subagent_claims: dict[str, dict[tuple[str, str], LaneMeta]] = {}
        session_claims: dict[str, dict[tuple[str, str], LaneMeta]] = {}
        session_role_hints: dict[str, set[str]] = {}
        seen_worktrees: set[tuple[str, str, str]] = set()

        def _register_project_root(raw_root: str, proj: str) -> None:
            norm = raw_root.rstrip("/")
            if not norm or not proj:
                return
            known_roots_map[norm] = proj
            self._project_roots_by_project.setdefault(proj, set()).add(norm)
            resolved = self._realpath(norm).rstrip("/")
            if resolved and resolved != norm:
                known_roots_map[resolved] = proj
                self._project_roots_by_project.setdefault(proj, set()).add(resolved)

        def _claim_session(sid: str, lane_key: tuple[str, str], lane: LaneMeta, role_hint: str = "") -> None:
            if not sid:
                return
            session_claims.setdefault(sid, {})[lane_key] = lane
            if role_hint:
                session_role_hints.setdefault(sid, set()).add(role_hint)
            if session_aliases:
                for alias in session_aliases.get(sid, ()):
                    if alias and alias != sid:
                        session_claims.setdefault(alias, {})[lane_key] = lane
                        if role_hint:
                            session_role_hints.setdefault(alias, set()).add(role_hint)

        for lane in lanes:
            lane_key = (lane.project, lane.lane_id)
            self._by_bare_id.setdefault(lane.lane_id, []).append(lane)
            if lane.common_dir and lane.project:
                _register_project_root(_repo_root_from_common_dir(lane.common_dir), lane.project)
            if lane.worktree and lane.project:
                root_match = _WORKTREE_ROOT_SPLIT_RE.match(lane.worktree)
                if root_match:
                    _register_project_root(root_match.group(1), lane.project)
            for agent in lane.agents:
                tp = agent.get("transcript_path")
                if isinstance(tp, str) and tp:
                    transcript_claims.setdefault(tp, {})[lane_key] = lane
                    resolved_tp = self._realpath(tp)
                    transcript_claims.setdefault(resolved_tp, {})[lane_key] = lane
                sub = agent.get("subagent_id")
                if isinstance(sub, str) and sub:
                    subagent_claims.setdefault(sub, {})[lane_key] = lane
                sess = agent.get("session_id")
                if isinstance(sess, str) and sess:
                    _claim_session(sess, lane_key, lane)
                tid = agent.get("thread_id")
                if isinstance(tid, str) and tid:
                    _claim_session(tid, lane_key, lane)
            for rev_sess in lane.review_sessions:
                if rev_sess:
                    _claim_session(rev_sess, lane_key, lane, "review")
            for spec_sess in lane.specifier_sessions:
                if spec_sess:
                    _claim_session(spec_sess, lane_key, lane, "specify")
            if lane.worktree:
                wt_key = (lane.worktree, lane.project, lane.lane_id)
                if wt_key not in seen_worktrees:
                    seen_worktrees.add(wt_key)
                    self.by_worktree.append((lane.worktree, lane))
            for checkout in lane.review_checkouts:
                if not checkout:
                    continue
                for candidate in (checkout, self._realpath(checkout)):
                    self.review_checkout_paths.add(candidate)
                    co_key = (candidate, lane.project, lane.lane_id)
                    if co_key not in seen_worktrees:
                        seen_worktrees.add(co_key)
                        self.by_worktree.append((candidate, lane))

        # Enforce uniform 1:1 lane uniqueness across transcript_path, subagent_id, session_id, and thread_id:
        # multi-lane coordinator sessions/transcripts fall through to per-request worktree/checkout matching.
        for tp_key, claimed in transcript_claims.items():
            if len(claimed) == 1:
                self.by_transcript[tp_key] = next(iter(claimed.values()))
        for sub_key, claimed in subagent_claims.items():
            if len(claimed) == 1:
                self.by_subagent[sub_key] = next(iter(claimed.values()))
        for sess_id, claimed in session_claims.items():
            if len(claimed) == 1:
                self.by_session[sess_id] = next(iter(claimed.values()))
        for sess_id, hints in session_role_hints.items():
            if len(hints) == 1:
                self.session_roles[sess_id] = next(iter(hints))

        # Longest root/worktree/checkout path first so nested paths match the most specific root.
        self._known_project_roots: list[tuple[str, str]] = sorted(
            known_roots_map.items(),
            key=lambda item: len(item[0]),
            reverse=True,
        )
        self.by_worktree.sort(key=lambda item: len(item[0]), reverse=True)

    def _realpath(self, path: str) -> str:
        cached = self._realpath_cache.get(path)
        if cached is None:
            cached = os.path.realpath(path)
            self._realpath_cache[path] = cached
        return cached

    def get_lane(self, lane_id: str, project: str = "") -> LaneMeta | None:
        if (project, lane_id) in self.by_id:
            return self.by_id[(project, lane_id)]
        if (project, lane_id) in self._fallback_lanes:
            return self._fallback_lanes[(project, lane_id)]
        if lane_id == COORDINATOR_LANE_ID:
            return _coordinator_lane(project)
        if not project:
            matches = self._by_bare_id.get(lane_id) or []
            if len(matches) == 1:
                return matches[0]
        return None

    def _project_for_path(self, raw_path: str) -> str:
        """Resolve a repo or worktree path to a known Lanefather project root, or return ''."""
        if not raw_path or not self._known_project_roots:
            return ""
        candidates = [raw_path]
        resolved = self._realpath(raw_path)
        if resolved != raw_path:
            candidates.append(resolved)
        for cand in candidates:
            norm = cand.rstrip("/")
            for root, proj in self._known_project_roots:
                if norm == root or norm.startswith(root + os.sep):
                    return proj
        return ""

    def _lane_matches_repo_root(self, lane: LaneMeta, wt_parent_repo: str) -> bool:
        norm_repo = wt_parent_repo.rstrip("/")
        if not norm_repo:
            return False
        real_repo = self._realpath(norm_repo).rstrip("/")
        lane_roots: set[str] = set()
        if lane.common_dir:
            root = _repo_root_from_common_dir(lane.common_dir)
            if root:
                lane_roots.add(root)
                lane_roots.add(self._realpath(root).rstrip("/"))
        if lane.worktree:
            wt_split = _WORKTREE_ROOT_SPLIT_RE.match(lane.worktree)
            if wt_split:
                root = wt_split.group(1).rstrip("/")
                lane_roots.add(root)
                lane_roots.add(self._realpath(root).rstrip("/"))
        if not lane_roots and lane.project:
            lane_roots = set(self._project_roots_by_project.get(lane.project, ()))
        if lane_roots:
            return norm_repo in lane_roots or real_repo in lane_roots
        if lane.project:
            return Path(norm_repo).name.lower() == lane.project.lower()
        return False

    def _match_worktree_lane_path(self, raw_path: str) -> LaneMeta | None:
        """Map a `/.claude/worktrees/lane-<id>` path back to its owning lane even after worktree cleanup."""
        match = _WORKTREE_LANE_RE.search(raw_path)
        if not match:
            return None
        split = _WORKTREE_ROOT_SPLIT_RE.match(raw_path.rstrip("/"))
        if not split:
            return None
        wt_parent_repo = split.group(1)
        candidate_id = match.group(1)
        matches = self._by_bare_id.get(candidate_id)
        if not matches:
            return None
        scoped = [lane for lane in matches if self._lane_matches_repo_root(lane, wt_parent_repo)]
        if len(scoped) == 1:
            return scoped[0]
        return None

    def _match_review_checkout_path(self, raw_path: str) -> LaneMeta | None:
        """Map a detached `<label>-checkout-<pid>` review checkout path back to its owning lane."""
        parts = Path(raw_path).parts
        for part in reversed(parts):
            parsed = parse_review_checkout_name(part)
            if parsed is None:
                continue
            label, _pid = parsed
            for candidate_id in candidate_lane_ids_from_review_label(label):
                matches = self._by_bare_id.get(candidate_id)
                if not matches:
                    continue
                if len(matches) == 1:
                    return matches[0]
                # Disambiguate when multiple projects share a lane_id by matching project name in path.
                lower_path = raw_path.lower()
                proj_matches = [lane for lane in matches if lane.project and lane.project.lower() in lower_path]
                if len(proj_matches) == 1:
                    return proj_matches[0]
        return None

    def _session_role_for_record(self, record: RequestRecord) -> str:
        if record.session_id and record.session_id in self.session_roles:
            return self.session_roles[record.session_id]
        if record.agent_id and record.agent_id in self.session_roles:
            return self.session_roles[record.agent_id]
        return ""

    def infer_role(self, record: RequestRecord) -> str:
        """Fast role-only inference from session_roles and review-checkout paths without transcript realpath."""
        session_role = self._session_role_for_record(record)
        if session_role:
            return session_role
        if record.project:
            if record.project in self.review_checkout_paths or extract_review_checkout_root(record.project):
                return "review"
            for wt in self.review_checkout_paths:
                if record.project.startswith(wt + os.sep):
                    return "review"
        return ""

    def match_with_role(self, record: RequestRecord) -> tuple[LaneMeta | None, str]:
        session_role = self._session_role_for_record(record)
        # 1. Exact 1:1 agent/reviewer metadata matches (transcript_path -> subagent_id -> session_id/thread_id).
        if record.transcript_path:
            if record.transcript_path in self.by_transcript:
                return self.by_transcript[record.transcript_path], session_role
            resolved_tp = self._realpath(record.transcript_path)
            if resolved_tp in self.by_transcript:
                return self.by_transcript[resolved_tp], session_role
        if record.agent_id and record.agent_id in self.by_subagent:
            return self.by_subagent[record.agent_id], session_role
        if record.session_id and record.session_id in self.by_session:
            return self.by_session[record.session_id], session_role
        if record.agent_id and record.agent_id != record.session_id and record.agent_id in self.by_session:
            return self.by_session[record.agent_id], session_role
        # 2. Fallback: the request's project/cwd against lane worktrees, review checkouts and integrate/* worktrees.
        resolved_cwd = ""
        if record.project:
            resolved_cwd = self._realpath(record.project)
            path_lane, is_review = self._match_managed_path(record.project, resolved_cwd)
            if path_lane is not None:
                return path_lane, "review" if is_review else session_role
            # When Lanefather state exists, never give explicit lane-* worktrees or detached review checkouts
            # a fallback; leave them unattributed so late binding upgrades them once the lane JSON exists.
            if self._is_pending_lane_path(record.project, resolved_cwd):
                return None, session_role
        # 3. Known coordinator parent sessions on known projects.
        if record.agent_role == "main":
            coord_ws: str | None = None
            if record.session_id and record.session_id in self.coordinator_sessions:
                coord_ws = self.coordinator_sessions[record.session_id]
            elif record.agent_id and record.agent_id in self.coordinator_sessions:
                coord_ws = self.coordinator_sessions[record.agent_id]
            if coord_ws is not None:
                coord_proj = (
                    self._project_for_path(record.project)
                    if record.project
                    else self._project_for_path(coord_ws)
                )
                if coord_proj:
                    return _coordinator_lane(coord_proj), session_role
        # 4. Attribution without a Lanefather match, most specific first.
        return next(self._fallback_matches(record, resolved_cwd), None), session_role

    def _match_managed_path(self, raw_path: str, resolved: str) -> tuple[LaneMeta | None, bool]:
        """Return `(lane, is_review_checkout)` for a path Lanefather state accounts for: a lane, else the
        coordinator for an `integrate*` worktree of a known project. A pending lane path matches neither."""
        lane, is_review = self._match_lane_path(raw_path, resolved)
        if lane is not None:
            return lane, is_review
        if _INTEGRATE_WORKTREE_RE.match(raw_path) and not self._is_pending_lane_path(raw_path, resolved):
            coord_proj = self._project_for_path(raw_path)
            if coord_proj:
                return _coordinator_lane(coord_proj), False
        return None, False

    def _match_lane_path(self, raw_path: str, resolved: str) -> tuple[LaneMeta | None, bool]:
        """Return `(lane, is_review_checkout)` for a path inside a lane's worktree or recorded review checkout."""
        # Many sessions share a path, and one search walks every worktree of every lane.
        key = (raw_path, resolved)
        found = self._lane_path_cache.get(key)
        if found is None:
            found = self._lane_path_cache[key] = self._find_lane_path(raw_path, resolved)
        return found

    def _find_lane_path(self, raw_path: str, resolved: str) -> tuple[LaneMeta | None, bool]:
        for wt, lane in self.by_worktree:
            if (
                resolved == wt
                or resolved.startswith(wt + os.sep)
                or raw_path == wt
                or raw_path.startswith(wt + os.sep)
            ):
                return lane, wt in self.review_checkout_paths
        candidates = (raw_path,) if resolved == raw_path else (raw_path, resolved)
        for cand in candidates:
            wt_lane = self._match_worktree_lane_path(cand)
            if wt_lane is not None:
                return wt_lane, False
        for cand in candidates:
            checkout_lane = self._match_review_checkout_path(cand)
            if checkout_lane is not None:
                return checkout_lane, True
        return None, False

    def _is_pending_lane_path(self, raw_path: str, resolved: str) -> bool:
        """Whether a path names a lane worktree or review checkout; with Lanefather state, an unmatched one waits
        for its lane JSON instead of taking a fallback attribution."""
        if not self.lanes:
            return False
        return any(
            bool(_WORKTREE_LANE_RE.search(cand) or extract_review_checkout_root(cand))
            for cand in (raw_path, resolved)
            if cand
        )

    def _delegation_chain(self, record: RequestRecord) -> list[str]:
        """Return the record's own session IDs, then each delegating parent up to the root (cycle-safe)."""
        chain = list(dict.fromkeys(sid for sid in (record.session_id, record.agent_id) if sid))
        # `chain` grows while it is walked: every parent is itself looked up for its own parent.
        for sid in chain:
            parent = self._session_parents.get(sid)
            if parent and parent not in chain:
                chain.append(parent)
        return chain

    def _fallback_matches(self, record: RequestRecord, resolved_cwd: str) -> Iterator[LaneMeta]:
        """Yield fallback attributions, most specific first: the record's own named worktree, then for a delegated
        subagent the session that delegated it, then the Git branch or workspace its cwd is in."""
        if record.project:
            named = self._match_named_worktree(record.project, resolved_cwd)
            if named is not None:
                yield named
        inherited, is_pending = self._inherited_match(record, resolved_cwd)
        if inherited is not None:
            yield inherited
        if not is_pending:
            generic = self._match_branch_or_workspace(record.project, resolved_cwd)
            if generic is not None:
                yield generic

    def _inherited_match(self, record: RequestRecord, resolved_cwd: str) -> tuple[LaneMeta | None, bool]:
        """Return `(lane, is_pending)` from a subagent's nearest attributable ancestor: a lane session, a worktree
        or a coordinator. `is_pending` says that ancestor works in a lane whose JSON is not there yet."""
        if record.agent_role != "subagent" or self._is_pending_lane_path(record.project, resolved_cwd):
            return None, False
        for sid in self._delegation_chain(record):
            if sid in self.by_session:
                return self.by_session[sid], False
            worktree = self._session_worktrees.get(sid, "")
            if worktree:
                resolved_wt = self._realpath(worktree)
                lane, _is_review = self._match_managed_path(worktree, resolved_wt)
                if lane is not None:
                    return lane, False
                if self._is_pending_lane_path(worktree, resolved_wt):
                    return None, True
                named = self._match_named_worktree(worktree, resolved_wt)
                if named is not None:
                    return named, False
            if sid in self.coordinator_sessions:
                coord_proj = self._project_for_path(record.project or self.coordinator_sessions[sid])
                # Outside known projects a delegating session is no coordinator: its own parent may still match.
                if coord_proj:
                    return _coordinator_lane(coord_proj), False
        return None, False

    def _match_named_worktree(self, raw_path: str, resolved: str) -> LaneMeta | None:
        """Attribute a T3, `.claude/worktrees/<name>` or `.codex/worktrees/<name>` worktree path by its name."""
        candidates = (raw_path, resolved) if resolved and resolved != raw_path else (raw_path,)
        for cand in candidates:
            t3_lane = _match_t3_worktree_path(cand)
            if t3_lane is not None:
                self._fallback_lanes[(t3_lane.project, t3_lane.lane_id)] = t3_lane
                return t3_lane
        if self._is_pending_lane_path(raw_path, resolved):
            return None
        for cand in candidates:
            wt_match = _ANY_WORKTREE_RE.match(cand.rstrip("/"))
            if wt_match:
                repo_name = Path(wt_match.group(1).rstrip("/")).name
                wt_name = wt_match.group(2)
                if repo_name and wt_name:
                    meta = LaneMeta(
                        lane_id=wt_name,
                        project=repo_name,
                        status="worktree",
                        worktree=cand[: wt_match.end()].rstrip("/"),
                        agents=(),
                    )
                    self._fallback_lanes[(meta.project, meta.lane_id)] = meta
                    return meta
        return None

    def _git_repo_and_branch(self, raw_path: str) -> tuple[str, str] | None:
        if raw_path not in self._git_info_cache:
            self._git_info_cache[raw_path] = _resolve_git_repo_and_branch(raw_path)
        return self._git_info_cache[raw_path]

    def _match_branch_or_workspace(self, raw_path: str, resolved_cwd: str) -> LaneMeta | None:
        """Attribute a path by its Git repo/branch or directory name when Lanefather state is absent or does not
        manage that repo."""
        if not raw_path:
            return None
        # When Lanefather lanes exist, keep pending `lane-*` worktrees and detached review checkouts
        # unattributed so late binding upgrades them once their lane JSON appears.
        has_lanes = bool(self.lanes)
        if self._is_pending_lane_path(raw_path, resolved_cwd):
            return None

        # 1. Real Git repository checkout on disk -> (repo_name, branch).
        # When Lanefather lanes exist, skip known Lanefather project roots so late-binding to coordinator/lanes
        # is never blocked by an eager branch stamp.
        if not has_lanes or (
            not self._project_for_path(raw_path)
            and (not resolved_cwd or resolved_cwd == raw_path or not self._project_for_path(resolved_cwd))
        ):
            git_info = self._git_repo_and_branch(raw_path)
            if git_info is None and resolved_cwd and resolved_cwd != raw_path:
                git_info = self._git_repo_and_branch(resolved_cwd)
            if git_info is not None:
                repo_name, branch = git_info
                if repo_name and branch:
                    meta = LaneMeta(
                        lane_id=branch,
                        project=repo_name,
                        status="branch",
                        worktree="",
                        agents=(),
                    )
                    self._fallback_lanes[(meta.project, meta.lane_id)] = meta
                    return meta

        # 2. Standalone fallback when no Lanefather state exists: derive repo/workspace name from cwd.
        if not has_lanes:
            norm = raw_path.rstrip("/")
            name = Path(norm).name
            home_str = str(Path.home()).rstrip("/")
            if name and name not in _GENERIC_DIRS and norm != home_str:
                meta = LaneMeta(
                    lane_id="workspace",
                    project=name,
                    status="repo",
                    worktree="",
                    agents=(),
                )
                self._fallback_lanes[(meta.project, meta.lane_id)] = meta
                return meta
        return None

    def hydrate_fallback(self, record: RequestRecord) -> None:
        """Populate fallback LaneMeta status for an already-attributed record read from `daily/*.jsonl` when its
        `(lane_project, lane_id)` is absent from Lanefather `by_id` (preserving status across collect -> report)."""
        if not record.lane_id or record.lane_id == COORDINATOR_LANE_ID:
            return
        key = (record.lane_project, record.lane_id)
        if key in self.by_id or key in self._fallback_lanes:
            return
        resolved_cwd = self._realpath(record.project) if record.project else ""
        for inferred in self._fallback_matches(record, resolved_cwd):
            if (inferred.project, inferred.lane_id) == key:
                self._fallback_lanes[key] = inferred
                return
        if record.lane_id.startswith("t3-"):
            self._fallback_lanes[key] = LaneMeta(
                lane_id=record.lane_id,
                project=record.lane_project,
                status="t3-thread",
                worktree="",
                agents=(),
            )
        elif record.lane_id == "workspace":
            self._fallback_lanes[key] = LaneMeta(
                lane_id=record.lane_id,
                project=record.lane_project,
                status="repo",
                worktree="",
                agents=(),
            )

    def rebind(self, record: RequestRecord) -> str:
        """Attribute a stored record that has no lane or only the coordinator, now that more lanes may be known.
        Returns the inferred task role."""
        lane, inferred_role = self.match_with_role(record)
        if lane is not None and (not record.lane_id or lane.lane_id != COORDINATOR_LANE_ID):
            record.lane_id = lane.lane_id
            record.lane_project = lane.project
        return inferred_role

    def match(self, record: RequestRecord) -> LaneMeta | None:
        return self.match_with_role(record)[0]

    def attribute(self, records: list[RequestRecord]) -> None:
        for record in records:
            lane, inferred_role = self.match_with_role(record)
            if lane is not None:
                record.lane_id = lane.lane_id
                record.lane_project = lane.project
            if inferred_role and not record.task_role:
                record.task_role = inferred_role
