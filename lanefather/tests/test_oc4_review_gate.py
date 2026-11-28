"""OC-4 (fathers#262) unit and workflow tests:
- P0 severity, falsifier/id preservation, two-family reviewer defaults (zero codex polling)
- --record <file> enforcement on full/double lanes
- Extended pre_land_review_problem (Absent/Died/Failed/PartialEvidence/Stale/Unmarked) + override-free retries
- Direct settlement on Complete/Exempt pre-land review without duplicate post-land review
- 1-slot CHECK_MAX_JOBS / RERUN_MAX_JOBS ceilings honoring [checks.min_slots]
- done promoted-branch ancestry fallback and promote step_prune_landed auto-pruning.
"""
from __future__ import annotations

import json
import pathlib
import textwrap
import unittest
from unittest import mock

from support import LaneCase

from lanefather import config, host, review, review_record, reviewer, verify


class OC4ConfigReviewerAndSlotsTests(unittest.TestCase):
    def test_config_review_blocks_accepts_p0_and_rejects_unknown(self) -> None:
        import tomllib

        from lanefather.errors import LaneError

        cfg = config.parse(tomllib.loads('[review]\nblocks = ["P0", "P1"]\n'))
        self.assertEqual(cfg.review_blocks, ("P0", "P1"))
        cfg_all = config.parse(tomllib.loads('[review]\nblocks = ["P0", "P1", "P2", "P3"]\n'))
        self.assertEqual(cfg_all.review_blocks, ("P0", "P1", "P2", "P3"))
        with self.assertRaises(LaneError):
            config.parse(tomllib.loads('[review]\nblocks = ["P4"]\n'))

    def test_parse_findings_supports_p0_and_preserves_id_and_falsifier(self) -> None:
        report = textwrap.dedent("""\
            Found a critical bug.

            ```json
            {"findings": [
              {"id": "F-01", "severity": "P0", "category": "bug", "file": "a.py", "line": 10,
               "title": "null deref", "detail": "crashes on empty input",
               "falsifier": "pass empty list to process()"},
              {"severity": "P3", "category": "docs", "file": "README.md", "line": 2,
               "title": "typo", "detail": "fix spelling"}
            ]}
            ```
        """)
        parsed = reviewer.parse_findings(report, strict=True)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["severity"], "P0")
        self.assertEqual(parsed[0]["id"], "F-01")
        self.assertEqual(parsed[0]["falsifier"], "pass empty list to process()")
        self.assertEqual(parsed[1]["severity"], "P3")
        self.assertNotIn("id", parsed[1])
        self.assertNotIn("falsifier", parsed[1])

    def test_reviewer_defaults_are_two_family_without_codex(self) -> None:
        self.assertEqual([m.alias for m in reviewer.DEFAULTS], ["carbon", "fable"])
        self.assertTrue(all(m.cli != "codex" for m in reviewer.DEFAULTS))
        self.assertEqual(reviewer.SEVERITIES, ("P0", "P1", "P2", "P3"))
        self.assertEqual(review_record.SEVERITIES, ("P0", "P1", "P2", "P3"))
        self.assertEqual(review.asked_reviewers(mock.Mock(reviewer="both")), ("carbon", "fable"))

    def test_slot_ceilings_are_one_and_honor_min_slots_floors(self) -> None:
        self.assertEqual(host.CHECK_MAX_JOBS, 1)
        self.assertEqual(verify.RERUN_MAX_JOBS, 1)
        with (
            mock.patch.object(host.slots, "advise", return_value={"jobs": 1, "slots": 6}),
            mock.patch.object(host.slots, "supports_range", return_value=True),
        ):
            default_dec = host.check_jobs({"cores": 6})
            self.assertEqual((default_dec["min_jobs"], default_dec["jobs"]), (1, 1))
        with (
            mock.patch.object(host.slots, "advise", return_value={"jobs": 4, "slots": 6}),
            mock.patch.object(host.slots, "supports_range", return_value=True),
        ):
            floor_dec = host.check_jobs({"cores": 6}, minimum=4, min_for=["unit"])
            self.assertEqual((floor_dec["min_jobs"], floor_dec["jobs"], floor_dec["min_slots"]), (4, 4, 4))
        self.assertEqual(verify.rerun_jobs(4, minimum=1), 1)
        self.assertEqual(verify.rerun_jobs(4, minimum=2), 2)
        self.assertEqual(verify.rerun_jobs(4, minimum=4), 4)


class OC4PreLandReviewAndPromotePruneTests(LaneCase):
    def _clean_report(self, name: str = "clean.md") -> pathlib.Path:
        path = self.tmp / name
        path.write_text('Looks good.\n\n```json\n{"findings": []}\n```\n')
        return path

    def _p3_only_report(self, name: str = "p3.md") -> pathlib.Path:
        path = self.tmp / name
        path.write_text(textwrap.dedent("""\
            Minor note.

            ```json
            {"findings": [{"severity": "P3", "category": "docs", "file": "lib/api.txt", "line": 1,
                           "title": "minor nit", "detail": "optional polish"}]}
            ```
        """))
        return path

    def test_pre_land_refuses_absent_died_failed_and_partial_evidence_with_override_free_retries(self) -> None:
        wt = self.created("a", "lib/**")
        tip = self.commit(wt, {"lib/api.txt": "foo\noc4\n"})
        tree = self.git(wt, "rev-parse", "HEAD^{tree}")
        self.lane("check", "a")

        # 1. Absent review refuses land.
        out_absent = self.lane("land", "a", ok=False)
        self.assertIn("has no pre-land review", out_absent)
        self.assertIn("lanefather review a", out_absent)

        # 2. Died review refuses land, and rerunning `review` or `review --record` needs no --force-reason.
        rec = self.record("a")
        (self.state / "a.review.json").write_text(json.dumps({
            "version": 1, "label": "a", "kind": "lane", "lane": "a", "ticket": "404",
            "lane_created": rec["created"], "pre_land": True, "tip": tip, "tree": tree,
            "status": "running", "pid": 999999, "started": "2026-11-28T00:00:00Z",
            "log": str(self.state / "logs" / "review-a.log"), "effort": "medium",
        }))
        out_died = self.lane("land", "a", ok=False)
        self.assertIn("pre-land review died", out_died)

        # 3. Failed review refuses land.
        (self.state / "a.review.json").write_text(json.dumps({
            "version": 1, "label": "a", "kind": "lane", "lane": "a", "ticket": "404",
            "lane_created": rec["created"], "pre_land": True, "tip": tip, "tree": tree,
            "status": "failed", "error": "boom", "effort": "medium", "finished": "2026-11-28T00:01:00Z",
        }))
        out_failed = self.lane("land", "a", ok=False)
        self.assertIn("pre-land review failed", out_failed)

        # 4. PartialEvidence refuses land, and recording a report file over it needs no --force-reason.
        (self.state / "a.review.json").write_text(json.dumps({
            "version": 1, "label": "a", "kind": "lane", "lane": "a", "ticket": "404",
            "lane_created": rec["created"], "pre_land": True, "tip": tip, "tree": tree,
            "status": "finished", "recovered": True, "evidence_source": "historical",
            "complete": False, "incomplete_reasons": ["missing verified disposition"],
            "findings": [], "finished": "2026-11-28T00:02:00Z",
        }))
        out_partial = self.lane("land", "a", ok=False)
        self.assertIn("pre-land review evidence is incomplete", out_partial)
        self.assertIn("--recover", out_partial)

        # Fileless --record --verdict approve on full lane is refused.
        refused_fileless = self.lane(
            "review", "a", "--record", "--reviewer", "carbon", "--verdict", "approve", ok=False,
        )
        self.assertIn("requires --record <report-file>", refused_fileless)

        # Recording a valid report file over PartialEvidence succeeds without --force-reason and logs 0 overrides.
        clean = self._clean_report()
        self.lane("review", "a", "--record", str(clean), "--reviewer", "carbon")
        self.assertFalse(
            [e for e in self.events_of("override") if e.get("details", {}).get("command") == "review"]
        )

        # Landing with Complete pre-land review + green smoke settles directly to done with no duplicate review.
        self.env["LANEFATHER_REVIEW_START"] = "auto"
        land_out = self.lane("land", "a")
        self.assertIn("review kept:", land_out)
        self.assertEqual(self.record("a")["status"], "done")
        self.assertEqual(self.antigravity_calls(), [])
        self.assertEqual(self.codex_calls(), [])

    def test_non_blocking_p3_does_not_block_land_and_two_family_review_polls_zero_codex(self) -> None:
        wt = self.created("p3", "lib/**")
        self.commit(wt, {"lib/api.txt": "foo\np3\n"})
        self.lane("check", "p3")
        p3_report = self._p3_only_report()
        self.lane("review", "p3", "--record", str(p3_report), "--reviewer", "fable")
        # Default [review].blocks is P1/P2, so unmarked P3 does not block land.
        land_out = self.lane("land", "p3")
        self.assertIn("post-merge green", land_out)
        self.assertEqual(self.codex_calls(), [])

    def test_done_accepts_promoted_branch_when_integration_worktree_is_removed(self) -> None:
        self.git(self.repo, "branch", "dev")
        wt = self.created("p", "lib/**")
        self.commit(wt, {"lib/api.txt": "foo\npromoted\n"})
        self.lane("check", "p")
        self.lane("review", "p", "--record", str(self._clean_report()), "--reviewer", "carbon")
        self.lane("land", "p", "--keep")
        sha = self.tip()
        # Move dev to sha so dev holds the lane's commits, then remove the ephemeral integration worktree.
        self.git(self.repo, "branch", "-f", "dev", sha)
        self.git(self.repo, "worktree", "remove", "--force", str(self.integration))
        self.assertFalse(self.integration.exists())
        # `done p` succeeds against promoted branch `dev` even though integrate-q is gone.
        out = self.lane("done", "p", cwd=self.repo)
        self.assertIn("Lane p done", out)
        self.assertEqual(self.record("p")["status"], "done")
        self.assertFalse(pathlib.Path(wt).exists())

    def test_promote_auto_prunes_landed_lanes_and_survives_locked_worktree(self) -> None:
        self.git(self.repo, "branch", "dev")
        # Lane 1: landed with clean review, kept=False, held in `landed` (via done_auto=False at land, then re-enabled).
        wt1 = self.created("l1", "lib/a.txt")
        self.commit(wt1, {"lib/a.txt": "one\n"})
        self.lane("check", "l1")
        self.lane("review", "l1", "--record", str(self._clean_report("c1.md")), "--reviewer", "carbon")
        # Land with --keep then keep --off so l1 sits in `landed` ready for promote's prune_landed.
        self.lane("land", "l1", "--keep")
        self.lane("keep", "l1", "--off")
        self.assertEqual(self.record("l1")["status"], "landed")

        # Lane 2: locked worktree -> promote must release it and STILL exit 0!
        wt2 = self.created("l2", "lib/b.txt")
        self.commit(wt2, {"lib/b.txt": "two\n"})
        self.lane("check", "l2")
        self.lane("review", "l2", "--record", str(self._clean_report("c2.md")), "--reviewer", "fable")
        self.lane("land", "l2", "--keep")
        self.lane("keep", "l2", "--off")
        self.git(self.repo, "worktree", "lock", "--reason", "agent busy", wt2)

        sha = self.tip()
        out = self.lane("promote", sha, "--no-push", "--wait", "0")
        self.assertIn(f"Promoted {sha[:10]}", out)
        # l1 was automatically pruned to done; l2 was released without failing promote.
        self.assertEqual(self.record("l1")["status"], "done")
        self.assertFalse(pathlib.Path(wt1).exists())
        self.assertEqual(self.record("l2")["status"], "released")
        self.assertTrue(pathlib.Path(wt2).exists())
        self.git(self.repo, "worktree", "unlock", wt2)


if __name__ == "__main__":
    unittest.main()
