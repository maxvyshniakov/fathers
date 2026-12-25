#!/usr/bin/env python3
"""Replay the recorded queue through queue orders and compare the waits (#643).

  python3 tools/replay.py [--dir STATE] [--now ISO] [--slots N] [--since ISO] [--until ISO] [--json]

Reads history.jsonl (arrival, slots, run and label of every request that left the queue), queue.log (grants and
releases: they also give the requests whose slotfather recorded no history, placed in arrival order by their queue
sequence) and the live queue (holders still running count as running until --now; the runs of waiters, and of
requests that gave up but start in a replay, are the median of their kind). Every order runs on the same requests
in an event simulation: arrivals, ends, give-ups (a request that left the queue gives up after the wait it had,
and its entry says so as `run --wait` writes it)
and a look every POLL seconds while anyone waits, as waiters do. The memory policy is ignored. `window` and
`backfill` call the queue's own plan(), and yields its yield_asks(); the other orders are written here and were
not shipped. A request keeps the priority it recorded (history lines and queue entries since classes) and a live
waiter its `yieldable` and `until`; for older lines classify() gives a class from the label and command, and
yieldable() says whose client would yield (Straylight and Sid-Kit gates); an asked holder yields at the end of its
step, a
uniform time up to the policy's `step` seconds, and queues again with the rest of its run. It prints the
current order's replay against the recorded waits, then per order the waits of the requests that arrived from
--since (default the first request in the history) to --until, and the slot-hours idle meanwhile while someone
waited, while a waiter fitted the idle slots, and while a one-slot normal or interactive waiter did (`1-idle`). A
batch request for the whole machine lets waiting normal and interactive work go first by design (#5): its waits
count apart (`whole`), beside the headline. Reads only; run it from a checkout.
"""
from __future__ import annotations

from pathlib import Path as _Path
import sys as _path_sys

_path_sys.path.insert(0, str(_Path(__file__).resolve().parents[1] / "src"))
import argparse
import bisect
from collections.abc import Callable
import heapq
import json
import math
import os
from pathlib import Path
import random
import re
import sys
import time
from typing import Any, cast

from slotfather import config as sf_config
from slotfather import entry as sf_entry
from slotfather import estimates as sf_estimates
from slotfather import runtype as sf_runtype
from slotfather import schedule as sf_schedule
from slotfather import settings as sf_settings
from slotfather import state as sf_state

POLL = 10  # seconds between looks while anyone waits (SLOTFATHER_POLL_MAX)
ASSUMED_RUN = 600  # seconds a request that never ran and is like nothing else runs once the replay grants it


def stamp(moment: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(moment))


def grant(entry: dict[str, Any], moment: float) -> float:
    """Grants a waiter at `moment` as the queue does (entry.to_held(): a resumed lease's `granted` stays its first);
    returns the seconds it spent back in the queue since its last yield, 0 for one that never yielded."""
    away = sf_entry.epoch(entry.get("yielded_at"))
    sf_entry.to_held(entry, stamp(moment), moment)
    return 0.0 if away is None else moment - away


# The recorded requests

def log_requests(path: Path) -> list[dict[str, Any]]:
    """The requests queue.log (and queue.log.1 before it) saw leave, by queue sequence: {seq, pid, label, count,
    granted, ended}; `granted` is None for a waiter that left without a grant (its label is then unknown). Reaped
    leases have no sequence."""
    grants: dict[int, tuple[float, int, str]] = {}
    found: list[dict[str, Any]] = []
    lines: list[str] = []
    for part in (path.with_name(path.name + ".1"), path):  # the rotated part first (fathers#123)
        try:
            lines += part.read_text(errors="replace").splitlines()
        except FileNotFoundError:
            continue
    for line in lines:
        when, rest = sf_config.seconds(line[:20]), line[21:]
        if when is None:
            continue
        match = re.match(r"granted (\d+) to (.*) \(pid (\d+)\)$", rest)
        if match:
            grants[int(match[3])] = (when, int(match[1]), match[2])
            continue
        match = re.match(r"released (\d+) \((\d+)-(\d+)\.json\)$", rest)
        if match:
            pid = int(match[3])
            prev = grants.pop(pid, None)
            granted = prev[0] if prev is not None else None
            label = prev[2] if prev is not None else None
            found.append({"seq": int(match[2]), "pid": pid, "label": label, "count": int(match[1]),
                          "granted": granted, "ended": when})
            continue
        match = re.match(r"reaped held lease of (\d+) for (.*) \(pid (\d+) exited\)$", rest)
        if match and int(match[3]) in grants:
            granted, count, label = grants.pop(int(match[3]))
            found.append({"seq": None, "pid": int(match[3]), "label": label, "count": count, "granted": granted,
                          "ended": when})
    return found


def requests(directory: Path, moment: float) -> list[dict[str, Any]]:
    """The recorded requests, in arrival order: {label, cmd, count, arrival, run, patience, waited, source, outcome}.
    `run` is None where it never ran (estimated in the replay); `patience` is how long a request that left the queue
    waited before it gave up; `waited` is the recorded wait where known; `outcome` is the history's (a reaped lease
    holds its slots in the replay as it did, but its time is no run of its kind: the estimates leave it out).

    history.jsonl gives arrivals. A request it lacks (its holder ran a slotfather that records no history) is
    known from queue.log by its queue sequence: it arrived after the request before it in the sequence and before
    the one after it; one that was granted is taken to arrive at the latest such moment (its wait is a lower
    bound), one that left without a grant half way between."""
    found: list[dict[str, Any]] = []
    by_pid: dict[Any, list[tuple[float | None, dict[str, Any]]]] = {}
    for item in sf_state.journal(directory / "history.jsonl"):
        arrival = sf_config.seconds(item.get("queued"))
        if arrival is None or not isinstance(item.get("count"), int):
            continue
        granted = sf_config.seconds(item.get("granted"))
        request: dict[str, Any] = {
            "label": item.get("label"), "cmd": item.get("cmd"), "count": item["count"], "arrival": arrival,
            "run": item.get("ran") if granted is not None else None,
            "rss_peak_mb": item.get("rss_peak_mb"),
            "patience": item.get("waited") if granted is None else None,
            "waited": item.get("waited"), "source": "history", "outcome": item.get("outcome"),
            "priority": recorded_priority(item),
            "give_up": sf_config.seconds(item.get("until")) or (
                arrival + float(item["waited"]) if granted is None and isinstance(item.get("waited"), (int, float))
                else None
            ),
        }
        found.append(request)
        by_pid.setdefault(item.get("pid"), []).append((sf_config.seconds(item.get("ended")), request))
    start = min((float(r["arrival"]) for r in found), default=moment)
    arrivals: dict[int, float] = {}
    unknown: list[dict[str, Any]] = []
    for left in log_requests(directory / "queue.log"):
        known = [
            r for ended, r in by_pid.get(left["pid"], ())
            if ended is not None and abs(ended - float(left["ended"])) <= 2
        ]
        if known:
            if left["seq"] is not None:
                arrivals[int(left["seq"])] = float(known[0]["arrival"])
        elif float(left["ended"]) >= start:
            unknown.append(left)
    live: list[dict[str, Any]] = []
    if (directory / "queue").is_dir():
        for path, entry in sf_state.entries(directory):
            arrival = sf_config.seconds(entry.get("since"))
            if arrival is None:
                continue
            granted = sf_config.seconds(entry.get("granted"))
            with_seq = path.name.split("-")[0]
            if with_seq.isdigit():
                arrivals[int(with_seq)] = arrival
            live.append({"label": entry.get("label"), "cmd": entry.get("cmd"), "count": entry["count"],
                         "arrival": arrival, "run": None if granted is None else max(0.0, moment - granted),
                         "patience": None, "waited": None if granted is None else granted - arrival,
                         "source": "live", "outcome": None, **live_fields(entry, granted)})
    known_seqs = sorted(arrivals)

    def bounds(seq: int) -> tuple[float | None, float | None]:
        at = bisect.bisect_left(known_seqs, seq)
        low = arrivals[known_seqs[at - 1]] if at else None
        high = arrivals[known_seqs[at]] if at < len(known_seqs) else None
        return low, high

    for left in unknown:
        low, high = bounds(int(left["seq"])) if left["seq"] is not None else (None, None)
        if left["granted"] is not None:
            granted_t = float(left["granted"])
            arrival_t = granted_t if high is None else min(high, granted_t)
            found.append({"label": left["label"], "cmd": None, "count": left["count"], "arrival": arrival_t,
                          "run": float(left["ended"]) - granted_t, "patience": None, "waited": None, "source": "log",
                          "outcome": "released" if left["seq"] is not None else "reaped"})
        else:
            ended_t = float(left["ended"])
            high_t = ended_t if high is None else min(high, ended_t)
            arrival_t = high_t if low is None else (low + high_t) / 2
            found.append({"label": "(left, unrecorded)", "cmd": None, "count": left["count"], "arrival": arrival_t,
                          "run": None, "patience": ended_t - arrival_t, "waited": None, "source": "log",
                          "outcome": "left"})
    found += live
    found.sort(key=lambda r: float(r["arrival"]))
    for number, request in enumerate(found):
        request["id"] = number
    return found


def seed_runs(directory: Path, before: float) -> list[tuple[Any, None, float]]:
    """Runs that ended before the replay starts, for the estimates: queue.log holds (label only); reaped leases
    (no sequence) are left out, as the queue's estimates leave them out."""
    return [(r["label"], None, float(r["ended"]) - float(r["granted"])) for r in log_requests(directory / "queue.log")
            if r["granted"] is not None and r["seq"] is not None and float(r["ended"]) < before]


# Classes for the replay: no recorded request carried one, so they come from its label and command

SINGLE_TEST = re.compile(r"(--test-name-pattern|-p test_\S+\.py|\s-k\s|\S+::\S+)")
TEST_RUNNERS = ("node --test", "npx vitest", "bunx vitest", "vitest", "bun test", "pytest", "cargo test")
MEASURING = re.compile(r"measure|baseline|bench|profile|stress|repro|probe|-alone\b|mem\b")


def classify(request: dict[str, Any], slots: int) -> str:
    """interactive: a pre-push check or a single test (one test file, a name pattern, one tool test); batch: a full
    gate (verify with a check list of 50 or more, a post-merge smoke, Sid-Kit's verify.mjs, a lane check of an old
    client, which ran full gates), and measurements (every slot, or a label that says so); normal otherwise."""
    label, command = str(request.get("label") or ""), str(request.get("cmd") or "")
    what = sf_runtype.kind(command)
    if "pre-push" in command or label.startswith("publish"):
        return "interactive"
    if request["count"] >= slots or MEASURING.search(label):
        return "batch"
    if SINGLE_TEST.search(command):
        return "interactive"
    words = command.split()
    files = [w for w in words if re.search(r"\.(test|spec)\.[cm]?[jt]sx?$|(^|/)test[-_]\S+\.py$", w)]
    if any(what.startswith(r) for r in TEST_RUNNERS) and len(files) == 1:
        return "interactive"
    if re.fullmatch(r"python3 (tools/)?test[-_]\S+\.py", what):
        return "interactive"
    checks = re.search(r"--checks \[(\d+)\]", what)
    if (checks and int(checks[1]) >= 50) or "--suites" in what or "verify.mjs" in what:
        return "batch"
    family = sf_runtype.family(label)
    if family in ("post-merge", "post-merge-pin-ui-libs", "ci-baseline-cold", "ci-baseline-warm"):
        return "batch"
    if family.startswith("lane") and not command:
        return "batch"  # a lane check through Straylight's vendored client: its full gate
    return "normal"


def recorded_priority(item: Any) -> str | None:
    """The priority a request recorded (history lines and queue entries since classes), else None: classify() then
    gives one."""
    found = item.get("priority")
    return found if found in sf_config.PRIORITIES else None


def live_fields(entry: Any, granted: float | None) -> dict[str, Any]:
    """What a live queue entry says beyond the history's fields: its priority, whether its client yields, and when
    a waiter gives up."""
    return {"priority": recorded_priority(entry), "yieldable": entry.get("yieldable") is True,
            "give_up": None if granted is not None else sf_config.seconds(entry.get("until"))}


def leaves_at(request: Any) -> float | None:
    """When a request gives up: its client's wait, else, for one that left the queue, the wait it had."""
    if request.get("give_up") is not None:
        return request["give_up"]
    return request["arrival"] + request["patience"] if request["patience"] is not None else None


def whole_batch(entry: dict[str, Any], slots: int) -> bool:
    """A batch request for the whole machine: the one that pays for #5 by waiting for normal and interactive work
    to stop waiting."""
    return sf_schedule.deferring(entry) and sf_entry.whole_machine(entry, slots)


def one_slot_waits(waiting: Any) -> bool:
    """Whether a one-slot normal or interactive request is among the waiting entries."""
    return any(entry["count"] == 1 and entry["priority"] != "batch" for entry in waiting)


def client_yields(request: Any, cls: Any, slots: int) -> bool:
    """Whether the request's client yields: as its live entry says, else as yieldable() guesses."""
    return request["yieldable"] if "yieldable" in request else yieldable(request, cls, slots)


def yieldable(request: dict[str, Any], cls: str, slots: int) -> bool:
    """Whether the request's client would implement the yield protocol: a batch gate of Straylight's verify or
    Sid-Kit's verify.mjs, not a measurement (which must not be interrupted)."""
    label = str(request.get("label") or "")
    return cls == "batch" and int(request["count"]) < slots and not MEASURING.search(label)


# Orders written only here (rejected)

def short_first(
    limit: float, bonus: float,
) -> Callable[
    [list[dict[str, Any]], Callable[[dict[str, Any]], float | None]], tuple[list[dict[str, Any]], float]
]:
    """A short class by estimate: a waiter expected to run under `limit` seconds queues as if it came `bonus` seconds
    earlier, so long work that has waited longer than the bonus is still ahead of it (ageing). Returns the waiters
    in that order (for the window order, which serves them as given) and the bonus; under the backfill order the
    short ones go to plan() as interactive, `bonus` seconds ahead."""
    def order(
        waiters: list[dict[str, Any]], estimate: Callable[[dict[str, Any]], float | None]
    ) -> tuple[list[dict[str, Any]], float]:
        def short(entry: dict[str, Any]) -> bool:
            run = estimate(entry)
            return run is not None and run <= limit
        ordered = sorted(
            waiters, key=lambda e: ((sf_config.seconds(e["since"]) or 0) - (bonus if short(e) else 0), e["id"])
        )
        return [dict(e, priority="interactive" if short(e) else "normal") for e in ordered], bonus
    return order


def plan_all_only(waiters: list[dict[str, Any]], held: list[dict[str, Any]], slots: int, moment: float,
                  estimate: sf_schedule.Estimate, settings: dict[str, Any]) -> sf_schedule.Plan:
    """Backfill around an all-slot waiter only; any other waiter that does not fit keeps the window order."""
    first = sf_schedule.plan(waiters, held, slots, moment, "window", settings=settings,
                             window=sf_config.overtake_window())
    if not any(e["count"] >= slots for e in waiters):
        return first
    backfill = sf_schedule.plan(waiters, held, slots, moment, "backfill", estimate, settings=settings,
                                window=sf_config.overtake_window())
    if backfill.head is not None and backfill.head["count"] >= slots:
        return backfill
    return first


# The simulation

class Replay:
    def __init__(self, requests: list[dict[str, Any]], slots: int, policy: dict[str, Any],
                 seed: list[tuple[Any, ...]] | tuple[tuple[Any, ...], ...] = (),
                 assumed: dict[str, Any] | None = None) -> None:
        self.requests, self.slots, self.policy = requests, slots, policy
        self.estimates = sf_estimates.Estimates(cast(list[Any], seed))
        self.assumed: dict[str, Any] = assumed or {}
        self.classes: list[str] = [recorded_priority(r) or classify(r, slots) for r in requests]
        self.asks = self.yields = 0
        self.memory_deferred = 0  # grants deferred by expected peak memory (fathers#9)
        self.segments: list[tuple[float, float, int, bool, bool, bool]] = []

    def run_of(self, request: dict[str, Any]) -> float:
        """The run a request has in the replay: recorded, or for one that never ran the median of its kind over the
        whole history, else ASSUMED_RUN seconds."""
        if request["run"] is not None:
            return float(request["run"])
        est_obj = self.assumed.get("estimates") if self.assumed else None
        found = est_obj.of(request["label"], request["cmd"]) if est_obj is not None else None
        return float(found if found is not None else ASSUMED_RUN)

    def estimate(self, entry: dict[str, Any]) -> float | None:
        if self.policy.get("oracle"):
            return self.run_of(self.requests[int(entry["id"])])
        found = self.estimates.of(entry.get("label"), entry.get("cmd"))
        bias = float(self.policy.get("bias", 1.0))
        if found is not None and self.policy.get("noise"):  # one error per request, as a kind's estimate would be
            error = random.Random(f"{self.policy.get('seed', 1)}-{entry['id']}").gauss(0, float(self.policy["noise"]))
            found *= math.exp(error)
        return None if found is None else found * bias

    def p90(self, entry: dict[str, Any]) -> float | None:
        """The p90 run a request that passes a blocked head runs by, from the same history as estimate(), as grant()
        reads it live (estimates.p90_estimator(); fathers#160): one policy entry point."""
        if self.policy.get("oracle"):
            return self.run_of(self.requests[int(entry["id"])])
        found = self.estimates.p90(entry.get("label"), entry.get("cmd"))
        return None if found is None else found * float(self.policy.get("bias", 1.0))

    def settings(self) -> dict[str, Any]:
        """The queue's defaults before classes (no class moves, nobody asked, no ageing, the head's limit of 2700 s),
        and what the policy changes."""
        return {**sf_config.ORDER_DEFAULTS, "interactive": 0.0, "batch": 0.0, "yield_after": 0.0, "limit": 2700.0,
                "aging_batch": 0.0, "aging_normal": 0.0, **cast(dict[str, Any], self.policy.get("settings", {}))}

    def step(self, number: int) -> float:
        """How long the holder takes to reach the end of its current step once asked: uniform up to the policy's
        `step` seconds, fixed per request."""
        return random.Random(f"step-{number}").uniform(0, float(self.policy.get("step", 120)))

    def memory(self) -> tuple[sf_schedule.Host, sf_schedule.Estimate | None]:
        """The replayed host's memory and the expected peaks: none unless the policy gives its RAM."""
        ram_mb: object = self.policy.get("memory_ram_mb")
        if not isinstance(ram_mb, (int, float)) or isinstance(ram_mb, bool) or ram_mb <= 0:
            return sf_schedule.Host(), None
        return sf_schedule.Host(ram_mb=float(ram_mb)), lambda e: self.estimates.peak_mb(e.get("label"), e.get("cmd"))

    def decide(self, waiting: list[dict[str, Any]], held: list[dict[str, Any]], moment: float) -> list[dict[str, Any]]:
        """The grants of the policy's order with its settings (the queue's defaults, and what it changes)."""
        name = str(self.policy["order"])
        settings = self.settings()
        if name == "all-only":
            return plan_all_only(waiting, held, self.slots, moment, self.estimate, settings).grants
        if name.startswith("short"):
            reorder = cast(Callable[..., tuple[list[dict[str, Any]], float]], self.policy["reorder"])
            ordered, bonus = reorder(waiting, self.estimate)
            inner = "backfill" if name == "short+backfill" else "window"
            found = sf_schedule.plan(ordered, held, self.slots, moment, inner, self.estimate,
                            settings={**settings, "interactive": bonus, "batch": 0.0},
                            window=sf_config.overtake_window(), p90=self.p90).grants
            by_id = {e["id"]: e for e in waiting}
            return [by_id[e["id"]] for e in found]
        host, mem_est = self.memory()
        outcome = sf_schedule.Admission(
            waiting,
            held,
            self.slots,
            moment,
            settings={**settings, "order": name},
            window=sf_config.overtake_window(),
            host=host,
            estimate=self.estimate,
            p90=self.p90,
            memory_estimate=mem_est,
        ).plan_grants()
        if settings.get("keep"):  # the head keeps its reservation from look to look, as grant() keeps it
            sf_schedule.reservations(waiting, outcome.plan)
        if mem_est is not None:
            self.memory_deferred += len(outcome.gated)
        return [item.entry for item in outcome.started]

    def simulate(self) -> list[dict[str, Any]]:
        env_overrides = cast(dict[str, str], self.policy.get("env", {}))
        environment: dict[str, str | None] = {k: os.environ.get(k) for k in env_overrides}
        os.environ.update(env_overrides)
        askers = sf_config.ASKERS
        sf_config.ASKERS = tuple(cast(tuple[str, ...], self.policy.get("askers", sf_config.ASKERS)))  # type: ignore[assignment]
        try:
            return self._simulate()
        finally:
            sf_config.ASKERS = askers  # type: ignore[assignment]
            for key, value in environment.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def _simulate(self) -> list[dict[str, Any]]:
        events: list[tuple[Any, ...]] = []
        order = 0
        for request in self.requests:
            heapq.heappush(events, (float(request["arrival"]), 0, order, "arrive", int(request["id"])))
            order += 1
        waiting: dict[int, dict[str, Any]] = {}
        held: dict[int, dict[str, Any]] = {}
        result: dict[int, dict[str, Any]] = {
            int(r["id"]): {"id": int(r["id"]), "granted": None, "ended": None, "left": None, "yields": 0,
                           "yielded": 0.0, "class": self.classes[int(r["id"])], "defers": False}
            for r in self.requests
        }
        remaining: dict[int, float] = {}  # id -> seconds of its run still to go when it was last granted
        began: dict[int, float] = {}  # id -> moment of its last grant
        generation: dict[int, int] = {}  # id -> grant count, so an end scheduled before a yield is ignored
        asked: dict[int, int] = {}  # holder id -> the id of the waiter that asked it
        # (from, to, slots held, someone waits, a waiter fits the free slots, a one-slot normal or interactive
        # waiter fits them)
        segments: list[tuple[float, float, int, bool, bool, bool]] = []
        last: float | None = None
        ticking = False
        while events:
            raw_moment, _, _, kind, raw_number, *rest = heapq.heappop(events)
            moment = float(raw_moment)
            number: int | None = int(raw_number) if raw_number is not None else None
            extra = rest[0] if rest else None
            if last is not None and moment > last:
                used = sum(int(e["count"]) for e in held.values())
                segments.append((last, moment, used, bool(waiting),
                                 any(int(e["count"]) <= self.slots - used for e in waiting.values()),
                                 used < self.slots and one_slot_waits(waiting.values())))
            last = moment
            request: dict[str, Any] | None = self.requests[number] if number is not None else None
            if kind == "arrive":
                assert number is not None and request is not None
                cls = self.classes[number]
                give_up = request.get("give_up")
                # as the queue writes a new request (entry.new_request()), with its client's wait (run --wait)
                waiting[number] = sf_entry.new_request(
                    number + 1, "", min(int(request["count"]), self.slots), "", "", "",
                    stamp(float(request["arrival"])),
                    "normal", f"replay-{number}", yieldable=client_yields(request, cls, self.slots),
                    until=stamp(float(give_up)) if give_up is not None and self.policy.get("until", True) else None)
                # its recorded label, command (None where none was recorded) and class, in their places
                waiting[number]["label"] = request["label"]
                waiting[number]["cmd"] = request["cmd"]
                waiting[number]["priority"] = cls
                waiting[number]["id"] = number
                result[number]["defers"] = whole_batch(waiting[number], self.slots)
                remaining[number] = self.run_of(request)
                leave_time = leaves_at(request)
                if leave_time is not None:
                    heapq.heappush(events, (leave_time, 1, order, "leave", number))
                    order += 1
            elif kind == "leave":
                assert number is not None
                if number in waiting:
                    del waiting[number]
                    result[number]["left"] = moment
            elif kind == "end":
                assert number is not None and request is not None
                if generation.get(number) != extra or number not in held:
                    continue  # it yielded before this end
                entry = held.pop(number)
                asked.pop(number, None)
                if request.get("outcome") not in sf_config.UNFINISHED or self.policy.get("reaped_estimates"):
                    # history_estimates() leaves reaped leases out (before d9e5904 it counted them)
                    self.estimates.add(entry["label"], entry["cmd"], self.run_of(request))
                    peak: object = request.get("rss_peak_mb")
                    if isinstance(peak, (int, float)) and not isinstance(peak, bool) and peak > 0:
                        self.estimates.add_memory(entry["label"], entry["cmd"], float(peak))
                result[number]["ended"] = moment
            elif kind == "yield":
                assert number is not None
                if number not in held or number not in asked or generation.get(number) != extra or \
                        asked[number] not in waiting:
                    continue  # the ask was withdrawn, or it ended first, or the asker started or left meanwhile
                entry = held.pop(number)
                rank = sf_schedule.rank_time(waiting[asked.pop(number)], self.settings(), moment) + \
                    sf_config.YIELD_BEHIND
                remaining[number] -= moment - began[number]
                sf_entry.to_yielded(entry, moment, rank)  # as the queue keeps it
                waiting[number] = entry
                result[number]["yields"] += 1
                self.yields += 1
            elif kind == "tick":
                ticking = False
            if waiting:
                ordered = sorted(waiting.values(), key=lambda e: (sf_config.seconds(e["since"]) or 0.0, int(e["id"])))
                for entry in self.decide(ordered, list(held.values()), moment):
                    num = int(entry["id"])
                    del waiting[num]
                    result[num]["yielded"] += grant(entry, moment)
                    held[num] = entry
                    began[num] = moment
                    generation[num] = generation.get(num, 0) + 1
                    if result[num]["granted"] is None:
                        result[num]["granted"] = moment
                    heapq.heappush(events, (moment + remaining[num], -1, order, "end", num,
                                            generation[num]))
                    order += 1
                settings = self.settings()
                if settings["yield_after"] and waiting:
                    ordered = sorted(
                        waiting.values(), key=lambda e: (sf_config.seconds(e["since"]) or 0.0, int(e["id"]))
                    )
                    holders = list(held.values())
                    wanted = sf_schedule.yield_asks(
                        ordered, holders, self.slots, moment, self.estimate, settings=settings,
                                           asked=[held[n] for n in asked], window=sf_config.overtake_window(),
                                           budget=sf_schedule.Budget(settings, *self.memory()))
                    chosen = {int(h["id"]): int(w["id"]) for h, w in wanted}
                    for num in [n for n in asked if n not in chosen]:
                        del asked[num]  # withdrawn
                    for num, asker in chosen.items():
                        known = num in asked
                        asked[num] = asker
                        if known:
                            continue
                        self.asks += 1
                        delay = min(self.step(num), max(0.0, remaining[num] - (moment - began[num])))
                        heapq.heappush(events, (moment + delay, 0, order, "yield", num, generation[num]))
                        order += 1
            if waiting and not ticking:
                heapq.heappush(events, (moment + POLL, 2, order, "tick", None))
                order += 1
                ticking = True
        self.segments = segments
        return [result[int(r["id"])] for r in self.requests]


# Comparison

def percentile(values: list[float], q: float) -> float:
    values = sorted(values)
    if not values:
        return 0.0
    at = (len(values) - 1) * q / 100
    low = math.floor(at)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (at - low)


def measure(requests: list[dict[str, Any]], results: list[dict[str, Any]], start: float, until: float,
            replay: Replay) -> dict[str, Any]:
    """The waits of the requests that arrived from `start` to `until`, and the slot-hours idle meanwhile. A batch
    request for the whole machine (whole_batch()) lets waiting normal and interactive work go first by design (#5):
    its waits count apart, under "whole", and not in the others."""
    waits: list[float] = []
    large: list[float] = []
    left = 0
    deferred: list[float] = []
    deferred_left = 0
    classes: dict[str, dict[str, list[float]]] = {name: {"waits": [], "delays": []} for name in sf_config.PRIORITIES}
    yielded = yields = 0.0
    for request, result in zip(requests, results, strict=True):
        if float(request["arrival"]) < start or float(request["arrival"]) > until:
            continue
        end = result["granted"] if result["granted"] is not None else result["left"]
        if end is None:
            continue
        wait = float(end) - float(request["arrival"])
        if result["defers"]:
            deferred.append(wait)
            deferred_left += result["granted"] is None
            continue
        waits.append(wait)
        classes[str(result["class"])]["waits"].append(wait)
        # Every second it was not running.
        classes[str(result["class"])]["delays"].append(wait + float(result["yielded"]))
        yielded += float(result["yielded"]) * int(request["count"])
        yields += float(result["yields"])
        if int(request["count"]) >= 3:
            large.append(wait)
        left += result["granted"] is None
    idle = blocked = small = held = 0.0
    for begin, end, used, someone, fits, one in replay.segments:
        span = min(end, until) - max(begin, start)
        if span > 0:
            held += span * used
            idle += span * (replay.slots - used) * someone
            blocked += span * (replay.slots - used) * fits
            small += span * (replay.slots - used) * one
    per_class = {name: {"requests": len(c["waits"]), "total_h": sum(c["waits"]) / 3600,
                        "mean_s": sum(c["waits"]) / max(1, len(c["waits"])), "p90_s": percentile(c["waits"], 90),
                        "max_s": max(c["waits"], default=0.0), "delay_max_s": max(c["delays"], default=0.0),
                        "delay_total_h": sum(c["delays"]) / 3600}
                 for name, c in classes.items()}
    return {"classes": per_class, "yields": int(yields), "yielded_slot_h": yielded / 3600,
            "memory_deferred": replay.memory_deferred,
            "requests": len(waits), "total_h": sum(waits) / 3600, "mean_s": sum(waits) / max(1, len(waits)),
            "p90_s": percentile(waits, 90), "max_s": max(waits, default=0.0),
            "large_mean_s": sum(large) / max(1, len(large)), "large_max_s": max(large, default=0.0),
            "idle_slot_h": idle / 3600, "blocked_slot_h": blocked / 3600, "small_blocked_slot_h": small / 3600,
            "held_mean": held / max(1.0, until - start), "never_ran": left,
            "whole": {"requests": len(deferred), "mean_s": sum(deferred) / max(1, len(deferred)),
                          "max_s": max(deferred, default=0.0), "never_ran": deferred_left}}


WINDOW = {"SLOTFATHER_OVERTAKE_WINDOW": "600"}
CLASSES = {"interactive": 1800, "batch": 1800}  # the shipped class offsets
SHIPPED = {**CLASSES, "yield_after": 120}
AGEING = {"aging_batch": 1800, "aging_normal": 3600}  # the shipped ageing steps
# What ships with ageing: no limit, and the head's reservation kept (`keep`, the replay's own: grant() always keeps it)
RESERVED: dict[str, Any] = {**SHIPPED, **AGEING, "limit": 0, "keep": True}
POLICIES: dict[str, dict[str, Any]] = {
    "ageing + reservations (shipped)": {"order": "backfill", "env": WINDOW, "settings": RESERVED, "step": 300},
    "  ageing only": {"order": "backfill", "env": WINDOW, "settings": {**SHIPPED, **AGEING}, "step": 300},
    "  reservations only": {"order": "backfill", "env": WINDOW, "settings": {**SHIPPED, "limit": 0, "keep": True},
                            "step": 300},
    "  shipped, estimates noisy": {"order": "backfill", "env": WINDOW, "settings": RESERVED, "step": 300,
                                  "noise": 1.0},
    "window (current)": {"order": "window", "env": WINDOW},
    "fifo (window 0)": {"order": "window", "env": {"SLOTFATHER_OVERTAKE_WINDOW": "0"}},
    "backfill (shipped)": {"order": "backfill", "env": WINDOW},
    "  heads that give up hold on": {"order": "backfill", "env": WINDOW, "until": False},
    "  installed (1708378)": {"order": "backfill", "env": WINDOW, "until": False, "reaped_estimates": True},
    "classes + yields (#643 shipped)": {"order": "backfill", "env": WINDOW, "settings": SHIPPED, "step": 300},
    "  classes only": {"order": "backfill", "env": WINDOW, "settings": CLASSES},
    "  yields only": {"order": "backfill", "env": WINDOW, "settings": {"yield_after": 120}, "step": 300},
    "  interactive ahead only": {"order": "backfill", "env": WINDOW, "settings": {"interactive": 1800}},
    "  batch behind only": {"order": "backfill", "env": WINDOW, "settings": {"batch": 1800}},
    "  offsets 600 s": {"order": "backfill", "env": WINDOW, "step": 300,
                        "settings": {"interactive": 600, "batch": 600, "yield_after": 120}},
    "  batch 3600 s behind": {"order": "backfill", "env": WINDOW, "step": 300,
                              "settings": {**SHIPPED, "batch": 3600}},
    "  normal waiters ask too": {"order": "backfill", "env": WINDOW, "settings": SHIPPED, "step": 300,
                                 "askers": ("interactive", "normal")},
    "  steps up to 600 s": {"order": "backfill", "env": WINDOW, "settings": SHIPPED, "step": 600},
    "  estimates noisy": {"order": "backfill", "env": WINDOW, "settings": SHIPPED, "step": 300, "noise": 1.0},
    "backfill, no window": {"order": "backfill", "env": {"SLOTFATHER_OVERTAKE_WINDOW": "0"}},
    "backfill, safety 1.5": {"order": "backfill", "env": WINDOW, "settings": {"safety": 1.5}},
    "backfill, safety 2": {"order": "backfill", "env": WINDOW, "settings": {"safety": 2}},
    "backfill, safety 2.5": {"order": "backfill", "env": WINDOW, "settings": {"safety": 2.5}},
    "  safety 2, estimates noisy": {"order": "backfill", "env": WINDOW, "noise": 1.0, "settings": {"safety": 2}},
    "  safety 2, estimates x0.5": {"order": "backfill", "env": WINDOW, "bias": 0.5, "settings": {"safety": 2}},
    "  safety 2, heads hold on": {"order": "backfill", "env": WINDOW, "until": False, "settings": {"safety": 2}},
    "classes + yields, safety 2": {"order": "backfill", "env": WINDOW, "settings": {**SHIPPED, "safety": 2},
                                   "step": 300},
    "  same, estimates noisy": {"order": "backfill", "env": WINDOW, "settings": {**SHIPPED, "safety": 2},
                                "step": 300, "noise": 1.0},
    "backfill, no head limit": {"order": "backfill", "env": WINDOW, "settings": {"limit": 0}},
    "backfill, -n all only": {"order": "all-only", "env": WINDOW},
    "short class + window": {"order": "short", "reorder": short_first(300, 1800), "env": WINDOW},
    "short class + backfill": {"order": "short+backfill", "reorder": short_first(300, 1800), "env": WINDOW},
    "backfill, exact runs": {"order": "backfill", "oracle": True, "env": WINDOW},
    "backfill, estimates x0.5": {"order": "backfill", "bias": 0.5, "env": WINDOW},
    "backfill, estimates x2": {"order": "backfill", "bias": 2.0, "env": WINDOW},
    "backfill, estimates noisy": {"order": "backfill", "noise": 1.0, "env": WINDOW},
    "  same, no head limit": {"order": "backfill", "noise": 1.0, "env": WINDOW, "settings": {"limit": 0}},
}


def validate(requests: list[dict[str, Any]], results: list[dict[str, Any]], start: float,
             until: float = math.inf) -> dict[str, Any]:
    """The current order's replay against the recorded waits of the requests whose arrival the history holds."""
    errors: list[float] = []
    recorded = replayed = 0.0
    for request, result in zip(requests, results, strict=True):
        if (
            request["source"] != "history"
            or not start <= float(request["arrival"]) <= until
            or request["waited"] is None
        ):
            continue
        end = result["granted"] if result["granted"] is not None else result["left"]
        wait = float(end if end is not None else request["arrival"]) - float(request["arrival"])
        errors.append(abs(wait - float(request["waited"])))
        recorded += float(request["waited"])
        replayed += wait
    return {"requests": len(errors), "recorded_h": recorded / 3600, "replayed_h": replayed / 3600,
            "mean_abs_error_s": sum(errors) / max(1, len(errors)), "p90_abs_error_s": percentile(errors, 90),
            "within_60s": sum(e <= 60 for e in errors) / max(1, len(errors))}


def family_patience(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Gives every request a client wait as its family's (sf_runtype.family() of its label) longest recorded give-up,
    where
    any request of that family gave up and the history has no `until` for it: lines before the history recorded
    `until` do not say which requests had a wait, and taking only those that gave up as having one hides what a
    head that gives up costs when it would not have. A request that waited longer than that in fact had no such
    wait and keeps none."""
    longest: dict[str, float] = {}
    for request in found:
        if request["source"] == "history" and request["patience"] is not None:
            name = sf_runtype.family(request["label"])
            longest[name] = max(longest.get(name, 0.0), float(request["patience"]))
    for request in found:
        patience = longest.get(sf_runtype.family(request["label"]))
        if request["source"] == "log" or request.get("give_up") is not None or patience is None:
            continue
        if request["waited"] is not None and float(request["waited"]) > patience:
            continue
        request["give_up"] = float(request["arrival"]) + patience
    return found


def compare(directory: Path, moment: float, slots: int, policies: dict[str, dict[str, Any]] = POLICIES,
            seed_log: bool = True, since: float | None = None, until: float | None = None,
            families: bool = False) -> dict[str, Any]:
    """Every order over the same requests; waits count for requests that arrived between `since` (default the first
    request in the history) and `until` (default the last). `families`: every request of a label family that ever
    gave up waits at most that family's longest give-up (family_patience())."""
    found = requests(directory, moment)
    if families:
        family_patience(found)
    start = min((float(r["arrival"]) for r in found if r["source"] == "history"), default=moment)
    until_t = max((float(r["arrival"]) for r in found), default=moment) if until is None else until
    first = start if since is None else since
    whole = sf_estimates.Estimates((r["label"], r["cmd"], float(r["run"])) for r in found
                         if r["run"] is not None and r.get("outcome") not in sf_config.UNFINISHED)
    seed: list[tuple[Any, ...]] = list(seed_runs(directory, start)) if seed_log else []
    table: dict[str, dict[str, Any]] = {}
    validation: dict[str, Any] | None = None
    for name, policy in policies.items():
        replay = Replay(found, slots, policy, seed, {"estimates": whole})
        results = replay.simulate()
        table[name] = measure(found, results, first, until_t, replay)
        if name == "window (current)":
            validation = validate(found, results, first, until_t)
    return {"start": stamp(first), "until": stamp(until_t), "requests": len(found), "slots": slots,
            "sources": {s: sum(r["source"] == s for r in found) for s in ("history", "log", "live")},
            "validation": validation, "policies": table}


def report(summary: dict[str, Any]) -> str:
    sources = cast(dict[str, int], summary["sources"])
    lines = [f"{summary['requests']} requests {summary['start']} .. {summary['until']} on {summary['slots']} slots "
             f"({', '.join(f'{v} from {k}' for k, v in sources.items())})"]
    v = cast(dict[str, Any] | None, summary["validation"])
    if v:
        lines.append(f"current order vs recorded waits ({v['requests']} requests): recorded {v['recorded_h']:.1f} h, "
                     f"replayed {v['replayed_h']:.1f} h, mean abs error {v['mean_abs_error_s']:.0f} s, p90 "
                     f"{v['p90_abs_error_s']:.0f} s, {v['within_60s']:.0%} within 60 s")
    head = f"{'order':<32} {'total h':>7} {'whole n':>7} {'mean s':>7} {'max s':>7} {'gave up':>7} | " \
           f"{'mean s':>7} {'p90 s':>7} {'max s':>7} {'≥3 mean':>8} {'≥3 max':>7} {'idle sh':>7} {'fit-idle':>8} " \
           f"{'1-idle':>6} {'held':>5} {'gave up':>7}"
    lines += ["", head]
    policies = cast(dict[str, dict[str, Any]], summary["policies"])
    for name, m in policies.items():
        d = cast(dict[str, Any], m["whole"])
        lines.append(f"{name:<32} {m['total_h']:>7.1f} {d['requests']:>7} {d['mean_s']:>7.0f} {d['max_s']:>7.0f} "
                     f"{d['never_ran']:>7} | {m['mean_s']:>7.0f} {m['p90_s']:>7.0f} {m['max_s']:>7.0f} "
                     f"{m['large_mean_s']:>8.0f} {m['large_max_s']:>7.0f} {m['idle_slot_h']:>7.1f} "
                     f"{m['blocked_slot_h']:>8.1f} {m['small_blocked_slot_h']:>6.1f} {m['held_mean']:>5.2f} "
                     f"{m['never_ran']:>7}")
    counts = cast(dict[str, dict[str, Any]], next(iter(policies.values()))["classes"])
    sizes = ", ".join(f"{n} {c['requests']}" for n, c in counts.items())
    lines += ["", f"by class ({sizes}; batch delay: its wait plus the time it yielded)",
              f"{'order':<32} {'int mean':>8} {'int p90':>7} {'int max':>7} {'norm mean':>9} {'norm p90':>8} "
              f"{'bat mean':>8} {'bat max':>7} {'delay max':>9} {'delay h':>7} {'yields':>6} {'yield sh':>8}"]
    for name, m in policies.items():
        cls_map = cast(dict[str, dict[str, Any]], m["classes"])
        i, n, b = (cls_map[c] for c in ("interactive", "normal", "batch"))
        lines.append(f"{name:<32} {i['mean_s']:>8.0f} {i['p90_s']:>7.0f} {i['max_s']:>7.0f} {n['mean_s']:>9.0f} "
                     f"{n['p90_s']:>8.0f} {b['mean_s']:>8.0f} {b['max_s']:>7.0f} {b['delay_max_s']:>9.0f} "
                     f"{b['delay_total_h']:>7.1f} {m['yields']:>6} {m['yielded_slot_h']:>8.2f}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--dir", default=str(sf_config.state_dir()))
    parser.add_argument("--now", help="the moment live holders are taken to run until (ISO, UTC); default now")
    parser.add_argument("--slots", type=int, help="capacity; default the saved or automatic one")
    parser.add_argument("--since", help="count waits of requests that arrived from then (ISO, UTC)")
    parser.add_argument("--until", help="... and until then")
    parser.add_argument("--families", action="store_true",
                        help="give every request of a label family that ever gave up that family's patience")
    parser.add_argument("--json", action="store_true")
    options = parser.parse_args(argv)
    directory = Path(options.dir).expanduser()
    moment = (sf_config.seconds(options.now) if options.now else None) or time.time()
    os.environ["SLOTFATHER_DIR"] = str(directory)
    slots = int(options.slots or sf_settings.total())
    summary = compare(directory, moment, slots, since=sf_config.seconds(options.since) if options.since else None,
                      until=sf_config.seconds(options.until) if options.until else None,
                      families=bool(options.families))
    print(json.dumps(summary, indent=1) if options.json else report(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
