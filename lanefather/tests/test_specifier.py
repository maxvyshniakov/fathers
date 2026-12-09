"""Pre-lane Specifier gate tests: config, CLI flags, lifecycle, queue, surfaces, and stats."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any
import unittest

from support import FIXTURE_CONFIG, TWO_FINDINGS, LaneCase, run_in_process_streams

from lanefather import config, queue, specifier
from lanefather.errors import LaneError


class SpecifierConfigTests(unittest.TestCase):
    def test_default_is_required_and_optional_is_accepted(self) -> None:
        self.assertEqual(config.Config().specifier, "required")
        self.assertEqual(config.load(None).specifier, "required")
        self.assertEqual(config.parse({}).specifier, "required")
        self.assertEqual(config.parse({"lane": {"specifier": "optional"}}).specifier, "optional")
        self.assertEqual(config.parse({"lane": {"specifier": "required"}}).specifier, "required")

    def test_bad_config_values_are_refused(self) -> None:
        for bad in ("always", "", "yes", 1, True):
            with self.assertRaises(LaneError):
                config.parse({"lane": {"specifier": bad}})


class SpecifierGateTests(LaneCase):
    def set_specifier_mode(self, mode: str) -> None:
        self.assertIn('specifier = "optional"\n', FIXTURE_CONFIG)
        text = FIXTURE_CONFIG.replace('specifier = "optional"\n', f'specifier = "{mode}"\n', 1)
        self.commit(self.repo, {".lanefather.toml": text}, f"set specifier={mode}")

    def run_cli(self, *args: str, cwd: Any = None) -> tuple[int, str, str]:
        return run_in_process_streams(list(args), cwd or self.repo, self.env)

    def make_note(self, name: str = "spec-note.md", text: str = "# Specifier\nContract details.\n") -> Path:
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_optional_mode_allows_neither_flag_and_surfaces_undeclared(self) -> None:
        code, out, err = self.run_cli(
            "start", "opt-a", "--ticket", "12", "--claims", "lib/**", "--json",
        )
        self.assertEqual(code, 0, err)
        reply = json.loads(out)
        self.assertIsNone(reply["specifier"])
        self.assertNotIn("Specifier:", reply["brief"])

        rec = self.record("opt-a")
        self.assertNotIn("specifier", rec)
        self.assertEqual(specifier.view(rec), "undeclared")

        shown = json.loads(self.lane("show", "opt-a", "--json"))
        self.assertIsNone(shown["specifier"])
        self.assertIn("specifier: None", self.lane("show", "opt-a"))

        listed = json.loads(self.lane("list", "--json"))
        self.assertEqual(len(listed["lanes"]), 1)
        self.assertNotIn("specifier", listed["lanes"][0])

        snap = json.loads(self.lane("status", "--json", cwd=self.tmp))
        [lane_entry] = snap["projects"][0]["lanes"]
        self.assertEqual(lane_entry["specifier"], "undeclared")
        status_text = self.lane("status", cwd=self.tmp)
        self.assertIn("specifier undeclared", status_text)

    def test_required_mode_refuses_neither_flag_and_writes_nothing(self) -> None:
        self.set_specifier_mode("required")
        for extra in (("--ticket", "12"), ("--ticket", "none")):
            lane_id = f"req-{extra[1]}"
            code, out, err = self.run_cli("start", lane_id, *extra, "--claims", "lib/**", "--create")
            self.assertEqual(code, 2, out + err)
            self.assertIn(specifier.required_message(lane_id), err)
            self.assertIn("Usage:", err)
            self.assertFalse((self.state / f"{lane_id}.json").exists())
            self.assertFalse((self.state / f"{lane_id}.scratch").exists())
            branches = self.git(self.repo, "branch", "--list", f"lane/{lane_id}")
            self.assertEqual(branches, "")

    def test_unconfigured_project_defaults_to_required_gate(self) -> None:
        self.assertIn('specifier = "optional"\n', FIXTURE_CONFIG)
        text = FIXTURE_CONFIG.replace('specifier = "optional"\n', "", 1)
        self.commit(self.repo, {".lanefather.toml": text}, "unset specifier")
        code, out, err = self.run_cli("start", "def-refused", "--ticket", "12", "--claims", "lib/**", "--create")
        self.assertEqual(code, 2, out + err)
        self.assertIn(specifier.required_message("def-refused"), err)
        self.assertFalse((self.state / "def-refused.json").exists())
        self.assertFalse((self.state / "def-refused.scratch").exists())
        self.assertEqual(self.git(self.repo, "branch", "--list", "lane/def-refused"), "")

        code, out, err = self.run_cli(
            "start", "def-waived", "--ticket", "12", "--claims", "lib/**",
            "--no-specifier", "small mechanical tweak with no design risk",
        )
        self.assertEqual(code, 0, out + err)

        note = self.make_note("def-note.md")
        code, out, err = self.run_cli(
            "start", "def-noted", "--ticket", "13", "--claims", "bin/**",
            "--specifier", str(note),
        )
        self.assertEqual(code, 0, out + err)

    def test_force_reason_does_not_lift_required_gate(self) -> None:
        self.set_specifier_mode("required")
        code, _out, err = self.run_cli(
            "start", "forced", "--ticket", "12", "--claims", "lib/**",
            "--force-reason", "urgent hotfix",
        )
        self.assertEqual(code, 2)
        self.assertIn(specifier.required_message("forced"), err)
        self.assertFalse((self.state / "forced.json").exists())

    def test_waived_specifier_records_and_surfaces(self) -> None:
        self.set_specifier_mode("required")
        reason = "  single-module, no contract change  "
        code, out, err = self.run_cli(
            "start", "waived-a", "--ticket", "12", "--claims", "lib/**",
            "--review", "full", "--no-specifier", reason, "--json",
        )
        self.assertEqual(code, 0, err)
        reply = json.loads(out)
        self.assertEqual(reply["specifier"], {"status": "waived", "reason": "single-module, no contract change"})
        brief_lines = reply["brief"].splitlines()
        review_idx = next(i for i, line in enumerate(brief_lines) if line.startswith("Review:"))
        self.assertEqual(brief_lines[review_idx + 1], "Specifier: none (single-module, no contract change)")

        rec = self.record("waived-a")
        self.assertEqual(rec["specifier"], {"status": "waived", "reason": "single-module, no contract change"})

        shown = json.loads(self.lane("show", "waived-a", "--json"))
        self.assertEqual(shown["specifier"], rec["specifier"])
        self.assertIn("specifier:", self.lane("show", "waived-a"))

        listed = json.loads(self.lane("list", "--json"))
        self.assertEqual(listed["lanes"][0]["specifier"], rec["specifier"])

        snap = json.loads(self.lane("status", "--json", cwd=self.tmp))
        self.assertEqual(snap["projects"][0]["lanes"][0]["specifier"], "waived")
        self.assertNotIn("specifier undeclared", self.lane("status", cwd=self.tmp))

    def test_note_specifier_copies_to_scratch_with_sha256_and_stays_out_of_scope(self) -> None:
        self.set_specifier_mode("required")
        body = "# Specifier note\n- Boundary: keep review blind\n"
        note = self.make_note("note.md", body)
        expected_bytes = body.encode("utf-8")
        expected_sha = hashlib.sha256(expected_bytes).hexdigest()

        code, out, err = self.run_cli(
            "start", "noted-a", "--ticket", "12", "--claims", "lib/**",
            "--review", "full", "--specifier", str(note), "--json",
        )
        self.assertEqual(code, 0, err)
        reply = json.loads(out)
        copied = Path(self.state / "noted-a.scratch" / "specifier.md")
        self.assertTrue(copied.is_file())
        self.assertEqual(copied.read_bytes(), expected_bytes)

        expected_obj = {
            "status": "note",
            "path": str(copied),
            "source": os.path.realpath(note),
            "sha256": expected_sha,
            "bytes": len(expected_bytes),
        }
        self.assertEqual(reply["specifier"], expected_obj)
        self.assertEqual(self.record("noted-a")["specifier"], expected_obj)

        brief_lines = reply["brief"].splitlines()
        review_idx = next(i for i, line in enumerate(brief_lines) if line.startswith("Review:"))
        self.assertEqual(brief_lines[review_idx + 1], f"Specifier: {copied} (read before the first edit)")

        # Never added to scope (review stays blind).
        scoped = json.loads(self.lane("scope", "noted-a", "--json"))
        self.assertFalse(any(item.get("kind") == "spec" for item in scoped["scope"]))

        snap = json.loads(self.lane("status", "--json", cwd=self.tmp))
        self.assertEqual(snap["projects"][0]["lanes"][0]["specifier"], "note")
        self.assertNotIn("specifier undeclared", self.lane("status", cwd=self.tmp))

    def test_invalid_flag_combinations_and_files_exit_2_without_writing(self) -> None:
        note = self.make_note("ok.md", "valid note content\n")

        # Both flags mutually exclusive.
        code, _out, err = self.run_cli(
            "start", "bad-both", "--ticket", "12", "--claims", "lib/**",
            "--specifier", str(note), "--no-specifier", "single-module, no contract change",
        )
        self.assertEqual(code, 2)
        self.assertIn("mutually exclusive", err)
        self.assertFalse((self.state / "bad-both.json").exists())

        # Short waiver reason (< 10 chars after strip).
        for short in ("too short", "   tiny   ", ""):
            code, _out, err = self.run_cli(
                "start", "bad-short", "--ticket", "12", "--claims", "lib/**",
                "--no-specifier", short,
            )
            self.assertEqual(code, 2)
            self.assertIn("at least 10", err)
            self.assertFalse((self.state / "bad-short.json").exists())

        # Missing file.
        code, _out, err = self.run_cli(
            "start", "bad-missing", "--ticket", "12", "--claims", "lib/**",
            "--specifier", str(self.tmp / "does-not-exist.md"),
        )
        self.assertEqual(code, 2)
        self.assertFalse((self.state / "bad-missing.json").exists())

        # Directory instead of regular file.
        code, _out, err = self.run_cli(
            "start", "bad-dir", "--ticket", "12", "--claims", "lib/**",
            "--specifier", str(self.tmp),
        )
        self.assertEqual(code, 2)
        self.assertIn("regular file", err)
        self.assertFalse((self.state / "bad-dir.json").exists())

        # Empty / whitespace-only file.
        empty = self.make_note("empty.md", "   \n\t\n")
        code, _out, err = self.run_cli(
            "start", "bad-empty", "--ticket", "12", "--claims", "lib/**",
            "--specifier", str(empty),
        )
        self.assertEqual(code, 2)
        self.assertIn("empty", err)
        self.assertFalse((self.state / "bad-empty.json").exists())

        # Non-UTF-8 binary file.
        binary = self.tmp / "binary.bin"
        binary.write_bytes(b"\xff\xfe\x00\x80invalid")
        code, _out, err = self.run_cli(
            "start", "bad-utf8", "--ticket", "12", "--claims", "lib/**",
            "--specifier", str(binary),
        )
        self.assertEqual(code, 2)
        self.assertIn("UTF-8", err)
        self.assertFalse((self.state / "bad-utf8.json").exists())

        # Oversize (> 32 KiB).
        oversize = self.tmp / "big.md"
        oversize.write_bytes(b"a" * (specifier.MAX_BYTES + 1))
        code, _out, err = self.run_cli(
            "start", "bad-big", "--ticket", "12", "--claims", "lib/**",
            "--specifier", str(oversize),
        )
        self.assertEqual(code, 2)
        self.assertIn("32 KiB", err)
        self.assertFalse((self.state / "bad-big.json").exists())

        # Exact 32 KiB boundary succeeds.
        exact = self.tmp / "exact.md"
        exact.write_bytes(b"a" * specifier.MAX_BYTES)
        code, _out, err = self.run_cli(
            "start", "ok-exact", "--ticket", "12", "--claims", "lib/**",
            "--specifier", str(exact),
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(self.record("ok-exact")["specifier"]["bytes"], specifier.MAX_BYTES)

    def test_fix_of_and_review_fix_lane_are_exempt_under_required(self) -> None:
        self.set_specifier_mode("required")
        # Land a parent lane with a waived specifier and a review finding.
        self.review_text.write_text(TWO_FINDINGS)
        code, out, err = self.run_cli(
            "start", "parent", "--ticket", "404", "--claims", "lib/**", "--create",
            "--no-specifier", "single-module, no contract change", "--json",
        )
        self.assertEqual(code, 0, err)
        wt_path = json.loads(out)["worktree"]
        self.commit(wt_path, {"lib/a.txt": "hello\n"})
        self.lane("check", "parent")
        self.lane("land", "parent", "--keep", "--force-reason", "test")
        self.lane("review", "parent")

        # 1. --fix-of without specifier flags succeeds and is exempt.
        code, out, err = self.run_cli(
            "start", "batch-fix", "--ticket", "404", "--claims", "lib/**",
            "--fix-of", "parent", "--json",
        )
        self.assertEqual(code, 0, err)
        self.assertIsNone(json.loads(out)["specifier"])
        self.assertEqual(specifier.view(self.record("batch-fix")), "exempt")

        # 2. --fix-of WITH a specifier flag is accepted.
        note = self.make_note("fix-note.md", "# Fix plan\n")
        code, out, err = self.run_cli(
            "start", "batch-fix-noted", "--ticket", "404", "--claims", "docs/**",
            "--fix-of", "parent", "--specifier", str(note), "--json",
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["specifier"]["status"], "note")
        self.assertEqual(specifier.view(self.record("batch-fix-noted")), "note")

        # 3. review --fix-lane succeeds under required mode and is exempt.
        self.lane("drop", "batch-fix")
        self.lane("review", "parent", "--fix-lane")
        fix_rec = self.record("parent-review-fixes")
        self.assertEqual(specifier.view(fix_rec), "exempt")

        snap = json.loads(self.lane("status", "--json", cwd=self.tmp))
        by_id = {lane["id"]: lane for lane in snap["projects"][0]["lanes"]}
        self.assertEqual(by_id["parent-review-fixes"]["specifier"], "exempt")
        self.assertNotIn("specifier undeclared", self.lane("status", cwd=self.tmp))

    def test_activation_keeps_or_adds_and_refuses_differing_specifier(self) -> None:
        self.set_specifier_mode("required")
        note1 = self.make_note("n1.md", "specifier one\n")
        note2 = self.make_note("n2.md", "specifier two\n")

        # Planned with --specifier, activated with no flag -> succeeds without re-asking.
        self.lane("start", "plan-note", "--ticket", "12", "--claims", "lib/**", "--specifier", str(note1))
        # Conflicting --specifier or --no-specifier on activation -> refused (exit 2).
        code, _out, err = self.run_cli("start", "plan-note", "--create", "--specifier", str(note2))
        self.assertEqual(code, 2)
        self.assertIn("differs", err)
        self.assertEqual(self.record("plan-note")["status"], "planned")

        code, _out, err = self.run_cli(
            "start", "plan-note", "--create", "--no-specifier", "single-module, no contract change",
        )
        self.assertEqual(code, 2)
        self.assertIn("differs", err)
        self.assertEqual(self.record("plan-note")["status"], "planned")

        # Same note on activation -> OK.
        code, out, err = self.run_cli("start", "plan-note", "--create", "--json")
        self.assertEqual(code, 0, err)
        reply = json.loads(out)
        self.assertTrue(reply["activated"])
        self.assertEqual(reply["specifier"]["status"], "note")

        # Planned under optional without specifier, then activated under required WITH --specifier -> added.
        self.set_specifier_mode("optional")
        self.lane("start", "plan-add", "--ticket", "13", "--claims", "docs/**")
        self.assertNotIn("specifier", self.record("plan-add"))
        self.set_specifier_mode("required")
        code, out, err = self.run_cli("start", "plan-add", "--create", "--specifier", str(note2), "--json")
        self.assertEqual(code, 0, err)
        reply = json.loads(out)
        self.assertEqual(reply["specifier"]["status"], "note")
        self.assertTrue((self.state / "plan-add.scratch" / "specifier.md").is_file())
        self.assertIn("Specifier:", reply["brief"])

    def test_unpark_carries_specifier_unchanged(self) -> None:
        self.set_specifier_mode("required")
        note = self.make_note("park-note.md", "parked lane specifier\n")
        code, out, err = self.run_cli(
            "start", "parked-a", "--ticket", "12", "--claims", "lib/**",
            "--specifier", str(note), "--create", "--json",
        )
        self.assertEqual(code, 0, err)
        reply = json.loads(out)
        original_spec = reply["specifier"]
        self.commit(reply["worktree"], {"lib/p.txt": "wip\n"})
        self.lane("park", "parked-a", "--reason", "waiting on upstream")
        self.lane("unpark", "parked-a")
        self.assertEqual(self.record("parked-a")["specifier"], original_spec)

    def test_next_start_supports_queue_specifier_and_no_specifier(self) -> None:
        self.set_specifier_mode("required")
        note = self.make_note("q-note.md", "queued specifier note\n")
        qfile = self.tmp / "queue.toml"
        self.env["LANEFATHER_QUEUE"] = str(qfile)

        # 1. Queue entry without specifier/no_specifier refused under required.
        qfile.write_text(
            '[[lane]]\nid = "q-missing"\nticket = 21\nclaims = ["lib/**"]\n',
            encoding="utf-8",
        )
        code, _out, err = self.run_cli("next", "--start")
        self.assertEqual(code, 2)
        self.assertIn(specifier.required_message("q-missing"), err)
        self.assertFalse((self.state / "q-missing.json").exists())

        # 2. Queue entry with specifier = "path".
        qfile.write_text(
            f'[[lane]]\nid = "q-note"\nticket = 22\nclaims = ["lib/**"]\nspecifier = "{note}"\n',
            encoding="utf-8",
        )
        self.lane("next", "--start")
        self.assertEqual(self.record("q-note")["specifier"]["status"], "note")
        self.assertTrue((self.state / "q-note.scratch" / "specifier.md").is_file())

        # 3. Queue entry with no_specifier = "reason".
        qfile.write_text(
            '[[lane]]\nid = "q-waived"\nticket = 23\nclaims = ["docs/**"]\n'
            'no_specifier = "docs-only update, no contract change"\n',
            encoding="utf-8",
        )
        self.lane("next", "--start")
        self.assertEqual(
            self.record("q-waived")["specifier"],
            {"status": "waived", "reason": "docs-only update, no contract change"},
        )

        # 4. Queue entry with both is rejected by parse_queue.
        with self.assertRaises(LaneError):
            queue.parse_queue(
                '[[lane]]\nid = "q-both"\nticket = 24\nclaims = ["a/**"]\n'
                f'specifier = "{note}"\nno_specifier = "single-module, no contract change"\n',
                qfile,
            )

    def test_stats_specifier_block_and_text_line(self) -> None:
        note = self.make_note("stats-note.md", "stats specifier note\n")
        # Lane 1: noted, landed, reviewed with 2 findings (1 P1, 1 P2), plus a fix lane.
        self.review_text.write_text(TWO_FINDINGS)
        code, out, err = self.run_cli(
            "start", "s-note", "--ticket", "101", "--claims", "lib/**",
            "--specifier", str(note), "--create", "--json",
        )
        self.assertEqual(code, 0, err)
        w1 = json.loads(out)["worktree"]
        self.commit(w1, {"lib/s1.txt": "one\n"})
        self.lane("check", "s-note")
        self.lane("land", "s-note", "--keep", "--force-reason", "test")
        self.lane("review", "s-note")
        self.lane("review", "s-note", "--fix-lane")

        # Lane 2: undeclared (optional mode).
        self.lane("start", "s-undec", "--ticket", "102", "--claims", "docs/**")

        # Lanes 3..8: 6 distinct waive reasons (plus 1 repeat) to test top-5 ranking.
        reasons = [
            "reason alpha shared waiver",
            "reason alpha shared waiver",
            "reason bravo distinct waiver",
            "reason charlie distinct waiver",
            "reason delta distinct waiver",
            "reason echo distinct waiver",
            "reason foxtrot distinct waiver",
        ]
        for idx, reason in enumerate(reasons, 1):
            self.lane(
                "start", f"s-waive-{idx}", "--ticket", str(200 + idx), "--claims", f"area{idx}/**",
                "--no-specifier", reason,
                "--force-reason", "testing stats cap",
            )

        report = json.loads(self.lane("stats", "--days", "7", "--json"))
        self.assertIn("specifier", report)
        self.assertIn("health", report)
        self.assertEqual(set(report["health"]), {
            "ok", "promoted_lanes", "promoted_without_finished_review",
            "promoted_without_finished_review_share", "unreadable_review_answers", "backfilled_lanes", "warnings",
        })

        spec = report["specifier"]
        self.assertEqual(spec["lanes"], 10)
        self.assertEqual(spec["note"], 1)
        self.assertEqual(spec["waived"], 7)
        self.assertEqual(spec["undeclared"], 1)
        self.assertEqual(spec["exempt_fix"], 1)
        self.assertAlmostEqual(spec["specified_share"], round(1 / 9, 3))

        note_group = spec["groups"]["note"]
        self.assertEqual(note_group["reviewed"], 1)
        self.assertEqual(note_group["p1"], 1)
        self.assertEqual(note_group["p2"], 1)
        self.assertEqual(note_group["blocking_per_reviewed_lane"], 2.0)
        self.assertEqual(note_group["landed"], 1)
        self.assertEqual(note_group["fix_rounds"], 1)

        self.assertEqual(spec["groups"]["exempt"]["reviewed"], 0)
        self.assertIsNone(spec["groups"]["exempt"]["blocking_per_reviewed_lane"])

        self.assertEqual(len(spec["waive_reasons"]), 5)
        self.assertEqual(spec["waive_reasons"][0], {"reason": "reason alpha shared waiver", "count": 2})

        text = self.lane("stats", "--days", "7")
        spec_lines = [line for line in text.splitlines() if line.startswith("Specifier:")]
        self.assertEqual(len(spec_lines), 1)
        self.assertIn("1 note", spec_lines[0])
        self.assertIn("7 waived", spec_lines[0])
        self.assertIn("1 undeclared", spec_lines[0])
        self.assertIn("1 exempt fix", spec_lines[0])

    def test_specifier_session_stored_verbatim_omitted_when_unset_and_validated(self) -> None:
        note = self.make_note("sess-note.md", "# Specifier note\n")
        # 1. Omitting --specifier-session keeps legacy 5-key shape.
        code, out, err = self.run_cli(
            "start", "sess-legacy", "--ticket", "301", "--claims", "lib/legacy.txt",
            "--specifier", str(note), "--json",
        )
        self.assertEqual(code, 0, err)
        legacy_spec = self.record("sess-legacy")["specifier"]
        self.assertEqual(set(legacy_spec.keys()), {"status", "path", "source", "sha256", "bytes"})
        self.assertEqual(json.loads(out)["specifier"], legacy_spec)

        # 2. Bare UUID session id (with surrounding whitespace trimmed).
        bare_id = "1ee4584d-583d-4e1f-8fcb-e31fdb4a17da"
        code, out, err = self.run_cli(
            "start", "sess-bare", "--ticket", "302", "--claims", "lib/bare.txt",
            "--specifier", str(note), "--specifier-session", f"  {bare_id}  ", "--json",
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(self.record("sess-bare")["specifier"]["session"], bare_id)
        self.assertEqual(json.loads(out)["specifier"]["session"], bare_id)

        # 3. t3-thread://v2/... URI stored verbatim and preserved across unpark.
        uri = "t3-thread://v2/ws-abc/1ee4584d-583d-4e1f-8fcb-e31fdb4a17da"
        code, out, err = self.run_cli(
            "start", "sess-uri", "--ticket", "303", "--claims", "lib/uri.txt",
            "--specifier", str(note), "--specifier-session", uri, "--create", "--json",
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(self.record("sess-uri")["specifier"]["session"], uri)
        self.commit(json.loads(out)["worktree"], {"lib/uri.txt": "wip\n"})
        self.lane("park", "sess-uri", "--reason", "pause")
        self.lane("unpark", "sess-uri")
        self.assertEqual(self.record("sess-uri")["specifier"]["session"], uri)

        # 4. Invalid values & combinations exit 2 without writing state.
        for bad_id, extra in (
            ("bad-empty", ["--specifier", str(note), "--specifier-session", "   "]),
            ("bad-space", ["--specifier", str(note), "--specifier-session", "a b"]),
            ("bad-ctrl", ["--specifier", str(note), "--specifier-session", "abc\x07def"]),
            ("bad-no-spec", ["--specifier-session", bare_id]),
            ("bad-waive", ["--no-specifier", "single-module, no contract change", "--specifier-session", bare_id]),
        ):
            with self.subTest(bad_id):
                code, _out, _err = self.run_cli(
                    "start", bad_id, "--ticket", "304", "--claims", f"lib/{bad_id}.txt", *extra,
                )
                self.assertEqual(code, 2)
                self.assertFalse((self.state / f"{bad_id}.json").exists())

        # 5. Activating a planned lane with --specifier-session attaches when absent, refuses conflict.
        code, _out, err = self.run_cli(
            "start", "sess-legacy", "--create", "--specifier-session", bare_id, "--json",
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(self.record("sess-legacy")["specifier"]["session"], bare_id)

        code, _out, err = self.run_cli(
            "start", "sess-bare", "--create", "--specifier-session", "other-session-id",
        )
        self.assertEqual(code, 2)
        self.assertIn("differs", err)

        # 6. queue.toml specifier_session works with next --start (drop one lane to stay under cap=3).
        self.lane("drop", "sess-bare")
        qfile = self.tmp / "queue-sess.toml"
        self.env["LANEFATHER_QUEUE"] = str(qfile)
        qfile.write_text(
            f'[[lane]]\nid = "q-sess"\nticket = 305\nclaims = ["docs/qsess.md"]\n'
            f'specifier = "{note}"\nspecifier_session = "{uri}"\n',
            encoding="utf-8",
        )
        self.lane("next", "--start")
        self.assertEqual(self.record("q-sess")["specifier"]["session"], uri)

        # 7. parse_queue rejects blank, whitespace-containing, or control-char specifier_session with file/entry context.
        from lanefather import queue
        from lanefather.errors import LaneError

        for bad_session in ("", "   ", "a b", "abc\x07def"):
            with self.subTest(bad_session=bad_session):
                bad_toml = (
                    '[[lane]]\nid = "a"\nticket = 1\nclaims = ["lib/**"]\n'
                    f'specifier = "n.md"\nspecifier_session = {json.dumps(bad_session)}\n'
                )
                with self.assertRaises(LaneError) as raised:
                    queue.parse_queue(bad_toml, Path("queue.toml"))
                self.assertIn("queue.toml entry 1 (a):", str(raised.exception))
                self.assertIn("specifier_session: must be a non-empty session id or URI without whitespace", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
