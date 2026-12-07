"""Tests of the independent review, review gate, and fix rounds (lanefather.review): replays of orchestration incidents in scratch Git repositories (support.py)."""
from __future__ import annotations

import json
import os
import pathlib
from typing import Any
import unittest

from support import MODELS_TABLE, NO_FINDINGS, SPREAD_FINDINGS, TWO_FINDINGS, LaneCase

from lanefather import review, review_record, reviewer
from lanefather.errors import LaneError


class ReviewParsingTests(unittest.TestCase):
    """Pure in-process finding extraction, fence parsing (#291), and formatting tests."""

    def test_findings_that_are_not_objects_leave_one_finding_to_read(self):
        text = 'No findings.\n\n```json\n{"findings": ["baz is dead", 3]}\n```\n'
        findings = reviewer._parse_findings(text)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(len(findings), 1)
        self.assertIn("read it and mark it", findings[0]["title"])
        self.assertIn("baz is dead", findings[0]["detail"])

    def test_findings_keep_a_known_category_and_a_package_misuse_names_its_package(self):
        text = (
            '```json\n{"findings": ['
            '{"severity": "P2", "category": "package-misuse", "package": "@acme/kit", "file": "a.css", "line": 3,'
            ' "title": "selector into the kit checkbox internals", "detail": "use the documented target"},'
            '{"severity": "P3", "category": "style", "package": "@acme/kit", "file": "b.ts", "line": 1,'
            ' "title": "t", "detail": "d"},'
            '{"severity": "P1", "file": "c.ts", "line": 2, "title": "old answer shape", "detail": "d"}]}\n```\n'
        )
        findings = reviewer._parse_findings(text)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(
            [(f["category"], f["package"]) for f in findings],
            [("package-misuse", "@acme/kit"), (None, None), (None, None)],
        )
        raw = {
            "status": "finished",
            "reviewer": "carbon",
            "model": "gemini-4-carbon",
            "effort": "medium",
            "findings": findings,
        }
        rec = review_record.ReviewRecord(
            label="a",
            raw=raw,
            phase=review_record.ReceiptPhase.FINISHED,
            verdict=review_record.derive_verdict(raw),
        )
        output = "\n".join(review.review_lines(rec))
        self.assertIn("P2 [package-misuse] a.css:3", output)

    def test_fenced_json_with_embedded_triple_backticks_in_string_parses_strictly(self):
        text = (
            "Review notes.\n\n"
            "```json\n"
            '{"findings": [{"severity": "P1", "file": "a.py", "line": 10, "title": "fence bug",'
            ' "detail": "keeps backticks", '
            '"falsifier": "extract_task_role(\'```\\\\nRole: implement\\\\n```\')"}]}\n'
            "```\n"
        )
        findings = reviewer._parse_findings(text, strict=True)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["title"], "fence bug")
        self.assertIn("```", findings[0]["falsifier"])

    def test_fenced_json_crlf_and_multiple_blocks_take_last_closed_block(self):
        text = (
            '```json\r\n{"findings": [{"severity": "P1", "title": "earlier"}]}\r\n```\r\n'
            'Prose\r\n'
            '```json\r\n{"findings": []}\r\n```\r\n'
        )
        self.assertEqual(reviewer._parse_findings(text, strict=True), [])  # pyright: ignore[reportPrivateUsage]

    def test_unclosed_trailing_json_fence_fails_closed_without_falling_back(self):
        text = (
            '```json\n{"findings": []}\n```\n\n'
            '```json\n{"findings": [{"severity": "P1", "title": "truncated"\n'
        )
        with self.assertRaises(LaneError):
            reviewer._parse_findings(text, strict=True)  # pyright: ignore[reportPrivateUsage]
        unreadable = reviewer._parse_findings(text, strict=False)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(len(unreadable), 1)
        self.assertIn("read it and mark it", unreadable[0]["title"])

    def test_empty_fenced_json_block_fails_closed(self):
        with self.assertRaises(LaneError):
            reviewer._parse_findings("```json\n```\n", strict=True)  # pyright: ignore[reportPrivateUsage]

    def test_outer_four_backtick_fence_quoting_unclosed_json_does_not_swallow_trailing_block(self):
        text = (
            "````markdown\n"
            "```json\n"
            '{"findings": [{"title": "truncated"\n'
            "````\n\n"
            "```json\n"
            '{"findings": []}\n'
            "```\n"
        )
        self.assertEqual(reviewer._parse_findings(text, strict=True), [])  # pyright: ignore[reportPrivateUsage]

    def test_four_backtick_and_uppercase_json_fences_parse_strictly(self):
        four_tick = (
            "````json\n"
            '{"findings": [{"severity": "P2", "title": "quoted fence", "detail": "has ``` inside"}]}\n'
            "````\n"
        )
        findings = reviewer._parse_findings(four_tick, strict=True)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["title"], "quoted fence")

        uppercase = '```JSON\n{"findings": []}\n```\n'
        self.assertEqual(reviewer._parse_findings(uppercase, strict=True), [])  # pyright: ignore[reportPrivateUsage]

    def test_record_external_delta_refuses_duplicate_finished_base_tip(self):
        import tempfile

        from lanefather import config, state

        base = "b" * 40
        tip = "c" * 40
        tree = "a" * 40
        with tempfile.TemporaryDirectory(prefix="lanefather-delta-guard-") as tmp_dir:
            store = state.Store(config.DEFAULT, directory=pathlib.Path(tmp_dir))
            primary_payload = {
                "reviewer": "fable",
                "tip": base,
                "tree": tree,
                "findings": [{"n": 1, "severity": "P3", "title": "base note", "detail": "ok", "mark": None}],
            }
            review_record.ReviewRecord.record_external(store, "l1", primary_payload)
            first = review_record.ReviewRecord.record_external_delta(
                store,
                "l1",
                {
                    "reviewer": "fable",
                    "findings": [{"n": 1, "severity": "P1", "title": "real bug", "detail": "fix", "mark": None}],
                },
                base=base,
                tip=tip,
                tree=tree,
            )
            assert first.raw is not None
            first_findings = review_record.extract_findings(first.raw["delta"])
            self.assertEqual(len(first_findings), 1)
            self.assertEqual(first_findings[0]["n"], 2)

            with self.assertRaisesRegex(LaneError, "already finished"):
                review_record.ReviewRecord.record_external_delta(
                    store,
                    "l1",
                    {"reviewer": "fable", "findings": []},
                    base=base,
                    tip=tip,
                    tree=tree,
                )

            reloaded = review_record.ReviewRecord.load(store, "l1")
            assert reloaded is not None and reloaded.raw is not None
            reloaded_findings = review_record.extract_findings(reloaded.raw["delta"])
            self.assertEqual(len(reloaded_findings), 1)
            self.assertEqual(reloaded_findings[0]["title"], "real bug")


class LaneReviewTests(LaneCase):
    """#570: one independent review per lane; tests legacy Sol/Opus models.toml table and fallback behavior."""

    def setUp(self):
        super().setUp()
        self.write(self.tmp / "table", "models.toml", MODELS_TABLE)
        self.env["LANEFATHER_MODELS"] = str(self.tmp / "table" / "models.toml")

    def landed(self, lane_id: str, path: str = "lib/api.txt", text: str = "foo\nbaz\n",
               extra: tuple[str, ...] = ()) -> str:
        worktree = self.created(lane_id, path)
        self.commit(worktree, {path: text})
        self.lane("check", lane_id)
        force = () if "--force-reason" in extra or path.endswith(".md") else ("--force-reason", "test post-land review")
        self.lane("land", lane_id, *extra, *force)
        return worktree

    def test_carbon_reviews_the_lane_diff_against_its_base_in_a_detached_checkout(self):
        self.review_text.write_text(TWO_FINDINGS)
        previous = self.tip()
        self.landed("a")
        tip = self.record("a")["landed"]["tip"]
        output = self.lane("review", "a")
        for text in ("gemini-4-carbon", "medium", "1. P1 lib/api.txt:2",
                     "baz is defined but nothing calls it", "2. P2 lib/api.txt:1",
                     "lanefather review a --mark <n> fixed:<merge>|rejected:<reason>"):
            self.assertIn(text, output)
        self.assertEqual(self.codex_calls(), [])
        calls = self.antigravity_calls()
        self.assertEqual(len(calls), 1)
        checkout = calls[0][1]
        self.assertNotEqual(checkout, self.record("a")["worktree"])
        self.assertFalse(os.path.exists(checkout), "the detached review checkout is removed")
        self.assertEqual(self.claude_calls(), [])
        prompt = (self.tmp / "antigravity.log.prompt").read_text()
        for text in ("Fixture rule: a shortcut keeps every check it skips", "Fixture ticket title",
                     "The fixture ticket body.", f"git diff {previous}...{tip}", '"findings"'):
            self.assertIn(text, prompt)
        receipt = self.review("a")
        self.assertEqual((receipt["status"], receipt["reviewer"], receipt["model"], receipt["effort"],
                          receipt["base"], receipt["tip"], receipt["fallback"]),
                         ("finished", "carbon", "gemini-4-carbon", "medium", previous, tip, None))
        self.assertEqual(receipt["tree"], self.git(self.repo, "rev-parse", tip + "^{tree}"))
        self.assertIsInstance(receipt["seconds"], (int, float))
        self.assertEqual([(f["n"], f["severity"], f["file"], f["line"], f["mark"]) for f in receipt["findings"]],
                         [(1, "P1", "lib/api.txt", 2, None), (2, "P2", "lib/api.txt", 1, None)])
        ledger = (self.state / "ledger.log").read_text()
        self.assertRegex(ledger, r"review a finished reviewer=carbon model=gemini-4-carbon effort=medium "
                                 r"seconds=\d+ findings=2 p0=0 p1=1 p2=1 p3=0")
        # Exactly one review per lane: a second run shows the first.
        self.assertIn("already reviewed", self.lane("review", "a"))
        self.assertEqual(len(self.antigravity_calls()), 1)

    def test_fable_reviews_when_antigravity_is_unavailable_or_legacy_codex_choice_is_listed(self):
        legacy_codex_table = (
            'schema = 1\n'
            '[models.sol]\nid = "gpt-6.1-sol"\nfamily = "openai"\ncli = "codex"\n'
            '[models.fable]\nid = "claude-fable-5-2"\nfamily = "anthropic"\ncli = "claude"\n'
            '[roles.review]\nchoices = [\n'
            '  { model = "sol", effort = "medium" },\n'
            '  { model = "fable", effort = "high" },\n'
            ']\n'
        )
        lane_id = "low"
        self.landed(lane_id, "lib/low.txt", "baz\n")
        for mode, why in (
            ("no-agy", "no Antigravity CLI"),
            ("legacy-codex", "sol runs on codex, which Lanefather cannot start"),
        ):
            with self.subTest(mode):
                (self.state / f"{lane_id}.review.json").unlink(missing_ok=True)
                saved_models = self.env["LANEFATHER_MODELS"]
                try:
                    if mode == "no-agy":
                        self.env["LANEFATHER_ANTIGRAVITY"] = ""
                    else:
                        legacy_path = self.write(self.tmp / "legacy", "models.toml", legacy_codex_table)
                        self.env["LANEFATHER_MODELS"] = str(legacy_path)
                    output = self.lane("review", lane_id)
                finally:
                    self.env.pop("LANEFATHER_ANTIGRAVITY", None)
                    self.env["LANEFATHER_MODELS"] = saved_models
                self.assertIn("claude-fable-5-2", output)
                self.assertEqual(self.codex_calls(), [], "retired codex driver never starts")
                claude = self.claude_calls()[-1]
                self.assertEqual(claude[1:8], ["-p", "--model", "claude-fable-5-2", "--effort", "high",
                                               "--allowedTools",
                                               "Read,Grep,Glob,Bash(git diff:*),Bash(git log:*),Bash(git show:*)"])
                prompt = (self.tmp / "claude.log.prompt").read_text()
                self.assertIn("Fixture rule", prompt)
                self.assertIn("+baz", prompt)
                receipt = self.review(lane_id)
                self.assertEqual((receipt["reviewer"], receipt["model"], receipt["effort"]),
                                 ("fable", "claude-fable-5-2", "high"))
                self.assertIn(why, receipt["fallback"])

    def test_an_error_an_empty_answer_or_a_failed_run_falls_back_to_fable_once(self):
        lane_id = "mid"
        self.landed(lane_id, "lib/mid.txt", "baz\n")
        for mode in ("error", "fail", "empty"):
            with self.subTest(mode):
                (self.state / f"{lane_id}.review.json").unlink(missing_ok=True)
                agy_before, claude_before = len(self.antigravity_calls()), len(self.claude_calls())
                self.env["FIXTURE_ANTIGRAVITY_MODE"] = mode
                output = self.lane("review", lane_id)
                del self.env["FIXTURE_ANTIGRAVITY_MODE"]
                self.assertEqual(len(self.antigravity_calls()) - agy_before, 1)
                self.assertEqual(len(self.claude_calls()) - claude_before, 1)
                self.assertEqual(self.codex_calls(), [])
                receipt = self.review(lane_id)
                self.assertEqual((receipt["status"], receipt["reviewer"]), ("finished", "fable"))
                self.assertIn("Carbon", receipt["fallback"])
                self.assertIn("claude-fable-5-2", output)

    def test_record_accepts_triple_backticks_inside_json_string_value(self):
        self.landed("fences")
        report = self.tmp / "report-fences.md"
        report.write_text(
            "```json\n"
            '{"findings": [{"severity": "P2", "file": "lib/api.txt", "line": 1, "title": "backtick falsifier",'
            ' "detail": "contains triple backticks", '
            '"falsifier": "extract_task_role(\'```\\\\nRole: implement\\\\n```\')"}]}\n'
            "```\n",
            encoding="utf-8",
        )
        output = self.lane("review", "fences", "--record", str(report), "--reviewer", "fable")
        self.assertIn("backtick falsifier", output)
        receipt = self.review("fences")
        self.assertEqual(len(receipt["findings"]), 1)
        self.assertIn("```", receipt["findings"][0]["falsifier"])

    def test_manual_mode_skips_post_land_delta_spawn_and_records_delta_without_force(self):
        for source_kind in ("default", "env", "toml", "settings"):
            with self.subTest(source_kind):
                lane_id = f"man-{source_kind}"
                worktree = self.created(lane_id, f"lib/{lane_id}.txt")
                self.commit(worktree, {f"lib/{lane_id}.txt": "v1\n"})
                base_report = self.tmp / f"{lane_id}-base.md"
                base_report.write_text(
                    '```json\n{"findings": [{"severity": "P3", "file": "lib/'
                    + lane_id
                    + '.txt", "line": 1, "title": "minor base note", "detail": "non-blocking"}]}\n```\n',
                    encoding="utf-8",
                )
                self.lane("review", lane_id, "--record", str(base_report), "--reviewer", "fable")
                self.lane("review", lane_id, "--mark", "1", "rejected:acceptable")
                # Post-review commit makes the pre-land review stale.
                self.commit(worktree, {f"lib/{lane_id}.txt": "v2\n"})
                self.lane("check", lane_id)
                saved_env_start = self.env.pop("LANEFATHER_REVIEW_START", None)
                settings_path = pathlib.Path(self.env["LANEFATHER_SETTINGS"])
                saved_settings = settings_path.read_text(encoding="utf-8") if settings_path.exists() else None
                config_args: tuple[str, ...] = ()
                try:
                    if source_kind == "default":
                        settings_path.unlink(missing_ok=True)
                    elif source_kind == "env":
                        self.env["LANEFATHER_REVIEW_START"] = "manual"
                    elif source_kind == "toml":
                        manual_toml = self.tmp / f"{lane_id}-manual.toml"
                        base_toml = (self.repo / ".lanefather.toml").read_text(encoding="utf-8")
                        manual_toml.write_text(base_toml + '\n[review]\nstart = "manual"\n', encoding="utf-8")
                        config_args = ("--config", str(manual_toml))
                    else:
                        settings_path.parent.mkdir(parents=True, exist_ok=True)
                        settings_path.write_text(
                            json.dumps({"v": 1, "settings": {"review.start": "manual"}}), encoding="utf-8"
                        )
                    agy_before = len(self.antigravity_calls())
                    claude_before = len(self.claude_calls())
                    land_out = self.lane(
                        *config_args, "land", lane_id, "--keep", "--force-reason", "post-fix test commit"
                    )
                    self.assertIn("delta review not started", land_out)
                    self.assertIn(f"review {lane_id} --record <file> --reviewer <alias>", land_out)
                    self.assertEqual(len(self.antigravity_calls()), agy_before)
                    self.assertEqual(len(self.claude_calls()), claude_before)
                    receipt = self.review(lane_id)
                    self.assertNotIn("delta", receipt)
                    # Record delta without --force-reason: renumbers findings after base, preserves base & marks.
                    delta_report = self.tmp / f"{lane_id}-delta.md"
                    if source_kind == "env":
                        delta_report.write_text('```json\n{"findings": []}\n```\n', encoding="utf-8")
                    else:
                        delta_report.write_text(
                            '```json\n{"findings": [{"severity": "P3", "file": "lib/'
                            + lane_id
                            + '.txt", "line": 1, "title": "minor delta note", "detail": "ok"}]}\n```\n',
                            encoding="utf-8",
                        )
                    rec_out = self.lane("review", lane_id, "--record", str(delta_report), "--reviewer", "fable")
                    updated = self.review(lane_id)
                    self.assertEqual(updated["findings"][0]["n"], 1)
                    self.assertEqual(updated["findings"][0]["title"], "minor base note")
                    self.assertEqual(updated["findings"][0]["mark"]["kind"], "rejected")
                    self.assertEqual(updated["findings"][0]["mark"]["reason"], "acceptable")
                    self.assertEqual(updated["delta"]["status"], "finished")
                    self.assertTrue(updated["delta"]["recorded"])
                    if source_kind != "env":
                        self.assertIn("minor delta note", rec_out)
                        self.assertEqual(updated["delta"]["findings"][0]["n"], 2)
                        self.assertEqual(updated["delta"]["findings"][0]["title"], "minor delta note")
                        self.lane("review", lane_id, "--mark", "2", "rejected:ok")
                    self.lane("done", lane_id)
                finally:
                    if saved_env_start is not None:
                        self.env["LANEFATHER_REVIEW_START"] = saved_env_start
                    else:
                        self.env.pop("LANEFATHER_REVIEW_START", None)
                    if saved_settings is not None:
                        settings_path.write_text(saved_settings, encoding="utf-8")
                    else:
                        settings_path.unlink(missing_ok=True)

    def test_a_stale_answer_of_an_earlier_run_never_stands_in_for_carbon(self):
        self.review_text.write_text(TWO_FINDINGS)
        self.landed("a")
        self.lane("review", "a")
        self.env["FIXTURE_ANTIGRAVITY_MODE"] = "empty"
        self.lane("review", "a", "--force-reason", "reviewer answer lost")
        receipt = self.review("a")
        self.assertEqual(receipt["reviewer"], "fable")
        self.assertIn("Carbon returned an empty review", receipt["fallback"])
        self.assertIn("override review a: reviewer answer lost", (self.state / "ledger.log").read_text())

    def test_without_an_antigravity_cli_fable_reviews_and_a_failed_fable_leaves_the_review_failed(self):
        self.landed("a")
        self.env["LANEFATHER_ANTIGRAVITY"] = ""
        self.env["FIXTURE_CLAUDE_FAIL"] = "1"
        output = self.lane("review", "a", ok=False)
        self.assertIn("review failed", output)
        receipt = self.review("a")
        self.assertEqual(receipt["status"], "failed")
        self.assertIn("no Antigravity CLI", receipt["fallback"])
        self.assertIn("overloaded", receipt["error"])
        # A failed review runs again without an override.
        del self.env["FIXTURE_CLAUDE_FAIL"]
        self.lane("review", "a")
        self.assertEqual(self.review("a")["status"], "finished")

    def test_codex_cli_is_never_probed_or_spawned_even_when_present_on_path(self):
        self.landed("a")
        self.lane("review", "a")
        self.assertEqual(self.codex_calls(), [])

    def test_land_starts_the_review_in_the_background_and_keeps_the_lane_until_it_is_marked(self):
        self.review_text.write_text(TWO_FINDINGS)
        hold = self.tmp / "release-review"
        self.env.update(FIXTURE_REVIEW_HOLD=str(hold), LANEFATHER_REVIEW_START="auto")
        worktree = self.landed("a")
        receipt = self.review("a")
        self.assertEqual(receipt["status"], "running", "land does not wait for the review")
        os.kill(receipt["pid"], 0)
        self.assertTrue(pathlib.Path(receipt["log"]).exists())
        self.assertIn("review running", self.lane("list"))
        hold.write_text("")
        receipt = self.wait_review("a")
        self.assertEqual((receipt["status"], len(receipt["findings"])), ("finished", 2))
        self.assertTrue(pathlib.Path(worktree).exists(), "the fix round runs in the lane's worktree")
        self.assertEqual(self.record("a")["status"], "landed")
        output = self.lane("done", "a", ok=False)
        self.assertIn("2 of 2 review findings unmarked", output)
        self.assertIn("lanefather review a --mark", output)
        self.lane("review", "a", "--mark", "1", "rejected:baz is the new entry point", "--mark", "2",
                  "rejected:covered by checks/lib.sh")
        self.assertFalse(pathlib.Path(worktree).exists(), "marking the last finding finishes the lane")
        self.assertEqual(self.record("a")["status"], "done")

    def test_a_docs_only_lane_and_a_fix_lane_get_no_review(self):
        self.env["LANEFATHER_REVIEW_START"] = "auto"
        worktree = self.landed("docs", "docs/guide.md", "words\n")
        receipt = self.review("docs")
        self.assertEqual(receipt["status"], "exempt")
        self.assertIn("documentation only", receipt["exempt"])
        self.assertEqual(self.codex_calls(), [])
        self.assertFalse(pathlib.Path(worktree).exists(), "an exempt lane finishes at land as before")


class ReviewGateCase(LaneCase):
    def setUp(self):
        super().setUp()
        self.git(self.repo, "branch", "dev")
        self.write(self.tmp / "table", "models.toml", MODELS_TABLE)
        self.env["LANEFATHER_MODELS"] = str(self.tmp / "table" / "models.toml")

    def landed(self, lane_id: str, path: str, text: str) -> str:
        worktree = self.created(lane_id, path)
        self.commit(worktree, {path: text})
        self.lane("check", lane_id)
        is_plain_docs = path in ("docs/guide.md", "README.md", "lib/notes.md")
        force = () if is_plain_docs else ("--force-reason", "test post-land review")
        self.lane("land", lane_id, *force)
        return worktree


class ReviewGateTests(ReviewGateCase):
    """#570: promote moves dev only once every lane landed since dev has a finished review with each finding marked;
    --ship runs one overall review."""

    def test_land_reports_another_lanes_finished_findings_and_audits_the_override(self):
        self.review_text.write_text(SPREAD_FINDINGS)
        self.landed("a", "lib/api.txt", "foo\nbaz\n")
        self.lane("review", "a")
        worktree = self.created("b", "lib/b.txt")
        self.commit(worktree, {"lib/b.txt": "b\n"})
        self.lane("check", "b")
        self.review_text.write_text(NO_FINDINGS)
        self.lane("review", "b")
        previous = self.tip()
        blocked = self.lane("land", "b", ok=False)
        self.assertEqual(self.tip(), previous)
        for n in (1, 2):
            self.assertIn(f"lanefather review a --mark {n} fixed:<merge>", blocked)
            self.assertIn(f"lanefather review a --mark {n} rejected:<reason>", blocked)
        self.assertIn("lanefather review a --fix-lane", blocked)
        self.assertIn("lanefather start <fix-id> --fix-of a", blocked)
        self.assertIn("P3, does not block", blocked)
        queue = self.lane("list")
        self.assertEqual(queue.splitlines()[-1], "1 finished review with unmarked findings: a#1, a#2, a#3, a#4")

        forced = self.lane("land", "b", "--force-reason", "owner requested an urgent land")
        audit = self.record("b")["overrides"][-1]
        self.assertEqual(audit["reason"], "owner requested an urgent land")
        self.assertEqual(len(audit["refusals"]), 2)
        # Review of fathers#172, finding 3: a forced land prints each held finding it overrides, worded as refused.
        for refusal in audit["refusals"]:
            self.assertIn(f"- {refusal}", blocked)
            self.assertIn(f"lane: overridden: {refusal}", forced)
        self.assertIn("override land b: owner requested an urgent land", (self.state / "ledger.log").read_text())

        self.lane("review", "a", "--mark", "1", "rejected:known", "--mark", "2", "rejected:known")
        worktree = self.created("c", "lib/c.txt")
        self.commit(worktree, {"lib/c.txt": "c\n"})
        self.lane("check", "c")
        self.review_text.write_text(NO_FINDINGS)
        self.lane("review", "c")
        self.assertIn("P3, does not block", self.lane("land", "c"))
        self.assertEqual(self.record("c")["overrides"], [])

        # Plural list summary and fix lane blocked by an unrelated open review.
        self.review_text.write_text(TWO_FINDINGS)
        self.lane("review", "c", "--force-reason", "re-review with findings")
        plural = self.lane("list")
        self.assertIn("2 finished reviews with unmarked findings:", plural.splitlines()[-1])
        self.lane("review", "a", "--mark", "1", "rejected:known")  # still has #3, #4 P3; reopen blocking via c
        self.lane("start", "fix-a", "--fix-of", "a", "--ticket", "1", "--claims", "lib/fix-a.txt", "--create")
        fix_wt = self.record("fix-a")["worktree"]
        self.commit(fix_wt, {"lib/fix-a.txt": "fix\n"})
        self.lane("check", "fix-a")
        fix_blocked = self.lane("land", "fix-a", ok=False)
        self.assertIn("--fix-of a,c", fix_blocked)
        for n in (1, 2):
            self.lane("review", "c", "--mark", str(n), "rejected:known")
        for n in (3, 4):
            self.lane("review", "a", "--mark", str(n), "rejected:known")
        self.assertEqual(self.lane("list").splitlines()[-1], "0 finished reviews with unmarked findings")

    def test_promote_refuses_while_a_finding_is_unmarked_and_moves_dev_once_each_is_marked(self):
        self.landed("clean", "lib/clean.txt", "clean\n")
        self.lane("review", "clean")
        self.review_text.write_text(TWO_FINDINGS)
        self.landed("a", "lib/api.txt", "foo\nbaz\n")
        self.lane("review", "a")
        tip = self.tip()
        output = self.lane("promote", tip, "--no-push", "--wait", "0", ok=False)
        # fathers#109: unmarked P1/P2 findings of a finished review hold the batch gate too, naming the commands.
        self.assertNotIn("batch gate green", output)
        self.assertIn("P1/P2 review findings unmarked (or marked fixed outside the SHA) hold the batch gate and dev", output)
        self.assertIn("lane a (#404): finding #1 P1 lib/api.txt:2 baz is defined but nothing calls it", output)
        self.assertIn("lane a (#404): finding #2 P2", output)
        self.assertNotIn("lane clean", output)
        self.assertNotEqual(self.git(self.repo, "rev-parse", "dev"), tip)
        self.assertIn("not a commit", self.lane("review", "a", "--mark", "2", "fixed:0123456789", ok=False))
        self.assertIn("give the reason", self.lane("review", "a", "--mark", "1", "rejected:", ok=False))
        self.lane("review", "a", "--mark", "1", "rejected:baz is the new entry point")
        held = self.lane("promote", tip, "--no-push", "--wait", "0", ok=False)
        self.assertIn("lane a (#404): finding #2 P2", held)
        self.assertNotIn("finding #1", held)
        fix = self.commit(self.integration, {"calls/main.txt": "foo\nbaz\n"}, "fix: call baz")
        self.lane("review", "a", "--mark", "2", f"fixed:{fix[:12]}")
        marks = [f["mark"] for f in self.review("a")["findings"]]
        self.assertEqual([m["kind"] for m in marks], ["rejected", "fixed"])
        self.assertEqual((marks[0]["reason"], marks[1]["merge"]), ("baz is the new entry point", fix))
        runs = len(self.verify_runs())
        self.lane("promote", fix, "--no-push", "--wait", "0")
        self.assertEqual(self.git(self.repo, "rev-parse", "dev"), fix)
        self.assertEqual(len(self.verify_runs()) - runs, 1, "only the moved tip is gated")
        ledger = (self.state / "ledger.log").read_text()
        self.assertIn("review-mark a 1 rejected", ledger)
        self.assertIn(f"review-mark a 2 fixed:{fix[:10]}", ledger)
        self.assertIn("review-marked a fixed=1 rejected=1", ledger)
        # Lanes in dev no longer count.
        self.review_text.write_text(NO_FINDINGS)
        self.landed("later", "lib/later.txt", "later\n")
        self.lane("review", "later")
        self.lane("promote", self.tip(), "--no-push", "--wait", "0")

    def test_a_missing_or_running_review_refuses_promote_and_force_reason_is_logged(self):
        self.landed("a", "lib/api.txt", "foo\nbaz\n")
        tip = self.tip()
        output = self.lane("promote", tip, "--no-push", "--wait", "0", ok=False)
        self.assertIn("lane a (#404): no review", output)
        self.assertIn("--force-reason", output)
        self.lane("promote", tip, "--no-push", "--wait", "0", "--force-reason", "reviewed by the interim script")
        self.assertEqual(self.git(self.repo, "rev-parse", "dev"), tip)
        self.assertRegex((self.state / "ledger.log").read_text(),
                         rf"override promote {tip}: reviewed by the interim script \(lane a \(#404\): no review")

    def test_a_docs_only_lane_does_not_hold_promote(self):
        self.landed("docs", "docs/guide.md", "words\n")
        self.lane("promote", self.tip(), "--no-push", "--wait", "0")

    def test_the_fix_round_runs_in_the_landed_lanes_worktree_on_a_follow_up_lane(self):
        self.review_text.write_text(TWO_FINDINGS)
        worktree = self.landed("a", "lib/api.txt", "foo\nbaz\n")
        self.lane("review", "a")
        output = self.lane("review", "a", "--fix-lane")
        self.assertIn("Lane a-review-fixes: ticket #404", output)
        self.assertIn("git checkout -B lane/a-review-fixes integrate/q", output)
        fix = self.record("a-review-fixes")
        self.assertEqual((fix["status"], fix["kind"], fix["review_fix_of"], fix["worktree"]),
                         ("active", "fix", "a", worktree))
        self.assertIsNone(self.record("a")["worktree"])
        self.assertEqual(self.record("a")["handed_over"]["to"], "a-review-fixes")
        self.assertNotIn("fix_lane", self.review("a"))
        # The resumed agent stays in its worktree: a new branch from the integration tip, then the usual check.
        self.git(worktree, "checkout", "-q", "-B", "lane/a-review-fixes", "integrate/q")
        self.commit(worktree, {"calls/main.txt": "foo\nbaz\n"}, "fix(review): call baz")
        self.lane("check", "a-review-fixes", cwd=worktree)
        output = self.lane("land", "a-review-fixes")
        receipt = self.review("a-review-fixes")
        self.assertEqual(receipt["status"], "exempt")
        self.assertIn("fix round of a's review", receipt["exempt"])
        self.assertEqual(len(self.antigravity_calls()), 1, "nobody reviews the fix")
        self.assertIn("Lane a-review-fixes done", output)
        merge = self.record("a-review-fixes")["landed"]["merge"]
        self.lane("review", "a", "--mark", "1", "fixed:a-review-fixes", "--mark", "2", "rejected:out of scope")
        self.assertEqual(self.review("a")["findings"][0]["mark"]["merge"], merge)
        self.assertEqual(self.record("a")["status"], "done")
        self.lane("promote", self.tip(), "--no-push", "--wait", "0")

    def test_a_batch_fix_lane_for_several_parents_lands_exempt_and_its_merge_marks_their_findings(self):
        # fathers#174: one fix lane, started with --fix-of, fixes the findings of several landed lanes.
        self.review_text.write_text(TWO_FINDINGS)
        # Both land while their reviews are pending. The later fix can pass the finished reviews of its parents.
        self.landed("a", "lib/api.txt", "foo\nbaz\n")
        self.landed("b", "lib/b.txt", "b\n")
        self.lane("review", "a")
        self.lane("review", "b")
        output = self.start("review-fixes-r3", "calls/**",
                            extra=("--base", self.tip(), "--fix-of", "a,b", "--create"))
        self.assertNotIn("names no parent", output)
        fix = self.record("review-fixes-r3")
        self.assertEqual(fix["review_fix_of"], "a", "the old check reads this as one lane ID")
        self.assertEqual(fix["review_fix_of_all"], ["a", "b"])
        # A live record from the release that first introduced --fix-of stays usable and is normalized on write.
        old = dict(fix, review_fix_of=fix["review_fix_of_all"])
        del old["review_fix_of_all"]
        (self.state / "review-fixes-r3.json").write_text(json.dumps(old))
        self.commit(fix["worktree"], {"calls/main.txt": "foo\nbaz\n"}, "fix(review): call baz")
        self.lane("check", "review-fixes-r3", cwd=fix["worktree"])
        output = self.lane("land", "review-fixes-r3", "--into", str(self.integration))
        receipt = self.review("review-fixes-r3")
        self.assertEqual(receipt["status"], "exempt")
        self.assertIn("the fix round of the reviews of a and b", receipt["exempt"])
        self.assertEqual(len(self.antigravity_calls()), 2, "nobody reviews the fix")
        self.assertIn("Lane review-fixes-r3 done", output)
        self.assertEqual(self.record("review-fixes-r3")["review_fix_of"], "a")
        self.assertEqual(self.record("review-fixes-r3")["review_fix_of_all"], ["a", "b"])
        kinds = [json.loads(line)["kind"] for line in self.events.read_text().splitlines()]
        self.assertIn("review.exempted", kinds)
        merge = self.record("review-fixes-r3")["landed"]["merge"]
        for parent in ("a", "b"):
            self.lane("review", parent, "--mark", "1", "fixed:review-fixes-r3", "--mark", "2", "rejected:out of scope")
            self.assertEqual(self.review(parent)["findings"][0]["mark"]["merge"], merge)
            self.assertEqual(self.record(parent)["status"], "done")
        self.lane("promote", self.tip(), "--no-push", "--wait", "0")

    def test_a_dropped_lane_cannot_be_a_fix_parent(self):
        self.start("dropped", "lib/**")
        self.lane("drop", "dropped")
        output = self.start("fix", "lib/**", extra=("--fix-of", "dropped"), ok=False)
        self.assertIn("lane dropped is done, not landed", output)

        worktree = self.created("old-fix", "calls/**")
        # An older checkout could register the bad parent; land still reviews its changes.
        old = dict(self.record("old-fix"), review_fix_of="dropped")
        (self.state / "old-fix.json").write_text(json.dumps(old))
        self.commit(worktree, {"calls/old-fix.txt": "foo\n"})
        self.lane("check", "old-fix")
        self.assertIn("review not started", self.lane("land", "old-fix", "--force-reason", "test old-fix land"))
        self.assertFalse((self.state / "old-fix.review.json").exists())

    def test_fix_registration_requires_finished_reviews_with_unmarked_findings(self):
        self.landed("a", "lib/api.txt", "foo\nbaz\n")
        for review_state in ("missing", "clean", "fully-marked"):
            with self.subTest(review_state):
                if review_state == "clean":
                    self.review_text.write_text(NO_FINDINGS)
                    self.lane("review", "a")
                elif review_state == "fully-marked":
                    self.review_text.write_text(TWO_FINDINGS)
                    self.lane("review", "a", "--force-reason", "repeat with findings")
                    self.lane("review", "a", "--mark", "1", "rejected:done", "--mark", "2", "rejected:done")
                output = self.start(f"fix-{review_state}", "calls/**", extra=("--fix-of", "a"), ok=False)
                self.assertIn("lane a has no finished review with unmarked findings", output)

    def test_start_names_fix_parents_and_warns_a_fix_lane_that_names_none(self):
        self.review_text.write_text(TWO_FINDINGS)
        self.landed("a", "lib/api.txt", "foo\nbaz\n")
        self.lane("review", "a")
        self.start("a-fixes", "calls/**", extra=("--fix-of", "a", "--create"))
        # One parent keeps the string an older Lanefather reads.
        self.assertEqual(self.record("a-fixes")["review_fix_of"], "a")
        self.assertEqual(self.record("a-fixes")["review_fix_of_all"], ["a"])
        worktree = self.record("a-fixes")["worktree"]
        self.commit(worktree, {"calls/main.txt": "foo\nbaz\n"})
        self.lane("check", "a-fixes", cwd=worktree)
        receipt = json.loads((self.state / "a-fixes.receipt.json").read_text())
        self.assertNotIn("fix_of", receipt, "start --fix-of runs its own plan with one parent too")
        refused = self.start("review-fixes-r4", "docs/**", ok=False)
        self.assertIn("review-fixes-r4 looks like a fix lane but names no parent", refused)
        self.assertIn("--fix-of", refused)
        self.start("review-fixes-r4", "docs/**", extra=("--force-reason", "standalone docs cleanup"))
        self.assertIn("--fix-of nosuch: no lane by that name",
                      self.start("x-fix", "native/**", extra=("--fix-of", "a,nosuch"), ok=False))
        self.assertIn("--fix-of review-fixes-r4: lane review-fixes-r4 is planned, not landed",
                      self.start("y-fix", "native/**", extra=("--fix-of", "review-fixes-r4"), ok=False))

    def test_a_literal_base_lane_landed_with_into_gets_a_fix_lane_on_the_integration_branch(self):
        # Replay (lanefather#1): voice-p2-provider-benchmark registered at a commit, landed with --into, and its fix
        # header said git checkout -B <fix> <that commit>, which lacks the files to fix.
        self.review_text.write_text(TWO_FINDINGS)
        registered = self.tip()
        self.lane("start", "a", "--ticket", "404", "--base", registered, "--claims", "lib/**", "--create")
        worktree = self.record("a")["worktree"]
        self.commit(worktree, {"lib/api.txt": "foo\nbaz\n"})
        self.lane("check", "a")
        self.lane("land", "a", "--into", str(self.integration), "--force-reason", "test post-land review")
        self.lane("review", "a")
        output = self.lane("review", "a", "--fix-lane")
        self.assertIn("git checkout -B lane/a-review-fixes integrate/q", output)
        self.assertNotIn(registered, output)
        fix = self.record("a-review-fixes")
        self.assertEqual((fix["base"], fix["base_sha"]), ("integrate/q", self.record("a")["landed"]["merge"]))
        self.assertEqual(self.record("a")["base"], registered, "the landed lane keeps its registration")
        # The integration advances; the fix branch starts from its tip and plans only the fix.
        self.commit(self.integration, {"unowned/arrived.txt": "x\n"}, "the integration moves on")
        self.git(worktree, "checkout", "-q", "-B", "lane/a-review-fixes", "integrate/q")
        self.commit(worktree, {"calls/main.txt": "foo\nbaz\n"}, "fix(review): call baz")
        self.lane("check", "a-review-fixes", cwd=worktree)
        receipt = json.loads((self.state / "a-review-fixes.receipt.json").read_text())
        self.assertEqual(receipt["outside_claims"], ["calls/main.txt"])
        self.assertFalse(receipt["full"])

    def test_a_fix_lane_is_refused_when_no_branch_holds_the_landed_merge(self):
        self.review_text.write_text(TWO_FINDINGS)
        self.lane("start", "a", "--ticket", "404", "--base", self.tip(), "--claims", "lib/**", "--create")
        self.commit(self.record("a")["worktree"], {"lib/api.txt": "foo\nbaz\n"})
        self.lane("check", "a")
        self.lane("land", "a", "--into", str(self.integration), "--force-reason", "test post-land review")
        self.lane("review", "a")
        self.git(self.integration, "checkout", "-q", "--detach", self.record("a")["landed"]["previous"])
        output = self.lane("review", "a", "--fix-lane", ok=False)
        self.assertIn(self.record("a")["landed"]["merge"][:10], output)
        self.assertIn(str(self.integration), output)
        self.assertFalse((self.state / "a-review-fixes.json").exists())

    def test_a_fix_lane_refusal_names_an_integration_worktree_that_is_gone(self):
        self.review_text.write_text(TWO_FINDINGS)
        self.lane("start", "a", "--ticket", "404", "--base", self.tip(), "--claims", "lib/**", "--create")
        self.commit(self.record("a")["worktree"], {"lib/api.txt": "foo\nbaz\n"})
        self.lane("check", "a")
        self.lane("land", "a", "--into", str(self.integration), "--force-reason", "test post-land review")
        self.lane("review", "a")
        record = self.record("a")
        gone = str(self.tmp / "gone-integration")
        record["landed"]["integration"] = gone
        (self.state / "a.json").write_text(json.dumps(record))
        output = self.lane("review", "a", "--fix-lane", ok=False)
        self.assertIn(f"its integration worktree {gone} is gone", output)
        self.assertFalse((self.state / "a-review-fixes.json").exists())

    def test_the_fix_lane_claims_only_the_files_its_findings_name_and_check_widens_it_from_its_diff(self):
        """#586: the fix lane inherits none of the landed lane's claims, so a lane started since on a path the
        landed lane widened to does not block the hand-over."""
        self.review_text.write_text(SPREAD_FINDINGS)
        worktree = self.created("a", "lib/api.txt")
        self.commit(worktree, {"lib/api.txt": "foo\nbaz\n", "docs/guide.md": "foo\n"})
        self.assertIn("claims widened: docs/guide.md", self.lane("check", "a"))
        self.lane("land", "a", "--force-reason", "test post-land review")
        self.lane("review", "a")
        self.start("b", "docs/**")
        output = self.lane("review", "a", "--fix-lane")
        self.assertIn("Claims: lib/api.txt\n", output)
        self.assertIn("docs/guide.md stays out of the fix lane's claims: lane b (#404) claims docs/**", output)
        fix = self.record("a-review-fixes")
        self.assertEqual((fix["claims"], fix["review_fix_of"], fix["worktree"]), (["lib/api.txt"], "a", worktree))
        self.assertEqual(self.record("a")["claims"], ["lib/api.txt", "docs/guide.md"], "the landed lane keeps its own")
        # The fix grows the lane's claims from its own diff, as any lane's check does (#574).
        self.git(worktree, "checkout", "-q", "-B", "lane/a-review-fixes", "integrate/q")
        self.commit(worktree, {"calls/main.txt": "foo\nbaz\n"}, "fix(review): call baz")
        self.assertIn("claims widened: calls/main.txt", self.lane("check", "a-review-fixes", cwd=worktree))
        self.assertEqual(self.record("a-review-fixes")["claims"], ["lib/api.txt", "calls/main.txt"])
        self.lane("land", "a-review-fixes")
        self.assertIn("fix round of a's review", self.review("a-review-fixes")["exempt"])
        self.lane("review", "a", "--mark", "1", "fixed:a-review-fixes", "--mark", "2", "rejected:the guide is right",
                  "--mark", "3", "rejected:outside", "--mark", "4", "rejected:no file")
        self.assertEqual(self.review("a")["findings"][0]["mark"]["merge"],
                         self.record("a-review-fixes")["landed"]["merge"])
        # promote counts the fix lane as the fix round, not as an unreviewed lane.
        self.lane("promote", self.tip(), "--no-push", "--wait", "0")
        self.assertEqual(self.git(self.repo, "rev-parse", "dev"), self.tip())

    def test_ship_runs_one_overall_review_of_main_to_the_sha_and_files_its_findings_as_tickets(self):
        self.landed("a", "lib/api.txt", "foo\nbaz\n")
        self.lane("review", "a")
        main, tip = self.git(self.repo, "rev-parse", "main"), self.tip()
        self.review_text.write_text(TWO_FINDINGS)
        self.env["LANEFATHER_REVIEW_START"] = "auto"
        output = self.lane("promote", tip, "--ship", "--no-push", "--wait", "0")
        self.assertIn("overall review", output)
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), tip, "the review does not hold the ship")
        receipt = self.wait_review(f"ship-{tip[:12]}")
        self.assertEqual((receipt["status"], receipt["kind"], receipt["base"], receipt["tip"], receipt["reviewer"]),
                         ("finished", "overall", main, tip, "carbon"))
        self.assertIn(f"git diff {main}...{tip}", (self.tmp / "antigravity.log.prompt").read_text())
        # One issue that lists every finding as a checklist (owner decision on #570).
        log = (self.tmp / "gh.log").read_text()
        self.assertEqual(log.count("issue create"), 1)
        created = log[log.index("issue create"):]
        self.assertIn(f"Overall review of {tip[:10]}: 2 findings", created)
        self.assertIn("- [ ] **P1** `lib/api.txt:2` baz is defined but nothing calls it", created)
        self.assertIn("- [ ] **P2** `lib/api.txt:1` foo lost its consumer test", created)
        self.assertIn("#347", created)
        self.assertTrue(receipt["issue"].startswith("https://github.com/fixture/"))
        # Once: shipping the same SHA again starts no second review.
        self.assertIn("ticket https://github.com/fixture/", self.lane("promote", tip, "--ship", "--no-push", "--wait",
                                                                      "0"))
        execs = len(self.antigravity_calls())
        self.assertIn("already ran", self.lane("promote", tip, "--ship", "--no-push", "--wait", "0"))
        self.assertEqual(len(self.antigravity_calls()), execs)


class ReviewFixRoundTests(ReviewGateCase):
    """The #570 review findings: fixed marks in the promoted SHA, recoverable overall reviews, and a narrow
    documentation exemption."""

    def test_a_finding_marked_fixed_by_a_merge_after_the_batch_tip_holds_that_tip(self):
        self.review_text.write_text(TWO_FINDINGS)
        self.landed("a", "lib/api.txt", "foo\nbaz\n")
        self.lane("review", "a")
        tip = self.tip()
        fix = self.commit(self.integration, {"calls/main.txt": "foo\nbaz\n"}, "fix: call baz")
        self.lane("review", "a", "--mark", "1", f"fixed:{fix}", "--mark", "2", "rejected:out of scope")
        output = self.lane("promote", tip, "--no-push", "--wait", "0", ok=False)
        self.assertIn(f"lane a (#404): finding #1 is marked fixed by {fix[:10]}, which is not in {tip[:10]}", output)
        self.assertNotEqual(self.git(self.repo, "rev-parse", "dev"), tip)
        self.lane("promote", fix, "--no-push", "--wait", "0")

    def ship(self, tip: str, ok: bool = True) -> str:
        return self.lane("promote", tip, "--ship", "--no-push", "--wait", "0", ok=ok)

    def test_a_failed_overall_review_runs_again_on_its_original_base(self):
        self.landed("a", "lib/api.txt", "foo\nbaz\n")
        self.lane("review", "a")
        main, tip = self.git(self.repo, "rev-parse", "main"), self.tip()
        self.env.update(LANEFATHER_REVIEW_START="auto", FIXTURE_ANTIGRAVITY_MODE="fail", FIXTURE_CLAUDE_FAIL="1")
        self.ship(tip)
        self.assertEqual(self.wait_review(f"ship-{tip[:12]}")["status"], "failed")
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), tip)
        del self.env["FIXTURE_ANTIGRAVITY_MODE"], self.env["FIXTURE_CLAUDE_FAIL"]
        # main now holds the SHA; the rerun reviews main's old tip..SHA, as the first run did.
        self.assertIn("started in the background", self.ship(tip))
        receipt = self.wait_review(f"ship-{tip[:12]}")
        self.assertEqual((receipt["status"], receipt["base"], receipt["tip"]), ("finished", main, tip))

    def test_a_ticket_gh_could_not_file_is_filed_again_without_a_second_review(self):
        self.landed("a", "lib/api.txt", "foo\nbaz\n")
        self.lane("review", "a")
        tip = self.tip()
        self.review_text.write_text(TWO_FINDINGS)
        self.env.update(LANEFATHER_REVIEW_START="auto", FAKE_GH_FAIL_CREATE="1")
        self.ship(tip)
        receipt = self.wait_review(f"ship-{tip[:12]}")
        self.assertIn("HTTP 502", receipt["issue_error"])
        self.assertRegex((self.state / "ledger.log").read_text(), rf"review-ticket ship-{tip[:12]} failed: HTTP 502")
        execs = len(self.antigravity_calls())
        self.assertIn("not filed", self.lane("review", "--overall", tip, ok=False))
        del self.env["FAKE_GH_FAIL_CREATE"]
        self.assertIn("ticket https://github.com/fixture/", self.ship(tip))
        receipt = self.review(f"ship-{tip[:12]}")
        self.assertTrue(receipt["issue"].startswith("https://github.com/fixture/"))
        self.assertNotIn("issue_error", receipt)
        self.assertEqual(len(self.antigravity_calls()), execs, "the reviewer ran once")
        self.assertIn(f"review-ticket ship-{tip[:12]} filed https://", (self.state / "ledger.log").read_text())

    def test_only_documentation_outside_the_steering_files_is_exempt(self):
        cases = {"docs/guide.md": True, "README.md": True, "lib/notes.md": True, "CODING_STANDARDS.md": False,
                 "AGENTS.md": False, ".agents/skills/x/SKILL.md": False, "docs/agents/AGENTS.md": False,
                 "tools/agent-hooks/rules/tools.md": False, "lib/other.txt": False}
        for index, (path, exempt) in enumerate(cases.items()):
            with self.subTest(path):
                lane_id = f"d{index}"
                self.landed(lane_id, path, "words\n")
                self.assertEqual(self.record(lane_id)["landed"]["docs_only"], exempt)
                receipt = self.state / f"{lane_id}.review.json"
                self.assertEqual(receipt.exists() and self.review(lane_id)["status"] == "exempt", exempt)

    def test_pre_land_fix_round_on_reviewed_active_candidate_preserves_sha_and_findings(self):
        # fathers#197: active candidate reviewed before landing gets one truthful pre-land fix round in its
        # existing worktree without landing the defective original or running a second blind review.
        self.review_text.write_text(TWO_FINDINGS)
        worktree = self.created("a", "lib/**", "calls/**")
        reviewed_sha = self.commit(worktree, {"lib/api.txt": "foo\nbaz\n"})
        self.lane("check", "a")
        self.lane("review", "a")
        self.assertEqual(self.review("a")["tip"], reviewed_sha)

        output = self.lane("review", "a", "--fix-lane")
        self.assertIn(f"Pre-land fix round opened for active lane a in {worktree}", output)
        self.assertIn(reviewed_sha[:10], output)
        # Lane remains active (no fake landed state, no second lane created, and pre_land_fix lives only on .review.json).
        record = self.record("a")
        self.assertEqual(record["status"], "active")
        self.assertNotIn("pre_land_fix", record)
        self.assertFalse((self.state / "a-review-fixes.json").exists())
        receipt = self.review("a")
        self.assertEqual(receipt["pre_land_fix"]["reviewed_sha"], reviewed_sha)
        self.assertEqual(receipt["pre_land_fix"]["findings"], [1, 2])
        kinds = [json.loads(line)["kind"] for line in self.events.read_text().splitlines()]
        self.assertIn("review.pre_land_fix", kinds)

        # Only one pre-land fix round is allowed per review.
        second = self.lane("review", "a", "--fix-lane", ok=False)
        self.assertIn("already has a pre-land fix round", second)

        # Marking fixed with the unfixed reviewed SHA itself is refused.
        bad_mark = self.lane("review", "a", "--mark", "1", f"fixed:{reviewed_sha}", ok=False)
        self.assertIn("does not advance past the reviewed commit", bad_mark)

        # Marking fixed with an unrelated commit (not a descendant of reviewed_sha) is also refused.
        other_wt = self.created("other", "docs/**")
        unrelated_sha = self.commit(other_wt, {"docs/unrelated.md": "unrelated\n"}, "unrelated commit")
        unrelated_mark = self.lane("review", "a", "--mark", "1", f"fixed:{unrelated_sha}", ok=False)
        self.assertIn("does not advance past the reviewed commit", unrelated_mark)

        # review output suppresses the --fix-lane hint once pre_land_fix is open.
        shown = self.lane("review", "a")
        self.assertIn("Pre-land fix round:", shown)
        self.assertNotIn("--fix-lane", shown)

        # Implement the fix commit on top of the reviewed SHA, recheck, mark findings (using lane id), and land.
        fix_sha = self.commit(worktree, {"calls/main.txt": "foo\nbaz\n"}, "fix(review): call baz")
        self.lane("check", "a")
        self.lane("review", "a", "--mark", "1", "fixed:a", "--mark", "2", "rejected:out of scope")
        self.assertEqual(self.review("a")["findings"][0]["mark"]["merge"], fix_sha)
        land_out = self.lane("land", "a")
        self.assertIn("review kept", land_out)
        self.assertEqual(len(self.antigravity_calls()), 1, "no second blind review")
        self.assertEqual(self.record("a")["status"], "done")
        # promote passes gate_report because fix_sha is an ancestor of the landed merge.
        self.lane("promote", self.tip(), "--no-push", "--wait", "0")

    def test_force_reason_review_clears_pre_land_fix_on_record(self):
        self.review_text.write_text(TWO_FINDINGS)
        worktree = self.created("a", "lib/**")
        self.commit(worktree, {"lib/api.txt": "foo\nbaz\n"})
        self.lane("check", "a")
        self.lane("review", "a")
        self.lane("review", "a", "--fix-lane")
        self.assertNotIn("pre_land_fix", self.record("a"))
        self.assertIn("pre_land_fix", self.review("a"))
        # Legacy lane records written before #216 also have their pre_land_fix scrubbed on forced re-review.
        legacy = self.record("a")
        legacy["pre_land_fix"] = dict(self.review("a")["pre_land_fix"])
        (self.state / "a.json").write_text(json.dumps(legacy))
        self.lane("review", "a", "--force-reason", "re-review after scope change")
        self.assertNotIn("pre_land_fix", self.record("a"))
        self.assertNotIn("pre_land_fix", self.review("a"))

    def test_hand_over_refusal_distinguishes_unsupported_status_from_missing_worktree(self):
        # fathers#197: unsupported status (planned, done) must not claim "has no worktree to hand over",
        # and missing/deleted worktree on an active/landed lane must be named specifically.
        self.start("p", "docs/**")
        planned_out = self.lane("review", "p", "--fix-lane", ok=False)
        self.assertIn("unsupported status 'planned'", planned_out)
        self.assertNotIn("no worktree", planned_out)

        self.review_text.write_text(TWO_FINDINGS)
        worktree = self.created("a", "lib/**")
        self.commit(worktree, {"lib/api.txt": "foo\nbaz\n"})
        self.lane("check", "a")
        self.lane("review", "a")

        # Missing worktree field on an active lane.
        rec = self.record("a")
        rec["worktree"] = None
        (self.state / "a.json").write_text(json.dumps(rec))
        none_wt = self.lane("review", "a", "--fix-lane", ok=False)
        self.assertIn("has no worktree to hand over", none_wt)

        # Nonexistent worktree path on an active lane.
        gone = str(self.tmp / "deleted-wt")
        rec["worktree"] = gone
        (self.state / "a.json").write_text(json.dumps(rec))
        gone_wt = self.lane("review", "a", "--fix-lane", ok=False)
        self.assertIn(f"worktree {gone} does not exist", gone_wt)

        # Done status.
        rec["status"] = "done"
        (self.state / "a.json").write_text(json.dumps(rec))
        done_out = self.lane("review", "a", "--fix-lane", ok=False)
        self.assertIn("unsupported status 'done'", done_out)
        self.assertNotIn("no worktree", done_out)

    def test_start_overall_review_names_settings_source_when_manual_comes_from_settings(self) -> None:
        self.landed("a", "lib/api.txt", "foo\nbaz\n")
        self.lane("review", "a")
        tip = self.tip()
        del self.env["LANEFATHER_REVIEW_START"]
        out = self.lane("promote", tip, "--ship", "--no-push", "--wait", "0")
        self.assertIn("overall review not started (lanefather settings review.start=manual):", out)
        self.assertNotIn("LANEFATHER_REVIEW_START=manual", out)


class ReviewFrictionLoggingTests(LaneCase):
    """fathers#111: completed reviews log package-misuse findings to the agent-friction journal."""

    def setUp(self) -> None:
        super().setUp()
        self.write(self.tmp / "table", "models.toml", MODELS_TABLE)
        self.env["LANEFATHER_MODELS"] = str(self.tmp / "table" / "models.toml")

    def landed(self, lane_id: str, path: str = "lib/api.txt", text: str = "foo\nbaz\n") -> str:
        worktree = self.created(lane_id, path)
        self.commit(worktree, {path: text})
        self.lane("check", lane_id)
        self.lane("land", lane_id, "--force-reason", "test post-land review")
        return worktree

    MISUSE_FINDINGS = (
        "Review findings.\n\n"
        "```json\n"
        '{"findings": [\n'
        '  {"severity": "P1", "file": "lib/api.txt", "line": 2, "title": "Uses deprecated v1 helper",\n'
        '   "detail": "Call v2 helper instead", "category": "package-misuse", "package": "@scope/ui-kit",\n'
        '   "component": "Button"},\n'
        '  {"severity": "P2", "file": "lib/api.txt", "line": 1, "title": "Ordinary style issue",\n'
        '   "detail": "Rename local variable", "category": "correctness"}\n'
        "]}\n"
        "```\n"
    )

    def _journal_events(self, path: pathlib.Path) -> list[dict[str, Any]]:
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]

    def test_cli_review_logs_only_package_misuse_and_is_idempotent_on_show_mark_force_and_recover(self) -> None:
        journal_file = self.tmp / "friction" / "events.jsonl"
        self.env["FRICTION_JOURNAL"] = str(journal_file)
        self.review_text.write_text(self.MISUSE_FINDINGS)
        self.landed("a")
        self.lane("review", "a")
        rows = self._journal_events(journal_file)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["package"], "@scope/ui-kit")
        self.assertEqual(rows[0]["component"], "Button")
        self.assertEqual(rows[0]["kind"], "review-finding")
        self.assertEqual(rows[0]["rule"], "package-misuse")
        self.assertEqual(rows[0]["source"], "lanefather")

        # Repeated review (already_finished), --show, --mark, --force-reason same tip, and --recover must not double-log.
        self.lane("review", "a")
        self.lane("review", "a", "--show")
        self.lane("review", "a", "--mark", "1", "rejected:false positive")
        self.lane("review", "a", "--force-reason", "re-check same tip")
        self.lane("review", "a", "--recover", ok=False)
        self.assertEqual(len(self._journal_events(journal_file)), 1)

        # A second lane with the same finding logs a new event with the same fingerprint.
        self.landed("b", "lib/other.txt", "other\n")
        self.lane("review", "b")
        rows_after = self._journal_events(journal_file)
        self.assertEqual(len(rows_after), 2)
        self.assertEqual(rows_after[0]["fingerprint"], rows_after[1]["fingerprint"])
        self.assertNotEqual(rows_after[0]["why"], rows_after[1]["why"])

    def test_failed_review_and_friction_off_log_nothing(self) -> None:
        journal_file = self.tmp / "friction" / "events.jsonl"
        self.env["FRICTION_JOURNAL"] = str(journal_file)
        self.landed("fail1")
        self.env["FIXTURE_ANTIGRAVITY_MODE"] = "fail"
        self.env["LANEFATHER_CLAUDE"] = ""
        try:
            self.lane("review", "fail1", ok=False)
        finally:
            self.env.pop("FIXTURE_ANTIGRAVITY_MODE", None)
            self.env.pop("LANEFATHER_CLAUDE", None)
        self.assertEqual(self._journal_events(journal_file), [])

        self.env["FRICTION_JOURNAL"] = "off"
        self.review_text.write_text(self.MISUSE_FINDINGS)
        self.landed("off1", "lib/off1.txt", "off\n")
        self.lane("review", "off1")
        self.assertEqual(self._journal_events(journal_file), [])

    def test_record_external_and_double_merge_panel_and_delta_review_log_without_duplicates(self) -> None:
        journal_file = self.tmp / "friction" / "events.jsonl"
        self.env["FRICTION_JOURNAL"] = str(journal_file)
        worktree = self.created("dbl", "lib/**")
        self.commit(worktree, {"lib/api.txt": "foo\ndouble\n"})
        self.lane("check", "dbl")
        rec_init = self.record("dbl")
        rec_init["review_class"] = "double"
        (self.state / "dbl.json").write_text(json.dumps(rec_init))

        first_report = self.tmp / "first-panel.md"
        first_report.write_text(self.MISUSE_FINDINGS)
        self.lane("review", "dbl", "--record", str(first_report), "--reviewer", "carbon")
        rows = self._journal_events(journal_file)
        self.assertEqual(len(rows), 1)

        second_report = self.tmp / "second-panel.md"
        second_report.write_text(
            "Second reviewer.\n\n```json\n"
            '{"findings": [{"severity": "P2", "file": "lib/api.txt", "line": 3, '
            '"title": "Missing provider wrapper", "detail": "Wrap in ThemeProvider", '
            '"category": "package-misuse", "package": "@scope/theme"}]}\n'
            "```\n"
        )
        # Re-recording with another reviewer on a double lane merges panel without re-logging first reviewer's findings.
        self.lane("review", "dbl", "--record", str(second_report), "--reviewer", "fable")
        rows2 = self._journal_events(journal_file)
        self.assertEqual([r["package"] for r in rows2], ["@scope/ui-kit", "@scope/theme"])

        # Delta review logs only delta_findings, not primary findings.
        self.commit(worktree, {"lib/api.txt": "foo\ndouble\ndelta\n"})
        self.lane("check", "dbl")
        self.lane("land", "dbl", "--force-reason", "test delta review")
        self.review_text.write_text(
            "Delta review.\n\n```json\n"
            '{"findings": [{"severity": "P1", "file": "lib/api.txt", "line": 4, '
            '"title": "Delta misuse", "detail": "Use v3 hook", '
            '"category": "package-misuse", "package": "@scope/delta-kit"}]}\n'
            "```\n"
        )
        from lanefather import config as lf_config
        from lanefather import review as lf_review
        from lanefather import state as lf_state
        rec = self.record("dbl")
        reviewed_tip = self.review("dbl")["tip"]
        landed_tip = rec["landed"]["tip"]
        cfg = lf_config.load(self.integration / ".lanefather.toml")
        store = lf_state.Store(cfg, directory=self.state)
        saved_env = dict(os.environ)
        os.environ.update(self.env)
        try:
            lf_review.perform_delta_review(store, rec, reviewed_tip, landed_tip)
        finally:
            os.environ.clear()
            os.environ.update(saved_env)
        rows3 = self._journal_events(journal_file)
        self.assertEqual([r["package"] for r in rows3], ["@scope/ui-kit", "@scope/theme", "@scope/delta-kit"])

    def test_record_part4_summary_and_empty_title_with_distinct_detail_log_all_events(self) -> None:
        journal_file = self.tmp / "friction" / "events.jsonl"
        self.env["FRICTION_JOURNAL"] = str(journal_file)
        worktree = self.created("p4", "lib/**")
        self.commit(worktree, {"lib/api.txt": "foo\npart4\n"})
        self.lane("check", "p4")
        report = self.tmp / "part4.md"
        report.write_text(
            "Blind review.\n\n```json\n"
            '{"findings": [\n'
            '  {"id": "F1", "severity": "P1", "file": "lib/api.txt", "line": 2, '
            '"summary": "Calls deprecated helper A", "category": "package-misuse", '
            '"package": "@scope/ui-kit", "component": "Dialog"},\n'
            '  {"id": "F2", "severity": "P2", "file": "lib/api.txt", "line": 3, '
            '"title": "", "detail": "Reaches into internal data-slot attribute", '
            '"category": "package-misuse", "package": "@scope/ui-kit"}\n'
            "]}\n```\n"
        )
        self.lane("review", "p4", "--record", str(report), "--reviewer", "carbon")
        rows = self._journal_events(journal_file)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["component"], "Dialog")
        self.assertEqual(rows[0]["detail"], "Calls deprecated helper A")
        self.assertEqual(rows[1]["detail"], "Reaches into internal data-slot attribute")
        self.assertNotEqual(rows[0]["fingerprint"], rows[1]["fingerprint"])


if __name__ == "__main__":
    unittest.main()
