"""The reviewer crosses the same explicit project interface from direct and CLI callers, and supports the third
reviewer backend (Antigravity / Google / agy) matching Mastack's models.toml (fathers#201)."""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import tempfile
import textwrap
import unittest
import unittest.mock

from support import TWO_FINDINGS, LaneCase

from lanefather import config, events, reviewer

THREE_FAMILY_TABLE = textwrap.dedent("""\
    schema = 1

    [models.fable]
    id = "claude-fable-5-1"
    family = "anthropic"
    cli = "claude"
    tier = "frontier"

    [models.opus]
    id = "claude-opus-5-5"
    family = "anthropic"
    cli = "claude"
    tier = "strong"

    [models.sonnet]
    id = "claude-sonnet-5-5"
    family = "anthropic"
    cli = "claude"
    tier = "routine"

    [models.sol]
    id = "gpt-6.1-sol"
    family = "openai"
    cli = "codex"
    tier = "strong"

    [models.neon]
    id = "gemini-4-neon"
    family = "google"
    cli = "antigravity"
    tier = "frontier"

    [models.argon]
    id = "gemini-4-argon"
    family = "google"
    cli = "antigravity"
    tier = "strong"

    [models.carbon]
    id = "gemini-4-carbon"
    family = "google"
    cli = "antigravity"
    tier = "strong"

    [models.flash]
    id = "gemini-3.8-flash"
    family = "google"
    cli = "antigravity"
    tier = "routine"

    [cli.claude]
    option = "effort"
    run = ["claude", "-p", "--model", "{id}", "--effort", "{effort}"]
    review = ["claude", "-p", "--model", "{id}", "--effort", "{effort}"]

    [cli.codex]
    option = "model_reasoning_effort"
    run = ["codex", "exec", "-c", "model=\\"{id}\\"", "-c", "model_reasoning_effort=\\"{effort}\\""]
    review = ["codex", "review", "-c", "model=\\"{id}\\"", "-c", "model_reasoning_effort=\\"{effort}\\""]

    [cli.antigravity]
    option = "thought_level"
    delegate_tool = "delegate_task"

    [providers.anthropic]
    option = "effort"

    [providers.openai]
    option = "model_reasoning_effort"

    [providers.google]
    option = "thought_level"

    [roles.review]
    choices = [
      { model = "sol", effort = "medium" },
      { model = "opus", effort = "medium" },
      { model = "neon", effort = "medium" },
    ]
    """)


def agy_argv(model: str, effort: str) -> list[str]:
    """The built-in `agy` review command line after the executable (fathers#201)."""
    return ["--model", model, "--effort", effort, "--mode", "plan", "--sandbox",
            "--settings", reviewer.agy_settings(), "--disable-slash-commands", "--print-timeout", "1740s", "--input-format", "stream-json", "--output-format", "stream-json", "-p="]


# A `[cli.antigravity].review` command: logs like the stand-in agy, takes the raw prompt and writes the answer to -o.
TEMPLATE_STUB = r'''#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
log = os.environ["FIXTURE_ANTIGRAVITY_LOG"]
with open(log, "a") as handle:
    handle.write(json.dumps([os.path.realpath(sys.argv[0]), os.path.realpath(os.getcwd()), *args]) + "\n")
pathlib.Path(log + ".prompt").write_text(sys.stdin.read())
pathlib.Path(args[args.index("-o") + 1]).write_text(pathlib.Path(os.environ["FIXTURE_REVIEW_TEXT"]).read_text())
'''


class ReviewerProjectTests(LaneCase):
    def test_the_review_request_uses_its_project_when_another_project_is_current(self) -> None:
        tip = self.tip()
        with unittest.mock.patch.dict(os.environ, self.env, clear=True):
            configured = config.Config(project="Selected project", coding_standards="SELECTED.md")
            other = config.Config(project="Other project", coding_standards="OTHER.md")
            runner = reviewer.Reviewer(configured)
            _other_runner = reviewer.Reviewer(other)
            answer = runner.run("direct", str(self.integration),
                                reviewer.Request("selected standards", "selected ticket", tip, tip),
                                self.tmp / "answer.md", self.tmp / "reviewer.log")
        self.assertIsNone(answer.error)
        self.assertEqual(answer.evidence["findings"], [])
        prompt = (self.tmp / "antigravity.log.prompt").read_text()
        for expected in ("Selected project", "SELECTED.md", "selected standards", "selected ticket"):
            self.assertIn(expected, prompt)
        self.assertNotIn("Other project", prompt)
        self.assertFalse(self.state.exists(), "the reviewer does not read or write lane state")


class AntigravityReviewerTests(LaneCase):
    """fathers#201, fathers#299: Antigravity / Google / agy reviewer backend selectable via `--reviewer` and ordered
    `[roles.review]` choices, recording actual provider/model/options in the review receipt."""

    def landed(self, lane_id: str, path: str = "lib/api.txt", text: str = "foo\nbaz\n", *,
               agent: str | None = None) -> str:
        worktree = self.created(lane_id, path)
        self.commit(worktree, {path: text})
        self.lane("check", lane_id, *(("--agent", agent) if agent else ()))
        self.lane("land", lane_id, "--force-reason", "test post-land review")
        return worktree

    def table(self, text: str = THREE_FAMILY_TABLE) -> None:
        self.write(self.tmp / "table", "models.toml", text)
        self.env["LANEFATHER_MODELS"] = str(self.tmp / "table" / "models.toml")

    def test_explicit_antigravity_google_agy_and_model_specs_select_antigravity_reviewer(self) -> None:
        self.table()
        self.review_text.write_text(TWO_FINDINGS)
        cases = (
            ("antigravity", "neon", "gemini-4-neon", "medium"),
            ("google", "neon", "gemini-4-neon", "medium"),
            ("agy", "neon", "gemini-4-neon", "medium"),
            ("neon", "neon", "gemini-4-neon", "medium"),
            ("argon", "argon", "gemini-4-argon", "medium"),
            ("carbon", "carbon", "gemini-4-carbon", "medium"),
            ("flash", "flash", "gemini-3.8-flash", "medium"),
            ("gemini-4-argon:high", "argon", "gemini-4-argon", "high"),
            ("antigravity:gemini-4-carbon:high", "carbon", "gemini-4-carbon", "high"),
        )
        for index, (spec, expected_alias, expected_id, expected_effort) in enumerate(cases):
            with self.subTest(spec=spec):
                lane_id = f"ag{index}"
                self.landed(lane_id, f"lib/{lane_id}.txt", f"foo\n{lane_id}\n")
                before = len(self.antigravity_calls())
                output = self.lane("review", lane_id, "--reviewer", spec)
                calls = self.antigravity_calls()[before:]
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][2:], agy_argv(expected_id, expected_effort))
                prompt = (self.tmp / "antigravity.log.prompt").read_text()
                self.assertIn(f"+{lane_id}", prompt)
                receipt = self.review(lane_id)
                self.assertEqual(
                    (receipt["status"], receipt["reviewer"], receipt["model"], receipt["effort"],
                     receipt["provider"], receipt["cli"], receipt["options"]),
                    ("finished", expected_alias, expected_id, expected_effort, "google", "antigravity",
                     {"thought_level": expected_effort}),
                )
                self.assertEqual(receipt["forced"], {"by": "flag", "reviewers": [spec]})
                member = receipt["panel"][0]
                self.assertEqual((member["session"], member["usage"]["total_tokens"]), ("conv-fixture-1", 1320))
                self.assertEqual(len(receipt["findings"]), 2)
                self.assertIn(f"by {expected_id} {expected_effort}", output)
                self.assertIn(f"forced by --reviewer {spec}", output)
                # Clean up findings so next lane in the same repo is not blocked at land.
                self.lane("review", lane_id, "--mark", "1", "rejected:test", "--mark", "2", "rejected:test")

    def test_review_choices_route_in_order_skipping_unsupported_codex(self) -> None:
        self.table()
        # 1. Skips legacy Sol (unsupported codex CLI), picks Opus (first supported choice in order) even for Claude.
        self.landed("from-claude", "lib/from-claude.txt", "baz\n", agent="claude-code")
        self.lane("review", "from-claude")
        receipt = self.review("from-claude")
        self.assertEqual(
            (receipt["status"], receipt["reviewer"], receipt["model"], receipt["provider"],
             receipt["cli"], receipt["options"]),
            ("finished", "opus", "claude-opus-5-5", "anthropic", "claude", {"effort": "medium"}),
        )
        self.assertIn("sol runs on codex, which Lanefather cannot start", receipt["fallback"])
        self.assertEqual(self.codex_calls(), [])

        # 2. When active_families excludes anthropic, skips Sol and Opus, picks Neon on Antigravity.
        self.table(THREE_FAMILY_TABLE.replace("schema = 1\n", 'schema = 1\nactive_families = ["google"]\n', 1))
        self.landed("from-ag", "lib/from-ag.txt", "baz\n", agent="antigravity")
        self.lane("review", "from-ag")
        receipt2 = self.review("from-ag")
        self.assertEqual(
            (receipt2["reviewer"], receipt2["model"], receipt2["provider"], receipt2["cli"], receipt2["options"]),
            ("neon", "gemini-4-neon", "google", "antigravity", {"thought_level": "medium"}),
        )
        self.assertIn("family anthropic is not in active_families", receipt2["fallback"])
        self.assertEqual(self.codex_calls(), [])

    def test_runtime_failure_falls_back_across_claude_and_antigravity(self) -> None:
        self.table()
        self.env["FIXTURE_CLAUDE_FAIL"] = "1"
        self.landed("chain", "lib/chain.txt", "baz\n")
        output = self.lane("review", "chain")
        del self.env["FIXTURE_CLAUDE_FAIL"]
        receipt = self.review("chain")
        self.assertEqual(
            (receipt["status"], receipt["reviewer"], receipt["model"], receipt["provider"],
             receipt["cli"], receipt["options"]),
            ("finished", "neon", "gemini-4-neon", "google", "antigravity", {"thought_level": "medium"}),
        )
        self.assertIn("the Opus run failed", receipt["fallback"])
        self.assertIn("gemini-4-neon medium", output)
        self.assertEqual(self.codex_calls(), [])

    def test_custom_antigravity_cli_review_template_and_output_placeholder(self) -> None:
        """`[cli.antigravity].review` stays the escape hatch: its own command, the raw prompt on stdin, the answer
        in `{output}`."""
        stub = self.tmp / "bin" / "agy-review"
        stub.write_text(TEMPLATE_STUB)
        stub.chmod(0o755)
        custom_table = THREE_FAMILY_TABLE.replace(
            'delegate_tool = "delegate_task"',
            'review = ["agy-review", "-C", "{checkout}", "--model", "{id}", "--thought-level", "{thought_level}", '
            '"-o", "{output}"]',
        )
        self.table(custom_table)
        self.landed("custom", "lib/custom.txt", "baz\n")
        self.lane("review", "custom", "--reviewer", "antigravity")
        call = self.antigravity_calls()[-1]
        self.assertEqual(call[2], "-C")
        self.assertEqual(call[4:], ["--model", "gemini-4-neon", "--thought-level", "medium", "-o", call[-1]])
        self.assertIn("+baz", (self.tmp / "antigravity.log.prompt").read_text(), "the raw prompt, not stream-json")
        receipt = self.review("custom")
        self.assertEqual(receipt["status"], "finished")
        self.assertEqual(receipt["provider"], "google")
        self.assertEqual(receipt["options"], {"thought_level": "medium"})
        self.assertNotIn("session", receipt)

    def test_a_run_template_is_not_used_for_reviews(self) -> None:
        """A `run` command implements and need not be read-only: a review keeps the built-in `agy` contract."""
        self.table(THREE_FAMILY_TABLE.replace(
            'delegate_tool = "delegate_task"', 'run = ["agy-implement", "--model", "{id}"]'))
        self.landed("run", "lib/run.txt", "baz\n")
        self.lane("review", "run", "--reviewer", "neon")
        self.assertEqual(self.antigravity_calls()[-1][2:], agy_argv("gemini-4-neon", "medium"))
        self.assertEqual(self.review("run")["status"], "finished")

    def review_log(self, lane_id: str) -> str:
        return (self.state / "reviews" / f"{lane_id}.log").read_text()

    def test_a_shell_command_does_not_end_an_antigravity_review(self) -> None:
        """fathers#307: headless `agy` ends the turn with an empty answer at the first command no permission rule
        covers, so the read-only git commands are allowed and every other command has a deny rule, which the model
        is told about and works around."""
        self.table()
        self.review_text.write_text(TWO_FINDINGS)
        self.env["FIXTURE_ANTIGRAVITY_COMMANDS"] = json.dumps([
            "git log --format=fuller a..b", "git diff --stat a...b", "git show HEAD:lib/api.txt",
            "ls -la", "git status --short", "git difftool", "git -C . log", "gitk", "git log | head -1",
            "git log $(echo HEAD)",
        ])
        self.landed("shell", "lib/shell.txt", "baz\n")
        self.lane("review", "shell", "--reviewer", "neon")
        receipt = self.review("shell")
        self.assertEqual((receipt["status"], len(receipt["findings"])), ("finished", 2))
        ran = [json.loads(line)["step_update"] for line in self.review_log("shell").splitlines()
               if '"step_update"' in line]
        self.assertEqual([step["state"] for step in ran], ["DONE"] * 3 + ["ERROR"] * 7)
        self.assertIn("`git show`", (self.tmp / "antigravity.log.prompt").read_text())

    def test_an_empty_or_cut_off_antigravity_answer_says_why_and_keeps_its_output(self) -> None:
        """fathers#307: a turn ended by a permission nobody could grant is a failed run whatever text it left, never
        a finished review; the receipt quotes the CLI and the log keeps exit code, stderr and stdout."""
        self.table()
        # No rule can cover a bare `git`: it stands for any permission the policy leaves to a prompt.
        self.env["FIXTURE_ANTIGRAVITY_COMMANDS"] = json.dumps(["git"])
        for lane_id, partial, expected in (
            ("none", "", "Neon returned an empty review: "),
            ("cut", "No findings so far; reading the log.", "the Neon run ended before its findings: "),
        ):
            with self.subTest(partial=partial):
                self.env["FIXTURE_ANTIGRAVITY_PARTIAL"] = partial
                self.landed(lane_id, f"lib/{lane_id}.txt", "baz\n")
                output = self.lane("review", lane_id, "--reviewer", "neon", ok=False)
                receipt = self.review(lane_id)
                self.assertEqual(receipt["status"], "failed")
                self.assertIn(expected + 'jetski: no output produced \u2014 a tool required the "command" permission',
                              receipt["error"])
                self.assertIn(str(self.state / "reviews" / f"{lane_id}.log"), output)
                log = self.review_log(lane_id)
                self.assertIn("== neon (gemini-4-neon): exit 0", log)
                self.assertIn("--mode plan has no effect", log)
                self.assertIn('"denied_actions"', log)

    def test_a_failed_claude_run_quotes_the_reason_it_printed_on_stdout(self) -> None:
        self.table()
        self.env["FIXTURE_CLAUDE_LIMIT"] = "1"
        self.landed("limit", "lib/limit.txt", "baz\n")
        self.lane("review", "limit", "--reviewer", "fable", ok=False)
        self.assertIn("the Fable run failed (exit 1): You've hit your Fable limit", self.review("limit")["error"])
        log = self.review_log("limit")
        self.assertIn("== fable (claude-fable-5-1): exit 1", log)
        self.assertIn("You've hit your Fable limit", log)

    def test_an_antigravity_error_result_hands_the_review_to_the_next_choice(self) -> None:
        """`status: ERROR` (a used-up Gemini quota) fails the run with its error even when the stream is readable;
        the next choice reviews and the receipt says why."""
        self.table(THREE_FAMILY_TABLE.replace(
            '{ model = "sol", effort = "medium" },',
            '{ model = "neon", effort = "minimal" },'))
        self.env["FIXTURE_ANTIGRAVITY_MODE"] = "error"
        self.landed("quota", "lib/quota.txt", "baz\n")
        self.lane("review", "quota")
        self.assertEqual(self.antigravity_calls()[-1][2:], agy_argv("gemini-4-neon", "low"), "minimal runs as low")
        receipt = self.review("quota")
        self.assertEqual((receipt["status"], receipt["reviewer"]), ("finished", "opus"))
        self.assertIn("the Neon run failed (exit 1): RESOURCE_EXHAUSTED: the Gemini quota is used up",
                      receipt["fallback"])
        self.assertNotIn("session", receipt, "the session is the failed run's, not the reviewer's")

    def test_a_forced_antigravity_reviewer_that_answers_nothing_fails_the_review(self) -> None:
        for mode, expected in (("empty", "Neon returned an empty review (no result in its output)"),
                               ("fail", "the Neon run failed (exit 1): agy: backend unavailable"),
                               ("write", "the Neon run changed the review checkout: ?? written-by-agy.txt")):
            with self.subTest(mode=mode):
                self.env["FIXTURE_ANTIGRAVITY_MODE"] = mode
                self.landed(mode, f"lib/{mode}.txt", "baz\n")
                self.lane("review", mode, "--reviewer", "neon", ok=False)
                receipt = self.review(mode)
                self.assertEqual(receipt["status"], "failed")
                self.assertIn(expected, receipt["panel"][0]["error"])
                self.assertEqual(receipt["panel"][0]["status"], "failed", "--reviewer takes no stand-in")

    def test_a_prompt_over_one_arguments_limit_goes_on_stdin(self) -> None:
        """Linux caps one argument at 128 KiB; the inlined diff can be 400 KB, so the prompt never rides on argv."""
        big = "".join(f"line {n:06d} of a large generated file\n" for n in range(6000))
        self.landed("big", "lib/big.txt", big)
        self.lane("review", "big", "--reviewer", "neon")
        call = self.antigravity_calls()[-1]
        self.assertLess(sum(len(arg) for arg in call), 4096)
        prompt = (self.tmp / "antigravity.log.prompt").read_text()
        self.assertGreater(len(prompt.encode()), 128 * 1024)
        self.assertIn("+line 005999 of a large generated file", prompt)
        self.assertEqual(self.review("big")["status"], "finished")

    def test_two_family_panel_records_provider_model_and_options_per_member(self) -> None:
        self.table()
        config_file = self.integration / ".lanefather.toml"
        self.commit(
            self.integration,
            {".lanefather.toml": config_file.read_text() + '\n[review]\npanel = ["opus", "neon"]\n'},
            "configure 2-family panel",
        )
        self.landed("panel2", "lib/panel2.txt", "baz\n", agent="antigravity")
        self.lane("review", "panel2")
        receipt = self.review("panel2")
        self.assertEqual(receipt["status"], "finished")
        self.assertEqual(receipt["reviewer"], "opus+neon")
        self.assertEqual(receipt["provider"], "anthropic+google")
        self.assertEqual(receipt["cli"], "claude+antigravity")
        self.assertEqual(
            receipt["options"],
            {"effort": "medium", "thought_level": "medium"},
        )
        panel = receipt["panel"]
        self.assertEqual(
            [(e["member"], e["reviewer"], e["provider"], e["cli"], e["model"], e["options"], e["status"])
             for e in panel],
            [
                ("opus", "opus", "anthropic", "claude", "claude-opus-5-5", {"effort": "medium"}, "finished"),
                ("neon", "neon", "google", "antigravity", "gemini-4-neon", {"thought_level": "medium"}, "finished"),
            ],
        )
        self.assertNotIn("note", panel[1])
        self.assertEqual(self.codex_calls(), [])

    def panel(self, *members: str) -> None:
        config_file = self.integration / ".lanefather.toml"
        self.commit(self.integration, {".lanefather.toml": config_file.read_text()
                                       + f"\n[review]\npanel = {json.dumps(list(members))}\n"}, "configure the panel")

    def test_a_panel_member_that_fails_at_runtime_takes_a_stand_in_off_the_panel(self) -> None:
        """Legacy Sol is skipped offline; Opus fails on Claude's quota; Neon, the next candidate nobody on the panel
        reviews with, reviews in Opus's place."""
        self.table()
        self.panel("sol", "opus")
        self.env["FIXTURE_CLAUDE_FAIL"] = "1"
        self.landed("both", "lib/both.txt", "baz\n")
        output = self.lane("review", "both")
        receipt = self.review("both")
        self.assertEqual(receipt["status"], "finished")
        self.assertEqual([(e["member"], e["reviewer"], e["status"]) for e in receipt["panel"]],
                         [("sol", "sol", "skipped"), ("opus", "neon", "finished")])
        opus = receipt["panel"][1]
        self.assertIn("the Opus run failed (exit 1)", opus["fallback"])
        self.assertTrue(opus["fallback"].endswith(": neon reviews in its place"), opus["fallback"])
        self.assertEqual((opus["model"], opus["cli"], opus["session"]), ("gemini-4-neon", "antigravity",
                                                                        "conv-fixture-1"))
        self.assertIn("opus: the Opus run failed", receipt["fallback"])
        self.assertIn("gemini-4-neon medium", output)
        self.assertIn("neon reviews in its place", output)
        compared = self.lane("review", "both", "--compare")
        self.assertIn("for opus: the Opus run failed", compared)
        self.assertNotIn("for opus: None", compared)
        self.assertEqual(self.codex_calls(), [])

    def test_two_failing_members_never_take_the_same_stand_in(self) -> None:
        self.table()
        self.panel("opus", "fable")
        self.env["FIXTURE_CLAUDE_FAIL"] = "1"
        self.landed("pool", "lib/pool.txt", "baz\n")
        self.lane("review", "pool")
        receipt = self.review("pool")
        self.assertEqual([(e["member"], e["reviewer"], e["status"]) for e in receipt["panel"]],
                         [("opus", "neon", "finished"), ("fable", "fable", "failed")])
        self.assertEqual(len([c for c in self.antigravity_calls() if c[2:3] == ["--model"]]), 1)

    def test_a_forced_panel_takes_no_stand_in(self) -> None:
        self.table()
        self.env["FIXTURE_CLAUDE_FAIL"] = "1"
        self.landed("strict", "lib/strict.txt", "baz\n")
        self.lane("review", "strict", "--reviewer", "opus", ok=False)
        receipt = self.review("strict")
        self.assertEqual([(e["reviewer"], e["status"]) for e in receipt["panel"]], [("opus", "failed")])
        self.assertEqual(self.antigravity_calls(), [])


class AgyResultTests(unittest.TestCase):
    """The `agy --output-format stream-json` decoder (fathers#201)."""

    def test_the_last_result_events_response_is_the_answer_with_its_session_and_usage(self) -> None:
        stream = "\n".join([
            "agy 1.5.13 starting",
            json.dumps({"event": "init", "conversation_id": "c-1"}),
            "{not json",
            json.dumps(["an", "array"]),
            json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "first"}}),
            json.dumps({"event": "result", "result": {
                "status": "SUCCESS", "response": "No findings.", "conversation_id": "c-1",
                "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12, "note": "text", "cached": True}}}),
            "",
        ])
        self.assertEqual(reviewer._agy_result(stream), reviewer.Decoded(  # pyright: ignore[reportPrivateUsage]
            "No findings.", session="c-1", usage={"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}))

    def test_no_result_event_is_an_empty_answer(self) -> None:
        for stream in ("", "junk\n", json.dumps({"event": "assistant", "text": "partial"}) + "\n"):
            with self.subTest(stream=stream):
                decoded = reviewer._agy_result(stream)  # pyright: ignore[reportPrivateUsage]
                self.assertEqual((decoded.text, decoded.error, decoded.missing), ("", None, True))

    def test_an_error_result_is_the_runs_error_and_an_empty_response_is_empty(self) -> None:
        error = reviewer._agy_result(json.dumps({  # pyright: ignore[reportPrivateUsage]
            "event": "result", "result": {"status": "ERROR", "error": "quota exhausted", "response": "partial",
                                          "conversation_id": "c-2"}}))
        self.assertEqual((error.text, error.error, error.session), ("", "quota exhausted", "c-2"))
        bare = reviewer._agy_result(json.dumps({"event": "result", "result": {"status": "error"}}))  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(bare.error, "Antigravity reported an error")
        empty = reviewer._agy_result(json.dumps({"event": "result", "result": {"status": "SUCCESS"}}))  # pyright: ignore[reportPrivateUsage]
        self.assertEqual((empty.text, empty.error, empty.missing), ("", None, False))

    def test_the_command_line_and_the_stdin_message(self) -> None:
        model = reviewer.Model("neon", "gemini-4-neon", "antigravity", "minimal", family="google")
        self.assertEqual(reviewer._agy_argv("/opt/agy", model),  # pyright: ignore[reportPrivateUsage]
                         ["/opt/agy", *agy_argv("gemini-4-neon", "low")])
        message = reviewer._agy_message('a "quoted"\nprompt')  # pyright: ignore[reportPrivateUsage]
        self.assertTrue(message.endswith("\n") and message.count("\n") == 1)
        self.assertEqual(json.loads(message), {"event": "user", "message": {"content": 'a "quoted"\nprompt'}})


class AntigravityDiscoveryTests(unittest.TestCase):
    """Where the review finds `agy` (fathers#201): overrides, PATH, the installer's ~/.gemini/bin, T3 Code's bundle."""

    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="lane-agy-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        (self.tmp / "empty").mkdir()
        self.env = {"HOME": str(self.home), "PATH": str(self.tmp / "empty")}

    def executable(self, path: pathlib.Path) -> pathlib.Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n")
        path.chmod(0o755)
        return path

    def bundle(self, active: str | None, release: str = "abc123") -> pathlib.Path:
        root = self.home / ".t3" / "tools" / "antigravity-acp" / reviewer._t3_platform()  # pyright: ignore[reportPrivateUsage]
        binary = self.executable(root / "versions" / release / "antigravity")
        if active is not None:
            (root / "active.json").write_text(active)
        return binary

    def found(self, **env: str) -> str | None:
        with unittest.mock.patch.dict(os.environ, {**self.env, **env}, clear=True):
            return reviewer._antigravity_cli(config.Config())  # pyright: ignore[reportPrivateUsage]

    def test_nothing_installed_finds_nothing(self) -> None:
        self.assertIsNone(self.found())

    def test_t3_codes_bundle_through_active_json(self) -> None:
        binary = self.bundle(json.dumps({"releaseId": "abc123"}))
        self.assertEqual(self.found(), str(binary))

    def test_a_missing_or_unreadable_active_json_finds_nothing(self) -> None:
        for active in (None, "{not json", "[]", json.dumps({"releaseId": 7}), json.dumps({"releaseId": "../abc123"}),
                       json.dumps({"releaseId": "other"})):
            with self.subTest(active=active):
                shutil.rmtree(self.home, ignore_errors=True)
                self.bundle(active)
                self.assertIsNone(self.found())

    def test_the_installers_agy_comes_before_the_bundle_and_path_before_both(self) -> None:
        self.bundle(json.dumps({"releaseId": "abc123"}))
        installed = self.executable(self.home / ".gemini" / "bin" / "agy")
        self.assertEqual(self.found(), str(installed))
        on_path = self.executable(self.tmp / "empty" / "agy")
        self.assertEqual(self.found(), str(on_path))

    def test_overrides_win_and_an_empty_one_disables_antigravity(self) -> None:
        self.executable(self.home / ".gemini" / "bin" / "agy")
        chosen = self.executable(self.tmp / "chosen" / "agy")
        self.assertEqual(self.found(LANEFATHER_ANTIGRAVITY=str(chosen)), str(chosen))
        self.assertEqual(self.found(ANTIGRAVITY_CLI_PATH=str(chosen)), str(chosen))
        self.assertEqual(self.found(AGY_CLI_PATH=str(chosen)), str(chosen))
        for name in ("LANEFATHER_ANTIGRAVITY", "LANEFATHER_AGY", "ANTIGRAVITY_CLI_PATH", "AGY_CLI_PATH"):
            with self.subTest(name=name):
                self.assertIsNone(self.found(**{name: ""}))


class OracleReviewPromptTests(LaneCase):
    def test_prompt_omits_oracle_section_for_non_oracle_repo(self) -> None:
        wt = self.created("plain", "lib/plain.txt")
        self.commit(wt, {"lib/plain.txt": "hello\n"})
        self.lane("check", "plain")
        self.lane("land", "plain", "--force-reason", "test post-land review")
        self.lane("review", "plain")
        prompt = (self.tmp / "antigravity.log.prompt").read_text()
        self.assertNotIn("## Oracle laws", prompt)

    def test_prompt_includes_oracle_laws_and_skill_pointer_when_oracle_files_touched(self) -> None:
        self.commit(
            self.integration,
            {".agents/skills/oracles-review/SKILL.md": "# oracles review\n"},
            "add oracles review pointer",
        )
        wt = self.created("oracle-edit", "desktop/tests/oracles/**")
        self.commit(wt, {"desktop/tests/oracles/graph.oracle.test.ts": "export const law = true;\n"})
        self.lane("check", "oracle-edit")
        self.lane("land", "oracle-edit", "--force-reason", "test post-land review")
        self.lane("review", "oracle-edit")
        prompt = (self.tmp / "antigravity.log.prompt").read_text()
        self.assertIn("## Oracle laws", prompt)
        self.assertIn("desktop/tests/oracles/graph.oracle.test.ts", prompt)
        self.assertIn("blocking violation", prompt)
        self.assertIn(".agents/skills/oracles-review/SKILL.md", prompt)

    def test_prompt_includes_oracle_skill_note_for_prod_change_in_oracle_repo(self) -> None:
        self.commit(
            self.integration,
            {"desktop/package.json": json.dumps({"devDependencies": {"@tanstack/oracles": "^0.0.1"}}) + "\n"},
            "add @tanstack/oracles devDependency",
        )
        wt = self.created("prod-edit", "desktop/src/**")
        self.commit(wt, {"desktop/src/graph.ts": "export const x = 1;\n"})
        self.lane("check", "prod-edit")
        self.lane("land", "prod-edit", "--force-reason", "test post-land review")
        self.lane("review", "prod-edit")
        prompt = (self.tmp / "antigravity.log.prompt").read_text()
        self.assertIn("## Oracle laws", prompt)
        self.assertIn("desktop/node_modules/@tanstack/oracles/skills/oracles-review/SKILL.md", prompt)
        self.assertNotIn("This diff modifies oracle law file(s)", prompt)

    def test_oracle_review_doc_detection_order(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            root = pathlib.Path(raw_dir)
            self.assertIsNone(reviewer._oracle_review_doc(str(root)))  # pyright: ignore[reportPrivateUsage]
            (root / "package.json").write_text(json.dumps({"devDependencies": {"@tanstack/oracles": "^0.0.1"}}))
            self.assertEqual(
                reviewer._oracle_review_doc(str(root)),  # pyright: ignore[reportPrivateUsage]
                "node_modules/@tanstack/oracles/skills/oracles-review/SKILL.md",
            )
            skill = root / ".agents" / "skills" / "oracles-review" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("# pointer\n")
            self.assertEqual(
                reviewer._oracle_review_doc(str(root)),  # pyright: ignore[reportPrivateUsage]
                ".agents/skills/oracles-review/SKILL.md",
            )


class AgentSessionTests(unittest.TestCase):
    def test_t3_codes_thread_variable_names_the_agent(self) -> None:
        self.assertEqual(events.agent_session({"T3CODE_THREAD_ID": "thread-1"}), ("t3-code", "thread-1"))
        self.assertEqual(events.agent_session({"T3CODE_THREAD_ID": "thread-1", "CLAUDE_CODE_SESSION_ID": "s"}),
                         ("claude-code", "s"))
        context = events.agent_context("t3-code", env={"T3CODE_THREAD_ID": "thread-1", "T3_MODEL": "claude-opus-5-5"})
        assert context is not None
        self.assertEqual((context.get("thread_id"), context.get("model")), ("thread-1", "claude-opus-5-5"))


if __name__ == "__main__":
    unittest.main()
