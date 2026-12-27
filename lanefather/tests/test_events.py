"""Lanefather's event log against Godfather's shared event schema v1 (`common/eventcheck.py`)."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "common"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import eventcheck

from lanefather import events as lane_events


def _clean_env(**extra: str) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {var for var, _name in lane_events.AGENTS} and key != "GODFATHER_ACTOR"
    }
    env.update(extra)
    return env


class EventSchemaTests(unittest.TestCase):
    def test_process_actor_validates_strictly(self) -> None:
        with mock.patch.dict(os.environ, _clean_env(), clear=True):
            record = lane_events.event(
                "gate.finished",
                {"type": "commit", "id": "abc1234"},
                {"status": "green"},
            )
        self.assertEqual({"type": "process", "pid": os.getpid()}, record["actor"])
        self.assertEqual([], eventcheck.validate(record, strict=True))

    def test_agent_actor_and_via_validate_strictly(self) -> None:
        with mock.patch.dict(
            os.environ,
            _clean_env(CODEX_THREAD_ID="thread-42", GODFATHER_ACTOR="godfather/0.1.0"),
            clear=True,
        ):
            record = lane_events.event(
                "promote.finished",
                {"type": "commit", "id": "abc1234"},
                {"pushed": True},
            )
        self.assertEqual(
            {
                "type": "agent",
                "pid": os.getpid(),
                "name": "codex",
                "session": "thread-42",
                "via": "godfather",
            },
            record["actor"],
        )
        self.assertEqual([], eventcheck.validate(record, strict=True))

    def test_invalid_via_is_ignored(self) -> None:
        with mock.patch.dict(os.environ, _clean_env(GODFATHER_ACTOR="BAD VIA!"), clear=True):
            found = lane_events.actor()
        self.assertEqual({"type": "process", "pid": os.getpid()}, found)

    def test_append_writes_valid_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "events.jsonl"
            with mock.patch.dict(os.environ, _clean_env(), clear=True):
                record = lane_events.event(
                    "sync.finished",
                    {"type": "repo", "id": "fathers"},
                    {"moved": ["dev"]},
                )
                self.assertTrue(lane_events.append(record, target=log))
            self.assertEqual([], eventcheck.validate_file(str(log), strict=True))


if __name__ == "__main__":
    unittest.main()
