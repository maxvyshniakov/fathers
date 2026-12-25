"""Provider-agnostic normalized request schema, timestamp helpers, turn classification, and cache miss detection."""
from __future__ import annotations

from dataclasses import dataclass, field
import datetime
import re
import socket
from typing import Any, cast

CACHE_MISS_MIN_CONTEXT = 30_000
CACHE_MISS_WRITE_RATIO = 0.5
CACHE_MISS_WARM_READ_RATIO = 0.8
CACHE_MISS_COMPACTION_DROP_RATIO = 0.5
SHORT_TTL_SECONDS = 300.0
LONG_TTL_SECONDS = 3600.0


@dataclass(frozen=True)
class ProviderCachePolicy:
    """Provider prompt-cache TTL policy used by detect_cache_miss."""

    main_ttl_seconds: float = LONG_TTL_SECONDS
    subagent_ttl_seconds: float = LONG_TTL_SECONDS
    short_bucket_ttl_seconds: float = SHORT_TTL_SECONDS
    long_bucket_ttl_seconds: float = LONG_TTL_SECONDS
    implicit_cache: bool = False


DEFAULT_CACHE_POLICY = ProviderCachePolicy()

WAIT_TOOLS = frozenset({
    "Monitor",
    "TaskStop",
    "TaskOutput",
    "schedule",
    "t3_thread_wait",
    "mcp_t3-code_t3_thread_wait",
    "mcp_t3-code_t3_background_wait",
})
SHELL_TOOLS = frozenset({"Bash", "run_command", "exec", "shell", "shell_command"})
SMALL_READ_TOOLS = frozenset({"Read", "Grep", "Glob", "read_file", "grep_search", "find_by_name"})
WAIT_SHELL_RE = re.compile(r"(?:^|[;&|]\s*)(?:sleep\b|until\b|while\s+.*sleep\b)", re.MULTILINE)
SMALL_READ_SHELL_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:sed\s+-n\b|grep\b|rg\b|head\b|tail\b|wc\b|ls\b|cat\b|awk\b)", re.MULTILINE
)
CANONICAL_TASK_ROLES = frozenset({
    "implement",
    "visual",
    "review",
    "critique",
    "specify",
    "design",
    "audit",
    "scout",
    "routine",
    "research",
})
TASK_ROLE_ALIASES: dict[str, str] = {
    "implementer": "implement",
    "implementation": "implement",
    "reviewer": "review",
    "specifier": "specify",
    "specification": "specify",
    "advisor": "specify",
    "critic": "critique",
    "auditor": "audit",
    "designer": "design",
    "researcher": "research",
    "scouting": "scout",
}
TASK_ROLE_LINE_RE = re.compile(
    r"^[ \t]*(?:[-*][ \t]+)?(?:\*\*role[ \t]*:\*\*|(?:\*\*)?role(?:\*\*)?[ \t]*:)[ \t]*([A-Za-z][A-Za-z0-9_-]{0,31})\b",
    re.IGNORECASE | re.MULTILINE,
)
TASK_ROLE_TAG_RE = re.compile(r"\[role[ \t]*:[ \t]*([A-Za-z][A-Za-z0-9_-]{0,31})\]", re.IGNORECASE)
TASK_ROLE_SUBAGENT_RE = re.compile(
    r"^[ \t]*(?:act as|you are(?: running as)?)[ \t]+(?:a |an |the )?([A-Za-z][A-Za-z0-9_-]{0,31})[ \t]+sub-?agent\b",
    re.IGNORECASE | re.MULTILINE,
)
_TITLE_ROLE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^\s*(?:implementer|implement)\b", re.IGNORECASE), "implement"),
    (re.compile(r"^\s*(?:fix\s+(?:[a-z0-9_-]+\s+){0,3}review\s+findings|fix\s+p[0-3]\b)", re.IGNORECASE), "implement"),
    (
        re.compile(
            r"^\s*(?:blind\s+(?:[a-z0-9_-]+\s+){0,2}review|delta\s+review|cross[- ]model\s+review)\b"
            r"|^\s*code\s+review\s*(?:[:(-]|\bof\b|\bfor\b)",
            re.IGNORECASE,
        ),
        "review",
    ),
    (re.compile(r"^\s*(?:[a-z0-9_-]+\s+)?review(?:er)?\s*[:(]", re.IGNORECASE), "review"),
    (re.compile(r"^\s*(?:[a-z0-9_-]+\s+)?specifier\s*[:(]|^\s*specifier\b(?!-)", re.IGNORECASE), "specify"),
    (
        re.compile(
            r"^\s*council\s+critique\b|^\s*(?:[a-z0-9_-]+\s+)?critique\s*[:(]|^\s*critique\s+(?:of|for)\b",
            re.IGNORECASE,
        ),
        "critique",
    ),
    (re.compile(r"^\s*(?:[a-z0-9_-]+\s+)?scout\s*[:(]|^\s*scout\b(?!-)", re.IGNORECASE), "scout"),
    (re.compile(r"^\s*(?:[a-z0-9_-]+\s+)?research(?:er)?\s*[:(]", re.IGNORECASE), "research"),
    (re.compile(r"^\s*(?:[a-z0-9_-]+\s+)?audit(?:or)?\s*[:(]|^\s*audit\b(?!-)", re.IGNORECASE), "audit"),
)
_FENCE_OPEN_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")


def _strip_fenced_blocks(text: str) -> str:
    """Remove Markdown fenced code blocks (``` or ~~~) so examples/code do not match role headers."""
    out: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in text.splitlines():
        if not fence_char:
            m = _FENCE_OPEN_RE.match(line)
            if m:
                candidate_char = m.group(1)[0]
                if candidate_char == "`" and "`" in line[m.end() :]:
                    out.append(line)
                    continue
                fence_char = candidate_char
                fence_len = len(m.group(1))
                continue
            out.append(line)
        else:
            stripped = line.lstrip(" \t")
            if stripped.startswith(fence_char * fence_len) and stripped.strip(fence_char + " \t") == "":
                fence_char = ""
                fence_len = 0
    return "\n".join(out)


def normalize_task_role(raw: Any) -> str:
    """Normalize a raw task role string into CANONICAL_TASK_ROLES, or return ''."""
    if not isinstance(raw, str):
        return ""
    lower = raw.strip().lower()
    if not lower:
        return ""
    candidate = TASK_ROLE_ALIASES.get(lower, lower)
    return candidate if candidate in CANONICAL_TASK_ROLES else ""


def extract_task_role(text: str) -> str:
    """Parse a canonical `Role: <role>` header or `Act as the <role> sub-agent` opener, or return ''."""
    if not text:
        return ""
    cleaned = _strip_fenced_blocks(text)
    best: tuple[int, str] | None = None
    for pattern in (TASK_ROLE_LINE_RE, TASK_ROLE_TAG_RE):
        for match in pattern.finditer(cleaned):
            candidate = normalize_task_role(match.group(1))
            if candidate:
                pos = match.start()
                if best is None or pos < best[0]:
                    best = (pos, candidate)
                break
    if best is not None:
        return best[1]
    for match in TASK_ROLE_SUBAGENT_RE.finditer(cleaned):
        candidate = normalize_task_role(match.group(1))
        if candidate:
            return candidate
    return ""


def extract_task_role_from_title(title: str) -> str:
    """Fallback role extraction from a delegated subagent thread title when the prompt had no role header."""
    if not title or not title.strip():
        return ""
    explicit = extract_task_role(title)
    if explicit:
        return explicit
    for pattern, role in _TITLE_ROLE_PATTERNS:
        if pattern.search(title):
            return role
    return ""


def as_dict(value: Any) -> dict[str, Any] | None:
    """Narrow a JSON-decoded object to dict[str, Any] for strict type checking."""
    return cast(dict[str, Any], value) if isinstance(value, dict) else None


def as_list(value: Any) -> list[Any] | None:
    """Narrow a JSON-decoded array to list[Any] for strict type checking."""
    return cast(list[Any], value) if isinstance(value, list) else None


def nonneg_int(value: Any) -> int | None:
    """Return `value` when it is a non-negative non-bool int, else None."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def nonempty_str(value: Any) -> str | None:
    """Return `value` when it is a non-empty str, else None."""
    if isinstance(value, str) and value != "":
        return value
    return None


def valid_daily_row(obj: dict[str, Any]) -> tuple[str, str, str] | None:
    """Return (provider, request_id, time) when all three are non-empty strings, else None."""
    provider = nonempty_str(obj.get("provider"))
    request_id = nonempty_str(obj.get("request_id"))
    time = nonempty_str(obj.get("time"))
    if provider is None or request_id is None or time is None:
        return None
    return provider, request_id, time


def _opt_str(data: dict[str, Any], key: str, default: str = "") -> str:
    val = data.get(key)
    return val if isinstance(val, str) else default


def _opt_nonneg_int(data: dict[str, Any], key: str) -> int:
    val = nonneg_int(data.get(key))
    return val if val is not None else 0


def _opt_bool(data: dict[str, Any], key: str) -> bool:
    val = data.get(key)
    return val if isinstance(val, bool) else False


def host_name() -> str:
    """Short lowercase host name, matching the shared fathers event schema."""
    name = re.sub(r"[^a-z0-9-]", "-", socket.gethostname().split(".", 1)[0].lower()).strip("-")
    return name[:63].strip("-") or "localhost"


def parse_timestamp(value: Any) -> datetime.datetime | None:
    """Parse an ISO-8601 / RFC-3339 timestamp into an aware UTC datetime, or None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=datetime.UTC)
    return parsed.astimezone(datetime.UTC)


def format_timestamp(moment: datetime.datetime) -> str:
    """Format an aware datetime as RFC 3339 UTC with millisecond precision."""
    utc = moment.astimezone(datetime.UTC)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def classify_tools(tools: list[str], shell_commands: list[str]) -> tuple[bool, bool]:
    """Return (is_wait_turn, is_small_read_turn) from the tools and shell commands invoked in one request."""
    if not tools:
        return False, False
    wait_hits = 0
    small_read_hits = 0
    shell_idx = 0
    for name in tools:
        if name in WAIT_TOOLS:
            wait_hits += 1
        elif name in SHELL_TOOLS:
            cmd = shell_commands[shell_idx] if shell_idx < len(shell_commands) else ""
            shell_idx += 1
            if cmd and WAIT_SHELL_RE.search(cmd):
                wait_hits += 1
            elif cmd and SMALL_READ_SHELL_RE.search(cmd):
                small_read_hits += 1
        elif name in SMALL_READ_TOOLS:
            small_read_hits += 1
    total = len(tools)
    is_wait = wait_hits > 0 and wait_hits == total
    is_small_read = not is_wait and small_read_hits > 0 and small_read_hits == total
    return is_wait, is_small_read


def _effective_cache_ttl(
    cache_write_ttl_buckets: dict[str, int],
    agent_role: str,
    policy: ProviderCachePolicy,
) -> float:
    short_tokens = cache_write_ttl_buckets.get("short", 0)
    long_tokens = cache_write_ttl_buckets.get("long", 0)
    if short_tokens or long_tokens:
        return policy.short_bucket_ttl_seconds if short_tokens > long_tokens else policy.long_bucket_ttl_seconds
    return policy.subagent_ttl_seconds if agent_role == "subagent" else policy.main_ttl_seconds


def detect_cache_miss(
    *,
    is_first: bool,
    context_tokens: int,
    prev_context_tokens: int = 0,
    input_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    cache_write_ttl_buckets: dict[str, int],
    agent_role: str,
    gap_seconds: float | None,
    prev_model: str | None,
    model: str,
    compacted: bool,
    prefix_mutated: bool = False,
    prev_effort: str | None = None,
    effort: str = "",
    policy: ProviderCachePolicy = DEFAULT_CACHE_POLICY,
) -> tuple[bool, str]:
    """Classify whether a request suffered a cache miss and why (fathers#199, fathers#261, fathers#305).

    Rule: not the agent's first request, context > 30K, uncached context (input + cache write) > 50% of context,
    and prior context was not mostly served from cache (< 80% of prev_context_tokens).
    """
    if is_first or context_tokens <= CACHE_MISS_MIN_CONTEXT:
        return False, ""
    if (input_tokens + cache_write_tokens) <= context_tokens * CACHE_MISS_WRITE_RATIO:
        return False, ""
    # Warm prefix hit (>= 80% of prior context read from cache) + large fresh tool/user append is NOT a cache miss.
    if prev_context_tokens > 0 and cache_read_tokens >= prev_context_tokens * CACHE_MISS_WARM_READ_RATIO:
        return False, ""
    if prev_model and model and prev_model != model:
        return True, "model_switch"
    if compacted:
        return True, "compaction"
    if prefix_mutated:
        return True, "prefix_mutated"
    ttl = _effective_cache_ttl(cache_write_ttl_buckets, agent_role, policy)
    if gap_seconds is not None and gap_seconds > ttl:
        if agent_role == "main" and gap_seconds > policy.main_ttl_seconds:
            return True, "resume"
        return True, "wake_after_ttl"
    if prev_context_tokens > 0 and context_tokens < prev_context_tokens * CACHE_MISS_COMPACTION_DROP_RATIO:
        return True, "compaction"
    if prev_effort and effort and prev_effort != effort:
        return True, "effort_change"
    if policy.implicit_cache and cache_write_tokens == 0 and gap_seconds is not None and gap_seconds <= ttl:
        return True, "implicit_eviction"
    return True, "unknown"


def classify_unknown_cache_miss(rec: RequestRecord, policy: ProviderCachePolicy) -> str:
    """Re-classify a stored `'unknown'` cache miss using the current provider TTL/implicit-cache policy."""
    if not rec.cache_miss or rec.cache_miss_reason not in ("", "unknown") or rec.gap_seconds is None:
        return rec.cache_miss_reason
    ttl = _effective_cache_ttl(rec.cache_write_ttl_buckets, rec.agent_role, policy)
    if rec.gap_seconds > ttl:
        if rec.agent_role == "main" and rec.gap_seconds > policy.main_ttl_seconds:
            return "resume"
        return "wake_after_ttl"
    if policy.implicit_cache and rec.cache_write_tokens == 0 and rec.gap_seconds <= ttl:
        return "implicit_eviction"
    return rec.cache_miss_reason or "unknown"


def _empty_int_dict() -> dict[str, int]:
    return {}


def _empty_str_list() -> list[str]:
    return []


@dataclass
class RequestRecord:
    """One normalized model request across any supported provider."""

    provider: str
    request_id: str
    time: str
    day: str
    host: str
    project: str
    session_id: str
    agent_id: str
    agent_role: str  # "main" | "subagent"
    agent_type: str
    transcript_path: str
    model: str
    effort: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    cache_write_ttl_buckets: dict[str, int] = field(default_factory=_empty_int_dict)
    reasoning_tokens: int = 0
    tools: list[str] = field(default_factory=_empty_str_list)
    is_wait_turn: bool = False
    is_small_read_turn: bool = False
    gap_seconds: float | None = None
    cache_miss: bool = False
    cache_miss_reason: str = ""
    lane_id: str = ""
    lane_project: str = ""
    task_role: str = ""
    truncation_spill_reads: int = 0
    same_path_rewrites: int = 0
    failed_command_streaks: int = 0
    headless_ui_calls: int = 0
    quota_limited: bool = False  # provider refused the request with a rate-limit/quota error

    @property
    def context_tokens(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens

    def to_dict(self) -> dict[str, Any]:
        return {
            "v": 1,
            "provider": self.provider,
            "request_id": self.request_id,
            "time": self.time,
            "day": self.day,
            "host": self.host,
            "project": self.project,
            "session_id": self.session_id,
            "agent_id": self.agent_id,
            "agent_role": self.agent_role,
            "agent_type": self.agent_type,
            "transcript_path": self.transcript_path,
            "model": self.model,
            "effort": self.effort,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "cache_write_ttl_buckets": dict(self.cache_write_ttl_buckets),
            "context_tokens": self.context_tokens,
            "tools": list(self.tools),
            "is_wait_turn": self.is_wait_turn,
            "is_small_read_turn": self.is_small_read_turn,
            "gap_seconds": self.gap_seconds,
            "cache_miss": self.cache_miss,
            "cache_miss_reason": self.cache_miss_reason,
            "lane_id": self.lane_id,
            "lane_project": self.lane_project,
            "task_role": self.task_role,
            "truncation_spill_reads": self.truncation_spill_reads,
            "same_path_rewrites": self.same_path_rewrites,
            "failed_command_streaks": self.failed_command_streaks,
            "headless_ui_calls": self.headless_ui_calls,
            "quota_limited": self.quota_limited,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RequestRecord:
        raw_buckets = as_dict(data.get("cache_write_ttl_buckets"))
        buckets: dict[str, int] = {}
        if raw_buckets is not None:
            for k, v in raw_buckets.items():
                iv = nonneg_int(v)
                if iv is not None:
                    buckets[k] = iv
        raw_tools = as_list(data.get("tools"))
        tools = [t for t in raw_tools if isinstance(t, str)] if raw_tools is not None else []
        raw_gap = data.get("gap_seconds")
        gap = float(raw_gap) if isinstance(raw_gap, (int, float)) and not isinstance(raw_gap, bool) else None
        time_str = _opt_str(data, "time")
        day_str = _opt_str(data, "day")
        if not day_str and time_str:
            parsed_time = parse_timestamp(time_str)
            if parsed_time is not None:
                day_str = parsed_time.strftime("%Y-%m-%d")
        agent_role = _opt_str(data, "agent_role", "main") or "main"
        return cls(
            provider=_opt_str(data, "provider"),
            request_id=_opt_str(data, "request_id"),
            time=time_str,
            day=day_str,
            host=_opt_str(data, "host"),
            project=_opt_str(data, "project"),
            session_id=_opt_str(data, "session_id"),
            agent_id=_opt_str(data, "agent_id"),
            agent_role=agent_role,
            agent_type=_opt_str(data, "agent_type"),
            transcript_path=_opt_str(data, "transcript_path"),
            model=_opt_str(data, "model"),
            effort=_opt_str(data, "effort"),
            input_tokens=_opt_nonneg_int(data, "input_tokens"),
            output_tokens=_opt_nonneg_int(data, "output_tokens"),
            reasoning_tokens=_opt_nonneg_int(data, "reasoning_tokens"),
            cache_read_tokens=_opt_nonneg_int(data, "cache_read_tokens"),
            cache_write_tokens=_opt_nonneg_int(data, "cache_write_tokens"),
            cache_write_ttl_buckets=buckets,
            tools=tools,
            is_wait_turn=_opt_bool(data, "is_wait_turn"),
            is_small_read_turn=_opt_bool(data, "is_small_read_turn"),
            gap_seconds=gap,
            cache_miss=_opt_bool(data, "cache_miss"),
            cache_miss_reason=_opt_str(data, "cache_miss_reason"),
            lane_id=_opt_str(data, "lane_id"),
            lane_project=_opt_str(data, "lane_project"),
            task_role=_opt_str(data, "task_role"),
            truncation_spill_reads=_opt_nonneg_int(data, "truncation_spill_reads"),
            same_path_rewrites=_opt_nonneg_int(data, "same_path_rewrites"),
            failed_command_streaks=_opt_nonneg_int(data, "failed_command_streaks"),
            headless_ui_calls=_opt_nonneg_int(data, "headless_ui_calls"),
            quota_limited=_opt_bool(data, "quota_limited"),
        )
