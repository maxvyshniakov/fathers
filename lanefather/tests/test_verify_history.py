"""Tests for `lanefather.verify`: report parsing, failure classification, and verify-history flake logging."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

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

    def test_unknown_failing_tests_are_null_with_the_reason_never_an_empty_list(self) -> None:
        tree = "d" * 40
        reason = "out/junit.xml is missing"
        unknown = {"id": "unit", "status": "failed", "failed_tests": None, "failed_tests_unknown": reason}
        red = verify.record_verify_history(self.store, tree, [
            unknown,
            {"id": "lint", "status": "failed", "failed_tests": [], "failed_tests_unknown": 7},
        ])
        self.assertEqual((red[0]["failed_tests"], red[0]["failed_tests_unknown"]), (None, reason))
        self.assertEqual(red[1]["failed_tests"], [])
        self.assertNotIn("failed_tests_unknown", red[1])

        green = {"id": "unit", "status": "passed"}
        flake = verify.record_verify_history(self.store, tree, [green])[0]
        self.assertEqual((flake["flake"], flake["failed_tests"], flake["failed_tests_unknown"]), (True, None, reason))
        for entry in (flake, *verify.tree_flakes(self.store, {tree})):
            self.assertIsNone(entry["failed_tests"])
            self.assertTrue(verify.flake_line(entry).endswith(f": failing tests unknown: {reason}"))
        # A pass that is no flake has no failing test, and a red run that names one makes the flake's names known.
        plain = verify.record_verify_history(self.store, tree, [green])[0]
        self.assertEqual(plain["failed_tests"], [])
        self.assertNotIn("failed_tests_unknown", plain)
        verify.record_verify_history(self.store, tree, [unknown])
        verify.record_verify_history(self.store, tree, [{"id": "unit", "status": "failed", "failed_tests": ["t"]}])
        named = verify.record_verify_history(self.store, tree, [green])[0]
        self.assertEqual(named["failed_tests"], ["t"])
        self.assertNotIn("failed_tests_unknown", named)

        path = verify.archive_report_summary(
            self.store, {"checks": [unknown]}, phase="verify", label="verify", tree=tree, clean=True, exit_code=1,
            seconds=1.0,
        )
        assert path is not None
        self.assertEqual(json.loads(path.read_text())["checks"], [unknown])

    def test_an_archived_summary_calls_tests_unknown_on_red_rows_only(self) -> None:
        statuses = ("failed", "error", "timed_out", "passed", "cancelled", "skipped", "blocked")
        path = verify.archive_report_summary(
            self.store, {"checks": [{"id": status, "status": status, "failed_tests_unknown": "r.xml is missing"}
                                    for status in statuses]},
            phase="verify", label="verify", tree="e" * 40, clean=True, exit_code=1, seconds=1.0,
        )
        assert path is not None
        self.assertEqual([row["id"] for row in json.loads(path.read_text())["checks"] if "failed_tests" in row
                          or "failed_tests_unknown" in row], ["failed", "error", "timed_out"])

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

    def test_only_a_lane_check_lease_is_yieldable(self) -> None:
        repo, bin_dir, calls = self.tmp / "repo-yield", self.tmp / "fake", self.tmp / "calls.jsonl"
        repo.mkdir()
        bin_dir.mkdir()
        shutil.copy(Path(__file__).parent / "fixtures" / "slotfather", bin_dir / "slotfather")
        (repo / ".lanefather.toml").write_text(
            'project = "yield"\n[[checks.steps]]\nname = "ok"\ncommand = ["true"]\n', encoding="utf-8")
        for args in (["init", "-b", "main"], ["add", "."],
                     ["-c", "user.name=T", "-c", "user.email=t@e.com", "commit", "-m", "init"]):
            subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
        store = state.Store(config.load(repo / ".lanefather.toml"), directory=self.tmp / "yield-state")
        env = {k: v for k, v in os.environ.items() if not k.startswith("SLOTFATHER_")}
        env.update(PATH=f"{bin_dir}{os.pathsep}{env['PATH']}", FAKE_SLOTFATHER_LOG=str(calls))
        for phase, priority, yieldable in (("check", "normal", True), ("gate", "interactive", False),
                                           ("perf", "batch", False)):
            with self.subTest(phase=phase), mock.patch.dict(os.environ, env, clear=True):
                calls.unlink(missing_ok=True)
                outcome = verify.run_verify(repo, label="test", phase=phase, store=store)
                self.assertEqual(outcome.exit, 0, outcome.log.read_text(encoding="utf-8"))
                rows = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]
                (run,) = [row["args"] for row in rows if row["command"] == "run"]
                self.assertEqual(run[run.index("--priority") + 1], priority)
                self.assertEqual("--yieldable" in run[:run.index("--")], yieldable)

    def test_archive_report_summary_compacts_fields_and_enforces_strict_types(self) -> None:
        tree = "a" * 40
        report: dict[str, object] = {
            "v": 1,
            "jobs": True,  # bool must not be coerced to int
            "environment": {"class": "prepare-failed", "exit": 1},
            "checks": [
                {
                    "id": "unit",
                    "suite": "tests",
                    "status": "passed",
                    "seconds": 3.4567,
                    "timed_out": False,
                    "log": "/tmp/deleted-worktree/unit.log",
                    "extra_blob": "should-be-dropped",
                },
                {
                    "id": "e2e",
                    "status": "failed",
                    "seconds": 12,
                    "timed_out": True,
                    "reused": "true",  # string must not be coerced to True
                    "failed_tests": ["test_one", 99, "test_two"],
                },
                {
                    "id": "cached-lint",
                    "status": "passed",
                    "seconds": 0.0,
                    "reused": True,
                },
                {
                    "id": "deploy-check",
                    "status": "blocked",
                    "seconds": True,  # bool must be omitted, not coerced to 0.0 or 1.0
                    "timed_out": "true",  # string must not become True
                    "reused": 1,  # int must not be coerced to True
                    "blocked_by": ["e2e", 123, ""],
                },
                {"id": "neg-time", "status": 42, "seconds": -5.0, "failed_tests": "not-a-list"},
                {"id": "nan-time", "status": "passed", "seconds": float("nan")},
                {"id": 123, "status": "failed", "seconds": 1.0},
                {"id": True, "status": "failed", "seconds": 1.0},
                {"id": "", "status": "failed", "seconds": 1.0},
                "not-a-dict",
            ],
        }
        path = verify.archive_report_summary(
            self.store,
            report,
            phase="gate",
            label="promote-1234567890",
            tree=tree,
            clean=True,
            exit_code=1,
            seconds=15.5,
            sha="1234567890",
            ts="2026-12-28T01:00:00Z",
        )
        assert path is not None
        self.assertTrue(path.is_file())
        self.assertEqual(path.parent, self.store.reports_dir)

        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["v"], 1)
        self.assertEqual(data["ts"], "2026-12-28T01:00:00Z")
        self.assertEqual(data["phase"], "gate")
        self.assertEqual(data["label"], "promote-1234567890")
        self.assertEqual(data["tree"], tree)
        self.assertTrue(data["clean"])
        self.assertEqual(data["exit"], 1)
        self.assertEqual(data["seconds"], 15.5)
        self.assertEqual(data["sha"], "1234567890")
        self.assertEqual(data["environment"], "prepare-failed")
        self.assertNotIn("jobs", data)
        self.assertEqual(
            data["checks"],
            [
                {"id": "unit", "suite": "tests", "status": "passed", "seconds": 3.457},
                {
                    "id": "e2e",
                    "status": "failed",
                    "seconds": 12.0,
                    "timed_out": True,
                    "failed_tests": ["test_one", "test_two"],
                },
                {"id": "cached-lint", "status": "passed", "seconds": 0.0, "reused": True},
                {"id": "deploy-check", "status": "blocked", "blocked_by": ["e2e"]},
                {"id": "neg-time", "status": "unknown"},
                {"id": "nan-time", "status": "passed"},
            ],
        )

        # Malformed files and symlinks in reports/ are skipped by read_report_summaries.
        (self.store.reports_dir / "00000000T000000_000000Z-corrupt-00000000.json").write_text("{bad json", encoding="utf-8")
        (self.store.reports_dir / "00000000T000001_000000Z-list-00000001.json").write_text("[1, 2]", encoding="utf-8")
        (self.store.reports_dir / "00000000T000002_000000Z-link-00000002.json").symlink_to(path)
        summaries = verify.read_report_summaries(self.store)
        self.assertEqual(summaries, [data])

    def test_archive_report_summary_prefers_report_jobs_over_caller_jobs(self) -> None:
        path = verify.archive_report_summary(
            self.store,
            {"v": 1, "jobs": 2, "checks": [{"id": "unit", "status": "passed", "seconds": 1.0}]},
            phase="gate",
            label="promote-jobs",
            tree="a" * 40,
            clean=True,
            exit_code=0,
            seconds=1.0,
            jobs=4,
            ts="2026-12-28T01:00:00Z",
        )
        assert path is not None
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["jobs"], 2)

    def test_archive_report_summary_pruning_safety_clock_stepback_foreign_files_and_symlink(self) -> None:
        import contextlib
        import io

        tree = "b" * 40
        self.store.reports_dir.mkdir(parents=True, exist_ok=True)
        foreign_old = self.store.reports_dir / "2025-notes.json"
        foreign_base = self.store.reports_dir / "baseline.json"
        foreign_old.write_text('{"note": "keep"}\n', encoding="utf-8")
        foreign_base.write_text('{"baseline": true}\n', encoding="utf-8")

        # Write a newer-timestamped summary first, then a clock-stepped-back summary with max_reports=1.
        newer = verify.archive_report_summary(
            self.store,
            {"v": 1, "checks": [{"id": "newer", "status": "passed", "seconds": 1.0}]},
            phase="verify",
            label="verify-newer",
            tree=tree,
            clean=True,
            exit_code=0,
            seconds=1.0,
            ts="2026-12-28T02:00:00Z",
            max_reports=1,
        )
        assert newer is not None
        self.assertTrue(newer.exists())

        stepped_back = verify.archive_report_summary(
            self.store,
            {"v": 1, "checks": [{"id": "older-clock", "status": "passed", "seconds": 1.0}]},
            phase="verify",
            label="verify-stepback",
            tree=tree,
            clean=True,
            exit_code=0,
            seconds=1.0,
            ts="2026-12-28T01:00:00Z",
            max_reports=1,
        )
        assert stepped_back is not None
        self.assertTrue(stepped_back.exists(), "newly written summary must not be pruned on clock step-back")
        self.assertFalse(newer.exists(), "older archived summary should be evicted to respect max_reports=1")
        self.assertTrue(foreign_old.exists(), "foreign .json files must never be pruned")
        self.assertTrue(foreign_base.exists(), "foreign .json files must never be pruned")
        self.assertEqual([s["label"] for s in verify.read_report_summaries(self.store)], ["verify-stepback"])

        # Symlinked reports/ directory is refused without writing through it.
        sym_store = state.Store(config.Config(), directory=self.tmp / "sym-state")
        sym_store.directory.mkdir(parents=True, exist_ok=True)
        outside = self.tmp / "outside-reports"
        outside.mkdir()
        sym_store.reports_dir.symlink_to(outside)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            refused = verify.archive_report_summary(
                sym_store,
                {"v": 1, "checks": [{"id": "unit", "status": "passed", "seconds": 1.0}]},
                phase="verify",
                label="verify-sym",
                tree=tree,
                clean=True,
                exit_code=0,
                seconds=1.0,
            )
        self.assertIsNone(refused)
        self.assertIn("warning", err.getvalue().lower())
        self.assertEqual(list(outside.iterdir()), [])

    def test_verify_cli_stays_green_when_reports_dir_is_unwritable_file(self) -> None:
        import os
        repo = self.tmp / "repo-unwritable-reports"
        repo.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=repo, check=True, capture_output=True)
        (repo / ".lanefather.toml").write_text(
            'project = "best-effort-demo"\n'
            '[[checks.steps]]\n'
            'name = "ok"\n'
            'command = ["python3", "-c", "pass"]\n',
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

        bad_state = self.tmp / "bad-state"
        bad_state.mkdir()
        (bad_state / "reports").write_text("blocking file\n", encoding="utf-8")

        env = {k: v for k, v in os.environ.items() if not k.startswith(("LANEFATHER_", "SLOTFATHER_"))}
        env["PATH"] = path_without_slotfather(self.tmp, env.get("PATH", ""))
        env["PYTHONPATH"] = str(PACKAGE)
        env["LANEFATHER_STATE"] = str(bad_state)
        env["LANEFATHER_REGISTRY"] = str(self.tmp / "projects.json")
        env["LANEFATHER_EVENTS"] = str(self.tmp / "events.jsonl")

        res = subprocess.run(
            [sys.executable, "-m", "lanefather", "verify"],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("warning", res.stderr.lower())

    def test_archive_report_summary_bounded_retention_prunes_oldest(self) -> None:
        tree = "b" * 40
        keep_note = self.store.reports_dir / "README.txt"
        self.store.reports_dir.mkdir(parents=True, exist_ok=True)
        keep_note.write_text("do not delete\n", encoding="utf-8")

        for idx in range(6):
            verify.archive_report_summary(
                self.store,
                {"v": 1, "checks": [{"id": f"c{idx}", "status": "passed", "seconds": float(idx)}]},
                phase="verify",
                label=f"verify-{idx}",
                tree=tree,
                clean=True,
                exit_code=0,
                seconds=float(idx),
                ts=f"2026-12-28T01:00:0{idx}Z",
                max_reports=3,
            )

        json_files = sorted(p for p in self.store.reports_dir.iterdir() if p.suffix == ".json")
        self.assertEqual(len(json_files), 3)
        self.assertTrue(keep_note.exists(), "pruning must not touch non-JSON files")
        summaries = verify.read_report_summaries(self.store)
        self.assertEqual([s["label"] for s in summaries], ["verify-3", "verify-4", "verify-5"])
        self.assertEqual([s["checks"][0]["id"] for s in summaries], ["c3", "c4", "c5"])

    def test_verify_cli_archives_summary_and_strips_internal_env(self) -> None:
        import os
        repo = self.tmp / "repo-verify-archive"
        repo.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=repo, check=True, capture_output=True)
        (repo / ".lanefather.toml").write_text(
            'project = "archive-demo"\n'
            '[[checks.steps]]\n'
            'name = "lint"\n'
            'inputs = ["src/**"]\n'
            'command = ["python3", "-c", "import os, sys; sys.exit(0 if \'_LANEFATHER_SKIP_REPORT_ARCHIVE\' not in os.environ else 2)"]\n',
            encoding="utf-8",
        )
        (repo / "src").mkdir()
        (repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

        env = {k: v for k, v in os.environ.items() if not k.startswith(("LANEFATHER_", "SLOTFATHER_"))}
        env["PATH"] = path_without_slotfather(self.tmp, env.get("PATH", ""))
        env["PYTHONPATH"] = str(PACKAGE)
        env["LANEFATHER_STATE"] = str(self.store.directory)
        env["LANEFATHER_REGISTRY"] = str(self.tmp / "projects.json")
        env["LANEFATHER_EVENTS"] = str(self.tmp / "events.jsonl")

        res = subprocess.run(
            [sys.executable, "-m", "lanefather", "verify"],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        summaries = verify.read_report_summaries(self.store)
        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0]["phase"], "verify")
        self.assertEqual(summaries[0]["label"], "verify")
        self.assertEqual(summaries[0]["mode"], "full")
        self.assertEqual(summaries[0]["exit"], 0)
        self.assertEqual([c["id"] for c in summaries[0]["checks"]], ["lint"])
        self.assertEqual(summaries[0]["checks"][0]["status"], "passed")


if __name__ == "__main__":
    unittest.main()
