"""The run history (fathers#92): per-check durations, the lease run id and flakes, kept after the lane is done."""
from __future__ import annotations

import json
import pathlib
from typing import Any
import unittest

from support import LaneCase, ScratchCase


class HistoryTests(LaneCase):
    def lines(self, kind: str | None = None) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for path in sorted((self.state / "history").glob("*.jsonl")):
            found += [json.loads(line) for line in path.read_text().splitlines()]
        return [line for line in found if kind is None or line["kind"] == kind]

    def receipt(self, lane_id: str) -> dict[str, Any]:
        return json.loads((self.state / f"{lane_id}.receipt.json").read_text())

    def test_each_check_of_a_lane_is_kept_after_done_with_its_run_and_tree(self):
        worktree = self.created("a", "lib/**")
        self.commit(worktree, {"lib/api.txt": "foo\nbaz\n"})
        self.lane("check", "a")
        receipt = self.receipt("a")
        run = receipt["leases"][0]["run"]
        self.assertEqual({r["run"] for r in receipt["results"]}, {run})
        # The lease's meta names the run and the tree, so a slotfather entry finds its receipt.
        meta = json.loads(pathlib.Path(str(self.verify_log) + ".requests").read_text().splitlines()[-1])["meta"]
        self.assertEqual((meta["run"], meta["tree"]), (run, receipt["tree"]))
        self.lane("land", "a", "--force-reason", "test")
        self.lane("review", "a")
        self.lane("done", "a", ok=None)
        checks = [line for line in self.lines("check") if line["lane"] == "a" and line["phase"] == "check"]
        self.assertEqual([line["check"] for line in checks], ["structure-check", "lib-check"])
        for line in checks:
            self.assertEqual((line["status"], line["tree"], line["run"]), ("passed", receipt["tree"], run))
            self.assertTrue(line["started"] and line["finished"])
        stats = json.loads(self.lane("stats", "--json"))
        self.assertEqual(stats["v"], 1)
        row = next(r for r in stats["checks"] if r["check"] == "lib-check")
        self.assertEqual((row["runs"], row["failed"], row["flakes"]), (1, 0, 0))
        self.assertIsNotNone(row["p50"])
        self.assertIsNotNone(row["p90"])
        self.assertTrue(all(isinstance(line.get("seconds"), float) for line in checks))
        post = json.loads((self.state / "a.post-merge.json").read_text())
        self.assertIn("leases", post)

    def test_a_check_red_then_green_on_one_tree_is_one_flake(self):
        flag = self.tmp / "flake-once"
        flag.touch()
        self.env["FIXTURE_FLAKE_ONCE"] = f"lib-check:{flag}"
        worktree = self.created("a", "lib/**")
        self.commit(worktree, {"lib/api.txt": "foo\nbaz\n"})
        self.lane("check", "a")
        flakes = self.lines("flake")
        self.assertEqual([(f["check"], f["how"], f["tree"]) for f in flakes],
                         [("lib-check", "rerun-alone", self.receipt("a")["tree"])])
        # The rerun's own run is in the history too, under its phase.
        self.assertIn("rerun", {line["phase"] for line in self.lines("check")})
        stats = json.loads(self.lane("stats", "--json", "--lane", "a"))
        self.assertEqual(next(r for r in stats["checks"] if r["check"] == "lib-check")["flakes"], 1)
        self.assertIn("lib-check:", self.lane("stats"))
        # The receipt names the rerun's run too, so its slot lease finds the receipt.
        self.assertEqual([lease.get("rerun") for lease in self.receipt("a")["leases"]], [None, "alone"])
        # The smoke passes lib-check on the same tree again: still one flake (review of fathers#92).
        self.lane("land", "a", "--force-reason", "test")
        self.assertEqual(len(self.lines("flake")), 1)

    def test_a_later_pass_after_a_red_check_on_the_same_tree_is_a_flake(self):
        flag = self.tmp / "flake-once"
        flag.touch()
        # Only the first run is red, and with no reruns it stays red: the next check passes on the same tree.
        self.env.update(FIXTURE_FLAKE_ONCE=f"lib-check:{flag}", LANEFATHER_RERUNS="1", FAKE_SLOTFATHER_BUSY="1")
        worktree = self.created("a", "lib/**")
        self.commit(worktree, {"lib/api.txt": "foo\nbaz\n"})
        self.lane("check", "a", ok=False)
        del self.env["FAKE_SLOTFATHER_BUSY"]
        self.lane("check", "a")
        flakes = self.lines("flake")
        self.assertEqual([(f["check"], f["how"]) for f in flakes], [("lib-check", "later-run")])


class JunitFailuresTests(ScratchCase):
    def test_a_flake_names_the_failed_junit_tests(self) -> None:
        from lanefather import history
        report = self.tmp / "junit.xml"
        report.write_text('<testsuite><testcase classname="grid" name="scrolls"><failure/></testcase>'
                          '<testcase classname="grid" name="sorts"/></testsuite>')
        self.assertEqual(history.junit_failures(report), ["grid.scrolls"])
        self.assertEqual(history.junit_failures(self.tmp / "missing.xml"), [])


class StatsMetricsTests(ScratchCase):
    """Fixture-driven verification of `lanefather stats` orchestration metrics (fathers#47)."""

    def _iso(self, base: Any, offset_seconds: int) -> str:
        import datetime
        return (base + datetime.timedelta(seconds=offset_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _setup_fixture_store(self) -> tuple[Any, pathlib.Path, Any]:
        import datetime

        from lanefather import config, state

        base = datetime.datetime.now(datetime.UTC).replace(microsecond=0) - datetime.timedelta(hours=2)
        state_dir = self.tmp / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        store = state.Store(config.DEFAULT, directory=state_dir)
        events_file = self.tmp / "events.jsonl"

        def write_json(name: str, payload: dict[str, Any]) -> None:
            (state_dir / name).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

        # 1. alpha: landed + promoted, with finished review (2 fixed, 1 rejected)
        write_json("alpha.json", {
            "id": "alpha",
            "ticket": "101",
            "status": "done",
            "outcome": "landed",
            "created": self._iso(base, 0),
            "landed": {"at": self._iso(base, 300), "merge": "aaaa1111"},
        })
        write_json("alpha.receipt.json", {
            "lane_created": self._iso(base, 0),
            "status": "green",
            "started": self._iso(base, 90),
            "finished": self._iso(base, 100),
            "leases": [{"run": "run-alpha-check", "lease": "lease-alpha-check"}],
        })
        write_json("alpha.review.json", {
            "version": 1,
            "label": "alpha",
            "lane": "alpha",
            "lane_created": self._iso(base, 0),
            "status": "finished",
            "reviewer": "sol",
            "model": "gpt-6.1-sol",
            "finished": self._iso(base, 400),
            "findings": [
                {"n": 1, "severity": "P1", "title": "bug 1", "mark": {"kind": "fixed", "merge": "dddd4444"}},
                {"n": 2, "severity": "P2", "title": "bug 2", "mark": {"kind": "fixed", "merge": "dddd4444"}},
                {"n": 3, "severity": "P3", "title": "nit", "mark": {"kind": "rejected", "reason": "by design"}},
            ],
        })

        # 2. beta: landed, NOT promoted, with a lane override (present in both events and record to test dedup)
        write_json("beta.json", {
            "id": "beta",
            "ticket": "102",
            "status": "landed",
            "created": self._iso(base, 0),
            "landed": {"at": self._iso(base, 500), "merge": "bbbb2222"},
            "overrides": [
                {"at": self._iso(base, 495), "reason": "urgent hotfix", "refusals": ["no green receipt"]},
            ],
        })
        write_json("beta.receipt.json", {
            "lane_created": self._iso(base, 0),
            "status": "green",
            "started": self._iso(base, 180),
            "finished": self._iso(base, 200),
            "leases": [{"run": "run-beta-check", "lease": "lease-beta-check"}],
        })

        # 3. gamma: parked (no green receipt, no land, no promote)
        write_json("gamma.json", {
            "id": "gamma",
            "ticket": "103",
            "status": "done",
            "outcome": "parked",
            "created": self._iso(base, 0),
            "parked": {"at": self._iso(base, 400), "reason": "waiting on API", "ref": "park/gamma"},
        })

        # 4. delta: active fix lane of alpha (no green receipt yet)
        write_json("delta.json", {
            "id": "delta",
            "ticket": "101",
            "status": "active",
            "created": self._iso(base, 600),
            "review_fix_of": "alpha",
        })

        # Run history for check + post-merge phases
        history_dir = state_dir / "history"
        history_dir.mkdir(parents=True, exist_ok=True)
        month = base.strftime("%Y-%m")
        history_lines = [
            {
                "v": 1, "kind": "check", "at": self._iso(base, 100), "lane": "alpha", "phase": "check",
                "check": "lib-check", "status": "passed", "seconds": 10.0,
                "started": self._iso(base, 90), "finished": self._iso(base, 100),
                "run": "run-alpha-check", "lease": "lease-alpha-check",
            },
            {
                "v": 1, "kind": "check", "at": self._iso(base, 200), "lane": "beta", "phase": "check",
                "check": "lib-check", "status": "passed", "seconds": 20.0,
                "started": self._iso(base, 180), "finished": self._iso(base, 200),
                "run": "run-beta-check", "lease": "lease-beta-check",
            },
            {
                "v": 1, "kind": "check", "at": self._iso(base, 350), "lane": "alpha", "phase": "post-merge",
                "check": "lib-check", "status": "passed", "seconds": 30.0,
                "started": self._iso(base, 320), "finished": self._iso(base, 350),
                "run": "run-alpha-smoke", "lease": "lease-alpha-smoke",
            },
        ]
        (history_dir / f"{month}.jsonl").write_text(
            "\n".join(json.dumps(line) for line in history_lines) + "\n", encoding="utf-8"
        )

        # Machine events: promote.finished for alpha, duplicate beta land override, promote review-gate override
        event_rows = [
            {
                "v": 1, "source": "lanefather", "kind": "promote.finished", "time": self._iso(base, 900),
                "level": "info",
                "subject": {"type": "commit", "id": "aaaa1111", "state_dir": str(state_dir)},
                "details": {"branches": ["dev"], "pushed": True, "failed": []},
            },
            {
                "v": 1, "source": "lanefather", "kind": "override", "time": self._iso(base, 495),
                "level": "warn",
                "subject": {"type": "lane", "id": "beta", "state_dir": str(state_dir)},
                "details": {"command": "land", "reason": "urgent hotfix", "refusals": ["no green receipt"]},
            },
            {
                "v": 1, "source": "lanefather", "kind": "override", "time": self._iso(base, 890),
                "level": "warn",
                "subject": {"type": "commit", "id": "aaaa1111", "state_dir": str(state_dir)},
                "details": {
                    "command": "promote",
                    "reason": "release window",
                    "refusals": ["lane alpha: finding #1", "lane alpha: finding #2"],
                },
            },
        ]
        events_file.write_text("\n".join(json.dumps(ev) for ev in event_rows) + "\n", encoding="utf-8")
        return store, events_file, base

    def test_stats_metrics_exact_percentiles_omission_and_unknown_wait_without_slotfather(self) -> None:
        import contextlib
        import io
        import os
        import types
        from unittest import mock

        from lanefather import history

        store, events_file, _ = self._setup_fixture_store()
        with (
            mock.patch.dict(os.environ, {"LANEFATHER_EVENTS": str(events_file)}),
            mock.patch("lanefather.slots.command", return_value=None),
        ):
            report = history.stats(store, days=7)

            self.assertEqual(report["v"], 1)
            # Backwards-compatible blocks stay present.
            self.assertEqual(len(report["checks"]), 1)
            self.assertEqual(report["checks"][0]["check"], "lib-check")
            self.assertEqual(len(report["reviewers"]), 1)

            # lane_flow: alpha (100s) and beta (200s) green; gamma & delta omitted (never 0).
            flow = report["lane_flow"]
            self.assertEqual(flow["lanes"], 4)
            self.assertEqual(flow["to_first_green"], {"count": 2, "p50": 150.0, "p90": 190.0})
            self.assertEqual(flow["to_land"], {"count": 2, "p50": 400.0, "p90": 480.0})
            # Only alpha promoted (900s); unpromoted beta/gamma/delta omitted!
            self.assertEqual(flow["to_promote"], {"count": 1, "p50": 900.0, "p90": 900.0})
            self.assertFalse(flow["slotfather_available"])

            phases = {row["phase"]: row for row in flow["phases"]}
            self.assertEqual(set(phases), {"check", "post-merge"})
            self.assertEqual(phases["check"]["runs"], 2)
            self.assertEqual(phases["check"]["run_p50"], 15.0)
            self.assertEqual(phases["check"]["run_p90"], 19.0)
            self.assertIsNone(phases["check"]["wait_p50"])
            self.assertIsNone(phases["check"]["wait_p90"])
            self.assertEqual(phases["check"]["wait_status"], "unknown")
            self.assertEqual(phases["check"]["matched_leases"], 0)
            self.assertIsNone(phases["post-merge"]["wait_p50"])
            self.assertEqual(phases["post-merge"]["wait_status"], "unknown")

            # outcomes
            self.assertEqual(report["outcomes"], {
                "total": 4, "landed": 2, "backfilled": 0, "parked": 1, "abandoned": 0,
                "dropped": 0, "active": 1, "planned": 0, "other": 0,
            })

            # overrides & fix_lanes (beta's override is deduplicated between events.jsonl and beta.json)
            overrides = report["overrides"]
            self.assertEqual(overrides["total"], 2)
            self.assertEqual(overrides["lane"], 1)
            self.assertEqual(overrides["promote"], 1)
            self.assertEqual(overrides["by_command"], {"land": 1, "promote": 1})
            self.assertEqual(overrides["promote_reasons"], [{"reason": "release window", "count": 1}])
            self.assertEqual(overrides["fix_lanes"], {
                "total": 1,
                "single": 1,
                "batch": 0,
                "lanes": [{"id": "delta", "fix_of": ["alpha"], "batch": False}],
            })

            # review
            rev = report["review"]
            self.assertEqual(rev["reviewed_lanes"], 1)
            self.assertEqual(rev["findings"], 3)
            self.assertEqual(rev["p1"], 1)
            self.assertEqual(rev["p2"], 1)
            self.assertEqual(rev["p3"], 1)
            self.assertEqual(rev["fixed"], 2)
            self.assertEqual(rev["rejected"], 1)
            self.assertEqual(rev["unmarked"], 0)
            self.assertEqual(rev["findings_per_lane"], 3.0)
            self.assertEqual(rev["fixed_share"], round(2 / 3, 3))
            self.assertEqual(rev["rejected_share"], round(1 / 3, 3))
            self.assertEqual(rev["unmarked_share"], 0.0)
            self.assertEqual(rev["gate"], {"held": 2, "overridden": 1})
            self.assertEqual(rev["promoted_lanes"], 1)
            self.assertEqual(rev["promoted_without_finished_review"], 0)
            self.assertEqual(rev["promoted_without_finished_review_share"], 0.0)
            self.assertEqual(rev["unreadable_answers"], 0)
            self.assertEqual(report["health"], {
                "ok": True,
                "promoted_lanes": 1,
                "promoted_without_finished_review": 0,
                "promoted_without_finished_review_share": 0.0,
                "unreadable_review_answers": 0,
                "backfilled_lanes": 0,
                "warnings": [],
            })

            # Human-readable rendering
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = history.command(types.SimpleNamespace(days=7, lane=None, json=False), store)
            self.assertEqual(code, 0)
            text = buf.getvalue()
            self.assertIn("Lane flow:", text)
            self.assertIn("to promote: p50 900.0s, p90 900.0s (n=1)", text)
            self.assertIn("wait unknown", text)
            self.assertIn("Outcomes:", text)
            self.assertIn("2 landed, 1 parked", text)
            self.assertIn("Overrides:", text)
            self.assertIn("fix lanes: 1 (1 single, 0 batch)", text)
            self.assertIn("Review:", text)
            self.assertIn("gate: 2 held, 1 overridden", text)
            self.assertIn("Health: promoted without finished review 0/1 (0%), unreadable review answers 0", text)

            # Lane filter scopes cleanly to alpha
            alpha_only = history.stats(store, days=7, lane="alpha")
            self.assertEqual(alpha_only["outcomes"]["total"], 1)
            self.assertEqual(alpha_only["outcomes"]["landed"], 1)
            self.assertEqual(alpha_only["lane_flow"]["to_promote"], {"count": 1, "p50": 900.0, "p90": 900.0})

    def test_stats_health_flags_promoted_lanes_without_finished_review_and_unreadable_answers(self) -> None:
        import contextlib
        import io
        import os
        import types
        from unittest import mock

        from lanefather import history, review_record, reviewer

        self.assertEqual(
            reviewer._unreadable_answer("prose")[0]["title"],  # pyright: ignore[reportPrivateUsage]
            review_record.UNREADABLE_FINDING_TITLE,
        )
        store, events_file, base = self._setup_fixture_store()
        state_dir = store.directory
        # Promote beta (no review receipt -> bypassed!), add an exempt docs-only promoted lane (must NOT count as
        # bypassed), and give alpha an unreadable finding block.
        (state_dir / "docs-lane.json").write_text(json.dumps({
            "id": "docs-lane", "ticket": "105", "status": "done", "outcome": "landed",
            "created": self._iso(base, 0),
            "landed": {"at": self._iso(base, 250), "merge": "eeee5555", "docs_only": True},
            "promoted": {"at": self._iso(base, 900), "sha": "eeee5555"},
        }))
        beta_raw = json.loads((state_dir / "beta.json").read_text())
        beta_raw["promoted"] = {"at": self._iso(base, 950), "sha": "bbbb2222"}
        (state_dir / "beta.json").write_text(json.dumps(beta_raw))
        alpha_rev = json.loads((state_dir / "alpha.review.json").read_text())
        alpha_rev["findings"] = reviewer._unreadable_answer("not json")  # pyright: ignore[reportPrivateUsage]
        (state_dir / "alpha.review.json").write_text(json.dumps(alpha_rev))

        with (
            mock.patch.dict(os.environ, {"LANEFATHER_EVENTS": str(events_file)}),
            mock.patch("lanefather.slots.command", return_value=None),
        ):
            report = history.stats(store, days=7)
            health = report["health"]
            self.assertFalse(health["ok"])
            self.assertEqual(health["promoted_lanes"], 2)  # alpha + beta (docs-lane is exempt)
            self.assertEqual(health["promoted_without_finished_review"], 1)  # beta
            self.assertEqual(health["promoted_without_finished_review_share"], 0.5)
            self.assertEqual(health["unreadable_review_answers"], 1)
            self.assertEqual(len(health["warnings"]), 2)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                history.command(types.SimpleNamespace(days=7, lane=None, json=False), store)
            out = buf.getvalue()
            self.assertIn("Health: promoted without finished review 1/2 (50%), unreadable review answers 1", out)
            self.assertIn("warning: 1/2 promoted lane(s) (50%) bypassed finished review", out)
            self.assertIn("warning: 1 review answer(s) had no readable JSON findings block", out)

            # A finished overall batch review with `covers: ["beta"]` satisfies beta without a per-lane receipt.
            (state_dir / "batch-beta.review.json").write_text(json.dumps({
                "kind": "overall",
                "status": "finished",
                "finished": self._iso(base, 920),
                "base": "00000000",
                "tip": "bbbb2222",
                "covers": ["beta"],
                "findings": [],
            }))
            covered_report = history.stats(store, days=7)
            self.assertEqual(covered_report["health"]["promoted_lanes"], 2)
            self.assertEqual(covered_report["health"]["promoted_without_finished_review"], 0)
            self.assertEqual(covered_report["health"]["promoted_without_finished_review_share"], 0.0)

    def test_stats_joins_slotfather_lease_wait_by_lease_id(self) -> None:
        import os
        from unittest import mock

        from support import FIXTURES

        from lanefather import history

        store, events_file, _ = self._setup_fixture_store()
        sf_history = self.tmp / "slotfather-history.jsonl"
        sf_rows = [
            {"v": 2, "lease_id": "lease-alpha-check", "waited": 4, "ran": 10, "meta": {"run": "run-alpha-check"}},
            {"v": 2, "lease_id": "lease-beta-check", "waited": 14, "ran": 20, "meta": {"run": "run-beta-check"}},
            # post-merge lease intentionally absent -> must remain unknown, never 0!
        ]
        sf_history.write_text("\n".join(json.dumps(r) for r in sf_rows) + "\n", encoding="utf-8")
        fake_sf = FIXTURES / "slotfather"
        with (
            mock.patch.dict(os.environ, {
                "LANEFATHER_EVENTS": str(events_file),
                "FAKE_SLOTFATHER_HISTORY": str(sf_history),
            }),
            mock.patch("lanefather.slots.command", return_value=str(fake_sf)),
        ):
            report = history.stats(store, days=7)
            flow = report["lane_flow"]
            self.assertTrue(flow["slotfather_available"])
            phases = {row["phase"]: row for row in flow["phases"]}
            self.assertEqual(phases["check"]["matched_leases"], 2)
            self.assertEqual(phases["check"]["wait_status"], "known")
            self.assertEqual(phases["check"]["wait_p50"], 9.0)
            self.assertEqual(phases["check"]["wait_p90"], 13.0)
            # Unmatched phase must report unknown (None), never 0.
            self.assertEqual(phases["post-merge"]["matched_leases"], 0)
            self.assertEqual(phases["post-merge"]["wait_status"], "unknown")
            self.assertIsNone(phases["post-merge"]["wait_p50"])
            self.assertIsNone(phases["post-merge"]["wait_p90"])

    def test_stats_handles_malformed_events_missing_receipts_and_legacy_records(self) -> None:
        import datetime
        import os
        from unittest import mock

        from lanefather import config, history, state

        now_dt = datetime.datetime.now(datetime.UTC).replace(microsecond=0)
        created = (now_dt - datetime.timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        landed_at = (now_dt - datetime.timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")

        state_dir = self.tmp / "messy-state"
        state_dir.mkdir(parents=True, exist_ok=True)
        store = state.Store(config.DEFAULT, directory=state_dir)

        # Legacy landed record without `outcome`
        (state_dir / "legacy-landed.json").write_text(json.dumps({
            "id": "legacy-landed",
            "status": "done",
            "created": created,
            "landed": {"at": landed_at, "merge": "1111aaaa"},
        }), encoding="utf-8")
        # Legacy dropped record without `outcome`
        (state_dir / "legacy-dropped.json").write_text(json.dumps({
            "id": "legacy-dropped",
            "status": "done",
            "created": created,
            "dropped": {"why": "no commits"},
        }), encoding="utf-8")
        # Legacy forced-done record without `outcome`, `landed`, or `dropped`
        (state_dir / "legacy-other.json").write_text(json.dumps({
            "id": "legacy-other",
            "status": "done",
            "created": created,
        }), encoding="utf-8")
        # Corrupt JSON file must not crash stats
        (state_dir / "corrupt.json").write_text("{not valid json", encoding="utf-8")

        # Malformed events.jsonl with bad JSON and bad field types
        bad_events = self.tmp / "bad-events.jsonl"
        bad_events.write_text(
            "not-json\n"
            "[]\n"
            '{"kind": 123, "time": true}\n'
            '{"v": 1, "source": "lanefather", "kind": "override", "time": "bad-ts", "details": "oops"}\n',
            encoding="utf-8",
        )
        with (
            mock.patch.dict(os.environ, {"LANEFATHER_EVENTS": str(bad_events)}),
            mock.patch("lanefather.slots.command", return_value=None),
        ):
            report = history.stats(store, days=7)
            self.assertEqual(report["v"], 1)
            self.assertEqual(report["outcomes"], {
                "total": 3, "landed": 1, "backfilled": 0, "parked": 0, "abandoned": 0,
                "dropped": 1, "active": 0, "planned": 0, "other": 1,
            })
            self.assertEqual(report["lane_flow"]["to_land"]["count"], 1)
            self.assertEqual(report["lane_flow"]["to_first_green"], {"count": 0, "p50": None, "p90": None})
            self.assertEqual(report["lane_flow"]["to_promote"], {"count": 0, "p50": None, "p90": None})
            self.assertEqual(report["review"]["reviewed_lanes"], 0)
            self.assertIsNone(report["review"]["findings_per_lane"])

    def test_promote_time_early_exit_and_chronological_stop_minimizes_git_calls(self) -> None:
        import datetime
        import os
        from unittest import mock

        from lanefather import config, history, state

        base = datetime.datetime.now(datetime.UTC).replace(microsecond=0) - datetime.timedelta(hours=1)
        state_dir = self.tmp / "perf-state"
        state_dir.mkdir(parents=True, exist_ok=True)
        fake_repo = self.tmp / "repo"
        (fake_repo / ".git").mkdir(parents=True, exist_ok=True)
        store = state.Store(config.DEFAULT, directory=state_dir)
        events_file = self.tmp / "perf-events.jsonl"

        # Lane 1: already has promoted.at -> must make 0 git calls.
        (state_dir / "fast.json").write_text(json.dumps({
            "id": "fast",
            "status": "done",
            "outcome": "landed",
            "common_dir": str(fake_repo / ".git"),
            "created": self._iso(base, 0),
            "landed": {"at": self._iso(base, 100), "merge": "11111111"},
            "promoted": {"at": self._iso(base, 250), "sha": "pppp0001"},
        }), encoding="utf-8")

        # Lane 2: landed at +300s; promotes at +100s, +200s (skipped), +400s (match), +500s (not reached).
        (state_dir / "chrono.json").write_text(json.dumps({
            "id": "chrono",
            "status": "done",
            "outcome": "landed",
            "common_dir": str(fake_repo / ".git"),
            "created": self._iso(base, 0),
            "landed": {"at": self._iso(base, 300), "merge": "22222222"},
        }), encoding="utf-8")

        event_rows = [
            {
                "v": 1, "source": "lanefather", "kind": "promote.finished", "time": self._iso(base, offset),
                "level": "info",
                "subject": {"type": "commit", "id": sha, "state_dir": str(state_dir)},
                "details": {"branches": ["dev"], "pushed": True, "failed": []},
            }
            for offset, sha in (
                (500, "prom0500"),
                (100, "prom0100"),
                (400, "prom0400"),
                (200, "prom0200"),
            )
        ]
        events_file.write_text("\n".join(json.dumps(e) for e in event_rows) + "\n", encoding="utf-8")

        git_calls: list[tuple[str, ...]] = []

        def fake_git_ok(_cwd: str, *args: str) -> bool:
            git_calls.append(args)
            return args[-2:] == ("22222222", "prom0400")

        with (
            mock.patch.dict(os.environ, {"LANEFATHER_EVENTS": str(events_file)}),
            mock.patch("lanefather.slots.command", return_value=None),
            mock.patch("lanefather.gitops.git_ok", side_effect=fake_git_ok),
        ):
            # Only fast lane -> 0 git calls.
            fast_report = history.stats(store, days=7, lane="fast")
            self.assertEqual(fast_report["lane_flow"]["to_promote"], {"count": 1, "p50": 250.0, "p90": 250.0})
            self.assertEqual(git_calls, [])

            # Both lanes -> only 1 git call (for chrono against prom0400; skipped +100/+200 and stopped before +500).
            full_report = history.stats(store, days=7)
            self.assertEqual(len(git_calls), 1)
            self.assertEqual(git_calls[0][-2:], ("22222222", "prom0400"))
            self.assertEqual(full_report["lane_flow"]["to_promote"], {"count": 2, "p50": 325.0, "p90": 385.0})

    def test_days_window_preserves_first_green_includes_active_and_filters_old_receipts(self) -> None:
        import datetime
        import os
        from unittest import mock

        from lanefather import config, history, state

        now_dt = datetime.datetime.now(datetime.UTC).replace(microsecond=0)
        day = 86400
        state_dir = self.tmp / "window-state"
        state_dir.mkdir(parents=True, exist_ok=True)
        store = state.Store(config.DEFAULT, directory=state_dir)
        events_file = self.tmp / "window-events.jsonl"

        created_10d = self._iso(now_dt, -10 * day)
        green_9d = self._iso(now_dt, -9 * day)
        recheck_1d = self._iso(now_dt, -1 * day)
        landed_1d = self._iso(now_dt, -1 * day + 60)

        # Lane created 10 days ago, first green 9 days ago, re-checked and landed 1 day ago.
        (state_dir / "old-green.json").write_text(json.dumps({
            "id": "old-green",
            "status": "done",
            "outcome": "landed",
            "created": created_10d,
            "landed": {"at": landed_1d, "merge": "aaaa9999"},
        }), encoding="utf-8")
        (state_dir / "old-green.receipt.json").write_text(json.dumps({
            "lane_created": created_10d,
            "status": "green",
            "started": self._iso(now_dt, -1 * day - 15),
            "finished": recheck_1d,
            "leases": [{"run": "recent-run", "lease": "recent-lease"}],
        }), encoding="utf-8")

        # Currently active lane created 10 days ago with an ancient check receipt.
        (state_dir / "still-active.json").write_text(json.dumps({
            "id": "still-active",
            "status": "active",
            "created": created_10d,
        }), encoding="utf-8")
        (state_dir / "still-active.receipt.json").write_text(json.dumps({
            "lane_created": created_10d,
            "status": "red",
            "started": self._iso(now_dt, -10 * day + 10),
            "finished": self._iso(now_dt, -10 * day + 30),
            "leases": [{"run": "ancient-run", "lease": "ancient-lease"}],
        }), encoding="utf-8")

        events_file.write_text(json.dumps({
            "v": 1, "source": "lanefather", "kind": "lane.checked", "time": green_9d,
            "level": "info",
            "subject": {"type": "lane", "id": "old-green", "state_dir": str(state_dir)},
            "details": {"status": "green"},
        }) + "\n", encoding="utf-8")

        with (
            mock.patch.dict(os.environ, {"LANEFATHER_EVENTS": str(events_file)}),
            mock.patch("lanefather.slots.command", return_value=None),
        ):
            report = history.stats(store, days=7)
            # First green was 1 day after creation (86400s), NOT 9 days (777600s)!
            self.assertEqual(report["lane_flow"]["to_first_green"], {"count": 1, "p50": 86400.0, "p90": 86400.0})
            # Currently active lane is included in outcomes even though created 10 days ago.
            self.assertEqual(report["outcomes"]["active"], 1)
            self.assertEqual(report["outcomes"]["landed"], 1)
            # Ancient 10-day-old receipt lease is filtered out of phases under --days 7.
            phases = {row["phase"]: row for row in report["lane_flow"]["phases"]}
            self.assertEqual(phases["check"]["runs"], 1)

    def test_recheck_run_deduplicated_across_post_merge_and_recheck_receipt(self) -> None:
        import datetime
        import os
        from unittest import mock

        from support import FIXTURES

        from lanefather import config, history, state

        base = datetime.datetime.now(datetime.UTC).replace(microsecond=0) - datetime.timedelta(hours=1)
        state_dir = self.tmp / "recheck-state"
        state_dir.mkdir(parents=True, exist_ok=True)
        store = state.Store(config.DEFAULT, directory=state_dir)

        (state_dir / "lane1.json").write_text(json.dumps({
            "id": "lane1",
            "status": "landed",
            "created": self._iso(base, 0),
            "landed": {"at": self._iso(base, 100), "merge": "cccc1111"},
        }), encoding="utf-8")
        # Recheck receipt carries the same run id + lease id that verify.run_smoke logged under phase="post-merge".
        (state_dir / "lane1.recheck.json").write_text(json.dumps({
            "lane_created": self._iso(base, 0),
            "status": "green",
            "started": self._iso(base, 120),
            "finished": self._iso(base, 145),
            "leases": [{"run": "run-recheck-1", "lease": "lease-recheck-1"}],
        }), encoding="utf-8")

        history_dir = state_dir / "history"
        history_dir.mkdir(parents=True, exist_ok=True)
        month = base.strftime("%Y-%m")
        (history_dir / f"{month}.jsonl").write_text(json.dumps({
            "v": 1, "kind": "check", "at": self._iso(base, 145), "lane": "lane1", "phase": "post-merge",
            "check": "lib-check", "status": "passed", "seconds": 25.0,
            "started": self._iso(base, 120), "finished": self._iso(base, 145),
            "run": "run-recheck-1",
        }) + "\n", encoding="utf-8")

        sf_history = self.tmp / "recheck-sf.jsonl"
        sf_history.write_text(json.dumps({
            "v": 2, "lease_id": "lease-recheck-1", "waited": 7, "ran": 25,
        }) + "\n", encoding="utf-8")

        with (
            mock.patch.dict(os.environ, {
                "LANEFATHER_EVENTS": str(self.tmp / "missing-events.jsonl"),
                "FAKE_SLOTFATHER_HISTORY": str(sf_history),
            }),
            mock.patch("lanefather.slots.command", return_value=str(FIXTURES / "slotfather")),
        ):
            report = history.stats(store, days=7)
            phases = {row["phase"]: row for row in report["lane_flow"]["phases"]}
            self.assertEqual(set(phases), {"post-merge"})
            self.assertEqual(phases["post-merge"]["runs"], 1)
            self.assertEqual(phases["post-merge"]["matched_leases"], 1)
            self.assertEqual(phases["post-merge"]["wait_p50"], 7.0)

    def test_overrides_per_batch_breakdown_and_lane_scoping_parity(self) -> None:
        import os
        from unittest import mock

        from lanefather import history

        store, events_file, base = self._setup_fixture_store()
        # Add a review receipt without an explicit raw "lane" field to verify reviewer_totals --lane parity.
        (store.directory / "beta.review.json").write_text(json.dumps({
            "version": 1,
            "label": "beta",
            "lane_created": self._iso(base, 0),
            "status": "finished",
            "reviewer": "opus",
            "model": "claude-opus-5-5",
            "finished": self._iso(base, 520),
            "findings": [{"n": 1, "severity": "P2", "title": "check", "mark": {"kind": "fixed", "merge": "eeee5555"}}],
        }), encoding="utf-8")

        with (
            mock.patch.dict(os.environ, {"LANEFATHER_EVENTS": str(events_file)}),
            mock.patch("lanefather.slots.command", return_value=None),
        ):
            report = history.stats(store, days=7)
            batches = {row["batch"]: row for row in report["overrides"]["batches"]}
            self.assertEqual(set(batches), {"aaaa1111", "unpromoted"})
            self.assertEqual(batches["aaaa1111"], {
                "batch": "aaaa1111",
                "overrides": 1,
                "lane_overrides": 0,
                "promote_overrides": 1,
                "reasons": [{"reason": "release window", "count": 1}],
                "fix_lanes": [],
            })
            self.assertEqual(batches["unpromoted"], {
                "batch": "unpromoted",
                "overrides": 1,
                "lane_overrides": 1,
                "promote_overrides": 0,
                "reasons": [{"reason": "urgent hotfix", "count": 1}],
                "fix_lanes": ["delta"],
            })

            # --lane beta scopes all blocks consistently, including reviewer_totals when raw["lane"] is absent.
            beta_only = history.stats(store, days=7, lane="beta")
            self.assertEqual(beta_only["outcomes"]["total"], 1)
            self.assertEqual(beta_only["overrides"]["total"], 1)
            self.assertEqual(beta_only["review"]["reviewed_lanes"], 1)
            self.assertEqual([r["reviewer"] for r in beta_only["reviewers"]], ["opus"])

    def test_stats_includes_p0_and_enforces_unified_review_exemptions(self) -> None:
        import argparse
        import contextlib
        import datetime
        import io
        import os
        from unittest import mock

        from lanefather import config, history, state

        base = datetime.datetime.now(datetime.UTC).replace(microsecond=0) - datetime.timedelta(hours=1)
        state_dir = self.tmp / "p0-exempt-state"
        state_dir.mkdir(parents=True, exist_ok=True)
        store = state.Store(config.DEFAULT, directory=state_dir)

        # 1. Reviewed lane with a P0 finding.
        (state_dir / "p0lane.json").write_text(json.dumps({
            "id": "p0lane",
            "status": "done",
            "outcome": "landed",
            "created": self._iso(base, 0),
            "landed": {"at": self._iso(base, 60), "merge": "aaaa0001"},
            "promoted": {"at": self._iso(base, 120), "sha": "bbbb0001"},
        }), encoding="utf-8")
        (state_dir / "p0lane.review.json").write_text(json.dumps({
            "version": 1,
            "label": "p0lane",
            "lane_created": self._iso(base, 0),
            "status": "finished",
            "reviewer": "carbon",
            "model": "gemini-4-carbon",
            "finished": self._iso(base, 90),
            "findings": [
                {"n": 1, "severity": "P0", "title": "data loss", "mark": {"kind": "fixed", "merge": "cccc0001"}},
                {"n": 2, "severity": "P2", "title": "minor", "mark": None},
            ],
        }), encoding="utf-8")

        # 2. Bogus fix lane (kind == "fix" without valid fix_parents) -> NOT exempt.
        (state_dir / "bogusfix.json").write_text(json.dumps({
            "id": "bogusfix",
            "kind": "fix",
            "status": "done",
            "outcome": "landed",
            "created": self._iso(base, 10),
            "landed": {"at": self._iso(base, 70), "merge": "aaaa0002"},
            "promoted": {"at": self._iso(base, 130), "sha": "bbbb0001"},
        }), encoding="utf-8")

        # 3. Incomplete evidence lane (missing gate) -> NOT exempt.
        (state_dir / "badev.json").write_text(json.dumps({
            "id": "badev",
            "review_class": "evidence",
            "review_evidence": {"decision": "2026-11-24: ok"},
            "status": "done",
            "outcome": "landed",
            "created": self._iso(base, 20),
            "landed": {"at": self._iso(base, 80), "merge": "aaaa0003", "review_class": "evidence"},
            "promoted": {"at": self._iso(base, 140), "sha": "bbbb0001"},
        }), encoding="utf-8")

        # 4. Valid evidence lane (decision + gate) -> exempt.
        (state_dir / "goodev.json").write_text(json.dumps({
            "id": "goodev",
            "review_class": "evidence",
            "review_evidence": {"decision": "2026-11-24: ok", "gate": "lib-check"},
            "status": "done",
            "outcome": "landed",
            "created": self._iso(base, 30),
            "landed": {"at": self._iso(base, 90), "merge": "aaaa0004", "review_class": "evidence"},
            "promoted": {"at": self._iso(base, 150), "sha": "bbbb0001"},
        }), encoding="utf-8")

        # 5. Historical promoted fix lane (no landed.review_class, no .review.json) whose parent's findings
        # are all marked fixed -> still exempt as kind="fix", NOT counted as promoted_without_finished_review.
        (state_dir / "fixedparent.json").write_text(json.dumps({
            "id": "fixedparent",
            "common_dir": "/repo/.git",
            "status": "done",
            "outcome": "landed",
            "created": self._iso(base, 5),
            "landed": {"at": self._iso(base, 50), "merge": "aaaa0005"},
            "promoted": {"at": self._iso(base, 160), "sha": "bbbb0001"},
        }), encoding="utf-8")
        (state_dir / "fixedparent.review.json").write_text(json.dumps({
            "version": 1,
            "label": "fixedparent",
            "lane_created": self._iso(base, 5),
            "status": "finished",
            "reviewer": "carbon",
            "model": "gemini-4-carbon",
            "finished": self._iso(base, 80),
            "findings": [
                {"n": 1, "severity": "P1", "title": "bug", "mark": {"kind": "fixed", "merge": "aaaa0006"}},
            ],
        }), encoding="utf-8")
        (state_dir / "histfix.json").write_text(json.dumps({
            "id": "histfix",
            "common_dir": "/repo/.git",
            "kind": "fix",
            "review_fix_of": "fixedparent",
            "status": "done",
            "outcome": "landed",
            "created": self._iso(base, 40),
            "landed": {"at": self._iso(base, 100), "merge": "aaaa0006"},
            "promoted": {"at": self._iso(base, 160), "sha": "bbbb0001"},
        }), encoding="utf-8")

        with (
            mock.patch.dict(os.environ, {"LANEFATHER_EVENTS": str(self.tmp / "none-events.jsonl")}),
            mock.patch("lanefather.slots.command", return_value=None),
        ):
            report = history.stats(store, days=7)
            self.assertEqual(report["review"]["p0"], 1)
            self.assertEqual(report["review"]["p1"], 1)
            self.assertEqual(report["review"]["p2"], 1)
            self.assertEqual(report["review"]["p3"], 0)
            # p0lane (reviewed), fixedparent (reviewed), bogusfix (bypassed), badev (bypassed);
            # goodev and histfix are exempt.
            self.assertEqual(report["review"]["promoted_lanes"], 4)
            self.assertEqual(report["review"]["promoted_without_finished_review"], 2)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                history.command(argparse.Namespace(days=7, lane=None, json=False), store)
            text = buf.getvalue()
            self.assertIn("p0 1, p1 1, p2 1, p3 0", text)

    def test_stats_excludes_backfill_overrides_from_health_gate_and_landed_counts(self) -> None:
        import argparse
        import contextlib
        import datetime
        import io
        import os
        from unittest import mock

        from lanefather import config, history, state

        base = datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=2)
        state_dir = self.tmp / "backfill-state"
        state_dir.mkdir()
        store = state.Store(config.DEFAULT, directory=state_dir)
        events_path = self.tmp / "backfill-events.jsonl"

        # 1. Legacy backfill lane (no category key; matches "Historical finished landed lane ...").
        (state_dir / "bf-legacy.json").write_text(json.dumps({
            "id": "bf-legacy",
            "common_dir": "/repo/.git",
            "status": "done",
            "outcome": "landed",
            "created": self._iso(base, 0),
            "landed": {"at": self._iso(base, 10), "merge": "11110001"},
            "promoted": {"at": self._iso(base, 20), "sha": "99990001"},
            "overrides": [{
                "at": self._iso(base, 10),
                "reason": "Historical finished landed lane already merged in origin/dev (abc1234)",
                "refusals": ["no finished review"],
            }],
        }), encoding="utf-8")

        # 2. Tagged backfill: lane (explicit category="backfill").
        (state_dir / "bf-tagged.json").write_text(json.dumps({
            "id": "bf-tagged",
            "common_dir": "/repo/.git",
            "status": "done",
            "outcome": "landed",
            "created": self._iso(base, 5),
            "landed": {"at": self._iso(base, 15), "merge": "11110002"},
            "promoted": {"at": self._iso(base, 25), "sha": "99990001"},
            "overrides": [{
                "at": self._iso(base, 15),
                "reason": "backfill: already shipped in origin/main",
                "category": "backfill",
                "refusals": ["no finished review"],
            }],
        }), encoding="utf-8")

        # 3. Ordinary landed lane with a real override (must be counted everywhere).
        (state_dir / "real-lane.json").write_text(json.dumps({
            "id": "real-lane",
            "common_dir": "/repo/.git",
            "status": "done",
            "outcome": "landed",
            "created": self._iso(base, 10),
            "landed": {"at": self._iso(base, 40), "merge": "11110003"},
            "promoted": {"at": self._iso(base, 50), "sha": "99990001"},
            "overrides": [{
                "at": self._iso(base, 40),
                "reason": "urgent hotfix",
                "refusals": ["no finished review"],
            }],
        }), encoding="utf-8")

        events_path.write_text("", encoding="utf-8")
        with (
            mock.patch.dict(os.environ, {"LANEFATHER_EVENTS": str(events_path)}),
            mock.patch("lanefather.slots.command", return_value=None),
        ):
            report = history.stats(store, days=7)
            self.assertEqual(report["outcomes"]["total"], 3)
            self.assertEqual(report["outcomes"]["landed"], 1)
            self.assertEqual(report["outcomes"]["backfilled"], 2)
            self.assertEqual(report["lane_flow"]["lanes"], 1)
            self.assertEqual(report["lane_flow"]["to_land"]["count"], 1)
            self.assertEqual(report["lane_flow"]["to_promote"]["count"], 1)
            self.assertEqual(report["specifier"]["lanes"], 1)
            self.assertEqual(report["overrides"]["total"], 1)
            self.assertEqual(report["overrides"]["lane"], 1)
            self.assertEqual(report["overrides"]["promote"], 0)
            self.assertEqual(report["overrides"]["backfill"], 2)
            self.assertEqual(report["overrides"]["reasons"], [{"reason": "urgent hotfix", "count": 1}])
            self.assertEqual(report["review"]["gate"], {"held": 1, "overridden": 1})
            self.assertEqual(report["review"]["promoted_lanes"], 1)
            self.assertEqual(report["review"]["promoted_without_finished_review"], 1)
            self.assertEqual(report["health"]["promoted_lanes"], 1)
            self.assertEqual(report["health"]["promoted_without_finished_review"], 1)
            self.assertEqual(report["health"]["backfilled_lanes"], 2)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                history.command(argparse.Namespace(days=7, lane=None, json=False), store)
            text = buf.getvalue()
            self.assertIn("backfill 2 (excluded)", text)
            self.assertIn("2 backfilled", text)

    def test_non_string_override_category_is_ignored_not_coerced(self) -> None:
        import datetime
        import os
        from unittest import mock

        from lanefather import config, history, state

        base = datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=1)
        state_dir = self.tmp / "badcat-state"
        state_dir.mkdir()
        store = state.Store(config.DEFAULT, directory=state_dir)
        events_path = self.tmp / "badcat-events.jsonl"
        events_path.write_text("", encoding="utf-8")

        (state_dir / "badcat.json").write_text(json.dumps({
            "id": "badcat",
            "common_dir": "/repo/.git",
            "status": "done",
            "outcome": "landed",
            "created": self._iso(base, 0),
            "landed": {"at": self._iso(base, 10), "merge": "22220001"},
            "overrides": [{
                "at": self._iso(base, 10),
                "reason": "ordinary reason",
                "category": 123,
                "refusals": ["no finished review"],
            }, {
                "at": self._iso(base, 11),
                "reason": "backfill: legacy with bool category",
                "category": True,
                "refusals": ["no finished review"],
            }],
        }), encoding="utf-8")

        with (
            mock.patch.dict(os.environ, {"LANEFATHER_EVENTS": str(events_path)}),
            mock.patch("lanefather.slots.command", return_value=None),
        ):
            report = history.stats(store, days=7)
            # First entry has non-string category=123 and ordinary reason -> NOT backfill (counted in total).
            # Second entry has non-string category=True -> ignored, falls back to reason prefix -> backfill!
            self.assertEqual(report["overrides"]["total"], 1)
            self.assertEqual(report["overrides"]["backfill"], 1)

    def test_backfilled_lanes_pre_cutoff_override_and_anchored_refusal_matching(self) -> None:
        import datetime
        import os
        from unittest import mock

        from lanefather import config, history, state

        now = datetime.datetime.now(datetime.UTC)
        old_base = now - datetime.timedelta(days=10)
        recent_base = now - datetime.timedelta(hours=2)
        state_dir = self.tmp / "bf-anchor-state"
        state_dir.mkdir()
        store = state.Store(config.DEFAULT, directory=state_dir)
        events_path = self.tmp / "bf-anchor-events.jsonl"

        # 1. Lane backfilled BEFORE the 7-day cutoff, promoted WITHIN the 7-day window.
        (state_dir / "bf-old.json").write_text(json.dumps({
            "id": "bf-old",
            "common_dir": "/repo/.git",
            "status": "done",
            "outcome": "landed",
            "created": self._iso(old_base, 0),
            "landed": {"at": self._iso(old_base, 10), "merge": "33330001"},
            "promoted": {"at": self._iso(recent_base, 10), "sha": "44440001"},
            "overrides": [{
                "at": self._iso(old_base, 10),
                "reason": "backfill: pre-cutoff historical lane",
                "category": "backfill",
                "refusals": ["no finished review"],
            }],
        }), encoding="utf-8")

        # 2. Ordinary lane in window whose ID ("dg-12") appears mid-sentence in another lane's refusal finding title.
        (state_dir / "dg-12.json").write_text(json.dumps({
            "id": "dg-12",
            "common_dir": "/repo/.git",
            "status": "done",
            "outcome": "landed",
            "created": self._iso(recent_base, 0),
            "landed": {"at": self._iso(recent_base, 15), "merge": "33330002"},
            "promoted": {"at": self._iso(recent_base, 20), "sha": "44440001"},
            "overrides": [],
        }), encoding="utf-8")

        # Commit-scope backfill event naming phantom lane "ghost-99" at prefix and mentioning "fix lane dg-12" in title.
        events_path.write_text(
            json.dumps({
                "time": self._iso(recent_base, 25),
                "kind": "override",
                "subject": {"type": "commit", "id": "44440001"},
                "details": {
                    "command": "promote",
                    "reason": "backfill: legacy promote",
                    "category": "backfill",
                    "refusals": [
                        "lane ghost-99 (dg-1): finding #1 P1: fix lane dg-12",
                    ],
                },
            }) + "\n",
            encoding="utf-8",
        )

        with (
            mock.patch.dict(os.environ, {"LANEFATHER_EVENTS": str(events_path)}),
            mock.patch("lanefather.slots.command", return_value=None),
        ):
            report = history.stats(store, days=7)
            # bf-old is tagged backfilled despite its pre-cutoff override; dg-12 is NOT falsely matched;
            # phantom ghost-99 is NOT counted in health.backfilled_lanes.
            self.assertEqual(report["outcomes"]["total"], 2)
            self.assertEqual(report["outcomes"]["landed"], 1)
            self.assertEqual(report["outcomes"]["backfilled"], 1)
            self.assertEqual(report["health"]["backfilled_lanes"], 1)
            self.assertEqual(report["lane_flow"]["lanes"], 1)
            # Windowed override count only sees the in-window promote backfill event, not the 10-day-old lane override.
            self.assertEqual(report["overrides"]["backfill"], 1)


if __name__ == "__main__":
    unittest.main()
