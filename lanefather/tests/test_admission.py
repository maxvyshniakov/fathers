"""Lifetime admission at the workflow CLI and explicit Project interface."""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from typing import Any
import unittest
from unittest.mock import patch

from support import FIXTURE_CONFIG, LaneCase, ScratchCase, close_process

from lanefather import admission, config
from lanefather.errors import LaneError
from lanefather.project import Project

PROVIDER_SCRIPT = '''#!/usr/bin/env python3
import json, os, sys, threading
request=json.load(sys.stdin)
if os.environ.get("ADMISSION_HANG"):
    threading.Event().wait()  # never answers: the caller's deadline ends it
host={"cores":{"value":6,"source":"physical"},"memory_gib":{"value":20,"source":"physical"},"load15":{"value":0.1,"source":"physical"}}
host.update(request["sample_overrides"])
answer={"v":1,"kind":"lane-lifetime","policy":"lane-lifetime-v1","available":True,
"scope":request["scope"],"occupied":request["occupied"],"cap_override":request["cap_override"],
"allowed":True,"refusals":[],"cap":int(os.environ.get("ADMISSION_CAP","6")),"derived_cap":int(os.environ.get("ADMISSION_CAP","6")),"cap_source":"derived","warnings":[],
"load_limit":9.0,"sampled_at":1793923200.0,"host":host}
answer["refusals"] = (["cap"] if request["occupied"] >= answer["cap"] else []) + (["load15"] if host["load15"]["value"] > answer["load_limit"] else [])
answer["allowed"] = not answer["refusals"]
answer.update(json.loads(os.environ.get("ADMISSION_PATCH","{}")))
if os.environ.get("ADMISSION_REQUEST_LOG"):
    with open(os.environ["ADMISSION_REQUEST_LOG"],"w") as log: json.dump(request, log)
print(json.dumps(answer))
'''


class AdmissionWireTests(ScratchCase):
    def provider(self, script: str | None = None) -> None:
        cfg = self.write(self.tmp, ".lanefather.toml", FIXTURE_CONFIG + '\n[admission]\nprovider="slotfather"\n')
        self.env["LANEFATHER_CONFIG"] = str(cfg)
        binary = self.tmp / "bin" / "slotfather"
        binary.unlink(missing_ok=True)
        binary.write_text(script or PROVIDER_SCRIPT)
        binary.chmod(0o755)

    def floor_report(self) -> tuple[float, dict[str, Any]]:
        capabilities = json.loads(self.lane("capabilities", "--json"))["host"]["min_disk_gb"]
        settings = json.loads(self.lane("settings", "--json"))
        row = next(item for section in settings["sections"] for item in section["settings"]
                   if item["key"] == "host.min_disk_gb")
        return capabilities, row

    def test_without_the_providers_answer_the_row_says_the_cap_is_unknown(self) -> None:
        self.provider()
        self.env["ADMISSION_PATCH"] = json.dumps({"available": False})
        gb, row = self.floor_report()
        self.assertEqual(gb, 49, "the local cap's floor stands in for the number")
        self.assertNotIn("effective", row, "no applied floor is claimed")
        self.assertIn("auto: cap unknown (lifetime admission unavailable", row["description"])
        self.assertIn("local cap 3 gives 49 GB (10^9) = 40 reserve + 3 x 3.0 GB lane peak", row["description"])

    def test_a_provider_that_never_answers_reports_the_cap_unknown_within_the_reporting_deadline(self) -> None:
        """Review of fathers#163 (P2): capabilities and settings reads ask Slotfather with a deadline inside
        Godfather's (2 s for capabilities, 5 s for a settings call), not start's."""
        self.assertEqual((admission.TIMEOUT, admission.REPORT_TIMEOUT), (5.0, 1.0))
        self.provider()
        self.env["ADMISSION_HANG"] = "1"
        short_report = (contextlib.nullcontext() if os.environ.get("LANEFATHER_TEST_PROCESS")
                        else patch.object(admission, "REPORT_TIMEOUT", 0.2))
        with short_report:
            gb, row = self.floor_report()
        self.assertEqual(gb, 49)
        self.assertIn("auto: cap unknown (lifetime admission unavailable: query timed out); local cap 3 gives 49 GB",
                      row["description"])
        self.assertNotIn("effective", row)
        seen: list[float] = []

        def transport(command: str, request: dict[str, Any], timeout: float = admission.TIMEOUT) -> bytes:
            del command, request
            seen.append(timeout)
            raise TimeoutError("query timed out")

        with patch.dict("os.environ", self.env, clear=True), patch.object(admission, "transport", transport):
            project = config.load(self.tmp / ".lanefather.toml")
            self.assertIn("timed out", admission.start_cap(project, [])[1])
            with self.assertRaises(LaneError):
                admission.evaluate(project, [])
        self.assertEqual(seen, [admission.REPORT_TIMEOUT, admission.TIMEOUT], "start keeps its own deadline")
        self.assertLessEqual(admission.REPORT_TIMEOUT, 1.0)

    def test_missing_provider_and_unknown_configuration_fail_without_a_fallback(self) -> None:
        self.assertEqual("legacy", config.parse({}).admission_provider)
        for raw in ({"provider": "typo"}, {"provider": True}, {"provider": "slotfather", "command": ["checkout.py"]}):
            with self.subTest(raw=raw), self.assertRaises(LaneError):
                config.parse({"admission": raw})
        self.provider()
        self.write(self.state.parent, "queue/queue.toml", '[[lane]]\nid="next"\nticket=2\nclaims=["src/**"]\n')
        project = config.load(self.tmp / ".lanefather.toml")
        with patch.dict("os.environ", {**self.env, "PATH": str(self.tmp / "empty")}, clear=True), \
                self.assertRaisesRegex(LaneError, "slotfather is not on PATH"):
            Project(project).readiness()
        self.assertFalse(self.state.exists())

    def test_valid_invalid_and_whitespace_cap_controls_match_the_wire_contract(self) -> None:
        self.provider()
        self.write(self.state.parent, "queue/queue.toml", '[[lane]]\nid="next"\nticket=2\nclaims=["src/**"]\n')
        project = config.load(self.tmp / ".lanefather.toml")
        for raw, cap, source, warnings in (
                (None, 6, "derived", []), ("", 6, "derived", []),
                ("1", 1, "LANEFATHER_CAP", []), (" 1 ", 1, "LANEFATHER_CAP", []),
                ("01", 1, "LANEFATHER_CAP", []), ("١", 1, "LANEFATHER_CAP", []),
                (" ", 6, "derived", ["invalid_cap_override"]),
                ("0", 6, "derived", ["invalid_cap_override"]),
                ("-1", 6, "derived", ["invalid_cap_override"]),
                ("+1", 6, "derived", ["invalid_cap_override"]),
                ("1.0", 6, "derived", ["invalid_cap_override"]),
                ("typo", 6, "derived", ["invalid_cap_override"]),
                ("²", 6, "derived", ["invalid_cap_override"])):
            with self.subTest(raw=raw):
                self.env.pop("LANEFATHER_CAP", None)
                if raw is not None:
                    self.env["LANEFATHER_CAP"] = raw
                self.env["ADMISSION_PATCH"] = json.dumps({"cap": cap, "cap_source": source, "warnings": warnings})
                with patch.dict("os.environ", self.env, clear=True):
                    snapshot = Project(project).readiness()
                self.assertTrue(snapshot.can_start, snapshot.blocked)
                self.assertEqual(cap, snapshot.cap)
                self.assertIn(source, snapshot.cap_source)
        self.assertFalse(self.state.exists(), "wire controls stay read-only")


class AdmissionTests(LaneCase):
    def test_legacy_readiness_and_registration_allow_exact_load_boundary(self):
        self.env.update(LANEFATHER_LOAD15="9", LANEFATHER_CORES="6")
        self.write(self.state.parent, "queue/queue.toml", '[[lane]]\nid="next"\nticket=2\nclaims=["other/**"]\n')
        project = config.load(self.integration / ".lanefather.toml")
        with patch.dict("os.environ", self.env, clear=True):
            readiness = Project(project).readiness()
        self.assertTrue(readiness.can_start, readiness.blocked)
        self.start("first", "src/**")

    def provider(self, script: str | None = None):
        path = self.integration / ".lanefather.toml"
        path.write_text(path.read_text() + '\n[admission]\nprovider="slotfather"\n')
        binary = self.tmp / "bin" / "slotfather"
        binary.unlink(missing_ok=True)
        binary.write_text(script or PROVIDER_SCRIPT)
        binary.chmod(0o755)

    def test_opt_in_uses_provider_cap_not_duplicate_local_formula(self):
        self.provider()
        self.write(self.state.parent, "queue/queue.toml", '[[lane]]\nid="next"\nticket=2\nclaims=["other/**"]\n')
        with patch.dict("os.environ", self.env, clear=True):
            readiness = Project(config.load(self.integration / ".lanefather.toml")).readiness()
        self.assertEqual(6, readiness.cap, "provider owns policy; local fixture formula would give3")
        self.assertTrue(readiness.can_start, readiness.blocked)
        self.assertFalse(self.state.exists(), "readiness remains read-only")
        self.start("first", "src/**")
        self.assertEqual(6, json.loads(self.lane("list", "--json"))["cap"])
        self.assertIn("cap=6", (self.state / "ledger.log").read_text())


    # fathers#163: the floor capabilities and the settings row report derives from the cap start applies.

    def floor_report(self) -> tuple[float, dict[str, Any]]:
        capabilities = json.loads(self.lane("capabilities", "--json"))["host"]["min_disk_gb"]
        settings = json.loads(self.lane("settings", "--json"))
        row = next(item for section in settings["sections"] for item in section["settings"]
                   if item["key"] == "host.min_disk_gb")
        return capabilities, row

    def test_the_reported_floor_derives_from_the_providers_cap_as_start_does(self):
        self.provider()  # Slotfather's cap is 6; the local formula gives 3 (49 GB)
        gb, row = self.floor_report()
        self.assertEqual((gb, row["effective"]), (58, 58))
        self.assertIn("auto: 58 GB (10^9) = 40 reserve + 6 x 3.0 GB lane peak", row["description"])
        self.env["LANEFATHER_DISK_FREE_GB"] = "55"
        self.assertIn("under the floor of 58 GB (10^9) = 40 reserve + 6 x 3.0 GB lane peak",
                      self.start("first", "src/**", ok=False))

    def test_corrupt_registry_cannot_be_bypassed_with_force(self):
        self.state.mkdir(parents=True)
        (self.state / "unknown.json").write_text("not JSON")
        output = self.start("first", "src/**", extra=("--force-reason", "override"), ok=False)
        self.assertIn("unreadable", output)
        self.assertFalse((self.state / "first.json").exists())

    def test_slotfather_load_refusal_is_advisory_for_registration(self):
        self.provider()
        self.env.update(ADMISSION_CAP="1", LANEFATHER_LOAD15="25")
        self.write(self.state.parent, "queue/queue.toml", '[[lane]]\nid="next"\nticket=2\nclaims=["lib/**"]\n')
        with patch.dict("os.environ", self.env, clear=True):
            readiness = Project(config.load(self.integration / ".lanefather.toml")).readiness()
        self.assertTrue(readiness.can_start, readiness.blocked)

        output = self.lane("next", "--start", "--create")
        self.assertIn("load15 is 25.0, above the advisory limit of 9.0", output)
        self.assertIn("Checks may wait for a Slotfather slot.", output)
        self.assertEqual(self.record("next")["overrides"], [])
        self.assertIn("the cap is 1", self.start("blocked", "other/**", ok=False))

    def test_check_uses_slot_admission_at_high_load_while_start_succeeds(self):
        self.env.update(LANEFATHER_LOAD15="25", LANEFATHER_CORES="6")
        worktree = self.created("loaded", "lib/loaded.txt")
        self.commit(worktree, {"lib/loaded.txt": "ok\n"})
        self.env["FAKE_SLOTFATHER_BUSY"] = "1"
        blocked = self.lane("check", "loaded", "--wait", "1", ok=False)
        self.assertIn("slot", blocked.lower())
        del self.env["FAKE_SLOTFATHER_BUSY"]
        self.lane("check", "loaded")
        self.assertEqual(json.loads((self.state / "loaded.receipt.json").read_text())["status"], "green")
        log_entries = [json.loads(line)["command"] for line in (self.tmp / "slotfather.log").read_text().splitlines() if line]
        self.assertIn("advise", log_entries)

    def test_known_refusals_are_audited_but_claims_remain_non_bypassable(self):
        self.provider()
        self.env["ADMISSION_CAP"] = "1"
        self.start("first", "src/**")
        # Under the derived floor (fathers#157): 40 GB reserve + a cap of 1 x 3 GB.
        self.env.update(LANEFATHER_DISK_FREE_GB="20", LANEFATHER_LOAD15="9.01")
        output = self.start("blocked", "other/**", ok=False)
        self.assertIn("the cap is 1", output)
        self.assertIn("free disk is 20 GB (10^9), under the floor of 43 GB", output)
        self.assertNotIn("load15", output)
        self.start("forced", "other/**", extra=("--force-reason", "owner decision"))
        audit = self.record("forced")["overrides"][0]
        self.assertEqual("owner decision", audit["reason"])
        self.assertEqual(2, len(audit["refusals"]))
        output = self.start("collision", "src/**", extra=("--force-reason", "owner decision"), ok=False)
        self.assertIn("claims overlap lane first", output)
        self.assertFalse((self.state / "collision.json").exists())

    def test_wrong_or_mismatched_response_is_unavailable_even_with_force(self):
        self.provider()
        for change in ({"v":2}, {"available":False}, {"scope":"wrong"}, {"occupied":True},
                       {"allowed":True,"refusals":["cap"]}, {"cap":True},
                       {"cap_override":{"value":"3","source":"other"}}, {"cap_source":"untrusted"},
                       {"host":{"cores":{"value":1,"source":"different"}}}):
            with self.subTest(change=change):
                self.env["ADMISSION_PATCH"] = json.dumps(change)
                output = self.start("bad", "src/**", extra=("--force-reason", "override"), ok=False)
                self.assertIn("lifetime admission unavailable", output)
                self.assertFalse((self.state / "bad.json").exists())

    def test_concurrent_last_place_is_serialized_by_the_store_lock(self):
        self.provider()
        self.env["ADMISSION_CAP"] = "1"
        commands = [[sys.executable,"-m","lanefather","start",name,"--ticket","2","--base","integrate/q",
                     "--claims",name+"/**"] for name in ("first","second")]
        children = [subprocess.Popen(argv,cwd=self.integration,env=self.env,stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE,text=True) for argv in commands]
        for child in children:
            self.addCleanup(close_process, child)
        results = [child.communicate(timeout=15) for child in children]
        self.assertEqual([0,1],sorted(child.returncode for child in children),results)
        records = list(self.state.glob("*.json"))
        self.assertEqual(1,len(records))


    def test_transport_failure_and_resource_bounds_never_register(self):
        self.assertEqual(admission.TIMEOUT, 5.0)
        self.assertEqual(admission.ask.__defaults__, (5.0,))
        scripts = {
            "bad-json": "print('{')",
            "duplicate": "print('{\"v\":1,\"v\":1}')",
            "deep": "print('['*2000)",
            "stdout-limit": "import sys; sys.stdout.write('x'*100000)",
            "stderr-limit": "import sys; sys.stderr.write('x'*100000)",
            "nonzero": "import sys; sys.exit(75)",
            "timeout": "import time; time.sleep(30)",
            "descendant-pipe": "import subprocess,sys; subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'])",
        }
        self.provider()

        @contextlib.contextmanager
        def short_timeout() -> Any:
            if os.environ.get("LANEFATHER_TEST_PROCESS"):
                yield
                return
            previous_defaults = admission.ask.__defaults__
            admission.ask.__defaults__ = (0.25,)
            try:
                with patch.object(admission, "TIMEOUT", 0.25):
                    yield
            finally:
                admission.ask.__defaults__ = previous_defaults

        with short_timeout():
            for name, script in scripts.items():
                with self.subTest(name=name):
                    binary = self.tmp / "bin" / "slotfather"
                    binary.unlink(missing_ok=True)
                    binary.write_text("#!/usr/bin/env python3\n" + script + "\n")
                    binary.chmod(0o755)
                    output = self.lane("start", name, "--ticket", "404", "--base", "integrate/q", "--claims", "src/**",
                                       "--force-reason", "override", ok=False, timeout=10)
                    self.assertIn("lifetime admission unavailable", output)
                    if name in ("timeout", "descendant-pipe"):
                        self.assertIn("query timed out", output)
                    self.assertNotIn("Traceback", output)
                    self.assertFalse((self.state / (name + ".json")).exists())

    def test_alias_provenance_and_conflicts_use_the_explicit_project(self):
        self.provider()
        path = self.integration / ".lanefather.toml"
        text = path.read_text()
        path.write_text('legacy_env_prefix="OLD_"\n'+text)
        del self.env["LANEFATHER_CORES"]
        self.env["OLD_CORES"] = "6"
        self.env["ADMISSION_REQUEST_LOG"] = str(self.tmp / "request.json")
        self.start("first", "src/**")
        request = json.loads((self.tmp / "request.json").read_text())
        self.assertEqual({"value":6,"source":"OLD_CORES"},request["sample_overrides"]["cores"])
        self.env["LANEFATHER_CORES"] = "12"
        output = self.start("conflict", "other/**", ok=False)
        self.assertIn("differ",output)
        self.assertFalse((self.state / "conflict.json").exists())

    @unittest.skipUnless(os.environ.get("LANEFATHER_TEST_SLOTFATHER_ARGV"), "optional exact-source cross-repo acceptance")
    def test_exact_slotfather_source_readiness_start_next_lifecycle_and_force(self):
        argv = json.loads(os.environ["LANEFATHER_TEST_SLOTFATHER_ARGV"])
        self.provider("#!/usr/bin/env python3\nimport os,sys\nos.execv("+repr(argv[0])+", "+repr(argv)+"+sys.argv[1:])\n")
        self.env.update(LANEFATHER_CORES="12", LANEFATHER_MEMORY_GB="32", LANEFATHER_LOAD15="18",
                        SLOTFATHER_CORES="1",SLOTFATHER_MEMORY_GIB="4",SLOTFATHER_LOADAVG="999")
        self.write(self.state.parent,"queue/queue.toml",'[[lane]]\nid="next"\nticket=2\nclaims=["next/**"]\n')
        project = config.load(self.integration / ".lanefather.toml")
        with patch.dict("os.environ",self.env,clear=True):
            snapshot = Project(project).readiness()
        self.assertTrue(snapshot.can_start,snapshot.blocked)
        self.assertEqual(6,snapshot.cap)
        self.start("planned","planned/**")
        self.start("active","active/**",extra=("--create",))
        for status in ("landed","released","done"):
            (self.state / (status+".json")).write_text(json.dumps({"id":status,"status":status,"claims":[]}))
        self.env["LANEFATHER_CAP"]="2"
        with patch.dict("os.environ",self.env,clear=True):
            snapshot = Project(project).readiness()
        self.assertEqual({"planned","active"},{r["id"] for r in snapshot.planned_or_active})
        self.assertFalse(snapshot.can_start)
        self.assertIn("LANEFATHER_CAP",snapshot.cap_source)
        self.assertIn("refused",self.lane("next","--start",ok=False))
        self.lane("next","--start","--force-reason","owner decision")
        self.assertEqual(1,len(self.record("next")["overrides"][0]["refusals"]))
        self.env["LANEFATHER_CAP"]="typo"
        with patch.dict("os.environ",self.env,clear=True):
            self.assertEqual(6,Project(project).readiness().cap)


    def test_invalid_status_cannot_silently_undercount(self):
        self.state.mkdir(parents=True)
        (self.state / "unknown.json").write_text(json.dumps({"id":"unknown","status":"typo"}))
        output = self.start("first","src/**",extra=("--force-reason","override"),ok=False)
        self.assertIn("invalid identity or status",output)
        self.assertFalse((self.state / "first.json").exists())

    def test_duplicate_registry_status_cannot_hide_occupancy_or_claims(self):
        self.provider()
        self.write(self.state.parent, "queue/queue.toml", '[[lane]]\nid="next"\nticket=2\nclaims=["src/**"]\n')
        self.state.mkdir(parents=True)
        record = self.state / "existing.json"
        ambiguous = '{"id":"existing","status":"active","status":"done","claims":["src/**"]}'
        record.write_text(ambiguous)
        project = config.load(self.integration / ".lanefather.toml")
        with patch.dict("os.environ", self.env, clear=True), self.assertRaisesRegex(LaneError, "unreadable"):
            Project(project).readiness()
        output = self.start("first", "src/**", extra=("--force-reason", "owner decision"), ok=False)
        self.assertIn("unreadable", output)
        self.assertFalse((self.state / "first.json").exists())
        self.assertEqual(ambiguous, record.read_text())

    def test_provider_cannot_ignore_an_explicit_cap_even_with_force(self):
        self.provider()
        self.start("first", "first/**")
        self.env["LANEFATHER_CAP"] = "1"
        output = self.start("ignored", "other/**", extra=("--force-reason", "owner decision"), ok=False)
        self.assertIn("lifetime admission unavailable", output)
        self.assertFalse((self.state / "ignored.json").exists())

    def test_wrong_override_source_cap_or_warnings_are_technical_not_forceable(self):
        self.provider()
        for index, (raw, cap, source, warnings) in enumerate((
                ("1", 1, "LANEFATHER_CAP", ["invalid_cap_override"]),
                ("1", 1, "derived", []), ("1", 1, "OTHER_CAP", []),
                ("1", 6, "LANEFATHER_CAP", []),
                ("typo", 6, "LANEFATHER_CAP", ["invalid_cap_override"]),
                ("typo", 6, "derived", []), (" ", 6, "derived", []),
                ("", 6, "derived", ["invalid_cap_override"]),
                (None, 6, "derived", ["invalid_cap_override"]))):
            with self.subTest(raw=raw, cap=cap, source=source, warnings=warnings):
                self.env.pop("LANEFATHER_CAP", None)
                if raw is not None:
                    self.env["LANEFATHER_CAP"] = raw
                self.env["ADMISSION_PATCH"] = json.dumps({"cap": cap, "cap_source": source, "warnings": warnings})
                lane_id = f"invalid-override-{index}"
                output = self.start(lane_id, "src/**", extra=("--force-reason", "owner decision"), ok=False)
                self.assertIn("lifetime admission unavailable", output)
                self.assertFalse((self.state / f"{lane_id}.json").exists())

    def test_provider_counts_this_projects_lanes_and_reads_the_projects_cap(self):
        """fathers#149: the query's occupied count is this repository's; the project's [admission] cap is its
        override when the environment sets none."""
        self.provider()
        path = self.integration / ".lanefather.toml"
        path.write_text(path.read_text() + "cap = 2\n")
        self.state.mkdir(parents=True)
        (self.state / "elsewhere.json").write_text(json.dumps({
            "id": "elsewhere", "ticket": "1", "branch": "lane/elsewhere", "base": "main", "claims": ["src/**"],
            "after": [], "common_dir": str(self.tmp / "other" / ".git"), "worktree": None, "status": "planned"}))
        self.env["ADMISSION_REQUEST_LOG"] = str(self.tmp / "request.json")
        self.env["ADMISSION_PATCH"] = json.dumps({"cap": 2, "cap_source": ".lanefather.toml [admission] cap"})
        self.start("first", "src/**")
        request = json.loads((self.tmp / "request.json").read_text())
        self.assertEqual(request["occupied"], 0)
        self.assertEqual(request["cap_override"], {"value": "2", "source": ".lanefather.toml [admission] cap"})
        self.assertIn("cap=2 (slotfather .lanefather.toml [admission] cap; derived: 6)",
                      (self.state / "ledger.log").read_text())
        self.lane("list")
        self.assertEqual(json.loads((self.tmp / "request.json").read_text())["occupied"], 1)
        for raw in (0, -1, True, "2", 1.5):
            with self.subTest(raw=raw), self.assertRaisesRegex(LaneError, r"\[admission\] cap"):
                config.parse({"admission": {"cap": raw}})
        self.assertEqual(config.parse({"admission": {"cap": 4}}).lane_cap, 4)
