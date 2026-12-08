"""The event log (lanefather.events, lanefather.journal): every ledger entry once more as an event in Godfather's
schema, checked in strict mode by the shared validator (common/eventcheck.py)."""
from __future__ import annotations

import fcntl
import json
import os
import pathlib
import shutil
import sys
import tempfile
from typing import Any
import unittest
from unittest import mock

from support import ROOT, LaneCase

sys.path.insert(0, str(ROOT.parent / "common"))
import eventcheck  # pyright: ignore[reportMissingImports]  common/eventcheck.py, the shared validator

from lanefather import config, events, journal


def validate_file(path: pathlib.Path) -> list[str]:
    return eventcheck.validate_file(str(path), strict=True)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]


class EventLogTests(LaneCase):
    def ledger_lines(self) -> list[str]:
        return (self.state / "ledger.log").read_text().splitlines()

    def logged(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.events.read_text().splitlines()]

    def test_a_lane_from_start_to_done_writes_one_valid_event_per_ledger_line(self):
        worktree = self.created("e", "lib/**")
        self.commit(worktree, {"lib/api.txt": "foo\ne\n"})
        self.lane("check", "e")
        self.lane("land", "e", "--force-reason", "test")
        if self.record("e")["status"] != "done":  # land finishes the lane itself unless something holds it
            self.lane("done", "e")
        self.assertEqual(self.record("e")["status"], "done")
        self.assertEqual(validate_file(self.events), [])
        found, ledger = self.logged(), self.ledger_lines()
        self.assertEqual(len(found), len(ledger))
        for event, line in zip(found, ledger, strict=True):
            # The same moment and the same text: the ledger line is the event's time to the second and its message.
            self.assertEqual(line, f"{event['time'][:19]}Z {event['details']['message']}")
            self.assertIn(event["kind"], events.KINDS)
            self.assertEqual((event["source"], event["subject"]["project"]), ("lanefather", "Fixture"))
            self.assertEqual(event["subject"]["state_dir"], str(self.state))
        kinds = [event["kind"] for event in found]
        for kind in ("lane.started", "lane.checked", "lane.landed", "lane.post_merge", "lane.done"):
            self.assertIn(kind, kinds)
        started = found[kinds.index("lane.started")]
        self.assertEqual(started["subject"], {"type": "lane", "id": "e", "ticket": "404", "project": "Fixture",
                                              "state_dir": str(self.state)})
        self.assertEqual(started["details"]["claims"], ["lib/**"])
        self.assertEqual(found[kinds.index("lane.post_merge")]["details"]["status"], "green")
        self.assertEqual(self.events.stat().st_mode & 0o777, 0o600)

    def test_an_override_is_a_warning_and_the_actor_is_the_agent_session(self):
        self.env.update(CLAUDE_CODE_SESSION_ID="4bceaaaf-session", GODFATHER_ACTOR="godfather/0.1.0")
        self.start("o", "lib/**")
        self.lane("land", "o", ok=False)
        self.lane("done", "o", "--force-reason", "parked by hand")
        self.assertEqual(validate_file(self.events), [])
        override = next(event for event in self.logged() if event["kind"] == "override")
        self.assertEqual(override["level"], "warn")
        self.assertEqual(override["details"]["command"], "done")
        self.assertEqual(override["details"]["reason"], "parked by hand")
        self.assertEqual({key: override["actor"][key] for key in ("type", "session", "name", "via")},
                         {"type": "agent", "session": "4bceaaaf-session", "name": "claude-code", "via": "godfather"})

    def test_an_event_that_cannot_be_written_leaves_the_action_and_its_ledger_line(self):
        blocker = self.tmp / "not-a-directory"
        blocker.write_text("")
        self.env["LANEFATHER_EVENTS"] = str(blocker / "events.jsonl")
        self.start("x", "lib/**")
        self.assertEqual(self.record("x")["status"], "planned")
        self.assertIn("start x ticket=404", (self.state / "ledger.log").read_text())


class WriterTests(unittest.TestCase):
    def setUp(self):
        from lanefather import state
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="lanefather-events-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.log = self.tmp / "events.jsonl"
        patched = mock.patch.dict(os.environ, {"LANEFATHER_EVENTS": str(self.log)})
        patched.start()
        self.addCleanup(patched.stop)
        self.store = state.Store(config.Config(project="Writer", state_dir=str(self.tmp / "lanes")))
        (self.tmp / "lanes").mkdir()

    def test_control_characters_and_long_values_are_cleaned_and_the_line_stays_under_16_kib(self):
        journal.ledger("probe \x1b[31mred\x1b[0m", kind="lane.checked", lane="p",
                       details={"output": "x" * 40_000, "deep": {"a": {"b": {"c": {"d": 1}}}}, "nan": float("nan"),
                                "lines": ["y" * 900] * 30},
                       store=self.store)
        self.assertEqual(validate_file(self.log), [])
        line = self.log.read_bytes()
        self.assertLessEqual(len(line), events.MAX_LINE)
        event = json.loads(line)
        self.assertEqual(event["details"]["message"], "probe  [31mred [0m")
        self.assertIsNone(event["details"]["nan"])
        self.assertIsInstance(event["details"]["deep"]["a"]["b"], str)

    def test_line_separators_never_split_an_event(self):
        journal.ledger("one\u2028two\u2029three", kind="queue.updated", subject={"type": "queue", "id": "q"},
                       store=self.store)
        self.assertEqual(len(self.log.read_text().splitlines()), 1)
        self.assertEqual(json.loads(self.log.read_text())["details"]["message"], "one two three")

    def test_a_held_lock_drops_the_event_and_the_ledger_line_stays(self):
        with open(self.tmp / "events.lock", "a") as lock, mock.patch.object(events, "LOCK_WAIT", 0.1):
            fcntl.flock(lock, fcntl.LOCK_EX)
            journal.ledger("start held", kind="lane.started", lane="h", store=self.store)
        self.assertFalse(self.log.exists())
        self.assertIn("start held", (self.tmp / "lanes" / "ledger.log").read_text())

    def test_past_4_mib_the_log_becomes_events_jsonl_1(self):
        with mock.patch.object(events, "ROTATE_AT", 600):
            for number in range(5):
                journal.ledger(f"queued {number}", kind="queue.updated", subject={"type": "queue", "id": "q"},
                               store=self.store)
        rotated = self.tmp / "events.jsonl.1"
        self.assertTrue(rotated.exists())
        self.assertEqual(validate_file(rotated) + validate_file(self.log), [])
        # The previous .1 is replaced: the newest line is always in the log itself.
        self.assertIn("queued 4", self.log.read_text())

    def test_a_project_in_a_temporary_directory_writes_no_machine_event_unless_the_log_is_named(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp / "home")}):
            del os.environ["LANEFATHER_EVENTS"]
            journal.ledger("start t", kind="lane.started", lane="t", store=self.store)
        self.assertFalse((self.tmp / "home" / ".local" / "state" / "lanefather" / "events.jsonl").exists())
        self.assertTrue((self.tmp / "lanes" / "ledger.log").exists())

    def test_the_capabilities_name_the_event_log(self):
        from lanefather import runtime
        block = runtime.dashboard()
        self.assertEqual((block["v"], block["tag"]), (1, "lane"))
        self.assertEqual(block["events"], {"path": str(self.log), "versions": [1]})

    def test_journal_override_appends_the_entry_and_writes_the_warn_ledger_line(self):
        directory = pathlib.Path(tempfile.mkdtemp(prefix="lanefather-override-"))
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        record: dict[str, Any] = {"id": "x"}
        entry = journal.override("land", record, "urgent", ["a", "b"], directory=directory)
        self.assertEqual(record["overrides"], [entry])
        self.assertEqual((entry["reason"], entry["refusals"]), ("urgent", ["a", "b"]))
        journal.override("land", record, "why", ["r"], qualifier="onto dev unreviewed", described="no review",
                         directory=directory)
        journal.override("done", record, "gone", ["c"], audited=False, directory=directory)
        self.assertEqual(len(record["overrides"]), 2)
        lines = [line.split(" ", 1)[1] for line in (directory / "ledger.log").read_text().splitlines()]
        self.assertEqual(lines, ["override land x: urgent (a; b)", "override land x onto dev unreviewed: why (no review)",
                                 "override done x: gone (c)"])

    def test_override_records_backfill_category_only_for_backfill_reasons(self):
        directory = pathlib.Path(tempfile.mkdtemp(prefix="lanefather-backfill-"))
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        record: dict[str, Any] = {"id": "bf1"}
        normal = journal.override("land", record, "urgent hotfix", ["no review"], directory=directory)
        self.assertNotIn("category", normal)
        bf_prefix = journal.override("land", record, "backfill: already in main", ["no review"], directory=directory)
        self.assertEqual(bf_prefix.get("category"), "backfill")
        bf_legacy = journal.override(
            "land", record, "Historical landed lane already shipped in origin/main", ["no review"], directory=directory
        )
        self.assertEqual(bf_legacy.get("category"), "backfill")
        bf_legacy_finished = journal.override(
            "land",
            record,
            "Historical finished landed lane already merged in origin/dev (abc123)",
            ["no review"],
            directory=directory,
        )
        self.assertEqual(bf_legacy_finished.get("category"), "backfill")
        # Non-string reasons are never coerced.
        self.assertIsNone(journal.override_category(None))
        self.assertIsNone(journal.override_category(123))
        self.assertIsNone(journal.override_category(["backfill:"]))

        # Verify event log details carry category only on backfill overrides.
        ev_rows = [json.loads(line) for line in self.log.read_text().splitlines() if line.strip()]
        override_events = [e for e in ev_rows if e.get("kind") == "override"]
        self.assertEqual(len(override_events), 4)
        self.assertNotIn("category", override_events[0]["details"])
        self.assertEqual(override_events[1]["details"].get("category"), "backfill")
        self.assertEqual(override_events[2]["details"].get("category"), "backfill")
        self.assertEqual(override_events[3]["details"].get("category"), "backfill")

    def test_claims_clear_caches_resets_all_five_caches(self):
        from lanefather import claims

        claims.expand_braces("a/{b,c}.py")
        claims.segments_overlap(("a",), ("a",))
        claims.paths_overlap(("a", "**"), ("a", "b"))
        claims._head_kinds[("/tmp/fake", "a")] = "blob"  # pyright: ignore[reportPrivateUsage]
        claims._merge_attrs[("/tmp/fake", "a")] = "union"  # pyright: ignore[reportPrivateUsage]
        self.assertGreater(claims.expand_braces.cache_info().currsize, 0)
        self.assertGreater(claims.segments_overlap.cache_info().currsize, 0)
        self.assertGreater(claims.paths_overlap.cache_info().currsize, 0)
        self.assertTrue(claims._head_kinds)  # pyright: ignore[reportPrivateUsage]
        self.assertTrue(claims._merge_attrs)  # pyright: ignore[reportPrivateUsage]

        claims.clear_caches()
        self.assertEqual(claims.expand_braces.cache_info().currsize, 0)
        self.assertEqual(claims.segments_overlap.cache_info().currsize, 0)
        self.assertEqual(claims.paths_overlap.cache_info().currsize, 0)
        self.assertEqual(claims._head_kinds, {})  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(claims._merge_attrs, {})  # pyright: ignore[reportPrivateUsage]


if __name__ == "__main__":
    unittest.main()
