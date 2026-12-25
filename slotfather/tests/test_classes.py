#!/usr/bin/env python3
"""Classes and polite preemption (#643): interactive waiters queue ahead and batch ones behind, by a bounded offset
(their ageing); an interactive waiter asks yieldable holders of a lower class to yield, and a holder yields only
through its own client (`slotfather yield` between steps). plan() and yield_asks() on fixed queues, the settings,
the whole protocol through real processes, and the previous version on the same queue."""
from __future__ import annotations

from pathlib import Path as _Path
import sys as _path_sys

_path_sys.path.insert(0, str(_Path(__file__).resolve().parents[1] / "src"))
import json
import os
import pathlib
from typing import Any
import unittest
from unittest import mock

from test_order import M, PlanCase, holder, runs, stamp, waiter
from test_slotfather import TOOL, WORK, SlotCase

from slotfather import client as sf_client
from slotfather import config as sf_config
from slotfather import entry as sf_entry
from slotfather import schedule as sf_schedule
from slotfather import settings as sf_settings
from slotfather import state as sf_state
from slotfather import stats as sf_stats

# A client that keeps the protocol: between steps (every 50 ms) it looks for its yield request and yields.
YIELDER = ('echo "start $1" >> "$LOG"; while [ ! -e "$RELEASE/$1" ]; do if [ -e "$SLOTFATHER_YIELD" ]; then '
           'echo "yield $1" >> "$LOG"; "$TOOL" yield; echo "resume $1" >> "$LOG"; fi; sleep 0.05; done; '
           'echo "end $1" >> "$LOG"')


def classed(entry: dict[str, Any], cls: str, **extra: Any) -> dict[str, Any]:
    return {**entry, "priority": cls, **extra}


class RankTests(PlanCase):
    def setUp(self):
        super().setUp()
        self.held = [holder("one", 5, -60)]  # one slot free

    def test_an_interactive_waiter_queues_interactive_seconds_earlier(self):
        queue = [waiter("normal", 1, -1000), classed(waiter("test", 1, -100), "interactive")]
        self.assertEqual(["test"], self.started(queue, self.held))
        queue = [waiter("normal", 1, -2000), classed(waiter("test", 1, -100), "interactive")]
        self.assertEqual(["normal"], self.started(queue, self.held), "more than 1800 s earlier: still first")

    def test_a_batch_waiter_queues_batch_seconds_later_and_ages_ahead_of_everyone(self):
        queue = [classed(waiter("gate", 1, -1000), "batch"), waiter("normal", 1, -100)]
        self.assertEqual(["normal"], self.started(queue, self.held))
        queue = [classed(waiter("gate", 1, -3700), "batch"), classed(waiter("test", 1, -10), "interactive")]
        self.assertEqual(["gate"], self.started(queue, self.held),
                         "a batch request that waited longer than both offsets is ahead of a new interactive one")

    def test_the_window_order_ignores_classes(self):
        queue = [waiter("normal", 1, -1000), classed(waiter("test", 1, -100), "interactive")]
        self.assertEqual(["normal"], self.started(queue, self.held, "window"))

    def test_an_interactive_request_goes_ahead_of_a_normal_head_instead_of_passing_it(self):
        # #5: a batch head would not hold the test back at all (WholeMachineTests); a normal one does until classes
        # rank the test ahead of it.
        held = [holder("one", 1, -600), holder("two", 1, -10)]
        queue = [waiter("gate", 5, -700), classed(waiter("test", 1, -10), "interactive")]
        self.settings.update(interactive=0.0, batch=0.0)
        self.assertEqual([], self.started(queue, held), "unknown run: it would end after the gate can start")
        self.settings.update(interactive=1800.0, batch=1800.0)
        self.assertEqual(["test"], self.started(queue, held))

    def test_a_yielded_lease_queues_behind_the_waiter_it_yielded_to(self):
        test = classed(waiter("test", 1, -10), "interactive")
        back = classed(
            waiter("gate", 1, -3000), "batch", rank=sf_schedule.rank_time(test, self.settings) + sf_config.YIELD_BEHIND
        )
        self.assertEqual(["test"], self.started([back, test], self.held))

    def test_a_pinned_rank_wins_alone_so_later_arrivals_queue_behind_the_yielded_lease(self):
        # review P2-1: a batch lease granted at once and asked soon after would otherwise rank at since + 1800,
        # behind every normal request of the next half hour, while its job sits half done.
        test = classed(waiter("test", 1, -150), "interactive")
        back = classed(
            waiter("gate", 1, -200), "batch", rank=sf_schedule.rank_time(test, self.settings) + sf_config.YIELD_BEHIND
        )
        later = waiter("later", 1, -10)
        self.assertEqual(["gate"], self.started([back, later], self.held))
        self.assertLess(sf_schedule.rank_time(back, self.settings), sf_schedule.rank_time(later, self.settings))

    def test_a_yielded_head_counts_its_limit_from_when_it_yielded(self):
        # review P3-5: by its first arrival the limit is long past, and nothing could pass it at all.
        held = [holder("one", 1, -600)]
        self.settings["limit"] = 2700.0
        head = classed(waiter("gate", 6, -4000), "normal", yielded_at=M - 100, yields=1)
        queue = [head, waiter("short", 1, -10)]
        self.assertEqual(["short"], self.started(queue, held, one=3600, short=60))
        self.assertEqual([], self.started([{k: v for k, v in head.items() if k != "yielded_at"}, queue[1]], held,
                                          one=3600, short=60))

    def test_an_unknown_class_is_normal(self):
        self.assertEqual("normal", sf_entry.priority_of({"priority": "urgent"}))
        self.assertEqual("normal", sf_entry.priority_of({}))


class BatchDefersTests(PlanCase):
    """#5: a batch request never holds back waiting normal or interactive work, whatever its slot count. While such
    work waits it is no head, and one for the whole machine does not take it; once none waits it is the head as
    before and holds later batch work back. On 2026-11-10 a batch, yieldable `-n all` measurement ranked at since +
    1800 s became the head in front of lane checks that came later, and past its limit kept five slots idle behind
    one running check."""

    def setUp(self):
        super().setUp()
        self.held = [holder("one", 1, -600)]  # 3000 s of its expected 3600 left
        self.measure = classed(waiter("measure", 6, -7200), "batch", all=True, yieldable=True)
        self.settings["aging_batch"] = 0.0  # #5 as it was: a batch request that never ages (AgingTests)

    def plan(self, waiters: list[dict[str, Any]], held: list[dict[str, Any]], slots: int = 6,
             **estimates: float) -> sf_schedule.Plan:
        return sf_schedule.plan(waiters, held, slots, M, None, runs(**estimates), reserve_head=True,
                                settings=self.settings)

    def test_it_holds_back_no_normal_or_interactive_request_that_waits(self):
        check, test = waiter("check", 1, -10), classed(waiter("test", 1, -5), "interactive")
        cargo = classed(waiter("cargo", 1, -1), "batch")
        found = self.plan([self.measure, check, test, cargo], self.held, one=3600, check=7200, test=7200, cargo=7200)
        self.assertEqual((["test", "check", "cargo"], None), ([e["label"] for e in found.grants], found.head))
        self.assertIn("measure is batch and lets the normal and interactive requests that wait go first",
                      str(found.reason))

    def test_once_no_other_work_waits_it_is_the_head_and_holds_batch_work_back(self):
        # Review of 649e879: batch one-slot work would otherwise pass a batch `-n all` request forever.
        cargo = classed(waiter("cargo", 1, -1), "batch")
        found = self.plan([self.measure, cargo], self.held, one=3600, cargo=7200)
        self.assertEqual(([], "measure", M + 3000), (found.grants, found.head and found.head["label"], found.start))
        measure = dict(self.measure, since=stamp(-1000))  # before its limit: backfill as before
        self.assertEqual(["cargo"], [e["label"] for e in self.plan([measure, cargo], self.held, one=3600,
                                                                    cargo=60).grants])

    def test_the_head_comes_and_goes_with_the_other_work_between_looks(self):
        cargo = classed(waiter("cargo", 1, -1), "batch")
        self.assertEqual("measure", (self.plan([self.measure, cargo], self.held, one=3600, cargo=7200).head or {})
                         .get("label"))
        check = waiter("check", 1, 0)
        found = self.plan([self.measure, cargo, check], self.held, one=3600, cargo=7200, check=7200)
        self.assertEqual((["check", "cargo"], None), ([e["label"] for e in found.grants], found.head))
        held = self.held + [dict(check, state="held", granted=stamp(0))]  # the check started: none waits again
        later = classed(waiter("cargo2", 1, 0), "batch")
        found = self.plan([self.measure, later], held, one=3600, check=7200, cargo2=7200)
        self.assertEqual(([], "measure"), (found.grants, found.head and found.head["label"]))

    def test_its_promised_start_lapses_while_other_work_waits(self):
        # fathers#322: a promise it got as the only waiter binds later batch work, not a request of another class
        # that came since; aged to normal, it binds them all.
        self.settings["aging_batch"] = 1800.0

        def look(age: int, *later: dict[str, Any]) -> tuple[list[str], Any, list[str]]:
            gate = classed(waiter("gate", 6, -age), "batch", reserved=M + 600)
            found = sf_schedule.plan([gate, *later], [holder("one", 1, -60)], 6, M, None, settings=self.settings,
                                     window=0.0)
            return ([e["label"] for e in found.grants], found.head and found.head["label"],
                    [e["label"] for e in sf_schedule.ranked([gate, *later], self.settings, M)])

        test, large = classed(waiter("test", 1, -10), "interactive"), waiter("large", 6, -5)
        self.assertEqual((["test"], "large", ["test", "large", "gate"]), look(1700, test, large))
        self.assertEqual(([], "gate", ["gate", "test", "large"]), look(1900, test, large), "aged to normal: firm")
        self.assertEqual(([], "gate", ["gate", "more"]), look(1700, classed(waiter("more", 1, -10), "batch")))

    def test_its_promised_start_lapses_when_other_work_passes_it(self):
        # fathers#322: `test` starts at once and runs on past the promise, which must not stay as if it still held.
        gate, test = classed(waiter("gate", 6, -700), "batch", reserved=M + 60), classed(waiter("test", 1, -10),
                                                                                       "interactive")
        found = self.plan([gate, test], self.held, one=3600, test=3300)
        sf_schedule.reservations([gate, test], found)
        self.assertEqual((["test"], gate, M + 3300),
                         ([e["label"] for e in found.grants], found.head, gate.get("reserved")), "promised anew")
        found = self.plan([gate], [*self.held, holder("test", 1, 0)], one=3600, test=3300)
        self.assertEqual((gate, M + 3300), (found.head, found.reserved), "and kept")

    def test_it_stays_the_head_over_batch_work_when_other_work_passes_it(self):
        # fathers#322: skipped as the head for that look, it lost its turn to the batch work behind it.
        gate, test = classed(waiter("gate", 4, -1700), "batch", reserved=M + 60), waiter("test", 1, -10)
        held = [holder("one", 3, -600)]
        cargo, second = classed(waiter("cargo", 2, -5), "batch"), classed(waiter("second", 5, -700), "batch")
        for why, later in {"long work that fits": cargo, "a later waiter for more slots": second}.items():
            with self.subTest(why):
                found = self.plan([gate, later, test], held, one=3600, test=3300, cargo=7200, second=60)
                self.assertEqual((["test"], gate, M + 3000),
                                 ([e["label"] for e in found.grants], found.head, found.reserved))

    def test_priority_decides_not_size_or_yielding(self):
        cases = {"batch for five slots": (classed(waiter("pair", 5, -7200), "batch"), [holder("one", 2, -600)]),
                 "batch -n 6 without all": (classed(waiter("measure", 6, -7200), "batch"), self.held)}
        for why, (head, held) in cases.items():
            with self.subTest(why):
                self.assertEqual(["check"], self.started([head, waiter("check", 1, -10)], held, one=3600,
                                                         check=7200))
        for why, head in {"normal": waiter("measure", 6, -7200),
                          "yieldable normal": dict(waiter("measure", 6, -7200), yieldable=True),
                          "yieldable interactive": classed(waiter("measure", 6, -7200), "interactive",
                                                           yieldable=True)}.items():
            with self.subTest(f"{why} keeps its head"):
                self.assertEqual([], self.started([head, waiter("check", 1, -10)], self.held, one=3600, check=7200))

    def test_the_next_normal_waiter_that_does_not_fit_is_the_head_instead(self):
        found = self.plan([self.measure, waiter("pair", 3, -700), waiter("check", 1, -10)], [holder("one", 4, -600)],
                          one=3600, check=7200)
        self.assertEqual(("pair", M + 3000), (found.head and found.head["label"], found.start))

    def test_for_the_whole_machine_it_starts_once_no_other_work_waits(self):
        self.assertEqual(["measure"], self.started([self.measure], []))
        self.assertEqual(["measure"], self.started([self.measure, classed(waiter("cargo", 1, -10), "batch")], []),
                         "it ranks ahead of later batch work")
        found = self.plan([self.measure, waiter("check", 1, -10)], [])
        self.assertEqual(["check"], [e["label"] for e in found.grants], "normal work waits: it goes first")
        pair = classed(waiter("pair", 4, -7200), "batch")  # leaves room for the check: it starts in its turn
        self.assertEqual(["pair", "check"], self.started([pair, waiter("check", 1, -10)], []))

    def test_two_whole_machine_batch_requests(self):
        second = classed(waiter("second", 6, -7000), "batch", all=True)
        cargo = classed(waiter("cargo", 1, -1), "batch")
        found = self.plan([self.measure, second, cargo], self.held, one=3600, cargo=7200)
        self.assertEqual(([], "measure"), (found.grants, found.head and found.head["label"]))
        self.assertEqual(["measure"], self.started([self.measure, second], []), "one at a time, in order")
        found = self.plan([self.measure, second, waiter("check", 1, -10)], self.held, one=3600, check=7200)
        self.assertEqual((["check"], None), ([e["label"] for e in found.grants], found.head))

    def test_a_capacity_change_under_it(self):
        shrunk = sf_schedule.fit([dict(self.measure, count=6)], 4)  # -n all is the capacity at the grant
        self.assertEqual(["check"], self.started(shrunk + [waiter("check", 1, -10)], [], slots=4))
        grown = classed(waiter("measure", 6, -7200), "batch")  # -n 6 on eight slots no longer takes every slot
        self.assertEqual(["measure", "check"], self.started([grown, waiter("check", 1, -10)], [], slots=8))
        self.assertEqual(["check"], self.started([grown, waiter("check", 1, -10)], [holder("one", 3, -600)],
                                                 slots=8, one=3600, check=7200), "and is no head while it waits")

    def test_a_batch_lease_back_after_a_yield_still_defers(self):
        test = classed(waiter("test", 1, -10), "interactive")
        back = dict(self.measure, granted=stamp(-3000), yields=1, yielded_at=M - 100,
                    rank=sf_schedule.rank_time(test, self.settings) + sf_config.YIELD_BEHIND)
        self.assertEqual(["check"], self.started([back, waiter("check", 1, -5)], self.held, one=3600, check=7200))
        cargo = classed(waiter("cargo", 1, -5), "batch")
        self.assertEqual([], self.started([back, cargo], self.held, one=3600, cargo=7200), "a head over batch work")


class YieldedRunTests(PlanCase):
    """fathers#322: a lease back in the queue after a yield has the rest of its run ahead of it, or, past its
    estimate, a share of what it ran; the time it waits is no run time."""

    def back(self, ran: int, away: int) -> dict[str, Any]:
        return classed(waiter("back", 1, -ran - away), "normal", granted=stamp(-ran - away), yielded_at=float(M - away),
                       rank=float(M - 100))

    def test_the_time_it_waits_is_not_run_time(self):
        back = self.back(600, 3000)
        self.assertEqual(600, sf_entry.held_for(back, M))
        self.assertEqual(500, sf_entry.held_for({**back, "yielded": 100.0}, M), "nor is an earlier yield")
        self.assertEqual(3600, sf_entry.held_for({**back, "state": "held"}, M))

    def passes(self, ran: int, run: float | None, p90: float | None = None, **gate: Any) -> bool:
        """Whether it passes a head that needs every slot and can start in 3000 s."""
        head = {**waiter("gate", 6, -700), **gate}
        found = sf_schedule.plan(
            [head, self.back(ran, 60)], [holder("one", 1, -600)], 6, M, None, lambda e: {
                "one": None if gate else 3600.0, "back": run}.get(e["label"]), settings=self.settings,
            p90=lambda e: p90 if e["label"] == "back" else None)
        self.assertEqual("gate", found.head and found.head["label"])
        return [e["label"] for e in found.grants] == ["back"]

    def test_it_passes_the_head_by_the_rest_of_its_run(self):
        self.assertFalse(self.passes(0, 1100.0), "3 x 1100 s ends after the head can start")
        self.assertTrue(self.passes(200, 1100.0), "3 x 900 s does not")
        self.assertFalse(self.passes(2100, 60.0), "past its estimate it runs on for half of the 2100 s it ran")
        self.assertTrue(self.passes(1900, 60.0))
        self.settings["fallback"] = 1100.0
        self.assertEqual([False, True], [self.passes(0, None), self.passes(200, None)], "the fallback's, if unknown")

    def test_it_passes_a_blocked_head_by_the_rest_of_its_p90(self):
        late = {"reserved": float(M - 60)}
        self.assertFalse(self.passes(0, 60.0, 3100.0, **late))
        self.assertTrue(self.passes(200, 60.0, 3100.0, **late))
        self.assertFalse(self.passes(6100, 60.0, 100.0, **late), "past its p90 it runs on for half of the 6100 s")

    def starts(self, ran: int, run: float) -> dict[str, float]:
        """When a forecast of one slot starts it and what waits behind it."""
        queue = [self.back(ran, 60), waiter("next", 1, -10)]
        found = sf_schedule.forecast(queue, [], 1, M, runs(back=run, next=60.0), settings=self.settings)
        return {entry["label"]: found[id(entry)] - M for entry in queue}

    def test_a_forecast_ends_it_after_the_rest_of_its_run(self):
        self.assertEqual({"back": 0, "next": 400}, self.starts(500, 900.0))
        self.assertEqual({"back": 0, "next": 250}, self.starts(500, 60.0))

    def test_a_forecast_lets_it_pass_a_head_as_the_queue_does(self):
        head, back = waiter("gate", 6, -700), self.back(2100, 60)
        found = sf_schedule.forecast([head, back], [holder("one", 1, -600)], 6, M,
                                     runs(one=3600.0, back=60.0, gate=60.0), settings=self.settings)
        self.assertEqual((3000, 3060), (found[id(head)] - M, found[id(back)] - M))

    def test_a_forecast_counts_the_overrun_of_a_yielded_lease_of_unknown_run(self):
        # fathers#322: past the fallback it runs on for half of the 3500 s it ran, past the head's start in 1000 s,
        # and, once started, a head that waits for it is promised that end.
        head, back = waiter("gate", 6, -700), self.back(3500, 60)
        found = sf_schedule.forecast([head, back], [holder("one", 1, -600)], 6, M, runs(one=1600.0, gate=60.0),
                                     settings=self.settings)
        self.assertEqual((1000, 1060), (found[id(head)] - M, found[id(back)] - M))
        small = waiter("small", 1, -5)
        found = sf_schedule.forecast([{**back, "rank": float(M - 9000)}, head, small], [], 6, M,
                                     runs(gate=60.0, small=500.0), settings=self.settings)
        self.assertEqual(0, found[id(small)] - M, "3 x 500 s ends before 1750 s")


class YieldAskTests(PlanCase):
    """An interactive test waits behind six held slots; `gate` (batch, yieldable) has held four for ten minutes and
    should run an hour."""

    def setUp(self):
        super().setUp()
        self.gate = classed(holder("gate", 4, -600), "batch", yieldable=True)
        self.other = holder("other", 2, -600)
        self.test = classed(waiter("test", 1, -300), "interactive")
        self.estimates = runs(gate=3600, other=3600)

    def asks(
        self, waiters: list[dict[str, Any]], held: list[dict[str, Any]], **estimates: float
    ) -> list[tuple[str, str]]:
        found = sf_schedule.yield_asks(waiters, held, 6, M, runs(**{"gate": 3600, "other": 3600, **estimates}),
                              settings=self.settings)
        return [(h["label"], w["label"]) for h, w in found]

    def test_an_interactive_waiter_asks_a_yieldable_batch_holder(self):
        self.assertEqual([("gate", "test")], self.asks([self.test], [self.gate, self.other]))

    def test_nobody_asks_without_reason(self):
        cases: dict[str, Any] = {
            "it has waited less than yield_after": ([classed(waiter("test", 1, -60), "interactive")], None),
            "a normal waiter does not ask": ([waiter("test", 1, -300)], None),
            "the holder did not opt in": ([self.test], {"yieldable": False}),
            "the holder is not of a lower class": ([self.test], {"priority": "interactive"}),
            "the holder was granted less than yield_after ago": ([self.test], {"granted": stamp(-60)}),
            "the holder yielded YIELDS_MAX times": ([self.test], {"yields": sf_config.YIELDS_MAX}),
        }
        for why, (waiters, change) in cases.items():
            with self.subTest(why):
                self.assertEqual([], self.asks(waiters, [{**self.gate, **(change or {})}, self.other]))
        with self.subTest("its slots are expected within yield_after"):
            ending = holder("ending", 2, -100)  # 50 s left of its 150 (and half its run so far)
            self.assertEqual([], self.asks([self.test], [self.gate, ending], ending=150))
        with self.subTest("polite preemption is off"):
            self.settings["yield_after"] = 0.0
            self.assertEqual([], self.asks([self.test], [self.gate, self.other]))
        with self.subTest("the window order"):
            self.settings.update(yield_after=120.0, order="window")
            self.assertEqual([], self.asks([self.test], [self.gate, self.other]))

    def test_it_asks_only_when_it_would_then_start(self):
        head = waiter("measure", 6, -4000)  # ranks ahead of the test: the gate's slots would go to it
        self.assertEqual([], self.asks([head, self.test], [self.gate, self.other]))

    def test_it_asks_as_few_holders_as_it_needs_the_longest_running_first(self):
        held = [classed(holder("a", 2, -600), "batch", yieldable=True),
                classed(holder("b", 2, -600), "batch", yieldable=True), holder("c", 2, -600)]
        self.assertEqual([("b", "test")], self.asks([self.test], held, a=1800, b=7200, c=3600))
        three = classed(waiter("test", 3, -300), "interactive")
        self.assertEqual({("a", "test"), ("b", "test")}, set(self.asks([three], held, a=1800, b=7200, c=3600)))

    def test_a_waiter_that_asks_later_or_never_says_so_on_its_entry(self):
        # review P3: every client's look asks with the saved yield_after; a client's tighter environment rides on
        # its own entry, so looks of differently configured clients agree.
        never = classed(waiter("test", 1, -300), "interactive", yield_after=0)
        self.assertEqual([], self.asks([never], [self.gate, self.other]))
        later = classed(waiter("test", 1, -300), "interactive", yield_after=600)
        self.assertEqual([], self.asks([later], [self.gate, self.other]))
        sooner = classed(waiter("test", 1, -300), "interactive", yield_after=30)  # never looser than saved
        self.assertEqual([("gate", "test")], self.asks([sooner], [self.gate, self.other]))

    def test_a_holder_already_asked_is_asked_again_before_another(self):
        a, b = (classed(holder(n, 3, -600), "batch", yieldable=True) for n in ("a", "b"))
        found = sf_schedule.yield_asks(
            [self.test], [a, b], 6, M, runs(a=1800, b=7200), settings=self.settings, asked=[a]
        )
        self.assertEqual(["a"], [h["label"] for h, _ in found])


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(__import__("tempfile").mkdtemp(prefix="slotfather-classes-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))
        patcher = mock.patch.dict(os.environ, {"SLOTFATHER_DIR": str(self.dir)})
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in [k for k in os.environ if k.startswith("SLOTFATHER_") and k != "SLOTFATHER_DIR"]:
            os.environ.pop(key)

    def test_the_environment_only_moves_classes_less_and_asks_later_or_never(self):
        loose = {"SLOTFATHER_PRIORITY_INTERACTIVE": "3600", "SLOTFATHER_PRIORITY_BATCH": "3600",
                 "SLOTFATHER_YIELD_AFTER": "30"}
        with mock.patch.dict(os.environ, loose):
            found = sf_settings.order_settings()
        self.assertEqual((1800, 1800, 120), (found["interactive"], found["batch"], found["yield_after"]))
        tight = {"SLOTFATHER_PRIORITY_INTERACTIVE": "600", "SLOTFATHER_PRIORITY_BATCH": "0",
                 "SLOTFATHER_YIELD_AFTER": "300"}
        with mock.patch.dict(os.environ, tight):
            found = sf_settings.order_settings()
        self.assertEqual((600, 0, 300), (found["interactive"], found["batch"], found["yield_after"]))
        with mock.patch.dict(os.environ, {"SLOTFATHER_YIELD_AFTER": "0"}):
            self.assertEqual(0, sf_settings.order_settings()["yield_after"])
        sf_settings.configure({"order.json": {**sf_config.ORDER_DEFAULTS, "yield_after": 0}})
        with mock.patch.dict(os.environ, {"SLOTFATHER_YIELD_AFTER": "60"}):
            self.assertEqual(0, sf_settings.order_settings()["yield_after"], "nothing asks earlier than never")

    def test_the_saved_settings_alone_are_every_clients_view_for_asking(self):
        with mock.patch.dict(os.environ, {"SLOTFATHER_YIELD_AFTER": "0", "SLOTFATHER_QUEUE": "window"}):
            self.assertEqual(
                (0, "window"), (sf_settings.order_settings()["yield_after"], sf_settings.order_settings()["order"])
            )
            saved = sf_settings.order_settings(environment=False)
        self.assertEqual((120, "backfill"), (saved["yield_after"], saved["order"]))

    def test_class_knobs_are_saved_only_when_they_differ_from_their_defaults(self):
        sf_settings.configure({"order.json": dict(sf_config.ORDER_DEFAULTS)})
        self.assertEqual(set(sf_config.ORDER_BASE), set(json.loads((self.dir / "order.json").read_text())))
        sf_settings.configure({"order.json": {**sf_config.ORDER_DEFAULTS, "batch": 600}})
        self.assertEqual(600, json.loads((self.dir / "order.json").read_text())["batch"])
        self.assertEqual(600, sf_settings.order_settings()["batch"])


class ProtocolTests(SlotCase):
    """Real processes on four slots: `gate` (batch) holds all four, an interactive `quick` asks."""

    def setUp(self):
        super().setUp()
        self.env["TOOL"] = TOOL
        self.assertEqual(0, self.tool("order", "--yield-after", "1").returncode)

    def gate(self, *options: str, script: str = YIELDER):
        return self.request("gate", 4, "sh", "-c", script, "work", "gate", options=("--priority", "batch", *options))

    def test_a_yieldable_holder_yields_between_steps_and_resumes_after_the_interactive_request(self):
        gate = self.gate("--yieldable")
        self.started("gate")
        self.backdate_entry("gate", 5.0)  # a holder is asked only after it held its slots yield_after seconds
        quick = self.request("quick", 1, options=("--priority", "interactive"))
        self.wait_for(lambda: "waiting: 1 slot(s) quick" in self.status() or "start quick" in self.events(),
                      "quick to queue or start")
        if "start quick" not in self.events():
            self.backdate_entry("quick", 5.0)
            self.flush_looks(1)
        self.started("quick")
        self.assertEqual(["start gate", "yield gate", "start quick"], self.events())
        found = {e["label"]: e for e in json.loads(self.tool("status", "--json").stdout)["entries"]}
        self.assertEqual(("waiting", "batch", True, 1, 1), (found["gate"]["state"], found["gate"]["priority"],
                                                             found["gate"]["yieldable"], found["gate"]["yields"],
                                                             found["gate"]["position"]))
        self.assertEqual(("held", "interactive"), (found["quick"]["state"], found["quick"]["priority"]))
        self.assertRegex(self.status(), r"waiting: 4 slot\(s\) gate .*yieldable yielded=1 .*cmd=")
        self.release("quick")
        self.wait_for(lambda: "resume gate" in self.events(), "the gate to resume")
        self.release("gate")
        for process in (gate, quick):
            self.finish(process)
        self.assertEqual(["start gate", "yield gate", "start quick", "end quick", "resume gate", "end gate"],
                         self.events())
        lines = {json.loads(line)["label"]: json.loads(line) for line in
                 (self.state / "history.jsonl").read_text().splitlines()}
        line = lines["gate"]
        self.assertEqual(("released", 1), (line["outcome"], line["yields"]))
        self.assertGreater(line["yielded"], 0)
        self.assertLess(line["waited"], 2, "its wait is the wait before its first grant")
        self.assertGreaterEqual(line["ran"], line["yielded"], "its run counts from its first grant")
        log = (self.state / "queue.log").read_text()
        self.assertIn("asked gate", log)
        self.assertIn("yielded 4", log)
        self.assertEqual([], list((self.state / "queue").glob("*.yield")))

    def test_a_holder_that_did_not_opt_in_is_never_asked(self):
        gate = self.gate()
        self.started("gate")
        self.backdate_entry("gate", 5.0)
        quick = self.request("quick", 1, options=("--priority", "interactive"))
        self.wait_for(lambda: "waiting: 1 slot(s) quick" in self.status(), "quick to queue")
        self.backdate_entry("quick", 5.0)
        self.flush_looks()  # past yield_after, several looks
        self.assertEqual([], list((self.state / "queue").glob("*.yield")))
        self.assertEqual(["start gate"], self.events())
        self.release("gate")
        self.started("quick")
        self.release("quick")
        for process in (gate, quick):
            self.finish(process)

    def test_a_request_is_shown_until_it_is_withdrawn_when_the_asker_leaves(self):
        gate = self.gate("--yieldable", script=WORK.replace("$1", "gate"))  # opted in, but never looks
        self.started("gate")
        self.backdate_entry("gate", 5.0)
        quick = self.request("quick", 1, options=("--priority", "interactive", "--wait", "2"))
        self.wait_for(lambda: "waiting: 1 slot(s) quick" in self.status()
                      or list((self.state / "queue").glob("*.yield")), "quick to queue")
        if not list((self.state / "queue").glob("*.yield")):
            self.backdate_entry("quick", 5.0)
            self.flush_looks(1)
        self.wait_for(lambda: list((self.state / "queue").glob("*.yield")), "the yield request")
        self.assertIn("yieldable asked-to-yield-for=quick", self.status())
        [entry] = [e for e in json.loads(self.tool("status", "--json").stdout)["entries"] if e["label"] == "gate"]
        self.assertEqual(("quick", "interactive", 1), (entry["yield_asked"]["label"], entry["yield_asked"]["priority"],
                                                       entry["yield_asked"]["count"]))
        [held] = json.loads(self.tool("status", "--json", "--full").stdout)["dashboard"]["holders"]
        self.assertEqual(("gate", "quick"), (held["label"], held["asked"]), "the dashboard block names the ask")
        self.assertEqual(75, quick.wait(timeout=20), "it gave up waiting")
        self.assertEqual([], list((self.state / "queue").glob("*.yield")), "its leaving withdrew the request")
        self.assertIn("withdrew the yield request to gate", (self.state / "queue.log").read_text())
        self.release("gate")
        self.finish(gate)

    def test_a_client_that_asks_later_says_so_on_its_entry(self):
        self.env["SLOTFATHER_YIELD_AFTER"] = "0"
        process = self.request("quick", 1, options=("--priority", "interactive"))
        self.started("quick")
        [entry] = [json.loads(p.read_text()) for p in (self.state / "queue").glob("*.json")]
        self.assertEqual(0, entry["yield_after"])
        self.release("quick")
        self.finish(process)

    def test_the_order_warns_that_a_class_knob_makes_older_clients_use_the_window_order(self):
        quiet = self.tool("order", "--yield-after", "120")
        self.assertNotIn("3e3a621", quiet.stderr)
        loud = self.tool("order", "--batch", "600")
        self.assertEqual(0, loud.returncode)
        self.assertIn("3e3a621", loud.stderr)
        self.assertIn("window order", loud.stderr)

    def test_a_holder_does_not_yield_when_the_asker_would_still_not_start(self):
        # review P3-6: `gate` holds 2 of 4, `other` 2; the asker wants all 4, so the gate's 2 would idle.
        (gate_pid, gate_start), (other_pid, other_start), (asker_pid, asker_start) = (self.holder() for _ in "abc")
        queue = self.state / "queue"
        queue.mkdir(parents=True, exist_ok=True)
        base = {"cmd": "fake", "since": "2026-11-03T00:00:00Z", "granted": "2026-11-03T00:00:00Z", "state": "held"}
        gate = queue / f"{1:010d}-{gate_pid}.json"
        gate.write_text(json.dumps({**base, "pid": gate_pid, "start": gate_start, "count": 2, "label": "gate",
                                    "yieldable": True, "priority": "batch"}))
        (queue / f"{2:010d}-{other_pid}.json").write_text(json.dumps(
            {**base, "pid": other_pid, "start": other_start, "count": 2, "label": "other"}))
        asker = queue / f"{3:010d}-{asker_pid}.json"
        asker.write_text(json.dumps({"pid": asker_pid, "start": asker_start, "count": 4, "label": "quick",
                                     "cmd": "fake", "since": "2026-11-03T00:10:00Z", "state": "waiting",
                                     "priority": "interactive"}))
        sf_state.write(
            sf_state.marker(gate), {"by": asker.stem, "label": "quick", "priority": "interactive", "count": 4,
                                   "at": "2026-11-03T00:12:00Z"})
        with mock.patch.dict(os.environ, {"SLOTFATHER_DIR": str(self.state), "SLOTFATHER_LEGACY_DIRS": "",
                                          "SLOTFATHER_CORES": "12", "SLOTFATHER_MEMORY_GIB": "64",
                                          "SLOTFATHER_MEMORY_FILE": str(self.memory)}):
            self.assertFalse(sf_client.yield_now(gate))
        self.assertEqual("held", json.loads(gate.read_text())["state"])
        self.assertFalse(sf_state.marker(gate).exists(), "the request is withdrawn")

    def test_yield_returns_at_once_when_nothing_asked_and_needs_a_lease(self):
        result = self.tool("run", "--yieldable", "--", TOOL, "yield")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("no yield requested", result.stderr)
        self.assertEqual(2, self.tool("yield").returncode)
        self.assertEqual(2, self.tool("run", "--priority", "urgent", "--", "true").returncode)
        self.assertEqual(2, self.tool("run", "--meta", "class=urgent", "--", "true").returncode)
        self.assertEqual(2, self.tool("run", "--meta", "class=batch", "--", "true").returncode)

    def test_a_lease_granted_again_by_an_older_client_resumes(self):
        pid, start = self.holder()
        (self.state / "queue").mkdir(parents=True, exist_ok=True)
        path = self.state / "queue" / f"{1:010d}-{pid}.json"
        path.write_text(json.dumps({"pid": pid, "start": start, "count": 1, "label": "gate", "cmd": "fake",
                                    "since": "2026-11-03T00:00:00Z", "state": "held",
                                    "granted": "2026-11-03T00:20:00Z", "first_granted": "2026-11-03T00:01:00Z",
                                    "yielded_at": "2026-11-03T00:10:00Z", "yields": 1, "rank": 1.0}))
        with mock.patch.dict(os.environ, {"SLOTFATHER_DIR": str(self.state), "SLOTFATHER_LEGACY_DIRS": ""}):
            sf_client.held_again(path)
        entry = json.loads(path.read_text())
        self.assertEqual(("2026-11-03T00:01:00Z", "2026-11-03T00:20:00Z", 600), (entry["granted"], entry["resumed"],
                                                                               entry["yielded"]))
        self.assertFalse({"yielded_at", "first_granted", "rank"} & set(entry))




class StatsTests(unittest.TestCase):
    def test_cores_per_slot_leave_out_the_time_a_lease_yielded(self):
        self.assertEqual(600.0, sf_stats.wall_of({"wall": 900.0, "yielded": 300}))
        self.assertEqual(900.0, sf_stats.wall_of({"wall": 900.0}))


if __name__ == "__main__":
    unittest.main()
