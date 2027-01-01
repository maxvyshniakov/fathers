"""Which steps the built-in verify scheduler runs side by side: `not_with` beside slots, memory and `needs`
(fathers#332), on fake processes and a virtual clock, and once with real ones through the command line."""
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
import unittest
from unittest import mock

from support import run_in_process_streams
from test_builtin_verify import BuiltinVerifyRepoCase

from lanefather import builtin_verify, config, state


class _Machine:
    """Stands in for `subprocess` and `time` in the scheduler: a step named X runs for `seconds[X]` virtual seconds."""

    def __init__(self, seconds: Mapping[str, float], red: Sequence[str] = ()) -> None:
        self.now = 0.0
        self.seconds = seconds
        self.red = red
        self.spans: dict[str, tuple[float, float]] = {}
        self.idle: list[float] = []

    def popen(self, command: Sequence[str], **_: object) -> SimpleNamespace:
        name = command[0]
        end = self.now + self.seconds.get(name, 1.0)
        self.spans[name] = (self.now, end)
        return SimpleNamespace(pid=0, poll=lambda: None if self.now < end else int(name in self.red))

    def sleep(self, _: float) -> None:
        """The scheduler waits: nothing more can start until the next step ends."""
        self.idle.append(self.now)
        self.now = min(end for _, end in self.spans.values() if end > self.now)

    def running(self, moment: float) -> set[str]:
        return {name for name, (start, end) in self.spans.items() if start <= moment < end}

    def overlap(self, one: str, other: str) -> bool:
        (start, end), (other_start, other_end) = self.spans[one], self.spans[other]
        return start < other_end and other_start < end


class NotWithSchedulingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lanefather-scheduler-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def run_steps(
        self, steps: Sequence[dict[str, object]], *, jobs: int = 4, seconds: Mapping[str, float] | None = None,
        red: Sequence[str] = (), only: Sequence[str] = (), **checks: object,
    ) -> tuple[_Machine, dict[str, str]]:
        cfg = config.parse({"checks": {"steps": [{"command": [step["name"]], **step} for step in steps], **checks}})
        machine = _Machine(seconds or {}, red)
        selected = [step for step in cfg.check_steps if not only or step.name in only]
        with (
            mock.patch.object(builtin_verify, "subprocess", SimpleNamespace(Popen=machine.popen, STDOUT=None)),
            mock.patch.object(builtin_verify, "time", SimpleNamespace(monotonic=lambda: machine.now,
                                                                      sleep=machine.sleep)),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            _rc, _path, report = builtin_verify.run_steps(
                self.tmp, cfg, state.Store(cfg, directory=self.tmp / "state"), selected,
                granted_jobs=jobs, keep_going=True,
            )
        return machine, {row["id"]: row["status"] for row in report["checks"]}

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

    def test_any_mix_of_limits_runs_every_step_keeps_each_limit_and_never_waits_without_a_reason(self) -> None:
        for seed in range(300):
            rng = random.Random(seed)
            names = [f"s{n}" for n in range(rng.randint(2, 7))]
            needs = {name: {dep for dep in names[:at] if rng.random() < 0.2} for at, name in enumerate(names)}
            above: dict[str, set[str]] = {}
            for name in names:
                above[name] = needs[name].union(*(above[dep] for dep in needs[name]))
            excluded = {(one, other) for one, other in itertools.combinations(names, 2)
                        if one not in above[other] and rng.random() < 0.4}
            memory = {name: rng.choice([0.5, 1.0, 2.0, 5.0]) for name in names}
            red = [name for name in names if rng.random() < 0.15]
            jobs = rng.randint(1, 4)
            steps: list[dict[str, object]] = []
            for name in names:
                named = [other for one, other in excluded if one == name and seed % 2]
                named += [one for one, other in excluded if other == name and not seed % 2]
                steps.append({"name": name, "needs": sorted(needs[name]), "not_with": sorted(named),
                              "memory": memory[name], "cheap": rng.random() < 0.3})
            rng.shuffle(steps)
            with self.subTest(seed=seed):
                machine, status = self.run_steps(
                    steps, jobs=jobs, red=red, seconds={name: float(rng.randint(1, 5)) for name in names},
                    worker_memory=1.0,
                )
                for name in names:
                    stopped = any(status[dep] != "passed" for dep in needs[name])
                    self.assertEqual(status[name], "blocked" if stopped else "failed" if name in red else "passed")
                for moment in machine.idle:
                    running = machine.running(moment)
                    used = sum(memory[name] for name in running)
                    self.assertLessEqual(len(running), jobs)
                    self.assertTrue(len(running) == 1 or used <= jobs)
                    self.assertFalse([pair for pair in excluded if running.issuperset(pair)])
                    for name, (start, _end) in machine.spans.items():
                        if start <= moment or any(machine.spans[dep][1] > moment for dep in needs[name]):
                            continue
                        partners = {other for pair in excluded if name in pair for other in pair} - {name}
                        self.assertTrue(
                            len(running) == jobs or used + memory[name] > jobs or partners & running,
                            f"{name} waits at {moment} beside {running} for nothing",
                        )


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
