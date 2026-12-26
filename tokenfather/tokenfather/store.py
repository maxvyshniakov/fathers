"""Incremental daily rollup store under ~/.local/state/tokenfather/."""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
from typing import Any

from fathers_common.atomic import atomic_write

from . import events
from .adapters import ProviderAdapter, default_adapters
from .adapters.t3 import load_t3_lane_context
from .attribution import COORDINATOR_LANE_ID, LaneIndex, discover_lane_dirs, load_lanes
from .pricing import policy_for_provider
from .schema import (
    ProviderCachePolicy,
    RequestRecord,
    as_dict,
    as_list,
    classify_unknown_cache_miss,
    host_name,
    nonneg_int,
    valid_daily_row,
)
from .usage import UsageSum, day_file_id, dump_sums, load_sums, sum_usage


def default_state_dir() -> Path:
    configured = os.environ.get("TOKENFATHER_STATE", "").strip()
    if configured:
        return Path(os.path.expanduser(configured))
    return Path.home() / ".local" / "state" / "tokenfather"


@dataclass
class CollectSummary:
    files_scanned: int
    files_updated: int
    new_requests: int
    days_updated: list[str]
    by_provider: dict[str, int]


def _should_replace_daily_row(prev: dict[str, Any], rec: RequestRecord) -> bool:
    prev_out = nonneg_int(prev.get("output_tokens")) or 0
    prev_tools = as_list(prev.get("tools")) or []
    prev_streaks = nonneg_int(prev.get("failed_command_streaks")) or 0
    return (
        rec.output_tokens > prev_out
        or len(rec.tools) > len(prev_tools)
        or rec.failed_command_streaks > prev_streaks
    )


def _daily_records(text: str) -> Iterator[RequestRecord]:
    """The valid rows of one `daily/*.jsonl` file."""
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            obj = as_dict(json.loads(stripped))
        except ValueError:
            continue
        if obj is None or valid_daily_row(obj) is None:
            continue
        yield RequestRecord.from_dict(obj)


class RollupStore:
    """Manages cursors.json, daily/YYYY-MM-DD.jsonl and sums/YYYY-MM-DD.json under the tokenfather state directory."""

    def __init__(self, state_dir: Path | None = None, *, events_log: Path | None = None):
        self.state_dir = (state_dir or default_state_dir()).expanduser()
        self.daily_dir = self.state_dir / "daily"
        self.sums_dir = self.state_dir / "sums"
        self.cursors_path = self.state_dir / "cursors.json"
        self.events_log = events_log

    def load_cursors(self) -> dict[str, dict[str, Any]]:
        if not self.cursors_path.is_file():
            return {}
        try:
            data = as_dict(json.loads(self.cursors_path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return {}
        if data is None:
            return {}
        raw_files = as_dict(data.get("files"))
        if raw_files is None:
            return {}
        result: dict[str, dict[str, Any]] = {}
        for k, v in raw_files.items():
            if not k:
                continue
            entry = as_dict(v)
            if entry is None:
                continue
            cleaned = dict(entry)
            if "inode" in cleaned:
                cleaned["inode"] = nonneg_int(cleaned["inode"])
            if "offset" in cleaned:
                offset = nonneg_int(cleaned["offset"])
                cleaned["offset"] = offset if offset is not None else 0
            if "size" in cleaned:
                size = nonneg_int(cleaned["size"])
                cleaned["size"] = size if size is not None else 0
            result[k] = cleaned
        return result

    def save_cursors(self, cursors: dict[str, dict[str, Any]]) -> None:
        payload = {"v": 1, "files": cursors}
        atomic_write(self.cursors_path, json.dumps(payload, indent=2, sort_keys=True) + "\n", mode=0o600)

    def _read_new_lines(self, path: Path, cursor: dict[str, Any]) -> tuple[list[str], int, int, int, bool]:
        st = path.stat()
        inode = int(st.st_ino)
        size = int(st.st_size)
        prev_inode = nonneg_int(cursor.get("inode"))
        raw_offset = nonneg_int(cursor.get("offset"))
        prev_offset = raw_offset if raw_offset is not None else 0
        reset = False
        if prev_inode is None or prev_inode != inode or size < prev_offset:
            # File was replaced, truncated, or had an invalid cursor: re-read from start.
            prev_offset = 0
            reset = bool(cursor)
        if size == prev_offset:
            return [], inode, size, prev_offset, reset
        with open(path, "rb") as handle:
            handle.seek(prev_offset)
            chunk = handle.read()
        # Only advance offset through the last complete newline so a partially written line is retried next time.
        last_nl = chunk.rfind(b"\n")
        if last_nl == -1:
            return [], inode, size, prev_offset, reset
        complete = chunk[: last_nl + 1]
        new_offset = prev_offset + len(complete)
        lines = complete.decode("utf-8", errors="replace").splitlines()
        return lines, inode, size, new_offset, reset

    def _append_daily(self, records: list[RequestRecord]) -> list[str]:
        if not records:
            return []
        self.daily_dir.mkdir(parents=True, exist_ok=True)
        by_day: dict[str, list[RequestRecord]] = {}
        for rec in records:
            by_day.setdefault(rec.day, []).append(rec)
        updated_days: list[str] = []
        for day, day_records in sorted(by_day.items()):
            day_path = self.daily_dir / f"{day}.jsonl"
            existing_keys: set[tuple[str, str]] = set()
            key_to_idx: dict[tuple[str, str], int] = {}
            rows: list[dict[str, Any]] = []
            if day_path.is_file():
                with open(day_path, encoding="utf-8", errors="replace") as handle:
                    for raw_line in handle:
                        stripped = raw_line.strip()
                        if not stripped:
                            continue
                        try:
                            obj = as_dict(json.loads(stripped))
                        except ValueError:
                            continue
                        if obj is None:
                            continue
                        identity = valid_daily_row(obj)
                        if identity is None:
                            continue
                        k = (identity[0], identity[1])
                        if k not in existing_keys:
                            existing_keys.add(k)
                            key_to_idx[k] = len(rows)
                            rows.append(obj)
            changed = False
            for rec in day_records:
                k = (rec.provider, rec.request_id)
                if k not in existing_keys:
                    existing_keys.add(k)
                    key_to_idx[k] = len(rows)
                    rows.append(rec.to_dict())
                    changed = True
                else:
                    idx = key_to_idx[k]
                    if _should_replace_daily_row(rows[idx], rec):
                        rows[idx] = rec.to_dict()
                        changed = True
            if not changed:
                continue
            payload = "".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in rows)
            atomic_write(day_path, payload, mode=0o600)
            updated_days.append(day)
        return updated_days

    def _rewrite_daily(self, records: list[RequestRecord]) -> list[str]:
        """Atomically rewrite daily/*.jsonl for rebuilt days while preserving deleted-transcript history."""
        self.daily_dir.mkdir(parents=True, exist_ok=True)
        by_day: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}
        for rec in records:
            day_map = by_day.setdefault(rec.day, {})
            key = (rec.provider, rec.request_id)
            prev = day_map.get(key)
            if prev is None or _should_replace_daily_row(prev, rec):
                day_map[key] = rec.to_dict()

        updated_days: list[str] = []
        for day, day_map in sorted(by_day.items()):
            day_path = self.daily_dir / f"{day}.jsonl"
            # Preserve rows on this day whose source transcripts no longer exist on disk.
            if day_path.is_file():
                with open(day_path, encoding="utf-8", errors="replace") as handle:
                    for raw_line in handle:
                        stripped = raw_line.strip()
                        if not stripped:
                            continue
                        try:
                            obj = as_dict(json.loads(stripped))
                        except ValueError:
                            continue
                        if obj is None:
                            continue
                        identity = valid_daily_row(obj)
                        if identity is None:
                            continue
                        key = (identity[0], identity[1])
                        if key in day_map:
                            continue
                        tp = obj.get("transcript_path")
                        if not isinstance(tp, str) or not tp or not Path(tp).exists():
                            day_map[key] = obj

            def _row_sort_key(row: dict[str, Any]) -> tuple[str, str, str]:
                t = row.get("time")
                p = row.get("provider")
                r = row.get("request_id")
                return (
                    t if isinstance(t, str) else "",
                    p if isinstance(p, str) else "",
                    r if isinstance(r, str) else "",
                )

            ordered = sorted(day_map.values(), key=_row_sort_key)
            payload = "".join(
                json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
                for row in ordered
            )
            atomic_write(day_path, payload, mode=0o600)
            updated_days.append(day)

        return updated_days

    def collect(
        self,
        *,
        home: Path | None = None,
        adapters: list[ProviderAdapter] | None = None,
        lane_dirs: list[Path] | None = None,
        rebuild: bool = False,
        models_path: Path | None = None,
    ) -> CollectSummary:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        lock_path = self.state_dir / "collect.lock"
        with open(lock_path, "a+", encoding="utf-8") as lock_handle:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            try:
                root_home = (home or Path.home()).expanduser()
                active_adapters = adapters if adapters is not None else default_adapters(models_path=models_path)
                cursors: dict[str, dict[str, Any]] = {} if rebuild else self.load_cursors()
                host = host_name()

                discovered_lane_dirs = discover_lane_dirs(root_home, lane_dirs)
                t3_context = load_t3_lane_context(root_home)
                lane_index = LaneIndex(
                    load_lanes(discovered_lane_dirs),
                    session_aliases=t3_context.session_aliases,
                    coordinator_sessions=t3_context.coordinator_sessions,
                    session_parents=t3_context.session_parents,
                    session_worktrees=t3_context.session_worktrees,
                )

                files_scanned = 0
                files_updated = 0
                all_new: list[RequestRecord] = []
                by_provider: dict[str, int] = {}

                for adapter in active_adapters:
                    for path in adapter.discover(root_home):
                        files_scanned += 1
                        key = str(path)
                        cursor = cursors.get(key, {})
                        try:
                            lines, inode, size, new_offset, reset = self._read_new_lines(path, cursor)
                        except OSError:
                            continue
                        if reset:
                            cursor = {}
                        if not lines:
                            if reset:
                                cursor["inode"] = inode
                                cursor["size"] = size
                                cursor["offset"] = new_offset
                                cursor["provider"] = adapter.name
                                cursors[key] = cursor
                            continue
                        files_updated += 1
                        new_records = adapter.parse_lines(path, lines, cursor, host)
                        cursor["inode"] = inode
                        cursor["size"] = size
                        cursor["offset"] = new_offset
                        cursor["provider"] = adapter.name
                        cursors[key] = cursor
                        if new_records:
                            lane_index.attribute(new_records)
                            all_new.extend(new_records)
                            by_provider[adapter.name] = by_provider.get(adapter.name, 0) + len(new_records)

                days_updated = self._rewrite_daily(all_new) if rebuild else self._append_daily(all_new)
                self.save_cursors(cursors)
                self._refresh_sums()

                summary = CollectSummary(
                    files_scanned=files_scanned,
                    files_updated=files_updated,
                    new_requests=len(all_new),
                    days_updated=days_updated,
                    by_provider=by_provider,
                )
                if not rebuild:
                    self._emit_event(summary, all_new)
                return summary
            finally:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)

    def _emit_event(self, summary: CollectSummary, new_records: list[RequestRecord]) -> None:
        if summary.new_requests == 0:
            return
        if self.events_log is None and events.temporary(self.state_dir) and not os.environ.get("TOKENFATHER_EVENTS"):
            return
        total_in = sum(r.input_tokens for r in new_records)
        total_out = sum(r.output_tokens for r in new_records)
        total_cread = sum(r.cache_read_tokens for r in new_records)
        total_cwrite = sum(r.cache_write_tokens for r in new_records)
        ev = events.event(
            "usage.collected",
            {"type": "rollup", "id": summary.days_updated[-1] if summary.days_updated else "none"},
            {
                "message": f"collected {summary.new_requests} requests across {summary.files_updated} files",
                "requests": summary.new_requests,
                "files_updated": summary.files_updated,
                "days": summary.days_updated,
                "by_provider": summary.by_provider,
                "input_tokens": total_in,
                "output_tokens": total_out,
                "cache_read_tokens": total_cread,
                "cache_write_tokens": total_cwrite,
            },
        )
        events.append(ev, log=self.events_log)

    def read_day_text(self, path: Path) -> tuple[dict[str, int], str]:
        """Read one day file with the identity of exactly the content read."""
        with open(path, encoding="utf-8", errors="replace") as handle:
            return day_file_id(os.fstat(handle.fileno())), handle.read()

    def _fresh_sums(self, day_path: Path) -> list[UsageSum] | None:
        """The day's stored sums, or None when they are missing, corrupt or older than the day file."""
        try:
            source = day_file_id(os.stat(day_path))
            text = (self.sums_dir / f"{day_path.stem}.json").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        return load_sums(text, source)

    def _refresh_sums(self) -> None:
        """Write the sums of each day whose file changed since they were written, or that has none yet."""
        for day_path in sorted(self.daily_dir.glob("*.jsonl")):
            if self._fresh_sums(day_path) is not None:
                continue
            try:
                source, text = self.read_day_text(day_path)
                payload = dump_sums(source, sum_usage(_daily_records(text)))
                atomic_write(self.sums_dir / f"{day_path.stem}.json", payload, mode=0o600)
            except OSError:
                # Sums only save time: the rollup is already saved, and `status` reads this day in full.
                continue

    def read_usage(self, *, lane_index: LaneIndex | None = None) -> list[UsageSum]:
        """Read all usage as sums with today's lane attribution, opening only day files without fresh sums."""
        usage: list[UsageSum] = []
        for day_path in sorted(self.daily_dir.glob("*.jsonl")):
            day_usage = self._fresh_sums(day_path)
            if day_usage is None:
                try:
                    _source, text = self.read_day_text(day_path)
                except OSError:
                    continue
                day_usage = sum_usage(_daily_records(text))
            usage.extend(day_usage)
        if lane_index is not None:
            for item in usage:
                rec = item.record
                if rec.lane_id in ("", COORDINATOR_LANE_ID):
                    lane_index.rebind(rec)
                elif not rec.lane_project:
                    # Only a lane without a project is looked up again, so only it needs its fallback known.
                    lane_index.hydrate_fallback(rec)
        return usage

    def read_records(
        self,
        *,
        since: str | None = None,
        until: str | None = None,
        project: str | None = None,
        lane_index: LaneIndex | None = None,
        cache_policies: dict[str, ProviderCachePolicy] | None = None,
    ) -> list[RequestRecord]:
        """Read normalized RequestRecords from daily/*.jsonl, filtering by time range and project."""
        if not self.daily_dir.is_dir():
            return []
        from .schema import parse_timestamp

        since_dt = parse_timestamp(since) if since is not None else None
        if since is not None and since_dt is None:
            raise ValueError(f"invalid --since timestamp: {since!r}")
        until_dt = parse_timestamp(until) if until is not None else None
        if until is not None and until_dt is None:
            raise ValueError(f"invalid --until timestamp: {until!r}")
        # If --until is a bare date YYYY-MM-DD, treat it as exclusive end of that date (midnight UTC).
        records: list[RequestRecord] = []
        for path in sorted(self.daily_dir.glob("*.jsonl")):
            day = path.stem
            if since_dt and day < since_dt.strftime("%Y-%m-%d"):
                continue
            if until_dt and day > until_dt.strftime("%Y-%m-%d"):
                continue
            try:
                _source, text = self.read_day_text(path)
            except OSError:
                continue
            for rec in _daily_records(text):
                rec_dt = parse_timestamp(rec.time)
                if since_dt and rec_dt and rec_dt < since_dt:
                    continue
                if until_dt and rec_dt and rec_dt >= until_dt:
                    continue
                if lane_index is not None:
                    if rec.lane_id in ("", COORDINATOR_LANE_ID):
                        inferred_role = lane_index.rebind(rec)
                        if inferred_role and not rec.task_role:
                            rec.task_role = inferred_role
                    elif rec.lane_id:
                        lane_index.hydrate_fallback(rec)
                        if not rec.task_role:
                            inferred_role = lane_index.infer_role(rec)
                            if inferred_role:
                                rec.task_role = inferred_role
                if rec.cache_miss and rec.cache_miss_reason in ("", "unknown") and rec.gap_seconds is not None:
                    rec.cache_miss_reason = classify_unknown_cache_miss(
                        rec,
                        policy_for_provider(rec.provider, cache_policies),
                    )
                if project:
                    needle = project.lower()
                    haystack = f"{rec.project} {rec.lane_project}".lower()
                    if needle not in haystack:
                        continue
                records.append(rec)
        return records
