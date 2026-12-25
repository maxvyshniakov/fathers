"""`status` reads per-day sums and shows what a full read of the rollups shows (fathers#324)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any
import unittest
from unittest import mock

from tokenfather.attribution import LaneIndex, LaneMeta
from tokenfather.pricing import PriceWeights, PricingTable
from tokenfather.report import build_status
from tokenfather.schema import RequestRecord
from tokenfather.store import RollupStore
from tokenfather.usage import sum_usage

TODAY = "2026-12-20"
CLOSED = "2026-12-18"
OLDEST = "2026-12-17"

PRICING = PricingTable(default=PriceWeights(), by_model={}, source="test")


def _lane(lane_id: str, *sessions: str, project: str = "proj") -> LaneMeta:
    return LaneMeta(
        lane_id=lane_id, project=project, status="active", worktree="",
        agents=tuple({"session_id": s} for s in sessions),
    )


def _record(request_id: str, day: str = CLOSED, **fields: Any) -> RequestRecord:
    base: dict[str, Any] = {
        "provider": "claude-code", "request_id": request_id, "time": f"{day}T10:00:00Z", "day": day, "host": "h",
        "project": "", "session_id": "s-none", "agent_id": "", "agent_role": "main", "agent_type": "main",
        "transcript_path": "", "model": "model-a", "effort": "high", "input_tokens": 100, "output_tokens": 10,
        "cache_read_tokens": 1_000, "cache_write_tokens": 0,
    }
    return RequestRecord(**{**base, **fields})


def _full_read(store: RollupStore, index: LaneIndex, pricing: PricingTable = PRICING) -> dict[str, Any]:
    """The status numbers computed request by request, without sums."""
    rows = store.read_records(lane_index=index)
    lanes: dict[tuple[str, str], list[float]] = {}
    today = [0.0] * 6
    for rec in rows:
        parts = pricing.weighted_components(rec)
        if rec.day == TODAY:
            values = (1, parts["total"], rec.input_tokens, rec.output_tokens, parts["cache_read"], rec.cache_miss)
            today = [a + b for a, b in zip(today, values, strict=True)]
        if rec.lane_id:
            meta = index.get_lane(rec.lane_id, rec.lane_project)
            key = (rec.lane_project or (meta.project if meta else ""), rec.lane_id)
            values = (1, parts["total"], rec.output_tokens, rec.cache_miss)
            lanes[key] = [a + b for a, b in zip(lanes.get(key, [0.0] * 4), values, strict=True)]
    return {
        "v": 1,
        "today": {
            "day": TODAY, "requests": today[0], "weighted_units": round(today[1], 2), "input_tokens": today[2],
            "output_tokens": today[3], "cache_read_pct": round(today[4] / today[1] * 100, 2) if today[1] else 0.0,
            "cache_misses": today[5],
        },
        "lanes": [
            {"project": project, "lane_id": lane_id, "requests": row[0], "weighted_units": round(row[1], 2),
             "output_tokens": row[2], "cache_misses": row[3]}
            for (project, lane_id), row in sorted(lanes.items())
        ],
    }


class StatusDaySumsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="tokenfather-sums-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.store = RollupStore(self.tmp / "state", events_log=self.tmp / "events.jsonl")
        self.index = LaneIndex([_lane("one", "s-one"), _lane("two", "s-two")])
        self._write_day(OLDEST, [
            _record("o1", OLDEST, lane_id="one", lane_project="proj", output_tokens=7),
            _record("o2", OLDEST, lane_id="gone", lane_project="", cache_miss=True),
        ])
        self._write_day(CLOSED, [
            _record("c1", session_id="s-one", lane_id="one", lane_project="proj", cache_write_tokens=400),
            _record("c2", session_id="s-one", lane_id="one", lane_project="proj", cache_write_tokens=400,
                    cache_write_ttl_buckets={"short": 300, "long": 90, "other": 10}, cache_miss=True),
            # Both buckets present but zero: the plain write tokens are then not charged.
            _record("c3", session_id="s-one", lane_id="one", lane_project="proj", cache_write_tokens=400,
                    cache_write_ttl_buckets={"short": 0, "long": 0}),
            _record("c4", session_id="s-one", agent_role="subagent", lane_id="one", lane_project="proj",
                    cache_write_tokens=400, model="model-b"),
            _record("c5", session_id="s-late", output_tokens=55),
            _record("c6", session_id="s-late", lane_id="coordinator", lane_project="proj", output_tokens=66),
            _record("c7", session_id="s-two", output_tokens=77),
        ])
        self._write_day(TODAY, [
            _record("t1", TODAY, session_id="s-one", lane_id="one", lane_project="proj", cache_miss=True),
            _record("t2", TODAY),
        ])

    def _write_day(self, day: str, records: list[RequestRecord]) -> None:
        """Replace a day file the way any Tokenfather version does: a new file renamed over the old one."""
        self.store.daily_dir.mkdir(parents=True, exist_ok=True)
        target = self._day(day)
        pending = target.with_suffix(".tmp")
        pending.write_text("".join(json.dumps(r.to_dict()) + "\n" for r in records), encoding="utf-8")
        os.replace(pending, target)

    def _day(self, day: str) -> Path:
        return self.store.daily_dir / f"{day}.jsonl"

    def _sums(self, day: str) -> Path:
        return self.store.sums_dir / f"{day}.json"

    def _collect(self) -> None:
        self.store.collect(home=self.tmp / "home", adapters=[], lane_dirs=[])

    def _status(self, index: LaneIndex | None = None, pricing: PricingTable = PRICING) -> dict[str, Any]:
        index = index or self.index
        return build_status(self.store.read_usage(lane_index=index), pricing, lane_index=index, today=TODAY)

    def _days_read(self) -> list[str]:
        """The day files `status` opens."""
        opened: list[str] = []
        real = self.store.read_day_text

        def spy(path: Path) -> Any:
            opened.append(path.stem)
            return real(path)

        with mock.patch.object(self.store, "read_day_text", spy):
            self._status()
        return opened

    def test_fresh_sums_equal_a_full_read_without_opening_a_day_file(self) -> None:
        full = _full_read(self.store, self.index)
        self.assertEqual(["coordinator", "gone", "one", "two"], sorted(r["lane_id"] for r in full["lanes"]))
        self.assertEqual(full, self._status())
        self.assertEqual([OLDEST, CLOSED, TODAY], self._days_read())

        self._collect()

        self.assertEqual(full, self._status())
        self.assertEqual([], self._days_read())
        # Whatever else might open a day file finds no rows in it: junk behind an unchanged inode, size and time.
        for day_path in self.store.daily_dir.iterdir():
            info = day_path.stat()
            day_path.write_bytes(b"x" * info.st_size)
            os.utime(day_path, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertEqual(full, self._status())

    def test_a_lane_recorded_after_the_day_closed_gains_its_rows(self) -> None:
        self._collect()
        later = LaneIndex([_lane("one", "s-one"), _lane("two", "s-two"), _lane("late", "s-late"),
                           _lane("gone", project="elsewhere")])
        snapshot = self._status(later)
        self.assertEqual(_full_read(self.store, later), snapshot)
        rows = {(r["project"], r["lane_id"]): r for r in snapshot["lanes"]}
        self.assertEqual(121, rows[("proj", "late")]["output_tokens"])
        self.assertEqual(1, rows[("elsewhere", "gone")]["cache_misses"])
        self.assertNotIn(("proj", "coordinator"), rows)

    def test_changed_prices_apply_to_closed_days(self) -> None:
        self._collect()
        before = self._status()
        dearer = PricingTable(
            default=PriceWeights(),
            by_model={"model-a": PriceWeights(input=3.0, output=7.0, cache_read=0.5, cache_write_short=4.0,
                                              cache_write_long=9.0, cache_write_default=2.0, tier_multiplier=2.0)},
            source="test",
        )
        after = self._status(pricing=dearer)
        self.assertNotEqual(before["lanes"], after["lanes"])
        self.assertEqual(_full_read(self.store, self.index, dearer), after)

    def test_a_day_file_changed_by_any_version_is_read_again_until_the_next_collect(self) -> None:
        self._collect()
        # Same size as before, as an older Tokenfather that writes no sums could leave it.
        size = self._day(OLDEST).stat().st_size
        self._write_day(OLDEST, [
            _record("o1", OLDEST, lane_id="one", lane_project="proj", output_tokens=9),
            _record("o2", OLDEST, lane_id="gone", lane_project="", cache_miss=True),
        ])
        self.assertEqual(size, self._day(OLDEST).stat().st_size)

        self.assertEqual([OLDEST], self._days_read())
        self.assertEqual(_full_read(self.store, self.index), self._status())
        self._collect()
        self.assertEqual([], self._days_read())
        self.assertEqual(_full_read(self.store, self.index), self._status())

    def test_collect_sums_late_rows_and_a_rebuild(self) -> None:
        transcript = self.tmp / "home" / ".claude" / "projects" / "-p" / "s-one.jsonl"
        transcript.parent.mkdir(parents=True)

        def line(message_id: str, output: int) -> str:
            return json.dumps({
                "type": "assistant", "sessionId": "s-one", "cwd": "/p", "timestamp": f"{CLOSED}T12:00:00.000Z",
                "message": {"id": message_id, "model": "model-a",
                            "usage": {"input_tokens": 1, "output_tokens": output}, "content": []},
            }) + "\n"

        self._collect()
        requests = sum(r["requests"] for r in self._status()["lanes"])
        for rebuild, text in ((False, line("late", 500)), (True, line("late", 500) + line("later", 600))):
            transcript.write_text(text, encoding="utf-8")
            self.store.collect(home=self.tmp / "home", lane_dirs=[], rebuild=rebuild)
            self.assertEqual([], self._days_read())
            snapshot = self._status()
            self.assertEqual(_full_read(self.store, self.index), snapshot)
            requests += 1
            self.assertEqual(requests, sum(r["requests"] for r in snapshot["lanes"]))

    def test_missing_or_corrupt_sums_fall_back_to_the_day_file(self) -> None:
        self._collect()
        path = self._sums(CLOSED)
        good = json.loads(path.read_text(encoding="utf-8"))
        full = _full_read(self.store, self.index)

        def broken(**change: Any) -> str:
            return json.dumps({**good, **change})

        row = good["rows"][0]
        cases = {
            "empty": "",
            "truncated": path.read_text(encoding="utf-8")[:-20],
            "not an object": "[]",
            "newer version": broken(v=2),
            "boolean version": broken(v=True),
            "no source": broken(source=None),
            "float size": broken(source={**good["source"], "size": float(good["source"]["size"])}),
            "rows not a list": broken(rows={}),
            "short row": broken(rows=[row[:-1]]),
            "row not a list": broken(rows=["x"]),
            "number for a name": broken(rows=[[1, *row[1:]]]),
            "boolean count": broken(rows=[[*row[:9], True, *row[10:]]]),
            "negative count": broken(rows=[[*row[:9], -1, *row[10:]]]),
            "text bucket": broken(rows=[[*row[:-1], {"short": "5"}]]),
        }
        for name, text in cases.items():
            with self.subTest(name):
                path.write_text(text, encoding="utf-8")
                self.assertEqual([CLOSED], self._days_read())
                self.assertEqual(full, self._status())
        path.unlink()
        self.assertEqual([CLOSED], self._days_read())
        self.assertEqual(full, self._status())
        self._collect()
        self.assertEqual([], self._days_read())

    def test_collect_sums_history_once(self) -> None:
        self._collect()
        self.assertEqual(0o600, self._sums(CLOSED).stat().st_mode & 0o777)
        with mock.patch.object(self.store, "read_day_text", side_effect=AssertionError("closed day read again")):
            self._collect()

    def test_an_unwritable_sums_directory_does_not_fail_collect(self) -> None:
        self.store.sums_dir.write_text("in the way", encoding="utf-8")
        self._collect()
        self.assertEqual(_full_read(self.store, self.index), self._status())

    def test_rows_with_a_known_lane_share_a_sum_across_sessions(self) -> None:
        settled = [_record(f"r{i}", session_id=f"s{i}", lane_id="one", lane_project="proj") for i in range(5)]
        self.assertEqual([5], [u.requests for u in sum_usage(settled)])
        open_rows = [_record(f"r{i}", session_id=f"s{i}") for i in range(5)]
        self.assertEqual(5, len(sum_usage(open_rows)))


if __name__ == "__main__":
    unittest.main()
