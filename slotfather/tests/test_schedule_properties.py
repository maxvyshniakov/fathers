"""Properties of schedule.plan() over generated queues (fathers#302): it never overbooks the capacity, keeps the order
of like requests and the head's promised start, and starts every request in the end. Hypothesis's built-in `ci`
profile derandomizes them: every run tries the same queues (docs/agents/checks.md, Property tests)."""
from __future__ import annotations

import calendar
import copy
from pathlib import Path
import sys
import time
from typing import Any
import unittest

from hypothesis import given, settings
from hypothesis import strategies as st

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from slotfather import config as sf_config  # noqa: E402
from slotfather import schedule as sf_schedule  # noqa: E402

settings.load_profile("ci")

M = 1_800_000_000
STEP = 30  # seconds between the looks of the simulated queue
CLASSES = {"interactive": 2, "normal": 1, "batch": 0}
Entry = dict[str, Any]


def stamp(offset: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(M + offset))


def guess_of(entry: Entry) -> float | None:
    """The estimate of a simulated request, which may be wrong or missing; its `run` is what it really takes."""
    return entry["guess"]


def run_of(entry: Entry) -> float | None:
    """The estimate: the entry's own `run`, which plan() does not read; None where the history knows none."""
    return entry["run"]


def optional(values: st.SearchStrategy[Any]) -> st.SearchStrategy[Any]:
    return st.none() | values


RUNS = st.integers(1, 7200).map(float)


@st.composite
def waiters(draw: st.DrawFn, slots: int, known: bool = False) -> list[Entry]:
    """Waiters in arrival order, with any of the fields that change how the plan reads them."""
    found: list[Entry] = []
    for number, waited in enumerate(sorted(draw(st.lists(st.integers(0, 9000), max_size=8)), reverse=True)):
        count = draw(st.integers(1, slots) | st.integers(1, max(1, slots // 4)))
        entry: Entry = {"label": f"w{number}", "cmd": "work", "count": count, "state": "waiting",
                        "since": stamp(-waited), "priority": draw(st.sampled_from(sorted(CLASSES))),
                        "run": draw(RUNS if known else optional(RUNS))}
        extra = draw(st.sampled_from(("", "", "all", "range", "until", "reserved", "yielded", "lock", *2 * ("group",))))
        if extra == "all":
            entry.update(all=True, count=slots)
        elif extra == "range":
            entry["max_count"] = draw(st.integers(count, slots + 4))
        elif extra == "until":
            entry["until"] = stamp(draw(st.integers(1, 7200)))
        elif extra == "reserved":
            entry["reserved"] = float(M + draw(st.integers(-7200, 7200)))
        elif extra == "yielded":
            away = draw(st.integers(0, waited))  # since its present yield; `yielded` is what earlier ones took
            entry.update(granted=stamp(-waited), yielded_at=float(M - away),
                         yielded=float(draw(st.integers(0, waited - away))),
                         rank=float(M - draw(st.integers(0, 9000))))
        elif extra == "lock":
            entry.update(granted=stamp(-waited), yielded_at=float(M - waited), lock="/tmp/lock")
        elif extra == "group":
            entry["meta"] = {"group": "browser"}
        found.append(entry)
    return found


@st.composite
def holders(draw: st.DrawFn, slots: int, known: bool = False) -> list[Entry]:
    """Held leases; together they may hold more than `slots`, as after the capacity shrank."""
    return [{"label": f"h{number}", "cmd": "work", "count": draw(st.integers(1, slots)), "state": "held",
             "since": stamp(-ran), "granted": stamp(-ran), "priority": "normal",
             "run": draw(RUNS if known else optional(RUNS)), "meta": draw(st.sampled_from(({}, {"group": "browser"})))}
            for number, ran in enumerate(draw(st.lists(st.integers(0, 7200), max_size=4)))]


@st.composite
def queues(draw: st.DrawFn, known: bool = False) -> tuple[list[Entry], list[Entry], int]:
    slots = draw(st.integers(1, 12))
    return draw(waiters(slots, known)), draw(holders(slots, known)), slots


@st.composite
def crowds(draw: st.DrawFn, known: bool = True) -> tuple[list[Entry], list[Entry], int]:
    """A head that waits for one lease, and behind it small long requests, which can pass only on slots it will not
    need, or leases back from a yield, which pass by the rest of their run (unknown where not `known`): rare among
    queues()."""
    slots = draw(st.integers(4, 12))
    taken = draw(st.integers(1, slots - 1))
    base: Entry = {"cmd": "work", "state": "waiting", "priority": "normal"}
    lease = {**base, "label": "lease", "count": taken, "state": "held", "since": stamp(0), "granted": stamp(0),
             "run": 3600.0}
    head = {**base, "label": "head", "count": draw(st.integers(slots - taken + 1, slots)), "since": stamp(-3000),
            "run": 60.0}
    small = [{**base, "label": f"small{number}", "count": count, "since": stamp(-60), "run": 7200.0}
             for number, count in enumerate(draw(st.lists(st.integers(1, 3), min_size=1, max_size=5)))]
    for entry in small:
        if draw(st.booleans()):
            ran, away = draw(st.integers(0, 9000)), draw(st.integers(0, 3000))
            entry.update(since=stamp(-ran - away), granted=stamp(-ran - away), yielded_at=float(M - away),
                         rank=float(M - 60), run=draw(RUNS) if known else None)
    return [head, *small], [lease], slots


@st.composite
def overtaken(draw: st.DrawFn) -> tuple[list[Entry], list[Entry], int]:
    """A batch waiter promised a start, and work that came after it, with one lease running: rare among queues()."""
    slots = draw(st.integers(2, 12))
    taken = draw(st.integers(1, slots - 1))
    base: Entry = {"cmd": "work", "state": "waiting"}
    lease: Entry = {**base, "label": "lease", "count": taken, "state": "held", "since": stamp(-60),
                    "granted": stamp(-60), "priority": "normal", "run": draw(RUNS), "meta": {}}
    first = {**base, "label": "first", "count": draw(st.integers(slots - taken + 1, slots)), "since": stamp(-1700),
             "priority": "batch", "run": 60.0, "reserved": float(M + draw(st.integers(-1200, 7200)))}
    later = [{**base, "label": f"later{number}", "count": draw(st.integers(1, slots)), "since": stamp(-waited),
              "priority": draw(st.sampled_from(sorted(CLASSES))), "run": draw(optional(RUNS))}
             for number, waited in enumerate(sorted(draw(st.lists(st.integers(0, 1600), min_size=1, max_size=5)),
                                                    reverse=True))]
    return [first, *later], [lease], slots


ORDERS = st.fixed_dictionaries({
    "order": st.sampled_from(("backfill", "window")),
    "limit": st.sampled_from((0.0, 3600.0)),
    "safety": st.sampled_from((1.0, 3.0)),
    "reservation_timeout": st.sampled_from((0.0, 1800.0)),
    "group_caps": st.sampled_from(({}, {"browser": 1})),
}).map(lambda chosen: {**sf_config.ORDER_DEFAULTS, **chosen})
WINDOWS = st.sampled_from((0.0, 600.0))


def size(entry: Entry, slots: int) -> int:
    return max(entry["count"], slots) if entry.get("all") else entry["count"]


def served(entry: Entry, order: dict[str, Any]) -> int:
    return CLASSES[sf_schedule.effective_priority(entry, order, M)]


def end_of(entry: Entry, order: dict[str, Any]) -> float:
    """When an entry of known run is expected to end if it runs from M on, by its own fields: what it ran before (a
    lease that yielded stopped then) counts towards its run, and one past its run goes on for a share of it."""
    ran = 0.0
    if "granted" in entry:
        granted = calendar.timegm(time.strptime(entry["granted"], "%Y-%m-%dT%H:%M:%SZ"))
        ran = entry.get("yielded_at", M) - granted - entry.get("yielded", 0.0)
    return M + max(entry["run"] - ran, order["overrun"] * ran)


def free_from(count: int, slots: int, holding: list[tuple[float, int]]) -> float:
    """When `count` slots are free, by the (end, slots) of what holds them: counted at each end, unlike free_at()."""
    moments = sorted({float(M), *(end for end, _ in holding)})
    return next(at for at in moments if slots - sum(taken for end, taken in holding if end > at) >= count)


class PlanTests(unittest.TestCase):
    @settings(max_examples=300)
    @given(queue=queues(), other=st.integers(0, 3), order=ORDERS, window=WINDOWS)
    def test_capacity_is_never_exceeded_and_every_grant_is_a_waiters_own(
            self, queue: tuple[list[Entry], list[Entry], int], other: int, order: dict[str, Any],
            window: float) -> None:
        waiting, held, slots = queue
        before = copy.deepcopy((waiting, held, order))
        found = sf_schedule.plan(waiting, held, slots, M, estimate=run_of, other=other, settings=order, window=window)
        self.assertEqual(before, (waiting, held, order), "the plan changed what it was given")

        used = sum(size(entry, slots) for entry in held) + other
        self.assertLessEqual(sum(map(found.granted_count, found.grants)), max(0, slots - used))
        granted = {id(entry) for entry in found.grants}
        self.assertEqual(len(found.grants), len(granted), "one waiter was granted twice")
        self.assertLessEqual(granted, {id(entry) for entry in waiting})
        for entry in found.grants:
            self.assertNotIn("lock", entry, "a lease waiting on a lock was granted")
            asked = entry["count"]
            self.assertLessEqual(asked, found.granted_count(entry))
            self.assertLessEqual(found.granted_count(entry), max(asked, entry.get("max_count", asked)))
        if order["group_caps"]:
            running = sum(bool(entry["meta"]) for entry in held)
            self.assertLessEqual(sum("meta" in entry for entry in found.grants), max(0, 1 - running))
        for entry in (found.head, *(entry for entry, _ in found.dropped)):
            self.assertTrue(entry is None or id(entry) not in granted, "a waiter is granted and held back at once")

    @settings(max_examples=300)
    @given(queue=queues(), order=ORDERS, window=WINDOWS)
    def test_an_idle_machine_starts_something(
            self, queue: tuple[list[Entry], list[Entry], int], order: dict[str, Any], window: float) -> None:
        waiting, _, slots = queue
        found = sf_schedule.plan(waiting, [], slots, M, estimate=run_of, settings=order, window=window)
        self.assertEqual(any("lock" not in entry for entry in waiting), bool(found.grants))

    @settings(max_examples=300)
    @given(queue=queues(), order=ORDERS, window=WINDOWS)
    def test_a_like_request_of_a_lower_class_or_later_arrival_never_starts_first(
            self, queue: tuple[list[Entry], list[Entry], int], order: dict[str, Any], window: float) -> None:
        waiting, held, slots = queue
        plain = [entry for entry in waiting if not {"lock", "rank", "meta", "max_count", "all"} & set(entry)]
        for entry in plain:  # alike but for class and arrival
            entry.update(count=plain[0]["count"], run=plain[0]["run"])
        found = sf_schedule.plan(waiting, held, slots, M, estimate=run_of, settings=order, window=window)
        granted = {id(entry) for entry in found.grants}
        for index, first in enumerate(plain):
            for second in plain[index + 1:]:
                if order["order"] == "window" or served(first, order) >= served(second, order):
                    self.assertFalse(id(second) in granted and id(first) not in granted,
                                     f"{second['label']} started before {first['label']}")

    @settings(max_examples=300)
    @given(queue=queues(), order=ORDERS, window=WINDOWS)
    def test_a_batch_request_is_no_head_while_other_work_waits(
            self, queue: tuple[list[Entry], list[Entry], int], order: dict[str, Any], window: float) -> None:
        waiting, held, slots = queue
        order = {**order, "order": "backfill"}
        found = sf_schedule.plan(waiting, held, slots, M, estimate=run_of, settings=order, window=window)
        if found.head is None or served(found.head, order) > 0:
            return
        granted = {id(entry) for entry in found.grants}
        self.assertEqual([], [entry["label"] for entry in waiting if served(entry, order) > 0
                              and id(entry) not in granted and "lock" not in entry
                              and id(entry) not in found.group_capped])

    @settings(max_examples=500)
    @given(queue=queues() | overtaken(), order=ORDERS, window=WINDOWS)
    def test_a_batch_reservation_binds_nobody_while_other_work_waits(
            self, queue: tuple[list[Entry], list[Entry], int], order: dict[str, Any], window: float) -> None:
        """fathers#322: beside a normal or interactive request, left waiting or started at once, the plan is the one
        without the starts promised to waiters served as batch."""
        waiting, held, slots = queue
        order = {**order, "order": "backfill", "group_caps": {}}
        bare = [{key: value for key, value in entry.items() if key != "reserved"} if served(entry, order) == 0
                else dict(entry) for entry in waiting]

        def outcome(entries: list[Entry]) -> tuple[object, ...]:
            found = sf_schedule.plan(entries, held, slots, M, estimate=run_of, settings=order, window=window,
                                     reserve_head=True)
            return ([(entry["label"], found.granted_count(entry)) for entry in found.grants],
                    found.head and found.head["label"], found.reserved,
                    [entry["label"] for entry in sf_schedule.ranked(entries, order, M)])

        if any(served(entry, order) > 0 and "lock" not in entry for entry in waiting):
            self.assertEqual(outcome(bare), outcome(waiting))

    @settings(max_examples=500)
    @given(queue=queues(known=True) | crowds(), order=ORDERS, window=WINDOWS)
    def test_what_passes_the_head_never_delays_its_start(
            self, queue: tuple[list[Entry], list[Entry], int], order: dict[str, Any], window: float) -> None:
        waiting, held, slots = queue
        order = {**order, "order": "backfill"}
        found = sf_schedule.plan(waiting, held, slots, M, estimate=run_of, settings=order, window=window,
                                 reserve_head=True)
        if found.head is None:
            return
        head = found.head
        ranked = sf_schedule.ranked(waiting, order, M)
        place = {id(entry): number for number, entry in enumerate(ranked)}
        ahead = [entry for entry in found.grants if place[id(entry)] < place[id(head)]]

        def start_beside(grants: list[Entry]) -> float:
            holding = [(entry, size(entry, slots)) for entry in held]
            holding += [(entry, found.granted_count(entry)) for entry in grants]
            return free_from(head["count"], slots, [(end_of(entry, order), taken) for entry, taken in holding])

        start = start_beside(ahead)
        self.assertEqual(start, start_beside(found.grants))
        assert found.reserved is not None
        self.assertLessEqual(found.reserved, start)
        if served(head, order) > 0 or not any(served(entry, order) > 0 for entry in ahead):
            # else the promise to a batch head lapsed: normal or interactive work starts ahead of it (fathers#322)
            self.assertLessEqual(found.reserved, head.get("reserved", start), "the promised start moved later")

    @settings(max_examples=500)
    @given(queue=queues() | crowds(known=False), other=st.sampled_from((0, 0, 0, 1)), order=ORDERS, window=WINDOWS,
           p90=st.none() | RUNS)
    def test_a_forecast_starts_now_what_the_plan_starts(
            self, queue: tuple[list[Entry], list[Entry], int], other: int, order: dict[str, Any], window: float,
            p90: float | None) -> None:
        """fathers#322: a forecast's first look is the plan's, whatever run is unknown or past its estimate."""
        waiting, held, slots = queue
        order = {**order, "order": "backfill"}  # the only order that is forecast

        def p90_of(entry: Entry) -> float | None:
            return p90

        found = sf_schedule.plan(waiting, held, slots, M, estimate=run_of, other=other, settings=order, window=window,
                                 p90=p90_of)
        starts = sf_schedule.forecast(waiting, held, slots, M, run_of, other, order, window, p90_of)
        self.assertEqual([entry["label"] for entry in waiting if any(entry is g for g in found.grants)],
                         [entry["label"] for entry in waiting if starts.get(id(entry)) == M])


@st.composite
def workloads(draw: st.DrawFn) -> tuple[int, list[tuple[int, Entry]]]:
    """A capacity and the requests that come to it, each at its step, with the run it will really have and a guess
    of it."""
    slots = draw(st.integers(1, 8))
    arrivals = sorted(draw(st.lists(st.integers(0, 60), min_size=1, max_size=20)))
    return slots, [(at, {"label": f"r{number}", "cmd": "work", "count": draw(st.integers(1, slots)),
                         "state": "waiting", "since": stamp(at * STEP),
                         "priority": draw(st.sampled_from(sorted(CLASSES))),
                         "run": float(STEP * draw(st.integers(1, 40))), "guess": draw(optional(RUNS)),
                         "meta": draw(st.sampled_from(({}, {"group": "browser"})))})
                   for number, at in enumerate(arrivals)]


def steps_of(arrivals: list[tuple[int, Entry]]) -> int:
    """The steps within which every request has started, when an idle machine always starts one: one lease at a time
    at the worst, after the last arrival."""
    return 61 + sum(int(entry["run"]) // STEP for _, entry in arrivals)


def simulate(slots: int, arrivals: list[tuple[int, Entry]], steps: int, order: dict[str, Any],
             estimate: sf_schedule.Estimate = run_of) -> tuple[dict[str, int], dict[str, float]]:
    """The step each request starts at, with one look a step that grants and keeps reservations as grant() does; and
    the earliest start each head was promised, kept here because reservations() may drop the entry's own. A batch
    request that waited beside normal or interactive work is left out: it lets that go first (#5), and with it its
    place before the batch requests behind it."""
    waiting: list[Entry] = []
    held: list[Entry] = []
    started: dict[str, int] = {}
    promised: dict[str, float] = {}
    deferred: set[str] = set()
    for step in range(steps):
        moment = M + step * STEP
        waiting += [entry for at, entry in arrivals if at == step]
        held = [entry for entry in held if started[entry["label"]] * STEP + entry["run"] > step * STEP]
        found = sf_schedule.plan(waiting, held, slots, moment, estimate=estimate, settings=order)
        if any(entry["priority"] != "batch" for entry in waiting):
            deferred |= {entry["label"] for entry in waiting if entry["priority"] == "batch"}
        if found.head is not None and found.reserved is not None:
            label = found.head["label"]
            promised[label] = min(found.reserved, promised.get(label, found.reserved))
        sf_schedule.reservations(waiting, found)
        for entry in found.grants:
            entry.update(state="held", granted=stamp(step * STEP))
            started[entry["label"]] = step
            held.append(entry)
        waiting = [entry for entry in waiting if entry["state"] == "waiting"]
        if sum(entry["count"] for entry in held) > slots:
            raise AssertionError(f"overbooked at step {step}")
    return started, {label: start for label, start in promised.items() if label not in deferred}


class NoStarvationTests(unittest.TestCase):
    @settings(max_examples=150)
    @given(workload=workloads(), order=st.just(sf_config.ORDER_DEFAULTS) | ORDERS)
    def test_every_request_starts_in_any_order_and_whatever_the_estimates(
            self, workload: tuple[int, list[tuple[int, Entry]]], order: dict[str, Any]) -> None:
        slots, arrivals = workload
        started, _ = simulate(slots, arrivals, steps_of(arrivals), order, estimate=guess_of)
        self.assertEqual({entry["label"] for _, entry in arrivals}, set(started))

    @settings(max_examples=150)
    @given(workload=workloads())
    def test_a_head_starts_by_its_promised_start(
            self, workload: tuple[int, list[tuple[int, Entry]]]) -> None:
        slots, arrivals = workload
        # Exact estimates: with the overrun guess a lease near its end is projected past it, and a request may take
        # slots as spare that the head needs a little sooner. No ageing: a request that came before the head and
        # ages into its class goes ahead of it.
        order = {**sf_config.ORDER_DEFAULTS, "overrun": 0.0, "aging_batch": 0.0, "aging_normal": 0.0}
        started, promised = simulate(slots, arrivals, steps_of(arrivals), order)
        for label, start in promised.items():
            self.assertIn(label, started)
            self.assertLessEqual(M + started[label] * STEP, start, f"{label} started after its promised start")

    @settings(max_examples=60)
    @given(slots=st.integers(2, 6), priority=st.sampled_from(sorted(CLASSES)),
           kinds=st.lists(st.tuples(st.integers(1, 6), st.integers(1, 5), st.sampled_from(sorted(CLASSES))),
                          min_size=1, max_size=5))
    def test_an_endless_stream_of_any_class_cannot_starve_a_request_for_every_slot(
            self, slots: int, priority: str, kinds: list[tuple[int, int, str]]) -> None:
        order = {**sf_config.ORDER_DEFAULTS, "interactive": 300.0, "aging_batch": 600.0}
        longest, ahead = 5, 300 // STEP  # steps a run takes; interactive requests that may still go before it
        waits = int(sf_config.OVERTAKE_WINDOW) // STEP + (600 // STEP if priority == "batch" else 0)
        bound = waits + (ahead + 1) * longest
        large: Entry = {"label": "large", "cmd": "work", "count": slots, "state": "waiting", "since": stamp(0),
                        "priority": priority, "run": float(STEP)}
        arrivals = [(0, large)]
        for step in range(bound + 1):
            count, run, other = kinds[step % len(kinds)]
            arrivals.append((step, {"label": f"s{step}", "cmd": "work", "count": min(count, slots),
                                    "state": "waiting", "since": stamp(step * STEP), "priority": other,
                                    "run": float(run * STEP)}))
        self.assertIn("large", simulate(slots, arrivals, bound + 1, order)[0])


if __name__ == "__main__":
    unittest.main()
