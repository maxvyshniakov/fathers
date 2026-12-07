"""OC-4 (fathers#262) unit and workflow tests:
- P0 severity, falsifier/id preservation, two-family reviewer defaults (zero codex polling)
- --record <file> enforcement on full/double lanes
- Extended pre_land_review_problem (Absent/Died/Failed/PartialEvidence/Stale/Unmarked) + override-free retries
- Direct settlement on Complete/Exempt pre-land review without duplicate post-land review
- Opportunistic slot-range CHECK_MAX_JOBS / GATE_MAX_JOBS / RERUN_MAX_JOBS ceilings honoring [checks.min_slots]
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

    def test_slot_ceilings_scale_on_idle_clamp_on_small_and_honor_min_slots_floors(self) -> None:
        self.assertEqual(host.CHECK_MAX_JOBS, 4)
        self.assertEqual(host.GATE_MAX_JOBS, 4)
        self.assertEqual(host.GATE_MIN_JOBS, 2)
        self.assertEqual(verify.RERUN_MAX_JOBS, 4)
        # Idle 6-slot machine: opportunistic ceilings scale up to 4 while keeping min_jobs=1 (check) / 2 (gate).
        with (
            mock.patch.object(host.slots, "advise", return_value={"jobs": 4, "slots": 6}),
            mock.patch.object(host.slots, "supports_range", return_value=True),
        ):
            idle_check = host.check_jobs({"cores": 12})
            self.assertEqual((idle_check["min_jobs"], idle_check["jobs"], idle_check["slot_range"]), (1, 4, True))
            idle_gate = host.gate_jobs({"cores": 12})
            self.assertEqual(
                (idle_gate["min_jobs"], idle_gate["jobs"], idle_gate["min_slots"], idle_gate["slot_range"]),
                (2, 4, 2, True),
            )
        # Busy 6-slot machine: advise=1 still requests 1-4 via slot-range so it never blocks above minimum=1.
        with (
            mock.patch.object(host.slots, "advise", return_value={"jobs": 1, "slots": 6}),
            mock.patch.object(host.slots, "supports_range", return_value=True),
        ):
            busy_check = host.check_jobs({"cores": 12})
            self.assertEqual((busy_check["advised_jobs"], busy_check["min_jobs"], busy_check["jobs"]), (1, 1, 4))
        # Small 2-slot machine: effective_max clamps to 2 for both check (1-2) and gate (2-2).
        with (
            mock.patch.object(host.slots, "advise", return_value={"jobs": 2, "slots": 2}),
            mock.patch.object(host.slots, "supports_range", return_value=True),
        ):
            small_check = host.check_jobs({"cores": 4})
            self.assertEqual((small_check["min_jobs"], small_check["jobs"]), (1, 2))
            small_gate = host.gate_jobs({"cores": 4})
            self.assertEqual((small_gate["min_jobs"], small_gate["jobs"], small_gate["min_slots"]), (2, 2, 2))
        # [checks.min_slots] floor > 4 is still honored on a machine with enough slots.
        with (
            mock.patch.object(host.slots, "advise", return_value={"jobs": 5, "slots": 6}),
            mock.patch.object(host.slots, "supports_range", return_value=True),
        ):
            floor_dec = host.check_jobs({"cores": 12}, minimum=5, min_for=["unit"])
            self.assertEqual((floor_dec["min_jobs"], floor_dec["jobs"], floor_dec["min_slots"]), (5, 5, 5))
        self.assertEqual(verify.rerun_jobs(1, minimum=1), 1)
        self.assertEqual(verify.rerun_jobs(4, minimum=1), 4)
        self.assertEqual(verify.rerun_jobs(6, minimum=1), 4)
        self.assertEqual(verify.rerun_jobs(6, minimum=5), 5)

    def test_ranged_jobs_respects_slotfather_memory_pressure_caps(self) -> None:
        # Warning caps effective_max to max(effective_min, min(effective_max, 2)).
        with (
            mock.patch.object(
                host.slots, "advise", return_value={"jobs": 2, "slots": 6, "memory_level": "warning"}
            ),
            mock.patch.object(host.slots, "supports_range", return_value=True),
        ):
            warn_check = host.check_jobs({"cores": 12})
            self.assertEqual((warn_check["min_jobs"], warn_check["jobs"], warn_check["slot_range"]), (1, 2, True))
            warn_gate = host.gate_jobs({"cores": 12})
            self.assertEqual((warn_gate["min_jobs"], warn_gate["jobs"], warn_gate["slot_range"]), (2, 2, True))
        # Short caps effective_max to effective_min (1 for check, 2 for gate).
        with (
            mock.patch.object(
                host.slots, "advise", return_value={"jobs": 1, "slots": 6, "memory_level": "short"}
            ),
            mock.patch.object(host.slots, "supports_range", return_value=True),
        ):
            short_check = host.check_jobs({"cores": 12})
            self.assertEqual((short_check["min_jobs"], short_check["jobs"], short_check["slot_range"]), (1, 1, True))
            short_gate = host.gate_jobs({"cores": 12})
            self.assertEqual((short_gate["min_jobs"], short_gate["jobs"], short_gate["slot_range"]), (2, 2, True))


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

    def test_promote_prune_respects_done_auto_false(self) -> None:
        self.git(self.repo, "branch", "dev")
        # Disable [done] auto in repo config so step_prune_landed is a no-op.
        cfg_path = self.integration / ".lanefather.toml"
        cfg_path.write_text(cfg_path.read_text() + "\n[done]\nauto = false\n")
        self.git(self.integration, "add", ".lanefather.toml")
        self.git(self.integration, "commit", "-qm", "disable done.auto")

        wt = self.created("na", "lib/na.txt")
        self.commit(wt, {"lib/na.txt": "no auto\n"})
        self.lane("check", "na")
        self.lane("review", "na", "--record", str(self._clean_report("na.md")), "--reviewer", "carbon")
        self.lane("land", "na")
        self.assertEqual(self.record("na")["status"], "landed")

        sha = self.tip()
        out = self.lane("promote", sha, "--no-push", "--wait", "0")
        self.assertIn(f"Promoted {sha[:10]}", out)
        # Because [done] auto = false, na stays landed and its worktree remains intact.
        self.assertEqual(self.record("na")["status"], "landed")
        self.assertTrue(pathlib.Path(wt).exists())

    def test_promote_prune_leaves_unreviewed_or_unmarked_lane_landed(self) -> None:
        self.git(self.repo, "branch", "dev")
        wt = self.created("unrev", "lib/unrev.txt")
        self.commit(wt, {"lib/unrev.txt": "unreviewed\n"})
        self.lane("check", "unrev")
        self.lane("land", "unrev", "--force-reason", "test unreviewed promote")
        self.assertEqual(self.record("unrev")["status"], "landed")

        sha = self.tip()
        out = self.lane("promote", sha, "--no-push", "--wait", "0", "--force-reason", "emergency promote")
        self.assertIn(f"Promoted {sha[:10]}", out)
        # Unreviewed lane is not settled by step_prune_landed.
        self.assertEqual(self.record("unrev")["status"], "landed")
        self.assertTrue(pathlib.Path(wt).exists())

    def test_promote_prune_emits_done_refused_and_exits_zero_on_cleanup_refusal(self) -> None:
        self.git(self.repo, "branch", "dev")
        wt = self.created("dirty", "lib/dirty.txt")
        self.commit(wt, {"lib/dirty.txt": "clean commit\n"})
        self.lane("check", "dirty")
        self.lane("review", "dirty", "--record", str(self._clean_report("dirty.md")), "--reviewer", "carbon")
        self.lane("land", "dirty", "--keep")
        self.lane("keep", "dirty", "--off")
        # Dirty the worktree so unattended done refuses cleanup.
        (pathlib.Path(wt) / "uncommitted.txt").write_text("wip\n")

        sha = self.tip()
        out = self.lane("promote", sha, "--no-push", "--wait", "0")
        self.assertIn(f"Promoted {sha[:10]}", out)
        self.assertEqual(self.record("dirty")["status"], "landed")
        refused_events = [
            e for e in self.events_of("lane.done_refused")
            if e.get("subject", {}).get("id") == "dirty"
        ]
        self.assertTrue(refused_events, "expected lane.done_refused event when unattended prune refuses")

        # Promoting a later unrelated lane onto dev must not re-attempt or re-spam the older
        # already-promoted lane whose merge was already an ancestor of dev before this run.
        wt2 = self.created("fresh", "lib/fresh.txt")
        self.commit(wt2, {"lib/fresh.txt": "fresh commit\n"})
        self.lane("check", "fresh")
        self.lane("review", "fresh", "--record", str(self._clean_report("fresh.md")), "--reviewer", "carbon")
        self.lane("land", "fresh", "--keep")
        self.lane("keep", "fresh", "--off")

        sha2 = self.tip()
        out2 = self.lane("promote", sha2, "--no-push", "--wait", "0")
        self.assertIn(f"Promoted {sha2[:10]}", out2)
        self.assertNotIn("dirty", out2)
        self.assertEqual(self.record("fresh")["status"], "done")
        self.assertEqual(self.record("dirty")["status"], "landed")
        refused_after = [
            e for e in self.events_of("lane.done_refused")
            if e.get("subject", {}).get("id") == "dirty"
        ]
        self.assertEqual(len(refused_after), len(refused_events))

    def test_fileless_force_reason_on_double_lane_and_combined_override_reasons(self) -> None:
        wt = self.created("dbl", "lib/dbl.txt", "--review", "double")
        self.commit(wt, {"lib/dbl.txt": "double lane\n"})
        self.lane("check", "dbl")

        # Fileless --record --verdict approve on double lane is refused without --force-reason.
        refused = self.lane(
            "review", "dbl", "--record", "--reviewer", "carbon", "--verdict", "approve", ok=False,
        )
        self.assertIn("requires --record <report-file>", refused)

        # With --force-reason, fileless recording succeeds and logs the fileless reason.
        self.lane(
            "review", "dbl", "--record", "--reviewer", "carbon", "--verdict", "approve",
            "--force-reason", "delegated carbon verdict",
        )
        self.lane(
            "review", "dbl", "--record", "--reviewer", "fable", "--verdict", "approve",
            "--force-reason", "delegated fable verdict",
        )
        rev = self.review("dbl")
        self.assertEqual(len(rev["panel"]), 2)

        # Replacing the already-finished double review with another fileless --force-reason logs BOTH reasons.
        self.lane(
            "review", "dbl", "--record", "--reviewer", "carbon", "--verdict", "approve",
            "--force-reason", "re-record fileless",
        )
        review_overrides = [
            e for e in self.events_of("override")
            if e.get("subject", {}).get("id") == "dbl" and e.get("details", {}).get("command") == "review"
        ]
        self.assertIn("reviewed again", review_overrides[-1]["details"]["refusals"])
        self.assertIn("fileless --record on double lane", review_overrides[-1]["details"]["refusals"])

    def test_pre_land_review_problem_direct_without_stats_p0_message_and_exempt_partial_evidence(self) -> None:
        from lanefather import state as lf_state
        from lanefather.errors import LaneError

        wt = self.created("dir", "lib/dir.txt")
        tip = self.commit(wt, {"lib/dir.txt": "direct\n"})
        tree = self.git(wt, "rev-parse", "HEAD^{tree}")
        self.lane("check", "dir")

        cfg = config.load(self.integration / ".lanefather.toml")
        store = lf_state.Store(cfg, directory=self.state)
        rec = store.load("dir")

        # Direct call without stats= computes diff_stats from integration and reports Absent.
        problem = review.pre_land_review_problem(
            store, rec, str(self.repo), tip, tree, str(self.integration),
        )
        self.assertIsNotNone(problem)
        assert problem is not None
        self.assertIn("has no pre-land review", problem)

        # Missing integration directory raises LaneError instead of FileNotFoundError.
        with self.assertRaises(LaneError):
            review.pre_land_review_problem(
                store, rec, str(self.repo), tip, tree, str(self.tmp / "missing-integration"),
            )

        # P0 finding appears in the refusal message even when default [review].blocks is ("P1", "P2").
        p0_report = self.tmp / "p0.md"
        p0_report.write_text(textwrap.dedent("""\
            Critical.

            ```json
            {"findings": [{"severity": "P0", "category": "bug", "file": "lib/dir.txt", "line": 1,
                           "title": "critical crash", "detail": "always crashes"}]}
            ```
        """))
        self.lane("review", "dir", "--record", str(p0_report), "--reviewer", "carbon")
        p0_problem = review.pre_land_review_problem(
            store, rec, str(self.repo), tip, tree, str(self.integration),
        )
        self.assertIsNotNone(p0_problem)
        assert p0_problem is not None
        self.assertIn("P0", p0_problem)

        # PartialEvidence is waived for an exempt (`--review none`) lane.
        wt_ex = self.created("ex", "docs/ex.md", "--review", "none", "--review-reason", "docs only")
        ex_tip = self.commit(wt_ex, {"docs/ex.md": "hello\n"})
        ex_tree = self.git(wt_ex, "rev-parse", "HEAD^{tree}")
        ex_rec = store.load("ex")
        (self.state / "ex.review.json").write_text(json.dumps({
            "version": 1, "label": "ex", "kind": "lane", "lane": "ex", "ticket": "404",
            "lane_created": ex_rec["created"], "pre_land": True, "tip": ex_tip, "tree": ex_tree,
            "status": "finished", "recovered": True, "evidence_source": "historical",
            "complete": False, "incomplete_reasons": ["missing disposition"],
            "findings": [], "finished": "2026-11-28T00:02:00Z",
        }))
        self.assertIsNone(
            review.pre_land_review_problem(
                store, ex_rec, str(self.repo), ex_tip, ex_tree, str(self.integration),
            )
        )

    def test_review_gate_excludes_landed_fix_lane_from_exempt_lanes_after_parent_marked_fixed(self) -> None:
        from lanefather import review_class, review_gate
        from lanefather import state as lf_state

        self.git(self.repo, "branch", "dev")
        wt = self.created("par", "lib/par.txt")
        self.commit(wt, {"lib/par.txt": "parent\n"})
        self.lane("check", "par")
        self.lane("land", "par", "--force-reason", "test post-land review")

        p1_report = self.tmp / "par-p1.md"
        p1_report.write_text(textwrap.dedent("""\
            Bug found.

            ```json
            {"findings": [{"severity": "P1", "category": "bug", "file": "lib/par.txt", "line": 1,
                           "title": "missing check", "detail": "add guard"}]}
            ```
        """))
        self.lane("review", "par", "--record", str(p1_report), "--reviewer", "carbon")
        self.lane("review", "par", "--fix-lane")
        fix_rec = self.record("par-review-fixes")
        fix_wt = pathlib.Path(fix_rec["worktree"])
        self.git(fix_wt, "checkout", "-B", fix_rec["branch"])
        self.commit(fix_wt, {"lib/par.txt": "parent\nfixed\n"})
        self.lane("check", "par-review-fixes")
        self.lane("land", "par-review-fixes")
        self.lane("review", "par", "--mark", "1", "fixed:par-review-fixes")

        cfg = config.load(self.integration / ".lanefather.toml")
        store = lf_state.Store(cfg, directory=self.state)
        sha = self.tip()

        # With landed.review_class="none" (post-fathers#252).
        gate = review_gate.gate_report(store, str(self.integration), str(self.repo / ".git"), sha)
        self.assertEqual(gate["exempt_lanes"], [])
        self.assertEqual(gate["unfinished"], [])
        self.assertEqual(gate["blocking"], [])

        # Historical fix lane without landed.review_class and without .review.json still passes gate as kind="fix".
        fix_path = store.record_path("par-review-fixes")
        fix_data = json.loads(fix_path.read_text(encoding="utf-8"))
        fix_data["landed"].pop("review_class", None)
        fix_path.write_text(json.dumps(fix_data), encoding="utf-8")
        (self.state / "par-review-fixes.review.json").unlink(missing_ok=True)
        ex = review_class.exemption(store.load("par-review-fixes"), store)
        self.assertIsNotNone(ex)
        assert ex is not None
        self.assertEqual(ex.kind, "fix")
        hist_gate = review_gate.gate_report(store, str(self.integration), str(self.repo / ".git"), sha)
        self.assertEqual(hist_gate["exempt_lanes"], [])
        self.assertEqual(hist_gate["unfinished"], [])
        self.assertEqual(hist_gate["blocking"], [])


if __name__ == "__main__":
    unittest.main()
