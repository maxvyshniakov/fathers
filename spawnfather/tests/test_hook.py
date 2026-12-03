"""What each lifecycle event asks for, decided without running anything."""
from __future__ import annotations

import time
from typing import List, Optional

from support import Case, as_entry

from spawnfather import hook, leftovers


class PlanTests(Case):
    def entry(self, entry_id: str, agent: Optional[str] = None, keep: str = "owner", session: str = "s1",
              expires: Optional[float] = None, state: str = "running", auto: Optional[str] = None) -> None:
        self.store.save(as_entry({"id": entry_id, "state": state, "keep": keep, "created": time.time(),
                         "expires": expires or time.time() + 3600, "auto": auto,
                         "owner": {"kind": "claude", "session": session, "agent": agent}}))

    def test_subagent_stop_reaps_only_when_that_agent_owns_something_not_kept(self):
        self.entry("j1", agent="a1", keep="session")
        self.assertIsNone(hook.plan({"hook_event_name": "SubagentStop", "session_id": "s1", "agent_id": "a1"},
                                    self.store))
        self.entry("j2", agent="a1")
        self.assertEqual(["reap", "--owner", "s1", "--agent", "a1", "--lifecycle", "SubagentStop",
                          "--reason", "subagent-stop", "--quiet", "--via", "hook"],
                         hook.plan({"hook_event_name": "SubagentStop", "session_id": "s1", "agent_id": "a1"},
                                   self.store))

    def test_a_subagent_turn_with_only_auto_owned_background_tasks_starts_no_reap(self):
        self.entry("j1", agent="a1", auto="background")
        self.assertIsNone(hook.plan({"hook_event_name": "SubagentStop", "session_id": "s1", "agent_id": "a1"},
                                    self.store))

    def test_session_end_reaps_the_sessions_entries(self):
        self.entry("j1", session="s2")
        self.assertIsNone(hook.plan({"hook_event_name": "SessionEnd", "session_id": "s1"}, self.store))
        self.entry("j2", keep="session")
        for reason in ("prompt_input_exit", "logout", "clear", "bypass_permissions_disabled"):
            with self.subTest(reason=reason):
                plan = hook.plan({"hook_event_name": "SessionEnd", "session_id": "s1", "reason": reason}, self.store)
                self.assertEqual(["reap", "--owner", "s1"], (plan or [])[:3])
        missing = hook.plan({"hook_event_name": "SessionEnd", "session_id": "s1"}, self.store)
        self.assertEqual(["reap", "--owner", "s1"], (missing or [])[:3])

    def test_session_end_with_other_schedules_if_owner_dead_reap_without_recording_end(self):
        self.entry("j1", keep="session")
        spawned: List[List[str]] = []
        payload = {"hook_event_name": "SessionEnd", "session_id": "s1", "reason": "other"}
        expected = ["reap", "--owner", "s1", "--lifecycle", "SessionEnd", "--if-owner-dead",
                    "--reason", "session-end (other)", "--quiet", "--via", "hook"]
        self.assertEqual(expected, hook.plan(payload, self.store))
        self.assertEqual(expected, hook.handle(payload, self.store, spawn=spawned.append))
        self.assertEqual(1, len(spawned))
        self.assertIsNone(leftovers.ended(self.store, "s1"))

    def test_session_end_with_transient_or_invalid_reason_does_not_reap_or_record_end(self):
        self.entry("j1", keep="session")
        for reason in ("resume", "", 123, True, ["other"]):
            with self.subTest(reason=reason):
                spawned: List[List[str]] = []
                payload = {"hook_event_name": "SessionEnd", "session_id": "s1", "reason": reason}
                self.assertIsNone(hook.plan(payload, self.store))
                self.assertIsNone(hook.handle(payload, self.store, spawn=spawned.append))
                self.assertEqual([], spawned)
                self.assertIsNone(leftovers.ended(self.store, "s1"))

    def test_stop_is_a_turn_end_and_reaps_only_expired_entries(self):
        self.entry("j1")
        self.assertIsNone(hook.plan({"hook_event_name": "Stop", "session_id": "s1"}, self.store))
        self.entry("j2", expires=time.time() - 1)
        self.assertIn("--expired", hook.plan({"hook_event_name": "Stop", "session_id": "s1"}, self.store) or [])

    def test_pre_tool_use_claims_only_commands_that_name_spawnfather_or_junkfather(self):
        spawned: List[List[str]] = []
        for idx, command in enumerate(("ls -la", "spawnfather own -- vite", "junkfather own -- vite")):
            hook.handle({"hook_event_name": "PreToolUse", "session_id": "s1", "tool_use_id": f"t{idx}",
                         "agent_id": "a1", "tool_name": "Bash", "tool_input": {"command": command}}, self.store,
                        spawn=spawned.append)
        claims = sorted(p.name for p in (self.state / "claims" / "s1").iterdir())
        self.assertEqual(["t1.json", "t2.json"], claims)
        self.assertEqual([], spawned)

    def test_a_reap_runs_detached(self):
        self.entry("j1", agent="a1")
        spawned: List[List[str]] = []
        hook.handle({"hook_event_name": "SubagentStop", "session_id": "s1", "agent_id": "a1"}, self.store,
                    spawn=spawned.append)
        self.assertEqual(1, len(spawned))
        self.assertEqual(["reap", "--owner", "s1", "--agent", "a1"], spawned[0][3:8])

    def test_pre_tool_use_spawns_browser_watch_for_foreground_agent_browser_call(self):
        spawned: List[List[str]] = []
        emitted: List[object] = []
        payload = {
            "hook_event_name": "PreToolUse", "session_id": "s1", "tool_use_id": "t1",
            "agent_id": "a1", "agent_type": "Explore", "cwd": str(self.tmp), "tool_name": "Bash",
            "tool_input": {"command": "agent-browser --session pinprobe open https://example.com"},
        }
        hook.handle(payload, self.store, spawn=spawned.append, emit=emitted.append)
        self.assertEqual([], emitted)
        self.assertEqual(1, len(spawned))
        args = spawned[0][3:]
        self.assertEqual("browser-watch", args[0])
        self.assertIn("pinprobe", args)
        self.assertIn("--owner-session", args)
        self.assertIn("s1", args)
        self.assertIn("--agent", args)
        self.assertIn("a1", args)
        self.assertIn("--agent-type", args)
        self.assertIn("Explore", args)

    def test_pre_tool_use_touches_existing_browser_entry_and_skips_close_and_background(self):
        browser_dir = self.tmp / "no-agent-browser"
        now = time.time()
        self.store.save(as_entry({
            "id": "jbrow01", "state": "running", "keep": "session", "created": now - 600, "ttl": 1800.0,
            "expires": now + 1200.0, "auto": "browser", "browser_session": "pinprobe",
            "browser_dir": str(browser_dir),
            "owner": {"kind": "claude", "session": "s1", "agent": "a1"},
        }))
        spawned: List[List[str]] = []
        # Close call does not touch expires and spawns nothing
        hook.handle({
            "hook_event_name": "PreToolUse", "session_id": "s1", "tool_use_id": "t1", "tool_name": "Bash",
            "tool_input": {"command": "agent-browser --session pinprobe close"},
        }, self.store, spawn=spawned.append)
        self.assertEqual([], spawned)
        self.assertAlmostEqual(now + 1200.0, self.loaded("jbrow01")["expires"], delta=1.0)

        # Active call touches expires without spawning a second watcher or writing entry.extended
        hook.handle({
            "hook_event_name": "PreToolUse", "session_id": "s1", "tool_use_id": "t2", "tool_name": "Bash",
            "tool_input": {"command": "agent-browser --session pinprobe snapshot"},
        }, self.store, spawn=spawned.append)
        self.assertEqual([], spawned)
        self.assertGreater(self.loaded("jbrow01")["expires"], now + 1700.0)
        self.assertFalse((self.state / "events.jsonl").exists())

        # Background call rewritten by background.rewrite does not spawn browser-watch
        emitted: List[object] = []
        hook.handle({
            "hook_event_name": "PreToolUse", "session_id": "s1", "tool_use_id": "t3", "tool_name": "Bash",
            "tool_input": {"command": "agent-browser --session other open https://example.com",
                           "run_in_background": True},
        }, self.store, spawn=spawned.append, emit=emitted.append)
        self.assertEqual(1, len(emitted))
        self.assertEqual([], spawned)

    def test_foreground_browser_entry_survives_subagent_stop_and_reaps_at_session_end(self):
        self.entry("jbrow02", agent="a1", keep="session", auto="browser")
        self.assertIsNone(hook.plan({"hook_event_name": "SubagentStop", "session_id": "s1", "agent_id": "a1"},
                                    self.store))
        plan = hook.plan({"hook_event_name": "SessionEnd", "session_id": "s1", "reason": "logout"}, self.store)
        self.assertEqual(["reap", "--owner", "s1"], (plan or [])[:3])
        other = hook.plan({"hook_event_name": "SessionEnd", "session_id": "s1", "reason": "other"}, self.store)
        self.assertIn("--if-owner-dead", other or [])
