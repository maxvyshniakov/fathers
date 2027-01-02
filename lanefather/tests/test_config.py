"""Unit tests for `lanefather.config` parsing and validation."""
from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any
import unittest

PACKAGE = Path(__file__).resolve().parent.parent
if str(PACKAGE) not in sys.path:
    sys.path.insert(0, str(PACKAGE))

from lanefather import config  # noqa: E402
from lanefather.errors import LaneError  # noqa: E402


class ConfigTests(unittest.TestCase):
    def test_defaults_and_review_required(self) -> None:
        default = config.parse({})
        self.assertEqual(default.promoted, ("dev", "main"))
        self.assertEqual(default.stamp_file, "verified-trees")
        self.assertEqual(default.review_stamp_file, "reviewed-trees")
        self.assertFalse(default.review_required)

        req = config.parse({"review": {"required": True}, "gate": {"review_stamp_file": "rev-stamps"}})
        self.assertTrue(req.review_required)
        self.assertEqual(req.review_stamp_file, "rev-stamps")

        with self.assertRaises(LaneError):
            config.parse({"review": {"required": "yes"}})

    def test_declarative_checks_steps_and_cycle_detection(self) -> None:
        cfg = config.parse({
            "checks": {
                "steps": [
                    {"name": "lint", "command": ["ruff", "check"], "cheap": True},
                    {"name": "test", "command": ["pytest"], "needs": ["lint"]},
                ],
                "canary": ["lint"],
                "smoke": ["lint"],
                "slots": 2,
            }
        })
        self.assertTrue(cfg.uses_builtin_verify)
        self.assertEqual([s.name for s in cfg.check_steps], ["lint", "test"])

        with self.assertRaises(LaneError):
            config.parse({
                "checks": {
                    "steps": [
                        {"name": "a", "command": ["true"], "needs": ["b"]},
                        {"name": "b", "command": ["true"], "needs": ["a"]},
                    ]
                }
            })

        with self.assertRaises(LaneError):
            config.parse({
                "checks": {
                    "verify": "verify.sh",
                    "steps": [{"name": "a", "command": ["true"]}],
                }
            })

    def test_per_push_steps_stay_apart_from_the_steps_that_verify_a_tree(self) -> None:
        def parse(scan: dict[str, object], **checks: object) -> config.Config:
            lint: dict[str, object] = {"name": "lint", "command": ["ruff"]}
            return config.parse({"checks": {"steps": [lint, {"name": "scan", "command": ["gitleaks"], **scan}], **checks}})

        cfg = parse({"per_push": True})
        self.assertEqual([s.name for s in cfg.tree_steps], ["lint"])
        self.assertEqual([s.name for s in cfg.push_steps], ["scan"])
        self.assertEqual(parse({}).push_steps, ())

        refused: list[tuple[dict[str, object], dict[str, object], str]] = [
            ({"per_push": 1}, {}, "per_push must be a boolean"),
            ({"per_push": "true"}, {}, "per_push must be a boolean"),
            ({"per_push": True, "inputs": ["src/**"]}, {}, "takes no inputs"),
            ({"per_push": True, "needs": ["lint"]}, {}, "never run together"),
            ({"per_push": True}, {"canary": ["scan"]}, "canary cannot name"),
            ({"per_push": True}, {"smoke": ["scan"]}, "smoke cannot name"),
        ]
        for scan, checks, message in refused:
            with self.subTest(scan=scan, checks=checks), self.assertRaisesRegex(LaneError, message):
                parse(scan, **checks)
        with self.assertRaisesRegex(LaneError, "never run together"):
            config.parse({"checks": {"steps": [
                {"name": "scan", "command": ["gitleaks"], "per_push": True},
                {"name": "lint", "command": ["ruff"], "needs": ["scan"]},
            ]}})
        with self.assertRaisesRegex(LaneError, "without per_push"):
            config.parse({"checks": {"steps": [{"name": "scan", "command": ["gitleaks"], "per_push": True}]}})

    def test_fast_names_steps_or_suites_that_verify_a_tree(self) -> None:
        steps: list[dict[str, Any]] = [
            {"name": "types", "command": ["true"], "suite": "static"}, {"name": "unit", "command": ["true"]},
            {"name": "secrets", "command": ["true"], "per_push": True},
        ]
        for fast in (["types"], ["static", "unit"]):
            self.assertEqual(config.parse({"checks": {"steps": steps, "fast": fast}}).check_fast, tuple(fast))
        self.assertEqual(config.parse({"checks": {"verify": "v.mjs", "fast": "verify"}}).check_fast, ("verify",))
        self.assertEqual(config.parse({"checks": {"steps": steps}}).check_fast, ())
        self.assertEqual(config.parse({"checks": {"steps": steps, "no_rerun": ["static"]}}).check_no_rerun, ("static",))
        # A `verify` script reports whatever ids it likes, such as a URI-encoded suite or two words.
        ids = ("verify:oracle%20tests", "slotfather tests")
        self.assertEqual(config.parse({"checks": {"verify": "v.mjs", "no_rerun": list(ids)}}).check_no_rerun, ids)
        for checks, gate, why in (
            ({"verify": "v.mjs", "no_rerun": [" "]}, {}, "no_rerun takes check ids or suites"),
            ({"steps": steps, "no_rerun": ["verify:oracle%20tests"]}, {}, "no_rerun takes step or suite names"),
            ({"steps": steps, "no_rerun": ["laws"]}, {}, "no_rerun names no step or suite that verifies a tree: 'laws'"),
            ({"steps": steps, "fast": ["lint"]}, {}, "no step or suite that verifies a tree: 'lint'"),
            ({"steps": steps, "fast": ["secrets"]}, {}, "no step or suite that verifies a tree: 'secrets'"),
            ({"verify": "v.mjs", "fast": ["a,b"]}, {}, "'a,b'"),
            ({"verify": "v.mjs", "fast": ["verify"]}, {"stamp_tool": "scripts/stamp"}, "stamp_tool"),
        ):
            with self.subTest(why=why), self.assertRaisesRegex(LaneError, why):
                config.parse({"checks": checks, "gate": gate})

    def test_not_with_names_other_known_steps_that_no_direct_need_keeps_apart(self) -> None:
        def parse(**extra: Mapping[str, object]) -> config.Config:
            return config.parse({"checks": {"steps": [
                {"name": name, "command": ["true"], **extra.get(name, {})} for name in ("build", "pg", "web", "e2e")
            ]}})

        one_side = parse(e2e={"needs": ["build"], "not_with": ["pg", "pg"]})
        self.assertEqual([s.not_with for s in one_side.check_steps], [(), (), (), ("pg",)])
        both_sides = parse(e2e={"not_with": ["pg"]}, pg={"not_with": ["e2e"]})
        self.assertEqual([s.not_with for s in both_sides.check_steps], [(), ("e2e",), (), ("pg",)])
        parse(e2e={"needs": ["build"], "not_with": ["pg"]}, pg={"needs": ["build"]})  # a shared need joins nothing

        through_web: dict[str, dict[str, object]] = {"web": {"needs": ["pg"]}, "e2e": {"needs": ["web"]}}
        parse(**{**through_web, "e2e": {"needs": ["web"], "not_with": ["pg"]}})  # `--checks pg,e2e` leaves `web` out
        parse(**through_web, pg={"not_with": ["e2e"]})
        refused: list[tuple[dict[str, dict[str, object]], str]] = [
            ({"e2e": {"not_with": 3}}, "not_with must be a string or a list of strings"),
            ({"e2e": {"not_with": [""]}}, "e2e: not_with entries must be valid step names"),
            ({"e2e": {"not_with": ["e2e"]}}, "e2e: not_with cannot name the step itself"),
            ({"e2e": {"not_with": ["nope"]}}, "e2e: not_with unknown step 'nope'"),
            ({"e2e": {"needs": ["pg"], "not_with": ["pg"]}},
             "e2e: not_with 'pg' adds nothing: e2e needs pg, which already keeps them apart"),
            ({"e2e": {"needs": ["pg"]}, "pg": {"not_with": ["e2e"]}},
             "pg: not_with 'e2e' adds nothing: e2e needs pg, which already keeps them apart"),
        ]
        for extra, message in refused:
            with self.subTest(extra=extra), self.assertRaisesRegex(LaneError, message):
                parse(**extra)

    def test_a_step_declares_its_test_report_as_a_path_in_the_worktree_and_a_format(self) -> None:
        def parse(*reports: object) -> config.Config:
            return config.parse({"checks": {"steps": [
                {"name": f"s{n}", "command": ["true"], "report": report} for n, report in enumerate(reports)
            ]}})

        cfg = parse({"path": "./out//junit.xml", "format": "junit"}, {"path": "out/v.json", "format": "vitest-json"})
        self.assertEqual([step.report for step in cfg.check_steps], [
            config.StepReport("out/junit.xml", "junit"), config.StepReport("out/v.json", "vitest-json"),
        ])
        self.assertIsNone(config.parse({"checks": {"steps": [{"name": "a", "command": ["true"]}]}})
                          .check_steps[0].report)
        for bad in (
            "out/junit.xml", None, ["junit"], {}, {"path": "a.xml"}, {"format": "junit"},
            {"path": 3, "format": "junit"}, {"path": "a.xml", "format": True}, {"path": "a.xml", "format": "tap"},
            {"path": "a.xml", "format": "junit", "glob": "x"},
            *({"path": path, "format": "junit"} for path in ("", " ", ".", "/tmp/a.xml", "../a.xml", "a/../../b", "a\0b",
                                                             "a\\b")),
        ):
            with self.subTest(report=bad), self.assertRaises(LaneError):
                parse(bad)
        with self.assertRaisesRegex(LaneError, "each step needs its own"):
            parse({"path": "out/a.xml", "format": "junit"}, {"path": "./Out/A.xml", "format": "junit"})

    def test_unknown_keys_refused_and_legacy_sections_tolerated(self) -> None:
        with self.assertRaises(LaneError):
            config.parse({"promote": {"afer": ["echo"]}})
        with self.assertRaises(LaneError):
            config.parse({"mystery_top_key": 1})

        # Legacy top-level sections from older repos are tolerated without crashing.
        cfg = config.parse({
            "project": "legacy",
            "coding_standards": "AGENTS.md",
            "admission": {"provider": "slotfather"},
        })
        self.assertEqual(cfg.project, "legacy")

    def test_legacy_review_keys_are_ignored_and_status_succeeds(self) -> None:
        import json
        import subprocess
        import sys

        tmp = Path(tempfile.mkdtemp(prefix="lanefather-legacy-review-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        toml_path = tmp / ".lanefather.toml"
        toml_path.write_text(
            'project = "legacy-repo"\n'
            "[review]\n"
            'blocks = ["P1", "P2"]\n'
            'panel = ["carbon", "fable"]\n'
            "panel_required = true\n"
            'start = "manual"\n'
            "[review.classes]\n"
            'none = ["docs/**"]\n'
            "max_lines = 50\n",
            encoding="utf-8",
        )
        cfg = config.load(toml_path)
        self.assertEqual(cfg.project, "legacy-repo")
        self.assertFalse(cfg.review_required)

        env = {k: v for k, v in os.environ.items() if not k.startswith(("LANEFATHER_", "STRAYLIGHT_"))}
        env["PYTHONPATH"] = str(PACKAGE)
        env["HOME"] = str(tmp)
        env["LANEFATHER_REGISTRY"] = str(tmp / "projects.json")
        env["LANEFATHER_EVENTS"] = str(tmp / "events.jsonl")
        res = subprocess.run(
            [sys.executable, "-m", "lanefather", "--config", str(toml_path), "status", "--json"],
            cwd=tmp,
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout)["v"], 1)

    def test_promote_install_deploy_and_tickets(self) -> None:
        cfg = config.parse({
            "promote": {
                "branches": ["dev", "main"],
                "install": [{"name": "inst", "argv": ["python3", "install.py"], "lease": {"slots": 1, "priority": "interactive"}}],
                "deploy": [{"name": "dep", "argv": ["python3", "install.py", "--deploy", "{host}"]}],
            },
            "tickets": {
                "release_comment": True,
                "repo": "owner/repo",
                "umbrella": [10, "other/proj#20"],
            },
        })
        self.assertEqual(len(cfg.install), 1)
        assert cfg.install[0].lease is not None
        self.assertEqual(cfg.install[0].lease.slots, 1)
        self.assertTrue(cfg.tickets.release_comment)
        self.assertEqual(cfg.tickets.umbrella, ("10", "other/proj#20"))

    def test_a_malformed_character_range_in_a_checks_glob_is_refused_with_its_key(self) -> None:
        step = {"name": "unit", "command": ["true"]}
        cases: list[tuple[dict[str, object], str]] = [
            ({"inert": ["docs/**", "src/[z-a].py"]}, r"\[checks\] inert"),
            ({"runner": ["src/[z-a].py"]}, r"\[checks\] runner"),
            ({"steps": [{**step, "inputs": ["src/[z-a].py"]}]}, r"\[checks\.steps:unit\] inputs"),
        ]
        for checks, key in cases:
            with self.subTest(key=key), self.assertRaisesRegex(LaneError, key + r".*src/\[z-a\]\.py"):
                config.parse({"checks": {"steps": [step], **checks}})
        # Brackets are literal in `[gate]`, so there is no range to be wrong.
        self.assertEqual(config.parse({"gate": {"md_source": ["notes/[z-a]"]}}).md_source, ("notes/[z-a]",))

    def test_load_from_file_and_env_lookup(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="lanefather-cfg-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        path = tmp / ".lanefather.toml"
        path.write_text('project = "demo"\n[gate]\nmd_source = ["release-notes/**"]\n', encoding="utf-8")
        cfg = config.load(path)
        self.assertEqual(cfg.project, "demo")
        self.assertEqual(cfg.md_source, ("release-notes/**",))
        self.assertIsNone(cfg.env("NONEXISTENT_KEY_XYZ"))
        os.environ["LANEFATHER_TEST_KEY_ABC"] = "ok"
        self.addCleanup(os.environ.pop, "LANEFATHER_TEST_KEY_ABC", None)
        self.assertEqual(cfg.env("TEST_KEY_ABC"), "ok")


if __name__ == "__main__":
    unittest.main()
