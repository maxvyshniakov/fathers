"""Tests for `lanefather status`, `lanefather settings`, `lanefather capabilities`, and `lanefather version`."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

PACKAGE = Path(__file__).resolve().parent.parent


class StatusAndSettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lanefather-sys-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.env = {
            k: v for k, v in os.environ.items()
            if not k.startswith(("LANEFATHER_", "STRAYLIGHT_"))
        }
        self.env["PYTHONPATH"] = str(PACKAGE)
        self.env["HOME"] = str(self.tmp)
        self.env["LANEFATHER_REGISTRY"] = str(self.tmp / "projects.json")
        self.env["LANEFATHER_EVENTS"] = str(self.tmp / "events.jsonl")
        self.env["LANEFATHER_SETTINGS"] = str(self.tmp / "settings.json")

    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "lanefather", *args],
            cwd=self.tmp,
            env=self.env,
            capture_output=True,
            text=True,
        )

    def test_status_capabilities_version_json(self) -> None:
        st = self.run_cli("status", "--json")
        self.assertEqual(st.returncode, 0, st.stderr)
        st_data = json.loads(st.stdout)
        self.assertEqual(st_data["v"], 1)
        self.assertEqual(st_data["projects"], [])

        cap = self.run_cli("capabilities", "--json")
        self.assertEqual(cap.returncode, 0, cap.stderr)
        cap_data = json.loads(cap.stdout)
        self.assertEqual(cap_data["v"], 1)
        self.assertIn("review-tree.stamp", cap_data["capabilities"])
        self.assertIn("review-ui-tree.stamp", cap_data["capabilities"])
        self.assertEqual(cap_data["policy"]["review_ui_paths"], [])
        self.assertIn("verify.history", cap_data["capabilities"])
        self.assertIn("checks.steps.report", cap_data["capabilities"])
        self.assertIn("checks.steps.not-with", cap_data["capabilities"])

        ver = self.run_cli("version", "--json")
        self.assertEqual(ver.returncode, 0, ver.stderr)
        self.assertEqual(json.loads(ver.stdout)["v"], 1)

    def test_settings_show_check_set_conflict_reset(self) -> None:
        show = self.run_cli("settings", "--json")
        self.assertEqual(show.returncode, 0, show.stderr)
        data = json.loads(show.stdout)
        rev = data["revision"]
        keys = {row["key"] for row in data["settings"]}
        self.assertIn("slots.priority.gate", keys)

        checked = self.run_cli("settings", "check", "slots.priority.gate", "interactive", "--json")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertTrue(json.loads(checked.stdout)["valid"])

        updated = self.run_cli("settings", "set", "slots.priority.gate", "batch", "--revision", rev, "--json")
        self.assertEqual(updated.returncode, 0, updated.stderr)
        new_data = json.loads(updated.stdout)
        by_key = {row["key"]: row["value"] for row in new_data["settings"]}
        self.assertEqual(by_key["slots.priority.gate"], "batch")

        # Stale revision returns exit 3 (conflict).
        stale = self.run_cli("settings", "set", "slots.priority.gate", "normal", "--revision", rev, "--json")
        self.assertEqual(stale.returncode, 3)

        reset = self.run_cli("settings", "reset", "--all", "--json")
        self.assertEqual(reset.returncode, 0, reset.stderr)
        reset_by_key = {row["key"]: row["value"] for row in json.loads(reset.stdout)["settings"]}
        self.assertEqual(reset_by_key["slots.priority.gate"], "project")


if __name__ == "__main__":
    unittest.main()
