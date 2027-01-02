"""Tests for Lanefather's built-in declarative verify runner (`lanefather.builtin_verify`, fathers#303)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
from typing import Any
import unittest
from unittest import mock

from support import path_without_slotfather, run_in_process_streams

from lanefather import builtin_verify, config, slots, stamp, state
from lanefather.errors import LaneError


def _hermetic_env(tmp: Path, state_dir: Path) -> dict[str, str]:
    """Hermetic environment: strips LANEFATHER_*, STRAYLIGHT_*, SLOTFATHER_* and GIT_*, and leaves no slotfather on PATH,
    also for child `python -P -m lanefather verify` subprocesses."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("LANEFATHER_", "STRAYLIGHT_", "SLOTFATHER_", "GIT_"))
    }
    env["PATH"] = path_without_slotfather(tmp, env.get("PATH", ""))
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


class PerPushVerifyTests(BuiltinVerifyRepoCase):
    """fathers#330: `per_push` steps run only when named, with a range, and say nothing about the tree."""

    def setUp(self) -> None:
        super().setUp()
        self.flag = self.tmp / "red"
        self.head = self.write_files({".lanefather.toml": f"""\
            [[checks.steps]]
            name = "lint"
            command = ["python3", "-c", "pass"]
            inputs = ["src/**"]

            [[checks.steps]]
            name = "secrets"
            command = ["python3", "-c", "import pathlib, sys; sys.exit(pathlib.Path({str(self.flag)!r}).exists())"]
            per_push = true
            """})

    def verify(self, *args: str, **env: str) -> tuple[int, str, str]:
        return run_in_process_streams(["verify", *args], self.repo, {**self.env, **env})

    def test_no_plan_selects_them_and_a_named_one_needs_a_range(self) -> None:
        cfg = config.load(self.repo / ".lanefather.toml")
        self.write_files({"other/new.txt": "x\n"}, "a path no step owns")
        plan = builtin_verify.build_plan(self.repo, cfg, base=self.head)
        self.assertEqual(plan["unowned"], ["other/new.txt"], "a per_push step owns no path")
        self.assertEqual([row["id"] for row in plan["checks"]], ["lint"])
        self.assertEqual(self.verify("--plan")[1].strip(), "lint")

        zero = "0" * 40
        for base, head in (("", ""), ("", self.head), (zero, zero), ("dev", self.head)):
            with self.subTest(base=base, head=head):
                rc, _, err = self.verify("--checks", "secrets", LANEFATHER_PUSH_BASE=base, LANEFATHER_PUSH_HEAD=head)
                self.assertNotEqual(rc, 0)
                self.assertIn("needs the pushed range", err)

    def test_missing_range_leaves_no_signal_handler_and_no_run_directory(self) -> None:
        cfg = config.load(self.repo / ".lanefather.toml")
        store = state.Store(cfg, self.state_dir)
        before = [signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)]
        with self.assertRaisesRegex(LaneError, "needs the pushed range"):
            builtin_verify.run_steps(self.repo, cfg, store, cfg.push_steps, granted_jobs=1)
        self.assertEqual([signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)], before)
        self.assertEqual(list(self.state_dir.glob("logs/verify-*")), [])

    def test_range_is_the_head_alone_when_the_remote_has_nothing(self) -> None:
        env = {"LANEFATHER_PUSH_BASE": "0" * 40, "LANEFATHER_PUSH_HEAD": self.head}
        self.assertEqual(builtin_verify.push_env(env)["LANEFATHER_PUSH_RANGE"], self.head)
        env["LANEFATHER_PUSH_BASE"] = "a" * 40
        self.assertEqual(builtin_verify.push_env(env)["LANEFATHER_PUSH_RANGE"], f"{'a' * 40}..{self.head}")

    def test_red_then_green_on_one_tree_is_no_flake(self) -> None:
        """Squashing a cancelled secret away leaves the tree as it was, and the second push is green for a reason."""
        env = {"LANEFATHER_PUSH_BASE": "0" * 40, "LANEFATHER_PUSH_HEAD": self.head}
        self.flag.touch()
        self.assertEqual(self.verify("--checks", "secrets", **env)[0], 1)
        self.flag.unlink()
        rc, out, _ = self.verify("--checks", "secrets", **env)
        self.assertEqual(rc, 0)
        self.assertNotIn("flake", out)


class LeaseTests(BuiltinVerifyRepoCase):
    """`lanefather verify` outside a lease takes one, and hands its slots over between steps when asked."""

    def setUp(self) -> None:
        super().setUp()
        self.log, self.request = self.tmp / "log.jsonl", self.tmp / "request"
        bin_dir = self.tmp / "fake"
        bin_dir.mkdir()
        shutil.copy(Path(__file__).parent / "fixtures" / "slotfather", bin_dir / "slotfather")
        self.env.update(PATH=f"{bin_dir}{os.pathsep}{self.env['PATH']}", FAKE_SLOTFATHER_LOG=str(self.log),
                        FAKE_SLOTFATHER_YIELD=str(self.request))
        # The steps write to the fake's log, so that it holds one order. `asked` ends with the request standing while
        # `beside` still runs; `later` is ready and has a free slot from then on.
        (self.repo / "step.py").write_text(textwrap.dedent(f"""\
            import json, os, pathlib, sys, time
            name, request = sys.argv[1], pathlib.Path({str(self.request)!r})
            while name == "beside" and not request.exists():
                time.sleep(0.02)
            if name == "beside":
                time.sleep(0.1)
            with open({str(self.log)!r}, "a") as log:
                log.write(json.dumps({{"command": name, "yield": os.environ.get("SLOTFATHER_YIELD")}}) + "\\n")
            if name == "asked":
                request.touch()
            """), encoding="utf-8")
        steps = "".join(f'[[checks.steps]]\nname = "{name}"\ncommand = ["python3", "step.py", "{name}"]\n'
                        for name in ("asked", "beside", "later"))
        self.write_files({".lanefather.toml": '[checks]\nslot_env = "DEMO_SLOT"\n' + steps})

    def verify(self, **env: str) -> tuple[int, str, list[dict[str, Any]]]:
        self.log.unlink(missing_ok=True)
        self.request.unlink(missing_ok=True)
        rc, out, err = run_in_process_streams(["verify", "--jobs", "2", "--keep-going"], self.repo, {**self.env, **env})
        return rc, out + err, [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def test_slots_are_yielded_once_the_running_steps_ended_and_before_the_next_starts(self) -> None:
        rc, output, calls = self.verify()
        self.assertEqual(rc, 0, output)
        self.assertEqual([call["command"] for call in calls], ["run", "asked", "beside", "yield", "later"])
        self.assertIn("--yieldable", calls[0]["args"])
        self.assertIsNone(calls[1]["yield"], "a step must not answer the request of the lease it runs under")

    def test_a_lost_lease_starts_no_further_step(self) -> None:
        rc, output, calls = self.verify(FAKE_SLOTFATHER_YIELD_EXIT="2")
        self.assertEqual(rc, 1, output)
        self.assertEqual([call["command"] for call in calls], ["run", "asked", "beside", "yield"])
        self.assertIn("slotfather yield failed (exit 2)", output)

    def test_a_caller_that_says_no_or_a_bounded_wait_reaches_the_lease(self) -> None:
        # What `slots.queue_environment` hands a per-push or perf run of the gate.
        rc, output, calls = self.verify(DEMO_SLOT_YIELDABLE="", DEMO_SLOT_WAIT="90")
        self.assertEqual(rc, 0, output)
        self.assertNotIn("--yieldable", calls[0]["args"])
        self.assertEqual(calls[0]["args"][calls[0]["args"].index("--wait") + 1], "90")
        self.assertNotIn("yield", [call["command"] for call in calls])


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
                rc, report_path, report = builtin_verify.run_steps(
                    self.repo, cfg, store, cfg.check_steps, granted_jobs=1, keep_going=True, is_full=True
                )
                self.assertEqual(rc, 1)
                self.assertEqual(json.loads(report_path.read_text(encoding="utf-8")), report)
                self.assertIsNone(report["longest_wait"])
                self.assertEqual(report["environment"]["class"], "prepare-failed")
                self.assertEqual(report["environment"]["exit"], expected_exit)
                self.assertTrue(Path(report["environment"]["log"]).is_file())
                self.assertEqual(report["checks"][0]["status"], "unrun")

    def test_a_run_that_selects_no_step_reports_no_longest_wait(self) -> None:
        self.write_files({".lanefather.toml": """\
            project = "empty"
            [[checks.steps]]
            name = "unit"
            command = ["python3", "-c", "pass"]
            """}, "init")
        code, out, err = run_in_process_streams(["verify", "--changed", "--base", "HEAD"], self.repo, self.env)
        self.assertEqual(code, 0, out + err)
        report_path = Path(out.split("Verification report: ", 1)[1].splitlines()[0])
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["checks"], [])
        self.assertIsNone(report["longest_wait"])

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

        # 2. Direct full verify via CLI stamps the clean tree without leaking PYTHONPATH.
        clean_env = {k: v for k, v in self.env.items() if k != "PYTHONPATH"}
        with mock.patch.object(slots, "command", return_value=None):
            code, out, err = run_in_process_streams(["verify", "--keep-going"], self.repo, clean_env)
        self.assertEqual(code, 0, err)
        self.assertIn("Verification report:", out)
        self.assertIn("Verified tree ", out)
        self.assertIn(" stamped.", out)
        common = _git(self.repo, self.env, "rev-parse", "--path-format=absolute", "--git-common-dir")
        self.assertTrue(stamp.check_tree(str(self.repo), common, "HEAD").verified)

        # 3. Verify records check history in `<state>/verify-history.jsonl` and does not leak PYTHONPATH into steps.
        history_path = Path(self.env["LANEFATHER_STATE"]) / "verify-history.jsonl"
        self.assertTrue(history_path.is_file())
        rows = [json.loads(line) for line in history_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(sorted(row["check"] for row in rows), ["lint", "unit"])
        self.assertTrue(all(row["status"] == "passed" and row["v"] == 1 for row in rows))
        self.assertEqual(pp_file.read_text(encoding="utf-8"), "")

    def test_a_red_step_records_the_failed_tests_of_its_report_and_says_when_they_are_unknown(self) -> None:
        script = """\
            import os, pathlib, sys
            mode = pathlib.Path(os.environ["MODE_FILE"]).read_text()
            if "write" in mode:
                pathlib.Path("out").mkdir(exist_ok=True)
                pathlib.Path("out/junit.xml").write_text(
                    '<testsuite><testcase classname="src/a.test.ts" name="adds"><failure/></testcase></testsuite>')
            print("=== short test summary info ===\\nFAILED log.py::from_the_log")
            sys.exit("red" in mode)
            """
        step = """\
                    [[checks.steps]]
                    name = "%s"
                    command = ["%s", "unit.py"]
                    timeout = 20
                    report = {path = "%s", format = "junit"}
"""
        self.write_files(
            {
                ".lanefather.toml": 'project = "reported"\n' + textwrap.dedent(
                    step % ("unit", sys.executable, "out/junit.xml")
                    + step % ("gone", "/nonexistent-lanefather-step", "out/gone.xml")),
                ".gitignore": "out/\n",
                "unit.py": script,
            },
            "init",
        )
        mode = self.tmp / "mode"
        history = Path(self.env["LANEFATHER_STATE"]) / "verify-history.jsonl"

        def run(said: str, check: str = "unit") -> dict[str, object]:
            mode.write_text(said, encoding="utf-8")
            with mock.patch.object(slots, "command", return_value=None):
                _code, out, _err = run_in_process_streams(
                    ["verify", "--checks", check], self.repo, {**self.env, "MODE_FILE": str(mode)})
            row = json.loads(history.read_text(encoding="utf-8").splitlines()[-1])
            if row["status"] == "failed":  # `report.json` says the same, though the log names a test
                reported = json.loads(Path(out.split("Verification report: ")[1].splitlines()[0]).read_text())
                for key in ("failed_tests", "failed_tests_unknown"):
                    self.assertEqual(reported["checks"][0].get(key), row.get(key))
            return {key: row.get(key) for key in ("status", "failed_tests", "failed_tests_unknown", "flake")}

        def expect(status: str, names: list[str] | None, unknown: str | None = None, *, flake: bool = False) -> object:
            return {"status": status, "failed_tests": names, "failed_tests_unknown": unknown, "flake": flake}

        named = ["src/a.test.ts > adds"]
        self.assertEqual(run("red"), expect("failed", None, "out/junit.xml is missing"))
        self.assertEqual(run("red write"), expect("failed", named))
        # The file of the run before is still there: its names are not this run's.
        self.assertEqual(run("red"), expect("failed", None, "out/junit.xml was not written by this run"))
        self.assertTrue((self.repo / "out" / "junit.xml").is_file())
        self.assertEqual(run("green"), expect("passed", named, flake=True))
        self.assertEqual(run("green"), expect("passed", []))
        self.assertEqual(run("red", "gone"), expect("failed", None, "out/gone.xml is missing"))

    def test_a_timed_out_step_keeps_the_names_its_report_already_has(self) -> None:
        xml = '<testsuite><testcase classname="a" name="b"><error/></testcase></testsuite>'
        cfg = config.parse({"checks": {"steps": [{
            "name": "hang", "command": ["sh", "-c", f"echo '{xml}' > r.xml; exec sleep 60"], "timeout": 1,
            "report": {"path": "r.xml", "format": "junit"},
        }]}})
        _rc, _path, report = builtin_verify.run_steps(
            self.repo, cfg, state.Store(cfg, directory=self.state_dir), cfg.check_steps, granted_jobs=1
        )
        self.assertEqual((report["checks"][0]["timed_out"], report["checks"][0]["failed_tests"]), (True, ["a > b"]))


if __name__ == "__main__":
    unittest.main()
