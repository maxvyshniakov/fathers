"""Codex session adapter (~/.codex/sessions/**/rollout-*.jsonl)."""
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
    parse_timestamp,
)
from .t3 import (
    PROMPT_WORKTREE_PATH_RE,
    SUBAGENT_HEADER_RE,
    T3ThreadInfo,
    T3WorkspaceIndex,
    extract_prompt_worktree,
    infer_home_from_transcript,
    is_ignored_path,
    resolve_t3_db_path,
)

CODEX_T3_PROVIDERS: tuple[str, ...] = ("codex",)
ROLLOUT_ID_RE = re.compile(r"^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-(.+)$")


def _as_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


_CODEX_PREAMBLE_PREFIXES = (
    "# agents.md instructions",
    "<instructions>",
    "<environment_context>",
    "<permissions instructions>",
    "<external_codex_",
    "<user_instructions>",
    "<collaboration_mode>",
)


def _is_codex_preamble(text: str) -> bool:
    lower = text.lstrip().lower()
    return any(lower.startswith(prefix) for prefix in _CODEX_PREAMBLE_PREFIXES)


def _extract_codex_message_text(payload: dict[str, Any]) -> str:
    content = payload.get("content")
    if isinstance(content, str):
        return content
    blocks = as_list(content)
    if blocks is None:
        return ""
    parts: list[str] = []
    for raw_block in blocks:
        block = as_dict(raw_block)
        if block is not None and isinstance(block.get("text"), str):
            parts.append(block["text"])
    return "\n".join(parts)


class CodexAdapter:
    name = "codex"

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
            cached = T3WorkspaceIndex.from_sqlite(db_path, providers=CODEX_T3_PROVIDERS)
            self._t3_cache[db_path] = cached
        return cached

    def discover(self, home: Path) -> list[Path]:
        self._home = home
        sessions_dir = home / ".codex" / "sessions"
        if not sessions_dir.is_dir():
            return []
        return sorted(sessions_dir.rglob("rollout-*.jsonl"))

    def parse_lines(
        self,
        path: Path,
        lines: list[str],
        cursor: dict[str, Any],
        host: str,
    ) -> list[RequestRecord]:
        raw_seen = as_list(cursor.get("seen_ids")) or []
        seen_order: list[str] = [s for s in raw_seen if isinstance(s, str) and s]
        seen_ids: set[str] = set(seen_order)
        line_offset = _as_int(cursor.get("line_offset"))
        raw_tc = as_list(cursor.get("emitted_tc")) or []
        emitted_tc: list[dict[str, Any]] = [
            d for item in raw_tc if (d := as_dict(item)) is not None
        ]
        raw_prev_time = cursor.get("prev_time")
        prev_time_str: str | None = raw_prev_time if isinstance(raw_prev_time, str) and raw_prev_time else None
        prev_time = parse_timestamp(prev_time_str) if prev_time_str else None
        raw_prev_model = cursor.get("prev_model")
        prev_model: str | None = raw_prev_model if isinstance(raw_prev_model, str) and raw_prev_model else None
        raw_prev_effort = cursor.get("prev_effort")
        prev_effort: str | None = raw_prev_effort if isinstance(raw_prev_effort, str) and raw_prev_effort else None
        prev_context_tokens = _as_int(cursor.get("prev_context_tokens"))
        compacted = cursor.get("compacted") is True
        raw_cwd = cursor.get("cwd")
        cwd = raw_cwd if isinstance(raw_cwd, str) else ""
        raw_explicit_cwd = cursor.get("explicit_cwd")
        explicit_cwd = raw_explicit_cwd if isinstance(raw_explicit_cwd, str) and raw_explicit_cwd else ""
        raw_session_id = cursor.get("session_id")
        session_id = raw_session_id if isinstance(raw_session_id, str) and raw_session_id else path.stem
        raw_model = cursor.get("model")
        model = raw_model if isinstance(raw_model, str) else ""
        raw_effort = cursor.get("effort")
        effort = raw_effort if isinstance(raw_effort, str) else ""
        has_usage_records = cursor.get("has_usage_records") is True
        last_total_tokens = _as_int(cursor.get("last_total_tokens"))
        raw_pending_tools = as_list(cursor.get("pending_tools")) or []
        pending_tools: list[str] = [t for t in raw_pending_tools if isinstance(t, str) and t]
        raw_pending_cmds = as_list(cursor.get("pending_cmds")) or []
        pending_cmds: list[str] = [c for c in raw_pending_cmds if isinstance(c, str)]
        raw_task_role = cursor.get("task_role")
        task_role = raw_task_role if isinstance(raw_task_role, str) else ""
        raw_first_user = cursor.get("first_user_seen")
        first_user_seen = (
            raw_first_user
            if isinstance(raw_first_user, bool)
            else bool(task_role or seen_ids or prev_time is not None)
        )

        t3_index = self._get_t3_index(path)
        stem_match = ROLLOUT_ID_RE.match(path.stem)
        stem_native_id = stem_match.group(1) if stem_match else ""

        def _lookup_t3(sid: str) -> T3ThreadInfo | None:
            info = t3_index.lookup(sid)
            if info is not None:
                return info
            if stem_native_id and stem_native_id != sid:
                return t3_index.lookup(stem_native_id)
            return None

        effective_home = infer_home_from_transcript(path, self._home)
        t3_info = _lookup_t3(session_id)
        if t3_info is not None:
            agent_role = "subagent" if t3_info.is_subagent else "main"
            if not cwd and t3_info.workspace and not is_ignored_path(t3_info.workspace, home=effective_home):
                cwd = t3_info.workspace
        else:
            raw_agent_role = cursor.get("agent_role")
            agent_role = (
                raw_agent_role
                if isinstance(raw_agent_role, str) and raw_agent_role in ("main", "subagent")
                else "main"
            )

        # Pre-scan batch to see if token_usage_record exists (modern Codex emits both token_usage_record and
        # event_msg:token_count for the same request; prefer token_usage_record when present to avoid double counting).
        parsed_objs: list[tuple[int, dict[str, Any]]] = []
        for idx, raw in enumerate(lines):
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                obj = as_dict(json.loads(stripped))
            except ValueError:
                continue
            if obj is not None:
                if obj.get("type") == "token_usage_record":
                    has_usage_records = True
                parsed_objs.append((line_offset + idx, obj))

        records: list[RequestRecord] = []
        for line_no, obj in parsed_objs:
            rec_type = obj.get("type")
            payload = as_dict(obj.get("payload"))
            if payload is None:
                continue

            if rec_type == "session_meta":
                if isinstance(payload.get("session_id"), str) and payload["session_id"]:
                    session_id = payload["session_id"]
                elif isinstance(payload.get("id"), str) and payload["id"]:
                    session_id = payload["id"]
                if isinstance(payload.get("cwd"), str) and payload["cwd"]:
                    cwd = payload["cwd"]
                t3_info = _lookup_t3(session_id)
                if t3_info is not None:
                    agent_role = "subagent" if t3_info.is_subagent else "main"
                    if not cwd and t3_info.workspace and not is_ignored_path(t3_info.workspace, home=effective_home):
                        cwd = t3_info.workspace
                continue

            if rec_type == "turn_context":
                if isinstance(payload.get("cwd"), str) and payload["cwd"]:
                    cwd = str(payload["cwd"])
                if isinstance(payload.get("model"), str) and payload["model"]:
                    model = str(payload["model"])
                collab = as_dict(payload.get("collaboration_mode"))
                if collab is not None:
                    settings = as_dict(collab.get("settings"))
                    if settings is not None:
                        if isinstance(settings.get("model"), str) and settings["model"]:
                            model = str(settings["model"])
                        if isinstance(settings.get("reasoning_effort"), str) and settings["reasoning_effort"]:
                            effort = str(settings["reasoning_effort"])
                if isinstance(payload.get("effort"), str) and payload["effort"]:
                    effort = str(payload["effort"])
                continue

            if rec_type == "compacted":
                compacted = True
                continue

            if rec_type == "response_item":
                ptype = payload.get("type")
                if ptype in ("function_call", "custom_tool_call"):
                    name = str(payload.get("name") or "")
                    if name:
                        pending_tools.append(name)
                        args_raw = payload.get("arguments") or payload.get("input") or ""
                        if isinstance(args_raw, str):
                            pending_cmds.append(args_raw)
                elif ptype == "message" and payload.get("role") == "user" and not first_user_seen:
                    user_text = _extract_codex_message_text(payload)
                    if user_text.strip() and not _is_codex_preamble(user_text):
                        first_user_seen = True
                        if t3_info is None and SUBAGENT_HEADER_RE.search(user_text):
                            agent_role = "subagent"
                        parsed_role = extract_task_role(user_text)
                        if parsed_role:
                            task_role = parsed_role
                        elif agent_role == "subagent" and t3_info is not None and t3_info.title and not task_role:
                            task_role = extract_task_role_from_title(t3_info.title)
                        if agent_role == "subagent" and not explicit_cwd:
                            prompt_wt = extract_prompt_worktree(user_text, home=effective_home)
                            if prompt_wt:
                                explicit_cwd = prompt_wt
                continue

            if rec_type == "event_msg" and payload.get("type") == "user_message" and not first_user_seen:
                msg_text = payload.get("message")
                if isinstance(msg_text, str) and msg_text.strip():
                    first_user_seen = True
                    if t3_info is None and SUBAGENT_HEADER_RE.search(msg_text):
                        agent_role = "subagent"
                    parsed_role = extract_task_role(msg_text)
                    if parsed_role:
                        task_role = parsed_role
                    elif agent_role == "subagent" and t3_info is not None and t3_info.title and not task_role:
                        task_role = extract_task_role_from_title(t3_info.title)
                    if agent_role == "subagent" and not explicit_cwd:
                        prompt_wt = extract_prompt_worktree(msg_text, home=effective_home)
                        if prompt_wt:
                            explicit_cwd = prompt_wt
                continue

            usage_dict: dict[str, Any] | None = None
            req_id = ""
            from_token_count = False
            tc_total = 0
            if rec_type == "token_usage_record":
                usage = as_dict(payload.get("usage"))
                if usage is not None:
                    usage_dict = usage
                    req_id = str(payload.get("response_id") or f"{session_id}:ord:{obj.get('ordinal', line_no)}")
            elif rec_type == "event_msg" and payload.get("type") == "token_count" and not has_usage_records:
                info = as_dict(payload.get("info"))
                if info is not None:
                    total_info = as_dict(info.get("total_token_usage"))
                    last_info = as_dict(info.get("last_token_usage"))
                    total_tok = _as_int(total_info.get("total_tokens")) if total_info is not None else 0
                    if last_info is not None and (total_tok == 0 or total_tok != last_total_tokens):
                        if total_tok:
                            last_total_tokens = total_tok
                        usage_dict = last_info
                        from_token_count = True
                        tc_total = total_tok
                        req_id = f"{session_id}:tc:{obj.get('timestamp', '')}:{total_tok}:{line_no}"

            if usage_dict is None or not req_id or req_id in seen_ids:
                continue

            moment = parse_timestamp(obj.get("timestamp"))
            if moment is None:
                continue

            # Codex's input_tokens is inclusive of cached_input_tokens; normalize to non-cached input_tokens.
            raw_input = _as_int(usage_dict.get("input_tokens"))
            cache_read = _as_int(usage_dict.get("cached_input_tokens"))
            cache_write = _as_int(usage_dict.get("cache_write_input_tokens"))
            non_cached_input = max(0, raw_input - cache_read - cache_write)
            output_tokens = _as_int(usage_dict.get("output_tokens"))
            reasoning_tokens = _as_int(usage_dict.get("reasoning_output_tokens"))
            usage_total = _as_int(usage_dict.get("total_tokens"))

            # Deduplicate token_usage_record against a token_count already emitted in an earlier incremental batch.
            if not from_token_count and emitted_tc:
                ts_epoch = moment.timestamp()
                matched_idx: int | None = None
                for i_tc, prev_tc in enumerate(emitted_tc):
                    prev_ts = prev_tc.get("ts")
                    if not isinstance(prev_ts, (int, float)):
                        continue
                    if abs(ts_epoch - float(prev_ts)) > 5.0:
                        continue
                    same_usage = (
                        _as_int(prev_tc.get("raw_input")) == raw_input
                        and _as_int(prev_tc.get("cache_read")) == cache_read
                        and _as_int(prev_tc.get("output")) == output_tokens
                    )
                    same_total = usage_total > 0 and _as_int(prev_tc.get("total")) == usage_total
                    if same_usage or same_total:
                        matched_idx = i_tc
                        break
                if matched_idx is not None:
                    seen_ids.add(req_id)
                    seen_order.append(req_id)
                    emitted_tc.pop(matched_idx)
                    continue

            seen_ids.add(req_id)
            seen_order.append(req_id)
            if from_token_count:
                emitted_tc.append({
                    "ts": moment.timestamp(),
                    "raw_input": raw_input,
                    "cache_read": cache_read,
                    "output": output_tokens,
                    "total": tc_total,
                })
            ts_str = format_timestamp(moment)
            day = ts_str[:10]
            buckets = {"default": cache_write} if cache_write > 0 else {}

            gap_seconds: float | None = None
            is_first = prev_time is None
            if prev_time is not None:
                gap_seconds = max(0.0, (moment - prev_time).total_seconds())

            if not task_role and agent_role == "subagent" and t3_info is not None and t3_info.title:
                task_role = extract_task_role_from_title(t3_info.title)

            turn_cwd = cwd
            if explicit_cwd and not (
                PROMPT_WORKTREE_PATH_RE.search(turn_cwd) or extract_review_checkout_root(turn_cwd)
            ):
                turn_cwd = explicit_cwd

            context_tokens = non_cached_input + cache_read + cache_write
            miss, reason = detect_cache_miss(
                is_first=is_first,
                context_tokens=context_tokens,
                prev_context_tokens=prev_context_tokens,
                input_tokens=non_cached_input,
                cache_read_tokens=cache_read,
                cache_write_tokens=cache_write,
                cache_write_ttl_buckets=buckets,
                agent_role=agent_role,
                gap_seconds=gap_seconds,
                prev_model=prev_model,
                model=model,
                compacted=compacted,
                prev_effort=prev_effort,
                effort=effort,
                policy=self.cache_policy,
            )
            compacted = False
            is_wait, is_small_read = classify_tools(pending_tools, pending_cmds)

            records.append(RequestRecord(
                provider=self.name,
                request_id=req_id,
                time=ts_str,
                day=day,
                host=host,
                project=turn_cwd,
                session_id=session_id,
                agent_id=session_id,
                agent_role=agent_role,
                agent_type="codex",
                transcript_path=str(path),
                model=model,
                effort=effort,
                input_tokens=non_cached_input,
                output_tokens=output_tokens,
                reasoning_tokens=reasoning_tokens,
                cache_read_tokens=cache_read,
                cache_write_tokens=cache_write,
                cache_write_ttl_buckets=buckets,
                tools=list(pending_tools),
                is_wait_turn=is_wait,
                is_small_read_turn=is_small_read,
                gap_seconds=gap_seconds,
                cache_miss=miss,
                cache_miss_reason=reason,
                task_role=task_role,
            ))

            pending_tools.clear()
            pending_cmds.clear()
            prev_time = moment
            prev_time_str = ts_str
            prev_context_tokens = context_tokens
            if model:
                prev_model = model
            if effort:
                prev_effort = effort

        cursor["seen_ids"] = seen_order[-5000:]
        cursor["line_offset"] = line_offset + len(lines)
        cursor["emitted_tc"] = emitted_tc[-50:]
        cursor["prev_time"] = prev_time_str
        cursor["prev_model"] = prev_model
        cursor["prev_effort"] = prev_effort
        cursor["prev_context_tokens"] = prev_context_tokens
        cursor["compacted"] = compacted
        cursor["cwd"] = cwd
        cursor["explicit_cwd"] = explicit_cwd
        cursor["session_id"] = session_id
        cursor["model"] = model
        cursor["effort"] = effort
        cursor["has_usage_records"] = has_usage_records
        cursor["last_total_tokens"] = last_total_tokens
        cursor["pending_tools"] = pending_tools[-64:]
        cursor["pending_cmds"] = pending_cmds[-64:]
        cursor["agent_role"] = agent_role
        cursor["task_role"] = task_role
        cursor["first_user_seen"] = first_user_seen
        return records
