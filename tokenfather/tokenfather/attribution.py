"""Lane attribution: join RequestRecords to Lanefather lanes via fathers#200 agent metadata or worktree-cwd fallback."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import unquote

from fathers_common.reviews import candidate_lane_ids_from_review_label, parse_review_checkout_name

from .schema import RequestRecord, as_dict, as_list

T3_THREAD_REF_PREFIX = "t3-thread://"
_REF_SPLIT_RE = re.compile(r"[\s,]+")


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
            project = str(data.get("project") or _project_from_common_dir(str(data.get("common_dir") or "")))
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
            ))
    return found


class LaneIndex:
    """Fast lookup from a RequestRecord to its attributed LaneMeta."""

    def __init__(
        self,
        lanes: list[LaneMeta],
        *,
        session_aliases: Mapping[str, Iterable[str]] | None = None,
    ):
        self.lanes = lanes
        self.by_id: dict[tuple[str, str], LaneMeta] = {(lane.project, lane.lane_id): lane for lane in lanes}
        self._by_bare_id: dict[str, list[LaneMeta]] = {}
        self.by_transcript: dict[str, LaneMeta] = {}
        self.by_subagent: dict[str, LaneMeta] = {}
        self.by_session: dict[str, LaneMeta] = {}
        self.by_worktree: list[tuple[str, LaneMeta]] = []

        transcript_claims: dict[str, dict[tuple[str, str], LaneMeta]] = {}
        subagent_claims: dict[str, dict[tuple[str, str], LaneMeta]] = {}
        session_claims: dict[str, dict[tuple[str, str], LaneMeta]] = {}
        seen_worktrees: set[tuple[str, str, str]] = set()

        def _claim_session(sid: str, lane_key: tuple[str, str], lane: LaneMeta) -> None:
            if not sid:
                return
            session_claims.setdefault(sid, {})[lane_key] = lane
            if session_aliases:
                for alias in session_aliases.get(sid, ()):
                    if alias and alias != sid:
                        session_claims.setdefault(alias, {})[lane_key] = lane

        for lane in lanes:
            lane_key = (lane.project, lane.lane_id)
            self._by_bare_id.setdefault(lane.lane_id, []).append(lane)
            for agent in lane.agents:
                tp = agent.get("transcript_path")
                if isinstance(tp, str) and tp:
                    transcript_claims.setdefault(tp, {})[lane_key] = lane
                    resolved_tp = os.path.realpath(tp)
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
                    _claim_session(rev_sess, lane_key, lane)
            for spec_sess in lane.specifier_sessions:
                if spec_sess:
                    _claim_session(spec_sess, lane_key, lane)
            if lane.worktree:
                wt_key = (lane.worktree, lane.project, lane.lane_id)
                if wt_key not in seen_worktrees:
                    seen_worktrees.add(wt_key)
                    self.by_worktree.append((lane.worktree, lane))
            for checkout in lane.review_checkouts:
                if not checkout:
                    continue
                for candidate in (checkout, os.path.realpath(checkout)):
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

        # Longest worktree/checkout path first so nested paths match the most specific worktree.
        self.by_worktree.sort(key=lambda item: len(item[0]), reverse=True)

    def get_lane(self, lane_id: str, project: str = "") -> LaneMeta | None:
        if (project, lane_id) in self.by_id:
            return self.by_id[(project, lane_id)]
        if not project:
            matches = self._by_bare_id.get(lane_id) or []
            if len(matches) == 1:
                return matches[0]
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

    def match(self, record: RequestRecord) -> LaneMeta | None:
        # 1. Exact 1:1 agent/reviewer metadata matches (transcript_path -> subagent_id -> session_id/thread_id).
        if record.transcript_path:
            if record.transcript_path in self.by_transcript:
                return self.by_transcript[record.transcript_path]
            resolved_tp = os.path.realpath(record.transcript_path)
            if resolved_tp in self.by_transcript:
                return self.by_transcript[resolved_tp]
        if record.agent_id and record.agent_id in self.by_subagent:
            return self.by_subagent[record.agent_id]
        if record.session_id and record.session_id in self.by_session:
            return self.by_session[record.session_id]
        if record.agent_id and record.agent_id != record.session_id and record.agent_id in self.by_session:
            return self.by_session[record.agent_id]
        # 2. Fallback: lane's worktree or recorded review checkout path against the request's project/cwd.
        if record.project:
            resolved_cwd = os.path.realpath(record.project)
            for wt, lane in self.by_worktree:
                if (
                    resolved_cwd == wt
                    or resolved_cwd.startswith(wt + os.sep)
                    or record.project == wt
                    or record.project.startswith(wt + os.sep)
                ):
                    return lane
            checkout_lane = self._match_review_checkout_path(record.project)
            if checkout_lane is not None:
                return checkout_lane
            if resolved_cwd != record.project:
                checkout_lane = self._match_review_checkout_path(resolved_cwd)
                if checkout_lane is not None:
                    return checkout_lane
        return None

    def attribute(self, records: list[RequestRecord]) -> None:
        for record in records:
            lane = self.match(record)
            if lane is not None:
                record.lane_id = lane.lane_id
                record.lane_project = lane.project
