"""Shared read-only T3 Code statev2.sqlite lookup and subagent header detection."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
import contextlib
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any

from fathers_common.reviews import extract_review_checkout_root

from ..schema import as_dict

SUBAGENT_HEADER_RE = re.compile(
    r"(?:^|\n)\s*(?:"
    r"you are (?:running as )?(?:a |an |the )?(?:[\w-]+\s+){0,3}?sub-?agent\b"
    r"|act as (?:a |an |the )?(?:[\w-]+\s+){0,3}?sub-?agent\b"
    r"|role:\s*[^\n]*\bsub-?agent\b"
    r")",
    re.IGNORECASE,
)
PROMPT_WORKTREE_HEADER_RE = re.compile(
    r"(?:^|\n)[ \t]*(?:[-*][ \t]+)?(?:\*\*)?Worktree(?:\*\*)?:[ \t]*[`\"']?(/[^\s`\"'<>]+)",
    re.IGNORECASE,
)
PROMPT_WORKTREE_PATH_RE = re.compile(r"(/[^\s`\"'<>()]+/\.claude/worktrees/[^/\s`\"'<>()]+)")
_WORKTREE_REPO_ROOT_RE = re.compile(r"^(.+?)/\.claude/worktrees/[^/]+(?:/.*)?$")
PROMPT_ABS_PATH_RE = re.compile(r"(/[^\s`\"'<>()]+)")
HOME_IGNORED_RE = re.compile(
    r"^/(?:home|Users)/[^/]+/(?:\.t3(?:/|$)|\.gemini(?:/|$)|\.claude/skills(?:/|$)|\.agents(?:/|$)|\.config(?:/|$)|mastack(?:/|$))"
)
HOME_IGNORED_REL_PREFIXES = (".t3", ".gemini", ".claude/skills", ".agents", ".config", "mastack")


def is_ignored_path(path_str: str, *, home: Path | None = None) -> bool:
    """Return True if path_str is under a $HOME-level tool/config/scratch directory (not an in-repo dotdir)."""
    if not path_str or not path_str.startswith("/"):
        return True
    normalized = path_str.rstrip("/")
    if "/.t3/userdata/antigravity-tmp/" in path_str:
        return False
    if HOME_IGNORED_RE.match(normalized):
        return True
    home_str = str(home if home is not None else Path.home()).rstrip("/")
    if home_str and normalized.startswith(home_str + "/"):
        rel = normalized[len(home_str) + 1 :]
        for prefix in HOME_IGNORED_REL_PREFIXES:
            if rel == prefix or rel.startswith(prefix + "/"):
                return True
    return False


def clean_extracted_path(raw: str) -> str:
    cleaned = raw.strip().strip("\"'`()[]{},;<>")
    return cleaned.rstrip(".,;:")


def extract_prompt_worktree(text: str, *, home: Path | None = None) -> str:
    """Extract an explicit worktree or review-checkout path from a delegated prompt, or return ''."""
    if not text:
        return ""
    wt = PROMPT_WORKTREE_HEADER_RE.search(text)
    if wt:
        candidate = clean_extracted_path(wt.group(1))
        if not is_ignored_path(candidate, home=home):
            return candidate
    wt_path = PROMPT_WORKTREE_PATH_RE.search(text)
    if wt_path:
        candidate = clean_extracted_path(wt_path.group(1))
        if not is_ignored_path(candidate, home=home):
            return candidate
    for match in PROMPT_ABS_PATH_RE.finditer(text):
        candidate = clean_extracted_path(match.group(1))
        co_root = extract_review_checkout_root(candidate)
        if co_root and not is_ignored_path(co_root, home=home):
            return co_root
    return ""


def can_apply_prompt_worktree(current_cwd: str, prompt_worktree: str) -> bool:
    """Return True when a prompt-extracted worktree/review path may replace `current_cwd`.

    Allowed only when `current_cwd` is empty, or (for `.claude/worktrees/<name>` paths) when
    `current_cwd` is the main checkout of that same repository, or (for detached review checkouts)
    when `current_cwd` is not already a worktree or review checkout.
    """
    if not prompt_worktree:
        return False
    norm_cwd = current_cwd.rstrip("/")
    if not norm_cwd:
        return True
    if PROMPT_WORKTREE_PATH_RE.search(norm_cwd) or extract_review_checkout_root(norm_cwd):
        return False
    wt_match = _WORKTREE_REPO_ROOT_RE.match(prompt_worktree.rstrip("/"))
    if wt_match:
        wt_repo = wt_match.group(1)
        if norm_cwd == wt_repo or norm_cwd.startswith(wt_repo + "/"):
            return True
        try:
            real_cwd = os.path.realpath(norm_cwd)
            real_repo = os.path.realpath(wt_repo)
            return real_cwd == real_repo or real_cwd.startswith(real_repo + os.sep)
        except OSError:
            return False
    return bool(extract_review_checkout_root(prompt_worktree))


def _parse_json_dict(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return as_dict(json.loads(raw))
    except ValueError:
        return None


@dataclass(frozen=True)
class T3ThreadInfo:
    """Workspace and role metadata resolved from T3's read-only statev2.sqlite."""

    thread_id: str
    workspace: str
    is_subagent: bool
    title: str = ""
    is_coordinator: bool = False
    worktree_path: str = ""


@dataclass(frozen=True)
class T3LaneContext:
    """Session relations from statev2.sqlite that `LaneIndex` joins on (keys are T3 thread IDs and native IDs)."""

    session_aliases: dict[str, tuple[str, ...]]
    coordinator_sessions: dict[str, str]
    session_parents: dict[str, str]
    session_worktrees: dict[str, str]


class T3WorkspaceIndex:
    """Read-only lookup between provider native conversation/session IDs and T3 thread metadata."""

    def __init__(
        self,
        by_conv_id: dict[str, T3ThreadInfo] | None = None,
        *,
        thread_native_ids: Mapping[str, Iterable[str]] | None = None,
        coordinator_workspaces: Mapping[str, str] | None = None,
        thread_parents: Mapping[str, str] | None = None,
        thread_worktrees: Mapping[str, str] | None = None,
    ):
        self._by_conv_id: dict[str, T3ThreadInfo] = dict(by_conv_id) if by_conv_id else {}
        by_thread_id: dict[str, list[str]] = {}
        coord_ws: dict[str, str] = {}
        for conv_id, info in self._by_conv_id.items():
            if conv_id and info.thread_id:
                bucket = by_thread_id.setdefault(info.thread_id, [])
                if conv_id not in bucket:
                    bucket.append(conv_id)
            if info.is_coordinator:
                if info.thread_id:
                    coord_ws.setdefault(info.thread_id, info.workspace)
                if conv_id:
                    coord_ws.setdefault(conv_id, info.workspace)
        if thread_native_ids is not None:
            for tid, native_ids in thread_native_ids.items():
                if not tid:
                    continue
                bucket = by_thread_id.setdefault(tid, [])
                for conv_id in native_ids:
                    if conv_id and conv_id not in bucket:
                        bucket.append(conv_id)
        if coordinator_workspaces is not None:
            for sid, ws in coordinator_workspaces.items():
                if sid:
                    coord_ws[sid] = ws
        self._by_thread_id: dict[str, tuple[str, ...]] = {
            tid: tuple(cids) for tid, cids in by_thread_id.items()
        }
        self._coordinator_workspaces: dict[str, str] = coord_ws
        self._thread_parents: dict[str, str] = dict(thread_parents) if thread_parents else {}
        self._thread_worktrees: dict[str, str] = dict(thread_worktrees) if thread_worktrees else {}

    def lookup(self, conv_id: str) -> T3ThreadInfo | None:
        return self._by_conv_id.get(conv_id)

    def native_ids_for_thread(self, thread_id: str) -> tuple[str, ...]:
        return self._by_thread_id.get(thread_id, ())

    def coordinator_sessions(self) -> dict[str, str]:
        """Return mapping of coordinator thread/native session ID -> workspace path."""
        return dict(self._coordinator_workspaces)

    def _with_native_ids(self, by_thread: Mapping[str, str]) -> dict[str, str]:
        """Extend a thread-keyed mapping to native IDs, skipping a native ID whose threads disagree."""
        values: dict[str, set[str]] = {}
        for thread_id, native_ids in self._by_thread_id.items():
            for native_id in native_ids:
                values.setdefault(native_id, set()).add(by_thread.get(thread_id, ""))
        merged = {nid: next(iter(vals)) for nid, vals in values.items() if len(vals) == 1 and "" not in vals}
        merged.update(by_thread)
        return merged

    def session_parents(self) -> dict[str, str]:
        """Return mapping of delegated subagent thread/native session ID -> parent T3 thread ID."""
        return self._with_native_ids(self._thread_parents)

    def session_worktrees(self) -> dict[str, str]:
        """Return mapping of thread/native session ID -> the worktree T3 bound to that thread."""
        return self._with_native_ids(self._thread_worktrees)

    def session_aliases(self) -> dict[str, tuple[str, ...]]:
        """Return bidirectional thread_id <-> nativeId aliases (plus sibling thread_ids sharing a nativeId)
        for LaneIndex session matching and 1:1 collision withholding."""
        aliases: dict[str, list[str]] = {}
        threads_by_native: dict[str, list[str]] = {}
        for thread_id, native_ids in self._by_thread_id.items():
            for native_id in native_ids:
                t_list = threads_by_native.setdefault(native_id, [])
                if thread_id not in t_list:
                    t_list.append(thread_id)
                if native_id == thread_id:
                    continue
                t_bucket = aliases.setdefault(thread_id, [])
                if native_id not in t_bucket:
                    t_bucket.append(native_id)
                n_bucket = aliases.setdefault(native_id, [])
                if thread_id not in n_bucket:
                    n_bucket.append(thread_id)
        # When multiple T3 threads share one physical nativeId, link those sibling thread_ids so claiming
        # different threads for the same transcript across two lanes collides under LaneIndex's 1:1 check.
        for shared_threads in threads_by_native.values():
            if len(shared_threads) <= 1:
                continue
            for tid in shared_threads:
                t_bucket = aliases.setdefault(tid, [])
                for sibling in shared_threads:
                    if sibling != tid and sibling not in t_bucket:
                        t_bucket.append(sibling)
        return {k: tuple(v) for k, v in aliases.items()}

    @classmethod
    def from_sqlite(
        cls,
        db_path: Path,
        *,
        providers: tuple[str, ...] | None = ("antigravity",),
    ) -> T3WorkspaceIndex:
        if (providers is not None and not providers) or not db_path.is_file():
            return cls()
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            projects: dict[str, str] = {}
            for project_id, workspace_root in conn.execute(
                "SELECT project_id, workspace_root FROM projection_projects"
            ):
                if isinstance(project_id, str) and isinstance(workspace_root, str) and workspace_root:
                    projects[project_id] = workspace_root

            threads: dict[str, tuple[str, bool, str, str]] = {}
            thread_parents: dict[str, str] = {}
            thread_worktrees: dict[str, str] = {}
            for thread_id, project_id, payload_json in conn.execute(
                "SELECT thread_id, project_id, payload_json FROM orchestration_v2_projection_threads"
            ):
                if not isinstance(thread_id, str) or not thread_id:
                    continue
                payload = _parse_json_dict(payload_json)
                wt_raw = payload.get("worktreePath") if payload is not None else None
                worktree_path = wt_raw.strip() if isinstance(wt_raw, str) and wt_raw.strip() else ""
                workspace = worktree_path or (projects.get(project_id, "") if isinstance(project_id, str) else "")
                raw_title = payload.get("title") if payload is not None else None
                title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else ""
                lineage = as_dict(payload.get("lineage")) if payload is not None else None
                raw_rel = lineage.get("relationshipToParent") if lineage is not None else None
                rel = raw_rel.lower() if isinstance(raw_rel, str) else ""
                is_subagent = (
                    thread_id.startswith(("thread:delegated-task:", "thread:subagent:"))
                    or rel == "subagent"
                )
                raw_parent = lineage.get("parentThreadId") if lineage is not None else None
                if is_subagent and isinstance(raw_parent, str) and raw_parent.strip():
                    thread_parents[thread_id] = raw_parent.strip()
                if worktree_path:
                    thread_worktrees[thread_id] = worktree_path
                threads[thread_id] = (workspace, is_subagent, title, worktree_path)

            parent_thread_ids = set(thread_parents.values())

            if providers is None:
                provider_rows = conn.execute(
                    "SELECT thread_id, payload_json FROM orchestration_v2_projection_provider_threads "
                    "ORDER BY provider_thread_id"
                )
            else:
                placeholders = ", ".join("?" for _ in providers)
                provider_rows = conn.execute(
                    "SELECT thread_id, payload_json FROM orchestration_v2_projection_provider_threads "
                    f"WHERE provider IN ({placeholders}) ORDER BY provider_thread_id",
                    providers,
                )
            by_conv_id: dict[str, T3ThreadInfo] = {}
            thread_native_ids: dict[str, list[str]] = {}
            coordinator_workspaces: dict[str, str] = {}
            for tid, (ws, is_sub, _title, _wt) in threads.items():
                if not is_sub and tid in parent_thread_ids:
                    coordinator_workspaces[tid] = ws
            for thread_id, payload_json in provider_rows:
                if not isinstance(thread_id, str) or not thread_id:
                    continue
                payload = _parse_json_dict(payload_json)
                if payload is None:
                    continue
                native_ref = as_dict(payload.get("nativeThreadRef"))
                native_id = native_ref.get("nativeId") if native_ref is not None else None
                if not isinstance(native_id, str) or not native_id:
                    continue
                default_sub = thread_id.startswith(("thread:delegated-task:", "thread:subagent:"))
                workspace, is_subagent, title, worktree_path = threads.get(thread_id, ("", default_sub, "", ""))
                is_coordinator = (not is_subagent) and (thread_id in parent_thread_ids)
                by_conv_id[native_id] = T3ThreadInfo(
                    thread_id=thread_id,
                    workspace=workspace,
                    is_subagent=is_subagent,
                    title=title,
                    is_coordinator=is_coordinator,
                    worktree_path=worktree_path,
                )
                if is_coordinator:
                    coordinator_workspaces[thread_id] = workspace
                    coordinator_workspaces[native_id] = workspace
                bucket = thread_native_ids.setdefault(thread_id, [])
                if native_id not in bucket:
                    bucket.append(native_id)
            return cls(
                by_conv_id,
                thread_native_ids=thread_native_ids,
                coordinator_workspaces=coordinator_workspaces,
                thread_parents=thread_parents,
                thread_worktrees=thread_worktrees,
            )
        except (sqlite3.Error, OSError):
            return cls()
        finally:
            if conn is not None:
                with contextlib.suppress(sqlite3.Error):
                    conn.close()


def load_t3_lane_context(
    home: Path | None = None,
    *,
    db_path: Path | None = None,
) -> T3LaneContext:
    """Return session aliases, coordinators, parents and worktrees from read-only statev2.sqlite in one pass."""
    resolved = (
        db_path
        if db_path is not None
        else (home or Path.home()).expanduser() / ".t3" / "userdata" / "statev2.sqlite"
    )
    index = T3WorkspaceIndex.from_sqlite(resolved, providers=None)
    return T3LaneContext(
        session_aliases=index.session_aliases(),
        coordinator_sessions=index.coordinator_sessions(),
        session_parents=index.session_parents(),
        session_worktrees=index.session_worktrees(),
    )


def load_t3_session_aliases(
    home: Path | None = None,
    *,
    db_path: Path | None = None,
) -> dict[str, tuple[str, ...]]:
    """Return bidirectional T3 thread_id <-> provider nativeId aliases from read-only statev2.sqlite."""
    return load_t3_lane_context(home=home, db_path=db_path).session_aliases


def infer_home_from_transcript(transcript_path: Path, home: Path | None) -> Path | None:
    """Return explicit `home`, else infer `<home>` from `.t3`/`.claude`/`.codex` ancestry on `transcript_path`."""
    if home is not None:
        return home
    for parent in transcript_path.parents:
        if parent.name in (".t3", ".claude", ".codex"):
            return parent.parent
    return None


def resolve_t3_db_path(
    explicit_db_path: Path | None,
    transcript_path: Path,
    home: Path | None,
) -> Path | None:
    """Locate T3's statev2.sqlite from an explicit override, transcript ancestry, or discovered home."""
    if explicit_db_path is not None:
        return explicit_db_path
    for parent in transcript_path.parents:
        if parent.name == "userdata" and parent.parent.name == ".t3":
            candidate = parent / "statev2.sqlite"
            if candidate.is_file():
                return candidate
            break
        if parent.name in (".claude", ".codex"):
            candidate = parent.parent / ".t3" / "userdata" / "statev2.sqlite"
            if candidate.is_file():
                return candidate
            break
    if home is not None:
        candidate = home / ".t3" / "userdata" / "statev2.sqlite"
        if candidate.is_file():
            return candidate
    return None
