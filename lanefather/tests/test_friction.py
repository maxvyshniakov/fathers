"""Unit and contract tests for lanefather.friction (fathers#111)."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

from lanefather import config, friction, state

EXPECTED_FIELDS = (
    "v", "ts", "project", "package", "kind", "component", "rule",
    "detail", "session", "source", "why", "file", "fingerprint",
)


class FrictionContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lanefather-friction-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = self.tmp / "my-app"
        self.repo.mkdir()
        self.store = state.Store(config.Config(project="my-app"), directory=self.tmp / "state")
        self.journal = self.tmp / "friction" / "events.jsonl"

    def _read_lines(self) -> list[str]:
        if not self.journal.exists():
            return []
        return [line for line in self.journal.read_text(encoding="utf-8").splitlines() if line]

    def test_golden_contract_fields_order_fingerprint_utf16_cut_surrogate_and_line_trim(self) -> None:
        # 499 'a' + '😀' (2 UTF-16 units) -> 500 UTF-16 units leaves high surrogate \ud83d
        emoji_detail = "a" * 499 + "😀" + "tail"
        finding = {
            "severity": "P1",
            "file": "./src/ui/Card.tsx",
            "line": 42,
            "title": "Card uses line 42 deprecated prop",
            "detail": emoji_detail,
            "category": "package-misuse",
            "package": "  @scope/ui-kit  ",
            "component": "  Card  ",
        }
        env = {
            "FRICTION_JOURNAL": str(self.journal),
            "CLAUDE_CODE_SESSION_ID": "claude-sess-1",
            "CODEX_SESSION_ID": "codex-sess-2",
        }
        count = friction.log_review_findings(
            [finding],
            label="lane-a",
            tip="abcdef1234567890",
            main=str(self.repo),
            reviewer_name="carbon",
            store=self.store,
            env=env,
        )
        self.assertEqual(count, 1)
        lines = self._read_lines()
        self.assertEqual(len(lines), 1)
        raw_line = lines[0]
        # Lone surrogate must be JSON-escaped as \ud83d (not raw invalid UTF-8)
        self.assertNotIn("😀", raw_line)
        parsed = json.loads(raw_line)
        self.assertEqual(tuple(parsed.keys()), EXPECTED_FIELDS)
        self.assertEqual(parsed["v"], 1)
        self.assertRegex(parsed["ts"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
        self.assertEqual(parsed["project"], "my-app")
        self.assertEqual(parsed["package"], "@scope/ui-kit")
        self.assertEqual(parsed["kind"], "review-finding")
        self.assertEqual(parsed["component"], "Card")
        self.assertEqual(parsed["rule"], "package-misuse")
        self.assertEqual(parsed["session"], "claude-sess-1")
        self.assertEqual(parsed["source"], "lanefather")
        self.assertEqual(parsed["why"], "lanefather review lane-a@abcdef123456 (P1, reviewer carbon)")
        self.assertEqual(parsed["file"], "src/ui/Card.tsx")
        expected_fp = hashlib.sha256(
            "\0".join((
                "my-app",
                "@scope/ui-kit",
                "review-finding",
                "package-misuse",
                "src/ui/Card.tsx",
                "card uses line N deprecated prop",
            )).encode("utf-8")
        ).hexdigest()[:16]
        self.assertEqual(parsed["fingerprint"], expected_fp)
        self.assertEqual(len(parsed["detail"].encode("utf-16-le", "surrogatepass")) // 2, 500)

        # Explicitly verify exact surrogate split at unit 500 when title is empty
        surrogate_event = friction.format_line({
            "v": 1, "ts": "2026-12-06T00:00:00.000Z", "project": "p", "package": "@s/k",
            "kind": "review-finding", "component": None, "rule": "package-misuse",
            "detail": "a" * 499 + "😀", "session": None, "source": "lanefather",
            "why": "w", "file": None, "fingerprint": "0" * 16,
        })
        self.assertIn("\\ud83d", surrogate_event)

        # Line > 4000 UTF-16 units trims detail once
        huge_why = "x" * 3500
        trimmed = friction.format_line({
            "v": 1, "ts": "2026-12-06T00:00:00.000Z", "project": "p", "package": "@s/k",
            "kind": "review-finding", "component": None, "rule": "package-misuse",
            "detail": "d" * 500, "session": None, "source": "lanefather",
            "why": huge_why, "file": None, "fingerprint": "0" * 16,
        })
        self.assertLessEqual(len(trimmed.encode("utf-16-le", "surrogatepass")) // 2, 4000)

    def test_session_env_precedence_and_file_relativization(self) -> None:
        abs_file = self.repo / ".github" / "workflows" / "ci.yml"
        abs_file.parent.mkdir(parents=True)
        abs_file.write_text("name: ci\n")
        finding = {
            "severity": "P2",
            "file": str(abs_file),
            "title": "Misused action",
            "detail": "Misused action",
            "category": "package-misuse",
            "package": "@scope/actions",
        }
        env = {
            "FRICTION_JOURNAL": str(self.journal),
            "FRICTION_SESSION": "explicit-sess",
            "CLAUDE_CODE_SESSION_ID": "claude-sess",
            "CODEX_SESSION_ID": "codex-sess",
        }
        count = friction.log_review_findings(
            [finding], label="lane-b", tip="1111222233334444", main=str(self.repo),
            reviewer_name="", store=self.store, env=env,
        )
        self.assertEqual(count, 1)
        parsed = json.loads(self._read_lines()[0])
        self.assertEqual(parsed["session"], "explicit-sess")
        self.assertEqual(parsed["file"], ".github/workflows/ci.yml")
        self.assertEqual(parsed["detail"], "Misused action")
        self.assertEqual(parsed["why"], "lanefather review lane-b@111122223333 (P2, reviewer -)")

        # Out-of-repo absolute paths, '.', '..', and parent traversals normalize to None
        outside = self.tmp / "other-checkout" / "src" / "Card.tsx"
        for bad_file in (str(outside), "../outside.tsx", ".", "..", "src/../../outside.tsx"):
            j = self.tmp / f"friction-bad-{abs(hash(bad_file))}.jsonl"
            friction.log_review_findings(
                [{"category": "package-misuse", "package": "@s/k", "title": "Bad path", "file": bad_file, "severity": "P2"}],
                label="lane-bad", tip="9999888877776666", main=str(self.repo),
                reviewer_name="carbon", store=self.store, env={"FRICTION_JOURNAL": str(j)},
            )
            row = json.loads(j.read_text(encoding="utf-8").splitlines()[0])
            self.assertIsNone(row["file"], f"expected None for {bad_file!r}")
        # Absolute path with main=None also normalizes to None
        j_nomain = self.tmp / "friction-nomain.jsonl"
        friction.log_review_findings(
            [{"category": "package-misuse", "package": "@s/k", "title": "No main", "file": str(abs_file), "severity": "P2"}],
            label="lane-bad", tip="9999888877776666", main=None,
            reviewer_name="carbon", store=self.store, env={"FRICTION_JOURNAL": str(j_nomain)},
        )
        self.assertIsNone(json.loads(j_nomain.read_text(encoding="utf-8").splitlines()[0])["file"])

    def test_filters_invalid_findings_and_handles_idempotency_and_cross_lane_stability(self) -> None:
        findings = [
            {"category": "correctness", "package": "@s/k", "title": "Not package-misuse", "severity": "P1"},
            {"category": "package-misuse", "package": "   ", "title": "Blank package", "severity": "P1"},
            {"category": "package-misuse", "package": 123, "title": "Non-str package", "severity": "P1"},
            {
                "category": "package-misuse", "package": "@s/k", "component": 42,
                "title": "Bad call at line 10", "detail": "Use v2 API", "file": "src/a.ts", "severity": "P1",
            },
            # In-batch duplicate with same normalized fingerprint
            {
                "category": "package-misuse", "package": "@s/k",
                "title": "Bad call at line 99", "detail": "Use v2 API", "file": "src/a.ts", "severity": "P1",
            },
        ]
        env = {"FRICTION_JOURNAL": str(self.journal)}
        first = friction.log_review_findings(
            findings, label="lane-1", tip="aaaa1111bbbb2222", main=str(self.repo),
            reviewer_name="carbon", store=self.store, env=env,
        )
        self.assertEqual(first, 1)
        # Same label@tip rerun -> 0 new events
        rerun = friction.log_review_findings(
            findings, label="lane-1", tip="aaaa1111bbbb2222", main=str(self.repo),
            reviewer_name="fable", store=self.store, env=env,
        )
        self.assertEqual(rerun, 0)
        # New lane/tip -> appends a second event with the exact same fingerprint
        second_lane = friction.log_review_findings(
            findings, label="lane-2", tip="cccc3333dddd4444", main=str(self.repo),
            reviewer_name="carbon", store=self.store, env=env,
        )
        self.assertEqual(second_lane, 1)
        rows = [json.loads(line) for line in self._read_lines()]
        self.assertEqual(len(rows), 2)
        self.assertIsNone(rows[0]["component"])
        self.assertEqual(rows[0]["fingerprint"], rows[1]["fingerprint"])
        self.assertNotEqual(rows[0]["why"], rows[1]["why"])

    def test_noop_and_fail_open_guards(self) -> None:
        finding = {
            "category": "package-misuse", "package": "@s/k", "title": "Oops", "severity": "P1",
        }
        # 1. FRICTION_JOURNAL=off
        self.assertEqual(
            friction.log_review_findings(
                [finding], label="l", tip="0123456789ab", main=str(self.repo),
                reviewer_name="r", store=self.store, env={"FRICTION_JOURNAL": "off"},
            ),
            0,
        )
        # 2. Hermetic test store under temp dir with FRICTION_JOURNAL unset -> 0
        xdg_state = self.tmp / "xdg-state"
        (xdg_state / "friction").mkdir(parents=True)
        self.assertEqual(
            friction.log_review_findings(
                [finding], label="l", tip="0123456789ab", main=str(self.repo),
                reviewer_name="r", store=self.store, env={"XDG_STATE_HOME": str(xdg_state)},
            ),
            0,
        )
        self.assertFalse((xdg_state / "friction" / "events.jsonl").exists())

        # 3. Non-temp store with missing mastack config and missing friction dir -> no-op without creating dirs
        empty_state = self.tmp / "empty-state"
        empty_cfg = self.tmp / "empty-cfg"
        with mock.patch("lanefather.events.temporary", return_value=False):
            self.assertEqual(
                friction.log_review_findings(
                    [finding], label="l", tip="0123456789ab", main=str(self.repo),
                    reviewer_name="r", store=self.store,
                    env={"XDG_STATE_HOME": str(empty_state), "MASTACK_CONFIG": str(empty_cfg)},
                ),
                0,
            )
            self.assertFalse(empty_state.exists())

            # Creating mastack friction.json enables default target write
            empty_cfg.mkdir(parents=True)
            (empty_cfg / "friction.json").write_text("{}\n")
            self.assertEqual(
                friction.log_review_findings(
                    [finding], label="l", tip="0123456789ab", main=str(self.repo),
                    reviewer_name="r", store=self.store,
                    env={"XDG_STATE_HOME": str(empty_state), "MASTACK_CONFIG": str(empty_cfg)},
                ),
                1,
            )
            self.assertTrue((empty_state / "friction" / "events.jsonl").is_file())

        # 4. Unwritable target path (pointing at an existing directory) -> fail-open silently
        dir_target = self.tmp / "is-a-directory"
        dir_target.mkdir()
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            self.assertEqual(
                friction.log_review_findings(
                    [finding], label="l", tip="0123456789ab", main=str(self.repo),
                    reviewer_name="r", store=self.store, env={"FRICTION_JOURNAL": str(dir_target)},
                ),
                0,
            )
        self.assertEqual(buf.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
