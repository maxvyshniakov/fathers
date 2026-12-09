"""`review <id> --record --verdict` (fathers#256): the verdict of a review delegated outside lanefather (a T3 Code
`delegate_task` reviewer) recorded against the lane's tip and tree, so land, promote, done, show and list read it
like a review lanefather ran, without `--force-reason`."""
from __future__ import annotations

import io
import json
import os
import pathlib
from typing import Any
from unittest import mock

from support import LaneCase

REF = "https://github.com/example/project/pull/7#issuecomment-1"
ONE_P1_REPORT = """\
Found one bug.

```json
{"findings": [{"severity": "P1", "category": "bug", "file": "lib/api.txt", "line": 2,
               "title": "missing null guard", "detail": "fails on empty input"}]}
```
"""


class RecordVerdictTests(LaneCase):
    def landed(self, lane_id: str, text: str) -> str:
        self.git(self.repo, "branch", "dev")
        worktree = self.created(lane_id, "lib/**")
        self.commit(worktree, {"lib/api.txt": text})
        self.lane("check", lane_id)
        self.lane("land", lane_id, "--force-reason", "test post-land review")
        return worktree

    def show(self, lane_id: str) -> dict[str, Any]:
        return json.loads(self.lane("show", lane_id, "--json"))

    def test_an_approve_verdict_finishes_the_lane_without_force_reason(self) -> None:
        self.git(self.repo, "branch", "dev")
        worktree = self.created("a", "lib/**")
        tip = self.commit(worktree, {"lib/api.txt": "foo\napproved\n"})
        self.lane("check", "a")

        # OC-4: on a full-class lane, fileless --record --verdict approve is refused without --force-reason.
        refused = self.lane("review", "a", "--record", "--reviewer", "claude-fable-5-2", "--verdict", "approve",
                            "--ref", REF, "--note", "clean; checked the parser edge cases", ok=False)
        self.assertIn("requires --record <report-file>", refused)
        self.assertFalse((self.state / "a.review.json").exists())

        clean = self.tmp / "clean-a.md"
        clean.write_text('Clean.\n\n```json\n{"findings": []}\n```\n')
        out = self.lane("review", "a", "--record", str(clean), "--reviewer", "claude-fable-5-2", "--verdict", "approve",
                        "--ref", REF, "--note", "clean; checked the parser edge cases")
        self.assertIn("by claude-fable-5-2", out)
        self.assertIn("0 findings", out)
        rev = self.review("a")
        self.assertEqual((rev["status"], rev["recorded"], rev["verdict"], rev["ref"], rev["findings"]),
                         ("finished", True, "approve", REF, []))
        self.assertEqual(rev["note"], "clean; checked the parser edge cases")
        self.assertEqual(rev["source_file"], str(clean.resolve()))
        # Bound to the reviewed tip and its tree, as a review lanefather runs is.
        self.assertEqual(rev["tip"], tip)
        self.assertEqual(rev["tree"], self.git(self.repo, "rev-parse", tip + "^{tree}"))
        ledger = [e for e in self.events_of("review.finished") if e.get("details", {}).get("recorded")]
        self.assertEqual(ledger[-1]["details"]["verdict"], "approve")
        self.assertEqual(ledger[-1]["details"]["ref"], REF)

        # Landing with the recorded pre-land review settles the lane directly, and promote needs zero overrides.
        self.lane("land", "a")
        sha = self.tip()
        record = self.record("a")
        self.assertEqual(record["status"], "done")
        shown = self.show("a")["review"]
        self.assertEqual(shown["status"], "finished")
        self.assertEqual(shown["recorded"]["verdict"], "approve")
        self.assertEqual(shown["recorded"]["ref"], REF)
        self.assertEqual(shown["recorded"]["reviewer"], "fable")
        self.assertIn(f"review recorded: approve by fable at {tip[:10]} ({REF})",
                      self.lane("show", "a"))
        self.lane("promote", sha, "--no-push", "--wait", "0")
        self.assertEqual(self.events_of("override"), [])

    def test_fileless_approve_verdict_on_landed_full_lane_requires_force_reason(self) -> None:
        self.landed("b", "foo\nfileless\n")
        sha = self.tip()
        self.assertIn("lane b", self.lane("promote", sha, "--no-push", "--wait", "0", ok=False))
        self.assertEqual(self.record("b")["status"], "landed")

        out = self.lane("review", "b", "--record", "--reviewer", "claude-fable-5-2", "--verdict", "approve",
                        "--ref", REF, "--note", "delegated verdict", "--force-reason", "delegated verdict")
        self.assertIn("by claude-fable-5-2", out)
        rev = self.review("b")
        record = self.record("b")
        self.assertEqual((rev["status"], rev["recorded"], rev["verdict"], rev["ref"], rev["findings"]),
                         ("finished", True, "approve", REF, []))
        self.assertIsNone(rev["source_file"])
        self.assertEqual(rev["tip"], record["landed"]["tip"])
        report = (self.state / "reviews" / "b.md").read_text()
        self.assertIn(REF, report)
        self.assertIn('"verdict": "approve"', report)
        self.assertEqual(record["status"], "done")
        self.lane("promote", sha, "--no-push", "--wait", "0")

    def test_changes_requested_holds_promote_until_the_finding_is_marked(self) -> None:
        self.landed("c", "foo\nchanges\n")
        sha = self.tip()
        refused = self.lane("review", "c", "--record", "--reviewer", "t3-delegate",
                            "--verdict", "changes_requested", ok=False)
        self.assertIn("requires --note", refused)
        self.assertFalse((self.state / "c.review.json").exists())

        self.lane("review", "c", "--record", "--reviewer", "t3-delegate", "--verdict", "changes_requested",
                  "--note", "rename the flag\nthe old name collides with --jobs", "--ref", REF,
                  "--force-reason", "delegated verdict")
        rev = self.review("c")
        # A name the models file does not know is kept as given, as an external reviewer.
        self.assertEqual((rev["reviewer"], rev["model"], rev["cli"]), ("t3-delegate", "t3-delegate", "external"))
        self.assertEqual(rev["verdict"], "changes_requested")
        self.assertEqual([(f["n"], f["severity"], f["title"]) for f in rev["findings"]],
                         [(1, "P1", "rename the flag")])
        self.assertIn(REF, rev["findings"][0]["detail"])
        self.assertEqual(self.record("c")["status"], "landed")
        self.assertEqual(self.show("c")["review"]["unresolved"], 1)
        self.assertIn("P1/P2 review findings unmarked",
                      self.lane("promote", sha, "--no-push", "--wait", "0", ok=False))
        self.lane("review", "c", "--mark", "1", "rejected:the owner kept the name")
        self.lane("promote", sha, "--no-push", "--wait", "0")

    def test_a_pre_land_verdict_goes_stale_when_the_lane_moves(self) -> None:
        worktree = self.created("p", "lib/**")
        self.commit(worktree, {"lib/api.txt": "foo\npre\n"})
        self.lane("check", "p")
        report = self.tmp / "clean.md"
        report.write_text('Clean.\n\n```json\n{"findings": []}\n```\n')
        self.lane("review", "p", "--record", str(report), "--reviewer", "claude-fable-5-2", "--verdict", "approve")
        first = self.review("p")
        self.assertTrue(first["pre_land"])
        self.assertEqual(first["tip"], self.git(worktree, "rev-parse", "HEAD"))
        self.assertIn("reviewed before land", self.lane("list"))

        self.commit(worktree, {"lib/api.txt": "foo\npre\nmore\n"})
        shown = self.show("p")["review"]
        self.assertEqual(shown["status"], "stale")
        self.lane("check", "p")
        self.assertIn("unreviewed commits since pre-land review", self.lane("land", "p", ok=False))
        # Replacing the stale review is logged, as for a review lanefather ran; land then takes it.
        refused = self.lane("review", "p", "--record", str(report), "--reviewer", "claude-fable-5-2",
                            "--verdict", "approve", ok=False)
        self.assertIn("review stale", refused)
        self.assertIn("--force-reason", refused)
        self.lane("review", "p", "--record", str(report), "--reviewer", "claude-fable-5-2", "--verdict", "approve",
                  "--force-reason", "the lane moved; the reviewer read the new tip")
        self.assertEqual(self.review("p")["tip"], self.git(worktree, "rev-parse", "HEAD"))
        self.assertEqual(self.show("p")["review"]["status"], "finished")
        overrides = [e for e in self.events_of("override") if e.get("details", {}).get("command") == "review"]
        self.assertTrue(overrides, "replacing a stale recorded review with --force-reason must log an override event")
        self.git(self.repo, "branch", "dev")
        self.lane("land", "p")
        self.assertEqual(self.record("p")["status"], "done")

    def test_a_recorded_review_of_a_landed_lane_is_bound_to_its_landed_tip(self) -> None:
        """A recorded review names the tip it reviewed; after land that is the landed tip, so a second record of
        the same lane is refused as already reviewed rather than silently replacing it."""
        self.landed("s", "foo\nlanded\n")
        report = self.tmp / "clean.md"
        report.write_text('Clean.\n\n```json\n{"findings": []}\n```\n')
        self.lane("review", "s", "--record", str(report), "--reviewer", "opus", "--verdict", "approve", "--ref", REF)
        self.assertEqual(self.review("s")["tip"], self.record("s")["landed"]["tip"])
        again = self.lane("review", "s", "--record", str(report), "--reviewer", "neon", "--verdict", "approve")
        self.assertIn("already reviewed", again)
        self.assertEqual(self.review("s")["reviewer"], "opus")

    def test_a_report_file_and_a_verdict_must_agree(self) -> None:
        self.landed("f", "foo\nfile\n")
        report = self.tmp / "review.md"
        report.write_text(ONE_P1_REPORT)
        refused = self.lane("review", "f", "--record", str(report), "--reviewer", "opus", "--verdict", "approve",
                            ok=False)
        self.assertIn("--verdict approve", refused)
        self.assertIn("blocking finding", refused)
        self.assertFalse((self.state / "f.review.json").exists())
        self.lane("review", "f", "--record", str(report), "--reviewer", "opus", "--verdict", "changes_requested",
                  "--ref", REF)
        rev = self.review("f")
        self.assertEqual((rev["verdict"], rev["ref"], len(rev["findings"])), ("changes_requested", REF, 1))
        self.assertEqual(rev["source_file"], str(report.resolve()))

    def test_verdict_flags_are_validated(self) -> None:
        self.landed("v", "foo\nvalid\n")
        cases = [
            (("--verdict", "approve"), "go with --record"),
            (("--ref", REF), "go with --record"),
            (("--record", "--reviewer", "opus"), "requires --verdict"),
            (("--record", "--verdict", "approve"), "requires --reviewer"),
            (("--record", "--reviewer", "../evil", "--verdict", "approve"), "external reviewer's name"),
            (("--record", "--reviewer", "opus", "--verdict", "approve", "--ref", "a\nb"), "--ref: give one printable line"),
            (("--record", "--reviewer", "opus", "--verdict", "approve", "--ref", "x\x1b[31m\u2028y"), "--ref: give one printable line"),
            (("--record", "--reviewer", "opus", "--verdict", "approve", "--note", "  "), "--note: give a non-blank"),
            (("--record", "--reviewer", "opus", "--verdict", "approve", "--note", "bad\x1btitle"), "--note: first line must contain only printable"),
        ]
        for argv, expected in cases:
            with self.subTest(argv=argv):
                self.assertIn(expected, self.lane("review", "v", *argv, ok=False))
        self.assertFalse((self.state / "v.review.json").exists())
        self.assertIn("invalid choice", self.lane("review", "v", "--record", "--reviewer", "opus",
                                                  "--verdict", "lgtm", ok=False))

    def test_double_panel_merge_preserves_second_reviewers_verdict_and_ref(self) -> None:
        """Merging a second recorded reviewer into a double-class panel must keep per-member verdict/ref and let
        changes_requested win at the top level instead of keeping the first reviewer's approve."""
        self.git(self.repo, "branch", "dev")
        worktree = self.created("d", "lib/**", "--review", "double")
        self.commit(worktree, {"lib/api.txt": "foo\ndouble\n"})
        self.lane("check", "d")
        self.lane("land", "d", "--force-reason", "test post-land double")
        clean = self.tmp / "clean.md"
        clean.write_text('Clean.\n\n```json\n{"findings": []}\n```\n')
        p1 = self.tmp / "p1.md"
        p1.write_text(ONE_P1_REPORT)
        self.lane("review", "d", "--record", str(clean), "--reviewer", "ext-a", "--verdict", "approve", "--ref", "https://x/1")
        self.lane("review", "d", "--record", str(p1), "--reviewer", "ext-b", "--verdict", "changes_requested",
                  "--note", "fix it", "--ref", "https://x/2")
        rev = self.review("d")
        self.assertEqual(rev["verdict"], "changes_requested")
        self.assertEqual(rev["ref"], "https://x/1, https://x/2")
        self.assertEqual([(m["reviewer"], m["verdict"], m["ref"]) for m in rev["panel"]], [
            ("ext-a", "approve", "https://x/1"),
            ("ext-b", "changes_requested", "https://x/2"),
        ])

    def test_record_from_stdin_reads_report_without_temp_file(self) -> None:
        self.git(self.repo, "branch", "dev")
        worktree = self.created("s", "lib/**")
        tip = self.commit(worktree, {"lib/api.txt": "foo\nstdin\n"})
        self.lane("check", "s")

        # Empty stdin is refused.
        with mock.patch("sys.stdin", io.StringIO("   \n")):
            empty = self.lane("review", "s", "--record", "-", "--reviewer", "claude-fable-5-2",
                              "--verdict", "approve", ok=False, process=False)
        self.assertIn("report from stdin is empty", empty)
        self.assertFalse((self.state / "s.review.json").exists())

        # Missing fenced JSON block is still refused on stdin.
        with mock.patch("sys.stdin", io.StringIO("Looks fine, no JSON block.\n")):
            bad = self.lane("review", "s", "--record", "-", "--reviewer", "claude-fable-5-2",
                            "--verdict", "approve", ok=False, process=False)
        self.assertIn("JSON", bad)

        # Valid fenced JSON report from stdin records on a full-class lane with source_file=None.
        payload = f'Clean.\n\n```json\n{{"tip": "{tip}", "findings": []}}\n```\n'
        with mock.patch("sys.stdin", io.StringIO(payload)):
            out = self.lane("review", "s", "--record", "-", "--reviewer", "claude-fable-5-2",
                            "--verdict", "approve", "--ref", REF, "--note", "stdin review", process=False)
        self.assertIn("by claude-fable-5-2", out)
        self.assertIn("0 findings", out)
        rev = self.review("s")
        self.assertEqual((rev["status"], rev["recorded"], rev["verdict"], rev["ref"], rev["findings"]),
                         ("finished", True, "approve", REF, []))
        self.assertIsNone(rev["source_file"])
        self.assertEqual(rev["tip"], tip)
        self.assertIn("Clean.", (self.state / "reviews" / "s.md").read_text())


class DeltaMergeCoverageTests(LaneCase):
    """fathers#304: finished delta receipts stay valid across clean integration merges."""

    def _setup_delta_lane(
        self,
        lane_id: str,
        *,
        claims: str = "lib/**",
        delta_status: str = "finished",
        delta_tip_override: object = None,
        delta_findings: list[dict[str, object]] | None = None,
    ) -> tuple[pathlib.Path, str, str]:
        worktree = pathlib.Path(self.created(lane_id, claims))
        primary_tip = self.commit(worktree, {"lib/api.txt": "foo\nprimary\n"}, "primary commit")
        primary_tree = self.git(worktree, "rev-parse", f"{primary_tip}^{{tree}}")
        delta_tip = self.commit(worktree, {"lib/api.txt": "foo\nprimary\ndelta\n"}, "delta fix commit")
        delta_tree = self.git(worktree, "rev-parse", f"{delta_tip}^{{tree}}")
        raw_delta: dict[str, object] = {
            "kind": "delta",
            "status": delta_status,
            "base": primary_tip,
            "tip": delta_tip if delta_tip_override is None else delta_tip_override,
            "tree": delta_tree,
            "reviewer": "claude-fable",
            "findings": delta_findings if delta_findings is not None else [],
        }
        if delta_status == "running":
            raw_delta["pid"] = os.getpid()
            raw_delta["started"] = "2026-12-08T00:00:00Z"
            raw_delta["log"] = str(self.state / "logs" / "delta.log")
        receipt: dict[str, Any] = {
            "kind": "lane",
            "status": "finished",
            "pre_land": True,
            "tip": primary_tip,
            "tree": primary_tree,
            "reviewer": "claude-fable",
            "findings": [],
            "delta": raw_delta,
        }
        (self.state / f"{lane_id}.review.json").write_text(json.dumps(receipt), encoding="utf-8")
        return worktree, primary_tip, delta_tip

    def test_delta_receipt_covers_clean_integration_merge_above_delta_tip(self) -> None:
        from lanefather import config, review_record, state

        worktree, _primary_tip, delta_tip = self._setup_delta_lane("dm-clean")
        # Integration advances on an unrelated file; lane merges integration cleanly.
        self.commit(self.integration, {"docs/unrelated.md": "hello\n"}, "unrelated integration commit")
        self.git(worktree, "merge", "--no-ff", "-m", "Merge integrate/q", "integrate/q")

        store = state.Store(config.DEFAULT, directory=self.state)
        record = self.record("dm-clean")
        rev = review_record.ReviewRecord.load(store, "dm-clean", record=record)
        self.assertIsInstance(rev.verdict, review_record.Complete)
        self.assertIsNotNone(rev.matching_delta(record))
        # Receipt keeps its original delta tip (read-time extension only).
        assert rev.raw is not None
        self.assertEqual(rev.raw["delta"]["tip"], delta_tip)

        # Delta findings also stay markable after the clean integration merge.
        worktree2, _p2, _d2 = self._setup_delta_lane(
            "dm-mark",
            claims="native/**",
            delta_findings=[{"n": 1, "severity": "P2", "title": "delta issue", "file": "lib/api.txt"}],
        )
        self.commit(self.integration, {"docs/unrelated2.md": "hello2\n"}, "unrelated2")
        self.git(worktree2, "merge", "--no-ff", "-m", "Merge integrate/q", "integrate/q")
        rec2 = self.record("dm-mark")
        rev2 = review_record.ReviewRecord.load(store, "dm-mark", record=rec2)
        self.assertIsInstance(rev2.verdict, review_record.Unmarked)
        common = self.git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        marked = review_record.ReviewRecord.mark_label(
            store, "dm-mark", common, [("1", "rejected:false positive")], record=rec2
        )
        self.assertIsInstance(marked.review.verdict, review_record.Complete)

    def test_delta_receipt_does_not_cover_edited_or_conflicted_merge(self) -> None:
        from lanefather import config, review_record, state

        worktree, _p, _d = self._setup_delta_lane("dm-edited")
        self.commit(self.integration, {"docs/other.md": "other\n"}, "other commit")
        self.git(worktree, "merge", "--no-ff", "--no-commit", "integrate/q")
        (worktree / "lib" / "api.txt").write_text("foo\nprimary\ndelta\nedited-during-merge\n", encoding="utf-8")
        self.git(worktree, "add", "lib/api.txt")
        self.git(worktree, "commit", "-m", "Edited merge")

        store = state.Store(config.DEFAULT, directory=self.state)
        rev = review_record.ReviewRecord.load(store, "dm-edited", record=self.record("dm-edited"))
        self.assertIsInstance(rev.verdict, review_record.Stale)

    def test_delta_receipt_does_not_cover_merge_of_untrusted_head(self) -> None:
        from lanefather import config, review_record, state

        worktree, _p, _d = self._setup_delta_lane("dm-untrusted")
        # Create an unrelated branch not reachable from integrate/q and merge it into the lane.
        base_sha = self.git(self.integration, "rev-parse", "HEAD")
        self.git(self.repo, "branch", "side-untrusted", base_sha)
        side_wt = self.tmp / "side-untrusted"
        self.git(self.repo, "worktree", "add", "-q", str(side_wt), "side-untrusted")
        self.commit(side_wt, {"docs/side.md": "untrusted\n"}, "untrusted side commit")
        self.git(worktree, "merge", "--no-ff", "-m", "Merge side-untrusted", "side-untrusted")

        store = state.Store(config.DEFAULT, directory=self.state)
        rev = review_record.ReviewRecord.load(store, "dm-untrusted", record=self.record("dm-untrusted"))
        self.assertIsInstance(rev.verdict, review_record.Stale)

    def test_running_delta_is_not_extended_over_merge_tip(self) -> None:
        from lanefather import config, review_record, state

        worktree, _p, _d = self._setup_delta_lane("dm-running", delta_status="running")
        self.commit(self.integration, {"docs/run.md": "run\n"}, "run integration commit")
        self.git(worktree, "merge", "--no-ff", "-m", "Merge integrate/q", "integrate/q")

        store = state.Store(config.DEFAULT, directory=self.state)
        rev = review_record.ReviewRecord.load(store, "dm-running", record=self.record("dm-running"))
        self.assertIsInstance(rev.verdict, review_record.Stale)

    def test_delta_receipt_with_non_string_tip_is_ignored(self) -> None:
        from lanefather import config, review_record, state

        worktree, _p, _d = self._setup_delta_lane("dm-badtip", delta_tip_override=12345)
        self.commit(self.integration, {"docs/bad.md": "bad\n"}, "bad integration commit")
        self.git(worktree, "merge", "--no-ff", "-m", "Merge integrate/q", "integrate/q")

        store = state.Store(config.DEFAULT, directory=self.state)
        rev = review_record.ReviewRecord.load(store, "dm-badtip", record=self.record("dm-badtip"))
        self.assertIsInstance(rev.verdict, review_record.Stale)

    def test_covering_delta_rejects_mismatched_delta_tree(self) -> None:
        from lanefather import config, review_record, state

        worktree, primary_tip, _delta_tip = self._setup_delta_lane("dm-badtree")
        primary_tree = self.git(worktree, "rev-parse", f"{primary_tip}^{{tree}}")
        receipt_path = self.state / "dm-badtree.review.json"
        raw = json.loads(receipt_path.read_text(encoding="utf-8"))
        raw["delta"]["tree"] = primary_tree
        receipt_path.write_text(json.dumps(raw), encoding="utf-8")

        self.commit(self.integration, {"docs/bt.md": "bt\n"}, "bt integration commit")
        self.git(worktree, "merge", "--no-ff", "-m", "Merge integrate/q", "integrate/q")

        store = state.Store(config.DEFAULT, directory=self.state)
        rev = review_record.ReviewRecord.load(store, "dm-badtree", record=self.record("dm-badtree"))
        self.assertIsInstance(rev.verdict, review_record.Stale)

    def test_mark_delta_finding_fixed_refuses_clean_integration_merge(self) -> None:
        from lanefather import config, review_record, state
        from lanefather.errors import LaneError

        worktree, _primary_tip, _delta_tip = self._setup_delta_lane(
            "dm-fix-merge",
            delta_findings=[{"n": 1, "severity": "P1", "title": "delta bug", "file": "lib/api.txt"}],
        )
        # Advance integration on an unrelated file and merge cleanly into the lane.
        self.commit(self.integration, {"docs/unrelated-fix.md": "u\n"}, "unrelated integration commit")
        self.git(worktree, "merge", "--no-ff", "-m", "Merge integrate/q", "integrate/q")
        merge_sha = self.git(worktree, "rev-parse", "HEAD")

        store = state.Store(config.DEFAULT, directory=self.state)
        rec = self.record("dm-fix-merge")
        common = self.git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        with self.assertRaises(LaneError) as ctx:
            review_record.ReviewRecord.mark_label(
                store, "dm-fix-merge", common, [("1", f"fixed:{merge_sha}")], record=rec
            )
        self.assertIn("clean integration merges", str(ctx.exception))
