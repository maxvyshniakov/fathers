"""Tests for the holistic CLI UX & coherence fixes (H1-H4, M1-M11, Low)."""
from __future__ import annotations

import contextlib
import datetime
import io
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock

from support import NO_FINDINGS, TWO_FINDINGS, LaneCase, run_in_process_streams

from lanefather import claims, cli, history

# Explicit compatibility aliases that intentionally do not clutter COMMANDS[name].usage.
ALLOWED_USAGE_ALIASES: dict[str, set[str]] = {
    "start": {"--claim", "--evidence-check"},
    "scope": {"--set-gate", "--set-review-decision"},
    "check": {"--jobs"},
    "wait": {"--wait"},
    "land": {"--jobs"},
    "recheck": {"--jobs"},
    "smoke": {"--jobs"},
    "list": {"--done"},
    "promote": {"--jobs"},
}


class CliParserCoherenceTests(unittest.TestCase):
    def _parse_error(self, argv: list[str]) -> str:
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf), self.assertRaises(SystemExit) as ctx:
            cli.parse(argv)
        self.assertEqual(ctx.exception.code, 2)
        return buf.getvalue()

    def test_h1_allow_abbrev_disabled_and_aliases_and_hints(self) -> None:
        # --claim works as explicit alias for --claims
        parsed = cli.parse(["start", "a", "--ticket", "12", "--claim", "lib/**"])
        self.assertEqual(parsed.claims, ["lib/**"])

        # Prefix abbreviations are rejected instead of silently matching another flag
        err_force = self._parse_error(["land", "a", "--force", "urgent"])
        self.assertIn("unknown option '--force' (did you mean '--force-reason'?)", err_force)

        err_keep = self._parse_error(["abandon", "a", "--reason", "old", "--keep", "park/a"])
        self.assertIn("unknown option '--keep' (did you mean '--keep-branch'?)", err_keep)

    def test_h4_m7_curated_hints_cutoff_and_rm_guidance(self) -> None:
        # Curated command hints
        expected = {
            "finish": "done",
            "close": "done",
            "cleanup": "done",
            "cancel": "abandon",
            "discard": "abandon",
            "resume": "unpark",
            "pause": "park",
            "verify": "check",
            "test": "check",
            "info": "show",
            "new": "start",
            "create": "start",
            "add": "start",
            "merge": "land",
            "ls": "list",
            "ship": "promote",
        }
        for wrong, right in expected.items():
            with self.subTest(wrong=wrong):
                err = self._parse_error([wrong])
                self.assertIn(f"unknown command '{wrong}' (did you mean '{right}'?)", err)

        # Unrelated words must NOT get false-positive close matches
        for unrelated in ("stop", "mark", "zzzzz"):
            with self.subTest(unrelated=unrelated):
                err = self._parse_error([unrelated])
                self.assertIn(f"unknown command '{unrelated}'", err)
                self.assertNotIn("did you mean", err)

        # rm / remove / delete give multi-choice guidance pointing to done, drop, abandon
        for word in ("rm", "remove", "delete"):
            with self.subTest(word=word):
                err = self._parse_error([word, "a"])
                self.assertIn("done", err)
                self.assertIn("drop", err)
                self.assertIn("abandon", err)
                self.assertNotIn("did you mean 'done'", err)

        # --dry-run must NOT suggest mutating --no-push on promote
        err_dry = self._parse_error(["promote", "HEAD", "--dry-run"])
        first_line = err_dry.splitlines()[0]
        self.assertIn("unknown option '--dry-run'", first_line)
        self.assertNotIn("--no-push", first_line)
        self.assertNotIn("did you mean", first_line)

    def test_m1_aliases_and_land_partial_value_error(self) -> None:
        s = cli.parse(["start", "a", "--ticket", "1", "--claims", "lib/**", "--evidence-check", "pytest"])
        self.assertEqual(s.gate, "pytest")

        sc = cli.parse(["scope", "a", "--set-gate", "pytest", "--set-review-decision", "owner ok 2026-11-30"])
        self.assertEqual(sc.add_gate, "pytest")
        self.assertEqual(sc.add_review_decision, "owner ok 2026-11-30")

        err = self._parse_error(["land", "a", "--partial", "64"])
        self.assertIn("land --partial is a flag", err)
        self.assertIn("--mark-partial 64", err)

    def test_m2_repeated_scratch_extends_instead_of_overwriting(self) -> None:
        parsed = cli.parse(["start", "a", "--ticket", "1", "--claims", "lib/**", "--scratch", "tmp1", "--scratch", "tmp2"])
        self.assertEqual(parsed.scratch, ["tmp1", "tmp2"])

    def test_m4_m5_recheck_deprecated_and_wait_alias(self) -> None:
        self.assertIn("deprecated", cli.COMMANDS["recheck"].summary.lower())
        self.assertIn("smoke --rerun", cli.COMMANDS["recheck"].summary)

        parsed = cli.parse(["wait", "a", "--for", "landed", "--wait", "45"])
        self.assertEqual(parsed.timeout, 45.0)

    def test_m6_every_public_long_option_appears_in_commands_usage(self) -> None:
        root = cli.parser()
        for name, child in root.children.items():
            usage = cli.COMMANDS[name].usage
            allowed = ALLOWED_USAGE_ALIASES.get(name, set())
            usage_flags = set(re.findall(r"--[a-z0-9-]+", usage))
            for action in child._actions:
                for opt in action.option_strings:
                    if not opt.startswith("--") or opt == "--help":
                        continue
                    if opt in allowed:
                        continue
                    with self.subTest(command=name, option=opt):
                        self.assertIn(
                            opt, usage_flags,
                            f"{name}: option {opt} is missing from COMMANDS[{name!r}].usage: {usage}",
                        )
        # --claims has explicit metavar and non-empty help
        start_parser = root.children["start"]
        claims_action = next(a for a in start_parser._actions if "--claims" in a.option_strings)
        self.assertEqual(claims_action.metavar, "GLOB")
        self.assertTrue(claims_action.help)

    def test_m10_m11_help_version_list_done_status_and_findings_group(self) -> None:
        # list --done alias
        parsed = cli.parse(["list", "--done"])
        self.assertTrue(parsed.all)

        # status summary clarifies machine-wide vs list
        self.assertIn("machine-wide", cli.COMMANDS["status"].summary)
        self.assertIn("list", cli.COMMANDS["status"].summary)

        # findings lives in release & system, not workflow
        groups = dict(cli.HELP_GROUPS)
        self.assertNotIn("findings", groups["workflow"])
        self.assertIn("findings", groups["release & system"])

        # help and version work without a project config
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main(["help"])
        self.assertEqual(rc, 0)
        self.assertIn("workflow:", out.getvalue())

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main(["help", "start"])
        self.assertEqual(rc, 0)
        self.assertIn("lanefather start", out.getvalue())

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main(["version", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["v"], 1)
        self.assertEqual(data["tool"], "lanefather")
        self.assertIn("version", data)

    def test_h2_no_worktree_flag_parses(self) -> None:
        parsed = cli.parse(["start", "a", "--ticket", "1", "--claims", "lib/**", "--no-worktree"])
        self.assertTrue(parsed.no_worktree)
        self.assertFalse(parsed.create)


class CliRuntimeCoherenceTests(LaneCase):
    def _run(self, *args: str, cwd: Path | None = None) -> tuple[int, str, str]:
        return run_in_process_streams(list(args), cwd or self.integration, self.env)

    def test_h2_start_no_worktree_and_conflict_with_create(self) -> None:
        self.lane("start", "planned-explicit", "--ticket", "10", "--claims", "lib/p.txt", "--no-worktree")
        self.assertEqual(self.record("planned-explicit")["status"], "planned")

        # --create and --no-worktree together is a usage error (exit 2)
        code, _out, err = self._run("start", "both-flags", "--ticket", "10", "--claims", "lib/b.txt",
                                    "--create", "--no-worktree")
        self.assertEqual(code, 2)
        self.assertIn("--no-worktree", err)

    def test_m2_comma_separated_claims_after_and_scratch(self) -> None:
        self.lane("start", "dep1", "--ticket", "1", "--claims", "lib/d1.txt")
        self.lane("start", "dep2", "--ticket", "2", "--claims", "lib/d2.txt")
        self.lane(
            "start", "csv-lane", "--ticket", "3",
            "--claims", "lib/a.txt,lib/{b,c}.txt",
            "--after", "dep1,dep2",
            "--scratch", "tmp1,tmp2", "--scratch", "tmp3",
        )
        rec = self.record("csv-lane")
        self.assertEqual(rec["claims"], ["lib/a.txt", "lib/{b,c}.txt"])
        self.assertEqual(rec["after"], ["dep1", "dep2"])
        scratch_names = {Path(p).name for p in rec["scratch"]}
        self.assertTrue({"tmp1", "tmp2", "tmp3"} <= scratch_names, rec["scratch"])

    def test_m3_adopt_defaults_worktree_and_branch_to_cwd(self) -> None:
        self.lane("start", "adopt-me", "--ticket", "15", "--claims", "lib/adopt.txt")
        wt = self.repo / ".claude" / "worktrees" / "manual-wt"
        self.git(self.repo, "worktree", "add", "-q", "-b", "lane/adopt-me", str(wt))
        out = self.lane("adopt", "adopt-me", cwd=wt)
        self.assertIn("lane/adopt-me", out)
        rec = self.record("adopt-me")
        self.assertEqual(rec["status"], "active")
        self.assertEqual(rec["branch"], "lane/adopt-me")

    def test_h3_review_show_is_read_only_and_json_emits_v1(self) -> None:
        wt = self.created("rev-show", "lib/rev.txt")
        self.commit(wt, {"lib/rev.txt": "hello\n"})
        self.lane("check", "rev-show")

        # Before any review exists: --show must NOT run the reviewer and cleanly reports none
        with mock.patch("lanefather.review.perform_review") as perf:
            out = self.lane("review", "rev-show", "--show")
            perf.assert_not_called()
        self.assertIn("none", out.lower())

        # --show --json before any review
        code, stdout, _err = self._run("review", "rev-show", "--show", "--json")
        self.assertEqual(code, 0)
        data = json.loads(stdout)
        self.assertEqual(data["v"], 1)
        self.assertEqual(data["lane"], "rev-show")
        self.assertEqual(data["status"], "none")
        self.assertEqual(data["verdict"], "absent")
        self.assertEqual(data["findings"], [])

        # Run a real review with --json (two findings)
        self.review_text.write_text(TWO_FINDINGS)
        code_run, stdout_run, _err_run = self._run("review", "rev-show", "--json")
        self.assertEqual(code_run, 0)
        data_run = json.loads(stdout_run)
        self.assertEqual(data_run["v"], 1)
        self.assertEqual(data_run["status"], "finished")
        self.assertEqual(data_run["verdict"], "unmarked")
        self.assertGreaterEqual(len(data_run["findings"]), 2)

        # --show --json after review shows the recorded findings without re-running
        code_after, stdout_after, _err_after = self._run("review", "rev-show", "--show", "--json")
        self.assertEqual(code_after, 0)
        data_after = json.loads(stdout_after)
        self.assertEqual(data_after["v"], 1)
        self.assertEqual(data_after["status"], "finished")
        self.assertEqual(len(data_after["findings"]), len(data_run["findings"]))

    def test_m8_review_usage_errors_exit_2_with_help_pointer(self) -> None:
        code, _out, err = self._run("review")
        self.assertEqual(code, 2)
        self.assertIn("Try '", err)

        code2, _out2, err2 = self._run("review", "fix", "--note", "hi")
        self.assertEqual(code2, 2)
        self.assertIn("--record", err2)
        self.assertIn("Try '", err2)

    def test_findings_hints_review_when_arg_is_lane_id(self) -> None:
        self.lane("start", "my-lane", "--ticket", "20", "--claims", "lib/f.txt")
        code, _out, err = self._run("findings", "my-lane")
        self.assertEqual(code, 1)
        self.assertIn("lane id", err)
        self.assertIn("review my-lane --show", err)

    def test_stats_since_option(self) -> None:
        self.assertAlmostEqual(history.parse_since_days("24h"), 1.0, places=3)
        self.assertAlmostEqual(history.parse_since_days("7d"), 7.0, places=3)
        code, stdout, _err = self._run("stats", "--since", "7d", "--json")
        self.assertEqual(code, 0)
        data = json.loads(stdout)
        self.assertEqual(data["v"], 1)

        code_both, _o, _e = self._run("stats", "--days", "3", "--since", "7d")
        self.assertEqual(code_both, 2)

        code_bad, _o2, _e2 = self._run("stats", "--since", "not-a-date")
        self.assertEqual(code_bad, 2)

    def test_f1_review_json_after_land_has_no_trailing_settle_prose(self) -> None:
        wt = self.created("rev-clean", "lib/clean.txt")
        self.commit(wt, {"lib/clean.txt": "clean\n"})
        self.lane("check", "rev-clean")
        self.review_text.write_text(NO_FINDINGS)
        env_manual = dict(self.env, LANEFATHER_REVIEW_START="manual")
        code_land, _o, _e = run_in_process_streams(
            ["land", "rev-clean", "--force-reason", "test"], self.integration, env_manual
        )
        self.assertEqual(code_land, 0)

        code, stdout, _err = run_in_process_streams(["review", "rev-clean", "--json"], self.integration, env_manual)
        self.assertEqual(code, 0)
        data = json.loads(stdout)
        self.assertEqual(data["v"], 1)
        self.assertEqual(data["verdict"], "complete")
        self.assertTrue(data["allows_promote"])

    def test_f2_brace_alternation_claims_match_and_overlap(self) -> None:
        self.assertTrue(claims.matches("lib/{b,c}.txt", "lib/b.txt"))
        self.assertTrue(claims.matches("lib/{b,c}.txt", "lib/c.txt"))
        self.assertFalse(claims.matches("lib/{b,c}.txt", "lib/d.txt"))
        self.assertTrue(claims.claims_overlap("lib/{b,c}.txt", "lib/b.txt"))
        self.assertTrue(claims.claims_overlap("lib/{a,{b,c}}.txt", "lib/c.txt"))
        self.assertFalse(claims.claims_overlap("lib/{a,{b,c}}.txt", "lib/d.txt"))

        self.lane("start", "brace-a", "--ticket", "30", "--claims", "lib/{b,c}.txt")
        code, _out, err = self._run("start", "brace-b", "--ticket", "31", "--claims", "lib/b.txt")
        self.assertEqual(code, 1)
        self.assertIn("overlap", err.lower())

    def test_f3_adopt_subdir_missing_path_nongit_and_detached_head(self) -> None:
        self.lane("start", "adopt-sub", "--ticket", "32", "--claims", "lib/sub.txt")
        wt = self.repo / ".claude" / "worktrees" / "sub-wt"
        self.git(self.repo, "worktree", "add", "-q", "-b", "lane/adopt-sub", str(wt))
        sub = wt / "nested" / "dir"
        sub.mkdir(parents=True)

        # Adopting from a subdirectory records the worktree root and drop succeeds
        self.lane("adopt", "adopt-sub", cwd=sub)
        rec = self.record("adopt-sub")
        self.assertEqual(rec["worktree"], os.path.realpath(wt))
        self.lane("drop", "adopt-sub")

        # Missing path raises clean LaneError (exit 1), never FileNotFoundError
        self.lane("start", "adopt-err", "--ticket", "33", "--claims", "lib/err.txt")
        missing = self.repo / ".claude" / "worktrees" / "does-not-exist"
        code_miss, _o, err_miss = self._run("adopt", "adopt-err", str(missing))
        self.assertEqual(code_miss, 1)
        self.assertIn("adopt refused", err_miss)
        self.assertNotIn("FileNotFoundError", err_miss)

        # Non-git directory is rejected cleanly, not as detached HEAD
        with tempfile.TemporaryDirectory() as tmpdir:
            code_ng, _o, err_ng = self._run("adopt", "adopt-err", tmpdir)
            self.assertEqual(code_ng, 1)
            self.assertIn("adopt refused", err_ng)
            self.assertNotIn("detached HEAD", err_ng)

        # Main checkout and integration worktree are rejected
        code_main, _o, err_main = self._run("adopt", "adopt-err", str(self.repo))
        self.assertEqual(code_main, 1)
        self.assertIn("main checkout", err_main)

        code_int, _o, err_int = self._run("adopt", "adopt-err", str(self.integration))
        self.assertEqual(code_int, 1)
        self.assertIn("integration worktree", err_int)

        # Detached HEAD advises git checkout -B <branch> instead of pass <branch> explicitly
        det_wt = self.repo / ".claude" / "worktrees" / "detached-wt"
        self.git(self.repo, "worktree", "add", "-q", "--detach", str(det_wt))
        code_det, _o, err_det = self._run("adopt", "adopt-err", str(det_wt))
        self.assertEqual(code_det, 1)
        self.assertIn("git checkout -B", err_det)
        self.assertNotIn("pass <branch> explicitly", err_det)

    def test_f4_review_rejects_json_in_unsupported_modes(self) -> None:
        self.lane("start", "rev-modes", "--ticket", "34", "--claims", "lib/m.txt")
        for extra in (
            ["review", "rev-modes", "--compare", "--json"],
            ["review", "rev-modes", "--mark", "1", "rejected:x", "--json"],
            ["review", "--overall", "HEAD", "--since", "HEAD", "--json"],
        ):
            with self.subTest(argv=extra):
                code, _out, err = self._run(*extra)
                self.assertEqual(code, 2)
                self.assertIn("--json", err)
                self.assertIn("Try '", err)

    def test_f5_stats_since_zero_and_future_are_not_unbounded(self) -> None:
        old_time = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        hist_dir = self.state / "history"
        hist_dir.mkdir(parents=True, exist_ok=True)
        month = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=30)).strftime("%Y-%m")
        entry = {"v": 1, "kind": "check", "at": old_time, "lane": "old-lane", "check": "unit", "status": "passed",
                 "seconds": 1.5}
        (hist_dir / f"{month}.jsonl").write_text(json.dumps(entry) + "\n", encoding="utf-8")

        for since_val in ("2099-01-01", "0s"):
            with self.subTest(since=since_val):
                code, stdout, _err = self._run("stats", "--since", since_val, "--json")
                self.assertEqual(code, 0)
                data = json.loads(stdout)
                self.assertEqual(data["lines"], 0)

    def test_f6_review_show_json_reports_exempt_before_receipt_exists(self) -> None:
        self.lane("start", "exempt-lane", "--ticket", "35", "--claims", "docs/x.md",
                  "--review", "none", "--review-reason", "docs")
        code, stdout, _err = self._run("review", "exempt-lane", "--show", "--json")
        self.assertEqual(code, 0)
        data = json.loads(stdout)
        self.assertEqual(data["v"], 1)
        self.assertEqual(data["status"], "exempt")
        self.assertTrue(data["allows_promote"])

    def test_f7_activate_planned_with_comma_separated_lists(self) -> None:
        # Land two dependency lanes so --after d1,d2 is satisfied on activation
        for dep, path in (("d1", "lib/d1.txt"), ("d2", "lib/d2.txt")):
            dwt = self.created(dep, path)
            self.commit(dwt, {path: f"{dep}\n"})
            self.lane("check", dep)
            self.lane("land", dep, "--force-reason", "test")
        self.lane(
            "start", "plan-csv", "--ticket", "36",
            "--claims", "lib/a.txt,lib/b.txt",
            "--after", "d1,d2",
            "--scratch", "s1,s2",
        )
        self.lane(
            "start", "plan-csv", "--create",
            "--claims", "lib/a.txt,lib/b.txt",
            "--after", "d1,d2",
            "--scratch", "s1,s2",
        )
        rec = self.record("plan-csv")
        self.assertEqual(rec["status"], "active")
        self.assertEqual(rec["claims"], ["lib/a.txt", "lib/b.txt"])
        self.assertEqual(rec["after"], ["d1", "d2"])

    def test_f8_review_record_validation_exits_2_with_help_pointer(self) -> None:
        for argv in (
            ["review", "x", "--record", "report.md"],
            ["review", "x", "--record", "--reviewer", "carbon"],
        ):
            with self.subTest(argv=argv):
                code, _out, err = self._run(*argv)
                self.assertEqual(code, 2)
                self.assertIn("Try '", err)


if __name__ == "__main__":
    unittest.main()
