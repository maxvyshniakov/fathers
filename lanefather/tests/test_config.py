"""Tests of a project's seams (lanefather.config) and the seams to other tools: slotfather (lanefather.slots), the
[done] stop_inside (lanefather.lifetimes) and the review role of models.toml (lanefather.review)."""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import tempfile
import textwrap
import unittest
import unittest.mock

from support import FIXTURE_CONFIG

from lanefather import config, lifetimes, promote, review, reviewer, settings, slots, state, verify
from lanefather.errors import LaneError


class ConfigCase(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="lanefather-config-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.cfg = config.DEFAULT
        patcher = unittest.mock.patch.dict(os.environ, {k: v for k, v in os.environ.items()
                                                        if not k.startswith(("LANEFATHER_", "STRAYLIGHT_", "SLOTFATHER_"))
                                                        and k != "CLAUDE_CODE_SESSION_ID"},
                                           clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def use(self, text: str) -> config.Config:
        path = self.tmp / ".lanefather.toml"
        path.write_text(textwrap.dedent(text))
        self.cfg = config.load(path)
        return self.cfg


class ConfigTests(ConfigCase):
    def test_step_leases_require_explicit_valid_cost_and_request_fields(self):
        head = '[[promote.install]]\nname="build"\nargv=["build.sh"]\n'
        for lease, message in (("true", "lease must be a table"),
                               ("{}", "slots must be"),
                               ("{slots=true}", "slots must be"),
                               ("{slots=0}", "slots must be"),
                               ("{slots=-1}", "slots must be"),
                               ('{slots="many"}', "slots must be"),
                               ('{slots=1,priority="urgent"}', "priority must be"),
                               ("{slots=1,ticket=42}", "ticket must be a string"),
                               ('{slots=1,ticket=""}', "ticket must be a short"),
                               ('{slots=1,clas="batch"}', "unknown keys clas")):
            with self.subTest(lease=lease), self.assertRaisesRegex(LaneError, message):
                self.use(head + f"lease={lease}\n")
        current = self.use(head + 'lease={slots="all",priority="batch",ticket="682"}\n')
        self.assertEqual(current.install[0].lease, config.Lease("all", "batch", "682"))

    def test_a_project_without_the_file_gets_the_defaults(self):
        current = config.load(None)
        self.assertEqual((current.command, current.verify, current.plan_module, current.install),
                         ("lanefather", "verify.sh", "", ()))
        self.assertEqual((current.promoted, current.worktrees_root, current.lane_targets, current.cache_partitions,
                          current.cache_depfiles, current.target_label, current.toolchain_name),
                         (("dev", "main"), ".claude/worktrees", (), "", ("debug/*.d", "release/*.d"),
                          "Cargo target", "Rust toolchain"))
        self.assertEqual(current.specifier, "required")
        self.assertIsNone(current.review_start)
        self.assertEqual(state.Store(current).prog, "lanefather")

    def test_project_policy_keys_override_defaults_and_reject_invalid_values(self):
        cfg = self.use("""\
            [checks]
            toolchain_name = "Node toolchain"
            [lane]
            worktrees_root = ".worktrees"
            target_label = "Build cache"
            cache_depfiles = ["build/*.d"]
            [promote]
            branches = ["main"]
            """)
        self.assertEqual(cfg.promoted, ("main",))
        self.assertEqual(cfg.worktrees_root, ".worktrees")
        self.assertEqual(cfg.target_label, "Build cache")
        self.assertEqual(cfg.cache_depfiles, ("build/*.d",))
        self.assertEqual(cfg.toolchain_name, "Node toolchain")
        for bad, msg in (('[promote]\nbranches = []\n', "branches takes one or more"),
                         ('[promote]\nbranches = ["-bad"]\n', "branches takes one or more"),
                         ('[lane]\nworktrees_root = "  "\n', "worktrees_root must be a non-empty string"),
                         ('[lane]\ncache_depfiles = [""]\n', r"\[lane\] cache_depfiles takes non-empty patterns")):
            with self.subTest(bad=bad), self.assertRaisesRegex(LaneError, msg):
                self.use(bad)

    def test_the_fixture_config_names_every_seam(self):
        current = self.use(FIXTURE_CONFIG)
        self.assertEqual(current.plan_module, "tools/verification_plan.py")
        self.assertEqual([step.name for step in current.install], ["install", "check-installed"])
        self.assertEqual(current.deploy[1].env, (("STRAYLIGHT_LINK_PACKAGE", "{package}"),))
        self.assertEqual(current.after_promote, ("python3", "tools/after-promote.py", "{sha}", "--source", "promote {short}"))
        self.assertEqual(current.queue_name, "the #347 queue")

    def test_a_setting_reads_lanefather_first_then_the_alias_then_the_legacy_prefix(self):
        current = self.use("""\
            legacy_env_prefix = "STRAYLIGHT_LANE_"
            [env]
            LANEFATHER_LOAD_THROTTLE = "STRAYLIGHT_LOAD_WAIT"
            """)
        os.environ.update(STRAYLIGHT_LANE_CAP="5", STRAYLIGHT_LOAD_WAIT="1")
        self.assertEqual(current.lookup("CAP"), ("STRAYLIGHT_LANE_CAP", "5"))
        self.assertEqual(current.env("LOAD_THROTTLE"), "1")
        os.environ["LANEFATHER_CAP"] = "5"
        self.assertEqual(current.lookup("CAP"), ("LANEFATHER_CAP", "5"))
        self.assertEqual(current.env_names("LOAD_THROTTLE"), "LANEFATHER_LOAD_THROTTLE or STRAYLIGHT_LOAD_WAIT "
                                                             "or STRAYLIGHT_LANE_LOAD_THROTTLE")
        self.assertIsNone(current.env("RERUNS"))

    def test_two_names_of_one_setting_never_split(self):
        # Review of #648, finding 3: lanefather and the tools that read only the legacy names must not read two state
        # directories or queues.
        current = self.use("""\
            legacy_env_prefix = "STRAYLIGHT_LANE_"
            shared_env = ["STATE"]
            """)
        os.environ.update(LANEFATHER_STATE="/a", STRAYLIGHT_LANE_STATE="/b")
        with self.assertRaises(LaneError) as raised:
            current.env("STATE")
        self.assertIn("LANEFATHER_STATE='/a' and STRAYLIGHT_LANE_STATE='/b' differ", str(raised.exception))
        os.environ["STRAYLIGHT_LANE_STATE"] = "/a"
        self.assertEqual(current.env("STATE"), "/a")
        del os.environ["STRAYLIGHT_LANE_STATE"]
        with self.assertRaises(LaneError) as raised:
            current.env("STATE")
        self.assertIn("LANEFATHER_STATE is set, but STRAYLIGHT_LANE_STATE is not", str(raised.exception))
        # A setting no other tool reads may go by the new name alone.
        os.environ["LANEFATHER_MODELS"] = "/m.toml"
        self.assertEqual(current.env("MODELS"), "/m.toml")

    def test_a_malformed_config_is_refused_with_its_key(self):
        for text, words in (('[checks]\nverify = 3\n', "verify must be a string"),
                            ('unclaimed = [1]\n', "unclaimed must be a string or a list of strings"),
                            ('[gc]\nafter_remove_report = 1\n', "after_remove_report must be a boolean"),
                            ('[gc]\ndirs = [1]\n', "dirs must be a string or a list of strings"),
                            ('[gc]\nbranches = [""]\n', "[gc] branches takes non-empty patterns"),
                            ('[gc]\ncollect_uncommitted_sessions = "yes"\n',
                             "collect_uncommitted_sessions must be a boolean"),
                            ('[gc]\nlog_max_age_days = -1\n', "[gc] log_max_age_days must be a non-negative integer"),
                            ('[gc]\nlog_max_age_days = true\n', "[gc] log_max_age_days must be a non-negative integer"),
                            ('[gc]\nlog_max_age_days = "14"\n', "[gc] log_max_age_days must be a non-negative integer"),
                            ('[gc]\nlog_max_mb = -5\n', "[gc] log_max_mb must be a non-negative integer"),
                            ('[gc]\nlog_max_mb = false\n', "[gc] log_max_mb must be a non-negative integer"),
                            ('[gc]\nlog_max_mb = 1.5\n', "[gc] log_max_mb must be a non-negative integer"),
                            ('[[promote.install]]\nargv = ["x"]\n', "needs a name and an argv"),
                            ('checks = "x"\n', "[checks] must be a table"),
                            ('[env]\nLANEFATHER_X = 1\n', "[env] maps"),
                            ('verify = [\n', "Invalid value"),
                            # Review of #648, finding 4: a typo drops a seam without a word unless refused.
                            ('[promote]\nafer = ["x"]\n', "[promote] has unknown keys afer"),
                            ('projcet = "x"\n', "has unknown keys projcet"),
                            ('[[promote.install]]\nname = "i"\nargv = ["x"]\nenvv = {}\n',
                             "[promote.install] has unknown keys envv"),
                            ('[review]\nstart = "always"\n', "[review] start must be 'auto' or 'manual'"),
                            ('[review]\nstart = 1\n', "[review] start must be 'auto' or 'manual'"),
                            ('[review]\nstart = ""\n', "[review] start must be 'auto' or 'manual'")):
            with self.subTest(text), self.assertRaises(LaneError) as raised:
                self.use(text)
            self.assertIn(words, str(raised.exception))

    def test_review_start_in_toml_overrides_saved_settings_and_is_read_only(self):
        os.environ["LANEFATHER_SETTINGS"] = str(self.tmp / "settings.json")
        manual_cfg = self.use('[review]\nstart = "manual"\n')
        doc = settings.document(manual_cfg)
        review_rows = {
            item["key"]: item
            for section in doc["sections"]
            if section["id"] == "review"
            for item in section["settings"]
        }
        row = review_rows["review.start"]
        self.assertEqual(row["value"], "manual")
        self.assertEqual(row["source"], f"{config.CONFIG_NAME} [review] start")
        self.assertFalse(row["writable"])

        with self.assertRaises(settings.SettingError) as raised:
            settings.knob_for("review.start", manual_cfg)
        self.assertEqual(raised.exception.code, settings.READ_ONLY)
        self.assertIn(f"{config.CONFIG_NAME} [review] start", str(raised.exception))

        # Environment variable still takes precedence over [review] start in .lanefather.toml.
        os.environ["LANEFATHER_REVIEW_START"] = "auto"
        env_doc = settings.document(manual_cfg)
        env_row = next(
            item
            for section in env_doc["sections"]
            if section["id"] == "review"
            for item in section["settings"]
            if item["key"] == "review.start"
        )
        self.assertEqual(env_row["value"], "auto")
        self.assertEqual(env_row["source"], "env LANEFATHER_REVIEW_START")
        self.assertFalse(env_row["writable"])

        # Without [review] start or env, the setting remains writable.
        del os.environ["LANEFATHER_REVIEW_START"]
        default_cfg = self.use("")
        default_row = next(
            item
            for section in settings.document(default_cfg)["sections"]
            if section["id"] == "review"
            for item in section["settings"]
            if item["key"] == "review.start"
        )
        self.assertEqual(default_row["value"], "manual")
        self.assertEqual(default_row["source"], "default")
        self.assertTrue(default_row["writable"])
        self.assertTrue(review.review_start_manual(default_cfg))
        self.assertEqual(settings.knob_for("review.start", default_cfg).key, "review.start")

        # [review] start = "auto" overrides the "manual" default and is read-only.
        auto_cfg = self.use('[review]\nstart = "auto"\n')
        auto_row = next(
            item
            for section in settings.document(auto_cfg)["sections"]
            if section["id"] == "review"
            for item in section["settings"]
            if item["key"] == "review.start"
        )
        self.assertEqual(auto_row["value"], "auto")
        self.assertEqual(auto_row["source"], f"{config.CONFIG_NAME} [review] start")
        self.assertFalse(auto_row["writable"])
        self.assertFalse(review.review_start_manual(auto_cfg))

        # Whitespace-padded " auto " agrees between settings.document and review_start_manual.
        os.environ["LANEFATHER_REVIEW_START"] = " auto "
        padded_row = next(
            item
            for section in settings.document(manual_cfg)["sections"]
            if section["id"] == "review"
            for item in section["settings"]
            if item["key"] == "review.start"
        )
        self.assertEqual(padded_row["value"], "auto")
        self.assertEqual(padded_row["source"], "env LANEFATHER_REVIEW_START")
        self.assertFalse(review.review_start_manual(manual_cfg))

        # Blank env behaves as unset in both settings.document and review_start_manual/source.
        os.environ["LANEFATHER_REVIEW_START"] = "   "
        blank_row = next(
            item
            for section in settings.document(auto_cfg)["sections"]
            if section["id"] == "review"
            for item in section["settings"]
            if item["key"] == "review.start"
        )
        self.assertEqual(blank_row["value"], "auto")
        self.assertEqual(blank_row["source"], f"{config.CONFIG_NAME} [review] start")
        self.assertFalse(review.review_start_manual(auto_cfg))
        self.assertEqual(review.review_start_source(default_cfg), "lanefather settings review.start=manual")

        # Invalid env does not silently override [review] start = "auto" or claim =manual.
        os.environ["LANEFATHER_REVIEW_START"] = "automatic"
        self.assertFalse(review.review_start_manual(auto_cfg))
        self.assertEqual(review.review_start_source(default_cfg), "lanefather settings review.start=manual")

    def test_gc_patterns_default_to_agent_lane_claude_and_codex_worktrees(self):
        default = config.Config()
        self.assertEqual(default.gc_dirs, ("agent-*", "lane-*", "t3-*", ".claude/worktrees/*"))
        self.assertEqual(default.gc_roots, ())
        self.assertFalse(default.gc_collect_uncommitted_sessions)
        self.assertIn("node_modules", default.gc_disposable)
        self.assertEqual(default.gc_branches, ("worktree-agent-*", "lane/*", "claude/*", "codex/*", "t3/*"))
        self.assertEqual((default.gc_log_max_age_days, default.gc_log_max_mb), (14, 256))
        found = self.use('[gc]\nroots = ["~/.t3/worktrees/{repo}"]\ndirs = "agent-*"\nbranches = []\n'
                         'log_max_age_days = 7\nlog_max_mb = 64\n')
        self.assertEqual(found.gc_roots, ("~/.t3/worktrees/{repo}",))
        self.assertEqual((found.gc_dirs, found.gc_branches), (("agent-*",), ()))
        self.assertEqual((found.gc_log_max_age_days, found.gc_log_max_mb), (7, 64))
        disabled = self.use('[gc]\nlog_max_age_days = 0\nlog_max_mb = 0\n')
        self.assertEqual((disabled.gc_log_max_age_days, disabled.gc_log_max_mb), (0, 0))
        for bad in ('[gc]\nroots = [""]\n', '[gc]\nroots = ["   "]\n', '[gc]\nroots = [1]\n'):
            with self.subTest(bad=bad), self.assertRaises(LaneError):
                self.use(bad)

    def test_find_reads_the_repository_top_or_lanefather_config(self):
        repo = self.tmp / "repo"
        (repo / "sub").mkdir(parents=True)
        os.system(f"git init -q {repo}")
        self.assertIsNone(config.find(repo / "sub"))
        (repo / ".lanefather.toml").write_text('command = "tools/lane"\n')
        found = config.find(repo / "sub")
        self.assertEqual(found and found.resolve(), (repo / ".lanefather.toml").resolve())
        os.environ["LANEFATHER_CONFIG"] = str(self.tmp / "elsewhere.toml")
        self.assertEqual(config.find(repo), self.tmp / "elsewhere.toml")


class SlotPriorityTests(ConfigCase):
    """lanefather#24: a project or an orchestrator lowers its runs' Slotfather priority without code changes. First
    wins: LANEFATHER_PRIORITY_<PHASE>, LANEFATHER_PRIORITY, [slots.priority] <phase>, [slots.priority] default,
    the built-in."""

    PROJECT = '[slots.priority]\ndefault = "batch"\ngate = "normal"\n'

    def test_the_built_in_priorities_apply_when_nothing_sets_one(self):
        cfg = self.use("")
        self.assertEqual({phase: found["priority"] for phase, found in slots.priorities(cfg).items()},
                         {"check": "normal", "post-merge": "interactive", "gate": "interactive",
                          "rerun": "interactive", "perf": "batch"})
        self.assertEqual({found["source"] for found in slots.priorities(cfg).values()}, {"built-in"})

    def test_the_projects_default_applies_to_every_phase_it_does_not_name(self):
        cfg = self.use('[slots.priority]\ndefault = "batch"\n')
        self.assertEqual(slots.phase_priority("post-merge", project=cfg),
                         ("batch", ".lanefather.toml [slots.priority] default"))

    def test_the_projects_phase_key_applies_to_that_phase(self):
        cfg = self.use('[slots.priority]\nrerun = "normal"\n')
        self.assertEqual(slots.phase_priority("rerun", project=cfg),
                         ("normal", ".lanefather.toml [slots.priority] rerun"))
        self.assertEqual(slots.phase_priority("gate", project=cfg), ("interactive", "built-in"))

    def test_lanefather_priority_applies_to_every_phase(self):
        cfg = self.use("")
        os.environ["LANEFATHER_PRIORITY"] = "batch"
        self.assertEqual({phase: (found["priority"], found["source"]) for phase, found in slots.priorities(cfg).items()},
                         {phase: ("batch", "LANEFATHER_PRIORITY") for phase in slots.PHASES})

    def test_a_phase_variable_applies_to_that_phase_only(self):
        cfg = self.use("")
        os.environ.update(LANEFATHER_PRIORITY_GATE="batch", LANEFATHER_PRIORITY_POST_MERGE="normal")
        self.assertEqual(slots.phase_priority("gate", project=cfg), ("batch", "LANEFATHER_PRIORITY_GATE"))
        self.assertEqual(slots.phase_priority("post-merge", project=cfg), ("normal", "LANEFATHER_PRIORITY_POST_MERGE"))
        self.assertEqual(slots.phase_priority("check", project=cfg), ("normal", "built-in"))

    def test_the_legacy_prefix_names_the_same_setting(self):
        cfg = self.use('legacy_env_prefix = "STRAYLIGHT_LANE_"\n')
        os.environ["STRAYLIGHT_LANE_PRIORITY"] = "batch"
        self.assertEqual(slots.phase_priority("check", project=cfg), ("batch", "STRAYLIGHT_LANE_PRIORITY"))

    def test_precedence_is_phase_variable_variable_phase_key_default_built_in(self):
        cfg = self.use(self.PROJECT)
        os.environ.update(LANEFATHER_PRIORITY_GATE="interactive", LANEFATHER_PRIORITY="batch")
        steps: list[tuple[str, str]] = []
        for unset in ("LANEFATHER_PRIORITY_GATE", "LANEFATHER_PRIORITY", None):
            steps.append(slots.phase_priority("gate", project=cfg))
            if unset:
                del os.environ[unset]
        steps.append(slots.phase_priority("check", project=cfg))
        cfg = self.use("")
        steps.append(slots.phase_priority("check", project=cfg))
        self.assertEqual(steps, [("interactive", "LANEFATHER_PRIORITY_GATE"), ("batch", "LANEFATHER_PRIORITY"),
                                 ("normal", ".lanefather.toml [slots.priority] gate"),
                                 ("batch", ".lanefather.toml [slots.priority] default"), ("normal", "built-in")])

    def test_an_empty_variable_is_unset(self):
        cfg = self.use(self.PROJECT)
        os.environ.update(LANEFATHER_PRIORITY="", LANEFATHER_PRIORITY_GATE="")
        self.assertEqual(slots.phase_priority("gate", project=cfg), ("normal", ".lanefather.toml [slots.priority] gate"))

    def test_an_invalid_value_or_phase_is_a_clear_error(self):
        for text, message in (('[slots.priority]\ngate = "urgent"\n', r"gate = 'urgent' is not a Slotfather priority"),
                              ("[slots.priority]\ngate = 1\n", "is not a Slotfather priority"),
                              ('[slots.priority]\ngates = "batch"\n', r"\[slots.priority\] has unknown keys gates"),
                              ('[slots]\npriority = "batch"\n', "must be a table of phase = priority"),
                              ('[slots]\nprio = {}\n', r"\[slots\] has unknown keys prio")):
            with self.subTest(text=text), self.assertRaisesRegex(LaneError, message):
                self.use(text)
        cfg = self.use("")
        os.environ["LANEFATHER_PRIORITY"] = "low"
        with self.assertRaisesRegex(LaneError, r"LANEFATHER_PRIORITY='low' is not a Slotfather priority; "
                                               "use interactive, normal, batch"):
            slots.phase_priority("check", project=cfg)
        os.environ["LANEFATHER_PRIORITY"] = "batch"
        os.environ["LANEFATHER_PRIORITY_SMOKE"] = "batch"
        with self.assertRaisesRegex(LaneError, "LANEFATHER_PRIORITY_SMOKE names no phase"):
            slots.phase_priority("check", project=cfg)

    def test_the_request_carries_the_priority_and_its_source(self):
        cfg = self.use('[checks]\nslot_env = "STRAYLIGHT_SLOT"\n[slots.priority]\ndefault = "batch"\n')
        environment = verify.verify_env("post-merge-a", "post-merge", project=cfg, lane="a")
        self.assertEqual(environment["STRAYLIGHT_SLOT_PRIORITY"], "batch")
        self.assertEqual(json.loads(environment["STRAYLIGHT_SLOT_META"]),
                         {"lane": "a", "phase": "post-merge",
                          "lanefather.priority": "batch (.lanefather.toml [slots.priority] default)"})
        os.environ["LANEFATHER_PRIORITY_RERUN"] = "normal"
        store = state.Store(cfg, directory=self.tmp / "state")
        with unittest.mock.patch.object(slots, "command", return_value="/bin/slotfather"):
            rerun = verify.Run(
                self.tmp,
                verify.Selection.checks(["native-check"]),
                "lane-a-alone",
                "rerun",
                2,
                store=store,
                lease=verify.Lease(wait=30, kind="rerun"),
            )
        self.assertEqual(rerun.argv[rerun.argv.index("--priority") + 1], "normal")
        self.assertIn("lanefather.priority=normal (LANEFATHER_PRIORITY_RERUN)", rerun.argv)

    def test_a_promote_step_lease_takes_the_gates_priority_unless_it_names_its_own(self):
        current = self.use('[[promote.install]]\nname="build"\nargv=["build.sh"]\nlease={slots=1}\n'
                           '[[promote.install]]\nname="pinned"\nargv=["pin.sh"]\n'
                           'lease={slots=1,priority="interactive"}\n')
        build, pinned = current.install
        self.assertIsNone(build.lease and build.lease.priority)
        self.assertEqual(promote.step_priority(build, current), ("normal", "built-in"))
        os.environ["LANEFATHER_PRIORITY_GATE"] = "batch"
        self.assertEqual(promote.step_priority(build, current), ("batch", "LANEFATHER_PRIORITY_GATE"))
        self.assertEqual(promote.step_priority(pinned, current), ("interactive", "step pinned lease"))


class SeamTests(ConfigCase):
    def test_verify_queues_itself_with_the_projects_slot_variables(self):
        cfg = self.use('[checks]\nslot_env = "STRAYLIGHT_SLOT"\n')
        environment = slots.queue_environment(
            "lane-a", "interactive", ticket="42", project=cfg, lane="a", phase="check", empty=""
        )
        self.assertEqual(environment, {"STRAYLIGHT_SLOT_LABEL": "lane-a", "STRAYLIGHT_SLOT_PRIORITY": "interactive", "STRAYLIGHT_SLOT_TICKET": "42",
                                       "STRAYLIGHT_SLOT_META": '{"lane": "a", "phase": "check"}',
                                       "STRAYLIGHT_SLOT_YIELDABLE": ""})
        with self.assertRaises(ValueError):
            slots.queue_environment("lane-a", "urgent", project=cfg)

    def test_a_lease_wraps_the_command_once(self):
        self.use("")
        with unittest.mock.patch.object(slots, "command", return_value="/bin/slotfather"):
            argv = slots.wrap("all", "rerun", ["verify.sh"], wait=30, meta={"lane": "a"}, priority="interactive", ticket="42")
            self.assertEqual(argv, ["/bin/slotfather", "run", "-n", "all", "--label", "rerun", "--meta", "lane=a",
                                    "--priority", "interactive", "--ticket", "42", "--wait", "30", "--", "verify.sh"])
            os.environ.update(SLOTFATHER_LEASE="/lease", SLOTFATHER_COUNT="2")
            self.assertEqual(slots.wrap("all", "rerun", ["verify.sh"]), ["verify.sh"])
            self.assertEqual(slots.lease_count(), 2)

    def test_priority_and_ticket_cannot_be_serialized_as_metadata(self):
        self.use("")
        for key in ("class", "priority", "ticket"):
            with self.assertRaisesRegex(ValueError, "request field"):
                slots.clean_meta({key: "normal"})

    def test_done_stop_inside_is_a_boolean_and_the_old_process_scan_hook_asks_for_it(self):
        # fathers#171: Spawnfather stops what a lane left; [hooks] process_scan, which did, is deprecated.
        self.assertFalse(lifetimes.stop_inside(self.use("")))
        self.assertTrue(lifetimes.stop_inside(self.use("[done]\nstop_inside = true\n")))
        self.assertFalse(lifetimes.stop_inside(self.use('[done]\nstop_inside = false\n[hooks]\nprocess_scan = "x.py"\n')))
        with unittest.mock.patch("sys.stderr") as stderr:
            self.assertTrue(lifetimes.stop_inside(self.use('[hooks]\nprocess_scan = "tools/scan.py"\n')))
        self.assertIn("[hooks] process_scan is deprecated", "".join(c.args[0] for c in stderr.write.call_args_list))
        with self.assertRaisesRegex(LaneError, r"\[done\] stop_inside must be a boolean"):
            self.use('[done]\nstop_inside = "yes"\n')

    def test_the_review_models_come_from_the_review_role_of_models_toml(self):
        cfg = self.use("")
        models = self.tmp / "models.toml"
        models.write_text(textwrap.dedent("""\
            schema = 1
            [models.opus]
            id = "claude-opus-9"
            cli = "claude"
            [models.carbon]
            id = "gemini-9-carbon"
            cli = "antigravity"
            [roles.review]
            choices = [
              { model = "carbon", effort = "high", note = "primary" },
              { model = "opus", effort = "low" },
              { model = "opus", effort = "medium" },
            ]
            """))
        os.environ["LANEFATHER_MODELS"] = str(models)
        runner = reviewer.Reviewer(cfg)
        self.assertEqual([(m.alias, m.id, m.effort, m.note) for m in runner.choices],
                         [("carbon", "gemini-9-carbon", "high", "primary"), ("opus", "claude-opus-9", "low", None),
                          ("opus", "claude-opus-9", "medium", None)])
        self.assertEqual((runner.effort, runner.models["opus"].effort), ("high", "low"))
        models.write_text("schema = 1\n")
        self.assertEqual(reviewer.Reviewer(cfg).choices, list(reviewer.DEFAULTS))
        os.environ["LANEFATHER_MODELS"] = str(self.tmp / "missing.toml")
        self.assertEqual(reviewer.Reviewer(cfg).choices, list(reviewer.DEFAULTS))

    def test_checks_min_slots_parses_and_rejects_invalid_entries(self):
        cfg = self.use('[checks.min_slots]\n"browser:*" = 2\nlib = 3\ndefault = 2\n')
        self.assertEqual(cfg.min_slots, (("browser:*", 2), ("default", 2), ("lib", 3)))
        for bad in ('[checks]\nmin_slots = 2\n', '[checks.min_slots]\n"browser:*" = 0\n',
                    '[checks.min_slots]\n"browser:*" = -1\n', '[checks.min_slots]\n"browser:*" = 1.5\n',
                    '[checks.min_slots]\n"browser:*" = "2"\n', '[checks.min_slots]\n"browser:*" = true\n',
                    '[checks.min_slots]\n"" = 2\n', '[checks.min_slots]\n"   " = 2\n'):
            with self.subTest(bad=bad), self.assertRaises(LaneError):
                self.use(bad)

    def test_declarative_check_steps_parse_validate_and_reject_invalid_configs(self):
        # Omitting [[checks.steps]] keeps existing defaults 100% unchanged.
        plain = self.use("")
        self.assertFalse(plain.uses_builtin_verify)
        self.assertFalse(plain.verify_explicit)
        self.assertEqual(plain.verify, "verify.sh")
        self.assertEqual(plain.check_steps, ())

        # Valid declarative configuration.
        cfg = self.use("""\
            [checks]
            inert = ["README.md", "docs/**"]
            runner = [".githooks/**"]
            canary = ["typecheck"]
            smoke = ["typecheck", "test"]
            slots = 3
            worker_memory = 0.8
            prepare = ["python3", "-c", "pass"]

            [[checks.steps]]
            name = "typecheck"
            command = ["python3", "-c", "pass"]
            inputs = ["src/**", "pyproject.toml"]
            cheap = true
            memory = 0.4
            timeout = 60

            [[checks.steps]]
            name = "test"
            command = ["python3", "-m", "unittest"]
            needs = ["typecheck"]
            suite = "unit"
            """)
        self.assertTrue(cfg.uses_builtin_verify)
        self.assertFalse(cfg.verify_explicit)
        self.assertEqual(cfg.check_inert, ("README.md", "docs/**"))
        self.assertEqual(cfg.check_runner, (".githooks/**",))
        self.assertEqual(cfg.check_canary, ("typecheck",))
        self.assertEqual(cfg.check_smoke, ("typecheck", "test"))
        self.assertEqual(cfg.check_slots, 3)
        self.assertEqual(cfg.check_worker_memory, 0.8)
        self.assertEqual(cfg.check_prepare, ("python3", "-c", "pass"))
        self.assertEqual(len(cfg.check_steps), 2)
        tc, tst = cfg.check_steps
        self.assertEqual(tc.suite, "typecheck")
        self.assertTrue(tc.cheap)
        self.assertEqual(tc.memory, 0.4)
        self.assertEqual(tc.timeout, 60.0)
        self.assertEqual(tst.inputs, ("**",))
        self.assertEqual(tst.needs, ("typecheck",))
        self.assertEqual(tst.suite, "unit")

        # Empty inputs = [] is allowed (full/dep-only step).
        dep_only = self.use("""\
            [[checks.steps]]
            name = "all"
            command = ["true"]
            inputs = []
            """)
        self.assertEqual(dep_only.check_steps[0].inputs, ())

        # Mutual exclusion between explicit [checks] verify and declarative keys.
        for bad, msg in (
            ('[checks]\nverify = "verify.sh"\ninert = ["README.md"]\n', "cannot combine custom 'verify'"),
            ('[checks]\nverify = "verify.sh"\n[[checks.steps]]\nname = "a"\ncommand = ["true"]\n',
             "cannot combine custom 'verify'"),
            ('[checks]\nsteps = []\n', "non-empty array of tables"),
            ('[[checks.steps]]\nname = "bad name"\ncommand = ["true"]\n', "must match"),
            ('[[checks.steps]]\nname = "a,b"\ncommand = ["true"]\n', "must match"),
            ('[[checks.steps]]\nname = "dup"\ncommand = ["true"]\n[[checks.steps]]\nname = "dup"\ncommand = ["true"]\n',
             "duplicate step name"),
            ('[[checks.steps]]\nname = "a"\ncommand = []\n', "non-empty list of strings"),
            ('[[checks.steps]]\nname = "a"\ncommand = ["true"]\nneeds = ["a"]\n', "cannot depend on itself"),
            ('[[checks.steps]]\nname = "a"\ncommand = ["true"]\nneeds = ["missing"]\n', "unknown step 'missing'"),
            ('[[checks.steps]]\nname = "a"\ncommand = ["true"]\nneeds = ["b"]\n'
             '[[checks.steps]]\nname = "b"\ncommand = ["true"]\nneeds = ["a"]\n',
             "dependency cycle: a -> b -> a"),
            ('[checks]\ncanary = ["nope"]\n[[checks.steps]]\nname = "a"\ncommand = ["true"]\n',
             "canary references unknown step 'nope'"),
            ('[checks]\nsmoke = ["nope"]\n[[checks.steps]]\nname = "a"\ncommand = ["true"]\n',
             "smoke references unknown step 'nope'"),
            ('[checks]\nslots = 0\n', "slots must be a positive integer"),
            ('[checks]\ninert = ["README.md"]\n', "declarative keys require at least one"),
            ('[checks]\nslots = 0\n[[checks.steps]]\nname = "a"\ncommand = ["true"]\n',
             "slots must be a positive integer"),
            ('[checks]\nslots = true\n[[checks.steps]]\nname = "a"\ncommand = ["true"]\n',
             "slots must be a positive integer"),
            ('[checks]\nworker_memory = 0\n[[checks.steps]]\nname = "a"\ncommand = ["true"]\n',
             "worker_memory must be a positive number"),
            ('[checks]\nworker_memory = true\n[[checks.steps]]\nname = "a"\ncommand = ["true"]\n',
             "worker_memory must be a positive number"),
            ('[[checks.steps]]\nname = "-bad"\ncommand = ["true"]\n', "must match"),
            ('[[checks.steps]]\nname = "a"\ncommand = ["true"]\nsuite = "bad,suite"\n', "suite must match"),
            ('[[checks.steps]]\nname = "a"\ncommand = ["true"]\ncheap = "yes"\n', "cheap must be a boolean"),
            ('[[checks.steps]]\nname = "a"\ncommand = ["true"]\nmemory = -1\n', "memory must be a positive number"),
            ('[[checks.steps]]\nname = "a"\ncommand = ["true"]\ntimeout = 0\n', "timeout must be a positive number"),
            ('[[checks.steps]]\nname = "a"\ncommand = ["true"]\nunknown = 1\n', "unknown keys unknown"),
        ):
            with self.subTest(bad=bad), self.assertRaisesRegex(LaneError, msg):
                self.use(bad)

    def test_checks_slots_allowed_beside_custom_verify(self) -> None:
        cfg = self.use("""
            [checks]
            verify = "scripts/verify.mjs"
            slots = 6
            [checks.min_slots]
            "verify:unit%20tests" = 4
            """)
        self.assertEqual(cfg.verify, "scripts/verify.mjs")
        self.assertFalse(cfg.uses_builtin_verify)
        self.assertEqual(cfg.check_slots, 6)
        self.assertEqual(cfg.min_slots_floor, 4)
        self.assertEqual(cfg.pre_push_slots, 6)

    def test_checks_slots_below_min_slots_floor_is_rejected(self) -> None:
        with self.assertRaisesRegex(
            LaneError,
            r"\[checks\] slots = 2 is below the \[checks\.min_slots\] floor 4 \('verify:unit%20tests'\)",
        ):
            self.use("""
                [checks]
                verify = "scripts/verify.mjs"
                slots = 2
                [checks.min_slots]
                "verify:unit%20tests" = 4
                "browser:story%20checks" = 2
                """)

    def test_sid_kit_config_pre_push_slots_is_four(self) -> None:
        fixture = pathlib.Path(__file__).resolve().parent / "fixtures" / "sid-kit.lanefather.toml"
        cfg = config.load(fixture)
        self.assertEqual(cfg.project, "sid-kit")
        self.assertIsNone(cfg.check_slots)
        self.assertEqual(cfg.min_slots_floor, 4)
        self.assertEqual(cfg.pre_push_slots, 4)

    def test_pre_push_slots_defaults_to_two_without_floor(self) -> None:
        cfg = self.use("""
            [checks]
            verify = "scripts/verify.mjs"
            """)
        self.assertEqual(cfg.min_slots_floor, 0)
        self.assertEqual(cfg.pre_push_slots, 2)


if __name__ == "__main__":
    unittest.main()
