"""Standalone repo / branch / worktree / T3-thread attribution when Lanefather state is absent."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from tokenfather.attribution import LaneIndex, discover_lane_dirs, load_lanes
from tokenfather.pricing import load_pricing
from tokenfather.report import build_report
from tokenfather.schema import RequestRecord

GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def _rec(request_id: str, project: str, *, session_id: str = "sess-1", agent_role: str = "main") -> RequestRecord:
    return RequestRecord(
        provider="antigravity",
        request_id=request_id,
        time="2026-12-20T12:00:00Z",
        day="2026-12-20",
        host="h",
        project=project,
        session_id=session_id,
        agent_id=session_id,
        agent_role=agent_role,
        agent_type="antigravity",
        transcript_path="",
        model="gemini-4-neon-medium",
        effort="medium",
        input_tokens=1000,
        output_tokens=200,
        cache_read_tokens=0,
        cache_write_tokens=0,
    )


class StandaloneAttributionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="tokenfather-standalone-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _git(self, where: Path, *args: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(where), *args],
            capture_output=True,
            text=True,
            timeout=30,
            env={**os.environ, **GIT_ENV},
        )
        self.assertEqual(0, done.returncode, done.stderr)
        return done.stdout

    def test_t3_multi_repo_and_single_repo_worktree_attribution_without_lanefather(self) -> None:
        # Zero Lanefather state directory anywhere under fake home.
        fake_home = self.tmp / "home"
        fake_home.mkdir()
        self.assertEqual([], discover_lane_dirs(fake_home))
        idx = LaneIndex(load_lanes([]))

        multi = _rec("r1", "/Users/alice/.t3/worktrees/my-workspace/t3-724dc0e2/fathers/spawnfather")
        single = _rec("r2", "/Users/alice/.t3/worktrees/data-grid/t3-abc999")
        claude_wt = _rec("r3", "/Users/alice/projects/fathers/.claude/worktrees/fix-auth/tokenfather")
        codex_wt = _rec("r4", "/Users/alice/projects/web/.codex/worktrees/perf-pass")
        empty = _rec("r5", "")

        idx.attribute([multi, single, claude_wt, codex_wt, empty])

        self.assertEqual(("fathers", "t3-724dc0e2"), (multi.lane_project, multi.lane_id))
        self.assertEqual(("data-grid", "t3-abc999"), (single.lane_project, single.lane_id))
        self.assertEqual(("fathers", "fix-auth"), (claude_wt.lane_project, claude_wt.lane_id))
        self.assertEqual(("web", "perf-pass"), (codex_wt.lane_project, codex_wt.lane_id))
        self.assertEqual(("", ""), (empty.lane_project, empty.lane_id))

        # Status metadata is preserved via get_lane() for report generation.
        multi_meta = idx.get_lane("t3-724dc0e2", "fathers")
        self.assertIsNotNone(multi_meta)
        assert multi_meta is not None
        self.assertEqual("t3-thread", multi_meta.status)

        claude_meta = idx.get_lane("fix-auth", "fathers")
        self.assertIsNotNone(claude_meta)
        assert claude_meta is not None
        self.assertEqual("worktree", claude_meta.status)

    def test_custom_t3_worktrees_dir_env_override(self) -> None:
        custom_root = self.tmp / "custom-t3"
        prev = os.environ.get("T3_WORKTREES_DIR")
        os.environ["T3_WORKTREES_DIR"] = str(custom_root)
        try:
            idx = LaneIndex([])
            rec = _rec("r-env", str(custom_root / "ws" / "t3-custom1" / "backend" / "pkg"))
            idx.attribute([rec])
            self.assertEqual(("backend", "t3-custom1"), (rec.lane_project, rec.lane_id))
        finally:
            if prev is None:
                os.environ.pop("T3_WORKTREES_DIR", None)
            else:
                os.environ["T3_WORKTREES_DIR"] = prev

    @unittest.skipUnless(shutil.which("git"), "no git here")
    def test_git_repo_branch_and_report_without_lanefather(self) -> None:
        repo = self.tmp / "my-service"
        self._git(self.tmp, "init", "-q", "-b", "feat/simplify", str(repo))
        (repo / "README.md").write_text("hi\n", encoding="utf-8")
        self._git(repo, "add", ".")
        self._git(repo, "commit", "-q", "-m", "init")
        subdir = repo / "src" / "api"
        subdir.mkdir(parents=True)

        # Also create a detached-HEAD linked worktree outside .claude/worktrees.
        detached_wt = self.tmp / "detached-checkout"
        self._git(repo, "worktree", "add", "-q", "--detach", str(detached_wt), "HEAD")
        head_sha = self._git(repo, "rev-parse", "HEAD").strip()

        idx = LaneIndex([])
        branch_rec = _rec("r-branch", str(subdir))
        detached_rec = _rec("r-detached", str(detached_wt))
        deleted_rec = _rec("r-deleted", "/Users/alice/archived-repo")
        idx.attribute([branch_rec, detached_rec, deleted_rec])

        self.assertEqual(("my-service", "feat/simplify"), (branch_rec.lane_project, branch_rec.lane_id))
        self.assertEqual(("my-service", head_sha[:8]), (detached_rec.lane_project, detached_rec.lane_id))
        self.assertEqual(("archived-repo", "workspace"), (deleted_rec.lane_project, deleted_rec.lane_id))

        rep = build_report(
            [branch_rec, detached_rec, deleted_rec],
            load_pricing(self.tmp / "missing.toml"),
            lane_index=idx,
        )
        self.assertEqual(0, rep["health"]["unattributed_requests"])
        self.assertEqual(0.0, rep["health"]["unattributed_wu_pct"])
        by_lane = {(row["project"], row["lane_id"]): row["status"] for row in rep["by_lane"].values()}
        self.assertEqual("branch", by_lane[("my-service", "feat/simplify")])
        self.assertEqual("branch", by_lane[("my-service", head_sha[:8])])
        self.assertEqual("repo", by_lane[("archived-repo", "workspace")])

    def test_backward_compatibility_when_lanefather_state_exists(self) -> None:
        lanes_dir = self.tmp / "lanefather"
        lanes_dir.mkdir()
        wt = self.tmp / "fathers" / ".claude" / "worktrees" / "lane-99"
        wt.mkdir(parents=True)
        (lanes_dir / "lane-99.json").write_text(
            json.dumps({
                "id": "lane-99",
                "project": "fathers",
                "status": "active",
                "worktree": str(wt),
                "agents": [{"session_id": "sess-lane-99"}],
            }),
            encoding="utf-8",
        )

        idx = LaneIndex(load_lanes([lanes_dir]))
        matched_lane = _rec("r-lf", str(wt), session_id="sess-lane-99")
        t3_rec = _rec("r-t3", "/Users/alice/.t3/worktrees/ws/t3-new1/fathers", session_id="sess-t3")
        idx.attribute([matched_lane, t3_rec])

        self.assertEqual(("fathers", "lane-99"), (matched_lane.lane_project, matched_lane.lane_id))
        self.assertEqual(("fathers", "t3-new1"), (t3_rec.lane_project, t3_rec.lane_id))

    def test_f7_standalone_statuses_survive_rollup_store_collect_read_report(self) -> None:
        from tokenfather.store import RollupStore

        state_dir = self.tmp / "rollup-state"
        store = RollupStore(state_dir, events_log=self.tmp / "events.jsonl")
        idx_collect = LaneIndex([])
        rec_t3 = _rec("r-t3", "/Users/alice/.t3/worktrees/data-grid/t3-abc999")
        rec_wt = _rec("r-wt", "/Users/alice/fathers/.claude/worktrees/fix-auth")
        idx_collect.attribute([rec_t3, rec_wt])
        store.daily_dir.mkdir(parents=True, exist_ok=True)
        (store.daily_dir / "2026-12-20.jsonl").write_text(
            "\n".join(json.dumps(r.to_dict()) for r in (rec_t3, rec_wt)) + "\n",
            encoding="utf-8",
        )

        # Fresh LaneIndex([]) simulating `tokenfather report` in a separate process.
        fresh_idx = LaneIndex([])
        loaded = store.read_records(lane_index=fresh_idx)
        rep = build_report(loaded, load_pricing(self.tmp / "missing.toml"), lane_index=fresh_idx)
        by_lane = {(row["project"], row["lane_id"]): row["status"] for row in rep["by_lane"].values()}
        self.assertEqual("t3-thread", by_lane[("data-grid", "t3-abc999")])
        self.assertEqual("worktree", by_lane[("fathers", "fix-auth")])

    @unittest.skipUnless(shutil.which("git"), "no git here")
    def test_f8_single_repo_t3_worktree_subdir_attributes_to_project_not_subdir(self) -> None:
        # On-disk single-repo T3 worktree with a `src` subdir.
        repo = self.tmp / "data-grid"
        self._git(self.tmp, "init", "-q", "-b", "main", str(repo))
        (repo / "README.md").write_text("hi\n", encoding="utf-8")
        self._git(repo, "add", ".")
        self._git(repo, "commit", "-q", "-m", "init")
        t3_root = self.tmp / ".t3" / "worktrees"
        single_wt = t3_root / "data-grid" / "t3-abc999"
        single_wt.parent.mkdir(parents=True, exist_ok=True)
        self._git(repo, "worktree", "add", "-q", "-b", "t3/abc", str(single_wt), "main")
        subdir = single_wt / "src"
        subdir.mkdir()

        idx = LaneIndex([])
        on_disk_rec = _rec("r-disk", str(subdir))
        deleted_rec = _rec("r-del", "/Users/alice/.t3/worktrees/data-grid/t3-abc999/src")
        idx.attribute([on_disk_rec, deleted_rec])
        self.assertEqual(("data-grid", "t3-abc999"), (on_disk_rec.lane_project, on_disk_rec.lane_id))
        self.assertEqual(("data-grid", "t3-abc999"), (deleted_rec.lane_project, deleted_rec.lane_id))

    @unittest.skipUnless(shutil.which("git"), "no git here")
    def test_f9_lanefather_known_project_root_preserves_late_binding(self) -> None:
        repo = self.tmp / "known-proj"
        self._git(self.tmp, "init", "-q", "-b", "main", str(repo))
        (repo / "README.md").write_text("hi\n", encoding="utf-8")
        self._git(repo, "add", ".")
        self._git(repo, "commit", "-q", "-m", "init")

        lanes_dir = self.tmp / "lf-f9"
        lanes_dir.mkdir()
        (lanes_dir / "lane-1.json").write_text(
            json.dumps({
                "id": "lane-1",
                "project": "known-proj",
                "status": "active",
                "common_dir": str(repo / ".git"),
                "worktree": str(repo / ".claude" / "worktrees" / "lane-1"),
                "agents": [],
            }),
            encoding="utf-8",
        )
        idx = LaneIndex(load_lanes([lanes_dir]))
        # Main repo turn on a known Lanefather project with no matching lane/coordinator yet must stay unattributed
        # so late binding (e.g. coordinator or lane arrival) still works.
        rec = _rec("r-late", str(repo), session_id="unknown-sess")
        idx.attribute([rec])
        self.assertEqual("", rec.lane_id)

    def test_f10_main_role_in_lane_worktree_attributes_when_lanefather_absent(self) -> None:
        idx = LaneIndex([])
        rec = _rec("r-f10", "/Users/alice/fathers/.claude/worktrees/lane-42/spawnfather", agent_role="main")
        idx.attribute([rec])
        self.assertEqual(("fathers", "lane-42"), (rec.lane_project, rec.lane_id))


if __name__ == "__main__":
    unittest.main()
