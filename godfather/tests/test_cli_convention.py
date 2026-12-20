"""Godfather's command line against the CLI convention (docs/cli.md, common/cliconvention.py; fathers#118).

EXPECTED lists the cases that fail today, each with its ticket: none since fathers#154.
"""
from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "common"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import cliconvention  # common/cliconvention.py
from cliconvention import Command

from godfather import app as godfather_app

PACKAGE = Path(__file__).resolve().parents[1]

HOST = "test-host"

# `events` runs against a minimal fixture log (prepare()), so `--json` (JSON Lines) and `--source=slotfather` are
# checked on real events rather than empty output.
TOOL = cliconvention.Tool("godfather", (sys.executable, str(PACKAGE / "godfather")),
                          (Command("events", json=(), jsonl=True, option=("--source", "slotfather")),),
                          main=godfather_app.main)
EXPECTED: dict[str, str] = {}


def _write_fixture(root: Path) -> None:
    (root / "host.json").write_text(json.dumps({"host": HOST}))
    for name, tag, kind, ident in (("slotfather", "slot", "lease.granted", "r1"),
                                   ("lanefather", "lane", "lane.checked", "l1")):
        folder = root / name
        folder.mkdir()
        caps: dict[str, object] = {
            "v": 1, "tool": name, "version": "0.9.0",
            "dashboard": {
                "v": 1, "tag": tag,
                "snapshot": {"argv": ["status", "--json"], "versions": [1]},
                "events": {"path": f"/fixture/{name}/events.jsonl", "versions": [1]},
            },
        }
        (folder / "replies.json").write_text(json.dumps({"capabilities --json": {"code": 0, "json": caps}}))
        event: dict[str, object] = {
            "v": 1, "time": "2026-11-12T02:24:10.000Z", "host": HOST, "source": name,
            "kind": kind, "subject": {"type": "thing", "id": ident}, "actor": {"type": "tool"}, "details": {},
        }
        (folder / "events.jsonl").write_text(json.dumps(event) + "\n")


class CLIConvention(cliconvention.conformance(TOOL, expected=EXPECTED)):
    def prepare(self, tool: cliconvention.Tool) -> cliconvention.Tool:
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        fixtures = root / "fixtures"
        fixtures.mkdir()
        _write_fixture(fixtures)
        environment = dict(os.environ, XDG_CONFIG_HOME=str(root), XDG_STATE_HOME=str(root),
                           GODFATHER_FIXTURES=str(fixtures), NO_COLOR="1", PATH=str(root))
        return dataclasses.replace(tool, env=environment, cwd=str(root))

    def test_help_lists_only_supported_pages(self) -> None:
        self.assertIn("overview, spawns", godfather_app.USAGE)
        self.assertNotIn("lanes", godfather_app.USAGE)


if __name__ == "__main__":
    unittest.main()
