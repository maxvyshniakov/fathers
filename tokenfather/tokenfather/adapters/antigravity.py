"""Antigravity / T3 Code transcript adapter.

Discovers ~/.t3/userdata/providers/antigravity/**/brain/*/.system_generated/logs/transcript.jsonl
(covering both antigravity/*/brain/... and antigravity/*/antigravity-acp/brain/...).
"""
from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

from fathers_common.reviews import extract_review_checkout_root

from ..pricing import policy_for_provider
from ..schema import (
    ProviderCachePolicy,
    RequestRecord,
    as_dict,
    as_list,
    classify_tools,
    detect_cache_miss,
    extract_task_role,
    extract_task_role_from_title,
    format_timestamp,
    nonneg_int,
    normalize_task_role,
    parse_timestamp,
    valid_daily_row,
)
from .t3 import (
    PROMPT_WORKTREE_HEADER_RE,
    SUBAGENT_HEADER_RE,
    T3ThreadInfo,
    T3WorkspaceIndex,
    can_apply_prompt_worktree,
    clean_extracted_path,
    extract_prompt_worktree,
    infer_home_from_transcript,
    is_ignored_path,
    resolve_t3_db_path,
)

__all__ = [
    "SUBAGENT_HEADER_RE",
    "AntigravityAdapter",
    "T3ThreadInfo",
    "T3WorkspaceIndex",
]

EFFORT_SUFFIX_RE = re.compile(r"-(minimal|low|medium|high|xhigh|max)$")
WORKSPACE_RE = re.compile(r"(?:Command Working Directory:\s*|Active Workspaces:\s*\n-\s*)(/\S+)")
WORKTREE_HEADER_RE = PROMPT_WORKTREE_HEADER_RE
GIT_C_RE = re.compile(r"""git\s+-C\s+(?:"(/[^"]+)"|'(/[^']+)'|(/\S+))""")
CD_RE = re.compile(r"""(?:^|[;&|]\s*)cd\s+(?:"(/[^"]+)"|'(/[^']+)'|(/\S+))""")
WORKTREE_PATH_RE = re.compile(r"^(.+/\.claude/worktrees/[^/]+)(?:/.*)?$")
SPILL_OUTPUT_RE = re.compile(r"/\.system_generated/steps/[^/]+/output\.txt$")
_CMD_HEADER_LINES = r"(?:(?:Created At|Completed At|Duration|Command|Cwd|Exit Code|Status):[^\n]*\n|\n)*"
GENERIC_COMMAND_EXIT_RE = re.compile(rf"\A{_CMD_HEADER_LINES}Command exited with code (\d+)\.")
SYSTEM_COMMAND_EXIT_RE = re.compile(
    rf'\ATask id "[^"\n]+" finished with result:\n{_CMD_HEADER_LINES}Command exited with code (\d+)\.'
)
FAILED_CMD_STREAK_THRESHOLD = 3

PATH_ARG_KEYS = (
    "Cwd",
    "cwd",
    "Path",
    "path",
    "file_path",
    "DirectoryPath",
    "SearchPath",
    "TargetFile",
    "AbsolutePath",
)
READ_ONLY_TOOLS = frozenset({
    "read_file",
    "grep_search",
    "find_by_name",
    "list_dir",
    "Read",
    "Grep",
    "Glob",
})


def _parse_json_dict(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return as_dict(json.loads(raw))
    except ValueError:
        return None


def _as_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _is_true_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return False


def _unwrap_str(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        try:
            decoded = json.loads(text)
            if isinstance(decoded, str):
                return decoded
        except ValueError:
            return text[1:-1]
    return text


def _unwrap_tool_args(raw_args: Any) -> dict[str, Any] | None:
    if isinstance(raw_args, str):
        parsed = _parse_json_dict(raw_args)
    else:
        parsed = as_dict(raw_args)
    if parsed is None:
        return None
    unwrapped: dict[str, Any] = {}
    for k, v in parsed.items():
        unwrapped[str(k)] = _unwrap_str(v) if isinstance(v, str) else v
    return unwrapped


def _conversation_id_from_path(path: Path) -> str:
    parts = path.parts
    for i, part in enumerate(parts):
        if part == "brain" and i + 1 < len(parts):
            return parts[i + 1]
    return path.stem


def _read_sibling_metadata(path: Path) -> dict[str, Any]:
    """Read optional T3 / Antigravity session metadata beside the transcript if present."""
    brain_dir = path.parent.parent.parent  # brain/<conversation-id>
    for candidate in (brain_dir / "metadata.json", path.with_name("metadata.json")):
        try:
            data = as_dict(json.loads(candidate.read_text(encoding="utf-8")))
            if data is not None:
                return data
        except (OSError, ValueError):
            continue
    return {}


def _is_ignored_path(path_str: str, *, home: Path | None = None) -> bool:
    """Return True if path_str is under a $HOME-level tool/config/scratch directory (not an in-repo dotdir)."""
    return is_ignored_path(path_str, home=home or Path.home())


def _clean_extracted_path(raw: str) -> str:
    return clean_extracted_path(raw)


def _infer_repo_root(raw_path: str, cache: dict[str, str], *, home: Path | None = None) -> str:
    """Resolve an absolute file/dir path to its enclosing git/worktree root, ignoring scratch/config dirs."""
    cleaned = _clean_extracted_path(raw_path)
    if _is_ignored_path(cleaned, home=home):
        return ""
    if cleaned in cache:
        return cache[cleaned]

    p = Path(cleaned)
    start = p
    try:
        if p.is_file() or (not p.exists() and p.suffix):
            start = p.parent
    except OSError:
        if p.suffix:
            start = p.parent

    # Walk up looking for an actual .git directory or file (handles both main repos and linked worktrees).
    cur = start
    for _ in range(16):
        try:
            if (cur / ".git").exists():
                result = str(cur)
                cache[cleaned] = result
                return result
        except OSError:
            break
        if cur.parent == cur:
            break
        cur = cur.parent

    # Fallback for synthetic or deleted worktree / review checkout paths.
    wt_match = WORKTREE_PATH_RE.match(cleaned)
    if wt_match:
        result = wt_match.group(1)
        cache[cleaned] = result
        return result
    co_root = extract_review_checkout_root(cleaned)
    if co_root:
        cache[cleaned] = co_root
        return co_root

    cache[cleaned] = ""
    return ""


def _extract_command_path(cmd: str) -> str:
    for pattern in (GIT_C_RE, CD_RE):
        m = pattern.search(cmd)
        if m:
            for group in m.groups():
                if group:
                    return group
    return ""


def _first_str(*values: Any) -> str:
    for val in values:
        if isinstance(val, str) and val:
            return val
    return ""


def _extract_text_workspace(
    content: str,
    *,
    home: Path | None = None,
    current_cwd: str = "",
    allow_inline_worktree: bool = False,
) -> tuple[str, bool]:
    """Return `(path, is_pinned)`: explicit `Worktree:` headers and worktree/review-checkout paths pin `explicit_cwd`;
    ambient `<user_information>` main checkouts update fallback `cwd` without shadowing per-turn `read_cwd`."""
    ws_candidate = ""
    ws = WORKSPACE_RE.search(content)
    if ws:
        cleaned_ws = _clean_extracted_path(ws.group(1))
        if not _is_ignored_path(cleaned_ws, home=home):
            ws_candidate = cleaned_ws
    effective_cwd = current_cwd or ws_candidate

    wt = WORKTREE_HEADER_RE.search(content)
    if wt:
        candidate = _clean_extracted_path(wt.group(1))
        if not _is_ignored_path(candidate, home=home) and can_apply_prompt_worktree(effective_cwd, candidate):
            return candidate, True
    if allow_inline_worktree:
        inline_wt = extract_prompt_worktree(content, home=home)
        if inline_wt and can_apply_prompt_worktree(effective_cwd, inline_wt):
            return inline_wt, True
    if ws_candidate:
        pinned = bool(WORKTREE_PATH_RE.match(ws_candidate) or extract_review_checkout_root(ws_candidate))
        return ws_candidate, pinned
    return "", False


def _load_full_steps(path: Path, needed_steps: set[int]) -> dict[int, dict[str, Any]]:
    if not needed_steps:
        return {}
    full_path = path.with_name("transcript_full.jsonl")
    if not full_path.is_file():
        return {}
    steps: dict[int, dict[str, Any]] = {}
    try:
        with open(full_path, encoding="utf-8", errors="replace") as handle:
            for raw in handle:
                stripped = raw.strip()
                if not stripped:
                    continue
                try:
                    obj = as_dict(json.loads(stripped))
                except ValueError:
                    continue
                if obj is None:
                    continue
                step_idx = obj.get("step_index")
                if isinstance(step_idx, int) and not isinstance(step_idx, bool) and step_idx in needed_steps:
                    slim: dict[str, Any] = {}
                    content = obj.get("content")
                    if isinstance(content, str):
                        slim["content"] = content
                    tool_calls = as_list(obj.get("tool_calls"))
                    if tool_calls is not None:
                        slim["tool_calls"] = tool_calls
                    steps[step_idx] = slim
    except OSError:
        return {}
    return steps


class AntigravityAdapter:
    name = "antigravity"

    def __init__(
        self,
        *,
        t3_db_path: Path | None = None,
        cache_policy: ProviderCachePolicy | None = None,
    ):
        self._t3_db_path = t3_db_path
        self._home: Path | None = None
        self._t3_cache: dict[Path, T3WorkspaceIndex] = {}
        self.cache_policy = cache_policy or policy_for_provider(self.name)

    def _get_t3_index(self, transcript_path: Path) -> T3WorkspaceIndex:
        db_path = resolve_t3_db_path(self._t3_db_path, transcript_path, self._home)
        if db_path is None:
            return T3WorkspaceIndex()
        cached = self._t3_cache.get(db_path)
        if cached is None:
            cached = T3WorkspaceIndex.from_sqlite(db_path)
            self._t3_cache[db_path] = cached
        return cached

    def discover(self, home: Path) -> list[Path]:
        self._home = home
        root = home / ".t3" / "userdata" / "providers" / "antigravity"
        if not root.is_dir():
            return []
        return sorted(root.rglob("brain/*/.system_generated/logs/transcript.jsonl"))

    def parse_lines(
        self,
        path: Path,
        lines: list[str],
        cursor: dict[str, Any],
        host: str,
    ) -> list[RequestRecord]:
        raw_conv_id = cursor.get("conv_id")
        conv_id = raw_conv_id if isinstance(raw_conv_id, str) and raw_conv_id else _conversation_id_from_path(path)
        t3_info = self._get_t3_index(path).lookup(conv_id)
        meta = _read_sibling_metadata(path)
        t3_thread_id = t3_info.thread_id if t3_info is not None and t3_info.thread_id else ""
        raw_session_id = cursor.get("session_id")
        cursor_session_id = raw_session_id if isinstance(raw_session_id, str) and raw_session_id else ""
        session_id = t3_thread_id or cursor_session_id or conv_id

        raw_seen = as_list(cursor.get("seen_ids")) or []
        seen_order: list[str] = [s for s in raw_seen if isinstance(s, str) and s]
        seen_ids: set[str] = set(seen_order)
        line_offset = _as_int(cursor.get("line_offset"))
        raw_prev_time = cursor.get("prev_time")
        prev_time_str: str | None = raw_prev_time if isinstance(raw_prev_time, str) and raw_prev_time else None
        prev_time = parse_timestamp(prev_time_str) if prev_time_str else None
        raw_prev_model = cursor.get("prev_model")
        prev_model: str | None = raw_prev_model if isinstance(raw_prev_model, str) and raw_prev_model else None
        raw_prev_effort = cursor.get("prev_effort")
        prev_effort: str | None = raw_prev_effort if isinstance(raw_prev_effort, str) and raw_prev_effort else None
        prev_context_tokens = _as_int(cursor.get("prev_context_tokens"))

        effective_home = infer_home_from_transcript(path, self._home)
        t3_worktree = (
            t3_info.worktree_path
            if t3_info is not None
            and t3_info.worktree_path
            and not _is_ignored_path(t3_info.worktree_path, home=effective_home)
            else ""
        )
        t3_workspace = (
            t3_info.workspace
            if t3_info is not None and not _is_ignored_path(t3_info.workspace, home=effective_home)
            else ""
        )
        raw_meta_cwd = meta.get("cwd")
        raw_meta_ws = meta.get("workspace")
        meta_cwd = (
            raw_meta_cwd
            if isinstance(raw_meta_cwd, str) and raw_meta_cwd
            else (raw_meta_ws if isinstance(raw_meta_ws, str) and raw_meta_ws else "")
        )
        if _is_ignored_path(meta_cwd, home=effective_home):
            meta_cwd = ""
        raw_explicit_cwd = cursor.get("explicit_cwd")
        explicit_cwd = raw_explicit_cwd if isinstance(raw_explicit_cwd, str) and raw_explicit_cwd else ""
        if t3_worktree:
            explicit_cwd = t3_worktree
        elif not explicit_cwd and t3_workspace and (
            WORKTREE_PATH_RE.match(t3_workspace) or extract_review_checkout_root(t3_workspace)
        ):
            explicit_cwd = t3_workspace
        raw_cursor_cwd = cursor.get("cwd")
        cursor_cwd = raw_cursor_cwd if isinstance(raw_cursor_cwd, str) and raw_cursor_cwd else ""
        cwd = explicit_cwd or t3_workspace or cursor_cwd or meta_cwd

        if t3_info is not None:
            agent_role = "subagent" if t3_info.is_subagent else "main"
        else:
            raw_cursor_role = cursor.get("agent_role")
            raw_meta_agent_role = meta.get("agent_role")
            if isinstance(raw_cursor_role, str) and raw_cursor_role in ("main", "subagent"):
                agent_role = raw_cursor_role
            elif isinstance(raw_meta_agent_role, str) and raw_meta_agent_role in ("main", "subagent"):
                agent_role = raw_meta_agent_role
            else:
                agent_role = "main"
            raw_meta_role = meta.get("role")
            if isinstance(raw_meta_role, str):
                meta_role = raw_meta_role.lower()
                if "subagent" in meta_role or "sub-agent" in meta_role:
                    agent_role = "subagent"
        raw_cursor_type = cursor.get("agent_type")
        raw_meta_type = meta.get("agent_type")
        agent_type = (
            raw_cursor_type
            if isinstance(raw_cursor_type, str) and raw_cursor_type
            else (raw_meta_type if isinstance(raw_meta_type, str) and raw_meta_type else "antigravity")
        )
        raw_task_role = cursor.get("task_role")
        task_role = raw_task_role if isinstance(raw_task_role, str) else ""
        meta_task_role = normalize_task_role(meta.get("role"))
        raw_first_user = cursor.get("first_user_seen")
        first_user_seen = (
            raw_first_user
            if isinstance(raw_first_user, bool)
            else bool(task_role or seen_ids or prev_time is not None)
        )
        raw_written = as_list(cursor.get("written_paths")) or []
        written_order: list[str] = [p for p in raw_written if isinstance(p, str) and p]
        written_paths: set[str] = set(written_order)
        failed_cmd_streak = nonneg_int(cursor.get("failed_cmd_streak")) or 0
        pending_failed_streaks = nonneg_int(cursor.get("pending_failed_cmd_streaks")) or 0
        raw_last_rec = as_dict(cursor.get("last_record"))
        last_record_dict: dict[str, Any] | None = (
            dict(raw_last_rec)
            if raw_last_rec is not None and valid_daily_row(raw_last_rec) is not None
            else None
        )
        compacted = cursor.get("compacted") is True
        prefix_mutated = cursor.get("prefix_mutated") is True

        parsed_lines: list[tuple[int, dict[str, Any], set[str]]] = []
        needed_steps: set[int] = set()
        for idx, raw in enumerate(lines):
            line_no = line_offset + idx
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                obj = as_dict(json.loads(stripped))
            except ValueError:
                continue
            if obj is None:
                continue
            trunc_raw = as_list(obj.get("truncated_fields"))
            trunc_fields: set[str] = {str(f) for f in trunc_raw} if trunc_raw is not None else set()
            parsed_lines.append((line_no, obj, trunc_fields))
            raw_step_idx = obj.get("step_index")
            if isinstance(raw_step_idx, int) and not isinstance(raw_step_idx, bool):
                step_type = obj.get("type")
                if (step_type in ("USER_INPUT", "SYSTEM_MESSAGE") and "content" in trunc_fields) or (
                    step_type == "PLANNER_RESPONSE"
                    and "tool_calls" in trunc_fields
                    and f"{conv_id}:step:{raw_step_idx}" not in seen_ids
                ):
                    needed_steps.add(raw_step_idx)

        full_steps: dict[int, dict[str, Any]] = _load_full_steps(path, needed_steps) if needed_steps else {}
        root_cache: dict[str, str] = {}

        def _get_full_step(step_idx: Any) -> dict[str, Any] | None:
            if not isinstance(step_idx, int) or isinstance(step_idx, bool):
                return None
            return full_steps.get(step_idx)

        records: list[RequestRecord] = []

        def _apply_command_exit(exit_code: str) -> None:
            nonlocal failed_cmd_streak, pending_failed_streaks, last_record_dict
            if exit_code != "0":
                failed_cmd_streak += 1
                if failed_cmd_streak == FAILED_CMD_STREAK_THRESHOLD:
                    if records:
                        records[-1].failed_command_streaks += 1
                        last_record_dict = records[-1].to_dict()
                    elif last_record_dict is not None:
                        restored = RequestRecord.from_dict(last_record_dict)
                        restored.failed_command_streaks += 1
                        records.append(restored)
                        last_record_dict = restored.to_dict()
                    else:
                        pending_failed_streaks += 1
            else:
                failed_cmd_streak = 0

        for line_no, obj, trunc_fields in parsed_lines:
            step_type = obj.get("type")

            if step_type in ("USER_INPUT", "SYSTEM_MESSAGE"):
                content = obj.get("content")
                if "content" in trunc_fields:
                    full_obj = _get_full_step(obj.get("step_index"))
                    if full_obj is not None and isinstance(full_obj.get("content"), str):
                        content = full_obj["content"]
                if isinstance(content, str):
                    if t3_info is None and SUBAGENT_HEADER_RE.search(content):
                        agent_role = "subagent"
                    is_first_subagent_user = (
                        step_type == "USER_INPUT" and not first_user_seen and agent_role == "subagent"
                    )
                    if not t3_worktree:
                        extracted_ws, is_pinned = _extract_text_workspace(
                            content,
                            home=effective_home,
                            current_cwd=cwd,
                            allow_inline_worktree=is_first_subagent_user and not explicit_cwd,
                        )
                        if extracted_ws:
                            if is_pinned:
                                if not explicit_cwd:
                                    cwd = extracted_ws
                                    explicit_cwd = extracted_ws
                            else:
                                cwd = extracted_ws
                    if step_type == "USER_INPUT" and not first_user_seen and content.strip():
                        first_user_seen = True
                        parsed_role = extract_task_role(content)
                        if parsed_role:
                            task_role = parsed_role
                        elif not task_role:
                            if agent_role == "subagent" and t3_info is not None and t3_info.title:
                                task_role = extract_task_role_from_title(t3_info.title)
                            if not task_role and meta_task_role:
                                task_role = meta_task_role
                    if step_type == "SYSTEM_MESSAGE":
                        sys_exit = SYSTEM_COMMAND_EXIT_RE.match(content)
                        if sys_exit:
                            _apply_command_exit(sys_exit.group(1))
                continue

            if step_type == "GENERIC":
                content = obj.get("content")
                if isinstance(content, str):
                    exit_match = GENERIC_COMMAND_EXIT_RE.match(content)
                    if exit_match:
                        _apply_command_exit(exit_match.group(1))
                continue

            if step_type in ("COMPACT", "COMPACTED"):
                compacted = True
                continue

            if step_type == "USER_SETTINGS_CHANGE":
                prefix_mutated = True
                continue

            if step_type != "PLANNER_RESPONSE":
                continue

            step_index = obj.get("step_index", line_no)
            req_id = f"{conv_id}:step:{step_index}"
            if req_id in seen_ids:
                continue

            moment = parse_timestamp(obj.get("created_at") or obj.get("timestamp"))
            if moment is None:
                continue

            # In Antigravity PLANNER_RESPONSE, input_tokens is non-cached fresh input and cache_read_tokens is cached.
            input_tokens = _as_int(obj.get("input_tokens"))
            cache_read = _as_int(obj.get("cache_read_tokens"))
            cache_write = _as_int(obj.get("cache_write_tokens"))
            output_tokens = _as_int(obj.get("output_tokens"))
            reasoning_tokens = _as_int(obj.get("thinking_tokens") or obj.get("reasoning_tokens"))
            if input_tokens == 0 and cache_read == 0 and output_tokens == 0:
                continue

            seen_ids.add(req_id)
            seen_order.append(req_id)
            ts_str = format_timestamp(moment)
            day = ts_str[:10]

            model = _first_str(obj.get("model"), meta.get("model"))
            effort = _first_str(obj.get("thought_level"), obj.get("effort"), meta.get("thought_level"))
            if not effort and model:
                suffix = EFFORT_SUFFIX_RE.search(model)
                if suffix:
                    effort = suffix.group(1)

            raw_calls = as_list(obj.get("tool_calls"))
            if "tool_calls" in trunc_fields:
                full_obj = _get_full_step(obj.get("step_index"))
                if full_obj is not None:
                    full_calls = as_list(full_obj.get("tool_calls"))
                    if full_calls is not None:
                        raw_calls = full_calls

            tools: list[str] = []
            shell_cmds: list[str] = []
            write_or_cmd_cwd = ""
            read_cwd = ""
            truncation_spill_reads = 0
            same_path_rewrites = 0
            headless_ui_calls = 0
            if raw_calls is not None:
                for raw_call in raw_calls:
                    call = as_dict(raw_call)
                    if call is None:
                        continue
                    raw_name = call.get("name")
                    name = raw_name if isinstance(raw_name, str) else ""
                    if not name:
                        continue
                    tools.append(name)
                    if name == "update_steps" and agent_role == "subagent":
                        headless_ui_calls += 1
                    args = _unwrap_tool_args(call.get("args"))
                    if args is None:
                        continue
                    if name == "read_file":
                        read_path = args.get("Path")
                        if isinstance(read_path, str) and SPILL_OUTPUT_RE.search(read_path.strip()):
                            truncation_spill_reads += 1
                    elif name == "write_file":
                        write_path = args.get("Path")
                        if isinstance(write_path, str) and write_path.strip():
                            norm_write_path = write_path.strip()
                            if norm_write_path in written_paths and _is_true_flag(args.get("Overwrite")):
                                same_path_rewrites += 1
                            if norm_write_path not in written_paths:
                                written_paths.add(norm_write_path)
                                written_order.append(norm_write_path)
                    is_read_only = name in READ_ONLY_TOOLS
                    cmd = args.get("CommandLine") or args.get("command") or ""
                    if isinstance(cmd, str) and cmd:
                        shell_cmds.append(cmd)
                        if not write_or_cmd_cwd:
                            cmd_path = _extract_command_path(cmd)
                            if cmd_path:
                                write_or_cmd_cwd = _infer_repo_root(cmd_path, root_cache, home=effective_home)
                    if (is_read_only and not read_cwd) or (not is_read_only and not write_or_cmd_cwd):
                        for arg_key in PATH_ARG_KEYS:
                            val = args.get(arg_key)
                            if isinstance(val, str) and val.startswith("/"):
                                candidate = _infer_repo_root(val, root_cache, home=effective_home)
                                if candidate:
                                    if is_read_only:
                                        read_cwd = candidate
                                    else:
                                        write_or_cmd_cwd = candidate
                                    break

            if write_or_cmd_cwd:
                turn_cwd = write_or_cmd_cwd
            elif explicit_cwd:
                turn_cwd = explicit_cwd
            else:
                turn_cwd = read_cwd or cwd

            buckets = {"default": cache_write} if cache_write > 0 else {}
            gap_seconds: float | None = None
            is_first = prev_time is None
            if prev_time is not None:
                gap_seconds = max(0.0, (moment - prev_time).total_seconds())

            if not task_role and agent_role == "subagent" and t3_info is not None and t3_info.title:
                task_role = extract_task_role_from_title(t3_info.title)
            if not task_role and meta_task_role:
                task_role = meta_task_role

            context_tokens = input_tokens + cache_read + cache_write
            miss, reason = detect_cache_miss(
                is_first=is_first,
                context_tokens=context_tokens,
                prev_context_tokens=prev_context_tokens,
                input_tokens=input_tokens,
                cache_read_tokens=cache_read,
                cache_write_tokens=cache_write,
                cache_write_ttl_buckets=buckets,
                agent_role=agent_role,
                gap_seconds=gap_seconds,
                prev_model=prev_model,
                model=model,
                compacted=compacted,
                prefix_mutated=prefix_mutated,
                prev_effort=prev_effort,
                effort=effort,
                policy=self.cache_policy,
            )
            compacted = False
            prefix_mutated = False
            is_wait, is_small_read = classify_tools(tools, shell_cmds)

            turn_failed_streaks = pending_failed_streaks
            pending_failed_streaks = 0

            records.append(RequestRecord(
                provider=self.name,
                request_id=req_id,
                time=ts_str,
                day=day,
                host=host,
                project=turn_cwd,
                session_id=session_id,
                agent_id=conv_id,
                agent_role=agent_role,
                agent_type=agent_type,
                transcript_path=str(path),
                model=model,
                effort=effort,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                reasoning_tokens=reasoning_tokens,
                cache_read_tokens=cache_read,
                cache_write_tokens=cache_write,
                cache_write_ttl_buckets=buckets,
                tools=tools,
                is_wait_turn=is_wait,
                is_small_read_turn=is_small_read,
                gap_seconds=gap_seconds,
                cache_miss=miss,
                cache_miss_reason=reason,
                task_role=task_role,
                truncation_spill_reads=truncation_spill_reads,
                same_path_rewrites=same_path_rewrites,
                failed_command_streaks=turn_failed_streaks,
                headless_ui_calls=headless_ui_calls,
            ))

            prev_time = moment
            prev_time_str = ts_str
            prev_context_tokens = context_tokens
            if model:
                prev_model = model
            if effort:
                prev_effort = effort
            last_record_dict = records[-1].to_dict()

        cursor["seen_ids"] = seen_order[-5000:]
        cursor["line_offset"] = line_offset + len(lines)
        cursor["prev_time"] = prev_time_str
        cursor["prev_model"] = prev_model
        cursor["prev_effort"] = prev_effort
        cursor["prev_context_tokens"] = prev_context_tokens
        cursor["compacted"] = compacted
        cursor["prefix_mutated"] = prefix_mutated
        cursor["cwd"] = cwd
        cursor["explicit_cwd"] = explicit_cwd
        cursor["conv_id"] = conv_id
        cursor["session_id"] = session_id
        cursor["agent_role"] = agent_role
        cursor["agent_type"] = agent_type
        cursor["task_role"] = task_role
        cursor["first_user_seen"] = first_user_seen
        cursor["written_paths"] = written_order[-500:]
        cursor["failed_cmd_streak"] = failed_cmd_streak
        cursor["pending_failed_cmd_streaks"] = pending_failed_streaks
        cursor["last_record"] = last_record_dict
        return records
