"""install.py: an immutable release, an atomic entry point on this interpreter, refusals for virtual environments and
old Pythons; a running dashboard can tell a newer install (↻)."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any
import unittest
from unittest import mock

from helpers import ROOT


def installer() -> Any:
    spec = importlib.util.spec_from_file_location("godfather_install", ROOT / "install.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class InstallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.tool = installer()

    def install(self) -> Path:
        return self.tool.install(self.home, ROOT, sys.executable)

    def test_the_command_runs_the_release_on_this_interpreter(self) -> None:
        release = self.install()
        entry = self.home / ".local/bin/godfather"
        text = entry.read_text()
        self.assertTrue(text.startswith("#!" + sys.executable + "\n"))
        self.assertIn(repr(str(release)), text)
        self.assertEqual(self.home / ".local/lib/godfather/releases", release.parent)
        for name in ("app.py", "tui.py", "views/overview.py", "adapters/slotfather.py",
                     "version.json", "CHANGELOG.md"):
            self.assertTrue((release / "godfather" / name).is_file(), name)
        self.assertTrue((release / "fathers_common" / "errors.py").is_file())
        self.assertEqual((ROOT.parent / "common" / "eventcheck.py").read_bytes(),
                         (release / "eventcheck.py").read_bytes())
        self.assertFalse(any(release.rglob("__pycache__")))
        result = subprocess.run([str(entry), "--version"], capture_output=True, text=True,
                                env={"PATH": "/usr/bin:/bin", "HOME": str(self.home)})
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertRegex(result.stdout, r"^godfather 0\.1\.0 \([0-9a-f]{7}(\+dirty)?\) source [0-9a-f]{64}\n$")
        once = subprocess.run([str(entry), "--once", "--width", "80", "--height", "12"], capture_output=True,
                              text=True, env={"PATH": "/usr/bin:/bin", "HOME": str(self.home)})
        self.assertEqual(1, once.returncode, "no tool: the frame says so, the exit code too")
        self.assertIn("No tool found", once.stdout)

    def test_a_reinstall_reuses_an_identical_release_and_replaces_the_entry_atomically(self) -> None:
        first = self.install()
        entry = self.home / ".local/bin/godfather"
        inode = entry.stat().st_ino
        replaced: list[tuple[str, str]] = []
        real = os.replace

        def spy(source: Any, target: Any) -> None:
            replaced.append((str(source), str(target)))
            real(source, target)

        with mock.patch.object(self.tool.os, "replace", spy):
            second = self.install()
        self.assertEqual(first, second, "the same bytes: the same release")
        self.assertEqual([str(entry)], [target for _, target in replaced], "only the entry point is renamed in")
        self.assertNotEqual(inode, entry.stat().st_ino, "a new file renamed over the old one, never rewritten")
        self.assertEqual([], [path for path in entry.parent.iterdir() if path.name.startswith(".godfather-")])

    def test_a_changed_release_with_the_same_identity_is_refused(self) -> None:
        release = self.install()
        for target in (release / "godfather" / "tui.py", release / "fathers_common" / "errors.py",
                       release / "eventcheck.py"):
            original = target.read_bytes()
            target.write_text("tampered")
            try:
                with self.assertRaisesRegex(self.tool.InstallError, "immutable installed release differs"):
                    self.install()
            finally:
                target.write_bytes(original)

    def test_a_running_dashboard_tells_a_newer_install(self) -> None:
        from godfather import version

        release = self.install()
        entry = self.home / ".local/bin/godfather"
        digest = (release / "godfather" / "version.json").read_text()
        self.assertIn(str(version.installed_source(str(entry))), digest)
        self.assertIsNone(version.installed_source(str(self.home / "missing")))

    def test_a_virtual_environment_interpreter_is_refused(self) -> None:
        with (
            mock.patch.object(self.tool.sys, "prefix", "/venv"),
            mock.patch.object(self.tool.sys, "base_prefix", "/usr"),
            self.assertRaisesRegex(self.tool.InstallError, "virtual environment"),
        ):
            self.tool.interpreter()

    def test_python_310_is_refused(self) -> None:
        old = self.home / "python3.10"
        old.write_text("#!/bin/sh\necho 3.10\n")
        old.chmod(0o755)
        with self.assertRaisesRegex(self.tool.InstallError, "is Python 3.10; godfather needs 3.11 or later"):
            self.tool.interpreter(str(old))

    def test_a_virtual_environment_named_with_python_is_refused_too(self) -> None:
        venv = self.home / "python3"
        venv.write_text("#!/bin/sh\necho 3.12 True\n")
        venv.chmod(0o755)
        with self.assertRaisesRegex(self.tool.InstallError, "belongs to a virtual environment"):
            self.tool.interpreter(str(venv))

    def test_a_release_path_with_a_quote_still_tells_a_newer_install(self) -> None:
        from godfather import version

        release = self.home / "it's" / "release"
        (release / "godfather").mkdir(parents=True)
        (release / "godfather" / "version.json").write_text('{"source_sha256": "abc"}')
        entry = self.home / "entry"
        entry.write_bytes(self.tool.wrapper(release, sys.executable))
        self.assertEqual("abc", version.installed_source(str(entry)))

    def test_options_are_checked(self) -> None:
        for argv in (["--bin"], ["--python", "a", "--python", "b"], ["--user", "x"]):
            with self.subTest(argv=argv), self.assertRaises(self.tool.InstallError):
                self.tool.options(argv)
        result = subprocess.run([sys.executable, str(ROOT / "install.py"), "--bin", "relative"], capture_output=True,
                                text=True, env={"PATH": "/usr/bin:/bin", "HOME": str(self.home)})
        self.assertEqual(2, result.returncode)
        self.assertIn("--bin takes an absolute directory", result.stderr)

    def test_installed_events_validates_after_checkout_is_deleted(self) -> None:
        checkout = self.home / "checkout"
        pkg = checkout / "godfather"
        common = checkout / "common"
        shutil.copytree(ROOT / "src", pkg / "src", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copyfile(ROOT / "install.py", pkg / "install.py")
        shutil.copyfile(ROOT / "CHANGELOG.md", pkg / "CHANGELOG.md")
        if (ROOT / "LICENSE").is_file():
            shutil.copyfile(ROOT / "LICENSE", pkg / "LICENSE")
        common.mkdir(parents=True)
        shutil.copyfile(ROOT.parent / "common" / "eventcheck.py", common / "eventcheck.py")

        self.tool.install(self.home, pkg, sys.executable)
        shutil.rmtree(checkout)

        fixtures = self.home / "fixtures"
        (fixtures / "slotfather").mkdir(parents=True)
        (fixtures / "host.json").write_text(json.dumps({"host": "mbp"}))
        (fixtures / "slotfather" / "replies.json").write_text(json.dumps({
            "capabilities --json": {
                "code": 0,
                "json": {
                    "v": 1,
                    "tool": "slotfather",
                    "version": "0.9.0",
                    "dashboard": {
                        "v": 1,
                        "tag": "slot",
                        "snapshot": {"argv": ["status", "--json"], "versions": [1]},
                        "events": {"path": "/fixture/slotfather/events.jsonl", "versions": [1]},
                    },
                },
            },
        }))
        valid_event = json.dumps({
            "v": 1,
            "time": "2026-11-12T02:24:10.000Z",
            "host": "mbp",
            "source": "slotfather",
            "kind": "lease.granted",
            "subject": {"type": "request", "id": "r1"},
            "actor": {"type": "tool"},
            "details": {"waited": 0},
        }) + "\n"
        invalid_event = json.dumps({"v": 1, "kind": "bad"}) + "\n"
        (fixtures / "slotfather" / "events.jsonl").write_text(valid_event + invalid_event)

        entry = self.home / ".local/bin/godfather"
        result = subprocess.run(
            [str(entry), "events"],
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin", "HOME": str(self.home), "GODFATHER_FIXTURES": str(fixtures), "TZ": "UTC"},
            timeout=30,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("lease.granted", result.stdout)
        self.assertNotIn("bad", result.stdout)


if __name__ == "__main__":
    unittest.main()
