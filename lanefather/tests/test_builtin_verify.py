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
import unittest
from unittest import mock

from support import run_in_process_streams

from lanefather import builtin_verify, config, plan, slots, stamp, state


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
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
        self.assertTrue(builtin_verify.match_glob("./README.md", "README.md"))


class BuiltinVerifyRepoCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lanefather-builtin-verify-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.state_dir = self.tmp / "state"
        self.state_dir.mkdir()
        _git(self.repo, "init", "-q", "-b", "dev")
        _git(self.repo, "config", "user.name", "Test")
        _git(self.repo, "config", "user.email", "test@example.com")
        self.env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("LANEFATHER_", "STRAYLIGHT_", "SLOTFATHER_"))
        }
        self.env.update(
            LANEFATHER_STATE=str(self.state_dir),
            LANEFATHER_REGISTRY=str(self.tmp / "projects.json"),
            LANEFATHER_EVENTS=str(self.tmp / "events.jsonl"),
            LANEFATHER_SETTINGS=str(self.tmp / "settings.json"),
            LANEFATHER_LOAD_THROTTLE="0",
            LANEFATHER_MIN_DISK_GB="0",
        )
        patcher = mock.patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_files(self, files: dict[str, str], message: str = "commit") -> str:
        for rel, content in files.items():
            dest = self.repo / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(textwrap.dedent(content), encoding="utf-8")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", message)
        return _git(self.repo, "rev-parse", "HEAD")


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

        # 5. Runner path (.lanefather.toml) -> full selection even with no unowned paths.
        base2 = _git(self.repo, "rev-parse", "HEAD")
        self.write_files({"scripts/ci/run.sh": "echo hi\n"}, "runner")
        p4 = builtin_verify.build_plan(self.repo, cfg, base=base2)
        self.assertTrue(p4["full"])
        self.assertEqual([c["id"] for c in p4["checks"]], ["build", "test", "lint"])

        # 6. Smoke plan includes transitive needs closure.
        p_smoke = builtin_verify.build_plan(self.repo, cfg, smoke=True)
        self.assertEqual([c["id"] for c in p_smoke["checks"]], ["build", "test"])

        # 7. Checkout.post_merge_selection and exact_tree_reuse work without plan_module.
        checkout = plan.Checkout(cfg, self.repo)
        self.assertEqual(checkout.suite_order(), ("build", "test", "lint"))
        merged_plan = checkout.plan_for(base)
        kind, rows = checkout.post_merge_selection(merged_plan)
        self.assertEqual(kind, "smoke")
        assert rows is not None
        self.assertEqual([r["id"] for r in rows], ["build", "test"])


class SchedulerAndExecutionTests(BuiltinVerifyRepoCase):
    def test_dag_ordering_and_blocked_by_propagation(self) -> None:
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

    def test_canary_barrier_and_cheap_first_ordering(self) -> None:
        trace = self.tmp / "order.log"
        rec_script = (
            f"import pathlib; p = pathlib.Path({str(trace)!r}); "
            "p.open('a').write(__import__('sys').argv[1] + '\\n')"
        )
        self.write_files(
            {
                ".lanefather.toml": f"""\
                    project = "order"
                    [checks]
                    canary = ["canary_step"]

                    [[checks.steps]]
                    name = "heavy"
                    command = ["{sys.executable}", "-c", {json.dumps(rec_script)}, "heavy"]

                    [[checks.steps]]
                    name = "cheap_step"
                    command = ["{sys.executable}", "-c", {json.dumps(rec_script)}, "cheap_step"]
                    cheap = true

                    [[checks.steps]]
                    name = "canary_step"
                    command = ["{sys.executable}", "-c", {json.dumps(rec_script)}, "canary_step"]
                    """,
            },
            "init",
        )
        cfg = config.load(self.repo / ".lanefather.toml")
        store = state.Store(cfg, directory=self.state_dir)
        # With granted_jobs=1, deterministic order must be canary_step -> cheap_step -> heavy.
        rc, _rp, _rep = builtin_verify.run_steps(
            self.repo, cfg, store, cfg.check_steps, granted_jobs=1, keep_going=True, is_full=False
        )
        self.assertEqual(rc, 0)
        self.assertEqual(trace.read_text(encoding="utf-8").splitlines(), ["canary_step", "cheap_step", "heavy"])

    def test_worker_memory_throttling_without_single_step_deadlock(self) -> None:
        # Two steps with memory=1.5 and worker_memory=0.8 with granted_jobs=2 -> mem_cap=1.6.
        # Only 1 step can run at a time (1.5 + 1.5 > 1.6), and even a step with memory=2.0 > mem_cap still runs!
        active_file = self.tmp / "active.txt"
        overlap_file = self.tmp / "overlap.txt"
        worker_code = textwrap.dedent(f"""\
            import os, pathlib, time
            active = pathlib.Path({str(active_file)!r})
            overlap = pathlib.Path({str(overlap_file)!r})
            if active.exists():
                overlap.write_text("OVERLAP")
            active.write_text(str(os.getpid()))
            time.sleep(0.05)
            active.unlink(missing_ok=True)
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

    def test_prepare_failure_reports_environment_and_marks_steps_unrun(self) -> None:
        self.write_files(
            {
                ".lanefather.toml": f"""\
                    project = "prep"
                    [checks]
                    prepare = ["{sys.executable}", "-c", "import sys; print('prep boom'); sys.exit(7)"]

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
        self.assertEqual(report["environment"]["exit"], 7)
        self.assertTrue(Path(report["environment"]["log"]).is_file())
        self.assertEqual(report["checks"][0]["status"], "unrun")

    def test_full_run_stamps_tree_and_lanefather_check_end_to_end(self) -> None:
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
                    command = ["{sys.executable}", "-c", "print('lint ok')"]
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
        # 1. Direct full verify via CLI stamps the clean tree (with slotfather disabled in this test).
        with mock.patch.object(slots, "command", return_value=None):
            code, out, err = run_in_process_streams(["verify", "--keep-going"], self.repo, self.env)
        self.assertEqual(code, 0, err)
        self.assertIn("Verification report:", out)
        self.assertIn("Verified tree ", out)
        self.assertIn(" stamped.", out)
        common = _git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        self.assertTrue(stamp.check_tree(str(self.repo), common, "HEAD").verified)

        # 2. Full `lanefather start --create` + `lanefather check` works end-to-end with zero verify.sh!
        code_s, _out_s, err_s = run_in_process_streams(
            ["start", "feat-1", "--ticket", "1", "--claims", "src/**", "--create"], self.repo, self.env
        )
        self.assertEqual(code_s, 0, err_s)
        wt = self.repo / ".claude" / "worktrees" / "lane-feat-1"
        (wt / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
        _git(wt, "add", "-A")
        _git(wt, "commit", "-q", "-m", "change app")
        with mock.patch.object(slots, "command", return_value=None):
            code_c, out_c, err_c = run_in_process_streams(["check", "feat-1", "--json"], self.repo, self.env)
        self.assertEqual(code_c, 0, err_c)
        summary = json.loads(out_c)
        self.assertEqual(summary["status"], "green")
        self.assertEqual(summary["suites"], ["lint", "unit"])
        saved_receipt = json.loads(Path(summary["receipt"]).read_text(encoding="utf-8"))
        self.assertEqual(sorted(saved_receipt["check_results"]), ["lint", "unit"])
        self.assertEqual(saved_receipt["check_results"]["lint"]["status"], "passed")
        self.assertEqual(saved_receipt["check_results"]["unit"]["status"], "passed")


if __name__ == "__main__":
    unittest.main()
