"""Provider adapter tests with fixtures for Claude Code, Codex, and Antigravity / T3 Code (fathers#199)."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

from tokenfather.adapters.antigravity import AntigravityAdapter
from tokenfather.adapters.claude_code import ClaudeCodeAdapter
from tokenfather.adapters.codex import CodexAdapter


class AdapterFixtureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="tokenfather-adapters-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_claude_code_marks_only_rate_limit_refusals_as_quota_limited(self) -> None:
        limit = "You've hit your weekly limit \u00b7 resets 1am"
        cases: tuple[tuple[str, dict[str, object], str, str, bool], ...] = (
            ("rate-limit", {"error": "rate_limit", "apiErrorStatus": 429}, "<synthetic>", limit, True),
            ("status-only", {"apiErrorStatus": 429}, "<synthetic>", "API Error", True),
            ("old-text-only", {}, "<synthetic>", limit, True),
            ("no-response", {}, "<synthetic>", "No response requested.", False),
            ("auth", {"error": "authentication_failed", "apiErrorStatus": 401}, "<synthetic>", "401 expired", False),
            ("billing", {"error": "oauth_org_not_allowed", "apiErrorStatus": 403}, "<synthetic>", "past due", False),
            ("error-beats-text", {"error": "billing_error"}, "<synthetic>", limit, False),
            ("unknown-429", {"error": "unknown", "apiErrorStatus": 429}, "<synthetic>", "API Error", True),
            ("unknown-text", {"error": "unknown"}, "<synthetic>", limit, True),
            ("unknown-500", {"error": "unknown", "apiErrorStatus": 500}, "<synthetic>", limit, False),
            ("unknown-only", {"error": "unknown"}, "<synthetic>", "API Error", False),
            ("overloaded", {"error": "server_error", "apiErrorStatus": 529}, "<synthetic>", "Overloaded", False),
            ("bool-status", {"apiErrorStatus": True}, "<synthetic>", "API Error", False),
            ("real-model-quoting", {}, "claude-opus-5-6", limit, False),
        )
        lines = [
            json.dumps({
                "type": "assistant", "sessionId": "s-quota", "timestamp": f"2026-12-20T10:00:{i:02d}Z", **extra,
                "message": {
                    "id": name, "model": model, "content": [{"type": "text", "text": text}],
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            })
            for i, (name, extra, model, text, _expected) in enumerate(cases)
        ]
        path = Path("/nonexistent/.claude/projects/p/s-quota.jsonl")
        records = ClaudeCodeAdapter().parse_lines(path, lines, {}, "h")
        self.assertEqual(
            {name: expected for name, _extra, _model, _text, expected in cases},
            {rec.request_id: rec.quota_limited for rec in records},
        )

    def test_claude_code_dedup_ttl_split_cache_miss_and_turn_patterns(self) -> None:
        sub_dir = self.tmp / ".claude" / "projects" / "-Users-test-proj" / "sess-1" / "subagents"
        sub_dir.mkdir(parents=True)
        transcript = sub_dir / "agent-sub1.jsonl"
        (sub_dir / "agent-sub1.meta.json").write_text(json.dumps({
            "agentType": "Explore",
            "pickedEffortModel": "claude-opus-5-5",
        }))

        # Message 1 split across two content blocks (thinking + tool_use): must count ONCE and collect tools.
        m1_usage = {
            "input_tokens": 100,
            "output_tokens": 400,
            "cache_read_input_tokens": 10_000,
            "cache_creation_input_tokens": 40_000,
            "cache_creation": {"ephemeral_5m_input_tokens": 40_000, "ephemeral_1h_input_tokens": 0},
            "output_tokens_details": {"thinking_tokens": 150},
        }
        # Message 2 after 400s (> 5m TTL): rewrites 45K of 50K context -> cache_miss with reason wake_after_ttl.
        m2_usage = {
            "input_tokens": 50,
            "output_tokens": 200,
            "cache_read_input_tokens": 4_950,
            "cache_creation_input_tokens": 45_000,
            "cache_creation": {"ephemeral_5m_input_tokens": 45_000, "ephemeral_1h_input_tokens": 0},
        }
        # Message 3: waiting turn (Bash with sleep) + model switch causing cache miss.
        m3_usage = {
            "input_tokens": 20,
            "output_tokens": 100,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 50_000,
            "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 50_000},
        }
        lines = [
            json.dumps({
                "type": "assistant", "sessionId": "sess-1", "cwd": "/Users/test/proj",
                "timestamp": "2026-11-16T10:00:00.000Z", "effort": "medium",
                "message": {"id": "msg_1", "model": "claude-opus-5-5", "usage": m1_usage,
                            "content": [{"type": "thinking", "thinking": "..."}]},
            }),
            json.dumps({
                "type": "assistant", "sessionId": "sess-1", "cwd": "/Users/test/proj",
                "timestamp": "2026-11-16T10:00:01.000Z", "effort": "medium",
                "message": {"id": "msg_1", "model": "claude-opus-5-5", "usage": m1_usage,
                            "content": [{"type": "tool_use", "name": "Bash",
                                         "input": {"command": "sed -n '1,20p' a.py"}}]},
            }),
            json.dumps({
                "type": "assistant", "sessionId": "sess-1", "cwd": "/Users/test/proj",
                "timestamp": "2026-11-16T10:06:41.000Z", "effort": "medium",
                "message": {"id": "msg_2", "model": "claude-opus-5-5", "usage": m2_usage,
                            "content": [{"type": "tool_use", "name": "Monitor", "input": {}}]},
            }),
            json.dumps({
                "type": "assistant", "sessionId": "sess-1", "cwd": "/Users/test/proj",
                "timestamp": "2026-11-16T10:07:00.000Z", "effort": "high",
                "message": {"id": "msg_3", "model": "claude-sonnet-5-5", "usage": m3_usage,
                            "content": [{"type": "tool_use", "name": "Bash", "input": {"command": "sleep 5"}}]},
            }),
        ]
        transcript.write_text("\n".join(lines) + "\n")

        adapter = ClaudeCodeAdapter()
        self.assertEqual([transcript], adapter.discover(self.tmp))
        cursor: dict[str, object] = {}
        recs = adapter.parse_lines(transcript, lines, cursor, "testhost")
        self.assertEqual(3, len(recs))

        # First request: deduped, small-read turn, not a cache miss, no Anthropic-specific keys in to_dict().
        r1 = recs[0]
        self.assertEqual("msg_1", r1.request_id)
        self.assertEqual("subagent", r1.agent_role)
        self.assertEqual("Explore", r1.agent_type)
        self.assertEqual({"short": 40_000}, r1.cache_write_ttl_buckets)
        self.assertEqual(150, r1.reasoning_tokens)
        self.assertTrue(r1.is_small_read_turn)
        self.assertFalse(r1.is_wait_turn)
        self.assertFalse(r1.cache_miss)
        serialized = json.dumps(r1.to_dict())
        self.assertNotIn("ephemeral_5m", serialized)
        self.assertNotIn("ephemeral_1h", serialized)

        # Second request: wake after 5m TTL -> cache miss + waiting turn (Monitor).
        r2 = recs[1]
        self.assertTrue(r2.cache_miss)
        self.assertEqual("wake_after_ttl", r2.cache_miss_reason)
        self.assertTrue(r2.is_wait_turn)
        self.assertAlmostEqual(401.0, r2.gap_seconds or 0.0, places=1)

        # Third request: model switch -> cache miss with reason model_switch, long TTL bucket.
        r3 = recs[2]
        self.assertTrue(r3.cache_miss)
        self.assertEqual("model_switch", r3.cache_miss_reason)
        self.assertEqual({"long": 50_000}, r3.cache_write_ttl_buckets)
        self.assertTrue(r3.is_wait_turn)

    def test_codex_reads_token_usage_record_without_double_counting_token_count(self) -> None:
        codex_dir = self.tmp / ".codex" / "sessions" / "2026" / "11" / "17"
        codex_dir.mkdir(parents=True)
        rollout = codex_dir / "rollout-2026-11-17T15-00-00-sess-cx1.jsonl"
        lines = [
            json.dumps({"timestamp": "2026-11-17T15:00:00.000Z", "type": "session_meta",
                        "payload": {"session_id": "sess-cx1", "cwd": "/Users/test/data-grid"}}),
            json.dumps({"timestamp": "2026-11-17T15:00:01.000Z", "type": "turn_context",
                        "payload": {"cwd": "/Users/test/data-grid", "model": "gpt-6.1-sol",
                                    "collaboration_mode": {"settings": {"reasoning_effort": "xhigh"}}}}),
            json.dumps({"timestamp": "2026-11-17T15:00:02.000Z", "type": "response_item",
                        "payload": {"type": "function_call", "name": "shell", "arguments": "rg foo src/"}}),
            json.dumps({"timestamp": "2026-11-17T15:00:05.000Z", "type": "token_usage_record",
                        "payload": {"response_id": "resp_1",
                                    "usage": {"input_tokens": 25_000, "cached_input_tokens": 15_000,
                                              "cache_write_input_tokens": 0, "output_tokens": 300,
                                              "reasoning_output_tokens": 80, "total_tokens": 25_300}}}),
            # Duplicate event_msg:token_count for the same request must NOT double count.
            json.dumps({"timestamp": "2026-11-17T15:00:05.100Z", "type": "event_msg",
                        "payload": {"type": "token_count",
                                    "info": {"total_token_usage": {"total_tokens": 25_300},
                                             "last_token_usage": {"input_tokens": 25_000, "cached_input_tokens": 15_000,
                                                                  "output_tokens": 300}}}}),
        ]
        rollout.write_text("\n".join(lines) + "\n")

        adapter = CodexAdapter()
        self.assertEqual([rollout], adapter.discover(self.tmp))
        recs = adapter.parse_lines(rollout, lines, {}, "testhost")
        self.assertEqual(1, len(recs))
        r = recs[0]
        self.assertEqual("codex", r.provider)
        self.assertEqual("sess-cx1", r.session_id)
        self.assertEqual("gpt-6.1-sol", r.model)
        self.assertEqual("xhigh", r.effort)
        self.assertEqual(10_000, r.input_tokens)  # 25000 - 15000
        self.assertEqual(15_000, r.cache_read_tokens)
        self.assertEqual(300, r.output_tokens)
        self.assertEqual(80, r.reasoning_tokens)
        self.assertEqual(25_000, r.context_tokens)
        self.assertTrue(r.is_small_read_turn)

    def test_codex_fallback_to_event_msg_token_count_dedups_repeated_totals(self) -> None:
        codex_dir = self.tmp / ".codex" / "sessions" / "2026" / "11" / "16"
        codex_dir.mkdir(parents=True)
        rollout = codex_dir / "rollout-legacy.jsonl"
        lines = [
            json.dumps({"timestamp": "2026-11-16T12:00:00.000Z", "type": "session_meta",
                        "payload": {"id": "sess-legacy", "cwd": "/Users/test/repo"}}),
            json.dumps({"timestamp": "2026-11-16T12:00:01.000Z", "type": "turn_context",
                        "payload": {"model": "gpt-6-astra", "effort": "medium"}}),
            json.dumps({"timestamp": "2026-11-16T12:00:05.000Z", "type": "event_msg",
                        "payload": {"type": "token_count",
                                    "info": {"total_token_usage": {"total_tokens": 12_500},
                                             "last_token_usage": {"input_tokens": 12_000, "cached_input_tokens": 8_000,
                                                                  "output_tokens": 500}}}}),
            # Same total_tokens snapshot emitted again: ignore.
            json.dumps({"timestamp": "2026-11-16T12:00:06.000Z", "type": "event_msg",
                        "payload": {"type": "token_count",
                                    "info": {"total_token_usage": {"total_tokens": 12_500},
                                             "last_token_usage": {"input_tokens": 12_000, "cached_input_tokens": 8_000,
                                                                  "output_tokens": 500}}}}),
        ]
        rollout.write_text("\n".join(lines) + "\n")
        recs = CodexAdapter().parse_lines(rollout, lines, {}, "testhost")
        self.assertEqual(1, len(recs))
        self.assertEqual(4_000, recs[0].input_tokens)
        self.assertEqual(8_000, recs[0].cache_read_tokens)

    def test_antigravity_adapter_parses_planner_responses_and_workspace(self) -> None:
        logs_dir = (self.tmp / ".t3" / "userdata" / "providers" / "antigravity" / "abc123" / "antigravity-acp"
                    / "brain" / "conv-999" / ".system_generated" / "logs")
        logs_dir.mkdir(parents=True)
        transcript = logs_dir / "transcript.jsonl"
        lines = [
            json.dumps({
                "step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
                "created_at": "2026-11-21T04:18:16Z",
                "content": "<user_information>\nCommand Working Directory: /Users/test/fathers\n</user_information>",
            }),
            json.dumps({
                "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                "created_at": "2026-11-21T04:18:17Z", "model": "gemini-4-neon-medium",
                "input_tokens": 35_000, "cache_read_tokens": 0, "output_tokens": 700,
                "tool_calls": [{"name": "read_file", "args": {"Path": "/Users/test/fathers/README.md"}}],
            }),
            json.dumps({
                "step_index": 5, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                "created_at": "2026-11-21T04:18:32Z", "model": "gemini-4-neon-medium",
                "input_tokens": 5_000, "cache_read_tokens": 35_000, "output_tokens": 600,
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "\"python3 -m unittest\""}}],
            }),
        ]
        transcript.write_text("\n".join(lines) + "\n")

        adapter = AntigravityAdapter()
        self.assertEqual([transcript], adapter.discover(self.tmp))
        recs = adapter.parse_lines(transcript, lines, {}, "testhost")
        self.assertEqual(2, len(recs))
        self.assertEqual("antigravity", recs[0].provider)
        self.assertEqual("conv-999", recs[0].session_id)
        self.assertEqual("/Users/test/fathers", recs[0].project)
        self.assertEqual("gemini-4-neon-medium", recs[0].model)
        self.assertEqual("medium", recs[0].effort)
        self.assertEqual(35_000, recs[0].context_tokens)
        self.assertTrue(recs[0].is_small_read_turn)

        self.assertEqual(5_000, recs[1].input_tokens)
        self.assertEqual(35_000, recs[1].cache_read_tokens)
        self.assertEqual(40_000, recs[1].context_tokens)
        self.assertAlmostEqual(15.0, recs[1].gap_seconds or 0.0, places=1)

    def test_claude_code_keeps_max_output_tokens_and_handles_cross_batch_streaming_and_seen_order(self) -> None:
        transcript = self.tmp / "stream.jsonl"
        b1_line1 = json.dumps({
            "type": "assistant", "sessionId": "s1", "cwd": "/proj",
            "timestamp": "2026-11-16T10:00:00.000Z",
            "message": {"id": "msg_stream", "model": "claude-opus-5-5",
                        "usage": {"input_tokens": 100, "output_tokens": 12,
                                  "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 0},
                        "content": [{"type": "thinking", "thinking": "..."}]},
        })
        b1_line2 = json.dumps({
            "type": "assistant", "sessionId": "s1", "cwd": "/proj",
            "timestamp": "2026-11-16T10:00:01.000Z",
            "message": {"id": "msg_stream", "model": "claude-opus-5-5",
                        "usage": {"input_tokens": 100, "output_tokens": 80,
                                  "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 0},
                        "content": [{"type": "text", "text": "part 1"}]},
        })
        b2_line = json.dumps({
            "type": "assistant", "sessionId": "s1", "cwd": "/proj",
            "timestamp": "2026-11-16T10:00:02.000Z",
            "message": {"id": "msg_stream", "model": "claude-opus-5-5",
                        "usage": {"input_tokens": 100, "output_tokens": 250,
                                  "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 0},
                        "content": [{"type": "tool_use", "name": "Edit", "input": {}}]},
        })
        adapter = ClaudeCodeAdapter()
        cursor: dict[str, object] = {"seen_ids": ["z_old", "a_old"]}
        recs1 = adapter.parse_lines(transcript, [b1_line1, b1_line2], cursor, "testhost")
        self.assertEqual(1, len(recs1))
        self.assertEqual(80, recs1[0].output_tokens)
        # Insertion order preserved (not alphabetically sorted).
        self.assertEqual(["z_old", "a_old", "msg_stream"], cursor["seen_ids"])

        recs2 = adapter.parse_lines(transcript, [b2_line], cursor, "testhost")
        self.assertEqual(1, len(recs2))
        self.assertEqual("msg_stream", recs2[0].request_id)
        self.assertEqual(250, recs2[0].output_tokens)
        self.assertEqual(["Edit"], recs2[0].tools)

    def test_codex_incremental_batches_use_cumulative_line_offset_and_dedup_token_count(self) -> None:
        rollout = self.tmp / "rollout-inc.jsonl"
        batch1 = [
            json.dumps({"timestamp": "2026-11-17T15:00:00.000Z", "type": "session_meta",
                        "payload": {"session_id": "sess-inc", "cwd": "/proj"}}),
            json.dumps({"timestamp": "2026-11-17T15:00:05.000Z", "type": "event_msg",
                        "payload": {"type": "token_count",
                                    "info": {"total_token_usage": {"total_tokens": 45_500},
                                             "last_token_usage": {"input_tokens": 45_000, "cached_input_tokens": 0,
                                                                  "output_tokens": 500}}}}),
        ]
        # Second batch has the matching token_usage_record (must NOT double count) + a new request with high uncached
        # input_tokens (must trigger cache_miss detection).
        batch2 = [
            json.dumps({"timestamp": "2026-11-17T15:00:05.100Z", "type": "token_usage_record",
                        "payload": {"response_id": "resp_dup",
                                    "usage": {"input_tokens": 45_000, "cached_input_tokens": 0,
                                              "output_tokens": 500, "total_tokens": 45_500}}}),
            json.dumps({"timestamp": "2026-11-17T15:01:00.000Z", "type": "token_usage_record",
                        "payload": {"usage": {"input_tokens": 50_000, "cached_input_tokens": 5_000,
                                              "output_tokens": 300, "total_tokens": 50_300}}}),
        ]
        adapter = CodexAdapter()
        cursor: dict[str, object] = {}
        r1 = adapter.parse_lines(rollout, batch1, cursor, "testhost")
        self.assertEqual(1, len(r1))
        r2 = adapter.parse_lines(rollout, batch2, cursor, "testhost")
        self.assertEqual(1, len(r2))
        # Fallback req_id uses cumulative line number (3), not batch-relative 1.
        self.assertEqual("sess-inc:ord:3", r2[0].request_id)
        # Uncached input (45_000 / 50_000 > 50% and > 30K) triggers cache_miss on Codex.
        self.assertTrue(r2[0].cache_miss)

    def test_antigravity_subagent_detection_independent_of_cwd_and_uncached_cache_miss(self) -> None:
        logs_dir = (self.tmp / ".t3" / "userdata" / "providers" / "antigravity" / "abc" / "brain" / "conv-sub"
                    / ".system_generated" / "logs")
        logs_dir.mkdir(parents=True)
        transcript = logs_dir / "transcript.jsonl"
        (logs_dir.parent.parent / "metadata.json").write_text(json.dumps({"cwd": "/Users/test/fathers"}))
        batch1 = [
            json.dumps({
                "type": "USER_INPUT", "created_at": "2026-11-21T04:00:00Z",
                "content": "You are a research subagent analyzing tests.",
            }),
            json.dumps({
                "type": "PLANNER_RESPONSE", "created_at": "2026-11-21T04:00:05Z",
                "model": "gemini-4-neon-medium", "input_tokens": 40_000, "cache_read_tokens": 0, "output_tokens": 200,
            }),
        ]
        batch2 = [
            json.dumps({
                "type": "PLANNER_RESPONSE", "created_at": "2026-11-21T04:10:00Z",
                "model": "gemini-4-neon-medium", "input_tokens": 45_000, "cache_read_tokens": 5_000,
                "output_tokens": 200,
            }),
            json.dumps({
                "type": "PLANNER_RESPONSE", "created_at": "2026-11-21T05:15:00Z",
                "model": "gemini-4-neon-medium", "input_tokens": 48_000, "cache_read_tokens": 2_000,
                "output_tokens": 200,
            }),
        ]
        adapter = AntigravityAdapter()
        cursor: dict[str, object] = {}
        r1 = adapter.parse_lines(transcript, batch1, cursor, "testhost")
        r2 = adapter.parse_lines(transcript, batch2, cursor, "testhost")
        self.assertEqual("subagent", r1[0].agent_role)
        self.assertEqual("conv-sub:step:1", r1[0].request_id)
        self.assertEqual("conv-sub:step:2", r2[0].request_id)
        # 10m gap is within Google's 60m subagent TTL with cache_write=0 -> "implicit_eviction".
        self.assertTrue(r2[0].cache_miss)
        self.assertEqual("implicit_eviction", r2[0].cache_miss_reason)
        # 65m gap exceeds Google's 60m subagent TTL -> "wake_after_ttl".
        self.assertTrue(r2[1].cache_miss)
        self.assertEqual("wake_after_ttl", r2[1].cache_miss_reason)

    def test_antigravity_t3_role_is_authoritative_and_text_matches_only_explicit_headers(self) -> None:
        from unittest import mock

        from tokenfather.adapters.antigravity import T3ThreadInfo

        logs_dir = (self.tmp / ".t3" / "userdata" / "providers" / "antigravity" / "abc" / "brain" / "conv-main"
                    / ".system_generated" / "logs")
        logs_dir.mkdir(parents=True)
        transcript = logs_dir / "transcript.jsonl"
        lines = [
            json.dumps({
                "type": "SYSTEM_MESSAGE", "created_at": "2026-11-21T04:00:00Z",
                "content": "<subagents>\nYou can invoke a subagent using invoke_subagent.\n</subagents>",
            }),
            json.dumps({
                "type": "USER_INPUT", "created_at": "2026-11-21T04:00:01Z",
                "content": "Please check why the subagent failed yesterday.",
            }),
            json.dumps({
                "type": "PLANNER_RESPONSE", "created_at": "2026-11-21T04:00:05Z",
                "model": "gemini-4-neon-medium", "input_tokens": 1000, "cache_read_tokens": 0, "output_tokens": 50,
            }),
        ]

        # Without T3 metadata: <subagents> docs and incidental mentions stay "main".
        adapter = AntigravityAdapter()
        cursor: dict[str, object] = {}
        recs = adapter.parse_lines(transcript, lines, cursor, "testhost")
        self.assertEqual("main", recs[0].agent_role)

        # Without T3 metadata: explicit header "Act as the implementation sub-agent" -> "subagent".
        sub_lines = [
            json.dumps({
                "type": "USER_INPUT", "created_at": "2026-11-21T04:00:01Z",
                "content": "Act as the implementation sub-agent for this task.",
            }),
            lines[2],
        ]
        recs_sub = adapter.parse_lines(transcript, sub_lines, {}, "testhost")
        self.assertEqual("subagent", recs_sub[0].agent_role)

        # With T3 metadata saying is_subagent=False: overrides stale cursor and even an explicit header.
        fake_index = mock.Mock()
        fake_index.lookup.return_value = T3ThreadInfo(
            thread_id="t3-main-1", workspace="/Users/test/fathers", is_subagent=False,
        )
        with mock.patch.object(adapter, "_get_t3_index", return_value=fake_index):
            recs_t3_main = adapter.parse_lines(
                transcript, sub_lines, {"agent_role": "subagent"}, "testhost",
            )
            self.assertEqual("main", recs_t3_main[0].agent_role)

        # With T3 metadata saying is_subagent=True: authoritative "subagent".
        fake_index.lookup.return_value = T3ThreadInfo(
            thread_id="t3-sub-1", workspace="/Users/test/fathers", is_subagent=True,
        )
        with mock.patch.object(adapter, "_get_t3_index", return_value=fake_index):
            recs_t3_sub = adapter.parse_lines(transcript, lines, {}, "testhost")
            self.assertEqual("subagent", recs_t3_sub[0].agent_role)

    def test_antigravity_load_full_steps_streams_slim_needed_steps_only(self) -> None:
        from tokenfather.adapters import antigravity

        load_full_steps = antigravity._load_full_steps  # pyright: ignore[reportPrivateUsage]

        logs_dir = (self.tmp / ".t3" / "userdata" / "providers" / "antigravity" / "abc" / "brain" / "conv-full"
                    / ".system_generated" / "logs")
        logs_dir.mkdir(parents=True)
        transcript = logs_dir / "transcript.jsonl"
        full = logs_dir / "transcript_full.jsonl"
        full.write_text(
            "\n".join([
                json.dumps({"step_index": 0, "content": "old content", "tool_output": "x" * 10000}),
                json.dumps({"step_index": 1, "content": "unneeded", "tool_output": "y" * 10000}),
                json.dumps({
                    "step_index": 2,
                    "tool_calls": [{"name": "read_file", "args": {"Path": "/tmp/a.py"}}],
                    "tool_output": "z" * 10000,
                }),
                json.dumps({"step_index": 0, "content": "Worktree: /Users/test/fathers/.claude/worktrees/lane-x"}),
            ]) + "\n",
            encoding="utf-8",
        )

        # Empty needed_steps -> empty dict.
        self.assertEqual({}, load_full_steps(transcript, set()))

        # Only needed steps returned, slimmed to content/tool_calls, last-write-wins for step 0.
        loaded = load_full_steps(transcript, {0, 2})
        self.assertEqual({0, 2}, set(loaded))
        self.assertEqual({"content": "Worktree: /Users/test/fathers/.claude/worktrees/lane-x"}, loaded[0])
        self.assertEqual({"tool_calls": [{"name": "read_file", "args": {"Path": "/tmp/a.py"}}]}, loaded[2])
        self.assertNotIn("tool_output", loaded[2])

    def test_antigravity_role_header_and_waste_detectors(self) -> None:
        logs_dir = (
            self.tmp / ".t3" / "userdata" / "providers" / "antigravity" / "abc" / "brain" / "conv-waste"
            / ".system_generated" / "logs"
        )
        logs_dir.mkdir(parents=True)
        transcript = logs_dir / "transcript.jsonl"
        full_transcript = logs_dir / "transcript_full.jsonl"

        spill_path = (
            "/Users/test/.t3/userdata/providers/antigravity/abc/brain/conv-waste/"
            ".system_generated/steps/12/output.txt"
        )
        target_file = "/Users/test/fathers/tokenfather/spec.md"

        # First USER_INPUT is truncated in transcript.jsonl; full content has Role: specify and subagent header.
        compact_lines = [
            json.dumps({
                "step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-06T10:00:00Z",
                "truncated_fields": ["content"], "content": "Act as a sub-agent...",
            }),
            # Turn 1: initial write_file + spill read + headless update_steps + first failing command.
            json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-06T10:00:05Z",
                "model": "gemini-4-neon-medium", "input_tokens": 10_000, "cache_read_tokens": 0, "output_tokens": 4_000,
                "tool_calls": [
                    {"name": "write_file", "args": {"Path": json.dumps(target_file), "Overwrite": "true"}},
                    {"name": "read_file", "args": {"Path": json.dumps(spill_path)}},
                    {"name": "update_steps", "args": {"steps": "[]"}},
                    {"name": "run_command", "args": {"CommandLine": "\"false\""}},
                ],
            }),
            json.dumps({
                "step_index": 2, "type": "GENERIC", "created_at": "2026-12-06T10:00:06Z",
                "content": "Created At: 2026-12-06T10:00:05Z\nCommand exited with code 1.\n",
            }),
            # Turn 2: repeated overwrite of the SAME path + 2nd and 3rd failing commands -> streak of 3!
            json.dumps({
                "step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-12-06T10:00:10Z",
                "model": "gemini-4-neon-medium", "input_tokens": 2_000, "cache_read_tokens": 10_000,
                "output_tokens": 18_000,
                "tool_calls": [
                    {"name": "write_file", "args": {"Path": json.dumps(target_file), "Overwrite": "true"}},
                    {"name": "run_command", "args": {"CommandLine": "\"false\""}},
                    {"name": "run_command", "args": {"CommandLine": "\"false\""}},
                ],
            }),
            json.dumps({
                "step_index": 4, "type": "GENERIC", "created_at": "2026-12-06T10:00:11Z",
                "content": "Command exited with code 127.\n",
            }),
            json.dumps({
                "step_index": 5, "type": "GENERIC", "created_at": "2026-12-06T10:00:12Z",
                "content": "Command exited with code 2.\n",
            }),
            # A 4th failure in the same streak must NOT double-count the streak.
            json.dumps({
                "step_index": 6, "type": "GENERIC", "created_at": "2026-12-06T10:00:13Z",
                "content": "Command exited with code 1.\n",
            }),
            # Subsequent USER_INPUT with a different Role: must NOT overwrite the first user message's role.
            json.dumps({
                "step_index": 7, "type": "USER_INPUT", "created_at": "2026-12-06T10:00:14Z",
                "content": "Role: critique\nPlease follow up.",
            }),
            # Turn 3: command succeeds (resets streak), second spill read.
            json.dumps({
                "step_index": 8, "type": "PLANNER_RESPONSE", "created_at": "2026-12-06T10:00:15Z",
                "model": "gemini-4-neon-medium", "input_tokens": 1_000, "cache_read_tokens": 12_000,
                "output_tokens": 500,
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": json.dumps(spill_path)}},
                    {"name": "run_command", "args": {"CommandLine": "\"true\""}},
                ],
            }),
            json.dumps({
                "step_index": 9, "type": "GENERIC", "created_at": "2026-12-06T10:00:16Z",
                "content": "Command exited with code 0.\n",
            }),
        ]
        full_lines = [
            json.dumps({
                "step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-06T10:00:00Z",
                "content": "Act as a sub-agent.\nRole: specify (3-ticket batch)\nWorktree: /Users/test/fathers\n",
            }),
        ]
        transcript.write_text("\n".join(compact_lines) + "\n", encoding="utf-8")
        full_transcript.write_text("\n".join(full_lines) + "\n", encoding="utf-8")

        adapter = AntigravityAdapter()
        cursor: dict[str, object] = {}
        recs = adapter.parse_lines(transcript, compact_lines, cursor, "testhost")
        self.assertEqual(3, len(recs))

        # Role attribution: agent_role stays "subagent", task_role is "specify" across all turns.
        for rec in recs:
            self.assertEqual("subagent", rec.agent_role)
            self.assertEqual("specify", rec.task_role)

        # Turn 1: initial write is NOT a same-path rewrite; 1 spill read; 1 headless_ui_calls; 0 streaks.
        self.assertEqual(0, recs[0].same_path_rewrites)
        self.assertEqual(1, recs[0].truncation_spill_reads)
        self.assertEqual(1, recs[0].headless_ui_calls)
        self.assertEqual(0, recs[0].failed_command_streaks)

        # Turn 2: repeated overwrite of target_file -> 1 rewrite; 3rd consecutive failure -> 1 streak.
        self.assertEqual(1, recs[1].same_path_rewrites)
        self.assertEqual(0, recs[1].truncation_spill_reads)
        self.assertEqual(0, recs[1].headless_ui_calls)
        self.assertEqual(1, recs[1].failed_command_streaks)

        # Turn 3: still "specify", 1 spill read, 0 streaks.
        self.assertEqual(1, recs[2].truncation_spill_reads)
        self.assertEqual(0, recs[2].failed_command_streaks)

        # Main session calling update_steps must NOT count as headless_ui_calls.
        main_lines = [
            json.dumps({
                "step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-06T11:00:00Z",
                "content": "Help me debug this.",
            }),
            json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-06T11:00:05Z",
                "model": "gemini-4-neon-medium", "input_tokens": 5_000, "cache_read_tokens": 0, "output_tokens": 200,
                "tool_calls": [{"name": "update_steps", "args": {"steps": "[]"}}],
            }),
        ]
        main_recs = adapter.parse_lines(self.tmp / "main-transcript.jsonl", main_lines, {}, "testhost")
        self.assertEqual("main", main_recs[0].agent_role)
        self.assertEqual("", main_recs[0].task_role)
        self.assertEqual(0, main_recs[0].headless_ui_calls)

        # Incremental batching + malformed cursor resilience:
        # 1. Cross-batch rewrite & cross-batch 3rd failing command streak carry via cursor.
        inc_path = self.tmp / "inc-waste.jsonl"
        inc_cursor: dict[str, object] = {
            "task_role": 123,
            "first_user_seen": "yes",
            "written_paths": [123, "", target_file],
            "failed_cmd_streak": True,
            "pending_failed_cmd_streaks": -5,
        }
        inc_b1 = [
            json.dumps({
                "step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-06T12:00:00Z",
                "content": "Role: audit\nCheck metrics.",
            }),
            json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-06T12:00:05Z",
                "model": "gemini-4-neon-medium", "input_tokens": 2_000, "cache_read_tokens": 0, "output_tokens": 300,
                "tool_calls": [
                    {"name": "write_file", "args": {"Path": json.dumps(target_file), "Overwrite": True}},
                ],
            }),
            json.dumps({"step_index": 2, "type": "GENERIC", "content": "Command exited with code 1.\n"}),
            json.dumps({"step_index": 3, "type": "GENERIC", "content": "Command exited with code 1.\n"}),
        ]
        inc_b2 = [
            # 3rd consecutive failure arrives in batch 2 before the next PLANNER_RESPONSE -> pending streak attached.
            json.dumps({"step_index": 4, "type": "GENERIC", "content": "Command exited with code 1.\n"}),
            json.dumps({
                "step_index": 5, "type": "PLANNER_RESPONSE", "created_at": "2026-12-06T12:00:20Z",
                "model": "gemini-4-neon-medium", "input_tokens": 2_000,
                "cache_read_tokens": 2_000, "output_tokens": 400,
                "tool_calls": [],
            }),
        ]
        r_b1 = adapter.parse_lines(inc_path, inc_b1, inc_cursor, "testhost")
        r_b2 = adapter.parse_lines(inc_path, inc_b2, inc_cursor, "testhost")
        self.assertEqual("audit", r_b1[0].task_role)
        self.assertEqual(1, r_b1[0].same_path_rewrites)
        self.assertEqual(0, r_b1[0].failed_command_streaks)
        self.assertEqual("audit", r_b2[0].task_role)
        self.assertEqual(1, r_b2[0].failed_command_streaks)

    def test_claude_code_and_codex_parse_role_header_from_first_user_message(self) -> None:
        cc_path = self.tmp / "cc-role.jsonl"
        cc_lines = [
            json.dumps({
                "type": "user", "sessionId": "cc-r1", "cwd": "/proj",
                "timestamp": "2026-12-06T10:00:00.000Z",
                "message": {"role": "user", "content": "Role: review (blind cross-review)\nInspect diff."},
            }),
            json.dumps({
                "type": "assistant", "sessionId": "cc-r1", "cwd": "/proj",
                "timestamp": "2026-12-06T10:00:05.000Z",
                "message": {
                    "id": "m1", "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 100, "output_tokens": 50,
                              "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                    "content": [],
                },
            }),
        ]
        cc_recs = ClaudeCodeAdapter().parse_lines(cc_path, cc_lines, {}, "testhost")
        self.assertEqual(1, len(cc_recs))
        self.assertEqual("review", cc_recs[0].task_role)

        cx_path = self.tmp / "rollout-role.jsonl"
        cx_lines = [
            json.dumps({"timestamp": "2026-12-06T10:00:00.000Z", "type": "session_meta",
                        "payload": {"session_id": "cx-r1", "cwd": "/proj"}}),
            json.dumps({"timestamp": "2026-12-06T10:00:01.000Z", "type": "event_msg",
                        "payload": {"type": "user_message", "message": "Role: implement\nBuild feature."}}),
            json.dumps({"timestamp": "2026-12-06T10:00:05.000Z", "type": "token_usage_record",
                        "payload": {"response_id": "r1",
                                    "usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 50}}}),
        ]
        cx_recs = CodexAdapter().parse_lines(cx_path, cx_lines, {}, "testhost")
        self.assertEqual(1, len(cx_recs))
        self.assertEqual("implement", cx_recs[0].task_role)

    def test_codex_skips_preamble_response_items_before_first_user_role(self) -> None:
        cx_path = self.tmp / "rollout-preamble.jsonl"
        cx_lines = [
            json.dumps({"timestamp": "2026-12-06T10:00:00.000Z", "type": "session_meta",
                        "payload": {"session_id": "cx-pre", "cwd": "/proj"}}),
            json.dumps({
                "timestamp": "2026-12-06T10:00:00.100Z", "type": "response_item",
                "payload": {
                    "type": "message", "role": "user",
                    "content": [{
                        "type": "input_text",
                        "text": "# AGENTS.md instructions\n<INSTRUCTIONS>\nRole: scout\n</INSTRUCTIONS>",
                    }],
                },
            }),
            json.dumps({
                "timestamp": "2026-12-06T10:00:00.200Z", "type": "response_item",
                "payload": {
                    "type": "message", "role": "user",
                    "content": [{
                        "type": "input_text",
                        "text": "<environment_context>\n<cwd>/proj</cwd>\n</environment_context>",
                    }],
                },
            }),
            json.dumps({"timestamp": "2026-12-06T10:00:01.000Z", "type": "event_msg",
                        "payload": {"type": "user_message", "message": "Role: implement\nBuild feature."}}),
            json.dumps({"timestamp": "2026-12-06T10:00:05.000Z", "type": "token_usage_record",
                        "payload": {"response_id": "r1",
                                    "usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 50}}}),
        ]
        cx_recs = CodexAdapter().parse_lines(cx_path, cx_lines, {}, "testhost")
        self.assertEqual(1, len(cx_recs))
        self.assertEqual("implement", cx_recs[0].task_role)

    def test_antigravity_failed_command_streaks_system_message_and_non_command_generic(self) -> None:
        adapter = AntigravityAdapter()
        # 1. Three async SYSTEM_MESSAGE command failures trigger a streak of 1.
        async_lines = [
            json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-06T10:00:00Z",
                "model": "gemini-4-neon-medium", "input_tokens": 1_000, "cache_read_tokens": 0, "output_tokens": 100,
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "\"pytest\""}}],
            }),
            json.dumps({
                "step_index": 2, "type": "SYSTEM_MESSAGE", "created_at": "2026-12-06T10:00:06Z",
                "content": 'Task id "t1" finished with result:\nDuration: 6s\nCommand exited with code 1.\n',
            }),
            json.dumps({
                "step_index": 3, "type": "SYSTEM_MESSAGE", "created_at": "2026-12-06T10:00:12Z",
                "content": 'Task id "t2" finished with result:\nDuration: 6s\nCommand exited with code 127.\n',
            }),
            json.dumps({
                "step_index": 4, "type": "SYSTEM_MESSAGE", "created_at": "2026-12-06T10:00:18Z",
                "content": 'Task id "t3" finished with result:\nDuration: 6s\nCommand exited with code 1.\n',
            }),
        ]
        async_recs = adapter.parse_lines(self.tmp / "ag-async.jsonl", async_lines, {}, "testhost")
        self.assertEqual(1, len(async_recs))
        self.assertEqual(1, async_recs[0].failed_command_streaks)

        # 2. Two failing GENERIC commands + one passing SYSTEM_MESSAGE + one GENERIC non-command output quoting
        #    "\nCommand exited with code 1." must yield 0 streaks.
        mixed_lines = [
            json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-06T10:05:00Z",
                "model": "gemini-4-neon-medium", "input_tokens": 1_000, "cache_read_tokens": 0, "output_tokens": 100,
                "tool_calls": [],
            }),
            json.dumps({
                "step_index": 2, "type": "GENERIC", "created_at": "2026-12-06T10:05:01Z",
                "content": "Created At: 2026-12-06T10:05:00Z\nCommand exited with code 1.\n",
            }),
            json.dumps({
                "step_index": 3, "type": "GENERIC", "created_at": "2026-12-06T10:05:02Z",
                "content": "Created At: 2026-12-06T10:05:01Z\nCommand exited with code 1.\n",
            }),
            json.dumps({
                "step_index": 4, "type": "SYSTEM_MESSAGE", "created_at": "2026-12-06T10:05:10Z",
                "content": 'Task id "t-ok" finished with result:\nDuration: 8s\nCommand exited with code 0.\n',
            }),
            json.dumps({
                "step_index": 5, "type": "GENERIC", "created_at": "2026-12-06T10:05:12Z",
                "content": "Showing lines 1-5 of 5\n1: test log\nCommand exited with code 1.\n",
            }),
        ]
        mixed_recs = adapter.parse_lines(self.tmp / "ag-mixed.jsonl", mixed_lines, {}, "testhost")
        self.assertEqual(1, len(mixed_recs))
        self.assertEqual(0, mixed_recs[0].failed_command_streaks)

    def test_extract_task_role_ignores_code_and_fences_and_normalizes_aliases(self) -> None:
        from tokenfather.schema import extract_task_role

        self.assertEqual("", extract_task_role("class A:\n    role: str\n"))
        self.assertEqual("", extract_task_role("```\nRole: implement\n```"))
        self.assertEqual("", extract_task_role("Role: The reviewer should check this."))
        self.assertEqual("review", extract_task_role("**Role:** reviewer\nInspect diff."))
        self.assertEqual("implement", extract_task_role("- Role: implementer\nBuild it."))
        self.assertEqual("specify", extract_task_role("class A:\n    role: str\n\nRole: advisor\n"))
        self.assertEqual("scout", extract_task_role("Please run [Role: scout] on repo."))
        self.assertEqual("critique", extract_task_role("**Role**: critic\nJudge plan."))

    def test_legacy_mid_session_cursor_and_claude_code_is_meta_user_records(self) -> None:
        # 1. Antigravity pre-upgrade mid-session cursor (seen_ids + prev_time, no first_user_seen).
        ag_cursor: dict[str, object] = {
            "seen_ids": ["conv-legacy:step:1"],
            "prev_time": "2026-12-06T10:00:00Z",
        }
        ag_lines = [
            json.dumps({
                "step_index": 2, "type": "USER_INPUT", "created_at": "2026-12-06T10:01:00Z",
                "content": "Role: review\nFollow up message.",
            }),
            json.dumps({
                "step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-12-06T10:01:05Z",
                "model": "gemini-4-neon-medium", "input_tokens": 1_000, "cache_read_tokens": 0, "output_tokens": 100,
            }),
        ]
        ag_recs = AntigravityAdapter().parse_lines(self.tmp / "ag-legacy.jsonl", ag_lines, ag_cursor, "testhost")
        self.assertEqual(1, len(ag_recs))
        self.assertEqual("", ag_recs[0].task_role)

        # 2. Claude Code pre-upgrade mid-session cursor.
        cc_cursor: dict[str, object] = {"seen_ids": ["m0"], "prev_time": "2026-12-06T10:00:00.000Z"}
        cc_lines = [
            json.dumps({
                "type": "user", "sessionId": "cc-leg", "cwd": "/proj",
                "timestamp": "2026-12-06T10:01:00.000Z",
                "message": {"role": "user", "content": "Role: review\nFollow up."},
            }),
            json.dumps({
                "type": "assistant", "sessionId": "cc-leg", "cwd": "/proj",
                "timestamp": "2026-12-06T10:01:05.000Z",
                "message": {
                    "id": "m1", "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 100, "output_tokens": 50,
                              "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                    "content": [],
                },
            }),
        ]
        cc_recs = ClaudeCodeAdapter().parse_lines(self.tmp / "cc-legacy.jsonl", cc_lines, cc_cursor, "testhost")
        self.assertEqual("", cc_recs[0].task_role)

        # 3. Claude Code leading isMeta=True user record must NOT latch first_user_seen.
        cc_meta_lines = [
            json.dumps({
                "type": "user", "isMeta": True, "sessionId": "cc-meta", "cwd": "/proj",
                "timestamp": "2026-12-06T10:00:00.000Z",
                "message": {"role": "user", "content": "<local-command-caveat>Caveat</local-command-caveat>"},
            }),
            json.dumps({
                "type": "user", "sessionId": "cc-meta", "cwd": "/proj",
                "timestamp": "2026-12-06T10:00:01.000Z",
                "message": {"role": "user", "content": "Role: review\nInspect diff."},
            }),
            cc_lines[1],
        ]
        cc_meta_recs = ClaudeCodeAdapter().parse_lines(self.tmp / "cc-meta.jsonl", cc_meta_lines, {}, "testhost")
        self.assertEqual("review", cc_meta_recs[0].task_role)

        # 4. Codex pre-upgrade mid-session cursor.
        cx_cursor: dict[str, object] = {"seen_ids": ["r0"], "prev_time": "2026-12-06T10:00:00.000Z"}
        cx_lines = [
            json.dumps({"timestamp": "2026-12-06T10:01:00.000Z", "type": "event_msg",
                        "payload": {"type": "user_message", "message": "Role: review\nFollow up."}}),
            json.dumps({"timestamp": "2026-12-06T10:01:05.000Z", "type": "token_usage_record",
                        "payload": {"response_id": "r1",
                                    "usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 50}}}),
        ]
        cx_recs = CodexAdapter().parse_lines(self.tmp / "cx-legacy.jsonl", cx_lines, cx_cursor, "testhost")
        self.assertEqual("", cx_recs[0].task_role)

    def test_claude_code_t3_delegated_subagent_via_sqlite_and_header_fallback(self) -> None:
        db_path = self.tmp / ".t3" / "userdata" / "statev2.sqlite"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path)
        try:
            conn.executescript(
                """
                CREATE TABLE projection_projects (
                    project_id TEXT PRIMARY KEY,
                    workspace_root TEXT NOT NULL
                );
                CREATE TABLE orchestration_v2_projection_threads (
                    thread_id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE orchestration_v2_projection_provider_threads (
                    provider_thread_id TEXT PRIMARY KEY,
                    thread_id TEXT,
                    provider TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                """
            )
            conn.execute("INSERT INTO projection_projects VALUES (?, ?)", ("p1", "/Users/test/fathers"))
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?)",
                ("thread:delegated-task:cc-sub-1", "p1", json.dumps({"lineage": {"relationshipToParent": "subagent"}})),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?)",
                ("thread:delegated-task:cc-sub-2", "p1", json.dumps({"lineage": {"relationshipToParent": "subagent"}})),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?)",
                ("thread-cc-main", "p1", json.dumps({"lineage": {"relationshipToParent": None}})),
            )
            # Matches ticket contract (provider='claude-code') and live T3 schema (provider='claudeAgent').
            conn.execute(
                "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
                (
                    "pt-cc-1",
                    "thread:delegated-task:cc-sub-1",
                    "claude-code",
                    json.dumps({"nativeThreadRef": {"driver": "claude-code", "nativeId": "70ffb942-0001"}}),
                ),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
                (
                    "pt-cc-2",
                    "thread:delegated-task:cc-sub-2",
                    "claudeAgent",
                    json.dumps({"nativeThreadRef": {"driver": "claudeAgent", "nativeId": "41d50f1a-0002"}}),
                ),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
                (
                    "pt-cc-main",
                    "thread-cc-main",
                    "claude-code",
                    json.dumps({"nativeThreadRef": {"driver": "claude-code", "nativeId": "main-uuid-0003"}}),
                ),
            )
            conn.commit()
        finally:
            conn.close()

        proj_dir = self.tmp / ".claude" / "projects" / "-Users-test-fathers"
        proj_dir.mkdir(parents=True)

        # 1. T3 SQLite (provider='claude-code', is_subagent=True) on top-level <uuid>.jsonl:
        #    marks agent_role="subagent", applies 5m subagent TTL (not 60m main TTL), and uses "short" fallback bucket.
        sub1_path = proj_dir / "70ffb942-0001.jsonl"
        sub1_lines = [
            json.dumps({
                "type": "user", "sessionId": "70ffb942-0001", "cwd": "/Users/test/fathers",
                "timestamp": "2026-12-06T10:00:00.000Z",
                "message": {
                    "role": "user",
                    "content": "[T3 Code: this message came through T3 Code's tools]\n\nDo the work.",
                },
            }),
            json.dumps({
                "type": "assistant", "sessionId": "70ffb942-0001", "cwd": "/Users/test/fathers",
                "timestamp": "2026-12-06T10:00:05.000Z",
                "message": {
                    "id": "m1", "model": "claude-opus-5-5",
                    "usage": {
                        "input_tokens": 100, "output_tokens": 200,
                        "cache_read_input_tokens": 0, "cache_creation_input_tokens": 45_000,
                    },
                    "content": [],
                },
            }),
            # Turn 2 after 400s (> 5m subagent TTL, < 60m main TTL): rewrites 42K of 45K -> wake_after_ttl.
            json.dumps({
                "type": "assistant", "sessionId": "70ffb942-0001", "cwd": "/Users/test/fathers",
                "timestamp": "2026-12-06T10:06:45.000Z",
                "message": {
                    "id": "m2", "model": "claude-opus-5-5",
                    "usage": {
                        "input_tokens": 50, "output_tokens": 150,
                        "cache_read_input_tokens": 3_000, "cache_creation_input_tokens": 42_000,
                    },
                    "content": [],
                },
            }),
        ]
        adapter = ClaudeCodeAdapter()
        recs1 = adapter.parse_lines(sub1_path, sub1_lines, {}, "testhost")
        self.assertEqual(2, len(recs1))
        self.assertEqual("subagent", recs1[0].agent_role)
        self.assertEqual("subagent", recs1[0].agent_type)
        self.assertEqual({"short": 45_000}, recs1[0].cache_write_ttl_buckets)
        self.assertEqual("subagent", recs1[1].agent_role)
        self.assertTrue(recs1[1].cache_miss)
        self.assertEqual("wake_after_ttl", recs1[1].cache_miss_reason)

        # 2. T3 SQLite with live provider='claudeAgent' also classifies as subagent, even on a legacy cursor.
        sub2_path = proj_dir / "41d50f1a-0002.jsonl"
        legacy_cursor: dict[str, object] = {"seen_ids": ["m0"], "prev_time": "2026-12-06T09:59:00.000Z"}
        recs2 = adapter.parse_lines(sub2_path, [sub1_lines[1]], legacy_cursor, "testhost")
        self.assertEqual(1, len(recs2))
        self.assertEqual("subagent", recs2[0].agent_role)

        # 3. T3 SQLite authoritative is_subagent=False overrides stale cursor and explicit header.
        main_path = proj_dir / "main-uuid-0003.jsonl"
        header_lines = [
            json.dumps({
                "type": "user", "sessionId": "main-uuid-0003", "cwd": "/Users/test/fathers",
                "timestamp": "2026-12-06T10:00:00.000Z",
                "message": {
                    "role": "user",
                    "content": "[T3 Code: ...]\n\nAct as the implementation sub-agent for this task.",
                },
            }),
            sub1_lines[1],
        ]
        recs_main = adapter.parse_lines(main_path, header_lines, {"agent_role": "subagent"}, "testhost")
        self.assertEqual("main", recs_main[0].agent_role)
        self.assertEqual("main", recs_main[0].agent_type)

        # 4. Native */subagents/*.jsonl precedence beats T3 SQLite even if T3 reports is_subagent=False.
        native_dir = proj_dir / "sess-parent" / "subagents"
        native_dir.mkdir(parents=True)
        native_path = native_dir / "main-uuid-0003.jsonl"
        (native_dir / "main-uuid-0003.meta.json").write_text(json.dumps({"agentType": "Explore"}), encoding="utf-8")
        recs_native = adapter.parse_lines(native_path, [sub1_lines[1]], {}, "testhost")
        self.assertEqual("subagent", recs_native[0].agent_role)
        self.assertEqual("Explore", recs_native[0].agent_type)

        # 5. Missing/corrupt T3 SQLite fails open: SUBAGENT_HEADER_RE classifies first user message and persists
        #    across incremental batches, while incidental mentions and malformed/legacy cursors stay "main".
        corrupt_db = self.tmp / "corrupt-t3.sqlite"
        corrupt_db.write_text("not-sqlite", encoding="utf-8")
        fail_open_adapter = ClaudeCodeAdapter(t3_db_path=corrupt_db)

        fallback_path = proj_dir / "no-t3-sub-0004.jsonl"
        inc_cursor: dict[str, object] = {"agent_role": 123}
        r_b1 = fail_open_adapter.parse_lines(fallback_path, header_lines, inc_cursor, "testhost")
        r_b2 = fail_open_adapter.parse_lines(fallback_path, [sub1_lines[2]], inc_cursor, "testhost")
        self.assertEqual("subagent", r_b1[0].agent_role)
        self.assertEqual("subagent", r_b2[0].agent_role)
        self.assertEqual("subagent", inc_cursor["agent_role"])

        # Incidental mention of "subagent" stays "main".
        incidental_lines = [
            json.dumps({
                "type": "user", "sessionId": "incidental-1", "cwd": "/Users/test/fathers",
                "timestamp": "2026-12-06T10:00:00.000Z",
                "message": {"role": "user", "content": "Please check why the subagent failed yesterday."},
            }),
            sub1_lines[1],
        ]
        r_inc = fail_open_adapter.parse_lines(proj_dir / "incidental-1.jsonl", incidental_lines, {}, "testhost")
        self.assertEqual("main", r_inc[0].agent_role)

        # Legacy mid-session cursor without T3 SQLite does not flip agent_role on a later user message.
        leg_no_t3: dict[str, object] = {"seen_ids": ["m0"], "prev_time": "2026-12-06T09:59:00.000Z"}
        r_leg = fail_open_adapter.parse_lines(proj_dir / "legacy-no-t3.jsonl", header_lines, leg_no_t3, "testhost")
        self.assertEqual("main", r_leg[0].agent_role)

        # Mocked T3 index lookup directly on adapter also works cleanly.
        from tokenfather.adapters.t3 import T3ThreadInfo

        fake_index = mock.Mock()
        fake_index.lookup.return_value = T3ThreadInfo(
            thread_id="thread:delegated-task:mocked",
            workspace="/Users/test/fathers",
            is_subagent=True,
        )
        with mock.patch.object(fail_open_adapter, "_get_t3_index", return_value=fake_index):
            r_mock = fail_open_adapter.parse_lines(
                proj_dir / "mocked-uuid.jsonl", [sub1_lines[0], sub1_lines[1]], {}, "testhost",
            )
            self.assertEqual("subagent", r_mock[0].agent_role)

    def test_codex_t3_delegated_subagent_via_sqlite_and_header_fallback(self) -> None:
        db_path = self.tmp / ".t3" / "userdata" / "statev2.sqlite"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path)
        try:
            conn.executescript(
                """
                CREATE TABLE projection_projects (
                    project_id TEXT PRIMARY KEY,
                    workspace_root TEXT NOT NULL
                );
                CREATE TABLE orchestration_v2_projection_threads (
                    thread_id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE orchestration_v2_projection_provider_threads (
                    provider_thread_id TEXT PRIMARY KEY,
                    thread_id TEXT,
                    provider TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                """
            )
            conn.execute("INSERT INTO projection_projects VALUES (?, ?)", ("p1", "/Users/test/fathers"))
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?)",
                ("thread:delegated-task:cx-sub-1", "p1", json.dumps({"lineage": {"relationshipToParent": "subagent"}})),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?)",
                ("thread-cx-main", "p1", json.dumps({"lineage": {"relationshipToParent": None}})),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
                (
                    "pt-cx-1",
                    "thread:delegated-task:cx-sub-1",
                    "codex",
                    json.dumps({"nativeThreadRef": {"driver": "codex", "nativeId": "01a1ff40-0001"}}),
                ),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
                (
                    "pt-cx-main",
                    "thread-cx-main",
                    "codex",
                    json.dumps({"nativeThreadRef": {"driver": "codex", "nativeId": "01a1ff40-0002"}}),
                ),
            )
            conn.commit()
        finally:
            conn.close()

        sess_dir = self.tmp / ".codex" / "sessions" / "2026" / "12" / "07"
        sess_dir.mkdir(parents=True)

        # 1. T3 SQLite discovered via .codex ancestry matches session_meta.session_id -> "subagent".
        sub_rollout = sess_dir / "rollout-2026-12-07T01-00-00-01a1ff40-0001.jsonl"
        sub_lines = [
            json.dumps({
                "timestamp": "2026-12-07T01:00:00.000Z", "type": "session_meta",
                "payload": {"session_id": "01a1ff40-0001", "cwd": "/Users/test/fathers"},
            }),
            json.dumps({
                "timestamp": "2026-12-07T01:00:01.000Z", "type": "event_msg",
                "payload": {"type": "user_message", "message": "Do the work."},
            }),
            json.dumps({
                "timestamp": "2026-12-07T01:00:05.000Z", "type": "token_usage_record",
                "payload": {"response_id": "resp-1", "usage": {"input_tokens": 100, "output_tokens": 50}},
            }),
        ]
        adapter = CodexAdapter()
        recs_sub = adapter.parse_lines(sub_rollout, sub_lines, {}, "testhost")
        self.assertEqual(1, len(recs_sub))
        self.assertEqual("subagent", recs_sub[0].agent_role)

        # 2. Without session_meta in batch, rollout filename UUID suffix still resolves via T3 SQLite.
        recs_suffix = adapter.parse_lines(sub_rollout, [sub_lines[2]], {}, "testhost")
        self.assertEqual(1, len(recs_suffix))
        self.assertEqual("subagent", recs_suffix[0].agent_role)

        # 3. T3 SQLite authoritative is_subagent=False overrides stale cursor and explicit subagent header.
        main_rollout = sess_dir / "rollout-2026-12-07T01-10-00-01a1ff40-0002.jsonl"
        main_lines = [
            json.dumps({
                "timestamp": "2026-12-07T01:10:00.000Z", "type": "session_meta",
                "payload": {"session_id": "01a1ff40-0002", "cwd": "/Users/test/fathers"},
            }),
            json.dumps({
                "timestamp": "2026-12-07T01:10:01.000Z", "type": "event_msg",
                "payload": {"type": "user_message", "message": "Act as the implementation sub-agent for this task."},
            }),
            json.dumps({
                "timestamp": "2026-12-07T01:10:05.000Z", "type": "token_usage_record",
                "payload": {"response_id": "resp-2", "usage": {"input_tokens": 100, "output_tokens": 50}},
            }),
        ]
        recs_main = adapter.parse_lines(main_rollout, main_lines, {"agent_role": "subagent"}, "testhost")
        self.assertEqual("main", recs_main[0].agent_role)

        # 4. Corrupt/missing T3 DB fails open: first-user SUBAGENT_HEADER_RE classifies and persists across batches;
        #    malformed cursor values are ignored rather than coerced with str(...).
        corrupt_db = self.tmp / "corrupt-codex-t3.sqlite"
        corrupt_db.write_text("not-sqlite", encoding="utf-8")
        fail_open = CodexAdapter(t3_db_path=corrupt_db)
        fallback_rollout = sess_dir / "rollout-2026-12-07T02-00-00-local-only.jsonl"
        bad_cursor: dict[str, object] = {"agent_role": 123, "session_id": True, "cwd": 456, "model": 789}
        b1 = [
            json.dumps({
                "timestamp": "2026-12-07T02:00:00.000Z", "type": "response_item",
                "payload": {
                    "type": "message", "role": "user",
                    "content": [{"type": "input_text", "text": "You are a research subagent."}],
                },
            }),
            json.dumps({
                "timestamp": "2026-12-07T02:00:05.000Z", "type": "token_usage_record",
                "payload": {"response_id": "resp-3", "usage": {"input_tokens": 100, "output_tokens": 50}},
            }),
        ]
        b2 = [
            json.dumps({
                "timestamp": "2026-12-07T02:01:00.000Z", "type": "token_usage_record",
                "payload": {"response_id": "resp-4", "usage": {"input_tokens": 100, "output_tokens": 50}},
            }),
        ]
        r_b1 = fail_open.parse_lines(fallback_rollout, b1, bad_cursor, "testhost")
        r_b2 = fail_open.parse_lines(fallback_rollout, b2, bad_cursor, "testhost")
        self.assertEqual("subagent", r_b1[0].agent_role)
        self.assertEqual("subagent", r_b2[0].agent_role)
        self.assertEqual(fallback_rollout.stem, r_b1[0].session_id)
        self.assertEqual("", r_b1[0].project)
        self.assertEqual("", r_b1[0].model)

    def test_antigravity_and_claude_code_strict_cursor_and_meta_types(self) -> None:
        # 1. Antigravity malformed cursor & metadata.json: no str(...) coercions, invalid agent_role falls back to main.
        logs_dir = (
            self.tmp / ".t3" / "userdata" / "providers" / "antigravity" / "h1"
            / "brain" / "conv-malformed" / ".system_generated" / "logs"
        )
        logs_dir.mkdir(parents=True)
        (logs_dir.parent.parent / "metadata.json").write_text(
            json.dumps({"agent_role": True, "role": 123, "cwd": 456, "workspace": False, "agent_type": 789}),
            encoding="utf-8",
        )
        ag_path = logs_dir / "transcript.jsonl"
        ag_lines = [
            json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-07T01:00:00Z",
                "model": "gemini-4-neon-medium", "input_tokens": 1_000, "cache_read_tokens": 0, "output_tokens": 100,
            }),
        ]
        ag_cursor: dict[str, object] = {
            "agent_role": 123,
            "conv_id": True,
            "session_id": 456,
            "cwd": 789,
            "explicit_cwd": False,
            "agent_type": 999,
            "seen_ids": [123, "existing-id"],
            "prev_time": 12345,
            "prev_model": True,
        }
        ag_recs = AntigravityAdapter().parse_lines(ag_path, ag_lines, ag_cursor, "testhost")
        self.assertEqual(1, len(ag_recs))
        self.assertEqual("main", ag_recs[0].agent_role)
        self.assertEqual("antigravity", ag_recs[0].agent_type)
        self.assertEqual("conv-malformed", ag_recs[0].session_id)
        self.assertEqual("conv-malformed", ag_recs[0].agent_id)
        self.assertEqual("", ag_recs[0].project)
        self.assertEqual("main", ag_cursor["agent_role"])

        # Non-canonical string agent_role in cursor also falls back to "main".
        ag_recs2 = AntigravityAdapter().parse_lines(ag_path, ag_lines, {"agent_role": "bogus"}, "testhost")
        self.assertEqual("main", ag_recs2[0].agent_role)

        # Non-bool compacted/prefix_mutated cursor fields and non-str metadata model/thought_level are rejected.
        (logs_dir.parent.parent / "metadata.json").write_text(
            json.dumps({"model": 123, "thought_level": True}),
            encoding="utf-8",
        )
        ag_cold_lines = [
            json.dumps({
                "step_index": 2, "type": "PLANNER_RESPONSE", "created_at": "2026-12-07T01:01:00Z",
                "input_tokens": 50_000, "cache_read_tokens": 0, "output_tokens": 100,
            }),
        ]
        ag_cold_cursor: dict[str, object] = {
            "compacted": "false",
            "prefix_mutated": 123,
            "prev_time": "2026-12-07T01:00:00Z",
            "prev_context_tokens": 50_000,
        }
        ag_recs3 = AntigravityAdapter().parse_lines(ag_path, ag_cold_lines, ag_cold_cursor, "testhost")
        self.assertEqual(1, len(ag_recs3))
        self.assertEqual("", ag_recs3[0].model)
        self.assertEqual("", ag_recs3[0].effort)
        self.assertEqual("implicit_eviction", ag_recs3[0].cache_miss_reason)

        # 2. Claude Code malformed cursor: cwd and session_id refuse non-str values.
        cc_path = self.tmp / "cc-strict.jsonl"
        cc_lines = [
            json.dumps({
                "type": "assistant", "timestamp": "2026-12-07T01:00:00.000Z",
                "message": {
                    "id": "m1", "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 100, "output_tokens": 50,
                              "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                    "content": [],
                },
            }),
        ]
        cc_cursor: dict[str, object] = {"cwd": 123, "session_id": True, "agent_role": 456, "prev_time": 999}
        cc_recs = ClaudeCodeAdapter().parse_lines(cc_path, cc_lines, cc_cursor, "testhost")
        self.assertEqual(1, len(cc_recs))
        self.assertEqual("", cc_recs[0].project)
        self.assertEqual("cc-strict", cc_recs[0].session_id)
        self.assertEqual("main", cc_recs[0].agent_role)

    def test_codex_t3_workspace_fallback_when_cwd_empty(self) -> None:
        db_path = self.tmp / ".t3" / "userdata" / "statev2.sqlite"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path)
        try:
            conn.executescript(
                """
                CREATE TABLE projection_projects (
                    project_id TEXT PRIMARY KEY,
                    workspace_root TEXT NOT NULL
                );
                CREATE TABLE orchestration_v2_projection_threads (
                    thread_id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE orchestration_v2_projection_provider_threads (
                    provider_thread_id TEXT PRIMARY KEY,
                    thread_id TEXT,
                    provider TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                """
            )
            conn.execute("INSERT INTO projection_projects VALUES (?, ?)", ("p1", "/Users/test/fathers"))
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?)",
                (
                    "thread:delegated-task:cx-wt",
                    "p1",
                    json.dumps({
                        "worktreePath": "/Users/test/fathers/.claude/worktrees/lane-cx-wt",
                        "lineage": {"relationshipToParent": "subagent"},
                    }),
                ),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?)",
                (
                    "thread:delegated-task:cx-ignored",
                    "p1",
                    json.dumps({
                        "worktreePath": "/Users/test/mastack",
                        "lineage": {"relationshipToParent": "subagent"},
                    }),
                ),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
                (
                    "pt-cx-wt",
                    "thread:delegated-task:cx-wt",
                    "codex",
                    json.dumps({"nativeThreadRef": {"driver": "codex", "nativeId": "01a1ff40-wt01"}}),
                ),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
                (
                    "pt-cx-ign",
                    "thread:delegated-task:cx-ignored",
                    "codex",
                    json.dumps({"nativeThreadRef": {"driver": "codex", "nativeId": "01a1ff40-ign1"}}),
                ),
            )
            conn.commit()
        finally:
            conn.close()

        sess_dir = self.tmp / ".codex" / "sessions" / "2026" / "12" / "07"
        sess_dir.mkdir(parents=True)
        adapter = CodexAdapter()

        # 1. Empty cwd in session_meta falls back to t3_info.workspace and preserves native session_id.
        wt_rollout = sess_dir / "rollout-2026-12-07T03-00-00-01a1ff40-wt01.jsonl"
        wt_lines = [
            json.dumps({
                "timestamp": "2026-12-07T03:00:00.000Z", "type": "session_meta",
                "payload": {"session_id": "01a1ff40-wt01", "cwd": ""},
            }),
            json.dumps({
                "timestamp": "2026-12-07T03:00:05.000Z", "type": "token_usage_record",
                "payload": {"response_id": "resp-wt-1", "usage": {"input_tokens": 100, "output_tokens": 50}},
            }),
        ]
        cursor: dict[str, object] = {}
        recs_wt = adapter.parse_lines(wt_rollout, wt_lines, cursor, "testhost")
        self.assertEqual(1, len(recs_wt))
        self.assertEqual("01a1ff40-wt01", recs_wt[0].session_id)
        self.assertEqual("subagent", recs_wt[0].agent_role)
        self.assertEqual("/Users/test/fathers/.claude/worktrees/lane-cx-wt", recs_wt[0].project)
        self.assertEqual("/Users/test/fathers/.claude/worktrees/lane-cx-wt", cursor["cwd"])

        # 2. Without session_meta, rollout filename suffix resolves t3_info.workspace fallback.
        recs_no_meta = adapter.parse_lines(wt_rollout, [wt_lines[1]], {}, "testhost")
        self.assertEqual(1, len(recs_no_meta))
        self.assertEqual("/Users/test/fathers/.claude/worktrees/lane-cx-wt", recs_no_meta[0].project)

        # 3. Explicit non-empty cwd in session_meta takes precedence over t3_info.workspace.
        explicit_lines = [
            json.dumps({
                "timestamp": "2026-12-07T03:05:00.000Z", "type": "session_meta",
                "payload": {"session_id": "01a1ff40-wt01", "cwd": "/Users/test/explicit-repo"},
            }),
            wt_lines[1],
        ]
        recs_explicit = adapter.parse_lines(wt_rollout, explicit_lines, {}, "testhost")
        self.assertEqual("/Users/test/explicit-repo", recs_explicit[0].project)

        # 4. Ignored T3 workspace path (e.g. ~/mastack) is NOT adopted when cwd is empty.
        ign_rollout = sess_dir / "rollout-2026-12-07T03-10-00-01a1ff40-ign1.jsonl"
        ign_lines = [
            json.dumps({
                "timestamp": "2026-12-07T03:10:00.000Z", "type": "session_meta",
                "payload": {"session_id": "01a1ff40-ign1", "cwd": ""},
            }),
            json.dumps({
                "timestamp": "2026-12-07T03:10:05.000Z", "type": "token_usage_record",
                "payload": {"response_id": "resp-ign-1", "usage": {"input_tokens": 100, "output_tokens": 50}},
            }),
        ]
        recs_ign = adapter.parse_lines(ign_rollout, ign_lines, {}, "testhost")
        self.assertEqual(1, len(recs_ign))
        self.assertEqual("", recs_ign[0].project)

    def test_claude_code_rejects_non_string_external_fields(self) -> None:
        sub_dir = self.tmp / ".claude" / "projects" / "-Users-test-proj" / "sess-strict" / "subagents"
        sub_dir.mkdir(parents=True)
        transcript = sub_dir / "agent-strict.jsonl"
        (sub_dir / "agent-strict.meta.json").write_text(
            json.dumps({"agentType": 123, "pickedEffortModel": "claude-meta-model"}),
            encoding="utf-8",
        )
        base_usage = {"input_tokens": 100, "output_tokens": 50}
        lines = [
            # Non-string message.id falls through to requestId; non-string cwd/sessionId/model/effort/tool name ignored.
            json.dumps({
                "type": "assistant", "requestId": "req-fallback", "uuid": "u-1",
                "cwd": 999, "sessionId": True, "timestamp": "2026-12-20T10:00:00Z",
                "effort": 789, "perTurnEffort": "high",
                "message": {
                    "id": 123, "model": 456, "usage": base_usage,
                    "content": [
                        {"type": "tool_use", "name": 42, "input": {"command": 99}},
                        {"type": "tool_use", "name": "Read", "input": {}},
                    ],
                },
            }),
            # All ID candidates non-string -> line skipped.
            json.dumps({
                "type": "assistant", "requestId": True, "uuid": ["u-2"],
                "timestamp": "2026-12-20T10:00:05Z",
                "message": {"id": 123, "model": "claude-opus-5-5", "usage": base_usage, "content": []},
            }),
            # Non-string effort/perTurnEffort on first block; streaming update supplies valid perTurnEffort.
            json.dumps({
                "type": "assistant", "timestamp": "2026-12-20T10:00:10Z",
                "effort": 111, "perTurnEffort": False,
                "message": {"id": "m-stream", "model": "claude-opus-5-5", "usage": base_usage, "content": []},
            }),
            json.dumps({
                "type": "assistant", "timestamp": "2026-12-20T10:00:11Z",
                "effort": 222, "perTurnEffort": "low",
                "message": {
                    "id": "m-stream", "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 100, "output_tokens": 80}, "content": [],
                },
            }),
            # Both initial and streaming update have non-string effort/perTurnEffort -> empty string.
            json.dumps({
                "type": "assistant", "timestamp": "2026-12-20T10:00:20Z",
                "effort": 111, "perTurnEffort": False,
                "message": {"id": "m-stream2", "model": "claude-opus-5-5", "usage": base_usage, "content": []},
            }),
            json.dumps({
                "type": "assistant", "timestamp": "2026-12-20T10:00:21Z",
                "effort": 222, "perTurnEffort": True,
                "message": {
                    "id": "m-stream2", "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 100, "output_tokens": 80}, "content": [],
                },
            }),
        ]
        recs = ClaudeCodeAdapter().parse_lines(transcript, lines, {}, "h")
        self.assertEqual(["req-fallback", "m-stream", "m-stream2"], [r.request_id for r in recs])
        r0 = recs[0]
        self.assertEqual("", r0.project)
        self.assertEqual("sess-strict", r0.session_id)
        self.assertEqual("claude-meta-model", r0.model)
        self.assertEqual("high", r0.effort)
        self.assertEqual(["Read"], r0.tools)
        self.assertEqual("low", recs[1].effort)
        self.assertEqual("", recs[2].effort)

        # Corrupt cursor last_entry with non-string fields must not coerce via str().
        corrupt_cursor: dict[str, object] = {
            "seen_ids": ["m-cur"],
            "cwd": "/fallback/cwd",
            "session_id": "fallback-sess",
            "last_entry": {
                "msg_id": "m-cur",
                "timestamp": "2026-12-20T10:01:00Z",
                "cwd": 123,
                "session_id": 456,
                "model": 789,
                "effort": ["high"],
                "usage": {"input_tokens": 55_000, "output_tokens": 10},
                "tools": ["Grep", 42],
                "shell_commands": ["ls", None],
                "compacted": "yes",
                "prev_time": 12345,
                "prev_model": 999,
                "prev_effort": True,
                "prev_context_tokens": 55_000,
            },
        }
        update_line = json.dumps({
            "type": "assistant", "timestamp": "2026-12-20T10:01:05Z",
            "message": {
                "id": "m-cur", "model": "claude-opus-5-5",
                "usage": {"input_tokens": 55_000, "output_tokens": 50}, "content": [],
            },
        })
        cur_recs = ClaudeCodeAdapter().parse_lines(transcript, [update_line], corrupt_cursor, "h")
        self.assertEqual(1, len(cur_recs))
        rc = cur_recs[0]
        self.assertEqual("/fallback/cwd", rc.project)
        self.assertEqual("fallback-sess", rc.session_id)
        self.assertEqual("", rc.model)
        self.assertEqual("", rc.effort)
        self.assertEqual(["Grep"], rc.tools)
        self.assertFalse(rc.cache_miss)


if __name__ == "__main__":
    unittest.main()
