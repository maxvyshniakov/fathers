#!/usr/bin/env python3
"""The expected-peak memory budget (fathers#9) as the readers report it (fathers#206, fathers#214): grant() holds a
request back beside running leases whose expected peak memory and the request's exceed `memory_share` of the memory
(including the 2nd+ grant on an initially idle host); the dashboard's admission, its `memory_budget_block` and
`advise` share the same Admission seam. Admission alone, then grant(), the dashboard block and `advise` on injected
queues."""
from __future__ import annotations

from pathlib import Path as _Path
import sys as _path_sys

_path_sys.path.insert(0, str(_Path(__file__).resolve().parents[1] / "src"))
import json
import os
import time
from typing import Any, ClassVar
import unittest
from unittest import mock

from test_slotfather import SlotCase

from slotfather import board as sf_board
from slotfather import config as sf_config
from slotfather import leases as sf_leases
from slotfather import process as sf_process
from slotfather import query as sf_query
from slotfather import schedule as sf_schedule
from slotfather import state as sf_state

DEFAULTS: dict[str, Any] = dict(sf_config.ORDER_DEFAULTS)
M = 1_800_000_000.0
SINCE = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(M))
HELD: list[dict[str, Any]] = [{"count": 1, "label": "running", "since": SINCE, "granted": SINCE, "state": "held"}]


class AdmissionBudgetTests(unittest.TestCase):
    """Admission under memory_share saturation: 16 GiB (85% = 13926.4 MB), 4 slots."""

    def adm(
        self,
        waiters: list[dict[str, Any]],
        held: list[dict[str, Any]],
        *,
        peaks: dict[str, float] | None = None,
        ram_mb: float | None = 16384.0,
        memory: tuple[str, str | None] = ("normal", None),
        **settings: float,
    ) -> sf_schedule.Admission:
        table = peaks or {}
        mem_est: sf_schedule.Estimate | None = (
            (lambda e: table.get(str(e.get("label", "")))) if peaks is not None else None
        )
        return sf_schedule.Admission(
            waiters,
            held,
            4,
            M,
            settings={**DEFAULTS, **settings},
            host=sf_schedule.Host(memory=memory, ram_mb=ram_mb),
            memory_estimate=mem_est,
        )

    def test_over_the_share_holds_and_says_why(self) -> None:
        waiter = {"count": 1, "label": "b", "since": SINCE, "state": "waiting"}
        over = self.adm([waiter], HELD, peaks={"running": 9500.0, "b": 4500.0}).plan_grants()
        expected = "expected memory 14000 MB exceeds 13926 MB (85% of 16384 MB)"
        self.assertEqual([], over.started)
        self.assertEqual([(waiter, sf_schedule.GateBlock("budget", expected))], over.gated)
        self.assertEqual(expected, over.reason)

        at_limit = self.adm([waiter], HELD, peaks={"running": 9500.0, "b": 4426.4}).plan_grants()
        self.assertEqual([waiter], [s.entry for s in at_limit.started])
        self.assertEqual([], at_limit.gated)

    def test_unknown_memory_or_no_share_has_no_budget(self) -> None:
        waiter = {"count": 1, "label": "b", "since": SINCE, "state": "waiting"}
        for ram_mb, share in ((None, 0.85), (0.0, 0.85), (16384.0, 0.0)):
            with self.subTest(ram_mb=ram_mb, share=share):
                adm = self.adm([waiter], HELD, peaks={"running": 1e9, "b": 1e9}, ram_mb=ram_mb, memory_share=share)
                outcome = adm.plan_grants()
                self.assertEqual([waiter], [s.entry for s in outcome.started])
                self.assertEqual(2, adm.dashboard_room().admission)
                self.assertEqual(3, self.adm([], HELD, peaks={"running": 1e9}, ram_mb=ram_mb,
                                             memory_share=share).dashboard_room().admission)
                self.assertIsNone(adm.dashboard_room().memory_budget_block)

    def test_two_waiters_on_an_idle_host_exceeding_memory_share_admit_only_the_first(self) -> None:
        """fathers#214: _gate checks memory_share on the 2nd+ grant of an initially idle host."""
        first = {"count": 1, "label": "first", "since": SINCE, "state": "waiting"}
        second = {"count": 1, "label": "second", "since": SINCE, "state": "waiting"}
        adm = self.adm([first, second], [], peaks={"first": 9000.0, "second": 9000.0}, ram_mb=16384.0)
        outcome = adm.plan_grants()
        expected = "expected memory 18000 MB exceeds 13926 MB (85% of 16384 MB)"
        self.assertEqual([first], [s.entry for s in outcome.started])
        self.assertEqual([(second, sf_schedule.GateBlock("budget", expected))], outcome.gated)
        self.assertEqual(expected, outcome.reason)
        # Dashboard room also sees that a generic probe behind `first` exceeds memory_share on the idle host.
        probe_adm = self.adm([first], [], peaks={"first": 9000.0, "": 9000.0}, ram_mb=16384.0)
        self.assertEqual(0, probe_adm.dashboard_room().admission)

    def test_held_leases_that_fill_the_share_close_dashboard_admission(self) -> None:
        over = self.adm([], HELD, peaks={"running": 12000.0, "": 2048.0})
        self.assertEqual(0, over.dashboard_room().admission)
        self.assertIn("expected memory 14048 MB exceeds 13926 MB", over.dashboard_room().memory_budget_block or "")
        fits = self.adm([], HELD, peaks={"running": 11000.0, "": 2048.0})
        self.assertEqual(3, fits.dashboard_room().admission)
        self.assertIsNone(fits.dashboard_room().memory_budget_block)

    def test_the_default_estimate_counts_for_a_request_of_unknown_peak(self) -> None:
        self.assertEqual(3, self.adm([], HELD, peaks={"running": 11000.0}).dashboard_room().admission)
        self.assertEqual(
            0, self.adm([], HELD, peaks={"running": 11000.0}, memory_default_mb=4000.0).dashboard_room().admission
        )

    def test_an_idle_machine_starts_its_first_request(self) -> None:
        room = self.adm([], [], peaks={"": 99999.0}).dashboard_room()
        self.assertEqual((4, None), (room.admission, room.memory_budget_block))

    def test_the_budget_also_closes_the_one_slot_a_warning_admits(self) -> None:
        warn = ("warning", "level 2")
        self.assertEqual(
            0, self.adm([], HELD, peaks={"running": 12000.0, "": 2048.0}, memory=warn).dashboard_room().admission
        )
        self.assertEqual(
            1, self.adm([], HELD, peaks={"running": 1000.0}, memory=warn).dashboard_room().admission
        )


class BudgetTurnTests(unittest.TestCase):
    """fathers#323: a waiter the budget holds back gets its turn, though smaller requests that fit it keep coming."""

    PEAKS: ClassVar[dict[str, float]] = {"big": 3900.0, "whole": 6000.0}  # every other request: 256 MB

    def stream(self, waiter: str, *, run: float | None, order: str = "backfill", hours: int = 3) -> float | None:
        """Seconds until `waiter` starts on 4 slots and 4096 MB while a 256 MB request that runs two minutes comes
        every minute; None when it does not within `hours`."""
        settings = {**DEFAULTS, "memory_share": 0.0, "memory_budget_mb": 4096.0, "order": order}
        held = [self.request("s0", 0, state="held")]
        waiters = [self.request(waiter, 0)]
        for at in range(0, hours * 3600, 60):
            held = [e for e in held if M + at - (sf_config.seconds(e["granted"]) or 0) < 120]
            if at:
                waiters.append(self.request(f"s{at}", at))
            outcome = sf_schedule.Admission(
                waiters, held, 4, M + at, settings=settings, estimate=lambda _entry: run,
                memory_estimate=lambda e: self.PEAKS.get(e["label"], 256.0),
            ).plan_grants()
            sf_schedule.reservations(waiters, outcome.keeper)
            sf_schedule.head_drops(waiters, outcome.keeper, M + at)
            for item in outcome.started:
                if item.entry["label"] == waiter:
                    return float(at)
                waiters = [e for e in waiters if e is not item.entry]
                held.append({**item.entry, "state": "held", "granted": self.stamp(at)})
        return None

    def stamp(self, at: float) -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(M + at))

    def request(self, label: str, at: float, state: str = "waiting") -> dict[str, Any]:
        return {"count": 1, "label": label, "since": self.stamp(at), "state": state,
                **({"granted": self.stamp(at)} if state == "held" else {})}

    def test_a_stream_of_small_requests_does_not_starve_a_large_one(self) -> None:
        for waiter, run, order in (("big", 120.0, "backfill"), ("big", None, "backfill"), ("big", 120.0, "window"),
                                   ("whole", 120.0, "backfill")):  # over the budget: it runs alone
            with self.subTest(waiter=waiter, run=run, order=order):
                started = self.stream(waiter, run=run, order=order)
                assert started is not None, f"{waiter} starved"
                self.assertGreaterEqual(started, sf_config.OVERTAKE_WINDOW, "small ones pass within the window")
                self.assertLessEqual(started, sf_config.OVERTAKE_WINDOW + 300)

    def blocked(self, small_mb: float, small_run: float) -> sf_schedule.Admission:
        """`big` (3500 of 4096 MB) waits past its window for a 3000 MB lease with 1000 s left; `small` came after."""
        peaks = {"running": 3000.0, "big": 3500.0, "small": small_mb}
        runs = {"running": 2000.0, "big": 100.0, "small": small_run}
        return sf_schedule.Admission(
            [self.request("big", 0), self.request("small", 900)], [self.request("running", 0, state="held")], 4,
            M + 1000, settings={**DEFAULTS, "memory_share": 0.0, "memory_budget_mb": 4096.0},
            estimate=lambda e: runs[e["label"]], memory_estimate=lambda e: peaks.get(e["label"], 256.0))

    def test_what_passes_the_waiter_ends_before_its_start_or_leaves_it_its_memory(self) -> None:
        for small_mb, small_run, passes in ((1000.0, 300.0, True), (596.0, 9000.0, True), (597.0, 9000.0, False)):
            with self.subTest(small_mb=small_mb, small_run=small_run):
                outcome = self.blocked(small_mb, small_run).plan_grants()
                self.assertEqual(["small"] if passes else [], [item.entry["label"] for item in outcome.started])
                assert outcome.plan.head is not None
                self.assertEqual(("big", M + 2000), (outcome.plan.head["label"], outcome.plan.reserved))
                self.assertEqual(["budget"], [block.kind for _, block in outcome.gated])

    def test_the_readers_tell_what_the_waiter_holds_back(self) -> None:
        adm = self.blocked(597.0, 9000.0)
        big, small = adm.forecast().values()
        self.assertEqual((True, M + 2000, None), (big["head"], big["reserved"], big["est_start"]))
        self.assertIn("expected memory 6500 MB exceeds 4096 MB", big["memory_wait"])
        self.assertEqual((M + 2100, None), (small["est_start"], small["memory_wait"]), "it starts once big has run")
        self.assertEqual((0, 0), (adm.room("small"), adm.room("small", gated=True)))


class UnstartedGrantTests(unittest.TestCase):
    """fathers#323: a waiter that memory pressure or CPU load holds back takes neither memory nor slots from those
    behind it, so it neither keeps them waiting nor makes one of them the head."""

    PEAKS: ClassVar[dict[str, float]] = {"running": 1000.0, "first": 2000.0, "second": 1500.0}

    def look(self, host: sf_schedule.Host, first: int = 1, second: int = 1) -> tuple[
            list[dict[str, Any]], sf_schedule.Admission]:
        """4 slots and 4096 MB, one lease running: `first` and `second` each fit beside it, not both."""
        waiters: list[dict[str, Any]] = [
            {"count": count, "label": label, "since": SINCE, "state": "waiting"}
            for label, count in (("first", first), ("second", second))]
        return waiters, sf_schedule.Admission(
            waiters, HELD, 4, M + 1000, settings={**DEFAULTS, "memory_share": 0.0, "memory_budget_mb": 4096.0},
            host=host, memory_estimate=lambda e: self.PEAKS.get(e["label"], 256.0))

    def test_a_larger_request_a_warning_refuses_leaves_its_memory_to_a_one_slot_request(self) -> None:
        (first, second), adm = self.look(sf_schedule.Host(("warning", "level 2")), first=2)
        outcome = adm.plan_grants()
        self.assertEqual([second], [item.entry for item in outcome.started])
        self.assertEqual([(first, sf_schedule.GateBlock("memory", sf_schedule.WARNING_WAIT))], outcome.gated)

    def test_a_request_behind_an_unstarted_one_is_promised_no_start(self) -> None:
        hosts = {"memory": sf_schedule.Host(("short", "swap high")),
                 "load": sf_schedule.Host(averages=(40.0, 40.0, 40.0), cores=4)}
        for kind, host in hosts.items():
            for second in (1, 3):  # beside `first` it is short of memory, or of slots as well
                with self.subTest(kind=kind, second=second):
                    waiters, adm = self.look(host, second=second)
                    outcome = adm.plan_grants()
                    self.assertEqual([], outcome.started)
                    self.assertEqual([kind, kind], [block.kind for _, block in outcome.gated])
                    self.assertEqual([], sf_schedule.reservations(waiters, outcome.keeper))
                    self.assertEqual([False, False], [found["head"] for found in adm.forecast().values()])
                    self.assertIsNone(adm.dashboard_room().reserved)

    def test_what_runs_still_makes_a_waiter_the_head_under_pressure(self) -> None:
        waiters, adm = self.look(sf_schedule.Host(("short", "swap high")), second=4)
        sf_schedule.reservations(waiters, adm.plan_grants().keeper)
        self.assertEqual([False, True], ["reserved" in entry for entry in waiters])

    def test_a_shared_order_that_differs_keeps_no_phantom_reservation_either(self) -> None:
        waiters, _ = self.look(sf_schedule.Host())
        shared = {**DEFAULTS, "memory_share": 0.0, "memory_budget_mb": 4096.0}
        keeper = sf_schedule.Admission(
            waiters, HELD, 4, M + 1000, settings={**shared, "warning_admits": 0.0}, shared_settings=shared,
            host=sf_schedule.Host(("short", "swap high")), memory_estimate=lambda e: self.PEAKS[e["label"]],
        ).plan_grants().keeper
        self.assertEqual([], sf_schedule.reservations(waiters, keeper))


class YieldBudgetTests(unittest.TestCase):
    """fathers#323: no lease is asked to yield for a waiter that the memory budget would still hold back."""

    def test_a_holder_is_asked_only_for_a_waiter_its_yield_starts(self) -> None:
        since = {"since": SINCE, "granted": SINCE, "state": "held"}
        lease = {"count": 2, "label": "lease", "priority": "batch", "yieldable": True, **since}
        held = [{"count": 2, "label": "other", **since}, lease]
        settings = {**DEFAULTS, "memory_share": 0.0, "memory_budget_mb": 4096.0}
        big, small = ({"count": 1, "label": label, "priority": "interactive", "since": SINCE, "state": "waiting"}
                      for label in ("big", "small"))
        for big_mb, asker in ((3500.0, None), (3000.0, big)):
            peaks = {"other": 1000.0, "big": big_mb}
            budget = sf_schedule.Budget(settings, sf_schedule.Host(), lambda e, p=peaks: p.get(e["label"], 700.0))
            expected = [] if asker is None else [(lease, asker)]
            with self.subTest(big_mb=big_mb):
                self.assertEqual(expected, sf_schedule.yield_asks(
                    [big, small], held, 4, M + 1000, settings=settings, budget=budget))
                self.assertEqual(expected, sf_schedule.idle_asks(
                    [big, small], held, [lease], 4, M + 1000, settings=settings, budget=budget))


class BudgetReaderTests(unittest.TestCase):
    def test_ram_is_not_read_without_a_share_of_it(self) -> None:
        def ram() -> float:
            raise AssertionError("RAM was read")
        adm = sf_schedule.Admission(
            [], HELD, 4, M, settings={**DEFAULTS, "memory_share": 0.0, "memory_budget_mb": 4096.0},
            host=sf_schedule.Host(ram_mb=ram), memory_estimate=lambda _entry: 3000.0)
        room, advice = adm.dashboard_room(), adm.advise_block("next", "work")
        reason = "expected memory 6000 MB exceeds 4096 MB (configured budget)"
        for found in (room, advice):
            self.assertEqual((reason, 4096.0, 3000.0),
                             (found.memory_budget_block, found.memory_budget_mb, found.memory_expected_mb))
        self.assertEqual(0, room.admission)


class ReaderTests(SlotCase):
    """grant(), the dashboard block and `advise` on an injected queue of 4 slots, 12 cores and 64 GiB (budget
    55705.6 MB); SLOTFATHER_MEMORY_DEFAULT_MB raises every unknown peak to fill it."""

    def setUp(self) -> None:
        super().setUp()
        self.queue = self.state / "queue"
        self.queue.mkdir(parents=True)
        self.sequence = 0

    def entry(self, label: str, count: int, state: str = "waiting", **extra: Any) -> _Path:
        pid, start = self.holder()
        self.sequence += 1
        path = self.queue / f"{self.sequence:010d}-{pid}.json"
        path.write_text(json.dumps({"pid": pid, "start": start, "count": count, "label": label, "cmd": "fake",
                                    "since": "2026-11-12T00:00:00Z", "state": state,
                                    **({"granted": "2026-11-12T00:00:00Z"} if state == "held" else {}), **extra}))
        return path

    def look(self, default_mb: str) -> tuple[dict[str, Any], dict[str, Any], str | None]:
        with mock.patch.dict(os.environ, {**self.env, "SLOTFATHER_MEMORY_DEFAULT_MB": default_mb}, clear=True):
            block = sf_board.dashboard_json(sf_board.dashboard_model())
            advice = sf_query.advise()
            why = sf_leases.grant(self.state, sf_process.processes())
        return block, advice, why

    def test_a_saturated_budget_closes_admission_as_grant_holds_the_waiter(self) -> None:
        self.entry("running", 1, "held")
        waiter = self.entry("waiter", 1)
        reason = "expected memory 60000 MB exceeds 55706 MB (85% of 65536 MB)"
        block, advice, why = self.look("30000")
        self.assertEqual((0, reason, None, None), (block["admission"], block["memory_budget_block"],
                                                   block["memory_block"], block["load_block"]))
        self.assertEqual((30000.0, 55705.6), (block["memory_expected_mb"], block["memory_budget_mb"]))
        self.assertEqual(reason, advice["memory_budget_block"])
        self.assertEqual(reason, why, "grant() holds the waiter for the same reason")
        self.assertEqual("waiting", json.loads(waiter.read_text())["state"])

    def test_two_waiters_on_an_idle_host_exceeding_memory_share_admit_only_the_first(self) -> None:
        first = self.entry("first", 1)
        second = self.entry("second", 1)
        reason = "expected memory 60000 MB exceeds 55706 MB (85% of 65536 MB)"
        with mock.patch.dict(os.environ, {**self.env, "SLOTFATHER_MEMORY_DEFAULT_MB": "30000"}, clear=True):
            why = sf_leases.grant(self.state, sf_process.processes())
        self.assertEqual(reason, why)
        self.assertEqual(("held", "waiting"),
                         (json.loads(first.read_text())["state"], json.loads(second.read_text())["state"]))

    def test_room_in_the_budget_leaves_admission_and_the_fields_open(self) -> None:
        self.entry("running", 1, "held")
        block, advice, why = self.look("2048")
        self.assertEqual((3, None, None), (block["admission"], block["memory_budget_block"],
                                           advice["memory_budget_block"]))
        self.assertIsNone(why)

    def test_an_idle_machine_reports_no_budget_block(self) -> None:
        block, advice, _ = self.look("99999")
        self.assertEqual((4, None, None), (block["admission"], block["memory_budget_block"],
                                           advice["memory_budget_block"]))

    def full_queue(self) -> tuple[_Path, _Path]:
        """Every slot held, half of them by a lease that would yield, and an interactive request for one."""
        self.entry("other", 2, "held")
        return (self.entry("lease", 2, "held", priority="batch", yieldable=True),
                self.entry("asker", 1, priority="interactive"))

    def test_a_yield_is_asked_and_taken_only_when_the_budget_lets_the_asker_start(self) -> None:
        def look(lease: _Path, _asker: _Path) -> bool:
            sf_leases.grant(self.state, sf_process.processes())
            return sf_state.marker(lease).exists()

        def by_hand(lease: _Path, _asker: _Path) -> bool:
            found = json.loads(lease.read_text())
            try:
                sf_leases.ask_yield(found["pid"], found["start"], self.state)
            except sf_config.SlotError as error:
                self.assertIn("would start in its slots", str(error))
            return sf_state.marker(lease).exists()

        def taken(lease: _Path, asker: _Path) -> bool:
            sf_state.write(sf_state.marker(lease), {"by": asker.stem, "label": "asker", "priority": "interactive",
                                                    "count": 1, "at": "2026-11-12T00:00:00Z"})
            return sf_leases.yield_lease(lease) is not None

        for name, act in (("look", look), ("by hand", by_hand), ("taken", taken)):
            for default_mb, starts in (("30000", False), ("2048", True)):
                with self.subTest(name=name, default_mb=default_mb):
                    for path in self.queue.iterdir():
                        path.unlink()
                    # saved, not this client's environment: every client's look asks alike
                    self.assertEqual(0, self.tool("order", "--memory-default-mb", default_mb).returncode)
                    with mock.patch.dict(os.environ, self.env, clear=True):
                        self.assertEqual(starts, act(*self.full_queue()))


if __name__ == "__main__":
    unittest.main()
