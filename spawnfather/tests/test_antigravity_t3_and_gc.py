"""Antigravity / T3 Code session ownership and standalone T3 & .claude/worktrees GC (without Lanefather)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import time
import unittest

from support import FAKE_START, Case, proc, table

from spawnfather import entry, owner, safety, sweep, worktrees

DAY = 86400.0
GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


class AntigravityT3OwnerTests(Case):
    def test_antigravity_detection_and_ancestor_pid_skipping_shell(self) -> None:
        t = table(
            proc(700, cmd="/opt/antigravity/antigravity-acp --stdio", start=FAKE_START),
            proc(710, ppid=700, cmd="/bin/zsh -c spawnfather own -- sleep 60", start=FAKE_START),
            proc(720, ppid=710, cmd="python3 -m spawnfather own -- sleep 60", start=FAKE_START),
        )
        found = owner.detect(
            {"ANTIGRAVITY_CONVERSATION_ID": "conv-abc-123", "SPAWNFATHER_LANE_RECORDS": "/nonexistent"},
            t,
            "/",
            me=720,
        )
        self.assertEqual("antigravity", found["kind"])
        self.assertEqual("conv-abc-123", found["session"])
        self.assertEqual(700, found["pid"])
        self.assertEqual(FAKE_START, found["pid_start"])
        self.assertTrue(safety.antigravity("/opt/antigravity/antigravity-acp --stdio"))
        self.assertTrue(safety.agent(proc(700, cmd="/opt/antigravity/antigravity-acp --stdio")))

    def test_t3_detection_across_env_vars_and_launcher_fallback(self) -> None:
        t = table(
            proc(800, cmd="/Applications/T3 Code.app/Contents/MacOS/T3 Code", start=FAKE_START),
            proc(810, ppid=800, cmd="/bin/zsh -c cmd", start=FAKE_START),
            proc(820, ppid=810, cmd="python3 -m spawnfather own", start=FAKE_START),
        )
        for var in ("T3_THREAD_ID", "T3CODE_THREAD_ID", "T3_CODE_THREAD_ID", "T3_SESSION_ID", "T3_ACP_MCP_ENDPOINT"):
            with self.subTest(var=var):
                found = owner.detect(
                    {var: "thread-xyz", "SPAWNFATHER_LANE_RECORDS": "/nonexistent"},
                    t,
                    "/",
                    me=820,
                )
                self.assertEqual(("t3", "thread-xyz", 800, FAKE_START),
                                 (found["kind"], found["session"], found["pid"], found["pid_start"]))

        # F1: Reject pid <= 1 and unrelated/recycled PID env vars; do not pin transient wrappers or system daemons.
        bad_env_table = table(
            proc(1, ppid=0, cmd="launchd", start=FAKE_START),
            proc(600, ppid=1, cmd="unrelated-daemon", start=FAKE_START),
            proc(850, ppid=1, cmd="tmux new-session", start=FAKE_START),
            proc(855, ppid=850, cmd="npm run dev", start=FAKE_START),
            proc(860, ppid=855, cmd="/bin/zsh -c cmd", start=FAKE_START),
            proc(870, ppid=860, cmd="python3 -m spawnfather own", start=FAKE_START),
        )
        for label, extra_env in (
            ("pid 1 in env", {"T3_PID": "1"}),
            ("unrelated pid in env", {"T3_PID": "600"}),
            ("wrapper + tmux only", {}),
        ):
            with self.subTest(label=label):
                found_none = owner.detect(
                    {"T3_THREAD_ID": "thread-safe", "SPAWNFATHER_LANE_RECORDS": "/nonexistent", **extra_env},
                    bad_env_table,
                    "/",
                    me=870,
                )
                self.assertEqual(("t3", "thread-safe", None),
                                 (found_none["kind"], found_none["session"], found_none["pid"]))

    def test_a_nightly_t3_ancestor_is_an_agent_but_no_owner_process_whose_end_reaps(self) -> None:
        nightly = "/Applications/T3 Code (Nightly).app/Contents/MacOS/T3 Code (Nightly)"
        self.assertEqual("t3", safety.agent_kind(nightly))
        self.assertIsNone(safety.agent_kind("/Applications/T3 Code Notes.app/Contents/MacOS/T3 Code Notes"))
        t = table(
            proc(800, cmd=nightly, start=FAKE_START),
            proc(810, ppid=800, cmd="opencode acp", start=FAKE_START),
            proc(820, ppid=810, cmd="python3 -m spawnfather own", start=FAKE_START),
        )
        for env in ({"T3_THREAD_ID": "thread-n"}, {"ANTIGRAVITY_SESSION_ID": "thread-n"}):
            with self.subTest(env=env):
                found = owner.detect({**env, "SPAWNFATHER_LANE_RECORDS": "/nonexistent"}, t, "/", me=820)
                self.assertEqual(("thread-n", None), (found["session"], found["pid"]))
                self.assertIsNone(owner.alive(found, table(proc(1, ppid=0, cmd="launchd")), []))

    def test_f2_safety_cmd_targets_interpreter_flags_and_inline_code(self) -> None:
        self.assertTrue(safety.t3("node -r ./preload.js /usr/local/bin/t3-code"))
        self.assertFalse(safety.antigravity("python3 -m antigravity"))
        self.assertFalse(safety.t3("node -e t3code"))
        self.assertEqual("antigravity", safety.agent_kind("/opt/antigravity/antigravity-acp"))
        self.assertEqual("t3", safety.agent_kind("node -r ./preload.js /usr/local/bin/t3-code"))

    def test_f3_and_f4_events_actor_and_cpu_session_label_for_antigravity_and_t3(self) -> None:
        from spawnfather import cpu, events

        agy_actor = events.actor_of({"kind": "antigravity", "session": "conv-1", "pid": 700})
        t3_actor = events.actor_of({"kind": "t3", "session": "thread-1", "pid": 800})
        self.assertEqual("agent", agy_actor["type"])
        self.assertEqual("conv-1", agy_actor["session"])
        self.assertEqual("agent", t3_actor["type"])
        self.assertEqual("thread-1", t3_actor["session"])

        t = table(
            proc(700, cmd="/opt/antigravity/antigravity-acp", start=FAKE_START),
            proc(800, cmd="/Applications/T3 Code.app/Contents/MacOS/T3 Code", start=FAKE_START),
        )
        rule = cpu.session_rule(t, sessions=[])
        self.assertEqual("antigravity", rule.claims[700]["label"])
        self.assertEqual("t3", rule.claims[800]["label"])

    def test_both_antigravity_and_t3_prefer_most_specific_session_id(self) -> None:
        t = table(
            proc(900, cmd="/Applications/T3 Code.app/Contents/MacOS/T3 Code", start=FAKE_START),
            proc(905, ppid=900, cmd="/opt/antigravity/antigravity-acp", start=FAKE_START),
            proc(910, ppid=905, cmd="/bin/zsh -c cmd", start=FAKE_START),
            proc(920, ppid=910, cmd="python3 -m spawnfather own", start=FAKE_START),
        )
        # Generic ANTIGRAVITY_AGENT + specific T3_THREAD_ID -> prefers T3_THREAD_ID
        found_t3 = owner.detect(
            {"ANTIGRAVITY_AGENT": "1", "T3_THREAD_ID": "t3-specific", "SPAWNFATHER_LANE_RECORDS": "/nonexistent"},
            t,
            "/",
            me=920,
        )
        self.assertEqual(("t3", "t3-specific", 900), (found_t3["kind"], found_t3["session"], found_t3["pid"]))

        # Specific ANTIGRAVITY_CONVERSATION_ID + generic T3_ACP_MCP_ENDPOINT -> prefers ANTIGRAVITY_CONVERSATION_ID
        found_agy = owner.detect(
            {
                "ANTIGRAVITY_CONVERSATION_ID": "agy-conv-1",
                "T3_ACP_MCP_ENDPOINT": "http://127.0.0.1:9999",
                "SPAWNFATHER_LANE_RECORDS": "/nonexistent",
            },
            t,
            "/",
            me=920,
        )
        self.assertEqual(("antigravity", "agy-conv-1", 905),
                         (found_agy["kind"], found_agy["session"], found_agy["pid"]))

    def test_owner_alive_and_sweep_reaps_exited_antigravity_and_t3_sessions(self) -> None:
        agy_owner = {"kind": "antigravity", "session": "conv-1", "pid": 700, "pid_start": FAKE_START}
        t3_owner = {"kind": "t3", "session": "thread-1", "pid": 800, "pid_start": FAKE_START}
        reused_start = "Thu Nov 12 12:30:00 2026"

        self.assertTrue(owner.alive(agy_owner, table(proc(700, start=FAKE_START)), sessions=[]))
        self.assertFalse(owner.alive(agy_owner, table(proc(700, start=reused_start)), sessions=[]))
        self.assertFalse(owner.alive(agy_owner, table(), sessions=[]))
        self.assertTrue(owner.alive(t3_owner, table(proc(800, start=FAKE_START)), sessions=[]))
        self.assertFalse(owner.alive(t3_owner, table(), sessions=[]))
        self.assertIsNone(owner.alive({"kind": "t3", "session": "thread-1", "pid": None}, table(), sessions=[]))

        # End-to-end sweep test: while ancestor runs, entry stays running; when ancestor exits, sweep reaps it.
        agy_proc = self.fake_proc(cmd="/opt/antigravity/antigravity-acp")
        worker_proc = self.fake_proc(cmd="python3 -m http.server 8000")
        rec = entry.new(
            self.store,
            ["python3", "-m", "http.server", "8000"],
            3600,
            "session",
            "agy-server",
            {"kind": "antigravity", "session": "conv-1", "agent": None, "agent_type": None,
             "pid": agy_proc.pid, "pid_start": FAKE_START, "lane": None},
            "adopt",
            "/",
            now=time.time(),
        )
        rec["state"] = entry.RUNNING
        rec["pid"] = worker_proc.pid
        rec["pgid"] = worker_proc.pgid
        rec["start"] = FAKE_START
        rec["seen"] = worker_proc.cmd
        rec["known"] = [[worker_proc.pid, FAKE_START]]
        self.store.save(rec)

        report_alive = sweep.sweep(self.store, dry_run=True, leases=lambda: ([], ""))
        self.assertEqual([], report_alive["reaped"])
        self.assertEqual(1, report_alive["running"])

        # Antigravity session process exits -> sweep reaps its owned entry as orphaned.
        self.fake_procs.pop(agy_proc.pid)
        report_dead = sweep.sweep(self.store, dry_run=True, leases=lambda: ([], ""))
        self.assertEqual(1, len(report_dead["reaped"]))
        self.assertEqual(rec["id"], report_dead["reaped"][0]["id"])
        self.assertIn("owner gone (antigravity conv-1)", report_dead["reaped"][0]["reason"])
        self.assertEqual("would-stop", report_dead["reaped"][0]["result"])


@unittest.skipUnless(shutil.which("git"), "no git here")
class StandaloneGCTests(Case):
    def setUp(self) -> None:
        super().setUp()
        for name, value in GIT_ENV.items():
            os.environ[name] = value
            self.addCleanup(os.environ.pop, name, None)
        self.env.update(GIT_ENV)

    def git(self, where: Path, *args: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(where), *args],
            capture_output=True,
            text=True,
            timeout=60,
            env={**os.environ, **GIT_ENV},
        )
        self.assertEqual(0, done.returncode, done.stderr)
        return done.stdout

    def make_repo(self, name: str) -> Path:
        origin = self.tmp / f"{name}-origin.git"
        repo = self.tmp / name
        self.git(self.tmp, "init", "-q", "--bare", "-b", "main", str(origin))
        self.git(self.tmp, "init", "-q", "-b", "main", str(repo))
        (repo / "README").write_text(f"{name}\n")
        self.git(repo, "add", ".")
        self.git(repo, "commit", "-q", "-m", "init")
        self.git(repo, "remote", "add", "origin", str(origin))
        self.git(repo, "push", "-q", "origin", "main")
        self.git(repo, "fetch", "-q", "origin")
        return repo.resolve()

    def make_idle(self, path: Path) -> None:
        old = time.time() - 2 * DAY
        gitdir = self.git(path, "rev-parse", "--absolute-git-dir").strip()
        for candidate in [str(path), *(os.path.join(gitdir, n) for n in ("HEAD", "index", "logs/HEAD"))]:
            if os.path.exists(candidate):
                os.utime(candidate, (old, old))

    def test_gc_collects_claude_and_t3_worktrees_without_lanefather(self) -> None:
        # Confirm Lanefather state dir does not exist at all.
        self.assertFalse(Path(os.environ["SPAWNFATHER_LANEFATHER_STATE"]).exists())

        repo = self.make_repo("alpha")
        t3_root = (self.tmp / "t3-worktrees").resolve()

        # 1. Stale merged clean .claude/worktrees/stale-wt -> removed
        claude_stale = repo / ".claude" / "worktrees" / "stale-wt"
        claude_stale.parent.mkdir(parents=True, exist_ok=True)
        self.git(repo, "worktree", "add", "-q", "-b", "feat/stale", str(claude_stale), "main")
        self.make_idle(claude_stale)

        # 2. Dirty .claude/worktrees/dirty-wt -> kept
        claude_dirty = repo / ".claude" / "worktrees" / "dirty-wt"
        self.git(repo, "worktree", "add", "-q", "-b", "feat/dirty", str(claude_dirty), "main")
        (claude_dirty / "wip.txt").write_text("uncommitted\n")
        self.make_idle(claude_dirty)

        # 3. Single-repo T3 worktree under t3_root -> removed even without passing --repo for it
        repo_beta = self.make_repo("beta")
        t3_single = t3_root / "beta" / "t3-single-1"
        t3_single.parent.mkdir(parents=True, exist_ok=True)
        self.git(repo_beta, "worktree", "add", "-q", "-b", "t3/single", str(t3_single), "main")
        self.make_idle(t3_single)

        # Dry run reports what would be removed without deleting anything.
        dry = self.cli("gc", "--dry-run", "--json", "--t3-root", str(t3_root), "--repo", str(repo))
        self.assertEqual(0, dry.returncode, dry.stderr)
        dry_data = json.loads(dry.stdout)
        self.assertEqual(1, dry_data["v"])
        self.assertTrue(dry_data["dry_run"])
        removed_ids = {item["id"] for item in dry_data["removed"]}
        self.assertEqual({str(claude_stale.resolve()), str(t3_single.resolve())}, removed_ids)
        self.assertTrue(claude_stale.exists())
        self.assertTrue(t3_single.exists())

        # Real run removes the stale clean merged ones and keeps the dirty one.
        real = self.cli("gc", "--json", "--t3-root", str(t3_root), "--repo", str(repo))
        self.assertEqual(0, real.returncode, real.stderr)
        real_data = json.loads(real.stdout)
        self.assertEqual({str(claude_stale.resolve()), str(t3_single.resolve())},
                         {item["id"] for item in real_data["removed"]})
        self.assertFalse(claude_stale.exists())
        self.assertFalse(t3_single.exists())
        self.assertTrue(claude_dirty.exists())
        kept_ids = {item["id"] for item in real_data["kept"]}
        self.assertIn(str(claude_dirty.resolve()), kept_ids)

    def test_gc_preserves_t3_multi_repo_sibling_unit_safety(self) -> None:
        repo_a = self.make_repo("svc-a")
        repo_b = self.make_repo("svc-b")
        t3_root = (self.tmp / "t3-multi").resolve()

        # Thread 1: repo_a is clean & merged, repo_b is dirty -> NEITHER may be removed.
        thread_dirty = t3_root / "workspace" / "t3-dirtythread"
        wt_a1 = thread_dirty / "svc-a"
        wt_b1 = thread_dirty / "svc-b"
        thread_dirty.mkdir(parents=True, exist_ok=True)
        self.git(repo_a, "worktree", "add", "-q", "-b", "t3/a1", str(wt_a1), "main")
        self.git(repo_b, "worktree", "add", "-q", "-b", "t3/b1", str(wt_b1), "main")
        (wt_b1 / "uncommitted.txt").write_text("do not delete\n")
        self.make_idle(wt_a1)
        self.make_idle(wt_b1)

        # Thread 2: both repo_a and repo_b are clean, merged, and idle -> BOTH are removed.
        thread_clean = t3_root / "workspace" / "t3-cleanthread"
        wt_a2 = thread_clean / "svc-a"
        wt_b2 = thread_clean / "svc-b"
        thread_clean.mkdir(parents=True, exist_ok=True)
        self.git(repo_a, "worktree", "add", "-q", "-b", "t3/a2", str(wt_a2), "main")
        self.git(repo_b, "worktree", "add", "-q", "-b", "t3/b2", str(wt_b2), "main")
        self.make_idle(wt_a2)
        self.make_idle(wt_b2)

        res = self.cli("gc", "--json", "--t3-root", str(t3_root))
        self.assertEqual(0, res.returncode, res.stderr)
        data = json.loads(res.stdout)
        removed_ids = {item["id"] for item in data["removed"]}
        self.assertEqual({str(wt_a2.resolve()), str(wt_b2.resolve())}, removed_ids)
        self.assertTrue(wt_a1.exists(), "clean sibling in dirty multi-repo T3 thread must not be deleted")
        self.assertTrue(wt_b1.exists(), "dirty sibling in multi-repo T3 thread must not be deleted")
        self.assertFalse(wt_a2.exists())
        self.assertFalse(wt_b2.exists())
        self.assertFalse(thread_clean.exists(), "empty t3-<id> thread directory should be rmdir'd")

    def test_gc_respects_active_lanefather_lanes_when_present(self) -> None:
        repo = self.make_repo("gamma")
        wt = repo / ".claude" / "worktrees" / "lane-42"
        wt.parent.mkdir(parents=True, exist_ok=True)
        self.git(repo, "worktree", "add", "-q", "-b", "lane/42", str(wt), "main")
        self.make_idle(wt)

        lf_state = self.tmp / "lanefather-state"
        lanes_dir = lf_state / "lanes"
        lanes_dir.mkdir(parents=True, exist_ok=True)
        (lf_state / "projects.json").write_text(json.dumps({"v": 1, "projects": [{"state_dir": str(lanes_dir)}]}))
        (lanes_dir / "lane-42.json").write_text(json.dumps({
            "id": "lane-42", "worktree": str(wt.resolve()), "status": "active",
        }))

        env = {**self.env, "SPAWNFATHER_LANEFATHER_STATE": str(lf_state)}
        res = self.cli("gc", "--json", "--repo", str(repo), env=env)
        self.assertEqual(0, res.returncode, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual([], data["removed"])
        self.assertTrue(wt.exists())
        self.assertEqual(1, len(data["kept"]))
        self.assertIn("Lanefather lane", data["kept"][0]["why"])

    def test_t3_root_env_var_override(self) -> None:
        t3_root = (self.tmp / "env-t3").resolve()
        repo = self.make_repo("delta")
        wt = t3_root / "delta" / "t3-env-wt"
        wt.parent.mkdir(parents=True, exist_ok=True)
        self.git(repo, "worktree", "add", "-q", "-b", "t3/env", str(wt), "main")
        self.make_idle(wt)

        env = {**self.env, "T3_WORKTREES_DIR": str(t3_root)}
        res = self.cli("gc", "--json", env=env)
        self.assertEqual(0, res.returncode, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual([str(wt.resolve())], [item["id"] for item in data["removed"]])
        self.assertFalse(wt.exists())
        expected_root = Path(os.environ["T3_WORKTREES_DIR"]) if os.environ.get("T3_WORKTREES_DIR") else None
        self.assertEqual(worktrees.t3_root(None), expected_root)


    def test_f5_gc_does_not_leak_claude_worktrees_from_t3_only_repo_and_deduplicates_repos(self) -> None:
        repo_a = self.make_repo("explicit-repo")
        repo_b = self.make_repo("t3-only-repo")
        t3_root = (self.tmp / "t3-scope").resolve()

        # repo_b has BOTH a T3 worktree AND a stale .claude/worktrees/wt-b.
        # Only repo_a is passed via --repo (twice, to test dedup); repo_b is discovered ONLY via t3_root.
        wt_b_t3 = t3_root / "t3-only-repo" / "t3-single"
        wt_b_t3.parent.mkdir(parents=True, exist_ok=True)
        self.git(repo_b, "worktree", "add", "-q", "-b", "t3/only", str(wt_b_t3), "main")
        self.make_idle(wt_b_t3)

        wt_b_claude = repo_b / ".claude" / "worktrees" / "should-stay"
        wt_b_claude.parent.mkdir(parents=True, exist_ok=True)
        self.git(repo_b, "worktree", "add", "-q", "-b", "claude/stay", str(wt_b_claude), "main")
        self.make_idle(wt_b_claude)

        wt_a_claude = repo_a / ".claude" / "worktrees" / "dedup-wt"
        wt_a_claude.parent.mkdir(parents=True, exist_ok=True)
        self.git(repo_a, "worktree", "add", "-q", "-b", "claude/dedup", str(wt_a_claude), "main")
        self.make_idle(wt_a_claude)

        # Pass repo_a twice (main + linked worktree) to verify deduplication.
        res = self.cli(
            "gc", "--json", "--t3-root", str(t3_root),
            "--repo", str(repo_a), "--repo", str(wt_a_claude),
        )
        self.assertEqual(0, res.returncode, res.stderr)
        data = json.loads(res.stdout)
        removed_ids = [item["id"] for item in data["removed"]]
        self.assertEqual(len(removed_ids), len(set(removed_ids)), "duplicate worktree entries in gc output")
        self.assertIn(str(wt_b_t3.resolve()), removed_ids)
        self.assertIn(str(wt_a_claude.resolve()), removed_ids)
        self.assertTrue(wt_b_claude.exists(), "T3-only repo's .claude/worktrees must not be GC'd")

    def test_f6_gc_multi_repo_t3_thread_atomic_keep_when_sibling_owned_or_has_ignored_file(self) -> None:
        repo_a = self.make_repo("unit-a")
        repo_b = self.make_repo("unit-b")
        (repo_b / ".gitignore").write_text(".secret\n")
        self.git(repo_b, "add", ".gitignore")
        self.git(repo_b, "commit", "-q", "-m", "add gitignore")
        self.git(repo_b, "push", "-q", "origin", "main")
        t3_root = (self.tmp / "t3-atomic").resolve()

        # Thread 1: repo_a is clean/merged/idle, repo_b has a non-disposable ignored file (.secret).
        # Neither repo_a nor repo_b may be removed!
        thread_ignored = t3_root / "ws" / "t3-ignored"
        wt_a1 = thread_ignored / "unit-a"
        wt_b1 = thread_ignored / "unit-b"
        thread_ignored.mkdir(parents=True, exist_ok=True)
        self.git(repo_a, "worktree", "add", "-q", "-b", "t3/a-ign", str(wt_a1), "main")
        self.git(repo_b, "worktree", "add", "-q", "-b", "t3/b-ign", str(wt_b1), "main")
        (wt_b1 / ".secret").write_text("top-secret\n")
        self.make_idle(wt_a1)
        self.make_idle(wt_b1)

        # Thread 2: repo_a is clean/merged/idle, repo_b is owned by an active spawnfather entry.
        # Neither repo_a nor repo_b may be removed!
        thread_owned = t3_root / "ws" / "t3-owned"
        wt_a2 = thread_owned / "unit-a"
        wt_b2 = thread_owned / "unit-b"
        thread_owned.mkdir(parents=True, exist_ok=True)
        self.git(repo_a, "worktree", "add", "-q", "-b", "t3/a-own", str(wt_a2), "main")
        self.git(repo_b, "worktree", "add", "-q", "-b", "t3/b-own", str(wt_b2), "main")
        self.make_idle(wt_a2)
        self.make_idle(wt_b2)
        own_res = self.cli("own-resource", "--kind", "worktree", "--id", str(wt_b2), "--ttl", "1h")
        self.assertEqual(0, own_res.returncode, own_res.stderr)

        res = self.cli("gc", "--json", "--t3-root", str(t3_root))
        self.assertEqual(0, res.returncode, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual([], data["removed"])
        self.assertTrue(
            wt_a1.exists(),
            "clean sibling must not be deleted when sibling has non-disposable ignored file",
        )
        self.assertTrue(wt_b1.exists())
        self.assertTrue(wt_a2.exists(), "clean sibling must not be deleted when sibling is owned by spawnfather")
        self.assertTrue(wt_b2.exists())


if __name__ == "__main__":
    unittest.main()
