"""Tokenfather as a source, read-only (fathers#269): its `tokenfather status --json` snapshot decoded into today's
rollup and per-lane usage, joined to Lanefather lanes by `(project, lane_id)` (never by bare `lane_id` across
projects). No dependency on Tokenfather's storage schema."""
from __future__ import annotations

import math
import posixpath
from typing import Any, Mapping, Optional, cast

from .. import sources as _sources
from .. import text as _text
from ..events import dashboard_block
from ..model import TokenLane, TokenToday, TokenUsage
from . import decoding as _decoding

TAG = "tokn"
CAPABILITIES_VERSIONS = (1,)
DASHBOARD_VERSIONS = (1,)
SNAPSHOT_VERSIONS = (1,)  # `status --json` versions this Godfather reads
Decoded = Optional[Mapping[str, Any]]  # a decoded snapshot as the screen keeps it (TokenUsage), or none


def unsupported(capabilities: dict[str, Any]) -> Optional[str]:
    """Why a capabilities answer names no status snapshot this Godfather reads, None when it names one."""
    block = dashboard_block(capabilities)
    cap_v = capabilities.get("v")
    dash_v = block.get("v")
    if (
        not _decoding.is_whole(cap_v)
        or cap_v not in CAPABILITIES_VERSIONS
        or not _decoding.is_whole(dash_v)
        or dash_v not in DASHBOARD_VERSIONS
    ):
        return "no dashboard contract; update tokenfather"
    snapshot: Any = block.get("snapshot")
    if not isinstance(snapshot, dict):
        return "no status snapshot; update tokenfather"
    argv: Any = cast(dict[str, Any], snapshot).get("argv")
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(arg, str) and arg for arg in cast(list[Any], argv))
    ):
        return "no status snapshot; update tokenfather"
    versions: Any = cast(dict[str, Any], snapshot).get("versions")
    if not isinstance(versions, list) or not any(
        _decoding.is_whole(v) and v in SNAPSHOT_VERSIONS for v in cast(list[Any], versions)
    ):
        return "its status snapshot needs a newer godfather"
    return None


def actions(capabilities: Optional[dict[str, Any]] = None) -> tuple[str, ...]:
    del capabilities
    return ()


def show_supported(capabilities: Optional[dict[str, Any]] = None) -> bool:
    del capabilities
    return False


def _nonneg_int(obj: Mapping[str, Any], key: str, where: str) -> int:
    value: Any = obj.get(key)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise _sources.SnapshotError(f"tokenfather status --json: {where}.{key} must be a non-negative integer")
    return value


def _nonneg_float(obj: Mapping[str, Any], key: str, where: str) -> float:
    value: Any = obj.get(key)
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise _sources.SnapshotError(f"tokenfather status --json: {where}.{key} must be a non-negative finite number")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise _sources.SnapshotError(f"tokenfather status --json: {where}.{key} must be a non-negative finite number")
    return number


def _nonempty_str(obj: Mapping[str, Any], key: str, where: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value:
        raise _sources.SnapshotError(f"tokenfather status --json: {where}.{key} must be a non-empty string")
    return value


def decode(snapshot: Any) -> TokenUsage:
    """`tokenfather status --json` strictly validated at the JSON boundary. Raises SnapshotError on any violation."""
    if not isinstance(snapshot, dict):
        raise _sources.SnapshotError("tokenfather status --json printed no object")
    found = cast(dict[str, Any], snapshot)
    version = found.get("v")
    if not _decoding.is_whole(version) or version not in SNAPSHOT_VERSIONS:
        raise _sources.SnapshotError(f"tokenfather status --json version {version!r} needs a newer godfather")
    raw_today: Any = found.get("today")
    if not isinstance(raw_today, dict):
        raise _sources.SnapshotError("tokenfather status --json has no today object")
    today_obj = cast(dict[str, Any], raw_today)
    today: TokenToday = {
        "day": _nonempty_str(today_obj, "day", "today"),
        "requests": _nonneg_int(today_obj, "requests", "today"),
        "weighted_units": _nonneg_float(today_obj, "weighted_units", "today"),
        "input_tokens": _nonneg_int(today_obj, "input_tokens", "today"),
        "output_tokens": _nonneg_int(today_obj, "output_tokens", "today"),
        "cache_read_pct": _nonneg_float(today_obj, "cache_read_pct", "today"),
        "cache_misses": _nonneg_int(today_obj, "cache_misses", "today"),
    }
    raw_lanes: Any = found.get("lanes")
    if not isinstance(raw_lanes, list):
        raise _sources.SnapshotError("tokenfather status --json has no lanes list")
    lanes: list[TokenLane] = []
    for index, raw_lane in enumerate(cast(list[Any], raw_lanes)):
        where = f"lanes[{index}]"
        if not isinstance(raw_lane, dict):
            raise _sources.SnapshotError(f"tokenfather status --json: {where} must be an object")
        lane_obj = cast(dict[str, Any], raw_lane)
        project = lane_obj.get("project")
        if not isinstance(project, str):
            raise _sources.SnapshotError(f"tokenfather status --json: {where}.project must be a string")
        lanes.append({
            "project": project,
            "lane_id": _nonempty_str(lane_obj, "lane_id", where),
            "requests": _nonneg_int(lane_obj, "requests", where),
            "weighted_units": _nonneg_float(lane_obj, "weighted_units", where),
            "output_tokens": _nonneg_int(lane_obj, "output_tokens", where),
            "cache_misses": _nonneg_int(lane_obj, "cache_misses", where),
        })
    return {"v": cast(int, version), "today": today, "lanes": lanes}


def for_lane(lane: Mapping[str, Any], decoded: Decoded) -> Optional[TokenLane]:
    """The Tokenfather row matching `lane` by `(project, lane_id)` (never by bare `lane_id` across projects).
    Falls back to a unique checkout-basename match when `lane['project']` does not match directly."""
    if decoded is None or not lane or lane.get("error"):
        return None
    lane_id = lane.get("id")
    if not isinstance(lane_id, str) or not lane_id:
        return None
    raw_lanes = decoded.get("lanes")
    if not isinstance(raw_lanes, list):
        return None
    rows = cast(list[TokenLane], raw_lanes)
    project = lane.get("project")
    if isinstance(project, str) and project:
        for row in rows:
            if row.get("project") == project and row.get("lane_id") == lane_id:
                return row
    checkout = lane.get("checkout")
    if isinstance(checkout, str) and checkout:
        base = posixpath.basename(checkout.rstrip("/"))
        if base and base != project:
            matches = [row for row in rows if row.get("project") == base and row.get("lane_id") == lane_id]
            if len(matches) == 1:
                return matches[0]
    return None


def lane_tokens_text(row: TokenLane) -> str:
    """One-line lane usage summary: `<N> reqs · <W>u`, plus ` · <M> cache miss`/`cache misses` when `cache_misses > 0`."""
    text = f"{row['requests']} reqs · {_text.short(row['weighted_units'])}u"
    misses = row["cache_misses"]
    if misses > 0:
        word = "cache miss" if misses == 1 else "cache misses"
        text += f" · {misses} {word}"
    return text


def today_summary(decoded: Decoded) -> Optional[str]:
    """Compact top-border rollup for `TOKENS LOG` when `today.requests > 0`, else None."""
    if decoded is None:
        return None
    raw_today: Any = decoded.get("today")
    if not isinstance(raw_today, Mapping):
        return None
    today = cast(Mapping[str, Any], raw_today)
    requests: Any = today.get("requests")
    if not isinstance(requests, int) or isinstance(requests, bool) or requests <= 0:
        return None
    weighted: Any = today.get("weighted_units", 0.0)
    cache_pct: Any = today.get("cache_read_pct", 0.0)
    if (
        not isinstance(weighted, (int, float))
        or isinstance(weighted, bool)
        or not isinstance(cache_pct, (int, float))
        or isinstance(cache_pct, bool)
    ):
        return None
    return f"today {requests} reqs · {_text.short(float(weighted))}u · cache {_text.short(float(cache_pct))}%"
