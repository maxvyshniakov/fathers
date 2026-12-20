"""Focused tests for `lanefather settings` contract edge cases (F6)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

PACKAGE = Path(__file__).resolve().parent.parent


class SettingsContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lanefather-settings-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.settings_file = self.tmp / "settings.json"
        self.env = {
            k: v for k, v in os.environ.items()
            if not k.startswith(("LANEFATHER_", "STRAYLIGHT_"))
        }
        self.env["PYTHONPATH"] = str(PACKAGE)
        self.env["HOME"] = str(self.tmp)
        self.env["LANEFATHER_SETTINGS"] = str(self.settings_file)
        self.env["LANEFATHER_REGISTRY"] = str(self.tmp / "projects.json")
        self.env["LANEFATHER_EVENTS"] = str(self.tmp / "events.jsonl")

    def run_cli(self, *args: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = dict(self.env, **(extra_env or {}))
        return subprocess.run(
            [sys.executable, "-m", "lanefather", *args],
            cwd=self.tmp,
            env=env,
            capture_output=True,
            text=True,
        )

    def test_corrupt_and_newer_version_files_refuse_with_exit_5_without_overwriting(self) -> None:
        for label, content in (("corrupt", "{not-json"), ("newer-v", '{"v": 99, "settings": {}}\n')):
            with self.subTest(label=label):
                self.settings_file.write_text(content, encoding="utf-8")
                res = self.run_cli("settings", "set", "slots.priority.gate", "batch", "--json")
                self.assertEqual(res.returncode, 5, res.stdout + res.stderr)
                data = json.loads(res.stdout)
                self.assertEqual(data["v"], 1)
                self.assertFalse(data["ok"])
                self.assertEqual(self.settings_file.read_text(encoding="utf-8"), content)

    def test_unknown_keys_preserved_and_file_mode_is_0600(self) -> None:
        self.settings_file.write_text(
            json.dumps({"v": 1, "settings": {"future.knob": "keep-me"}}) + "\n",
            encoding="utf-8",
        )
        res = self.run_cli("settings", "set", "slots.priority.gate", "batch", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        saved_doc = json.loads(self.settings_file.read_text(encoding="utf-8"))
        self.assertEqual(saved_doc["settings"]["future.knob"], "keep-me")
        self.assertEqual(saved_doc["settings"]["slots.priority.gate"], "batch")
        self.assertEqual(stat.S_IMODE(self.settings_file.stat().st_mode), 0o600)

    def test_unwritable_settings_path_returns_structured_exit_5(self) -> None:
        blocker = self.tmp / "not-a-dir"
        blocker.write_text("file\n", encoding="utf-8")
        bad_path = blocker / "settings.json"
        res = self.run_cli(
            "settings", "set", "slots.priority.gate", "batch", "--json",
            extra_env={"LANEFATHER_SETTINGS": str(bad_path)},
        )
        self.assertEqual(res.returncode, 5, res.stdout + res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["v"], 1)
        self.assertFalse(data["ok"])

    def test_reset_all_and_key_mutually_exclusive_and_env_override_enforced(self) -> None:
        both = self.run_cli("settings", "reset", "--all", "slots.priority.gate", "--json")
        self.assertEqual(both.returncode, 2, both.stdout + both.stderr)

        env_reset = self.run_cli(
            "settings", "reset", "slots.priority.gate", "--json",
            extra_env={"LANEFATHER_PRIORITY_GATE": "interactive"},
        )
        self.assertEqual(env_reset.returncode, 5, env_reset.stdout + env_reset.stderr)

        env_check = self.run_cli(
            "settings", "check", "slots.priority.gate", "batch", "--json",
            extra_env={"LANEFATHER_PRIORITY_GATE": "interactive"},
        )
        self.assertEqual(env_check.returncode, 5, env_check.stdout + env_check.stderr)


if __name__ == "__main__":
    unittest.main()
