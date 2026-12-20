"""Tests for structured missed_by/fix_layer review parsing, stats aggregation, and non-lane overall review gating."""
from __future__ import annotations

import json
from typing import Any
import unittest

from support import LaneCase

from lanefather import config, history, review, review_gate, reviewer, state


class ReviewTelemetryAndNonLaneGateTests(LaneCase):
    def setUp(self) -> None:
        super().setUp()
        self.state.mkdir(parents=True, exist_ok=True)
        self.git(self.repo, "branch", "dev")

    def test_parse_findings_normalizes_missed_by_fix_layer_and_package_strictly_without_raising(self) -> None:
        report = (
            "Review notes.\n\n"
            "```json\n"
            + json.dumps({
                "tip": "deadbeef",
                "tree": "cafebabe",
                "verdict": "changes_requested",
                "findings": [
                    {
                        "id": "F1",
                        "severity": "P1",
                        "category": "bug",
                        "file": "src/app.tsx",
                        "line": 12,
                        "summary": "Missing initialFocus in kit sheet",
                        "falsifier": "click sheet trigger",
                        "missed_by": "API-DESIGN",
                        "fix_layer": "OWNED-PKG",
                        "package": "@acme/ui-kit",
                    },
                    {
                        "id": "F2",
                        "severity": "P2",
                        "category": "package-misuse",
                        "file": "src/app.css",
                        "line": 4,
                        "summary": "Reaches into private selector",
                        "falsifier": "grep data-slot",
                        "missed_by": "lint",
                        "fix_layer": "app",
                        "package": "@acme/ui-kit",
                        "component": "Sheet",
                    },
                    {
                        "id": "F3",
                        "severity": "P2",
                        "category": "docs",
                        "file": "README.md",
                        "line": 1,
                        "summary": "Stale example",
                        "missed_by": "invented-layer",
                        "fix_layer": "owned-pkg:<name>",
                        "package": "<placeholder>",
                    },
                ],
            })
            + "\n```\n"
        )
        findings = reviewer.parse_findings(report, strict=True)
        self.assertEqual(len(findings), 3)

        f1, f2, f3 = findings
        self.assertEqual((f1["category"], f1["missed_by"], f1["fix_layer"], f1["package"]),
                         ("bug", "api-design", "owned-pkg", "@acme/ui-kit"))
        self.assertNotIn("component", f1)

        self.assertEqual((f2["category"], f2["missed_by"], f2["fix_layer"], f2["package"], f2["component"]),
                         ("package-misuse", "lint", "app", "@acme/ui-kit", "Sheet"))

        self.assertEqual(f3["category"], "docs")
        self.assertNotIn("missed_by", f3)
        self.assertNotIn("fix_layer", f3)
        self.assertIsNone(f3["package"])

    def test_stats_aggregates_missed_by_fix_layer_and_category_across_lane_delta_and_overall_reviews(self) -> None:
        store = state.Store(config.load(self.integration / ".lanefather.toml"), self.state)
        lane_rev = {
            "lane": "alpha",
            "status": "finished",
            "finished": "2026-12-20T12:00:00Z",
            "findings": [
                {"n": 1, "severity": "P1", "category": "bug", "missed_by": "api-design", "fix_layer": "owned-pkg",
                 "package": "@acme/ui-kit", "title": "t1", "detail": "d1", "mark": {"kind": "fixed", "merge": "abc"}},
                {"n": 2, "severity": "P2", "category": "docs", "missed_by": "docs-spec", "fix_layer": "app",
                 "title": "t2", "detail": "d2", "mark": None},
            ],
            "delta": {
                "status": "finished",
                "finished": "2026-12-20T12:30:00Z",
                "findings": [
                    {"n": 1, "severity": "P2", "category": "standards", "missed_by": "lint", "fix_layer": "app",
                     "title": "t-delta", "detail": "d-delta", "mark": None},
                ],
            },
        }
        overall_rev = {
            "kind": "overall",
            "status": "finished",
            "finished": "2026-12-20T13:00:00Z",
            "findings": [
                {"n": 1, "severity": "P1", "category": "bug", "missed_by": "browser", "fix_layer": "app",
                 "title": "t3", "detail": "d3", "mark": {"kind": "fixed", "merge": "def"}},
            ],
        }
        (self.state / "alpha.review.json").write_text(json.dumps(lane_rev), encoding="utf-8")
        (self.state / "ship-deadbeef.review.json").write_text(json.dumps(overall_rev), encoding="utf-8")

        report = history.stats(store)
        rev = report["review"]
        self.assertEqual(rev["reviewed_lanes"], 1)
        self.assertEqual(rev["overall_reviews"], 1)
        self.assertEqual(rev["overall_findings"], 1)
        self.assertEqual(rev["by_category"], {"bug": 2, "docs": 1, "standards": 1})
        self.assertEqual(rev["by_missed_by"], {"api-design": 1, "browser": 1, "docs-spec": 1, "lint": 1})
        self.assertEqual(rev["by_fix_layer"], {"app": 3, "owned-pkg": 1})

    def test_non_lane_gate_blocks_unreviewed_code_allows_docs_and_accepts_covering_overall_review(self) -> None:
        store = state.Store(config.load(self.integration / ".lanefather.toml"), self.state)
        common = str(self.repo / ".git")

        # 1. Docs-only non-lane commit is exempt.
        self.commit(self.integration, {"docs/notes.md": "hello\n"}, "docs: notes")
        docs_tip = self.tip()
        docs_report = review_gate.gate_report(store, str(self.integration), common, docs_tip)
        self.assertEqual((docs_report["unfinished"], docs_report["blocking"]), ([], []))

        # Advance dev to docs_tip, then verify a tiny 1-line housekeeping edit passes.
        self.git(self.repo, "branch", "-f", "dev", docs_tip)
        self.commit(self.integration, {"lib/tiny.txt": "ok\n"}, "chore: tiny tweak")
        tiny_tip = self.tip()
        tiny_report = review_gate.gate_report(store, str(self.integration), common, tiny_tip)
        self.assertEqual((tiny_report["unfinished"], tiny_report["blocking"]), ([], []))

        # Advance dev to tiny_tip, then make a non-trivial non-lane code commit (> 30 lines, iterate mode).
        self.git(self.repo, "branch", "-f", "dev", tiny_tip)
        base = tiny_tip
        body = "".join(f"line {i}\n" for i in range(40))
        self.commit(self.integration, {"lib/widget.txt": body}, "feat: iterate widget slice")
        code_tip = self.tip()

        # 2. Without a covering --overall review, gate refuses.
        unreviewed = review_gate.gate_report(store, str(self.integration), common, code_tip)
        self.assertTrue(unreviewed["unfinished"])
        self.assertIn("unreviewed non-lane change", unreviewed["unfinished"][0]["text"])

        # 3. Record an --overall review with 1 P1 finding on code_tip -> holds on blocking finding.
        overall_path = self.state / f"ship-{code_tip[:12]}.review.json"
        overall_data: dict[str, Any] = {
            "kind": "overall",
            "base": base,
            "sha": code_tip,
            "tip": code_tip,
            "status": "finished",
            "finished": "2026-12-20T14:00:00Z",
            "findings": [
                {"n": 1, "severity": "P1", "category": "bug", "missed_by": "test", "fix_layer": "app",
                 "file": "lib/widget.txt", "line": 1, "title": "Widget bug", "detail": "fails", "mark": None},
            ],
        }
        overall_path.write_text(json.dumps(overall_data), encoding="utf-8")
        held = review_gate.gate_report(store, str(self.integration), common, code_tip)
        self.assertEqual(held["unfinished"], [])
        self.assertEqual(len(held["blocking"]), 1)

        # 4. Fix the finding in a new commit and mark fixed:<fix_sha> -> gate clears!
        self.commit(self.integration, {"lib/widget.txt": body + "fixed\n"}, "fix: widget bug")
        fix_tip = self.tip()
        overall_data["findings"][0]["mark"] = {"kind": "fixed", "merge": fix_tip, "at": "2026-12-20T14:05:00Z"}
        overall_path.write_text(json.dumps(overall_data), encoding="utf-8")
        cleared = review_gate.gate_report(store, str(self.integration), common, fix_tip)
        self.assertEqual((cleared["unfinished"], cleared["blocking"]), ([], []))

        # 5. Another unrelated non-lane commit after fix_tip is NOT covered -> refuses again!
        self.commit(self.integration, {"lib/other.txt": "extra\n"}, "feat: unreviewed follow-on")
        extra_tip = self.tip()
        refused_again = review_gate.gate_report(store, str(self.integration), common, extra_tip)
        self.assertTrue(refused_again["unfinished"])
        self.assertIn("unreviewed non-lane change", refused_again["unfinished"][0]["text"])

        # 6. Steering files (e.g. AGENTS.md) require review even for a 1-line non-lane edit.
        self.git(self.repo, "branch", "-f", "dev", extra_tip)
        self.commit(self.integration, {"AGENTS.md": "rule\n"}, "docs: steering change")
        steering_tip = self.tip()
        steering_refused = review_gate.gate_report(store, str(self.integration), common, steering_tip)
        self.assertTrue(steering_refused["unfinished"])
        self.assertIn("steering", steering_refused["unfinished"][0]["text"])

    def test_non_lane_gate_rejects_scoped_overall_interleaved_commits_self_fix_and_binaries(self) -> None:
        store = state.Store(config.load(self.integration / ".lanefather.toml"), self.state)
        common = str(self.repo / ".git")
        base = self.git(self.repo, "rev-parse", "dev")
        body = "".join(f"line {i}\n" for i in range(40))
        self.commit(self.integration, {"lib/code.txt": body, "docs/a.md": "hi\n"}, "feat: code and docs")
        code_tip = self.tip()

        # 1. Path-filtered (--paths) or area-scoped (--areas) overall receipts must NOT cover the full diff.
        (self.state / f"paths-{code_tip[:12]}-deadbeef.review.json").write_text(json.dumps({
            "kind": "overall", "base": base, "sha": code_tip, "tip": code_tip,
            "paths": ["docs/**"], "status": "finished", "finished": "2026-12-20T14:00:00Z", "findings": [],
        }), encoding="utf-8")
        (self.state / f"ship-{code_tip[:12]}-docs.review.json").write_text(json.dumps({
            "kind": "overall", "base": base, "sha": code_tip, "tip": code_tip,
            "area": "docs", "paths": ["docs/**"], "status": "finished",
            "finished": "2026-12-20T14:01:00Z", "findings": [],
        }), encoding="utf-8")
        scoped_refused = review_gate.gate_report(store, str(self.integration), common, code_tip)
        self.assertTrue(scoped_refused["unfinished"])
        self.assertIn("unreviewed non-lane change", scoped_refused["unfinished"][0]["text"])

        # 2. Self-fix (fixed:<code_tip>), pre-review fix (fixed:<base>), and empty same-tree commit must NOT clear P1.
        overall_path = self.state / f"ship-{code_tip[:12]}.review.json"
        for bad_target in (code_tip, base):
            overall_path.write_text(json.dumps({
                "kind": "overall", "base": base, "sha": code_tip, "tip": code_tip,
                "status": "finished", "finished": "2026-12-20T14:02:00Z",
                "findings": [
                    {"n": 1, "severity": "P1", "category": "bug", "title": "bug", "detail": "bad",
                     "mark": {"kind": "fixed", "merge": bad_target, "at": "2026-12-20T14:03:00Z"}},
                ],
            }), encoding="utf-8")
            bad_report = review_gate.gate_report(store, str(self.integration), common, code_tip)
            self.assertEqual(len(bad_report["blocking"]), 1)
            self.assertIn("does not advance past reviewed tip", bad_report["blocking"][0]["text"])

        self.git(self.integration, "commit", "--allow-empty", "-m", "chore: empty")
        empty_tip = self.tip()
        overall_path.write_text(json.dumps({
            "kind": "overall", "base": base, "sha": code_tip, "tip": code_tip,
            "status": "finished", "finished": "2026-12-20T14:02:00Z",
            "findings": [
                {"n": 1, "severity": "P1", "category": "bug", "title": "bug", "detail": "bad",
                 "mark": {"kind": "fixed", "merge": empty_tip, "at": "2026-12-20T14:03:00Z"}},
            ],
        }), encoding="utf-8")
        empty_report = review_gate.gate_report(store, str(self.integration), common, empty_tip)
        self.assertEqual(len(empty_report["blocking"]), 1)

        # 3. Interleaved unreviewed commit U before fix commit F must NOT pass via ancestry.
        self.commit(self.integration, {"lib/unreviewed.txt": "sneaky\n"}, "feat: interleaved unreviewed")
        self.commit(self.integration, {"lib/code.txt": body + "fixed\n"}, "fix: actual fix")
        fix_after_interleaved = self.tip()
        overall_path.write_text(json.dumps({
            "kind": "overall", "base": base, "sha": code_tip, "tip": code_tip,
            "status": "finished", "finished": "2026-12-20T14:02:00Z",
            "findings": [
                {"n": 1, "severity": "P1", "category": "bug", "title": "bug", "detail": "bad",
                 "mark": {"kind": "fixed", "merge": fix_after_interleaved, "at": "2026-12-20T14:04:00Z"}},
            ],
        }), encoding="utf-8")
        interleaved_report = review_gate.gate_report(store, str(self.integration), common, fix_after_interleaved)
        self.assertTrue(interleaved_report["unfinished"])
        self.assertIn("unreviewed non-lane change", interleaved_report["unfinished"][0]["text"])

        # 4. Binary file must NOT pass tiny_housekeeping even if <= 3 files and 0 text lines.
        self.git(self.repo, "branch", "-f", "dev", fix_after_interleaved)
        (self.integration / "bin_blob.wasm").write_bytes(b"\x00\x61\x73\x6d\x01\x00\x00\x00")
        self.git(self.integration, "add", "bin_blob.wasm")
        self.git(self.integration, "commit", "-m", "chore: add binary")
        bin_tip = self.tip()
        bin_report = review_gate.gate_report(store, str(self.integration), common, bin_tip)
        self.assertTrue(bin_report["unfinished"])
        self.assertIn("unreviewed non-lane change", bin_report["unfinished"][0]["text"])

    def test_older_complete_overall_cannot_shadow_newer_unmarked_p1_and_double_partial_panel_hold(self) -> None:
        toml_path = self.integration / ".lanefather.toml"
        toml_path.write_text(
            toml_path.read_text(encoding="utf-8")
            + '\n[review]\npanel_required = true\n[review.classes]\ndouble = ["lib/auth/**"]\n',
            encoding="utf-8",
        )
        self.git(self.integration, "add", ".lanefather.toml")
        self.git(self.integration, "commit", "-m", "chore: double class")
        base = self.tip()
        self.git(self.repo, "branch", "-f", "dev", base)

        store = state.Store(config.load(toml_path), self.state)
        common = str(self.repo / ".git")
        self.commit(self.integration, {"lib/auth/token.py": "def verify(): return True\n"}, "feat: auth")
        auth_tip = self.tip()

        # Single-reviewer Complete overall review on double surface -> refused for missing double review.
        (self.state / f"ship-{auth_tip[:12]}.review.json").write_text(json.dumps({
            "kind": "overall", "base": base, "sha": auth_tip, "tip": auth_tip,
            "status": "finished", "finished": "2026-12-20T14:00:00Z", "reviewer": "neon", "findings": [],
        }), encoding="utf-8")
        single_rep = review_gate.gate_report(store, str(self.integration), common, auth_tip)
        self.assertTrue(single_rep["unfinished"])
        self.assertIn("double", single_rep["unfinished"][0]["text"].lower())

        # Newer PartialPanel covering review with an unmarked P1 is NOT shadowed by the older Complete receipt!
        (self.state / f"ship-{auth_tip[:12]}-since-{base[:8]}.review.json").write_text(json.dumps({
            "kind": "overall", "base": base, "sha": auth_tip, "tip": auth_tip,
            "status": "finished", "finished": "2026-12-20T14:10:00Z",
            "panel": [
                {"member": "neon", "status": "finished"},
                {"member": "opus", "status": "failed"},
            ],
            "findings": [
                {"n": 1, "severity": "P1", "category": "bug", "title": "auth bypass", "detail": "bad", "mark": None},
            ],
        }), encoding="utf-8")
        panel_rep = review_gate.gate_report(store, str(self.integration), common, auth_tip)
        self.assertEqual(len(panel_rep["blocking"]), 1)
        self.assertIn("auth bypass", panel_rep["blocking"][0]["title"])
        self.assertTrue(any("opus" in e["text"].lower() or "panel" in e["text"].lower() or "partial" in e["text"].lower()
                            for e in panel_rep["unfinished"]))

    def test_mixed_lane_plus_direct_commit_and_ship_label_isolation(self) -> None:
        store = state.Store(config.load(self.integration / ".lanefather.toml"), self.state)
        common = str(self.repo / ".git")

        # Land one reviewed lane alpha.
        wt = self.created("alpha", "lib/alpha.txt")
        self.commit(wt, {"lib/alpha.txt": "alpha\n"})
        self.lane("check", "alpha")
        self.lane("review", "alpha")
        self.lane("land", "alpha")
        alpha_merge = self.tip()

        # Add a 40-line direct non-lane commit on top of alpha -> mixed batch MUST refuse!
        body = "".join(f"direct {i}\n" for i in range(40))
        self.commit(self.integration, {"lib/direct.txt": body}, "feat: direct on top of lane")
        mixed_tip = self.tip()
        mixed_rep = review_gate.gate_report(store, str(self.integration), common, mixed_tip)
        self.assertTrue(mixed_rep["unfinished"])
        self.assertIn("unreviewed non-lane change", mixed_rep["unfinished"][0]["text"])

        # Recording a dev..mixed_tip overall review at ship-<mixed_tip[:12]> must NOT cause
        # start_overall_review(origin_main..mixed_tip) to claim "already ran" when origin/main trails dev.
        origin_main = self.git(self.repo, "rev-parse", "dev")
        (self.state / f"ship-{mixed_tip[:12]}.review.json").write_text(json.dumps({
            "kind": "overall", "base": alpha_merge, "sha": mixed_tip, "tip": mixed_tip,
            "status": "finished", "finished": "2026-12-20T15:00:00Z", "findings": [],
        }), encoding="utf-8")
        # Mixed batch now passes gate_report because alpha_merge..mixed_tip is covered.
        covered_rep = review_gate.gate_report(store, str(self.integration), common, mixed_tip)
        self.assertEqual((covered_rep["unfinished"], covered_rep["blocking"]), ([], []))

        # Calling start_overall_review for wider origin_main..mixed_tip must NOT return "already ran".
        msg = review.start_overall_review(store, str(self.integration), mixed_tip, origin_main)
        self.assertNotIn("already ran", msg)


if __name__ == "__main__":
    unittest.main()
