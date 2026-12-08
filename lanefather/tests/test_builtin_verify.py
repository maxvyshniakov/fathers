"""Tests for Lanefather's built-in declarative verify runner (`lanefather.builtin_verify`, fathers#303)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

from support import run_in_process_streams

from lanefather import builtin_verify, config, plan, promote, slots, stamp, state


def _hermetic_env(tmp: Path, state_dir: Path) -> dict[str, str]:
    """Hermetic environment: strips LANEFATHER_*, STRAYLIGHT_*, SLOTFATHER_*, GIT_* and shadows slotfather."""
    stub_bin = tmp / "stub-bin"
    stub_bin.mkdir(exist_ok=True)
    # Shadow any real slotfather on PATH with a non-executable sentinel so shutil.which("slotfather") returns None
    # even inside child `python -P -m lanefather verify` subprocesses.
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("LANEFATHER_", "STRAYLIGHT_", "SLOTFATHER_", "GIT_"))
    }
    # Filter out any PATH directory that contains a real slotfather binary (keep /usr/bin, /bin, python's dir).
    path_dirs = [d for d in env.get("PATH", "").split(os.pathsep) if d and not (Path(d) / "slotfather").is_file()]
    py_dir = str(Path(sys.executable).parent)
    if py_dir not in path_dirs:
        path_dirs.insert(0, py_dir)
    env["PATH"] = os.pathsep.join(path_dirs)
    env.update(
        LANEFATHER_STATE=str(state_dir),
        LANEFATHER_REGISTRY=str(tmp / "projects.json"),
        LANEFATHER_EVENTS=str(tmp / "events.jsonl"),
        LANEFATHER_SETTINGS=str(tmp / "settings.json"),
        LANEFATHER_LOAD_THROTTLE="0",
        LANEFATHER_MIN_DISK_GB="0",
    )
    return env


def _git(cwd: Path, env: dict[str, str], *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


class GlobMatchingTests(unittest.TestCase):
    def test_posix_glob_semantics(self) -> None:
        self.assertTrue(builtin_verify.match_glob("**", "a/b/c.py"))
        self.assertTrue(builtin_verify.match_glob("docs/**", "docs/guide.md"))
        self.assertTrue(builtin_verify.match_glob("docs/**", "docs/a/b.md"))
        self.assertFalse(builtin_verify.match_glob("docs/**", "src/docs/a.md"))
        self.assertTrue(builtin_verify.match_glob("packages/*/src/**", "packages/app/src/index.ts"))
        self.assertFalse(builtin_verify.match_glob("packages/*/src/**", "packages/a/b/src/index.ts"))
        self.assertTrue(builtin_verify.match_glob("**/AGENTS.md", "AGENTS.md"))
        self.assertTrue(builtin_verify.match_glob("**/AGENTS.md", "sub/dir/AGENTS.md"))
        self.assertTrue(builtin_verify.match_glob("tsconfig*.json", "tsconfig.base.json"))
        self.assertFalse(builtin_verify.match_glob("tsconfig*.json", "sub/tsconfig.json"))
        self.assertTrue(builtin_verify.match_glob("src/?.py", "src/a.py"))
        self.assertFalse(builtin_verify.match_glob("src/?.py", "src/ab.py"))
        self.assertTrue(builtin_verify.match_glob("src/[ab].py", "src/b.py"))
        self.assertFalse(builtin_verify.match_glob("src/[ab].py", "src/c.py"))
        self.assertTrue(builtin_verify.match_glob("src/[!a].py", "src/b.py"))
        self.assertFalse(builtin_verify.match_glob("src/[!a].py", "src/a.py"))
        self.assertFalse(builtin_verify.match_glob("a[!x]b", "a/b"))
        self.assertTrue(builtin_verify.match_glob("./README.md", "README.md"))


class BuiltinVerifyRepoCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lanefather-builtin-verify-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.state_dir = self.tmp / "state"
        self.state_dir.mkdir()
        self.env = _hermetic_env(self.tmp, self.state_dir)
        patcher = mock.patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        _git(self.repo, self.env, "init", "-q", "-b", "dev")
        _git(self.repo, self.env, "config", "user.name", "Test")
        _git(self.repo, self.env, "config", "user.email", "test@example.com")

    def write_files(self, files: dict[str, str], message: str = "commit") -> str:
        for rel, content in files.items():
            dest = self.repo / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(textwrap.dedent(content), encoding="utf-8")
        _git(self.repo, self.env, "add", "-A")
        _git(self.repo, self.env, "commit", "-q", "-m", message)
        return _git(self.repo, self.env, "rev-parse", "HEAD")


class PlanAndSelectionTests(BuiltinVerifyRepoCase):
    def test_changed_plan_inert_runner_unowned_and_needs_closure(self) -> None:
        base = self.write_files(
            {
                ".lanefather.toml": """\
                    project = "demo"
                    [checks]
                    inert = ["README.md", "docs/**"]
                    runner = ["scripts/ci/**"]
                    smoke = ["test"]

                    [[checks.steps]]
                    name = "build"
                    command = ["python3", "-c", "pass"]
                    inputs = ["pkg/core/**"]

                    [[checks.steps]]
                    name = "test"
                    command = ["python3", "-c", "pass"]
                    inputs = ["pkg/app/**"]
                    needs = ["build"]

                    [[checks.steps]]
                    name = "lint"
                    command = ["python3", "-c", "pass"]
                    inputs = ["pkg/lint/**"]
                    """,
                "README.md": "initial\n",
                "pkg/core/a.py": "x = 1\n",
                "pkg/app/b.py": "y = 1\n",
            },
            "base",
        )
        cfg = config.load(self.repo / ".lanefather.toml")

        # 1. No changes -> empty selection.
        p0 = builtin_verify.build_plan(self.repo, cfg, base=base)
        self.assertFalse(p0["full"])
        self.assertEqual(p0["checks"], [])
        self.assertEqual(p0["capabilities"], ["base"])

        # 2. Inert-only change -> empty selection, not full.
        self.write_files({"README.md": "updated\n"}, "docs")
        p1 = builtin_verify.build_plan(self.repo, cfg, base=base)
        self.assertFalse(p1["full"])
        self.assertEqual(p1["checks"], [])
        self.assertEqual(p1["unowned"], [])

        # 3. pkg/app change -> selects test + transitive needs closure (build), not lint.
        self.write_files({"pkg/app/b.py": "y = 2\n"}, "app")
        p2 = builtin_verify.build_plan(self.repo, cfg, base=base)
        self.assertFalse(p2["full"])
        self.assertEqual([c["id"] for c in p2["checks"]], ["build", "test"])

        # 4. Unowned path -> fail-closed full selection.
        self.write_files({"mystery.txt": "boom\n"}, "unowned")
        p3 = builtin_verify.build_plan(self.repo, cfg, base=base)
        self.assertTrue(p3["full"])
        self.assertEqual(p3["unowned"], ["mystery.txt"])
        self.assertEqual([c["id"] for c in p3["checks"]], ["build", "test", "lint"])

        # 5. Runner path -> full selection even with no unowned paths.
        base2 = _git(self.repo, self.env, "rev-parse", "HEAD")
        self.write_files({"scripts/ci/run.sh": "echo hi\n"}, "runner")
        p4 = builtin_verify.build_plan(self.repo, cfg, base=base2)
        self.assertTrue(p4["full"])
        self.assertEqual([c["id"] for c in p4["checks"]], ["build", "test", "lint"])

        # 6. Smoke plan includes transitive needs closure.
        p_smoke = builtin_verify.build_plan(self.repo, cfg, smoke=True)
        self.assertEqual([c["id"] for c in p_smoke["checks"]], ["build", "test"])

        # 7. Checkout.post_merge_selection, suite_order, and promote.has_batch_gate work without plan_module/verify.sh.
        checkout = plan.Checkout(cfg, self.repo)
        self.assertEqual(checkout.suite_order(), ("build", "test", "lint"))
        merged_plan = checkout.plan_for(base)
        kind, rows = checkout.post_merge_selection(merged_plan)
        self.assertEqual(kind, "smoke")
        assert rows is not None
        self.assertEqual([r["id"] for r in rows], ["build", "test"])
        self.assertTrue(promote.has_batch_gate(str(self.repo), _git(self.repo, self.env, "rev-parse", "HEAD"), cfg))

    def test_legacy_verify_config_not_overridden_by_checkout_toml(self) -> None:
        self.write_files(
            {
                ".lanefather.toml": """\
                    [checks]
                    verify = "other-verify.sh"
                    """,
            },
            "init",
        )
        explicit_cfg_path = self.tmp / "explicit.toml"
        explicit_cfg_path.write_text('[checks]\nverify = "custom-verify.sh"\n', encoding="utf-8")
        explicit_cfg = config.load(explicit_cfg_path)
        checkout = plan.Checkout(explicit_cfg, self.repo)
        self.assertEqual(checkout.verify_argv(), [os.path.join(self.repo, "custom-verify.sh")])


class SchedulerAndExecutionTests(BuiltinVerifyRepoCase):
    def test_dag_ordering_blocked_by_and_fail_fast_cancelled(self) -> None:
        self.write_files(
            {
                ".lanefather.toml": f"""\
                    project = "dag"
                    [[checks.steps]]
                    name = "a"
                    command = ["{sys.executable}", "-c", "import sys; sys.exit(1)"]

                    [[checks.steps]]
                    name = "b"
                    command = ["{sys.executable}", "-c", "pass"]
                    needs = ["a"]

                    [[checks.steps]]
                    name = "c"
                    command = ["{sys.executable}", "-c", "pass"]
                    needs = ["b"]

                    [[checks.steps]]
                    name = "independent"
                    command = ["{sys.executable}", "-c", "pass"]
                    """,
            },
            "init",
        )
        cfg = config.load(self.repo / ".lanefather.toml")
        store = state.Store(cfg, directory=self.state_dir)
        rc, report_path, report = builtin_verify.run_steps(
            self.repo, cfg, store, cfg.check_steps, granted_jobs=2, keep_going=True, is_full=False
        )
        self.assertEqual(rc, 1)
        self.assertTrue(report_path.is_file())
        by_id = {row["id"]: row for row in report["checks"]}
        self.assertEqual(by_id["a"]["status"], "failed")
        self.assertEqual(by_id["b"]["status"], "blocked")
        self.assertEqual(by_id["b"]["blocked_by"], ["a"])
        self.assertEqual(by_id["c"]["status"], "blocked")
        self.assertEqual(by_id["c"]["blocked_by"], ["b"])
        self.assertEqual(by_id["independent"]["status"], "passed")

        # Fail-fast (keep_going=False) with granted_jobs=1 cancels pending independent step after `a` fails.
        rc_ff, _rp_ff, rep_ff = builtin_verify.run_steps(
            self.repo, cfg, store, cfg.check_steps, granted_jobs=1, keep_going=False, is_full=False
        )
        self.assertEqual(rc_ff, 1)
        ff_by_id = {row["id"]: row for row in rep_ff["checks"]}
        self.assertEqual(ff_by_id["independent"]["status"], "cancelled")

    def test_canary_wave0_barrier_with_parallel_jobs_and_canary_needs_closure(self) -> None:
        # With granted_jobs=2, a canary that needs a non-canary prerequisite must NOT deadlock, AND non-canary steps
        # must wait until the canary finishes before starting (verified via start/finish marker files).
        trace = self.tmp / "canary-trace.log"
        canary_done = self.tmp / "canary.done"
        prereq_code = (
            f"import pathlib; pathlib.Path({str(trace)!r}).open('a').write('prereq-start\\n'); "
            f"pathlib.Path({str(trace)!r}).open('a').write('prereq-end\\n')"
        )
        canary_code = (
            f"import pathlib, time; pathlib.Path({str(trace)!r}).open('a').write('canary-start\\n'); "
            f"time.sleep(0.05); pathlib.Path({str(canary_done)!r}).write_text('ok'); "
            f"pathlib.Path({str(trace)!r}).open('a').write('canary-end\\n')"
        )
        after_code = (
            f"import pathlib, sys; "
            f"sys.exit(0 if pathlib.Path({str(canary_done)!r}).exists() else 2)"
        )
        self.write_files(
            {
                ".lanefather.toml": f"""\
                    project = "canary"
                    [checks]
                    canary = ["canary_step"]

                    [[checks.steps]]
                    name = "prereq"
                    command = ["{sys.executable}", "-c", {json.dumps(prereq_code)}]

                    [[checks.steps]]
                    name = "canary_step"
                    command = ["{sys.executable}", "-c", {json.dumps(canary_code)}]
                    needs = ["prereq"]

                    [[checks.steps]]
                    name = "later"
                    command = ["{sys.executable}", "-c", {json.dumps(after_code)}]
                    cheap = true
                    """,
            },
            "init",
        )
        cfg = config.load(self.repo / ".lanefather.toml")
        store = state.Store(cfg, directory=self.state_dir)
        rc, _rp, report = builtin_verify.run_steps(
            self.repo, cfg, store, cfg.check_steps, granted_jobs=2, keep_going=True, is_full=False
        )
        self.assertEqual(rc, 0)
        self.assertEqual([r["status"] for r in report["checks"]], ["passed", "passed", "passed"])
        lines = trace.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines, ["prereq-start", "prereq-end", "canary-start", "canary-end"])

    def test_worker_memory_throttling_without_single_step_deadlock(self) -> None:
        # Two steps with memory=2.0 and worker_memory=0.8 with granted_jobs=2 -> mem_cap=1.6.
        # Only 1 step can run at a time (2.0 + 2.0 > 1.6), and a single step with memory > mem_cap still runs.
        lock_file = self.tmp / "active.lock"
        overlap_file = self.tmp / "overlap.txt"
        worker_code = textwrap.dedent(f"""\
            import os, pathlib, time
            lock = pathlib.Path({str(lock_file)!r})
            overlap = pathlib.Path({str(overlap_file)!r})
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
            except FileExistsError:
                overlap.write_text("OVERLAP")
                raise
            try:
                time.sleep(0.05)
            finally:
                lock.unlink(missing_ok=True)
        """)
        self.write_files(
            {
                ".lanefather.toml": f"""\
                    project = "mem"
                    [checks]
                    worker_memory = 0.8

                    [[checks.steps]]
                    name = "big1"
                    command = ["{sys.executable}", "-c", {json.dumps(worker_code)}]
                    memory = 2.0

                    [[checks.steps]]
                    name = "big2"
                    command = ["{sys.executable}", "-c", {json.dumps(worker_code)}]
                    memory = 2.0
                    """,
            },
            "init",
        )
        cfg = config.load(self.repo / ".lanefather.toml")
        store = state.Store(cfg, directory=self.state_dir)
        rc, _rp, report = builtin_verify.run_steps(
            self.repo, cfg, store, cfg.check_steps, granted_jobs=2, keep_going=True, is_full=False
        )
        self.assertEqual(rc, 0)
        self.assertFalse(overlap_file.exists(), "memory cap should serialize steps exceeding total cap")
        self.assertEqual([r["status"] for r in report["checks"]], ["passed", "passed"])

    def test_timeout_kills_entire_process_group_including_grandchildren(self) -> None:
        pid_file = self.tmp / "grandchild.pid"
        # Shell spawns a grandchild that ignores SIGTERM; timeout must SIGKILL the process group.
        script = (
            f"python3 -c \"import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)\" & "
            f"echo $! > {str(pid_file)!r}; wait"
        )
        self.write_files(
            {
                ".lanefather.toml": f"""\
                    project = "timeout"
                    [[checks.steps]]
                    name = "hang"
                    command = ["sh", "-c", {json.dumps(script)}]
                    timeout = 0.15
                    """,
            },
            "init",
        )
        cfg = config.load(self.repo / ".lanefather.toml")
        store = state.Store(cfg, directory=self.state_dir)
        with mock.patch.object(builtin_verify, "_KILL_GRACE_SECONDS", 0.1):
            rc, _rp, report = builtin_verify.run_steps(
                self.repo, cfg, store, cfg.check_steps, granted_jobs=1, keep_going=True, is_full=False
            )
        self.assertEqual(rc, 1)
        self.assertEqual(report["checks"][0]["status"], "failed")
        if pid_file.is_file():
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            # Give the OS a brief moment to reap the SIGKILLed grandchild.
            deadline = time.monotonic() + 1.0
            alive = True
            while time.monotonic() < deadline:
                try:
                    os.kill(child_pid, 0)
                except ProcessLookupError:
                    alive = False
                    break
                time.sleep(0.02)
            self.assertFalse(alive, f"grandchild pid {child_pid} survived timeout teardown")

    def test_prepare_failure_and_missing_executable_report_environment(self) -> None:
        for cmd, expected_exit in (
            ([sys.executable, "-c", "import sys; print('prep boom'); sys.exit(7)"], 7),
            (["/nonexistent-lanefather-prepare-bin"], 127),
        ):
            with self.subTest(cmd=cmd):
                self.write_files(
                    {
                        ".lanefather.toml": f"""\
                            project = "prep"
                            [checks]
                            prepare = {json.dumps(cmd)}

                            [[checks.steps]]
                            name = "unit"
                            command = ["{sys.executable}", "-c", "pass"]
                            """,
                    },
                    "init",
                )
                cfg = config.load(self.repo / ".lanefather.toml")
                store = state.Store(cfg, directory=self.state_dir)
                rc, _rp, report = builtin_verify.run_steps(
                    self.repo, cfg, store, cfg.check_steps, granted_jobs=1, keep_going=True, is_full=True
                )
                self.assertEqual(rc, 1)
                self.assertEqual(report["environment"]["class"], "prepare-failed")
                self.assertEqual(report["environment"]["exit"], expected_exit)
                self.assertTrue(Path(report["environment"]["log"]).is_file())
                self.assertEqual(report["checks"][0]["status"], "unrun")

    def test_full_run_stamps_tree_and_lanefather_check_end_to_end_without_pythonpath_leak(self) -> None:
        pp_file = self.tmp / "step-pythonpath.txt"
        self.write_files(
            {
                ".lanefather.toml": f"""\
                    project = "e2e"
                    [lane]
                    specifier = "optional"
                    [checks]
                    inert = ["README.md"]
                    smoke = ["lint"]

                    [[checks.steps]]
                    name = "lint"
                    command = ["{sys.executable}", "-c", "import os, pathlib; pathlib.Path({str(pp_file)!r}).write_text(os.environ.get('PYTHONPATH', ''))"]
                    inputs = ["src/**"]

                    [[checks.steps]]
                    name = "unit"
                    command = ["{sys.executable}", "-c", "print('unit ok')"]
                    inputs = ["src/**"]
                    needs = ["lint"]
                    """,
                "src/app.py": "x = 1\n",
            },
            "base",
        )
        # 1. `--json` without `--plan` is a usage error (exit 2).
        code_j, _out_j, err_j = run_in_process_streams(["verify", "--json"], self.repo, self.env)
        self.assertEqual(code_j, 2)
        self.assertIn("--plan", err_j)

        # 2. Direct full verify via CLI stamps the clean tree.
        with mock.patch.object(slots, "command", return_value=None):
            code, out, err = run_in_process_streams(["verify", "--keep-going"], self.repo, self.env)
        self.assertEqual(code, 0, err)
        self.assertIn("Verification report:", out)
        self.assertIn("Verified tree ", out)
        self.assertIn(" stamped.", out)
        common = _git(self.repo, self.env, "rev-parse", "--path-format=absolute", "--git-common-dir")
        self.assertTrue(stamp.check_tree(str(self.repo), common, "HEAD").verified)

        # 3. Full `lanefather start --create` + `lanefather check` works end-to-end with zero verify.sh
        # and does not leak Lanefather's package root into step PYTHONPATH!
        code_s, _out_s, err_s = run_in_process_streams(
            ["start", "feat-1", "--ticket", "1", "--claims", "src/**", "--create"], self.repo, self.env
        )
        self.assertEqual(code_s, 0, err_s)
        wt = self.repo / ".claude" / "worktrees" / "lane-feat-1"
        (wt / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
        _git(wt, self.env, "add", "-A")
        _git(wt, self.env, "commit", "-q", "-m", "change app")
        clean_env = {k: v for k, v in self.env.items() if k != "PYTHONPATH"}
        with mock.patch.object(slots, "command", return_value=None):
            code_c, out_c, err_c = run_in_process_streams(["check", "feat-1", "--json"], self.repo, clean_env)
        self.assertEqual(code_c, 0, err_c)
        summary = json.loads(out_c)
        self.assertEqual(summary["status"], "green")
        self.assertEqual(summary["suites"], ["lint", "unit"])
        saved_receipt = json.loads(Path(summary["receipt"]).read_text(encoding="utf-8"))
        self.assertEqual(sorted(saved_receipt["check_results"]), ["lint", "unit"])
        self.assertEqual(pp_file.read_text(encoding="utf-8"), "")


if __name__ == "__main__":
    unittest.main()
