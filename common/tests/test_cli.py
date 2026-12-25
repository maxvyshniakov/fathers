"""Tests for fathers_common.cli: UsageParser allow_abbrev=False and suggest_word / format_did_you_mean."""
from __future__ import annotations

from pathlib import Path
import sys
import unittest

COMMON = str(Path(__file__).resolve().parents[1])
if COMMON not in sys.path:
    sys.path.insert(0, COMMON)

from fathers_common.cli import SUGGEST_CUTOFF, UsageParser, format_did_you_mean, suggest_word  # noqa: E402


class _TestParser(UsageParser):
    def usage_error(self, message: str) -> None:  # type: ignore[override]
        raise ValueError(message)


class CommonCliTests(unittest.TestCase):
    def test_usage_parser_disables_allow_abbrev_by_default(self) -> None:
        p = _TestParser(prog="tool")
        p.add_argument("--force-reason")
        self.assertFalse(p.allow_abbrev)
        ns, extra = p.parse_known_args(["--force", "x"])
        self.assertIsNone(ns.force_reason)
        self.assertEqual(extra, ["--force", "x"])
        self.assertTrue(p.rejects_option("--force"))

    def test_suggest_word_uses_high_cutoff_and_curated_hints(self) -> None:
        self.assertEqual(SUGGEST_CUTOFF, 0.8)
        candidates = ("start", "done", "abandon", "park", "unpark", "check", "show", "land", "list", "promote")
        # Close typo matches
        self.assertEqual(suggest_word("strt", candidates), "start")
        # Unrelated words do NOT falsely match at 0.8 cutoff
        for unrelated in ("finish", "cancel", "resume", "stop", "verify", "mark"):
            with self.subTest(word=unrelated):
                self.assertIsNone(suggest_word(unrelated, candidates))
        # Curated hints resolve when present in candidates
        self.assertEqual(suggest_word("finish", candidates, hints={"finish": "done"}), "done")
        # Curated hint ignored when target is not in candidates
        self.assertIsNone(suggest_word("finish", ("start",), hints={"finish": "done"}))

    def test_format_did_you_mean(self) -> None:
        self.assertEqual(format_did_you_mean("start"), " (did you mean 'start'?)")
        self.assertEqual(format_did_you_mean(None), "")


if __name__ == "__main__":
    unittest.main()
