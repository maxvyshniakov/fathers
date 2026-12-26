"""Incremental rollup, deleted-transcript survival, event schema, lane attribution, pricing, and report tests."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "common"))
import eventcheck  # pyright: ignore[reportMissingImports]

from tokenfather.attribution import LaneIndex, load_lanes
from tokenfather.pricing import load_pricing
from tokenfather.report import build_report, format_report
from tokenfather.store import RollupStore


class RollupAndReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="tokenfather-rollup-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.state = self.tmp / "state" / "tokenfather"
        self.events = self.tmp / "state" / "events.jsonl"
        self.lanes_dir = self.tmp / "lanes"
        self.lanes_dir.mkdir(parents=True)

    def _seed_all_three_providers(self) -> tuple[Path, Path, Path]:
        # 1. Claude Code main + subagent
        cc_dir = self.home / ".claude" / "projects" / "-Users-test-fathers"
        cc_sub_dir = cc_dir / "cc-sess-1" / "subagents"
        cc_sub_dir.mkdir(parents=True)
        cc_sub = cc_sub_dir / "agent-impl1.jsonl"
        (cc_sub_dir / "agent-impl1.meta.json").write_text(json.dumps({"agentType": "implementer"}))
        cc_sub.write_text(json.dumps({
            "type": "assistant", "sessionId": "cc-sess-1", "cwd": "/Users/test/fathers",
            "timestamp": "2026-11-16T10:00:00.000Z", "effort": "medium",
            "message": {
                "id": "msg_cc_1", "model": "claude-opus-5-5",
                "usage": {
                    "input_tokens": 100, "output_tokens": 1_000,
                    "cache_read_input_tokens": 200_000, "cache_creation_input_tokens": 40_000,
                    "cache_creation": {"ephemeral_5m_input_tokens": 40_000, "ephemeral_1h_input_tokens": 0},
                },
                "content": [{"type": "tool_use", "name": "Edit", "input": {}}],
            },
        }) + "\n")

        # 2. Codex rollout (matched via worktree fallback!)
        wt_path = self.tmp / "worktrees" / "lane-alpha"
        wt_path.mkdir(parents=True)
        cx_dir = self.home / ".codex" / "sessions" / "2026" / "11" / "16"
        cx_dir.mkdir(parents=True)
        cx_file = cx_dir / "rollout-2026-11-16T11-00-00-cx1.jsonl"
        cx_file.write_text("\n".join([
            json.dumps({"timestamp": "2026-11-16T11:00:00.000Z", "type": "session_meta",
                        "payload": {"session_id": "cx-sess-1", "cwd": str(wt_path)}}),
            json.dumps({"timestamp": "2026-11-16T11:00:01.000Z", "type": "turn_context",
                        "payload": {"model": "gpt-6.1-sol", "effort": "xhigh"}}),
            json.dumps({"timestamp": "2026-11-16T11:00:05.000Z", "type": "token_usage_record",
                        "payload": {"response_id": "resp_cx_1",
                                    "usage": {"input_tokens": 30_000, "cached_input_tokens": 20_000,
                                              "cache_write_input_tokens": 0, "output_tokens": 500}}}),
        ]) + "\n")

        # 3. Antigravity transcript (matched via fathers#200 agent metadata!)
        ag_dir = (self.home / ".t3" / "userdata" / "providers" / "antigravity" / "hash1"
                  / "antigravity-acp" / "brain" / "ag-conv-1" / ".system_generated" / "logs")
        ag_dir.mkdir(parents=True)
        ag_file = ag_dir / "transcript.jsonl"
        ag_file.write_text(json.dumps({
            "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
            "created_at": "2026-11-16T12:00:00Z", "model": "gemini-4-neon-medium",
            "input_tokens": 10_000, "cache_read_tokens": 50_000, "output_tokens": 800,
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "\"pytest\""}}],
        }) + "\n")

        # Lane records: lane-beta has explicit fathers#200 agents; lane-alpha relies on worktree fallback.
        (self.lanes_dir / "beta.json").write_text(json.dumps({
            "id": "beta", "status": "landed", "common_dir": "/Users/test/fathers/.git", "worktree": None,
            "agents": [
                {"kind": "claude-code", "session_id": "cc-sess-1", "subagent_id": "agent-impl1",
                 "transcript_path": str(cc_sub)},
                {"kind": "antigravity", "session_id": "ag-conv-1", "transcript_path": str(ag_file)},
            ],
        }))
        (self.lanes_dir / "alpha.json").write_text(json.dumps({
            "id": "alpha", "status": "active", "common_dir": "/Users/test/fathers/.git", "worktree": str(wt_path),
            "agents": [],
        }))
        return cc_sub, cx_file, ag_file

    def test_incremental_collect_survives_deleted_transcripts_and_attributes_all_three_providers(self) -> None:
        cc_sub, cx_file, ag_file = self._seed_all_three_providers()
        store = RollupStore(self.state, events_log=self.events)

        first = store.collect(home=self.home, lane_dirs=[self.lanes_dir])
        self.assertEqual(3, first.files_scanned)
        self.assertEqual(3, first.files_updated)
        self.assertEqual(3, first.new_requests)
        self.assertEqual({"claude-code": 1, "codex": 1, "antigravity": 1}, first.by_provider)

        # Shared fathers event log validates in strict mode.
        problems: list[str] = eventcheck.validate_file(str(self.events), strict=True)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        self.assertEqual([], problems)

        # Second collect with no new lines reads nothing.
        second = store.collect(home=self.home, lane_dirs=[self.lanes_dir])
        self.assertEqual(0, second.files_updated)
        self.assertEqual(0, second.new_requests)

        # Append one new line to Antigravity transcript: only that 1 file and 1 request are read.
        with open(ag_file, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                "created_at": "2026-11-16T12:01:00Z", "model": "gemini-4-neon-medium",
                "input_tokens": 2_000, "cache_read_tokens": 60_000, "output_tokens": 400,
                "tool_calls": [],
            }) + "\n")
        third = store.collect(home=self.home, lane_dirs=[self.lanes_dir])
        self.assertEqual(1, third.files_updated)
        self.assertEqual(1, third.new_requests)

        # Delete ALL source transcripts: rollup and report still survive intact!
        cc_sub.unlink()
        cx_file.unlink()
        ag_file.unlink()

        lane_index = LaneIndex(load_lanes([self.lanes_dir]))
        records = store.read_records(since="2026-11-16T00:00Z", until="2026-11-17T00:00Z", lane_index=lane_index)
        self.assertEqual(4, len(records))

        pricing = load_pricing(self.tmp / "nonexistent-models.toml")
        self.assertEqual("built-in", pricing.source)
        rep = build_report(records, pricing, lane_index=lane_index)

        self.assertEqual(4, rep["totals"]["requests"])
        self.assertEqual(["antigravity", "claude-code", "codex"], sorted(rep["by_provider"]))
        # Lane beta attributed via fathers#200 agent metadata (Claude Code subagent + 2 Antigravity turns).
        self.assertEqual(3, rep["by_lane"]["beta"]["requests"])
        self.assertEqual(["antigravity", "claude-code"], rep["by_lane"]["beta"]["providers"])
        # Lane alpha attributed via worktree-cwd fallback (Codex).
        self.assertEqual(1, rep["by_lane"]["alpha"]["requests"])
        self.assertEqual(["codex"], rep["by_lane"]["alpha"]["providers"])
        # Landed lane average includes beta (landed) and excludes alpha (active).
        self.assertEqual(1, rep["per_landed_lane"]["count"])
        self.assertEqual(3.0, rep["per_landed_lane"]["avg_turns"])

        text = format_report(rep)
        self.assertIn("antigravity:", text)
        self.assertIn("claude-code:", text)
        self.assertIn("codex:", text)
        self.assertIn("Health: unattributed 0.0% WU (0/4 reqs)", text)
        self.assertEqual(0, rep["health"]["unattributed_requests"])
        self.assertEqual(0.0, rep["health"]["unattributed_wu_pct"])
        self.assertEqual(
            ["claude-opus-5-5", "gemini-4-neon-medium", "gpt-6.1-sol"],
            rep["health"]["default_priced_models"],
        )
        self.assertFalse(rep["health"]["ok"])
        self.assertTrue(any("built-in" in w for w in rep["health"]["warnings"]))

    def test_pricing_loads_models_toml_weights_and_tiers(self) -> None:
        models_toml = self.tmp / "models.toml"
        models_toml.write_text(
            '[models.opus]\nid = "claude-opus-5-5"\ntier = "strong"\n'
            '[models.sonnet]\nid = "claude-sonnet-5-5"\ntier = "routine"\n'
            '[models.g]\nid = "gemini-4-neon"\ntier = "strong"\n'
            '[pricing.default]\ninput = 1.0\noutput = 5.0\ncache_read = 0.1\n'
            'cache_write_short = 1.25\ncache_write_long = 2.0\n'
            '[pricing."gemini-4-neon-flash"]\ninput = 0.25\noutput = 1.0\ntier_multiplier = 0.25\n'
            '[pricing."gemini-4-standalone"]\ninput = 0.5\noutput = 2.0\n'
        )
        pricing = load_pricing(models_toml)
        self.assertEqual(str(models_toml), pricing.source)
        self.assertEqual(1.0, pricing.for_model("claude-opus-5-5").tier_multiplier)
        self.assertEqual(0.2, pricing.for_model("claude-sonnet-5-5").tier_multiplier)
        # Longest prefix wins over shorter prefix; short alias "g" does not prefix-match unrelated "gpt-6".
        self.assertEqual(0.25, pricing.for_model("gemini-4-neon-flash-medium").tier_multiplier)
        self.assertEqual(1.0, pricing.for_model("gpt-6-astra").input)
        # Standalone [pricing.<model>] entry loads even without [models.<alias>].
        self.assertEqual(0.5, pricing.for_model("gemini-4-standalone-high").input)
        self.assertFalse(pricing.uses_default("claude-opus-5-5"))
        self.assertFalse(pricing.uses_default("gemini-4-neon-flash-medium"))
        self.assertFalse(pricing.uses_default("gemini-4-standalone-high"))
        self.assertTrue(pricing.uses_default("gpt-6-astra"))
        self.assertTrue(pricing.uses_default(""))

    def test_report_health_surfaces_unattributed_wu_unknown_cache_misses_and_default_priced_models(self) -> None:
        from tokenfather.schema import RequestRecord

        models_toml = self.tmp / "models.toml"
        models_toml.write_text(
            '[models.fable]\nid = "claude-fable-5-2"\ntier = "frontier"\n'
            '[pricing.default]\ninput = 1.0\noutput = 5.0\ncache_read = 0.1\n'
            'cache_write_short = 1.25\ncache_write_long = 2.0\n',
            encoding="utf-8",
        )
        pricing = load_pricing(models_toml)
        recs = [
            RequestRecord(
                provider="claude-code", request_id="r1", time="2026-11-28T10:00:00Z", day="2026-11-28",
                host="h", project="/repo/a", session_id="s1", agent_id="a1", agent_role="main",
                agent_type="main", transcript_path="", model="claude-fable-5-2", effort="high",
                input_tokens=100, output_tokens=20, cache_read_tokens=0, cache_write_tokens=0,
                lane_id="lane-1", lane_project="a", cache_miss=True, cache_miss_reason="ttl_expired",
            ),
            RequestRecord(
                provider="antigravity", request_id="r2", time="2026-11-28T10:05:00Z", day="2026-11-28",
                host="h", project="/repo/a", session_id="s2", agent_id="a2", agent_role="main",
                agent_type="main", transcript_path="", model="gemini-4-unlisted", effort="medium",
                input_tokens=400, output_tokens=80, cache_read_tokens=0, cache_write_tokens=0,
                lane_id="", lane_project="", cache_miss=True, cache_miss_reason="unknown",
            ),
            RequestRecord(
                provider="antigravity", request_id="r3", time="2026-11-28T10:06:00Z", day="2026-11-28",
                host="h", project="/repo/a", session_id="s2", agent_id="a2", agent_role="main",
                agent_type="main", transcript_path="", model="gemini-4-unlisted", effort="medium",
                input_tokens=400, output_tokens=80, cache_read_tokens=0, cache_write_tokens=0,
                lane_id="", lane_project="", cache_miss=True, cache_miss_reason="",
            ),
        ]
        rep = build_report(recs, pricing)
        health = rep["health"]
        # r1 = 200 WU (attributed), r2 = 800 WU (unattributed), r3 = 800 WU (unattributed) -> 1600/1800 = 88.89%
        self.assertFalse(health["ok"])
        self.assertEqual(2, health["unattributed_requests"])
        self.assertEqual(88.89, health["unattributed_wu_pct"])
        self.assertEqual(2, health["unknown_cache_misses"])
        self.assertEqual(66.67, health["unknown_cache_miss_pct"])
        self.assertEqual(["gemini-4-unlisted"], health["default_priced_models"])
        self.assertEqual(2, health["default_priced_requests"])
        self.assertEqual(3, len(health["warnings"]))
        rendered = format_report(rep)
        self.assertIn(
            "Health: unattributed 88.89% WU (2/3 reqs), unknown cache misses 2/3 (66.67%), "
            "default-priced models: gemini-4-unlisted",
            rendered,
        )
        self.assertIn("warning: 1 model(s) fell back to [pricing.default]: gemini-4-unlisted", rendered)

    def test_pricing_falls_back_to_model_family_across_version_bumps(self) -> None:
        models_toml = self.tmp / "models-family.toml"
        models_toml.write_text(
            '[models.opus]\nid = "claude-opus-5-6"\n[models.sonnet]\nid = "claude-sonnet-5-6"\n'
            '[models.flash]\nid = "gemini-3.8-flash"\n'
            '[pricing.default]\ntier_multiplier = 1.0\n[pricing.opus]\ntier_multiplier = 0.9\n'
            '[pricing.sonnet]\ntier_multiplier = 0.2\n[pricing.flash]\ntier_multiplier = 0.1\n'
            '[pricing.fable]\ntier_multiplier = 0.7\n[pricing."claude-opus-4"]\ntier_multiplier = 0.4\n',
            encoding="utf-8",
        )
        pricing = load_pricing(models_toml)
        for model, expected in (
            ("claude-opus-5-5", 0.9),
            ("claude-opus-5-5-high", 0.9),
            ("Claude-Sonnet-5-5", 0.2),
            ("claude-fable-5-1", 0.7),  # [pricing.fable] without a [models] entry
            ("gemini-3.7-flash-low", 0.1),
            ("claude-opus-4-1", 0.4),  # an ID prefix is more specific than the family
        ):
            with self.subTest(model=model):
                self.assertFalse(pricing.uses_default(model))
                self.assertEqual(expected, pricing.for_model(model).tier_multiplier)
        # Unknown families, another vendor's family name and part of a word stay on [pricing.default].
        for model in ("gpt-6-luna", "gpt-6-flash", "claude-opusculum-1", "opusx", "", "<synthetic>"):
            with self.subTest(model=model):
                self.assertTrue(pricing.uses_default(model))

    def test_load_pricing_ignores_non_string_id_and_tier(self) -> None:
        models_toml = self.tmp / "models-non-str.toml"
        models_toml.write_text(
            '[models.bad_id]\nid = 123\ntier = true\n'
            '[models.list_id]\nid = ["claude-opus-5-5"]\ntier = 456\n'
            '[pricing."123"]\ninput = 9.0\ntier = ["routine"]\n'
            '[pricing.standalone_bad_tier]\ninput = 0.5\ntier = 789\n',
            encoding="utf-8",
        )
        pricing = load_pricing(models_toml)
        # Non-string id falls back to alias and does not match [pricing."123"] or pollute aliases.
        self.assertNotIn("bad_id", pricing.aliases)
        self.assertEqual(1.0, pricing.for_model("bad_id").input)
        self.assertEqual(1.0, pricing.for_model("bad_id").tier_multiplier)
        self.assertNotIn("['claude-opus-5-5']", pricing.by_model)
        self.assertNotIn("list_id", pricing.aliases)
        self.assertEqual(1.0, pricing.for_model("list_id").tier_multiplier)
        # Standalone pricing entry ignores non-string tier.
        self.assertEqual(0.5, pricing.for_model("standalone_bad_tier").input)
        self.assertEqual(1.0, pricing.for_model("standalone_bad_tier").tier_multiplier)
        self.assertEqual(9.0, pricing.for_model("123").input)
        self.assertEqual(1.0, pricing.for_model("123").tier_multiplier)

    def test_report_excludes_zero_token_synthetic_quota_rows_from_default_priced_models(self) -> None:
        from tokenfather.schema import RequestRecord

        models_toml = self.tmp / "models-synth.toml"
        models_toml.write_text(
            '[models.opus]\nid = "claude-opus-5-5"\ntier = "strong"\n'
            '[pricing.default]\ninput = 1.0\noutput = 5.0\ncache_read = 0.1\n'
            'cache_write_short = 1.25\ncache_write_long = 2.0\n',
            encoding="utf-8",
        )
        pricing = load_pricing(models_toml)
        recs = [
            RequestRecord(
                provider="claude-code", request_id="r1", time="2026-12-07T01:00:00Z", day="2026-12-07",
                host="h", project="/repo/fathers", session_id="s1", agent_id="a1", agent_role="main",
                agent_type="main", transcript_path="", model="claude-opus-5-5", effort="high",
                input_tokens=1_000, output_tokens=200, cache_read_tokens=0, cache_write_tokens=0,
                lane_id="lane-1", lane_project="fathers",
            ),
            RequestRecord(
                provider="claude-code", request_id="r-quota-1", time="2026-12-07T01:05:00Z", day="2026-12-07",
                host="h", project="/repo/fathers", session_id="s1", agent_id="a1", agent_role="main",
                agent_type="main", transcript_path="", model="<synthetic>", effort="",
                input_tokens=0, output_tokens=0, cache_read_tokens=0, cache_write_tokens=0,
                lane_id="lane-1", lane_project="fathers", quota_limited=True,
            ),
            RequestRecord(
                provider="claude-code", request_id="r-quota-2", time="2026-12-07T01:06:00Z", day="2026-12-07",
                host="h", project="/repo/fathers", session_id="s1", agent_id="a1", agent_role="main",
                agent_type="main", transcript_path="", model="<synthetic>", effort="",
                input_tokens=0, output_tokens=0, cache_read_tokens=0, cache_write_tokens=0,
                lane_id="lane-1", lane_project="fathers", quota_limited=True,
            ),
            # Zero-token no-op, auth or billing row: neither a quota hit nor a model without a price.
            RequestRecord(
                provider="claude-code", request_id="r-noop", time="2026-12-07T01:06:30Z", day="2026-12-07",
                host="h", project="/repo/fathers", session_id="s1", agent_id="a1", agent_role="main",
                agent_type="main", transcript_path="", model="<synthetic>", effort="",
                input_tokens=0, output_tokens=0, cache_read_tokens=0, cache_write_tokens=0,
                lane_id="lane-1", lane_project="fathers",
            ),
        ]
        recs = [RequestRecord.from_dict(rec.to_dict()) for rec in recs]
        rep = build_report(recs, pricing)
        health = rep["health"]
        self.assertTrue(health["ok"])
        self.assertEqual([], health["default_priced_models"])
        self.assertEqual(0, health["default_priced_requests"])
        self.assertEqual(2, health["quota_limit_hits"])
        self.assertEqual([], health["warnings"])
        self.assertIn("quota limit hits: 2", format_report(rep))

        # Rows stored before `quota_limited` existed, or with a non-boolean value, read as not limited.
        legacy = recs[1].to_dict()
        del legacy["quota_limited"]
        self.assertIs(False, RequestRecord.from_dict(legacy).quota_limited)
        for malformed in ("true", 1, None):
            with self.subTest(quota_limited=malformed):
                self.assertIs(False, RequestRecord.from_dict({**legacy, "quota_limited": malformed}).quota_limited)
        self.assertIs(True, RequestRecord.from_dict({**legacy, "quota_limited": True}).quota_limited)

        # Non-zero-token <synthetic> row is NOT silently ignored.
        nonzero_rec = RequestRecord(
            provider="claude-code", request_id="r-nonzero", time="2026-12-07T01:07:00Z", day="2026-12-07",
            host="h", project="/repo/fathers", session_id="s1", agent_id="a1", agent_role="main",
            agent_type="main", transcript_path="", model="<synthetic>", effort="",
            input_tokens=10, output_tokens=0, cache_read_tokens=0, cache_write_tokens=0,
            lane_id="lane-1", lane_project="fathers",
        )
        rep2 = build_report([*recs, nonzero_rec], pricing)
        self.assertEqual(["<synthetic>"], rep2["health"]["default_priced_models"])
        self.assertEqual(1, rep2["health"]["default_priced_requests"])
        self.assertEqual(2, rep2["health"]["quota_limit_hits"])

    def test_ambiguous_session_id_and_cross_project_lane_disambiguation(self) -> None:
        from tokenfather.schema import RequestRecord
        wt_a = self.tmp / "proj-a" / "wt-shared"
        wt_b = self.tmp / "proj-b" / "wt-shared"
        wt_a.mkdir(parents=True)
        wt_b.mkdir(parents=True)
        (self.lanes_dir / "a.json").write_text(json.dumps({
            "id": "shared-name", "status": "landed", "common_dir": "/Users/test/proj-a/.git",
            "worktree": str(wt_a),
            "agents": [{"kind": "claude-code", "session_id": "coord-shared"}],
        }))
        lanes_dir_b = self.tmp / "lanes-b"
        lanes_dir_b.mkdir()
        (lanes_dir_b / "b.json").write_text(json.dumps({
            "id": "shared-name", "status": "active", "common_dir": "/Users/test/proj-b/.git",
            "worktree": str(wt_b),
            "agents": [{"kind": "claude-code", "session_id": "coord-shared"}],
        }))
        idx = LaneIndex(load_lanes([self.lanes_dir, lanes_dir_b]))
        # Shared session_id is excluded from by_session; worktree fallback disambiguates each record.
        self.assertNotIn("coord-shared", idx.by_session)
        rec_a = RequestRecord(
            provider="claude-code", request_id="r1", time="2026-11-16T10:00:00Z", day="2026-11-16",
            host="h", project=str(wt_a), session_id="coord-shared", agent_id="a1", agent_role="main",
            agent_type="main", transcript_path="", model="claude-opus-5-5", effort="high",
            input_tokens=100, output_tokens=100, cache_read_tokens=0, cache_write_tokens=0,
        )
        rec_b = RequestRecord(
            provider="claude-code", request_id="r2", time="2026-11-16T10:01:00Z", day="2026-11-16",
            host="h", project=str(wt_b), session_id="coord-shared", agent_id="a2", agent_role="main",
            agent_type="main", transcript_path="", model="claude-opus-5-5", effort="high",
            input_tokens=100, output_tokens=100, cache_read_tokens=0, cache_write_tokens=0,
        )
        idx.attribute([rec_a, rec_b])
        self.assertEqual("proj-a", rec_a.lane_project)
        self.assertEqual("proj-b", rec_b.lane_project)
        rep = build_report([rec_a, rec_b], load_pricing(self.tmp / "missing.toml"), lane_index=idx)
        self.assertIn("proj-a:shared-name", rep["by_lane"])
        self.assertIn("proj-b:shared-name", rep["by_lane"])
        self.assertEqual("landed", rep["by_lane"]["proj-a:shared-name"]["status"])
        self.assertEqual("active", rep["by_lane"]["proj-b:shared-name"]["status"])

    def test_cli_report_rejects_invalid_timestamps_and_changelog_filters_since(self) -> None:
        from tokenfather import cli
        self.assertEqual(
            2, cli.main(["report", "--no-collect", "--state-dir", str(self.state), "--since", "not-a-date"])
        )
        self.assertEqual(
            2, cli.main(["report", "--no-collect", "--state-dir", str(self.state), "--until", "bad"])
        )
        sample = self.tmp / "CHANGELOG.md"
        sample.write_text(
            "# Tokenfather Changelog\n\n## Unreleased\n\n## 0.2.0 - 2026-11-20\n\n### Added\n\n- New\n\n"
            "## 0.1.0 - 2026-11-16\n\n### Added\n\n- Old\n",
            encoding="utf-8",
        )
        from tokenfather import changelog
        filtered = changelog.contract("0.1.0", sample, None)
        self.assertEqual(["0.2.0"], [entry["version"] for entry in filtered["entries"]])

    def _run_cli(self, *args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        package = Path(__file__).resolve().parents[1]
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TOKENFATHER_", "LANEFATHER_"))}
        env.update(
            HOME=str(self.home),
            LANEFATHER_STATE=str(self.lanes_dir),
            TOKENFATHER_STATE=str(self.state),
            TOKENFATHER_EVENTS=str(self.events),
            PYTHONPATH=str(package),
            PYTHONDONTWRITEBYTECODE="1",
            NO_COLOR="1",
        )
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, "-m", "tokenfather", *args],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(package),
            check=False,
        )

    def test_status_snapshot_is_read_only_and_reports_today_and_lanes(self) -> None:
        self._seed_all_three_providers()
        # Uncollected raw transcripts exist, state dir does not exist yet: status must be strictly read-only.
        empty_run = self._run_cli("status", "--state-dir", str(self.state), "--json")
        self.assertEqual(0, empty_run.returncode, empty_run.stderr)
        self.assertFalse(self.state.exists())
        self.assertFalse((self.state / "cursors.json").exists())
        self.assertFalse((self.state / "daily").exists())
        self.assertFalse(self.events.exists())

        empty_payload = json.loads(empty_run.stdout)
        today_str = empty_payload["today"]["day"]
        self.assertRegex(today_str, r"^\d{4}-\d{2}-\d{2}$")
        self.assertEqual(1, empty_payload["v"])
        self.assertEqual(
            {
                "day": today_str,
                "requests": 0,
                "weighted_units": 0.0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_pct": 0.0,
                "cache_misses": 0,
            },
            empty_payload["today"],
        )
        self.assertEqual([], empty_payload["lanes"])

        empty_plain = self._run_cli("status", "--state-dir", str(self.state))
        self.assertEqual(0, empty_plain.returncode, empty_plain.stderr)
        self.assertIn(today_str, empty_plain.stdout)

        # Seed materialized daily rollups (one for today, one for an earlier day) without running collect.
        daily_dir = self.state / "daily"
        daily_dir.mkdir(parents=True)
        from tokenfather.schema import RequestRecord

        rec_today = RequestRecord(
            provider="claude-code", request_id="r-today", time=f"{today_str}T10:00:00Z", day=today_str,
            host="h", project="/repo/fathers", session_id="s1", agent_id="a1", agent_role="main",
            agent_type="main", transcript_path="", model="claude-opus-5-5", effort="high",
            input_tokens=1_000, output_tokens=200, cache_read_tokens=10_000, cache_write_tokens=0,
            cache_miss=True, cache_miss_reason="resume", lane_id="lane-b", lane_project="proj-a",
        )
        rec_old = RequestRecord(
            provider="codex", request_id="r-old", time="2026-11-16T10:00:00Z", day="2026-11-16",
            host="h", project="/repo/other", session_id="s2", agent_id="a2", agent_role="main",
            agent_type="main", transcript_path="", model="gpt-6.1-sol", effort="high",
            input_tokens=500, output_tokens=100, cache_read_tokens=0, cache_write_tokens=0,
            cache_miss=False, lane_id="lane-a", lane_project="proj-a",
        )
        today_file = daily_dir / f"{today_str}.jsonl"
        old_file = daily_dir / "2026-11-16.jsonl"
        today_file.write_text(json.dumps(rec_today.to_dict()) + "\n", encoding="utf-8")
        old_file.write_text(json.dumps(rec_old.to_dict()) + "\n", encoding="utf-8")
        before_today = today_file.read_text(encoding="utf-8")
        before_old = old_file.read_text(encoding="utf-8")

        res = self._run_cli("status", "--state-dir", str(self.state), "--json")
        self.assertEqual(0, res.returncode, res.stderr)
        self.assertFalse((self.state / "cursors.json").exists())
        self.assertFalse((self.state / "collect.lock").exists())
        self.assertFalse((self.state / "sums").exists())
        self.assertFalse(self.events.exists())
        self.assertEqual(before_today, today_file.read_text(encoding="utf-8"))
        self.assertEqual(before_old, old_file.read_text(encoding="utf-8"))

        snap = json.loads(res.stdout)
        self.assertEqual(1, snap["v"])
        self.assertEqual(today_str, snap["today"]["day"])
        self.assertEqual(1, snap["today"]["requests"])
        self.assertEqual(1_000, snap["today"]["input_tokens"])
        self.assertEqual(200, snap["today"]["output_tokens"])
        self.assertEqual(1, snap["today"]["cache_misses"])
        self.assertGreater(snap["today"]["weighted_units"], 0.0)
        self.assertGreater(snap["today"]["cache_read_pct"], 0.0)

        # Lanes sorted deterministically by (project, lane_id).
        self.assertEqual(
            [("proj-a", "lane-a"), ("proj-a", "lane-b")],
            [(row["project"], row["lane_id"]) for row in snap["lanes"]],
        )
        self.assertEqual(
            {"project", "lane_id", "requests", "weighted_units", "output_tokens", "cache_misses"},
            set(snap["lanes"][0]),
        )
        self.assertEqual(0, snap["lanes"][0]["cache_misses"])
        self.assertEqual(1, snap["lanes"][1]["cache_misses"])

        plain = self._run_cli("status", "--state-dir", str(self.state))
        self.assertEqual(0, plain.returncode, plain.stderr)
        self.assertIn("proj-a:lane-a", plain.stdout)
        self.assertIn("proj-a:lane-b", plain.stdout)

        # Direct pinned-day build_status check (avoids UTC midnight rollover dependency).
        from tokenfather.pricing import load_pricing
        from tokenfather.report import build_status
        from tokenfather.usage import sum_usage

        pinned = build_status(sum_usage([rec_today, rec_old]), load_pricing(), today="2026-11-16")
        self.assertEqual("2026-11-16", pinned["today"]["day"])
        self.assertEqual(1, pinned["today"]["requests"])
        self.assertEqual(500, pinned["today"]["input_tokens"])
        self.assertEqual(100, pinned["today"]["output_tokens"])

    def test_capabilities_advertises_tokn_tag_and_status_snapshot(self) -> None:
        res = self._run_cli("capabilities", "--json")
        self.assertEqual(0, res.returncode, res.stderr)
        payload = json.loads(res.stdout)
        dash = payload["dashboard"]
        self.assertEqual(1, dash["v"])
        self.assertEqual("tokn", dash["tag"])
        self.assertRegex(dash["tag"], r"^[a-z][a-z0-9]{0,3}$")
        self.assertEqual({"argv": ["status", "--json"], "versions": [1], "poll": 10}, dash["snapshot"])
        self.assertEqual([1], dash["events"]["versions"])
        self.assertTrue(dash["events"]["path"].startswith("/"), dash["events"]["path"])

        # Relative TOKENFATHER_EVENTS must still be normalized to an absolute path for Godfather.
        rel_res = self._run_cli("capabilities", "--json", env_extra={"TOKENFATHER_EVENTS": "rel/events.jsonl"})
        self.assertEqual(0, rel_res.returncode, rel_res.stderr)
        rel_path = json.loads(rel_res.stdout)["dashboard"]["events"]["path"]
        self.assertTrue(rel_path.startswith("/"), rel_path)
        self.assertTrue(rel_path.endswith("rel/events.jsonl"), rel_path)

    def test_cli_usage_refusals_and_oserror_exit_codes(self) -> None:
        cases = (
            (["report", "--no-collect", "--state-dir", str(self.state), "--since", "not-a-date"],
             "report", "--since", "not-a-date"),
            (["report", "--no-collect", "--state-dir", str(self.state), "--since", ""],
             "report", "--since", "''"),
            (["report", "--no-collect", "--state-dir", str(self.state), "--until", "bad-ts"],
             "report", "--until", "bad-ts"),
            (["report", "--no-collect", "--state-dir", str(self.state), "--until", ""],
             "report", "--until", "''"),
            (["changelog", "--since", "latest"],
             "changelog", "--since", "latest"),
            (["report", "--no-such-option"],
             "report", "--no-such-option", "--no-such-option"),
        )
        for argv, command, flag, rejected in cases:
            with self.subTest(argv=argv):
                res = self._run_cli(*argv)
                self.assertEqual(2, res.returncode)
                self.assertEqual("", res.stdout)
                lines = res.stderr.splitlines()
                self.assertEqual(2, len(lines), res.stderr)
                self.assertTrue(lines[0].startswith("tokenfather: "), lines[0])
                self.assertIn(flag, lines[0])
                self.assertIn(rejected, lines[0])
                self.assertEqual(f"Try 'tokenfather {command} --help'.", lines[1])

        # OSError at CLI boundary: passing a regular file as --state-dir for collect triggers FileExistsError.
        blocker = self.tmp / "not-a-dir"
        blocker.write_text("file", encoding="utf-8")
        io_res = self._run_cli("collect", "--state-dir", str(blocker))
        self.assertEqual(1, io_res.returncode)
        self.assertEqual("", io_res.stdout)
        self.assertNotIn("Traceback", io_res.stderr)
        io_lines = io_res.stderr.splitlines()
        self.assertEqual(1, len(io_lines), io_res.stderr)
        self.assertTrue(io_lines[0].startswith("tokenfather: "), io_lines[0])

    def test_strict_json_boundaries_for_cursors_and_daily_rows(self) -> None:
        cc_sub, cx_file, ag_file = self._seed_all_three_providers()
        self.state.mkdir(parents=True)
        # Seed cursors.json with null, string, bool, and negative offsets plus invalid inodes.
        bad_cursors: dict[str, Any] = {
            "v": 1,
            "files": {
                str(cc_sub): {"inode": True, "offset": None, "size": "bad"},
                str(cx_file): {"inode": "bad", "offset": "bad", "size": True},
                str(ag_file): {"inode": -5, "offset": True, "size": -1},
                "/tmp/neg-offset.jsonl": {"inode": 123, "offset": -10},
            },
        }
        (self.state / "cursors.json").write_text(json.dumps(bad_cursors), encoding="utf-8")

        store = RollupStore(self.state, events_log=self.events)
        loaded = store.load_cursors()
        self.assertIsNone(loaded[str(cc_sub)]["inode"])
        self.assertEqual(0, loaded[str(cc_sub)]["offset"])
        self.assertEqual(0, loaded[str(cc_sub)]["size"])
        self.assertIsNone(loaded[str(cx_file)]["inode"])
        self.assertEqual(0, loaded[str(cx_file)]["offset"])
        self.assertIsNone(loaded[str(ag_file)]["inode"])
        self.assertEqual(0, loaded[str(ag_file)]["offset"])
        self.assertEqual(0, loaded["/tmp/neg-offset.jsonl"]["offset"])

        # Seed daily/2026-11-16.jsonl with malformed rows plus one valid row with missing day & bad optional fields.
        daily_dir = self.state / "daily"
        daily_dir.mkdir(parents=True)
        malformed_lines = [
            json.dumps({"provider": None, "request_id": "bad1", "time": "2026-11-16T09:00:00Z"}),
            json.dumps({"provider": "claude-code", "request_id": 123, "time": "2026-11-16T09:01:00Z"}),
            json.dumps({"provider": "claude-code", "request_id": "bad3", "time": False}),
            json.dumps({"provider": "", "request_id": "bad4", "time": "2026-11-16T09:02:00Z"}),
            json.dumps({
                "provider": "claude-code",
                "request_id": "valid-existing",
                "time": "2026-11-16T09:05:00Z",
                "input_tokens": True,
                "output_tokens": "bad",
                "cache_read_tokens": -5,
                "cache_miss": "yes",
                "tools": [123, "Edit"],
                "task_role": 999,
                "truncation_spill_reads": True,
                "same_path_rewrites": -1,
                "failed_command_streaks": "3",
                "headless_ui_calls": True,
            }),
        ]
        day_path = daily_dir / "2026-11-16.jsonl"
        day_path.write_text("\n".join(malformed_lines) + "\n", encoding="utf-8")

        # 1. Incremental collect succeeds despite bad cursors and malformed existing daily rows.
        collected = store.collect(home=self.home, lane_dirs=[self.lanes_dir])
        self.assertEqual(3, collected.new_requests)

        # 2. Re-seed malformed rows and verify read_records, status --json, and report --no-collect skip them cleanly.
        with open(day_path, "a", encoding="utf-8") as handle:
            handle.write("\n".join(malformed_lines[:4]) + "\n")

        records = store.read_records()
        ids = {r.request_id for r in records}
        self.assertIn("valid-existing", ids)
        self.assertNotIn("bad1", ids)
        self.assertNotIn("bad3", ids)
        self.assertNotIn("bad4", ids)
        valid_rec = next(r for r in records if r.request_id == "valid-existing")
        self.assertEqual("2026-11-16", valid_rec.day)
        self.assertEqual(0, valid_rec.input_tokens)
        self.assertEqual(0, valid_rec.output_tokens)
        self.assertEqual(0, valid_rec.cache_read_tokens)
        self.assertFalse(valid_rec.cache_miss)
        self.assertEqual(["Edit"], valid_rec.tools)
        self.assertEqual("", valid_rec.task_role)
        self.assertEqual(0, valid_rec.truncation_spill_reads)
        self.assertEqual(0, valid_rec.same_path_rewrites)
        self.assertEqual(0, valid_rec.failed_command_streaks)
        self.assertEqual(0, valid_rec.headless_ui_calls)

        status_res = self._run_cli("status", "--state-dir", str(self.state), "--json")
        self.assertEqual(0, status_res.returncode, status_res.stderr)
        report_res = self._run_cli("report", "--no-collect", "--state-dir", str(self.state), "--json")
        self.assertEqual(0, report_res.returncode, report_res.stderr)
        self.assertEqual(len(records), json.loads(report_res.stdout)["totals"]["requests"])

        # 3. Rebuild succeeds and drops malformed rows while preserving valid deleted-transcript history.
        rebuilt = store.collect(home=self.home, lane_dirs=[self.lanes_dir], rebuild=True)
        self.assertEqual(3, rebuilt.new_requests)
        rebuilt_rows = [json.loads(line) for line in day_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        rebuilt_ids = {row["request_id"] for row in rebuilt_rows}
        self.assertIn("valid-existing", rebuilt_ids)
        self.assertNotIn("bad1", rebuilt_ids)
        self.assertNotIn(123, rebuilt_ids)
        self.assertNotIn("bad3", rebuilt_ids)
        self.assertNotIn("bad4", rebuilt_ids)

    def test_report_by_role_breakdown_waste_counters_and_top_sessions(self) -> None:
        from tokenfather.schema import RequestRecord

        pricing = load_pricing(self.tmp / "missing-models.toml")
        recs = [
            # Specify session (2 turns, 1 rewrite turn costing 20k output tokens, 2 spills, 1 fail streak, 1 headless).
            RequestRecord(
                provider="antigravity", request_id="r1", time="2026-12-06T10:00:00Z", day="2026-12-06",
                host="h", project="/repo/fathers", session_id="sess-spec-1", agent_id="conv-1",
                agent_role="subagent", task_role="specify", agent_type="antigravity", transcript_path="",
                model="gemini-4-neon-medium", effort="medium",
                input_tokens=10_000, output_tokens=5_000, cache_read_tokens=20_000, cache_write_tokens=0,
                truncation_spill_reads=2, same_path_rewrites=0, failed_command_streaks=0, headless_ui_calls=1,
            ),
            RequestRecord(
                provider="antigravity", request_id="r2", time="2026-12-06T10:01:00Z", day="2026-12-06",
                host="h", project="/repo/fathers", session_id="sess-spec-1", agent_id="conv-1",
                agent_role="subagent", task_role="specify", agent_type="antigravity", transcript_path="",
                model="gemini-4-neon-medium", effort="medium",
                input_tokens=5_000, output_tokens=20_000, cache_read_tokens=25_000, cache_write_tokens=0,
                truncation_spill_reads=0, same_path_rewrites=2, failed_command_streaks=1, headless_ui_calls=0,
            ),
            # Review session (1 turn, different model+effort).
            RequestRecord(
                provider="antigravity", request_id="r3", time="2026-12-06T10:05:00Z", day="2026-12-06",
                host="h", project="/repo/fathers", session_id="sess-rev-1", agent_id="conv-2",
                agent_role="subagent", task_role="review", agent_type="antigravity", transcript_path="",
                model="gemini-4-neon-high", effort="high",
                input_tokens=8_000, output_tokens=3_000, cache_read_tokens=10_000, cache_write_tokens=0,
            ),
            # Legacy record without task_role falls back to agent_role ("main").
            RequestRecord.from_dict({
                "provider": "antigravity", "request_id": "r4", "time": "2026-12-06T10:10:00Z", "day": "2026-12-06",
                "host": "h", "project": "/repo/fathers", "session_id": "sess-main-1", "agent_id": "conv-3",
                "agent_role": "main", "agent_type": "antigravity", "model": "gemini-4-neon-medium", "effort": "medium",
                "input_tokens": 2_000, "output_tokens": 500, "cache_read_tokens": 5_000, "cache_write_tokens": 0,
            }),
        ]
        rep = build_report(recs, pricing)

        # by_role separates specify, review, and fallback main with output_tokens, sessions, and by_model_effort.
        self.assertEqual(["main", "review", "specify"], sorted(rep["by_role"]))
        spec = rep["by_role"]["specify"]
        self.assertEqual(2, spec["requests"])
        self.assertEqual(1, spec["sessions"])
        self.assertEqual(25_000, spec["output_tokens"])
        self.assertIn("gemini-4-neon-medium:medium", spec["by_model_effort"])
        self.assertEqual(25_000, spec["by_model_effort"]["gemini-4-neon-medium:medium"]["output_tokens"])
        self.assertEqual(2, spec["by_model_effort"]["gemini-4-neon-medium:medium"]["requests"])

        rev = rep["by_role"]["review"]
        self.assertEqual(1, rev["sessions"])
        self.assertEqual(3_000, rev["output_tokens"])
        self.assertIn("gemini-4-neon-high:high", rev["by_model_effort"])

        main_role = rep["by_role"]["main"]
        self.assertEqual(1, main_role["sessions"])
        self.assertEqual(500, main_role["output_tokens"])

        # turn_patterns surfaces all 4 waste detectors + rewrite output-token cost.
        tp = rep["turn_patterns"]
        self.assertEqual(2, tp["truncation_spill_reads"])
        self.assertEqual(2, tp["same_path_rewrites"])
        self.assertEqual(20_000, tp["same_path_rewrite_output_tokens"])
        self.assertEqual(1, tp["consecutive_failed_commands"])
        self.assertEqual(1, tp["headless_update_steps"])

        # top_sessions ranks highest-cost session first with required fields.
        top = rep["top_sessions"]
        self.assertEqual(3, len(top))
        self.assertEqual("sess-spec-1", top[0]["session_id"])
        self.assertEqual("specify", top[0]["role"])
        self.assertEqual("gemini-4-neon-medium:medium", top[0]["model_effort"])
        self.assertEqual(2, top[0]["turns"])
        self.assertEqual(25_000, top[0]["output_tokens"])
        self.assertGreater(top[0]["weighted_units"], top[1]["weighted_units"])

        rendered = format_report(rep)
        self.assertIn("specify:", rendered)
        self.assertIn("Top sessions:", rendered)
        self.assertIn("sess-spec-1", rendered)

    def test_report_separates_claude_code_coordinator_and_subagents_sharing_session_id(self) -> None:
        from tokenfather.schema import RequestRecord

        pricing = load_pricing(self.tmp / "missing-models.toml")
        recs = [
            RequestRecord(
                provider="claude-code", request_id="m1", time="2026-12-06T10:00:00Z", day="2026-12-06",
                host="h", project="/repo/fathers", session_id="s1", agent_id="s1",
                agent_role="main", task_role="", agent_type="main", transcript_path="",
                model="claude-opus-5-5", effort="high",
                input_tokens=1_000, output_tokens=10_000, cache_read_tokens=0, cache_write_tokens=0,
            ),
            RequestRecord(
                provider="claude-code", request_id="m2", time="2026-12-06T10:01:00Z", day="2026-12-06",
                host="h", project="/repo/fathers", session_id="s1", agent_id="agent-1",
                agent_role="subagent", task_role="specify", agent_type="subagent", transcript_path="",
                model="claude-opus-5-5", effort="medium",
                input_tokens=1_000, output_tokens=25_000, cache_read_tokens=0, cache_write_tokens=0,
            ),
            RequestRecord(
                provider="claude-code", request_id="m3", time="2026-12-06T10:02:00Z", day="2026-12-06",
                host="h", project="/repo/fathers", session_id="s1", agent_id="agent-2",
                agent_role="subagent", task_role="specify", agent_type="subagent", transcript_path="",
                model="claude-opus-5-5", effort="medium",
                input_tokens=1_000, output_tokens=20_000, cache_read_tokens=0, cache_write_tokens=0,
            ),
        ]
        rep = build_report(recs, pricing)
        self.assertEqual(2, rep["by_role"]["specify"]["sessions"])
        self.assertEqual(1, rep["by_role"]["main"]["sessions"])
        self.assertEqual(3, len(rep["top_sessions"]))
        roles_by_id = {row["session_id"]: row["role"] for row in rep["top_sessions"]}
        self.assertEqual("main", roles_by_id["s1"])
        self.assertEqual("specify", roles_by_id["s1/agent-1"])
        self.assertEqual("specify", roles_by_id["s1/agent-2"])

    def test_incremental_collect_flushes_end_of_session_failed_command_streak(self) -> None:
        ag_dir = (
            self.home / ".t3" / "userdata" / "providers" / "antigravity" / "hash1"
            / "antigravity-acp" / "brain" / "ag-end-streak" / ".system_generated" / "logs"
        )
        ag_dir.mkdir(parents=True)
        ag_file = ag_dir / "transcript.jsonl"
        batch1 = [
            json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-06T12:00:00Z",
                "model": "gemini-4-neon-medium", "input_tokens": 1_000, "cache_read_tokens": 0, "output_tokens": 200,
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "\"false\""}}],
            }),
            json.dumps({
                "step_index": 2, "type": "GENERIC", "created_at": "2026-12-06T12:00:01Z",
                "content": "Created At: 2026-12-06T12:00:00Z\nCommand exited with code 1.\n",
            }),
            json.dumps({
                "step_index": 3, "type": "GENERIC", "created_at": "2026-12-06T12:00:02Z",
                "content": "Created At: 2026-12-06T12:00:01Z\nCommand exited with code 1.\n",
            }),
            json.dumps({
                "step_index": 4, "type": "PLANNER_RESPONSE", "created_at": "2026-12-06T12:00:05Z",
                "model": "gemini-4-neon-medium", "input_tokens": 1_000,
                "cache_read_tokens": 1_000, "output_tokens": 200,
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "\"false\""}}],
            }),
        ]
        ag_file.write_text("\n".join(batch1) + "\n", encoding="utf-8")

        store = RollupStore(self.state, events_log=self.events)
        store.collect(home=self.home, lane_dirs=[self.lanes_dir])
        self.assertEqual(0, sum(r.failed_command_streaks for r in store.read_records()))

        # Batch 2 appends ONLY the 3rd failing command at end of session (no subsequent PLANNER_RESPONSE).
        with open(ag_file, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "step_index": 5, "type": "GENERIC", "created_at": "2026-12-06T12:00:06Z",
                "content": "Created At: 2026-12-06T12:00:05Z\nCommand exited with code 1.\n",
            }) + "\n")
        store.collect(home=self.home, lane_dirs=[self.lanes_dir])
        records = store.read_records()
        self.assertEqual(1, sum(r.failed_command_streaks for r in records))

    def test_replaced_transcript_inode_clears_stale_adapter_cursor_keys(self) -> None:
        ag_dir = (
            self.home / ".t3" / "userdata" / "providers" / "antigravity" / "hash1"
            / "antigravity-acp" / "brain" / "ag-replace" / ".system_generated" / "logs"
        )
        ag_dir.mkdir(parents=True)
        ag_file = ag_dir / "transcript.jsonl"
        target_path = "/Users/test/fathers/tokenfather/demo.py"
        old_lines = [
            json.dumps({
                "step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-06T10:00:00Z",
                "content": "Role: specify\nInitial spec.",
            }),
            json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-06T10:00:05Z",
                "model": "gemini-4-neon-medium", "input_tokens": 1_000, "cache_read_tokens": 0, "output_tokens": 200,
                "tool_calls": [
                    {"name": "write_file", "args": {"Path": json.dumps(target_path), "Overwrite": "true"}},
                ],
            }),
        ]
        ag_file.write_text("\n".join(old_lines) + "\n", encoding="utf-8")
        store = RollupStore(self.state, events_log=self.events)
        store.collect(home=self.home, lane_dirs=[self.lanes_dir])

        # Replace transcript at a new inode with a different Role: and a fresh first write to target_path.
        replacement = ag_dir / "transcript.jsonl.new"
        new_lines = [
            json.dumps({
                "step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-06T11:00:00Z",
                "content": "Role: review\nFresh session.",
            }),
            json.dumps({
                "step_index": 2, "type": "PLANNER_RESPONSE", "created_at": "2026-12-06T11:00:05Z",
                "model": "gemini-4-neon-medium", "input_tokens": 1_000, "cache_read_tokens": 0, "output_tokens": 200,
                "tool_calls": [
                    {"name": "write_file", "args": {"Path": json.dumps(target_path), "Overwrite": "true"}},
                ],
            }),
        ]
        replacement.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        os.replace(replacement, ag_file)

        store.collect(home=self.home, lane_dirs=[self.lanes_dir])
        cursors = store.load_cursors()
        cur = cursors[str(ag_file)]
        self.assertEqual(2, cur["line_offset"])
        self.assertEqual("review", cur["task_role"])
        new_rec = next(r for r in store.read_records() if r.request_id == "ag-replace:step:2")
        self.assertEqual("review", new_rec.task_role)
        self.assertEqual(0, new_rec.same_path_rewrites)


if __name__ == "__main__":
    unittest.main()
