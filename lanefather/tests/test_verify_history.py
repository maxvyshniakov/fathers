"""Tests for `lanefather.verify`: report parsing, failure classification, and verify-history flake logging."""
from __future__ import annotations

from pathlib import Path
import shutil
import sys
import tempfile
import unittest

PACKAGE = Path(__file__).resolve().parent.parent
if str(PACKAGE) not in sys.path:
    sys.path.insert(0, str(PACKAGE))

from lanefather import config, state, verify  # noqa: E402


class VerifyHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lanefather-vh-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.store = state.Store(config.Config(), directory=self.tmp / "state")

    def test_record_verify_history_flags_same_tree_red_to_green_flake(self) -> None:
        tree_a = "a" * 40
        tree_b = "b" * 40

        first = verify.record_verify_history(
            self.store,
            tree_a,
            [
                {"id": "unit", "status": "failed", "seconds": 1.25, "failed_tests": ["test_alpha"]},
                {"id": "lint", "status": "passed", "seconds": 0.4},
            ],
            ts="2026-12-20T10:00:00Z",
        )
        self.assertEqual(len(first), 2)
        self.assertFalse(first[0]["flake"])
        self.assertEqual(first[0]["failed_tests"], ["test_alpha"])
        self.assertFalse(first[1]["flake"])

        # Re-running the same tree where `unit` now passes flags `flake=True`.
        second = verify.record_verify_history(
            self.store,
            tree_a,
            [
                {"id": "unit", "status": "passed", "seconds": 1.1},
                {"id": "lint", "status": "passed", "seconds": 0.3},
            ],
            ts="2026-12-20T10:01:00Z",
        )
        self.assertTrue(second[0]["flake"])
        self.assertFalse(second[1]["flake"])

        # A different tree passing is NOT a flake.
        third = verify.record_verify_history(
            self.store,
            tree_b,
            [{"id": "unit", "status": "passed", "seconds": 1.0}],
            ts="2026-12-20T10:02:00Z",
        )
        self.assertFalse(third[0]["flake"])

        all_entries = verify.read_verify_history(self.store)
        self.assertEqual(len(all_entries), 5)
        self.assertEqual(all_entries[2]["v"], 1)
        self.assertTrue(all_entries[2]["flake"])

    def test_report_of_and_is_executed_failure(self) -> None:
        report_file = self.tmp / "report.json"
        report_file.write_text('{"v": 1, "checks": [{"id": "a", "status": "failed"}]}\n', encoding="utf-8")
        paths, parsed = verify.report_of(f"Running...\nVerification report: {report_file}\n")
        self.assertEqual(paths, [report_file])
        assert parsed is not None
        self.assertEqual(parsed["checks"][0]["id"], "a")

        self.assertFalse(verify.is_executed_failure({"status": "passed"}))
        self.assertFalse(verify.is_executed_failure({"status": "blocked"}))
        self.assertTrue(verify.is_executed_failure({"status": "failed"}))
        self.assertTrue(verify.is_executed_failure({"status": "cancelled"}))
        self.assertTrue(verify.is_executed_failure({"status": "unknown", "timed_out": True}))


if __name__ == "__main__":
    unittest.main()
