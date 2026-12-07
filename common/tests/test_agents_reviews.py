"""Unit tests for shared agent-family mappings and review naming helpers (fathers#273)."""
from __future__ import annotations

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
COMMON = str(ROOT / "common")
if COMMON not in sys.path:
    sys.path.insert(0, COMMON)

from fathers_common import agents, reviews  # noqa: E402


class AgentFamilyTests(unittest.TestCase):
    def test_harness_families_contents(self) -> None:
        self.assertEqual(
            {"claude-code": "anthropic", "codex": "openai", "antigravity": "google"},
            agents.HARNESS_FAMILIES,
        )
        self.assertFalse(hasattr(agents, "MODEL_FAMILIES"))
        self.assertFalse(hasattr(agents, "agent_family"))


class ReviewNamingTests(unittest.TestCase):
    def test_builders_and_parsers_round_trip(self) -> None:
        name = reviews.review_checkout_name("feat-x", 4242)
        self.assertEqual("feat-x-checkout-4242", name)
        self.assertEqual(("feat-x", 4242), reviews.parse_review_checkout_name(name))

        delta_name = reviews.review_checkout_name("feat-x", 99, delta=True)
        self.assertEqual("feat-x-delta-checkout-99", delta_name)
        self.assertEqual(("feat-x-delta", 99), reviews.parse_review_checkout_name(delta_name))

        audit_name = reviews.review_checkout_name(reviews.audit_label("feat-x"), 7, delta=True)
        self.assertEqual("_audit.feat-x-delta-checkout-7", audit_name)
        self.assertEqual(("_audit.feat-x-delta", 7), reviews.parse_review_checkout_name(audit_name))

        self.assertEqual("feat-x-checkout-*", reviews.review_checkout_glob("feat-x"))
        self.assertIsNone(reviews.parse_review_checkout_name("feat-x-checkout-notapid"))
        self.assertIsNone(reviews.parse_review_checkout_name("plain-dir"))

    def test_extract_review_checkout_root(self) -> None:
        root = "/tmp/state/reviews/feat-x-checkout-1234"
        self.assertEqual(root, reviews.extract_review_checkout_root(root))
        self.assertEqual(root, reviews.extract_review_checkout_root(f"{root}/sub/file.py"))
        self.assertEqual("", reviews.extract_review_checkout_root("/tmp/state/worktrees/feat-x"))

    def test_candidate_lane_ids_from_review_label(self) -> None:
        self.assertEqual(["feat-x"], reviews.candidate_lane_ids_from_review_label("feat-x"))
        self.assertEqual(
            ["feat-x-delta", "feat-x"],
            reviews.candidate_lane_ids_from_review_label(reviews.delta_label("feat-x")),
        )
        self.assertEqual(
            ["_audit.feat-x", "feat-x"],
            reviews.candidate_lane_ids_from_review_label(reviews.audit_label("feat-x")),
        )
        self.assertEqual(
            ["_audit.feat-x-delta", "_audit.feat-x", "feat-x", "feat-x-delta"],
            reviews.candidate_lane_ids_from_review_label(reviews.delta_label(reviews.audit_label("feat-x"))),
        )
        self.assertEqual([], reviews.candidate_lane_ids_from_review_label("   "))


if __name__ == "__main__":
    unittest.main()
