"""Unit tests for `spawnfather.procs.working_dirs_or_none` PID scoping and fail-closed invariants (fathers#288)."""
from __future__ import annotations

import os
import subprocess
import unittest
from unittest import mock

from fathers_common import proc as common_proc
from spawnfather import procs


class WorkingDirsScopingTests(unittest.TestCase):
    def test_pids_scoping_always_includes_current_pid_and_never_returns_false_none(self) -> None:
        captured: list[list[str]] = []

        def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            captured.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout=f"p{os.getpid()}\nn/tmp\n", stderr="")

        with mock.patch.object(common_proc, "run", side_effect=fake_run):
            result = procs.working_dirs_or_none(os.getuid(), pids=[])

        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual({os.getpid(): "/tmp"}, result)
        self.assertEqual(1, len(captured))
        self.assertIn("-p", captured[0])
        self.assertEqual(str(os.getpid()), captured[0][captured[0].index("-p") + 1])

    def test_pids_scoping_returns_none_when_lsof_errors_or_outputs_nothing(self) -> None:
        with mock.patch.object(common_proc, "run", side_effect=procs.ProcError("lsof missing")):
            self.assertIsNone(procs.working_dirs_or_none(os.getuid(), pids=[12345]))

        empty = subprocess.CompletedProcess(["lsof"], 1, stdout="", stderr="")
        with mock.patch.object(common_proc, "run", return_value=empty):
            self.assertIsNone(procs.working_dirs_or_none(os.getuid(), pids=[12345]))

    def test_since_epoch_env_filters_table_to_recent_user_pids(self) -> None:
        uid = os.getuid()
        table = procs.Table({
            100: procs.Proc(pid=100, ppid=1, pgid=100, uid=uid, tty="??", start="Wed Jan  1 00:00:00 2020", cmd="old"),
            200: procs.Proc(pid=200, ppid=1, pgid=200, uid=uid, tty="??", start="Mon Dec  7 00:00:00 2026",
                            cmd="recent"),
            300: procs.Proc(pid=300, ppid=1, pgid=300, uid=uid + 1, tty="??", start="Mon Dec  7 00:00:00 2026",
                            cmd="other-user"),
        })
        captured: list[list[str]] = []

        def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            captured.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout=f"p200\nn/work\np{os.getpid()}\nn/here\n", stderr="")

        with mock.patch.dict(os.environ, {"SPAWNFATHER_TEST_SINCE_EPOCH": "1767225600"}), \
                mock.patch.object(procs.Table, "read", return_value=table), \
                mock.patch.object(common_proc, "run", side_effect=fake_run):
            result = procs.working_dirs_or_none(uid)

        self.assertEqual({100: "/", 200: "/work", os.getpid(): "/here"}, result)
        self.assertEqual(1, len(captured))
        pid_arg = captured[0][captured[0].index("-p") + 1]
        pid_set = {int(item) for item in pid_arg.split(",")}
        self.assertEqual({200, os.getpid()}, pid_set)

    def test_unscoped_production_call_uses_user_wide_working_dirs(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != "SPAWNFATHER_TEST_SINCE_EPOCH"}
        listed = common_proc.Cwds({42: common_proc.Cwd("/x", None)}, set(), [], True)
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(common_proc, "working_dirs", return_value=listed) as wd_mock:
            result = procs.working_dirs_or_none(os.getuid())
        self.assertEqual({42: "/x"}, result)
        wd_mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
