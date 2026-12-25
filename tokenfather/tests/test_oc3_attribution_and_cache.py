"""OC-3 unit tests: T3 SQLite & tool-call attribution, 1:1 LaneIndex, causal cache-miss classifier, and --rebuild."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

from tokenfather import cli
from tokenfather.adapters.antigravity import AntigravityAdapter, T3WorkspaceIndex
from tokenfather.adapters.claude_code import ClaudeCodeAdapter
from tokenfather.adapters.codex import CodexAdapter
from tokenfather.adapters.t3 import load_t3_lane_context
from tokenfather.attribution import LaneIndex, load_lanes
from tokenfather.pricing import load_pricing, load_provider_cache_policies, policy_for_provider
from tokenfather.report import build_report
from tokenfather.schema import (
    RequestRecord,
    classify_unknown_cache_miss,
    detect_cache_miss,
    extract_task_role,
    extract_task_role_from_title,
)
from tokenfather.store import RollupStore


def _create_t3_sqlite(db_path: Path) -> None:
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
        conn.execute(
            "INSERT INTO projection_projects VALUES (?, ?)",
            ("proj-dg", "/Users/test/data-grid"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?)",
            (
                "thread-main-1",
                "proj-dg",
                json.dumps({"worktreePath": None, "lineage": {"relationshipToParent": None}}),
            ),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?)",
            (
                "thread:delegated-task:sub-1",
                "proj-dg",
                json.dumps({
                    "worktreePath": "/Users/test/data-grid/.claude/worktrees/lane-dg1",
                    "lineage": {"relationshipToParent": "subagent"},
                }),
            ),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
            (
                "pt-1",
                "thread-main-1",
                "antigravity",
                json.dumps({"nativeThreadRef": {"driver": "antigravity", "nativeId": "conv-main-1"}}),
            ),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
            (
                "pt-2",
                "thread:delegated-task:sub-1",
                "antigravity",
                json.dumps({"nativeThreadRef": {"driver": "antigravity", "nativeId": "conv-sub-1"}}),
            ),
        )
        conn.commit()
    finally:
        conn.close()


class OC3AttributionAndCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="tokenfather-oc3-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_t3_workspace_index_resolves_threads_and_degrades_gracefully(self) -> None:
        missing = T3WorkspaceIndex.from_sqlite(self.tmp / "missing.sqlite")
        self.assertIsNone(missing.lookup("conv-main-1"))

        corrupt = self.tmp / "corrupt.sqlite"
        corrupt.write_text("not-a-sqlite-db", encoding="utf-8")
        self.assertIsNone(T3WorkspaceIndex.from_sqlite(corrupt).lookup("conv-main-1"))

        db_path = self.tmp / ".t3" / "userdata" / "statev2.sqlite"
        _create_t3_sqlite(db_path)
        idx = T3WorkspaceIndex.from_sqlite(db_path)

        main_info = idx.lookup("conv-main-1")
        self.assertIsNotNone(main_info)
        assert main_info is not None
        self.assertEqual("thread-main-1", main_info.thread_id)
        self.assertEqual("/Users/test/data-grid", main_info.workspace)
        self.assertFalse(main_info.is_subagent)

        sub_info = idx.lookup("conv-sub-1")
        self.assertIsNotNone(sub_info)
        assert sub_info is not None
        self.assertEqual("thread:delegated-task:sub-1", sub_info.thread_id)
        self.assertEqual("/Users/test/data-grid/.claude/worktrees/lane-dg1", sub_info.workspace)
        self.assertTrue(sub_info.is_subagent)

    def test_antigravity_sqlite_unwrapped_args_full_join_and_dynamic_worktree_cwd(self) -> None:
        db_path = self.tmp / ".t3" / "userdata" / "statev2.sqlite"
        _create_t3_sqlite(db_path)

        # Create real git/worktree markers so _infer_repo_root resolves enclosing roots.
        repo_a = self.tmp / "repos" / "sid-kit"
        wt_a = repo_a / ".claude" / "worktrees" / "lane-sk1"
        (wt_a / "src").mkdir(parents=True)
        (wt_a / ".git").write_text("gitdir: ../../.git/worktrees/lane-sk1\n", encoding="utf-8")
        file_a = wt_a / "src" / "button.ts"
        file_a.write_text("export const x = 1;\n", encoding="utf-8")

        repo_b = self.tmp / "repos" / "data-grid"
        wt_b = repo_b / ".claude" / "worktrees" / "lane-dg2"
        (wt_b / "pkg").mkdir(parents=True)
        (wt_b / ".git").write_text("gitdir: ../../.git/worktrees/lane-dg2\n", encoding="utf-8")

        logs_dir = (
            self.tmp / ".t3" / "userdata" / "providers" / "antigravity" / "h1"
            / "antigravity-acp" / "brain" / "conv-main-1" / ".system_generated" / "logs"
        )
        logs_dir.mkdir(parents=True)
        transcript = logs_dir / "transcript.jsonl"
        full_transcript = logs_dir / "transcript_full.jsonl"

        compact_lines = [
            # Turn 1: JSON-stringified tool_calls[].args + ignored /.t3/ path -> T3 SQLite workspace.
            json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-11-28T10:00:00Z",
                "model": "gemini-4-neon-medium", "input_tokens": 35_000, "cache_read_tokens": 0, "output_tokens": 200,
                "tool_calls": [
                    {"name": "run_command", "args": json.dumps({"CommandLine": "pytest -q"})},
                    {"name": "read_file", "args": {"Path": json.dumps("/home/u/.t3/scratch/notes.md")}},
                ],
            }),
            # Turn 2: truncated tool_calls -> joined from transcript_full.jsonl by step_index; switches to wt_a.
            json.dumps({
                "step_index": 2, "type": "PLANNER_RESPONSE", "created_at": "2026-11-28T10:01:00Z",
                "model": "gemini-4-neon-medium", "input_tokens": 5_000,
                "cache_read_tokens": 35_000, "output_tokens": 250,
                "truncated_fields": ["tool_calls"],
                "tool_calls": [],
            }),
            # Turn 3: git -C into wt_b with JSON-encoded string arg -> switches cwd to wt_b + small-read.
            json.dumps({
                "step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-11-28T10:02:00Z",
                "model": "gemini-4-neon-medium", "input_tokens": 4_000,
                "cache_read_tokens": 38_000, "output_tokens": 200,
                "tool_calls": [
                    {
                        "name": "run_command",
                        "args": {"CommandLine": json.dumps(f"git -C {wt_b} status; rg foo pkg/")},
                    },
                ],
            }),
            # Settings change -> prefix_mutated on turn 4.
            json.dumps({
                "step_index": 4, "type": "USER_SETTINGS_CHANGE", "created_at": "2026-11-28T10:02:30Z",
            }),
            json.dumps({
                "step_index": 5, "type": "PLANNER_RESPONSE", "created_at": "2026-11-28T10:03:00Z",
                "model": "gemini-4-neon-medium", "input_tokens": 42_000, "cache_read_tokens": 0, "output_tokens": 200,
                "tool_calls": [],
            }),
        ]
        full_lines = [
            json.dumps({
                "step_index": 2, "type": "PLANNER_RESPONSE", "created_at": "2026-11-28T10:01:00Z",
                "tool_calls": [{"name": "read_file", "args": {"Path": str(file_a)}}],
            }),
        ]
        transcript.write_text("\n".join(compact_lines) + "\n", encoding="utf-8")
        full_transcript.write_text("\n".join(full_lines) + "\n", encoding="utf-8")

        adapter = AntigravityAdapter()
        recs = adapter.parse_lines(transcript, compact_lines, {}, "testhost")
        self.assertEqual(4, len(recs))

        # Turn 1: resolved from statev2.sqlite (no metadata.json on disk).
        self.assertEqual("thread-main-1", recs[0].session_id)
        self.assertEqual("conv-main-1", recs[0].agent_id)
        self.assertEqual("/Users/test/data-grid", recs[0].project)

        # Turn 2: joined from transcript_full.jsonl -> inferred wt_a root + small-read.
        self.assertEqual(str(wt_a), recs[1].project)
        self.assertEqual(["read_file"], recs[1].tools)
        self.assertTrue(recs[1].is_small_read_turn)

        # Turn 3: git -C unwrapped -> switched project to wt_b + small-read shell cmd recovered.
        self.assertEqual(str(wt_b), recs[2].project)
        self.assertTrue(recs[2].is_small_read_turn)

        # Turn 4: USER_SETTINGS_CHANGE -> prefix_mutated; path-less turn reverts to session cwd (no sticking on wt_b).
        self.assertTrue(recs[3].cache_miss)
        self.assertEqual("prefix_mutated", recs[3].cache_miss_reason)
        self.assertEqual("/Users/test/data-grid", recs[3].project)

    def test_antigravity_in_repo_agents_dir_not_ignored_non_git_returns_empty_and_t3_beats_stale_cursor(self) -> None:
        db_path = self.tmp / ".t3" / "userdata" / "statev2.sqlite"
        _create_t3_sqlite(db_path)

        # In-repo .agents/skills file must resolve to its repo root, NOT be dropped by $HOME-anchored ignore.
        repo = self.tmp / "repos" / "fathers"
        skill_file = repo / ".agents" / "skills" / "x.md"
        skill_file.parent.mkdir(parents=True)
        (repo / ".git").mkdir()
        skill_file.write_text("# skill\n", encoding="utf-8")

        logs_dir = (
            self.tmp / ".t3" / "userdata" / "providers" / "antigravity" / "h1"
            / "brain" / "conv-main-1" / ".system_generated" / "logs"
        )
        logs_dir.mkdir(parents=True)
        transcript = logs_dir / "transcript.jsonl"
        lines = [
            json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-11-28T10:00:00Z",
                "model": "gemini-4-neon", "input_tokens": 10_000, "cache_read_tokens": 0, "output_tokens": 100,
                "tool_calls": [{"name": "read_file", "args": {"Path": str(skill_file)}}],
            }),
            # Non-git path must NOT invent /tmp as project; falls back to live T3 workspace.
            json.dumps({
                "step_index": 2, "type": "PLANNER_RESPONSE", "created_at": "2026-11-28T10:01:00Z",
                "model": "gemini-4-neon", "input_tokens": 2_000, "cache_read_tokens": 10_000, "output_tokens": 100,
                "tool_calls": [{"name": "read_file", "args": {"Path": "/tmp/non-repo-scratch.txt"}}],
            }),
        ]
        transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")

        # Stale pre-T3 cursor with conv_id as session_id and stale cwd must NOT defeat live T3 SQLite info.
        stale_cursor: dict[str, object] = {"session_id": "conv-main-1", "cwd": "/stale/old-cwd"}
        recs = AntigravityAdapter().parse_lines(transcript, lines, stale_cursor, "testhost")
        self.assertEqual(2, len(recs))
        self.assertEqual("thread-main-1", recs[0].session_id)
        self.assertEqual(str(repo), recs[0].project)
        self.assertEqual("/Users/test/data-grid", recs[1].project)
        # Cursor cwd retains session workspace, never the transient per-turn repo peek.
        self.assertEqual("/Users/test/data-grid", stale_cursor["cwd"])

    def test_two_native_conversations_sharing_one_t3_thread_keep_distinct_request_ids(self) -> None:
        home = self.tmp / "home-shared-thread"
        db_path = home / ".t3" / "userdata" / "statev2.sqlite"
        _create_t3_sqlite(db_path)
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
                (
                    "pt-shared-2",
                    "thread-main-1",
                    "antigravity",
                    json.dumps({"nativeThreadRef": {"driver": "antigravity", "nativeId": "conv-main-2"}}),
                ),
            )
            conn.commit()
        finally:
            conn.close()

        for conv in ("conv-main-1", "conv-main-2"):
            logs_dir = (
                home / ".t3" / "userdata" / "providers" / "antigravity" / "h1"
                / "brain" / conv / ".system_generated" / "logs"
            )
            logs_dir.mkdir(parents=True)
            (logs_dir / "transcript.jsonl").write_text(json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-11-28T11:00:00Z",
                "model": "gemini-4-neon", "input_tokens": 5_000, "cache_read_tokens": 0, "output_tokens": 100,
            }) + "\n", encoding="utf-8")

        store = RollupStore(self.tmp / "state-shared-thread", events_log=self.tmp / "ev-shared.jsonl")
        summary = store.collect(home=home, lane_dirs=[])
        self.assertEqual(2, summary.new_requests)
        recs = store.read_records()
        self.assertEqual(2, len(recs))
        self.assertEqual({"thread-main-1"}, {r.session_id for r in recs})
        self.assertEqual({"conv-main-1:step:1", "conv-main-2:step:1"}, {r.request_id for r in recs})

    def test_antigravity_system_message_worktree_header_and_truncated_content(self) -> None:
        logs_dir = (
            self.tmp / ".t3" / "userdata" / "providers" / "antigravity" / "h1"
            / "brain" / "conv-sys" / ".system_generated" / "logs"
        )
        logs_dir.mkdir(parents=True)
        transcript = logs_dir / "transcript.jsonl"
        full_transcript = logs_dir / "transcript_full.jsonl"

        wt_dir = "/Users/test/fathers/.claude/worktrees/lane-oc3"
        compact_lines = [
            json.dumps({
                "step_index": 0, "type": "SYSTEM_MESSAGE", "created_at": "2026-11-28T10:00:00Z",
                "truncated_fields": ["content"], "content": "Role: implement ...",
            }),
            json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-11-28T10:00:05Z",
                "model": "gemini-4-neon-medium", "input_tokens": 10_000, "cache_read_tokens": 0, "output_tokens": 100,
                "tool_calls": [],
            }),
        ]
        full_lines = [
            json.dumps({
                "step_index": 0, "type": "SYSTEM_MESSAGE", "created_at": "2026-11-28T10:00:00Z",
                "content": f"You are running as a subagent.\nWorktree: {wt_dir}\n",
            }),
        ]
        transcript.write_text("\n".join(compact_lines) + "\n", encoding="utf-8")
        full_transcript.write_text("\n".join(full_lines) + "\n", encoding="utf-8")

        recs = AntigravityAdapter().parse_lines(transcript, compact_lines, {}, "testhost")
        self.assertEqual(1, len(recs))
        self.assertEqual(wt_dir, recs[0].project)
        self.assertEqual("subagent", recs[0].agent_role)

    def test_lane_index_enforces_1_to_1_uniqueness_and_indexes_review_sessions_and_checkouts(self) -> None:
        lanes_dir = self.tmp / "lanes"
        lanes_dir.mkdir()
        wt1 = self.tmp / "wt" / "lane-alpha"
        wt2 = self.tmp / "wt" / "lane-zeta"
        wt1.mkdir(parents=True)
        wt2.mkdir(parents=True)

        shared_tp = str(self.tmp / "coordinator-transcript.jsonl")
        (lanes_dir / "alpha.json").write_text(json.dumps({
            "id": "alpha", "status": "active", "common_dir": "/Users/test/data-grid/.git",
            "worktree": str(wt1),
            "agents": [{
                "kind": "antigravity",
                "session_id": "coord-sess",
                "thread_id": "coord-thread",
                "subagent_id": "shared-sub",
                "transcript_path": shared_tp,
            }],
        }), encoding="utf-8")
        (lanes_dir / "zeta.json").write_text(json.dumps({
            "id": "zeta", "status": "active", "common_dir": "/Users/test/data-grid/.git",
            "worktree": str(wt2),
            "agents": [{
                "kind": "antigravity",
                "session_id": "coord-sess",
                "thread_id": "coord-thread",
                "subagent_id": "shared-sub",
                "transcript_path": shared_tp,
            }],
        }), encoding="utf-8")
        # Review sidecar with top-level, panel, and delta sessions + checkout.
        (lanes_dir / "alpha.review.json").write_text(json.dumps({
            "lane": "alpha",
            "session": "rev-top-sess",
            "checkout": "/tmp/reviews/alpha-checkout-111",
            "panel": [
                {"member": "fable", "session": "rev-fable-sess"},
                {"member": "carbon", "session": "rev-carbon-sess"},
            ],
            "delta": {
                "session": "rev-delta-sess",
                "checkout": "/tmp/reviews/alpha-delta-checkout-222",
            },
        }), encoding="utf-8")

        idx = LaneIndex(load_lanes([lanes_dir]))
        # Shared coordinator identifiers must NOT enter by_transcript, by_subagent, or by_session.
        self.assertNotIn(shared_tp, idx.by_transcript)
        self.assertNotIn("shared-sub", idx.by_subagent)
        self.assertNotIn("coord-sess", idx.by_session)
        self.assertNotIn("coord-thread", idx.by_session)

        # Reviewer sessions from top-level, panel, and delta ARE indexed.
        for rev_sess in ("rev-top-sess", "rev-fable-sess", "rev-carbon-sess", "rev-delta-sess"):
            self.assertIn(rev_sess, idx.by_session)
            self.assertEqual("alpha", idx.by_session[rev_sess].lane_id)

        def _rec(
            *,
            project: str = "",
            session_id: str = "coord-sess",
            agent_id: str = "shared-sub",
            tp: str = shared_tp,
        ) -> RequestRecord:
            return RequestRecord(
                provider="antigravity", request_id="r", time="2026-11-28T10:00:00Z", day="2026-11-28",
                host="h", project=project, session_id=session_id, agent_id=agent_id,
                agent_role="main", agent_type="antigravity", transcript_path=tp,
                model="gemini-4-neon", effort="medium",
                input_tokens=100, output_tokens=50, cache_read_tokens=0, cache_write_tokens=0,
            )

        # Coordinator turn in wt1 attributes to alpha (not overwritten onto zeta!).
        m1 = idx.match(_rec(project=str(wt1)))
        self.assertIsNotNone(m1)
        assert m1 is not None
        self.assertEqual("alpha", m1.lane_id)

        # Coordinator turn in unrelated repo stays unattributed (None).
        self.assertIsNone(idx.match(_rec(project="/Users/test/unrelated")))

        # Reviewer session matches alpha directly.
        m_rev = idx.match(_rec(project="", session_id="rev-carbon-sess", agent_id="rev-carbon-sess", tp=""))
        self.assertIsNotNone(m_rev)
        assert m_rev is not None
        self.assertEqual("alpha", m_rev.lane_id)

        # Detached review checkout paths (with -delta and leading _audit.) map back to owning lane.
        for co_path in (
            "/var/reviews/zeta-checkout-99999/src/file.ts",
            "/var/reviews/zeta-delta-checkout-12345",
            "/var/reviews/_audit.zeta-checkout-78901",
        ):
            m_co = idx.match(_rec(project=co_path, session_id="other", agent_id="other", tp=""))
            self.assertIsNotNone(m_co, f"expected match for {co_path}")
            assert m_co is not None
            self.assertEqual("zeta", m_co.lane_id)
            self.assertEqual("data-grid", m_co.project)

    def test_detect_cache_miss_table_and_models_toml_provider_ttls(self) -> None:
        models_toml = self.tmp / "models.toml"
        models_toml.write_text(
            "[providers.anthropic]\ncache_ttl_minutes = 60\nsubagent_cache_ttl_minutes = 5\n"
            "[providers.google]\ncache_ttl_minutes = 60\nsubagent_cache_ttl_minutes = 60\n",
            encoding="utf-8",
        )
        policies = load_provider_cache_policies(models_toml)
        anth = policy_for_provider("claude-code", policies)
        goog = policy_for_provider("antigravity", policies)
        self.assertEqual(3600.0, anth.main_ttl_seconds)
        self.assertEqual(300.0, anth.subagent_ttl_seconds)
        self.assertEqual(3600.0, goog.main_ttl_seconds)
        self.assertEqual(3600.0, goog.subagent_ttl_seconds)

        # Warm prefix hit (>= 80% of prev_context_tokens read from cache) + huge fresh tool output -> NOT a miss.
        self.assertEqual(
            (False, ""),
            detect_cache_miss(
                is_first=False, context_tokens=100_000, prev_context_tokens=50_000,
                input_tokens=60_000, cache_read_tokens=40_000, cache_write_tokens=0,
                cache_write_ttl_buckets={}, agent_role="main", gap_seconds=10.0,
                prev_model="m", model="m", compacted=False, policy=goog,
            ),
        )
        # Explicit compaction -> compaction; unmarked cold hit on implicit-cache Google <= ttl -> implicit_eviction.
        self.assertEqual(
            (True, "compaction"),
            detect_cache_miss(
                is_first=False, context_tokens=60_000, prev_context_tokens=100_000,
                input_tokens=55_000, cache_read_tokens=5_000, cache_write_tokens=0,
                cache_write_ttl_buckets={}, agent_role="main", gap_seconds=10.0,
                prev_model="m", model="m", compacted=True, policy=goog,
            ),
        )
        self.assertEqual(
            (True, "implicit_eviction"),
            detect_cache_miss(
                is_first=False, context_tokens=60_000, prev_context_tokens=100_000,
                input_tokens=55_000, cache_read_tokens=5_000, cache_write_tokens=0,
                cache_write_ttl_buckets={}, agent_role="main", gap_seconds=10.0,
                prev_model="m", model="m", compacted=False, policy=goog,
            ),
        )
        # Cold hit on implicit-cache Google subagent at 600s (<= 3600s) with cache_write=0 -> implicit_eviction.
        self.assertEqual(
            (True, "implicit_eviction"),
            detect_cache_miss(
                is_first=False, context_tokens=60_000, prev_context_tokens=55_000,
                input_tokens=55_000, cache_read_tokens=5_000, cache_write_tokens=0,
                cache_write_ttl_buckets={}, agent_role="subagent", gap_seconds=600.0,
                prev_model="m", model="m", compacted=False, policy=goog,
            ),
        )
        # Explicit cache_write > 0 on Google or non-implicit-cache Anthropic within TTL stays "unknown".
        self.assertEqual(
            (True, "unknown"),
            detect_cache_miss(
                is_first=False, context_tokens=60_000, prev_context_tokens=55_000,
                input_tokens=5_000, cache_read_tokens=5_000, cache_write_tokens=50_000,
                cache_write_ttl_buckets={}, agent_role="main", gap_seconds=10.0,
                prev_model="m", model="m", compacted=False, policy=goog,
            ),
        )
        self.assertEqual(
            (True, "unknown"),
            detect_cache_miss(
                is_first=False, context_tokens=60_000, prev_context_tokens=55_000,
                input_tokens=55_000, cache_read_tokens=5_000, cache_write_tokens=0,
                cache_write_ttl_buckets={}, agent_role="main", gap_seconds=60.0,
                prev_model="m", model="m", compacted=False, policy=anth,
            ),
        )
        # Same 600s gap on Anthropic subagent (> 300s) -> wake_after_ttl.
        self.assertEqual(
            (True, "wake_after_ttl"),
            detect_cache_miss(
                is_first=False, context_tokens=60_000, prev_context_tokens=55_000,
                input_tokens=55_000, cache_read_tokens=5_000, cache_write_tokens=0,
                cache_write_ttl_buckets={}, agent_role="subagent", gap_seconds=600.0,
                prev_model="m", model="m", compacted=False, policy=anth,
            ),
        )
        # Main agent after > main_ttl_seconds -> resume.
        self.assertEqual(
            (True, "resume"),
            detect_cache_miss(
                is_first=False, context_tokens=60_000, prev_context_tokens=55_000,
                input_tokens=55_000, cache_read_tokens=5_000, cache_write_tokens=0,
                cache_write_ttl_buckets={}, agent_role="main", gap_seconds=4000.0,
                prev_model="m", model="m", compacted=False, policy=goog,
            ),
        )

    def test_warm_prefix_payload_spike_not_counted_as_miss_across_all_three_adapters(self) -> None:
        # 1. Antigravity across two incremental batches
        ag_path = self.tmp / "ag.jsonl"
        ag_b1 = [json.dumps({
            "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-11-28T10:00:00Z",
            "model": "gemini-4-neon", "input_tokens": 40_000, "cache_read_tokens": 0, "output_tokens": 100,
        })]
        ag_b2 = [json.dumps({
            "step_index": 2, "type": "PLANNER_RESPONSE", "created_at": "2026-11-28T10:00:15Z",
            "model": "gemini-4-neon", "input_tokens": 50_000, "cache_read_tokens": 38_000, "output_tokens": 100,
        })]
        ag_cursor: dict[str, object] = {}
        ag_adapter = AntigravityAdapter()
        ag_adapter.parse_lines(ag_path, ag_b1, ag_cursor, "h")
        ag_r2 = ag_adapter.parse_lines(ag_path, ag_b2, ag_cursor, "h")
        self.assertFalse(ag_r2[0].cache_miss)

        # 2. Claude Code across two incremental batches
        cc_path = self.tmp / "cc.jsonl"
        cc_b1 = [json.dumps({
            "type": "assistant", "sessionId": "s1", "cwd": "/repo", "timestamp": "2026-11-28T10:00:00.000Z",
            "message": {"id": "m1", "model": "claude-opus-5-5",
                        "usage": {"input_tokens": 1_000, "output_tokens": 100,
                                  "cache_read_input_tokens": 0, "cache_creation_input_tokens": 39_000},
                        "content": []},
        })]
        cc_b2 = [json.dumps({
            "type": "assistant", "sessionId": "s1", "cwd": "/repo", "timestamp": "2026-11-28T10:00:15.000Z",
            "message": {"id": "m2", "model": "claude-opus-5-5",
                        "usage": {"input_tokens": 1_000, "output_tokens": 100,
                                  "cache_read_input_tokens": 36_000, "cache_creation_input_tokens": 50_000},
                        "content": []},
        })]
        cc_cursor: dict[str, object] = {}
        cc_adapter = ClaudeCodeAdapter()
        cc_adapter.parse_lines(cc_path, cc_b1, cc_cursor, "h")
        cc_r2 = cc_adapter.parse_lines(cc_path, cc_b2, cc_cursor, "h")
        self.assertFalse(cc_r2[0].cache_miss)

        # 3. Codex across two incremental batches
        cx_path = self.tmp / "rollout-1.jsonl"
        cx_b1 = [
            json.dumps({"timestamp": "2026-11-28T10:00:00.000Z", "type": "session_meta",
                        "payload": {"session_id": "cx1", "cwd": "/repo"}}),
            json.dumps({
                "timestamp": "2026-11-28T10:00:05.000Z",
                "type": "token_usage_record",
                "payload": {
                    "response_id": "r1",
                    "usage": {"input_tokens": 40_000, "cached_input_tokens": 0, "output_tokens": 100},
                },
            }),
        ]
        cx_b2 = [
            json.dumps({
                "timestamp": "2026-11-28T10:00:20.000Z",
                "type": "token_usage_record",
                "payload": {
                    "response_id": "r2",
                    "usage": {"input_tokens": 90_000, "cached_input_tokens": 36_000, "output_tokens": 100},
                },
            }),
        ]
        cx_cursor: dict[str, object] = {}
        cx_adapter = CodexAdapter()
        cx_adapter.parse_lines(cx_path, cx_b1, cx_cursor, "h")
        cx_r2 = cx_adapter.parse_lines(cx_path, cx_b2, cx_cursor, "h")
        self.assertFalse(cx_r2[0].cache_miss)

    def test_collect_rebuild_resets_cursors_rewrites_atomically_and_is_idempotent(self) -> None:
        home = self.tmp / "home"
        state = self.tmp / "state"
        lanes_dir = self.tmp / "lanes"
        lanes_dir.mkdir(parents=True)
        events_log = self.tmp / "events.jsonl"

        ag_dir = (
            home / ".t3" / "userdata" / "providers" / "antigravity" / "h1"
            / "brain" / "conv-rb" / ".system_generated" / "logs"
        )
        ag_dir.mkdir(parents=True)
        (ag_dir / "transcript.jsonl").write_text(json.dumps({
            "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-11-28T12:00:00Z",
            "model": "gemini-4-neon", "input_tokens": 10_000, "cache_read_tokens": 0, "output_tokens": 100,
        }) + "\n", encoding="utf-8")

        store = RollupStore(state, events_log=events_log)
        first = store.collect(home=home, lane_dirs=[lanes_dir])
        self.assertEqual(1, first.new_requests)

        # Plant a historical day whose source transcripts no longer exist, plus add a lane record after initial collect.
        historical_day = state / "daily" / "2020-01-01.jsonl"
        historical_row = (
            '{"v":1,"provider":"codex","request_id":"hist-1","time":"2020-01-01T00:00:00.000Z","day":"2020-01-01",'
            '"transcript_path":"/nonexistent/deleted.jsonl"}\n'
        )
        historical_day.write_text(historical_row, encoding="utf-8")
        events_before = events_log.read_text(encoding="utf-8") if events_log.is_file() else ""

        (lanes_dir / "rb-lane.json").write_text(json.dumps({
            "id": "rb-lane", "status": "active", "common_dir": "/Users/test/fathers/.git",
            "agents": [{"kind": "antigravity", "session_id": "conv-rb"}],
        }), encoding="utf-8")

        rb1 = store.collect(home=home, lane_dirs=[lanes_dir], rebuild=True)
        self.assertEqual(1, rb1.new_requests)
        # Historical days without surviving source transcripts MUST be preserved, and rebuild must not double-count.
        self.assertTrue(historical_day.is_file())
        self.assertEqual(historical_row, historical_day.read_text(encoding="utf-8"))
        events_after = events_log.read_text(encoding="utf-8") if events_log.is_file() else ""
        self.assertEqual(events_before, events_after)

        day_file = state / "daily" / "2026-11-28.jsonl"
        snap1 = day_file.read_text(encoding="utf-8")
        self.assertIn('"lane_id":"rb-lane"', snap1)

        # Consecutive rebuild produces byte-identical output.
        rb2 = store.collect(home=home, lane_dirs=[lanes_dir], rebuild=True)
        self.assertEqual(1, rb2.new_requests)
        snap2 = day_file.read_text(encoding="utf-8")
        self.assertEqual(snap1, snap2)

        # CLI accepts --rebuild cleanly (isolated to test HOME).
        buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"HOME": str(home), "LANEFATHER_STATE": str(lanes_dir)}),
            contextlib.redirect_stdout(buf),
        ):
            rc = cli.main(["collect", "--rebuild", "--state-dir", str(self.tmp / "cli-state"), "--json"])
        self.assertEqual(0, rc)
        payload = json.loads(buf.getvalue())
        self.assertEqual(1, payload["new_requests"])

    def test_lane_index_parses_review_t3_refs_and_specifier_sessions(self) -> None:
        lanes_dir = self.tmp / "lanes-290"
        lanes_dir.mkdir()
        (lanes_dir / "lane-a.json").write_text(json.dumps({
            "id": "lane-a",
            "status": "active",
            "common_dir": "/Users/test/fathers/.git",
            "worktree": None,
            "agents": [],
            "specifier": {
                "path": "/tmp/spec.md",
                "session": "thread:delegated-task:spec-a-1",
                "thread_id": "thread:delegated-task:spec-a-2",
            },
        }), encoding="utf-8")
        (lanes_dir / "lane-b.json").write_text(json.dumps({
            "id": "lane-b",
            "status": "landed",
            "common_dir": "/Users/test/fathers/.git",
            "worktree": None,
            "agents": [],
            "specifier": {
                "session": "t3-thread://v2/ws-uuid/thread:delegated-task:spec-b-uri",
            },
        }), encoding="utf-8")
        (lanes_dir / "lane-a.review.json").write_text(json.dumps({
            "lane": "lane-a",
            "ref": (
                "t3-thread://v2/ws-1/thread%3Adelegated-task%3Arev-top, "
                "t3-thread://v2/ws-1/thread:delegated-task:rev-top2"
            ),
            "recorded": {"ref": "t3-thread://v2/ws-1/thread:delegated-task:rev-rec?tab=diff#top"},
            "panel": [
                {"member": "carbon", "ref": "t3-thread://v2/ws-1/thread:delegated-task:rev-panel"},
                {"member": "bad", "ref": 123},
                {"member": "bad2", "ref": "https://example.com/not-t3"},
                {"member": "bad3", "ref": "t3-thread://v2/"},
                {"member": "bad4", "ref": "t3-thread:///orphan"},
            ],
            "delta": {"ref": "t3-thread://v2/ws-1/thread:delegated-task:rev-delta"},
        }), encoding="utf-8")
        # Overall batch review receipt without top-level "lane":
        # 1-lane covers attributes; 2-lane covers stays ambiguous.
        (lanes_dir / "_overall.one.review.json").write_text(json.dumps({
            "kind": "overall",
            "covers": ["lane-b"],
            "ref": "t3-thread://v2/ws-1/thread%3Adelegated-task%3Abatch-one",
        }), encoding="utf-8")
        (lanes_dir / "_overall.two.review.json").write_text(json.dumps({
            "kind": "overall",
            "covers": ["lane-a", "lane-b"],
            "ref": "t3-thread://v2/ws-1/thread%3Adelegated-task%3Abatch-shared",
        }), encoding="utf-8")

        idx = LaneIndex(load_lanes([lanes_dir]))
        for expected_tid in (
            "thread:delegated-task:rev-top",
            "thread:delegated-task:rev-top2",
            "thread:delegated-task:rev-rec",
            "thread:delegated-task:rev-panel",
            "thread:delegated-task:rev-delta",
            "thread:delegated-task:spec-a-1",
            "thread:delegated-task:spec-a-2",
        ):
            self.assertIn(expected_tid, idx.by_session)
            self.assertEqual("lane-a", idx.by_session[expected_tid].lane_id)

        self.assertIn("thread:delegated-task:spec-b-uri", idx.by_session)
        self.assertEqual("lane-b", idx.by_session["thread:delegated-task:spec-b-uri"].lane_id)
        self.assertIn("thread:delegated-task:batch-one", idx.by_session)
        self.assertEqual("lane-b", idx.by_session["thread:delegated-task:batch-one"].lane_id)
        self.assertNotIn("thread:delegated-task:batch-shared", idx.by_session)
        self.assertNotIn("not-t3", idx.by_session)
        self.assertNotIn("v2", idx.by_session)
        self.assertNotIn("orphan", idx.by_session)

    def test_antigravity_ignores_mastack_and_keeps_explicit_cwd_sticky_over_read_only_paths(self) -> None:
        db_path = self.tmp / ".t3" / "userdata" / "statev2.sqlite"
        _create_t3_sqlite(db_path)

        # Fake external repo and fake ~/mastack repo.
        other_repo = self.tmp / "repos" / "other-proj"
        other_repo.mkdir(parents=True)
        (other_repo / ".git").mkdir()
        other_file = other_repo / "README.md"
        other_file.write_text("# other\n", encoding="utf-8")

        lane_wt = self.tmp / "repos" / "fathers" / ".claude" / "worktrees" / "lane-290"
        lane_wt.mkdir(parents=True)
        (lane_wt / ".git").write_text("gitdir: ../../.git/worktrees/lane-290\n", encoding="utf-8")
        lane_file = lane_wt / "app.py"
        lane_file.write_text("x = 1\n", encoding="utf-8")

        logs_dir = (
            self.tmp / ".t3" / "userdata" / "providers" / "antigravity" / "h1"
            / "brain" / "conv-sticky" / ".system_generated" / "logs"
        )
        logs_dir.mkdir(parents=True)
        transcript = logs_dir / "transcript.jsonl"
        lines = [
            json.dumps({
                "step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-07T01:00:00Z",
                "content": f"Role: implement\nWorktree: {lane_wt}\n",
            }),
            # Turn 1: read_file on ~/mastack and another repo must NOT overwrite explicit_cwd.
            json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-07T01:00:05Z",
                "model": "gemini-4-neon-medium", "input_tokens": 5_000, "cache_read_tokens": 0, "output_tokens": 100,
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": "/Users/test/mastack/skills/orchestrate/SKILL.md"}},
                    {"name": "read_file", "args": {"Path": str(other_file)}},
                ],
            }),
            # Turn 2: read_file on other_repo + edit_file on lane_wt -> mutating tool wins.
            json.dumps({
                "step_index": 2, "type": "PLANNER_RESPONSE", "created_at": "2026-12-07T01:00:15Z",
                "model": "gemini-4-neon-medium", "input_tokens": 1_000,
                "cache_read_tokens": 5_000, "output_tokens": 100,
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": str(other_file)}},
                    {"name": "edit_file", "args": {"Path": str(lane_file)}},
                ],
            }),
        ]
        transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
        recs = AntigravityAdapter().parse_lines(transcript, lines, {}, "testhost")
        self.assertEqual(2, len(recs))
        self.assertEqual(str(lane_wt), recs[0].project)
        self.assertEqual(str(lane_wt), recs[1].project)

        # Even without explicit_cwd, reading ~/mastack/... is ignored by HOME_IGNORED_RE and stays on T3 workspace.
        main_logs = (
            self.tmp / ".t3" / "userdata" / "providers" / "antigravity" / "h1"
            / "brain" / "conv-main-1" / ".system_generated" / "logs"
        )
        main_logs.mkdir(parents=True)
        main_transcript = main_logs / "transcript.jsonl"
        mastack_dir = self.tmp / "mastack"
        mastack_dir.mkdir()
        (mastack_dir / ".git").mkdir()
        mastack_file = mastack_dir / "models.toml"
        mastack_file.write_text("schema = 1\n", encoding="utf-8")
        main_lines = [
            json.dumps({
                "step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-07T01:04:55Z",
                "content": "<user_information>\nCommand Working Directory: /Users/test/data-grid\n</user_information>",
            }),
            json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-07T01:05:00Z",
                "model": "gemini-4-neon-medium", "input_tokens": 5_000, "cache_read_tokens": 0, "output_tokens": 100,
                "tool_calls": [{"name": "read_file", "args": {"Path": str(mastack_file)}}],
            }),
            # Ambient Command Working Directory (non-worktree) must NOT shadow read_file into a lane worktree.
            json.dumps({
                "step_index": 2, "type": "PLANNER_RESPONSE", "created_at": "2026-12-07T01:05:10Z",
                "model": "gemini-4-neon-medium", "input_tokens": 1_000,
                "cache_read_tokens": 5_000, "output_tokens": 100,
                "tool_calls": [{"name": "read_file", "args": {"Path": str(lane_file)}}],
            }),
        ]
        main_transcript.write_text("\n".join(main_lines) + "\n", encoding="utf-8")
        with mock.patch("tokenfather.adapters.antigravity.Path.home", return_value=self.tmp):
            main_recs = AntigravityAdapter().parse_lines(main_transcript, main_lines, {}, "testhost")
        self.assertEqual(2, len(main_recs))
        self.assertEqual("/Users/test/data-grid", main_recs[0].project)
        self.assertEqual(str(lane_wt), main_recs[1].project)

    def test_t3_thread_native_id_bridge_attributes_claude_code_and_codex_without_breaking_native_uuid(self) -> None:
        home = self.tmp / "home-294"
        db_path = home / ".t3" / "userdata" / "statev2.sqlite"
        _create_t3_sqlite(db_path)
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("INSERT INTO projection_projects VALUES (?, ?)", ("proj-f", "/Users/test/fathers"))
            for tid, wt in (
                ("thread:delegated-task:cc-rev-294", None),
                ("thread:delegated-task:cc-spec-294", None),
                ("thread:delegated-task:cx-rev-294", "/Users/test/fathers/.claude/worktrees/lane-cx-294"),
                ("thread:delegated-task:cx-spec-294", None),
                ("thread:delegated-task:shared-294", None),
            ):
                conn.execute(
                    "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?)",
                    (tid, "proj-f", json.dumps({"worktreePath": wt, "lineage": {"relationshipToParent": "subagent"}})),
                )
            for pt_id, tid, prov, native_id in (
                ("pt-cc-rev", "thread:delegated-task:cc-rev-294", "claudeAgent", "cc-uuid-rev-294"),
                ("pt-cc-spec", "thread:delegated-task:cc-spec-294", "claude-code", "cc-uuid-spec-294"),
                ("pt-cx-rev", "thread:delegated-task:cx-rev-294", "codex", "01a1ff40-rev-294"),
                ("pt-cx-spec", "thread:delegated-task:cx-spec-294", "codex", "01a1ff40-spec-294"),
                ("pt-shared", "thread:delegated-task:shared-294", "claudeAgent", "cc-uuid-shared-294"),
            ):
                conn.execute(
                    "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
                    (pt_id, tid, prov, json.dumps({"nativeThreadRef": {"driver": prov, "nativeId": native_id}})),
                )
            conn.commit()
        finally:
            conn.close()

        # Verify T3WorkspaceIndex reverse lookup and bidirectional session_aliases across all providers.
        all_t3 = T3WorkspaceIndex.from_sqlite(db_path, providers=None)
        self.assertEqual(("cc-uuid-rev-294",), all_t3.native_ids_for_thread("thread:delegated-task:cc-rev-294"))
        self.assertEqual(("01a1ff40-rev-294",), all_t3.native_ids_for_thread("thread:delegated-task:cx-rev-294"))
        aliases = all_t3.session_aliases()
        self.assertEqual(("cc-uuid-rev-294",), aliases["thread:delegated-task:cc-rev-294"])
        self.assertEqual(("thread:delegated-task:cc-rev-294",), aliases["cc-uuid-rev-294"])

        # Plant Claude Code transcripts (main-repo cwd, so attribution must come from session/thread matching).
        cc_proj = home / ".claude" / "projects" / "-Users-test-fathers"
        cc_proj.mkdir(parents=True)
        for sid, msg_id in (
            ("cc-uuid-rev-294", "m-rev"),
            ("cc-uuid-spec-294", "m-spec"),
            ("cc-uuid-native-only", "m-native"),
            ("cc-uuid-shared-294", "m-shared"),
        ):
            (cc_proj / f"{sid}.jsonl").write_text(
                json.dumps({
                    "type": "assistant", "sessionId": sid, "cwd": "/Users/test/fathers",
                    "timestamp": "2026-12-07T02:00:00.000Z",
                    "message": {
                        "id": msg_id, "model": "claude-opus-5-5",
                        "usage": {
                            "input_tokens": 100, "output_tokens": 50,
                            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
                        },
                        "content": [],
                    },
                }) + "\n",
                encoding="utf-8",
            )

        # Plant Codex transcripts: reviewer has empty cwd (must fall back to t3_info.workspace), specifier has main cwd.
        cx_dir = home / ".codex" / "sessions" / "2026" / "12" / "07"
        cx_dir.mkdir(parents=True)
        (cx_dir / "rollout-2026-12-07T02-00-00-01a1ff40-rev-294.jsonl").write_text(
            "\n".join([
                json.dumps({
                    "timestamp": "2026-12-07T02:00:00.000Z", "type": "session_meta",
                    "payload": {"session_id": "01a1ff40-rev-294", "cwd": ""},
                }),
                json.dumps({
                    "timestamp": "2026-12-07T02:00:05.000Z", "type": "token_usage_record",
                    "payload": {"response_id": "cx-rev-1", "usage": {"input_tokens": 120, "output_tokens": 60}},
                }),
            ]) + "\n",
            encoding="utf-8",
        )
        (cx_dir / "rollout-2026-12-07T02-05-00-01a1ff40-spec-294.jsonl").write_text(
            "\n".join([
                json.dumps({
                    "timestamp": "2026-12-07T02:05:00.000Z", "type": "session_meta",
                    "payload": {"session_id": "01a1ff40-spec-294", "cwd": "/Users/test/fathers"},
                }),
                json.dumps({
                    "timestamp": "2026-12-07T02:05:05.000Z", "type": "token_usage_record",
                    "payload": {"response_id": "cx-spec-1", "usage": {"input_tokens": 120, "output_tokens": 60}},
                }),
            ]) + "\n",
            encoding="utf-8",
        )

        # Lanes and review sidecars: t3-thread:// refs for Claude Code & Codex + native-UUID agents[].session_id.
        lanes_dir = self.tmp / "lanes-294"
        lanes_dir.mkdir()
        (lanes_dir / "lane-cc.json").write_text(json.dumps({
            "id": "lane-cc", "status": "active", "common_dir": "/Users/test/fathers/.git",
            "worktree": None,
            "agents": [{"kind": "claude-code", "session_id": "cc-uuid-shared-294"}],
            "specifier": {"session": "t3-thread://v2/ws-1/thread%3Adelegated-task%3Acc-spec-294"},
        }), encoding="utf-8")
        (lanes_dir / "lane-cc.review.json").write_text(json.dumps({
            "lane": "lane-cc",
            "panel": [{"member": "claude", "ref": "t3-thread://v2/ws-1/thread:delegated-task:cc-rev-294"}],
        }), encoding="utf-8")
        (lanes_dir / "lane-native.json").write_text(json.dumps({
            "id": "lane-native", "status": "active", "common_dir": "/Users/test/fathers/.git",
            "worktree": None,
            "agents": [{"kind": "claude-code", "session_id": "cc-uuid-native-only"}],
        }), encoding="utf-8")
        (lanes_dir / "lane-cx.json").write_text(json.dumps({
            "id": "lane-cx", "status": "active", "common_dir": "/Users/test/fathers/.git",
            "worktree": None,
            "agents": [],
            "specifier": {"session": "t3-thread://v2/ws-1/thread:delegated-task:cx-spec-294"},
        }), encoding="utf-8")
        (lanes_dir / "lane-cx.review.json").write_text(json.dumps({
            "lane": "lane-cx",
            "ref": "t3-thread://v2/ws-1/thread%3Adelegated-task%3Acx-rev-294",
            "delta": {"ref": "t3-thread://v2/ws-1/thread:delegated-task:shared-294"},
        }), encoding="utf-8")

        store = RollupStore(self.tmp / "state-294", events_log=self.tmp / "ev-294.jsonl")
        summary = store.collect(home=home, lane_dirs=[lanes_dir])
        self.assertEqual(6, summary.new_requests)
        by_sid = {rec.session_id: rec for rec in store.read_records()}

        # T3-delegated Claude Code reviewer & specifier attribute via bridged thread_id <-> nativeId while
        # preserving native UUID session_id, and native-UUID agents[].session_id attribution still works.
        self.assertEqual("lane-cc", by_sid["cc-uuid-rev-294"].lane_id)
        self.assertEqual("subagent", by_sid["cc-uuid-rev-294"].agent_role)
        self.assertEqual("lane-cc", by_sid["cc-uuid-spec-294"].lane_id)
        self.assertEqual("subagent", by_sid["cc-uuid-spec-294"].agent_role)
        self.assertEqual("lane-native", by_sid["cc-uuid-native-only"].lane_id)
        # Cross-lane conflict (native UUID on lane-cc vs T3 thread ref on lane-cx) obeys 1:1 uniqueness.
        self.assertEqual("", by_sid["cc-uuid-shared-294"].lane_id)

        # T3-delegated Codex reviewer & specifier attribute via bridged thread_id <-> nativeId,
        # and empty cwd falls back to t3_info.workspace.
        self.assertEqual("lane-cx", by_sid["01a1ff40-rev-294"].lane_id)
        self.assertEqual("subagent", by_sid["01a1ff40-rev-294"].agent_role)
        self.assertEqual("/Users/test/fathers/.claude/worktrees/lane-cx-294", by_sid["01a1ff40-rev-294"].project)
        self.assertEqual("lane-cx", by_sid["01a1ff40-spec-294"].lane_id)
        self.assertEqual("subagent", by_sid["01a1ff40-spec-294"].agent_role)

        # Pre-existing unattributed daily JSONL rows with native UUID session_id also attribute dynamically on read.
        legacy_store = RollupStore(self.tmp / "state-294-legacy", events_log=self.tmp / "ev-294-legacy.jsonl")
        legacy_store.daily_dir.mkdir(parents=True)
        (legacy_store.daily_dir / "2026-12-07.jsonl").write_text(
            json.dumps(
                RequestRecord(
                    provider="claude-code", request_id="legacy-rev", time="2026-12-07T02:00:00.000Z",
                    day="2026-12-07", host="h", project="/Users/test/fathers",
                    session_id="cc-uuid-rev-294", agent_id="cc-uuid-rev-294",
                    agent_role="subagent", agent_type="subagent", transcript_path="",
                    model="claude-opus-5-5", effort="",
                    input_tokens=10, output_tokens=5, cache_read_tokens=0, cache_write_tokens=0,
                ).to_dict()
            ) + "\n",
            encoding="utf-8",
        )
        bridged_index = LaneIndex(load_lanes([lanes_dir]), session_aliases=aliases)
        legacy_recs = legacy_store.read_records(lane_index=bridged_index)
        self.assertEqual(1, len(legacy_recs))
        self.assertEqual("lane-cc", legacy_recs[0].lane_id)

    def test_many_to_one_t3_threads_sharing_native_id_and_custom_home_ignored_paths(self) -> None:
        from tokenfather.adapters.codex import CodexAdapter
        from tokenfather.adapters.t3 import T3WorkspaceIndex

        # F1: two distinct T3 threads sharing one nativeId keep both aliases and collide across lanes.
        home = self.tmp / "custom-home-294"
        db_path = home / ".t3" / "userdata" / "statev2.sqlite"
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
            conn.execute("INSERT INTO projection_projects VALUES (?, ?)", ("p1", str(home / "mastack")))
            for tid in ("thread:1", "thread:2"):
                conn.execute(
                    "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?)",
                    (tid, "p1", json.dumps({"worktreePath": str(home / "mastack")})),
                )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
                ("pt-1", "thread:1", "claudeAgent", json.dumps({"nativeThreadRef": {"nativeId": "cc-shared"}})),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
                ("pt-2", "thread:2", "claudeAgent", json.dumps({"nativeThreadRef": {"nativeId": "cc-shared"}})),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
                ("pt-ag", "thread:1", "antigravity", json.dumps({"nativeThreadRef": {"nativeId": "ag-ign"}})),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
                ("pt-cx", "thread:2", "codex", json.dumps({"nativeThreadRef": {"nativeId": "cx-ign"}})),
            )
            conn.commit()
        finally:
            conn.close()

        t3_idx = T3WorkspaceIndex.from_sqlite(db_path, providers=None)
        self.assertIn("cc-shared", t3_idx.native_ids_for_thread("thread:1"))
        self.assertIn("cc-shared", t3_idx.native_ids_for_thread("thread:2"))

        lanes_dir = self.tmp / "lanes-m2o"
        lanes_dir.mkdir()
        (lanes_dir / "lane-a.json").write_text(
            json.dumps({"id": "lane-a", "status": "active", "common_dir": "/p/.git", "agents": []}),
            encoding="utf-8",
        )
        (lanes_dir / "lane-b.json").write_text(
            json.dumps({"id": "lane-b", "status": "active", "common_dir": "/p/.git", "agents": []}),
            encoding="utf-8",
        )
        (lanes_dir / "lane-a.review.json").write_text(
            json.dumps({"lane": "lane-a", "ref": "t3-thread://v2/ws/thread:1"}),
            encoding="utf-8",
        )
        (lanes_dir / "lane-b.review.json").write_text(
            json.dumps({"lane": "lane-b", "ref": "t3-thread://v2/ws/thread:2"}),
            encoding="utf-8",
        )
        lane_idx = LaneIndex(load_lanes([lanes_dir]), session_aliases=t3_idx.session_aliases())
        self.assertNotIn("cc-shared", lane_idx.by_session)
        self.assertNotIn("thread:1", lane_idx.by_session)
        self.assertNotIn("thread:2", lane_idx.by_session)

        # F2: <custom_home>/mastack outside /Users/* and /home/* is filtered in both Antigravity and Codex
        # without mocking Path.home().
        ag_logs = (
            home / ".t3" / "userdata" / "providers" / "antigravity"
            / "h" / "brain" / "ag-ign" / ".system_generated" / "logs"
        )
        ag_logs.mkdir(parents=True)
        ag_tr = ag_logs / "transcript.jsonl"
        ag_lines = [
            json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-07T02:00:00Z",
                "model": "gemini-4-neon-medium", "input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 10,
            }),
        ]
        ag_tr.write_text("\n".join(ag_lines) + "\n", encoding="utf-8")
        ag_recs = AntigravityAdapter().parse_lines(ag_tr, ag_lines, {}, "h")
        self.assertEqual("", ag_recs[0].project)

        cx_dir = home / ".codex" / "sessions" / "2026" / "12" / "07"
        cx_dir.mkdir(parents=True)
        cx_tr = cx_dir / "rollout-2026-12-07T02-00-00-cx-ign.jsonl"
        cx_lines = [
            json.dumps({
                "timestamp": "2026-12-07T02:00:00.000Z", "type": "session_meta",
                "payload": {"session_id": "cx-ign", "cwd": ""},
            }),
            json.dumps({
                "timestamp": "2026-12-07T02:00:05.000Z", "type": "token_usage_record",
                "payload": {
                    "response_id": "r1",
                    "usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 10},
                },
            }),
        ]
        cx_tr.write_text("\n".join(cx_lines) + "\n", encoding="utf-8")
        cx_recs = CodexAdapter().parse_lines(cx_tr, cx_lines, {}, "h")
        self.assertEqual("", cx_recs[0].project)

    def test_delegated_subagent_role_and_worktree_extraction_antigravity_and_claude(self) -> None:
        # 1. Unit checks for extract_task_role and extract_task_role_from_title.
        self.assertEqual("review", extract_task_role("Act as the review sub-agent for this task.\n"))
        self.assertEqual("implement", extract_task_role("Act as the implementation sub-agent for this task.\n"))
        self.assertEqual("specify", extract_task_role("Act as the specifier sub-agent for this task.\n"))
        self.assertEqual("scout", extract_task_role("You are running as a scout sub-agent.\n"))
        # Explicit Role: header takes precedence over Act as the <role> sub-agent.
        self.assertEqual(
            "specify",
            extract_task_role("Act as the review sub-agent for this task.\n\nRole: specify\n"),
        )
        # Fenced code blocks are ignored.
        self.assertEqual("", extract_task_role("```text\nAct as the review sub-agent for this task.\n```"))
        self.assertEqual("review", extract_task_role_from_title("Blind Carbon review of dg235-clear-dark-fill"))
        self.assertEqual("specify", extract_task_role_from_title("Carbon Specifier: data-grid #264"))
        self.assertEqual("implement", extract_task_role_from_title("Implementer OC-2 mastack scout policy"))
        self.assertEqual("scout", extract_task_role_from_title("Codebase Scout: audit paths"))
        self.assertEqual("critique", extract_task_role_from_title("Council critique (Fable): plan"))

        # 2. Antigravity: backticked Worktree + Act as review sub-agent, plus title fallback for Specifier.
        home = self.tmp / "home-roles"
        db_path = home / ".t3" / "userdata" / "statev2.sqlite"
        _create_t3_sqlite(db_path)
        repo_root = self.tmp / "data-grid"
        wt_rev = repo_root / ".claude" / "worktrees" / "lane-dg-305-rev"
        wt_rev.mkdir(parents=True)
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("INSERT INTO projection_projects VALUES (?, ?)", ("p1", str(repo_root)))
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?)",
                (
                    "thread:delegated-task:rev-1",
                    "p1",
                    json.dumps({
                        "title": "Blind Carbon review of dg-305-rev",
                        "lineage": {"parentThreadId": "coord-1", "relationshipToParent": "subagent"},
                    }),
                ),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?)",
                (
                    "thread:delegated-task:spec-1",
                    "p1",
                    json.dumps({
                        "title": "Carbon Specifier: data-grid #305",
                        "lineage": {"parentThreadId": "coord-1", "relationshipToParent": "subagent"},
                    }),
                ),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
                (
                    "pt-rev",
                    "thread:delegated-task:rev-1",
                    "antigravity",
                    json.dumps({"nativeThreadRef": {"nativeId": "conv-rev"}}),
                ),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
                (
                    "pt-spec",
                    "thread:delegated-task:spec-1",
                    "antigravity",
                    json.dumps({"nativeThreadRef": {"nativeId": "conv-spec"}}),
                ),
            )
            conn.commit()
        finally:
            conn.close()

        ag_adapter = AntigravityAdapter(t3_db_path=db_path)
        rev_path = (
            home / ".t3" / "userdata" / "providers" / "antigravity" / "h"
            / "brain" / "conv-rev" / ".system_generated" / "logs" / "transcript.jsonl"
        )
        rev_path.parent.mkdir(parents=True)
        rev_lines = [
            json.dumps({
                "step_index": 0, "type": "USER_INPUT",
                "content": f"Act as the review sub-agent for this task.\n- Worktree: `{wt_rev}`\n",
            }),
            json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-08T10:00:00Z",
                "model": "gemini-4-carbon-high", "input_tokens": 500, "cache_read_tokens": 0, "output_tokens": 50,
            }),
        ]
        rev_path.write_text("\n".join(rev_lines) + "\n", encoding="utf-8")
        rev_recs = ag_adapter.parse_lines(rev_path, rev_lines, {}, "h")
        self.assertEqual(1, len(rev_recs))
        self.assertEqual("review", rev_recs[0].task_role)
        self.assertEqual(str(wt_rev), rev_recs[0].project)

        spec_path = (
            home / ".t3" / "userdata" / "providers" / "antigravity" / "h"
            / "brain" / "conv-spec" / ".system_generated" / "logs" / "transcript.jsonl"
        )
        spec_path.parent.mkdir(parents=True)
        spec_lines = [
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "Write the spec for data-grid#305."}),
            json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-08T10:05:00Z",
                "model": "gemini-4-carbon-high", "input_tokens": 500, "cache_read_tokens": 0, "output_tokens": 50,
            }),
        ]
        spec_path.write_text("\n".join(spec_lines) + "\n", encoding="utf-8")
        spec_recs = ag_adapter.parse_lines(spec_path, spec_lines, {}, "h")
        self.assertEqual(1, len(spec_recs))
        self.assertEqual("specify", spec_recs[0].task_role)

        # 3. Claude Code: delegated review subagent with main-checkout cwd + inline worktree path in prompt.
        cc_path = home / ".claude" / "projects" / "dg" / "cc-rev-1.jsonl"
        cc_path.parent.mkdir(parents=True)
        cc_lines = [
            json.dumps({
                "type": "user", "cwd": str(repo_root), "sessionId": "cc-rev-1",
                "message": {
                    "content": (
                        "Act as the review sub-agent for this task.\n\n"
                        f"Blind review of lane `dg-305-rev` in worktree `{wt_rev}`."
                    ),
                },
            }),
            json.dumps({
                "type": "assistant", "cwd": str(repo_root), "sessionId": "cc-rev-1",
                "timestamp": "2026-12-08T10:10:00Z",
                "message": {
                    "id": "m-cc-1", "model": "claude-fable-5-2",
                    "usage": {"input_tokens": 200, "output_tokens": 40, "cache_read_input_tokens": 0},
                    "content": [],
                },
            }),
        ]
        cc_path.write_text("\n".join(cc_lines) + "\n", encoding="utf-8")
        cc_recs = ClaudeCodeAdapter(t3_db_path=db_path).parse_lines(cc_path, cc_lines, {}, "h")
        self.assertEqual(1, len(cc_recs))
        self.assertEqual("subagent", cc_recs[0].agent_role)
        self.assertEqual("review", cc_recs[0].task_role)
        self.assertEqual(str(wt_rev), cc_recs[0].project)

        # 4. Claude Code native subagent .meta.json agentType fallback.
        native_sub = home / ".claude" / "projects" / "dg" / "parent-1" / "subagents" / "agent-sub1.jsonl"
        native_sub.parent.mkdir(parents=True)
        native_sub.with_suffix(".meta.json").write_text(json.dumps({"agentType": "reviewer"}), encoding="utf-8")
        native_lines = [
            json.dumps({"type": "user", "cwd": str(repo_root), "message": {"content": "Check this diff."}}),
            json.dumps({
                "type": "assistant", "cwd": str(repo_root), "timestamp": "2026-12-08T10:12:00Z",
                "message": {
                    "id": "m-nat-1", "model": "claude-fable-5-2",
                    "usage": {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 0},
                    "content": [],
                },
            }),
        ]
        native_sub.write_text("\n".join(native_lines) + "\n", encoding="utf-8")
        nat_recs = ClaudeCodeAdapter(t3_db_path=db_path).parse_lines(native_sub, native_lines, {}, "h")
        self.assertEqual("review", nat_recs[0].task_role)

    def test_coordinator_attribution_lanefather_role_inference_and_unknown_miss_backfill(self) -> None:
        home = self.tmp / "home-coord"
        db_path = home / ".t3" / "userdata" / "statev2.sqlite"
        _create_t3_sqlite(db_path)
        repo_dg = self.tmp / "data-grid"
        wt_lane = repo_dg / ".claude" / "worktrees" / "lane-dg-305"
        wt_integrate = repo_dg / ".claude" / "worktrees" / "integrate-2026-12-08"
        wt_lane.mkdir(parents=True)
        wt_integrate.mkdir(parents=True)

        conn = sqlite3.connect(db_path)
        try:
            conn.execute("INSERT INTO projection_projects VALUES (?, ?)", ("p-dg", str(repo_dg)))
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?)",
                ("coord-thread-1", "p-dg", json.dumps({"title": "Orchestrate data-grid"})),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?)",
                (
                    "thread:delegated-task:child-1",
                    "p-dg",
                    json.dumps({"lineage": {"parentThreadId": "coord-thread-1", "relationshipToParent": "subagent"}}),
                ),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
                (
                    "pt-coord",
                    "coord-thread-1",
                    "antigravity",
                    json.dumps({"nativeThreadRef": {"nativeId": "native-coord-1"}}),
                ),
            )
            conn.commit()
        finally:
            conn.close()

        t3_idx = T3WorkspaceIndex.from_sqlite(db_path, providers=None)
        coord_sessions = t3_idx.coordinator_sessions()
        self.assertEqual(str(repo_dg), coord_sessions.get("coord-thread-1"))
        self.assertEqual(str(repo_dg), coord_sessions.get("native-coord-1"))

        lanes_dir = self.tmp / "lanes-coord"
        lanes_dir.mkdir()
        (lanes_dir / "dg-305.json").write_text(
            json.dumps({
                "id": "dg-305", "status": "landed", "common_dir": str(repo_dg / ".git"),
                "worktree": str(wt_lane), "agents": [],
                "specifier": {"session": "spec-sess-1"},
            }),
            encoding="utf-8",
        )
        (lanes_dir / "dg-305.review.json").write_text(
            json.dumps({"lane": "dg-305", "session": "rev-sess-1"}),
            encoding="utf-8",
        )
        lane_idx = LaneIndex(
            load_lanes([lanes_dir]),
            session_aliases=t3_idx.session_aliases(),
            coordinator_sessions=coord_sessions,
        )

        # Coordinator main turn on known project -> lane_id="coordinator" (excluded from per_landed_lane).
        coord_rec = RequestRecord(
            provider="antigravity", request_id="r-coord", time="2026-12-08T10:00:00Z", day="2026-12-08",
            host="h", project=str(repo_dg), session_id="coord-thread-1", agent_id="native-coord-1",
            agent_role="main", agent_type="antigravity", transcript_path="",
            model="gemini-4-neon-medium", effort="medium",
            input_tokens=1000, output_tokens=100, cache_read_tokens=0, cache_write_tokens=0,
        )
        # Coordinator main turn on an UNRELATED repo stays unattributed!
        unrelated_rec = RequestRecord(
            provider="antigravity", request_id="r-unrel", time="2026-12-08T10:01:00Z", day="2026-12-08",
            host="h", project="/Users/test/unrelated-repo", session_id="coord-thread-1", agent_id="native-coord-1",
            agent_role="main", agent_type="antigravity", transcript_path="",
            model="gemini-4-neon-medium", effort="medium",
            input_tokens=1000, output_tokens=100, cache_read_tokens=0, cache_write_tokens=0,
        )
        # Integrate worktree turn -> lane_id="coordinator".
        integrate_rec = RequestRecord(
            provider="antigravity", request_id="r-int", time="2026-12-08T10:02:00Z", day="2026-12-08",
            host="h", project=str(wt_integrate), session_id="other-main", agent_id="other-main",
            agent_role="main", agent_type="antigravity", transcript_path="",
            model="gemini-4-neon-medium", effort="medium",
            input_tokens=1000, output_tokens=100, cache_read_tokens=0, cache_write_tokens=0,
        )
        # Lanefather review/specifier session matching infers task_role when empty.
        rev_rec = RequestRecord(
            provider="claude-code", request_id="r-rev", time="2026-12-08T10:03:00Z", day="2026-12-08",
            host="h", project="", session_id="rev-sess-1", agent_id="rev-sess-1",
            agent_role="subagent", agent_type="subagent", transcript_path="",
            model="claude-fable-5-2", effort="high",
            input_tokens=1000, output_tokens=100, cache_read_tokens=0, cache_write_tokens=0,
        )
        spec_rec = RequestRecord(
            provider="claude-code", request_id="r-spec", time="2026-12-08T10:04:00Z", day="2026-12-08",
            host="h", project="", session_id="spec-sess-1", agent_id="spec-sess-1",
            agent_role="subagent", agent_type="subagent", transcript_path="",
            model="claude-fable-5-2", effort="high",
            input_tokens=1000, output_tokens=100, cache_read_tokens=0, cache_write_tokens=0,
        )

        lane_idx.attribute([coord_rec, unrelated_rec, integrate_rec, rev_rec, spec_rec])
        self.assertEqual("coordinator", coord_rec.lane_id)
        self.assertEqual("data-grid", coord_rec.lane_project)
        self.assertEqual("", unrelated_rec.lane_id)
        self.assertEqual("coordinator", integrate_rec.lane_id)
        self.assertEqual("data-grid", integrate_rec.lane_project)
        self.assertEqual("dg-305", rev_rec.lane_id)
        self.assertEqual("review", rev_rec.task_role)
        self.assertEqual("dg-305", spec_rec.lane_id)
        self.assertEqual("specify", spec_rec.task_role)

        rep = build_report(
            [coord_rec, unrelated_rec, integrate_rec, rev_rec, spec_rec],
            load_pricing(self.tmp / "missing.toml"),
            lane_index=lane_idx,
        )
        self.assertEqual("coordinator", rep["by_lane"]["coordinator"]["status"])
        self.assertEqual(1, rep["per_landed_lane"]["count"])  # Only dg-305, NOT coordinator!
        self.assertIn("review", rep["by_role"])
        self.assertIn("specify", rep["by_role"])

    def test_effort_change_unmarked_compaction_and_stored_unknown_miss_backfill(self) -> None:
        anth = policy_for_provider("claude-code")
        goog = policy_for_provider("antigravity")

        # Effort change classifies as effort_change.
        self.assertEqual(
            (True, "effort_change"),
            detect_cache_miss(
                is_first=False, context_tokens=60_000, prev_context_tokens=55_000,
                input_tokens=55_000, cache_read_tokens=5_000, cache_write_tokens=0,
                cache_write_ttl_buckets={}, agent_role="main", gap_seconds=15.0,
                prev_model="m", model="m", compacted=False, prev_effort="medium", effort="high",
                policy=anth,
            ),
        )
        # Massive unmarked context collapse (< 50% of prev_context_tokens) classifies as compaction.
        self.assertEqual(
            (True, "compaction"),
            detect_cache_miss(
                is_first=False, context_tokens=40_000, prev_context_tokens=120_000,
                input_tokens=38_000, cache_read_tokens=2_000, cache_write_tokens=0,
                cache_write_ttl_buckets={}, agent_role="main", gap_seconds=15.0,
                prev_model="m", model="m", compacted=False, policy=goog,
            ),
        )
        # Stored stale 'unknown' cache misses are reclassified on read when gap_seconds is present.
        stale_ag = RequestRecord(
            provider="antigravity", request_id="r-ag", time="2026-12-08T10:00:00Z", day="2026-12-08",
            host="h", project="", session_id="s1", agent_id="a1", agent_role="subagent",
            agent_type="antigravity", transcript_path="", model="gemini-4-neon-medium", effort="medium",
            input_tokens=60_000, output_tokens=100, cache_read_tokens=0, cache_write_tokens=0,
            gap_seconds=45.0, cache_miss=True, cache_miss_reason="unknown",
        )
        stale_cc_ttl = RequestRecord(
            provider="claude-code", request_id="r-cc", time="2026-12-08T10:10:00Z", day="2026-12-08",
            host="h", project="", session_id="s2", agent_id="a2", agent_role="subagent",
            agent_type="subagent", transcript_path="", model="claude-fable-5-2", effort="high",
            input_tokens=5_000, output_tokens=100, cache_read_tokens=0, cache_write_tokens=55_000,
            gap_seconds=600.0, cache_miss=True, cache_miss_reason="unknown",
        )
        stale_no_gap = RequestRecord(
            provider="antigravity", request_id="r-nogap", time="2026-12-08T10:15:00Z", day="2026-12-08",
            host="h", project="", session_id="s3", agent_id="a3", agent_role="main",
            agent_type="antigravity", transcript_path="", model="gemini-4-neon-medium", effort="medium",
            input_tokens=60_000, output_tokens=100, cache_read_tokens=0, cache_write_tokens=0,
            gap_seconds=None, cache_miss=True, cache_miss_reason="unknown",
        )
        self.assertEqual("implicit_eviction", classify_unknown_cache_miss(stale_ag, goog))
        self.assertEqual("wake_after_ttl", classify_unknown_cache_miss(stale_cc_ttl, anth))
        self.assertEqual("unknown", classify_unknown_cache_miss(stale_no_gap, goog))

        # Verify RollupStore.read_records applies the backfill end-to-end.
        state_dir = self.tmp / "state-backfill"
        daily_dir = state_dir / "daily"
        daily_dir.mkdir(parents=True)
        (daily_dir / "2026-12-08.jsonl").write_text(
            "\n".join(json.dumps(r.to_dict()) for r in (stale_ag, stale_cc_ttl, stale_no_gap)) + "\n",
            encoding="utf-8",
        )
        loaded = RollupStore(state_dir).read_records()
        by_id = {r.request_id: r for r in loaded}
        self.assertEqual("implicit_eviction", by_id["r-ag"].cache_miss_reason)
        self.assertEqual("wake_after_ttl", by_id["r-cc"].cache_miss_reason)
        self.assertEqual("unknown", by_id["r-nogap"].cache_miss_reason)

    def test_metadata_role_does_not_override_prompt_role_or_skip_worktree(self) -> None:
        home = self.tmp / "home-meta-role"
        repo_root = self.tmp / "data-grid"
        wt_spec = repo_root / ".claude" / "worktrees" / "lane-spec-1"
        wt_spec.mkdir(parents=True)

        # 1. Claude Code native subagent: agentType="reviewer" + Role: specify + Worktree: header.
        native_sub = home / ".claude" / "projects" / "dg" / "parent-1" / "subagents" / "agent-spec.jsonl"
        native_sub.parent.mkdir(parents=True)
        native_sub.with_suffix(".meta.json").write_text(json.dumps({"agentType": "reviewer"}), encoding="utf-8")
        cc_lines = [
            json.dumps({
                "type": "user", "cwd": str(repo_root),
                "message": {"content": f"Role: specify\nWorktree: {wt_spec}\nWrite the spec."},
            }),
            json.dumps({
                "type": "assistant", "cwd": str(repo_root), "timestamp": "2026-12-08T11:00:00Z",
                "message": {
                    "id": "m-spec-1", "model": "claude-fable-5-2",
                    "usage": {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 0},
                    "content": [],
                },
            }),
        ]
        native_sub.write_text("\n".join(cc_lines) + "\n", encoding="utf-8")
        cc_recs = ClaudeCodeAdapter().parse_lines(native_sub, cc_lines, {}, "h")
        self.assertEqual(1, len(cc_recs))
        self.assertEqual("specify", cc_recs[0].task_role)
        self.assertEqual(str(wt_spec), cc_recs[0].project)

        # 2. Antigravity: metadata.json role="reviewer" + Role: specify in first USER_INPUT.
        ag_brain = home / ".t3" / "userdata" / "providers" / "antigravity" / "h" / "brain" / "conv-meta"
        ag_logs = ag_brain / ".system_generated" / "logs"
        ag_logs.mkdir(parents=True)
        (ag_brain / "metadata.json").write_text(
            json.dumps({"role": "reviewer", "agent_role": "subagent", "cwd": str(repo_root)}),
            encoding="utf-8",
        )
        ag_path = ag_logs / "transcript.jsonl"
        ag_lines = [
            json.dumps({
                "step_index": 0, "type": "USER_INPUT",
                "content": f"Role: specify\nWorktree: {wt_spec}\nWrite the spec.",
            }),
            json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-08T11:05:00Z",
                "model": "gemini-4-carbon-high", "input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 20,
            }),
        ]
        ag_path.write_text("\n".join(ag_lines) + "\n", encoding="utf-8")
        ag_recs = AntigravityAdapter().parse_lines(ag_path, ag_lines, {}, "h")
        self.assertEqual(1, len(ag_recs))
        self.assertEqual("specify", ag_recs[0].task_role)
        self.assertEqual(str(wt_spec), ag_recs[0].project)

        # Antigravity fallback to metadata.json role="reviewer" when first USER_INPUT has no Role: header.
        ag_fallback_brain = home / ".t3" / "userdata" / "providers" / "antigravity" / "h" / "brain" / "conv-meta-fb"
        ag_fallback_logs = ag_fallback_brain / ".system_generated" / "logs"
        ag_fallback_logs.mkdir(parents=True)
        (ag_fallback_brain / "metadata.json").write_text(
            json.dumps({"role": "reviewer", "agent_role": "subagent"}),
            encoding="utf-8",
        )
        fb_lines = [
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "Inspect this diff."}),
            json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-08T11:06:00Z",
                "model": "gemini-4-carbon-high", "input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 20,
            }),
        ]
        fb_path = ag_fallback_logs / "transcript.jsonl"
        fb_path.write_text("\n".join(fb_lines) + "\n", encoding="utf-8")
        fb_recs = AntigravityAdapter().parse_lines(fb_path, fb_lines, {}, "h")
        self.assertEqual("review", fb_recs[0].task_role)

    def test_coordinator_upgrade_on_read_and_no_coordinator_for_lane_or_review_checkouts(self) -> None:
        repo_dg = self.tmp / "data-grid"
        wt_lane = repo_dg / ".claude" / "worktrees" / "lane-dg-400"
        wt_lane.mkdir(parents=True)

        lanes_dir = self.tmp / "lanes-upgrade"
        lanes_dir.mkdir()
        (lanes_dir / "dg-existing.json").write_text(
            json.dumps({
                "id": "dg-existing", "status": "landed", "common_dir": str(repo_dg / ".git"),
                "worktree": None, "agents": [],
            }),
            encoding="utf-8",
        )
        idx_before = LaneIndex(
            load_lanes([lanes_dir]),
            coordinator_sessions={"coord-sess": str(repo_dg)},
        )

        # Before dg-400.json exists, explicit lane-* worktree or review checkout stays unattributed (NOT coordinator).
        lane_wt_rec = RequestRecord(
            provider="antigravity", request_id="r-wt", time="2026-12-08T12:00:00Z", day="2026-12-08",
            host="h", project=str(wt_lane), session_id="coord-sess", agent_id="coord-sess",
            agent_role="main", agent_type="antigravity", transcript_path="",
            model="gemini-4-neon-medium", effort="medium",
            input_tokens=100, output_tokens=10, cache_read_tokens=0, cache_write_tokens=0,
        )
        review_co_rec = RequestRecord(
            provider="antigravity", request_id="r-co", time="2026-12-08T12:01:00Z", day="2026-12-08",
            host="h", project="/tmp/reviews/dg-400-checkout-99999", session_id="coord-sess", agent_id="coord-sess",
            agent_role="main", agent_type="antigravity", transcript_path="",
            model="gemini-4-neon-medium", effort="medium",
            input_tokens=100, output_tokens=10, cache_read_tokens=0, cache_write_tokens=0,
        )
        self.assertIsNone(idx_before.match(lane_wt_rec))
        self.assertIsNone(idx_before.match(review_co_rec))

        # Stored row previously stamped lane_id="coordinator" upgrades to concrete lane on read once lane JSON exists.
        (lanes_dir / "dg-400.json").write_text(
            json.dumps({
                "id": "dg-400", "status": "active", "common_dir": str(repo_dg / ".git"),
                "worktree": str(wt_lane), "agents": [],
            }),
            encoding="utf-8",
        )
        idx_after = LaneIndex(
            load_lanes([lanes_dir]),
            coordinator_sessions={"coord-sess": str(repo_dg)},
        )
        stale_coord = RequestRecord(
            provider="antigravity", request_id="r-stale-coord", time="2026-12-08T12:02:00Z", day="2026-12-08",
            host="h", project=str(wt_lane), session_id="coord-sess", agent_id="coord-sess",
            agent_role="main", agent_type="antigravity", transcript_path="",
            model="gemini-4-neon-medium", effort="medium",
            input_tokens=100, output_tokens=10, cache_read_tokens=0, cache_write_tokens=0,
            lane_id="coordinator", lane_project="data-grid",
        )
        still_coord = RequestRecord(
            provider="antigravity", request_id="r-still-coord", time="2026-12-08T12:03:00Z", day="2026-12-08",
            host="h", project=str(repo_dg), session_id="coord-sess", agent_id="coord-sess",
            agent_role="main", agent_type="antigravity", transcript_path="",
            model="gemini-4-neon-medium", effort="medium",
            input_tokens=100, output_tokens=10, cache_read_tokens=0, cache_write_tokens=0,
            lane_id="coordinator", lane_project="data-grid",
        )
        state_dir = self.tmp / "state-coord-upgrade"
        (state_dir / "daily").mkdir(parents=True)
        (state_dir / "daily" / "2026-12-08.jsonl").write_text(
            "\n".join(json.dumps(r.to_dict()) for r in (stale_coord, still_coord)) + "\n",
            encoding="utf-8",
        )
        loaded = {r.request_id: r for r in RollupStore(state_dir).read_records(lane_index=idx_after)}
        self.assertEqual("dg-400", loaded["r-stale-coord"].lane_id)
        self.assertEqual("coordinator", loaded["r-still-coord"].lane_id)

    def test_prompt_worktree_scoping_and_t3_worktree_precedence(self) -> None:
        home = self.tmp / "home-wt-scope"
        db_path = home / ".t3" / "userdata" / "statev2.sqlite"
        _create_t3_sqlite(db_path)
        repo_dg = self.tmp / "data-grid"
        other_repo = self.tmp / "other-repo"
        wt_lane_a = repo_dg / ".claude" / "worktrees" / "lane-a"
        wt_integrate = repo_dg / ".claude" / "worktrees" / "integrate-2026-12-08"
        wt_lane_a.mkdir(parents=True)
        wt_integrate.mkdir(parents=True)
        other_repo.mkdir(parents=True)

        conn = sqlite3.connect(db_path)
        try:
            conn.execute("INSERT INTO projection_projects VALUES (?, ?)", ("p-dg", str(repo_dg)))
            conn.execute("INSERT INTO projection_projects VALUES (?, ?)", ("p-other", str(other_repo)))
            for tid, pid, wt in (
                ("thread:delegated-task:ag-wt-a", "p-dg", str(wt_lane_a)),
                ("thread:delegated-task:ag-other", "p-other", None),
                ("thread:delegated-task:cc-wt-a", "p-dg", str(wt_lane_a)),
                ("thread:delegated-task:cx-wt-a", "p-dg", str(wt_lane_a)),
            ):
                conn.execute(
                    "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?)",
                    (tid, pid, json.dumps({"worktreePath": wt, "lineage": {"relationshipToParent": "subagent"}})),
                )
            for pt_id, tid, prov, nid in (
                ("pt-ag-a", "thread:delegated-task:ag-wt-a", "antigravity", "conv-ag-a"),
                ("pt-ag-o", "thread:delegated-task:ag-other", "antigravity", "conv-ag-o"),
                ("pt-cc-a", "thread:delegated-task:cc-wt-a", "claudeAgent", "cc-wt-a"),
                ("pt-cx-a", "thread:delegated-task:cx-wt-a", "codex", "cx-wt-a"),
            ):
                conn.execute(
                    "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
                    (pt_id, tid, prov, json.dumps({"nativeThreadRef": {"nativeId": nid}})),
                )
            conn.commit()
        finally:
            conn.close()

        # 1. Antigravity: T3 worktreePath=lane-a must NOT be overridden when prompt cites integrate first.
        ag_a_path = (
            home / ".t3" / "userdata" / "providers" / "antigravity" / "h"
            / "brain" / "conv-ag-a" / ".system_generated" / "logs" / "transcript.jsonl"
        )
        ag_a_path.parent.mkdir(parents=True)
        ag_a_lines = [
            json.dumps({
                "step_index": 0, "type": "USER_INPUT",
                "content": f"Compare against {wt_integrate} before editing {wt_lane_a}.",
            }),
            json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-08T13:00:00Z",
                "model": "gemini-4-neon-medium", "input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 10,
            }),
        ]
        ag_a_path.write_text("\n".join(ag_a_lines) + "\n", encoding="utf-8")
        ag_a_recs = AntigravityAdapter(t3_db_path=db_path).parse_lines(ag_a_path, ag_a_lines, {}, "h")
        self.assertEqual(str(wt_lane_a), ag_a_recs[0].project)

        # 2. Antigravity: unrelated repo cwd citing a data-grid lane path stays on other_repo.
        ag_o_path = (
            home / ".t3" / "userdata" / "providers" / "antigravity" / "h"
            / "brain" / "conv-ag-o" / ".system_generated" / "logs" / "transcript.jsonl"
        )
        ag_o_path.parent.mkdir(parents=True)
        ag_o_lines = [
            json.dumps({
                "step_index": 0, "type": "USER_INPUT",
                "content": f"Check how {wt_lane_a} implemented this pattern.",
            }),
            json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-08T13:01:00Z",
                "model": "gemini-4-neon-medium", "input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 10,
            }),
        ]
        ag_o_path.write_text("\n".join(ag_o_lines) + "\n", encoding="utf-8")
        ag_o_recs = AntigravityAdapter(t3_db_path=db_path).parse_lines(ag_o_path, ag_o_lines, {}, "h")
        self.assertEqual(str(other_repo), ag_o_recs[0].project)

        # 3. Claude Code: unrelated repo cwd citing a lane path stays on other_repo.
        cc_path = home / ".claude" / "projects" / "other" / "cc-other.jsonl"
        cc_path.parent.mkdir(parents=True)
        cc_lines = [
            json.dumps({
                "type": "user", "cwd": str(other_repo), "sessionId": "cc-other",
                "message": {"content": f"Act as the review sub-agent.\nCompare with {wt_lane_a}."},
            }),
            json.dumps({
                "type": "assistant", "cwd": str(other_repo), "sessionId": "cc-other",
                "timestamp": "2026-12-08T13:02:00Z",
                "message": {
                    "id": "m-cc-o", "model": "claude-fable-5-2",
                    "usage": {"input_tokens": 100, "output_tokens": 10, "cache_read_input_tokens": 0},
                    "content": [],
                },
            }),
        ]
        cc_path.write_text("\n".join(cc_lines) + "\n", encoding="utf-8")
        cc_recs = ClaudeCodeAdapter(t3_db_path=db_path).parse_lines(cc_path, cc_lines, {}, "h")
        self.assertEqual(str(other_repo), cc_recs[0].project)

        # 4. Codex: unrelated repo cwd citing a lane path stays on other_repo; T3 worktreePath stays on lane-a.
        cx_other = home / ".codex" / "sessions" / "2026" / "12" / "08" / "rollout-2026-12-08T13-03-00-cx-o.jsonl"
        cx_other.parent.mkdir(parents=True)
        cx_other_lines = [
            json.dumps({
                "timestamp": "2026-12-08T13:03:00Z", "type": "session_meta",
                "payload": {"session_id": "cx-o", "cwd": str(other_repo)},
            }),
            json.dumps({
                "timestamp": "2026-12-08T13:03:01Z", "type": "event_msg",
                "payload": {"type": "user_message", "message": f"Act as the review sub-agent.\nSee {wt_lane_a}."},
            }),
            json.dumps({
                "timestamp": "2026-12-08T13:03:05Z", "type": "token_usage_record",
                "payload": {"response_id": "cx-r1", "usage": {"input_tokens": 100, "output_tokens": 10}},
            }),
        ]
        cx_other.write_text("\n".join(cx_other_lines) + "\n", encoding="utf-8")
        cx_o_recs = CodexAdapter(t3_db_path=db_path).parse_lines(cx_other, cx_other_lines, {}, "h")
        self.assertEqual(str(other_repo), cx_o_recs[0].project)

        cx_a = home / ".codex" / "sessions" / "2026" / "12" / "08" / "rollout-2026-12-08T13-04-00-cx-wt-a.jsonl"
        cx_a_lines = [
            json.dumps({
                "timestamp": "2026-12-08T13:04:00Z", "type": "session_meta",
                "payload": {"session_id": "cx-wt-a", "cwd": ""},
            }),
            json.dumps({
                "timestamp": "2026-12-08T13:04:01Z", "type": "event_msg",
                "payload": {"type": "user_message", "message": f"Compare {wt_integrate} vs {wt_lane_a}."},
            }),
            json.dumps({
                "timestamp": "2026-12-08T13:04:05Z", "type": "token_usage_record",
                "payload": {"response_id": "cx-r2", "usage": {"input_tokens": 100, "output_tokens": 10}},
            }),
        ]
        cx_a.write_text("\n".join(cx_a_lines) + "\n", encoding="utf-8")
        cx_a_recs = CodexAdapter(t3_db_path=db_path).parse_lines(cx_a, cx_a_lines, {}, "h")
        self.assertEqual(str(wt_lane_a), cx_a_recs[0].project)

    def test_common_dir_roots_project_scoping_and_non_subagent_parent_threads(self) -> None:
        repo_dg = self.tmp / "repos" / "data-grid"
        monorepo_sub = repo_dg / "packages" / "data-grid"
        monorepo_sub.mkdir(parents=True)

        lanes_dir = self.tmp / "lanes-roots"
        lanes_dir.mkdir()
        # Landed lane with worktree=None: root must come from common_dir.
        (lanes_dir / "dg-landed.json").write_text(
            json.dumps({
                "id": "dg-landed", "status": "landed", "common_dir": str(repo_dg / ".git"),
                "worktree": None, "agents": [],
            }),
            encoding="utf-8",
        )
        idx = LaneIndex(load_lanes([lanes_dir]), coordinator_sessions={"coord-1": str(repo_dg)})

        def _mk(proj: str, *, role: str = "main", sid: str = "coord-1") -> RequestRecord:
            return RequestRecord(
                provider="antigravity", request_id="r", time="2026-12-08T14:00:00Z", day="2026-12-08",
                host="h", project=proj, session_id=sid, agent_id=sid,
                agent_role=role, agent_type="antigravity", transcript_path="",
                model="gemini-4-neon-medium", effort="medium",
                input_tokens=100, output_tokens=10, cache_read_tokens=0, cache_write_tokens=0,
            )

        # 1. common_dir root matches repo root and monorepo subdir even when worktree is None.
        m_root = idx.match(_mk(str(repo_dg)))
        self.assertIsNotNone(m_root)
        assert m_root is not None
        self.assertEqual("coordinator", m_root.lane_id)
        self.assertEqual("data-grid", m_root.project)

        m_sub = idx.match(_mk(str(monorepo_sub)))
        self.assertIsNotNone(m_sub)
        assert m_sub is not None
        self.assertEqual("coordinator", m_sub.lane_id)
        self.assertEqual("data-grid", m_sub.project)

        # 2. Unrelated paths sharing only bare basename must NOT match data-grid!
        self.assertIsNone(idx.match(_mk("/srv/forks/data-grid")))
        self.assertIsNone(idx.match(_mk("/srv/other/packages/data-grid")))

        # 3. Cleaned-up lane-<id> worktree fallback is scoped to the lane's parent repo.
        m_wt_ok = idx.match(_mk(f"{repo_dg}/.claude/worktrees/lane-dg-landed", role="subagent", sid="s-other"))
        self.assertIsNotNone(m_wt_ok)
        assert m_wt_ok is not None
        self.assertEqual("dg-landed", m_wt_ok.lane_id)
        self.assertIsNone(idx.match(_mk("/Users/test/other-repo/.claude/worktrees/lane-dg-landed", sid="s-other")))
        self.assertIsNone(idx.match(_mk("/srv/forks/data-grid/.claude/worktrees/lane-dg-landed", sid="s-other")))

        # 4. Non-subagent fork/handoff with parentThreadId must NOT mark parent as coordinator.
        db_path = self.tmp / "fork-test.sqlite"
        _create_t3_sqlite(db_path)
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?)",
                ("parent-forked", "proj-dg", json.dumps({"title": "Normal thread"})),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?)",
                (
                    "child-fork",
                    "proj-dg",
                    json.dumps({"lineage": {"parentThreadId": "parent-forked", "relationshipToParent": "fork"}}),
                ),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?)",
                (
                    "child-handoff",
                    "proj-dg",
                    json.dumps({"lineage": {"parentThreadId": "parent-forked", "relationshipToParent": "handoff"}}),
                ),
            )
            conn.commit()
        finally:
            conn.close()
        t3_idx = T3WorkspaceIndex.from_sqlite(db_path, providers=None)
        self.assertNotIn("parent-forked", t3_idx.coordinator_sessions())

    def test_delegated_subagents_inherit_parent_lane_or_coordinator(self) -> None:
        home = self.tmp / "home-inherit"
        repo = home / "nomlex"
        repo.mkdir(parents=True)
        wt = f"{repo}/.claude/worktrees"
        lanes_dir = self.tmp / "lanes-inherit"
        lanes_dir.mkdir()
        for lane_id, agents in (("l1", [{"thread_id": "t-lane"}]), ("l2", [])):
            (lanes_dir / f"{lane_id}.json").write_text(
                json.dumps({
                    "id": lane_id, "status": "active", "common_dir": str(repo / ".git"),
                    "worktree": f"{wt}/lane-{lane_id}", "agents": agents,
                }),
                encoding="utf-8",
            )

        db_path = home / ".t3" / "userdata" / "statev2.sqlite"
        _create_t3_sqlite(db_path)
        # thread -> (native id, parent, worktree)
        threads: dict[str, tuple[str, str, str]] = {
            "t-coord": ("n-coord", "", ""),
            "t-child": ("n-child", "t-coord", ""),
            "t-grandchild": ("n-grandchild", "t-child", ""),
            "t-lane": ("n-lane", "t-coord", ""),
            "t-lane-scout": ("n-lane-scout", "t-lane", ""),
            "t-in-l2": ("n-in-l2", "t-coord", f"{wt}/lane-l2"),
            "t-in-l2-scout": ("n-in-l2-scout", "t-in-l2", ""),
            "t-named": ("n-named", "t-coord", f"{wt}/fix-ui"),
            "t-named-scout": ("n-named-scout", "t-named", ""),
            "t-pending": ("n-pending", "t-coord", f"{wt}/lane-new"),
            "t-pending-scout": ("n-pending-scout", "t-pending", ""),
            "t-loop-a": ("n-loop-a", "t-loop-b", ""),
            "t-loop-b": ("n-loop-b", "t-loop-a", ""),
        }
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("INSERT INTO projection_projects VALUES (?, ?)", ("proj-nx", str(repo)))
            for tid, (native, parent, worktree) in threads.items():
                lineage = {"parentThreadId": parent, "relationshipToParent": "subagent"} if parent else {}
                conn.execute(
                    "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?)",
                    (tid, "proj-nx", json.dumps({"worktreePath": worktree or None, "lineage": lineage})),
                )
                conn.execute(
                    "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
                    (f"pt-{tid}", tid, "antigravity", json.dumps({"nativeThreadRef": {"nativeId": native}})),
                )
            conn.commit()
        finally:
            conn.close()

        ctx = load_t3_lane_context(home)
        idx = LaneIndex(
            load_lanes([lanes_dir]),
            session_aliases=ctx.session_aliases,
            coordinator_sessions=ctx.coordinator_sessions,
            session_parents=ctx.session_parents,
            session_worktrees=ctx.session_worktrees,
        )

        def _rec(sid: str, agent: str, project: str, role: str = "subagent") -> RequestRecord:
            return RequestRecord(
                provider="antigravity", request_id=f"{sid}:{agent}:{project}", time="2026-12-21T10:00:00Z",
                day="2026-12-21", host="h", project=project, session_id=sid, agent_id=agent, agent_role=role,
                agent_type=role, transcript_path="", model="claude-opus-5-6", effort="",
                input_tokens=100, output_tokens=10, cache_read_tokens=0, cache_write_tokens=0,
            )

        root = str(repo)
        cases: tuple[tuple[str, RequestRecord, str], ...] = (
            ("Antigravity child of a coordinator", _rec("t-child", "n-child", root), "coordinator"),
            ("child without a cwd uses the parent's workspace", _rec("t-child", "n-child", ""), "coordinator"),
            ("grandchild", _rec("t-grandchild", "n-grandchild", root), "coordinator"),
            ("Claude Code child sharing the session id", _rec("n-coord", "agent-1", root), "coordinator"),
            ("Claude Code delegate known by native id", _rec("n-child", "n-child", root), "coordinator"),
            ("child of a lane's agent", _rec("t-lane-scout", "n-lane-scout", root), "l1"),
            ("child of a thread in a lane worktree", _rec("t-in-l2-scout", "n-in-l2-scout", root), "l2"),
            ("child of a thread in a named worktree", _rec("t-named-scout", "n-named-scout", root), "fix-ui"),
            ("own lane worktree beats the parent", _rec("t-lane-scout", "n-lane-scout", f"{wt}/lane-l2"), "l2"),
            ("own unregistered lane waits for its JSON", _rec("t-child", "n-child", f"{wt}/lane-new"), ""),
            ("parent's unregistered lane waits too", _rec("t-pending-scout", "n-pending-scout", root), ""),
            ("coordinator child in an unknown repo", _rec("t-child", "n-child", "/srv/forks/nomlex"), ""),
            ("lineage cycle", _rec("t-loop-a", "n-loop-a", root), ""),
            ("main session never inherits", _rec("t-child", "n-child", root, "main"), ""),
        )
        for name, rec, expected in cases:
            with self.subTest(name):
                idx.attribute([rec])
                self.assertEqual(expected, rec.lane_id)
                self.assertEqual("nomlex" if expected else "", rec.lane_project)

        # One orchestrator with many delegates: nearly all usage has a lane now.
        fleet = [_rec("t-coord", "n-coord", root, "main"), *(_rec("n-coord", f"agent-{i}", root) for i in range(9))]
        idx.attribute(fleet)
        health = build_report(fleet, load_pricing(self.tmp / "missing.toml"), lane_index=idx)["health"]
        self.assertEqual(0.0, health["unattributed_wu_pct"])

    def test_coordinator_excluded_from_day_week_lane_counts_and_keeps_coordinator_status(self) -> None:
        coord_rec = RequestRecord(
            provider="antigravity", request_id="r-c", time="2026-12-08T15:00:00Z", day="2026-12-08",
            host="h", project="/Users/test/pruned-proj", session_id="c1", agent_id="c1",
            agent_role="main", agent_type="antigravity", transcript_path="",
            model="gemini-4-neon-medium", effort="medium",
            input_tokens=100, output_tokens=10, cache_read_tokens=0, cache_write_tokens=0,
            lane_id="coordinator", lane_project="pruned-proj",
        )
        lane_rec = RequestRecord(
            provider="antigravity", request_id="r-l", time="2026-12-08T15:05:00Z", day="2026-12-08",
            host="h", project="/Users/test/pruned-proj/.claude/worktrees/lane-l1", session_id="l1", agent_id="l1",
            agent_role="subagent", agent_type="antigravity", transcript_path="",
            model="gemini-4-neon-medium", effort="medium",
            input_tokens=100, output_tokens=10, cache_read_tokens=0, cache_write_tokens=0,
            lane_id="l1", lane_project="pruned-proj",
        )
        pricing = load_pricing(self.tmp / "missing.toml")

        # 1. With lane_index=None: coordinator status is still "coordinator", and by_day/by_week count only real lanes.
        rep_none = build_report([coord_rec, lane_rec], pricing, lane_index=None)
        self.assertEqual("coordinator", rep_none["by_lane"]["coordinator"]["status"])
        self.assertEqual(1, rep_none["by_day"]["2026-12-08"]["lanes"])
        self.assertEqual(1, rep_none["by_week"]["2026-W50"]["lanes"])

        # 2. With empty LaneIndex (old project lanes pruned): coordinator status is still "coordinator".
        rep_pruned = build_report([coord_rec], pricing, lane_index=LaneIndex([]))
        self.assertEqual("coordinator", rep_pruned["by_lane"]["coordinator"]["status"])
        self.assertEqual(0, rep_pruned["by_day"]["2026-12-08"]["lanes"])
        self.assertEqual(0, rep_pruned["by_week"]["2026-W50"]["lanes"])

    def test_session_roles_survive_multi_lane_specifiers_overall_reviews_and_transcript_matches(self) -> None:
        lanes_dir = self.tmp / "lanes-roles"
        lanes_dir.mkdir()
        tp_rev = str(self.tmp / "rev-transcript.jsonl")
        (lanes_dir / "l1.json").write_text(
            json.dumps({
                "id": "l1", "status": "active", "common_dir": "/Users/test/fathers/.git",
                "agents": [{"kind": "claude-code", "transcript_path": tp_rev, "subagent_id": "sub-rev-1"}],
                "specifier": {"session": "multi-spec-sess"},
            }),
            encoding="utf-8",
        )
        (lanes_dir / "l2.json").write_text(
            json.dumps({
                "id": "l2", "status": "active", "common_dir": "/Users/test/fathers/.git",
                "agents": [],
                "specifier": {"session": "multi-spec-sess"},
            }),
            encoding="utf-8",
        )
        (lanes_dir / "l1.review.json").write_text(
            json.dumps({"lane": "l1", "session": "single-rev-sess"}),
            encoding="utf-8",
        )
        (lanes_dir / "_overall.batch.review.json").write_text(
            json.dumps({"kind": "overall", "covers": ["l1", "l2"], "session": "overall-rev-sess"}),
            encoding="utf-8",
        )
        idx = LaneIndex(load_lanes([lanes_dir]))

        # Multi-lane to-spec session: lane withheld (None), role "specify" preserved!
        spec_rec = RequestRecord(
            provider="claude-code", request_id="r-ms", time="2026-12-08T16:00:00Z", day="2026-12-08",
            host="h", project="", session_id="multi-spec-sess", agent_id="multi-spec-sess",
            agent_role="subagent", agent_type="subagent", transcript_path="",
            model="claude-fable-5-2", effort="high",
            input_tokens=100, output_tokens=10, cache_read_tokens=0, cache_write_tokens=0,
        )
        lane_ms, role_ms = idx.match_with_role(spec_rec)
        self.assertIsNone(lane_ms)
        self.assertEqual("specify", role_ms)

        # Multi-lane _overall.*.review.json session: lane withheld (None), role "review" preserved!
        overall_rec = RequestRecord(
            provider="claude-code", request_id="r-ov", time="2026-12-08T16:01:00Z", day="2026-12-08",
            host="h", project="", session_id="overall-rev-sess", agent_id="overall-rev-sess",
            agent_role="subagent", agent_type="subagent", transcript_path="",
            model="claude-fable-5-2", effort="high",
            input_tokens=100, output_tokens=10, cache_read_tokens=0, cache_write_tokens=0,
        )
        lane_ov, role_ov = idx.match_with_role(overall_rec)
        self.assertIsNone(lane_ov)
        self.assertEqual("review", role_ov)

        # by_transcript and by_subagent matches also consult session_roles.
        tp_rec = RequestRecord(
            provider="claude-code", request_id="r-tp", time="2026-12-08T16:02:00Z", day="2026-12-08",
            host="h", project="", session_id="single-rev-sess", agent_id="sub-rev-1",
            agent_role="subagent", agent_type="subagent", transcript_path=tp_rev,
            model="claude-fable-5-2", effort="high",
            input_tokens=100, output_tokens=10, cache_read_tokens=0, cache_write_tokens=0,
        )
        lane_tp, role_tp = idx.match_with_role(tp_rec)
        self.assertIsNotNone(lane_tp)
        assert lane_tp is not None
        self.assertEqual("l1", lane_tp.lane_id)
        self.assertEqual("review", role_tp)

        sub_rec = RequestRecord(
            provider="claude-code", request_id="r-sub", time="2026-12-08T16:03:00Z", day="2026-12-08",
            host="h", project="", session_id="single-rev-sess", agent_id="sub-rev-1",
            agent_role="subagent", agent_type="subagent", transcript_path="",
            model="claude-fable-5-2", effort="high",
            input_tokens=100, output_tokens=10, cache_read_tokens=0, cache_write_tokens=0,
        )
        lane_sub, role_sub = idx.match_with_role(sub_rec)
        self.assertIsNotNone(lane_sub)
        assert lane_sub is not None
        self.assertEqual("l1", lane_sub.lane_id)
        self.assertEqual("review", role_sub)

    def test_title_role_fallback_false_positives_and_cache_miss_precedence_and_cursor_safety(self) -> None:
        # 1. Title fallback must NOT misclassify ordinary task titles as review/audit/critique.
        for non_role_title in (
            "Address blind review findings for dg-1",
            "Code review dashboard UI",
            "Fix flaky auditor test",
            "Critique-driven refactor",
            "Research where parse is called",
        ):
            self.assertEqual("", extract_task_role_from_title(non_role_title), non_role_title)
        self.assertEqual("research", extract_task_role_from_title("Research: root cause analysis"))
        self.assertEqual("research", extract_task_role_from_title("researcher (primary): check API"))

        # 2. Cache-miss precedence: TTL expiry and explicit prefix_mutated beat unmarked compaction & effort_change.
        goog = policy_for_provider("antigravity")
        anth = policy_for_provider("claude-code")
        self.assertEqual(
            (True, "prefix_mutated"),
            detect_cache_miss(
                is_first=False, context_tokens=40_000, prev_context_tokens=120_000,
                input_tokens=38_000, cache_read_tokens=2_000, cache_write_tokens=0,
                cache_write_ttl_buckets={}, agent_role="main", gap_seconds=15.0,
                prev_model="m", model="m", compacted=False, prefix_mutated=True,
                prev_effort="medium", effort="high", policy=goog,
            ),
        )
        self.assertEqual(
            (True, "resume"),
            detect_cache_miss(
                is_first=False, context_tokens=40_000, prev_context_tokens=120_000,
                input_tokens=38_000, cache_read_tokens=2_000, cache_write_tokens=0,
                cache_write_ttl_buckets={}, agent_role="main", gap_seconds=4000.0,
                prev_model="m", model="m", compacted=False,
                prev_effort="medium", effort="high", policy=goog,
            ),
        )
        # Boundary test around 0.5 drop ratio: exact 0.5 is NOT unmarked compaction; < 0.5 IS compaction.
        self.assertEqual(
            (True, "unknown"),
            detect_cache_miss(
                is_first=False, context_tokens=50_000, prev_context_tokens=100_000,
                input_tokens=48_000, cache_read_tokens=2_000, cache_write_tokens=0,
                cache_write_ttl_buckets={}, agent_role="main", gap_seconds=15.0,
                prev_model="m", model="m", compacted=False, policy=anth,
            ),
        )
        self.assertEqual(
            (True, "compaction"),
            detect_cache_miss(
                is_first=False, context_tokens=49_999, prev_context_tokens=100_000,
                input_tokens=47_999, cache_read_tokens=2_000, cache_write_tokens=0,
                cache_write_ttl_buckets={}, agent_role="main", gap_seconds=15.0,
                prev_model="m", model="m", compacted=False, policy=anth,
            ),
        )

        # 3. Claude Code cursor boundary: non-string last_entry["prev_effort"] is ignored safely.
        cc_path = self.tmp / "cc-corrupt-effort.jsonl"
        corrupt_cursor: dict[str, object] = {
            "seen_ids": ["m1"],
            "prev_time": "2026-12-08T10:00:00Z",
            "prev_model": "claude-fable-5-2",
            "prev_effort": "high",
            "prev_context_tokens": 55_000,
            "last_entry": {
                "msg_id": "m1",
                "timestamp": "2026-12-08T10:00:10Z",
                "cwd": "/repo",
                "session_id": "s1",
                "model": "claude-fable-5-2",
                "effort": "high",
                "usage": {"input_tokens": 55_000, "output_tokens": 10, "cache_read_input_tokens": 0},
                "tools": [],
                "shell_commands": [],
                "compacted": False,
                "prev_time": "2026-12-08T10:00:00Z",
                "prev_model": "claude-fable-5-2",
                "prev_effort": 123,
                "prev_context_tokens": 55_000,
            },
        }
        stream_line = json.dumps({
            "type": "assistant", "sessionId": "s1", "cwd": "/repo", "timestamp": "2026-12-08T10:00:10Z",
            "effort": "high",
            "message": {
                "id": "m1", "model": "claude-fable-5-2",
                "usage": {"input_tokens": 55_000, "output_tokens": 50, "cache_read_input_tokens": 0},
                "content": [],
            },
        })
        recs = ClaudeCodeAdapter().parse_lines(cc_path, [stream_line], corrupt_cursor, "h")
        self.assertEqual(1, len(recs))
        self.assertEqual("unknown", recs[0].cache_miss_reason)

        # 4. cli.cmd_report forwards --models to store.collect(models_path=...).
        custom_models = self.tmp / "custom-models.toml"
        custom_models.write_text("[providers.anthropic]\ncache_ttl_minutes = 60\n", encoding="utf-8")
        buf = io.StringIO()
        with (
            mock.patch.object(RollupStore, "collect") as mock_collect,
            mock.patch.object(RollupStore, "read_records", return_value=[]),
            contextlib.redirect_stdout(buf),
        ):
            rc = cli.main([
                "report", "--state-dir", str(self.tmp / "st-cli"),
                "--models", str(custom_models), "--json",
            ])
        self.assertEqual(0, rc)
        mock_collect.assert_called_once_with(models_path=custom_models)


if __name__ == "__main__":
    unittest.main()
