"""Claude Code transcript adapter (~/.claude/projects/*/*.jsonl and */subagents/*.jsonl + .meta.json)."""
from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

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
    nonempty_str,
    normalize_task_role,
    parse_timestamp,
)
from .t3 import (
    SUBAGENT_HEADER_RE,
    T3WorkspaceIndex,
    can_apply_prompt_worktree,
    extract_prompt_worktree,
    infer_home_from_transcript,
    resolve_t3_db_path,
)

CLAUDE_CODE_T3_PROVIDERS: tuple[str, ...] = ("claudeAgent", "claude-code")
SYNTHETIC_MODEL = "<synthetic>"
_LIMIT_TEXT_RE = re.compile(
    r"^\s*(?:you(?:'|\u2019)ve (?:hit|reached) your [^\n]{0,60}?\blimit\b|claude (?:ai )?usage limit reached\b)",
    re.IGNORECASE,
)


def _as_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _extract_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    blocks = as_list(content)
    if blocks is None:
        return ""
    parts: list[str] = []
    for raw_block in blocks:
        block = as_dict(raw_block)
        if block is not None and block.get("type") == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
    return "\n".join(parts)


def _is_quota_limited(obj: dict[str, Any], message: dict[str, Any]) -> bool:
    """Return True when a `<synthetic>` line reports a rate-limit/quota refusal.

    A classified `error` decides, then `apiErrorStatus`; the text only decides for lines with neither. Claude Code's
    `unknown` is its unclassified catch-all, so it decides nothing.
    """
    if message.get("model") != SYNTHETIC_MODEL:
        return False
    error = obj.get("error")
    if isinstance(error, str) and error not in ("", "unknown"):
        return error == "rate_limit"
    status = obj.get("apiErrorStatus")
    if isinstance(status, int) and not isinstance(status, bool):
        return status == 429
    return bool(_LIMIT_TEXT_RE.search(_extract_text(message)))


def _read_subagent_meta(path: Path) -> dict[str, Any]:
    meta_path = path.with_suffix(".meta.json")
    try:
        data = as_dict(json.loads(meta_path.read_text(encoding="utf-8")))
        return data if data is not None else {}
    except (OSError, ValueError):
        return {}


class ClaudeCodeAdapter:
    name = "claude-code"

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
            cached = T3WorkspaceIndex.from_sqlite(db_path, providers=CLAUDE_CODE_T3_PROVIDERS)
            self._t3_cache[db_path] = cached
        return cached

    def discover(self, home: Path) -> list[Path]:
        self._home = home
        projects_dir = home / ".claude" / "projects"
        if not projects_dir.is_dir():
            return []
        found: list[Path] = []
        found.extend(sorted(projects_dir.glob("*/*.jsonl")))
        found.extend(sorted(projects_dir.glob("*/*/subagents/*.jsonl")))
        return sorted(set(found))

    def parse_lines(
        self,
        path: Path,
        lines: list[str],
        cursor: dict[str, Any],
        host: str,
    ) -> list[RequestRecord]:
        native_subagent = path.parent.name == "subagents"
        meta = _read_subagent_meta(path) if native_subagent else {}
        raw_meta_agent_type = meta.get("agentType")
        meta_agent_type = (
            raw_meta_agent_type if isinstance(raw_meta_agent_type, str) and raw_meta_agent_type else ""
        )
        agent_id = path.stem

        t3_info = None if native_subagent else self._get_t3_index(path).lookup(agent_id)
        if native_subagent:
            agent_role = "subagent"
        elif t3_info is not None:
            agent_role = "subagent" if t3_info.is_subagent else "main"
        else:
            raw_agent_role = cursor.get("agent_role")
            agent_role = (
                raw_agent_role
                if isinstance(raw_agent_role, str) and raw_agent_role in ("main", "subagent")
                else "main"
            )

        raw_seen = as_list(cursor.get("seen_ids")) or []
        seen_order: list[str] = [s for s in raw_seen if isinstance(s, str) and s]
        seen_ids: set[str] = set(seen_order)
        last_entry = as_dict(cursor.get("last_entry"))
        raw_prev_time = cursor.get("prev_time")
        prev_time_str: str | None = raw_prev_time if isinstance(raw_prev_time, str) and raw_prev_time else None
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
        effective_home = infer_home_from_transcript(path, self._home)
        raw_session_id = cursor.get("session_id")
        session_id = (
            raw_session_id
            if isinstance(raw_session_id, str) and raw_session_id
            else (path.parent.parent.name if native_subagent else path.stem)
        )
        raw_task_role = cursor.get("task_role")
        task_role = raw_task_role if isinstance(raw_task_role, str) else ""
        meta_task_role = normalize_task_role(meta_agent_type) if meta_agent_type else ""
        raw_first_user = cursor.get("first_user_seen")
        first_user_seen = (
            raw_first_user
            if isinstance(raw_first_user, bool)
            else bool(task_role or seen_ids or parse_timestamp(prev_time_str) is not None)
        )

        # Claude Code writes one line per content block with the same message.id and streaming usage updates.
        # Group lines in this batch by message.id so each model request is counted once with its latest/max
        # output_tokens and all its tools, including streaming blocks that arrive in a later incremental batch.
        grouped: dict[str, dict[str, Any]] = {}
        order: list[str] = []

        for raw in lines:
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                obj = as_dict(json.loads(stripped))
            except ValueError:
                continue
            if obj is None:
                continue

            obj_cwd = nonempty_str(obj.get("cwd"))
            if obj_cwd is not None:
                cwd = obj_cwd
            obj_session_id = nonempty_str(obj.get("sessionId"))
            if obj_session_id is not None:
                session_id = obj_session_id

            rec_type = obj.get("type")
            if rec_type == "system" and obj.get("subtype") in ("compact_boundary", "microcompact_boundary"):
                compacted = True
                continue
            if rec_type == "compacted":
                compacted = True
                continue

            if rec_type == "user" and not first_user_seen:
                if obj.get("isMeta") is True:
                    continue
                user_msg = as_dict(obj.get("message"))
                if user_msg is not None:
                    user_text = _extract_text(user_msg)
                    if user_text.strip():
                        first_user_seen = True
                        if not native_subagent and t3_info is None and SUBAGENT_HEADER_RE.search(user_text):
                            agent_role = "subagent"
                        parsed_role = extract_task_role(user_text)
                        if parsed_role:
                            task_role = parsed_role
                        elif not task_role:
                            if agent_role == "subagent" and t3_info is not None and t3_info.title:
                                task_role = extract_task_role_from_title(t3_info.title)
                            if not task_role and meta_task_role:
                                task_role = meta_task_role
                        if agent_role == "subagent" and not explicit_cwd:
                            prompt_wt = extract_prompt_worktree(user_text, home=effective_home)
                            if prompt_wt:
                                explicit_cwd = prompt_wt
                continue

            if rec_type != "assistant":
                continue
            message = as_dict(obj.get("message"))
            if message is None:
                continue
            usage = as_dict(message.get("usage"))
            if usage is None:
                continue

            msg_id = (
                nonempty_str(message.get("id"))
                or nonempty_str(obj.get("requestId"))
                or nonempty_str(obj.get("uuid"))
                or ""
            )
            if not msg_id:
                continue
            if msg_id in seen_ids:
                if last_entry is None or msg_id != last_entry.get("msg_id"):
                    continue
                if msg_id not in grouped:
                    restored_usage = as_dict(last_entry.get("usage")) or {}
                    raw_tools = as_list(last_entry.get("tools"))
                    raw_cmds = as_list(last_entry.get("shell_commands"))
                    grouped[msg_id] = {
                        "msg_id": msg_id,
                        "timestamp": last_entry.get("timestamp"),
                        "cwd": nonempty_str(last_entry.get("cwd")) or cwd,
                        "session_id": nonempty_str(last_entry.get("session_id")) or session_id,
                        "model": nonempty_str(last_entry.get("model")) or "",
                        "effort": nonempty_str(last_entry.get("effort")) or "",
                        "usage": dict(restored_usage),
                        "tools": [t for t in raw_tools if isinstance(t, str)] if raw_tools is not None else [],
                        "shell_commands": [c for c in raw_cmds if isinstance(c, str)] if raw_cmds is not None else [],
                        "compacted": last_entry.get("compacted") is True,
                        "quota_limited": last_entry.get("quota_limited") is True,
                        "_from_prev": True,
                        "_updated": False,
                        "_prev_time": nonempty_str(last_entry.get("prev_time")),
                        "_prev_model": nonempty_str(last_entry.get("prev_model")),
                        "_prev_effort": nonempty_str(last_entry.get("prev_effort")),
                        "_prev_context_tokens": _as_int(last_entry.get("prev_context_tokens")),
                    }
                    order.append(msg_id)

            entry = grouped.get(msg_id)
            if entry is None:
                tools_list: list[str] = []
                cmds_list: list[str] = []
                new_entry: dict[str, Any] = {
                    "msg_id": msg_id,
                    "timestamp": obj.get("timestamp"),
                    "cwd": nonempty_str(obj.get("cwd")) or cwd,
                    "session_id": nonempty_str(obj.get("sessionId")) or session_id,
                    "model": nonempty_str(message.get("model")) or nonempty_str(meta.get("pickedEffortModel")) or "",
                    "effort": nonempty_str(obj.get("effort")) or nonempty_str(obj.get("perTurnEffort")) or "",
                    "usage": usage,
                    "tools": tools_list,
                    "shell_commands": cmds_list,
                    "compacted": compacted,
                    "quota_limited": _is_quota_limited(obj, message),
                }
                entry = new_entry
                compacted = False
                grouped[msg_id] = entry
                order.append(msg_id)
            else:
                if not entry["effort"]:
                    entry["effort"] = nonempty_str(obj.get("effort")) or nonempty_str(obj.get("perTurnEffort")) or ""
                new_out = _as_int(usage.get("output_tokens"))
                cur_out = _as_int(entry["usage"].get("output_tokens"))
                if new_out >= cur_out:
                    if new_out > cur_out:
                        entry["_updated"] = True
                    entry["usage"] = usage

            content = as_list(message.get("content"))
            if content is not None:
                entry_tools: list[str] = entry["tools"]
                entry_cmds: list[str] = entry["shell_commands"]
                for raw_block in content:
                    block = as_dict(raw_block)
                    if block is not None and block.get("type") == "tool_use":
                        tool_name = nonempty_str(block.get("name"))
                        if tool_name is not None:
                            entry_tools.append(tool_name)
                            entry["_updated"] = True
                            inp = as_dict(block.get("input"))
                            if inp is not None:
                                cmd = inp.get("command")
                                if isinstance(cmd, str):
                                    entry_cmds.append(cmd)

        records: list[RequestRecord] = []
        for msg_id in order:
            entry = grouped[msg_id]
            from_prev = bool(entry.get("_from_prev"))
            if from_prev and not entry.get("_updated"):
                continue
            if msg_id not in seen_ids:
                seen_ids.add(msg_id)
                seen_order.append(msg_id)
            usage = entry["usage"]

            moment = parse_timestamp(entry["timestamp"])
            if moment is None:
                continue
            ts_str = format_timestamp(moment)
            day = ts_str[:10]

            input_tokens = _as_int(usage.get("input_tokens"))
            output_tokens = _as_int(usage.get("output_tokens"))
            cache_read = _as_int(usage.get("cache_read_input_tokens"))
            cache_write_total = _as_int(usage.get("cache_creation_input_tokens"))

            # Map Anthropic TTL details into provider-agnostic buckets ("short" = 5m, "long" = 1h).
            buckets: dict[str, int] = {}
            cc = as_dict(usage.get("cache_creation"))
            if cc is not None:
                short_tok = _as_int(cc.get("ephemeral_5m_input_tokens"))
                long_tok = _as_int(cc.get("ephemeral_1h_input_tokens"))
                if short_tok:
                    buckets["short"] = short_tok
                if long_tok:
                    buckets["long"] = long_tok
                if cache_write_total == 0:
                    cache_write_total = short_tok + long_tok
            elif cache_write_total > 0:
                buckets["short" if agent_role == "subagent" else "long"] = cache_write_total

            out_details = as_dict(usage.get("output_tokens_details"))
            reasoning_tokens = _as_int(out_details.get("thinking_tokens")) if out_details is not None else 0

            ref_prev_time_str: str | None = entry.get("_prev_time") if from_prev else prev_time_str
            ref_prev_time = parse_timestamp(ref_prev_time_str) if ref_prev_time_str else None
            ref_prev_model: str | None = entry.get("_prev_model") if from_prev else prev_model
            raw_entry_prev_effort = entry.get("_prev_effort")
            ref_prev_effort: str | None = (
                raw_entry_prev_effort
                if from_prev and isinstance(raw_entry_prev_effort, str) and raw_entry_prev_effort
                else (None if from_prev else prev_effort)
            )
            ref_prev_context = _as_int(entry.get("_prev_context_tokens")) if from_prev else prev_context_tokens

            gap_seconds: float | None = None
            is_first = ref_prev_time is None
            if ref_prev_time is not None:
                gap_seconds = max(0.0, (moment - ref_prev_time).total_seconds())

            if not task_role and agent_role == "subagent" and t3_info is not None and t3_info.title:
                task_role = extract_task_role_from_title(t3_info.title)
            if not task_role and meta_task_role:
                task_role = meta_task_role

            entry_cwd = nonempty_str(entry.get("cwd")) or ""
            entry_session_id = nonempty_str(entry.get("session_id")) or ""
            entry_model = nonempty_str(entry.get("model")) or ""
            entry_effort = nonempty_str(entry.get("effort")) or ""
            entry_compacted = entry.get("compacted") is True
            entry_quota_limited = entry.get("quota_limited") is True
            record_cwd = entry_cwd
            if (
                explicit_cwd
                and not (t3_info is not None and t3_info.worktree_path)
                and can_apply_prompt_worktree(record_cwd, explicit_cwd)
            ):
                record_cwd = explicit_cwd

            context_tokens = input_tokens + cache_read + cache_write_total
            miss, reason = detect_cache_miss(
                is_first=is_first,
                context_tokens=context_tokens,
                prev_context_tokens=ref_prev_context,
                input_tokens=input_tokens,
                cache_read_tokens=cache_read,
                cache_write_tokens=cache_write_total,
                cache_write_ttl_buckets=buckets,
                agent_role=agent_role,
                gap_seconds=gap_seconds,
                prev_model=ref_prev_model,
                model=entry_model,
                compacted=entry_compacted,
                prev_effort=ref_prev_effort,
                effort=entry_effort,
                policy=self.cache_policy,
            )
            is_wait, is_small_read = classify_tools(entry["tools"], entry["shell_commands"])

            records.append(RequestRecord(
                provider=self.name,
                request_id=msg_id,
                time=ts_str,
                day=day,
                host=host,
                project=record_cwd,
                session_id=entry_session_id,
                agent_id=agent_id,
                agent_role=agent_role,
                agent_type=meta_agent_type or agent_role,
                transcript_path=str(path),
                model=entry_model,
                effort=entry_effort,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                reasoning_tokens=reasoning_tokens,
                cache_read_tokens=cache_read,
                cache_write_tokens=cache_write_total,
                cache_write_ttl_buckets=buckets,
                tools=list(entry["tools"]),
                is_wait_turn=is_wait,
                is_small_read_turn=is_small_read,
                gap_seconds=gap_seconds,
                cache_miss=miss,
                cache_miss_reason=reason,
                task_role=task_role,
                quota_limited=entry_quota_limited,
            ))

            last_entry = {
                "msg_id": msg_id,
                "timestamp": entry["timestamp"],
                "cwd": entry_cwd,
                "session_id": entry_session_id,
                "model": entry_model,
                "effort": entry_effort,
                "usage": dict(usage),
                "tools": list(entry["tools"]),
                "shell_commands": list(entry["shell_commands"]),
                "compacted": entry_compacted,
                "quota_limited": entry_quota_limited,
                "prev_time": ref_prev_time_str,
                "prev_model": ref_prev_model,
                "prev_effort": ref_prev_effort,
                "prev_context_tokens": ref_prev_context,
            }
            prev_time_str = ts_str
            prev_context_tokens = context_tokens
            if entry_model:
                prev_model = entry_model
            if entry_effort:
                prev_effort = entry_effort

        cursor["seen_ids"] = seen_order[-5000:]
        cursor["last_entry"] = last_entry
        cursor["prev_time"] = prev_time_str
        cursor["prev_model"] = prev_model
        cursor["prev_effort"] = prev_effort
        cursor["prev_context_tokens"] = prev_context_tokens
        cursor["compacted"] = compacted
        cursor["cwd"] = cwd
        cursor["explicit_cwd"] = explicit_cwd
        cursor["session_id"] = session_id
        cursor["agent_role"] = agent_role
        cursor["task_role"] = task_role
        cursor["first_user_seen"] = first_user_seen
        return records
