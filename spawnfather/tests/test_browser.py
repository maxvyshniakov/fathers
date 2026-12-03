"""agent-browser's session leftovers and its detached daemons (fathers#115): a fake ~/.agent-browser and fake process
tables, and one real daemon that launchd adopted, reaped with its entry."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
import unittest
from unittest import mock

from support import Case, as_entry, proc, table

from spawnfather import browser, cpu, dashboard, procs, reap, supervise, sweep

DAY = 86400.0
OLD = "Thu Nov 12 10:00:00 2026"  # every fake process started then
NEWER = "Thu Nov 12 10:05:00 2026"
DAEMON = "/opt/homebrew/lib/node_modules/agent-browser/bin/agent-browser-darwin-arm64"


def interpreter() -> str:
    """The Python binary that keeps the argv[0] it is given. A macOS framework build's bin/python3 (python.org's,
    GitHub's setup-python, Xcode's) is a launcher that runs Resources/Python.app/Contents/MacOS/Python with argv[0]
    replaced, so a renamed argv[0] needs that binary itself."""
    app = os.path.join(sys.base_prefix, "Resources", "Python.app", "Contents", "MacOS", "Python")
    return app if sys.platform == "darwin" and os.path.isfile(app) else sys.executable


class BrowserCase(Case):
    def setUp(self) -> None:
        super().setUp()
        self.dir = self.tmp / "agent-browser"
        self.dir.mkdir()
        os.environ["SPAWNFATHER_AGENT_BROWSER"] = str(self.dir)
        self.now = time.time()

    def session(self, name: str, age: float = 2 * DAY, daemon: Optional[int] = None,
                suffixes: Tuple[str, ...] = (".config", ".target", ".engine")) -> List[Path]:
        made: List[Path] = []
        for suffix in suffixes + ((".pid", ".stream", ".version") if daemon is not None else ()):
            path = self.dir / f"{name}{suffix}"
            path.write_text(str(daemon) if suffix == ".pid" else "x" * 10)
            os.utime(path, (self.now - age, self.now - age))
            made.append(path)
        return made

    def survey(self, here: procs.Table, held: Optional[Dict[int, List[str]]] = None,
               lsof_fails: bool = False) -> browser.Survey:
        def reader(pids: Sequence[int]) -> Optional[Dict[int, List[str]]]:
            return None if lsof_fails else (held or {})
        return browser.Survey(here, self.dir, socket_reader=reader)


class LeftoverTests(BrowserCase):
    def clean(self, survey: browser.Survey, fresh: Optional[procs.Table] = None) -> Dict[str, Any]:
        """browser.clean, its second read of the process table being `fresh` (else the survey's own table)."""
        return browser.clean(survey, self.now, dry_run=False, reader=lambda: fresh or survey.table)

    def test_a_daemon_that_starts_during_the_sweep_keeps_its_session(self):
        self.session("racing-100")
        self.session("pid-only-101")
        survey = self.survey(table(proc(5)))
        self.assertEqual(["pid-only-101", "racing-100"], [s.name for s in survey.leftovers(self.now)])
        (self.dir / "racing-100.sock").write_text("")  # the daemon binds its socket after the survey
        pid_file = self.dir / "pid-only-101.pid"
        pid_file.write_text("777")
        os.utime(pid_file, (self.now - 2 * DAY, self.now - 2 * DAY))
        report = self.clean(survey, fresh=table(proc(5), proc(777, cmd=DAEMON)))
        self.assertEqual(0, report["removed"], report)
        self.assertEqual(["pid-only-101 kept: its daemon 777 runs", "racing-100 kept: racing-100.sock changed within "
                          "the day"], sorted(report["notes"]))
        self.assertEqual(8, len(os.listdir(self.dir)))

    def test_a_starter_that_runs_again_by_the_removal_keeps_it(self):
        self.session("late-300")
        report = self.clean(self.survey(table(proc(5))), fresh=table(proc(300, cmd="bun check.mjs")))
        self.assertEqual((0, ["late-300 kept: its starting pid 300 runs"]), (report["removed"], report["notes"]))

    def test_a_day_old_session_whose_daemon_and_starter_are_gone_is_removed_and_nothing_else(self):
        gone = self.session("menu-dismissal-10752")
        (self.dir / "browsers" / "chrome-149").mkdir(parents=True)
        (self.dir / "sessions").mkdir()
        (self.dir / "sessions" / "saved-default.json").write_text("{}")
        (self.dir / ".encryption-key").write_text("k")
        (self.dir / "notes.txt").write_text("not a session file")
        os.symlink(self.tmp / "elsewhere", self.dir / "linked.config")
        report = self.clean(self.survey(table(proc(5, cmd="sleep 1"))))
        self.assertEqual((1, 3, 30, ["menu-dismissal-10752"]),
                         (report["removed"], report["files"], report["bytes"], report["names"]))
        self.assertFalse(any(p.exists() for p in gone))
        self.assertEqual({".encryption-key", "browsers", "sessions", "notes.txt", "linked.config"},
                         set(os.listdir(self.dir)))

    def test_a_live_daemon_a_running_starter_or_a_recent_change_keeps_the_session(self):
        self.session("with-daemon-100", daemon=200)
        self.session("starter-runs-300")
        self.session("fresh-400", age=3600)
        here = table(proc(200, cmd=DAEMON), proc(300, cmd="bun scripts/check.mjs"))
        report = self.clean(self.survey(here))
        self.assertEqual(0, report["removed"])
        self.assertEqual(12, len(os.listdir(self.dir)))

    def test_a_pid_file_naming_another_program_does_not_keep_it(self):
        self.session("reused-100", daemon=200)
        report = self.clean(self.survey(table(proc(200, cmd="/usr/sbin/cupsd"))))
        self.assertEqual((1, 6), (report["removed"], report["files"]))

    def test_the_dry_run_lists_and_removes_nothing(self):
        self.session("old-1")
        self.session("old-2")
        here = table(proc(5))
        # The second read before the removals is the fake table too: on Linux pid 2 (kthreadd) runs, and a session
        # named for a starting pid that runs is kept.
        with mock.patch.object(procs, "read_or_none", return_value=here):
            found = sweep.sweep(self.store, dry_run=True, table=here, cwds={}, sessions=[], now=self.now)
        report = found["agent_browser"]["leftovers"]
        self.assertEqual((2, ["old-1", "old-2"]), (report["removed"], report["names"]), report)
        self.assertEqual(6, len(os.listdir(self.dir)))
        self.assertIn("agent-browser: would remove 2 leftover session(s), 6 files, 60 bytes: old-1, old-2",
                      sweep.text(found))

    def test_a_daemon_whose_session_cannot_be_told_stops_every_removal(self):
        self.session("old-1")
        here = table(proc(900, cmd=DAEMON))  # adopted by launchd, named by no .pid file
        survey = self.survey(here, lsof_fails=True)
        report = self.clean(survey)
        self.assertEqual(0, report["removed"])
        self.assertEqual(["an agent-browser daemon's session cannot be told (lsof failed): nothing removed"],
                         report["notes"])
        self.assertEqual(3, len(os.listdir(self.dir)))

    def test_a_daemon_holding_a_session_socket_keeps_that_session(self):
        self.session("by-socket-77", suffixes=(".config", ".sock"))
        here = table(proc(900, cmd=DAEMON))
        report = self.clean(self.survey(here, {900: [str(self.dir / "by-socket-77.sock")]}))
        self.assertEqual(0, report["removed"])


class DaemonTests(BrowserCase):
    def fixture(self) -> procs.Table:
        return table(proc(100, cmd="bun scripts/check.mjs"), proc(101, ppid=100, cmd="node child"),
                     proc(200, cmd=DAEMON, start=NEWER, cpu=40.0),
                     proc(201, ppid=200, cmd="Google Chrome for Testing --headless", start=NEWER, cpu=60.0),
                     moment=self.now)

    def test_a_daemon_is_matched_by_the_session_name_and_joins_the_entry_of_its_starter(self):
        self.session("shadow-catalog-100", daemon=200)
        here = self.fixture()
        survey = self.survey(here)
        self.assertEqual([200], [p.pid for p in survey.daemons_below([here.procs[100], here.procs[101]])])
        entry = as_entry({"id": "j000001", "pid": 100, "start": OLD, "seen": "bun scripts/check.mjs",
                          "group": False, "daemons": [[200, NEWER, DAEMON]]})
        members, how = reap.members(entry, here)
        self.assertEqual(([100, 101, 200, 201], "leader"), ([p.pid for p in members], how))

    def test_a_daemon_is_matched_by_its_socket_when_no_pid_file_names_it(self):
        self.session("by-socket-100", suffixes=(".config", ".sock"))
        here = self.fixture()
        survey = self.survey(here, {200: [str(self.dir / "by-socket-100.sock")]})
        self.assertEqual([("socket", "by-socket-100")],
                         [(d.how, d.session.name if d.session else None) for d in survey.daemons])
        self.assertEqual([200], [p.pid for p in survey.daemons_below([here.procs[100]])])

    def test_a_starter_that_started_after_the_daemon_is_another_process(self):
        self.session("reused-100", daemon=200)
        here = table(proc(100, cmd="bash", start="Fri Nov 13 10:00:00 2026"), proc(200, cmd=DAEMON, start=NEWER))
        self.assertEqual([], self.survey(here).daemons_below([here.procs[100]]))

    def test_the_sweep_joins_a_daemon_to_its_entry(self):
        self.session("check-100", daemon=200)
        here = self.fixture()
        entry = self.adopted_entry()
        sweep.sweep(self.store, table=here, cwds={}, sessions=[], now=self.now)
        saved = self.loaded(entry)
        self.assertEqual([[200, NEWER, DAEMON]], saved["daemons"])
        self.assertIn([201, NEWER, "Google Chrome for Testing --headless"], saved["known_seen"])

    def adopted_entry(self) -> str:
        from spawnfather import entry as _entry
        made = _entry.new(self.store, ["bun", "scripts/check.mjs"], 3600, "owner", None,
                          {"kind": "shell", "pid": None}, "adopted", "/", now=self.now)
        leader = proc(100, cmd="bun scripts/check.mjs")
        _entry.adopted(self.store, made, leader, [leader])
        return made["id"]

    def test_a_daemon_a_lease_started_is_that_leases_in_the_cpu_report(self):
        self.session("check-100", daemon=200)
        here = self.fixture()
        leases = cpu.lease_rule([{"id": "q-1", "label": "build", "pid": 100, "start": OLD, "tree": [100, 101]}], here)
        survey = self.survey(here)
        found = cpu.report(here, [leases, survey.rule(leases)], {})
        self.assertEqual({"lease": 1.0}, found["attributed"])
        self.assertEqual(0.0, found["unattributed"])
        self.assertEqual([], survey.idle(set(), leases, self.now + 2 * DAY))

    def test_an_unowned_daemon_idle_for_an_hour_is_reported_never_stopped(self):
        self.session("left-behind-555", daemon=200, age=2 * 3600)
        here = table(proc(200, cmd=DAEMON, start=OLD, cpu=0.2), proc(201, ppid=200, cmd="chrome", cpu=0.3),
                     moment=self.now)
        self.session("busy-556", daemon=300, age=2 * 3600)
        here.procs[300] = proc(300, cmd=DAEMON, cpu=30.0)
        here = table(*here.procs.values(), moment=self.now)
        report = sweep.sweep(self.store, table=here, cwds={}, sessions=[], now=self.now)
        (item,) = report["agent_browser"]["idle"]
        self.assertEqual((200, "left-behind-555", "pid file", 555, 0.5, 2),
                         (item["pid"], item["session"], item["matched"], item["starter"], item["cpu"],
                          item["processes"]))
        self.assertEqual([], report["reaped"])
        self.assertIn("idle agent-browser daemon pid 200 (session left-behind-555", sweep.text(report))


class RealDaemonTests(BrowserCase):
    def detached_daemon(self) -> int:
        """A program that shows as agent-browser-fake and double-forked, so launchd adopted it, as agent-browser's
        daemon does (Python itself, its argv[0] renamed)."""
        name = str(self.tmp / "bin" / "agent-browser-fake")
        python = interpreter()
        script = ("import os, sys\npid = os.fork()\nif pid:\n    print(pid, flush=True)\n    os._exit(0)\n"
                  "os.setsid()\nnull = os.open(os.devnull, os.O_RDWR)\nfor fd in (0, 1, 2):\n    os.dup2(null, fd)\n"
                  f"os.execv({python!r}, [{name!r}, '-c', 'import time; time.sleep(600)'])\n")
        done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=30,
                              stdin=subprocess.DEVNULL)
        pid = int(done.stdout.strip())
        self.addCleanup(self.kill_quietly, pid)
        self.wait_for(lambda: (procs.Table.read().get(pid) or proc(0, cmd="")).program == "agent-browser-fake",
                      what=f"pid {pid} to show as agent-browser-fake (run as {python})",
                      seen=lambda: f"pid {pid}: {(procs.Table.read().get(pid) or proc(0, cmd='(not running)')).cmd}")
        return pid

    def kill_quietly(self, pid: int) -> None:
        try:
            os.kill(pid, 9)
        except OSError:
            pass

    def test_a_detached_daemon_is_reaped_with_the_entry_whose_process_started_it(self):
        entry = self.own_detached(self.env, "--ttl", "1h")
        daemon = self.detached_daemon()
        (self.dir / f"check-{entry['pid']}.pid").write_text(str(daemon))
        result = reap.reap(self.store, entry["id"], "test", grace=2)
        self.assertEqual("stopped", result["result"], result)
        self.assertIn(daemon, result["pids"])
        self.wait_for(lambda: not self.runs(daemon), what="the daemon to end")
        self.assertEqual(daemon, self.loaded(entry["id"])["daemons"][0][0])

    def test_foreground_daemon_adopted_listed_and_closed_via_agent_browser_close(self):
        self.use_real_procs()
        claude = self.fake_claude("s-fg")
        daemon = self.detached_daemon()
        (self.dir / "pinprobe.pid").write_text(str(daemon))
        closed_log = self.tmp / "close-calls.log"
        fake_ab = self.tmp / "bin" / "agent-browser"
        fake_ab.parent.mkdir(parents=True, exist_ok=True)
        fake_ab.write_text(
            f"#!{sys.executable}\n"
            "import os, signal, sys\n"
            f"with open({str(closed_log)!r}, 'a') as f: f.write(' '.join(sys.argv[1:]) + '\\n')\n"
            "if len(sys.argv) >= 4 and sys.argv[1] == '--session' and sys.argv[3] == 'close':\n"
            f"    pid = int(open({str(self.dir)!r} + '/' + sys.argv[2] + '.pid').read().strip())\n"
            "    os.kill(pid, signal.SIGTERM)\n"
        )
        fake_ab.chmod(0o755)
        env = {**self.claude_env("s-fg", claude), "SPAWNFATHER_AGENT_BROWSER": str(self.dir),
               "SPAWNFATHER_AGENT_BROWSER_BIN": str(fake_ab)}

        class OneShotEyes:
            precise = False

            def add(self, pid: int) -> bool:
                return True

            def wait(self, timeout: float) -> List[Tuple[str, int]]:
                # Reap immediately on first wait so watch_session returns cleanly after adopting
                reap.reap(self_store, self_store.entries()[0]["id"], "session-end", grace=2)
                return []

        self_store = self.store
        with mock.patch.dict(os.environ, env):
            browser.watch_session(
                self.store,
                session_name="pinprobe",
                browser_dir=self.dir,
                owner_session="s-fg",
                before_epoch=time.time() - 5.0,
                agent_id="a-fg",
                agent_type="Explore",
                cwd=str(self.tmp),
                env=env,
                eyes=OneShotEyes(),
            )
        self.wait_for(lambda: not self.runs(daemon), what="the foreground daemon to close")
        self.assertEqual(["--session pinprobe close"], closed_log.read_text().splitlines())
        (entry,) = self.store.entries()
        self.assertEqual("reaped", entry["state"])
        self.assertEqual("browser", entry.get("auto"))
        self.assertEqual("pinprobe", entry.get("browser_session"))
        self.assertEqual("session", entry.get("keep"))
        self.assertEqual("agent-browser pinprobe", entry.get("label"))


class ForegroundParseTests(unittest.TestCase):
    def test_parses_session_flags_env_precedence_and_wrappers(self):
        parse = browser.parse_invocations
        self.assertEqual([browser.BrowserCall("pinprobe", "use")],
                         parse("agent-browser --session pinprobe open https://example.com", {}))
        self.assertEqual([browser.BrowserCall("pinprobe", "use")],
                         parse("agent-browser --session=pinprobe snapshot", {}))
        self.assertEqual([browser.BrowserCall("default", "use")],
                         parse("agent-browser -s '#btn' click", {}))
        self.assertEqual([browser.BrowserCall("default", "use")],
                         parse("agent-browser --session-name saved-auth open https://example.com", {}))
        self.assertEqual([browser.BrowserCall("env1", "use")],
                         parse("agent-browser open https://example.com", {"AGENT_BROWSER_SESSION": "env1"}))
        self.assertEqual([browser.BrowserCall("inline1", "use")],
                         parse("AGENT_BROWSER_SESSION=inline1 agent-browser open https://example.com",
                               {"AGENT_BROWSER_SESSION": "env1"}))
        self.assertEqual([browser.BrowserCall("exp1", "use")],
                         parse("export AGENT_BROWSER_SESSION=exp1; agent-browser open https://example.com", {}))
        self.assertEqual([browser.BrowserCall("flag1", "use")],
                         parse("AGENT_BROWSER_SESSION=inline1 agent-browser --session flag1 open https://example.com",
                               {"AGENT_BROWSER_SESSION": "env1"}))
        self.assertEqual([browser.BrowserCall("p1", "use")],
                         parse("npx -y agent-browser@latest --session p1 open https://example.com", {}))
        self.assertEqual([browser.BrowserCall("p2", "use")],
                         parse("bunx agent-browser --session p2 snapshot", {}))
        self.assertEqual([browser.BrowserCall("p3", "use")],
                         parse("env FOO=1 timeout 30 nohup agent-browser --session p3 open https://x >/dev/null 2>&1",
                               {}))
        self.assertEqual([browser.BrowserCall("nested", "use")],
                         parse("bash -lc 'AGENT_BROWSER_SESSION=nested agent-browser open https://x'", {}))
        self.assertEqual([browser.BrowserCall("p1", "close")],
                         parse("agent-browser --session p1 close", {}))

    def test_skips_non_command_positions_meta_subcommands_dynamic_names_and_owns_itself(self):
        parse = browser.parse_invocations
        for cmd in (
            'echo "agent-browser --session foo open https://x"',
            "grep agent-browser README.md",
            'git commit -m "fix agent-browser"',
            "command -v agent-browser",
            "agent-browser --help",
            "agent-browser -V",
            "agent-browser open --help",
            "agent-browser skills",
            "agent-browser install",
            "agent-browser upgrade",
            "agent-browser doctor",
            "agent-browser profiles",
            "agent-browser plugin",
            "agent-browser session list",
            "agent-browser session id",
            'agent-browser --session "$S" open https://x',
            "agent-browser --session '$(echo foo)' open https://x",
            "spawnfather own -- agent-browser --session p1 open https://x",
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual([], parse(cmd, {}))


class FakeClock:
    def __init__(self, wall: float = 1_794_477_900.0, mono: float = 0.0):
        self.w = wall
        self.m = mono

    def wall(self) -> float:
        return self.w

    def mono(self) -> float:
        return self.m

    def advance(self, seconds: float) -> None:
        self.w += seconds
        self.m += seconds


class ForegroundOwnershipTests(BrowserCase):
    def setUp(self) -> None:
        super().setUp()
        self.now = procs.started_at(NEWER) or time.time()

    def test_watch_session_adopts_lists_and_marks_gone_when_closed_manually(self):
        claude = self.fake_claude("s1")
        daemon = proc(200, cmd=DAEMON, start=NEWER)
        chrome = proc(201, ppid=200, cmd="Google Chrome for Testing --headless", start=NEWER)
        self.session("pinprobe", age=0, daemon=200)
        tables = [
            table(proc(5)),  # not started yet
            table(proc(5), daemon, chrome),  # discovered
            table(proc(5), daemon, chrome),  # refresh while running
            table(proc(5)),  # manually closed -> gone
        ]
        idx = {"i": 0}

        def reader() -> procs.Table:
            current = tables[min(idx["i"], len(tables) - 1)]
            idx["i"] += 1
            return current

        clock = FakeClock(wall=self.now)
        listed_snapshots: List[Dict[str, Any]] = []
        listed_texts: List[str] = []
        test_store = self.store

        class ScriptedEyes:
            precise = True

            def add(self, pid: int) -> bool:
                return True

            def wait(self, timeout: float) -> List[Tuple[str, int]]:
                if not listed_snapshots:
                    with mock.patch.object(procs, "read_or_none", return_value=tables[1]):
                        snap = dashboard.listing(test_store)
                        listed_snapshots.append(snap)
                        listed_texts.append(dashboard.rows_text(snap["entries"]))
                clock.advance(min(timeout, 5.0))
                return [("exit", 200)]

        browser.watch_session(
            self.store,
            session_name="pinprobe",
            browser_dir=self.dir,
            owner_session="s1",
            before_epoch=self.now - 1.0,
            agent_id="a1",
            agent_type="Explore",
            cwd=str(self.tmp),
            env=self.claude_env("s1", claude),
            timer=supervise.Timer(clock=clock.mono, wall=clock.wall, pause=clock.advance),
            reader=reader,
            eyes=ScriptedEyes(),
        )
        self.assertEqual(1, len(listed_snapshots))
        (row,) = listed_snapshots[0]["entries"]
        self.assertEqual("browser", row["auto"])
        self.assertEqual("pinprobe", row["browser_session"])
        self.assertEqual("session", row["keep"])
        self.assertEqual("s1", row["session"])
        self.assertEqual("a1", row["agent"])
        self.assertEqual("Explore", row["agent_type"])
        self.assertEqual("agent-browser pinprobe", row["label"])
        self.assertIn("[agent-browser pinprobe]", listed_texts[0])
        self.assertIn("claude s1/a1", listed_texts[0])

        (entry,) = self.store.entries()
        self.assertEqual("gone", entry["state"])
        events_lines = [json.loads(line) for line in (self.state / "events.jsonl").read_text().splitlines()]
        self.assertEqual(["entry.adopted", "entry.gone"], [ev["kind"] for ev in events_lines])

    def test_watch_session_exits_cleanly_when_no_daemon_starts_or_daemon_is_pre_existing(self):
        clock = FakeClock(wall=self.now)
        # 1. No daemon starts (e.g. failed command)
        browser.watch_session(
            self.store,
            session_name="never",
            browser_dir=self.dir,
            owner_session="s1",
            before_epoch=self.now,
            settle=1.0,
            poll_interval=0.5,
            timer=supervise.Timer(clock=clock.mono, wall=clock.wall, pause=clock.advance),
            reader=lambda: table(proc(5)),
        )
        self.assertEqual([], self.store.entries())

        # 2. Human-started daemon existed before PreToolUse (in pre_existing_pids and older start time)
        human = proc(300, cmd=DAEMON, start=OLD)
        self.session("human", age=300, daemon=300)
        spawned: List[List[str]] = []
        browser.observe_pre_tool_use(
            {"hook_event_name": "PreToolUse", "session_id": "s1", "tool_name": "Bash",
             "tool_input": {"command": "agent-browser --session human snapshot"}},
            self.store,
            spawn=spawned.append,
            now=self.now,
            where=self.dir,
            reader=lambda: table(human),
        )
        self.assertEqual([], spawned, "pre-existing human daemon spawns no watcher")

        browser.watch_session(
            self.store,
            session_name="human",
            browser_dir=self.dir,
            owner_session="s1",
            before_epoch=self.now,
            pre_existing_pids={300},
            settle=1.0,
            poll_interval=0.5,
            timer=supervise.Timer(clock=clock.mono, wall=clock.wall, pause=clock.advance),
            reader=lambda: table(human),
        )
        self.assertEqual([], self.store.entries())

    def test_idle_ttl_reaps_after_inactivity_and_touch_extends_it(self):
        claude = self.fake_claude("s1")
        daemon = proc(200, cmd=DAEMON, start=NEWER)
        self.session("idle-test", age=0, daemon=200)
        clock = FakeClock(wall=self.now)
        here = table(daemon)
        reap_calls: List[Tuple[str, float]] = []
        touched = {"done": False}
        test_now = self.now
        test_store = self.store
        test_dir = self.dir

        class TtlEyes:
            precise = False

            def add(self, pid: int) -> bool:
                return True

            def wait(self, timeout: float) -> List[Tuple[str, int]]:
                clock.advance(timeout)
                if not touched["done"] and clock.wall() >= test_now + 900.0:
                    touched["done"] = True
                    browser.observe_pre_tool_use(
                        {"hook_event_name": "PreToolUse", "session_id": "s1", "tool_name": "Bash",
                         "tool_input": {"command": "agent-browser --session idle-test snapshot"}},
                        test_store,
                        now=clock.wall(),
                        where=test_dir,
                    )
                return []

        def fake_reaper(store: Any, entry_id: str, reason: str, **kwargs: Any) -> Dict[str, Any]:
            reap_calls.append((reason, clock.wall() - self.now))
            return {"id": entry_id, "result": "stopped", "reason": reason, "pids": [200], "how": "leader"}

        browser.watch_session(
            self.store,
            session_name="idle-test",
            browser_dir=self.dir,
            owner_session="s1",
            before_epoch=self.now - 1.0,
            env=self.claude_env("s1", claude),
            timer=supervise.Timer(clock=clock.mono, wall=clock.wall, pause=clock.advance),
            reader=lambda: here,
            eyes=TtlEyes(),
            reaper=fake_reaper,
        )
        self.assertTrue(touched["done"])
        self.assertEqual(1, len(reap_calls))
        self.assertEqual("ttl expired", reap_calls[0][0])
        self.assertGreaterEqual(reap_calls[0][1], 2700.0, "touch at +900s extended 1800s idle TTL to +2700s")

    def test_reap_runs_close_first_falls_back_to_signals_and_skips_reused_human_session(self):
        daemon = proc(200, cmd=DAEMON, start=NEWER)
        chrome = proc(201, ppid=200, cmd="Google Chrome for Testing --headless", start=NEWER)
        self.session("s-close", age=0, daemon=200)
        entry = as_entry({
            "id": "jclose1", "state": "running", "mode": "adopted", "pid": 200, "pgid": 200, "start": NEWER,
            "seen": DAEMON, "group": True, "known": [[200, NEWER], [201, NEWER]],
            "known_seen": [[200, NEWER, DAEMON], [201, NEWER, chrome.cmd]],
            "daemons": [[200, NEWER, DAEMON]], "auto": "browser", "browser_session": "s-close",
            "browser_dir": str(self.dir), "keep": "session", "owner": {"kind": "claude", "session": "s1"},
            "created": self.now, "ttl": 1800.0, "expires": self.now + 1800.0, "argv": [DAEMON],
        })
        self.store.save(entry)

        # Case 1: close stops everything cleanly without calling stopper
        closed_cmds: List[List[str]] = []
        stopper_called: List[List[int]] = []

        def fake_close(cur: Any, tbl: Any, targets: Any, grace: float = 10.0) -> bool:
            closed_cmds.append([cur["browser_session"]])
            return True

        with mock.patch.object(browser, "close_session", side_effect=fake_close):
            res = reap.reap(
                self.store, "jclose1", "session-end", grace=2.0,
                table=table(daemon, chrome),
                reader=lambda: table(proc(5)),
                stopper=lambda t, g: stopper_called.append([p.pid for p in t]) or {"result": "stopped",
                                                                                   "signalled": [], "left": []},
            )
        self.assertEqual("stopped", res["result"])
        self.assertEqual([["s-close"]], closed_cmds)
        self.assertEqual([200, 201], res["pids"])
        self.assertEqual([], stopper_called)

        # Case 1b: close stops daemon but leaves Chrome child -> stopper signals remaining child
        entry1b = as_entry({**entry, "id": "jclose1b", "state": "running"})
        self.store.save(entry1b)
        closed_cmds.clear()
        stopper_called.clear()
        reads = [table(chrome), table(proc(5))]
        with mock.patch.object(browser, "close_session", side_effect=fake_close):
            res1b = reap.reap(
                self.store, "jclose1b", "session-end", grace=2.0,
                table=table(daemon, chrome),
                reader=lambda: reads.pop(0) if reads else table(proc(5)),
                stopper=lambda t, g: stopper_called.append([p.pid for p in t]) or {
                    "result": "stopped", "signalled": [p.pid for p in t], "left": [],
                },
            )
        self.assertEqual("stopped", res1b["result"])
        self.assertEqual([["s-close"]], closed_cmds)
        self.assertEqual([[201]], stopper_called)
        self.assertEqual([200, 201], res1b["pids"])

        # Case 2: recorded daemon exited and a human reused --session s-close -> close is NEVER called
        self.session("s-reused", age=0, daemon=999)
        human_daemon = proc(999, cmd=DAEMON, start=NEWER)
        entry2 = as_entry({**entry, "id": "jclose2", "state": "running", "browser_session": "s-reused"})
        self.store.save(entry2)
        closed_cmds.clear()
        with mock.patch.object(browser, "close_session", side_effect=fake_close):
            res2 = reap.reap(self.store, "jclose2", "session-end", grace=2.0,
                             table=table(human_daemon), reader=lambda: table(human_daemon))
        self.assertEqual("gone", res2["result"])
        self.assertEqual([], closed_cmds, "close must never run when recorded daemon is already gone")

        # Case 3: close_session itself refuses when NAME.pid names a different PID
        self.session("s-mismatch", age=0, daemon=999)
        entry3 = as_entry({**entry, "id": "jclose3", "state": "running", "browser_session": "s-mismatch"})
        invoked: List[List[str]] = []
        self.assertFalse(
            browser.close_session(entry3, table(daemon), [daemon], runner=lambda argv, timeout: invoked.append(argv))
        )
        self.assertEqual([], invoked)


if __name__ == "__main__":
    unittest.main()
