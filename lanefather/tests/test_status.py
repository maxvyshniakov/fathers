"""The machine-wide status snapshot (lanefather.status) over the project registry (lanefather.registry)."""
from __future__ import annotations

import datetime
import json
import os
import pathlib
import shutil
import subprocess
import sys
from typing import Any

from support import LaneCase, ScratchCase, run_in_process


class StatusScratchTests(ScratchCase):
    def test_a_command_outside_a_repository_registers_nothing(self) -> None:
        outside = self.tmp / "outside"
        outside.mkdir()
        self.lane("list", cwd=outside)
        self.assertFalse(pathlib.Path(self.env["LANEFATHER_REGISTRY"]).exists())

    def test_the_capabilities_advertise_the_snapshot(self) -> None:
        block = json.loads(self.lane("capabilities", "--json"))["dashboard"]
        self.assertEqual(block["snapshot"], {"argv": ["status", "--json"], "versions": [1], "poll": 5})


class StatusTests(LaneCase):
    def status(self) -> dict[str, Any]:
        return json.loads(self.lane("status", "--json", cwd=self.tmp))

    def registry(self) -> dict[str, Any]:
        return json.loads(pathlib.Path(self.env["LANEFATHER_REGISTRY"]).read_text())

    def second_project(self) -> tuple[pathlib.Path, pathlib.Path]:
        """Another repository with its own state directory and a lane of the same id as the first project's."""
        other = self.tmp / "other"
        other.mkdir()
        self.git(other, "init", "-q", "-b", "main")
        self.git(other, "config", "user.name", "Lane Test")
        self.git(other, "config", "user.email", "lane@example.com")
        self.write(
            other,
            ".lanefather.toml",
            f'project = "Other"\nstate_dir = "{self.tmp / "other-state"}"\n[lane]\nspecifier = "optional"\n',
        )
        self.write(other, "lib/api.txt", "foo\n")
        self.git(other, "add", ".")
        self.git(other, "commit", "-qm", "base")
        self.git(other, "remote", "add", "origin", "git@github.com:fixture/other.git")
        environment = dict(self.env)
        del environment["LANEFATHER_STATE"]
        if os.environ.get("LANEFATHER_TEST_PROCESS"):
            subprocess.run([sys.executable, "-m", "lanefather", "start", "a", "--ticket", "7", "--claims", "lib/**"],
                           cwd=other, env=environment, check=True, capture_output=True)
        else:
            code, output = run_in_process(["start", "a", "--ticket", "7", "--claims", "lib/**"], other, environment)
            self.assertEqual(code, 0, output)
        return other, self.tmp / "other-state"

    def test_two_registered_projects_are_reported_and_a_lane_id_in_both_stays_distinct(self):
        worktree = self.created("a", "lib/**")
        self.commit(worktree, {"lib/api.txt": "foo\na\n"})
        self.lane("check", "a")
        _, other_state = self.second_project()
        found = self.status()
        self.assertEqual((found["v"], found["registry"]), (1, self.env["LANEFATHER_REGISTRY"]))
        projects = {project["project"]: project for project in found["projects"]}
        self.assertEqual(set(projects), {"Fixture", "Other"})
        fixture, other = projects["Fixture"], projects["Other"]
        self.assertEqual((fixture["state_dir"], other["state_dir"]), (str(self.state), str(other_state)))
        [mine], [theirs] = fixture["lanes"], other["lanes"]
        self.assertEqual((mine["id"], theirs["id"]), ("a", "a"))
        self.assertEqual((mine["status"], theirs["status"]), ("active", "planned"))
        self.assertEqual((fixture["active"], other["planned"]), (1, 1))
        self.assertEqual(mine["receipt"]["status"], "green")
        self.assertIs(mine["receipt"]["tree_match"], True)
        self.assertEqual(mine["review"], {"status": "not started", "open": 0, "findings": 0})
        self.assertIn("check", mine["logs"])
        self.assertTrue(mine["logs"]["check"].endswith(".log"))
        self.assertEqual(theirs["ticket"], {"number": "7", "url": "https://github.com/fixture/other/issues/7"})
        self.assertEqual(other["repository"], "fixture/other")
        # the main checkout's real path: the project a lane owner names in Spawnfather (fathers#171)
        self.assertEqual((fixture["checkout"], other["checkout"]),
                         (os.path.realpath(self.repo), os.path.realpath(self.tmp / "other")))
        self.assertIsNone(mine["outcome"])
        self.assertIsNone(fixture["gate"])
        self.assertIsInstance(fixture["cap"], int)
        # A new commit on the lane after its receipt: the tree no longer matches.
        self.commit(worktree, {"lib/api.txt": "foo\na\nb\n"})
        again = {project["project"]: project for project in self.status()["projects"]}
        self.assertIs(again["Fixture"]["lanes"][0]["receipt"]["tree_match"], False)

    def test_a_broken_project_gives_an_error_entry_and_an_old_missing_one_is_dropped(self):
        self.start("a", "lib/**")
        other, _ = self.second_project()
        (other / ".lanefather.toml").write_text("this is = not toml [")
        found = {project["project"]: project for project in self.status()["projects"]}
        self.assertEqual(found["Fixture"]["lanes"][0]["id"], "a")
        self.assertIn("error", found["Other"])
        self.assertIn(".lanefather.toml", found["Other"]["error"])
        # Gone for more than 7 days: no longer reported, and the next registration forgets it.
        shutil.rmtree(other)
        registry = self.registry()
        for entry in registry["projects"]:
            if entry["project"] == "Other":
                entry["seen"] = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=8)).strftime(
                    "%Y-%m-%dT%H:%M:%SZ")
        pathlib.Path(self.env["LANEFATHER_REGISTRY"]).write_text(json.dumps(registry))
        self.assertEqual([project["project"] for project in self.status()["projects"]], ["Fixture"])
        self.start("b", "docs/**")
        self.assertEqual([entry["project"] for entry in self.registry()["projects"]], ["Fixture"])

    def test_a_cut_short_record_is_an_error_row_beside_the_healthy_lanes(self):
        self.start("a", "lib/**")
        self.start("b", "docs/**")
        damaged = self.state / "b.json"
        damaged.write_text('{"id": "b", "st')
        [fixture] = self.status()["projects"]
        self.assertEqual([lane["id"] for lane in fixture["lanes"]], ["a"])
        [row] = fixture["damaged"]
        self.assertEqual(row["path"], str(damaged))
        self.assertIn("Restore the record or remove the file", row["error"])
        text = self.lane("status", cwd=self.tmp)
        self.assertIn(f"damaged {damaged}", text)
        self.assertIn("a  planned", text)
        self.assertIn("cut short", self.lane("start", "c", "--ticket", "1", "--claims", "src/**", ok=False))

    def test_status_reads_without_registering_or_writing(self):
        self.lane("status", "--json", cwd=self.repo)
        self.assertFalse(pathlib.Path(self.env["LANEFATHER_REGISTRY"]).exists())
        self.assertFalse(self.state.exists())
        self.assertEqual(self.status()["projects"], [])

    def test_the_newest_batch_gate_is_reported(self):
        self.start("a", "lib/**")
        for sha, status, finished in (("a" * 40, "green", "2026-11-12T01:00:00Z"),
                                      ("b" * 40, "red", "2026-11-12T02:00:00Z")):
            (self.state / f"promote-{sha[:10]}.gate.json").write_text(
                json.dumps({"sha": sha, "status": status, "finished": finished}))
        self.assertEqual(self.status()["projects"][0]["gate"],
                         {"sha": "b" * 40, "status": "red", "at": "2026-11-12T02:00:00Z"})

    def test_status_flags_landed_lanes_older_than_7d_with_worktree_and_spares_fresh_or_reaped(self) -> None:
        old_at = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        fresh_at = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")

        def _mark(lane_id: str, at: str, post_status: str = "green", reaped: bool = False) -> pathlib.Path:
            wt = pathlib.Path(self.created(lane_id, f"lib/{lane_id}.txt"))
            p = self.state / f"{lane_id}.json"
            rec = json.loads(p.read_text())
            rec["status"] = "landed"
            rec["landed"] = {"at": at, "merge": self.tip()}
            rec["post_merge"] = {"status": post_status, "merge": self.tip()}
            if reaped:
                rec["worktree"] = None
                rec["worktree_reaped"] = {"at": fresh_at, "bytes": 1024}
            p.write_text(json.dumps(rec, indent=2) + "\n")
            return wt

        wt_old = _mark("old-unrev", old_at, post_status="green")
        wt_red = _mark("old-red", old_at, post_status="red")
        wt_fresh = _mark("fresh-landed", fresh_at, post_status="green")
        wt_reaped = _mark("old-reaped", old_at, post_status="green", reaped=True)
        wt_naive = _mark("old-naive", "2026-11-01T00:00:00", post_status="green")
        wt_open = _mark("old-open", old_at, post_status="green")
        (self.state / "old-open.review.json").write_text(json.dumps({
            "version": 1,
            "label": "old-open",
            "status": "finished",
            "reviewer": "sol",
            "findings": [{"n": 1, "severity": "P1", "title": "bug", "mark": None}],
        }))
        self.assertTrue(
            wt_old.is_dir() and wt_red.is_dir() and wt_fresh.is_dir()
            and wt_reaped.is_dir() and wt_naive.is_dir() and wt_open.is_dir()
        )

        snap = self.status()
        lanes_by_id = {lane["id"]: lane for lane in snap["projects"][0]["lanes"]}
        self.assertIn("stale_landed", lanes_by_id["old-unrev"])
        self.assertIn("review old-unrev", lanes_by_id["old-unrev"]["stale_landed"]["next"])
        self.assertIn("stale_landed", lanes_by_id["old-red"])
        self.assertIn("smoke old-red --accept", lanes_by_id["old-red"]["stale_landed"]["next"])
        self.assertIn("stale_landed", lanes_by_id["old-open"])
        self.assertIn("review old-open --mark", lanes_by_id["old-open"]["stale_landed"]["next"])
        self.assertNotIn("stale_landed", lanes_by_id["fresh-landed"])
        self.assertNotIn("stale_landed", lanes_by_id["old-reaped"])
        self.assertNotIn("stale_landed", lanes_by_id["old-naive"])

        text = self.lane("status", cwd=self.tmp)
        self.assertIn("stale (10d, worktree):", text)
        self.assertIn("smoke old-red --accept", text)

    def test_note_skips_temp_repos_and_adhoc_overrides_on_default_registry_with_positive_control(self) -> None:
        from unittest import mock

        from lanefather import config, events, registry

        fake_machine = self.tmp / "machine-state"
        fake_machine.mkdir()
        real_state = fake_machine / "lanes"
        real_state.mkdir()
        symlink_state = fake_machine / "lanes-link"
        symlink_state.symlink_to(real_state)
        cfg = config.Config(project="TempRepo", state_dir=str(real_state), path=self.repo / ".lanefather.toml")

        def _state_is_not_temp(p: pathlib.Path) -> bool:
            return p != real_state

        with (
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch.object(events, "machine_dir", return_value=fake_machine),
        ):
            os.environ.pop("LANEFATHER_REGISTRY", None)
            os.environ.pop("LANEFATHER_STATE", None)

            # 1. Temp repo/config skipped even when state_dir is non-temp.
            with mock.patch.object(events, "temporary", side_effect=_state_is_not_temp):
                registry.note(cfg)
            self.assertFalse((fake_machine / "projects.json").exists())

            # 2. Ad-hoc LANEFATHER_STATE override differing from project.state_dir skipped on default registry.
            override_state = fake_machine / "override-lanes"
            override_state.mkdir()
            os.environ["LANEFATHER_STATE"] = str(override_state)
            with mock.patch.object(events, "temporary", return_value=False):
                registry.note(cfg)
            self.assertFalse((fake_machine / "projects.json").exists())

            # 3. Symlink alias pointing to the same configured state_dir is NOT treated as an override (positive control).
            os.environ["LANEFATHER_STATE"] = str(symlink_state)
            with mock.patch.object(events, "temporary", return_value=False):
                registry.note(cfg)
            self.assertTrue((fake_machine / "projects.json").is_file())
            written = registry.read(fake_machine / "projects.json")
            self.assertEqual([e["project"] for e in written], ["TempRepo"])

    def test_note_with_explicit_registry_records_override_and_prunes_dead_entries_on_default(self) -> None:
        from unittest import mock

        from lanefather import config, events, registry

        # 1. Explicit LANEFATHER_REGISTRY records a missing LANEFATHER_STATE override and projects() reports it.
        explicit_reg = self.tmp / "explicit-projects.json"
        missing_override = self.tmp / "not-created-yet"
        cfg = config.Config(project="Explicit", state_dir=str(self.state), path=self.repo / ".lanefather.toml")
        with mock.patch.dict(
            os.environ,
            {"LANEFATHER_REGISTRY": str(explicit_reg), "LANEFATHER_STATE": str(missing_override)},
            clear=False,
        ):
            registry.note(cfg)
            self.assertEqual([e["state_dir"] for e in registry.read(explicit_reg)], [str(missing_override)])
            rows = registry.projects(explicit_reg)
            self.assertEqual(len(rows), 1)
            self.assertIsNone(rows[0][1])
            self.assertIn("not found", rows[0][2] or "")

        # 2. On the default registry, note() actively prunes dead temp and dead overridden entries from projects.json.
        fake_machine = self.tmp / "prune-machine"
        fake_machine.mkdir()
        real_state = fake_machine / "lanes"
        real_state.mkdir()
        live_cfg_dir = self.tmp / "live-prune-proj"
        live_cfg_dir.mkdir()
        live_cfg = live_cfg_dir / ".lanefather.toml"
        live_cfg.write_text(f'project = "Live"\nstate_dir = "{real_state}"\n')
        now_str = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        reg_file = fake_machine / "projects.json"
        reg_file.write_text(json.dumps({
            "v": 1,
            "projects": [
                {
                    "state_dir": "/nonexistent-build-root/tmp/janitor-1/state/lanes",
                    "common_dir": str(live_cfg_dir / ".git"),
                    "config": str(live_cfg),
                    "project": "DeadOverride",
                    "seen": now_str,
                },
                {
                    "state_dir": str(self.tmp / "gone-temp-state"),
                    "common_dir": str(self.tmp / "gone-temp-repo" / ".git"),
                    "config": str(self.tmp / "gone-temp-repo" / ".lanefather.toml"),
                    "project": "DeadTemp",
                    "seen": now_str,
                },
            ],
        }))
        real_cfg = config.Config(project="Live", state_dir=str(real_state), path=self.repo / ".lanefather.toml")

        def _only_tmp_gone(p: pathlib.Path) -> bool:
            return "gone-temp-" in str(p)

        with (
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch.object(events, "machine_dir", return_value=fake_machine),
            mock.patch.object(events, "temporary", side_effect=_only_tmp_gone),
        ):
            os.environ.pop("LANEFATHER_REGISTRY", None)
            os.environ.pop("LANEFATHER_STATE", None)
            registry.note(real_cfg)
        remaining = [e["project"] for e in registry.read(reg_file)]
        self.assertEqual(remaining, ["Live"])

    def test_forgotten_edge_cases_relative_broken_unmounted_and_legitimate_offline(self) -> None:
        from unittest import mock

        from lanefather import events, registry

        now = datetime.datetime.now(datetime.UTC)
        fresh_seen = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        old_seen = (now - datetime.timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%SZ")

        proj_dir = self.tmp / "edge-proj"
        proj_dir.mkdir()
        abs_state = proj_dir / "configured-lanes"
        abs_cfg = proj_dir / ".lanefather.toml"
        abs_cfg.write_text(f'project = "Edge"\nstate_dir = "{abs_state}"\n')

        rel_cfg = proj_dir / "rel.toml"
        rel_cfg.write_text('project = "Rel"\nstate_dir = "lanes"\n')

        broken_cfg = proj_dir / "broken.toml"
        broken_cfg.write_text("not = valid [ toml\n")

        with (
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch.object(events, "temporary", return_value=False),
        ):
            os.environ.pop("LANEFATHER_REGISTRY", None)

            # 1. Legitimate offline/unmounted project whose config exists and matches state_dir: spared even after 7d.
            legit_offline = {
                "state_dir": str(abs_state),
                "common_dir": str(proj_dir / ".git"),
                "config": str(abs_cfg),
                "project": "Edge",
                "seen": old_seen,
            }
            self.assertFalse(registry.forgotten(legit_offline, now))

            # 2. Relative state_dir in config is never misclassified as overridden from another cwd.
            rel_entry = {
                "state_dir": str(proj_dir / "lanes"),
                "common_dir": str(proj_dir / ".git"),
                "config": str(rel_cfg),
                "project": "Rel",
                "seen": fresh_seen,
            }
            self.assertFalse(registry.forgotten(rel_entry, now))

            # 3. Broken TOML with missing state_dir is spared (not misclassified as overridden).
            broken_entry = {
                "state_dir": str(proj_dir / "missing-lanes"),
                "common_dir": str(proj_dir / ".git"),
                "config": str(broken_cfg),
                "project": "Broken",
                "seen": fresh_seen,
            }
            self.assertFalse(registry.forgotten(broken_entry, now))

            # 4. Vanished ad-hoc override under non-volume path drops immediately.
            dead_override = {
                "state_dir": "/nonexistent-build-root/tmp/janitor-123/state/lanes",
                "common_dir": str(proj_dir / ".git"),
                "config": str(abs_cfg),
                "project": "Edge",
                "seen": fresh_seen,
            }
            self.assertTrue(registry.forgotten(dead_override, now))

            # 5. Vanished override on an unmounted /Volumes/<name> keeps the 7-day window.
            unmounted_vol = {
                "state_dir": "/Volumes/definitely-unmounted-lanefather-test/lanes",
                "common_dir": str(proj_dir / ".git"),
                "config": str(abs_cfg),
                "project": "Edge",
                "seen": fresh_seen,
            }
            self.assertFalse(registry.forgotten(unmounted_vol, now))
            self.assertTrue(registry.forgotten({**unmounted_vol, "seen": old_seen}, now))

            # 6. Under explicit LANEFATHER_REGISTRY, dead overridden state_dir is NOT dropped immediately.
            with mock.patch.dict(os.environ, {"LANEFATHER_REGISTRY": str(self.tmp / "custom.json")}, clear=False):
                self.assertFalse(registry.forgotten(dead_override, now))

