#!/usr/bin/env python3
"""Leases weighted by the cores they use (fathers#148): `run --cores C|auto` turns cores into slots, `run` warns when
a label family's measured use runs far above the cores its slots hold, `advise` reports the core-weighted slot count
(`weight`), and `stats`, `history` and `status` show the requests that use more than they hold. The test machine has
12 cores and 4 slots: 3 cores per slot."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import sys
from typing import Any
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "common"))
import eventcheck
from test_lease_facts import line
from test_slotfather import SlotCase

from slotfather import entry as sf_entry
from slotfather import leases as sf_leases
from slotfather import query as sf_query
from slotfather import runtype as sf_runtype
from slotfather import state as sf_state


def browser(runs: int, cpu: float = 600, count: int = 1) -> list[dict[str, Any]]:
    """`runs` released one-slot browser checks of 100 s that used `cpu` / 100 cores each."""
    return [line(f"browser-{n}", count, cpu, cmd="npx playwright test") for n in range(runs)]


class CoreArithmeticTests(unittest.TestCase):
    def test_family_preserves_english_words_and_family_of_rejects_non_string_meta(self):
        for label, expected in (
            ("promote-9521f814b0", "promote"),
            ("promote-751bffb4ae", "promote"),
            ("batch-gate", "batch-gate"),
            ("ui-defaced-banner", "ui-defaced-banner"),
            ("fix-acceded-x", "fix-acceded-x"),
            ("check-effaced", "check-effaced"),
            ("check-facade", "check-facade"),
            ("sid-kit-wt-button-spinner", "sid-kit-wt-button-spinner"),
        ):
            with self.subTest(label=label):
                self.assertEqual(expected, sf_runtype.family(label))
        self.assertEqual("batch-gate", sf_runtype.family_of({"label": "promote-9521f814b0",
                                                             "meta": {"family": "batch-gate", "kind": "other"}}))
        self.assertEqual("batch-gate", sf_runtype.family_of({"label": "promote-9521f814b0",
                                                             "meta": {"kind": "batch-gate"}}))
        self.assertEqual("promote", sf_runtype.family_of({"label": "promote-9521f814b0",
                                                          "meta": {"family": "   "}}))
        # Boundary type safety: non-string metadata values are never coerced
        for bad_meta in ({"family": True}, {"family": 123}, {"kind": False}, {"family": ["x"]}, "not-a-dict"):
            with self.subTest(bad_meta=bad_meta):
                self.assertEqual("promote", sf_runtype.family_of({"label": "promote-1", "meta": bad_meta}))
        self.assertEqual("promote", sf_runtype.family_of("promote-1", meta={"kind": ""}))
        self.assertEqual("batch-gate", sf_runtype.family_of("promote-1", meta={"family": "batch-gate"}))

    def test_slots_hold_the_cores_asked_rounding_up_within_the_capacity(self):
        self.assertEqual([1, 1, 2, 3, 4, 4], [sf_runtype.slots_for(c, 3.0, 4) for c in (0.5, 3, 3.01, 7, 12, 100)])
        self.assertEqual([2, 4], [sf_runtype.slots_for(c, 1.5, 8) for c in (3, 6)], "the 12-core, 8-slot machine")
        self.assertEqual(1, sf_runtype.slots_for(6, 0.0, 4), "no width: one slot, as without --cores")

    def test_a_family_running_far_above_its_ask_is_under_asked_with_the_slots_its_use_needs(self):
        row = sf_runtype.family_row("browser", browser(6, cpu=600) + browser(1, cpu=900), 3.0)
        self.assertEqual((7, 1, 6.0, 3.0, 2, True, False),
                         (row["measured"], row["slots_p50"], row["cores_p50"], row["cores_asked_p50"],
                          row["slots_needed"], row["under_ask"], row["over_ask"]))
        self.assertEqual(7.2, row["cores_p90"])
        near = sf_runtype.family_row("browser", browser(6, cpu=400), 3.0)  # 4 cores of 3: under 1.5 times the ask
        self.assertFalse(near["under_ask"])
        fitted = sf_runtype.family_row("browser", browser(6, cpu=600, count=2), 3.0)  # 6 cores in 2 slots
        self.assertEqual((False, False), (fitted["under_ask"], fitted["over_ask"]))

    def test_history_lines_mark_a_lease_that_used_far_more_cores_than_it_held(self):
        self.assertEqual(3.0, sf_state.held_cores(line("a-1", 1, 600)))
        self.assertIsNone(sf_state.held_cores(line("a-1", 4, 600)), "an all-slot lease asks for the machine")
        self.assertIsNone(sf_state.held_cores(line("a-1", 1, 600, capacity=1)), "a 1-slot capacity is all-slot")
        self.assertIsNone(sf_state.held_cores(line("a-1", 1, 600, session={"name": "s"})))
        self.assertIsNone(sf_state.held_cores({"count": 1, "cpu": 600}), "an older line without cores")

    def test_over_cores_facts_distinguishes_burst_sustained_blip_and_ineligible_runs(self):
        # Burst: mean 2.5 (< 4.5 limit), but 2 samples / 6.0 s at peak 8.0
        burst = sf_state.over_cores_facts(line(
            "b-1", 1, 250.0, wall=100.0, cores_peak=8.0, over_cores_s=6.0, over_cores_samples=2,
        ))
        self.assertEqual({"count": 1, "held": 3.0, "mean": 2.5, "peak": 8.0, "over_seconds": 6.0}, burst)
        # Sustained: mean 6.0 (>= 4.5 limit) over 10s, even without over_cores_samples
        sustained = sf_state.over_cores_facts(line("s-1", 1, 60.0, wall=10.0))
        self.assertEqual({"count": 1, "held": 3.0, "mean": 6.0, "peak": 6.0, "over_seconds": 10.0}, sustained)
        # Sustained + short 1-sample blip: over_seconds uses held_wall (10.0), not sub-5s over_cores_s (0.8)
        sustained_blip = sf_state.over_cores_facts(line(
            "s-2", 1, 60.0, wall=10.0, cores_peak=8.0, over_cores_s=0.8, over_cores_samples=1,
        ))
        self.assertEqual({"count": 1, "held": 3.0, "mean": 6.0, "peak": 8.0, "over_seconds": 10.0}, sustained_blip)
        # 1-sample blip or < 5s stays silent
        self.assertIsNone(sf_state.over_cores_facts(line(
            "blip", 1, 100.0, wall=100.0, cores_peak=8.0, over_cores_s=6.0, over_cores_samples=1,
        )))
        self.assertIsNone(sf_state.over_cores_facts(line(
            "short", 1, 100.0, wall=100.0, cores_peak=8.0, over_cores_s=4.9, over_cores_samples=2,
        )))
        self.assertIsNone(sf_state.over_cores_facts(line("fast", 1, 24.0, wall=4.0)))
        # Ineligible: all-slot, capacity=1, session, non-released, bad types
        self.assertIsNone(sf_state.over_cores_facts(line("all", 4, 600.0, wall=100.0)))
        self.assertIsNone(sf_state.over_cores_facts(line("one-cap", 1, 600.0, wall=100.0, capacity=1)))
        self.assertIsNone(sf_state.over_cores_facts(line("sess", 1, 600.0, wall=100.0, session={"name": "s"})))
        self.assertIsNone(sf_state.over_cores_facts(line("reaped", 1, 600.0, wall=100.0, outcome="reaped")))
        self.assertIsNone(sf_state.over_cores_facts(line("bool-cpu", 1, True, wall=100.0)))
        self.assertIsNone(sf_state.over_cores_facts(line("nan-cpu", 1, float("nan"), wall=100.0)))

    def test_status_tags_a_held_lease_measured_far_above_its_slots(self):
        self.assertEqual(" over-cores=6.0/3", sf_query.cores_tag(1, 600.0, 12, 4))
        self.assertEqual(" over-cores=3.0/1.5", sf_query.cores_tag(1, 300, 12, 8))
        self.assertEqual("", sf_query.cores_tag(1, 400.0, 12, 4), "4 cores of 3: under 1.5 times the slots")
        self.assertEqual("", sf_query.cores_tag(4, 1200.0, 12, 4), "an all-slot lease holds the machine")
        self.assertEqual("", sf_query.cores_tag(1, None, 12, 4), "no fresh record from its holder")
        self.assertEqual("", sf_query.cores_tag(1, float("inf"), 12, 4))
        self.assertEqual("", sf_query.cores_tag(True, 600.0, 12, 4))


class CoreWeightTests(SlotCase):
    def history(self, items: list[dict[str, Any]]) -> None:
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "history.jsonl").write_text("".join(json.dumps(i) + "\n" for i in items))

    def run_slots(self, *options: str, label: str = "browser-9") -> tuple[int, list[str]]:
        """`run OPTIONS --label LABEL` of a command that prints its SLOTFATHER_SLOTS: (the slots, its stderr)."""
        result = self.tool("run", *options, "--label", label, "--", "sh", "-c", 'printf %s "$SLOTFATHER_SLOTS"')
        self.assertEqual(0, result.returncode, result.stderr)
        return int(result.stdout), result.stderr.splitlines()

    def last_history(self) -> dict[str, Any]:
        return json.loads((self.state / "history.jsonl").read_text().splitlines()[-1])

    def test_run_warns_when_its_family_used_far_more_cores_than_its_slots_hold(self):
        self.history(browser(6))  # 6 cores each in one slot of 3
        slots, stderr = self.run_slots("-n", "1")
        self.assertEqual(1, slots, "the warning never changes what a request asked for")
        [warning] = [text for text in stderr if "warning" in text]
        self.assertIn("browser requests used a median 6.0 cores (p90 6.0) over their last 6 runs", warning)
        self.assertIn("1 slot holds 3 cores, 2 would hold that use (-n 2, or --cores auto)", warning)
        self.assertEqual([], [t for t in self.run_slots("-n", "2")[1] if "warning" in t], "6 cores fit 2 slots")
        self.assertEqual([], [t for t in self.run_slots("-n", "all")[1] if "warning" in t])
        self.assertEqual([], [t for t in self.run_slots("-n", "1", label="other-1")[1] if "warning" in t])

    def test_no_warning_with_few_runs_or_use_near_the_ask(self):
        self.history(browser(4))
        self.assertEqual([], [t for t in self.run_slots("-n", "1")[1] if "warning" in t], "four runs are too few")
        self.history(browser(6, cpu=400))
        self.assertEqual([], [t for t in self.run_slots("-n", "1")[1] if "warning" in t], "4 cores of 3")

    def test_run_cores_holds_the_slots_those_cores_need(self):
        self.assertEqual(3, self.run_slots("--cores", "7")[0])
        self.assertEqual(3, self.last_history()["count"])
        self.assertEqual(1, self.run_slots("--cores", "1.5")[0])
        self.assertEqual(4, self.run_slots("--cores", "40")[0], "at most the capacity")

    def test_run_cores_auto_takes_the_family_median_use_or_one_slot(self):
        slots, stderr = self.run_slots("--cores", "auto")
        self.assertEqual(1, slots)
        self.assertIn("slot: --cores auto: too few measured browser runs; asking 1 slot", stderr)
        self.history(browser(6))
        slots, stderr = self.run_slots("--cores", "auto")
        self.assertEqual(2, slots)
        self.assertIn("slot: --cores auto: browser requests used a median 6.0 cores over their last 6 runs; "
                      "asking 2 slot(s)", stderr)
        self.assertEqual([], [text for text in stderr if "warning" in text], "the weighted ask holds that use")

    def test_run_refuses_a_cores_value_it_cannot_weigh_or_beside_n_or_a_session(self):
        for options in (("--cores", "0"), ("--cores", "-2"), ("--cores", "x"), ("--cores", "nan"),
                        ("--cores", "inf"), ("-n", "2", "--cores", "3"), ("--session", "s", "--cores", "2")):
            result = self.tool("run", *options, "--", "true")
            self.assertEqual(2, result.returncode, options)
        self.assertIn(
            "--cores takes a positive number of cores or auto", self.tool("run", "--cores", "x", "--", "true").stderr
        )
        self.assertIn("-n or --cores, not both", self.tool("run", "-n", "2", "--cores", "3", "--", "true").stderr)
        self.assertFalse((self.state / "history.jsonl").exists(), "a refused run takes no lease")

    def test_advise_reports_the_core_weighted_slots_beside_its_worker_budget(self):
        advice = json.loads(self.tool("advise", "--label", "browser-1").stdout)
        self.assertEqual(1, advice["v"])
        self.assertIn("jobs", advice, "the worker budget stays as it was")
        self.assertEqual({"slots": 1, "cores": None, "source": "default", "cores_per_slot": 3.0, "family": "browser",
                          "measured": 0, "slots_p50": None, "cores_p50": None, "cores_p90": None,
                          "slots_needed": None, "over_ask": False, "under_ask": False}, advice["weight"])
        self.history(browser(6))
        weight = json.loads(self.tool("advise", "--label", "browser-1").stdout)["weight"]
        self.assertEqual((2, 6.0, "history", 6, True), (weight["slots"], weight["cores"], weight["source"],
                                                         weight["measured"], weight["under_ask"]))
        self.assertEqual(
            weight, json.loads(self.tool("advise", "--cores", "auto", "--label", "browser-1").stdout)["weight"]
        )
        declared = json.loads(self.tool("advise", "--cores", "7", "--label", "browser-1").stdout)["weight"]
        self.assertEqual((3, 7.0, "declared", True), (declared["slots"], declared["cores"], declared["source"],
                                                      declared["under_ask"]))
        self.assertEqual(2, self.tool("advise", "--cores", "none").returncode)

    def test_advise_and_run_accumulate_calibration_across_sha_labels_and_meta_family(self):
        # 6 promote runs with digit-bearing SHAs tagged with meta.family=batch-gate
        shas = ("9521f814b0", "751bffb4ae", "c5a3f17890", "abcdef0123", "fedcba9876", "1234567890")
        self.history([
            line(f"promote-{sha}", 1, 600, cmd="verify.sh --keep-going", meta={"family": "batch-gate"})
            for sha in shas
        ])
        weight = json.loads(self.tool("advise", "--meta", "family=batch-gate").stdout)["weight"]
        self.assertEqual(
            ("batch-gate", 6, "history", 2, 6.0),
            (weight["family"], weight["measured"], weight["source"], weight["slots"], weight["cores"]),
        )
        # Same via --meta kind=batch-gate
        by_kind = json.loads(self.tool("advise", "--meta", "kind=batch-gate").stdout)["weight"]
        self.assertEqual(("batch-gate", 6, "history", 2), (by_kind["family"], by_kind["measured"],
                                                          by_kind["source"], by_kind["slots"]))
        # run --cores auto --meta family=batch-gate picks up the 2-slot history weight despite a new SHA label
        slots, stderr = self.run_slots("--cores", "auto", "--meta", "family=batch-gate", label="promote-1122334455")
        self.assertEqual(2, slots, stderr)
        # Plain run (no -n / no --cores) also picks up the 2-slot history weight via meta.family
        plain_slots, plain_stderr = self.run_slots("--meta", "family=batch-gate", label="promote-2233445566")
        self.assertEqual(2, plain_slots, plain_stderr)
        # Explicit -n 1 with --meta family=batch-gate emits the under-ask warning from runtype.hint()
        hint_slots, hint_stderr = self.run_slots("-n", "1", "--meta", "family=batch-gate", label="promote-3344556677")
        self.assertEqual(1, hint_slots)
        self.assertTrue(any("warning: batch-gate requests used" in ln for ln in hint_stderr), hint_stderr)
        # Without meta.family, SHA-suffixed promote-<sha> runs still accumulate under "promote"
        self.history([line(f"promote-{sha}", 1, 600, cmd="verify.sh") for sha in shas])
        sha_weight = json.loads(self.tool("advise", "--label", "promote-9988776655").stdout)["weight"]
        self.assertEqual(
            ("promote", 6, "history", 2, 6.0),
            (sha_weight["family"], sha_weight["measured"], sha_weight["source"], sha_weight["slots"],
             sha_weight["cores"]),
        )

    def test_stats_and_history_show_the_requests_that_use_more_than_they_hold(self):
        self.history(browser(6) + [line("lane-1", 1, 150)])
        summary = json.loads(self.tool("stats", "--json").stdout)
        asks = {row["family"]: row for row in summary["asks"]}
        self.assertEqual((True, 6.0, 2), (asks["browser"]["under_ask"], asks["browser"]["cores_p90"],
                                          asks["browser"]["slots_needed"]))
        self.assertFalse(asks["lane"]["under_ask"])
        text = self.tool("stats").stdout
        self.assertIn("browser: 1 slots, 6.0 (6.0) of 3.0 cores over 6 runs; -n 2 would hold it",
                      text.split("asks far below use")[1])
        lines = self.tool("history", "2").stdout.splitlines()
        self.assertIn("used 6.0 cores > 3 held, 10 MB", lines[0])
        self.assertIn("used 1.5 cores, 10 MB", lines[1], "a lease within its slots reads as before")

    def test_history_marks_burst_only_over_cores_run(self):
        self.history([line("burst-1", 1, 250.0, wall=100.0, cores_peak=8.5, over_cores_s=12.0, over_cores_samples=3)])
        lines = self.tool("history", "1").stdout.splitlines()
        self.assertIn("used 2.5 cores (peak 8.5 > 3 held), 10 MB", lines[0])

    def test_release_emits_warning_queue_log_and_event_for_over_cores_and_stays_silent_otherwise(self):
        (self.state / "queue").mkdir(parents=True, exist_ok=True)
        pid = os.getpid()

        def release_case(label: str, count: int, usage: dict[str, Any] | None, *, session: dict[str, Any] | None = None
                         ) -> str:
            path = self.state / "queue" / f"0000000001-{pid}.json"
            entry = sf_entry.new_request(
                pid, "start", count, label, "cargo test", "/work", "2026-12-06T00:00:00Z", "normal", f"id-{label}",
                session=session,
            )
            sf_entry.to_held(entry, "2026-12-06T00:00:01Z", 1_800_000_000.0)
            sf_state.write(path, entry)
            buf = io.StringIO()
            old_env = dict(os.environ)
            try:
                os.environ.update(self.env)
                with contextlib.redirect_stderr(buf):
                    sf_leases.release(path, count, 0, usage, held=True)
            finally:
                os.environ.clear()
                os.environ.update(old_env)
            return buf.getvalue()

        # Burst over-cores on 1 slot (3-core budget on 12-core/4-slot machine) -> warns + logs + event
        burst_err = release_case("burst-job", 1, {
            "cpu": 120.0, "cpu_detached": 0.0, "wall": 60.0, "cores_peak": 9.2,
            "over_cores_s": 12.0, "over_cores_samples": 3, "rss_peak_mb": 100.0, "rss_mean_mb": 50.0,
        })
        self.assertIn("slot: warning: burst-job used peak 9.2 cores (mean 2.0, over 3-core budget for 12s)", burst_err)
        self.assertIn("cap concurrency to $SLOTFATHER_LEASE_CORES or ask -n 4 (--cores auto)", burst_err)

        # Whole-run sustained over-cores -> warns
        sustained_err = release_case("sustained-job", 1, {
            "cpu": 60.0, "cpu_detached": 0.0, "wall": 10.0, "cores_peak": 6.0,
            "rss_peak_mb": 100.0, "rss_mean_mb": 50.0,
        })
        self.assertIn("slot: warning: sustained-job used peak 6.0 cores (mean 6.0, over 3-core budget for 10s)",
                      sustained_err)
        self.assertIn("or ask -n 2 (--cores auto)", sustained_err)

        # Silent cases: 1-sample blip, all-slot (count == capacity), session, usage=None
        self.assertEqual("", release_case("blip", 1, {
            "cpu": 10.0, "wall": 10.0, "cores_peak": 9.0, "over_cores_s": 2.0, "over_cores_samples": 1,
        }))
        self.assertEqual("", release_case("all-slots", 4, {
            "cpu": 120.0, "wall": 10.0, "cores_peak": 12.0, "over_cores_s": 10.0, "over_cores_samples": 3,
        }))
        self.assertEqual("", release_case("sess", 1, {
            "cpu": 60.0, "wall": 10.0, "cores_peak": 6.0,
        }, session={"name": "s", "idle": 60, "expect": None, "stopping": False, "runs": 0, "busy": 0.0,
                    "last_use": "2026-12-06T00:00:01Z"}))
        self.assertEqual("", release_case("no-usage", 1, None))

        # Validate events.jsonl strictly and check queue.log
        events_path = self.state / "events.jsonl"
        self.assertEqual([], eventcheck.validate_file(str(events_path), strict=True))
        over_events = [json.loads(ln) for ln in events_path.read_text().splitlines()
                       if json.loads(ln)["kind"] == "lease.over_cores"]
        self.assertEqual(["burst-job", "sustained-job"], [e["subject"]["label"] for e in over_events])
        self.assertTrue(all(e["level"] == "warn" for e in over_events))
        self.assertEqual(
            {"count": 1, "cores_held": 3.0, "cores_mean": 2.0, "cores_peak": 9.2, "over_seconds": 12.0},
            over_events[0]["details"],
        )
        queue_log = (self.state / "queue.log").read_text()
        self.assertEqual(2, queue_log.count(" over-cores: "))

    def test_release_suppresses_broken_pipe_on_stderr_and_still_runs_after_release(self):
        (self.state / "queue").mkdir(parents=True, exist_ok=True)
        pid = os.getpid()
        path = self.state / "queue" / f"0000000002-{pid}.json"
        entry = sf_entry.new_request(
            pid, "start", 1, "broken-stderr", "cargo test", "/work", "2026-12-06T00:00:00Z", "normal", "id-broken",
        )
        entry["run_key"] = "test · cargo"
        sf_entry.to_held(entry, "2026-12-06T00:00:01Z", 1_800_000_000.0)
        sf_state.write(path, entry)

        class BrokenStderr(io.StringIO):
            def flush(self) -> None:
                raise BrokenPipeError("broken pipe")

        called: list[str] = []

        def record_after(_directory: Any, item: dict[str, Any]) -> None:
            called.append(str(item.get("label")))

        old_env = dict(os.environ)
        try:
            os.environ.update(self.env)
            with contextlib.redirect_stderr(BrokenStderr()), \
                    mock.patch("slotfather.runtype.after_release", side_effect=record_after):
                sf_leases.release(path, 1, 0, {"cpu": 60.0, "wall": 10.0, "cores_peak": 6.0}, held=True)
        finally:
            os.environ.clear()
            os.environ.update(old_env)
        self.assertEqual(["broken-stderr"], called)


if __name__ == "__main__":
    unittest.main()
