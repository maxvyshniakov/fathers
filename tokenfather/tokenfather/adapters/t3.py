"""Shared read-only T3 Code statev2.sqlite lookup and subagent header detection."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
import contextlib
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

from ..schema import as_dict

SUBAGENT_HEADER_RE = re.compile(
    r"(?:^|\n)\s*(?:"
    r"you are (?:running as )?(?:a |an |the )?(?:[\w-]+\s+){0,3}?sub-?agent\b"
    r"|act as (?:a |an |the )?(?:[\w-]+\s+){0,3}?sub-?agent\b"
    r"|role:\s*[^\n]*\bsub-?agent\b"
    r")",
    re.IGNORECASE,
)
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


class T3WorkspaceIndex:
    """Read-only lookup between provider native conversation/session IDs and T3 thread metadata."""

    def __init__(
        self,
        by_conv_id: dict[str, T3ThreadInfo] | None = None,
        *,
        thread_native_ids: Mapping[str, Iterable[str]] | None = None,
    ):
        self._by_conv_id: dict[str, T3ThreadInfo] = dict(by_conv_id) if by_conv_id else {}
        by_thread_id: dict[str, list[str]] = {}
        for conv_id, info in self._by_conv_id.items():
            if conv_id and info.thread_id:
                bucket = by_thread_id.setdefault(info.thread_id, [])
                if conv_id not in bucket:
                    bucket.append(conv_id)
        if thread_native_ids is not None:
            for tid, native_ids in thread_native_ids.items():
                if not tid:
                    continue
                bucket = by_thread_id.setdefault(tid, [])
                for conv_id in native_ids:
                    if conv_id and conv_id not in bucket:
                        bucket.append(conv_id)
        self._by_thread_id: dict[str, tuple[str, ...]] = {
            tid: tuple(cids) for tid, cids in by_thread_id.items()
        }

    def lookup(self, conv_id: str) -> T3ThreadInfo | None:
        return self._by_conv_id.get(conv_id)

    def native_ids_for_thread(self, thread_id: str) -> tuple[str, ...]:
        return self._by_thread_id.get(thread_id, ())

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

            threads: dict[str, tuple[str, bool]] = {}
            for thread_id, project_id, payload_json in conn.execute(
                "SELECT thread_id, project_id, payload_json FROM orchestration_v2_projection_threads"
            ):
                if not isinstance(thread_id, str) or not thread_id:
                    continue
                payload = _parse_json_dict(payload_json)
                wt_raw = payload.get("worktreePath") if payload is not None else None
                worktree_path = wt_raw.strip() if isinstance(wt_raw, str) and wt_raw.strip() else ""
                workspace = worktree_path or (projects.get(project_id, "") if isinstance(project_id, str) else "")
                lineage = as_dict(payload.get("lineage")) if payload is not None else None
                raw_rel = lineage.get("relationshipToParent") if lineage is not None else None
                rel = raw_rel.lower() if isinstance(raw_rel, str) else ""
                is_subagent = (
                    thread_id.startswith(("thread:delegated-task:", "thread:subagent:"))
                    or rel == "subagent"
                )
                threads[thread_id] = (workspace, is_subagent)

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
                workspace, is_subagent = threads.get(thread_id, ("", default_sub))
                by_conv_id[native_id] = T3ThreadInfo(
                    thread_id=thread_id,
                    workspace=workspace,
                    is_subagent=is_subagent,
                )
                bucket = thread_native_ids.setdefault(thread_id, [])
                if native_id not in bucket:
                    bucket.append(native_id)
            return cls(by_conv_id, thread_native_ids=thread_native_ids)
        except (sqlite3.Error, OSError):
            return cls()
        finally:
            if conn is not None:
                with contextlib.suppress(sqlite3.Error):
                    conn.close()


def load_t3_session_aliases(
    home: Path | None = None,
    *,
    db_path: Path | None = None,
) -> dict[str, tuple[str, ...]]:
    """Return bidirectional T3 thread_id <-> provider nativeId aliases from read-only statev2.sqlite."""
    resolved = (
        db_path
        if db_path is not None
        else (home or Path.home()).expanduser() / ".t3" / "userdata" / "statev2.sqlite"
    )
    return T3WorkspaceIndex.from_sqlite(resolved, providers=None).session_aliases()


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
