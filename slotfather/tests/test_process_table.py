#!/usr/bin/env python3
"""A process table that cannot be trusted reaps nothing (fathers#121): a ps that fails, times out, answers nothing
or leaves out its caller raises, every look that would reap skips its pass and says so in queue.log and the event
log, and the next good table reaps as before."""
from __future__ import annotations

from pathlib import Path as _Path
import sys as _path_sys

_path_sys.path.insert(0, str(_Path(__file__).resolve().parents[1] / "src"))

from collections.abc import Callable
import contextlib
import json
import os
import shutil
import signal
import subprocess
import tempfile
from typing import Any
import unittest
from unittest import mock

from test_slotfather import SlotCase

from slotfather import board as sf_board
from slotfather import config as sf_config
from slotfather import leases as sf_leases
from slotfather import platform as sf_platform
from slotfather import process as sf_process
from slotfather import query as sf_query
from slotfather import queue as sf_queue
from slotfather import sweep as sf_sweep

REAL_RUN: Callable[..., Any] = subprocess.run


def answer(code: int, stdout: str) -> Callable[..., Any]:
    def run(argv: Any, *args: Any, **kwargs: Any) -> Any:
        if argv and argv[0] == "ps":
            return subprocess.CompletedProcess(argv, code, stdout=stdout, stderr="ps: broken")
        return REAL_RUN(argv, *args, **kwargs)
    return run


def timeout(argv: Any, *args: Any, **kwargs: Any) -> Any:
    if argv and argv[0] == "ps":
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout") or 0)
    return REAL_RUN(argv, *args, **kwargs)


def dead_pid() -> int:
    child = subprocess.Popen(["true"])
    child.wait()
    return child.pid


FAILURES: dict[str, Callable[..., Any]] = {
    "a non-zero ps": answer(1, ""),
    "a ps that times out": timeout,
    "an empty table": answer(0, ""),
    "a table without the caller": answer(0, "    1     0 Ss   Fri Nov 13 10:00:00 2026\n"),
}


class ProcessTableTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = _Path(tempfile.mkdtemp(prefix="slotfather-ps-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        patcher = mock.patch.dict(os.environ, {"SLOTFATHER_DIR": str(self.dir), "SLOTFATHER_LEGACY_DIRS": "",
                                               "SLOTFATHER_CORES": "4"})
        patcher.start()
        self.addCleanup(patcher.stop)
        sf_queue._skipping.clear()  # pyright: ignore[reportPrivateUsage]
        self.addCleanup(sf_queue._skipping.clear)  # pyright: ignore[reportPrivateUsage]
        (self.dir / "queue").mkdir(parents=True)
        me = os.getpid()
        start = sf_process.processes()[me][1]
        self.live = self.dir / "queue" / f"{1:010d}-{me}.json"
        self.live.write_text(json.dumps({"pid": me, "start": start, "count": 1, "label": "live", "cmd": "x",
                                         "since": "2026-11-13T00:00:00Z", "state": "held"}))
        ghost = dead_pid()
        self.dead = self.dir / "queue" / f"{2:010d}-{ghost}.json"
        self.dead.write_text(json.dumps({"pid": ghost, "start": "Fri Nov 13 00:00:00 2026", "count": 1,
                                         "label": "ghost", "cmd": "x", "since": "2026-11-13T00:00:00Z",
                                         "state": "held"}))

    def kinds(self) -> list[str]:
        path = self.dir / "events.jsonl"
        return [json.loads(line)["kind"] for line in path.read_text().splitlines()] if path.exists() else []

    def test_processes_raises_for_each_failure(self) -> None:
        for name, run in FAILURES.items():
            with (
                self.subTest(name),
                mock.patch.object(sf_platform.subprocess, "run", side_effect=run),
                self.assertRaises(sf_config.ProcessTableError),
            ):
                sf_process.processes()

    def test_a_ps_that_hangs_is_given_up_after_the_timeout(self) -> None:
        bins = self.dir / "bin"
        bins.mkdir()
        done = self.dir / "ps-done"
        pid_file = self.dir / "ps.pid"
        pid_tmp = self.dir / "ps.pid.tmp"
        fake_ps = bins / "ps"

        def _kill_leaked_ps() -> None:
            if pid_file.exists():
                raw = pid_file.read_text(encoding="utf-8").strip()
                if raw.isdigit():
                    with contextlib.suppress(ProcessLookupError, OSError):
                        os.kill(int(raw), signal.SIGKILL)

        self.addCleanup(_kill_leaked_ps)
        fake_ps.write_text(
            f"#!{_path_sys.executable}\n"
            "import os, time\n"
            f"with open({str(pid_tmp)!r}, 'w', encoding='utf-8') as f:\n"
            "    f.write(str(os.getpid()))\n"
            f"os.replace({str(pid_tmp)!r}, {str(pid_file)!r})\n"
            "time.sleep(10)\n"
            f"with open({str(done)!r}, 'w', encoding='utf-8') as f:\n"
            "    f.write('done')\n",
            encoding="utf-8",
        )
        fake_ps.chmod(0o755)
        with (
            mock.patch.dict(os.environ, {"PATH": f"{bins}{os.pathsep}{os.environ.get('PATH', '')}"}),
            mock.patch.object(sf_config, "PS_TIMEOUT", 0.1),
            self.assertRaisesRegex(sf_config.ProcessTableError, r"timed out after 0\.1 seconds"),
        ):
            sf_process.processes()
        self.assertFalse(done.exists(), "ps was terminated on timeout before completing its sleep")
        if pid_file.exists():
            raw = pid_file.read_text(encoding="utf-8").strip()
            if raw.isdigit():
                check = subprocess.run(
                    ["ps", "-p", raw, "-o", "args="],
                    capture_output=True, text=True, check=False,
                )
                self.assertNotIn(str(fake_ps), check.stdout)

    def test_no_look_reaps_on_a_bad_table_and_the_next_good_table_reaps(self) -> None:
        read_only: dict[str, Callable[[], Any]] = {
            "snapshot": lambda: sf_query.snapshot(self.dir),
            "look": lambda: sf_query.look(self.dir),
            "status": lambda: sf_query.status_lines(self.dir),
            "status --json": lambda: sf_query.status_json(self.dir),
        }
        changing: dict[str, Callable[[], Any]] = {
            "sweep": lambda: sf_sweep.leases(self.dir),
            "grant": lambda: sf_leases.grant(self.dir, sf_queue.process_table(self.dir)),
        }
        for name, run in FAILURES.items():
            for look_name, look in {**read_only, **changing}.items():
                with self.subTest(failure=name, look=look_name), \
                        mock.patch.object(sf_platform.subprocess, "run", side_effect=run), \
                        mock.patch("slotfather.macos_process.basic_snapshot", side_effect=OSError("no libproc")):
                    with self.assertRaises(sf_config.SlotError):
                        look()
                    self.assertTrue(self.live.exists() and self.dead.exists(), "a bad table reaped a lease")
                    if look_name in read_only and name == next(iter(FAILURES)):
                        self.assertFalse((self.dir / "queue.log").exists(), "a read-only look logged")
        log = (self.dir / "queue.log").read_text().splitlines()
        self.assertEqual(1, sum(" skipped reaping: " in line for line in log), "one line per failure streak")
        self.assertEqual(["reap.skipped"], self.kinds())
        sf_query.snapshot(self.dir)  # a read-only look reaps, and says nothing of the streak
        self.assertTrue(self.live.exists())
        self.assertFalse(self.dead.exists(), "the next good table reaps the dead holder")
        self.assertEqual(["reap.skipped", "lease.reaped"], self.kinds())
        sf_queue.process_table(self.dir)
        sf_queue.process_table(self.dir)
        self.assertEqual(["reap.skipped", "lease.reaped", "reap.resumed"], self.kinds())
        self.assertTrue((self.dir / "queue.log").read_text().splitlines()[-1].endswith("reaping resumed: ps answers "
                                                                                      "again"))

    def test_the_skip_and_resume_events_validate(self) -> None:
        _path_sys.path.insert(0, str(_Path(__file__).resolve().parents[2] / "common"))
        import eventcheck
        with (
            mock.patch.object(sf_platform.subprocess, "run", side_effect=answer(0, "")),
            self.assertRaises(sf_config.SlotError),
        ):
            sf_queue.process_table(self.dir)
        sf_queue.process_table(self.dir)
        self.assertEqual(["reap.skipped", "reap.resumed"], self.kinds())
        self.assertEqual([], eventcheck.validate_file(str(self.dir / "events.jsonl"), strict=True))


class BoardSampleTests(unittest.TestCase):
    def test_process_usage_has_a_timeout_and_refuses_a_table_without_its_caller(self) -> None:
        for name, run in {"a ps that times out": timeout,
                          "a table without the caller": answer(0, "    1     0  0.0  1000 launchd\n"),
                          "an empty table": answer(0, "")}.items():
            with (
                self.subTest(name),
                mock.patch.object(sf_process.subprocess, "run", side_effect=run),
                self.assertRaises(OSError),
            ):
                sf_board.process_usage()
        own, _ = sf_board.process_usage()
        self.assertIn(os.getpid(), own)


FAKE_PS = """#!/bin/sh
if [ -e "$PS_BROKEN" ]; then echo broken >> "$PS_CALLS"; echo "ps: broken" >&2; exit 1; fi
exec /bin/ps "$@"
"""


class WaiterTests(SlotCase):
    def test_a_waiter_and_its_holder_outlive_a_broken_ps(self) -> None:
        """While ps fails the holder keeps its lease and the waiter keeps waiting; once ps works again the queue
        moves on as before."""
        bins = self.tmp / "bin"
        bins.mkdir()
        (bins / "ps").write_text(FAKE_PS)
        (bins / "ps").chmod(0o755)
        broken = self.tmp / "ps-broken"
        calls = self.tmp / "ps-calls"
        calls.touch()
        self.env.update(PATH=f"{bins}{os.pathsep}{self.env.get('PATH', '')}", PS_BROKEN=str(broken),
                        PS_CALLS=str(calls))
        holder = self.request("holder", 4)
        self.started("holder")
        waiter = self.request("waiter", 4)
        self.wait_for(lambda: "waiting: 4 slot(s) waiter" in self.status(), "the waiter to queue")
        broken.touch()
        self.wait_for(lambda: len(calls.read_text().splitlines()) >= 5, "several looks on a broken ps")
        self.assertIsNone(holder.poll())
        self.assertIsNone(waiter.poll(), waiter.stdout.read() if waiter.poll() is not None and waiter.stdout else "")
        self.assertEqual(2, len(list((self.state / "queue").glob("*.json"))), "a broken ps reaped a lease")
        broken.unlink()
        self.release("holder")
        self.started("waiter")
        self.release("waiter")
        for process in (holder, waiter):
            self.finish(process)
        log = (self.state / "queue.log").read_text()
        self.assertNotIn("reaped ", log)
        self.assertEqual(1, log.count("skipped reaping: "), log)  # the waiter's streak, said once
        self.assertEqual(1, log.count("reaping resumed"), log)


if __name__ == "__main__":
    unittest.main()
