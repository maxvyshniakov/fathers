"""The live view in a PTY (#15 batch), moved from Slotfather's LiveTests and VersionTests, against the fake
Slotfather: details load in the background while the selection moves at once, Tab focuses the details and arrows
scroll them, EVENTS counts what arrives while scrolled, a resize redraws, and a newer install shows ↻ in the footer."""
from __future__ import annotations

import contextlib
import fcntl
import importlib.util
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import unittest
from pathlib import Path
from typing import Any

from helpers import ROOT
import terminal
from terminal import ENTRY, PLAIN, LiveCase, event, item


class LiveTests(LiveCase):
    def test_moving_is_instant_and_ends_on_the_right_row_and_details(self) -> None:
        gates = self.fake.root / "gates"
        gates.mkdir()
        show_calls = self.fake.root / "lanefather-show.log"
        # Lightweight fake lanefather advertising `show` v1; a FIFO under `gates/<lane>` deterministically holds
        # `load_details` open until the test releases it, with no fixed sleeps or timing assertions.
        fake_lane = self.fake.bin / "lanefather"
        fake_lane.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "capabilities" ]; then\n'
            '  printf \'%s\\n\' \'{"v":1,"tool":"lanefather","version":"0.9.0",'
            '"dashboard":{"v":1,"tag":"lane","show":{"versions":[1]}}}\'\n'
            "  exit 0\n"
            "fi\n"
            'if [ "$1" != "show" ]; then\n'
            "  exit 2\n"
            "fi\n"
            'lane="$2"\n'
            f'printf \'%s\\n\' "$lane" >> "{show_calls}"\n'
            f'if [ -p "{gates}/$lane" ]; then\n'
            f'  cat "{gates}/$lane" >/dev/null\n'
            "fi\n"
            'printf \'{"version":1,"id":"%s","project":"demo","status":"active"}\\n\' "$lane"\n'
        )
        fake_lane.chmod(0o755)

        def calls() -> list[str]:
            return show_calls.read_text().splitlines() if show_calls.exists() else []

        self.queue(holders=[
            item(f"row{n}", 100 + n, context={"lane": f"lane{n}", "lanefather.state": "/fake/state"})
            for n in range(4)
        ])
        screen = self.start(rows=40, columns=140)
        text = screen.until(lambda text: re.search(r"label\s+row\d", text)
                            and len(re.findall(r"▶️\s+row\d", text)) >= 4, 10, "the queue and the first row's details")
        order = re.findall(r"▶️\s+(row\d)", text)[:4]
        self.assertEqual(["row0", "row1", "row2", "row3"], order, "the snapshot's order")
        self.assertRegex(text, rf"label\s+{order[0]}")

        gate = gates / "lane1"
        os.mkfifo(gate)
        gate_fd: int | None = os.open(gate, os.O_RDWR)

        def release_gate() -> None:
            nonlocal gate_fd
            with contextlib.suppress(FileNotFoundError):
                gate.unlink()
            if gate_fd is not None:
                fd, gate_fd = gate_fd, None
                os.close(fd)

        self.addCleanup(release_gate)
        mark = screen.mark()
        screen.write(b"\x1b[B")
        screen.until(lambda text: "loading" in text, 8, "the spinner", since=mark)
        screen.until(lambda _: "lane1" in calls(), 8, "row1 details load started")
        self.assertNotRegex(screen.plain(mark), rf"label\s+{order[1]}",
                            "the selection moves and shows the spinner while row1's load is still blocked")
        mark = screen.mark()
        screen.write(b"\x1b[B\x1b[B\x1b[B")  # rapidly through row2 to the end (row3) while row1 is still blocked
        screen.until(lambda _: any("▌" in line and order[3] in line for line in screen.rows(mark).values()),
                     8, "the selection moved to the last row while row1 was still blocked")
        release_gate()
        screen.until(lambda text: re.search(rf"label\s+{order[3]}", text), 8, "the last row's details", since=mark)
        self.assertNotIn("lane2", calls(), "row2's load was superseded while row1 was blocked")
        mark = screen.mark()
        screen.write(b"\x1b[A")  # back to row2, whose load was superseded: it loads now
        screen.until(lambda text: re.search(rf"label\s+{order[2]}", text), 8, "the middle row's details", since=mark)
        self.assertIn("lane2", calls())
        calls_before_cached = calls()
        mark = screen.mark()
        screen.write(b"\x1b[B")  # the last row again: cached, at once, no spinner and no new load
        cached_text = screen.until(lambda text: re.search(rf"label\s+{order[3]}", text), 8,
                                   "the last row from the cache", since=mark)
        self.assertNotIn("loading", cached_text, "cached details paint without a spinner")
        self.assertEqual(calls_before_cached, calls(), "cached details do not re-fetch")
        self.assertEqual(0, screen.quit())

    def test_tab_focuses_the_details_and_arrows_scroll_them(self) -> None:
        self.queue(holders=[item("scroller", 200)])
        screen = self.start(rows=20, columns=140)
        screen.until(lambda text: re.search(r"label\s+scroller", text), 10, "the details")
        mark = screen.mark()
        screen.write(b"\x1b[Z")  # Shift-Tab: by columns back from QUEUE to DETAILS, which still shows QUEUE's entry
        screen.receive("↑↓ scroll", seconds=3, since=mark)
        screen.write(b"\x1b[B\x1b[B")

        def top_row(_: str) -> bool:  # the details' first row, as last drawn, is now their third fact
            cells = re.split("[│┃]", screen.rows().get(3, ""))  # row 2 is the blank padding row
            return len(cells) >= 3 and "priority" in cells[-2]

        screen.until(top_row, 3, "the details scrolled two lines")
        mark = screen.mark()
        screen.write(b"\t")  # Tab: from DETAILS, the last column, back to QUEUE
        screen.receive("↑↓ select", seconds=3, since=mark)
        self.assertEqual(0, screen.quit())

    def test_events_scrolled_down_stay_put_and_count_what_arrives(self) -> None:
        events = [event(n) for n in range(40)]
        self.queue(holders=[item("busy", 300)], events=events)
        screen = self.start(rows=30, columns=140, argv=[sys.executable, str(ROOT / "godfather"), "--interval", "0.2"])
        screen.receive("job39")
        mark = screen.mark()
        screen.write(b"\t")  # EVENTS
        screen.receive("←→ log", seconds=3, since=mark)
        mark = screen.mark()
        screen.write(b"\x1b[<65;20;25M")  # the wheel scrolls it (its arrows move its cursor, fathers#152)

        def listed(name: str) -> bool:  # a row of EVENTS (DETAILS shows the cursor's row, the newest, by label)
            return any(
                re.search(rf"(?:\d\d:\d\d:\d\d|[A-Z][a-z]{{2}}\s+\d\d:[^\s]+)\s+\S+\s+{name}\s", line)
                for line in screen.rows().values()
            )

        screen.until(lambda _: not listed("job39"), 3, "EVENTS scrolled past the newest")
        self.queue(holders=[item("busy", 300)], events=events + [event(n) for n in range(40, 43)])
        mark = screen.mark()
        screen.receive("↑ 3 new", since=mark)
        self.assertFalse(listed("job42"), "it stays where it was scrolled")
        mark = screen.mark()
        screen.write(b"\x1b[H")  # Home: back to the newest
        screen.until(lambda _: listed("job42"), 3, "the newest again")
        self.assertEqual(0, screen.quit())

    def test_stopping_it_ends_and_waits_for_a_tool_call_still_in_flight(self) -> None:
        """A tool call outlives the dashboard that quit while it ran, in its process group, and writes into the fake's
        directory; stop() ends it and waits, so the cleanup that removes that directory never races it (CI: Errno 66,
        Directory not empty)."""
        screen = self.start(argv=[sys.executable, str(ENTRY), "--interval", "1"])
        screen.receive(" QUEUE ")
        state = self.fake.read()
        self.fake.update(sleep={**state.get("sleep", {}), "status": 30}, ignore_hangup=True)
        def polls() -> int:
            return sum(1 for argv in self.fake.argv() if argv[:1] == ["status"])

        calls = polls()
        screen.until(lambda _: polls() > calls, 8, "a status call started")
        self.assertEqual(0, screen.quit())
        self.assertTrue(terminal.group_alive(screen.process.pid), "the call outlived the dashboard")
        screen.stop()
        self.assertFalse(terminal.group_alive(screen.process.pid))

    def test_stopping_kills_a_call_that_ignores_sigterm_and_says_so(self) -> None:
        screen = self.start(argv=[sys.executable, str(ENTRY), "--interval", "1"])
        screen.grace = 0.5
        screen.receive(" QUEUE ")
        self.fake.update(sleep={"status": 30}, ignore_hangup=True, ignore_term=True)

        def polls() -> int:
            return sum(1 for argv in self.fake.argv() if argv[:1] == ["status"])

        calls = polls()
        screen.until(lambda _: polls() > calls, 8, "a status call started")
        self.assertEqual(0, screen.quit())
        with self.assertRaisesRegex(AssertionError, "ignored SIGTERM.*; killed"):
            screen.stop()
        self.assertFalse(terminal.group_alive(screen.process.pid))
        with self.assertRaises(OSError):  # the PTY is closed all the same
            os.fstat(screen.master)

    def test_a_resize_redraws_the_whole_screen_in_the_new_layout(self) -> None:
        self.queue(holders=[item("resized", 400)])
        screen = self.start(rows=40, columns=140)
        screen.until(lambda _: any("LEASE DETAILS" in line and "SLOTS" not in line for line in screen.rows().values())
                     or any("SLOTS" in line and "LEASE DETAILS" in line for line in screen.rows().values()), 8,
                     "the wide layout: DETAILS beside SLOTS")
        mark = screen.mark()
        fcntl.ioctl(screen.master, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 80, 0, 0))
        screen.raw_until(lambda data: b"\x1b[2J" in data[mark:], 3, "the screen cleared after the resize")
        screen.until(lambda _: (rows := screen.rows(mark)) and len(rows) >= 40
                     and len(rows[1]) == 80 and rows[1].endswith("╮")  # SLOTS' border: the new width, all narrow glyphs
                     and not any("SLOTS" in line and "DETAILS" in line for line in rows.values()), 3,
                     "every row again, in one column at 80")
        self.assertEqual(0, screen.quit())


def installer() -> Any:
    spec = importlib.util.spec_from_file_location("godfather_installer_for_test", ROOT / "install.py")
    assert spec and spec.loader
    module: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class VersionTests(LiveCase):
    def test_version_prints_the_semver_and_the_commit(self) -> None:
        result = subprocess.run([sys.executable, str(ROOT / "godfather"), "--version"], capture_output=True,
                                text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertRegex(result.stdout, r"^godfather \d+\.\d+\.\d+ \([0-9a-f]{7}(\+dirty)?\) source [0-9a-f]{64}\n$")

    def test_install_ships_the_changelog(self) -> None:
        module = installer()
        self.assertIn(ROOT / "CHANGELOG.md", module.source_files(ROOT))
        with tempfile.TemporaryDirectory() as home:
            release = module.install_package(Path(home), ROOT)
            self.assertEqual((ROOT / "CHANGELOG.md").read_bytes(),
                             (release / "godfather" / "CHANGELOG.md").read_bytes())

    def test_a_newer_install_shows_in_the_footer_of_the_one_running(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="godfather-reinstall-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)

        def release(name: str, digest: str, commit: str) -> Path:
            folder = root / name
            shutil.copytree(ROOT / "src" / "godfather", folder / "godfather",
                            ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copytree(ROOT / "src" / "fathers_common", folder / "fathers_common",
                            ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copyfile(ROOT.parent / "common" / "eventcheck.py", folder / "eventcheck.py")
            shutil.copyfile(ROOT / "CHANGELOG.md", folder / "godfather" / "CHANGELOG.md")
            (folder / "godfather" / "version.json").write_text(json.dumps(
                {"v": 1, "commit": commit, "dirty": False, "source_sha256": digest}))
            return folder

        def entry(folder: Path) -> None:
            (root / "godfather").write_text(f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(folder)!r})\n"
                                            "from godfather.app import main\nif __name__ == '__main__':\n"
                                            "    sys.exit(main())\n")

        first, second = release("first", "a" * 64, "a" * 40), release("second", "b" * 64, "b" * 40)
        entry(first)
        command = [sys.executable, str(root / "godfather"), "--interval", "0.3"]
        screen = self.start(rows=30, columns=140, argv=command)
        screen.until(lambda _: "Godfather what's new? " in screen.rows().get(30, ""), 8, "the footer's what's new")
        self.assertNotIn("↻", screen.rows().get(30, ""))
        mark = screen.mark()
        screen.write(b"?")  # hold a modal open: auto-reload waits instead of interrupting it
        screen.receive("HELP", since=mark)
        entry(second)  # a reinstall replaces the entry point; while the modal is open, ↻ appears in the footer
        screen.until(lambda _: "what's new? ↻" in screen.rows().get(30, ""), 8, "↻ while modal is open")
        mark = screen.mark()
        screen.write(b"\x1b")  # closing the modal lets Godfather seamlessly exec into the new release
        screen.until(lambda _: "Godfather what's new? " in screen.rows().get(30, "")
                     and "↻" not in screen.rows().get(30, ""), 8, "auto-reloaded into the new release")
        mark = screen.mark()
        screen.write(b"v")
        text = screen.receive("WHAT'S NEW", "installed bbbbbbb", since=mark)
        self.assertNotIn("restart to update", text, "fathers#102: the footer's ↻ says it")
        self.assertEqual(0, screen.quit())


class ChangelogPlainTests(unittest.TestCase):
    def test_plain_strips_terminal_sequences_the_tests_read_through(self) -> None:
        self.assertEqual("ab", PLAIN.sub("", "\x1b[0;1ma\x1b]8;;https://x\x1b\\b"))


if __name__ == "__main__":
    unittest.main()
