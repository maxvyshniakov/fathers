"""Which processes a reap may signal, and how it signals them: identity first, a reused pid never."""
from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
from typing import Any
import unittest

from support import ROOT, Case, as_entry, proc, table

from spawnfather import procs, reap
from spawnfather.entry import Entry

A = "Thu Nov 12 10:00:00 2026"
B = "Thu Nov 12 11:30:00 2026"


def entry(pid: int | None = 100, start: str = A, cmd: str = "node server.js", group: bool = True,
          known: list[list[Any]] | None = None) -> Entry:
    return as_entry({"id": "jtest", "state": "running", "pid": pid, "pgid": pid, "start": start, "seen": cmd,
                     "group": group, "known": known or [], "argv": cmd.split(), "expires": 0, "keep": "owner",
                     "owner": {}})


def no_signal(pid: int, sig: int) -> None:
    raise AssertionError(f"signalled {pid} with {sig}")


class MembersTests(unittest.TestCase):
    def test_a_verified_leader_brings_its_group_and_descendants(self):
        found, how = reap.members(entry(), table(
            proc(100, cmd="node server.js"), proc(101, ppid=100, pgid=100), proc(102, ppid=1, pgid=100),
            proc(103, ppid=101, pgid=103, cmd="chrome --headless"), proc(200, cmd="unrelated")))
        self.assertEqual("leader", how)
        self.assertEqual([100, 101, 102, 103], [p.pid for p in found])

    def test_a_reused_pid_is_never_a_member(self):
        found, how = reap.members(entry(), table(proc(100, start=B, cmd="node server.js"), proc(101, ppid=100)))
        self.assertEqual("pid reused", how)
        self.assertEqual([], found)

    def test_a_changed_command_needs_force(self):
        reused = table(proc(100, cmd="/usr/bin/python3 other.py"))
        self.assertEqual(([], "command changed"), reap.members(entry(), reused))
        self.assertEqual([100], [p.pid for p in reap.members(entry(), reused, force=True)[0]])

    def test_a_renamed_process_of_the_same_program_still_matches(self):
        found, how = reap.members(entry(cmd="node server.js --port 1"), table(proc(100, cmd="node vite worker")))
        self.assertEqual(("leader", [100]), (how, [p.pid for p in found]))

    def test_without_its_leader_only_known_members_count_not_the_group_id(self):
        # pid 100 is gone; 102 was seen as a member, 104 joined a group that reused the id later.
        known = [[102, A]]
        found, how = reap.members(entry(known=known), table(
            proc(102, pgid=100), proc(105, ppid=102, pgid=100), proc(104, pgid=100, start=B)))
        self.assertEqual("known", how)
        self.assertEqual([102, 105], [p.pid for p in found])

    def test_a_known_member_whose_pid_was_reused_is_not_a_member(self):
        found, how = reap.members(entry(known=[[102, A]]), table(proc(102, pgid=100, start=B)))
        self.assertEqual(([], "gone"), (found, how))

    def test_other_users_and_spawnfather_itself_are_never_members(self):
        me = os.getpid()
        found, _ = reap.members(entry(), table(proc(100, cmd="node server.js"), proc(101, ppid=100, uid=0),
                                                proc(me, ppid=1, pgid=100, cmd="python3")))
        self.assertEqual([100], [p.pid for p in found])

    def test_a_leader_that_does_not_lead_a_group_brings_only_its_tree(self):
        adopted = entry(pid=100, group=False)
        adopted["pgid"] = 50
        found, _ = reap.members(adopted, table(proc(50, cmd="zsh"), proc(100, ppid=50, pgid=50, cmd="node server.js"),
                                               proc(101, ppid=100, pgid=50), proc(102, ppid=50, pgid=50)))
        self.assertEqual([100, 101], [p.pid for p in found])


class StopTests(unittest.TestCase):
    def test_term_then_kill_only_to_unchanged_identities(self):
        alive = {100: A, 101: A, 102: A}
        sent: list[tuple[int, int]] = []

        def kill(pid: int, sig: int) -> None:
            sent.append((pid, sig))
            if sig == signal.SIGTERM and pid == 100:
                alive.pop(100)
            if sig == signal.SIGTERM and pid == 102:
                alive[102] = B  # it exited and its pid was taken by another process meanwhile
            if sig == signal.SIGKILL:
                alive.pop(pid, None)

        clock = iter(range(1000))
        result = reap.stop([proc(100), proc(101), proc(102)], grace=3, kill=kill,
                           look=lambda pids: {p: (alive[p], "sleep 300") for p in pids if p in alive},
                           now=lambda: next(clock), pause=lambda _s: None)
        self.assertEqual("killed", result["result"])
        self.assertIn((101, signal.SIGKILL), sent)
        self.assertNotIn((102, signal.SIGKILL), sent)

    def test_nothing_alive_is_gone(self):
        result = reap.stop([proc(100)], 1.0, look=lambda pids: {}, kill=no_signal)
        self.assertEqual("gone", result["result"])


class ReapEntryTests(Case):
    def test_a_reused_pid_leaves_the_process_alone_and_the_entry_gone(self):
        child = self.spawn("sleep", "600")
        live = procs.Table.read()
        mine = live.get(child.pid)
        assert mine is not None
        record = entry(pid=child.pid, start=B, cmd=mine.cmd)
        self.store.save(record)
        result = reap.reap(self.store, "jtest", "test", grace=1)
        self.assertEqual(("gone", "pid reused"), (result["result"], result["how"]))
        self.assertTrue(self.runs(child.pid))
        self.assertEqual("reaped", self.state_of("jtest"))

    def test_a_dry_run_signals_nothing(self):
        child = self.spawn("sleep", "600", start_new_session=True)
        mine = procs.Table.read().get(child.pid)
        assert mine is not None
        self.store.save(entry(pid=child.pid, start=mine.start, cmd=mine.cmd))
        result = reap.reap(self.store, "jtest", "test", dry_run=True)
        self.assertEqual(("would-stop", [child.pid]), (result["result"], result["pids"]))
        self.assertTrue(self.runs(child.pid))
        self.assertEqual("running", self.state_of("jtest"))


if __name__ == "__main__":
    unittest.main()


class ReviewFixTests(Case):
    """The independent review's findings, each pinned by a test."""

    def test_terminals_agent_sessions_and_what_runs_below_them_are_never_members(self):
        found, _ = reap.members(entry(), table(
            proc(100, cmd="node server.js"), proc(101, ppid=100, pgid=100, cmd="tmux new-session"),
            proc(102, ppid=101, pgid=102, tty="ttys004", cmd="-zsh"),
            proc(103, ppid=102, pgid=103, cmd="/Users/x/.local/share/claude/versions/2.1.322"),
            proc(104, ppid=100, pgid=100, cmd="/opt/bin/codex exec"), proc(105, ppid=104, pgid=100),
            proc(106, ppid=100, pgid=100, cmd="chrome --headless")))
        self.assertEqual([100, 101, 106], [p.pid for p in found])

    def test_an_unreadable_process_table_fails_the_stop_and_keeps_the_entry(self):
        def look(_pids: list[int]) -> dict[int, tuple[str, str]]:
            raise procs.ProcError("ps did not answer")
        result = reap.stop([proc(100)], 1.0, look=look, kill=no_signal)
        self.assertEqual("failed", result["result"])
        child = self.spawn("sleep", "600", start_new_session=True)
        mine = procs.Table.read().get(child.pid)
        assert mine is not None
        self.store.save(entry(pid=child.pid, start=mine.start, cmd=mine.cmd))
        outcome = reap.reap(self.store, "jtest", "test", stopper=lambda targets, grace: reap.stop(targets, grace,
                                                                                              look=look))
        self.assertEqual("failed", outcome["result"])
        self.assertEqual("running", self.state_of("jtest"))
        self.assertTrue(self.runs(child.pid))

    def test_a_starting_entry_is_skipped_not_marked_reaped(self):
        record = entry(pid=None)
        record["state"] = "starting"
        self.store.save(record)
        self.assertEqual("skipped", reap.reap(self.store, "jtest", "session-end")["result"])
        self.assertEqual("starting", self.state_of("jtest"))

    def test_a_child_whose_entry_stopped_starting_is_stopped_not_revived(self):
        from spawnfather import launch
        record = entry(pid=None)
        record["state"] = "reaped"
        self.store.save(record)
        child = self.spawn("sleep", "600", start_new_session=True)
        self.assertIsNone(launch.record_child(self.store, "jtest", child, os.getpid()))
        self.assertIsNotNone(child.poll())
        self.assertEqual("reaped", self.state_of("jtest"))

    def test_identities_do_not_depend_on_the_callers_time_zone(self):
        child = self.spawn("sleep", "600")
        first = procs.identities([child.pid])
        os.environ["TZ"] = "Asia/Tokyo"
        self.addCleanup(os.environ.pop, "TZ", None)
        self.assertEqual(first, procs.identities([child.pid]))
        self.assertEqual(first[child.pid], (procs.Table.read().get(child.pid) or proc(0)).start)

    def test_unowned_reports_skip_live_sessions_and_trees_holding_terminals(self):
        from spawnfather import sweep
        root = "/scratch/"
        t = table(proc(500, cmd="/Users/x/.local/share/claude/versions/2.1.322"),
                  proc(510, ppid=500, cmd="node mcp-server.js"),
                  proc(520, ppid=1, cmd="tmux new -d"), proc(521, ppid=520, pgid=521, tty="ttys009", cmd="-zsh"),
                  proc(530, ppid=1, cmd="firefox -marionette -profile /scratch/s/profile"))
        cwds = {510: "/scratch/s", 520: "/scratch/s"}
        items = sweep.unowned(t, cwds, set(), [root], sweep.agent_sessions(t))
        self.assertEqual([530], [i["pid"] for i in items])
        self.assertEqual("/scratch/", items[0]["root"])


class ChangedLeaderTests(Case):
    """fathers#134: a leader refused for its command is not found again through `known`, which always holds it."""

    def test_a_changed_leader_is_not_signalled_through_known_but_its_children_are(self):
        known = [[100, A], [101, A]]  # what record_child, adopt and refresh write: the leader comes first
        found, how = reap.members(entry(known=known), table(
            proc(100, cmd="/usr/bin/python3 other.py"), proc(101, ppid=100, pgid=100, cmd="node worker.js"),
            proc(102, ppid=101, pgid=100, cmd="esbuild --service"), proc(103, ppid=100, pgid=100)))
        self.assertEqual("known", how)
        self.assertEqual([101, 102], [p.pid for p in found], "the reused leader and its own new child stay")

    def test_a_reused_leader_is_not_signalled_through_known(self):
        found, how = reap.members(entry(known=[[100, A], [101, A]]), table(
            proc(100, start=B, cmd="node server.js"), proc(101, ppid=1, pgid=100)))
        self.assertEqual(("known", [101]), (how, [p.pid for p in found]))

    def test_force_takes_the_changed_leader_with_its_group(self):
        found, how = reap.members(entry(known=[[100, A]]), table(
            proc(100, cmd="/usr/bin/python3 other.py"), proc(103, ppid=100, pgid=100)), force=True)
        self.assertEqual(("leader", [100, 103]), (how, [p.pid for p in found]))

    def test_a_real_changed_leader_survives_a_reap_and_force_stops_it(self):
        child = self.spawn("sleep", "600", start_new_session=True)
        mine = procs.Table.read().get(child.pid)
        assert mine is not None
        self.store.save(entry(pid=child.pid, start=mine.start, cmd="node server.js", known=[[child.pid, mine.start]]))
        result = reap.reap(self.store, "jtest", "test", grace=0.2)
        self.assertEqual(("gone", []), (result["result"], result["pids"]))
        self.assertTrue(self.runs(child.pid))
        self.store.update("jtest", lambda e: e.update(state="running", end=None))
        forced = reap.reap(self.store, "jtest", "test", grace=0.2, force=True)
        self.assertEqual(("stopped", [child.pid], "leader"), (forced["result"], forced["pids"], forced["how"]))
        child.wait(5)


class CommandFactorTests(Case):
    """fathers#135: a start time has one-second granularity, so the command is the second factor after it."""

    def test_a_known_member_whose_command_changed_is_not_a_member_unless_forced(self):
        record = entry(pid=100, known=[[102, A], [103, A]])
        record["known_seen"] = [[102, A, "node worker.js"], [103, A, "esbuild --service"]]
        reused = table(proc(102, pgid=100, cmd="node worker.js --inspect"), proc(103, pgid=100, cmd="/bin/zsh -l"))
        found, how = reap.members(record, reused)
        self.assertEqual(("known", [102]), (how, [p.pid for p in found]))
        self.assertEqual([102, 103], [p.pid for p in reap.members(record, reused, force=True)[0]])

    def test_an_entry_without_known_seen_keeps_pid_and_start_only(self):
        found, how = reap.members(entry(known=[[102, A]]), table(proc(102, pgid=100, cmd="anything at all")))
        self.assertEqual(("known", [102]), (how, [p.pid for p in found]))

    def test_a_leader_matches_the_command_its_supervisor_last_recorded(self):
        record = entry(cmd="/usr/bin/python3 -m http.server", known=[[100, A]])
        record["known_seen"] = [[100, A, "/Library/Frameworks/Python.app/Contents/MacOS/Python -m http.server"]]
        found, how = reap.members(record, table(
            proc(100, cmd="/Library/Frameworks/Python.app/Contents/MacOS/Python -m http.server")))
        self.assertEqual(("leader", [100]), (how, [p.pid for p in found]))

    def test_stop_signals_no_pid_whose_command_changed_since_it_was_read(self):
        sent: list[tuple[int, int]] = []
        result = reap.stop([proc(100, cmd="node server.js"), proc(101, cmd="node worker.js")], grace=0,
                           look=lambda pids: {100: (A, "/bin/zsh"), 101: (A, "node worker.js --x")},
                           kill=lambda pid, sig: sent.append((pid, sig)), now=iter(range(100)).__next__,
                           pause=lambda _s: None)
        self.assertEqual([(101, signal.SIGTERM), (101, signal.SIGKILL)], sent)
        self.assertEqual("failed", result["result"])

    def test_identities_with_their_commands(self):
        child = self.spawn("sleep", "600")
        here = procs.identities([child.pid], command=True)
        self.assertEqual((procs.identities([child.pid])[child.pid], "sleep 600"), here[child.pid])

    def test_the_supervisor_records_the_command_its_own_child_shows_now(self):
        from spawnfather import launch
        child = self.spawn("sleep", "600", start_new_session=True)
        record = entry(pid=None)
        record["state"] = "starting"
        self.store.save(record)
        self.assertIsNotNone(launch.record_child(self.store, "jtest", child, os.getpid()))
        shim = "/usr/bin/python3 shim.py"  # what a launcher showed before it exec'd the real program
        self.store.update("jtest", lambda e: e.update(seen=shim, known_seen=[[child.pid, e["start"], shim]]))
        self.assertEqual([], reap.members(as_entry(self.loaded("jtest")), procs.Table.read())[0])
        from test_supervisor import Quiet
        launch.Supervisor(self.store, "jtest", child, quiet=True, catcher=Quiet()).refresh(None)
        now = self.loaded("jtest")
        self.assertEqual([[child.pid, now["start"], "sleep 600"]], now["known_seen"])
        found, how = reap.members(as_entry(now), procs.Table.read())
        self.assertEqual(([child.pid], "leader"), ([p.pid for p in found], how))

    def test_reap_pid_force_refuses_a_listed_pid_whose_command_changed(self):
        import json
        child = self.spawn("sleep", "600", start_new_session=True)
        mine = procs.Table.read().get(child.pid)
        assert mine is not None
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "unowned.json").write_text(json.dumps(
            {"items": [{"pid": child.pid, "start": mine.start, "cmd": "node server.js"}]}))
        result = self.cli("reap", "--pid", str(child.pid), "--force", "--grace", "0.2")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("command changed", result.stderr)
        self.assertTrue(self.runs(child.pid))


class LifecycleHandoffRaceTests(Case):
    """fathers#189: a handoff that completes after selection and before begin_reap skips the lifecycle reap."""

    def make_process(self, entry_id: str = "jtest") -> Entry:
        record = entry(pid=100, known=[[100, A]])
        record.update({"id": entry_id, "owner": {"kind": "claude", "session": "s1", "agent": "a1"}, "keep": "owner"})
        self.store.save(record)
        return record

    def make_resource(self, entry_id: str = "jres") -> Entry:
        record: Entry = as_entry({"v": 1, "id": entry_id, "state": "running", "mode": "resource", "group": False,
                                  "keep": "owner", "owner": {"kind": "claude", "session": "s1", "agent": "a1"},
                                  "resource": {"kind": "command", "id": "x", "alive": ["true"], "stop": ["false"]},
                                  "argv": [], "cwd": "/", "created": 1.0, "ttl": 3600.0, "expires": 3601.0,
                                  "pid": None, "pgid": None, "start": None, "seen": None, "known": [], "handed": []})
        self.store.save(record)
        return record

    def test_a_handoff_before_the_mark_skips_process_reap_for_both_lifecycle_events(self):
        from spawnfather import entry as entry_module
        for lifecycle, agent in ((reap.Lifecycle.SUBAGENT_STOP, "a1"), (reap.Lifecycle.SESSION_END, None)):
            with self.subTest(lifecycle=lifecycle.value):
                self.make_process()
                selected, _ = reap.select(self.store, [], "s1", agent, None, lifecycle=lifecycle)
                self.assertEqual(["jtest"], [e["id"] for e in selected])
                stopped: list[Any] = []

                def hand_before_mark() -> procs.Table:
                    self.assertIsNotNone(entry_module.handed(self.store, "jtest", {"kind": "claude", "session": "s2"}))
                    return table(proc(100, cmd="node server.js"))

                def stopper(targets: list[procs.Proc], _grace: float,
                            calls: list[Any] = stopped) -> dict[str, Any]:
                    calls.append(targets)
                    return {"result": "stopped"}

                result = reap.reap(self.store, "jtest", lifecycle.value, reader=hand_before_mark,
                                   stopper=stopper, lifecycle=lifecycle, owner="s1", agent=agent)
                self.assertEqual(("skipped", "owner changed", []),
                                 (result["result"], result["reason"], stopped))
                loaded = self.loaded("jtest")
                self.assertEqual(("running", "s2"), (loaded["state"], loaded["owner"]["session"]))

    def test_a_handoff_before_the_mark_skips_resource_reap_for_both_lifecycle_events(self):
        from unittest import mock

        from spawnfather import entry as entry_module
        from spawnfather import resources
        real = entry_module.begin_reap

        def hand_then_mark(store: Any, entry_id: str, reason: str, *args: Any, **kwargs: Any) -> Any:
            self.assertIsNotNone(entry_module.handed(store, entry_id, {"kind": "claude", "session": "s2"}))
            return real(store, entry_id, reason, *args, **kwargs)

        for lifecycle, agent in ((reap.Lifecycle.SUBAGENT_STOP, "a1"), (reap.Lifecycle.SESSION_END, None)):
            with self.subTest(lifecycle=lifecycle.value):
                self.make_resource()
                selected, _ = reap.select(self.store, [], "s1", agent, None, lifecycle=lifecycle)
                self.assertEqual(["jres"], [e["id"] for e in selected])
                with mock.patch.object(entry_module, "begin_reap", side_effect=hand_then_mark), \
                        mock.patch.object(resources, "stop", side_effect=AssertionError("resource stop ran")):
                    result = reap.reap(self.store, "jres", lifecycle.value, lifecycle=lifecycle,
                                       owner="s1", agent=agent)
                self.assertEqual(("skipped", "owner changed"), (result["result"], result["reason"]))
                loaded = self.loaded("jres")
                self.assertEqual(("running", "s2"), (loaded["state"], loaded["owner"]["session"]))

    def test_a_matching_owner_still_reaps_and_a_mark_before_handoff_refuses_the_handoff(self):
        from spawnfather import entry as entry_module
        for lifecycle, agent in ((reap.Lifecycle.SUBAGENT_STOP, "a1"), (reap.Lifecycle.SESSION_END, None)):
            with self.subTest(lifecycle=lifecycle.value):
                self.make_process()
                handed_while_reaping: list[Any] = []

                def stopper(targets: list[procs.Proc], _grace: float,
                            calls: list[Any] = handed_while_reaping) -> dict[str, Any]:
                    calls.append(entry_module.handed(self.store, "jtest", {"kind": "claude", "session": "s2"}))
                    return {"result": "stopped", "signalled": [p.pid for p in targets], "left": []}

                result = reap.reap(self.store, "jtest", lifecycle.value,
                                   table=table(proc(100, cmd="node server.js")), stopper=stopper,
                                   lifecycle=lifecycle, owner="s1", agent=agent)
                self.assertEqual(("stopped", [100], [None]),
                                 (result["result"], result["pids"], handed_while_reaping))
                self.assertEqual("reaped", self.state_of("jtest"))

    def test_a_matching_resource_owner_still_reaps_and_a_mark_before_handoff_refuses_the_handoff(self):
        from unittest import mock

        from spawnfather import entry as entry_module
        from spawnfather import resources
        for lifecycle, agent in ((reap.Lifecycle.SUBAGENT_STOP, "a1"), (reap.Lifecycle.SESSION_END, None)):
            with self.subTest(lifecycle=lifecycle.value):
                self.make_resource()
                handed_while_reaping: list[Any] = []

                def stop(_resource: Any, _grace: float, _alive: Any,
                         calls: list[Any] = handed_while_reaping) -> dict[str, Any]:
                    calls.append(entry_module.handed(self.store, "jres", {"kind": "claude", "session": "s2"}))
                    return {"result": "stopped", "steps": []}

                with mock.patch.object(resources, "stop", side_effect=stop):
                    result = reap.reap(self.store, "jres", lifecycle.value, lifecycle=lifecycle,
                                       owner="s1", agent=agent)
                self.assertEqual(("stopped", [None]), (result["result"], handed_while_reaping))
                loaded = self.loaded("jres")
                self.assertEqual(("reaped", "s1"), (loaded["state"], loaded["owner"]["session"]))

    def test_an_extra_guard_keeps_the_lifecycle_owner_check(self):
        from spawnfather import entry as entry_module
        for lifecycle, agent in ((reap.Lifecycle.SUBAGENT_STOP, "a1"), (reap.Lifecycle.SESSION_END, None)):
            with self.subTest(lifecycle=lifecycle.value):
                self.make_process()  # expires 0: due, so `allowed` alone would still hold after the handoff
                stopped: list[Any] = []
                reads: list[int] = []

                def hand_before_mark(calls: list[int] = reads) -> procs.Table:
                    if not calls:  # the first read, between selection and the mark
                        self.assertIsNotNone(entry_module.handed(self.store, "jtest",
                                                                 {"kind": "claude", "session": "s2"}))
                    calls.append(1)
                    return table(proc(100, cmd="node server.js"))

                def stopper(targets: list[procs.Proc], _grace: float,
                            calls: list[Any] = stopped) -> dict[str, Any]:
                    calls.append(targets)
                    return {"result": "stopped"}

                result = reap.reap(self.store, "jtest", lifecycle.value, reader=hand_before_mark, stopper=stopper,
                                   lifecycle=lifecycle, owner="s1", agent=agent, allowed=entry_module.due)
                self.assertEqual(("skipped", "owner changed", []), (result["result"], result["reason"], stopped))
                loaded = self.loaded("jtest")
                self.assertEqual(("running", "s2"), (loaded["state"], loaded["owner"]["session"]))

    def test_cli_lifecycle_reap_paused_at_barrier_skips_after_real_store_handoff(self):
        child = self.spawn("sleep", "600", start_new_session=True)
        claude = self.fake_claude("s1")
        other = self.fake_claude("s2")
        env = self.claude_env("s1", claude)
        mine = procs.Table.read().get(child.pid)
        assert mine is not None
        record = entry(pid=child.pid, start=mine.start, cmd=mine.cmd, known=[[child.pid, mine.start]])
        record.update({"owner": {"kind": "claude", "session": "s1", "agent": "a1", "pid": claude.pid}, "keep": "owner"})
        self.store.save(record)
        selected = self.tmp / "selected"
        handed = self.tmp / "handed"
        script = (f"import os, sys, time; sys.path.insert(0, {str(ROOT)!r})\n"
                  "from spawnfather import cli, reap\n"
                  "real = reap.select\n"
                  "def paused(*args, **kwargs):\n"
                  "    found = real(*args, **kwargs)\n"
                  f"    open({str(selected)!r}, 'w').close()\n"
                  "    deadline = time.monotonic() + 20\n"
                  f"    while not os.path.exists({str(handed)!r}) and time.monotonic() < deadline:\n"
                  "        time.sleep(0.01)\n"
                  "    return found\n"
                  "reap.select = paused\n"
                  "sys.exit(cli.main(['reap', '--owner', 's1', '--agent', 'a1', '--lifecycle', 'SubagentStop', "
                  "'--reason', 'subagent-stop', '--via', 'hook', '--json']))\n")
        reaper = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, env=env)
        self.children.append(reaper)
        self.wait_for(selected.exists, what="reap selection")
        hand = self.cli("hand", "jtest", "--to", "s2", env=env)
        self.assertEqual(0, hand.returncode, hand.stderr)
        handed.touch()
        out, err = reaper.communicate(timeout=30)
        self.assertEqual(0, reaper.returncode, err)
        self.assertEqual([{"how": "leader", "id": "jtest", "pids": [], "reason": "owner changed",
                           "result": "skipped"}], json.loads(out)["results"])
        self.assertTrue(self.runs(child.pid))
        self.assertEqual(("running", "s2", other.pid),
                         (self.state_of("jtest"), self.loaded("jtest")["owner"]["session"],
                          self.loaded("jtest")["owner"]["pid"]))


class SelectorGuardTests(unittest.TestCase):
    def make(self, *, session: str = "s1", agent: str | None = None, lane: str | None = None,
             keep: str = "owner", expires: float = 100.0, auto: str | None = None) -> Entry:
        owner: dict[str, Any] = {"kind": "claude", "session": session}
        if agent is not None:
            owner["agent"] = agent
        if lane is not None:
            owner["lane"] = lane
        record: dict[str, Any] = {"id": "jguard", "state": "running", "owner": owner, "keep": keep,
                                  "expires": expires}
        if auto is not None:
            record["auto"] = auto
        return as_entry(record)

    def test_selector_guard_checks_owner_lane_expiry_and_extra_left_to_right(self):
        self.assertIsNone(reap.selector_guard())

        owner_only = reap.selector_guard(owner="s1")
        assert owner_only is not None
        self.assertIsNone(owner_only(self.make(session="s1")))
        self.assertEqual("owner changed", owner_only(self.make(session="s2")))

        subagent = reap.selector_guard(owner="s1", agent="a1", lifecycle=reap.Lifecycle.SUBAGENT_STOP)
        assert subagent is not None
        self.assertIsNone(subagent(self.make(session="s1", agent="a1")))
        self.assertEqual("owner changed", subagent(self.make(session="s1", agent="a1", keep="session")))
        self.assertEqual("owner changed", subagent(self.make(session="s1", agent="a1", auto="background")))

        lane_only = reap.selector_guard(lane="lane-a")
        assert lane_only is not None
        self.assertIsNone(lane_only(self.make(lane="lane-a")))
        self.assertEqual("owner changed", lane_only(self.make(lane="lane-b")))
        self.assertEqual("owner changed", lane_only(self.make(lane=None)))

        clock = [50.0]
        owner_and_due = reap.selector_guard(owner="s1", expired=True, now=lambda: clock[0],
                                            allowed=lambda _e: "custom refusal")
        assert owner_and_due is not None
        self.assertEqual("owner changed", owner_and_due(self.make(session="s2", expires=100.0)))
        self.assertEqual("not expired", owner_and_due(self.make(session="s1", expires=100.0)))
        clock[0] = 100.0
        self.assertEqual("custom refusal", owner_and_due(self.make(session="s1", expires=100.0)))

        lane_and_due = reap.selector_guard(lane="lane-a", expired=True, now=50.0)
        assert lane_and_due is not None
        self.assertEqual("owner changed", lane_and_due(self.make(lane="lane-b", expires=100.0)))
        self.assertEqual("not expired", lane_and_due(self.make(lane="lane-a", expires=100.0)))
        self.assertIsNone(lane_and_due(self.make(lane="lane-a", expires=50.0)))


class FailureStreakTests(Case):
    def test_a_retry_in_a_failure_streak_records_last_error_but_writes_no_event(self):
        child = self.spawn("sleep", "600", start_new_session=True)
        mine = procs.Table.read().get(child.pid)
        assert mine is not None
        self.store.save(entry(pid=child.pid, start=mine.start, cmd=mine.cmd))
        def failing(targets: list[procs.Proc], grace: float) -> dict[str, Any]:
            return {"result": "failed", "signalled": [], "left": [t.pid for t in targets], "error": "ps did not answer"}

        first = reap.reap(self.store, "jtest", "ttl expired", stopper=failing)
        again = reap.reap(self.store, "jtest", "ttl expired", stopper=failing, report_failure=False)
        self.assertEqual(("failed", "failed"), (first["result"], again["result"]))
        lines = (self.state / "events.jsonl").read_text().splitlines()
        self.assertEqual(1, len(lines), "only the first failure of the streak is an event")
        self.assertEqual("running", self.state_of("jtest"))
        self.assertIn("left", self.loaded("jtest")["last_error"])

    def test_resource_reap_honors_report_failure_parity(self):
        from unittest import mock

        from spawnfather import resources
        self.store.save(as_entry({
            "v": 1, "id": "jres", "state": "running", "mode": "resource", "group": False,
            "keep": "owner", "owner": {"kind": "claude", "session": "s1"},
            "resource": {"kind": "command", "id": "x", "alive": ["true"], "stop": ["false"]},
            "argv": [], "cwd": "/", "created": 1.0, "ttl": 60.0, "expires": 50.0,
            "pid": None, "pgid": None, "start": None, "seen": None, "known": [], "handed": []}))
        failing: dict[str, Any] = {"result": "failed", "steps": [], "error": "stop refused"}
        with mock.patch.object(resources, "stop", return_value=failing):
            first = reap.reap(self.store, "jres", "ttl expired", table=table(proc(os.getpid())))
            again = reap.reap(self.store, "jres", "ttl expired", table=table(proc(os.getpid())),
                              report_failure=False)
        self.assertEqual(("failed", "failed"), (first["result"], again["result"]))
        events = [json.loads(line) for line in (self.state / "events.jsonl").read_text().splitlines()]
        self.assertEqual(["resource.stop_failed"], [e["kind"] for e in events],
                         "report_failure=False suppresses resource.stop_failed just like entry.reap_failed")
        recorded = self.loaded("jres")
        self.assertEqual(("running", "stop refused"), (recorded["state"], recorded["last_error"]["error"]))

    def test_an_unreadable_first_table_records_last_error_and_starts_the_streak_with_an_event(self):
        self.store.save(entry(pid=4242, known=[[4242, A]]))

        def unreadable():
            raise procs.ProcError("ps did not answer")
        first = reap.reap(self.store, "jtest", "ttl expired", reader=unreadable)
        again = reap.reap(self.store, "jtest", "ttl expired", reader=unreadable, report_failure=False)
        self.assertEqual(("failed", "failed"), (first["result"], again["result"]))
        events = [json.loads(line) for line in (self.state / "events.jsonl").read_text().splitlines()]
        self.assertEqual(["entry.reap_failed"], [e["kind"] for e in events])
        self.assertEqual("ps did not answer", events[0]["details"]["error"])
        recorded = self.loaded("jtest")
        self.assertEqual(("running", "ps did not answer"), (recorded["state"], recorded["last_error"]["error"]))


class ForcedUnownedBypassTests(Case):
    """fathers#210: `reap --pid PID --force` goes straight to `reap_unowned` and never reaps a live owned entry."""

    def list_unowned(self, pid: int) -> None:
        mine = procs.Table.read().get(pid)
        assert mine is not None
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "unowned.json").write_text(json.dumps(
            {"v": 1, "items": [{"pid": pid, "start": mine.start, "cmd": mine.cmd}]}))

    def test_reap_pid_force_refuses_when_a_running_entry_adopted_the_listed_pid(self):
        child = self.spawn("sleep", "600", start_new_session=True)
        self.runs_600(child)
        self.list_unowned(child.pid)
        self.assertEqual(0, self.cli("adopt", str(child.pid), "--ttl", "1h").returncode)
        (owned,) = self.store.entries()
        for extra in ((), ("--dry-run",)):
            forced = self.cli("reap", "--pid", str(child.pid), "--force", *extra)
            self.assertEqual(3, forced.returncode, forced.stderr)
            self.assertEqual("", forced.stdout)
            self.assertEqual(f"spawnfather: refusing pid {child.pid}: an entry owns it now (reap that entry)\n",
                             forced.stderr)
            self.assertEqual("running", self.state_of(owned["id"]))
            self.assertTrue(self.runs(child.pid))
        by_entry = self.cli("reap", "--pid", str(child.pid), "--grace", "1")
        self.assertEqual(0, by_entry.returncode, by_entry.stderr)
        self.assertEqual("reaped", self.state_of(owned["id"]))
        self.assertIsNotNone(child.wait(10))

    def test_reap_pid_force_refuses_a_child_spawned_under_a_running_entry(self):
        owned = self.own_detached(self.env, "--ttl", "1h", argv=("sh", "-c", "sleep 600 & wait"))
        sub = self.runs_600(type("P", (), {"pid": owned["pid"]})(), below=True)  # type: ignore[arg-type]
        self.list_unowned(sub)
        forced = self.cli("reap", "--pid", str(sub), "--force")
        self.assertEqual(3, forced.returncode, forced.stderr)
        self.assertEqual(f"spawnfather: refusing pid {sub}: an entry owns it now (reap that entry)\n", forced.stderr)
        self.assertEqual("running", self.state_of(owned["id"]))
        self.assertTrue(self.runs(sub) and self.runs(owned["pid"]))
        self.assertEqual(0, self.cli("reap", "--id", owned["id"], "--grace", "1").returncode)


class OwnedDescendantRefusalTests(Case):
    """fathers#326: `reap --pid PID --force` refuses when an unowned parent's tree holds an active entry."""

    def setUp(self) -> None:
        super().setUp()
        self._tracked_children: list[tuple[int, str]] = []

    def wait_descendant_600(self, parent_pid: int, *, exclude: frozenset[int] = frozenset()) -> int:
        """Wait for a non-shell `... 600` descendant below `parent_pid` (mirroring `Case.runs_600(..., below=True)`)
        and track its `(pid, start)` so `cleanup()` reaps it even if the parent shell already exited."""
        found: list[procs.Proc] = []

        def ready() -> bool:
            here = procs.Table.read()
            found[:] = [
                p for p in here.descendants(parent_pid)
                if p.pid not in exclude and p.cmd.endswith(" 600") and p.program not in ("sh", "bash", "dash", "zsh")
            ]
            return bool(found)

        def seen() -> str:
            try:
                here = procs.Table.read()
            except procs.ProcError as error:
                return f"ps: {error}"
            rows = [here.get(parent_pid), *here.descendants(parent_pid)]
            return "\n".join(
                f"  pid {p.pid} ppid {p.ppid} tty {p.tty or '-'}: {p.cmd}" for p in rows if p is not None
            ) or f"  pid {parent_pid}: not in ps"

        self.wait_for(ready, what=f"follow-up sleep 600 below pid {parent_pid}", seen=seen)
        child = found[0]
        self._tracked_children.append((child.pid, child.start))
        return child.pid

    def spawn_detached_wrapper(self, script: str, *script_args: str, cwd: str,
                               env: dict[str, str]) -> tuple[int, str]:
        """Double-fork a real unowned wrapper shell (`ppid == 1`, its own session/group) and clean it up on exit."""
        self.use_real_procs()
        pid_file = self.tmp / f"wrapper-{len(self.children)}.pid"
        launcher_code = (
            "import os, subprocess, sys\n"
            "from pathlib import Path\n"
            "child = subprocess.Popen(sys.argv[2:], cwd=os.environ['WRAPPER_CWD'], start_new_session=True,\n"
            "                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "Path(sys.argv[1]).write_text(str(child.pid), encoding='utf-8')\n"
        )
        py_path = os.pathsep.join([str(ROOT), str(ROOT.parent / "common")])
        existing_py_path = env.get("PYTHONPATH")
        launcher_env = {
            **env,
            "WRAPPER_CWD": cwd,
            "PYTHONPATH": f"{py_path}{os.pathsep}{existing_py_path}" if existing_py_path else py_path,
        }
        done = subprocess.run(
            [sys.executable, "-c", launcher_code, str(pid_file), "sh", "-c", script, "sh", *script_args],
            env=launcher_env, capture_output=True, text=True, timeout=15, check=True,
        )
        self.assertEqual("", done.stderr)
        wrapper_pid = int(pid_file.read_text(encoding="utf-8").strip())
        self.fake_cwds[wrapper_pid] = os.path.realpath(cwd)
        wrapper_start = procs.identities([wrapper_pid]).get(wrapper_pid)
        self.assertIsNotNone(wrapper_start)
        assert isinstance(wrapper_start, str)

        def cleanup() -> None:
            for item in self.store.entries():
                sup = item.get("supervisor") or {}
                for candidate_pid, candidate_start in (
                    (item.get("pid"), item.get("start")),
                    (sup.get("pid"), sup.get("start")),
                ):
                    if (
                        isinstance(candidate_pid, int)
                        and not isinstance(candidate_pid, bool)
                        and isinstance(candidate_start, str)
                        and procs.identities([candidate_pid]).get(candidate_pid) == procs.norm(candidate_start)
                    ):
                        with contextlib.suppress(OSError):
                            os.kill(candidate_pid, signal.SIGKILL)
            for child_pid, child_start in self._tracked_children:
                if procs.identities([child_pid]).get(child_pid) == procs.norm(child_start):
                    with contextlib.suppress(OSError):
                        os.kill(child_pid, signal.SIGKILL)
            with contextlib.suppress(OSError):
                os.killpg(wrapper_pid, signal.SIGKILL)
            if procs.identities([wrapper_pid]).get(wrapper_pid) == wrapper_start:
                with contextlib.suppress(OSError):
                    os.kill(wrapper_pid, signal.SIGKILL)

        self.addCleanup(cleanup)
        return wrapper_pid, wrapper_start

    def test_real_unowned_wrapper_above_attached_owned_entry_is_refused_until_entry_is_reaped(self) -> None:
        claude = self.fake_claude("s-wrap")
        env = self.claude_env("s-wrap", claude)
        wt = self.tmp / "repo" / ".claude" / "worktrees" / "w-326"
        wt.mkdir(parents=True)

        wrapper_pid, _ = self.spawn_detached_wrapper(
            '"$1" -m spawnfather own --quiet --ttl 1h -- sleep 600; sleep 600 & wait',
            sys.executable,
            cwd=str(wt),
            env=env,
        )
        self.wait_for(lambda: len(self.store.entries()) == 1 and self.store.entries()[0].get("state") == "running",
                      what="the wrapper's owned entry to start")
        (owned,) = self.store.entries()
        entry_id = owned["id"]
        leader_pid = owned["pid"]
        sup_pid = (owned.get("supervisor") or {}).get("pid")
        assert isinstance(leader_pid, int) and isinstance(sup_pid, int)

        swept = self.cli("sweep", "--json", env=self.env)
        self.assertEqual(0, swept.returncode, swept.stderr)
        unowned_pids = [item["pid"] for item in json.loads(swept.stdout)["unowned"]]
        self.assertIn(wrapper_pid, unowned_pids, "the launchd-adopted wrapper shell is listed as unowned")

        expected = f"spawnfather: refusing pid {wrapper_pid}: its tree holds entry {entry_id} (reap that entry)\n"
        for extra in ((), ("--dry-run",)):
            forced = self.cli("reap", "--pid", str(wrapper_pid), "--force", "--grace", "1", *extra)
            self.assertEqual(3, forced.returncode, forced.stdout + forced.stderr)
            self.assertEqual("", forced.stdout)
            self.assertEqual(expected, forced.stderr)
            self.assertEqual("running", self.state_of(entry_id))
            self.assertTrue(self.runs(wrapper_pid) and self.runs(sup_pid) and self.runs(leader_pid))

        # Once the held entry itself is reaped, wait for the wrapper's follow-up `sleep 600` child to appear
        # before force-reaping the wrapper so both the shell and its follow-up child are reaped without race.
        reap_entry = self.cli("reap", "--id", entry_id, "--grace", "2")
        self.assertEqual(0, reap_entry.returncode, reap_entry.stderr)
        self.assertEqual("reaped", self.state_of(entry_id))
        self.wait_for(lambda: not self.runs(leader_pid) and not self.runs(sup_pid),
                      what="the reaped entry and its supervisor to exit")
        followup_pid = self.wait_descendant_600(wrapper_pid, exclude=frozenset({leader_pid}))
        self.assertTrue(self.runs(wrapper_pid) and self.runs(followup_pid))

        forced_after = self.cli("reap", "--pid", str(wrapper_pid), "--force", "--grace", "2", "--json")
        self.assertEqual(0, forced_after.returncode, forced_after.stderr)
        (row,) = json.loads(forced_after.stdout)["results"]
        self.assertEqual("stopped", row["result"])
        self.assertEqual({wrapper_pid, followup_pid}, set(row["pids"]))
        self.wait_for(
            lambda: not self.runs(wrapper_pid) and not self.runs(followup_pid),
            what="the unowned wrapper and its follow-up sleep 600 child to exit",
        )

    def test_macos_and_linux_parsed_tables_refuse_parent_with_single_multiple_reaping_or_supervisor_entries(
        self,
    ) -> None:
        from collections.abc import Callable

        from spawnfather.errors import Refused

        def set_supervisor(sup: dict[str, Any]) -> Callable[[Entry], None]:
            return lambda e: e.update(supervisor=sup)

        uid = os.getuid()
        me = os.getpid()
        for platform_name, tty_none, init_cmd in (
            ("macos", "??", "/sbin/launchd"),
            ("linux", "?", "/sbin/init"),
        ):
            with self.subTest(platform=platform_name):
                raw_ps = (
                    f"    1     0     1     0  0.0 {tty_none:<8} {A} {init_cmd}\n"
                    f"{me:5d}     1 {me:5d} {uid:5d}  0.0 {tty_none:<8} {A} python3\n"
                    f"  500     1   500 {uid:5d}  0.0 {tty_none:<8} {A} sh -c wrapper\n"
                    f"  501   500   500 {uid:5d}  0.0 {tty_none:<8} {A} python3 -m spawnfather supervise j0000a1\n"
                    f"  502   501   502 {uid:5d}  0.0 {tty_none:<8} {A} node server.js\n"
                    f"  503   500   503 {uid:5d}  0.0 {tty_none:<8} {A} node worker.js\n"
                    f"  600     1   502 {uid:5d}  0.0 {tty_none:<8} {A} node daemon.js\n"
                )
                here = procs.Table(procs.parse(raw_ps))
                self.state.mkdir(parents=True, exist_ok=True)
                (self.state / "unowned.json").write_text(
                    json.dumps({"v": 1, "items": [
                        {"pid": 500, "start": A, "cmd": "sh -c wrapper"},
                        {"pid": 501, "start": A, "cmd": "python3 -m spawnfather supervise j0000a1"},
                    ]}),
                    encoding="utf-8",
                )
                for old in self.store.entries():
                    (self.store.root / "entries" / f"{old['id']}.json").unlink(missing_ok=True)

                first = entry(pid=502, start=A, cmd="node server.js", known=[[502, A]])
                first["id"] = "j0000a1"
                first["supervisor"] = {"pid": 501, "start": A}
                self.store.save(first)

                with self.assertRaises(Refused) as one_err:
                    reap.reap_unowned(self.store, 500, here, True, "reap", dry_run=True)
                self.assertEqual(3, one_err.exception.code)
                self.assertEqual(
                    "refusing pid 500: its tree holds entry j0000a1 (reap that entry)",
                    str(one_err.exception),
                )

                # Direct force-reap of the live supervisor itself is also refused as owned.
                with self.assertRaises(Refused) as sup_err:
                    reap.reap_unowned(self.store, 501, here, True, "reap", dry_run=True)
                self.assertEqual(
                    "refusing pid 501: an entry owns it now (reap that entry)",
                    str(sup_err.exception),
                )

                # Multiple held entries (one `reaping`, one `running`) are both named in sorted order.
                self.store.update("j0000a1", lambda e: e.update(state="reaping"))
                second = entry(pid=503, start=A, cmd="node worker.js", known=[[503, A]])
                second["id"] = "j0000a2"
                self.store.save(second)
                with self.assertRaises(Refused) as two_err:
                    reap.reap_unowned(self.store, 500, here, True, "reap", dry_run=True)
                self.assertEqual(
                    "refusing pid 500: its tree holds entries j0000a1, j0000a2 (reap those entries)",
                    str(two_err.exception),
                )

                # Leader 502 exited leaving reparented daemon 600 (ppid=1) in `known`, while supervisor 501 still
                # runs under wrapper 500: wrapper 500 is still refused because its tree holds 501's entry.
                self.store.update("j0000a2", lambda e: e.update(state="reaped"))
                self.store.update(
                    "j0000a1",
                    lambda e: e.update(state="running", known=[[600, A]], known_seen=[[600, A, "node daemon.js"]]),
                )
                without_leader = procs.Table({k: v for k, v in here.procs.items() if k != 502})
                with self.assertRaises(Refused) as sup_tree_err:
                    reap.reap_unowned(self.store, 500, without_leader, True, "reap", dry_run=True)
                self.assertEqual(
                    "refusing pid 500: its tree holds entry j0000a1 (reap that entry)",
                    str(sup_tree_err.exception),
                )

                # While j0000a1 stays `running` (via reparented daemon 600 at ppid=1), a mismatched supervisor start
                # time or malformed JSON supervisor identity (`bool` pid, non-string start) is not treated as alive.
                bad_supervisors: tuple[dict[str, Any], ...] = (
                    {"pid": 501, "start": B},
                    {"pid": True, "start": A},
                    {"pid": 501, "start": 123},
                )
                for bad_supervisor in bad_supervisors:
                    self.store.update("j0000a1", set_supervisor(bad_supervisor))
                    self.assertEqual({600: ["j0000a1"]}, reap.active_holders(self.store.entries(), without_leader))
                    preview = reap.reap_unowned(self.store, 500, without_leader, True, "reap", dry_run=True)
                    self.assertEqual(
                        ("would-stop", [500, 501, 503]),
                        (preview[0]["result"], sorted(preview[0]["pids"])),
                    )

                # Restoring the matching supervisor refuses again while `running`; once j0000a1 transitions to
                # `exited`, inactive entries no longer hold supervisor 501 and dry-run force-reap of 500 succeeds.
                self.store.update("j0000a1", set_supervisor({"pid": 501, "start": A}))
                with self.assertRaises(Refused):
                    reap.reap_unowned(self.store, 500, without_leader, True, "reap", dry_run=True)
                self.store.update("j0000a1", lambda e: e.update(state="exited", exit=0))
                self.assertEqual({}, reap.active_holders(self.store.entries(), without_leader))
                preview = reap.reap_unowned(self.store, 500, without_leader, True, "reap", dry_run=True)
                self.assertEqual(("would-stop", [500, 501, 503]), (preview[0]["result"], sorted(preview[0]["pids"])))


class BeginReapSkipReasonTests(Case):
    """fathers#210, fathers#217: `reap.reap` reports the exact lock-time reason from `begin_reap` without a TOCTOU
    reload, uniformly for process and resource entries, and passes the already-read table into `begin_reap`."""

    def test_lock_time_skip_reasons_distinguish_exit_reaper_expiry_owner_and_guard_without_reload(self):
        from collections.abc import Callable
        from unittest import mock

        from spawnfather import entry as entry_module
        from spawnfather import resources
        from spawnfather.state import Store

        cases: list[tuple[str, Callable[[Store, str], Any], entry_module.Guard | None, reap.Lifecycle | None,
                          str | None, str]] = [
            ("already exited", lambda s, i: s.update(i, lambda e: e.update(state="exited", exit=0)),
             None, None, None, "reap"),
            ("already gone", lambda s, i: entry_module.gone(s, i),
             None, None, None, "reap"),
            ("another reaper has it", lambda s, i: s.update(i, lambda e: e.update(
                state="reaping", reaping={"reason": "other", "at": 1.0, "by": 4242, "by_start": A})),
             None, None, None, "reap"),
            ("not expired", lambda s, i: entry_module.extended(s, i, 3600.0, now=100.0),
             entry_module.require_due(100.0), None, None, "reap"),
            ("owner changed", lambda s, i: entry_module.handed(s, i, {"kind": "claude", "session": "s2"}),
             None, reap.Lifecycle.SESSION_END, "s1", "session-end"),
            ("owner changed", lambda s, i: entry_module.handed(s, i, {"kind": "claude", "session": "s2"}),
             None, None, "s1", "reap"),
            ("lane moved", lambda _s, _i: None, lambda _e: "lane moved", None, None, "reap"),
            ("guard refused", lambda _s, _i: None, lambda _e: False, None, None, "reap"),
        ]
        real_begin = entry_module.begin_reap
        real_load = self.store.load

        for mode in ("process", "resource"):
            for expected, change, guard, lifecycle, owner_id, reason in cases:
                with self.subTest(mode=mode, expected=expected, lifecycle=lifecycle, owner=owner_id):
                    entry_id = "jtest" if mode == "process" else "jres"
                    if mode == "process":
                        record = entry(pid=100, known=[[100, A]])
                        record["owner"] = {"kind": "claude", "session": "s1"}
                    else:
                        record = as_entry({
                            "v": 1, "id": entry_id, "state": "running", "mode": "resource", "group": False,
                            "keep": "owner", "owner": {"kind": "claude", "session": "s1"},
                            "resource": {"kind": "command", "id": "x", "alive": ["true"], "stop": ["false"]},
                            "argv": [], "cwd": "/", "created": 1.0, "ttl": 60.0, "expires": 50.0,
                            "pid": None, "pgid": None, "start": None, "seen": None, "known": [], "handed": []})
                    self.store.save(record)
                    here = table(proc(100, cmd="node server.js"), proc(os.getpid(), cmd="python3"))
                    after_begin = [False]
                    post_loads: list[str] = []
                    seen_tables: list[procs.Table | None] = []

                    def load_spy(ident: str, flag: list[bool] = after_begin,
                                 seen: list[str] = post_loads) -> Entry | None:
                        if flag[0]:
                            seen.append(ident)
                        return real_load(ident)

                    def mutate_then_begin(store: Any, ident: str, why_arg: str,
                                          passed_table: procs.Table | None = None, *args: Any,
                                          mutate: Any = change, flag: list[bool] = after_begin,
                                          tables: list[procs.Table | None] = seen_tables, **kwargs: Any) -> Any:
                        tables.append(passed_table)
                        mutate(store, ident)
                        outcome = real_begin(store, ident, why_arg, passed_table, *args, **kwargs)
                        # Mutate the stored entry again right after the lock releases: any post-lock reload would
                        # misclassify the reason instead of keeping what `begin_reap` saw under the lock.
                        real_load_entry = real_load(ident)
                        if real_load_entry is not None:
                            store.save(as_entry({**real_load_entry, "state": "reaped"}))
                        flag[0] = True
                        return outcome

                    with mock.patch.object(self.store, "load", side_effect=load_spy), \
                            mock.patch.object(entry_module, "begin_reap", side_effect=mutate_then_begin), \
                            mock.patch.object(procs.Table, "read", side_effect=AssertionError("unexpected ps read")), \
                            mock.patch.object(resources, "stop", side_effect=AssertionError("resource stop ran")):
                        result = reap.reap(self.store, entry_id, reason,
                                           reader=lambda t=here: t,
                                           stopper=lambda _t, _g: self.fail("stopped a skipped entry"),
                                           lifecycle=lifecycle, owner=owner_id, allowed=guard)
                    self.assertEqual(("skipped", expected, [], [here]),
                                     (result["result"], result["reason"], post_loads, seen_tables))


class ReapingSelectTests(Case):
    """fathers#231: a PID belonging to a `reaping` entry is reported as already reaping instead of unowned."""

    def test_select_pid_reports_reaping_entry_as_skipped(self):
        record = entry(pid=100, known=[[100, A]])
        record["state"] = "reaping"
        self.store.save(record)
        here = table(proc(100, cmd="node server.js"), proc(101, ppid=100, pgid=100, cmd="node worker.js"))
        for target_pid in (100, 101):
            with self.subTest(pid=target_pid):
                selected, skipped = reap.select(self.store, [], None, None, None, here, target_pid)
                self.assertEqual([], selected)
                self.assertEqual([{"id": "jtest", "result": "skipped", "reason": "already reaping",
                                   "pids": [], "how": ""}], skipped)

    def test_cli_reap_pid_on_reaping_entry_skips_instead_of_falling_through_to_reap_unowned(self):
        child = self.spawn("sleep", "600", start_new_session=True)
        self.runs_600(child)
        self.assertEqual(0, self.cli("adopt", str(child.pid), "--ttl", "1h").returncode)
        (owned,) = self.store.entries()
        self.store.update(owned["id"], lambda e: e.update(
            state="reaping", reaping={"reason": "other", "at": 1.0, "by": os.getpid(), "by_start": A}))
        for extra in ((), ("--dry-run",), ("--expired",)):
            with self.subTest(extra=extra):
                result = self.cli("reap", "--pid", str(child.pid), "--json", *extra)
                self.assertEqual((0, ""), (result.returncode, result.stderr))
                self.assertEqual([{"id": owned["id"], "result": "skipped", "reason": "already reaping",
                                   "pids": [], "how": ""}], json.loads(result.stdout)["results"])
                self.assertEqual("reaping", self.state_of(owned["id"]))
                self.assertTrue(self.runs(child.pid))


class ActiveMembersTests(Case):
    """fathers#293: internal ownership checks share one read-only `active_members` helper without `lsof`."""

    def test_reap_identity_refuses_chromium_child_of_unpersisted_pid_backed_adopt_daemon(self) -> None:
        from pathlib import Path
        from unittest import mock

        from spawnfather import browser, leftovers, resources
        from spawnfather.errors import Refused

        browser_dir = Path(self.tmp) / "agent-browser"
        browser_dir.mkdir()
        (browser_dir / "check-200.pid").write_text("350\n", encoding="utf-8")
        (browser_dir / "check-200.sock").write_text("", encoding="utf-8")

        record = entry(pid=200, start=A, cmd="node server.js", group=True, known=[[200, A]])
        record["mode"] = "adopted"
        self.store.save(record)
        before_raw = (self.store.root / "entries" / "jtest.json").read_text(encoding="utf-8")

        here = table(
            proc(200, ppid=1, pgid=200, start=A, cmd="node server.js"),
            proc(350, ppid=1, pgid=350, start=B, cmd="/opt/bin/agent-browser-darwin-arm64"),
            proc(351, ppid=350, pgid=350, start=B, cmd="/opt/chromium --headless"),
            # Unmatched ppid=1 browser daemon ensures Survey would call lsof without socket_reader stub.
            proc(352, ppid=1, pgid=352, start=B, cmd="/opt/bin/agent-browser-darwin-arm64"),
        )
        started_351 = procs.started_at(B)
        assert started_351 is not None

        with mock.patch.dict(os.environ, {"SPAWNFATHER_AGENT_BROWSER": str(browser_dir)}), \
                mock.patch.object(browser, "sockets", side_effect=AssertionError("active_members must not call lsof")):
            with self.assertRaises(Refused) as raised:
                reap.reap_identity(
                    self.store, 351, started_351, "/opt/chromium --headless", here, "slotfather sweep: orphan"
                )
            self.assertIn("an entry owns it now", str(raised.exception))

            selected, skipped = reap.select(self.store, [], None, None, None, here, 351)
            self.assertEqual(["jtest"], [e["id"] for e in selected])
            self.assertEqual([], skipped)

            held_pids, _ = leftovers.entry_holds(self.store, here)
            self.assertTrue({200, 350, 351} <= held_pids)

            stoppable = resources.inside_stoppable(
                self.store, "/tmp/wt", here, {350: "/tmp/wt", 351: "/tmp/wt"}
            )
            self.assertEqual([], stoppable)

            self.assertTrue(browser._daemon_already_held(self.store, 350, here))  # pyright: ignore[reportPrivateUsage]

            # Exercise reap_unowned ownership check too (6th active_members call site).
            (self.store.root / "unowned.json").write_text(
                json.dumps({"v": 1, "items": [{"pid": 351, "start": B, "cmd": "/opt/chromium --headless"}]}),
                encoding="utf-8",
            )
            with self.assertRaises(Refused) as unowned_raised:
                reap.reap_unowned(self.store, 351, here, True, "test")
            self.assertIn("an entry owns it now", str(unowned_raised.exception))

        # Dry-run reap previews unpersisted daemon + descendant PIDs without mutating the entry on disk.
        with mock.patch.dict(os.environ, {"SPAWNFATHER_AGENT_BROWSER": str(browser_dir)}), \
                mock.patch.object(browser, "sockets", return_value={}):
            preview = reap.reap(self.store, "jtest", "test", dry_run=True, table=here)
            self.assertEqual("would-stop", preview["result"])
            self.assertEqual([200, 350, 351], preview["pids"])

        after_raw = (self.store.root / "entries" / "jtest.json").read_text(encoding="utf-8")
        self.assertEqual(before_raw, after_raw, "active_members must not mutate store on disk")
