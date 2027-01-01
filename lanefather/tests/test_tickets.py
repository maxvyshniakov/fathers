"""Ticket outcomes: the commit grammar, its gate in promote and the pre-push hook, and `lanefather tickets`."""
from __future__ import annotations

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

from support import path_without_slotfather, run_in_process_streams

from lanefather import config, github, hooks
from lanefather.errors import LaneError

OWN = "owner/demo"
OLD, MID, NEW = "2026-01-01T00:00:00Z", "2026-02-01T00:00:00Z", "2026-03-01T00:00:00Z"
CONFIG = """\
project = "demo"
[tickets]
{tickets}
repo = "owner/demo"
umbrella = [72, "owner/other#97"]
[[checks.steps]]
name = "count"
command = ["python3", "-c", "import os; open(os.environ['GATE_RUNS'], 'a').write('x')"]
"""


class GrammarTests(unittest.TestCase):
    def test_each_form_names_its_outcome(self) -> None:
        fixes, refs, bare = "fixes", "refs", "bare"
        cases: list[tuple[str, list[tuple[str, str]]]] = [
            ("Fixes #1", [(fixes, "1")]),
            ("closes #1 and RESOLVES #2", [(fixes, "1"), (fixes, "2")]),
            ("fixed #1, close #2, resolved: #3", [(fixes, "1"), (fixes, "2"), (fixes, "3")]),
            ("Fixes #1, #2", [(fixes, "1"), (bare, "2")]),
            ("Fixes #1, fixes #2", [(fixes, "1"), (fixes, "2")]),
            ("Refs #1", [(refs, "1")]),
            ("refs: #1, #2,#3", [(refs, "1"), (refs, "2"), (refs, "3")]),
            ("Refs #1,\n#2", [(refs, "1"), (refs, "2")]),
            ("Refs #1. See #2", [(refs, "1"), (bare, "2")]),
            ("Refs #1, Fixes #2", [(refs, "1"), (fixes, "2")]),
            ("Refs other#1, #2", [(refs, "2")]),
            ("feat: thing (#5)", [(bare, "5")]),
            ("#5", [(bare, "5")]),
            ("#5/#6", [(bare, "5"), (bare, "6")]),
            ("prefixes #5", [(bare, "5")]),
            ("PR #5, pull request #6, Merge pull request #7 from x", []),
            ("other#5, owner/other#6, fathers#8", []),
            ("Fixes owner/other#7", [("foreign", "owner/other#7")]),
            ("Fixes owner/demo#5, Owner/Demo#6", [(fixes, "5"), (bare, "6")]),
            ("https://ci.example/run#5 &#39; #123abc #0 # 5", []),
            ("color #123456, #333333; #10182880", []),
            ("Fixes #123456, #1234567", [(fixes, "123456"), (bare, "1234567")]),
            ("https://example.com/docs/#5 https://example.com/sec-#5 <https://example.com/a:1/#5> docs/#5", []),
            ("see https://example.com/docs, #5", [(bare, "5")]),
            ("`#5` and ``a ` #6`` and `Fixes #1, #2`, #3", [(fixes, "1"), (bare, "3")]),
            ("a\n```sh\n#5\n```\n#6", [(bare, "6")]),
            ("a stray ` here #5\n\nand ` there", [(bare, "5")]),
            ("no ticket", []),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(github.mentions(text, OWN), expected)

    def test_checklist_reads_task_items_outside_code(self) -> None:
        cases = [
            ("- [ ] a\r\n- [x] b\r\n", (1, 2)),
            ("* [X] a\n  1. [x] b", (2, 2)),
            ("```\n- [ ] sample\n```\n", (0, 0)),
            ("- [link](x)\ntext [x]", (0, 0)),
            ("```Fixes #1``` is refused.\n\n- [ ] a\n", (0, 1)),
            ("````md\n```\n- [ ] sample\n```\n````\n- [x] a", (1, 1)),
            ("~~~ a`b\n- [ ] sample\n```\n~~~~  \n- [x] a", (1, 1)),
            ("```\n- [ ] sample\n``` not closed", (0, 0)),
            ("", (0, 0)),
        ]
        for body, expected in cases:
            with self.subTest(body=body):
                self.assertEqual(github.checklist(body), expected)


class ConfigTests(unittest.TestCase):
    def test_outcomes_takes_three_words_and_defaults_to_off(self) -> None:
        self.assertEqual(config.parse({}).tickets.outcomes, "off")
        self.assertEqual(config.parse({"tickets": {"outcomes": "warn"}}).tickets.outcomes, "warn")
        for bad in ("always", True, 1):
            with self.subTest(bad=bad), self.assertRaisesRegex(LaneError, "outcomes must be one of off, warn, required"):
                config.parse({"tickets": {"outcomes": bad}})


class TicketCase(unittest.TestCase):
    """A clone whose `dev` and `main` are on the remote, whose default branch is `main`."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lanefather-tickets-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo, self.bare = self.tmp / "repo", self.tmp / "origin.git"
        self.runs = self.tmp / "gate-runs"
        self.env = {
            k: v for k, v in os.environ.items()
            if not k.startswith(("LANEFATHER_", "STRAYLIGHT_", "SLOTFATHER_", "LANDING_", "GIT_"))
        }
        self.env.update(
            PATH=path_without_slotfather(self.tmp, self.env.get("PATH", "")),
            HOME=str(self.tmp),
            GATE_RUNS=str(self.runs),
            LANEFATHER_STATE=str(self.tmp / "state"),
            LANEFATHER_EVENTS=str(self.tmp / "events.jsonl"),
            LANEFATHER_REGISTRY=str(self.tmp / "projects.json"),
            LANEFATHER_SETTINGS=str(self.tmp / "settings.json"),
            LANEFATHER_GH=str(self.tmp / "no-gh"),  # a gate that reached for the network would fail here
            PYTHONPATH=str(Path(__file__).resolve().parent.parent),
        )
        self.git("init", "-q", "--bare", "-b", "main", str(self.bare), cwd=self.tmp)
        self.git("init", "-q", "-b", "dev", str(self.repo), cwd=self.tmp)
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        self.git("remote", "add", "origin", str(self.bare))
        self.configure('outcomes = "required"')
        self.git("push", "-q", "origin", "dev", "dev:main")
        self.default("main")

    def git(self, *args: str, cwd: Path | None = None, date: str | None = None) -> str:
        env = {**self.env, "GIT_COMMITTER_DATE": date} if date else self.env
        proc = subprocess.run(["git", *args], cwd=cwd or self.repo, env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.strip()

    def default(self, branch: str) -> None:
        self.git("symbolic-ref", "HEAD", f"refs/heads/{branch}", cwd=self.bare)
        self.git("fetch", "-q", "origin")
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", f"refs/remotes/origin/{branch}")

    def configure(self, tickets: str) -> str:
        (self.repo / ".lanefather.toml").write_text(CONFIG.format(tickets=tickets), encoding="utf-8")
        self.git("add", "-A")
        return self.commit("configure")

    def commit(self, *paragraphs: str, date: str | None = None) -> str:
        messages = [part for text in paragraphs for part in ("-m", text)]
        self.git("commit", "-q", "--allow-empty", *messages, date=date)
        return self.git("rev-parse", "HEAD")

    def change(self, *paragraphs: str) -> str:
        with (self.repo / "app.txt").open("a", encoding="utf-8") as file:
            file.write("line\n")
        self.git("add", "-A")
        return self.commit(*paragraphs)

    def cli(self, *args: str) -> tuple[int, str, str]:
        return run_in_process_streams(list(args), self.repo, self.env)

    def promote(self, sha: str, *args: str, ok: bool = True) -> tuple[str, str]:
        code, out, err = self.cli("promote", sha, *args)
        self.assertEqual(code == 0, ok, out + err)
        return out, err

    def remote_tip(self, branch: str) -> str:
        return self.git("rev-parse", f"refs/heads/{branch}", cwd=self.bare)

    def gate_runs(self) -> int:
        return len(self.runs.read_text()) if self.runs.exists() else 0


class PromoteTests(TicketCase):
    def test_bare_mention_is_refused_before_the_gate_with_the_remedy(self) -> None:
        for _ in range(3):
            self.change("feat: part (#334)")
        sha = self.change("feat: other (#363)")
        _, err = self.promote(sha, ok=False)
        self.assertIn(
            f"promote refused: origin/dev..{sha[:7]} mentions #334 (3 commits), #363 (1) without an outcome\n"
            "  Fixes #334   done; closes when it reaches main\n"
            "  Refs #334    work or context; stays open\n"
            '  no rewrite needed: git commit --allow-empty -m "chore(tickets): outcomes" -m "Fixes #334" -m "Refs #363"\n',
            err,
        )
        self.assertEqual(self.gate_runs(), 0)
        self.assertNotEqual(self.remote_tip("dev"), sha)

    def test_empty_commit_settles_it_and_keeps_the_verified_and_review_stamps(self) -> None:
        text = (self.repo / ".lanefather.toml").read_text() + "[review]\nrequired = true\n"
        (self.repo / ".lanefather.toml").write_text(text, encoding="utf-8")
        sha = self.change("feat: thing (#5)")
        self.assertEqual(self.cli("verify")[0], 0)
        self.assertEqual(self.cli("stamp", "review", sha)[0], 0)
        self.assertEqual(self.gate_runs(), 1)
        self.promote(sha, ok=False)

        settled = self.commit("chore(tickets): outcomes", "Refs #5")
        self.assertEqual(self.git("rev-parse", f"{sha}^{{tree}}"), self.git("rev-parse", f"{settled}^{{tree}}"))
        out, _ = self.promote(settled)
        self.assertIn("batch gate skipped", out)
        self.assertIn("review stamp ok", out)
        self.assertEqual(self.gate_runs(), 1)
        self.assertEqual(self.remote_tip("dev"), settled)
        self.assertIn("lane: tickets: stays open #5: comment what remains\n", out)

    def test_an_outcome_of_an_earlier_push_does_not_count(self) -> None:
        self.promote(self.change("feat: a", "Refs #5"))
        self.promote(self.change("feat: b (#5)"), ok=False)

    def test_fixes_on_an_umbrella_is_refused_also_beside_refs(self) -> None:
        sha = self.change("feat: all", "Fixes #72")
        tip = self.commit("chore(tickets): outcomes", "Refs #72")
        _, err = self.promote(tip, ok=False)
        self.assertIn(f"says Fixes #72 ({sha[:10]}), but #72 is an umbrella ticket", err)
        self.assertEqual(self.gate_runs(), 0)

    def test_fixes_on_an_umbrella_of_another_repository_is_refused(self) -> None:
        sha = self.change("feat: all", "Fixes owner/other#97, fixes owner/other#98")
        _, err = self.promote(sha, ok=False)
        self.assertIn(f"says Fixes owner/other#97 ({sha[:10]}), but owner/other#97 is an umbrella ticket", err)
        self.assertNotIn("other#98", err)

    def test_ship_judges_only_commits_dev_does_not_have(self) -> None:
        for default in ("main", "dev"):
            with self.subTest(default=default):
                self.default(default)
                self.change("feat: legacy (#5)", "Fixes #72")
                self.git("push", "-q", "origin", "HEAD:dev")
                published = self.git("rev-parse", "HEAD")
                fresh = self.change("feat: new (#6)")
                _, err = self.promote(fresh, "--ship", ok=False)
                self.assertIn("mentions #6 (1 commit) without", err)
                self.assertNotIn("#72", err)
                self.assertNotEqual(self.remote_tip("main"), published)
                self.git("reset", "-q", "--hard", published)
                _, err = self.promote(published, "--ship")
                self.assertNotIn("reaches dev", err)
                self.assertEqual(self.remote_tip("main"), published)

    def test_warn_prints_and_goes_on_and_off_says_nothing(self) -> None:
        self.configure('outcomes = "warn"')
        warned = self.change("feat: a (#5)")
        _, err = self.promote(warned)
        self.assertIn("lane: warning: origin/dev..", err)
        self.assertIn("mentions #5 (1 commit) without an outcome", err)
        self.assertEqual(self.remote_tip("dev"), warned)
        self.configure('outcomes = "off"')
        _, err = self.promote(self.change("feat: b (#6)"))
        self.assertNotIn("without an outcome", err)

    def test_summary_names_the_branch_that_closes(self) -> None:
        sha = self.change("feat: a (#16)", "Fixes #16")
        sha = self.change("feat: b", "Refs #363, #16")
        out, _ = self.promote(sha)
        self.assertIn("lane: tickets: closes when main receives it: #16 · stays open #363: comment what remains\n", out)
        out, _ = self.promote(sha, "--ship")
        self.assertIn("lane: tickets: closes #16 (main) · stays open #363: comment what remains\n", out)
        self.default("dev")
        out, _ = self.promote(self.change("feat: c", "Closes #351", "Fixes #350"))
        self.assertIn("lane: tickets: closes #350 #351 (dev)\n", out)
        out, _ = self.promote(self.change("feat: no ticket"))
        self.assertNotIn("lane: tickets", out)

    def test_dead_keys_give_one_warning_in_promote_and_hooks_sync_check(self) -> None:
        self.configure('integrated_label = true\nland_comment = false\nfixes_trailer = true\npreview = "x"')
        named = "[tickets] integrated_label, land_comment, fixes_trailer, preview: no longer used"
        out, err = self.promote(self.change("feat: a"))
        self.assertEqual((out + err).count(named), 1, err)
        self.assertEqual((out + err).count("no longer used"), 1)
        self.assertEqual(self.cli("hooks", "sync")[2], "")
        code, out, err = self.cli("hooks", "sync", "--check", "--json")
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["ok"])
        self.assertEqual(err.count(named), 1)


class PrePushTests(TicketCase):
    def push(self, sha: str, branch: str = "dev", remote_sha: str | None = None) -> tuple[int, str]:
        line = f"refs/heads/{branch} {sha} refs/heads/{branch} {remote_sha or self.remote_tip(branch)}\n"
        script = "import sys; from lanefather.cli import main; sys.exit(main(['hooks', 'pre-push', 'origin', 'url']))"
        proc = subprocess.run([sys.executable, "-c", script], cwd=self.repo, env=self.env, input=line,
                              capture_output=True, text=True, timeout=60)
        return proc.returncode, proc.stdout + proc.stderr

    def test_bare_mention_is_refused_before_verification_until_named(self) -> None:
        sha = self.change("feat: thing (#5)")
        code, output = self.push(sha)
        self.assertEqual(code, 1, output)
        self.assertIn(f"pre-push refused: origin/dev..{sha[:7]} mentions #5 (1 commit) without an outcome", output)
        self.assertEqual(self.gate_runs(), 0)
        code, output = self.push(self.commit("chore(tickets): outcomes", "Refs #5"))
        self.assertEqual(code, 0, output)
        self.assertEqual(self.gate_runs(), 1)

    def test_new_branch_is_measured_from_its_fork_point(self) -> None:
        self.git("push", "-q", "origin", f"{self.change('feat: old (#4)')}:refs/heads/dev")
        code, output = self.push(self.change("feat: thing (#5)"), "topic", "0" * 40)
        self.assertEqual(code, 1, output)
        self.assertIn("mentions #5 (1 commit) without", output)
        self.assertNotIn("#4", output)

    def test_rebased_branch_is_not_blamed_for_commits_of_dev(self) -> None:
        self.git("checkout", "-q", "-b", "topic")
        old = self.commit("feat: mine", "Refs #5")
        self.git("push", "-q", "origin", "topic")
        self.git("checkout", "-q", "dev")
        self.change("feat: legacy (#4)")
        self.git("push", "-q", "origin", "dev")
        self.git("checkout", "-q", "topic")
        self.git("rebase", "-q", "--empty=keep", "dev")
        code, output = self.push(self.git("rev-parse", "HEAD"), "topic", old)
        self.assertEqual(code, 0, output)
        self.git("merge", "-q", "--no-ff", "-m", "Merge dev", "origin/dev")
        code, output = self.push(self.change("feat: more (#6)"), "topic", old)
        self.assertEqual(code, 1, output)
        self.assertIn("mentions #6 (1 commit) without", output)
        self.assertNotIn("#4", output)

    def test_follow_up_push_of_a_branch_keeps_the_outcomes_of_the_first(self) -> None:
        self.git("checkout", "-q", "-b", "topic")
        first = self.change("feat: a", "Refs #5")
        self.git("push", "-q", "origin", "topic")
        code, output = self.push(self.change("feat: b (#5)"), "topic", first)
        self.assertEqual(code, 0, output)

    def test_a_commit_message_that_is_not_utf8_is_read(self) -> None:
        tree = self.git("rev-parse", "HEAD^{tree}")
        raw = (f"tree {tree}\nparent {self.git('rev-parse', 'HEAD')}\nauthor T <t@e> 1 +0000\n"
               "committer T <t@e> 1 +0000\n\n").encode() + b"caf\xe9 (#5)\n"
        made = subprocess.run(["git", "hash-object", "-t", "commit", "-w", "--stdin"], cwd=self.repo, env=self.env,
                              input=raw, capture_output=True, check=True)
        sha = made.stdout.decode().strip()
        found = hooks.ticket_outcomes(
            self.repo, str(self.repo / ".git"), config.load(self.repo / ".lanefather.toml"), sha, "refs/heads/dev",
            self.remote_tip("dev"), "origin", self.env,
        )
        self.assertEqual(list(found.found.unnamed), ["5"])


def _node(number: int, **fields: Any) -> dict[str, Any]:
    def nodes(key: str) -> dict[str, Any]:
        return {"nodes": [{"createdAt": fields[key]}] if key in fields else []}
    return {
        "number": number, "title": f"Issue {number}", "url": f"https://github.com/{OWN}/issues/{number}",
        "body": fields.get("body", ""), "lastEditedAt": fields.get("edited"),
        "labels": {"nodes": [{"name": name} for name in fields.get("labels", [])]},
        "comments": nodes("commented"), "timelineItems": nodes("reopened"),
    }


class ReportTests(TicketCase):
    def answer(self, *pages: list[dict[str, Any]], default: str = "main") -> None:
        """A `gh` that answers page by page, logs its arguments and refuses anything but the GraphQL read."""
        for index, nodes in enumerate(pages):
            more = index + 1 < len(pages)
            page = {"data": {"repository": {"defaultBranchRef": {"name": default}, "issues": {
                "pageInfo": {"hasNextPage": more, "endCursor": str(index + 1)}, "nodes": nodes}}}}
            (self.tmp / f"page-{index}.json").write_text(json.dumps(page), encoding="utf-8")
        gh = self.tmp / "gh"
        gh.write_text(
            f"#!{sys.executable}\nimport pathlib, sys\n"
            "args = sys.argv[1:]\n"
            "if args[:2] != ['api', 'graphql'] or 'mutation' in ' '.join(args): sys.exit('not a read')\n"
            "cursor = next((a.split('=')[1] for a in args if a.startswith('cursor=')), '0')\n"
            f"print((pathlib.Path({str(self.tmp)!r}) / f'page-{{cursor}}.json').read_text())\n",
            encoding="utf-8",
        )
        gh.chmod(0o755)
        self.env["LANEFATHER_GH"] = str(gh)

    def land(self, *texts: str, branches: tuple[str, ...], date: str = MID) -> str:
        sha = self.commit("feat: work", *texts, date=date)
        self.git("push", "-q", "origin", *(f"{sha}:refs/heads/{branch}" for branch in branches))
        return sha

    def report(self, *args: str) -> tuple[int, dict[str, Any]]:
        code, out, err = self.cli("tickets", "--json", *args)
        self.assertTrue(out, err)
        return code, json.loads(out)

    def signals(self) -> list[tuple[str, int]]:
        return [(item["signal"], item["number"]) for item in self.report()[1]["findings"]]

    def test_all_five_signals_with_their_commands(self) -> None:
        both = self.land("Fixes #1", branches=("dev", "main"))
        dev = self.land("Refs #2", "Fixes #5", branches=("dev",))
        self.answer(
            [_node(1), _node(2, commented=OLD), _node(3, labels=["audit"], body="text")],
            [_node(4, body="- [x] a\n- [x] b"), _node(5), _node(6), _node(72)],
        )
        code, report = self.report("--check")
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        self.assertEqual((report["v"], report["repository"]), (1, OWN))
        self.assertEqual((report["default_branch"], report["everyday_branch"]), ("main", "dev"))
        self.assertEqual(
            [(item["signal"], item["number"], item["fails"], item["commit"]) for item in report["findings"]],
            [("fixed_but_open", 1, True, both), ("refs_without_note", 2, True, dev),
             ("missing_checklist", 3, True, None), ("missing_checklist", 72, True, None),
             ("checklist_complete_but_open", 4, True, None), ("waiting_for_release", 5, False, dev)],
        )
        for item in report["findings"]:
            self.assertRegex(item["command"], rf"gh issue (close|comment|view|edit) {item['number']}\b")
            self.assertIn(f"--repo {OWN}", item["command"])
        self.assertEqual(self.cli("tickets")[0], 0, "only --check fails on findings")
        code, out, _ = self.cli("tickets", "--check")
        self.assertEqual(code, 1)
        self.assertIn("fixed_but_open  #1 Issue 1\n", out)
        self.assertIn(f"tickets: {OWN}: 5 to settle, 1 waiting for a release, 7 open\n", out)

    def test_waiting_for_a_release_passes_the_check(self) -> None:
        self.land("Fixes #5", branches=("dev",))
        self.answer([_node(5, body="- [x] all")])
        code, report = self.report("--check")
        self.assertEqual(code, 0)
        self.assertTrue(report["ok"])
        self.assertEqual([item["signal"] for item in report["findings"]], ["waiting_for_release"])

    def test_a_fixed_issue_is_reported_once_whatever_its_checklist(self) -> None:
        self.land("Fixes #1, fixes #2", branches=("dev", "main"))
        self.land("Fixes #3", branches=("dev",))
        self.answer([_node(1, body="- [x] all"), _node(2, labels=["audit"]), _node(3, labels=["audit"])])
        self.assertEqual(self.signals(), [("fixed_but_open", 1), ("fixed_but_open", 2), ("waiting_for_release", 3)])

    def test_the_default_branch_github_names_wins_over_a_stale_local_one(self) -> None:
        self.land("Fixes #1", branches=("dev",))
        self.answer([_node(1)], default="dev")
        self.assertEqual(self.report()[1]["default_branch"], "dev")
        self.assertEqual(self.signals(), [("fixed_but_open", 1)])

    def test_a_reopen_or_a_note_after_the_commit_settles_it(self) -> None:
        self.land("Fixes #1, fixes #7, fixes #72", "Refs #2, #3, #4", branches=("dev", "main"))
        items = "- [ ] open"
        self.answer([
            _node(1, reopened=NEW), _node(7, reopened=OLD), _node(72, body=items),
            _node(2, commented=NEW), _node(3, edited=NEW), _node(4, commented=OLD, edited=OLD),
        ])
        self.assertEqual(self.signals(), [("fixed_but_open", 7), ("refs_without_note", 4)])
        self.land("Refs #2", branches=("dev",), date="2026-04-01T00:00:00Z")
        self.assertIn(("refs_without_note", 2), self.signals())

    def test_a_failed_or_malformed_answer_is_an_error_not_an_empty_report(self) -> None:
        broken: list[dict[str, Any]] = [{**_node(1), "number": "1"}, {**_node(1), "body": None}]
        for node in broken:
            self.answer([node])
            code, out, err = self.cli("tickets", "--json")
            self.assertEqual((code, out), (1, ""))
            self.assertIn("gh answered an unexpected", err)
        self.env["LANEFATHER_GH"] = str(self.tmp / "no-gh")
        code, out, err = self.cli("tickets", "--json")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("cannot read the issues of owner/demo", err)
        self.assertFalse((self.tmp / "projects.json").exists(), "a read-only command registers nothing")

    def test_the_checklist_command_edits_only_after_a_good_read(self) -> None:
        self.answer([_node(72)])
        command = self.report()[1]["findings"][0]["command"]
        bin_dir, log = self.tmp / "bin", self.tmp / "gh.log"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        gh.write_text(f'#!/bin/sh\nif [ "$2" = view ]; then printf body; exit "$VIEW"; fi\nprintf "%s|" "$@" >{log}\n')
        gh.chmod(0o755)
        path = f"{bin_dir}{os.pathsep}{self.env['PATH']}"
        for view in ("1", "0"):
            subprocess.run(["bash", "-c", command], env={**self.env, "PATH": path, "VIEW": view})
            self.assertEqual(log.exists(), view == "0")
        self.assertIn("--body|body\n\n- [ ] <first open item>|", log.read_text())


class CapabilityTests(TicketCase):
    def test_capability_is_declared(self) -> None:
        _, out, _ = self.cli("capabilities", "--json")
        self.assertIn("tickets.outcomes", json.loads(out)["capabilities"])

    def test_promote_reads_no_network_for_the_gate(self) -> None:
        with mock.patch.object(github, "run_gh", side_effect=AssertionError("gh was called")):
            self.promote(self.change("feat: a (#5)"), ok=False)
            self.promote(self.commit("chore(tickets): outcomes", "Fixes #5"))


if __name__ == "__main__":
    unittest.main()
