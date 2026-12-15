"""Garbage collection through its real CLI: conservative retention in scratch Git repositories."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

from support import LaneCase


class GcCase(LaneCase):
    def candidate(self, name: str = "old", *, age: bool = True) -> Path:
        path = self.repo / ".claude/worktrees" / f"agent-{name}"
        self.git(self.repo, "worktree", "add", "-q", "-b", f"worktree-agent-{name}", str(path), "integrate/q")
        if age:
            self.age(path)
        return path

    def age(self, path: Path) -> None:
        past = time.time() - 3 * 3600
        gitdir = Path(self.git(path, "rev-parse", "--absolute-git-dir"))
        for item in (path, gitdir / "HEAD", gitdir / "index", gitdir / "logs/HEAD"):
            os.utime(item, (past, past))

    def collect(self, *args: str) -> dict[str, Any]:
        return json.loads(self.lane("gc", "--json", *args))

    def session(self, name: str, branch: str | None, *, work: bool = True, publish: bool = True,
                age: bool = True) -> Path:
        """A Claude Code or Codex session worktree under .claude/worktrees: with `work`, a commit of its own; with
        `publish`, its HEAD reaches origin/main, the default branch's upstream."""
        path = self.repo / ".claude/worktrees" / name
        if branch:
            self.git(self.repo, "worktree", "add", "-q", "-b", branch, str(path), "integrate/q")
        else:
            self.git(self.repo, "worktree", "add", "-q", "--detach", str(path), "integrate/q")
        if work:
            self.commit(path, {f"docs/{name}.txt": "session work\n"}, "session work")
        if publish:
            self.publish(path)
        if age:
            self.age(path)
        return path

    def publish(self, path: Path) -> None:
        """Make origin/main contain the worktree's HEAD: a commit whose parents are the old origin/main and it."""
        head = self.git(path, "rev-parse", "HEAD")
        parents = ["-p", head]
        old = subprocess.run(["git", "rev-parse", "--verify", "-q", "refs/remotes/origin/main"], cwd=self.repo,
                             capture_output=True, text=True).stdout.strip()
        if old:
            parents = ["-p", old, *parents]
        merged = self.git(self.repo, "commit-tree", f"{head}^{{tree}}", *parents, "-m", "published")
        self.git(self.repo, "update-ref", "refs/remotes/origin/main", merged)

    def branches(self) -> str:
        return self.git(self.repo, "branch", "--list")

    def family(self, kind: str, name: str, *, age: bool = True) -> Path:
        """A collectable worktree of one family: an agent worktree, or a published session worktree."""
        if kind == "agent":
            return self.candidate(name, age=age)
        return self.session(f"{name}-session", f"claude/{name}", age=age)


class GcTests(GcCase):

    def test_gc_removes_only_merged_idle_worktrees_and_their_unused_branches(self):
        old = self.candidate()
        preview = self.collect("--dry-run")
        self.assertTrue(old.exists())
        self.assertTrue(any(a["kind"] == "worktree" and a["path"] == str(old.resolve()) for a in preview["removed"]))
        report = self.collect()
        self.assertFalse(old.exists())
        self.assertNotIn("worktree-agent-old", self.git(self.repo, "branch", "--list"))
        self.assertTrue(self.integration.exists())
        self.assertTrue(any(a["kind"] == "branch" for a in report["removed"]))

    def test_gc_keeps_dirty_young_unmerged_retained_owned_and_used_worktrees_of_every_family(self):
        self.use_real_spawnfather()
        for kind in ("agent", "session"):
            with self.subTest(kind):
                dirty, young, unmerged, retained, owned, used = (
                    self.family(kind, f"{kind}-{n}", age=n != "young")
                    for n in ("dirty", "young", "unmerged", "retained", "owned", "used"))
                self.write(dirty, "lib/api.txt", "unsaved")
                self.age(dirty)
                self.commit(unmerged, {"lib/api.txt": "unmerged"})
                self.age(unmerged)
                self.write(retained, ".keep", "baseline")
                self.age(retained)
                self.state.mkdir(parents=True, exist_ok=True)
                branch = self.git(owned, "branch", "--show-current")
                (self.state / f"held-{kind}.json").write_text(json.dumps({
                    "id": f"held-{kind}", "status": "landed", "worktree": str(owned.resolve()), "branch": branch}))
                child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=used)
                self.addCleanup(child.wait)
                self.addCleanup(child.kill)
                report = self.collect()
                reasons = {a["path"]: a["reason"] for a in report["kept"]}
                for path, text in ((dirty, "uncommitted"), (young, "active"), (unmerged, "not merged"),
                                   (retained, ".keep"), (owned, "record"), (used, str(child.pid))):
                    self.assertTrue(path.exists(), str(path))
                    self.assertIn(text, reasons[str(path.resolve())])
                    self.assertIn(self.git(path, "branch", "--show-current"), self.branches())

    def test_gc_keeps_everything_when_an_ownership_record_cannot_be_read(self):
        old = self.candidate()
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "broken.json").write_text("{ interrupted write")
        output = self.lane("gc", "--json", ok=False)
        self.assertIn("lane state", output)
        self.assertTrue(old.exists())

    def test_gc_keeps_the_worktree_it_is_invoked_from(self):
        old = self.candidate()
        self.lane("gc", "--json", cwd=old)
        self.assertTrue(old.exists(), "a collector must not remove its own working directory")

    def test_gc_keeps_an_ancestor_using_the_candidate_even_when_the_child_runs_elsewhere(self):
        self.use_real_spawnfather()
        old = self.candidate()
        script = ("import os,subprocess,sys; "
                  "raise SystemExit(subprocess.call([sys.executable,'-m','lanefather','gc','--json'], "
                  "cwd=os.environ['GC_RUN_FROM']))")
        env = dict(self.env, GC_RUN_FROM=str(self.integration))
        run = subprocess.run([sys.executable, "-c", script], cwd=old, env=env, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertTrue(old.exists(), "the querying tool's ancestor still uses this worktree")

    def test_gc_removes_through_spawnfather_with_its_targets_and_disposable_patterns(self):
        # fathers#171: gc keeps its policy and asks Spawnfather for the one guarded removal.
        old = self.candidate()
        self.collect()
        self.assertFalse(old.exists())
        calls = [c for c in self.spawnfather_calls() if c[0] == "reap"]
        self.assertEqual([c[c.index("--worktree") + 1] for c in calls], [str(old.resolve())])
        self.assertIn("refs/heads/integrate/q", calls[0])
        self.assertIn("node_modules", calls[0])

    def test_gc_removes_a_dead_agents_locked_worktree_through_spawnfather(self):
        self.use_real_spawnfather()
        old = self.candidate()
        self.git(self.repo, "worktree", "lock", "--reason", "claude agent test (pid 99999999)", str(old))
        report = self.collect()
        self.assertFalse(old.exists(), report)

    def test_gc_keeps_everything_without_spawnfather(self):
        old = self.candidate()
        (self.tmp / "bin" / "spawnfather").unlink()
        self.env["LANEFATHER_SPAWNFATHER"] = str(self.tmp / "bin" / "no-spawnfather")
        report = self.collect()
        self.assertTrue(old.exists())
        self.assertTrue(any("Spawnfather is not installed" in a["reason"] for a in report["kept"]))

    def test_gc_keeps_a_process_naming_a_worktree_outside_its_working_directory(self):
        self.use_real_spawnfather()
        old = self.candidate()
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", str(old.resolve())], cwd=self.repo)
        self.addCleanup(lambda: (child.kill(), child.wait()))
        report = self.collect()
        self.assertTrue(old.exists())
        self.assertTrue(any(str(child.pid) in a["reason"] for a in report["kept"]))

    def test_gc_runs_project_cleanup_only_after_removal_and_reports_failures(self):
        old = self.candidate()
        marker = self.tmp / "hook.log"
        hook = self.write(self.repo, "cleanup.py", "import pathlib,sys\n"
                          f"pathlib.Path({str(marker)!r}).write_text(sys.argv[1])\n"
                          "raise SystemExit(3)\n")
        cfg = self.integration / ".lanefather.toml"
        cfg.write_text(cfg.read_text() + f'\n[gc]\nafter_remove = ["python3", "{hook}", "{{worktree}}"]\n')
        self.collect("--dry-run")
        self.assertFalse(marker.exists())
        report = self.collect()
        self.assertFalse(old.exists())
        self.assertEqual(marker.read_text(), str(old.resolve()))
        self.assertTrue(any("exit 3" in e for e in report["errors"]))

    def test_gc_includes_only_successfully_reported_project_cleanup_bytes(self):
        old = self.candidate()
        hook = self.write(self.repo, "cleanup-bytes.py", "import json\n"
                          "print(json.dumps({'v': 1, 'freed': 12345}))\n")
        cfg = self.integration / ".lanefather.toml"
        cfg.write_text(cfg.read_text() + f'\n[gc]\nafter_remove_report = true\nafter_remove = ["python3", "{hook}", "{{worktree}}"]\n')
        preview = self.collect("--dry-run")
        worktree_bytes = next(a["bytes"] for a in preview["removed"] if a["kind"] == "worktree")
        self.assertEqual(preview["freed"], worktree_bytes)
        report = self.collect()
        self.assertFalse(old.exists())
        self.assertEqual(report["freed"], worktree_bytes + 12345)
        self.assertEqual(report["errors"], [])

    def test_gc_never_counts_failed_or_invalid_project_cleanup_reports(self):
        cases = [("failed", {"v": 1, "freed": 12345}, 3),
                 ("negative", {"v": 1, "freed": -1}, 0),
                 ("boolean", {"v": 1, "freed": True}, 0),
                 ("version", {"v": 2, "freed": 12345}, 0),
                 ("malformed", "{ truncated", 0),
                 ("empty", "", 0)]
        for name, payload, status in cases:
            with self.subTest(name=name):
                old = self.candidate(name)
                output = payload if isinstance(payload, str) else json.dumps(payload)
                hook = self.write(self.repo, "cleanup-invalid.py",
                                  f"print({output!r})\nraise SystemExit({status})\n")
                cfg = self.integration / ".lanefather.toml"
                text = cfg.read_text().split("\n[gc]", 1)[0]
                cfg.write_text(text + f'\n[gc]\nafter_remove_report = true\nafter_remove = ["python3", "{hook}", "{{worktree}}"]\n')
                preview = self.collect("--dry-run")
                report = self.collect()
                self.assertFalse(old.exists())
                self.assertEqual(report["freed"], preview["freed"])
                self.assertEqual(len(report["errors"]), 1)
                self.assertIn("exit 3" if status else "invalid cleanup report", report["errors"][0])

    def test_gc_ignores_successful_legacy_hook_stdout_without_report_opt_in(self):
        outputs = ["2026-11-05T23:00:00Z delete Cargo target: cache (0.1 GB)",
                   '{"v":1,"freed":12345}']
        for number, output in enumerate(outputs):
            with self.subTest(output=output):
                old = self.candidate(f"legacy-output-{number}")
                hook = self.write(self.repo, "cleanup-legacy.py", f"print({output!r})\n")
                cfg = self.integration / ".lanefather.toml"
                text = cfg.read_text().split("\n[gc]", 1)[0]
                cfg.write_text(text + f'\n[gc]\nafter_remove = ["python3", "{hook}", "{{worktree}}"]\n')
                preview = self.collect("--dry-run")
                report = self.collect()
                self.assertFalse(old.exists())
                self.assertEqual(report["errors"], [])
                self.assertEqual(report["freed"], preview["freed"],
                                 "legacy stdout is diagnostic, even when it resembles a report")


class SessionWorktreeTests(GcCase):
    """Claude Code and Codex session worktrees are collected, more conservatively than agent worktrees: a session
    may still be open, and its ignored files may be the owner's (fathers#44 review)."""

    def kept(self, report: dict[str, Any], path: Path) -> str:
        return next(a["reason"] for a in report["kept"] if a["path"] == str(path.resolve()))

    def configure(self, text: str) -> None:
        cfg = self.integration / ".lanefather.toml"
        cfg.write_text(cfg.read_text() + "\n[gc]\n" + text)

    def test_published_clean_idle_claude_and_codex_worktrees_are_removed_with_their_branches(self):
        claude = self.session("affectionate-hypatia-145d8b", "claude/affectionate-hypatia-145d8b")
        codex = self.session("codex-item-compact-spacing", "codex/item-compact-spacing")
        report = self.collect()
        self.assertFalse(claude.exists())
        self.assertFalse(codex.exists())
        removed = {(a["kind"], a["path"]) for a in report["removed"]}
        self.assertIn(("branch", "claude/affectionate-hypatia-145d8b"), removed)
        self.assertIn(("branch", "codex/item-compact-spacing"), removed)
        self.assertNotIn("claude/", self.branches())
        self.assertNotIn("codex/", self.branches())
        self.assertTrue(self.integration.exists(), "the integration worktree stays")
        self.assertTrue((self.repo / ".git").is_dir(), "the main checkout stays")

    def test_a_session_without_a_commit_of_its_own_is_kept_unless_the_project_opts_in(self):
        fresh = self.session("eager-lovelace-4d5e6f", "claude/eager-lovelace-4d5e6f", work=False)
        detached = self.session("smoke-0", None, work=False)
        agent = self.candidate()
        report = self.collect()
        self.assertFalse(agent.exists(), "an agent worktree without commits is collected as before")
        for path in (fresh, detached):
            self.assertTrue(path.exists())
            self.assertIn("no commit of its own", self.kept(report, path))
        self.assertIn("claude/eager-lovelace-4d5e6f", self.branches())
        self.configure("collect_uncommitted_sessions = true\n")
        self.collect()
        self.assertFalse(fresh.exists())
        self.assertFalse(detached.exists())

    def test_a_session_holding_ignored_files_is_kept_unless_they_are_disposable(self):
        notes = self.session("brave-turing-1a2b3c", "claude/brave-turing-1a2b3c", age=False)
        self.write(notes, ".claude/settings.local.json", "{}\n")
        self.age(notes)
        builds = self.session("codex-builds", "codex/builds", age=False)
        self.write(builds, "node_modules/pkg/index.js", "x\n")
        self.write(builds, "lib/__pycache__/api.pyc", "x\n")
        self.age(builds)
        agent = self.candidate("ignored", age=False)
        self.write(agent, ".claude/settings.local.json", "{}\n")
        self.age(agent)
        report = self.collect()
        self.assertTrue(notes.exists())
        self.assertEqual((notes / ".claude/settings.local.json").read_text(), "{}\n")
        self.assertIn("ignored files: .claude/", self.kept(report, notes))
        self.assertFalse(builds.exists(), "build output under [gc] disposable does not hold a session")
        self.assertFalse(agent.exists(), "an agent worktree's ignored files are collected as before")
        self.configure('disposable = ["node_modules"]\n')
        again = self.session("codex-pycache", "codex/pycache", age=False)
        self.write(again, "lib/__pycache__/api.pyc", "x\n")
        self.age(again)
        self.assertIn("ignored files: lib/__pycache__/", self.kept(self.collect(), again))

    def test_a_session_merged_only_into_a_local_integration_branch_is_kept(self):
        local = self.session("codex-local-only", "codex/local-only", publish=False)
        agent = self.candidate("local", age=False)
        self.commit(agent, {"docs/agent.txt": "agent work\n"})
        for worktree in (local, agent):
            branch = self.git(worktree, "branch", "--show-current")
            self.git(self.integration, "merge", "-q", "--no-edit", branch)
        self.age(agent)
        report = self.collect()
        self.assertTrue(local.exists())
        self.assertIn("not merged into origin", self.kept(report, local))
        self.assertIn("codex/local-only", self.branches())
        self.assertFalse(agent.exists(), "an agent worktree merged into integrate/* is collected as before")
        self.git(self.repo, "worktree", "remove", str(local))
        self.collect()
        self.assertIn("codex/local-only", self.branches(), "an unpublished session branch is not deleted")
        self.git(self.repo, "update-ref", "refs/remotes/origin/main", "codex/local-only")
        self.collect()
        self.assertNotIn("codex/local-only", self.branches())

    def test_a_worktree_holding_another_repository_is_kept(self):
        for path in (self.candidate("vendored"), self.session("codex-vendored", "codex/vendored")):
            nested = path / "node_modules/vendored"
            nested.mkdir(parents=True)
            self.git(nested, "init", "-q")
            self.write(nested, "local.txt", "another project's work\n")
            self.age(path)
        report = self.collect()
        for path in (self.repo / ".claude/worktrees/agent-vendored", self.repo / ".claude/worktrees/codex-vendored"):
            self.assertTrue((path / "node_modules/vendored/local.txt").exists())
            self.assertIn("holds a Git repository at node_modules/vendored", self.kept(report, path))

    def test_a_lock_naming_a_live_claude_agent_keeps_its_worktree(self):
        live, dead = self.candidate("live-lock"), self.candidate("dead-lock")
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=self.tmp)
        self.addCleanup(lambda: (child.kill(), child.wait()))
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        self.git(self.repo, "worktree", "lock", "--reason", f"claude agent live (pid {child.pid})", str(live))
        self.git(self.repo, "worktree", "lock", "--reason", f"claude agent dead (pid {gone.pid})", str(dead))
        report = self.collect()
        self.assertTrue(live.exists())
        self.assertIn(f"locked by a live claude agent (pid {child.pid})", self.kept(report, live))
        self.assertFalse(dead.exists())

    def test_a_branch_outside_the_patterns_outlives_its_removed_worktree(self):
        self.use_real_spawnfather()
        feature = self.session("feature-work", "feature/work")
        collected = self.session("claude-done", "claude/done")
        preview = self.collect("--dry-run")
        report = self.collect()
        self.assertFalse(feature.exists())
        self.assertFalse(collected.exists())
        self.assertIn("feature/work", self.branches(), "only a branch the patterns name is deleted")
        self.assertNotIn("claude/done", self.branches())
        preview_branches = sorted(a["path"] for a in preview["removed"] if a["kind"] == "branch")
        live_branches = sorted(a["path"] for a in report["removed"] if a["kind"] == "branch")
        self.assertEqual(preview_branches, ["claude/done"])
        self.assertEqual(live_branches, preview_branches)

    def test_older_spawnfather_without_keep_branch_keeps_uncollected_branch_and_reports_collected_branch(self):
        feature = self.session("feature-old", "feature/old")
        agent = self.candidate("old-sf")
        self.env["FAKE_SPAWNFATHER_NO_KEEP_BRANCH"] = "1"
        try:
            preview = self.collect("--dry-run")
            report = self.collect()
        finally:
            self.env.pop("FAKE_SPAWNFATHER_NO_KEEP_BRANCH", None)
        self.assertTrue(feature.exists(), "older Spawnfather would delete feature/old so gc must keep the worktree")
        self.assertIn("older Spawnfather would delete branch feature/old", self.kept(report, feature))
        self.assertIn("feature/old", self.branches())
        self.assertFalse(agent.exists())
        self.assertNotIn("worktree-agent-old-sf", self.branches())
        preview_branches = sorted(a["path"] for a in preview["removed"] if a["kind"] == "branch")
        live_branches = sorted(a["path"] for a in report["removed"] if a["kind"] == "branch")
        self.assertEqual(preview_branches, ["worktree-agent-old-sf"])
        self.assertEqual(live_branches, preview_branches)

    def test_the_patterns_are_project_config(self):
        claude = self.session("affectionate-hypatia-145d8b", "claude/affectionate-hypatia-145d8b")
        old = self.candidate()
        self.configure('dirs = ["agent-*"]\nbranches = ["worktree-agent-*"]\n')
        report = self.collect()
        self.assertFalse(old.exists())
        self.assertTrue(claude.exists())
        self.assertIn("claude/affectionate-hypatia-145d8b", self.branches())
        self.assertIn("[gc] dirs", self.kept(report, claude))

    def test_a_worktree_holding_another_worktree_is_kept(self):
        outer = self.session("codex-outer", "codex/outer")
        inner = outer / ".claude/worktrees/codex-inner"
        self.git(self.repo, "worktree", "add", "-q", "-b", "codex/inner", str(inner), "integrate/q")
        self.write(inner, "lib/api.txt", "unsaved inside")
        self.age(inner)
        self.age(outer)
        report = self.collect()
        self.assertTrue(inner.exists())
        self.assertEqual((inner / "lib/api.txt").read_text(), "unsaved inside")
        self.assertTrue(outer.exists())
        self.assertIn("holds the worktree", self.kept(report, outer))


class ScratchAndLogGcTests(GcCase):
    """fathers#259: gc sweeps orphaned/finished `*.scratch` directories and rotates `<state>/logs/`."""

    def configure(self, text: str) -> None:
        cfg = self.integration / ".lanefather.toml"
        base = cfg.read_text().split("\n[gc]", 1)[0]
        cfg.write_text(base + "\n[gc]\n" + text)

    def _write_lane_record(self, lane_id: str, status: str, **extra: Any) -> None:
        self.state.mkdir(parents=True, exist_ok=True)
        record: dict[str, Any] = {
            "id": lane_id,
            "ticket": "404",
            "branch": f"lane/{lane_id}",
            "base": "integrate/q",
            "base_sha": self.tip(),
            "claims": [f"{lane_id}/**"],
            "after": [],
            "common_dir": os.path.realpath(self.repo / ".git"),
            "integration": str(self.integration),
            "worktree": None,
            "status": status,
            "created": "2026-11-20T00:00:00Z",
            "scratch": [str(self.state / f"{lane_id}.scratch")],
            "overrides": [],
            "rules": [],
            **extra,
        }
        (self.state / f"{lane_id}.json").write_text(json.dumps(record))

    def test_gc_sweeps_orphaned_and_finished_scratch_while_sparing_live_lanes_and_symlinks(self):
        self.state.mkdir(parents=True, exist_ok=True)
        # Orphaned (no record) + finished (done, dropped, abandoned) -> swept.
        orphan = self.state / "ghost-lane.scratch"
        self.write(orphan, "data.bin", "x" * 2048)
        stale_base = orphan / "base-0123456789ab"
        self.git(self.repo, "worktree", "add", "-q", "--detach", str(stale_base), "integrate/q")

        self._write_lane_record("finished-done", "done", outcome="landed")
        done_scratch = self.state / "finished-done.scratch"
        self.write(done_scratch, "out.log", "y" * 1024)

        self._write_lane_record("finished-drop", "done", dropped={"at": "2026-11-20T00:00:00Z", "why": "empty"})
        drop_scratch = self.state / "finished-drop.scratch"
        self.write(drop_scratch, "out.log", "z" * 512)

        self._write_lane_record("finished-abandon", "done", outcome="abandoned")
        abandon_scratch = self.state / "finished-abandon.scratch"
        self.write(abandon_scratch, "out.log", "w" * 256)

        # Live lanes (planned, active, landed, released) -> spared.
        live_dirs: list[Path] = []
        for lane_id, status in (
            ("live-planned", "planned"),
            ("live-active", "active"),
            ("live-landed", "landed"),
            ("live-released", "released"),
        ):
            self._write_lane_record(lane_id, status)
            sdir = self.state / f"{lane_id}.scratch"
            self.write(sdir, "keep.log", "live")
            live_dirs.append(sdir)

        # Symlinked *.scratch pointing outside -> never followed or deleted.
        outside = self.tmp / "outside-scratch-target"
        self.write(outside, "precious.txt", "safe")
        symlink_scratch = self.state / "linked-orphan.scratch"
        symlink_scratch.symlink_to(outside)

        # Dry run previews removals and freed bytes without deleting anything.
        preview = self.collect("--dry-run")
        preview_scratch = {item["path"]: item["bytes"] for item in preview["removed"] if item["kind"] == "scratch"}
        for expected in (orphan, done_scratch, drop_scratch, abandon_scratch):
            self.assertIn(str(expected.resolve()), preview_scratch)
            self.assertTrue(expected.exists(), "dry-run must not delete scratch dirs")
        for spared in live_dirs:
            self.assertNotIn(str(spared.resolve()), preview_scratch)
        self.assertEqual(preview["freed"], sum(preview_scratch.values()))
        self.assertGreaterEqual(preview["freed"], 2048 + 1024 + 512 + 256)
        self.assertTrue(any(k["path"] == str(symlink_scratch) and "symbolic link" in k["reason"]
                            for k in preview["kept"]))

        # Real gc sweeps orphaned & finished scratch, cleans stale base worktree, spares live lanes & symlink target.
        report = self.collect()
        removed_scratch = {item["path"]: item["bytes"] for item in report["removed"] if item["kind"] == "scratch"}
        self.assertEqual(set(removed_scratch), {str(p.resolve()) for p in (orphan, done_scratch, drop_scratch, abandon_scratch)})
        self.assertEqual(report["freed"], sum(removed_scratch.values()))
        for expected in (orphan, done_scratch, drop_scratch, abandon_scratch):
            self.assertFalse(expected.exists())
        self.assertNotIn(str(stale_base), self.git(self.repo, "worktree", "list"))
        for spared in live_dirs:
            self.assertTrue(spared.exists(), f"{spared} must be spared")
        self.assertTrue(symlink_scratch.is_symlink())
        self.assertTrue((outside / "precious.txt").exists())

    def test_gc_prunes_logs_by_age_ttl_while_sparing_live_lanes_and_symlinks(self):
        self.configure("log_max_age_days = 14\nlog_max_mb = 0\n")
        logs = self.state / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        self._write_lane_record("live", "active")
        self._write_lane_record("live-landed", "landed")
        self._write_lane_record("old-done", "done", outcome="landed")

        now = time.time()
        old_time = now - 20 * 86400
        fresh_time = now - 2 * 86400

        def make_log(name: str, payload: str, mtime: float) -> Path:
            p = logs / name
            p.write_text(payload)
            os.utime(p, (mtime, mtime))
            return p

        # Old finished/non-lane logs -> pruned.
        old_done_log = make_log("lane-old-done-20261101T000000.log", "a" * 1000, old_time)
        old_orphan_log = make_log("lane-ghost-20261101T000000.log", "b" * 2000, old_time)
        old_gate_log = make_log("promote-abcdef0123-20261101T000000.log", "c" * 500, old_time)
        old_run_dir = logs / "lane-old-done-base-run1"
        self.write(old_run_dir, "report.json", "d" * 300)
        os.utime(old_run_dir / "report.json", (old_time, old_time))
        os.utime(old_run_dir, (old_time, old_time))

        # Fresh finished log -> spared.
        fresh_done_log = make_log("lane-old-done-20261125T000000.log", "fresh", fresh_time)

        # Old logs belonging to live lanes (every phase + kept-run dir) -> ALWAYS spared.
        live_logs = [
            make_log("lane-live-20261001T000000.log", "live check", old_time),
            make_log("lane-live-alone-20261001T000000.log", "live rerun", old_time),
            make_log("lane-live-base-20261001T000000.log", "live base", old_time),
            make_log("lane-live-base-lib-check-20261001T000000.log", "live base probe", old_time),
            make_log("post-merge-live-landed-20261001T000000.log", "live smoke", old_time),
            make_log("recheck-live-landed-20261001T000000.log", "live recheck", old_time),
            make_log("review-live-landed-20261001T000000.log", "live review", old_time),
            make_log("review-live-landed-delta-20261001T000000.log", "live delta", old_time),
        ]
        live_run_dir = logs / "lane-live-base-run1"
        self.write(live_run_dir, "report.json", "live dir")
        os.utime(live_run_dir / "report.json", (old_time, old_time))
        os.utime(live_run_dir, (old_time, old_time))

        # Symlink inside logs -> never followed or deleted.
        outside_file = self.tmp / "outside-log.txt"
        outside_file.write_text("precious log")
        os.utime(outside_file, (old_time, old_time))
        symlink_log = logs / "lane-ghost-20261001T000000.log"
        symlink_log.symlink_to(outside_file)

        # Dry run reports what would be pruned without deleting.
        preview = self.collect("--dry-run")
        preview_logs = {item["path"]: item["bytes"] for item in preview["removed"] if item["kind"] == "log"}
        expected_paths = {str(p.resolve()) for p in (old_done_log, old_orphan_log, old_gate_log, old_run_dir)}
        self.assertEqual(set(preview_logs), expected_paths)
        self.assertEqual(preview["freed"], 1000 + 2000 + 500 + 300)
        for p in (old_done_log, old_orphan_log, old_gate_log, old_run_dir):
            self.assertTrue(p.exists())

        # Real run deletes only expired non-live logs.
        report = self.collect()
        removed_logs = {item["path"]: item["bytes"] for item in report["removed"] if item["kind"] == "log"}
        self.assertEqual(set(removed_logs), expected_paths)
        self.assertEqual(report["freed"], 1000 + 2000 + 500 + 300)
        for p in (old_done_log, old_orphan_log, old_gate_log, old_run_dir):
            self.assertFalse(p.exists())
        self.assertTrue(fresh_done_log.exists())
        for p in [*live_logs, live_run_dir]:
            self.assertTrue(p.exists(), f"live lane log {p.name} must be spared")
        self.assertTrue(symlink_log.is_symlink())
        self.assertTrue(outside_file.exists())

    def test_gc_prunes_logs_to_max_mb_oldest_first_sparing_live_lanes(self):
        self.configure("log_max_age_days = 0\nlog_max_mb = 1\n")
        logs = self.state / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        self._write_lane_record("active-lane", "active")

        now = time.time()
        chunk = "x" * (600 * 1024)  # 600 KiB each; 1 MiB cap = 1024 KiB

        # Live lane log is oldest (t - 400s), 600 KiB -> MUST be spared even though oldest.
        live_log = logs / "lane-active-lane-20261126T000000.log"
        live_log.write_text(chunk)
        os.utime(live_log, (now - 400, now - 400))

        # Two finished/non-lane logs: 600 KiB each at t - 300s and t - 100s.
        # Total = 1800 KiB > 1024 KiB. Oldest finished (t - 300s) evicted -> 1200 KiB > 1024 KiB ->
        # second finished (t - 100s) evicted -> 600 KiB <= 1024 KiB!
        # Let's make three finished logs: 400 KiB (oldest), 400 KiB (middle), 300 KiB (newest) + 600 KiB live = 1700 KiB.
        # Evict 400 KiB -> 1300 KiB > 1024 KiB; evict 400 KiB -> 900 KiB <= 1024 KiB; keep newest 300 KiB!
        f_old = logs / "lane-done1-20261126T000100.log"
        f_old.write_text("a" * (400 * 1024))
        os.utime(f_old, (now - 300, now - 300))

        f_mid = logs / "lane-done2-20261126T000200.log"
        f_mid.write_text("b" * (400 * 1024))
        os.utime(f_mid, (now - 200, now - 200))

        f_new = logs / "lane-done3-20261126T000300.log"
        f_new.write_text("c" * (300 * 1024))
        os.utime(f_new, (now - 100, now - 100))

        preview = self.collect("--dry-run")
        preview_paths = [item["path"] for item in preview["removed"] if item["kind"] == "log"]
        self.assertEqual(preview_paths, [str(f_old.resolve()), str(f_mid.resolve())])
        self.assertEqual(preview["freed"], 800 * 1024)
        self.assertTrue(f_old.exists() and f_mid.exists())

        report = self.collect()
        removed_paths = [item["path"] for item in report["removed"] if item["kind"] == "log"]
        self.assertEqual(removed_paths, [str(f_old.resolve()), str(f_mid.resolve())])
        self.assertEqual(report["freed"], 800 * 1024)
        self.assertFalse(f_old.exists())
        self.assertFalse(f_mid.exists())
        self.assertTrue(f_new.exists(), "newest finished log within budget must be kept")
        self.assertTrue(live_log.exists(), "live lane log must be spared regardless of age or size")

    def test_gc_handles_missing_logs_dir_and_vanishing_files_gracefully(self):
        from unittest import mock

        from lanefather import config, gc

        # Missing logs dir: gc succeeds and does NOT create logs/.
        self.assertFalse((self.state / "logs").exists())
        report = self.collect()
        self.assertEqual(report["errors"], [])
        self.assertFalse((self.state / "logs").exists())

        # Concurrent FileNotFoundError during unlink is ignored without recording an error.
        logs = self.state / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        vanishing = logs / "lane-gone-20261001T000000.log"
        vanishing.write_text("vanishing")
        old_time = time.time() - 30 * 86400
        os.utime(vanishing, (old_time, old_time))
        cfg = config.load(self.integration / ".lanefather.toml")
        with mock.patch.dict(os.environ, self.env, clear=False):
            proj = gc.Project(str(self.integration), cfg)
            res = gc.Result()
            real_unlink = Path.unlink

            def flaky_unlink(self_path: Path, *args: Any, **kwargs: Any) -> None:
                if self_path == vanishing:
                    real_unlink(self_path)
                    raise FileNotFoundError(str(self_path))
                real_unlink(self_path, *args, **kwargs)

            with mock.patch.object(Path, "unlink", flaky_unlink):
                proj._prune_logs([], False, res)  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(res.errors, [])
            self.assertEqual(res.removed, [])
            self.assertEqual(res.freed, 0)

    def test_gc_keeps_scratch_without_spawnfather_and_keeps_nested_repo(self):
        """fathers#259 review (F1): gc routes scratch sweeping through Spawnfather and keeps scratch dirs when
        Spawnfather is absent or when a scratch dir holds a standalone Git repository."""
        orphan = self.state / "orphan-repo.scratch"
        subrepo = orphan / "subrepo"
        subrepo.mkdir(parents=True)
        self.git(subrepo, "init", "-q")
        report = self.collect()
        self.assertTrue((subrepo / ".git").exists(), "nested repo inside scratch must be kept by Spawnfather")
        self.assertIn(str(orphan.resolve()), [k["path"] for k in report["kept"]])

        plain = self.state / "plain-orphan.scratch"
        plain.mkdir()
        (plain / "tmp.txt").write_text("x")
        self.env["FAKE_SPAWNFATHER_OLD"] = "1"
        try:
            without_sf = self.collect()
        finally:
            self.env.pop("FAKE_SPAWNFATHER_OLD", None)
        self.assertTrue(plain.exists(), "without Spawnfather, gc must keep *.scratch dirs")
        self.assertIn(str(plain.resolve()), [k["path"] for k in without_sf["kept"]])

    def test_gc_protects_active_promote_perf_running_review_and_audit_logs(self):
        """fathers#259 review (F2): max_mb eviction must spare active promote/perf logs while .promote.lock is held,
        logs of running *.review.json receipts, batch reviews covering live lanes, and _audit.<live_id> logs."""
        import fcntl

        self.configure("log_max_age_days = 0\nlog_max_mb = 1\n")
        logs = self.state / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        self._write_lane_record("live-a", "active")
        now = time.time()
        chunk = "x" * (400 * 1024)

        promote_log = logs / "promote-abcdef0123-20261126T000000.log"
        promote_log.write_text(chunk)
        os.utime(promote_log, (now - 500, now - 500))

        audit_log = logs / "review-_audit.live-a-20261126T000000.log"
        audit_log.write_text(chunk)
        os.utime(audit_log, (now - 450, now - 450))

        ship_log = logs / "review-ship-abcdef012345-20261126T000000.log"
        ship_log.write_text(chunk)
        os.utime(ship_log, (now - 400, now - 400))
        (self.state / "ship-abcdef012345.review.json").write_text(json.dumps({
            "v": 1, "status": "running", "pid": os.getpid(), "log": str(ship_log),
        }))

        evictable = logs / "lane-done-z-20261126T000100.log"
        evictable.write_text(chunk)
        os.utime(evictable, (now - 100, now - 100))

        lock_path = self.state / ".promote.lock"
        lock_path.touch()
        with open(lock_path, "r+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                report = self.collect()
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

        removed_paths = [item["path"] for item in report["removed"] if item["kind"] == "log"]
        self.assertEqual(removed_paths, [str(evictable.resolve())])
        self.assertTrue(promote_log.exists(), "promote log under active .promote.lock must be spared")
        self.assertTrue(audit_log.exists(), "_audit.<live_id> log must be spared")
        self.assertTrue(ship_log.exists(), "running review receipt log must be spared")
        self.assertFalse(evictable.exists())


class T3WorktreeGcTests(GcCase):
    """fathers#278: gc discovers and collects merged worktrees under ~/.t3/worktrees and configured [gc] roots."""

    def setUp(self) -> None:
        super().setUp()
        self.fake_home = self.tmp / "home"
        self.fake_home.mkdir()
        self.env["HOME"] = str(self.fake_home)
        self.env.pop("T3_HOME", None)

    def configure(self, text: str) -> None:
        cfg = self.integration / ".lanefather.toml"
        base = cfg.read_text().split("\n[gc]", 1)[0]
        cfg.write_text(base + "\n[gc]\n" + text)

    def kept(self, report: dict[str, Any], path: Path) -> str:
        return next(a["reason"] for a in report["kept"] if a["path"] == str(path.resolve()))

    def t3_worktree(
        self,
        name: str,
        branch: str | None,
        *,
        slug: str | None = None,
        work: bool = True,
        publish: bool = True,
        merge_integrate: bool = False,
        age: bool = True,
    ) -> Path:
        repo_slug = slug or self.repo.name
        root = self.fake_home / ".t3" / "worktrees" / repo_slug
        root.mkdir(parents=True, exist_ok=True)
        path = root / name
        if branch:
            self.git(self.repo, "worktree", "add", "-q", "-b", branch, str(path), "integrate/q")
        else:
            self.git(self.repo, "worktree", "add", "-q", "--detach", str(path), "integrate/q")
        if work:
            self.commit(path, {f"docs/{name}.txt": f"work in {name}\n"}, f"work in {name}")
        if merge_integrate and branch:
            self.git(self.integration, "merge", "-q", "--no-edit", branch)
        if publish:
            self.publish(path)
        if age:
            self.age(path)
        return path

    def test_t3_lane_and_session_worktrees_collect_with_family_rules_and_dry_run_json(self):
        # Create published first so its commit is independent of local_only's merge into integrate/q.
        published = self.t3_worktree("t3-published", "t3/published", publish=True)
        # t3-* on lane/* -> agent/lane family: merged into integrate/* suffices.
        lane_wt = self.t3_worktree("t3-lane-merged", "lane/t3-merged", publish=False, merge_integrate=True)
        # t3-* on t3/* -> session family: merged only into integrate/* is kept.
        local_only = self.t3_worktree("t3-local-only", "t3/local-only", publish=False, merge_integrate=True)

        preview = self.collect("--dry-run")
        self.assertEqual(preview["v"], 1)
        preview_paths = {a["path"] for a in preview["removed"] if a["kind"] == "worktree"}
        self.assertIn(str(lane_wt.resolve()), preview_paths)
        self.assertIn(str(published.resolve()), preview_paths)
        self.assertNotIn(str(local_only.resolve()), preview_paths)
        self.assertTrue(lane_wt.exists() and published.exists(), "dry-run must not delete")

        report = self.collect()
        self.assertFalse(lane_wt.exists())
        self.assertFalse(published.exists())
        self.assertTrue(local_only.exists())
        self.assertIn("not merged into origin", self.kept(report, local_only))
        self.assertNotIn("lane/t3-merged", self.branches())
        self.assertNotIn("t3/published", self.branches())
        self.assertIn("t3/local-only", self.branches())

    def test_t3_gc_spares_dirty_young_unmerged_uncommitted_ignored_open_active_symlink_and_manual(self):
        self.use_real_spawnfather()
        dirty = self.t3_worktree("t3-dirty", "t3/dirty")
        self.write(dirty, "lib/api.txt", "dirty\n")
        self.age(dirty)

        young = self.t3_worktree("t3-young", "t3/young", age=False)
        unmerged = self.t3_worktree("t3-unmerged", "t3/unmerged", publish=False)
        uncommitted = self.t3_worktree("t3-uncommitted", "t3/uncommitted", work=False, publish=True)

        ignored = self.t3_worktree("t3-ignored", "t3/ignored", age=False)
        self.write(ignored, ".claude/settings.local.json", "{}\n")
        self.age(ignored)

        owned = self.t3_worktree("t3-owned", "t3/owned")
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "held-t3.json").write_text(json.dumps({
            "id": "held-t3", "status": "active", "worktree": str(owned.resolve()), "branch": "t3/owned",
        }))

        active = self.t3_worktree("t3-active", "t3/active")
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=active)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)

        # Manual checkout outside candidate roots -> never touched and its branch is spared.
        manual = self.tmp / "manual-checkout"
        self.git(self.repo, "worktree", "add", "-q", "-b", "t3/manual", str(manual), "integrate/q")
        self.commit(manual, {"docs/manual.txt": "manual\n"}, "manual")
        self.publish(manual)
        self.age(manual)

        # Symlinked worktree path under ~/.t3/worktrees -> detected via listed path and kept.
        real_target = self.tmp / "real-t3-target"
        t3_repo_dir = self.fake_home / ".t3" / "worktrees" / self.repo.name
        t3_repo_dir.mkdir(parents=True, exist_ok=True)
        symlink_wt = t3_repo_dir / "t3-symlink"
        self.git(self.repo, "worktree", "add", "-q", "-b", "t3/symlink", str(symlink_wt), "integrate/q")
        self.commit(symlink_wt, {"docs/sym.txt": "sym\n"}, "sym")
        self.publish(symlink_wt)
        self.age(symlink_wt)
        symlink_wt.rename(real_target)
        symlink_wt.symlink_to(real_target)

        report = self.collect()
        for path, expected_reason in (
            (dirty, "uncommitted"),
            (young, "active"),
            (unmerged, "not merged"),
            (uncommitted, "no commit of its own"),
            (ignored, "ignored files"),
            (owned, "record"),
            (active, str(child.pid)),
            (symlink_wt, "symbolic-link"),
        ):
            self.assertTrue(path.exists(), f"{path} must be kept")
            self.assertIn(expected_reason, self.kept(report, path))

        self.assertTrue(manual.exists(), "manual checkout outside candidate roots must be spared")
        self.assertNotIn(str(manual.resolve()), [a["path"] for a in report["kept"]])
        self.assertIn("t3/manual", self.branches(), "branch of manual checkout must be spared")

    def test_gc_handles_spaces_unicode_custom_roots_and_symlinked_home_prefix(self):
        # Symlinked HOME prefix (simulating macOS /var -> /private/var) resolved before leaf creation.
        sym_home = self.tmp / "sym-home"
        sym_home.symlink_to(self.fake_home)
        self.env["HOME"] = str(sym_home)
        uni = self.t3_worktree("t3-café space", "t3/unicode-space", slug="my repo")
        report = self.collect()
        self.assertFalse(uni.exists(), report)
        self.assertNotIn("t3/unicode-space", self.branches())

        # Custom [gc] roots with {repo} placeholder and absolute/tilde dir pattern.
        custom_root = self.tmp / "extra-roots"
        custom_wt = custom_root / self.repo.name / "custom-one"
        custom_wt.parent.mkdir(parents=True, exist_ok=True)
        self.git(self.repo, "worktree", "add", "-q", "-b", "t3/custom", str(custom_wt), "integrate/q")
        self.commit(custom_wt, {"docs/custom.txt": "custom\n"}, "custom")
        self.publish(custom_wt)
        self.age(custom_wt)
        self.configure(f'roots = ["{custom_root}/{{repo}}"]\ndirs = ["{custom_root}/*/*"]\n')
        report2 = self.collect()
        self.assertFalse(custom_wt.exists(), report2)

    def test_gc_rejects_dangerous_configured_roots(self):
        for bad_root, msg in (
            ("/", "resolves to '/'"),
            (".", "main checkout"),
            ("..", "main checkout"),
            (str(self.state), "state directory"),
        ):
            with self.subTest(bad_root=bad_root):
                self.configure(f'roots = ["{bad_root}"]\n')
                output = self.lane("gc", "--json", ok=False)
                self.assertIn(msg, output)

    def test_gc_prunes_unlocked_prunable_t3_admin_entries_and_spares_locked_missing_and_symlinks(self):
        import shutil

        # 1. Locked missing merged t3-* worktree -> admin entry and branch kept (e.g. unmounted volume).
        locked_wt = self.t3_worktree("t3-locked-missing", "t3/locked-missing", publish=True)
        locked_admin = Path(self.git(locked_wt, "rev-parse", "--absolute-git-dir"))
        self.git(self.repo, "worktree", "lock", "--reason", "on external volume", str(locked_wt))
        shutil.rmtree(locked_wt)

        # 2. Dead claude-agent lock on missing t3-* worktree -> still locked, never pruned.
        dead_locked_wt = self.t3_worktree("t3-dead-locked-missing", "t3/dead-locked-missing", publish=True)
        dead_locked_admin = Path(self.git(dead_locked_wt, "rev-parse", "--absolute-git-dir"))
        self.git(self.repo, "worktree", "lock", "--reason", "claude agent dead (pid 99999999)", str(dead_locked_wt))
        shutil.rmtree(dead_locked_wt)

        # 3. Broken symlink at t3-* path -> lexists is True, never enters pruned.
        broken_sym = self.t3_worktree("t3-broken-sym", "t3/broken-sym", publish=True)
        broken_sym_admin = Path(self.git(broken_sym, "rev-parse", "--absolute-git-dir"))
        shutil.rmtree(broken_sym)
        broken_sym.symlink_to(self.tmp / "nonexistent-target")

        # 3b. Out-of-root unlocked missing worktree on merged t3/* -> outside candidate_roots, never pruned.
        ext_wt = self.tmp / "external" / "manual-wt"
        ext_wt.parent.mkdir(parents=True, exist_ok=True)
        self.git(self.repo, "worktree", "add", "-q", "-b", "t3/external", str(ext_wt), "origin/main")
        ext_admin = Path(self.git(ext_wt, "rev-parse", "--absolute-git-dir"))
        shutil.rmtree(ext_wt)

        # When only locked-missing and broken-symlink entries exist, live gc does not run git worktree prune.
        only_spared = self.collect()
        self.assertEqual(only_spared["errors"], [], only_spared)
        self.assertEqual(only_spared["removed"], [], only_spared)
        self.assertIn("missing or symbolic-link", self.kept(only_spared, broken_sym))
        self.assertTrue(broken_sym_admin.is_dir(), "broken symlink admin entry stays when pruned is empty")
        self.assertTrue(ext_admin.is_dir(), "out-of-root missing admin entry stays when pruned is empty")
        self.assertTrue(locked_admin.is_dir())
        self.assertTrue(dead_locked_admin.is_dir())

        # 4. Unlocked missing merged & unmerged t3-* worktrees (removed externally, e.g. by T3 Code).
        prunable_wt = self.t3_worktree("t3-prunable", "t3/prunable", publish=True)
        (prunable_wt / "staged.txt").write_text("dirty index\n")
        self.git(prunable_wt, "add", "staged.txt")
        prunable_admin = Path(self.git(prunable_wt, "rev-parse", "--absolute-git-dir"))
        unmerged_wt = self.t3_worktree("t3-unmerged-gone", "t3/unmerged-gone", publish=False)
        unmerged_admin = Path(self.git(unmerged_wt, "rev-parse", "--absolute-git-dir"))
        shutil.rmtree(prunable_wt)
        shutil.rmtree(unmerged_wt)

        preview = self.collect("--dry-run")
        self.assertEqual(preview["errors"], [], preview)
        self.assertEqual(
            [{"kind": "branch", "path": "t3/prunable"}],
            [r for r in preview["removed"] if r["kind"] in ("worktree", "branch")],
        )
        self.assertEqual(preview["freed"], 0)
        self.assertTrue(prunable_admin.is_dir(), "dry-run must not prune admin entries")
        self.assertIn("t3/prunable", self.branches())
        self.assertNotIn(str(prunable_wt.resolve()), [k["path"] for k in preview["kept"]])

        report = self.collect()
        self.assertEqual(report["errors"], [], report)
        self.assertEqual(
            [{"kind": "branch", "path": "t3/prunable"}],
            [r for r in report["removed"] if r["kind"] in ("worktree", "branch")],
        )
        self.assertEqual(report["freed"], 0)
        self.assertFalse(prunable_admin.exists(), "unlocked prunable admin entry must be pruned")
        self.assertFalse(unmerged_admin.exists(), "unlocked prunable admin entry must be pruned")
        self.assertNotIn("t3/prunable", self.branches())
        self.assertIn("t3/unmerged-gone", self.branches(), "unmerged branch must be kept")

        # Locked missing entries stay intact with their branches pinned; broken symlink and out-of-root stay intact.
        self.assertTrue(locked_admin.is_dir(), "locked missing admin entry must be kept")
        self.assertIn("t3/locked-missing", self.branches())
        self.assertIn("locked: on external volume", self.kept(report, locked_wt))

        self.assertTrue(dead_locked_admin.is_dir(), "locked missing admin entry (even dead agent pid) must be kept")
        self.assertIn("t3/dead-locked-missing", self.branches())
        self.assertIn("missing or symbolic-link", self.kept(report, dead_locked_wt))

        self.assertTrue(broken_sym.is_symlink())
        self.assertTrue(broken_sym_admin.is_dir(), "broken symlink admin entry must not be pruned by live gc")
        self.assertTrue(ext_admin.is_dir(), "out-of-root missing admin entry must not be pruned by live gc")
        self.assertIn("t3/broken-sym", self.branches())
        self.assertIn("t3/external", self.branches())
        self.assertIn("missing or symbolic-link", self.kept(report, broken_sym))

        # Pass 2: broken symlink and out-of-root missing worktrees must still pin their merged branches.
        report2 = self.collect()
        self.assertEqual(report2["errors"], [], report2)
        self.assertEqual(report2["removed"], [], report2)
        self.assertTrue(broken_sym_admin.is_dir())
        self.assertTrue(ext_admin.is_dir())
        self.assertIn("t3/broken-sym", self.branches())
        self.assertIn("t3/external", self.branches())

    def test_gc_spares_uncollected_promoted_and_live_lane_missing_worktrees(self):
        import shutil

        self.configure('dirs = ["agent-*"]\nbranches = ["worktree-agent-*", "worktree-lane-*"]\n')

        # 1. Missing worktree under candidate_roots that matches neither [gc] dirs nor [gc] branches.
        uncollected_wt = self.t3_worktree("t3-keep", "t3/keep", publish=True)
        uncollected_admin = Path(self.git(uncollected_wt, "rev-parse", "--absolute-git-dir"))
        shutil.rmtree(uncollected_wt)

        # 2. Missing worktree under candidate_roots checked out on an integrate/* branch.
        integ_wt = self.repo / ".claude" / "worktrees" / "agent-integ"
        self.git(self.repo, "worktree", "add", "-q", "-b", "integrate/other", str(integ_wt), "origin/main")
        integ_admin = Path(self.git(integ_wt, "rev-parse", "--absolute-git-dir"))
        shutil.rmtree(integ_wt)

        # 3. Active lane record whose worktree directory disappeared on disk, with a merged harness branch.
        live_wt = Path(self.created("live", "lib/live.txt"))
        live_admin = Path(self.git(live_wt, "rev-parse", "--absolute-git-dir"))
        self.git(self.repo, "branch", "worktree-lane-live", "origin/main")
        shutil.rmtree(live_wt)

        preview = self.collect("--dry-run")
        self.assertEqual(preview["errors"], [], preview)
        self.assertEqual(preview["removed"], [], preview)

        report = self.collect()
        self.assertEqual(report["errors"], [], report)
        self.assertEqual(report["removed"], [], report)
        self.assertTrue(uncollected_admin.is_dir(), "uncollected missing admin entry must be spared")
        self.assertTrue(integ_admin.is_dir(), "integrate/* missing admin entry must be spared")
        self.assertTrue(live_admin.is_dir(), "live lane missing admin entry must be spared")
        self.assertIn("worktree-lane-live", self.branches(), "live lane harness branch must stay pinned")

    def test_gc_prunable_falls_back_to_admin_prune_and_last_activity_fails_safe(self):
        import shutil
        from unittest import mock

        from lanefather import config, gc
        from lanefather.errors import LaneError

        # 1. If git worktree remove --force fails on a prunable entry, gc falls back to _prune_admin_entry.
        wt = self.t3_worktree("t3-fallback", "t3/fallback", publish=True)
        admin = Path(self.git(wt, "rev-parse", "--absolute-git-dir"))
        shutil.rmtree(wt)
        real_git = gc.git

        def failing_remove(worktree: Any, *args: str, **kwargs: Any) -> str:
            if args[:2] == ("worktree", "remove"):
                raise LaneError("simulated corrupt sibling blocking git worktree remove")
            return real_git(worktree, *args, **kwargs)

        cfg = config.load(self.repo / ".lanefather.toml")
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(gc, "git", side_effect=failing_remove):
            report = gc.Project(str(self.repo), cfg).run(dry_run=False)
        self.assertEqual(report.errors, [])
        self.assertFalse(admin.exists(), "admin prune fallback must remove stale prunable admin entry")
        self.assertNotIn("t3/fallback", self.branches())

        # 2. _last_activity fails safe to time.time() when git rev-parse fails on a disappearing worktree.
        with (
            mock.patch.object(gc, "git", side_effect=LaneError("gone")),
            mock.patch("fathers_common.worktrees.time.time", return_value=1_700_005_555.0),
        ):
            self.assertEqual(gc._last_activity(str(self.tmp / "gone-wt")), 1_700_005_555.0)  # pyright: ignore[reportPrivateUsage]

    def test_gc_sweeps_finished_release_worktrees_and_spares_unfinished(self):
        from lanefather import config, state, worktrees

        store = state.Store(config.DEFAULT, directory=self.state)
        common = self.git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        # Create three distinct commits so their release-<sha10> paths differ.
        sha_done = self.commit(self.integration, {"lib/gc-rel-done.txt": "1\n"}, "rel done")
        sha_orphan = self.commit(self.integration, {"lib/gc-rel-orphan.txt": "2\n"}, "rel orphan")
        sha_active = self.commit(self.integration, {"lib/gc-rel-active.txt": "3\n"}, "rel active")

        wt_done = Path(worktrees.release_worktree(store, common, sha_done))
        wt_orphan = Path(worktrees.release_worktree(store, common, sha_orphan))
        wt_active = Path(worktrees.release_worktree(store, common, sha_active))

        # Write completed record for sha_done, unfinished record for sha_active, no record for sha_orphan.
        store.promote_dir.mkdir(parents=True, exist_ok=True)
        for sha, status_val, wt in (
            (sha_done, "completed", str(wt_done)),
            (sha_active, "failed", str(wt_active)),
        ):
            store.promote_run_path(sha).write_text(
                json.dumps({"version": 1, "sha": sha, "status": status_val, "worktree": wt}),
                encoding="utf-8",
            )

        # Also plant a symlink inside release_worktrees_dir to verify gc never follows or deletes symlinks.
        outside = self.tmp / "outside-target"
        outside.mkdir()
        (outside / "keep.txt").write_text("precious\n", encoding="utf-8")
        sym = store.release_worktrees_dir / "release-0000000000"
        os.symlink(outside, sym)

        preview = self.collect("--dry-run")
        preview_paths = {item["path"] for item in preview["removed"] if item["kind"] == "release_worktree"}
        self.assertEqual(preview_paths, {str(wt_done.resolve()), str(wt_orphan.resolve())})
        self.assertTrue(wt_done.exists())
        self.assertTrue(wt_orphan.exists())

        report = self.collect()
        removed_paths = {item["path"] for item in report["removed"] if item["kind"] == "release_worktree"}
        self.assertEqual(removed_paths, {str(wt_done.resolve()), str(wt_orphan.resolve())})
        self.assertFalse(wt_done.exists())
        self.assertFalse(wt_orphan.exists())
        self.assertTrue(wt_active.is_dir(), "unfinished promote release worktree must be spared")
        self.assertTrue(sym.is_symlink(), "symlink must never be followed or deleted")
        self.assertTrue((outside / "keep.txt").is_file())

    def test_gc_sweeps_superseded_and_expired_failed_release_worktrees(self):
        import datetime

        from lanefather import config, state, worktrees

        store = state.Store(config.DEFAULT, directory=self.state)
        common = self.git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        # Superseded SHA: already on main (promoted branch).
        sha_superseded = self.git(self.repo, "rev-parse", "main")
        # Expired SHA: on integration, not promoted, but record is 10 days old.
        sha_expired = self.commit(self.integration, {"lib/gc-rel-expired.txt": "old\n"}, "rel expired")

        wt_superseded = Path(worktrees.release_worktree(store, common, sha_superseded))
        wt_expired = Path(worktrees.release_worktree(store, common, sha_expired))

        store.promote_dir.mkdir(parents=True, exist_ok=True)
        now_iso = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        old_iso = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        store.promote_run_path(sha_superseded).write_text(
            json.dumps({
                "version": 1,
                "sha": sha_superseded,
                "status": "failed",
                "worktree": str(wt_superseded),
                "updated": now_iso,
            }),
            encoding="utf-8",
        )
        store.promote_run_path(sha_expired).write_text(
            json.dumps({
                "version": 1,
                "sha": sha_expired,
                "status": "failed",
                "worktree": str(wt_expired),
                "updated": old_iso,
            }),
            encoding="utf-8",
        )

        report = self.collect()
        removed_paths = {item["path"] for item in report["removed"] if item["kind"] == "release_worktree"}
        self.assertEqual(removed_paths, {str(wt_superseded.resolve()), str(wt_expired.resolve())})
        self.assertFalse(wt_superseded.exists())
        self.assertFalse(wt_expired.exists())

    def test_gc_spares_release_worktree_with_held_promote_lock(self):
        import fcntl

        from lanefather import config, state, worktrees

        store = state.Store(config.DEFAULT, directory=self.state)
        common = self.git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        sha_locked = self.git(self.repo, "rev-parse", "main")
        wt_locked = Path(worktrees.release_worktree(store, common, sha_locked))
        # No promote record exists yet (simulating startup race), only the held .promote-<sha>.lock.
        lock_path = store.directory / f".promote-{sha_locked}.lock"
        with open(lock_path, "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                report = self.collect()
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)
        removed_paths = {item["path"] for item in report["removed"] if item["kind"] == "release_worktree"}
        self.assertNotIn(str(wt_locked.resolve()), removed_paths)
        self.assertTrue(wt_locked.is_dir())

    def test_gc_fails_closed_when_promote_dir_is_symlink_or_unreadable(self):
        from unittest import mock

        from lanefather import config, gc, state, worktrees

        store = state.Store(config.DEFAULT, directory=self.state)
        common = self.git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        sha_keep = self.commit(self.integration, {"lib/gc-rel-fc.txt": "fc\n"}, "rel fail closed")
        wt_keep = Path(worktrees.release_worktree(store, common, sha_keep))

        # 1. promote_dir is a symlink -> skip release worktree sweep entirely.
        real_target = self.tmp / "sym-promote-dir"
        real_target.mkdir()
        os.symlink(real_target, store.promote_dir)
        try:
            report_sym = self.collect()
            self.assertTrue(wt_keep.is_dir(), "symlink promote_dir must fail closed and spare release worktrees")
            self.assertTrue(any(k["path"] == str(store.promote_dir) for k in report_sym["kept"]))
        finally:
            store.promote_dir.unlink()

        # 2. promote_dir raises OSError when scanned -> fail closed and spare release worktrees.
        store.promote_dir.mkdir(parents=True, exist_ok=True)
        real_scandir = os.scandir

        def _failing_scandir(path: Any = "."):
            if Path(path) == store.promote_dir:
                raise PermissionError("unreadable promote dir")
            return real_scandir(path)

        with (
            mock.patch.dict(os.environ, self.env, clear=False),
            mock.patch("lanefather.gc.os.scandir", side_effect=_failing_scandir),
        ):
            report_err = gc.Project(str(self.repo), config.DEFAULT).run().as_dict()
        self.assertTrue(wt_keep.is_dir(), "unreadable promote_dir must fail closed and spare release worktrees")
        self.assertTrue(any("unreadable promote dir" in err for err in report_err["errors"]))

    def test_multi_repo_t3_worktree_matches_default_dirs_and_respects_sibling_group_guard(self):
        # Set up a sibling repository with its own origin.
        sib_origin = self.tmp / "sib-origin.git"
        sib_repo = self.tmp / "sib-repo"
        self.git(self.tmp, "init", "-q", "--bare", "-b", "main", str(sib_origin))
        self.git(self.tmp, "init", "-q", "-b", "main", str(sib_repo))
        self.git(sib_repo, "config", "user.email", "test@example.com")
        self.git(sib_repo, "config", "user.name", "Test")
        (sib_repo / "README.md").write_text("sib\n")
        self.git(sib_repo, "add", ".")
        self.git(sib_repo, "commit", "-q", "-m", "init")
        self.git(sib_repo, "remote", "add", "origin", str(sib_origin))
        self.git(sib_repo, "push", "-q", "origin", "main")
        self.git(sib_repo, "fetch", "-q", "origin")

        thread_dir = self.fake_home / ".t3" / "worktrees" / "workspace" / "t3-multi-1"
        thread_dir.mkdir(parents=True, exist_ok=True)
        wt_a = thread_dir / self.repo.name
        wt_b = thread_dir / "sib-repo"
        self.git(self.repo, "worktree", "add", "-q", "-b", "feat/multi-a", str(wt_a), "integrate/q")
        self.publish(wt_a)
        self.git(sib_repo, "worktree", "add", "-q", "-b", "feat/multi-b", str(wt_b), "origin/main")

        def age_wt(path: Path) -> None:
            old = time.time() - 3 * 3600
            gitdir = Path(self.git(path, "rev-parse", "--absolute-git-dir"))
            for p in [path, gitdir / "HEAD", gitdir / "index", gitdir / "logs" / "HEAD"]:
                if p.exists():
                    os.utime(p, (old, old))

        # 1. Without its own commit, _own_work keeps it (matched structurally, not "not a collected worktree").
        age_wt(wt_a)
        age_wt(wt_b)
        rep_no_work = self.collect("--dry-run")
        kept_a = next((k for k in rep_no_work["kept"] if k["path"] == str(wt_a.resolve())), None)
        self.assertIsNotNone(kept_a, rep_no_work)
        assert kept_a is not None
        self.assertIn("no commit of its own", kept_a["reason"])

        # Give wt_a a commit of its own and merge it into origin/main.
        self.commit(wt_a, {"lib/multi-a.txt": "ok\n"}, "multi a work")
        self.publish(wt_a)
        age_wt(wt_a)

        # 2. Unmerged sibling keeps wt_a.
        self.commit(wt_b, {"wip.txt": "wip\n"}, "sib unmerged")
        age_wt(wt_b)
        rep_unmerged = self.collect("--dry-run")
        kept_unmerged = next((k for k in rep_unmerged["kept"] if k["path"] == str(wt_a.resolve())), None)
        self.assertIsNotNone(kept_unmerged, rep_unmerged)
        assert kept_unmerged is not None
        self.assertIn("multi-repo T3 sibling sib-repo has unmerged commits", kept_unmerged["reason"])

        # Push sibling to origin/main, then test dirty sibling.
        self.git(wt_b, "push", "-q", "origin", "HEAD:refs/heads/main")
        self.git(sib_repo, "fetch", "-q", "origin")
        (wt_b / "dirty.txt").write_text("dirty\n")
        age_wt(wt_b)
        rep_dirty = self.collect("--dry-run")
        kept_dirty = next((k for k in rep_dirty["kept"] if k["path"] == str(wt_a.resolve())), None)
        self.assertIsNotNone(kept_dirty, rep_dirty)
        assert kept_dirty is not None
        self.assertIn("uncommitted or untracked changes", kept_dirty["reason"])
        (wt_b / "dirty.txt").unlink()
        age_wt(wt_b)

        # 3. Custom [gc] dirs override disables implicit multi-repo T3 matching.
        self.configure('dirs = ["agent-*"]\n')
        rep_custom = self.collect("--dry-run")
        kept_custom = next((k for k in rep_custom["kept"] if k["path"] == str(wt_a.resolve())), None)
        self.assertIsNotNone(kept_custom, rep_custom)
        assert kept_custom is not None
        self.assertIn("not a collected worktree", kept_custom["reason"])

        # 4. Older Spawnfather without t3-thread-guard keeps multi-repo T3 worktree (F5).
        from unittest import mock

        cfg = self.integration / ".lanefather.toml"
        cfg.write_text(cfg.read_text().split("\n[gc]", 1)[0])
        self.env["FAKE_SPAWNFATHER_NO_T3_THREAD_GUARD"] = "1"
        try:
            rep_old_sf = self.collect("--dry-run")
        finally:
            self.env.pop("FAKE_SPAWNFATHER_NO_T3_THREAD_GUARD", None)
        kept_old_sf = next((k for k in rep_old_sf["kept"] if k["path"] == str(wt_a.resolve())), None)
        self.assertIsNotNone(kept_old_sf, rep_old_sf)
        assert kept_old_sf is not None
        self.assertIn("lacks the multi-repo T3 thread process guard", kept_old_sf["reason"])

        # 5. Custom worktrees_root with default [gc] dirs still collects multi-repo T3 worktree (F10).
        base_cfg = cfg.read_text()
        if "[lane]\n" in base_cfg:
            cfg.write_text(base_cfg.replace("[lane]\n", '[lane]\nworktrees_root = ".worktrees"\n', 1))
        else:
            cfg.write_text(base_cfg + '\n[lane]\nworktrees_root = ".worktrees"\n')
        rep_custom_root = self.collect("--dry-run")
        self.assertIn(
            str(wt_a.resolve()),
            {r["path"] for r in rep_custom_root["removed"] if r["kind"] == "worktree"},
            rep_custom_root,
        )
        cfg.write_text(base_cfg)

        # 6. Symlinked t3-<id> directory fails closed in lanefather gc _keep (F1).
        from lanefather import config, gc

        real_t3 = self.tmp / "real-t3-dir"
        real_t3.mkdir()
        link_t3 = self.fake_home / ".t3" / "worktrees" / "workspace" / "t3-sym"
        link_t3.symlink_to(real_t3)
        wt_sym = link_t3 / self.repo.name
        self.git(self.repo, "worktree", "add", "-q", "-b", "t3/sym-thread", str(wt_sym), "integrate/q")
        self.commit(wt_sym, {"lib/sym.txt": "ok\n"}, "sym work")
        self.publish(wt_sym)
        age_wt(wt_sym.resolve())
        with mock.patch.dict(os.environ, self.env, clear=False):
            proj = gc.Project(str(self.repo), config.load(self.integration / ".lanefather.toml"))
            targets = ["refs/remotes/origin/main"]
            sym_entry = {"path": str(wt_sym.resolve()), "listed": str(wt_sym), "branch": "t3/sym-thread"}
            why_sym = proj._keep(sym_entry, targets, [])  # pyright: ignore[reportPrivateUsage]
        self.assertIsNotNone(why_sym)
        assert why_sym is not None
        self.assertIn("unreadable sibling", why_sym)

        # 7. Restore default [gc] dirs -> with clean, merged, idle sibling, wt_a collects cleanly!
        rep_live = self.collect()
        self.assertEqual(rep_live["errors"], [], rep_live)
        removed_paths = {r["path"] for r in rep_live["removed"] if r["kind"] == "worktree"}
        self.assertIn(str(wt_a.resolve()), removed_paths)
        self.assertFalse(wt_a.exists())
        self.assertTrue(wt_b.exists(), "collecting repo A must not remove sibling repo B directly")
        self.assertIn("feat/multi-a", self.branches(), "branch outside [gc] branches must outlive worktree")


class StaleLandedAndSurfacingGcTests(GcCase):
    """fathers#311: gc reaps >7d upstream-promoted landed lane worktrees and surfaces stale kept worktrees."""

    def configure(self, text: str) -> None:
        cfg = self.integration / ".lanefather.toml"
        base = cfg.read_text().split("\n[gc]", 1)[0]
        cfg.write_text(base + "\n[gc]\n" + text)

    def _make_landed_lane(
        self,
        lane_id: str,
        *,
        days_ago: int,
        publish: bool = True,
        keep: bool = False,
        smoke_status: str = "green",
        dirty: bool = False,
        status: str = "landed",
        age_wt: bool = True,
        landed_at_override: str | None = None,
    ) -> tuple[Path, str]:
        import datetime

        wt = Path(self.created(lane_id, f"lib/{lane_id}.txt"))
        tip_sha = self.commit(wt, {f"lib/{lane_id}.txt": f"{lane_id}\n"}, f"work {lane_id}")
        prev_sha = self.git(self.integration, "rev-parse", "HEAD")
        self.git(self.integration, "merge", "-q", "--no-ff", "-m", f"Merge lane/{lane_id}", f"lane/{lane_id}")
        merge_sha = self.git(self.integration, "rev-parse", "HEAD")
        if publish:
            self.publish(self.integration)
        if dirty:
            (wt / "untracked.txt").write_text("wip\n")
        if age_wt:
            self.age(wt)
        landed_at = landed_at_override or (
            datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=days_ago)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        rec_path = self.state / f"{lane_id}.json"
        rec = json.loads(rec_path.read_text())
        rec["status"] = status
        rec["landed"] = {
            "at": landed_at,
            "tip": tip_sha,
            "previous": prev_sha,
            "merge": merge_sha,
            "integration": str(self.integration.resolve()),
        }
        rec["post_merge"] = {"status": smoke_status, "merge": merge_sha}
        if keep:
            rec["keep"] = True
        rec_path.write_text(json.dumps(rec, indent=2) + "\n")
        return wt, merge_sha

    def test_gc_reaps_old_promoted_landed_lane_and_preserves_lifecycle(self) -> None:
        wt_old, _ = self._make_landed_lane("old-unrev", days_ago=10, publish=True, smoke_status="green")
        wt_red, _ = self._make_landed_lane("old-red-reaped", days_ago=10, publish=True, smoke_status="red")

        # Older Spawnfather without keep-branch must spare old-unrev.
        self.env["FAKE_SPAWNFATHER_NO_KEEP_BRANCH"] = "1"
        try:
            rep_no_kb = self.collect("--dry-run")
        finally:
            self.env.pop("FAKE_SPAWNFATHER_NO_KEEP_BRANCH", None)
        self.assertFalse(any(r.get("lane") == "old-unrev" for r in rep_no_kb["removed"]))

        # Dry run reports eligible lanes and does NOT duplicate them in kept.
        preview = self.collect("--dry-run")
        self.assertEqual(preview["errors"], [], preview)
        removed_lanes = {r.get("lane") for r in preview["removed"] if r["kind"] == "landed_worktree"}
        self.assertEqual(removed_lanes, {"old-unrev", "old-red-reaped"}, preview)
        self.assertNotIn(str(wt_old.resolve()), {k["path"] for k in preview["kept"]})
        self.assertTrue(wt_old.is_dir(), "dry run must not delete worktree")

        # Live gc reaps both, leaves status=landed + branch intact + worktree_reaped recorded.
        report = self.collect()
        self.assertEqual(report["errors"], [], report)
        self.assertFalse(wt_old.exists())
        self.assertFalse(wt_red.exists())
        self.assertIn("lane/old-unrev", self.branches(), "branch ref must stay intact after worktree reap")
        updated = json.loads((self.state / "old-unrev.json").read_text())
        self.assertEqual(updated["status"], "landed")
        self.assertIsNone(updated["worktree"])
        self.assertIsInstance(updated.get("worktree_reaped"), dict)
        self.assertIn("at", updated["worktree_reaped"])
        self.assertIsInstance(updated["worktree_reaped"]["bytes"], int)
        self.assertIn("gc reaped worktree of landed lane old-unrev", (self.state / "ledger.log").read_text())

        # Post-reap lifecycle: review --fix-lane points to start --fix-of, smoke --rerun works, review --record + done work.
        hand_err = self.lane("review", "old-unrev", "--fix-lane", ok=False)
        self.assertIn("start --fix-of old-unrev", hand_err)
        self.lane("smoke", "old-red-reaped", "--rerun")

        report_file = self.tmp / "old-unrev-review.md"
        report_file.write_text('# Review\n\nNo findings.\n\n```json\n{"findings": []}\n```\n')
        self.lane("review", "old-unrev", "--record", str(report_file), "--reviewer", "sol", "--verdict", "approve")
        if json.loads((self.state / "old-unrev.json").read_text())["status"] != "done":
            self.lane("done", "old-unrev")
        done_rec = json.loads((self.state / "old-unrev.json").read_text())
        self.assertEqual(done_rec["status"], "done")
        self.assertNotIn("lane/old-unrev", self.branches())

    def test_gc_old_landed_guards_spare_ineligible_lanes_and_naive_timestamps(self) -> None:
        wt_young, _ = self._make_landed_lane("young-unrev", days_ago=3, publish=True)
        wt_active_wt, _ = self._make_landed_lane("recent-wt", days_ago=10, publish=True, age_wt=False)
        wt_kept, _ = self._make_landed_lane("old-kept", days_ago=10, publish=True, keep=True)
        wt_released, _ = self._make_landed_lane("old-released", days_ago=10, publish=True, status="released")
        wt_dirty, _ = self._make_landed_lane("old-dirty", days_ago=10, publish=True, dirty=True)
        wt_naive, _ = self._make_landed_lane(
            "old-naive", days_ago=10, publish=True, landed_at_override="2026-11-01T00:00:00",
        )
        wt_smoke, _ = self._make_landed_lane("old-smoke", days_ago=10, publish=True, smoke_status="running")
        rec_smoke = json.loads((self.state / "old-smoke.json").read_text())
        rec_smoke["post_merge"]["pid"] = os.getpid()
        (self.state / "old-smoke.json").write_text(json.dumps(rec_smoke, indent=2) + "\n")

        wt_delta_rev, _ = self._make_landed_lane("old-delta", days_ago=10, publish=True)
        (self.state / "old-delta.review.json").write_text(
            json.dumps({"version": 1, "status": "finished", "delta": {"status": "running", "pid": os.getpid()}})
        )

        # Shared worktree with another unfinished lane.
        wt_shared, _ = self._make_landed_lane("old-shared", days_ago=10, publish=True)
        (self.state / "old-shared-fix.json").write_text(json.dumps({
            "id": "old-shared-fix", "status": "active", "ticket": "404", "branch": "lane/old-shared-fix",
            "base": "integrate/q", "worktree": str(wt_shared.resolve()),
            "common_dir": self.git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir"),
            "claims": ["lib/old-shared.txt"],
        }))

        # Extra unpushed commit on branch/HEAD after merge.
        wt_extra, _ = self._make_landed_lane("old-extra", days_ago=10, publish=True)
        self.commit(wt_extra, {"lib/old-extra-2.txt": "extra\n"}, "extra after merge")
        self.age(wt_extra)

        # Unpushed merge created last so later publish=True calls do not pull it into origin/main.
        wt_unpushed, _ = self._make_landed_lane("old-local", days_ago=10, publish=False)

        report = self.collect()
        self.assertEqual(report["errors"], [], report)
        self.assertEqual([r for r in report["removed"] if r["kind"] == "landed_worktree"], [], report)
        for spared in (
            wt_young, wt_active_wt, wt_kept, wt_released, wt_dirty, wt_naive,
            wt_smoke, wt_delta_rev, wt_shared, wt_extra, wt_unpushed,
        ):
            self.assertTrue(spared.is_dir(), f"{spared} should have been spared")

    def test_gc_old_landed_runs_after_remove_hook_surfaces_spawnfather_refusal_and_heals_partial_reap(self) -> None:
        # 1. after_remove hook runs after a live landed reap.
        hook_log = self.tmp / "after-remove.log"
        self.configure(
            f'after_remove = ["python3", "-c", "import pathlib, sys; '
            f'pathlib.Path({str(hook_log)!r}).write_text(sys.argv[1])", "{{worktree}}"]\n'
        )
        wt_hook, _ = self._make_landed_lane("old-hook", days_ago=10, publish=True)
        rep_hook = self.collect()
        self.assertEqual(rep_hook["errors"], [], rep_hook)
        self.assertFalse(wt_hook.exists())
        self.assertEqual(hook_log.read_text(), str(wt_hook.resolve()))

        # Clear custom [gc] hook for the remaining checks.
        cfg = self.integration / ".lanefather.toml"
        cfg.write_text(cfg.read_text().split("\n[gc]", 1)[0])

        # 2. Spawnfather refusal on dry-run surfaces with code="spawnfather" (F1/F5).
        wt_refused, _ = self._make_landed_lane("old-sfkeep", days_ago=10, publish=True)
        (self.state / "old-sfkeep.scratch").mkdir(exist_ok=True)
        self.env["FAKE_SPAWNFATHER_KEEP"] = r"old-sfkeep\.scratch$"
        try:
            rep_refused = self.collect()
        finally:
            self.env.pop("FAKE_SPAWNFATHER_KEEP", None)
        self.assertTrue(wt_refused.is_dir(), "dry-run refusal must prevent partial reap")
        kept_ref = next(k for k in rep_refused["kept"] if k["path"] == str(wt_refused.resolve()))
        self.assertEqual(kept_ref["code"], "spawnfather")
        self.assertIn("Spawnfather keeps it:", kept_ref["reason"])

        # 3. Healing: if a prior partial reap or crash already deleted the worktree on disk, next gc heals record.
        import shutil
        shutil.rmtree(wt_refused)
        rep_heal = self.collect()
        self.assertEqual(rep_heal["errors"], [], rep_heal)
        healed = json.loads((self.state / "old-sfkeep.json").read_text())
        self.assertEqual(healed["status"], "landed")
        self.assertIsNone(healed["worktree"])
        self.assertIsInstance(healed.get("worktree_reaped"), dict)

        # 4. An unlaunchable after_remove hook records an error without aborting later lanes.
        self.configure('after_remove = ["/no/such/lanefather-hook", "{worktree}"]\n')
        wt_err1, _ = self._make_landed_lane("old-hookerr1", days_ago=10, publish=True)
        wt_err2, _ = self._make_landed_lane("old-hookerr2", days_ago=10, publish=True)
        rep_err = self.collect()
        self.assertFalse(wt_err1.exists())
        self.assertFalse(wt_err2.exists())
        self.assertEqual(len([r for r in rep_err["removed"] if r["kind"] == "landed_worktree"]), 2, rep_err)
        self.assertEqual(len([e for e in rep_err["errors"] if "after_remove" in e]), 2, rep_err)
        cfg.write_text(cfg.read_text().split("\n[gc]", 1)[0])

        # 5. A linked base-* checkout inside scratch is preserved on dry-run and cleaned + re-registered on live gc.
        wt_base, _ = self._make_landed_lane("old-base", days_ago=10, publish=True)
        scratch_base = self.state / "old-base.scratch"
        scratch_base.mkdir(exist_ok=True)
        base_wt = scratch_base / "base-abc"
        self.git(self.repo, "worktree", "add", "-q", "--detach", str(base_wt), "HEAD")
        rep_base_dry = self.collect("--dry-run")
        self.assertEqual(rep_base_dry["errors"], [], rep_base_dry)
        self.assertTrue(base_wt.is_dir(), "dry-run must not delete base-* checkouts")
        rep_base_live = self.collect()
        self.assertEqual(rep_base_live["errors"], [], rep_base_live)
        self.assertFalse(wt_base.exists())
        self.assertFalse(base_wt.exists())
        self.assertFalse(scratch_base.exists(), "scratch should be re-registered and reaped after base-* cleanup")

    def test_gc_kept_items_include_code_age_bytes_and_prints_stale_summary(self) -> None:
        wt_dirty = self.repo / ".claude" / "worktrees" / "agent-stale-dirty"
        self.git(self.repo, "worktree", "add", "-q", "-b", "worktree-agent-stale-dirty", str(wt_dirty), "integrate/q")
        (wt_dirty / "wip.txt").write_text("dirty\n")
        wt_unrev, _ = self._make_landed_lane("stale-unrev", days_ago=2, publish=True)

        # Age both worktrees past 14 days so the text summary triggers.
        old_ts = time.time() - 20 * 86400
        for wt in (wt_dirty, wt_unrev):
            gitdir = Path(self.git(wt, "rev-parse", "--absolute-git-dir"))
            for p in (wt, gitdir / "HEAD", gitdir / "index", gitdir / "logs" / "HEAD"):
                if p.exists():
                    os.utime(p, (old_ts, old_ts))

        report = self.collect("--dry-run")
        kept_by_path = {k["path"]: k for k in report["kept"]}
        dirty_item = kept_by_path[str(wt_dirty.resolve())]
        self.assertEqual(dirty_item["code"], "dirty")
        self.assertGreater(dirty_item["age_seconds"], 14 * 86400)
        self.assertIsInstance(dirty_item["bytes"], int)

        unrev_item = kept_by_path[str(wt_unrev.resolve())]
        self.assertEqual(unrev_item["code"], "landed-unreviewed")
        self.assertGreater(unrev_item["age_seconds"], 14 * 86400)
        self.assertIsInstance(unrev_item["bytes"], int)

        text = self.lane("gc", "--dry-run")
        self.assertIn("2 worktrees kept over 14 days", text)
        self.assertIn("1 dirty", text)
        self.assertIn("1 landed-unreviewed", text)

    def test_gc_collects_long_idle_merged_integrate_worktree_and_smoke_rerun_works_after(self) -> None:
        from lanefather import landing

        def _make_integ(name: str, branch: str, *, own_commit: bool = True, publish: bool = True, days: int = 10) -> Path:
            wt = self.repo / ".claude" / "worktrees" / name
            self.git(self.repo, "worktree", "add", "-q", "-b", branch, str(wt), "integrate/q")
            if own_commit:
                self.commit(wt, {f"lib/{name}.txt": f"{name}\n"}, f"work {name}")
            if publish:
                self.publish(wt)
            ts = time.time() - days * 86400
            gitdir = Path(self.git(wt, "rev-parse", "--absolute-git-dir"))
            for p in (wt, gitdir / "HEAD", gitdir / "index", gitdir / "logs" / "HEAD"):
                if p.exists():
                    os.utime(p, (ts, ts))
            return wt

        wt_ready = _make_integ("integrate-ready", "integrate/ready", own_commit=True, publish=True, days=10)
        wt_young = _make_integ("integrate-young", "integrate/young", own_commit=True, publish=True, days=2)
        wt_fresh = _make_integ("integrate-no-work", "integrate/no-work", own_commit=False, publish=True, days=10)
        wt_local = _make_integ("integrate-local", "integrate/local", own_commit=True, publish=False, days=10)
        wt_dirty = _make_integ("integrate-dirty", "integrate/dirty", own_commit=True, publish=True, days=10)
        (wt_dirty / "wip.txt").write_text("dirty\n")
        wt_locked = _make_integ("integrate-locked", "integrate/locked", own_commit=True, publish=True, days=10)
        self.git(self.repo, "worktree", "lock", str(wt_locked))
        wt_keep = _make_integ("integrate-keep", "integrate/keep", own_commit=True, publish=True, days=10)
        (wt_keep / ".keep").write_text("hold\n")
        ts_old = time.time() - 10 * 86400
        for wt_mut in (wt_dirty, wt_locked, wt_keep):
            gd_m = Path(self.git(wt_mut, "rev-parse", "--absolute-git-dir"))
            for p in (wt_mut, wt_mut / "wip.txt", wt_mut / ".keep", gd_m / "HEAD", gd_m / "index", gd_m / "logs" / "HEAD"):
                if p.exists():
                    os.utime(p, (ts_old, ts_old))
        wt_planned_blk = _make_integ("integrate-planned-blk", "integrate/planned-blk", own_commit=True, publish=True, days=10)
        wt_active_blk = _make_integ("integrate-active-blk", "integrate/active-blk", own_commit=True, publish=True, days=10)
        wt_unpushed_blk = _make_integ("integrate-unpushed-blk", "integrate/unpushed-blk", own_commit=True, publish=True, days=10)

        # Even with collect_uncommitted_sessions = true, integrate/* still requires own work.
        # Also verify after_remove runs AFTER landing.lock is released (Finding 6).
        common = self.git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        lock_file = Path(common) / "landing.lock"
        hook_check = self.tmp / "hook-lock-state.txt"
        self.configure(
            "collect_uncommitted_sessions = true\n"
            f'after_remove = ["python3", "-c", "import pathlib; '
            f'pathlib.Path({str(hook_check)!r}).write_text(str(pathlib.Path({str(lock_file)!r}).exists()))"]\n'
        )

        # Planned and active lanes referencing integrate/* block them with code="integrate".
        self.lane("start", "blk-plan", "--no-worktree", "--ticket", "403", "--base", "integrate/planned-blk", "--claims", "docs/p.txt")
        self.lane("start", "blk-act", "--ticket", "404", "--base", "integrate/active-blk", "--claims", "docs/a.txt")

        # Landed lane whose merge is NOT yet upstream blocks integrate/unpushed-blk.
        wt_u = Path(self.created("blk-unp", "docs/u.txt"))
        u_tip = self.commit(wt_u, {"docs/u.txt": "u\n"}, "u")
        u_prev = self.git(wt_unpushed_blk, "rev-parse", "HEAD")
        self.git(wt_unpushed_blk, "merge", "-q", "--no-ff", "-m", "Merge u", "lane/blk-unp")
        u_merge = self.git(wt_unpushed_blk, "rev-parse", "HEAD")
        ts_old = time.time() - 10 * 86400
        u_gd = Path(self.git(wt_unpushed_blk, "rev-parse", "--absolute-git-dir"))
        for p in (wt_unpushed_blk, u_gd / "HEAD", u_gd / "index", u_gd / "logs" / "HEAD"):
            if p.exists():
                os.utime(p, (ts_old, ts_old))
        rec_u = json.loads((self.state / "blk-unp.json").read_text())
        rec_u["status"] = "landed"
        rec_u["landed"] = {
            "at": "2026-11-01T00:00:00Z", "tip": u_tip, "previous": u_prev,
            "merge": u_merge, "integration": str(wt_unpushed_blk.resolve()),
        }
        (self.state / "blk-unp.json").write_text(json.dumps(rec_u, indent=2) + "\n")

        # Landed lane whose merge IS already upstream on integrate/ready does NOT block wt_ready!
        wt_ok_land = Path(self.created("ok-land", "docs/ok.txt"))
        ok_tip = self.commit(wt_ok_land, {"docs/ok.txt": "ok\n"}, "ok")
        ok_prev = self.git(wt_ready, "rev-parse", "HEAD")
        self.git(wt_ready, "merge", "-q", "--no-ff", "-m", "Merge ok", "lane/ok-land")
        ok_merge = self.git(wt_ready, "rev-parse", "HEAD")
        self.publish(wt_ready)
        r_gd = Path(self.git(wt_ready, "rev-parse", "--absolute-git-dir"))
        for p in (wt_ready, r_gd / "HEAD", r_gd / "index", r_gd / "logs" / "HEAD"):
            if p.exists():
                os.utime(p, (ts_old, ts_old))
        rec_ok = json.loads((self.state / "ok-land.json").read_text())
        rec_ok["base"] = "integrate/ready"
        rec_ok["status"] = "landed"
        rec_ok["landed"] = {
            "at": "2026-12-13T00:00:00Z", "tip": ok_tip, "previous": ok_prev,
            "merge": ok_merge, "integration": str(wt_ready.resolve()),
        }
        rec_ok["post_merge"] = {"status": "red", "merge": ok_merge}
        (self.state / "ok-land.json").write_text(json.dumps(rec_ok, indent=2) + "\n")

        # 1. Without allow-integration capability, wt_ready is kept.
        self.env["FAKE_SPAWNFATHER_NO_ALLOW_INTEGRATION"] = "1"
        try:
            rep_no_cap = self.collect("--dry-run")
        finally:
            self.env.pop("FAKE_SPAWNFATHER_NO_ALLOW_INTEGRATION", None)
        self.assertNotIn(str(wt_ready.resolve()), {r["path"] for r in rep_no_cap["removed"]})

        # 2. While landing lock is held, both --dry-run and live gc skip wt_ready cleanly (no error).
        with landing.landing(common, "test-holder", wait=0):
            rep_locked_dry = self.collect("--dry-run")
            rep_locked = self.collect()
        for rep_l in (rep_locked_dry, rep_locked):
            self.assertEqual(rep_l["errors"], [], rep_l)
            kept_l = next(k for k in rep_l["kept"] if k["path"] == str(wt_ready.resolve()))
            self.assertIn("landing lock is held", kept_l["reason"])
        self.assertTrue(wt_ready.is_dir())

        # 3. With lock free, live gc removes ONLY wt_ready, releases landing.lock before after_remove,
        # preserves branch integrate/ready, and spares all others with documented codes.
        report = self.collect()
        self.assertEqual(report["errors"], [], report)
        self.assertIn(str(wt_ready.resolve()), {r["path"] for r in report["removed"] if r["kind"] == "worktree"})
        self.assertFalse(wt_ready.exists())
        self.assertEqual(hook_check.read_text(), "False", "after_remove hook must run after landing.lock is released")
        self.assertIn("integrate/ready", self.branches(), "integrate/* branch ref must be preserved")
        kept_by_path = {k["path"]: k for k in report["kept"]}
        self.assertEqual(kept_by_path[str(wt_dirty.resolve())]["code"], "dirty")
        self.assertEqual(kept_by_path[str(wt_locked.resolve())]["code"], "locked")
        self.assertEqual(kept_by_path[str(wt_keep.resolve())]["code"], "keep-file")
        self.assertEqual(kept_by_path[str(wt_fresh.resolve())]["code"], "no-own-work")
        for blk_wt in (wt_planned_blk, wt_active_blk, wt_unpushed_blk):
            self.assertEqual(kept_by_path[str(blk_wt.resolve())]["code"], "integrate", kept_by_path[str(blk_wt.resolve())])
        for spared in (
            wt_young, wt_fresh, wt_local, wt_dirty, wt_locked, wt_keep,
            wt_planned_blk, wt_active_blk, wt_unpushed_blk,
        ):
            self.assertTrue(spared.is_dir(), f"{spared} should have been spared")

        # 4. Smoke rerun on ok-land still succeeds and reports integrate/ready (not main)!
        rerun_out = self.lane("smoke", "ok-land", "--rerun")
        self.assertIn("on integrate/ready", rerun_out)
        self.assertNotIn("on main", rerun_out)

    def test_gc_collected_integrate_worktree_preserves_clearing_recheck_red_smoke_and_done(self) -> None:
        from lanefather import results as result_store

        # Prepare an integrate/post worktree with two landed lanes (first red, second later on same integration).
        wt_int = self.repo / ".claude" / "worktrees" / "integrate-post"
        self.git(self.repo, "worktree", "add", "-q", "-b", "integrate/post", str(wt_int), "integrate/q")
        self.commit(wt_int, {"lib/init-post.txt": "init\n"}, "init post")

        wt_a = Path(self.created("post-a", "lib/a.txt"))
        a_tip = self.commit(wt_a, {"lib/a.txt": "a\n"}, "a")
        a_prev = self.git(wt_int, "rev-parse", "HEAD")
        self.git(wt_int, "merge", "-q", "--no-ff", "-m", "Merge a", "lane/post-a")
        a_merge = self.git(wt_int, "rev-parse", "HEAD")
        a_tree = self.git(wt_int, "rev-parse", "HEAD^{tree}")

        wt_b = Path(self.created("post-b", "lib/b.txt"))
        b_tip = self.commit(wt_b, {"lib/b.txt": "b\n"}, "b")
        b_prev = self.git(wt_int, "rev-parse", "HEAD")
        self.git(wt_int, "merge", "-q", "--no-ff", "-m", "Merge b", "lane/post-b")
        b_merge = self.git(wt_int, "rev-parse", "HEAD")
        b_tree = self.git(wt_int, "rev-parse", "HEAD^{tree}")

        # Push integrate/post to origin/main, but leave local main behind to also test _commit_holding_bases!
        old_main = self.git(self.repo, "rev-parse", "main")
        self.publish(wt_int)
        self.git(self.repo, "reset", "--hard", "-q", old_main)
        int_real = str(wt_int.resolve())
        ts_old = time.time() - 10 * 86400
        gd = Path(self.git(wt_int, "rev-parse", "--absolute-git-dir"))
        for p in (wt_int, gd / "HEAD", gd / "index", gd / "logs" / "HEAD"):
            if p.exists():
                os.utime(p, (ts_old, ts_old))

        host_plat = result_store.host_platform()
        for lid, tip, prev, msha in (("post-a", a_tip, a_prev, a_merge), ("post-b", b_tip, b_prev, b_merge)):
            rec = json.loads((self.state / f"{lid}.json").read_text())
            rec["base"] = "integrate/post"
            rec["status"] = "landed"
            rec["landed"] = {
                "at": "2026-12-13T00:00:00Z", "tip": tip, "previous": prev,
                "merge": msha, "integration": int_real,
            }
            (self.state / f"{lid}.json").write_text(json.dumps(rec, indent=2) + "\n")

        # Mark post-a red with a real post-merge receipt naming suite "lib".
        rec_a = json.loads((self.state / "post-a.json").read_text())
        rec_b = json.loads((self.state / "post-b.json").read_text())
        red_receipt = {
            "version": 1, "lane": "post-a", "lane_created": rec_a["created"],
            "merge": a_merge, "base": a_prev, "tree": a_tree,
            "platform": host_plat, "suites": ["lib"], "checks": None, "status": "red",
            "results": [{"suite": "lib", "status": "failed", "failed_checks": ["lib-check"]}],
            "finished": "2026-12-13T00:05:00Z",
        }
        (self.state / "post-a.post-merge.json").write_text(json.dumps(red_receipt, indent=2) + "\n")
        rec_a["post_merge"] = {"status": "red", "merge": a_merge, "receipt": str(self.state / "post-a.post-merge.json")}
        (self.state / "post-a.json").write_text(json.dumps(rec_a, indent=2) + "\n")

        # Collect wt_int via gc.
        rep = self.collect()
        self.assertEqual(rep["errors"], [], rep)
        self.assertFalse(wt_int.exists())

        # 1. Clearing by a later green batch gate works after wt_int is gone.
        gate_path = self.state / "later.gate.json"
        gate_path.write_text(json.dumps({
            "version": 1, "kind": "gate", "full": True, "sha": b_merge, "tree": b_tree,
            "platform": host_plat, "status": "green", "finished": "2026-12-13T00:10:00Z",
        }))
        smoke_gate = json.loads(self.lane("smoke", "post-a", "--json"))
        self.assertEqual(smoke_gate["phase"], "cleared", smoke_gate)
        self.assertEqual(smoke_gate["cleared_by"]["kind"], "gate", smoke_gate)
        gate_path.unlink()

        # 2. Clearing by a later green post-merge smoke of post-b on the same collected integration works too.
        b_pm_path = self.state / "post-b.post-merge.json"
        b_pm_path.write_text(json.dumps({
            "version": 1, "lane": "post-b", "lane_created": rec_b["created"],
            "merge": b_merge, "base": b_prev, "tree": b_tree,
            "platform": host_plat, "suites": ["lib"], "checks": None, "status": "green",
            "results": [{"suite": "lib", "status": "passed"}],
            "finished": "2026-12-13T00:12:00Z",
        }))
        smoke_later = json.loads(self.lane("smoke", "post-a", "--json"))
        self.assertEqual(smoke_later["phase"], "cleared", smoke_later)
        self.assertEqual(smoke_later["cleared_by"]["kind"], "post-merge", smoke_later)
        self.assertEqual(smoke_later["cleared_by"]["lane"], "post-b", smoke_later)
        b_pm_path.unlink()

        # 3. Red smoke --rerun on post-a (with no red receipt so it takes _rerun_unrecorded_smoke) prints
        # integrate/post moved-on tip AND attributes the failure to post-a (not "no recorded lane")!
        (self.state / "post-a.receipt.json").write_text(json.dumps({
            "version": 1, "lane": "post-a", "lane_created": rec_a["created"],
            "tip": a_tip, "tree": a_tree,
            "suites": ["lib"], "results": [{"suite": "lib", "status": "passed"}],
            "status": "green", "finished": "2026-12-13T00:01:00Z",
        }))
        (self.state / "post-a.post-merge.json").unlink()
        rec_a["post_merge"] = {"status": "killed", "merge": a_merge}
        (self.state / "post-a.json").write_text(json.dumps(rec_a, indent=2) + "\n")
        flake_flag = self.tmp / "flake-lib.flag"
        flake_flag.write_text("1\n")
        self.env["FIXTURE_FLAKE_ONCE"] = f"lib-check:{flake_flag}"
        try:
            red_out = self.lane("smoke", "post-a", "--rerun", ok=False)
        finally:
            self.env.pop("FIXTURE_FLAKE_ONCE", None)
        self.assertIn("on integrate/post", red_out)
        self.assertIn(f"integrate/post has moved on to {b_merge[:10]}", red_out)
        self.assertNotIn("no recorded lane", red_out)
        self.assertIn("post-a", red_out)

        # 4. Recheck on post-a (now holding a real red post-merge receipt from step 3) runs on b_merge,
        # succeeds, and finishes/keeps post-a without naming main as the integration branch!
        recheck_out = self.lane("recheck", "post-a")
        self.assertIn(f"post-merge green on {b_merge[:10]}", recheck_out)
        self.assertNotIn("on main", recheck_out)

        # 5. `done post-b` succeeds even though wt_int is gone and local main is behind origin/main!
        rec_b = json.loads((self.state / "post-b.json").read_text())
        rec_b["post_merge"] = {"status": "green", "merge": b_merge}
        (self.state / "post-b.json").write_text(json.dumps(rec_b, indent=2) + "\n")
        self.lane("done", "post-b")
        self.assertEqual(json.loads((self.state / "post-b.json").read_text())["status"], "done")
