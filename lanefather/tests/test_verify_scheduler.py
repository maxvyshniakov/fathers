"""Which steps the built-in verify scheduler runs side by side: `not_with` beside slots, memory and `needs`
(fathers#332), and what it says of the longest wait (fathers#334), on fake processes and a virtual clock, and once with real ones through the command line."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import contextlib
import io
import itertools
import json
from pathlib import Path
import random
import shutil
import subprocess
import tempfile
import textwrap
from types import SimpleNamespace
from typing import Any
import unittest
from unittest import mock

from support import run_in_process_streams
from test_builtin_verify import BuiltinVerifyRepoCase

from lanefather import builtin_verify, config, state


class _Machine:
    """Stands in for the processes and the clock of the scheduler: a step named X runs for `seconds[X]` virtual
    seconds, and one in `missing` has no executable. `spans` has the started steps in the order they started."""

    def __init__(self, steps: Sequence[config.VerifyStep], seconds: Mapping[str, float], red: Sequence[str],
                 missing: Sequence[str]) -> None:
        self.now = 0.0
        self.seconds = seconds
        self.timeouts = {step.name: step.timeout for step in steps}
        self.red = red
        self.missing = missing
        self.spans: dict[str, tuple[float, float]] = {}
        self.idle: list[float] = []

    def popen(self, command: Sequence[str], **_: object) -> SimpleNamespace:
        name = command[0]
        if name in self.missing:
            raise FileNotFoundError(name)
        end = self.now + self.seconds.get(name, 1.0)
        self.spans[name] = (self.now, end)
        return SimpleNamespace(name=name, poll=lambda: None if self.now < end else int(name in self.red))

    def sleep(self, _: float) -> None:
        """The scheduler waits: go on to the next moment a step ends or reaches its timeout."""
        self.idle.append(self.now)
        moments = [end for _, end in self.spans.values()]
        moments += [start + self.timeouts[name] for name, (start, _) in self.spans.items() if name in self.timeouts]
        self.now = min(moment for moment in moments if moment > self.now)

    def kill(self, process: SimpleNamespace) -> None:
        self.spans[process.name] = (self.spans[process.name][0], self.now)

    def running(self, moment: float) -> set[str]:
        return {name for name, (start, end) in self.spans.items() if start <= moment < end}

    def overlap(self, one: str, other: str) -> bool:
        (start, end), (other_start, other_end) = self.spans[one], self.spans[other]
        return start < other_end and other_start < end


class SchedulerCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lanefather-scheduler-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def run_steps(
        self, steps: Sequence[dict[str, object]], *, jobs: int = 4, seconds: Mapping[str, float] | None = None,
        red: Sequence[str] = (), missing: Sequence[str] = (), only: Sequence[str] = (), keep_going: bool = True,
        **checks: object,
    ) -> tuple[_Machine, dict[str, str]]:
        cfg = config.parse({"checks": {"steps": [{"command": [step["name"]], **step} for step in steps], **checks}})
        selected = [step for step in cfg.check_steps if not only or step.name in only]
        machine = _Machine(selected, seconds or {}, red, missing)
        clock = SimpleNamespace(monotonic=lambda: machine.now, sleep=machine.sleep)
        with (
            mock.patch.object(builtin_verify, "subprocess", SimpleNamespace(Popen=machine.popen, STDOUT=None)),
            mock.patch.object(builtin_verify, "time", clock),
            mock.patch.object(builtin_verify, "_kill_process_group", machine.kill),
            mock.patch.object(builtin_verify, "kill_process_groups"),  # never a signal to a real process
            contextlib.redirect_stdout(io.StringIO()) as self.output,
        ):
            _rc, self.report_path, report = builtin_verify.run_steps(
                self.tmp, cfg, state.Store(cfg, directory=self.tmp / "state"), selected,
                granted_jobs=jobs, keep_going=keep_going,
            )
        return machine, {row["id"]: "timed out" if row["timed_out"] else row["status"] for row in report["checks"]}


class NotWithSchedulingTests(SchedulerCase):
    def test_excluded_steps_take_turns_in_listed_order_whichever_side_names_the_other(self) -> None:
        for first, second in (("pg", "e2e"), ("e2e", "pg")):
            for naming in ({first}, {second}, {first, second}):
                with self.subTest(first=first, naming=naming):
                    other = {first: second, second: first}
                    machine, status = self.run_steps([
                        {"name": name, **({"not_with": [other[name]]} if name in naming else {})}
                        for name in (first, second)
                    ])
                    self.assertEqual(machine.spans, {first: (0.0, 1.0), second: (1.0, 2.0)})
                    self.assertEqual(set(status.values()), {"passed"})

    def test_a_cheap_step_goes_before_the_step_it_excludes(self) -> None:
        machine, _ = self.run_steps([{"name": "pg"}, {"name": "e2e", "cheap": True, "not_with": ["pg"]}])
        self.assertEqual(machine.spans, {"e2e": (0.0, 1.0), "pg": (1.0, 2.0)})

    def test_a_red_step_does_not_block_the_step_it_excludes(self) -> None:
        _, status = self.run_steps([{"name": "pg"}, {"name": "e2e", "not_with": ["pg"]}], red=["pg"])
        self.assertEqual(status, {"pg": "failed", "e2e": "passed"})

    def test_a_step_whose_excluded_partner_is_not_selected_runs(self) -> None:
        machine, status = self.run_steps([{"name": "pg"}, {"name": "e2e", "not_with": ["pg"]}], only=["e2e"])
        self.assertEqual((machine.spans, status), ({"e2e": (0.0, 1.0)}, {"e2e": "passed"}))

    def test_the_scheduler_passes_over_an_excluded_step_and_starts_the_free_ones_behind_it(self) -> None:
        steps: list[dict[str, object]] = [
            {"name": "pg"}, {"name": "e2e", "not_with": ["pg"]}, {"name": "lint"}, {"name": "unit"},
        ]
        machine, _ = self.run_steps(steps, jobs=2, seconds={"pg": 9.0})
        self.assertEqual(machine.spans, {"pg": (0.0, 9.0), "lint": (0.0, 1.0), "unit": (1.0, 2.0), "e2e": (9.0, 10.0)})

    def test_a_free_step_runs_beside_either_of_the_two(self) -> None:
        for order in itertools.permutations(("pg", "e2e", "free")):
            with self.subTest(order=order):
                machine, _ = self.run_steps(
                    [{"name": name, **({"not_with": ["pg"]} if name == "e2e" else {})} for name in order],
                    jobs=2, seconds={"free": 2.0},
                )
                self.assertFalse(machine.overlap("pg", "e2e"))
                self.assertTrue(machine.overlap("free", "pg") and machine.overlap("free", "e2e"))
                self.assertEqual(machine.now, 2.0)

    def test_a_memory_cap_and_an_exclusion_hold_together(self) -> None:
        machine, _ = self.run_steps([
            {"name": "pg", "memory": 1.0}, {"name": "e2e", "memory": 1.0, "not_with": ["pg"]},
            {"name": "big", "memory": 2.0}, {"name": "small", "memory": 1.0},
        ], jobs=2, worker_memory=1.0)
        self.assertEqual(machine.spans, {
            "pg": (0.0, 1.0), "small": (0.0, 1.0), "e2e": (1.0, 2.0), "big": (2.0, 3.0),
        })

    def test_steps_joined_only_through_an_unselected_step_take_turns(self) -> None:
        chain: list[dict[str, object]] = [
            {"name": "pg"}, {"name": "seed", "needs": ["pg"]}, {"name": "e2e", "needs": ["seed"], "not_with": ["pg"]},
        ]
        machine, _ = self.run_steps(chain, only=["pg", "e2e"])
        self.assertEqual(machine.spans, {"pg": (0.0, 1.0), "e2e": (1.0, 2.0)})
        machine, _ = self.run_steps(chain)
        self.assertEqual(list(machine.spans), ["pg", "seed", "e2e"])

    def test_the_two_sides_and_the_two_ends_of_a_diamond_take_turns(self) -> None:
        diamond: list[dict[str, object]] = [
            {"name": "build", "not_with": ["report"]}, {"name": "pg", "needs": ["build"]},
            {"name": "e2e", "needs": ["build"], "not_with": ["pg"]}, {"name": "report", "needs": ["pg", "e2e"]},
        ]
        machine, _ = self.run_steps(diamond)
        self.assertEqual(machine.spans, {
            "build": (0.0, 1.0), "pg": (1.0, 2.0), "e2e": (2.0, 3.0), "report": (3.0, 4.0),
        })
        machine, _ = self.run_steps(diamond, only=["build", "report"])
        self.assertEqual(machine.spans, {"build": (0.0, 1.0), "report": (1.0, 2.0)})

    def test_a_canary_goes_before_the_cheap_step_it_excludes(self) -> None:
        machine, _ = self.run_steps(
            [{"name": "pg", "cheap": True}, {"name": "e2e", "not_with": ["pg"]}], canary=["e2e"],
        )
        self.assertEqual(machine.spans, {"e2e": (0.0, 1.0), "pg": (1.0, 2.0)})

    def test_the_barrier_holds_until_both_of_two_canaries_that_take_turns_have_ended(self) -> None:
        machine, _ = self.run_steps(
            [{"name": "lint", "cheap": True}, {"name": "pg"}, {"name": "e2e", "not_with": ["pg"]}],
            canary=["pg", "e2e"],
        )
        self.assertEqual(machine.spans, {"pg": (0.0, 1.0), "e2e": (1.0, 2.0), "lint": (2.0, 3.0)})

    def test_fail_fast_cancels_the_step_that_waits_for_the_red_one(self) -> None:
        machine, status = self.run_steps(
            [{"name": "pg"}, {"name": "e2e", "not_with": ["pg"]}], red=["pg"], keep_going=False,
        )
        self.assertEqual((list(machine.spans), status), (["pg"], {"pg": "failed", "e2e": "cancelled"}))

    def test_a_step_runs_after_the_one_it_excludes_timed_out(self) -> None:
        machine, status = self.run_steps(
            [{"name": "pg", "timeout": 3.0}, {"name": "e2e", "not_with": ["pg"]}], seconds={"pg": 9.0},
        )
        self.assertEqual(machine.spans, {"pg": (0.0, 3.0), "e2e": (3.0, 4.0)})
        self.assertEqual(status, {"pg": "timed out", "e2e": "passed"})

    def test_fail_fast_starts_nothing_after_a_step_whose_command_is_missing(self) -> None:
        steps: list[dict[str, object]] = [{"name": "before"}, {"name": "gone"}, {"name": "after"}]
        machine, status = self.run_steps(steps, missing=["gone"], keep_going=False)
        self.assertEqual(list(machine.spans), ["before"])
        self.assertEqual(status, {"before": "passed", "gone": "failed", "after": "cancelled"})
        _, status = self.run_steps(steps, missing=["gone"])
        self.assertEqual(status, {"before": "passed", "gone": "failed", "after": "passed"})

    def test_keep_going_settles_what_a_missing_command_held_back(self) -> None:
        cases: list[tuple[list[dict[str, object]], dict[str, Any], dict[str, str]]] = [
            ([{"name": "gone"}, {"name": "child", "needs": ["gone"]}, {"name": "grandchild", "needs": ["child"]}], {},
             {"gone": "failed", "child": "blocked", "grandchild": "blocked"}),
            ([{"name": "gone"}, {"name": "free"}], {"canary": ["gone"]}, {"gone": "failed", "free": "passed"}),
        ]
        for steps, checks, expected in cases:
            with self.subTest(expected=expected):
                _, status = self.run_steps(steps, missing=["gone"], **checks)
                self.assertEqual(status, expected)
                written = json.loads(self.report_path.read_text(encoding="utf-8"))
                self.assertEqual({row["id"]: row["status"] for row in written["checks"]}, expected)

    def test_any_mix_of_limits_keeps_each_limit_the_order_and_never_waits_without_a_reason(self) -> None:
        for seed in range(600):
            with self.subTest(seed=seed):
                self.check_mix(random.Random(seed))

    def check_mix(self, rng: random.Random) -> None:
        names = [f"s{n}" for n in range(rng.randint(2, 7))]
        needs = {name: {dep for dep in names[:at] if rng.random() < 0.2} for at, name in enumerate(names)}
        excluded = [pair for pair in itertools.combinations(names, 2)
                    if pair[0] not in needs[pair[1]] and rng.random() < 0.4]
        declared: dict[str, list[str]] = {name: [] for name in names}
        for one, other in excluded:
            side = rng.choice(["one", "other", "both"])
            if side != "other":
                declared[one].append(other)
            if side != "one":
                declared[other].append(one)
        memory = {name: rng.choice([None, 0.5, 1.0, 2.0, 5.0]) for name in names}
        cheap = {name: rng.random() < 0.3 for name in names}
        listed = rng.sample(names, len(names))
        steps: list[dict[str, object]] = []
        for name in listed:
            step: dict[str, object] = {"name": name, "needs": sorted(needs[name]), "not_with": declared[name],
                                       "cheap": cheap[name]}
            steps.append(step if memory[name] is None else {**step, "memory": memory[name]})
        only = [name for name in names if rng.random() < 0.7] if rng.random() < 0.5 else names
        only = only or names
        named_canaries = [name for name in names if rng.random() < 0.15] if rng.random() < 0.5 else []
        capped = rng.random() < 0.7
        checks: dict[str, Any] = {"canary": named_canaries} if named_canaries else {}
        if capped:
            checks["worker_memory"] = 1.0
        red = [name for name in names if rng.random() < 0.15]
        jobs = rng.randint(1, 4)
        machine, status = self.run_steps(
            steps, jobs=jobs, red=red, only=only, seconds={name: float(rng.randint(1, 5)) for name in names}, **checks,
        )

        wanted = {name: [dep for dep in names if dep in needs[name] and dep in only] for name in only}
        canaries = {name for name in named_canaries if name in only}
        for name in reversed(only):  # a step is listed in `names` after all it needs
            if name in canaries:
                canaries.update(wanted[name])
        over: dict[str, float] = {}  # when each step ended, or was blocked
        for name in only:
            bad = [dep for dep in wanted[name] if status[dep] != "passed"]
            self.assertEqual(status[name], "blocked" if bad else "failed" if name in red else "passed")
            self.assertEqual(name in machine.spans, not bad)
            over[name] = min(over[dep] for dep in bad) if bad else machine.spans[name][1]
        started = list(machine.spans)

        def held(name: str, running: set[str]) -> bool:
            """Whether a limit keeps `name`, which is ready, from starting beside `running`."""
            used = sum(memory[other] or 1.0 for other in running)
            return (len(running) >= jobs
                    or (capped and bool(running) and used + (memory[name] or 1.0) > jobs)
                    or any(name in pair and running.intersection(pair) for pair in excluded))

        def ready(moment: float) -> list[str]:
            """The steps that may start at `moment` but for the limits, in the order they should be tried."""
            barrier = any(over[name] > moment for name in canaries)
            free = [name for name in started if all(over[dep] <= moment for dep in wanted[name])
                    and (name in canaries or not barrier)]
            return sorted(free, key=lambda name: (name not in canaries, not cheap[name], listed.index(name)))

        for at, name in enumerate(started):
            moment = machine.spans[name][0]
            running = machine.running(moment).intersection(started[:at])
            self.assertFalse(held(name, running), f"{name} starts at {moment} beside {running}")
            order = ready(moment)
            self.assertIn(name, order, f"{name} starts at {moment} before its turn")
            for earlier in order[:order.index(name)]:
                self.assertTrue(earlier in started[:at] or held(earlier, running), f"{name} starts before {earlier}")
        for moment in machine.idle:
            for name in ready(moment):
                running = machine.running(moment)
                self.assertTrue(machine.spans[name][0] <= moment or held(name, running),
                                f"{name} waits at {moment} beside {running} for nothing")


class LongestWaitTests(SchedulerCase):
    """A run ends by naming the step that waited longest with its `needs` passed, and what held it (fathers#334)."""

    def waited(self, steps: Sequence[dict[str, object]], **run: Any) -> tuple[list[str], dict[str, Any] | None]:
        """The lines a run prints about waiting, and what its report file says."""
        self.run_steps(steps, **run)
        lines = [line for line in self.output.getvalue().splitlines() if "longest wait" in line]
        return lines, json.loads(self.report_path.read_text(encoding="utf-8"))["longest_wait"]

    def test_each_limit_that_can_hold_a_ready_step_is_named(self) -> None:
        cases: list[tuple[str, list[dict[str, object]], dict[str, Any], str, dict[str, object]]] = [
            ("memory", [{"name": "pg", "memory": 2.0}, {"name": "e2e"}], {"jobs": 2, "worker_memory": 1.0},
             "40 s for memory (worker_memory)", {"reason": "memory"}),
            ("not_with", [{"name": "pg"}, {"name": "e2e", "not_with": ["pg"]}], {},
             "40 s for pg (not_with)", {"reason": "not_with", "step": "pg"}),
            ("not_with, named by the other side", [{"name": "pg", "not_with": ["e2e"]}, {"name": "e2e"}], {},
             "40 s for pg (not_with)", {"reason": "not_with", "step": "pg"}),
            ("canary", [{"name": "pg"}, {"name": "e2e"}], {"canary": ["pg"]},
             "40 s for the canary steps", {"reason": "canary"}),
            ("jobs", [{"name": "pg"}, {"name": "e2e"}], {"jobs": 1}, "40 s for a free job", {"reason": "jobs"}),
            ("more jobs would not help", [{"name": "pg"}, {"name": "e2e", "not_with": ["pg"]}], {"jobs": 1},
             "40 s for pg (not_with)", {"reason": "not_with", "step": "pg"}),
        ]
        for name, steps, run, said, reason in cases:
            with self.subTest(case=name):
                lines, reported = self.waited(steps, seconds={"pg": 40.0}, **run)
                self.assertEqual(lines, [f"verify: longest wait: e2e, 40 s after its needs passed: {said}"])
                self.assertEqual(reported, {"id": "e2e", "seconds": 40.0, "reasons": [{**reason, "seconds": 40.0}]})

    def test_a_canary_blocked_by_a_missing_command_holds_nothing(self) -> None:
        lines, reported = self.waited(
            [{"name": "c1"}, {"name": "c2", "needs": ["c1"]}, {"name": "free"}], canary=["c2"], missing=["c1"])
        self.assertEqual((lines, reported), ([], None))

    def test_a_wait_counts_from_the_last_of_its_needs_and_splits_by_what_held_it(self) -> None:
        lines, reported = self.waited([
            {"name": "build"}, {"name": "lint"}, {"name": "pg"},
            {"name": "e2e", "needs": ["build"], "not_with": ["lint", "pg"]},
        ], seconds={"build": 100.0, "lint": 120.0, "pg": 180.0})
        self.assertEqual(lines, [
            "verify: longest wait: e2e, 80 s after its needs passed: 60 s for pg (not_with), 20 s for lint (not_with)",
        ])
        self.assertEqual(reported, {"id": "e2e", "seconds": 80.0, "reasons": [
            {"reason": "not_with", "step": "pg", "seconds": 60.0},
            {"reason": "not_with", "step": "lint", "seconds": 20.0},
        ]})

    def test_the_line_starts_at_30_seconds_and_the_report_has_shorter_waits(self) -> None:
        steps: list[dict[str, object]] = [{"name": "pg"}, {"name": "e2e"}]
        lines, reported = self.waited(steps, jobs=1, seconds={"pg": 29.9})
        self.assertEqual((lines, (reported or {})["seconds"]), ([], 29.9))
        self.assertEqual(len(self.waited(steps, jobs=1, seconds={"pg": 30.0})[0]), 1)

    def test_a_step_that_waits_only_for_its_needs_did_not_wait(self) -> None:
        self.assertEqual(
            self.waited([{"name": "build"}, {"name": "e2e", "needs": ["build"]}], seconds={"build": 90.0}), ([], None),
        )

    def test_a_cancelled_step_still_names_its_wait(self) -> None:
        lines, _ = self.waited([{"name": "pg"}, {"name": "e2e"}], jobs=1, seconds={"pg": 40.0}, red=["pg"],
                               keep_going=False)
        self.assertEqual(lines, ["verify: longest wait: e2e, 40 s after its needs passed: 40 s for a free job"])

    def test_slots_given_to_another_run_are_no_limit_of_this_one(self) -> None:
        request = self.tmp / "request"
        request.touch()

        popen = _Machine.popen

        def start(machine: _Machine, command: Sequence[str], **_: object) -> SimpleNamespace:
            if command == ["slotfather", "yield"]:
                request.unlink()
            return popen(machine, command)

        with (
            mock.patch.dict("os.environ", {builtin_verify.YIELD_ENV: str(request)}),
            mock.patch.object(_Machine, "popen", start),
        ):
            lines, reported = self.waited([{"name": "unit"}], seconds={"slotfather": 50.0})
        self.assertEqual(lines, [
            "verify: longest wait: unit, 50 s after its needs passed: 50 s for the slots it yielded to another run",
        ])
        self.assertEqual((reported or {})["reasons"], [{"reason": "yield", "seconds": 50.0}])

    def test_a_step_without_a_timeout_gets_15_minutes_and_its_own_wins(self) -> None:
        machine, status = self.run_steps(
            [{"name": "hangs"}, {"name": "long", "timeout": 2000}, {"name": "slow"}],
            seconds={"hangs": 5000.0, "long": 1500.0, "slow": 899.0},
        )
        self.assertEqual(status, {"hangs": "timed out", "long": "passed", "slow": "passed"})
        self.assertEqual(machine.spans["hangs"], (0.0, 900.0))


class NotWithCommandTests(BuiltinVerifyRepoCase):
    def setUp(self) -> None:
        super().setUp()
        lock = self.tmp / "database.lock"
        alone = textwrap.dedent(f"""\
            import os, pathlib, sys, time
            lock = pathlib.Path({str(lock)!r})
            try:
                os.close(os.open(lock, os.O_CREAT | os.O_EXCL))
            except FileExistsError:
                sys.exit(3)
            time.sleep(0.1)
            lock.unlink()
            sys.exit(int(sys.argv[1]))
            """)
        (self.tmp / "alone.py").write_text(alone, encoding="utf-8")
        script = json.dumps(str(self.tmp / "alone.py"))
        self.base = self.write_files({".lanefather.toml": f"""\
            [[checks.steps]]
            name = "build"
            command = ["true"]
            inputs = ["src/**"]

            [[checks.steps]]
            name = "pg"
            command = ["python3", {script}, "1"]
            inputs = ["db/**"]
            needs = ["build"]

            [[checks.steps]]
            name = "e2e"
            command = ["python3", {script}, "0"]
            inputs = ["extension/**"]
            needs = ["build"]
            not_with = ["pg"]

            [[checks.steps]]
            name = "history"
            command = ["python3", {script}, "0"]
            per_push = true
            not_with = ["e2e"]
            """})

    def verify(self, *args: str) -> tuple[int, str, str]:
        return run_in_process_streams(["verify", *args], self.repo, self.env)

    def plan(self, *args: str) -> dict[str, list[str]]:
        rows = json.loads(self.verify("--plan", "--json", *args)[1])["checks"]
        return {row["id"]: row["not_with"] for row in rows}

    def test_real_steps_take_turns_and_the_second_runs_after_the_first_is_red(self) -> None:
        rc, out, err = self.verify("--jobs", "3", "--keep-going")
        self.assertEqual(rc, 1, err)
        said = [line.split(" (")[0] for line in out.splitlines() if line.startswith(("Running", "["))]
        self.assertEqual(said, [
            "Running check: build", "[PASS] build", "Running check: pg", "[FAIL] pg", "Running check: e2e",
            "[PASS] e2e",
        ])

    def test_a_per_push_step_named_with_a_tree_step_takes_turns_with_it(self) -> None:
        self.env.update(LANEFATHER_PUSH_BASE="0" * 40, LANEFATHER_PUSH_HEAD=self.base)
        rc, out, err = self.verify("--jobs", "2", "--checks", "e2e,history")
        self.assertEqual(rc, 0, err)
        said = [line.split(" (")[0] for line in out.splitlines() if line.startswith(("Running", "["))]
        self.assertEqual(said, ["Running check: e2e", "[PASS] e2e", "Running check: history", "[PASS] history"])
        self.assertEqual(self.plan("--checks", "e2e,history"), {"e2e": ["history"], "history": ["e2e"]})

    def test_every_plan_names_the_pair_on_both_steps_and_only_when_it_holds_both(self) -> None:
        both = {"build": [], "pg": ["e2e"], "e2e": ["pg"]}
        self.assertEqual(self.plan(), both)
        self.assertEqual(self.plan("--checks", "pg,e2e"), {"pg": ["e2e"], "e2e": ["pg"]})
        self.assertEqual(self.plan("--suites", "pg,e2e"), {"pg": ["e2e"], "e2e": ["pg"]})
        self.assertEqual(self.plan("--checks", "e2e"), {"e2e": []})
        self.assertEqual(self.verify("--plan")[1], "build pg e2e\nnever together: pg, e2e\n")
        self.assertEqual(self.verify("--plan", "--checks", "e2e")[1], "e2e\n")

    def test_a_changed_run_takes_the_needs_of_a_step_and_not_the_step_it_excludes(self) -> None:
        self.write_files({"extension/a.ts": "x\n"}, "extension")
        self.assertEqual(self.plan("--changed", "--base", self.base), {"build": [], "e2e": []})
        before = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, env=self.env, capture_output=True,
                                text=True, check=True).stdout.strip()
        self.write_files({"db/schema.sql": "x\n"}, "database")
        self.assertEqual(self.plan("--changed", "--base", before), {"build": [], "pg": []})
        self.assertEqual(self.plan("--changed", "--base", self.base), {"build": [], "pg": ["e2e"], "e2e": ["pg"]})


if __name__ == "__main__":
    unittest.main()
