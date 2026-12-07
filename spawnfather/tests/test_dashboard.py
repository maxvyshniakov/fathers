"""Dashboard row contract (`list --json` and `status --json`): `started`, `group`, and `daemons` (fathers#281)."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any
import unittest
from unittest import mock

from support import FAKE_START, Case, as_entry, proc, table

from spawnfather import browser, dashboard, entry, procs

LATER_START = "Thu Nov 12 10:00:10 2026"
NOW = 1_800_000_000.0


def _base_entry(**overrides: Any) -> entry.Entry:
    data: dict[str, Any] = {
        "v": 1,
        "id": "j000001",
        "label": "demo",
        "argv": ["node", "server.js"],
        "cwd": "/tmp",
        "created": NOW - 60.0,
        "ttl": 3600.0,
        "expires": NOW + 3540.0,
        "keep": "owner",
        "owner": {"kind": "session", "session": "s1"},
        "mode": "detached",
        "state": "running",
        "pid": 200,
        "pgid": 200,
        "start": FAKE_START,
        "seen": "node server.js",
        "group": True,
        "known": [[200, FAKE_START]],
        "known_seen": [[200, FAKE_START, "node server.js"]],
        "supervisor": None,
        "log": None,
    }
    data.update(overrides)
    return as_entry(data)


class DashboardRowTests(Case):
    def test_started_group_and_daemons_by_entry_kind(self) -> None:
        expected_started = procs.started_at(FAKE_START)
        assert expected_started is not None
        here = table(
            proc(200, ppid=1, pgid=200, start=FAKE_START, cmd="node server.js"),
            proc(201, ppid=1, pgid=201, start=FAKE_START, cmd="node adopted-leader.js"),
            proc(202, ppid=1, pgid=50, start=FAKE_START, cmd="node adopted-member.js"),
        )
        own = dashboard.row(_base_entry(id="j000001", pid=200, pgid=200, group=True), here, NOW)
        self.assertEqual(expected_started, own["started"])
        self.assertIsInstance(own["started"], float)
        self.assertIs(True, own["group"])
        self.assertEqual([], own["daemons"])

        adopt_leader = dashboard.row(
            _base_entry(id="j000002", mode="adopted", pid=201, pgid=201, group=True, seen="node adopted-leader.js"),
            here, NOW,
        )
        self.assertEqual(expected_started, adopt_leader["started"])
        self.assertIs(True, adopt_leader["group"])

        adopt_non_leader = dashboard.row(
            _base_entry(id="j000003", mode="adopted", pid=202, pgid=50, group=False, seen="node adopted-member.js"),
            here, NOW,
        )
        self.assertEqual(expected_started, adopt_non_leader["started"])
        self.assertIs(False, adopt_non_leader["group"])

        corrupt_group = dashboard.row(_base_entry(id="j000004", group=1), here, NOW)
        self.assertIs(False, corrupt_group["group"])

        starting = dashboard.row(
            _base_entry(
                id="j000005", state="starting", pid=None, pgid=None, start=None, group=True,
                daemons=[[300, FAKE_START, "agent-browser"]],
            ),
            here, NOW,
        )
        self.assertIsNone(starting["started"])
        self.assertIs(True, starting["group"])
        self.assertEqual([], starting["daemons"])

        resource = dashboard.row(
            _base_entry(
                id="j000006", mode="resource", pid=None, pgid=None, start=FAKE_START, group=True,
                daemons=[[300, FAKE_START, "agent-browser"]],
                resource={"kind": "worktree", "id": "/tmp/wt", "name": "wt"},
            ),
            here, NOW,
        )
        self.assertIsNone(resource["started"])
        self.assertIs(False, resource["group"])
        self.assertEqual([], resource["daemons"])

        bad_start = dashboard.row(_base_entry(id="j000007", start="not-a-timestamp"), here, NOW)
        self.assertIsNone(bad_start["started"])

    def test_live_daemons_verify_pid_start_and_command_and_exclude_dead_or_reused(self) -> None:
        daemon_started = procs.started_at(LATER_START)
        assert daemon_started is not None
        here = table(
            proc(200, ppid=1, pgid=200, start=FAKE_START, cmd="node server.js"),
            proc(300, ppid=1, pgid=300, start=LATER_START, cmd="/opt/bin/agent-browser-darwin-arm64 --session s1"),
            proc(301, ppid=1, pgid=301, start=LATER_START, cmd="python3 reused-same-second.py"),
            # 302 is dead (not in table)
        )
        item = _base_entry(
            daemons=[
                [300, LATER_START, "/opt/bin/agent-browser-darwin-arm64 --session s1"],
                [300, LATER_START, "/opt/bin/agent-browser-darwin-arm64 --session s1"],  # duplicate pid
                [301, LATER_START, "/opt/bin/agent-browser-darwin-arm64 --session s2"],  # same-second cmd changed
                [302, LATER_START, "/opt/bin/agent-browser-darwin-arm64 --session s3"],  # dead
                [True, LATER_START, "agent-browser"],  # bool pid
                [1, LATER_START, "agent-browser"],  # pid <= 1
            ],
        )
        found = dashboard.row(item, here, NOW)
        self.assertEqual([{"pid": 300, "started": daemon_started}], found["daemons"])
        self.assertEqual({"pid", "started"}, set(found["daemons"][0]))
        self.assertEqual(2, found["processes"])

    def test_rows_discovers_pid_backed_browser_daemon_without_lsof_or_store_mutation(self) -> None:
        browser_dir = Path(self.tmp) / "agent-browser"
        browser_dir.mkdir()
        (browser_dir / "check-200.pid").write_text("350\n", encoding="utf-8")
        (browser_dir / "check-200.sock").write_text("", encoding="utf-8")

        item = _base_entry(id="j000010", mode="adopted", pid=200, pgid=200, group=True)
        self.store.save(item)
        before_raw = (self.store.root / "entries" / "j000010.json").read_text(encoding="utf-8")

        here = table(
            proc(200, ppid=1, pgid=200, start=FAKE_START, cmd="node server.js"),
            proc(350, ppid=1, pgid=350, start=LATER_START, cmd="/opt/bin/agent-browser-darwin-arm64"),
            proc(351, ppid=350, pgid=350, start=LATER_START, cmd="/opt/chromium --headless"),
            # Unmatched ppid=1 browser daemon ensures Survey would reach browser.sockets without socket_reader stub.
            proc(352, ppid=1, pgid=352, start=LATER_START, cmd="/opt/bin/agent-browser-darwin-arm64"),
        )
        expected_daemon_started = procs.started_at(LATER_START)
        assert expected_daemon_started is not None

        with mock.patch.dict(os.environ, {"SPAWNFATHER_AGENT_BROWSER": str(browser_dir)}), \
                mock.patch.object(browser, "sockets", side_effect=AssertionError("rows() must not call lsof")), \
                mock.patch.object(procs, "read_or_none", return_value=here):
            listed = dashboard.listing(self.store)
            snap = dashboard.status(self.store)

        self.assertEqual(1, len(listed["entries"]))
        row_list = listed["entries"][0]
        self.assertEqual([{"pid": 350, "started": expected_daemon_started}], row_list["daemons"])
        self.assertEqual(3, row_list["processes"])

        self.assertEqual(1, len(snap["entries"]))
        self.assertEqual(row_list["daemons"], snap["entries"][0]["daemons"])
        self.assertEqual(3, snap["entries"][0]["processes"])

        after_raw = (self.store.root / "entries" / "j000010.json").read_text(encoding="utf-8")
        self.assertEqual(before_raw, after_raw, "listing/status must not mutate store on disk")

    def test_table_none_and_finished_entries_keep_structurally_valid_daemons(self) -> None:
        daemon_started = procs.started_at(LATER_START)
        assert daemon_started is not None
        raw_daemons = [
            [300, LATER_START, "/opt/bin/agent-browser"],
            [300, LATER_START, "/opt/bin/agent-browser"],
            [True, LATER_START, "bad"],
            [1, LATER_START, "bad"],
            [301, "not-a-date", "bad"],
            "not-a-list",
        ]
        active_item = _base_entry(id="j000020", daemons=raw_daemons)
        finished_item = _base_entry(id="j000021", state="exited", daemons=raw_daemons)
        self.store.save(active_item)
        self.store.save(finished_item)

        with mock.patch.object(procs, "read_or_none", return_value=None):
            listed = dashboard.listing(self.store, everything=True)

        by_id = {r["id"]: r for r in listed["entries"]}
        self.assertIsNone(by_id["j000020"]["processes"])
        self.assertEqual([{"pid": 300, "started": daemon_started}], by_id["j000020"]["daemons"])
        self.assertEqual([{"pid": 300, "started": daemon_started}], by_id["j000021"]["daemons"])

        # Finished entry with a live table still emits its stored structurally valid daemons.
        here = table(proc(200, ppid=1, pgid=200, start=FAKE_START, cmd="node server.js"))
        fin_row = dashboard.row(finished_item, here, NOW)
        self.assertEqual([{"pid": 300, "started": daemon_started}], fin_row["daemons"])


if __name__ == "__main__":
    unittest.main()
