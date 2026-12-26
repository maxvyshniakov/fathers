#!/usr/bin/env python3
"""`slotfather sweep` (#662): the classes decided on fake process tables, containers and memory from fake facts,
the settings, the launchd agent and the stats; and through real short-lived processes the tests start themselves
(an orphan by a double fork, a process whose working directory was removed, one that ignores SIGTERM, and leased
processes that must be spared). Every live sweep here is limited to the test's own pids with --pid."""
from __future__ import annotations

from pathlib import Path as _Path
import sys as _path_sys

_path_sys.path.insert(0, str(_Path(__file__).resolve().parents[1] / "src"))
from collections.abc import Iterable
import importlib
import json
import os
import pathlib
import plistlib
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
from typing import Any
import unittest
import unittest.mock

from test_slotfather import TOOL, SlotCase
from test_usage import load

from slotfather import platform as sf_platform
from slotfather import process as sf_process

sweep: Any = load(TOOL + "-sweep", "slotfather_sweep_under_test")
sweep_plan = importlib.import_module("slotfather.sweep_plan")  # the classifier and planner (fathers#38)
sweep_os = importlib.import_module("slotfather.sweep_os")  # the adapters

NOW = 1_800_000_000.0
UID = 501
HOME = os.path.expanduser("~")
SETTINGS: dict[str, Any] = {**sweep.DEFAULTS, "classes": list(sweep.CLASSES)}


def proc(pid: int, ppid: int, cmd: str, age: float = 36000.0, uid: int = UID, tty: str = "",
         rss: int = 10240, pgid: int = 0) -> Any:
    return sweep_plan.Proc(pid, ppid, uid, rss, tty, f"start-{pid}", NOW - age, cmd, pgid)


def snap(procs: Iterable[Any], cwds: dict[int, Any] | None = None, managed: Iterable[int] = (),
         gone: Iterable[str] = (), me: Iterable[int] = (999,)) -> Any:
    """A snapshot of `procs`; directories listed in `gone` (and below them) do not exist."""
    def isdir(path: str) -> bool:
        return not any(path == g or path.startswith(g.rstrip("/") + "/") for g in gone)
    return sweep_plan.Snapshot(
        {p.pid: p for p in procs}, cwds or {}, set(managed), moment=NOW, uid=UID, me=tuple(me), isdir=isdir
    )


def plan(s: Any, settings: dict[str, Any] | None = None, **options: Any) -> dict[int, dict[str, Any]]:
    return {int(i["pid"]): i for i in sweep_plan.plan(s, settings or SETTINGS, **options)}


SHELL = proc(50, 1, "/usr/bin/some-daemon")  # a live parent that is no session


class KindTests(unittest.TestCase):
    def test_commands_of_the_incident_and_the_kinds_they_get(self):
        python = "/Library/Frameworks/Python.framework/Versions/3.12/Resources/Python.app/Contents/MacOS/Python"
        cases = {
            f"{python} /work/verify.py": ("runner", None),
            f"{python} /work/slotfather run -n 1 -- sleep 120": ("runner", None),
            f"{python} /work/server.py": (None, None),
            f"{python} /work/server.py run": (None, None),
            "node /w/repo-kit-wt-656/src/cli.mjs verify": ("runner", None),
            "tail -n +1 -f /Users/m/.claude/tasks/abc.output": ("tail-f", None),
            "tail -F /var/log/x": ("tail-f", None),
            "tail -n 20 /var/log/x": (None, None),
            "bun run --cwd apps/storybook storybook dev --port 6012 --no-open": (None, "storybook-dev"),
            "node /w/node_modules/.bin/vite --port 5173": (None, "vite-dev"),
            "node /w/node_modules/vitest/vitest.mjs run": ("vitest", None),
            "/Users/m/.agent-browser/bin/agent-browser daemon": ("agent-browser", None),
            "/Users/m/Library/Caches/ms-playwright/chromium-1248/chrome-mac-arm64/Google Chrome for Testing.app/"
            "Contents/MacOS/Google Chrome for Testing --headless": ("playwright", None),
            "/usr/lib/chromium/chromium --headless=new --remote-debugging-pipe": ("chromium", None),
            "cargo test -p core": ("cargo-test", None),
            "/w/target/debug/deps/core-0123456789abcdef --test-threads 4": ("cargo-test", None),
            "swift test --parallel": ("swift-test", None),
            "python3 -m pytest tests": ("pytest", None),
            "bun test": ("runner", None),
            "sh ./verify.sh --checks a,b": ("runner", None),
            "sh -c while test -e /x; do sleep 1; done": (None, None),
            "npm exec agentation-mcp server --port 4747": (None, None),
            "node server.js": (None, None),
        }
        for cmd, (orphan, dev) in cases.items():
            with self.subTest(cmd=cmd):
                self.assertEqual(orphan, sweep_plan.orphan_kind(cmd))
                self.assertEqual(dev, sweep_plan.dev_server_kind(cmd))

    def test_sessions_and_programs(self):
        self.assertTrue(sweep_plan.is_session(proc(1, 1, "/Users/m/.local/share/claude/versions/2.1.293 --resume")))
        self.assertTrue(sweep_plan.is_session(proc(1, 1, "/Users/m/Library/Application Support/Claude/claude-code/2.1/"
                                                      "x/claude.app/Contents/MacOS/claude --output-format x")))
        self.assertTrue(sweep_plan.is_session(proc(1, 1, "tmux new -s work")))
        self.assertTrue(sweep_plan.is_session(proc(1, 1, "vim notes.md", tty="ttys003")))
        self.assertFalse(sweep_plan.is_session(proc(1, 1, "node /w/claude/index.js")))
        self.assertEqual("/Applications/Google Chrome.app/Contents/MacOS/Google",
                         sweep_plan.program("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --x"))
        self.assertEqual("node", sweep_plan.program("node /x/Foo.app/Contents/a.js"))

    def test_ps_lines_of_macos_and_procps(self):
        found = sweep_os.parse_table(
            "  100     1   100   501  20480 ??       Wed Nov  4 01:00:00 2026     tail -f /x/a.output\n"
            "  101   100   100     0   1024 pts/0    Wed Nov  4 01:00:01 2026 /bin/bash\n"
            "  102   100   102  1000   1024 ?        Wed Nov  4 01:00:02 2026 \n"
            "garbage\n")
        self.assertEqual(sweep_plan.Proc(100, 1, 501, 20480, "", "Wed Nov 4 01:00:00 2026",
                                    sf_platform.started_at("Wed Nov 4 01:00:00 2026"), "tail -f /x/a.output", 100),
                         found[100])
        self.assertEqual(("pts/0", "/bin/bash", 100), (found[101].tty, found[101].cmd, found[101].pgid))
        self.assertEqual(("", "", 102), (found[102].tty, found[102].cmd, found[102].pgid))
        self.assertEqual({100, 101, 102}, set(found))


class PlanTests(unittest.TestCase):
    def test_a_removed_working_directory_or_a_path_into_a_removed_directory_is_stopped_once_old_enough(self):
        gone = f"{HOME}/sweep-fixture-wt-656"
        s = snap([SHELL,
                  proc(100, 50, "node cli.mjs verify", age=700),
                  proc(101, 50, "sleep 300", age=60),
                  proc(102, 50, f"node {gone}/src/cli.mjs verify", age=700),
                  proc(103, 50, f"node {HOME}/sweep-fixture-new/out.json", age=700),
                  proc(104, 50, "node /opt/gone/x.js", age=700),
                  proc(105, 50, f"sh -c ls {HOME}/*-wt-shoot/static $HOME/x {gone}/$name/y", age=700),
                  proc(106, 50, f"zsh -c cd {HOME}/wt\\012d=/tmp\\012tools/lane check", age=700)],
                 cwds={100: sweep_plan.Cwd(f"{gone}", True), 101: sweep_plan.Cwd(f"{gone}", True),
                       103: sweep_plan.Cwd("/w", False)},
                 gone=(gone, "/opt/gone", f"{HOME}/wt\\012d="))  # what the glued words would name
        found = plan(s)
        self.assertEqual({100, 102}, set(found), "young (101), an existing parent (103), a path outside home and "
                                                 "the temporary directories (104), globs and variables (105), "
                                                 "macOS ps's \\012 "
                                                 "between words (106) are left")
        self.assertEqual(("removed", "would-stop"), (found[100]["class"], found[100]["action"]))
        self.assertIn(f"cwd {gone} is gone", found[100]["reason"])
        self.assertIn(f"{gone}/src/cli.mjs is in a directory that is gone", found[102]["reason"])
        self.assertEqual("stop", plan(s, live=True)[100]["action"])

    def test_orphans_of_dev_kinds_past_the_age_and_nothing_else(self):
        s = snap([SHELL,
                  proc(100, 1, "node /w/node_modules/vitest/vitest.mjs run", age=3 * 3600),
                  proc(101, 1, "tail -n +1 -f /Users/m/.claude/tasks/a.output", age=16 * 3600),
                  proc(102, 1, "node server.js", age=99 * 3600),
                  proc(103, 1, "node /w/node_modules/vitest/vitest.mjs run", age=1800),
                  proc(104, 50, "node /w/node_modules/vitest/vitest.mjs run", age=99 * 3600),
                  proc(105, 1, "bun run storybook dev --port 6012", age=3 * 3600),
                  proc(106, 100, "/w/node_modules/@esbuild/darwin-arm64/bin/esbuild --service=0.25 --ping")])
        found = plan(s)
        self.assertEqual({100, 101}, set(found))
        self.assertEqual([("orphan", "vitest", "would-stop", [100, 106]), ("orphan", "tail-f", "would-stop", [101])],
                         [(i["class"], i["kind"], i["action"], i["tree"]) for i in found.values()])
        self.assertIn("vitest adopted by pid 1", found[100]["reason"])

    def test_never_a_terminal_a_session_a_service_another_user_the_system_an_app_or_the_sweep(self):
        gone = f"{HOME}/sweep-fixture-gone"
        procs = [proc(100, 1, "vim notes.md", tty="ttys001"),
                 proc(101, 1, "/Users/m/.local/share/claude/versions/2.1.293"),
                 proc(102, 1, "node /w/node_modules/vitest/vitest.mjs run"),
                 proc(103, 1, "node /w/node_modules/vitest/vitest.mjs run", uid=0),
                 proc(104, 1, "/usr/libexec/trustd"),
                 proc(105, 1, "/Applications/Notes.app/Contents/MacOS/Notes"),
                 proc(106, 1, "/Library/Frameworks/Python.framework/Versions/3.12/Resources/Python.app/"
                              "Contents/MacOS/Python /work/server.py"),
                 proc(999, 1, "python3 slotfather-sweep")]
        s = snap(procs, cwds={p.pid: sweep_plan.Cwd(gone, True) for p in procs}, managed={102}, gone=(gone,))
        self.assertEqual({}, plan(s))
        self.assertEqual("a launchd or systemd job", sweep_plan.exempt(s.procs[102], s))
        self.assertEqual("another user's", sweep_plan.exempt(s.procs[103], s))

    def test_a_live_lease_spares_its_tree_its_carriers_and_trees_holding_them(self):
        gone = f"{HOME}/sweep-fixture-gone"
        procs = [SHELL, proc(100, 50, "sleep 300"), proc(101, 50, "sh -c x"), proc(102, 101, "sleep 300"),
                 proc(103, 1, "node /w/verify.mjs"), proc(104, 50, "sleep 1"),
                 proc(105, 50, "sh -c y"), proc(106, 105, "tmux new -s z")]
        s = snap(procs, cwds={p.pid: sweep_plan.Cwd(gone, True) for p in procs}, gone=(gone,))
        asked: list[list[int]] = []

        def carriers(pids: list[int]) -> dict[int, str | None]:
            asked.append(pids)
            return {103: "lane-650"} if 103 in pids else {}
        found = plan(s, protected={100: "gate", 102: "lane-7"}, carriers=carriers, live=True)
        self.assertEqual("spared", found[100]["action"])
        self.assertIn("inside the live lease gate", found[100]["reason"])
        self.assertIn("inside the live lease lane-7", found[101]["reason"], "a leased child spares its parent")
        self.assertEqual("spared", found[102]["action"])
        self.assertIn("inside the live lease lane-650", found[103]["reason"], "an orphan carrying the lease")
        self.assertEqual("stop", found[104]["action"])
        self.assertIn("a session (pid 106) in its tree", found[105]["reason"])
        self.assertNotIn(100, asked[0], "the tree's members need no environment check")

    def test_a_dev_server_without_a_live_session_is_only_reported(self):
        procs = [proc(100, 1, "bun run storybook dev --port 6012", age=27 * 3600),
                 proc(101, 100, "node /w/node_modules/.bin/storybook dev --port 6012", age=27 * 3600),
                 proc(110, 1, "/bin/zsh", tty="ttys002"),
                 proc(111, 110, "node /w2/node_modules/.bin/vite", age=27 * 3600),
                 proc(120, 1, "/Applications/Claude.app/Contents/MacOS/Claude"),
                 proc(121, 120, "node /w3/node_modules/.bin/vite", age=27 * 3600),
                 proc(130, 1, "/Applications/WebStorm.app/Contents/MacOS/webstorm"),
                 proc(131, 130, "node /w4/node_modules/.bin/vite", age=27 * 3600),
                 proc(140, 1, "node /w5/node_modules/.bin/vite", age=27 * 3600),
                 proc(141, 1, "/Users/m/.local/share/claude/versions/2.1.293"),
                 proc(150, 1, "node /w6/node_modules/.bin/vite", age=3600)]
        cwds = {100: sweep_plan.Cwd("/w", False), 121: sweep_plan.Cwd("/w3", False), 140: sweep_plan.Cwd("/w5", False),
                141: sweep_plan.Cwd("/w5", False)}
        found = plan(snap(procs, cwds))
        self.assertEqual({100, 121}, set(found), "a terminal (111) or an IDE (131) above, a session in its checkout "
                                                 "(140) and a young server (150) are left")
        self.assertEqual(("dev-server", "storybook-dev", "report", [100, 101]),
                         (found[100]["class"], found[100]["kind"], found[100]["action"], found[100]["tree"]))
        self.assertEqual("report", plan(snap(procs, cwds), live=True)[121]["action"],
                         "the agents' desktop apps are no live session for the servers they started")
        self.assertEqual("report", plan(snap(procs, cwds), live=True)[100]["action"])

    BROWSER_COMMANDS = (
        "/Users/m/.agent-browser/bin/agent-browser daemon",
        "/usr/lib/chromium/chromium --headless=new --remote-debugging-pipe",
        "/Users/m/Library/Caches/ms-playwright/chromium-1248/chrome-mac-arm64/Google Chrome for Testing.app/"
        "Contents/MacOS/Google Chrome for Testing --headless",
        "node /w/node_modules/puppeteer/server.js",
    )

    def test_an_adopted_browser_is_no_orphan_but_a_test_runner_is(self):
        """Spawnfather reports the browsers nobody owns (fathers#31)."""
        procs = [proc(100 + n, 1, cmd) for n, cmd in enumerate(self.BROWSER_COMMANDS)]
        procs += [proc(200, 1, "node /w/node_modules/vitest/vitest.mjs run --browser=playwright"),
                  proc(201, 1, "/Users/m/.local/share/claude/versions/2.1.293")]
        cwds = {p.pid: sweep_plan.Cwd("/kit/wt-a", False) for p in procs}
        for live, stop in ((False, "would-stop"), (True, "stop")):
            found = plan(snap(procs, cwds), live=live)
            self.assertEqual({200: ("orphan", "vitest", stop)},
                             {pid: (i["class"], i["kind"], i["action"]) for pid, i in found.items()},
                             "a session in the checkout spares no test runner")

    def test_a_runner_or_tool_that_names_a_browser_stays_an_orphan(self):
        """Its command decides, not a browser's name in a path or an option (fathers#31); as before, it is spared while
        a session works in its checkout."""
        commands = {
            "python3 -m pytest tests/playwright": "pytest",
            "pytest --browser chromium --headless": "pytest",
            "node --test tests/playwright/login.test.mjs": "runner",
            "node /w/run-browser-checks.mjs --engine playwright": "runner",
            "bun test tests/playwright.test.ts": "runner",
            "sh ./verify.sh --agent-browser": "runner",
            "python3 /w/slotfather run --cores 6 -- npx playwright test": "playwright-test",
            "slotfather run --cores 6 -- npx playwright test": "playwright-test",
            "cargo test --manifest-path /w/puppeteer-rs/Cargo.toml": "cargo-test",
            "swift test --filter playwright": "swift-test",
            "/opt/bin/rustc --crate-name app /w/playwright-app/src/main.rs": "rustc",
            "/w/agent-browser/node_modules/esbuild/bin/esbuild --service=0.2": "esbuild",
            "tail -f /w/playwright.log": "tail-f",
            "playwright test": "playwright-test",
            "/w/node_modules/.bin/playwright test --headed": "playwright-test",
            "npx playwright test": "playwright-test",
            "node /w/node_modules/.bin/playwright test": "playwright-test",
            "node /w/node_modules/@playwright/test/cli.js test": "runner",
            "node /w/node_modules/playwright/lib/common/process.js": "playwright-test",
            "node /w/node_modules/playwright/lib/worker/workerProcessEntry.js": "playwright-test",
            "node /w/node_modules/playwright/lib/loader/loaderProcessEntry.js": "playwright-test",
        }
        runners = [proc(100 + n, 1, cmd) for n, cmd in enumerate(commands)]
        procs = [*runners, *(proc(300 + n, 1, cmd) for n, cmd in enumerate(self.BROWSER_COMMANDS))]
        session = proc(400, 1, "/Users/m/.local/share/claude/versions/2.1.293")
        cwds = {p.pid: sweep_plan.Cwd("/kit/wt-a", False) for p in [*procs, session]}
        for table, action in ((procs, "stop"), ([*procs, session], "spared")):
            found = plan(snap(table, cwds), live=True)
            self.assertEqual({p.pid: (p.cmd, "orphan", commands[p.cmd], action) for p in runners},
                             {pid: (i["cmd"], i["class"], i["kind"], i["action"]) for pid, i in found.items()})
        in_use = plan(snap([*procs, session], cwds), live=True)
        self.assertIn("a session works in its checkout /kit/wt-a", in_use[100]["reason"])

    def test_an_unlisted_browser_in_use_still_spares_the_tree_it_is_in(self):
        """Linux: a user's systemd below a candidate adopted a browser that a live session's checkout holds."""
        procs = [proc(100, 1, "node cli.mjs verify"), proc(101, 100, "/usr/lib/systemd/systemd --user"),
                 proc(102, 101, "/usr/lib/chromium/chromium --headless"),
                 proc(103, 1, "/Users/m/.local/share/claude/versions/2.1.293")]
        cwds = {pid: sweep_plan.Cwd("/kit/wt-a", False) for pid in (102, 103)}
        with unittest.mock.patch.object(sweep_plan, "LINUX", True):
            found = plan(snap(procs, cwds), live=True)
        self.assertEqual({100: "spared"}, {pid: i["action"] for pid, i in found.items()})

    def test_the_browsers_and_dev_servers_of_a_removed_worktree_still_stop(self):
        gone = f"{HOME}/sweep-fixture-gone"
        commands = (*self.BROWSER_COMMANDS, "node /w/node_modules/.bin/vite --port 5173")
        by_cwd = [proc(100 + n, 1, cmd) for n, cmd in enumerate(commands)]
        by_path = [proc(200 + n, 1, f"{cmd} --user-data-dir={gone}/a/profile") for n, cmd in enumerate(commands)]
        cwds = {p.pid: sweep_plan.Cwd(gone, True) for p in by_cwd}
        found = plan(snap([*by_cwd, *by_path], cwds, gone=(gone,)), live=True)
        self.assertEqual({p.pid: ("removed", "stop") for p in [*by_cwd, *by_path]},
                         {pid: (i["class"], i["action"]) for pid, i in found.items()})

    def test_a_candidate_inside_one_that_stops_goes_with_it_and_settings_limit_the_classes(self):
        gone = f"{HOME}/sweep-fixture-gone"
        procs = [SHELL, proc(100, 50, "sh -c verify"), proc(101, 100, "node x.js"),
                 proc(102, 1, "tail -f /x/a.output")]
        s = snap(procs, cwds={100: sweep_plan.Cwd(gone, True), 101: sweep_plan.Cwd(gone, True)}, gone=(gone,))
        found = plan(s)
        self.assertEqual({100, 102}, set(found))
        self.assertEqual([100, 101], found[100]["tree"])
        self.assertEqual({102}, set(plan(s, {**SETTINGS, "classes": ["orphan"]})))
        self.assertEqual({101}, set(plan(s, only={101})))
        self.assertEqual({}, plan(s, {**SETTINGS, "orphan_age": 99 * 3600, "removed_age": 99 * 3600}))

    def test_under_a_live_session_is_said(self):
        gone = f"{HOME}/sweep-fixture-gone"
        procs = [proc(40, 1, "/Users/m/Library/Application Support/Claude/claude-code/2.1/x/claude.app/Contents/"
                                "MacOS/claude --output-format stream-json"),
                 proc(100, 40, "/bin/zsh -c source snapshot.sh && eval 'while :; do sleep 20; done'")]
        found = plan(snap(procs, cwds={100: sweep_plan.Cwd(gone, True)}, gone=(gone,)))
        self.assertEqual(40, found[100]["session"])
        self.assertIn("under live session pid 40 (claude)", found[100]["reason"])

    def test_spawnfather_entries_spare_pid_pgid_and_descendants_across_classes(self):
        gone = f"{HOME}/sweep-fixture-gone"
        procs = [
            SHELL,
            # Leader pid=200 (removed) + child 201
            proc(200, 50, "node server.js", age=36000.0, pgid=200),
            proc(201, 200, "node /w/node_modules/vitest/vitest.mjs run", age=36000.0, pgid=200),
            # Leader 300 exited; orphaned child 301 adopted by launchd keeps pgid=300, plus its child 302
            proc(301, 1, "node /w/node_modules/vitest/vitest.mjs run", age=36000.0, pgid=300),
            proc(302, 301, "esbuild --service=0.25", age=36000.0, pgid=300),
            # Dev-server owned by reaping entry (pid=400)
            proc(400, 1, "bun run storybook dev --port 6012", age=36000.0, pgid=400),
            # Starting entry with processes=0 still spares pid=500
            proc(500, 1, "tail -f /tmp/start.log", age=36000.0, pgid=500),
            # Recycled PID: started differs by 100s -> NOT spared (neither pid nor pgid=600)
            proc(600, 1, "tail -f /tmp/recycled.log", age=10000.0, pgid=600),
            proc(601, 1, "tail -f /tmp/recycled-member.log", age=10000.0, pgid=600),
            # Resource-only entry -> NOT spared
            proc(700, 1, "tail -f /tmp/resource.log", age=36000.0, pgid=700),
            # Running entry with processes=0 -> NOT spared (recycled-PID guard)
            proc(800, 1, "tail -f /tmp/zero-procs.log", age=36000.0, pgid=800),
        ]
        cwds = {200: sweep_plan.Cwd(gone, True), 201: sweep_plan.Cwd(gone, True)}
        spawned = [
            {"id": "sf-removed", "state": "running", "pid": 200, "pgid": 200, "started": NOW - 36000.0, "processes": 2},
            {"id": "sf-orphan-pgid", "state": "running", "pid": 300, "pgid": 300, "started": NOW - 36000.0,
             "processes": 2},
            {"id": "sf-dev", "state": "reaping", "pid": 400, "pgid": 400, "started": NOW - 36000.0, "processes": 1},
            {"id": "sf-starting", "state": "starting", "pid": 500, "pgid": 500, "started": NOW - 36000.0,
             "processes": 0},
            {"id": "sf-recycled", "state": "running", "pid": 600, "pgid": 600, "started": NOW - 36000.0,
             "processes": 1},
            {"id": "sf-resource", "state": "running", "mode": "resource", "pid": 700, "pgid": 700, "processes": 1},
            {"id": "sf-zero", "state": "running", "pid": 800, "pgid": 800, "processes": 0},
            {"id": "sf-bad-types", "state": "running", "pid": True, "pgid": "900", "started": False},
        ]
        s = snap(procs, cwds=cwds, gone=(gone,))
        for live, stop_action in ((False, "would-stop"), (True, "stop")):
            with self.subTest(live=live):
                found = plan(s, live=live, spawned=spawned)
                for pid, expected_id in ((200, "sf-removed"), (301, "sf-orphan-pgid"),
                                         (400, "sf-dev"), (500, "sf-starting")):
                    self.assertEqual("spared", found[pid]["action"], (pid, found[pid]))
                    self.assertEqual(expected_id, found[pid]["spawnfather_entry"])
                    self.assertIn(f"inside running Spawnfather entry {expected_id}", found[pid]["reason"])
                for pid in (600, 601, 700, 800):
                    self.assertEqual(stop_action, found[pid]["action"], (pid, found[pid]))
                    self.assertNotIn("spawnfather_entry", found[pid])

    def test_spawnfather_non_leader_adopt_does_not_spare_foreign_process_group(self):
        procs = [
            SHELL,
            proc(205, 1, "tail -f /tmp/owned.log", age=36000.0, pgid=50),
            proc(207, 205, "tail -f /tmp/owned-child.log", age=36000.0, pgid=50),
            proc(206, 1, "tail -f /tmp/leaked.log", age=36000.0, pgid=50),
            proc(208, 1, "tail -f /tmp/group-false-leader.log", age=36000.0, pgid=208),
            proc(209, 1, "tail -f /tmp/group-false-sibling.log", age=36000.0, pgid=208),
        ]
        spawned = [
            {"id": "sf-adopt", "state": "running", "mode": "adopted", "pid": 205, "pgid": 50, "processes": 2},
            {"id": "sf-nogroup", "state": "running", "mode": "adopted", "pid": 208, "pgid": 208, "group": False,
             "processes": 1},
        ]
        found = plan(snap(procs), live=True, spawned=spawned)
        self.assertEqual("spared", found[205]["action"])
        self.assertEqual("sf-adopt", found[205]["spawnfather_entry"])
        self.assertEqual("stop", found[206]["action"])
        self.assertNotIn("spawnfather_entry", found[206])
        self.assertEqual("spared", found[208]["action"])
        self.assertEqual("stop", found[209]["action"])
        self.assertNotIn("spawnfather_entry", found[209])

    def test_spawnfather_real_listing_shape_rejects_recycled_pids_and_unverifiable_null_processes(self):
        procs = [
            SHELL,
            # Recycled detached leader: entry age=36000s, process started 10s ago (age=10s) -> NOT spared
            proc(600, 1, "tail -f /tmp/recycled-detached.log", age=10.0, pgid=600),
            proc(601, 1, "tail -f /tmp/recycled-detached-member.log", age=10.0, pgid=600),
            # Recycled adopted leader: entry age=36000s, process started 10s ago -> NOT spared
            proc(610, 1, "tail -f /tmp/recycled-adopted.log", age=10.0, pgid=610),
            # Legitimate detached entry (no `started`, only `at` + `age`): started at NOW - 36000 -> spared
            proc(620, 1, "tail -f /tmp/live-detached.log", age=36000.0, pgid=620),
            # Legitimate adopted entry: started before creation (age=40000s > entry age=36000s) -> spared
            proc(630, 1, "tail -f /tmp/live-adopted.log", age=40000.0, pgid=630),
            # Spawnfather ps failed (processes=None) and no start/age bounds -> NOT spared
            proc(640, 1, "tail -f /tmp/null-procs.log", age=36000.0, pgid=640),
        ]
        spawned = [
            {"id": "sf-recycled-det", "state": "running", "mode": "detached", "at": NOW, "age": 36000.0,
             "pid": 600, "pgid": 600, "processes": 1, "argv": ["node", "server.js"]},
            {"id": "sf-recycled-adp", "state": "running", "mode": "adopted", "at": NOW, "age": 36000.0,
             "pid": 610, "pgid": 610, "processes": 1},
            {"id": "sf-live-det", "state": "running", "mode": "detached", "at": NOW, "age": 36000.0,
             "pid": 620, "pgid": 620, "processes": 1, "argv": ["tail", "-f", "/tmp/live-detached.log"]},
            {"id": "sf-live-adp", "state": "running", "mode": "adopted", "at": NOW, "age": 36000.0,
             "pid": 630, "pgid": 630, "processes": 1},
            {"id": "sf-null-procs", "state": "running", "mode": "detached",
             "pid": 640, "pgid": 640, "processes": None},
        ]
        found = plan(snap(procs), live=True, spawned=spawned)
        for pid in (600, 601, 610, 640):
            if pid in found:
                self.assertEqual("stop", found[pid]["action"], (pid, found[pid]))
                self.assertNotIn("spawnfather_entry", found[pid])
        self.assertEqual("spared", found[620]["action"])
        self.assertEqual("sf-live-det", found[620]["spawnfather_entry"])
        self.assertEqual("spared", found[630]["action"])
        self.assertEqual("sf-live-adp", found[630]["spawnfather_entry"])

    def test_spawnfather_exact_started_group_and_daemons_macos_and_linux(self):
        # Detached leader recycled +10 s inside created+20 s window -> rejected by exact started.
        # Adopted leader recycled -10 s before created -> rejected by exact started.
        # Live leader within +/-1 s btime slack -> spared.
        # Non-bool group (0, "false") with pid == pgid -> pid + child spared, sibling NOT spared.
        # Detached daemons (ppid=1 and Linux systemd --user) + Chromium children -> spared even after leader exit
        # and even when processes is None; recycled daemon PID and wrong-uid daemon -> NOT spared.
        procs = [
            SHELL,
            proc(1182, 1, "/usr/lib/systemd/systemd --user", age=80000.0, pgid=1182),
            proc(700, 1, "tail -f /tmp/recycled-det-10s.log", age=35990.0, pgid=700),
            proc(701, 1, "tail -f /tmp/recycled-det-sibling.log", age=35990.0, pgid=700),
            proc(710, 1, "tail -f /tmp/recycled-adp-10s.log", age=36010.0, pgid=710),
            proc(720, 1, "tail -f /tmp/btime-slack.log", age=36000.0, pgid=720),
            proc(730, 1, "tail -f /tmp/bad-started.log", age=36000.0, pgid=730),
            proc(740, 1, "tail -f /tmp/group-zero-leader.log", age=36000.0, pgid=740),
            proc(741, 740, "tail -f /tmp/group-zero-child.log", age=36000.0, pgid=740),
            proc(742, 1, "tail -f /tmp/group-zero-sibling.log", age=36000.0, pgid=740),
            # Detached daemon under launchd (ppid=1) + Chromium child, leader 800 exited
            proc(801, 1, "/opt/bin/agent-browser-darwin-arm64", age=20000.0, pgid=801),
            proc(802, 801, "/opt/chromium/chrome --headless", age=20000.0, pgid=801),
            # Detached daemon under Linux systemd --user (ppid=1182) + Chromium child, processes=None
            proc(811, 1182, "/opt/bin/agent-browser-linux-x64", age=20000.0, pgid=811),
            proc(812, 811, "/opt/chromium/chrome --headless", age=20000.0, pgid=811),
            # Recycled daemon PID (started mismatch) + child -> NOT spared
            proc(821, 1, "/opt/bin/agent-browser-darwin-arm64", age=19900.0, pgid=821),
            proc(822, 821, "/opt/chromium/chrome --headless", age=19900.0, pgid=821),
        ]
        spawned = [
            {"id": "sf-det-recycled", "state": "running", "mode": "detached", "at": NOW, "age": 36000.0,
             "pid": 700, "pgid": 700, "started": NOW - 36000.0, "group": True, "processes": 1},
            {"id": "sf-adp-recycled", "state": "running", "mode": "adopted", "at": NOW, "age": 36000.0,
             "pid": 710, "pgid": 710, "started": NOW - 36000.0, "group": True, "processes": 1},
            {"id": "sf-btime", "state": "running", "mode": "detached", "at": NOW, "age": 36000.0,
             "pid": 720, "pgid": 720, "started": NOW - 36001.0, "group": True, "processes": 1},
            {"id": "sf-bad-started", "state": "running", "mode": "detached", "at": NOW, "age": 36000.0,
             "pid": 730, "pgid": 730, "started": False, "group": True, "processes": 1},
            {"id": "sf-group-zero", "state": "running", "mode": "adopted", "at": NOW, "age": 36000.0,
             "pid": 740, "pgid": 740, "started": NOW - 36000.0, "group": 0, "processes": 2},
            {"id": "sf-daemon-macos", "state": "running", "mode": "detached", "at": NOW, "age": 36000.0,
             "pid": 800, "pgid": 800, "started": NOW - 36000.0, "group": True, "processes": 2,
             "daemons": [
                 {"pid": 801, "started": NOW - 20001.0},  # within 1 s slack
                 {"pid": 821, "started": NOW - 20000.0},  # recycled (+100 s)
             ]},
            {"id": "sf-daemon-linux", "state": "running", "mode": "detached",
             "pid": 810, "pgid": 810, "started": None, "group": True, "processes": None,
             "daemons": [{"pid": 811, "started": NOW - 19999.0}]},
        ]
        # A browser daemon is a candidate only once its worktree is gone.
        cwds = {pid: sweep_plan.Cwd("/w/gone", True) for pid in (801, 811, 821)}
        with unittest.mock.patch.object(sweep_plan, "LINUX", True):
            s = snap(procs, cwds)
            for live, stop_action in ((False, "would-stop"), (True, "stop")):
                with self.subTest(live=live):
                    found = plan(s, live=live, spawned=spawned)
                    for pid in (700, 701, 710, 730, 742, 821):
                        self.assertEqual(stop_action, found[pid]["action"], (pid, found[pid]))
                        self.assertNotIn("spawnfather_entry", found[pid])
                    self.assertEqual(("spared", "sf-btime"), (found[720]["action"], found[720]["spawnfather_entry"]))
                    self.assertEqual(("spared", "sf-group-zero"),
                                     (found[740]["action"], found[740]["spawnfather_entry"]))
                    self.assertEqual(("spared", "sf-daemon-macos"),
                                     (found[801]["action"], found[801]["spawnfather_entry"]))
                    self.assertEqual(("spared", "sf-daemon-linux"),
                                     (found[811]["action"], found[811]["spawnfather_entry"]))

    def test_spawnfather_cross_package_listing_to_sweep_and_outside(self):
        """End-to-end fathers#281 contract: real Spawnfather Store + dashboard.listing -> Slotfather sweep & outside."""
        if not (SPAWNFATHER / "spawnfather" / "dashboard.py").is_file():
            self.skipTest("needs this repository's spawnfather")
        sf_outside = importlib.import_module("slotfather.outside")
        sf_disk = importlib.import_module("slotfather.sweep_disk")
        sf_proc_mod = importlib.import_module("fathers_common.proc")

        sp_root = str(SPAWNFATHER)
        added = sp_root not in sys.path
        if added:
            sys.path.insert(0, sp_root)
            self.addCleanup(lambda: sys.path.remove(sp_root) if sp_root in sys.path else None)
        sp_dashboard = importlib.import_module("spawnfather.dashboard")
        sp_procs = importlib.import_module("spawnfather.procs")
        sp_state = importlib.import_module("spawnfather.state")

        tmp_obj = tempfile.TemporaryDirectory(prefix="sf-cross-281-")
        self.addCleanup(tmp_obj.cleanup)
        store = sp_state.Store(pathlib.Path(tmp_obj.name))

        lstart_orig = "Thu Nov 12 01:00:00 2026"
        lstart_recycled = "Thu Nov 12 01:00:10 2026"
        lstart_daemon = "Thu Nov 12 01:05:00 2026"
        t_orig = sp_procs.started_at(lstart_orig)
        t_recycled = sp_procs.started_at(lstart_recycled)
        t_daemon = sp_procs.started_at(lstart_daemon)
        assert t_orig is not None and t_recycled is not None and t_daemon is not None
        now = t_orig + 36000.0
        uid = os.geteuid()

        base: dict[str, Any] = {
            "v": 1, "argv": ["tail", "-f", "/tmp/x"], "cwd": "/tmp", "created": t_orig,
            "ttl": 72000.0, "expires": t_orig + 72000.0, "keep": "owner", "owner": {},
            "state": "running", "supervisor": None, "log": None,
        }
        # 1. Recycled detached leader (entry started at t_orig, OS pid 900 now started at t_recycled = t_orig + 10s)
        store.save({**base, "id": "j000900", "label": "recycled", "mode": "detached", "pid": 900, "pgid": 900,
                    "start": lstart_orig, "seen": "tail -f /tmp/x", "group": True, "known": [[900, lstart_orig]]})
        # 2. Non-leader adopted entry (group: False, pid == pgid == 910) -> must not claim sibling 911
        store.save({**base, "id": "j000910", "label": "nogroup", "mode": "adopted", "pid": 910, "pgid": 910,
                    "start": lstart_orig, "seen": "tail -f /tmp/nogroup", "group": False,
                    "known": [[910, lstart_orig]]})
        # 3. Live detached daemon (921) + recycled daemon (922) under entry whose leader 920 exited
        store.save({**base, "id": "j000920", "label": "browser-e2e", "mode": "detached", "pid": 920, "pgid": 920,
                    "start": lstart_orig, "seen": "node runner.js", "group": True, "known": [],
                    "daemons": [
                        [921, lstart_daemon, "/opt/bin/agent-browser-darwin-arm64"],
                        [922, lstart_orig, "/opt/bin/agent-browser-darwin-arm64"],
                    ]})

        sp_table = sp_procs.Table({
            900: sp_procs.Proc(900, 1, 900, uid, "", lstart_recycled, "tail -f /tmp/recycled", 0.0),
            910: sp_procs.Proc(910, 1, 910, uid, "", lstart_orig, "tail -f /tmp/nogroup", 0.0),
            911: sp_procs.Proc(911, 1, 910, uid, "", lstart_orig, "tail -f /tmp/sibling", 0.0),
            921: sp_procs.Proc(921, 1, 921, uid, "", lstart_daemon, "/opt/bin/agent-browser-darwin-arm64", 0.0),
            923: sp_procs.Proc(923, 921, 921, uid, "", lstart_daemon, "/opt/chromium/chrome --headless", 0.0),
            922: sp_procs.Proc(922, 1, 922, uid, "", lstart_recycled, "/opt/bin/agent-browser-darwin-arm64", 0.0),
        })
        with unittest.mock.patch.object(sp_procs, "read_or_none", return_value=sp_table), \
                unittest.mock.patch.object(sp_dashboard.time, "time", return_value=now):
            raw_json = json.dumps(sp_dashboard.listing(store))

        fake_run = subprocess.CompletedProcess(["spawnfather", "list", "--json"], 0, stdout=raw_json, stderr="")

        def fake_run_fn(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            return fake_run

        spawned = sf_disk.spawnfather_entries(run=fake_run_fn)

        sf_procs = [
            sweep_plan.Proc(900, 1, uid, 1024, "", lstart_recycled, t_recycled, "tail -f /tmp/recycled", pgid=900),
            sweep_plan.Proc(910, 1, uid, 1024, "", lstart_orig, t_orig, "tail -f /tmp/nogroup", pgid=910),
            sweep_plan.Proc(911, 1, uid, 1024, "", lstart_orig, t_orig, "tail -f /tmp/sibling", pgid=910),
            sweep_plan.Proc(921, 1, uid, 1024, "", lstart_daemon, t_daemon, "/opt/bin/agent-browser-darwin-arm64",
                            pgid=921),
            sweep_plan.Proc(923, 921, uid, 1024, "", lstart_daemon, t_daemon, "/opt/chromium/chrome --headless",
                            pgid=921),
            sweep_plan.Proc(922, 1, uid, 1024, "", lstart_recycled, t_recycled, "/opt/bin/agent-browser-darwin-arm64",
                            pgid=922),
        ]
        cwds = {pid: sweep_plan.Cwd("/w/gone", True) for pid in (921, 922)}  # browser daemons of a removed worktree
        s = sweep_plan.Snapshot({p.pid: p for p in sf_procs}, cwds, moment=now, uid=uid, me=(99999,))
        found = {i["pid"]: i for i in sweep_plan.plan(s, SETTINGS, live=True, spawned=spawned)}
        self.assertEqual("stop", found[900]["action"], "recycled leader rejected by exact started")
        self.assertEqual(("spared", "j000910"), (found[910]["action"], found[910]["spawnfather_entry"]))
        self.assertEqual("stop", found[911]["action"], "group: false never claims sibling pgid member")
        self.assertEqual(("spared", "j000920"), (found[921]["action"], found[921]["spawnfather_entry"]))
        self.assertEqual("stop", found[922]["action"], "recycled daemon pid not spared")

        out_procs = {
            900: sf_proc_mod.Proc(900, 1, 900, uid, "", lstart_recycled, "tail -f /tmp/recycled", 60.0,
                                  epoch=int(t_recycled)),
            910: sf_proc_mod.Proc(910, 1, 910, uid, "", lstart_orig, "tail -f /tmp/nogroup", 60.0, epoch=int(t_orig)),
            911: sf_proc_mod.Proc(911, 1, 910, uid, "", lstart_orig, "tail -f /tmp/sibling", 60.0, epoch=int(t_orig)),
            921: sf_proc_mod.Proc(921, 1, 921, uid, "", lstart_daemon, "/opt/bin/agent-browser-darwin-arm64", 1.0,
                                  epoch=int(t_daemon)),
            923: sf_proc_mod.Proc(923, 921, 921, uid, "", lstart_daemon, "/opt/chromium/chrome --headless", 120.0,
                                  epoch=int(t_daemon)),
            922: sf_proc_mod.Proc(922, 1, 922, uid, "", lstart_recycled, "/opt/bin/agent-browser-darwin-arm64", 60.0,
                                  epoch=int(t_recycled)),
        }
        def no_markers(pids: Iterable[int], _paths: Any) -> tuple[dict[int, set[str]], list[int]]:
            return {p: set() for p in pids}, []

        measured = sf_outside.measure(out_procs, [], markers=no_markers, spawned=lambda: spawned)
        assert measured is not None
        rows = {(row["family"], row["owner"]): row["processes"] for row in measured["top"]}
        self.assertEqual(1, rows[("chrome", "spawnfather browser-e2e")])
        self.assertEqual(1, rows[("tail", "spawnfather nogroup")])
        self.assertEqual(2, rows[("tail", None)])  # 900 recycled + 911 sibling
        self.assertEqual(1, rows[("agent-browser-darwin-arm64", None)])  # 922 recycled daemon

    def test_dst_fallback_second_fold_utc_started_spared_and_attributed(self) -> None:
        """fathers#293: sweep_os.table() and process.outside_snapshot() run ps in UTC so second-fold DST fall-back
        processes match Spawnfather's unambiguous UTC `started` instead of shifting 3600 s to the first fold."""
        from fathers_common import proc as fc_proc
        from slotfather import outside as sf_outside

        first_fold = 1_793_511_000   # 2026-11-01 01:30:00 EDT = 2026-11-01 05:30:00 UTC
        second_fold = 1_793_514_600  # 2026-11-01 01:30:00 EST = 2026-11-01 06:30:00 UTC
        moment = float(second_fold + 36000)
        uid = os.geteuid()
        caller_pid = os.getpid()

        def fake_ps(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            raw_env: dict[str, str] | None = kwargs.get("env")
            clock: Any = "utc" if (raw_env and raw_env.get("TZ") == "UTC") else "local"
            spec = argv[-1]
            l_caller = fc_proc.render(first_fold, clock, padded=True)
            l_first = fc_proc.render(first_fold, clock, padded=True)
            l_second = fc_proc.render(second_fold, clock, padded=True)
            if spec == sf_process.SWEEP:
                lines = [
                    f"{caller_pid:5d}     1 {caller_pid:5d} {uid:5d}   1024 ??       {l_caller} python3 slotfather",
                    f"  700     1   700 {uid:5d}  10240 ??       {l_second} tail -f /tmp/second-fold",
                    f"  701     1   701 {uid:5d}  10240 ??       {l_first} tail -f /tmp/first-fold",
                ]
            else:
                self.assertEqual(sf_process.OUTSIDE, spec)
                lines = [
                    f"{caller_pid:5d}     1 {caller_pid:5d} {uid:5d}   0.0 {l_caller} python3 slotfather",
                    f"  700     1   700 {uid:5d} 120.0 {l_second} tail -f /tmp/second-fold",
                    f"  701     1   701 {uid:5d} 110.0 {l_first} tail -f /tmp/first-fold",
                ]
            return subprocess.CompletedProcess(argv, 0, "\n".join(lines) + "\n", "")

        before_tz = os.environ.get("TZ")
        os.environ["TZ"] = "EST5EDT,M3.2.0,M11.1.0"
        time.tzset()
        try:
            # Sanity check: both folds format identically in local time (ambiguous without UTC).
            self.assertEqual(fc_proc.render(first_fold, "local"), fc_proc.render(second_fold, "local"))
            with unittest.mock.patch.object(sf_process.subprocess, "run", side_effect=fake_ps):
                sf_procs = sweep_os.table()
                out_procs = sf_process.outside_snapshot()
        finally:
            if before_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = before_tz
            time.tzset()

        self.assertEqual(float(second_fold), sf_procs[700].started)
        self.assertEqual(float(first_fold), sf_procs[701].started)
        spawned: list[dict[str, Any]] = [
            {"id": "sf-dst", "label": "dst", "state": "running", "mode": "detached",
             "pid": 700, "pgid": 700, "started": float(second_fold), "group": True, "processes": 1},
            {"id": "sf-wrong-fold", "label": "wrong", "state": "running", "mode": "detached",
             "pid": 701, "pgid": 701, "started": float(second_fold), "group": True, "processes": 1},
        ]
        s = sweep_plan.Snapshot(sf_procs, moment=moment, uid=uid, me=(caller_pid,))
        found = {i["pid"]: i for i in sweep_plan.plan(s, SETTINGS, live=True, spawned=spawned)}
        self.assertEqual(("spared", "sf-dst"), (found[700]["action"], found[700]["spawnfather_entry"]))
        self.assertEqual("stop", found[701]["action"], "first-fold process must not match second-fold UTC started")

        assert out_procs is not None
        self.assertEqual(float(second_fold), out_procs[700].started)
        measured = sf_outside.measure(out_procs, [], spawned=lambda: spawned)
        assert measured is not None
        rows = {(row["family"], row["owner"]): row["processes"] for row in measured["top"]}
        self.assertEqual(1, rows[("tail", "spawnfather dst")])
        self.assertEqual(1, rows[("tail", None)])


class SessionTests(unittest.TestCase):
    CLAUDE = ("/Users/m/Library/Application Support/Claude/claude-code/2.1/x/claude.app/Contents/MacOS/claude "
              "--output-format stream-json")

    def test_a_live_sessions_children_are_reported_unless_a_sweep_saw_their_cwd_gone_six_hours(self):
        gone, wt = f"{HOME}/sweep-fixture-gone", f"{HOME}/sweep-fixture-wt"
        procs = [proc(40, 1, self.CLAUDE),
                 proc(100, 40, f"node /w/node_modules/vitest/vitest.mjs --root {wt}/scratch/x", age=7 * 3600),
                 proc(101, 40, "/bin/zsh -c until ! pgrep -f x; do sleep 20; done", age=30 * 3600),
                 proc(102, 40, "/bin/zsh -c until ! pgrep -f y; do sleep 20; done", age=30 * 3600),
                 proc(103, 40, "/bin/zsh -c tail -f z", tty="ttys001", age=9 * 3600),
                 proc(104, 40, "/bin/zsh -c until ! pgrep -f v; do sleep 20; done", age=30 * 3600),
                 proc(105, 104, "ugrep -E FAIL", age=30 * 3600),
                 proc(110, 1, "/bin/zsh -c until ! pgrep -f w; do sleep 20; done", age=1 * 3600)]
        cwds = {100: sweep_plan.Cwd("/w", False), 101: sweep_plan.Cwd(gone, True), 102: sweep_plan.Cwd(gone, True),
                104: sweep_plan.Cwd(gone, True), 105: sweep_plan.Cwd(gone, True), 110: sweep_plan.Cwd(gone, True)}
        seen = {sweep_plan.gone_key(procs[2]): NOW - 7 * 3600, sweep_plan.gone_key(procs[3]): NOW - 5 * 3600}
        found = plan(snap(procs, cwds, gone=(gone, f"{wt}/scratch")), live=True, gone_since=seen)
        self.assertEqual({100: "spared", 101: "stop", 102: "spared", 104: "spared", 110: "stop"},
                         {pid: i["action"] for pid, i in found.items()},
                         "a path into a removed directory under a session: reported (100); a sweep saw its cwd gone "
                         "7 h ago: stopped (101); 5 h ago (102) or never before (104), however old the process: "
                         "reported; no session above it: stopped (110)")
        self.assertEqual((7 * 3600, 5 * 3600, 0), (found[101]["gone_for"], found[102]["gone_for"],
                                                   found[104]["gone_for"]))
        self.assertEqual([104, 105], found[104]["tree"], "its child (105) is listed with it, not on its own")
        self.assertTrue(found[100]["under_session"] and found[102]["under_session"])
        self.assertNotIn("under_session", found[101])
        self.assertIn("under live session pid 40 (claude); report only: a live session's child", found[102]["reason"])
        relaxed = plan(snap(procs, cwds, gone=(gone, f"{wt}/scratch")), {**SETTINGS, "session_removed_age": 0})
        self.assertEqual("would-stop", relaxed[104]["action"])
        self.assertEqual("spared", relaxed[100]["action"], "only a gone working directory, never a path in argv")

    def test_children_of_a_session_that_works_in_the_same_removed_directory_are_spared(self):
        gone = f"{HOME}/sweep-fixture-wt-gone"
        procs = [proc(40, 1, self.CLAUDE), proc(100, 40, "node mcp-server.js", age=30 * 3600),
                 proc(101, 40, "node language-server.js", age=30 * 3600)]
        cwds = {
            40: sweep_plan.Cwd(gone, True), 100: sweep_plan.Cwd(gone, True), 101: sweep_plan.Cwd(f"{gone}/src", True)
        }
        found = plan(snap(procs, cwds, gone=(gone,)), {**SETTINGS, "session_removed_age": 0}, live=True)
        self.assertEqual({100: "spared", 101: "spared"}, {pid: i["action"] for pid, i in found.items()})
        self.assertIn("the session works in the same removed directory", found[100]["reason"])

    def test_a_spared_child_spares_its_stopping_ancestor(self):
        """fathers#211: stopping an ancestor kills its whole tree, so a spared descendant spares its stopping
        ancestors too and is never left inside a stop or would-stop tree."""
        gone, wt = f"{HOME}/sweep-fixture-gone", f"{HOME}/sweep-fixture-wt"
        procs = [proc(40, 1, self.CLAUDE),
                 proc(100, 40, "/bin/zsh -c parent-shell", age=30 * 3600),
                 proc(101, 100, "/bin/zsh -c recent-child", age=30 * 3600),
                 proc(102, 100, "/bin/zsh -c old-sibling", age=30 * 3600),
                 proc(103, 40, "/bin/zsh -c parent-argv-child", age=30 * 3600),
                 proc(104, 103, f"node /w/node_modules/vitest/vitest.mjs --root {wt}/scratch/x", age=7 * 3600),
                 proc(105, 40, "/bin/zsh -c grandparent", age=30 * 3600),
                 proc(106, 105, "/bin/zsh -c middle", age=30 * 3600),
                 proc(107, 106, "/bin/zsh -c spared-grandchild", age=30 * 3600)]
        cwds = {100: sweep_plan.Cwd(gone, True), 101: sweep_plan.Cwd(gone, True), 102: sweep_plan.Cwd(gone, True),
                103: sweep_plan.Cwd(gone, True), 104: sweep_plan.Cwd("/w", False),
                105: sweep_plan.Cwd(gone, True), 106: sweep_plan.Cwd(gone, True), 107: sweep_plan.Cwd(gone, True)}
        seen = {sweep_plan.gone_key(procs[1]): NOW - 7 * 3600,
                sweep_plan.gone_key(procs[2]): NOW - 1 * 3600,
                sweep_plan.gone_key(procs[3]): NOW - 7 * 3600,
                sweep_plan.gone_key(procs[4]): NOW - 7 * 3600,
                sweep_plan.gone_key(procs[6]): NOW - 7 * 3600,
                sweep_plan.gone_key(procs[7]): NOW - 7 * 3600,
                sweep_plan.gone_key(procs[8]): NOW - 1 * 3600}
        for live, stop_action in ((True, "stop"), (False, "would-stop")):
            with self.subTest(live=live):
                found = plan(snap(procs, cwds, gone=(gone, f"{wt}/scratch")), live=live, gone_since=seen)
                self.assertEqual({100: "spared", 101: "spared", 102: stop_action, 103: "spared", 104: "spared",
                                  105: "spared", 106: "spared", 107: "spared"},
                                 {pid: i["action"] for pid, i in found.items()})
                self.assertIn("a spared process (pid 101) in its tree", found[100]["reason"])
                self.assertIn("a spared process (pid 104) in its tree", found[103]["reason"])
                self.assertIn("a spared process (pid 107) in its tree", found[105]["reason"])
                self.assertIn("a spared process (pid 107) in its tree", found[106]["reason"])
                self.assertEqual([102], found[102]["tree"], "sibling without spared children still stops on its own")
                spared_pids = {pid for pid, i in found.items() if i["action"] == "spared"}
                for item in found.values():
                    if item["action"] in ("stop", "would-stop"):
                        self.assertEqual(set(), spared_pids & set(item["tree"]))

    def test_the_state_keeps_when_a_cwd_was_first_seen_gone(self):
        gone = f"{HOME}/sweep-fixture-gone"
        procs = [proc(100, 1, "sleep 1"), proc(101, 1, "sleep 2"), proc(102, 1, "sleep 3", uid=0)]
        s = snap(
            procs,
            {100: sweep_plan.Cwd(gone, True), 101: sweep_plan.Cwd(gone, True), 102: sweep_plan.Cwd(gone, True)},
        )
        first = sweep_plan.track_gone(s, {sweep_plan.gone_key(procs[0]): NOW - 100, "999 old": NOW - 9})
        self.assertEqual({sweep_plan.gone_key(procs[0]): NOW - 100, sweep_plan.gone_key(procs[1]): NOW}, first,
                         "kept from before, new ones now, gone processes and other users' dropped")

    def test_a_pgrep_wait_that_matches_its_own_command_line(self):
        shell = "/bin/zsh -c source snap.sh && eval 'until ! pgrep -f {} >/dev/null; do sleep 20; done; tail x'"
        self.assertEqual(
            "lane check 425-parity-table-1", sweep_plan.self_matching(shell.format('"lane check 425-parity-table-1"'))
        )
        self.assertEqual("build-storybooks.sh", sweep_plan.self_matching(shell.format("build-storybooks.sh")))
        self.assertEqual(
            "verify", sweep_plan.self_matching("sh -c while pgrep -lf 'verify' > /dev/null; do sleep 1; done")
        )
        self.assertIsNone(
            sweep_plan.self_matching(shell.format('"[l]ane check 7"')), "the bracket trick matches no itself"
        )
        self.assertIsNone(sweep_plan.self_matching("sh -c until ! pgrep node; do sleep 1; done"), "pgrep without -f")
        self.assertIsNone(sweep_plan.self_matching("pgrep -f lane"), "no loop")
        procs = [proc(40, 1, self.CLAUDE), proc(100, 40, shell.format('"lane check 7"'), age=3600),
                 proc(101, 100, "sleep 20"), proc(102, 1, shell.format("x"), uid=0)]
        procs.append(proc(103, 40, shell.format('"lane check 7"'), age=60))
        procs.append(proc(104, 103, 'pgrep -f lane check 7'))
        waits = sweep_plan.self_matching_waits(snap(procs))
        self.assertEqual([(100, "lane check 7", 3600, 40, [103]), (103, "lane check 7", 60, 40, [100])],
                         [(w["pid"], w["pattern"], w["age"], w["session"], w["matched_by"]) for w in waits],
                         "each finds the other; not itself, its children or a pgrep run")
        self.assertTrue(waits[0]["cmd"].startswith("until ! pgrep -f"), "the loop, not the shell's setup")


class ReviewTests(unittest.TestCase):
    """The independent review of dd27cd7: lists and output paths, unreadable directories, mount namespaces,
    services, the runner kind, settings and stop()."""

    def test_lists_and_output_paths_are_no_removed_directory(self):
        gone = f"{HOME}/sweep-fixture-gone"

        def isdir(path: str) -> bool:
            return not path.startswith(gone)

        within = sweep_plan.roots()
        for cmd in (f"java -cp {HOME}/a.jar:{HOME}/b.jar Main", f"env NODE_PATH={HOME}/a:{HOME}/b node x.js",
                    f"PATH={HOME}/.local/bin:/usr/bin make", f"tool --paths={HOME}/x,{HOME}/y"):
            self.assertEqual([], sweep_plan.gone_paths(cmd, isdir, within), cmd)
        self.assertEqual([f"{gone}/a/b"], sweep_plan.gone_paths(f"x -cp {HOME}/a.jar:{gone}/a/b", isdir, within))
        s = snap([SHELL, proc(100, 50, f"java -jar app.jar --out {gone}/new/dir/f", age=99 * 3600),
                  proc(101, 50, f"/usr/bin/nohup node server.js --data {gone}/db", age=99 * 3600),
                  proc(102, 50, f"node {gone}/node_modules/vitest/vitest.mjs run", age=99 * 3600),
                  proc(103, 50, "java -Dgradle GradleDaemon", age=99 * 3600)],
                 cwds={103: sweep_plan.Cwd(gone, True)}, gone=(gone,))
        self.assertEqual({102: "removed", 103: "removed"}, {p: i["class"] for p, i in plan(s).items()},
                         "a path in argv counts only for dev kinds (102); a gone cwd for any process (103)")

    def test_an_unreadable_directory_is_unknown_never_gone(self):
        locked = pathlib.Path(self.tmp_dir()) / "locked"
        (locked / "inside").mkdir(parents=True)
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        if os.geteuid() == 0:
            self.skipTest("root reads every directory")
        self.assertIsNone(sweep_plan.dir_state(str(locked / "inside")))
        self.assertIsNone(sweep_plan.removed_dir(str(locked / "inside"), 5))
        self.assertTrue(sweep_plan.removed_dir(str(locked.parent / "missing"), None))
        self.assertFalse(sweep_plan.dir_state(str(locked.parent / "missing")))
        self.assertTrue(sweep_plan.dir_state(str(locked.parent)))
        self.assertFalse(sweep_plan.removed_dir(str(locked.parent), os.stat(locked.parent).st_ino))
        self.assertTrue(sweep_plan.removed_dir(str(locked.parent), os.stat(locked.parent).st_ino + 1),
                        "another directory at the path now")
        self.assertEqual([], sweep_plan.gone_paths(f"vitest --root {locked}/inside/x", sweep_plan.dir_state,
                                              (str(locked.parent) + "/",)))
        s = snap([SHELL, proc(100, 50, "node verify.mjs")], {100: sweep_plan.Cwd(str(locked / "inside"), None)})
        self.assertEqual({}, plan(s))

    def tmp_dir(self) -> str:
        import tempfile
        path = tempfile.mkdtemp(prefix="sweep-review-")
        self.addCleanup(__import__("shutil").rmtree, path, ignore_errors=True)
        return path

    def test_linux_cwds_come_from_the_same_mount_namespace_and_the_kernels_word_only(self) -> None:
        fake = pathlib.Path(self.tmp_dir())
        real = fake / "real-dir"
        real.mkdir()

        def process(pid: int | str, cwd: str, ns: str = "mnt:[4026531840]") -> None:
            (fake / str(pid) / "ns").mkdir(parents=True)
            (fake / str(pid) / "ns" / "mnt").symlink_to(ns)
            (fake / str(pid) / "cwd").symlink_to(cwd)
        process("self", "/")
        process(100, "/home/u/wt (deleted)")
        process(101, str(real))
        process(102, "/__w/repo/repo", ns="mnt:[4026532999]")
        process(103, "/home/u/gone-but-not-said")
        procs = {pid: proc(pid, 1, "x") for pid in (100, 101, 102, 103)}
        with unittest.mock.patch.dict(os.environ, {"SLOTFATHER_PROC": str(fake)}):
            cwds, notes, foreign = sweep_os.proc_cwds(procs, UID)
        self.assertEqual(sweep_plan.Cwd("/home/u/wt", True), cwds[100])
        self.assertEqual(sweep_plan.Cwd(str(real), False), cwds[101])
        self.assertEqual({102}, foreign)
        self.assertNotIn(102, cwds)
        self.assertEqual(sweep_plan.Cwd("/home/u/gone-but-not-said", None), cwds[103],
                         "a path the host cannot see is unknown, not gone")
        self.assertIn("1 process(es) in another mount namespace", notes[0])
        s = sweep_plan.Snapshot({102: proc(102, 1, "node verify.mjs")}, {}, moment=NOW, uid=UID, foreign={102})
        self.assertEqual("in another mount namespace", sweep_plan.exempt(s.procs[102], s))

    def test_services_of_the_user_manager_and_the_gui_domain(self):
        self.assertEqual((True, "app.service"), sweep_os.service_of(
            ["0::/user.slice/user-1000.slice/user@1000.service/app.slice/app.service"]))
        self.assertEqual((False, "actions.runner.x.service"), sweep_os.service_of(
            ["0::/ci.slice/ci-runners.slice/actions.runner.x.service"]))
        self.assertIsNone(sweep_os.service_of(["0::/user.slice/user-1000.slice/session-3.scope"]))
        asked: list[list[str]] = []

        def run(command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
            asked.append(command)
            return subprocess.CompletedProcess(command, 0, "4242\n", "")
        self.assertEqual(4242, sweep_os.main_pid(True, "app.service", run))
        self.assertEqual(["systemctl", "--user", "show", "--property", "MainPID", "--value", "app.service"], asked[0])
        sweep_os.main_pid(False, "x.service", run)
        self.assertNotIn("--user", asked[1])
        def fail_run(c: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(c, 1, "", "")
        self.assertEqual(-1, sweep_os.main_pid(True, "x.service", fail_run))
        printed = ("gui/501 = {\n\tservices = {\n\t\t    1329      - \tapplication.bt\n\t\t       0      0 \tidle\n"
                   "\t\t   65817   (pe) \tcom.apple.x\n\t}\n\tother = {\n\t\t  77 x\n\t}\n}\n")
        self.assertEqual({1329, 65817}, sweep_os.launchd_pids(printed, "print"))
        self.assertEqual({57462}, sweep_os.launchd_pids("PID\tStatus\tLabel\n57462\t-15\tcom.x\n-\t0\tcom.y\n", "list"))

    def test_a_runner_is_known_by_its_script_not_any_argument(self):
        for cmd in ("python3 -m http.server --directory /Users/m/tests", "node server.js --root /srv/e2e",
                    "bun run --cwd apps/x build", "python3 tool.py --suite test"):
            self.assertIsNone(sweep_plan.orphan_kind(cmd), cmd)
        for cmd in ("node /w/src/cli.mjs verify", "npm run test", "npm test", "bun test", "node --test",
                    "node --import tsx /w/a.test.ts", "make smoke", "sh -c ./verify.sh --checks x",
                    "deno run -A e2e.ts"):
            self.assertEqual("runner", sweep_plan.orphan_kind(cmd), cmd)


class StopTests(unittest.TestCase):
    """stop() with a fake process table: pids whose start time changed are never signalled."""

    def run_stop(self, looks: list[dict[int, tuple[str, bool]]],
                 grace: float = 1.0) -> tuple[dict[str, Any], list[tuple[int, int]]]:
        s = snap([proc(100, 1, "x"), proc(101, 100, "y")])
        sent: list[tuple[int, int]] = []
        clock = [0.0]
        answers = iter(looks)
        last: list[dict[int, tuple[str, bool]]] = [{}]

        def look(pids: Iterable[int]) -> dict[int, tuple[str, bool]]:
            pid_set = set(pids)
            with __import__("contextlib").suppress(StopIteration):
                last[0] = next(answers)
            return {p: v for p, v in last[0].items() if p in pid_set}

        def now() -> float:
            return clock[0]

        def pause(seconds: float) -> None:
            clock[0] += seconds

        def record_sig(pid: int, sig: int) -> None:
            sent.append((pid, sig))

        result: dict[str, Any] = sweep.stop({"tree": [100, 101]}, s, grace, now, pause, look, record_sig)
        return result, sent

    def test_a_start_time_changed_before_the_term_is_not_signalled(self):
        result, sent = self.run_stop([{100: ("other", False), 101: ("start-101", False)}, {}])
        self.assertEqual(([101], [(101, signal.SIGTERM)]), (result["signalled"], sent))
        result, sent = self.run_stop([{100: ("other", False)}])
        self.assertEqual(("gone", []), (result["result"], sent))

    def test_a_pid_reused_between_term_and_kill_gets_no_kill(self):
        same = {100: ("start-100", False), 101: ("start-101", False)}
        reused = {100: ("reused", False), 101: ("start-101", False)}
        result, sent = self.run_stop([same, same, reused, reused, reused, reused, reused, reused, {}])
        self.assertIn((101, signal.SIGKILL), sent)
        self.assertNotIn((100, signal.SIGKILL), sent, "pid 100 is another process now")
        self.assertEqual("killed", result["result"])

    def test_term_suffices_and_zombies_count_as_gone(self):
        same = {100: ("start-100", False), 101: ("start-101", False)}
        result, sent = self.run_stop([same, {100: ("start-100", True)}])
        self.assertEqual(("stopped", [(100, signal.SIGTERM), (101, signal.SIGTERM)]), (result["result"], sent))


class ReportTests(unittest.TestCase):
    def test_containers_in_a_restart_loop(self) -> None:
        def container(name: str, restarts: int, status: str = "restarting", restarting: bool = True,
                      started: str = "2027-01-15T07:55:00Z", policy: str = "unless-stopped",
                      created: str = "2027-01-10T00:00:00Z") -> dict[str, Any]:
            return {"Id": "abcdef0123456789", "Name": "/" + name, "RestartCount": restarts, "Created": created,
                    "State": {"Status": status, "Restarting": restarting, "StartedAt": started, "ExitCode": 1},
                    "HostConfig": {"RestartPolicy": {"Name": policy}},
                    "Config": {"Labels": {"com.docker.compose.project": "acme-demo"}}}
        moment = sweep_plan.docker_time("2027-01-15T08:00:00Z")
        found = sweep_plan.restart_loops([
            container("acme-demo-app-1", 412),
            container("steady", 5, "running", False, started="2027-01-14T00:00:00Z"),
            container("few", 2),
            container("no-policy", 50, policy="no"),
            container("new", 50, created="2027-01-15T07:50:00Z"),
            container("again", 9, "running", False, started="2027-01-15T07:59:00Z"),
        ], SETTINGS, moment)
        self.assertEqual(["acme-demo-app-1", "again"], [c["name"] for c in found])
        self.assertEqual(("report", "acme-demo", 412, "unless-stopped"),
                         (found[0]["action"], found[0]["project"], found[0]["restarts"], found[0]["policy"]))

    def test_memory_holders_only_while_memory_is_short_with_their_class(self):
        s = snap([proc(100, 1, "tail -f x", rss=900 * 1024), proc(101, 50, "node gate.mjs", rss=2000 * 1024),
                  proc(102, 1, "Finder", rss=10 * 1024, uid=0)])
        items = [{"class": "orphan", "tree": [100]}]
        calm = sweep_os.memory_report({"swap_total_mb": 8192, "swap_free_mb": 4000, "short": None}, s, SETTINGS, items,
                                   {101: "lane-7"})
        self.assertEqual((None, []), (calm["short"], calm["top"]))
        short = sweep_os.memory_report({"swap_total_mb": 8192, "swap_free_mb": 1030, "short": None}, s,
                                    {**SETTINGS, "memory_top": 2}, items, {101: "lane-7"})
        self.assertIn("free swap 1030 of 8192 MB is under 1638 MB", short["short"], "20% of 8 GB")
        self.assertEqual([(101, 2000, "lease lane-7"), (100, 900, "orphan")],
                         [(t["pid"], t["rss_mb"], t["class"]) for t in short["top"]])
        guard = sweep_os.memory_report(
            {"swap_total_mb": None, "swap_free_mb": None, "short": "memory pressure level 4"},
                                    s, SETTINGS, [], {})
        self.assertEqual(3, len(guard["top"]))

    def test_macos_normal_pressure_skips_swap_slice_floor(self) -> None:
        s = snap([proc(100, 1, "tail -f x", rss=900 * 1024), proc(101, 50, "node gate.mjs", rss=2000 * 1024)])
        items = [{"class": "orphan", "tree": [100]}]
        environment = {k: v for k, v in os.environ.items() if not k.startswith("SLOTFATHER_")}
        for free in (460.0, 0.0):
            with self.subTest(free=free):
                def sysctl(name: str, free_mb: float = free) -> str | None:
                    return {
                        "vm.swapusage": (
                            f"total = 3072.00M  used = {3072.0 - free_mb:.2f}M  free = {free_mb:.2f}M  (encrypted)"
                        ),
                        "kern.memorystatus_vm_pressure_level": "1",
                    }.get(name)

                with unittest.mock.patch.dict(os.environ, environment, clear=True), \
                        unittest.mock.patch.object(sys, "platform", "darwin"), \
                        unittest.mock.patch.object(sf_platform, "sysctl", side_effect=sysctl):
                    facts = sweep_os.memory_facts()
                    report = sweep_os.memory_report(facts, s, SETTINGS, items, {101: "lane-7"})
                self.assertEqual((1.0, None, []), (facts["pressure"], report["short"], report["top"]))

    def test_macos_warning_and_critical_pressure_report_memory_short(self) -> None:
        s = snap([proc(100, 1, "tail -f x", rss=900 * 1024), proc(101, 50, "node gate.mjs", rss=2000 * 1024)])
        items = [{"class": "orphan", "tree": [100]}]
        environment = {k: v for k, v in os.environ.items() if not k.startswith("SLOTFATHER_")}
        for level, word in (("2", "warning"), ("4", "critical")):
            for free in (460.0, 8000.0):
                with self.subTest(level=level, free=free):
                    def sysctl(name: str, lvl: str = level, free_mb: float = free) -> str | None:
                        return {
                            "vm.swapusage": (
                                f"total = 9000.00M  used = {9000.0 - free_mb:.2f}M  free = {free_mb:.2f}M  (encrypted)"
                            ),
                            "kern.memorystatus_vm_pressure_level": lvl,
                        }.get(name)

                    with unittest.mock.patch.dict(os.environ, environment, clear=True), \
                            unittest.mock.patch.object(sys, "platform", "darwin"), \
                            unittest.mock.patch.object(sf_platform, "sysctl", side_effect=sysctl):
                        facts = sweep_os.memory_facts()
                        report = sweep_os.memory_report(facts, s, SETTINGS, items, {101: "lane-7"})
                    self.assertEqual(f"memory pressure level {level} ({word})", report["short"])
                    self.assertEqual([(101, 2000, "lease lane-7"), (100, 900, "orphan")],
                                     [(t["pid"], t["rss_mb"], t["class"]) for t in report["top"]])

    def test_macos_unavailable_pressure_and_seam_keep_swap_floor(self) -> None:
        s = snap([proc(100, 1, "tail -f x", rss=900 * 1024), proc(101, 50, "node gate.mjs", rss=2000 * 1024)])
        items = [{"class": "orphan", "tree": [100]}]
        environment = {k: v for k, v in os.environ.items() if not k.startswith("SLOTFATHER_")}
        for level in (None, "unavailable", "0"):
            with self.subTest(level=level):
                def sysctl(name: str, lvl: str | None = level) -> str | None:
                    return {
                        "vm.swapusage": "total = 8192.00M  used = 7162.00M  free = 1030.00M  (encrypted)",
                        "kern.memorystatus_vm_pressure_level": lvl,
                    }.get(name)

                with unittest.mock.patch.dict(os.environ, environment, clear=True), \
                        unittest.mock.patch.object(sys, "platform", "darwin"), \
                        unittest.mock.patch.object(sf_platform, "sysctl", side_effect=sysctl):
                    facts = sweep_os.memory_facts()
                    report = sweep_os.memory_report(facts, s, SETTINGS, items, {101: "lane-7"})
                self.assertIn("free swap 1030 of 8192 MB is under 1638 MB", report["short"])
                self.assertEqual(2, len(report["top"]))

        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            seam_file = pathlib.Path(directory) / "memory"
            seam_file.write_text("8000 1\n")

            def seam_sysctl(name: str) -> str | None:
                return {
                    "vm.swapusage": "total = 8192.00M  used = 7162.00M  free = 1030.00M  (encrypted)",
                    "kern.memorystatus_vm_pressure_level": "1",
                }.get(name)

            with unittest.mock.patch.dict(
                os.environ, {**environment, "SLOTFATHER_MEMORY_FILE": str(seam_file)}, clear=True
            ), \
                    unittest.mock.patch.object(sys, "platform", "darwin"), \
                    unittest.mock.patch.object(sf_platform, "sysctl", side_effect=seam_sysctl):
                facts = sweep_os.memory_facts()
                report = sweep_os.memory_report(facts, s, SETTINGS, items, {101: "lane-7"})
                direct = sweep_os.memory_report(
                {"swap_total_mb": 3072, "swap_free_mb": 460, "pressure": 1.0, "short": None},
                                                s, SETTINGS, items, {101: "lane-7"})
            self.assertIsNone(facts["pressure"])
            self.assertIn("free swap 1030 of 8192 MB is under 1638 MB", report["short"])
            self.assertIn("free swap 460 of 3072 MB is under 1024 MB", direct["short"])

    def test_linux_keeps_swap_floor(self) -> None:
        s = snap([proc(100, 1, "tail -f x", rss=900 * 1024), proc(101, 50, "node gate.mjs", rss=2000 * 1024)])
        items = [{"class": "orphan", "tree": [100]}]
        environment = {k: v for k, v in os.environ.items() if not k.startswith("SLOTFATHER_")}
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            proc_dir = pathlib.Path(directory)
            (proc_dir / "meminfo").write_text(
                "MemTotal:       16777216 kB\n"
                "MemAvailable:   12582912 kB\n"
                "SwapTotal:       8388608 kB\n"
                "SwapFree:        1054720 kB\n"
            )
            with unittest.mock.patch.dict(os.environ, {**environment, "SLOTFATHER_PROC": str(proc_dir)}, clear=True):
                facts = sweep_os.memory_facts()
                report = sweep_os.memory_report(facts, s, SETTINGS, items, {101: "lane-7"})
            self.assertEqual((8192, 1030, None), (facts["swap_total_mb"], facts["swap_free_mb"], facts["pressure"]))
            self.assertIn("free swap 1030 of 8192 MB is under 1638 MB", report["short"])
            self.assertEqual(2, len(report["top"]))

        with unittest.mock.patch.dict(os.environ, environment, clear=True), \
                unittest.mock.patch.object(sys, "platform", "linux"):
            direct = sweep_os.memory_report(
                {"swap_total_mb": 3072, "swap_free_mb": 460, "pressure": 1.0, "short": None},
                                            s, SETTINGS, items, {101: "lane-7"})
        self.assertIn("free swap 460 of 3072 MB is under 1024 MB", direct["short"])

    def test_the_text_report(self):
        report = {"at": NOW, "live": False, "dev_servers": False, "only": None, "notes": ["lsof failed"],
                  "found": {"removed": 1, "orphan": 0, "dev-server": 0, "container": 1},
                  "items": [{"class": "removed", "action": "would-stop", "pid": 100, "age": 3600, "rss_mb": 12.0,
                             "kind": "runner", "cmd": "node cli.mjs verify", "reason": "cwd /w is gone",
                             "tree": [100, 101]}],
                  "containers": {"available": True, "items": [{"name": "app-1", "project": "demo",
                                                               "status": "restarting", "restarts": 9,
                                                               "policy": "always", "exit_code": 1}]},
                  "memory": {"swap_total_mb": 8192, "swap_free_mb": 1000, "short": "free swap low",
                             "top": [{"pid": 100, "rss_mb": 12, "class": "removed", "cmd": "node cli.mjs verify"}]},
                  "would_stop": 1, "spared": 0, "stopped": {}, "failed": 0, "freed_mb": 0}
        text: str = sweep.text(report)
        self.assertRegex(text, r"removed +would stop pid 100 +1h00m +12 MB  runner +node cli\.mjs verify")
        self.assertIn("cwd /w is gone; 2 process(es)", text)
        self.assertIn("container  report     app-1 (demo): restarting, 9 restarts", text)
        self.assertIn("memory short: free swap low; swap 7192 of 8192 MB used; largest:", text)
        self.assertIn("note: lsof failed", text)
        self.assertIn("dry run: nothing was signalled; 1 would be stopped with --live", text)
        self.assertEqual("", sweep.text(report, quiet=True), "quiet prints only what was stopped")


class SweepCase(SlotCase):
    tmp: pathlib.Path
    state: pathlib.Path
    env: dict[str, str]
    processes: list[subprocess.Popen[Any]]

    def sweep(self, *args: str, ok: bool = True) -> subprocess.CompletedProcess[str]:
        result = self.tool("sweep", *args)
        if ok:
            self.assertIn(result.returncode, (0, 1), result.stdout + result.stderr)
        return result

    def configure(self, *pairs: str) -> str:
        result = self.tool("sweep", "config", *pairs)
        self.assertEqual(0, result.returncode, result.stderr)
        return result.stdout

    def report(self, *args: str) -> dict[str, Any]:
        result = self.sweep("--json", *args)
        return json.loads(result.stdout)

    def alive(self, pid: int) -> bool:
        """Running (not a zombie) by ps."""
        found = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        return bool(found) and not found.startswith("Z")

    def wait_gone(self, pid: int, timeout: float = 10) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and self.alive(pid):
            time.sleep(0.05)
        return not self.alive(pid)

    def pid_file(self, path: pathlib.Path, timeout: float = 10) -> int:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.exists() and path.read_text().strip().isdigit():
                return int(path.read_text().strip())
            time.sleep(0.05)
        self.fail(f"no pid in {path}")

    def orphan(self, name: str, extra_env: dict[str, str] | None = None, wrap: Iterable[str] = (),
               script: str = "verify.py") -> int:
        """A python `script` that sleeps, double-forked so that launchd/init adopts it; returns its pid."""
        work = self.tmp / name
        work.mkdir()
        (work / script).write_text("import time\ntime.sleep(120)\n")
        pid_path = work / "pid"
        launcher = textwrap.dedent(f"""
            import os, sys
            if os.fork() == 0:
                os.setsid()
                if os.fork() == 0:
                    with open({str(pid_path)!r} + ".tmp", "w") as f:
                        f.write(str(os.getpid()))
                    os.replace({str(pid_path)!r} + ".tmp", {str(pid_path)!r})
                    os.execv(sys.executable, [sys.executable, {str(work / script)!r}])
                os._exit(0)
            os.wait()
        """)
        subprocess.run([*wrap, sys.executable, "-c", launcher], cwd=work, env={**self.env, **(extra_env or {})},
                       check=True, timeout=20, start_new_session=True, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # the orphan keeps no pipe open
        pid = self.pid_file(pid_path)
        self.addCleanup(lambda: os.kill(pid, signal.SIGKILL) if self.alive(pid) else None)
        return pid

    def in_removed_directory(self, name: str, script: str = "exec sleep 120") -> subprocess.Popen[bytes]:
        """A process (its own session, no terminal) whose working directory the test then removes."""
        work = self.tmp / name
        work.mkdir()
        ready = self.tmp / f"{name}.ready"
        body = (script.replace("while ", f': > "{ready}"; while ', 1)
                if "while " in script else f': > "{ready}"; {script}')
        process = subprocess.Popen(["sh", "-c", body], cwd=work, start_new_session=True)
        self.processes.append(process)
        self.wait_for(ready.exists, f"{name} to start in {work}")
        work.rmdir()
        return process


class LiveTests(SweepCase):
    def setUp(self):
        super().setUp()
        # session_removed_age 0: the test may itself run under a live session (an agent's shell), whose children
        # would otherwise be reported only.
        self.configure("removed_age", "0", "orphan_age", "0", "classes", "removed,orphan,dev-server", "grace", "2",
                       "session_removed_age", "0")

    def test_an_orphan_from_a_double_fork_is_reported_then_stopped_with_live(self):
        pid = self.orphan("orphan")
        dry = self.report("--pid", str(pid))
        self.assertEqual([(pid, "orphan", "runner", "would-stop")],
                         [(i["pid"], i["class"], i["kind"], i["action"]) for i in dry["items"]], dry)
        self.assertTrue(self.alive(pid), "a dry run signals nothing")
        live = self.report("--live", "--pid", str(pid))
        self.assertEqual("stopped", live["items"][0]["action"], live)
        self.assertTrue(self.wait_gone(pid))
        self.assertEqual({"removed": 0, "orphan": 1, "dev-server": 0}, live["stopped"])
        log = (self.state / "queue.log").read_text()
        self.assertRegex(log, rf"sweep stopped orphan pid {pid} \(runner, age \d+s, 1 process\(es\)\)")
        lines = [json.loads(line) for line in (self.state / "sweep.jsonl").read_text().splitlines()]
        self.assertEqual([False, True], [line["live"] for line in lines])

    def test_dev_servers_is_accepted_warns_and_stops_no_dev_server(self):
        self.configure("dev_server_age", "0")
        pid = self.orphan("server", script="vite")
        for flags in ((), ("--dev-servers",), ("--live",), ("--live", "--dev-servers")):
            with self.subTest(flags=flags):
                result = self.sweep("--json", "--pid", str(pid), *flags)
                report = json.loads(result.stdout)
                self.assertEqual([(pid, "dev-server", "vite-dev", "report")],
                                 [(i["pid"], i["class"], i["kind"], i["action"]) for i in report["items"]], report)
                self.assertEqual((0, 0, None, False), (report["would_stop"], report["stopped"]["dev-server"],
                                                       report["stops_by"], report["dev_servers"]))
                self.assertEqual("--dev-servers" in flags, "--dev-servers is deprecated" in result.stderr)
                self.assertEqual("--dev-servers" in flags, bool(report["deprecated"]))
        self.assertTrue(self.alive(pid))

    def test_a_process_in_a_removed_directory_is_stopped_and_one_ignoring_term_is_killed(self):
        plain = self.in_removed_directory("wt-656")
        stubborn = self.in_removed_directory("wt-657", 'trap "" TERM; while :; do sleep 0.1; done')
        dry = self.report("--pid", str(plain.pid), "--pid", str(stubborn.pid))
        self.assertEqual({plain.pid: "would-stop", stubborn.pid: "would-stop"},
                         {i["pid"]: i["action"] for i in dry["items"]}, dry)
        self.assertRegex(dry["items"][0]["reason"], r"cwd .*wt-656 is gone")
        live = self.report("--live", "--pid", str(plain.pid), "--pid", str(stubborn.pid))
        results = {i["pid"]: i["action"] for i in live["items"]}
        self.assertEqual({plain.pid: "stopped", stubborn.pid: "killed"}, results, live)
        self.assertEqual(-signal.SIGTERM, plain.wait(timeout=5))
        self.assertEqual(-signal.SIGKILL, stubborn.wait(timeout=5))

    def test_a_leased_process_and_a_leased_orphan_are_spared(self):
        work = self.tmp / "leased"
        work.mkdir()
        pid_path = self.tmp / "leased.pid"
        holder = subprocess.Popen([TOOL, "run", "-n", "1", "--label", "leased", "--", "sh", "-c",
                                   f'echo $$ > "{pid_path}"; exec sleep 120'], cwd=work, env=self.env,
                                  start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.processes.append(holder)
        pid = self.pid_file(pid_path)
        work.rmdir()
        found = self.report("--live", "--pid", str(pid), "--pid", str(holder.pid))
        self.assertEqual({pid: "spared", holder.pid: "spared"}, {i["pid"]: i["action"] for i in found["items"]},
                         found)
        self.assertIn("inside the live lease leased · echo", found["items"][0]["reason"])
        self.assertTrue(self.alive(pid) and self.alive(holder.pid))
        lease = json.loads(self.tool("status", "--json").stdout)["entries"][0]["lease"]
        orphan = self.orphan("leased-orphan", {"SLOTFATHER_LEASE": lease})
        if not sf_process.carrying([orphan], lease):
            self.skipTest("this host does not show the orphan's environment (an Apple platform python)")
        found = self.report("--live", "--pid", str(orphan))
        self.assertEqual([(orphan, "spared")], [(i["pid"], i["action"]) for i in found["items"]], found)
        self.assertIn("inside the live lease leased · echo", found["items"][0]["reason"])
        self.assertTrue(self.alive(orphan))

    def test_a_newer_clients_reserved_unknown_entry_spares_its_live_children(self):
        """fathers#228: sweep protects live unknown entries (`look.reserved`) written by a newer client."""
        work = self.tmp / "reserved-wt"
        work.mkdir()
        child_pid_path = self.tmp / "reserved-child.pid"
        holder = subprocess.Popen(
            ["sh", "-c", f'sleep 120 & echo $! > "{child_pid_path}"; wait'],
            cwd=work, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.processes.append(holder)
        child_pid = self.pid_file(child_pid_path)
        table = sf_process.processes()
        self.assertIn(holder.pid, table)
        queue_dir = self.state / "queue"
        queue_dir.mkdir(parents=True, exist_ok=True)
        entry_path = queue_dir / f"0000000001-{holder.pid}.json"
        entry_data = {
            "pid": holder.pid,
            "start": table[holder.pid][1],
            "count": 2,
            "label": "newer-client-lease",
            "cmd": "sleep 120",
            "since": "2026-11-22T00:00:00Z",
            "state": "paused",
        }
        entry_path.write_text(json.dumps(entry_data) + "\n")
        before = entry_path.read_bytes()
        work.rmdir()

        parents, found_leases = sweep.leases(self.state)
        self.assertIn(str(entry_path), [lease.path for lease, _ in found_leases])
        protected, _ = sweep.protection(parents, found_leases)
        self.assertEqual("newer-client-lease", protected.get(holder.pid))
        self.assertEqual("newer-client-lease", protected.get(child_pid))

        report = self.report("--live", "--pid", str(child_pid), "--pid", str(holder.pid))
        self.assertEqual(
            {child_pid: "spared", holder.pid: "spared"},
            {i["pid"]: i["action"] for i in report["items"]},
            report,
        )
        self.assertTrue(all("inside the live lease newer-client-lease" in i["reason"] for i in report["items"]))
        self.assertTrue(self.alive(holder.pid) and self.alive(child_pid))
        self.assertEqual(before, entry_path.read_bytes(), "unknown entry is left untouched")


SPAWNFATHER = pathlib.Path(TOOL).resolve().parent.parent / "spawnfather"  # this repository's (fathers#171)
sweep_forward = importlib.import_module("slotfather.sweep_forward")


class ForwardUnitTests(unittest.TestCase):
    """What a live sweep asks Spawnfather, and how its answers read back, with a fake `spawnfather`."""

    def answering(self, code: int, out: Any = None, err: str = "") -> tuple[Any, list[list[str]]]:
        calls: list[list[str]] = []

        def run(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            if argv[1:] == ["capabilities", "--json"]:
                body = {"lifetimes": {"v": 1, "reap": ["owner", "identity"]}}
                return subprocess.CompletedProcess(argv, 0, json.dumps(body), "")
            return subprocess.CompletedProcess(argv, code, "" if out is None else json.dumps(out), err)
        return run, calls

    def item(self) -> tuple[dict[str, Any], Any]:
        s = snap([proc(100, 1, "node vitest run", age=600), proc(101, 100, "node worker")])
        return {"pid": 100, "class": "orphan", "kind": "vitest", "tree": [100, 101], "reason": "ppid 1"}, s

    def test_the_call_names_the_identity_and_the_tree(self):
        run, calls = self.answering(0, {"v": 1, "results": [{"result": "stopped", "pids": [100, 101]}]})
        with unittest.mock.patch.dict(os.environ, {"SLOTFATHER_SPAWNFATHER": "/bin/spawnfather"}):
            found = sweep_forward.find(run)
        assert found is not None
        item, s = self.item()
        self.assertEqual({"result": "stopped", "signalled": [100, 101], "left": []}, found.stop(item, s, 2.0))
        self.assertEqual(["reap", "--pid", "100", "--started", str(int(NOW - 600)), "--cmd=node vitest run",
                          "--tree", "--reason", "slotfather sweep: orphan (vitest)", "--grace", "2", "--via", "sweep",
                          "--json"], calls[-1][1:])

    def test_a_refusal_spares_and_a_failure_fails(self):
        item, s = self.item()
        run, _ = self.answering(3, err="spawnfather: refusing pid 100: an entry owns it now (reap that entry)\n")
        found = sweep_forward.Spawnfather("spawnfather", run)
        self.assertEqual({"result": "spared", "signalled": [], "left": [],
                          "reason": "Spawnfather refused: refusing pid 100: an entry owns it now (reap that entry)"},
                         found.stop(item, s, 2.0))
        run, _ = self.answering(1, {"v": 1, "results": [{"result": "failed", "pids": [100]}]},
                                "spawnfather: pid 100: failed\n")
        failed = sweep_forward.Spawnfather("spawnfather", run).stop(item, s, 2.0)
        self.assertEqual(("failed", "pid 100: failed"), (failed["result"], failed["error"]))
        run, _ = self.answering(2, err="spawnfather: unrecognized arguments: --started\n")
        self.assertEqual("failed", sweep_forward.Spawnfather("spawnfather", run).stop(item, s, 2.0)["result"])
        run, _ = self.answering(3, err="spawnfather: the process table cannot be read\n")
        unread = sweep_forward.Spawnfather("spawnfather", run).stop(item, s, 2.0)
        self.assertEqual(("failed", "the process table cannot be read"), (unread["result"], unread["error"]),
                         "a table Spawnfather cannot read is a failure, never a reason to spare")

    def test_a_spawnfather_without_identity_reaps_is_none(self):
        def old(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(argv, 0, json.dumps({"lifetimes": {"v": 1, "reap": ["owner"]}}), "")

        with unittest.mock.patch.dict(os.environ, {"SLOTFATHER_SPAWNFATHER": "/bin/spawnfather"}):
            self.assertIsNone(sweep_forward.find(old))
            self.assertIsNotNone(sweep_forward.find(self.answering(0)[0]))


class ForwardLiveTests(SweepCase):
    """`sweep --live` stops through this repository's Spawnfather, and without one falls back with a warning."""

    def setUp(self):
        super().setUp()
        self.configure("removed_age", "0", "orphan_age", "0", "classes", "removed,orphan,dev-server", "grace", "2",
                       "session_removed_age", "0")

    def use_spawnfather(self) -> pathlib.Path:
        if not (SPAWNFATHER / "spawnfather" / "cli.py").is_file():
            self.skipTest("needs this repository's spawnfather")
        program = self.tmp / "bin" / "spawnfather"
        program.parent.mkdir(exist_ok=True)
        program.write_text(f"#!/bin/sh\nPYTHONPATH='{SPAWNFATHER}' exec '{sys.executable}' -m spawnfather \"$@\"\n")
        program.chmod(0o755)
        state = self.tmp / "spawnfather-state"
        self.env.update(SLOTFATHER_SPAWNFATHER=str(program), SPAWNFATHER_STATE=str(state), SPAWNFATHER_REPOS="",
                        SPAWNFATHER_CLAUDE_SESSIONS=str(self.tmp / "no-claude-sessions"))
        return state

    def test_an_orphan_is_stopped_through_spawnfather(self):
        state = self.use_spawnfather()
        pid = self.orphan("forwarded")
        live = self.sweep("--live", "--json", "--pid", str(pid))
        report = json.loads(live.stdout)
        self.assertEqual(("stopped", "spawnfather", []),
                         (report["items"][0]["action"], report["stops_by"], report["deprecated"]), report)
        self.assertNotIn("warning", live.stderr)
        self.assertTrue(self.wait_gone(pid))
        events = [json.loads(line) for line in (state / "events.jsonl").read_text().splitlines()]
        reaped = [e for e in events if e["kind"] == "unowned.reaped"]
        self.assertEqual([(str(pid), "slotfather sweep: orphan (runner)", "stopped")],
                         [(e["subject"]["id"], e["details"]["reason"], e["details"]["result"]) for e in reaped])
        self.assertRegex((self.state / "queue.log").read_text(), rf"sweep stopped orphan pid {pid} ")

    def test_a_process_spawnfather_owns_is_spared(self):
        self.use_spawnfather()
        pid = self.orphan("owned")
        adopted = subprocess.run([self.env["SLOTFATHER_SPAWNFATHER"], "adopt", str(pid), "--ttl", "1h"],
                                 env=self.env, capture_output=True, text=True, timeout=20)
        self.assertEqual(0, adopted.returncode, adopted.stderr)
        dry = self.report("--pid", str(pid))
        self.assertEqual("spared", dry["items"][0]["action"], dry)
        self.assertTrue(dry["items"][0].get("spawnfather_entry"))
        self.assertIn("inside running Spawnfather entry ", dry["items"][0]["reason"])
        self.assertIsNone(dry["stops_by"])
        report = self.report("--live", "--pid", str(pid))
        self.assertEqual("spared", report["items"][0]["action"], report)
        self.assertEqual(dry["items"][0]["spawnfather_entry"], report["items"][0]["spawnfather_entry"])
        self.assertIn("inside running Spawnfather entry ", report["items"][0]["reason"])
        self.assertIsNone(report["stops_by"], "spared during planning: no reap needed")
        self.assertEqual([], report["deprecated"])
        self.assertTrue(self.alive(pid))

    def test_without_spawnfather_the_sweep_stops_itself_and_warns(self):
        pid = self.orphan("fallback")
        live = self.sweep("--live", "--json", "--pid", str(pid))
        report = json.loads(live.stdout)
        self.assertEqual(("stopped", "slotfather"), (report["items"][0]["action"], report["stops_by"]), report)
        self.assertEqual([sweep_forward.DEPRECATED], report["deprecated"])
        self.assertIn(f"slotfather sweep: warning: {sweep_forward.DEPRECATED}", live.stderr)
        logged = [json.loads(line) for line in (self.state / "sweep.jsonl").read_text().splitlines()]
        self.assertIn(sweep_forward.DEPRECATED, logged[-1]["notes"])
        self.assertTrue(self.wait_gone(pid))
        dry = self.sweep("--json", "--pid", str(self.orphan("dry")))
        self.assertEqual(([], None), (json.loads(dry.stdout)["deprecated"], json.loads(dry.stdout)["stops_by"]))
        self.assertNotIn("warning", dry.stderr)


class SessionLiveTests(SweepCase):
    def setUp(self):
        super().setUp()
        self.configure("removed_age", "0", "classes", "removed,orphan", "grace", "2", "session_removed_age", "1h")

    def test_a_live_sessions_children_are_spared_until_their_cwd_has_been_gone_long_enough(self):
        """A stand-in session: python run as `claude` (a symlink), with two children: one whose working directory
        is removed, and a verify.py in an existing directory whose command names a removed one."""
        bin_dir, gone, kept, named = (self.tmp / n for n in ("bin", "wt-gone", "kept", "named"))
        for d in (bin_dir, gone, kept, named):
            d.mkdir()
        (bin_dir / "claude").symlink_to(sys.executable)
        a_ready, b_ready = self.tmp / "gone.ready", self.tmp / "verify.ready"
        (kept / "verify.py").write_text(
            f"import pathlib, signal\npathlib.Path({str(b_ready)!r}).touch()\nsignal.pause()\n"
        )  # a runner: its argv path counts
        pids = self.tmp / "children"
        session = subprocess.Popen([str(bin_dir / "claude"), "-c", textwrap.dedent(f"""
            import os, signal, subprocess, sys
            a = subprocess.Popen(["sh", "-c", ': > "{a_ready}"; exec sleep 120'], cwd={str(gone)!r})
            b = subprocess.Popen([{sys.executable!r}, {str(kept / "verify.py")!r}, {str(named / "check.log")!r}],
                                 cwd={str(kept)!r})
            open({str(pids)!r} + ".tmp", "w").write(f"{{a.pid}} {{b.pid}}")
            os.replace({str(pids)!r} + ".tmp", {str(pids)!r})
            signal.pause()
        """)], start_new_session=True)
        self.processes.append(session)
        self.wait_for(lambda: pids.exists() and a_ready.exists() and b_ready.exists(),
                      "session children to start in their directories")
        in_gone, naming = map(int, pids.read_text().split())
        gone.rmdir()
        named.rmdir()
        found = self.report("--live", "--pid", str(in_gone), "--pid", str(naming))
        self.assertEqual({in_gone: "spared", naming: "spared"}, {i["pid"]: i["action"] for i in found["items"]}, found)
        self.assertTrue(all(i["under_session"] and i["session"] == session.pid for i in found["items"]))
        self.assertEqual(2, found["under_session"])
        text = self.sweep("--pid", str(in_gone), "--no-log").stdout
        self.assertIn(f"under live session pid {session.pid}: 1 child(ren) reported only", text)
        self.assertTrue(self.alive(in_gone) and self.alive(naming))
        self.configure("session_removed_age", "0")
        found = self.report("--live", "--pid", str(in_gone), "--pid", str(naming))
        self.assertEqual({in_gone: "stopped", naming: "spared"}, {i["pid"]: i["action"] for i in found["items"]},
                         found)
        self.assertTrue(self.wait_gone(in_gone))
        self.assertTrue(self.alive(naming), "a path in argv never lets a session's child be stopped")

    def test_two_waits_for_one_pattern_never_end_and_get_a_note(self):
        """Linux's pgrep finds each loop itself; macOS's skips its own ancestors but finds the other loop."""
        marker = f"sweep-wait-{os.getpid()}-{time.monotonic_ns()}"
        started_files = [self.tmp / f"wait-{i}.started" for i in range(2)]
        ready_files = [self.tmp / f"wait-{i}.ready" for i in range(2)]
        waits = [
            subprocess.Popen(
                [
                    "sh",
                    "-c",
                    ': > "$STARTED"; read _; '
                    f'until ! pgrep -f "{marker}" >/dev/null; do : > "$READY"; sleep 0.05; done',
                ],
                stdin=subprocess.PIPE,
                env={**self.env, "STARTED": str(started), "READY": str(ready)},
                start_new_session=True,
            )
            for started, ready in zip(started_files, ready_files, strict=True)
        ]
        self.processes.extend(waits)
        self.wait_for(lambda: all(s.exists() for s in started_files), "both pgrep wait shells to start")
        for wait in waits:
            assert wait.stdin is not None
            wait.stdin.close()
        self.wait_for(lambda: all(r.exists() for r in ready_files), "both pgrep wait loops to match")
        self.assertEqual([None, None], [w.poll() for w in waits], "neither loop ends")
        pids = [w.pid for w in waits]
        found = self.report(*(a for pid in pids for a in ("--pid", str(pid))))
        self.assertEqual([(pids[0], marker, [pids[1]]), (pids[1], marker, [pids[0]])],
                         [(w["pid"], w["pattern"], w["matched_by"]) for w in found["self_matching"]])
        text = self.sweep(*(a for pid in pids for a in ("--pid", str(pid)))).stdout
        self.assertIn(f"note: self-matching wait: pgrep -f '{marker}' matches its own command line; 2 wait(s), "
                      f"oldest", text)
        self.assertIn(f"pids {pids[0]}, {pids[1]}: until ! pgrep -f", text)
        self.assertTrue(all(self.alive(pid) for pid in pids), "a note only")


class StateTests(SweepCase):
    def test_a_sweep_records_when_it_first_saw_a_cwd_gone_and_forgets_it_once_the_process_is_gone(self):
        process = self.in_removed_directory("wt-state")
        key_prefix = f"{process.pid} "
        self.sweep("--pid", str(process.pid))

        def recorded():
            data = json.loads((self.state / "sweep-state.json").read_text())["gone_since"]
            return {k: v for k, v in data.items() if k.startswith(key_prefix)}
        first = recorded()
        self.assertEqual(1, len(first), first)
        state_file = self.state / "sweep-state.json"
        raw = json.loads(state_file.read_text())
        for key in first:
            raw["gone_since"][key] -= 60
        state_file.write_text(json.dumps(raw))
        expected = recorded()
        self.sweep("--pid", str(process.pid))
        self.assertEqual(expected, recorded(), "the first sighting is kept")
        self.sweep("--pid", str(process.pid), "--no-log")
        process.kill()
        process.wait()
        self.sweep("--pid", str(process.pid))
        self.assertEqual({}, recorded())


class CommandTests(SweepCase):
    def test_settings_are_shown_saved_checked_and_reset(self):
        self.assertIn("orphan_age         2h00m", self.configure())
        self.assertIn("(defaults)", self.configure())
        shown = self.configure("orphan_age", "3h", "classes", "removed,container", "grace", "5")
        self.assertIn("orphan_age         3h00m", shown)
        self.assertIn("classes            removed,container", shown)
        saved = json.loads((self.state / "sweep.json").read_text())
        self.assertEqual((10800.0, ["removed", "container"], 5.0),
                         (saved["orphan_age"], saved["classes"], saved["grace"]))
        for bad in (("orphan_age", "soon"), ("classes", "everything"), ("nope", "1"), ("grace",)):
            result = self.tool("sweep", "config", *bad)
            self.assertEqual(2, result.returncode, bad)
        self.assertEqual(10800.0, json.loads((self.state / "sweep.json").read_text())["orphan_age"])
        self.assertIn("(defaults)", self.configure("reset"))
        self.assertFalse((self.state / "sweep.json").exists())
        (self.state / "sweep.json").write_text("{not json")
        result = self.tool("sweep", "config")
        self.assertIn("sweep.json ignored", result.stderr)
        self.assertIn("orphan_age         1h00m", self.configure("orphan_age", "1h"), "a save replaces a broken file")
        (self.state / "sweep.json").write_text(json.dumps({"orphan_age": 60, "from_the_future": 1}))
        result = self.tool("sweep", "config")
        self.assertIn("unknown setting(s) from_the_future ignored", result.stderr)
        self.assertIn("orphan_age         1m00s", result.stdout, "the known keys still count")

    def test_settings_that_cannot_be_read_stop_nothing_and_fail_the_live_sweep(self):
        victim = self.in_removed_directory("gone")
        (self.state).mkdir(parents=True, exist_ok=True)
        (self.state / "sweep.json").write_text(json.dumps({"removed_age": "soon", "session_removed_age": 0}))
        result = self.tool("sweep", "--live", "--quiet", "--pid", str(victim.pid))
        self.assertEqual(3, result.returncode, result.stdout + result.stderr)
        self.assertIn("the live sweep stopped nothing", result.stderr)
        self.assertTrue(self.alive(victim.pid))
        found = json.loads(self.tool("sweep", "--live", "--json", "--pid", str(victim.pid)).stdout)
        self.assertEqual((False, True), (found["live"], found["live_refused"]))
        self.assertIn("removed_age must be a number", found["settings_error"])

    def test_a_dry_run_over_the_whole_machine_signals_nothing_and_logs_one_line(self):
        self.configure("classes", "removed,orphan,dev-server,memory")
        before = self.processes_now()
        result = self.sweep()
        self.assertIn("dry run: nothing was signalled", result.stdout)
        self.assertEqual(1, len((self.state / "sweep.jsonl").read_text().splitlines()))
        self.assertLessEqual(before - self.processes_now(), set[int](), "no process of the test's was stopped")
        found = self.report("--no-log")
        self.assertFalse(found["live"])
        self.assertTrue(all(i["action"] in ("would-stop", "report", "spared") for i in found["items"]))
        self.assertEqual(1, len((self.state / "sweep.jsonl").read_text().splitlines()), "--no-log")
        self.assertEqual(2, self.tool("sweep", "--live", "--no-log").returncode)
        self.assertEqual(2, self.tool("sweep", "--bogus").returncode)

    def processes_now(self) -> set[int]:
        return {p.pid for p in self.processes if p.poll() is None}

    def test_the_launchd_agent(self):
        found = plistlib.loads(self.tool("sweep", "--plist").stdout.encode())
        self.assertEqual(("com.slotfather.sweep", 3600, True), (found["Label"], found["StartInterval"],
                                                                found["RunAtLoad"]))
        self.assertEqual(["sweep", "--quiet"], found["ProgramArguments"][2:])
        self.assertTrue(found["ProgramArguments"][1].endswith("__main__.py"))
        self.assertEqual(str(self.state), found["EnvironmentVariables"]["SLOTFATHER_DIR"])
        printed = self.tool("sweep", "--plist", "--live", "--dev-servers", "--interval", "1800")
        live = plistlib.loads(printed.stdout.encode())
        self.assertEqual((["sweep", "--quiet", "--live"], 1800),
                         (live["ProgramArguments"][2:], live["StartInterval"]), "a new agent gets no deprecated flag")
        self.assertIn("--dev-servers is deprecated", printed.stderr)

    def test_stats_count_the_sweeps(self):
        self.state.mkdir(parents=True, exist_ok=True)
        lines = [{"v": 1, "at": NOW, "live": False, "found": {"removed": 2, "orphan": 1}, "stopped": {},
                  "failed": 0, "freed_mb": 0},
                 {"v": 1, "at": NOW + 3600, "live": True, "found": {"removed": 2, "orphan": 1, "container": 1},
                  "stopped": {"removed": 2, "orphan": 1}, "failed": 1, "freed_mb": 1200.5}]
        (self.state / "sweep.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines) + "torn")
        result = self.tool("stats", "--json")
        self.assertEqual(0, result.returncode, result.stderr)
        found = json.loads(result.stdout)["sweeps"]
        self.assertEqual((2, 1, {"removed": 2, "orphan": 1, "dev-server": 0}, 1, 1200.5),
                         (found["runs"], found["live"], found["stopped"], found["failed"], found["freed_mb"]))
        text = self.tool("stats").stdout
        self.assertIn("sweeps: 2 (1 live); stopped 2 removed, 1 orphan, 0 dev-server, 1 failed, 1200 MB resident "
                      "freed; the last live run at", text)
        self.assertIn("found 2 removed, 1 orphan, 0 dev-server, 1 container", text)


if __name__ == "__main__":
    unittest.main()
