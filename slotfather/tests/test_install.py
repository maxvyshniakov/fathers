"""Public one-time installer checks; every invocation has its own HOME and queue trees."""
import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
from typing import Any, cast
import unittest

ROOT = Path(__file__).resolve().parent.parent
PAYLOAD = b"#!/bin/sh\nprintf slotfather-fixture\n"
STATS = b"#!/usr/bin/env python3\nprint('stats fixture')\n"
SWEEP = b"#!/usr/bin/env python3\nprint('sweep fixture')\n"


class InstallTests(unittest.TestCase):
    tmp: Path
    home: Path
    state: Path
    old: Path
    legacy: Path
    new: Path
    bin: Path
    source: Path
    env: dict[str, str]

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="slotfather-install-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.state = self.home / ".local/state"
        self.old = self.state / "machine-slots"
        self.legacy = self.state / "straylight-verification/slots"
        self.new = self.state / "slotfather"
        self.bin = self.home / ".local/bin"
        self.bin.mkdir(parents=True)
        (self.bin / "machine-slot").write_text("old command")
        self.source = self.tmp / "source"
        self.source.mkdir()
        (self.tmp / "common").symlink_to(ROOT.parent / "common")
        if (ROOT / "install.py").exists():
            shutil.copyfile(ROOT / "install.py", self.source / "install.py")
        (self.source / "slotfather").write_bytes(PAYLOAD)
        (self.source / "slotfather-stats").write_bytes(STATS)
        (self.source / "slotfather-sweep").write_bytes(SWEEP)
        self.env = {**os.environ, "HOME": str(self.home)}

    def run_install(self, *options: str) -> subprocess.CompletedProcess[str]:
        # A test runner inside a virtual environment names its own interpreter, which the installer then accepts.
        if sys.prefix != sys.base_prefix and not options:
            options = ("--python", sys.executable)
        return subprocess.run([sys.executable, str(self.source / "install.py"), *options], env=self.env,
                              capture_output=True, text=True, timeout=20)

    def queue(self, path: Path, *, state: str = "held", pid: int = 99999999, start: str = "gone") -> Path:
        (path / "queue").mkdir(parents=True, exist_ok=True)
        (path / ".lock").touch()
        (path / "queue/0000000001-fixture.json").write_text(json.dumps(
            {"pid": pid, "start": start, "count": 4, "label": "fixture", "state": state, "priority": "normal"}))
        return path

    def live_process(self) -> tuple[int, str]:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(lambda: (child.terminate(), child.wait()))
        start = subprocess.check_output(["ps", "-o", "lstart=", "-p", str(child.pid)], text=True).strip()
        return child.pid, start

    def contents(self, root: Path) -> dict[str, bytes]:
        return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    def test_migrate_preserves_old_queue_and_capacity_and_retires_both_paths(self):
        self.queue(self.old)
        (self.old / "capacity.json").write_text('{"slots":6}\n')
        (self.old / "sequence").write_text("12")
        before = self.contents(self.old)
        result = self.run_install()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(before, self.contents(self.new))
        for old in (self.old, self.legacy):
            self.assertTrue(old.is_file())
            probe = subprocess.run([sys.executable, "-c",
                "from pathlib import Path; import sys; "
                "Path(sys.argv[1]).mkdir(parents=True,exist_ok=True); print('WORK STARTED')",
                str(old / "queue")], capture_output=True, text=True)
            self.assertNotEqual(0, probe.returncode)
            self.assertNotIn("WORK STARTED", probe.stdout)
        self.assertEqual(PAYLOAD, (self.bin / "slotfather").read_bytes())
        self.assertFalse((self.bin / "machine-slot").exists())
        self.assertTrue(os.access(self.bin / "slotfather", os.X_OK))
        self.assertTrue(os.access(self.bin / "slotfather-stats", os.X_OK))
        self.assertTrue(os.access(self.bin / "slotfather-sweep", os.X_OK))

    def test_installed_commands_name_the_installing_interpreter_instead_of_env(self):
        result = self.run_install("--python", sys.executable)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(PAYLOAD, (self.bin / "slotfather").read_bytes(), "only an env python3 shebang is pinned")
        run = subprocess.run([str(self.bin / "slotfather-stats")], capture_output=True, text=True)
        self.assertEqual("stats fixture\n", run.stdout)
        self.assertEqual(f"#!{sys.executable}\nprint('stats fixture')\n".encode(),
                         (self.bin / "slotfather-stats").read_bytes())

    def test_the_dashboard_command_is_no_longer_shipped_and_an_earlier_one_is_removed(self):
        # An earlier release installed slotfather-dashboard (#28: the dashboard is Godfather's now).
        (self.bin / "slotfather-dashboard").write_text(
            "#!/usr/bin/env python3\nfrom slotfather.dashboard import main\n"
        )
        result = self.run_install("--python", sys.executable)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertFalse(os.path.lexists(self.bin / "slotfather-dashboard"))
        self.assertIn("Removed", result.stdout)
        self.assertNotIn("slotfather-dashboard,", result.stdout)
        self.assertEqual(["slotfather", "slotfather-stats", "slotfather-sweep"],
                         sorted(path.name for path in self.bin.iterdir()))

        old = self.tmp / "old-checkout"
        old.mkdir()
        (old / "slotfather-dashboard").write_text("#!/usr/bin/env python3\nfrom slotfather.dashboard import main\n")
        for target, why in ((old / "slotfather-dashboard", "a link to an old entry point goes too"),
                            (self.tmp / "gone" / "slotfather-dashboard", "so does one to a checkout that lost it")):
            (self.bin / "slotfather-dashboard").symlink_to(target)
            self.assertEqual(0, self.run_install("--python", sys.executable).returncode)
            self.assertFalse(os.path.lexists(self.bin / "slotfather-dashboard"), why)

        mine = self.tmp / "my-shim"
        mine.write_text("#!/bin/sh\nexec godfather \"$@\"  # was slotfather-dashboard\n")
        for keep in ("#!/bin/sh\nexec godfather \"$@\"  # was slotfather-dashboard\n", None):
            with self.subTest(keep=keep):
                if keep is None:
                    (self.bin / "slotfather-dashboard").symlink_to(mine)
                else:
                    (self.bin / "slotfather-dashboard").write_text(keep)
                self.assertEqual(0, self.run_install("--python", sys.executable).returncode)
                self.assertTrue(os.path.lexists(self.bin / "slotfather-dashboard"), "a user's own command stays")
                self.assertEqual(mine.read_text(), (self.bin / "slotfather-dashboard").read_text())
                (self.bin / "slotfather-dashboard").unlink()

        if os.geteuid() != 0:  # root reads any file
            locked = self.bin / "slotfather-dashboard"
            locked.write_text("#!/usr/bin/env python3\nfrom slotfather.dashboard import main\n")
            locked.chmod(0)
            result = self.run_install("--python", sys.executable)
            self.assertEqual(0, result.returncode, "the install itself is done: " + result.stderr)
            self.assertIn(f"could not remove {locked}", result.stderr)
            locked.chmod(0o644)

    def test_the_payload_carries_no_dashboard_entry_point_or_terminal_module(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("installer_payload", ROOT / "install.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertNotIn("slotfather-dashboard", module.COMMANDS)
        names = {str(path.relative_to(ROOT)) for path in module.source_files(ROOT)}
        for removed in ("slotfather-dashboard", "src/slotfather/dashboard.py", "src/slotfather/dashboard_settings.py",
                        "src/slotfather/theme.py", "src/slotfather/keys.py"):
            self.assertNotIn(removed, names)
        self.assertIn("src/slotfather/board.py", names, "the model behind status --json --full stays")

    def test_an_interpreter_older_than_the_minimum_is_refused_before_any_change(self):
        old_python = self.tmp / "python3.10"
        old_python.write_text("#!/bin/sh\necho 3.10\n")
        old_python.chmod(0o755)
        self.queue(self.old)
        before = self.contents(self.old)
        result = self.run_install("--python", str(old_python))
        self.assertEqual(2, result.returncode)
        self.assertIn("is Python 3.10; slotfather needs 3.11 or later", result.stderr)
        self.assertEqual(before, self.contents(self.old))
        self.assertFalse((self.bin / "slotfather").exists())
        self.assertEqual("old command", (self.bin / "machine-slot").read_text())

    def test_live_old_holders_and_waiters_refuse_without_changing_state(self):
        pid, start = self.live_process()
        for old in (self.old, self.legacy):
            for state in ("held", "waiting"):
                with self.subTest(path=old, state=state):
                    self.queue(old, state=state, pid=pid, start=start)
                    before = self.contents(old)
                    result = self.run_install()
                    self.assertEqual(2, result.returncode, result.stdout + result.stderr)
                    self.assertIn("live", result.stderr)
                    self.assertEqual(before, self.contents(old))
                    self.assertEqual("old command", (self.bin / "machine-slot").read_text())
                    self.assertFalse(self.new.exists())
                    shutil.rmtree(old)

    def test_existing_new_queue_and_active_lease_are_untouched_and_old_config_is_backed_up(self):
        pid, start = self.live_process()
        self.queue(self.new, pid=pid, start=start)
        (self.new / "capacity.json").write_text('{"slots":9}\n')
        self.queue(self.old)
        (self.old / "capacity.json").write_text('{"slots":6}\n')
        before = self.contents(self.new)
        old_before = self.contents(self.old)
        result = self.run_install()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(before, self.contents(self.new))
        backups = list((self.state / "slotfather-migrations").glob("*/machine-slots"))
        self.assertEqual(1, len(backups), result.stdout)
        self.assertEqual(old_before, self.contents(backups[0]))
        self.assertIn("preserved", result.stdout)

    def test_live_old_format_entries_are_converted_in_place_under_the_lock_with_backups(self):
        pid, start = self.live_process()
        queue = self.new / "queue"
        queue.mkdir(parents=True)
        (self.new / ".lock").touch()
        base = {"pid": pid, "start": start, "label": "lane-480", "cmd": "verify.sh", "cwd": "/w",
                "since": "2026-11-10T23:28:23Z"}
        old: dict[str, dict[str, object]] = {
            # What the installed 08ede50-era client writes: top-level fields plus metadata mirrors.
            "0000000001-held.json": {**base, "count": 1, "state": "held", "priority": "interactive", "ticket": "337",
                                     "granted": "2026-11-11T00:18:11Z",
                                     "meta": {"lane": "337", "class": "interactive", "ticket": "337"}},
            "0000000002-all.json": {**base, "count": 6, "state": "waiting", "priority": "interactive", "ticket": "697",
                                    "all": True, "until": "2026-11-11T01:08:44Z", "rank": 1762817000.5, "yields": 1,
                                    "meta": {"check": "tools/test-janitor.py", "class": "interactive",
                                             "ticket": "697"}},
            "0000000003-meta-ticket.json": {**base, "count": 2, "state": "waiting", "priority": "normal",
                                            "meta": {"lane": "62", "ticket": "#62", "priority": "normal"}},
            "0000000004-class-only.json": {**base, "count": 1, "state": "waiting", "priority": "batch",
                                           "meta": {"class": "batch"}},
            "0000000005-top-ticket-wins.json": {**base, "count": 1, "state": "held", "priority": "normal",
                                                "ticket": None, "granted": "2026-11-11T00:00:00Z",
                                                "meta": {"ticket": "99"}},
        }
        current = {**base, "count": 1, "state": "waiting", "priority": "normal", "ticket": "5", "meta": {"lane": "x"}}
        stale = {**base, "start": start + " stale", "count": 1, "state": "held", "priority": "normal",
                 "meta": {"class": "normal"}}
        for name, entry in old.items():
            (queue / name).write_text(json.dumps(entry) + "\n")
        (queue / "0000000006-current.json").write_text(json.dumps(current) + "\n")
        (queue / "0000000007-stale.json").write_text(json.dumps(stale) + "\n")
        untouched = {name: (queue / name).read_bytes() for name in ("0000000006-current.json", "0000000007-stale.json")}
        originals = {name: (queue / name).read_bytes() for name in old}

        result = self.run_install()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        converted = {name: json.loads((queue / name).read_text()) for name in old}
        expected: dict[str, dict[str, object]] = {
            "0000000001-held.json": {**old["0000000001-held.json"], "meta": {"lane": "337"}},
            "0000000002-all.json": {**old["0000000002-all.json"], "meta": {"check": "tools/test-janitor.py"}},
            "0000000003-meta-ticket.json": {
                **old["0000000003-meta-ticket.json"], "ticket": "62", "meta": {"lane": "62"},
            },
            "0000000004-class-only.json": {**old["0000000004-class-only.json"], "meta": {}},
            "0000000005-top-ticket-wins.json": {**old["0000000005-top-ticket-wins.json"], "meta": {}},
        }
        self.assertEqual(expected, converted)
        self.assertEqual(untouched, {name: (queue / name).read_bytes() for name in untouched})
        self.assertEqual([], [p.name for p in queue.iterdir() if not p.name.endswith(".json")], "no pending files")
        [backup] = list((self.state / "slotfather-migrations").glob("*/queue"))
        self.assertEqual(originals, {p.name: p.read_bytes() for p in backup.iterdir()})
        self.assertIn(str(backup), result.stdout)
        self.assertTrue((self.bin / "slotfather").exists())

        again = self.run_install()
        self.assertEqual(0, again.returncode, again.stdout + again.stderr)
        self.assertEqual(
            1, len(list((self.state / "slotfather-migrations").glob("*/queue"))), "nothing left to convert"
        )

    def test_a_live_entry_without_a_request_priority_still_refuses(self):
        # Such an entry comes from a client older than the request fields: it ranks by metadata class alone, so
        # removing those keys from the queue would change its decisions. It has to drain with its own code.
        pid, start = self.live_process()
        variants: tuple[dict[str, object], ...] = ({}, {"meta": {"class": "interactive"}},
                                                   {"priority": "urgent", "meta": {"class": "batch"}})
        for fields in variants:
            for state in ("held", "waiting"):
                with self.subTest(fields=fields, state=state):
                    self.queue(self.new, pid=pid, start=start, state=state)
                    path = self.new / "queue/0000000001-fixture.json"
                    entry = json.loads(path.read_text())
                    entry.pop("priority")
                    path.write_text(json.dumps({**entry, **fields}))
                    (self.new / "history.jsonl").write_text('{"meta":{"class":"batch","ticket":"42"},"ran":5}\n')
                    before = self.contents(self.new)
                    result = self.run_install()
                    self.assertEqual(2, result.returncode, result.stdout + result.stderr)
                    self.assertIn("no request priority", result.stderr)
                    self.assertIn("drain", result.stderr)
                    self.assertEqual(before, self.contents(self.new))
                    self.assertFalse(self.old.exists())
                    self.assertFalse(self.legacy.parent.exists())
                    self.assertFalse((self.bin / "slotfather").exists())
                    self.assertFalse((self.home / ".local/lib").exists())
                    self.assertEqual("old command", (self.bin / "machine-slot").read_text())

    def test_missing_start_identity_is_not_treated_as_safe_current_format(self):
        pid, _ = self.live_process()
        self.queue(self.new, pid=pid, start="")
        before = self.contents(self.new)
        result = self.run_install()
        self.assertEqual(2, result.returncode, result.stdout + result.stderr)
        self.assertIn("cannot establish process identity", result.stderr)
        self.assertEqual(before, self.contents(self.new))
        self.assertFalse(self.old.exists())
        self.assertFalse(self.legacy.parent.exists())
        self.assertFalse((self.bin / "slotfather").exists())

    def test_reused_pid_does_not_make_a_stale_old_format_entry_live(self):
        pid, start = self.live_process()
        self.queue(self.new, pid=pid, start=start + " stale")
        path = self.new / "queue/0000000001-fixture.json"
        entry = json.loads(path.read_text())
        entry.pop("priority")
        path.write_text(json.dumps(entry))
        before = self.contents(self.new)
        result = self.run_install()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(before, self.contents(self.new))

    def test_failed_process_inspection_refuses_before_touching_retired_paths(self):
        self.queue(self.new)
        commands = self.tmp / "commands"
        commands.mkdir()
        ps = commands / "ps"
        ps.write_text("#!/bin/sh\nexit 1\n")
        ps.chmod(0o755)
        self.env["PATH"] = str(commands) + os.pathsep + self.env.get("PATH", "")
        before = self.contents(self.new)
        result = self.run_install()
        self.assertEqual(2, result.returncode, result.stdout + result.stderr)
        self.assertIn("ps failed", result.stderr)
        self.assertEqual(before, self.contents(self.new))
        self.assertFalse(self.old.exists())
        self.assertFalse(self.legacy.parent.exists())
        self.assertFalse((self.bin / "slotfather").exists())

    def test_a_queue_lock_released_within_the_wait_lets_the_install_go_on(self):
        self.queue(self.new)
        self.env["SLOTFATHER_INSTALL_LOCK_WAIT"] = "10"
        handle = (self.new / ".lock").open("a")
        fcntl.flock(handle, fcntl.LOCK_EX)
        timer = threading.Timer(0.5, handle.close)  # a client's look ends
        timer.start()
        self.addCleanup(timer.cancel)
        result = self.run_install()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertTrue((self.bin / "slotfather").exists())

    def test_a_locked_current_queue_refuses_before_touching_retired_paths(self):
        self.queue(self.new)
        before = self.contents(self.new)
        self.env["SLOTFATHER_INSTALL_LOCK_WAIT"] = "0.3"
        with (self.new / ".lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            result = self.run_install()
        self.assertEqual(2, result.returncode, result.stdout + result.stderr)
        self.assertIn("operation in progress", result.stderr)
        self.assertEqual(before, self.contents(self.new))
        self.assertFalse(self.old.exists())
        self.assertFalse(self.legacy.parent.exists())
        self.assertFalse((self.bin / "slotfather").exists())

    def test_history_request_fields_migrate_once_with_original_backups(self):
        pid, start = self.live_process()
        self.queue(self.new, pid=pid, start=start)
        records = [
            {"label": "old", "ran": 5.25, "cpu": 1.5, "peak_rss": 128,
             "meta": {"class": "batch", "ticket": "#42", "scenario": "keep"}},
            {"label": "current", "priority": "normal", "ticket": "CURRENT-99", "ran": 9,
             "meta": {"class": "interactive", "priority": "batch", "ticket": "old", "custom": "preserved"}},
        ]
        current = self.new / "history.jsonl"
        rotated = self.new / "history.jsonl.1"
        original = ("\n".join(json.dumps(row) for row in records) + "\n").encode()
        archived = b'{"label":"rotated","ran":3,"meta":{"priority":"interactive","ticket":7,"other":"kept"}}\n'
        current.write_bytes(original)
        rotated.write_bytes(archived)
        result = self.run_install()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        rows = [json.loads(row) for row in current.read_text().splitlines()]
        self.assertEqual({**records[0], "priority": "batch", "ticket": "42", "meta": {"scenario": "keep"}}, rows[0])
        self.assertEqual({**records[1], "meta": {"custom": "preserved"}}, rows[1])
        archived_row = json.loads(rotated.read_text())
        self.assertEqual(
            {"label": "rotated", "ran": 3, "priority": "interactive", "ticket": "7", "meta": {"other": "kept"}},
            archived_row,
        )
        backups = list((self.state / "slotfather-migrations").glob("*/history"))
        self.assertEqual(1, len(backups), result.stdout)
        self.assertEqual(original, (backups[0] / "history.jsonl").read_bytes())
        self.assertEqual(0o600, (backups[0] / "history.jsonl").stat().st_mode & 0o777)
        self.assertEqual(archived, (backups[0] / "history.jsonl.1").read_bytes())
        before = self.contents(self.new)
        result = self.run_install()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(before, self.contents(self.new), "repeat installation keeps canonical bytes")
        self.assertEqual(backups, list((self.state / "slotfather-migrations").glob("*/history")))

    def test_history_symlink_is_refused_without_reading_or_replacing_its_target(self):
        self.queue(self.new)
        target = self.tmp / "outside-history"
        original = b'{"meta":{"class":"batch"},"ran":2}\n'
        target.write_bytes(original)
        history = self.new / "history.jsonl"
        history.symlink_to(target)
        result = self.run_install()
        self.assertEqual(2, result.returncode, result.stdout + result.stderr)
        self.assertIn("symlink", result.stderr)
        self.assertTrue(history.is_symlink())
        self.assertEqual(original, target.read_bytes())
        self.assertFalse((self.state / "slotfather-migrations").exists())
        self.assertFalse((self.bin / "slotfather").exists())

    def test_invalid_rotated_history_refuses_before_converting_any_file(self):
        self.queue(self.new)
        (self.new / "history.jsonl").write_text('{"meta":{"class":"batch"},"ran":5}\n')
        (self.new / "history.jsonl.1").write_text('not-json\n')
        before = self.contents(self.new)
        result = self.run_install()
        self.assertEqual(2, result.returncode, result.stdout + result.stderr)
        self.assertIn("history.jsonl.1", result.stderr)
        self.assertEqual(before, self.contents(self.new))
        self.assertFalse((self.state / "slotfather-migrations").exists())
        self.assertFalse((self.home / ".local/lib").exists())
        self.assertFalse((self.bin / "slotfather").exists())

    def test_history_nul_corrupted_lines_are_quarantined_and_valid_records_preserved(self):
        self.queue(self.new)
        history = self.new / "history.jsonl"
        original = (
            b'{"label":"before","ran":2,"meta":{"class":"batch","ticket":"#12"}}\n'
            b"\x00\x00\x00\n"
            b'{"v":2,"la\x00\x00\n'
            b"\x00\xff\xfe\n"
            b'\x00\x00{"label":"recovered","ran":4,"meta":{"priority":"interactive"}}\n'
            b'{"label":"trailing","ran":5,"priority":"normal"}\x00\n'
            b'{"label":"emb\x00edded","ran":6,"priority":"normal"}\n'
            b"\x00\x00\x00"
        )
        history.write_bytes(original)
        result = self.run_install()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        rows = [json.loads(line) for line in history.read_text().splitlines()]
        self.assertEqual(
            [
                {"label": "before", "ran": 2, "meta": {}, "priority": "batch", "ticket": "12"},
                {"label": "recovered", "ran": 4, "meta": {}, "priority": "interactive"},
            ],
            rows,
        )
        backups = list((self.state / "slotfather-migrations").glob("*/history"))
        self.assertEqual(1, len(backups), result.stdout)
        self.assertEqual(original, (backups[0] / "history.jsonl").read_bytes())
        self.assertEqual(0o600, (backups[0] / "history.jsonl").stat().st_mode & 0o777)
        quarantined = backups[0] / "history.jsonl.quarantined"
        self.assertTrue(quarantined.is_file())
        self.assertEqual(0o600, quarantined.stat().st_mode & 0o777)
        self.assertEqual(
            b"\x00\x00\x00\n"
            b'{"v":2,"la\x00\x00\n'
            b"\x00\xff\xfe\n"
            b"\x00\x00\n"
            b'{"label":"trailing","ran":5,"priority":"normal"}\x00\n'
            b'{"label":"emb\x00edded","ran":6,"priority":"normal"}\n'
            b"\x00\x00\x00\n",
            quarantined.read_bytes(),
        )
        self.assertIn("history.jsonl", result.stderr)
        self.assertIn("7 NUL-corrupted lines", result.stderr)
        self.assertIn("2, 3, 4, 5, 6, 7, 8", result.stderr)
        self.assertIn(str(backups[0]), result.stderr)
        before = self.contents(self.new)
        repeat = self.run_install()
        self.assertEqual(0, repeat.returncode, repeat.stdout + repeat.stderr)
        self.assertEqual(before, self.contents(self.new))
        self.assertEqual(backups, list((self.state / "slotfather-migrations").glob("*/history")))
        self.assertEqual("", repeat.stderr)

    def test_history_leading_nul_before_valid_json_at_eof_ensures_newline(self):
        self.queue(self.new)
        history = self.new / "history.jsonl"
        original = b'\x00\x00{"label":"eof","priority":"normal","ran":1}'
        history.write_bytes(original)
        result = self.run_install()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(b'{"label":"eof","priority":"normal","ran":1}\n', history.read_bytes())
        backups = list((self.state / "slotfather-migrations").glob("*/history"))
        self.assertEqual(1, len(backups))
        self.assertEqual(b"\x00\x00\n", (backups[0] / "history.jsonl.quarantined").read_bytes())
        before = self.contents(self.new)
        repeat = self.run_install()
        self.assertEqual(0, repeat.returncode, repeat.stdout + repeat.stderr)
        self.assertEqual(before, self.contents(self.new))
        self.assertEqual(backups, list((self.state / "slotfather-migrations").glob("*/history")))

    def test_history_all_nul_file_is_rewritten_empty_and_idempotent(self):
        self.queue(self.new)
        history = self.new / "history.jsonl"
        original = b"\x00\x00\x00\n\x00\x00"
        history.write_bytes(original)
        result = self.run_install()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(b"", history.read_bytes())
        backups = list((self.state / "slotfather-migrations").glob("*/history"))
        self.assertEqual(1, len(backups))
        self.assertEqual(original, (backups[0] / "history.jsonl").read_bytes())
        self.assertEqual(b"\x00\x00\x00\n\x00\x00\n", (backups[0] / "history.jsonl.quarantined").read_bytes())
        self.assertIn("2 NUL-corrupted lines", result.stderr)
        repeat = self.run_install()
        self.assertEqual(0, repeat.returncode, repeat.stdout + repeat.stderr)
        self.assertEqual(b"", history.read_bytes())
        self.assertEqual(backups, list((self.state / "slotfather-migrations").glob("*/history")))
        self.assertEqual("", repeat.stderr)

    def test_history_canonical_json_followed_by_nuls_in_rotated_file(self):
        self.queue(self.new)
        current = self.new / "history.jsonl"
        rotated = self.new / "history.jsonl.1"
        canonical = b'{"label":"ok","priority":"normal","ran":1}\n'
        rotated_original = canonical + b"\x00\x00\x00\n"
        current.write_bytes(canonical)
        rotated.write_bytes(rotated_original)
        result = self.run_install()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(canonical, current.read_bytes())
        self.assertEqual(canonical, rotated.read_bytes())
        backups = list((self.state / "slotfather-migrations").glob("*/history"))
        self.assertEqual(1, len(backups))
        self.assertFalse((backups[0] / "history.jsonl").exists())
        self.assertFalse((backups[0] / "history.jsonl.quarantined").exists())
        self.assertEqual(rotated_original, (backups[0] / "history.jsonl.1").read_bytes())
        self.assertEqual(b"\x00\x00\x00\n", (backups[0] / "history.jsonl.1.quarantined").read_bytes())
        self.assertIn("history.jsonl.1", result.stderr)
        self.assertIn("1 NUL-corrupted line", result.stderr)
        repeat = self.run_install()
        self.assertEqual(0, repeat.returncode, repeat.stdout + repeat.stderr)
        self.assertEqual(canonical, rotated.read_bytes())
        self.assertEqual(backups, list((self.state / "slotfather-migrations").glob("*/history")))
        self.assertEqual("", repeat.stderr)

    def test_history_nul_line_does_not_mask_non_nul_corruption(self):
        self.queue(self.new)
        (self.new / "history.jsonl").write_bytes(b"\x00\x00\nnot-json\n")
        before = self.contents(self.new)
        result = self.run_install()
        self.assertEqual(2, result.returncode, result.stdout + result.stderr)
        self.assertIn("history.jsonl", result.stderr)
        self.assertNotIn("quarantined", result.stderr)
        self.assertEqual(before, self.contents(self.new))
        self.assertFalse((self.state / "slotfather-migrations").exists())
        self.assertFalse((self.bin / "slotfather").exists())

    def test_history_non_nul_invalid_utf8_still_refuses(self):
        self.queue(self.new)
        (self.new / "history.jsonl").write_bytes(b"\xff\xfe\n")
        before = self.contents(self.new)
        result = self.run_install()
        self.assertEqual(2, result.returncode, result.stdout + result.stderr)
        self.assertIn("history.jsonl", result.stderr)
        self.assertNotIn("quarantined", result.stderr)
        self.assertEqual(before, self.contents(self.new))
        self.assertFalse((self.state / "slotfather-migrations").exists())
        self.assertFalse((self.bin / "slotfather").exists())

    def test_repeated_install_keeps_guards_and_existing_state(self):
        first = self.run_install()
        self.assertEqual(0, first.returncode, first.stdout + first.stderr)
        (self.new / "capacity.json").write_text('{"slots":7}\n')
        before = self.contents(self.new)
        guards = (self.old.read_bytes(), self.legacy.read_bytes())
        result = self.run_install()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(before, self.contents(self.new))
        self.assertEqual(guards, (self.old.read_bytes(), self.legacy.read_bytes()))

    def test_malformed_old_entry_refuses_without_retiring_the_queue(self):
        self.queue(self.old)
        (self.old / "queue/0000000001-fixture.json").write_text("not json")
        before = self.contents(self.old)
        result = self.run_install()
        self.assertEqual(2, result.returncode)
        self.assertIn("cannot establish", result.stderr)
        self.assertEqual(before, self.contents(self.old))
        self.assertEqual("old command", (self.bin / "machine-slot").read_text())

    def test_old_command_symlink_is_removed_only_after_installing_the_new_executable(self):
        (self.bin / "machine-slot").unlink()
        (self.bin / "slotfather").write_bytes(b"previous slotfather")
        (self.bin / "machine-slot").symlink_to(self.bin / "slotfather")
        result = self.run_install()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertFalse((self.bin / "machine-slot").is_symlink())
        self.assertEqual(PAYLOAD, (self.bin / "slotfather").read_bytes())

    def test_manual_canonical_guards_are_recognized_with_a_live_new_queue(self):
        guard = (
            b"Retired queue: use slotfather with ~/.local/state/slotfather. "
            b"Update this checkout before running heavy work.\n"
        )
        for old in (self.old, self.legacy):
            old.parent.mkdir(parents=True, exist_ok=True)
            old.write_bytes(guard)
        pid, start = self.live_process()
        self.queue(self.new, pid=pid, start=start)
        before = self.contents(self.new)
        result = self.run_install()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(before, self.contents(self.new))
        self.assertEqual(guard, self.old.read_bytes())

    def test_an_unrelated_file_at_a_retired_path_is_never_overwritten(self):
        self.old.parent.mkdir(parents=True)
        self.old.write_text("unrelated file")
        result = self.run_install()
        self.assertEqual(2, result.returncode)
        self.assertIn("unrecognized file", result.stderr)
        self.assertEqual("unrelated file", self.old.read_text())
        self.assertEqual("old command", (self.bin / "machine-slot").read_text())

    def test_a_locked_old_queue_refuses_without_changing_its_contents(self):
        self.queue(self.old)
        before = self.contents(self.old)
        self.env["SLOTFATHER_INSTALL_LOCK_WAIT"] = "0.3"
        with (self.old / ".lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            result = self.run_install()
        self.assertEqual(2, result.returncode)
        self.assertIn("operation in progress", result.stderr)
        self.assertEqual(before, self.contents(self.old))
        self.assertEqual("old command", (self.bin / "machine-slot").read_text())


class SharedQueueInstallTests(unittest.TestCase):
    """`--user NAME [--bin DIR]` (#653): one queue for every process of a user whatever its HOME, such as the runner
    services of a CI VM, with the commands where those services' PATH looks."""

    tmp: Path
    home: Path
    state: Path
    old: Path
    legacy: Path
    new: Path
    bin: Path
    source: Path
    env: dict[str, str]
    system_bin: Path

    run_install = InstallTests.run_install

    def setUp(self) -> None:
        InstallTests.setUp(cast(Any, self))
        shutil.copyfile(ROOT / "slotfather", self.source / "slotfather")
        if (ROOT / "src/slotfather").is_dir():
            shutil.copytree(ROOT / "src", self.source / "src", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        self.system_bin = self.tmp / "usr-local-bin"

    def installer(self) -> Any:
        import importlib.util
        spec = importlib.util.spec_from_file_location("slotfather_installer", self.source / "install.py")
        assert spec is not None and spec.loader is not None
        module: Any = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        install = module.install

        def quiet(*args: Any, **kwargs: Any) -> Any:
            with contextlib.redirect_stdout(io.StringIO()):
                return install(*args, **kwargs)
        module.install = quiet
        return module

    def test_a_pinned_install_names_the_users_queue_in_the_installed_command(self):
        module = self.installer()
        module.install(self.home, self.source / "slotfather", sys.executable, self.system_bin, pinned=True)
        installed = (self.system_bin / "slotfather").read_text()
        configs = list((self.system_bin.parent / "lib/slotfather/releases").glob("*/slotfather/config.py"))
        defaults = configs[0].read_text() if configs else installed
        self.assertIn(f'DEFAULT_DIR = {json.dumps(str(self.new))}\n', defaults)
        self.assertTrue(installed.startswith(f"#!{sys.executable}\n"))
        self.assertFalse((self.bin / "slotfather").exists(), "--bin replaces ~/.local/bin")
        self.assertTrue(self.new.is_dir())
        # Any HOME, one queue: a job that moved HOME still shares it.
        env = {k: v for k, v in os.environ.items() if not k.startswith("SLOTFATHER")}
        env.update(HOME=str(self.tmp / "elsewhere"), SLOTFATHER_LEGACY_DIRS="", SLOTFATHER_CORES="6",
                   SLOTFATHER_MEMORY_GIB="11.68", SLOTFATHER_CGROUP_ROOT=str(self.tmp / "no-cgroup"))
        saved = subprocess.run([str(self.system_bin / "slotfather"), "slots", "memory", "5"], env=env,
                               capture_output=True, text=True, timeout=20)
        self.assertEqual("2 slots (saved: one per 5 GiB of 11.7 GiB)", saved.stdout.strip(), saved.stderr)
        self.assertEqual({"slots": 2, "mode": "memory", "gib_per_slot": 5},
                         json.loads((self.new / "capacity.json").read_text()))
        self.assertFalse((self.tmp / "elsewhere").exists())
        stats = subprocess.run([str(self.system_bin / "slotfather-stats")], env=env, capture_output=True, text=True)
        self.assertEqual(0, stats.returncode, stats.stderr)
        if configs:
            self.assertIn("slotfather stats · 0 requests", stats.stdout)
        else:
            self.assertEqual("stats fixture\n", stats.stdout, "the companions are installed beside it")

    def test_the_cgroup_the_leases_share_is_written_in_for_every_client(self):
        module = self.installer()
        module.install(self.home, self.source / "slotfather", sys.executable, self.system_bin, pinned=True,
                       cgroup="/ci.slice/ci-runners.slice")
        configs = list((self.system_bin.parent / "lib/slotfather/releases").glob("*/slotfather/config.py"))
        defaults = configs[0].read_text() if configs else (self.system_bin / "slotfather").read_text()
        self.assertIn('DEFAULT_CGROUP = "/ci.slice/ci-runners.slice"  #', defaults)
        # A shell outside the slice (no limited cgroup of its own) counts the slice's 10 GiB.
        fixtures = ROOT / "tests" / "fixtures"
        env = {k: v for k, v in os.environ.items() if not k.startswith("SLOTFATHER")}
        env.update(SLOTFATHER_LEGACY_DIRS="", SLOTFATHER_CORES="16", SLOTFATHER_PROC=str(fixtures / "proc" / "calm"),
                   SLOTFATHER_CGROUP_ROOT=str(fixtures / "cgroup" / "calm"))
        listed = subprocess.run([str(self.system_bin / "slotfather"), "slots"], env=env, capture_output=True,
                                text=True, timeout=20)
        self.assertEqual("2 slots (automatic, by memory: one per 4 GiB of 10 GiB in /ci.slice/ci-runners.slice; "
                         "5 by 16 cores)", listed.stdout.strip(), listed.stderr)
        for bad in ("ci.slice", "/a/../b"):
            with self.subTest(cgroup=bad):
                self.assertIn("--cgroup takes", self.run_install("--cgroup", bad).stderr)

    def test_a_source_without_the_state_line_is_refused(self):
        config = self.source / "src/slotfather/config.py"
        if config.is_file():
            config.write_text(config.read_text().replace('DEFAULT_DIR = "~/.local/state/slotfather"\n', ''))
        else:
            (self.source / "slotfather").write_bytes(PAYLOAD)
        module = self.installer()
        with self.assertRaises(module.InstallError):
            module.install(self.home, self.source / "slotfather", sys.executable, self.system_bin, pinned=True)
        self.assertFalse((self.system_bin / "slotfather").exists())

    def test_give_hands_only_root_owned_paths_under_the_home_to_the_user(self) -> None:
        module = self.installer()
        module.install(self.home, self.source / "slotfather", sys.executable, self.system_bin, pinned=True)
        changed: list[tuple[Path, int, int]] = []
        (self.new / "keep-mine").write_text("someone else's")
        user = type("User", (), {"pw_uid": 1001, "pw_gid": 1001})()

        def record_chown(path: Path, uid: int, gid: int) -> None:
            changed.append((Path(path), uid, gid))

        def owner_of(path: Path) -> int:
            return 4242 if "keep" in str(path) else 0

        module.give(self.home, user, self.system_bin, owner_of=owner_of, chown=record_chown)
        paths = {path for path, _, _ in changed}
        self.assertIn(self.new, paths)
        self.assertIn(self.state / ".slotfather-install.lock", paths)
        self.assertIn(self.old, paths)
        self.assertNotIn(self.new / "keep-mine", paths)
        self.assertFalse(any(self.system_bin in p.parents or p == self.system_bin for p in paths),
                         "commands outside the home stay root's")
        self.assertEqual({(1001, 1001)}, {(uid, gid) for _, uid, gid in changed})

    def test_user_errors_come_before_any_change(self):
        for options, message in ((("--user", "no-such-user-653"), "no user"), (("--bin", "relative/bin"), "absolute"),
                                 (("--user", "a", "--user", "b"), "usage")):
            with self.subTest(options=options):
                result = self.run_install(*options)
                self.assertEqual(2, result.returncode, result.stdout)
                self.assertIn(message, result.stderr)
                self.assertFalse(self.new.exists())
        if os.getuid() != 0:
            result = self.run_install("--user", "root")
            self.assertIn("needs root", result.stderr)
            self.assertFalse(self.new.exists())

    @unittest.skipUnless(
        os.getuid() == 0 and os.environ.get("SLOTFATHER_TEST_USERADD") == "1" and shutil.which("useradd"),
                         "root in a disposable container with SLOTFATHER_TEST_USERADD=1")
    def test_root_installs_for_a_runner_user_who_then_owns_the_queue(self):
        name, home = "sfrunner653", self.tmp / "runner-home"
        subprocess.run(["useradd", "-d", str(home), "-m", name], check=True)
        self.addCleanup(subprocess.run, ["userdel", name])
        self.tmp.chmod(0o755)
        result = self.run_install("--user", name, "--bin", str(self.system_bin))
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        import pwd
        user = pwd.getpwnam(name)
        queue = home / ".local/state/slotfather"
        self.assertEqual((user.pw_uid, user.pw_gid), (queue.stat().st_uid, queue.stat().st_gid))
        self.assertEqual(0, (self.system_bin / "slotfather").stat().st_uid)
        env = {"PATH": f"{self.system_bin}:/usr/bin:/bin", "HOME": "/tmp", "SLOTFATHER_LEGACY_DIRS": ""}
        run = subprocess.run(["setpriv", f"--reuid={user.pw_uid}", f"--regid={user.pw_gid}", "--clear-groups",
                              "slotfather", "run", "-n", "1", "--", "slotfather", "status"], env=env,
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(0, run.returncode, run.stdout + run.stderr)
        self.assertIn("1 of", run.stdout)
        self.assertEqual(user.pw_uid, (queue / "history.jsonl").stat().st_uid)


class PackageInstallTests(unittest.TestCase):
    """Installed entry points must keep working after their source checkout disappears."""

    tmp: Path
    home: Path
    state: Path
    old: Path
    legacy: Path
    new: Path
    bin: Path
    source: Path
    env: dict[str, str]

    setUp = InstallTests.setUp
    run_install = InstallTests.run_install

    def package(self) -> Path:
        package = self.source / 'src' / 'slotfather'
        package.mkdir(parents=True)
        if not (self.source / 'src' / 'fathers_common').exists():
            (self.source / 'src' / 'fathers_common').symlink_to(ROOT.parent / 'common' / 'fathers_common')
        (package / '__init__.py').write_text('')
        (package / 'config.py').write_text(
            'DEFAULT_DIR = "~/.local/state/slotfather"\nDEFAULT_CGROUP = None  # installer default\n'
        )
        (package / 'cli.py').write_text(
            'from pathlib import Path\nimport json\nfrom . import config\n'
            'def main():\n'
            '    print(json.dumps({"state": config.DEFAULT_DIR, "cgroup": config.DEFAULT_CGROUP, '
            '"version": json.loads(Path(__file__).with_name("version.json").read_text())}))\n'
            '    return 0\n')
        for name in ('stats', 'sweep'):
            (package / (name + '.py')).write_text('def main():\n    print("package ' + name + '")\n    return 0\n')
        return package

    def test_package_install_is_self_contained_and_reports_identical_source_identity(self):
        self.package()
        result = self.run_install('--python', sys.executable)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        shutil.rmtree(self.source)
        run = subprocess.run([str(self.bin / 'slotfather'), 'version', '--json'], env=self.env,
                             capture_output=True, text=True, timeout=20)
        self.assertEqual(0, run.returncode, run.stderr)
        info = json.loads(run.stdout)
        self.assertEqual('~/.local/state/slotfather', info['state'])
        self.assertEqual(64, len(info['version']['source_sha256']))
        self.assertIn('commit', info['version'])
        self.assertNotIn(str(self.source), (self.bin / 'slotfather').read_text())
        for name in ('stats', 'sweep'):
            companion = subprocess.run([str(self.bin / ('slotfather-' + name))], env=self.env,
                                       capture_output=True, text=True, timeout=20)
            self.assertEqual('package ' + name + '\n', companion.stdout, companion.stderr)

    def test_ssh_install_streams_the_same_source_and_quotes_remote_paths(self):
        self.package()
        local = self.run_install('--python', sys.executable)
        self.assertEqual(0, local.returncode, local.stdout + local.stderr)
        read = subprocess.run([str(self.bin / 'slotfather')], env=self.env,
                              capture_output=True, text=True, check=True)
        identity = json.loads(read.stdout)['version']
        remote_home = self.tmp / 'remote home'
        remote_home.mkdir()
        remote_bin = remote_home / 'custom bin'
        commands = self.tmp / 'ssh-bin'
        commands.mkdir()
        fake_ssh = commands / 'ssh'
        fake_ssh.write_text(f'#!{sys.executable}\n'
                            'import os, subprocess, sys\n'
                            'assert sys.argv[1:3] == ["--", "fixture-host"]\n'
                            f'env = {{**os.environ, "HOME": {str(remote_home)!r}, "TMPDIR": {str(remote_home)!r}}}\n'
                            'sys.exit(subprocess.run(["sh", "-c", sys.argv[3]], env=env).returncode)\n')
        fake_ssh.chmod(0o755)
        self.env['PATH'] = str(commands) + os.pathsep + self.env.get('PATH', '')
        result = self.run_install('--host', 'fixture-host', '--python', sys.executable, '--bin', str(remote_bin))
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        remote = subprocess.run([str(remote_bin / 'slotfather')], env=self.env,
                                capture_output=True, text=True, check=True)
        self.assertEqual(identity, json.loads(remote.stdout)['version'])
        self.assertEqual(
            [], list(remote_home.glob('slotfather-install.*')), 'remote transport cleans its own temporary tree'
        )

    def test_ssh_options_or_shell_syntax_are_refused_before_launching_ssh(self):
        self.package()
        for host in ('-oProxyCommand=bad', 'host;echo bad', 'host with space'):
            with self.subTest(host=host):
                result = self.run_install('--host', host)
                self.assertEqual(2, result.returncode)
                self.assertIn('--host takes', result.stderr)

    def test_a_real_old_client_finishes_before_the_breaking_format_upgrade(self):
        import gzip
        import hashlib
        import time
        payload = gzip.decompress((ROOT / 'tests/fixtures/upgrade/slotfather-556f912.py.gz').read_bytes())
        self.assertEqual(
            'c320a2ca95e4da03fa73b5b86c836264b5a9716de0d6fbbcfacc5d8cd57be8b8', hashlib.sha256(payload).hexdigest()
        )
        old = self.tmp / 'old-slotfather'
        old.write_bytes(payload)
        old.chmod(0o755)
        for name in ('slotfather', 'slotfather-stats', 'slotfather-sweep'):
            shutil.copyfile(ROOT / name, self.source / name)
        shutil.copytree(ROOT / 'src', self.source / 'src', ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        memory = self.tmp / 'memory'
        memory.write_text('8000 1\n')
        env = {key: value for key, value in self.env.items() if not key.startswith('SLOTFATHER')}
        env.update(SLOTFATHER_DIR=str(self.new), SLOTFATHER_LEGACY_DIRS='', SLOTFATHER_CORES='12',
                   SLOTFATHER_MEMORY_GIB='64', SLOTFATHER_MEMORY_FILE=str(memory), SLOTFATHER_LOADAVG='0',
                   SLOTFATHER_POLL='0.05', SLOTFATHER_POLL_MAX='0.1')
        release = self.tmp / 'release-old'
        command = 'import pathlib,sys,time; p=pathlib.Path(sys.argv[1]);\nwhile not p.exists(): time.sleep(0.02)'
        holder = subprocess.Popen([sys.executable, str(old), 'run', '-n', '1', '--label', 'old-client', '--',
                                   sys.executable, '-c', command, str(release)], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                entries = list((self.new / 'queue').glob('*.json'))
                if entries and json.loads(entries[0].read_text()).get('state') == 'held':
                    break
                if holder.poll() is not None:
                    self.fail('old holder exited: ' + str(holder.communicate()))
                time.sleep(0.02)
            else:
                self.fail('old client did not acquire its lease')
            before = {p.name: p.read_bytes() for p in (self.new / 'queue').glob('*.json')}
            result = self.run_install('--python', sys.executable)
            self.assertEqual(2, result.returncode, result.stdout + result.stderr)
            self.assertIn('no request priority', result.stderr)
            self.assertIn('drain', result.stderr)
            self.assertEqual(before, {p.name: p.read_bytes() for p in (self.new / 'queue').glob('*.json')})
            self.assertFalse((self.bin / 'slotfather').exists())
            self.assertFalse((self.home / '.local/lib').exists())
            self.assertFalse(self.old.exists())
            self.assertFalse(self.legacy.exists())
            self.assertIsNone(holder.poll(), 'the refused upgrade must not stop the old client')
            release.touch()
            output, error = holder.communicate(timeout=10)
            self.assertEqual(0, holder.returncode, output + error)
            result = self.run_install('--python', sys.executable)
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            current = subprocess.run([str(self.bin / 'slotfather'), 'status', '--json'], env=env,
                                     capture_output=True, text=True, timeout=10)
            self.assertEqual([], json.loads(current.stdout)['entries'])
            history = [json.loads(line) for line in (self.new / 'history.jsonl').read_text().splitlines()]
            old_history = next(row for row in history if row.get('label') == 'old-client')
            self.assertEqual('released', old_history['outcome'])
        finally:
            release.touch()
            if holder.poll() is None:
                import signal
                os.killpg(holder.pid, signal.SIGTERM)
            holder.communicate(timeout=10)

    def test_installing_identical_runtime_after_commit_refreshes_identity_without_rewriting_old_release(self):
        self.package()
        first = self.run_install('--python', sys.executable)
        self.assertEqual(0, first.returncode, first.stdout + first.stderr)
        read = subprocess.run([str(self.bin / 'slotfather')], env=self.env,
                              capture_output=True, text=True, check=True)
        original = json.loads(read.stdout)['version']
        supplied = {**original, 'commit': 'a' * 40, 'dirty': False}
        (self.source / '.slotfather-source.json').write_text(json.dumps(supplied))
        installed = self.run_install('--python', sys.executable)
        self.assertEqual(0, installed.returncode, installed.stdout + installed.stderr)
        read = subprocess.run([str(self.bin / 'slotfather')], env=self.env,
                              capture_output=True, text=True, check=True)
        self.assertEqual(supplied, json.loads(read.stdout)['version'])
        versions = [json.loads(path.read_text()) for path in
                    (self.home / '.local/lib/slotfather/releases').glob('*/slotfather/version.json')]
        self.assertCountEqual([original, supplied], versions)

    def test_system_release_is_readable_by_the_service_user_and_not_writable_by_other_users(self):
        self.package()
        result = self.run_install('--python', sys.executable, '--bin', str(self.tmp / 'system-bin'))
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        releases = self.tmp / 'lib/slotfather/releases'
        release = next(releases.iterdir())
        self.assertEqual(0o755, release.stat().st_mode & 0o777)
        for path in release.rglob('*'):
            self.assertEqual(0o755 if path.is_dir() else 0o644, path.stat().st_mode & 0o777,
                             f'{path}: service users must read code but cannot replace it')

    def _install_version(self, tag: str, *, broken: str | None = None) -> subprocess.CompletedProcess[str]:
        package = self.source / 'src' / 'slotfather'
        if not package.exists():
            self.package()
        if broken == 'version':
            body = (
                'import sys\n'
                'def main():\n'
                '    if "--version" in sys.argv:\n'
                '        print("broken version", file=sys.stderr)\n'
                '        return 1\n'
                '    print("{}")\n'
                '    return 0\n'
            )
        elif broken == 'capabilities':
            body = (
                'import sys\n'
                'def main():\n'
                '    if "capabilities" in sys.argv:\n'
                '        print("not-json")\n'
                '        return 0\n'
                '    print("slotfather 0.1.0")\n'
                '    return 0\n'
            )
        else:
            body = (
                'from pathlib import Path\nimport json, sys\nfrom . import config\n'
                'def main():\n'
                f'    if "--version" in sys.argv:\n        print("slotfather 0.1.0-{tag}")\n        return 0\n'
                f'    print(json.dumps({{"v": 1, "tag": {tag!r}, "state": config.DEFAULT_DIR, '
                '"cgroup": config.DEFAULT_CGROUP, '
                '"version": json.loads(Path(__file__).with_name("version.json").read_text())}))\n'
                '    return 0\n'
            )
        (package / 'cli.py').write_text(body)
        return self.run_install('--python', sys.executable)

    def test_failed_smoke_check_swaps_nothing(self):
        first = self._install_version('v1')
        self.assertEqual(0, first.returncode, first.stdout + first.stderr)
        releases_root = self.home / '.local/lib/slotfather/releases'
        current_link = self.home / '.local/lib/slotfather/current'
        initial_releases = {p.name for p in releases_root.iterdir()}
        initial_current = current_link.resolve()
        before = {
            name: (self.bin / name).read_bytes() for name in ('slotfather', 'slotfather-stats', 'slotfather-sweep')
        }
        for broken in ('version', 'capabilities'):
            with self.subTest(broken=broken):
                failed = self._install_version(f'bad-{broken}', broken=broken)
                self.assertEqual(2, failed.returncode, failed.stdout + failed.stderr)
                self.assertIn('smoke check failed', failed.stderr)
                after = {name: (self.bin / name).read_bytes() for name in before}
                self.assertEqual(before, after, 'existing wrappers must stay untouched when smoke fails')
                self.assertEqual(initial_current, current_link.resolve(), 'current symlink must stay on v1')
                self.assertEqual(
                    initial_releases,
                    {p.name for p in releases_root.iterdir()},
                    'broken staged release and .pending dirs must be cleaned up',
                )

    def test_wrapper_swap_failure_restores_previous_set(self):
        import importlib.util
        first = self._install_version('v1')
        self.assertEqual(0, first.returncode, first.stdout + first.stderr)
        current_link = self.home / '.local/lib/slotfather/current'
        initial_current = current_link.resolve()
        before = {
            name: (self.bin / name).read_bytes() for name in ('slotfather', 'slotfather-stats', 'slotfather-sweep')
        }
        spec = importlib.util.spec_from_file_location('slotfather_swap_test', self.source / 'install.py')
        assert spec and spec.loader
        module: Any = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        original_write_launcher = module.write_launcher
        calls = 0

        def fail_on_second(target: Path, payload: str | bytes, mode: int = 0o755) -> None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError('disk full on second wrapper')
            original_write_launcher(target, payload, mode=mode)

        module.write_launcher = fail_on_second
        (self.source / 'src/slotfather/cli.py').write_text(
            'import json, sys\ndef main():\n'
            '    print("slotfather 0.1.0-v2" if "--version" in sys.argv else json.dumps({"v": 1, "tag": "v2"}))\n'
            '    return 0\n')
        with self.assertRaises(module.InstallError) as ctx:
            module.install(self.home, self.source / 'slotfather', sys.executable)
        self.assertIn('restored previous commands', str(ctx.exception))
        after = {name: (self.bin / name).read_bytes() for name in before}
        self.assertEqual(before, after, 'first swapped wrapper must be rolled back on second failure')
        self.assertEqual(initial_current, current_link.resolve(), 'current symlink must be rolled back on failure')
        self.assertEqual([], list((self.home / '.local/lib/slotfather/releases').glob('.pending-*')))

    def test_prefix_option_stages_provenance_zero_symlinks_and_survives_source_removal(self):
        self.package()
        provenance = json.dumps({"v": 1, "origin": "test-prefix"}) + "\n"
        (self.source / "PROVENANCE.json").write_text(provenance, encoding="utf-8")
        bad = self.run_install("--prefix", "relative/prefix")
        self.assertEqual(2, bad.returncode)
        self.assertIn("--prefix takes an absolute directory", bad.stderr)

        prefix = self.tmp / "custom-prefix"
        result = self.run_install("--python", sys.executable, "--prefix", str(prefix))
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        current = prefix / "lib/slotfather/current"
        self.assertTrue(current.is_symlink())
        release = current.resolve()
        self.assertEqual((prefix / "lib/slotfather/releases").resolve(), release.parent)
        self.assertFalse(any(p.is_symlink() for p in release.rglob("*")), "staged release must contain 0 symlinks")
        self.assertEqual(provenance, (release / "slotfather" / "PROVENANCE.json").read_text(encoding="utf-8"))
        shutil.rmtree(self.source)

        version_out = subprocess.run(
            [str(prefix / "bin/slotfather"), "--version"],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(0, version_out.returncode, version_out.stderr)
        caps_out = subprocess.run(
            [str(prefix / "bin/slotfather"), "capabilities", "--json"],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(0, caps_out.returncode, caps_out.stderr)
        self.assertIsInstance(json.loads(caps_out.stdout), dict)

    def test_rollback_restores_previous_release_and_refuses_when_none_left(self):
        self.assertEqual(0, self._install_version('v1').returncode)
        self.assertEqual(0, self._install_version('v2').returncode)
        current = subprocess.run(
            [str(self.bin / 'slotfather'), '--version'], env=self.env, capture_output=True, text=True, check=True
        )
        self.assertIn('v2', current.stdout)
        rolled = self.run_install('--rollback')
        self.assertEqual(0, rolled.returncode, rolled.stdout + rolled.stderr)
        self.assertIn('Rolled back', rolled.stdout)
        after = subprocess.run(
            [str(self.bin / 'slotfather'), '--version'], env=self.env, capture_output=True, text=True, check=True
        )
        self.assertIn('v1', after.stdout)
        again = self.run_install('--rollback')
        self.assertEqual(2, again.returncode)
        self.assertIn('no previous release', again.stderr)

    def test_prune_keeps_current_previous_and_in_use_releases(self):
        self.assertEqual(0, self._install_version('v1').returncode)
        releases = self.home / '.local/lib/slotfather/releases'
        r1 = next(releases.iterdir())
        self.assertEqual(0, self._install_version('v2').returncode)
        r2 = next(p for p in releases.iterdir() if p != r1)
        self.assertEqual(0, self._install_version('v3').returncode)
        r3 = next(p for p in releases.iterdir() if p not in (r1, r2))
        self.assertEqual(0, self._install_version('v4').returncode)
        r4 = next(p for p in releases.iterdir() if p not in (r1, r2, r3))
        # Start a live process running from r1 (older than previous=r3, current=r4); r2 is unused and should be pruned.
        holder = subprocess.Popen([sys.executable, '-c', f'import time; _ = {str(r1)!r}; time.sleep(60)'])
        self.addCleanup(lambda: (holder.terminate(), holder.wait()))
        pruned = self.run_install('--prune')
        self.assertEqual(0, pruned.returncode, pruned.stdout + pruned.stderr)
        remaining = {p.name for p in releases.iterdir() if p.is_dir()}
        self.assertEqual({r1.name, r3.name, r4.name}, remaining)
        self.assertFalse(r2.exists(), 'unused older release must be pruned')
        self.assertIn('spared 1 in-use', pruned.stdout)

    def test_uninstall_removes_commands_and_releases_and_preserves_state(self):
        self.assertEqual(0, self._install_version('v1').returncode)
        (self.new / 'capacity.json').write_text('{"slots":5}\n')
        result = self.run_install('--uninstall')
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        for name in ('slotfather', 'slotfather-stats', 'slotfather-sweep'):
            self.assertFalse((self.bin / name).exists())
        self.assertFalse((self.home / '.local/lib/slotfather').exists())
        self.assertEqual('{"slots":5}\n', (self.new / 'capacity.json').read_text(), 'queue state must stay')

    def test_uninstall_unlinks_current_when_live_release_is_spared(self):
        self.assertEqual(0, self._install_version('v1').returncode)
        releases = self.home / '.local/lib/slotfather/releases'
        r1 = next(releases.iterdir())
        holder = subprocess.Popen([sys.executable, '-c', f'import time; _ = {str(r1)!r}; time.sleep(60)'])
        self.addCleanup(lambda: (holder.terminate(), holder.wait()))
        self.assertEqual(0, self._install_version('v2').returncode)
        r2 = next(p for p in releases.iterdir() if p != r1)
        current = self.home / '.local/lib/slotfather/current'
        self.assertEqual(r2.resolve(), current.resolve())

        result = self.run_install('--uninstall')
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertTrue(r1.is_dir(), 'in-use release must be spared')
        self.assertFalse(r2.exists(), 'unused current release must be removed')
        self.assertFalse(os.path.lexists(current), 'current symlink must not remain dangling after uninstall')

    def test_prune_keeps_current_target_without_history_and_with_custom_bin(self):
        package = self.package()
        prefix = self.tmp / 'custom-prefix'
        custom_bin = self.tmp / 'elsewhere-bin'
        first = self.run_install('--python', sys.executable, '--prefix', str(prefix), '--bin', str(custom_bin))
        self.assertEqual(0, first.returncode, first.stdout + first.stderr)
        releases = prefix / 'lib/slotfather/releases'
        r1 = next(releases.iterdir())
        (package / 'marker.py').write_text('TAG = "v2"\n', encoding='utf-8')
        second = self.run_install('--python', sys.executable, '--prefix', str(prefix), '--bin', str(custom_bin))
        self.assertEqual(0, second.returncode, second.stdout + second.stderr)
        r2 = next(p for p in releases.iterdir() if p != r1)
        # Drop history.json and run --prune with --prefix only (default prefix/bin has no wrappers).
        (prefix / 'lib/slotfather/history.json').unlink()
        pruned = self.run_install('--prefix', str(prefix), '--prune')
        self.assertEqual(0, pruned.returncode, pruned.stdout + pruned.stderr)
        self.assertTrue(r2.is_dir(), 'current symlink target must be protected from --prune')
        self.assertEqual(r2.resolve(), (prefix / 'lib/slotfather/current').resolve())
        self.assertFalse(r1.exists(), 'unreferenced older release should be pruned')

    def test_sibling_common_changes_update_source_digest_without_src_symlink(self):
        self.package()
        # Replace src/fathers_common symlink and sibling ../common symlink with an isolated copy.
        (self.source / 'src' / 'fathers_common').unlink()
        sibling_root = self.source.parent / 'common'
        if sibling_root.is_symlink():
            sibling_root.unlink()
        elif sibling_root.exists():
            shutil.rmtree(sibling_root)
        sibling_common = sibling_root / 'fathers_common'
        shutil.copytree(ROOT.parent / 'common' / 'fathers_common', sibling_common)
        self.addCleanup(lambda: shutil.rmtree(self.source.parent / 'common', ignore_errors=True))

        first = self.run_install('--python', sys.executable)
        self.assertEqual(0, first.returncode, first.stdout + first.stderr)
        releases = self.home / '.local/lib/slotfather/releases'
        r1 = (self.home / '.local/lib/slotfather/current').resolve()

        (sibling_common / 'marker.py').write_text('MARKER = 1\n', encoding='utf-8')
        second = self.run_install('--python', sys.executable)
        self.assertEqual(0, second.returncode, second.stdout + second.stderr)
        r2 = (self.home / '.local/lib/slotfather/current').resolve()
        self.assertNotEqual(r1.name, r2.name, 'editing ../common/fathers_common must change source_sha256/release_name')
        self.assertEqual({r1.name, r2.name}, {p.name for p in releases.iterdir() if p.is_dir()})
