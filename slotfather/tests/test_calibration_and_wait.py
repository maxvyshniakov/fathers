#!/usr/bin/env python3
"""Calibrated built-in slot sizing, quiet/bounded wait progress, and `slotfather wait` (fathers#306)."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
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
from slotfather import leases as sf_leases
from slotfather import runtype as sf_runtype


class CalibrationUnitTests(unittest.TestCase):
    def test_calibrated_profile_matches_cpu_heavy_commands_and_lane_wrappers(self) -> None:
        self.assertEqual(("typecheck", 4.0), sf_runtype.calibrated_profile("app", "bun run typecheck"))
        self.assertEqual(("typecheck", 4.0), sf_runtype.calibrated_profile("app", "npx tsc --noEmit"))
        self.assertEqual(("typecheck", 4.0), sf_runtype.calibrated_profile("pin-654-typecheck", "true"))
        self.assertEqual(("test:storybook", 5.0), sf_runtype.calibrated_profile("app", "bun run test:storybook"))
        self.assertEqual(("test:storybook", 5.0), sf_runtype.calibrated_profile("app", "npx test-storybook"))
        self.assertEqual(("check:consumer", 4.0), sf_runtype.calibrated_profile("app", "bun run check:consumer"))
        self.assertEqual(("lane-check", 1.2), sf_runtype.calibrated_profile("lane-sk", "./tools/lane-check"))
        self.assertEqual(("lane-check", 1.2), sf_runtype.calibrated_profile("lane-sk-306", "python3 verify.py"))
        self.assertEqual(("lane-check", 1.2), sf_runtype.calibrated_profile("app", "lanefather check sf-306"))
        # CPU-heavy command takes precedence over a lane-* wrapper label.
        self.assertEqual(("typecheck", 4.0), sf_runtype.calibrated_profile("lane-sk", "bun run typecheck"))
        self.assertEqual(("test:storybook", 5.0), sf_runtype.calibrated_profile("lane-sk", "bun run test:storybook"))
        # Unmatched commands stay None so existing default behavior is untouched.
        self.assertIsNone(sf_runtype.calibrated_profile("lane-300", "true"))
        self.assertIsNone(sf_runtype.calibrated_profile("browser-1", "true"))
        self.assertIsNone(sf_runtype.calibrated_profile("app", "pytest tests/"))

    def test_config_quiet_and_progress_interval_parsing(self) -> None:
        for raw in ("1", "true", "YES", "on"):
            with patch.dict(os.environ, {"SLOTFATHER_QUIET": raw}, clear=False):
                self.assertTrue(sf_config.quiet(), raw)
        for raw in ("0", "false", "", "no"):
            with patch.dict(os.environ, {"SLOTFATHER_QUIET": raw}, clear=False):
                self.assertFalse(sf_config.quiet(), raw)
        with patch.dict(os.environ, {"SLOTFATHER_PROGRESS_INTERVAL": "0"}, clear=False):
            self.assertEqual(0.0, sf_config.progress_interval())
        with patch.dict(os.environ, {"SLOTFATHER_PROGRESS_INTERVAL": "30"}, clear=False):
            self.assertEqual(30.0, sf_config.progress_interval())
        with patch.dict(os.environ, {"SLOTFATHER_PROGRESS_INTERVAL": "-5"}, clear=False):
            self.assertEqual(0.0, sf_config.progress_interval())
        for bad in ("abc", "nan", "inf", ""):
            with patch.dict(os.environ, {"SLOTFATHER_PROGRESS_INTERVAL": bad}, clear=False):
                self.assertEqual(sf_config.PROGRESS_INTERVAL, sf_config.progress_interval(), bad)


class CalibrationAndWaitTests(SlotCase):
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
        slots_tc, err_tc = self.run_slots(
            cmd=["sh", "-c", 'printf %s "$SLOTFATHER_SLOTS" # bun run typecheck'],
        )
        self.assertEqual(3, slots_tc)
        self.assertIn("calibrated typecheck", err_tc)

        slots_sb, _ = self.run_slots(
            cmd=["sh", "-c", 'printf %s "$SLOTFATHER_SLOTS" # bun run test:storybook'],
        )
        self.assertEqual(4, slots_sb)

        slots_cc, _ = self.run_slots(
            cmd=["sh", "-c", 'printf %s "$SLOTFATHER_SLOTS" # bun run check:consumer'],
        )
        self.assertEqual(3, slots_cc)

        slots_lane, err_lane = self.run_slots("--label", "lane-sk")
        self.assertEqual(1, slots_lane)
        self.assertNotIn("calibrated", err_lane)

        # advise reports the calibrated weight without history
        adv = json.loads(self.tool("advise", "--", "bun", "run", "test:storybook").stdout)
        self.assertEqual((4, 5.0, "calibrated"), (adv["weight"]["slots"], adv["weight"]["cores"],
                                                  adv["weight"]["source"]))

        # Explicit -n is never overridden, and sharp divergence emits calibrated hint/warning
        explicit_tc, warn_tc = self.run_slots(
            "-n", "1", cmd=["sh", "-c", 'printf %s "$SLOTFATHER_SLOTS" # bun run typecheck'],
        )
        self.assertEqual(1, explicit_tc)
        self.assertIn("warning: typecheck typically uses ~4.0 cores", warn_tc)
        self.assertIn("-n 3, or --cores auto", warn_tc)

        explicit_lane, hint_lane = self.run_slots("-n", "4", "--label", "lane-sk")
        self.assertEqual(4, explicit_lane)
        self.assertIn("hint: lane-check typically uses ~1.2 cores", hint_lane)
        self.assertIn("-n 1", hint_lane)

        # Clamping on a smaller 4-core / 2-slot machine
        self.set_machine(4, 2)
        slots_sb_small, _ = self.run_slots(
            cmd=["sh", "-c", 'printf %s "$SLOTFATHER_SLOTS" # bun run test:storybook'],
        )
        self.assertEqual(2, slots_sb_small)

        # Clamping on a 1-slot machine
        self.set_machine(2, 1)
        slots_sb_one, _ = self.run_slots(
            cmd=["sh", "-c", 'printf %s "$SLOTFATHER_SLOTS" # bun run test:storybook'],
        )
        self.assertEqual(1, slots_sb_one)

    def test_measured_history_overrides_calibrated_profile_in_cores_auto_and_advise(self) -> None:
        self.set_machine(8, 6)
        # Without history: --cores auto uses calibrated profile (3 slots for typecheck)
        slots_cal, err_cal = self.run_slots(
            "--cores", "auto", "--label", "typecheck-1",
            cmd=["sh", "-c", 'printf %s "$SLOTFATHER_SLOTS" # bun run typecheck'],
        )
        self.assertEqual(3, slots_cal)
        self.assertIn("slot: --cores auto: calibrated 4.0 cores; asking 3 slot(s)", err_cal)

        # Add 6 measured runs of typecheck using 1.0 core (100 cpu / 100 wall) -> history overrides to 1 slot
        self.state.mkdir(parents=True, exist_ok=True)
        items = [line(f"typecheck-{n}", 1, 100.0, cores=8, capacity=6, cmd="bun run typecheck") for n in range(6)]
        (self.state / "history.jsonl").write_text("".join(json.dumps(i) + "\n" for i in items))
        slots_hist, err_hist = self.run_slots(
            "--cores", "auto", "--label", "typecheck-9",
            cmd=["sh", "-c", 'printf %s "$SLOTFATHER_SLOTS" # bun run typecheck'],
        )
        self.assertEqual(1, slots_hist)
        self.assertIn("used a median 1.0 cores over their last 6 runs; asking 1 slot(s)", err_hist)

    def test_run_quiet_flag_and_env_suppress_wait_progress_and_hints(self) -> None:
        self.set_machine(8, 6)
        # --quiet suppresses calibrated hint on explicit -n 4 for lane-sk
        slots, err = self.run_slots("--quiet", "-n", "4", "--label", "lane-sk")
        self.assertEqual(4, slots)
        self.assertEqual("", err.strip())

        # --quiet suppresses wait progress and granted lines while queued
        holder = self.request("holder", "all")
        self.started("holder")
        waiter = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve().parents[1] / "slotfather"),
             "run", "--quiet", "-n", "1", "--label", "quiet-waiter", "--", "true"],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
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
        waiter2 = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve().parents[1] / "slotfather"),
             "run", "-n", "1", "--label", "env-quiet-waiter", "--", "true"],
            env=quiet_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.wait_for(lambda: "waiting: 1 slot(s) env-quiet-waiter" in self.status(), "env quiet waiter to queue")
        self.release("holder2")
        self.finish(holder2)
        _, err2 = waiter2.communicate(timeout=10)
        self.assertEqual(0, waiter2.returncode, err2)
        self.assertEqual("", err2)

    def test_progress_interval_throttles_repeated_wait_reason_dumps(self) -> None:
        holder = self.request("holder", "all")
        self.started("holder")
        now = 100.0
        released = False

        def advance(seconds: float) -> None:
            nonlocal now, released
            now += max(1.0, seconds)
            if now >= 170.0 and not released:
                released = True
                self.release("holder")
                self.finish(holder)

        clock = SimpleNamespace(monotonic=lambda: now, time=time.time, strftime=time.strftime, gmtime=time.gmtime,
                                localtime=time.localtime, sleep=advance)
        buf = io.StringIO()

        real_grant = sf_leases.grant

        def fake_grant(directory: Path, table: Any) -> str | None:
            if released:
                return real_grant(directory, table)
            return f"reason-{int(now)}"

        env = {**self.env, "SLOTFATHER_POLL": "1", "SLOTFATHER_POLL_MAX": "20"}
        with patch.dict(os.environ, env, clear=True), \
                patch.object(sf_client, "time", clock), \
                patch.object(sf_leases, "grant", side_effect=fake_grant):
            lease = sf_client.acquire(1, "throttled", out=buf, progress_interval=60.0)
            lease.release()
        output = buf.getvalue()
        wait_lines = [ln for ln in output.splitlines() if ln.startswith("slot: throttled waits for")]
        # First reason prints at t=100; rapid changes at t=101, 102 are throttled; next print happens >= t=160.
        self.assertEqual(2, len(wait_lines), output)
        self.assertIn("slot: granted 1 slot(s) to throttled", output)

    def test_wait_command_blocks_for_slots_pid_label_drain_and_respects_timeout(self) -> None:
        # Empty queue returns immediately with JSON
        immediate = self.tool("wait", "--json")
        self.assertEqual(0, immediate.returncode, immediate.stderr)
        data = json.loads(immediate.stdout)
        self.assertEqual(1, data["v"])
        self.assertTrue(data["ready"])
        self.assertEqual(4, data["available"])

        # Hold all slots and verify wait --timeout exits 75
        holder = self.request("hold-all", "all")
        self.started("hold-all")
        timed_out = self.tool("wait", "-n", "1", "--timeout", "0.15", "--quiet")
        self.assertEqual(sf_config.TIMED_OUT, timed_out.returncode)

        # Start blocking waiters for slots, --pid, --label, and --drain
        status_json = json.loads(self.tool("status", "--json").stdout)
        holder_pid = status_json["entries"][0]["pid"]
        tool_path = str(Path(__file__).resolve().parents[1] / "slotfather")
        wait_slots = subprocess.Popen(
            [sys.executable, tool_path, "wait", "-n", "1", "--json"],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        wait_pid = subprocess.Popen(
            [sys.executable, tool_path, "wait", "--pid", str(holder_pid), "--json"],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        wait_label = subprocess.Popen(
            [sys.executable, tool_path, "wait", "--label", "hold-all", "--json"],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        wait_drain = subprocess.Popen(
            [sys.executable, tool_path, "wait", "--drain", "--json"],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        wait_loud = subprocess.Popen(
            [sys.executable, tool_path, "wait", "-n", "1"],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        self.assertIn("slot: waiting:", self.output_line(wait_loud))
        for proc in (wait_slots, wait_pid, wait_label, wait_drain, wait_loud):
            self.assertIsNone(proc.poll(), "waiter should block while holder runs")

        self.release("hold-all")
        self.finish(holder)

        for proc in (wait_slots, wait_pid, wait_label, wait_drain):
            out, err = proc.communicate(timeout=10)
            self.assertEqual(0, proc.returncode, err)
            self.assertEqual("", err, "--json wait should not spam stderr")
            parsed = json.loads(out)
            self.assertTrue(parsed["ready"])
            self.assertEqual(0, parsed["held"])
        loud_out, _ = wait_loud.communicate(timeout=10)
        self.assertEqual(0, wait_loud.returncode, loud_out)
        self.assertEqual("", loud_out.strip(), "wait should not emit heartbeat lines after its first notice")

        # Usage errors exit 2
        for bad_args in (
            ("wait", "--pid", "1", "--drain"),
            ("wait", "--pid", "abc"),
            ("wait", "-n", "0"),
            ("wait", "--timeout", "-1"),
            ("wait", "extra"),
        ):
            res = self.tool(*bad_args)
            self.assertEqual(2, res.returncode, bad_args)


if __name__ == "__main__":
    unittest.main()
