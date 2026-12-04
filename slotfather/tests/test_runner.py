#!/usr/bin/env python3
"""Process-group execution, signal forwarding, and post-exit teardown (fathers#275)."""
from __future__ import annotations

from pathlib import Path as _Path
import sys as _path_sys

_path_sys.path.insert(0, str(_Path(__file__).resolve().parents[1] / "src"))
_path_sys.path.insert(0, str(_Path(__file__).resolve().parent))

import contextlib
import io
import json
import os
import pathlib
import pty
import select
import shlex
import signal
import subprocess
import sys
import threading
import time
from typing import Any
import unittest
from unittest import mock

from test_slotfather import TOOL, SlotCase

from slotfather import process as sf_process
from slotfather import runner as sf_runner

# Helper scripts run by child/grandchild processes in integration tests.
_WRITE_PID_ATOMIC = (
    "p = pathlib.Path({arg}); tmp = p.with_suffix(p.suffix + '.tmp'); "
    "tmp.write_text(f'{{os.getpid()}}\\n'); os.replace(tmp, p)\n"
)

WAIT_FOREVER = (
    "import os, pathlib, signal, sys\n"
    + _WRITE_PID_ATOMIC.format(arg="sys.argv[1]")
    + "while True:\n"
    "    signal.pause()\n"
)

IGNORE_TERM_FOREVER = (
    "import os, pathlib, signal, sys\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    + _WRITE_PID_ATOMIC.format(arg="sys.argv[1]")
    + "while True:\n"
    "    signal.pause()\n"
)

SPAWN_AND_WAIT = (
    "import os, pathlib, subprocess, sys\n"
    "child = subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]])\n"
    + _WRITE_PID_ATOMIC.format(arg="sys.argv[3]")
    + "child.wait()\n"
)

SPAWN_AND_EXIT = (
    "import pathlib, subprocess, sys, time\n"
    "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]])\n"
    "pid_file = pathlib.Path(sys.argv[2])\n"
    "deadline = time.monotonic() + 15\n"
    "while not pid_file.exists() and time.monotonic() < deadline:\n"
    "    time.sleep(0.02)\n"
)


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def lstart_at(epoch: float) -> str:
    return " ".join(time.strftime("%a %b %e %H:%M:%S %Y", time.localtime(epoch)).split())


class GroupStartsTests(unittest.TestCase):
    def test_group_starts_filters_pgid_uid_zombies_and_since(self) -> None:
        base = 1_800_000_000.0
        fresh = lstart_at(base + 1)
        old = lstart_at(base - 60)
        rows = [
            f"1 42 501 S {fresh}",
            f"42 42 501 S {fresh}",      # leader kept so stop_group detects PGID reuse
            f"100 42 501 S {fresh}",     # matching live member
            f"101 42 501 Z {fresh}",     # zombie excluded
            f"102 42 502 S {fresh}",     # other uid excluded
            f"103 99 501 S {fresh}",     # other pgid excluded
            f"104 42 501 S {old}",       # started before since - EPOCH_SLACK excluded
        ]
        with mock.patch.object(sf_process, "table", return_value=rows) as mocked:
            found = sf_process.group_starts(42, uid=501, since=base)
        self.assertEqual({42: fresh, 100: fresh}, found)
        mocked.assert_called_once()
        self.assertEqual(["-axo", sf_process.GROUP], mocked.call_args.args[0])
        self.assertTrue(mocked.call_args.kwargs.get("caller", True))

    def test_group_starts_rejects_ps_table_omitting_caller(self) -> None:
        fresh = lstart_at(1_800_000_001.0)
        fake_result = subprocess.CompletedProcess(["ps"], 0, stdout=f"100 42 501 S {fresh}\n", stderr="")
        with mock.patch.object(sf_process, "run", return_value=fake_result), self.assertRaises(sf_process.PsError):
            sf_process.group_starts(42, uid=501)

    def test_group_starts_keeps_zombie_cross_uid_and_old_leader_for_recycle_detection(self) -> None:
        base = 1_800_000_000.0
        fresh = lstart_at(base + 1)
        old = lstart_at(base - 60)
        for label, leader_row in [
            ("zombie", f"42 42 501 Z {fresh}"),
            ("other_uid", f"42 42 502 S {fresh}"),
            ("pre_since", f"42 42 501 S {old}"),
        ]:
            with self.subTest(case=label):
                rows = [leader_row, f"100 42 501 S {fresh}"]
                with mock.patch.object(sf_process, "table", return_value=rows):
                    found = sf_process.group_starts(42, uid=501, since=base)
                self.assertIn(42, found)
                self.assertIn(100, found)

    def test_group_starts_propagates_ps_error(self) -> None:
        with (
            mock.patch.object(sf_process, "table", side_effect=sf_process.PsError("ps failed", "ps failed")),
            self.assertRaises(sf_process.PsError),
        ):
            sf_process.group_starts(42)


class StopGroupTests(unittest.TestCase):
    def test_group_alive_handles_esrch_eperm_and_live(self) -> None:
        with mock.patch.object(os, "killpg", side_effect=ProcessLookupError):
            self.assertFalse(sf_runner._group_alive(42))  # pyright: ignore[reportPrivateUsage]
        with mock.patch.object(os, "killpg", side_effect=PermissionError):
            self.assertTrue(sf_runner._group_alive(42))  # pyright: ignore[reportPrivateUsage]
        with mock.patch.object(os, "killpg", return_value=None):
            self.assertTrue(sf_runner._group_alive(42))  # pyright: ignore[reportPrivateUsage]

    def test_fast_path_skips_ps_when_group_is_already_empty(self) -> None:
        members = mock.Mock()
        look = mock.Mock()
        kill = mock.Mock()
        sf_runner.stop_group(
            500, leader=500, since=1000.0, grace=0.5,
            members=members, look=look, kill=kill, group_alive=lambda _pgid: False,
        )
        members.assert_not_called()
        look.assert_not_called()
        kill.assert_not_called()

    def test_sigterm_responsive_member_stops_without_sigkill(self) -> None:
        start = "Thu Dec 4 00:00:01 2026"
        live = {501: (start, False)}
        sent: list[tuple[int, int]] = []
        clock = [0.0]

        def fake_kill(pid: int, sig: int) -> None:
            sent.append((pid, sig))
            if sig == signal.SIGTERM:
                live.pop(pid, None)

        def fake_pause(dt: float) -> None:
            clock[0] += dt

        sf_runner.stop_group(
            500, leader=500, since=1000.0, grace=1.0,
            now=lambda: clock[0],
            pause=fake_pause,
            members=lambda _pgid, _uid, _since: {501: start},
            look=lambda pids: {p: live[p] for p in pids if p in live},
            kill=fake_kill,
            group_alive=lambda _pgid: bool(live),
        )
        self.assertEqual([(501, signal.SIGTERM)], sent)

    def test_stubborn_member_and_child_forked_during_grace_are_sigkilled(self) -> None:
        start_a = "Thu Dec 4 00:00:01 2026"
        start_b = "Thu Dec 4 00:00:02 2026"
        live: dict[int, tuple[str, bool]] = {501: (start_a, False)}
        scans = 0
        sent: list[tuple[int, int]] = []
        clock = [0.0]

        def fake_members(_pgid: int, _uid: int | None, _since: float | None) -> dict[int, str]:
            nonlocal scans
            scans += 1
            if scans == 1:
                return {501: start_a}
            live[502] = (start_b, False)
            return {501: start_a, 502: start_b}

        def fake_kill(pid: int, sig: int) -> None:
            sent.append((pid, sig))
            if sig == signal.SIGKILL:
                live.pop(pid, None)

        def fake_pause(dt: float) -> None:
            clock[0] += dt

        sf_runner.stop_group(
            500, leader=500, since=1000.0, grace=0.1,
            now=lambda: clock[0],
            pause=fake_pause,
            members=fake_members,
            look=lambda pids: {p: live[p] for p in pids if p in live},
            kill=fake_kill,
            group_alive=lambda _pgid: bool(live),
        )
        self.assertEqual((501, signal.SIGTERM), sent[0])
        self.assertEqual((502, signal.SIGTERM), sent[1])
        self.assertEqual({(501, signal.SIGKILL), (502, signal.SIGKILL)}, set(sent[2:]))

    def test_child_forked_during_shutdown_gets_sigterm_and_grace_before_sigkill(self) -> None:
        start_a = "Thu Dec 4 00:00:01 2026"
        start_b = "Thu Dec 4 00:00:02 2026"
        live: dict[int, tuple[str, bool]] = {501: (start_a, False)}
        scans = 0
        sent: list[tuple[int, int, float]] = []
        clock = [0.0]

        def fake_members(_pgid: int, _uid: int | None, _since: float | None) -> dict[int, str]:
            nonlocal scans
            scans += 1
            if scans == 1:
                return {501: start_a}
            return {502: start_b}

        def fake_kill(pid: int, sig: int) -> None:
            sent.append((pid, sig, clock[0]))
            if pid == 501 and sig == signal.SIGTERM:
                live.pop(501, None)
                live[502] = (start_b, False)
            elif sig == signal.SIGKILL:
                live.pop(pid, None)

        def fake_pause(dt: float) -> None:
            clock[0] += dt

        sf_runner.stop_group(
            500, leader=500, since=1000.0, grace=2.0,
            now=lambda: clock[0],
            pause=fake_pause,
            members=fake_members,
            look=lambda pids: {p: live[p] for p in pids if p in live},
            kill=fake_kill,
            group_alive=lambda _pgid: bool(live),
        )
        self.assertEqual([(501, signal.SIGTERM), (502, signal.SIGTERM), (502, signal.SIGKILL)],
                         [(p, s) for p, s, _ in sent])
        self.assertGreaterEqual(sent[2][2], 2.0, "SIGKILL sent to forked child before grace elapsed")

    def test_transient_ps_error_during_grace_does_not_cause_premature_sigkill(self) -> None:
        start = "Thu Dec 4 00:00:01 2026"
        live: dict[int, tuple[str, bool]] = {501: (start, False)}
        look_calls = 0
        sent: list[tuple[int, int, float]] = []
        clock = [0.0]

        def flaky_look(pids: list[int]) -> dict[int, tuple[str, bool]]:
            nonlocal look_calls
            look_calls += 1
            if look_calls == 2:
                raise sf_process.PsError("ps timeout", "ps timeout")
            return {p: live[p] for p in pids if p in live}

        def fake_kill(pid: int, sig: int) -> None:
            sent.append((pid, sig, clock[0]))
            if sig == signal.SIGKILL:
                live.pop(pid, None)

        def fake_pause(dt: float) -> None:
            clock[0] += dt

        sf_runner.stop_group(
            500, leader=500, since=1000.0, grace=2.0,
            now=lambda: clock[0],
            pause=fake_pause,
            members=lambda _pgid, _uid, _since: {501: start},
            look=flaky_look,
            kill=fake_kill,
            group_alive=lambda _pgid: bool(live),
        )
        self.assertEqual([(501, signal.SIGTERM), (501, signal.SIGKILL)], [(p, s) for p, s, _ in sent])
        self.assertGreaterEqual(sent[1][2], 2.0, "transient PsError during grace cut off SIGTERM grace")

    def test_ps_error_before_sigkill_aborts_signal_delivery(self) -> None:
        start = "Thu Dec 4 00:00:01 2026"
        look_calls = 0
        sent: list[tuple[int, int]] = []
        clock = [0.0]

        def fail_on_kill_check(_pids: list[int]) -> dict[int, tuple[str, bool]]:
            nonlocal look_calls
            look_calls += 1
            if look_calls == 1:
                return {501: (start, False)}
            raise sf_process.PsError("ps unavailable", "ps unavailable")

        def fake_pause(dt: float) -> None:
            clock[0] += dt

        sf_runner.stop_group(
            500, leader=500, since=1000.0, grace=0.05,
            now=lambda: clock[0],
            pause=fake_pause,
            members=lambda _pgid, _uid, _since: {501: start},
            look=fail_on_kill_check,
            kill=lambda pid, sig: sent.append((pid, sig)),
            group_alive=lambda _pgid: True,
        )
        self.assertEqual([(501, signal.SIGTERM)], sent)

    def test_pgid_recycle_with_zombie_leader_aborts_cleanup(self) -> None:
        base = 1_800_000_000.0
        fresh = lstart_at(base + 1)
        rows = [f"42 42 501 Z {fresh}", f"100 42 501 S {fresh}", f"{os.getpid()} 1 501 S {fresh}"]
        sent: list[tuple[int, int]] = []
        with mock.patch.object(sf_process, "table", return_value=rows):
            sf_runner.stop_group(
                42, leader=42, since=base, grace=0.1,
                members=lambda pgid, _uid, since: sf_process.group_starts(pgid, uid=501, since=since),
                look=lambda pids: {p: (fresh, False) for p in pids},
                kill=lambda pid, sig: sent.append((pid, sig)),
                group_alive=lambda _pgid: True,
            )
        self.assertEqual([], sent)

    def test_pid_reuse_prevents_sigterm_and_sigkill(self) -> None:
        start_orig = "Thu Dec 4 00:00:01 2026"
        start_reused = "Thu Dec 4 00:00:09 2026"
        # First case: PID 501 reused before SIGTERM.
        sent: list[tuple[int, int]] = []
        sf_runner.stop_group(
            500, leader=500, since=1000.0, grace=0.1,
            members=lambda _pgid, _uid, _since: {501: start_orig},
            look=lambda _pids: {501: (start_reused, False)},
            kill=lambda pid, sig: sent.append((pid, sig)),
            group_alive=lambda _pgid: True,
        )
        self.assertEqual([], sent)

        # Second case: PID 501 reused after SIGTERM, before SIGKILL.
        clock = [0.0]
        look_calls = 0

        def look_then_reuse(pids: list[int]) -> dict[int, tuple[str, bool]]:
            nonlocal look_calls
            look_calls += 1
            if look_calls <= 2:
                return {501: (start_orig, False)}
            return {501: (start_reused, False)}

        def advance(dt: float) -> None:
            clock[0] += dt

        sf_runner.stop_group(
            500, leader=500, since=1000.0, grace=0.05,
            now=lambda: clock[0],
            pause=advance,
            members=lambda _pgid, _uid, _since: {501: start_orig},
            look=look_then_reuse,
            kill=lambda pid, sig: sent.append((pid, sig)),
            group_alive=lambda _pgid: True,
        )
        self.assertEqual([(501, signal.SIGTERM)], sent)

    def test_pgid_recycle_when_leader_reappears_aborts_cleanup(self) -> None:
        start = "Thu Dec 4 00:00:01 2026"
        sent: list[tuple[int, int]] = []
        sf_runner.stop_group(
            500, leader=500, since=1000.0, grace=0.1,
            members=lambda _pgid, _uid, _since: {500: start, 501: start},
            look=lambda pids: {p: (start, False) for p in pids},
            kill=lambda pid, sig: sent.append((pid, sig)),
            group_alive=lambda _pgid: True,
        )
        self.assertEqual([], sent)

    def test_ps_error_is_swallowed_and_never_raises(self) -> None:
        def failing_members(_pgid: int, _uid: int | None, _since: float | None) -> dict[int, str]:
            raise sf_process.PsError("ps unavailable", "ps unavailable")

        sent: list[tuple[int, int]] = []
        sf_runner.stop_group(
            500, leader=500, since=1000.0, grace=0.1,
            members=failing_members,
            look=lambda _pids: {},
            kill=lambda pid, sig: sent.append((pid, sig)),
            group_alive=lambda _pgid: True,
        )
        self.assertEqual([], sent)

    def test_never_signals_self_or_pid_1(self) -> None:
        start = "Thu Dec 4 00:00:01 2026"
        me = os.getpid()
        sent: list[tuple[int, int]] = []
        sf_runner.stop_group(
            500, leader=500, since=1000.0, grace=0.1,
            members=lambda _pgid, _uid, _since: {1: start, me: start},
            look=lambda pids: {p: (start, False) for p in pids},
            kill=lambda pid, sig: sent.append((pid, sig)),
            group_alive=lambda _pgid: True,
        )
        self.assertEqual([], sent)


class ExecuteSignalLifecycleTests(unittest.TestCase):
    def test_restores_signal_handlers_on_success_and_oserror(self) -> None:
        tracked = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        before = {sig: signal.getsignal(sig) for sig in tracked}
        code, usage = sf_runner.execute([sys.executable, "-c", "pass"], {})
        self.assertEqual((0, None), (code, usage))
        self.assertEqual(before, {sig: signal.getsignal(sig) for sig in tracked})

        with contextlib.redirect_stderr(io.StringIO()):
            code, usage = sf_runner.execute(["/nonexistent-slotfather-binary-275"], {})
        self.assertEqual((127, None), (code, usage))
        self.assertEqual(before, {sig: signal.getsignal(sig) for sig in tracked})

    def test_preserves_sig_ign_disposition_across_popen(self) -> None:
        for sig in (signal.SIGHUP, signal.SIGINT):
            with self.subTest(signal=sig.name):
                previous = signal.signal(sig, signal.SIG_IGN)
                try:
                    script = (
                        f"import signal, sys; "
                        f"sys.exit(0 if signal.getsignal(signal.{sig.name}) == signal.SIG_IGN else 2)"
                    )
                    code, _ = sf_runner.execute([sys.executable, "-c", script], {})
                    self.assertEqual(0, code, f"{sig.name} SIG_IGN was not inherited by child")
                    self.assertEqual(signal.SIG_IGN, signal.getsignal(sig))
                finally:
                    signal.signal(sig, previous)

    def test_execute_works_from_non_main_thread(self) -> None:
        result: list[tuple[int, dict[str, Any] | None]] = []

        def worker() -> None:
            result.append(sf_runner.execute([sys.executable, "-c", "raise SystemExit(7)"], {}))

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertEqual([(7, None)], result)

    def test_signal_arriving_during_popen_is_buffered_and_flushed_to_group(self) -> None:
        forwarded: list[tuple[int, int]] = []
        installed: dict[int, Any] = {}
        real_signal = signal.signal

        def record_signal(signum: int, handler: Any) -> Any:
            installed[signum] = handler
            return real_signal(signum, handler)

        fake_child = mock.Mock(pid=43210, returncode=0)

        def fake_popen(*_args: Any, **kwargs: Any) -> Any:
            self.assertTrue(kwargs.get("start_new_session"))
            # Simulate SIGTERM arriving before Popen returns.
            installed[signal.SIGTERM](signal.SIGTERM, None)
            return fake_child

        def fake_killpg(pgid: int, sig: int) -> None:
            forwarded.append((pgid, sig))
            if sig == signal.SIGHUP:
                raise PermissionError  # macOS zombie-group EPERM must be suppressed

        def fake_wait4(_pid: int, _opts: int) -> tuple[int, int, Any]:
            # Simulate SIGHUP hitting PermissionError while child is still alive.
            installed[signal.SIGHUP](signal.SIGHUP, None)
            return 43210, 0, None

        previous_hup = signal.signal(signal.SIGHUP, signal.SIG_DFL)
        self.addCleanup(signal.signal, signal.SIGHUP, previous_hup)
        with (mock.patch.object(signal, "signal", side_effect=record_signal),
              mock.patch.object(subprocess, "Popen", side_effect=fake_popen),
              mock.patch.object(os, "killpg", side_effect=fake_killpg),
              mock.patch.object(os, "wait4", side_effect=fake_wait4),
              mock.patch.object(sf_runner, "stop_group") as stop_mock):
            code, _ = sf_runner.execute(["true"], {})
        self.assertEqual(0, code)
        self.assertEqual([(43210, signal.SIGTERM), (43210, signal.SIGHUP)], forwarded)
        stop_mock.assert_called_once()


class RunnerProcessGroupIntegrationTests(SlotCase):
    def setUp(self) -> None:
        super().setUp()
        self._tracked_pids: dict[pathlib.Path, tuple[int, str | None]] = {}

    def held_slots(self) -> int:
        reply = json.loads(self.tool("status", "--json").stdout)
        return int(reply["held"])

    def track_pid(self, pid_file: pathlib.Path) -> int:
        pid = int(pid_file.read_text().strip())
        found = sf_process.starts([pid])
        start = found[pid][0] if pid in found and not found[pid][1] else None
        self._tracked_pids[pid_file] = (pid, start)
        return pid

    def cleanup_pid(self, pid_file: pathlib.Path) -> None:
        if pid_file in self._tracked_pids:
            pid, start = self._tracked_pids[pid_file]
            if start is None:
                return
            found = sf_process.starts([pid])
            if pid in found and found[pid][0] == start and not found[pid][1]:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, signal.SIGKILL)
            return
        if not pid_file.exists():
            return
        text = pid_file.read_text().strip()
        if text.isdigit():
            pid = int(text)
            cmds = sf_process.commands([pid])
            if pid in cmds and "signal.pause()" in cmds[pid]:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, signal.SIGKILL)

    def test_killing_outer_shell_leaves_no_grandchild_on_sigterm_and_sighup(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=sig.name):
                grandchild_file = self.tmp / f"grandchild-{sig.name}.pid"
                child_file = self.tmp / f"child-{sig.name}.pid"
                self.addCleanup(self.cleanup_pid, grandchild_file)
                self.addCleanup(self.cleanup_pid, child_file)

                inner_cmd = (
                    f"{shlex.quote(sys.executable)} -c {shlex.quote(SPAWN_AND_WAIT)} "
                    f"{shlex.quote(WAIT_FOREVER)} {shlex.quote(str(grandchild_file))} {shlex.quote(str(child_file))}"
                )
                outer_cmd = (
                    f"{shlex.quote(TOOL)} run -n 1 --label pg-{sig.name.lower()} -- "
                    f"sh -c {shlex.quote(inner_cmd)}"
                )
                # Reset SIGHUP/SIGTERM to SIG_DFL so the test does not inherit SIGHUP=SIG_IGN from a daemonized runner.
                reset_exec = (
                    "import os, signal, sys\n"
                    "signal.signal(signal.SIGHUP, signal.SIG_DFL)\n"
                    "signal.signal(signal.SIGTERM, signal.SIG_DFL)\n"
                    "os.execvp('sh', ['sh', '-c', sys.argv[1]])\n"
                )
                outer = subprocess.Popen(
                    [sys.executable, "-c", reset_exec, outer_cmd],
                    env={**self.env, "SLOTFATHER_GROUP_GRACE": "0.2"},
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    start_new_session=True,
                )
                self.processes.append(outer)
                self.wait_for(
                    lambda gf=grandchild_file, cf=child_file: gf.exists() and cf.exists(),
                    f"grandchild for {sig.name} to start",
                )
                grandchild_pid = self.track_pid(grandchild_file)
                self.track_pid(child_file)
                self.assertTrue(pid_alive(grandchild_pid))
                self.assertEqual(1, self.held_slots())

                # Signal the outer shell's process group (contains outer shell and slotfather, not the inner command).
                os.killpg(outer.pid, sig)
                outer.wait(timeout=15)
                self.wait_for(lambda pid=grandchild_pid: not pid_alive(pid), f"grandchild {grandchild_pid} to exit")
                self.wait_for(lambda: self.held_slots() == 0, "lease to be released")

    def test_nohup_sighup_ignored_survives_hangup(self) -> None:
        ready_file = self.tmp / "nohup-ready"
        release_file = self.tmp / "nohup-release"
        self.addCleanup(release_file.touch)
        child_script = (
            "import os, pathlib, signal, sys, time\n"
            "assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN, signal.getsignal(signal.SIGHUP)\n"
            "p = pathlib.Path(sys.argv[1]); tmp = p.with_suffix('.tmp'); tmp.write_text('ok\\n'); os.replace(tmp, p)\n"
            "deadline = time.monotonic() + 15\n"
            "while not pathlib.Path(sys.argv[2]).exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.02)\n"
        )
        launcher = (
            "import os, signal, sys\n"
            "signal.signal(signal.SIGHUP, signal.SIG_IGN)\n"
            "os.execve(sys.argv[1], sys.argv[1:], os.environ)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", launcher, TOOL, "run", "-n", "1", "--label", "nohup-test", "--",
             sys.executable, "-c", child_script, str(ready_file), str(release_file)],
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.processes.append(proc)
        self.wait_for(ready_file.exists, "nohup child to start with SIGHUP=SIG_IGN")
        os.kill(proc.pid, signal.SIGHUP)
        release_file.touch()
        output, _ = proc.communicate(timeout=15)
        self.assertEqual(0, proc.returncode, output)

    def test_normal_exit_cleans_up_sigterm_responsive_background_grandchild(self) -> None:
        grandchild_file = self.tmp / "bg-term.pid"
        self.addCleanup(self.cleanup_pid, grandchild_file)
        result = self.tool(
            "run", "-n", "1", "--label", "bg-term", "--",
            sys.executable, "-c", SPAWN_AND_EXIT, WAIT_FOREVER, str(grandchild_file),
            SLOTFATHER_GROUP_GRACE="0.5",
        )
        self.assertEqual(0, result.returncode, result.stderr)
        grandchild_pid = self.track_pid(grandchild_file)
        self.assertFalse(pid_alive(grandchild_pid), "background grandchild survived normal exit")
        self.assertEqual(0, self.held_slots())

    def test_normal_exit_sigkills_sigterm_ignoring_grandchild_and_holds_lease_until_gone(self) -> None:
        grandchild_file = self.tmp / "bg-stubborn.pid"
        self.addCleanup(self.cleanup_pid, grandchild_file)
        run_proc = subprocess.Popen(
            [TOOL, "run", "-n", "1", "--label", "bg-stubborn", "--",
             sys.executable, "-c", SPAWN_AND_EXIT, IGNORE_TERM_FOREVER, str(grandchild_file)],
            env={**self.env, "SLOTFATHER_GROUP_GRACE": "0.3"},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        self.processes.append(run_proc)
        self.wait_for(grandchild_file.exists, "stubborn grandchild to start")
        grandchild_pid = self.track_pid(grandchild_file)
        # Sample held_slots() before pid_alive() so grace expiry during status --json cannot flip the assertion.
        held = self.held_slots()
        if pid_alive(grandchild_pid):
            self.assertEqual(1, held)
        output, _ = run_proc.communicate(timeout=15)
        self.assertEqual(0, run_proc.returncode, output)
        self.assertFalse(pid_alive(grandchild_pid), "SIGTERM-ignoring grandchild survived SIGKILL teardown")
        self.assertEqual(0, self.held_slots())

    def test_interactive_ctrl_c_in_pty_stops_command_and_grandchild_and_releases_lease(self) -> None:
        grandchild_file = self.tmp / "pty-grandchild.pid"
        child_file = self.tmp / "pty-child.pid"
        self.addCleanup(self.cleanup_pid, grandchild_file)
        self.addCleanup(self.cleanup_pid, child_file)

        pid, fd = pty.fork()
        if pid == 0:
            try:
                env = {**self.env, "SLOTFATHER_GROUP_GRACE": "0.2"}
                os.execve(
                    sys.executable,
                    [sys.executable, TOOL, "run", "-n", "1", "--label", "pty-ctrlc", "--",
                     sys.executable, "-c", SPAWN_AND_WAIT, WAIT_FOREVER, str(grandchild_file), str(child_file)],
                    env,
                )
            finally:
                os._exit(127)
        status = None
        try:
            self.wait_for(
                lambda: grandchild_file.exists() and child_file.exists(), "PTY command and grandchild to start"
            )
            grandchild_pid = self.track_pid(grandchild_file)
            child_pid = self.track_pid(child_file)
            self.assertTrue(pid_alive(grandchild_pid))
            self.assertEqual(1, self.held_slots())

            # Send Ctrl-C (\x03) to the PTY master; the line discipline sends SIGINT to slotfather's foreground group.
            os.write(fd, b"\x03")

            deadline = time.monotonic() + 15
            while status is None and time.monotonic() < deadline:
                ready, _, _ = select.select([fd], [], [], 0.1)
                if ready:
                    with contextlib.suppress(OSError):
                        os.read(fd, 4096)
                done, found = os.waitpid(pid, os.WNOHANG)
                if done:
                    status = found
            if status is None:
                self.fail("slotfather run did not exit after Ctrl-C in PTY")
            assert status is not None
            exit_code = os.waitstatus_to_exitcode(status)
            self.assertEqual(130, exit_code)
            self.assertFalse(pid_alive(child_pid), "direct child survived Ctrl-C")
            self.assertFalse(pid_alive(grandchild_pid), "grandchild survived Ctrl-C")
            self.assertEqual(0, self.held_slots())
        finally:
            if status is None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, signal.SIGKILL)
                with contextlib.suppress(ChildProcessError):
                    os.waitpid(pid, 0)
            with contextlib.suppress(OSError):
                os.close(fd)

    def test_interactive_command_in_pty_keeps_tty_without_sigttin(self) -> None:
        script = (
            "import sys; "
            "print('tty=' + str(sys.stdin.isatty()), flush=True); "
            "line = sys.stdin.readline().strip(); "
            "print('read=' + line, flush=True)"
        )
        pid, fd = pty.fork()
        if pid == 0:
            try:
                os.execve(
                    sys.executable,
                    [sys.executable, TOOL, "run", "-n", "1", "--label", "pty-tty", "--",
                     sys.executable, "-c", script],
                    self.env,
                )
            finally:
                os._exit(127)
        output = b""
        status = None
        sent_input = False
        deadline = time.monotonic() + 15
        try:
            while status is None and time.monotonic() < deadline:
                ready, _, _ = select.select([fd], [], [], 0.1)
                if ready:
                    try:
                        chunk = os.read(fd, 4096)
                    except OSError:
                        chunk = b""
                    output += chunk
                if not sent_input and b"tty=True" in output:
                    os.write(fd, b"hello\n")
                    sent_input = True
                done, found = os.waitpid(pid, os.WNOHANG)
                if done:
                    status = found
            if status is None:
                self.fail("interactive PTY command hung (possible SIGTTIN/SIGTTOU)")
            with contextlib.suppress(OSError):
                while select.select([fd], [], [], 0.2)[0]:
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        break
                    output += chunk
        finally:
            if status is None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, signal.SIGKILL)
                with contextlib.suppress(ChildProcessError):
                    os.waitpid(pid, 0)
            with contextlib.suppress(OSError):
                os.close(fd)
        assert status is not None
        self.assertEqual(0, os.waitstatus_to_exitcode(status))
        decoded = output.decode(errors="replace")
        self.assertIn("tty=True", decoded)
        self.assertIn("read=hello", decoded)


if __name__ == "__main__":
    unittest.main()
