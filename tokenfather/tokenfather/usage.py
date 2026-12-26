"""Token sums over requests that `status` attributes and prices alike, and the file that keeps one day's (fathers#324).

A sum keeps raw token counts, never weighted units, and keeps a request's identity while its lane can still change, so
a later price or lane record applies to closed days as it does to single requests."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
import json
import os
from typing import Any

from .attribution import COORDINATOR_LANE_ID
from .schema import RequestRecord, as_dict, as_list, nonneg_int

SUMS_VERSION = 1
_NAMES = 9
_COUNTS = 6


@dataclass
class UsageSum:
    """`requests` requests as one: `record` has their common identity and their summed token counts."""

    record: RequestRecord
    requests: int = 0
    cache_misses: int = 0

    def add(self, record: RequestRecord, requests: int, cache_misses: int) -> None:
        mine = self.record
        mine.input_tokens += record.input_tokens
        mine.output_tokens += record.output_tokens
        mine.cache_read_tokens += record.cache_read_tokens
        mine.cache_write_tokens += record.cache_write_tokens
        for bucket, tokens in record.cache_write_ttl_buckets.items():
            mine.cache_write_ttl_buckets[bucket] = mine.cache_write_ttl_buckets.get(bucket, 0) + tokens
        self.requests += requests
        self.cache_misses += cache_misses


def _blank(
    day: str = "", lane_id: str = "", lane_project: str = "", project: str = "", session_id: str = "",
    agent_id: str = "", agent_role: str = "", transcript_path: str = "", model: str = "",
) -> RequestRecord:
    return RequestRecord(
        provider="", request_id="", time="", day=day, host="", project=project, session_id=session_id,
        agent_id=agent_id, agent_role=agent_role, agent_type="", transcript_path=transcript_path, model=model,
        effort="", input_tokens=0, output_tokens=0, cache_read_tokens=0, cache_write_tokens=0,
        lane_id=lane_id, lane_project=lane_project,
    )


def _identity(rec: RequestRecord) -> tuple[str, ...]:
    """What attribution and pricing read of a request; a settled lane needs nothing more to find it."""
    if rec.lane_id and rec.lane_id != COORDINATOR_LANE_ID and rec.lane_project:
        return (rec.day, rec.lane_id, rec.lane_project, "", "", "", rec.agent_role, "", rec.model)
    return (
        rec.day, rec.lane_id, rec.lane_project, rec.project, rec.session_id, rec.agent_id, rec.agent_role,
        rec.transcript_path, rec.model,
    )


def sum_usage(records: Iterable[RequestRecord]) -> list[UsageSum]:
    """Sum requests that no lane record and no price can tell apart."""
    sums: dict[tuple[tuple[str, ...], bool], UsageSum] = {}
    for rec in records:
        identity = _identity(rec)
        # Pricing charges either the buckets or the plain write tokens, so the two kinds cannot share a sum.
        key = (identity, bool(rec.cache_write_ttl_buckets))
        found = sums.get(key)
        if found is None:
            found = sums[key] = UsageSum(_blank(*identity))
        found.add(rec, 1, int(rec.cache_miss))
    return list(sums.values())


def merge_for_pricing(usage: Iterable[tuple[tuple[Any, ...], UsageSum]]) -> list[tuple[tuple[Any, ...], UsageSum]]:
    """Join the sums under one caller's key that are priced alike, so each price is looked up once."""
    merged: dict[tuple[Any, ...], tuple[tuple[Any, ...], UsageSum]] = {}
    for key, item in usage:
        rec = item.record
        full_key = (key, rec.model, rec.agent_role, bool(rec.cache_write_ttl_buckets))
        found = merged.get(full_key)
        if found is None:
            found = merged[full_key] = (key, UsageSum(_blank(model=rec.model, agent_role=rec.agent_role)))
        found[1].add(rec, item.requests, item.cache_misses)
    return list(merged.values())


def day_file_id(info: os.stat_result) -> dict[str, int]:
    """Identify a day file's content: every version replaces the file, which gives it a new inode and time."""
    return {"inode": info.st_ino, "size": info.st_size, "mtime_ns": info.st_mtime_ns}


def dump_sums(source: dict[str, int], usage: Iterable[UsageSum]) -> str:
    rows = [
        [
            *_identity(item.record), item.requests, item.cache_misses, item.record.input_tokens,
            item.record.output_tokens, item.record.cache_read_tokens, item.record.cache_write_tokens,
            item.record.cache_write_ttl_buckets or None,
        ]
        for item in usage
    ]
    return json.dumps({"v": SUMS_VERSION, "source": source, "rows": rows}, separators=(",", ":")) + "\n"


def _load_row(raw: Any) -> UsageSum | None:
    row = as_list(raw)
    if row is None or len(row) != _NAMES + _COUNTS + 1:
        return None
    names = [value for value in row[:_NAMES] if isinstance(value, str)]
    counts = [value for value in row[_NAMES:-1] if nonneg_int(value) is not None]
    if len(names) != _NAMES or len(counts) != _COUNTS:
        return None
    buckets: dict[str, int] = {}
    if row[-1] is not None:
        raw_buckets = as_dict(row[-1])
        if not raw_buckets or any(nonneg_int(value) is None for value in raw_buckets.values()):
            return None
        buckets = raw_buckets
    requests, cache_misses, inp, out, cache_read, cache_write = counts
    record = replace(
        _blank(*names), input_tokens=inp, output_tokens=out, cache_read_tokens=cache_read,
        cache_write_tokens=cache_write, cache_write_ttl_buckets=buckets,
    )
    return UsageSum(record, requests, cache_misses)


def load_sums(text: str, source: dict[str, int]) -> list[UsageSum] | None:
    """Return the sums in `text`, or None when they are malformed or not of the day file `source` identifies."""
    try:
        data = as_dict(json.loads(text))
    except ValueError:
        return None
    if data is None or nonneg_int(data.get("v")) != SUMS_VERSION:
        return None
    found = as_dict(data.get("source"))
    if found is None or found != source or any(type(value) is not int for value in found.values()):
        return None
    rows = as_list(data.get("rows"))
    if rows is None:
        return None
    usage: list[UsageSum] = []
    for raw in rows:
        item = _load_row(raw)
        if item is None:
            return None
        usage.append(item)
    return usage
