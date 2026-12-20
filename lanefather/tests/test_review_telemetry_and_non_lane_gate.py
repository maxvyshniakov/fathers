"""Tests for structured missed_by/fix_layer review parsing, stats aggregation, and non-lane overall review gating."""
from __future__ import annotations

import json
import unittest

from lanefather import config, history, review_gate, reviewer, state
from support import LaneCase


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

    def test_stats_aggregates_missed_by_fix_layer_and_category_across_lane_and_overall_reviews(self) -> None:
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
        self.assertEqual(rev["by_category"], {"bug": 2, "docs": 1})
        self.assertEqual(rev["by_missed_by"], {"api-design": 1, "browser": 1, "docs-spec": 1})
        self.assertEqual(rev["by_fix_layer"], {"app": 2, "owned-pkg": 1})

    def test_non_lane_gate_blocks_unreviewed_code_allows_docs_and_accepts_covering_overall_review(self) -> None:
        store = state.Store(config.load(self.integration / ".lanefather.toml"), self.state)
        common = str(self.repo / ".git")
        base = self.git(self.repo, "rev-parse", "dev")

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
        overall_data = {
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


if __name__ == "__main__":
    unittest.main()
