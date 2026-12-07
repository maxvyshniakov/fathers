"""The review panel (fathers#151, fathers#272), the reviewer chosen through Mastack's `role` (fathers#150) and per
review (fathers#155): stand-in antigravity (`agy`), claude and role CLIs (support.py); no test starts a real reviewer
or spawns `codex`. The shared cases also run Mastack's own bin/role when present, read-only."""
from __future__ import annotations

import json
import os
import pathlib
import textwrap
from typing import Any
import unittest

from support import FIXTURES, MODELS_TABLE, NO_FINDINGS, TWO_FINDINGS, LaneCase

from lanefather import config, reviewer

FABLE_FINDINGS = textwrap.dedent("""\
    ```json
    {"findings": [
      {"severity": "P2", "file": "lib/api.txt", "line": 2, "title": "baz has no test", "detail": "add one"},
      {"severity": "P3", "file": "lib/api.txt", "line": 1, "title": "foo is unsorted", "detail": "sort it"}
    ]}
    ```
    """)
REAL_ROLE = pathlib.Path(os.environ.get("LANEFATHER_TEST_MASTACK_ROLE") or "~/mastack/bin/role").expanduser()
REVERSED_TABLE = textwrap.dedent("""\
    schema = 1
    [models.fable]
    id = "claude-fable-5-2"
    family = "anthropic"
    cli = "claude"
    [models.carbon]
    id = "gemini-4-carbon"
    family = "google"
    cli = "antigravity"
    [roles.review]
    choices = [
      { model = "fable", effort = "high" },
      { model = "carbon", effort = "medium" },
    ]
    """)


class ReviewCase(LaneCase):
    def setUp(self) -> None:
        super().setUp()
        self.table(MODELS_TABLE)

    def landed(self, lane_id: str = "a", path: str = "lib/api.txt", text: str = "foo\nbaz\n", *,
               agent: str | None = None) -> str:
        worktree = self.created(lane_id, path)
        self.commit(worktree, {path: text})
        self.lane("check", lane_id, *(("--agent", agent) if agent else ()))
        self.lane("land", lane_id, "--force-reason", "test post-land review")
        return worktree

    def configure(self, text: str) -> None:
        """Add to the project's [review] table on the integration branch, committed so land merges onto it."""
        config = self.integration / ".lanefather.toml"
        self.commit(self.integration, {".lanefather.toml": config.read_text() + "\n[review]\n" + text},
                    "configure the review")

    def panel(self, required: bool = False) -> None:
        self.configure('panel = ["carbon", "fable"]\n' + ("panel_required = true\n" if required else ""))

    def table(self, text: str) -> None:
        self.write(self.tmp / "table", "models.toml", text)
        self.env["LANEFATHER_MODELS"] = str(self.tmp / "table" / "models.toml")

    def role_calls(self, log: pathlib.Path) -> list[dict[str, Any]]:
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def members(self, label: str) -> list[tuple[str, str]]:
        return [(e["member"], e["status"]) for e in self.review(label)["panel"]]


class PanelTests(ReviewCase):
    def test_the_panel_runs_both_at_once_on_one_prompt_and_numbers_their_findings_together(self):
        self.review_text.write_text(TWO_FINDINGS)
        claude_text = self.tmp / "claude-review.md"
        claude_text.write_text(FABLE_FINDINGS)
        meet = self.tmp / "meet"
        os.mkfifo(meet)
        reviews = self.state / "reviews"
        self.env.update(FIXTURE_CLAUDE_TEXT=str(claude_text), FIXTURE_PANEL_MEET=str(meet),
                        FIXTURE_MEET_LIST=str(reviews))
        self.panel()
        self.landed()
        output = self.lane("review", "a")
        self.assertEqual(self.codex_calls(), [])
        agy = self.antigravity_calls()
        claude = self.claude_calls()
        self.assertEqual((len(agy), len(claude)), (1, 1))
        self.assertEqual(agy[0][1], claude[0][0], "one frozen checkout for both")
        # Carbon wrote its stream-json output before meeting; no answer file is beside the receipt while another runs.
        self.assertFalse([name for name in json.loads(pathlib.Path(str(reviews) + ".seen").read_text())
                          if name.endswith(".md")])
        prompt = (self.tmp / "antigravity.log.prompt").read_text()
        self.assertEqual(prompt, (self.tmp / "claude.log.prompt").read_text(), "one identical prompt")
        self.assertIn("+baz", prompt)
        receipt = self.review("a")
        self.assertEqual(receipt["status"], "finished")
        self.assertNotIn("forced", receipt, "a configured panel forces nothing")
        self.assertEqual([(e["member"], e["reviewer"], e["model"], e["effort"], e["status"], e["numbers"])
                          for e in receipt["panel"]],
                         [("carbon", "carbon", "gemini-4-carbon", "medium", "finished", [1, 2]),
                          ("fable", "fable", "claude-fable-5-2", "high", "finished", [3, 4])])
        self.assertTrue(all(isinstance(e["seconds"], (int, float)) for e in receipt["panel"]))
        self.assertEqual(pathlib.Path(receipt["panel"][1]["output"]).read_text(), FABLE_FINDINGS)
        self.assertEqual([(f["n"], f["reviewer"], f["severity"]) for f in receipt["findings"]],
                         [(1, "carbon", "P1"), (2, "carbon", "P2"), (3, "fable", "P2"), (4, "fable", "P3")])
        self.assertEqual(len(receipt["prompt_sha256"]), 64)
        self.assertEqual(receipt["reviewer"], "carbon+fable")
        self.assertIn("panel carbon: carbon gemini-4-carbon medium", output)
        self.assertIn("3. P2 lib/api.txt:2 baz has no test (fable)", output)
        # Marking works across the panel, and the gate holds while any reviewer's P1/P2 is unmarked.
        self.lane("review", "a", "--mark", "1", "rejected:not a bug", "--mark", "3", "rejected:covered")
        marked = self.lane("review", "a", "--mark", "2", "rejected:by design")
        self.assertIn("1 of 4 review findings unmarked (#4)", marked)
        compare = self.lane("review", "a", "--compare")
        self.assertIn(
            "carbon  gemini-4-carbon medium: 2 findings (p0 0, p1 1, p2 1, p3 0), fixed 0, rejected 2, unmarked 0",
            compare,
        )
        self.assertIn(
            "fable   claude-fable-5-2 high: 2 findings (p0 0, p1 0, p2 1, p3 1), fixed 0, rejected 1, unmarked 1",
            compare,
        )
        self.assertIn("#3 P2 lib/api.txt:2 baz has no test  [rejected: covered]", compare)
        self.assertIn("#4 P3 lib/api.txt:1 foo is unsorted  [unmarked]", compare)
        stats = json.loads(self.lane("stats", "--json"))
        self.assertEqual([(r["reviewer"], r["reviews"], r["findings"], r["p1"], r["p2"], r["p3"], r["fixed"],
                           r["rejected"], r["unmarked"]) for r in stats["reviewers"]],
                         [("carbon", 1, 2, 1, 1, 0, 0, 2, 0), ("fable", 1, 2, 0, 1, 1, 0, 1, 1)])
        self.assertIn("Reviewers:", self.lane("stats"))

    def test_one_failed_member_keeps_the_others_answer_and_holds_only_a_required_panel(self):
        self.review_text.write_text(NO_FINDINGS)
        self.env["FIXTURE_CLAUDE_FAIL"] = "1"
        self.panel()
        self.landed()
        output = self.lane("review", "a")
        receipt = self.review("a")
        self.assertEqual(receipt["status"], "finished")
        self.assertEqual(self.members("a"), [("carbon", "finished"), ("fable", "failed")])
        self.assertIn("overloaded", receipt["panel"][1]["error"])
        self.assertIn("panel fable: failed: the Fable run failed (exit 1)", output)
        tip = self.tip()
        self.assertFalse(json.loads(self.lane("findings", tip, "--json", ok=None))["held"])
        config = self.integration / ".lanefather.toml"
        config.write_text(config.read_text() + "panel_required = true\n")
        answer = json.loads(self.lane("findings", tip, "--json", ok=None))
        self.assertTrue(answer["held"])
        self.assertIn("panel member fable gave no review", answer["unfinished"][0]["text"])
        compare = self.lane("review", "a", "--compare")
        self.assertIn("fable   claude-fable-5-2 high: failed: the Fable run failed", compare)

    def test_required_panel_member_failure_exits_nonzero_and_holds_auto_done_until_forced_rerun(self) -> None:
        self.review_text.write_text(TWO_FINDINGS)
        self.env["FIXTURE_CLAUDE_FAIL"] = "1"
        self.panel(required=True)
        worktree = pathlib.Path(self.landed())

        output = self.lane("review", "a", ok=False)
        self.assertIn("panel fable: failed: the Fable run failed (exit 1)", output)
        self.assertIn("panel member fable gave no review ([review] panel_required)", output)
        self.assertEqual(self.record("a")["status"], "landed")
        self.assertTrue(worktree.exists())

        agy_before = len(self.antigravity_calls())
        repeat = self.lane("review", "a", ok=False)
        self.assertIn("panel member fable gave no review ([review] panel_required)", repeat)
        self.assertEqual(len(self.antigravity_calls()), agy_before)

        marked = self.lane("review", "a", "--mark", "1", "rejected:ok", "--mark", "2", "rejected:ok")
        self.assertIn("panel member fable gave no review ([review] panel_required)", marked)
        self.assertEqual(self.record("a")["status"], "landed")
        self.assertTrue(worktree.exists())

        del self.env["FIXTURE_CLAUDE_FAIL"]
        self.review_text.write_text(NO_FINDINGS)
        rerun = self.lane("review", "a", "--force-reason", "fable recovered")
        self.assertIn("Lane a done", rerun)
        self.assertEqual(self.record("a")["status"], "done")
        self.assertFalse(worktree.exists())
        self.assertIn("override review a: fable recovered", (self.state / "ledger.log").read_text())

    def test_missing_antigravity_cli_without_role_skips_carbon_and_a_required_panel_does_not_wait_for_it(self):
        self.env["LANEFATHER_ANTIGRAVITY"] = ""
        self.panel(required=True)
        self.landed()
        self.lane("review", "a")
        self.assertEqual(self.members("a"), [("carbon", "skipped"), ("fable", "finished")])
        self.assertIn("no Antigravity CLI", self.review("a")["panel"][0]["reason"])
        self.assertIn("its fallback fable is already on the panel", self.review("a")["panel"][0]["reason"])
        self.assertEqual(self.antigravity_calls(), [])
        self.assertEqual(self.codex_calls(), [])
        self.assertFalse(json.loads(self.lane("findings", self.tip(), "--json", ok=None))["held"])

    def test_a_panel_member_keeps_an_explicit_choice_note_and_adds_no_synthetic_note(self):
        note = "secondary reviewer: fresh context"
        self.models_table("carbon fable", textwrap.dedent(f"""\
              {{ model = "carbon", effort = "medium" }},
              {{ model = "fable", effort = "high", note = "{note}" }},
            """))
        self.panel()
        self.landed("own", "lib/own.txt", "baz\n", agent="claude-code")
        output = self.lane("review", "own")
        self.assertEqual(self.members("own"), [("carbon", "finished"), ("fable", "finished")])
        fable = self.review("own")["panel"][1]
        self.assertEqual((fable["reviewer"], fable["note"]), ("fable", note))
        self.assertNotIn("note", self.review("own")["panel"][0])
        self.assertIn(f"note: {note}", output)
        self.assertIn(f"note: {note}", self.lane("review", "own", "--compare"))
        self.with_role(pathlib.Path(self.env["LANEFATHER_MODELS"]).read_text())
        self.landed("role", "lib/role.txt", "baz\n", agent="claude-code")
        self.lane("review", "role")
        self.assertEqual(self.members("role"), [("carbon", "finished"), ("fable", "finished")])
        self.assertEqual(self.review("role")["panel"][1]["note"], note)

    def test_panel_members_run_regardless_of_implementer_agent_with_and_without_role(self):
        self.table(MODELS_TABLE)
        self.panel()
        self.landed("own", "lib/own.txt", "baz\n", agent="antigravity")
        self.lane("review", "own")
        self.assertEqual(self.members("own"), [("carbon", "finished"), ("fable", "finished")])
        self.assertNotIn("note", self.review("own")["panel"][0])
        self.with_role()
        self.landed("role", "lib/role.txt", "baz\n", agent="antigravity")
        self.lane("review", "role")
        self.assertEqual(self.members("role"), [("carbon", "finished"), ("fable", "finished")])
        self.assertEqual(len(self.antigravity_calls()), 2)

    def models_table(self, models: str, choices: str) -> None:
        """A models file with these [models.*] aliases (antigravity: google, claude: anthropic) and review choices."""
        found = {"carbon": ("gemini-4-carbon", "antigravity", "google"),
                 "neon": ("gemini-4-neon", "antigravity", "google"),
                 "fable": ("claude-fable-5-2", "claude", "anthropic"),
                 "opus": ("claude-opus-5-5", "claude", "anthropic"),
                 "sonnet": ("claude-sonnet-5-5", "claude", "anthropic")}
        text = "schema = 1\n" + "".join(
            f'[models.{name}]\nid = "{found[name][0]}"\ncli = "{found[name][1]}"\nfamily = "{found[name][2]}"\n'
            for name in models.split()) + "[roles.review]\nchoices = [\n" + choices + "]\n"
        self.table(text)

    def test_a_panel_member_takes_its_first_choice_that_holds_in_order(self):
        self.models_table("carbon fable", textwrap.dedent("""\
              { model = "carbon", effort = "low" },
              { model = "carbon", effort = "medium" },
              { model = "fable", effort = "high" },
            """))
        self.panel()
        self.landed(agent="antigravity")
        self.lane("review", "a")
        self.assertEqual(self.members("a"), [("carbon", "finished"), ("fable", "finished")])
        carbon = self.review("a")["panel"][0]
        self.assertEqual(carbon["effort"], "low")
        self.assertNotIn("note", carbon)

    def test_a_replacement_stands_in_when_panel_members_lack_their_cli(self):
        """With both Antigravity members lacking their CLI, Opus stands in for Carbon and Neon is skipped."""
        self.models_table("carbon neon opus", textwrap.dedent("""\
              { model = "carbon", effort = "medium" },
              { model = "neon", effort = "medium" },
              { model = "opus", effort = "medium" },
            """))
        self.configure('panel = ["carbon", "neon"]\n')
        self.env["LANEFATHER_ANTIGRAVITY"] = ""
        self.landed(agent="claude-code")
        self.lane("review", "a")
        panel = self.review("a")["panel"]
        self.assertEqual([(e["member"], e["reviewer"], e["status"]) for e in panel],
                         [("carbon", "opus", "finished"), ("neon", "neon", "skipped")])
        self.assertNotIn("note", panel[0])

    def test_a_replacement_carries_no_note_when_the_choice_defines_none(self):
        self.models_table("carbon opus sonnet", textwrap.dedent("""\
              { model = "carbon", effort = "medium" },
              { model = "opus", effort = "medium" },
            """))
        self.configure('panel = ["carbon", "sonnet"]\n')
        self.env["LANEFATHER_ANTIGRAVITY"] = ""
        self.landed(agent="antigravity")
        self.lane("review", "a")
        panel = self.review("a")["panel"]
        self.assertEqual([(e["member"], e["reviewer"], e["status"]) for e in panel],
                         [("carbon", "opus", "finished"), ("sonnet", "sonnet", "finished")])
        self.assertNotIn("note", panel[0])

    def test_the_single_reviewer_picks_choices_in_order_regardless_of_implementer_agent(self):
        self.table(MODELS_TABLE)
        self.landed(agent="antigravity")
        self.lane("review", "a")
        receipt = self.review("a")
        self.assertEqual((receipt["reviewer"], receipt["fallback"]), ("carbon", None))
        self.assertNotIn("panel", receipt)

    def test_a_panel_member_role_chose_runs_with_roles_model_and_effort(self):
        self.with_role()
        self.env["FIXTURE_ROLE_EFFORT"] = "high"
        self.panel()
        self.landed(agent="claude-code")
        self.lane("review", "a")
        carbon = self.review("a")["panel"][0]
        self.assertEqual((carbon["reviewer"], carbon["model"], carbon["effort"]), ("carbon", "gemini-4-carbon", "high"))
        execution = self.antigravity_calls()[-1]
        self.assertIn("high", execution)

    def test_every_member_reads_the_same_accepted_scope(self):
        decision = "https://github.com/fixture/straylight/issues/161#issuecomment-2541"
        body = "Owner decision: Fable and Carbon see the same scope."
        self.write(self.tmp, "issues.json", json.dumps({"161": {"number": 161, "title": "Panel scope",
                                                                "body": "Body of 161.", "updatedAt": "2026-11-01"}}))
        self.write(self.tmp, "api.json", json.dumps({"repos/fixture/straylight/issues/comments/2541": {
            "body": body, "user": {"login": "owner"}, "updated_at": "2026-11-02"}}))
        self.env.update(FAKE_GH_ISSUES=str(self.tmp / "issues.json"), FAKE_GH_API=str(self.tmp / "api.json"))
        self.panel()
        self.scoped("a", "--ticket", "161", "--decision", decision)
        self.commit(self.record("a")["worktree"], {"lib/api.txt": "foo\nbaz\n"})
        self.lane("check", "a")
        self.lane("land", "a", "--force-reason", "test post-land panel")
        self.lane("review", "a")
        prompt = (self.tmp / "antigravity.log.prompt").read_text()
        self.assertEqual(prompt, (self.tmp / "claude.log.prompt").read_text(), "one identical prompt")
        receipt = self.review("a")
        self.assertEqual(self.members("a"), [("carbon", "finished"), ("fable", "finished")])
        self.assertIs(receipt["scope_complete"], True)
        self.assertEqual([e["status"] for e in receipt["scope"]], ["ok", "ok"])
        for text in ("Body of 161.", body, *(f"digest {e['digest']}" for e in receipt["scope"])):
            self.assertIn(text, prompt)

    def test_a_panel_of_one_is_refused(self):
        self.configure('panel = ["carbon"]\n')
        self.assertIn("two reviewers or more", self.lane("list", ok=False))

    def test_receipt_readers_ignore_keys_they_do_not_know(self):
        self.landed()
        self.lane("review", "a")
        for name in ("a.receipt.json", "a.review.json"):
            path = self.state / name
            path.write_text(json.dumps(dict(json.loads(path.read_text()), later_field={"x": 1})))
        listed = json.loads(self.lane("list", "--all", "--json"))
        self.assertIn("a", [lane["id"] for lane in listed["lanes"]])
        self.assertIn("Review of a", self.lane("review", "a"))
        self.assertFalse(json.loads(self.lane("findings", self.tip(), "--json", ok=None))["held"])


class RoleTests(ReviewCase):
    def test_role_invokes_review_json_without_family_flag(self):
        log = self.with_role()
        self.env["CLAUDE_CODE_SESSION_ID"] = "implementer-session"
        self.landed()
        del self.env["CLAUDE_CODE_SESSION_ID"]
        self.assertEqual(json.loads((self.state / "a.receipt.json").read_text())["agent"], "claude-code")
        self.lane("review", "a")
        calls = self.role_calls(log)
        self.assertEqual(calls[0]["argv"], ["review", "--json"])
        self.assertEqual(calls[0]["models"], str(self.tmp / "mastack" / "models.toml"))
        receipt = self.review("a")
        self.assertEqual((receipt["reviewer"], receipt["model"], receipt["fallback"]),
                         ("carbon", "gemini-4-carbon", None))
        self.assertEqual(set(receipt["role"]), {"command", "chose", "skipped", "note"})
        self.assertEqual(self.codex_calls(), [])
        self.assertEqual(len(self.antigravity_calls()), 1)

    def test_role_skips_inactive_family_and_records_skip_reason(self):
        log = self.with_role(
            'schema = 1\n'
            'active_families = ["anthropic"]\n'
            '[models.carbon]\n'
            'id = "gemini-4-carbon"\n'
            'family = "google"\n'
            'cli = "antigravity"\n'
            '[models.fable]\n'
            'id = "claude-fable-5-2"\n'
            'family = "anthropic"\n'
            'cli = "claude"\n'
            '[roles.review]\n'
            'choices = [\n'
            '  { model = "carbon", effort = "medium" },\n'
            '  { model = "fable", effort = "high" },\n'
            ']\n'
        )
        self.env["ANTIGRAVITY_CONVERSATION_ID"] = "agy-conv"
        self.landed()
        del self.env["ANTIGRAVITY_CONVERSATION_ID"]
        self.assertEqual(json.loads((self.state / "a.receipt.json").read_text())["agent"], "antigravity")
        self.lane("review", "a")
        self.assertEqual(self.role_calls(log)[0]["argv"], ["review", "--json"])
        receipt = self.review("a")
        self.assertEqual((receipt["reviewer"], receipt["model"]), ("fable", "claude-fable-5-2"))
        self.assertEqual(receipt["fallback"], "carbon: family google is not in active_families")

    def test_role_with_no_recorded_agent_invokes_review_json_cleanly(self):
        log = self.with_role()
        self.landed()
        self.lane("review", "a")
        self.assertEqual(self.role_calls(log)[0]["argv"], ["review", "--json"])
        receipt = self.review("a")
        self.assertEqual(receipt["reviewer"], "carbon")
        self.assertNotIn("caution", receipt["role"])

    def test_a_role_that_fails_leaves_the_choice_to_the_models_file_as_before(self):
        self.with_role()
        self.env["FIXTURE_ROLE_EXIT"] = "2"
        self.landed()
        output = self.lane("review", "a")
        self.assertIn("cannot read the table", output)
        receipt = self.review("a")
        self.assertEqual(receipt["reviewer"], "carbon")
        self.assertIn("exit 2", receipt["role_error"])

    def shared_cases(self, real: pathlib.Path | None) -> None:
        cases = json.loads((FIXTURES / "review-role-cases.json").read_text())
        for index, case in enumerate(cases["cases"]):
            with self.subTest(case=case["name"]):
                table_text = case.get("table", cases["table"])
                if real:
                    self.with_role(table_text, real=real)
                else:
                    self.table(table_text)
                lane_id = f"case{index}"
                self.landed(lane_id, f"lib/{lane_id}.txt", "baz\n")
                self.lane("review", lane_id)
                self.assertEqual(self.review(lane_id)["reviewer"], case["expect"])
                self.assertEqual(self.codex_calls(), [])

    def test_panel_skips_member_outside_active_families(self):
        self.review_text.write_text(NO_FINDINGS)
        self.panel()
        self.table(
            'schema = 1\n'
            'active_families = ["anthropic"]\n'
            '[models.carbon]\n'
            'id = "gemini-4-carbon"\n'
            'family = "google"\n'
            'cli = "antigravity"\n'
            '[models.fable]\n'
            'id = "claude-fable-5-2"\n'
            'family = "anthropic"\n'
            'cli = "claude"\n'
            '[roles.review]\n'
            'choices = [\n'
            '  { model = "fable", effort = "high" },\n'
            ']\n'
        )
        self.landed()
        self.lane("review", "a")
        receipt = self.review("a")
        self.assertEqual(receipt["status"], "finished")
        self.assertEqual(self.members("a"), [("carbon", "skipped"), ("fable", "finished")])
        self.assertIn("active_families", receipt["panel"][0]["reason"])

    def test_the_shared_role_cases_choose_the_same_reviewer_without_role(self):
        self.shared_cases(None)

    @unittest.skipUnless(REAL_ROLE.is_file(), f"no Mastack role command at {REAL_ROLE}")
    def test_mastacks_own_role_chooses_the_same_reviewer_for_the_shared_cases(self):
        self.shared_cases(REAL_ROLE)


class ChosenReviewerTests(ReviewCase):
    """fathers#155, fathers#272: `review --reviewer carbon|fable|both` per call, and ordered choice fallbacks."""

    def test_a_forced_reviewer_runs_and_retired_codex_is_refused_without_subprocess(self):
        self.landed("fable", "lib/fable.txt", "baz\n")
        output = self.lane("review", "fable", "--reviewer", "fable")
        self.assertEqual(self.codex_calls(), [])
        receipt = self.review("fable")
        self.assertEqual((receipt["reviewer"], receipt["forced"]), ("fable", {"by": "flag", "reviewers": ["fable"]}))
        self.assertIn("forced by --reviewer fable", output)
        self.landed("retired", "lib/retired.txt", "baz\n")
        self.lane("review", "retired", "--reviewer", "codex", ok=False)
        self.assertEqual(self.codex_calls(), [])

    def test_both_runs_carbon_and_fable_into_one_list_that_marks_and_holds_until_every_finding_is_marked(self):
        self.review_text.write_text(TWO_FINDINGS)
        claude_text = self.tmp / "claude-review.md"
        claude_text.write_text(FABLE_FINDINGS)
        self.env["FIXTURE_CLAUDE_TEXT"] = str(claude_text)
        self.landed()
        self.lane("review", "a", "--reviewer", "both")
        receipt = self.review("a")
        self.assertEqual(receipt["forced"], {"by": "flag", "reviewers": ["carbon", "fable"]})
        self.assertEqual([(f["n"], f["reviewer"]) for f in receipt["findings"]],
                         [(1, "carbon"), (2, "carbon"), (3, "fable"), (4, "fable")])
        for number in ("1", "2", "3"):
            self.assertIn("unmarked", self.lane("review", "a", "--mark", number, "rejected:not here"))
        done = self.lane("review", "a", "--mark", "4", "rejected:not here")
        self.assertNotIn("unmarked", done)

    def test_reviewer_with_mark_compare_or_fix_lane_is_refused(self):
        self.landed()
        self.lane("review", "a")
        for extra in (("--mark", "1", "rejected:x"), ("--compare",), ("--fix-lane",)):
            with self.subTest(extra=extra):
                self.assertIn("does not combine", self.lane("review", "a", "--reviewer", "fable", *extra, ok=False))

    def test_the_forced_reviewer_also_runs_an_overall_review(self):
        self.landed()
        sha = self.tip()
        self.lane("review", "--overall", sha, "--since", f"{sha}~1", "--reviewer", "fable")
        receipt = self.review(f"ship-{sha[:12]}")
        self.assertEqual((receipt["reviewer"], receipt["forced"]["by"]), ("fable", "flag"))
        self.assertEqual(self.codex_calls(), [])

    def test_reversing_the_review_choices_reverses_the_preference_and_keeps_carbon_as_the_fallback(self):
        self.table(REVERSED_TABLE)
        self.landed("first")
        self.lane("review", "first")
        receipt = self.review("first")
        self.assertEqual((receipt["reviewer"], receipt["effort"], receipt["fallback"]), ("fable", "high", None))
        self.assertEqual(self.antigravity_calls(), [])
        # The ordered fallback goes both ways: a failed Fable hands the review to Carbon.
        self.env["FIXTURE_CLAUDE_FAIL"] = "1"
        self.landed("failed", "lib/failed.txt", "baz\n")
        self.lane("review", "failed")
        receipt = self.review("failed")
        self.assertEqual((receipt["status"], receipt["reviewer"]), ("finished", "carbon"))
        self.assertIn("the Fable run failed (exit 1)", receipt["fallback"])

    def test_panel_candidates_include_earlier_role_skipped_choices_as_stand_ins(self):
        carbon, fable = reviewer.DEFAULTS
        role = reviewer.Role(fable, {"carbon": "carbon: cooldown"})
        conditions = reviewer.Conditions(config.DEFAULT, role)
        conditions.claude = "/usr/bin/true"
        conditions.antigravity = "/usr/bin/true"
        ordered, skipped = reviewer._candidates(  # pyright: ignore[reportPrivateUsage]
            [carbon, fable],
            conditions,
            role,
            panel=True,
        )
        self.assertEqual([m.alias for m in ordered], ["fable", "carbon"])
        self.assertEqual(skipped, ["carbon: cooldown"])


class DesignQuestionTests(ReviewCase):
    def test_every_reviewer_is_asked_the_two_design_questions_and_a_design_finding_keeps_its_category(self):
        self.review_text.write_text('```json\n{"findings": [{"severity": "P2", "category": "design", "file": '
                                    '"lib/api.txt", "line": 2, "title": "baz copies foo", "detail": "reuse foo"}]}\n```\n')
        self.landed()
        output = self.lane("review", "a")
        prompt = (self.tmp / "antigravity.log.prompt").read_text()
        for text in ("does the change fit the structure it lands in, or is it bolted on beside it, and which "
                     "refactor would make it fit?",
                     "does it add a copy of behaviour the repository already has? name the existing code.",
                     "design (an answer to one of"):
            self.assertIn(text, " ".join(prompt.split()).lower())
        self.assertEqual(self.review("a")["findings"][0]["category"], "design")
        self.assertIn("P2 [design] lib/api.txt:2 baz copies foo", output)
