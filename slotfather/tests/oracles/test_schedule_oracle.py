"""The scheduler's laws over any history (fathers#314): requests come, end, give up, age and yield while memory
and CPU load states change, and after every step the queue is held to a ledger this file keeps by itself.

The machine drives schedule.Admission, yield_asks() and the entry transitions as leases.grant() and yield_lease() do,
with its own clock and no files. Hypothesis's built-in `ci` profile derandomizes it: every run tries the same
histories and prints the failing one as a program (docs/agents/checks.md, Property tests)."""
from __future__ import annotations

from collections import Counter
from pathlib import Path
import sys
import time
from typing import Any, ClassVar
import unittest

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from slotfather import config as sf_config  # noqa: E402
from slotfather import entry as sf_entry  # noqa: E402
from slotfather import schedule as sf_schedule  # noqa: E402

settings.load_profile("ci")

Entry = dict[str, Any]
START = 1_800_000_000
LEVEL = {"batch": 0, "normal": 1, "interactive": 2}
AGEING = {"batch": 1800, "normal": 3600}  # seconds in a class before the next one, as the built-in settings have it
MOST_YIELDS = 2
YIELD_AFTER = 120
PRIORITIES = st.sampled_from(sorted(LEVEL))
RUNS = st.integers(1, 60).map(lambda minutes: minutes * 60)
CORES = 12
LOAD_AVERAGES = {
    "calm": (0.0, 0.0, 0.0),
    "elevated": (24.0, 24.0, 24.0),  # [1.5x, 2.5x) of 12 cores: normal gated, 1-slot explicit interactive fast-path
    "ceiling": (30.0, 30.0, 30.0),   # >= 2.5x of 12 cores: all grants beside running leases gated
}


def stamp(moment: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(moment))


class Scheduler(RuleBasedStateMachine):
    reached: ClassVar[Counter[str]] = Counter()  # what the histories did to the queue

    def __init__(self) -> None:
        super().__init__()
        self.now = START
        self.slots = 1
        self.cap = 0
        self.budget = 0
        self.order: dict[str, Any] = {}
        self.memory = "normal"
        self.load = "calm"
        self.requests: list[Entry] = []  # every live entry, in arrival order
        # The oracle's own record, by label: never read back from the entries the scheduler writes.
        self.facts: dict[str, dict[str, Any]] = {}
        self.taken: dict[str, int] = {}  # who holds slots, and how many it was granted
        self.asked: Counter[str] = Counter()
        self.gated = False
        self.draining = False

    @initialize(slots=st.integers(1, 8), cap=st.sampled_from((0, 1, 2)), budget=st.sampled_from((0, 4096)))
    def machine(self, slots: int, cap: int, budget: int) -> None:
        self.slots, self.cap, self.budget = slots, cap, budget
        self.order = {**sf_config.ORDER_DEFAULTS, "memory_share": 0.0, "memory_budget_mb": float(budget),
                      "group_caps": {"browser": cap} if cap else {}}

    # ---- the queue as leases.py runs it ----------------------------------------------------------------------------

    def split(self) -> tuple[list[Entry], list[Entry]]:
        held = [entry for entry in self.requests if entry["label"] in self.taken]
        return [entry for entry in self.requests if entry["label"] not in self.taken], held

    def run_of(self, entry: Entry) -> float | None:
        fact = self.facts[entry["label"]]
        return float(fact["run"]) if fact["known"] else None

    def peak_of(self, entry: Entry) -> float | None:
        return float(self.facts[entry["label"]]["mb"])

    def add(self, count: int, priority: str, *, run: int, known: bool = True, mb: int = 256, group: bool = False,
            yieldable: bool = False, most: int | None = None, whole: bool = False) -> str:
        label = f"r{len(self.facts)}"
        count = self.slots if whole else min(count, self.slots)
        most = None if whole or most is None else max(count, most)
        self.requests.append(sf_entry.new_request(
            1000 + len(self.facts), "", count, label, "work", "/", stamp(self.now), priority, label, whole=whole,
            meta={"group": "browser"} if group else {}, yieldable=yieldable, max_count=most))
        self.facts[label] = {"count": count, "most": most or count, "priority": priority, "since": self.now,
                             "ageing": self.now, "run": run, "known": known, "mb": mb, "group": group,
                             "yieldable": yieldable, "whole": whole, "granted": None, "pressed": False}
        return label

    def remove(self, entry: Entry) -> None:
        self.requests = [other for other in self.requests if other is not entry]
        self.taken.pop(entry["label"], None)

    def look(self) -> list[str]:
        """One look of the queue: what starts, held to the laws, then written to the entries. Returns its labels."""
        waiting, held = self.split()
        sf_schedule.fit(waiting, self.slots)
        promised = {entry["label"]: entry["reserved"] for entry in waiting if "reserved" in entry}
        outcome = sf_schedule.Admission(
            waiting, held, self.slots, self.now, settings=self.order, estimate=self.run_of,
            memory_estimate=self.peak_of,
            host=sf_schedule.Host((self.memory, None), averages=LOAD_AVERAGES[self.load], cores=CORES),
        ).plan_grants()
        started = [(item.entry, item.count) for item in outcome.started]
        self.hold_to_the_laws(waiting, started)

        sf_schedule.reservations(waiting, outcome.keeper)
        sf_schedule.head_drops(waiting, outcome.keeper, self.now)
        for entry in waiting:
            before, after = promised.get(entry["label"]), entry.get("reserved")
            if before is None or after is None:
                continue
            if self.served(entry["label"]) == LEVEL["batch"] and any(
                    self.served(other["label"]) > LEVEL["batch"] for other, _ in started):
                self.reached["a batch head was promised anew"] += 1  # other work starts ahead of it (fathers#322)
            else:
                self.reached["a head kept its promise over looks"] += 1
                assert after <= before, f"the start promised to {entry['label']} moved later"
        used_so_far = sum(self.taken.values())
        for item in outcome.started:
            label = item.entry["label"]
            free_before = self.slots - used_so_far
            beside_running = used_so_far > 0
            sf_entry.to_held(item.entry, stamp(self.now), self.now, pressed=item.pressed, served=item.served,
                             count=item.count)
            self.taken[label] = item.count
            used_so_far += item.count
            self.facts[label].update(granted=self.now, pressed=self.memory != "normal")
            assert LEVEL[item.served] == self.served(label), f"{label} was served as {item.served}"
            if self.served(label) > LEVEL[self.facts[label]["priority"]] and not self.draining:
                self.reached["an aged request started"] += 1
            if beside_running and self.load == "elevated" and not self.draining:
                self.reached["an interactive request used the load fast-path"] += 1
                if (self.memory == "normal" and free_before >= 2 and self.facts[label]["most"] > 1
                        and self.taken[label] == 1):
                    self.reached["a ranged interactive request clamped to 1 under elevated load"] += 1
        gated_pairs = [(entry["label"], block.kind) for entry, block in outcome.gated]
        self.what_waits_has_a_reason(waiting, gated_pairs)
        self.gated = bool(outcome.gated)
        for entry, block in (*outcome.gated, *outcome.capped) if not self.draining else ():
            self.reached[f"held back: {block.kind}"] += 1
            if block.kind == "load" and entry["label"] not in self.taken:
                label = entry["label"]
                if self.load == "ceiling" and self.interactive_fast_path(label):
                    self.reached["the load ceiling held back an interactive request"] += 1
                elif (self.load == "elevated" and self.facts[label]["priority"] != "interactive"
                      and self.served(label) == LEVEL["interactive"]):
                    self.reached["elevated load held back an aged interactive waiter"] += 1
        self.slots_are_conserved()  # Hypothesis checks the invariants between rules only
        self.a_group_stays_within_its_cap()
        self.one_lease_at_a_time_starts_under_memory_pressure()
        return [entry["label"] for entry, _ in started]

    # ---- the laws --------------------------------------------------------------------------------------------------

    def served(self, label: str) -> int:
        """The class a waiter is served in: one up for each ageing step it waited through since it came or yielded."""
        fact = self.facts[label]
        cls, waited = fact["priority"], self.now - fact["ageing"]
        while cls in AGEING and waited >= AGEING[cls]:
            waited -= AGEING[cls]
            cls = "normal" if cls == "batch" else "interactive"
        return LEVEL[cls]

    def interactive_fast_path(self, label: str) -> bool:
        """Whether `label` qualifies for the 1-slot interactive CPU load fast-path beside running leases:
        explicitly interactive (not aged), not `-n all`, and minimum count is 1."""
        fact = self.facts[label]
        return fact["priority"] == "interactive" and not fact["whole"] and fact["count"] == 1

    def hold_to_the_laws(self, waiting: list[Entry], started: list[tuple[Entry, int]]) -> None:
        waiters = [entry["label"] for entry in waiting]
        names = [entry["label"] for entry, _ in started]
        grants = dict((e["label"], c) for e, c in started)
        assert len(set(names)) == len(names) and set(names) <= set(waiters), f"{names} started of {waiters}"
        for entry, count in started:
            fact = self.facts[entry["label"]]
            assert fact["count"] <= count <= fact["most"], f"{entry['label']} was granted {count} slots"
        assert names or self.taken or not waiting, "an idle machine started nothing"

        running = list(self.taken)
        for name in names:
            if running and self.memory == "short":
                raise AssertionError(f"{name} started beside {running} while memory is short")
            if running and self.memory == "warning":
                assert grants[name] == 1, f"{name} took slots under a warning"
            if running and self.load == "ceiling":
                raise AssertionError(f"{name} started beside {running} at the CPU load ceiling")
            if running and self.load == "elevated":
                assert self.interactive_fast_path(name), (
                    f"{name} started beside {running} under elevated load without the 1-slot interactive fast-path"
                )
                assert grants[name] == 1, f"{name} took {grants[name]} slots under elevated load"
            running.append(name)
            peak = sum(self.facts[label]["mb"] for label in running)
            assert not self.budget or len(running) == 1 or peak <= self.budget, f"{running} may use {peak} MB"

        # Alike but for class and arrival: the earlier of at least the class starts first. A lease back from a yield
        # has a place of its own. Under calm load (and whenever both share fast-path eligibility), served priority
        # order holds unweakened; under elevated load, an explicit interactive 1-slot waiter may pass an aged one.
        def kind(label: str) -> tuple[Any, ...]:
            fact = self.facts[label]
            return tuple(fact[key] for key in ("count", "most", "run", "known", "mb", "group", "whole"))

        plain = [label for label in waiters if not self.asked[label]]
        for place, first in enumerate(plain):
            for second in plain[place + 1:]:
                if second in names and kind(first) == kind(second) and self.served(first) >= self.served(second):
                    if (self.load == "elevated" and self.interactive_fast_path(second)
                            and not self.interactive_fast_path(first)):
                        if first not in names and not self.draining:
                            self.reached["an explicit interactive request passed an aged one under elevated load"] += 1
                        continue
                    self.reached["like requests kept their order"] += 1
                    assert first in names, f"{second} started before {first}"

    def fits(self, label: str) -> bool:
        """Whether a waiter's slots, and its peak under the budget, are free beside what runs now."""
        fact = self.facts[label]
        peak = sum(self.facts[other]["mb"] for other in (*self.taken, label))
        return sum(self.taken.values()) + fact["count"] <= self.slots and (
            not self.budget or not self.taken or peak <= self.budget)

    def what_waits_has_a_reason(self, waiting: list[Entry], gated: list[tuple[str, str]]) -> None:
        """Only what runs, not a request that did not start either, holds a waiter back (fathers#323)."""
        left = [entry for entry in waiting if entry["label"] not in self.taken]
        for label, kind in gated:
            if kind == "budget":
                assert not self.fits(label), f"{label} waits for a budget that has room for it"
            elif kind == "load":
                assert self.load != "calm", f"{label} was load-gated under calm load"
                assert self.taken, f"{label} was load-gated on an idle host"
                if self.load == "elevated":
                    assert not self.interactive_fast_path(label), (
                        f"1-slot explicit interactive {label} was load-gated under elevated load"
                    )
        promised = [entry["label"] for entry in left if "reserved" in entry]
        for label in promised:
            assert not self.fits(label), f"{label} is promised a later start, though it fits now"
        if promised or self.memory == "short" or (
                self.memory == "warning" and any(self.facts[label]["pressed"] for label in self.taken)):
            return
        if self.load == "ceiling" and self.taken:
            return
        for entry in left:
            label, fact = entry["label"], self.facts[entry["label"]]
            if fact["count"] == self.slots or (self.memory == "warning" and fact["count"] > 1):
                continue
            if self.load == "elevated" and self.taken and not self.interactive_fast_path(label):
                continue
            if fact["group"] and self.cap and sum(self.facts[other]["group"] for other in self.taken) >= self.cap:
                continue
            assert not self.fits(label), f"{label} fits beside {list(self.taken)} and nobody is ahead, yet it waits"
        if self.memory == "warning" and any(self.fits(entry["label"]) for entry in left):
            self.reached["a warning held back only larger requests"] += 1

    @invariant()
    def slots_are_conserved(self) -> None:
        assert sum(self.taken.values()) <= self.slots, f"{self.taken} on {self.slots} slots"
        for entry in self.requests:
            label = entry["label"]
            assert sf_entry.is_held(entry) == (label in self.taken), f"{label} is {entry['state']}"
            assert label not in self.taken or entry["count"] == self.taken[label], f"{label} changed its slots"

    @invariant()
    def a_group_stays_within_its_cap(self) -> None:
        running = [label for label in self.taken if self.facts[label]["group"]]
        assert not self.cap or len(running) <= self.cap, f"{running} run under a cap of {self.cap}"

    @invariant()
    def one_lease_at_a_time_starts_under_memory_pressure(self) -> None:
        pressed = [label for label in self.taken if self.facts[label]["pressed"]]
        assert len(pressed) <= 1, f"{pressed} all started under pressure"

    # ---- what may happen -------------------------------------------------------------------------------------------

    @precondition(lambda self: len(self.requests) < 10)
    @rule(count=st.integers(1, 8), priority=PRIORITIES, run=RUNS, known=st.booleans(),
          mb=st.sampled_from((256, 2048, 3900, 6000)), group=st.booleans(), yieldable=st.booleans(),
          most=st.none() | st.integers(1, 8), whole=st.sampled_from((False, False, False, True)))
    def acquire(self, **wanted: Any) -> None:
        self.add(**wanted)
        self.look()

    @precondition(lambda self: bool(self.requests) and len(self.requests) < 10)
    @rule(priority=PRIORITIES)
    def acquire_another_like_the_last(self, priority: str) -> None:
        fact = self.facts[self.requests[-1]["label"]]
        self.add(fact["count"], priority, run=fact["run"], known=fact["known"], mb=fact["mb"], group=fact["group"],
                 most=fact["most"], whole=fact["whole"])
        self.look()

    @precondition(lambda self: self.memory == "normal" and self.load == "calm" and 0 < len(self.requests) < 10)
    @rule(count=st.integers(1, 8), other=st.integers(1, 8), priority=st.sampled_from(("batch", "normal")),
          times=st.integers(1, 3))
    def contend(self, count: int, other: int, priority: str, times: int) -> None:
        """A long lease that would yield, and short interactive requests in need of its slots, one after another: rare
        among the rest."""
        self.add(count, priority, run=36000, yieldable=True)
        self.look()
        for _ in range(times):
            self.now += 300
            asker = self.add(other, "interactive", run=60)
            self.look()
            self.now += 130
            self.preempt()
            self.now += 60
            for entry in self.split()[1]:
                if entry["label"] == asker:
                    self.remove(entry)
            self.look()

    @precondition(lambda self: self.memory == "normal" and self.load == "calm" and not self.requests)
    @rule(priority=st.sampled_from(("batch", "normal")))
    def contend_until_a_lease_is_asked_no_more(self, priority: str) -> None:
        lease = f"r{len(self.facts)}"
        self.contend(self.slots, self.slots, priority, MOST_YIELDS + 1)
        if self.asked[lease] == MOST_YIELDS and len(self.requests) > len(self.taken):
            self.reached["a lease yielded for the last time"] += 1

    @precondition(lambda self: self.memory == "normal" and self.load == "calm" and self.slots > 1
                  and not self.requests)
    @rule(count=st.integers(1, 7), since=st.sampled_from((30, 119, 120, 130)))
    def contend_with_a_fresh_lease(self, count: int, since: int) -> None:
        """A lease that would yield starts beside an interactive request for every slot, which asks once both waited."""
        plain = self.add(1, "normal", run=36000)
        self.look()
        self.add(self.slots, "interactive", run=60)
        self.look()
        self.now += 100
        self.add(min(count, self.slots - 1), "batch", run=36000, yieldable=True)
        self.look()
        self.now += since
        self.remove(next(entry for entry in self.requests if entry["label"] == plain))
        self.preempt()

    @precondition(lambda self: len(self.requests) < 7)
    @rule(priorities=st.lists(PRIORITIES, min_size=2, max_size=4), group=st.booleans())
    def crowd(self, priorities: list[str], group: bool) -> None:
        """Small requests that fit side by side but for a cap: the group's, or three peaks of 2 GB on 4 GB."""
        for priority in priorities:
            self.add(1, priority, run=600, mb=256 if group else 2048, group=group)
            self.look()

    @precondition(lambda self: self.memory == "normal" and self.load == "calm" and bool(self.budget)
                  and self.slots > 1 and len(self.requests) < 9)
    @rule(mb=st.sampled_from((3900, 6000)), priority=PRIORITIES, run=RUNS, known=st.booleans())
    def wait_for_the_budget(self, mb: int, priority: str, run: int, known: bool) -> None:
        """One slot is enough for a large request and its memory is not free: new small ones fit beside what runs."""
        self.add(1, "interactive", run=run, known=known)
        self.look()
        large = self.add(1, priority, run=600, mb=mb)
        self.look()
        if large in self.taken or sum(self.taken.values()) == self.slots:
            return
        self.drain()
        assert self.facts[large]["granted"] is not None, f"{large} never started"
        self.reached["a request the budget held back started beside new ones"] += 1

    @precondition(lambda self: self.memory == "normal" and bool(self.taken) and len(self.requests) < 9)
    @rule(memory=st.sampled_from(("warning", "short")), counts=st.lists(st.integers(1, 2), min_size=1, max_size=2))
    def squeeze(self, memory: str, counts: list[int]) -> None:
        """Memory runs short beside running leases, and small requests come."""
        self.memory = memory
        for count in counts:
            self.add(count, "interactive", run=600)
            self.look()

    @precondition(lambda self: self.memory == "normal" and bool(self.taken) and len(self.requests) < 8)
    @rule(load=st.sampled_from(("elevated", "ceiling")),
          count=st.sampled_from((1, 1, 2)),
          most=st.sampled_from((None, 3)),
          priority=st.sampled_from(("interactive", "interactive", "normal", "batch")),
          whole=st.sampled_from((False, False, False, True)),
          age_first=st.booleans())
    def load_spike(self, load: str, count: int, most: int | None, priority: str, whole: bool,
                   age_first: bool) -> None:
        """CPU load rises beside running leases while interactive, ranged, aged, multi-slot and -n all work arrives."""
        self.load = load
        if age_first:
            self.add(1, "normal", run=600, most=most)
            self.now += AGEING["normal"]
            self.look()
        self.add(count, priority, run=600, most=most, whole=whole)
        self.look()

    @precondition(lambda self: bool(self.taken))
    @rule(choice=st.integers(0, 9))
    def release(self, choice: int) -> None:
        held = self.split()[1]
        self.remove(held[choice % len(held)])
        self.look()

    @precondition(lambda self: len(self.requests) > len(self.taken))
    @rule(choice=st.integers(0, 9))
    def time_out(self, choice: int) -> None:
        waiting = self.split()[0]
        self.remove(waiting[choice % len(waiting)])
        self.look()

    @rule(seconds=st.sampled_from((1, 60, 130, 601, 1800, 3600)))
    def age(self, seconds: int) -> None:
        self.now += seconds
        self.look()

    @rule(memory=st.sampled_from(("normal", "normal", "warning", "short")))
    def memory_changes(self, memory: str) -> None:
        self.memory = memory
        self.look()

    @rule(load=st.sampled_from(("calm", "calm", "elevated", "ceiling")))
    def load_changes(self, load: str) -> None:
        self.load = load
        self.look()

    @precondition(lambda self: self.memory == "normal" and self.load == "calm" and len(self.requests) > len(self.taken))
    @rule()
    def preempt(self) -> None:
        """The holders the queue asks all yield at once: only opted-in ones of a lower class that ran a while and were
        not asked too often are asked, and what they free starts the waiters they yielded to."""
        self.look()
        if self.gated:
            return  # leases.grant() asks nobody then: the slots might not start the waiter
        waiting, held = self.split()
        budget = sf_schedule.Budget(self.order, sf_schedule.Host(), self.peak_of)
        asks = sf_schedule.yield_asks(waiting, held, self.slots, self.now, estimate=self.run_of, settings=self.order,
                                      budget=budget)
        assert len({id(holder) for holder, _ in asks}) == len(asks), "one lease was asked twice"
        for holder, asker in asks:
            label, fact = holder["label"], self.facts[holder["label"]]
            assert label in self.taken and asker["label"] not in self.taken
            assert fact["yieldable"], f"{label} never offered to yield"
            assert LEVEL[fact["priority"]] < LEVEL["interactive"], f"{label} is of the asker's class"
            assert self.now - fact["granted"] >= YIELD_AFTER, f"{label} was asked just after its grant"
            assert self.asked[label] < MOST_YIELDS, f"{label} was asked too often"
            name = asker["label"]
            assert self.served(name) == LEVEL["interactive"], f"{name} asked, though not served as interactive"
            assert self.now - self.facts[name]["since"] >= YIELD_AFTER, f"{name} asked as soon as it came"
        for holder, asker in asks:
            rank = sf_schedule.rank_time(asker, self.order, self.now) + sf_config.YIELD_BEHIND
            sf_entry.to_yielded(holder, self.now, rank)
            del self.taken[holder["label"]]
            self.facts[holder["label"]].update(pressed=False, ageing=self.now)
            self.asked[holder["label"]] += 1
        started = self.look()
        if asks:
            self.reached["a yield started its asker"] += 1
            assert {asker["label"] for _, asker in asks} <= set(started), f"{asks} yielded for nothing"

    @precondition(lambda self: len(self.requests) > len(self.taken))
    @rule()
    def drain(self) -> None:
        """No starvation: from wherever the history is, everything that waits starts, though a short interactive
        request keeps coming, small enough for a memory budget that holds back a larger one. A rule, not teardown(),
        which also runs while a failure unwinds and would replace it with its own."""
        was_loaded = self.load != "calm"
        self.memory, self.load, self.draining = "normal", "calm", True
        old = set(self.facts)
        ends = {label: self.now + self.facts[label]["run"] for label in self.taken}
        runs = sum(self.facts[entry["label"]]["run"] for entry in self.requests)
        # Ageing to the top class, the overtaking window, then one lease after another with a short one between.
        limit = self.now + sum(AGEING.values()) + 600 + 2 * runs + 600 * len(self.requests)
        had_old_waiters = bool({entry["label"] for entry in self.split()[0]} & old)
        self.look()
        while waits := {entry["label"] for entry in self.split()[0]} & old:
            self.reached["a wait under a budget and beside new requests drained" if self.budget else
                         "a wait beside new requests drained"] += 1
            assert self.now < limit, f"{sorted(waits)} starved"
            self.now += 60
            for entry in self.split()[1]:
                end = ends.setdefault(entry["label"], self.facts[entry["label"]]["granted"]
                                      + self.facts[entry["label"]]["run"])
                if end <= self.now:
                    self.remove(entry)
            if len(self.split()[0]) < len(waits) + 3:
                self.add(1, "interactive", run=120)
            self.look()
        if was_loaded and had_old_waiters and not ({entry["label"] for entry in self.split()[0]} & old):
            self.reached["a load-gated queue drained once calm"] += 1
        self.draining = False


class ScheduleOracleTests(unittest.TestCase):
    def test_any_history_keeps_the_queues_laws(self) -> None:
        Scheduler.reached.clear()
        run_state_machine_as_test(Scheduler, settings=settings(  # pyright: ignore[reportUnknownMemberType]
            max_examples=300, stateful_step_count=30))
        for effect in ("a head kept its promise over looks", "a batch head was promised anew",
                       "an aged request started", "a yield started its asker",
                       "a lease yielded for the last time",
                       "like requests kept their order", "a wait beside new requests drained",
                       "a wait under a budget and beside new requests drained",
                       "a request the budget held back started beside new ones", "held back: memory",
                       "a warning held back only larger requests",
                       "held back: budget", "held back: group_cap",
                       "held back: load",
                       "an interactive request used the load fast-path",
                       "a ranged interactive request clamped to 1 under elevated load",
                       "the load ceiling held back an interactive request",
                       "elevated load held back an aged interactive waiter",
                       "an explicit interactive request passed an aged one under elevated load",
                       "a load-gated queue drained once calm"):
            self.assertGreater(Scheduler.reached[effect], 0, f"no history reached: {effect}")


if __name__ == "__main__":
    unittest.main()
