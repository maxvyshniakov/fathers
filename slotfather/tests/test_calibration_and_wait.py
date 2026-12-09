#!/usr/bin/env python3
"""Calibrated built-in slot sizing, quiet/bounded wait progress, and `slotfather wait` (fathers#306)."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from typing import Any
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "common"))

from test_lease_facts import line
from test_slotfather import SlotCase

from slotfather import client as sf_client
from slotfather import config as sf_config
from slotfather import contract as sf_contract
from slotfather import leases as sf_leases
from slotfather import runtype as sf_runtype
from slotfather import session as sf_session


class CalibrationUnitTests(unittest.TestCase):
    def test_calibrated_profile_matches_structured_commands_and_rejects_false_positives(self) -> None:
        # Positive structured invocations
        self.assertEqual(("typecheck", 4.0), sf_runtype.calibrated_profile("app", "bun run typecheck"))
        self.assertEqual(("typecheck", 4.0), sf_runtype.calibrated_profile("app", "npm run typecheck"))
        self.assertEqual(("typecheck", 4.0), sf_runtype.calibrated_profile("app", "pnpm --filter web run typecheck"))
        self.assertEqual(("typecheck", 4.0), sf_runtype.calibrated_profile("app", "yarn typecheck"))
        self.assertEqual(("typecheck", 4.0), sf_runtype.calibrated_profile("app", 'sh -c "bun run typecheck"'))
        self.assertEqual(("test:storybook", 5.0), sf_runtype.calibrated_profile("app", "bun run test:storybook"))
        self.assertEqual(("test:storybook", 5.0), sf_runtype.calibrated_profile("app", "npx test-storybook"))
        self.assertEqual(("test:storybook", 5.0), sf_runtype.calibrated_profile("app", "pnpm dlx test-storybook"))
        self.assertEqual(("test:storybook", 5.0), sf_runtype.calibrated_profile("app", "storybook test --ci"))
        self.assertEqual(("check:consumer", 4.0), sf_runtype.calibrated_profile("app", "bun run check:consumer"))
        self.assertEqual(("lane-check", 1.2), sf_runtype.calibrated_profile("app", "./tools/lane-check"))
        self.assertEqual(("lane-check", 1.2), sf_runtype.calibrated_profile("app", ".githooks/lane-check"))
        self.assertEqual(("lane-check", 1.2), sf_runtype.calibrated_profile("app", "lanefather check sf-306"))
        self.assertEqual(("lane-check", 1.2), sf_runtype.calibrated_profile("app", "node tools/lanefather.mjs check"))
        self.assertEqual(("lane-check", 1.2), sf_runtype.calibrated_profile("app", "bun tools/lanefather.mjs check"))
        # Heavy command takes precedence over lane-check in a compound shell invocation
        self.assertEqual(("typecheck", 4.0),
                         sf_runtype.calibrated_profile("app", 'sh -c "lanefather check && bun run typecheck"'))
        # Negative cases: flags, paths, comments, bare tsc, unrelated tools, label-only, and repo-specific slugs
        for label, cmd in (
            ("app", "echo typecheck"),
            ("app", "rg typecheck src"),
            ("app", "vitest run --no-typecheck"),
            ("app", "python3 -m unittest tests/test_typecheck.py"),
            ("app", "git commit -m 'fix typecheck'"),
            ("app", 'sh -c \'printf %s "$SLOTFATHER_SLOTS" # bun run typecheck\''),
            ("app", "npx tsc --noEmit"),
            ("typecheck-docs", "vim README.md"),
            ("pin-654-typecheck", "true"),
            ("lane-sk", "true"),
            ("lane-sk-12", "bun run build"),
            ("lane-sk-306", "python3 verify.py"),
            ("lane fix-typecheck", "true"),
            ("lane-300", "true"),
            ("browser-1", "true"),
            ("app", "pytest tests/"),
        ):
            self.assertIsNone(sf_runtype.calibrated_profile(label, cmd), (label, cmd))

    def test_config_quiet_and_progress_interval_parsing(self) -> None:
        for raw in ("1", "true", "YES", "on", " True "):
            with patch.dict(os.environ, {"SLOTFATHER_QUIET": raw}, clear=False):
                self.assertTrue(sf_config.quiet(), raw)
        for raw in ("0", "false", "", "no", "off", "FALSE"):
            with patch.dict(os.environ, {"SLOTFATHER_QUIET": raw}, clear=False):
                self.assertFalse(sf_config.quiet(), raw)
        with patch.dict(os.environ, {"SLOTFATHER_PROGRESS_INTERVAL": "0"}, clear=False):
            self.assertEqual(0.0, sf_config.progress_interval())
        with patch.dict(os.environ, {"SLOTFATHER_PROGRESS_INTERVAL": "30"}, clear=False):
            self.assertEqual(30.0, sf_config.progress_interval())
        # Negative, NaN, inf, and non-numeric values fall back to default PROGRESS_INTERVAL (never clamp negative to 0)
        for bad in ("-5", "-0.1", "abc", "nan", "inf", "-inf", ""):
            with patch.dict(os.environ, {"SLOTFATHER_PROGRESS_INTERVAL": bad}, clear=False):
                self.assertEqual(sf_config.PROGRESS_INTERVAL, sf_config.progress_interval(), bad)

    def test_acquire_and_wait_for_queue_strict_argument_validation(self) -> None:
        for bad_interval in (True, False, -1, -0.5, float("nan"), float("inf"), float("-inf"), "60"):
            with self.assertRaises(sf_config.SlotError, msg=repr(bad_interval)):
                sf_client.acquire(1, "bad-interval", progress_interval=bad_interval)  # type: ignore[arg-type]

        for kwargs in (
            {"slots": True},
            {"slots": False},
            {"slots": 0},
            {"slots": -2},
            {"slots": 1.5},
            {"slots": "bogus"},
            {"pid": True},
            {"pid": 0},
            {"pid": -5},
            {"start": "Mon Dec 8 12:00:00 2026"},
            {"pid": 123, "start": "   "},
            {"label": ""},
            {"drain": 1},
            {"timeout": True},
            {"timeout": -1},
            {"timeout": float("nan")},
            {"timeout": float("inf")},
            {"slots": 1, "drain": True},
            {"pid": 123, "label": "tests"},
        ):
            with self.assertRaises(sf_config.SlotError, msg=repr(kwargs)):
                sf_client.wait_for_queue(**kwargs)  # type: ignore[arg-type]


class CalibrationAndWaitTests(SlotCase):
    def setUp(self) -> None:
        super().setUp()
        self._stub_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._stub_dir.cleanup)
        self.stub_bin = Path(self._stub_dir.name)
        self._make_slot_echo_stub(self.stub_bin / "bun")
        self._make_slot_echo_stub(self.stub_bin / "lane-check")
        self._make_slot_echo_stub(self.stub_bin / "lanefather")
        self.env = {**self.env, "PATH": f"{self.stub_bin}:{self.env.get('PATH', os.environ.get('PATH', ''))}"}

    def _make_slot_echo_stub(self, path: Path) -> None:
        path.write_text('#!/bin/sh\nprintf %s "$SLOTFATHER_SLOTS"\n', encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    def _spawn(self, *args: str, env: dict[str, str] | None = None,
               stderr: int = subprocess.PIPE) -> subprocess.Popen[str]:
        tool_path = str(Path(__file__).resolve().parents[1] / "slotfather")
        proc = subprocess.Popen(
            [sys.executable, tool_path, *args],
            env=env or self.env, stdout=subprocess.PIPE, stderr=stderr, text=True,
        )

        def cleanup() -> None:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None and not stream.closed:
                    stream.close()

        self.addCleanup(cleanup)
        return proc

    def set_machine(self, cores: int, slots: int) -> None:
        self.env = {**self.env, "SLOTFATHER_CORES": str(cores)}
        self.assertEqual(0, self.tool("slots", str(slots)).returncode)

    def run_slots(self, *options: str, cmd: list[str] | None = None) -> tuple[int, str]:
        command = cmd or ["sh", "-c", 'printf %s "$SLOTFATHER_SLOTS"']
        result = self.tool("run", *options, "--", *command)
        self.assertEqual(0, result.returncode, result.stderr)
        return int(result.stdout), result.stderr

    def test_calibrated_sizing_on_8_core_6_slot_machine_and_clamping_on_smaller_machines(self) -> None:
        # 8-core / 6-slot machine (1.333 cores/slot) from the 2026-12-08 audit:
        self.set_machine(8, 6)
        slots_tc, err_tc = self.run_slots(cmd=["bun", "run", "typecheck"])
        self.assertEqual(3, slots_tc)
        self.assertIn("calibrated typecheck", err_tc)

        slots_sb, _ = self.run_slots(cmd=["bun", "run", "test:storybook"])
        self.assertEqual(4, slots_sb)

        slots_cc, _ = self.run_slots(cmd=["bun", "run", "check:consumer"])
        self.assertEqual(3, slots_cc)

        slots_lane, err_lane = self.run_slots(cmd=["lanefather", "check", "sf-306"])
        self.assertEqual(1, slots_lane)
        self.assertNotIn("calibrated", err_lane)

        # advise reports the calibrated weight without history
        adv = json.loads(self.tool("advise", "--", "bun", "run", "test:storybook").stdout)
        self.assertEqual((4, 5.0, "calibrated"), (adv["weight"]["slots"], adv["weight"]["cores"],
                                                  adv["weight"]["source"]))

        # Explicit -n is never overridden, and sharp divergence emits calibrated hint/warning
        explicit_tc, warn_tc = self.run_slots("-n", "1", cmd=["bun", "run", "typecheck"])
        self.assertEqual(1, explicit_tc)
        self.assertIn("warning: typecheck typically uses ~4.0 cores", warn_tc)
        self.assertIn("-n 3, or --cores auto", warn_tc)

        explicit_lane, hint_lane = self.run_slots("-n", "4", "--label", "lane-hint-test", cmd=["lane-check"])
        self.assertEqual(4, explicit_lane)
        self.assertIn("hint: lane-check typically uses ~1.2 cores", hint_lane)
        self.assertIn("-n 1", hint_lane)

        # Clamping on a smaller 4-core / 2-slot machine
        self.set_machine(4, 2)
        slots_sb_small, _ = self.run_slots("--label", "sb-small", cmd=["bun", "run", "test:storybook"])
        self.assertEqual(2, slots_sb_small)

        # Clamping on a 1-slot machine
        self.set_machine(2, 1)
        slots_sb_one, _ = self.run_slots("--label", "sb-one", cmd=["bun", "run", "test:storybook"])
        self.assertEqual(1, slots_sb_one)

    def test_measured_history_overrides_calibrated_profile_in_plain_run_and_cores_auto(self) -> None:
        self.set_machine(8, 6)
        # Without history: --cores auto and plain run both use calibrated profile (3 slots for typecheck)
        slots_cal, err_cal = self.run_slots("--cores", "auto", "--label", "typecheck-1",
                                            cmd=["bun", "run", "typecheck"])
        self.assertEqual(3, slots_cal)
        self.assertIn("slot: --cores auto: calibrated 4.0 cores; asking 3 slot(s)", err_cal)

        # Add 6 measured runs of typecheck using 1.0 core (100 cpu / 100 wall) -> history overrides to 1 slot
        self.state.mkdir(parents=True, exist_ok=True)
        items = [line(f"typecheck-{n}", 1, 100.0, cores=8, capacity=6, cmd="bun run typecheck") for n in range(6)]
        (self.state / "history.jsonl").write_text("".join(json.dumps(i) + "\n" for i in items))

        # Plain `slotfather run` (no -n, no --cores) respects measured history -> 1 slot instead of 3!
        slots_plain, err_plain = self.run_slots("--label", "typecheck-8", cmd=["bun", "run", "typecheck"])
        self.assertEqual(1, slots_plain)
        self.assertNotIn("calibrated", err_plain)

        slots_hist, err_hist = self.run_slots("--cores", "auto", "--label", "typecheck-9",
                                              cmd=["bun", "run", "typecheck"])
        self.assertEqual(1, slots_hist)
        self.assertIn("used a median 1.0 cores over their last 7 runs; asking 1 slot(s)", err_hist)

    def test_run_quiet_flag_env_session_and_yield_suppress_stderr(self) -> None:
        self.set_machine(8, 6)
        # --quiet suppresses calibrated hint on explicit -n 4 for lane-check
        slots, err = self.run_slots("--quiet", "-n", "4", cmd=["lane-check"])
        self.assertEqual(4, slots)
        self.assertEqual("", err.strip())

        # --quiet suppresses wait progress and granted lines while queued
        holder = self.request("holder", "all")
        self.started("holder")
        waiter = self._spawn("run", "--quiet", "-n", "1", "--label", "quiet-waiter", "--", "true")
        self.wait_for(lambda: "waiting: 1 slot(s) quiet-waiter" in self.status(), "quiet waiter to queue")
        self.release("holder")
        self.finish(holder)
        out, err = waiter.communicate(timeout=10)
        self.assertEqual(0, waiter.returncode, err)
        self.assertEqual("", out)
        self.assertEqual("", err, "quiet waiter should emit no wait/grant progress lines")

        # SLOTFATHER_QUIET=1 behaves identically
        holder2 = self.request("holder2", "all")
        self.started("holder2")
        quiet_env = {**self.env, "SLOTFATHER_QUIET": "1"}
        waiter2 = self._spawn("run", "-n", "1", "--label", "env-quiet-waiter", "--", "true", env=quiet_env)
        self.wait_for(lambda: "waiting: 1 slot(s) env-quiet-waiter" in self.status(), "env quiet waiter to queue")
        self.release("holder2")
        self.finish(holder2)
        _, err2 = waiter2.communicate(timeout=10)
        self.assertEqual(0, waiter2.returncode, err2)
        self.assertEqual("", err2)

        # yield_now(quiet=True) suppresses stderr yield notices; yield --quiet suppresses "no yield requested"
        res_yield = self.tool("run", "-n", "1", "--quiet", "--", sys.executable,
                              str(Path(__file__).resolve().parents[1] / "slotfather"), "yield", "--quiet")
        self.assertEqual(0, res_yield.returncode, res_yield.stderr)
        self.assertEqual("", res_yield.stderr.strip())

        # capabilities advertises wait and quiet
        caps = json.loads(self.tool("capabilities", "--json").stdout)
        self.assertIn("wait", caps["features"])
        self.assertIn("quiet", caps["features"])

    def _run_deferred_throttle_case(self, holder_name: str, env_extra: dict[str, str]) -> None:
        holder = self.request(holder_name, "all")
        self.started(holder_name)
        now = 100.0
        released = False

        def advance(seconds: float) -> None:
            nonlocal now, released
            now += max(1.0, seconds)
            if now >= 175.0 and not released:
                released = True
                self.release(holder_name)
                self.finish(holder)

        clock = SimpleNamespace(monotonic=lambda: now, time=time.time, strftime=time.strftime, gmtime=time.gmtime,
                                localtime=time.localtime, sleep=advance)
        buf = io.StringIO()
        real_grant = sf_leases.grant

        def fake_grant(directory: Path, table: Any) -> str | None:
            if released:
                return real_grant(directory, table)
            return "reason-A" if now < 102.0 else "reason-B"

        env = {**self.env, "SLOTFATHER_POLL": "1", "SLOTFATHER_POLL_MAX": "10", **env_extra}
        with patch.dict(os.environ, env, clear=True), \
                patch.object(sf_client, "time", clock), \
                patch.object(sf_leases, "grant", side_effect=fake_grant):
            lease = sf_client.acquire(1, "throttled", out=buf)
            lease.release()
        output = buf.getvalue()
        wait_lines = [ln for ln in output.splitlines() if ln.startswith("slot: throttled waits for")]
        self.assertEqual(2, len(wait_lines), (env_extra, output))
        self.assertIn("reason-A", wait_lines[0])
        self.assertIn("reason-B", wait_lines[1])
        self.assertIn("slot: granted 1 slot(s) to throttled", output)

    def test_progress_interval_throttles_uniformly_and_emits_deferred_reason_change(self) -> None:
        # Scenario: reason is "reason-A" at t=100, changes to "reason-B" at t=102, and "reason-B" persists.
        # Both unset SLOTFATHER_PROGRESS_INTERVAL (default 60s) and explicit 60s must behave identically:
        # emit reason-A at t=100, suppress at t=102, and emit deferred reason-B once t >= 160!
        self._run_deferred_throttle_case("holder-default", {})
        self._run_deferred_throttle_case("holder-explicit", {"SLOTFATHER_PROGRESS_INTERVAL": "60"})

    def test_wait_command_blocks_for_slots_pid_label_drain_and_respects_timeout(self) -> None:
        # Empty queue returns immediately with JSON (matched: false)
        immediate = self.tool("wait", "--json")
        self.assertEqual(0, immediate.returncode, immediate.stderr)
        data = json.loads(immediate.stdout)
        self.assertEqual(1, data["v"])
        self.assertTrue(data["ready"])
        self.assertFalse(data["matched"])
        self.assertEqual(4, data["available"])
        self.assertTrue(set(data.keys()) <= set(sf_contract.WaitReply.__required_keys__
                                                | sf_contract.WaitReply.__optional_keys__))

        # Hold all slots and verify wait --timeout --json emits ready: false payload and exits 75
        holder = self.request("hold-all", "all")
        self.started("hold-all")
        timed_out = self.tool("wait", "-n", "1", "--timeout", "0.15", "--json")
        self.assertEqual(sf_config.TIMED_OUT, timed_out.returncode)
        self.assertEqual("", timed_out.stderr)
        to_data = json.loads(timed_out.stdout)
        self.assertFalse(to_data["ready"])
        self.assertTrue(to_data["matched"])
        self.assertIn("reason", to_data)

        # Start blocking waiters for slots, --pid (with --start), --label, and --drain
        status_json = json.loads(self.tool("status", "--json").stdout)
        holder_pid = status_json["entries"][0]["pid"]
        holder_start = status_json["entries"][0]["start"]

        # Mismatched --start returns immediately with matched: false (recycled PID guard)
        wrong_start = self.tool("wait", "--pid", str(holder_pid), "--start", "Mon Jan 1 00:00:00 1990", "--json")
        self.assertEqual(0, wrong_start.returncode, wrong_start.stderr)
        wrong_data = json.loads(wrong_start.stdout)
        self.assertTrue(wrong_data["ready"])
        self.assertFalse(wrong_data["matched"])

        wait_slots = self._spawn("wait", "-n", "1", "--json")
        wait_pid = self._spawn("wait", "--pid", str(holder_pid), "--start", holder_start, "--json")
        wait_label = self._spawn("wait", "--label", "hold-all", "--json")
        wait_drain = self._spawn("wait", "--drain", "--json")
        wait_loud = self._spawn("wait", "-n", "1", stderr=subprocess.STDOUT)
        self.assertIn("slot: waiting:", self.output_line(wait_loud))
        # Synchronize: give the JSON waiters a brief moment to complete their initial queue look
        deadline = time.monotonic() + 0.3
        while time.monotonic() < deadline:
            for proc in (wait_slots, wait_pid, wait_label, wait_drain, wait_loud):
                self.assertIsNone(proc.poll(), "waiter should block while holder runs")
            time.sleep(0.05)

        self.release("hold-all")
        self.finish(holder)

        for proc in (wait_slots, wait_pid, wait_label, wait_drain):
            out, err = proc.communicate(timeout=10)
            self.assertEqual(0, proc.returncode, err)
            self.assertEqual("", err, "--json wait should not spam stderr")
            parsed = json.loads(out)
            self.assertTrue(parsed["ready"])
            self.assertTrue(parsed["matched"])
            self.assertEqual(0, parsed["held"])
        loud_out, _ = wait_loud.communicate(timeout=10)
        self.assertEqual(0, wait_loud.returncode, loud_out)
        self.assertEqual("", loud_out.strip(), "wait should not emit heartbeat lines after its first notice")

        # Usage / capacity errors exit 2
        for bad_args in (
            ("wait", "--pid", "1", "--drain"),
            ("wait", "--pid", "abc"),
            ("wait", "--start", "Mon Dec 8 12:00:00 2026"),
            ("wait", "-n", "0"),
            ("wait", "-n", "99"),
            ("wait", "--timeout", "-1"),
            ("wait", "--timeout", "1_0"),
            ("wait", "--timeout", " 1 "),
            ("wait", "--timeout", "nan"),
            ("wait", "extra"),
        ):
            res = self.tool(*bad_args)
            self.assertEqual(2, res.returncode, bad_args)

    def test_wait_label_matches_extended_label_via_label_given(self) -> None:
        # `run --label tests -- sleep 10` stores label as "tests · sleep" with label_given="tests"
        runner = self._spawn("run", "-n", "1", "--label", "tests", "--quiet", "--", "sleep", "10")
        self.wait_for(lambda: "tests" in self.status(), "extended-label run to start")
        entries = json.loads(self.tool("status", "--json").stdout)["entries"]
        self.assertEqual(1, len(entries))
        self.assertNotEqual("tests", entries[0]["label"])

        waiter = self._spawn("wait", "--label", "tests", "--json")
        waiter_loud = self._spawn("wait", "--label", "tests", stderr=subprocess.STDOUT)
        self.assertIn("slot: waiting: tests still in queue", self.output_line(waiter_loud))
        self.assertIsNone(waiter.poll(), "wait --label tests must match label_given on extended label")

        runner.terminate()
        runner.wait(timeout=10)
        out, err = waiter.communicate(timeout=10)
        self.assertEqual(0, waiter.returncode, err)
        parsed = json.loads(out)
        self.assertTrue(parsed["ready"])
        self.assertTrue(parsed["matched"])
        self.assertEqual(0, waiter_loud.wait(timeout=10))

    def test_wait_slots_uses_gated_admission_under_memory_pressure(self) -> None:
        # Hold 1 of 4 slots, and inject short memory pressure so gated admission returns 0 despite 3 free slots.
        holder = self.request("mem-holder", 1)
        self.started("mem-holder")
        mem_file = self.state / "memory_short"
        mem_file.write_text("0 4\n", encoding="utf-8")
        gated_env = {**self.env, "SLOTFATHER_MEMORY_FILE": str(mem_file)}
        res = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parents[1] / "slotfather"),
             "wait", "-n", "1", "--timeout", "0.15", "--json"],
            env=gated_env, capture_output=True, text=True, check=False,
        )
        self.release("mem-holder")
        self.finish(holder)
        self.assertEqual(sf_config.TIMED_OUT, res.returncode, res.stderr)
        parsed = json.loads(res.stdout)
        self.assertFalse(parsed["ready"])
        self.assertEqual(0, parsed["available"])
        self.assertEqual(1, parsed["held"])

    def test_session_register_run_honors_quiet(self) -> None:
        buf = io.StringIO()
        calls = 0

        def fake_claim(*_args: Any, **_kwargs: Any) -> tuple[Path, dict[str, Any] | None]:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise sf_config.ProcessTableError("busy")
            return self.state / "queue" / "fake.json", {"count": 1, "state": "held"}

        with patch.object(sf_leases, "claim_session_run", side_effect=fake_claim), \
                patch("sys.stderr", buf), \
                patch.dict(os.environ, {**self.env, "SLOTFATHER_POLL": "0.01", "SLOTFATHER_POLL_MAX": "0.02"}):
            sf_session.register_run(self.state, "perf", ["true"], None, quiet=True)
        self.assertEqual("", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
