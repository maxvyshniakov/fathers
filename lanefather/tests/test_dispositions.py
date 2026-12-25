"""Review findings and their dispositions (`lanefather stamp review --report`, fathers#316)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from support import ROOT

from lanefather import config, dispositions, github
from lanefather.errors import LaneError

TICKET = "https://github.com/acme/app/issues/7"


class FindingIdTests(unittest.TestCase):
    def test_every_id_a_report_names_is_found_however_it_is_written(self) -> None:
        text = (
            "### F1 (P1) wrong total\n- **F2**: race\n| `F3` | P3 |\n__F4__ and _W1_\n"
            "Roots: F6-F8, W3–W5, F10..F11\nTop three: F1/F12\nF03 again\n"
        )
        self.assertEqual(dispositions.finding_ids(text), [
            "F1", "F2", "F3", "F4", "F6", "F7", "F8", "F10", "F11", "F12", "W1", "W3", "W4", "W5",
        ])
        self.assertEqual(dispositions.finding_ids("W3C, 0xF1A, PF1, F0, UTF8, f1, F1a: approve, nothing found"), [])

    def test_config_reads_the_review_keys_strictly(self) -> None:
        found = config.parse({"review": {"required": True, "dispositions": True, "ticket_repos": ["acme/ui.kit"]}})
        self.assertTrue(found.review_dispositions)
        self.assertEqual(found.review_ticket_repos, ("acme/ui.kit",))
        self.assertFalse(config.parse({"review": {"required": True}}).review_dispositions)
        for bad in ({"dispositions": True}, {"required": True, "dispositions": 1}, {"ticket_repos": ["acme"]},
                    {"ticket_repos": ["acme/app/x"]}, {"ticket_repos": [3]}, {"ticket_repos": ["acme/.."]}):
            with self.subTest(bad=bad), self.assertRaises(LaneError):
                config.parse({"review": bad})


class DispositionCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lanefather-dispositions-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("LANEFATHER_", "STRAYLIGHT_", "SLOTFATHER_", "GIT_"))}
        self.env.update(PYTHONPATH=str(ROOT), LANEFATHER_STATE=str(self.tmp / "state"),
                        LANEFATHER_EVENTS=str(self.tmp / "events.jsonl"),
                        LANEFATHER_REGISTRY=str(self.tmp / "projects.json"))
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        self.git("remote", "add", "origin", "git@github.com:acme/app.git")
        self.reviewed = self.commit("app.py", "x = 1\n")
        self.ledger = self.repo / ".git" / dispositions.FINDINGS_FILE

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.repo, env=self.env, capture_output=True, text=True,
                              check=True).stdout.strip()

    def commit(self, name: str, text: str) -> str:
        (self.repo / name).write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", name)
        return self.git("rev-parse", "HEAD")

    def report(self, text: str, name: str = "wave1.md") -> str:
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def review(self, *args: str, code: int = 0) -> str:
        """Runs `stamp review` with `--disposition` before each `ID=value` argument; its output."""
        argv = [part for arg in args for part in (("--disposition", arg) if "=" in arg else (arg,))]
        done = subprocess.run([sys.executable, "-m", "lanefather", "stamp", "review", *argv], cwd=self.repo,
                              env=self.env, capture_output=True, text=True)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stdout + done.stderr

    def stamped(self) -> bool:
        ledger = self.repo / ".git" / "reviewed-trees"
        return ledger.exists() and self.git("rev-parse", "HEAD^{tree}") in ledger.read_text(encoding="utf-8")

    def test_a_reported_id_cannot_be_left_out_by_a_later_command(self) -> None:
        out = self.review("--report", self.report("F1 bug\nW1 lead\nW2 lead\n"), code=1)
        self.assertIn("wave1/F1: no disposition", out)
        self.assertFalse(self.stamped())
        fix = self.commit("app.py", "x = 2\n")

        # No --report and one disposition short, on a later commit: the rest are still asked for.
        out = self.review(f"F1=fixed:{fix[:10]}", f"W1=ticket:{TICKET}", code=1)
        self.assertNotIn("wave1/F1", out)
        self.assertIn("wave1/W2: no disposition", out)
        self.assertIn("wave1/W2: no disposition", self.review(code=1))
        self.assertFalse(self.stamped())

        data = json.loads(self.review("wave1/W2=rejected: out of scope = yes", "--json"))
        self.assertEqual(data["reviews"], [{"label": "wave1", "findings": {
            "F1": f"fixed:{fix}", "W1": f"ticket:{TICKET}", "W2": "rejected:out of scope = yes",
        }}])
        self.assertTrue(self.stamped())

    def test_invalid_dispositions_are_refused_and_leave_the_id_open(self) -> None:
        side = self.git("commit-tree", "-m", "side", "HEAD^{tree}")
        report = self.report("F1\n")
        self.review("--report", report, code=1)
        for value, why in {
            "fixed:": "names no commit",
            "fixed:HEAD": "names no commit",
            "fixed:main": "names no commit",
            "fixed:1234567890": "names no commit",
            f"fixed:{side}": "is not in",
            "rejected:  ": "needs a reason",
            "ticket:#7": "is not https://github.com",
            "ticket:https://github.com/acme/app/pull/7": "is not https://github.com",
            "ticket:https://github.com/acme/app/issues/0": "is not https://github.com",
            "ticket:https://github.com.evil.example/acme/app/issues/7": "is not https://github.com",
            "ticket:https://github.com/other/app/issues/7": "is in none of acme/app",
            "wontfix": "is not fixed:<sha>",
        }.items():
            with self.subTest(value=value):
                out = self.review(f"F1={value}", code=1)
                self.assertIn(why, out)
                self.assertIn("wave1/F1: no disposition", out)
        self.assertIn("F2 is not a recorded finding", self.review("F2=rejected:no", code=1))
        self.review("--report", self.report(" \n", "empty.md"), code=2)
        self.review("--report", str(self.tmp / "missing.md"), code=2)
        self.review("F=rejected:no", code=2)
        self.review("--label", "x", code=2)
        self.assertFalse(self.stamped())

        (self.repo / ".lanefather.toml").write_text('[review]\nticket_repos = ["Other/App"]\n', encoding="utf-8")
        self.review("F1=ticket:https://github.com/other/app/issues/7")

    def test_labels_keep_the_same_ids_of_two_reviews_apart(self) -> None:
        code, ui = self.report("F1\n", "code.md"), self.report("F1\nW1\n", "ui.md")
        self.review("--report", code, code=1)
        self.review("--report", ui, "--label", "screens", "F1=rejected:as designed", code=1)
        self.assertIn("W1: ", self.review(code=1))
        self.assertIn("code/F1: no disposition", self.review("W1=rejected:no", code=1))
        # Bare IDs mean the open one; once both are closed the label is needed.
        self.review("F1=rejected:premise is wrong")
        self.assertIn("name it LABEL/F1", self.review("F1=rejected:again", code=1))
        self.review("code/F1=rejected:again")

    def test_another_report_may_not_take_a_label_with_open_findings(self) -> None:
        self.review("--report", self.report("F1\nF2\n"), code=1)
        out = self.review("--report", self.report("F1\n"), "F1=rejected:no", code=1)
        self.assertIn("names another report with open findings (wave1/F1, wave1/F2)", out)
        self.review("F1=rejected:no", "F2=rejected:no")
        self.review("--report", self.report("F1 of the next round\n"), "F1=rejected:no")

    def test_an_open_review_holds_for_what_contains_its_commit_and_for_nothing_else(self) -> None:
        self.git("checkout", "-q", "-b", "lane")
        self.commit("lane.py", "1\n")
        self.review("--report", self.report("F1\n"), code=1)
        self.git("commit", "-q", "--amend", "-m", "reworded")
        self.assertIn("wave1/F1", self.review(code=1))
        self.commit("lane.py", "2\n")
        self.git("checkout", "-q", "main")
        self.review()

    def test_a_fix_that_is_not_in_the_stamped_commit_does_not_count(self) -> None:
        report = self.report("F1\n")
        self.review("--report", report, code=1)
        fix = self.commit("app.py", "x = 2\n")
        self.review(f"F1=fixed:{fix}")
        self.git("checkout", "-q", "-b", "other", self.reviewed)
        self.commit("other.py", "1\n")
        self.assertIn(f"wave1/F1: fixed:{fix[:10]} is not in", self.review(code=1))

    def test_without_reports_the_stamp_works_as_before_and_a_project_can_ask_for_one(self) -> None:
        self.assertEqual(self.review().splitlines(), [
            f"Reviewed tree {self.git('rev-parse', 'HEAD^{tree}')} stamped."])
        self.assertFalse(self.ledger.exists())
        self.commit(".lanefather.toml", "[review]\nrequired = true\ndispositions = true\n")
        self.assertIn("asks for the reviewer's report", self.review(code=1))
        self.review("--report", self.report("approve: nothing found\n"))
        self.assertTrue(self.stamped())
        self.commit("app.py", "x = 3\n")
        self.assertIn("asks for the reviewer's report", self.review(code=1))

    def test_the_report_covers_the_commit_that_fixes_its_finding_and_no_later_one(self) -> None:
        reviewed = self.commit(".lanefather.toml", "[review]\nrequired = true\ndispositions = true\n")
        self.review(reviewed, "--report", self.report("F1\nF2\n"), code=1)
        first = self.commit("app.py", "x = 2\n")
        self.assertIn("wave1/F2: no disposition", self.review(first, f"F1=fixed:{first}", code=1))
        second = self.commit("app.py", "x = 3\n")
        self.review(second, f"F2=fixed:{second}")
        self.assertTrue(self.stamped())
        later = self.commit("other.py", "1\n")
        self.assertIn("asks for the reviewer's report", self.review(later, code=1))
        self.assertFalse(self.stamped())

    def test_a_refused_fix_disposition_does_not_leak_tree_coverage(self) -> None:
        reviewed = self.commit(".lanefather.toml", "[review]\nrequired = true\ndispositions = true\n")
        self.review(reviewed, "--report", self.report("F1\nF2\n"), code=1)
        first = self.commit("app.py", "x = 2\n")
        self.assertIn("wave1/F2: no disposition", self.review(first, f"F1=fixed:{first}", code=1))
        self.assertIn("asks for the reviewer's report",
                      self.review(first, "F1=rejected:no", "F2=rejected:no", code=1))
        self.assertFalse(self.stamped())

    def test_an_unreadable_ledger_refuses_instead_of_losing_findings(self) -> None:
        row: dict[str, object] = {"label": "a", "digest": "d", "findings": {"F1": None}, "commits": [], "trees": []}
        for data in ("{", "[]", json.dumps({"v": True, "reviews": []}), json.dumps({"v": 2, "reviews": []}),
                     json.dumps({"v": 1, "reviews": [{**row, "findings": {"F1": 3}}]}),
                     json.dumps({"v": 1, "reviews": [{**row, "commits": ["--all"]}]})):
            with self.subTest(data=data):
                self.ledger.write_text(data, encoding="utf-8")
                self.assertIn("cannot read the review findings", self.review(code=1))
                self.assertEqual(self.ledger.read_text(encoding="utf-8"), data)

    def test_origin_repository_keeps_a_dot_in_its_name(self) -> None:
        for url, repo in {
            "git@github.com:acme/ui.kit.git": "acme/ui.kit",
            "https://github.com/acme/ui.kit": "acme/ui.kit",
            "ssh://git@github.com/acme/app.git/": "acme/app",
            "https://user:token@github.com/acme/app.git": "acme/app",
            "https://www.github.com/acme/app": "acme/app",
            "https://git.example.com/github.com/acme/app.git": None,
            "git@git.example.com:github.com/acme/app.git": None,
            "https://notgithub.com/acme/app": None,
        }.items():
            with self.subTest(url=url):
                self.git("remote", "set-url", "origin", url)
                self.assertEqual(github.origin_repo(str(self.repo / ".git")), repo)


if __name__ == "__main__":
    unittest.main()
