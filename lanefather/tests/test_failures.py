"""`lanefather.failures`: the failing tests named by real output of each runner (tests/fixtures/failing-runs)."""
from __future__ import annotations

from pathlib import Path
import shutil
import tempfile
from typing import Any
import unittest

from support import ROOT

from lanefather import failures

RUNS = ROOT / "tests" / "fixtures" / "failing-runs"


class FailedTestsTests(unittest.TestCase):
    def test_each_runner_names_its_failing_tests_and_not_what_a_test_printed(self) -> None:
        expected = {
            # In colour; a passing test prints ` FAIL  src/fake.test.ts > not real` and `not ok 1 - fake`.
            "vitest": [
                "src/b.test.ts",
                "src/a.test.ts > outer > inner > adds 1 > 0",
                "src/a.test.ts > outer > each 1",
                "src/a.test.ts > outer > each 2",
            ],
            # Every test passed; an error outside them made the run red.
            "vitest-unhandled": [
                'src/dialog.test.tsx > closes with "Escape" (unhandled error)',
            ],
            "unittest": ["test_imp", "test_u.U.tearDownClass", "test_u.U.test_f", "test_u.U.test_s"],
            "pytest": ["test_a.py::TestX::test_p[x y]", "test_a.py::TestX::test_p[b - c]", "test_a.py::test_e"],
            "node-spec": ["a.test.mjs > fails here", "a.test.mjs > child"],
            "node-tap": ["n/a.test.mjs > fails here", "n/a.test.mjs > child"],
            "bun": ["a.test.mjs > suite > fails here", "a.test.mjs > parent"],
        }
        self.assertEqual(set(expected), {path.stem for path in RUNS.iterdir()})
        for runner, names in expected.items():
            with self.subTest(runner=runner):
                text = (RUNS / f"{runner}.txt").read_text(encoding="utf-8")
                self.assertEqual(failures.failed_tests(text, Path("/work")), names)

    def test_vitest_under_a_workspace_runner_prefix_is_read_too(self) -> None:
        text = (
            "@acme/ui test: ⎯⎯⎯⎯⎯⎯⎯ Failed Tests 1 ⎯⎯⎯⎯⎯⎯⎯\n"
            "@acme/ui test:  FAIL  src/a.test.ts > adds\n"
            "@acme/ui test:  Test Files  1 failed (1)\n"
        )
        self.assertEqual(failures.failed_tests(text), ["src/a.test.ts > adds"])

    def test_other_output_names_nothing_and_a_long_list_is_bounded(self) -> None:
        self.assertEqual(failures.failed_tests("src/a.ts(3,1): error TS2304: Cannot find name 'x'.\n"), [])
        many = "=== short test summary info ===\n" + "".join(f"FAILED a.py::t{n}\n" for n in range(80))
        self.assertEqual(len(failures.failed_tests(many)), failures.MAX_TESTS)
        self.assertEqual(failures.clean_names(["a\x07b", 3, None, "", "a\x07b", "x" * 900]),
                         ["a b", "x" * (failures.MAX_NAME - 1) + "…"])

    def test_a_log_cut_to_its_tail_keeps_the_runner_header_of_its_start(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="lanefather-failures-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        log = tmp / "long.log"
        filler = "x" * 99 + "\n"
        for head, tail, names in (
            ("TAP version 13\n", "not ok 1 - breaks\n", ["breaks"]),
            # In colour; the file named at the start is not the one of the failure at the end.
            ("\x1b[1mbun test \x1b[0mv1.5.0 (abc)\n\nfirst.test.ts:\n", "(fail) breaks [1.00ms]\n", ["breaks"]),
        ):
            with self.subTest(head=head):
                log.write_text(head + filler * (failures.MAX_LOG_BYTES // len(filler) + 100) + tail, encoding="utf-8")
                text = failures.read_log(log)
                self.assertLess(len(text), failures.MAX_LOG_BYTES + 100)
                self.assertEqual(failures.failed_tests(text), names)

    def test_only_failed_rows_without_names_are_read_and_a_missing_log_gives_none(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="lanefather-failures-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        shutil.copy(RUNS / "pytest.txt", tmp / "red.log")
        rows: list[dict[str, Any]] = [
            {"id": "relative", "status": "failed", "log": "red.log"},
            {"id": "reported", "status": "failed", "log": "red.log", "failed_tests": ["own"]},
            {"id": "green", "status": "passed", "log": "red.log"},
            {"id": "cancelled", "status": "cancelled", "log": "red.log"},
            {"id": "gone", "status": "failed", "log": str(tmp / "none.log")},
            {"id": "odd", "status": "failed", "log": 7},
        ]
        failures.name_failed_tests(rows, tmp)
        self.assertEqual(len(rows[0]["failed_tests"]), 3)
        self.assertEqual(rows[1]["failed_tests"], ["own"])
        self.assertEqual([row.get("failed_tests") for row in rows[2:]], [None, None, [], None])

    def test_a_row_that_says_its_tests_are_unknown_is_not_given_those_of_its_log(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="lanefather-failures-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        shutil.copy(RUNS / "pytest.txt", tmp / "red.log")
        unknown: dict[str, Any] = {"status": "failed", "log": "red.log", "failed_tests": None,
                                   "failed_tests_unknown": "r.xml is missing"}
        no_reason: dict[str, Any] = {**unknown, "failed_tests_unknown": ""}
        failures.name_failed_tests([unknown, no_reason], tmp)
        self.assertIsNone(unknown["failed_tests"])
        self.assertEqual(len(no_reason["failed_tests"]), 3)

    def test_only_a_named_test_makes_the_reason_for_unknown_ones_moot(self) -> None:
        why = "r.xml is missing"
        for names, reason, expected in (
            (None, why, why), ([], why, why), ([7], why, why), ([" "], why, why), ("bad", why, why), (True, why, why),
            (["a"], why, ""), ([7, "a"], why, ""),
            (None, 7, ""), (None, "", ""), (None, None, ""), (None, ["x"], ""),
        ):
            with self.subTest(failed_tests=names, reason=reason):
                self.assertEqual(
                    failures.unknown_reason({"failed_tests": names, "failed_tests_unknown": reason}), expected)


if __name__ == "__main__":
    unittest.main()
