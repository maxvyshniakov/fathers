"""`lanefather.step_reports`: the failed tests a step's JUnit XML or Vitest JSON report names (fathers#331)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any
import unittest

import support  # noqa: F401  # pyright: ignore[reportUnusedImport] - puts the package on the path

from lanefather import config, step_reports

JUNIT = config.StepReport("report", "junit")
VITEST = config.StepReport("report", "vitest-json")


class StepReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lanefather-step-reports-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "work"
        self.root.mkdir()
        self.file = self.root / "report"

    def read(self, report: config.StepReport, text: str | bytes) -> tuple[list[str], str]:
        self.file.write_bytes(text if isinstance(text, bytes) else text.encode())
        return step_reports.failed_tests(self.root, report, None)

    def test_junit_names_failed_and_errored_cases_by_file(self) -> None:
        red = "<failure/>"
        cases: dict[str, tuple[str, list[str]]] = {
            "vitest": (
                '<?xml version="1.0" encoding="UTF-8" ?><testsuites name="vitest tests">'
                '<testsuite name="src/a.test.ts">'
                '<testcase classname="src/a.test.ts" name="outer &gt; adds"><failure message="x">at y</failure></testcase>'
                '<testcase classname="src/a.test.ts" name="passes"><system-out>&lt;failure/&gt;</system-out></testcase>'
                '<testcase classname="src/a.test.ts" name="skips"><skipped/></testcase></testsuite>'
                '<testsuite name="src/b.test.ts"><testcase classname="src/b.test.ts" name="src/b.test.ts"><error/>'
                "</testcase></testsuite></testsuites>",
                ["src/a.test.ts > outer > adds", "src/b.test.ts"],
            ),
            "pytest": (
                '<testsuites><testsuite name="pytest"><testcase classname="tests.test_a.TestX" name="test_p[1]">'
                f"{red}</testcase></testsuite></testsuites>",
                ["tests.test_a.TestX > test_p[1]"],
            ),
            "file of the case, then of the nearest suite": (
                f'<testsuite name="top" file="{self.root}/a.php"><testcase name="one" classname="A">{red}</testcase>'
                f'<testsuite name="B" file="b.php"><testcase name="two">{red}</testcase>'
                f'<testcase name="three" file="c.php">{red}</testcase></testsuite>'
                f'<testsuite name="C"><testcase name="four">{red}</testcase></testsuite></testsuite>',
                ["a.php > A > one", "b.php > two", "c.php > three", "a.php > four"],
            ),
            "a class beside its file, once": (
                f'<testsuite><testcase file="t.py" classname="t.A" name="same">{red}</testcase>'
                f'<testcase file="t.py" classname="t.B" name="same">{red}</testcase>'
                f'<testcase file="t.py" classname="{self.root}/t.py" name="one">{red}</testcase>'
                f'<testcase file="{self.root}/t.py" classname="t.py" name="two">{red}</testcase>'
                f'<testcase file="t.py" classname="three" name="three">{red}</testcase></testsuite>',
                ["t.py > t.A > same", "t.py > t.B > same", "t.py > one", "t.py > two", "t.py > three"],
            ),
            "blank fields count as absent, others are trimmed": (
                f'<testsuite name=" s " file=" "><testcase file=" " classname="&#9;" name=" one ">{red}</testcase>'
                f'<testcase file=" f " classname=" " name="two">{red}</testcase>'
                f'<testcase classname=" c " name="three">{red}</testcase></testsuite>',
                ["s > one", "f > two", "c > three"],
            ),
            "suite name, then nothing": (
                f'<testsuites><testsuite name="s"><testcase name="one">{red}</testcase></testsuite>'
                f'<testsuite><testcase name="two">{red}</testcase></testsuite></testsuites>',
                ["s > one", "two"],
            ),
        }
        for label, (text, names) in cases.items():
            with self.subTest(label):
                self.assertEqual(self.read(JUNIT, text), (names, ""))

    def test_vitest_json_names_failed_tests_and_files_that_failed_without_one(self) -> None:
        def test(title: str, status: str, *above: str) -> dict[str, Any]:
            return {"title": title, "status": status, "ancestorTitles": list(above), "fullName": "ignored"}

        report: dict[str, Any] = {"success": False, "testResults": [
            {"name": f"{os.path.realpath(self.root)}/src/a.test.ts", "status": "failed", "assertionResults": [
                test("adds", "failed", "", "outer", "inner"), test("passes", "passed"), test("top", "failed"),
                test(" trimmed ", "failed", " ", " outer "), test(" ", "failed", "only its suite")]},
            {"name": f"{self.root}/src/b.test.ts", "status": "failed", "assertionResults": []},
            {"name": f"{self.root}/src/c.test.ts", "status": "passed", "assertionResults": [test("ok", "passed")]},
        ]}
        self.assertEqual(self.read(VITEST, json.dumps(report)), (
            ["src/a.test.ts > outer > inner > adds", "src/a.test.ts > top",
             "src/a.test.ts > outer > trimmed", "src/a.test.ts > only its suite", "src/b.test.ts"], ""))

    def test_a_report_that_gives_no_names_gives_the_reason(self) -> None:
        def suite(**test: object) -> str:
            return json.dumps({"testResults": [{"name": "a", "assertionResults": [{"status": "failed", **test}]}]})

        entity = '<!DOCTYPE t [<!ENTITY a "b">]><testsuite><testcase name="&a;"><failure/></testcase></testsuite>'
        cases: list[tuple[config.StepReport, str | bytes, str]] = [
            (JUNIT, "", "is malformed"),
            (JUNIT, '<testsuite><testcase name="a"><failure/></testcase>', "is malformed"),
            (JUNIT, '<?xml version="1.0" encoding="no-such"?><testsuite/>', "is malformed"),
            (JUNIT, "<html/>", "is not a JUnit report"),
            (JUNIT, "<testsuite><testcase><failure/></testcase></testsuite>", "has a failed test without a name"),
            (JUNIT, '<testsuite><testcase file="f" name=" "><failure/></testcase></testsuite>',
             "has a failed test without a name"),
            (JUNIT, '<testsuite><testcase name="a"/></testsuite>', "names no failed test"),
            (JUNIT, entity, "declares a document type"),
            (JUNIT, entity.encode("utf-16"), "declares a document type"),
            (VITEST, "{", "is malformed"),
            (VITEST, b"\xff\xfe\xfd", "is malformed"),
            (VITEST, "[" * 200_000, "is malformed"),
            (VITEST, "[]", "is not a Vitest JSON report"),
            (VITEST, "{}", "has no list of objects as testResults"),
            (VITEST, '{"testResults": [7]}', "has no list of objects as testResults"),
            (VITEST, '{"testResults": [{"name": 7, "assertionResults": []}]}', "has a test file without a name"),
            (VITEST, '{"testResults": [{"name": " ", "assertionResults": []}]}', "has a test file without a name"),
            (VITEST, suite(title=""), "has a failed test without a name"),
            (VITEST, suite(title=" ", ancestorTitles=["", " "]), "has a failed test without a name"),
            (VITEST, suite(title=7), "has a failed test without a name"),
            (VITEST, suite(title="t", ancestorTitles=["a", 7]), "has a failed test without a name"),
            (VITEST, '{"success": false, "testResults": []}', "names no failed test"),
            (JUNIT, b" " * (step_reports.MAX_REPORT_BYTES + 1), "is larger than 32 MiB"),
        ]
        for report, text, reason in cases:
            with self.subTest(text=text[:80], reason=reason):
                self.assertEqual(self.read(report, text), ([], f"report {reason}"))

    def test_only_a_regular_file_of_this_run_inside_the_worktree_is_read(self) -> None:
        red = '<testsuite><testcase name="a"><failure/></testcase></testsuite>'

        def after(before: step_reports.FileState | None = None) -> tuple[list[str], str]:
            return step_reports.failed_tests(self.root, JUNIT, before)

        self.assertEqual(after(), ([], "report is missing"))
        self.assertIsNone(step_reports.file_state(self.root, JUNIT))

        self.file.write_text(red)
        stale = step_reports.file_state(self.root, JUNIT)
        self.assertEqual(after(stale), ([], "report was not written by this run"))
        # The same bytes with the old modification time, in a new file: written by this run all the same.
        old = self.file.stat()
        fresh = self.root / "fresh"
        fresh.write_text(red)
        os.utime(fresh, ns=(old.st_atime_ns, old.st_mtime_ns))
        fresh.replace(self.file)
        self.assertEqual(after(stale), (["a"], ""))

        self.file.unlink()
        self.file.mkdir()
        self.assertEqual(after(), ([], "report is not a regular file"))
        self.file.rmdir()
        os.mkfifo(self.file)
        self.assertEqual(after(), ([], "report is not a regular file"))
        self.file.unlink()

        outside = self.tmp / "outside.xml"
        outside.write_text(red)
        self.file.symlink_to(outside)
        self.assertEqual(after(), ([], "report is outside the worktree"))
        self.file.unlink()
        (self.root / "inside.xml").write_text(red)
        self.file.symlink_to("inside.xml")
        self.assertEqual(after(), (["a"], ""))


if __name__ == "__main__":
    unittest.main()
