"""Tests for `lanefather.verify`: report parsing, failure classification, and verify-history flake logging."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

from support import path_without_slotfather

PACKAGE = Path(__file__).resolve().parent.parent
if str(PACKAGE) not in sys.path:
    sys.path.insert(0, str(PACKAGE))

from lanefather import config, gitops, stamp, state, verify  # noqa: E402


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

    def test_red_green_green_flags_only_the_first_recovery_green_as_flake(self) -> None:
        tree = "c" * 40
        r1 = verify.record_verify_history(
            self.store, tree, [{"id": "unit", "status": "failed", "seconds": 1.0}], ts="2026-12-20T10:00:00Z"
        )
        r2 = verify.record_verify_history(
            self.store, tree, [{"id": "unit", "status": "passed", "seconds": 1.0}], ts="2026-12-20T10:01:00Z"
        )
        r3 = verify.record_verify_history(
            self.store, tree, [{"id": "unit", "status": "passed", "seconds": 1.0}], ts="2026-12-20T10:02:00Z"
        )
        self.assertFalse(r1[0]["flake"])
        self.assertTrue(r2[0]["flake"])
        self.assertFalse(r3[0]["flake"], "second consecutive green must not be flagged as a flake")

    def _record(self, *rows: dict[str, object], tree: str = "d" * 40) -> list[dict[str, object]]:
        return verify.record_verify_history(self.store, tree, list(rows))

    def test_flake_row_carries_the_failing_tests_of_every_red_run_since_the_last_green(self) -> None:
        self._record({"id": "unit", "status": "failed", "failed_tests": ["old"]})
        self._record({"id": "unit", "status": "passed"})
        self._record({"id": "unit", "status": "failed", "failed_tests": ["a", "b"]})
        self._record({"id": "unit", "status": "failed", "failed_tests": ["b", "c"]})
        flake = self._record({"id": "unit", "status": "passed"})[0]
        self.assertTrue(flake["flake"])
        self.assertEqual(flake["failed_tests"], ["a", "b", "c"])
        self.assertNotIn("cause", flake)
        self.assertEqual(verify.tree_flakes(self.store, {"d" * 40}), [flake])
        self.assertEqual(verify.tree_flakes(self.store, {"e" * 40}), [])
        self.assertIn("unit failed, then passed on the same tree dddddddddd: a; b; c", verify.flake_line(flake))

    def test_a_malformed_history_row_is_skipped_and_its_optional_fields_are_dropped(self) -> None:
        tree = "d" * 40
        row = {"v": 1, "flake": True, "check": "unit", "tree": tree}
        rows: list[dict[str, object]] = [
            {**row, "failed_tests": ["a", 3, ["b"]], "cause": ["infra"]},
            {**row, "check": "lint", "failed_tests": "abc", "cause": "infra"},
            {**row, "tree": ["bad"]}, {**row, "tree": {"a": 1}}, {**row, "tree": None}, {**row, "check": ["unit"]},
        ]
        path = self.store.verify_history_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(item) + "\n" for item in rows), encoding="utf-8")
        found = verify.tree_flakes(self.store, {tree})
        self.assertEqual([(item["check"], item["failed_tests"], item.get("cause")) for item in found],
                         [("unit", ["a"], None), ("lint", [], "infra")])
        self.assertIn("unit failed, then passed on the same tree dddddddddd: a", verify.flake_line(found[0]))

    def test_cancelled_and_unrun_checks_neither_make_a_flake_nor_hide_one(self) -> None:
        self._record({"id": "stopped", "status": "cancelled"}, {"id": "red", "status": "failed"})
        self._record({"id": "red", "status": "cancelled"}, {"id": "red", "status": "unrun"})
        after = self._record({"id": "stopped", "status": "passed"}, {"id": "red", "status": "passed"})
        self.assertEqual([row["flake"] for row in after], [False, True])

    def test_timeouts_are_labelled_infra_and_a_real_failure_among_them_is_not(self) -> None:
        red = self._record({"id": "slow", "status": "failed", "timed_out": True},
                           {"id": "mixed", "status": "failed", "timed_out": True})
        self.assertEqual([row.get("cause") for row in red], ["infra", "infra"])
        self._record({"id": "mixed", "status": "failed", "failed_tests": ["t"]})
        green = self._record({"id": "slow", "status": "passed"}, {"id": "mixed", "status": "passed"})
        self.assertEqual([(row["flake"], row.get("cause")) for row in green], [(True, "infra"), (True, None)])
        self.assertIn("slow timed out (infra), then passed", verify.flake_line(green[0]))

    def test_dirty_working_tree_fix_is_not_flagged_as_same_tree_flake(self) -> None:
        import os
        import subprocess
        import sys

        repo = self.tmp / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=repo, check=True, capture_output=True)
        (repo / "flag.txt").write_text("bad\n", encoding="utf-8")
        (repo / ".lanefather.toml").write_text(
            'project = "dirty-test"\n'
            '[[checks.steps]]\n'
            'name = "unit"\n'
            'command = ["python3", "-c", "import pathlib, sys; sys.exit(0 if pathlib.Path(\'flag.txt\').read_text().strip() == \'good\' else 1)"]\n',
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

        env = {k: v for k, v in os.environ.items() if not k.startswith(("LANEFATHER_", "SLOTFATHER_"))}
        env["PATH"] = path_without_slotfather(self.tmp, env.get("PATH", ""))
        env["PYTHONPATH"] = str(PACKAGE)
        env["LANEFATHER_STATE"] = str(self.store.directory)
        env["LANEFATHER_REGISTRY"] = str(self.tmp / "projects.json")
        env["LANEFATHER_EVENTS"] = str(self.tmp / "events.jsonl")

        # 1. Clean tree fails.
        res1 = subprocess.run([sys.executable, "-m", "lanefather", "verify"], cwd=repo, env=env, capture_output=True, text=True)
        self.assertNotEqual(res1.returncode, 0)
        # 2. Fix the bug in the working tree WITHOUT committing (`HEAD^{tree}` is unchanged, working tree is dirty).
        (repo / "flag.txt").write_text("good\n", encoding="utf-8")
        res2 = subprocess.run([sys.executable, "-m", "lanefather", "verify"], cwd=repo, env=env, capture_output=True, text=True)
        self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)

        entries = verify.read_verify_history(self.store)
        self.assertEqual(len(entries), 2)
        self.assertFalse(entries[1]["flake"], "dirty working-tree fix must not be recorded as a same-tree flake")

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

    def test_non_string_status_and_id_are_not_coerced(self) -> None:
        # is_executed_failure rejects non-string status and non-bool timed_out.
        for bad_status in (123, True, ["failed"], {"s": "failed"}, None):
            self.assertFalse(verify.is_executed_failure({"status": bad_status}))
        for bad_timeout in ("true", 1, ["yes"]):
            self.assertFalse(verify.is_executed_failure({"status": "unknown", "timed_out": bad_timeout}))
        self.assertTrue(verify.is_executed_failure({"status": 123, "timed_out": True}))

        # record_verify_history skips non-string ids and maps non-string statuses to "unknown".
        written = verify.record_verify_history(
            self.store,
            "e" * 40,
            [
                {"id": 123, "status": "failed"},
                {"id": ["unit"], "status": "failed"},
                {"id": True, "status": "failed"},
                {"id": "num-status", "status": 42},
                {"id": "list-status", "status": ["failed"]},
                {"id": "bool-status", "status": True},
                {"id": "empty-status", "status": ""},
            ],
            ts="2026-12-20T10:00:00Z",
        )
        self.assertEqual(
            [(row["check"], row["status"]) for row in written],
            [
                ("num-status", "unknown"),
                ("list-status", "unknown"),
                ("bool-status", "unknown"),
                ("empty-status", "unknown"),
            ],
        )

    def test_run_verify_ignores_non_string_id_and_status_in_report(self) -> None:
        import subprocess

        repo = self.tmp / "repo-non-string"
        repo.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=repo, check=True, capture_output=True)

        report_path = self.tmp / "custom-report.json"
        report_payload = {
            "v": 1,
            "checks": [
                {"id": 123, "status": "failed"},
                {"id": ["list-id"], "status": "blocked"},
                {"id": True, "status": "failed"},
                {"id": "bad-status-list", "status": ["failed"]},
                {"id": "bad-status-int", "status": 99},
                {"id": "bad-status-blocked-list", "status": ["blocked"]},
                {"id": "real-blocked", "status": "blocked"},
                {"id": "real-failed", "status": "failed"},
            ],
        }
        report_path.write_text(json.dumps(report_payload), encoding="utf-8")
        verifier = repo / "verify.sh"
        verifier.write_text(f"#!/bin/sh\necho 'Verification report: {report_path}'\nexit 1\n", encoding="utf-8")
        verifier.chmod(0o755)
        (repo / ".lanefather.toml").write_text('project = "non-string"\n[checks]\nverify = "verify.sh"\n', encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

        project = config.load(repo / ".lanefather.toml")
        store = state.Store(project, directory=self.tmp / "run-state")
        outcome = verify.run_verify(repo, label="test", phase="gate", store=store)

        self.assertEqual(outcome.failed_checks, ["real-failed"])
        self.assertEqual(outcome.blocked_checks, ["real-blocked"])
        self.assertEqual(len(outcome.report_errors), 6)
        self.assertFalse(outcome.stamp["stamped"])
        history = verify.read_verify_history(store)
        by_check = {row["check"]: row["status"] for row in history}
        self.assertEqual(by_check, {
            "bad-status-list": "unknown",
            "bad-status-int": "unknown",
            "bad-status-blocked-list": "unknown",
            "real-blocked": "blocked",
            "real-failed": "failed",
        })

    def test_run_verify_exit_zero_with_malformed_row_does_not_stamp(self) -> None:
        import subprocess

        cases: list[tuple[str, dict[str, object]]] = [
            ("non-string-id", {"v": 1, "checks": [{"id": 123, "status": "blocked"}]}),
            ("non-string-status", {"v": 1, "checks": [{"id": "unit", "status": 99}]}),
            ("non-bool-timed-out", {"v": 1, "checks": [{"id": "unit", "status": "passed", "timed_out": "true"}]}),
        ]
        for name, payload in cases:
            with self.subTest(case=name):
                repo = self.tmp / f"repo-{name}"
                repo.mkdir()
                subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
                subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
                subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=repo, check=True, capture_output=True)

                report_path = self.tmp / f"{name}-report.json"
                report_path.write_text(json.dumps(payload), encoding="utf-8")
                verifier = repo / "verify.sh"
                verifier.write_text(f"#!/bin/sh\necho 'Verification report: {report_path}'\nexit 0\n", encoding="utf-8")
                verifier.chmod(0o755)
                (repo / ".lanefather.toml").write_text(
                    f'project = "{name}"\n[checks]\nverify = "verify.sh"\n', encoding="utf-8"
                )
                subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
                subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

                project = config.load(repo / ".lanefather.toml")
                store = state.Store(project, directory=self.tmp / f"state-{name}")
                outcome = verify.run_verify(repo, label="test", phase="gate", store=store)

                self.assertEqual(outcome.exit, 0)
                self.assertTrue(outcome.report_errors, f"expected report_errors for {name}")
                self.assertFalse(outcome.stamp["stamped"], f"{name} must not stamp the tree green")
                self.assertIn("malformed verification report", str(outcome.stamp["reason"]))
                checked = stamp.check_tree(str(repo), gitops.common_dir(repo), "HEAD", stamp_file=project.stamp_file)
                self.assertFalse(checked.verified, f"{name} must not write a verified-tree stamp")


if __name__ == "__main__":
    unittest.main()
