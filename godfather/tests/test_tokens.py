"""Tokenfather integration in Godfather (fathers#269): strict JSON boundary decoding, `(project, lane_id)` join,
discovery states (`absent` / `ok` / `stale` / `unsupported`), Settings `STATUS`, Overview `DETAILS`, `LANE DETAILS`,
`TOKENS LOG` / `FULL LOG`, `godfather --once`, `godfather events --source tokenfather`, and `What's new`."""
from __future__ import annotations

import datetime as dt
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any, cast
import unittest
from unittest import mock

import helpers  # noqa: F401  # pyright: ignore[reportUnusedImport] - src/ on sys.path
from helpers import ROOT, logged, rows_of

from godfather import app, events, news, overlay_text, settings_layout, settings_model, sources, state
from godfather.adapters import lanefather as _lanefather
from godfather.adapters import tokenfather as _tokenfather
from godfather.layout import Rect
from godfather.tui import Canvas
from godfather.views import details as _details
from godfather.views import events as _events_view
from godfather.views import overlays as _overlays
from godfather.views import pages as _pages

NOW = dt.datetime(2026, 12, 4, 10, 0, 0, tzinfo=dt.UTC)
HOST = "mbp"


def sample_snapshot(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "v": 1,
        "today": {
            "day": "2026-12-04",
            "requests": 42,
            "weighted_units": 128.5,
            "input_tokens": 12000,
            "output_tokens": 4500,
            "cache_read_pct": 78.2,
            "cache_misses": 3,
        },
        "lanes": [
            {
                "project": "fathers",
                "lane_id": "gf-tokenfather",
                "requests": 14,
                "weighted_units": 36.0,
                "output_tokens": 1800,
                "cache_misses": 2,
            },
            {
                "project": "other",
                "lane_id": "gf-tokenfather",
                "requests": 99,
                "weighted_units": 500.0,
                "output_tokens": 9000,
                "cache_misses": 5,
            },
            {
                "project": "",
                "lane_id": "orphan-lane",
                "requests": 5,
                "weighted_units": 10.0,
                "output_tokens": 500,
                "cache_misses": 0,
            },
        ],
    }
    base.update(overrides)
    return base


def tokenfather_caps(*, versions: list[Any] | None = None, events_ok: bool = True) -> dict[str, Any]:
    block: dict[str, Any] = {
        "v": 1,
        "tag": "tokn",
        "snapshot": {"argv": ["status", "--json"], "versions": [1] if versions is None else versions, "poll": 10},
    }
    if events_ok:
        block["events"] = {"path": "/fixture/tokenfather/events.jsonl", "versions": [1]}
    return {"v": 1, "tool": "tokenfather", "version": "0.1.0", "dashboard": block}


class AdapterDecodeTests(unittest.TestCase):
    def test_decode_valid_snapshot_and_capabilities(self) -> None:
        decoded = _tokenfather.decode(sample_snapshot())
        self.assertEqual(1, decoded["v"])
        self.assertEqual("2026-12-04", decoded["today"]["day"])
        self.assertEqual(42, decoded["today"]["requests"])
        self.assertEqual(3, len(decoded["lanes"]))
        self.assertIsNone(_tokenfather.unsupported(tokenfather_caps()))
        self.assertEqual((), _tokenfather.actions(tokenfather_caps()))
        self.assertFalse(_tokenfather.show_supported(tokenfather_caps()))

    def test_unsupported_rejects_bad_capabilities(self) -> None:
        self.assertIsNotNone(_tokenfather.unsupported({"v": True, "dashboard": {"v": 1}}))
        self.assertIsNotNone(_tokenfather.unsupported({"v": 1, "dashboard": {"v": 2}}))
        self.assertIsNotNone(_tokenfather.unsupported({"v": 1, "dashboard": {"v": 1}}))
        self.assertIsNotNone(_tokenfather.unsupported(tokenfather_caps(versions=[2])))
        self.assertIsNotNone(_tokenfather.unsupported(tokenfather_caps(versions=[True])))
        for bad_argv in ([], [True], [123], [""], ["status", ""], ["status", None]):
            with self.subTest(argv=bad_argv):
                caps = tokenfather_caps()
                caps["dashboard"]["snapshot"]["argv"] = bad_argv
                self.assertEqual("no status snapshot; update tokenfather", _tokenfather.unsupported(caps))

    def test_decode_rejects_invalid_shapes_and_booleans(self) -> None:
        bad_payloads: list[Any] = [
            None,
            [],
            "not-an-object",
            sample_snapshot(v=2),
            sample_snapshot(v=True),
            sample_snapshot(today="nope"),
            sample_snapshot(lanes={}),
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload), self.assertRaises(sources.SnapshotError):
                _tokenfather.decode(payload)

        # Bad today fields (empty day, bool/negative/non-whole ints, bool/negative/non-finite floats).
        bad_today_fields: list[tuple[str, Any]] = [
            ("day", ""),
            ("day", 123),
            ("requests", True),
            ("requests", -1),
            ("requests", 1.5),
            ("requests", "4"),
            ("input_tokens", False),
            ("output_tokens", -2),
            ("cache_misses", True),
            ("weighted_units", True),
            ("weighted_units", -0.1),
            ("weighted_units", math.nan),
            ("weighted_units", math.inf),
            ("cache_read_pct", False),
            ("cache_read_pct", -1.0),
            ("cache_read_pct", math.nan),
        ]
        for key, value in bad_today_fields:
            with self.subTest(today_key=key, value=value):
                snap = sample_snapshot()
                snap["today"][key] = value
                with self.assertRaises(sources.SnapshotError):
                    _tokenfather.decode(snap)

        # Bad lane fields.
        with self.assertRaises(sources.SnapshotError):
            _tokenfather.decode(sample_snapshot(lanes=["not-a-dict"]))
        bad_lane_fields: list[tuple[str, Any]] = [
            ("project", None),
            ("project", 123),
            ("lane_id", ""),
            ("lane_id", 42),
            ("requests", True),
            ("requests", -1),
            ("output_tokens", 1.2),
            ("cache_misses", False),
            ("weighted_units", True),
            ("weighted_units", -5.0),
            ("weighted_units", math.inf),
        ]
        for key, value in bad_lane_fields:
            with self.subTest(lane_key=key, value=value):
                snap = sample_snapshot()
                snap["lanes"][0][key] = value
                with self.assertRaises(sources.SnapshotError):
                    _tokenfather.decode(snap)


class JoinAndFormatTests(unittest.TestCase):
    def test_for_lane_joins_by_project_and_lane_id_or_unique_checkout_basename(self) -> None:
        decoded = _tokenfather.decode(sample_snapshot())
        matched = _tokenfather.for_lane({"id": "gf-tokenfather", "project": "fathers"}, decoded)
        self.assertIsNotNone(matched)
        assert matched is not None
        self.assertEqual(14, matched["requests"])

        # Same lane_id in another project does not bleed across projects.
        other = _tokenfather.for_lane({"id": "gf-tokenfather", "project": "unrelated"}, decoded)
        self.assertIsNone(other)

        # Empty project in snapshot never matches by bare lane_id.
        self.assertIsNone(_tokenfather.for_lane({"id": "orphan-lane", "project": "fathers"}, decoded))
        self.assertIsNone(_tokenfather.for_lane({"id": "orphan-lane", "project": ""}, decoded))

        # Unique checkout basename fallback works when display project name differs.
        fallback = _tokenfather.for_lane(
            {"id": "gf-tokenfather", "project": "Fathers Repo", "checkout": "/Users/maxwish/fathers/"},
            decoded,
        )
        self.assertIsNotNone(fallback)
        assert fallback is not None
        self.assertEqual(14, fallback["requests"])

        # Lane with error never matches.
        self.assertIsNone(
            _tokenfather.for_lane({"id": "gf-tokenfather", "project": "fathers", "error": "gone"}, decoded),
        )

    def test_lane_tokens_text_and_today_summary(self) -> None:
        decoded = _tokenfather.decode(sample_snapshot())
        row = decoded["lanes"][0]
        self.assertEqual("14 reqs · 36u · 2 cache misses", _tokenfather.lane_tokens_text(row))
        self.assertEqual(
            "1 reqs · 1.5u · 1 cache miss",
            _tokenfather.lane_tokens_text({**row, "requests": 1, "weighted_units": 1.5, "cache_misses": 1}),
        )
        self.assertEqual(
            "5 reqs · 10u",
            _tokenfather.lane_tokens_text({**row, "requests": 5, "weighted_units": 10.0, "cache_misses": 0}),
        )
        self.assertEqual("today 42 reqs · 128.5u · cache 78.2%", _tokenfather.today_summary(decoded))
        zero_today = sample_snapshot()
        zero_today["today"]["requests"] = 0
        self.assertIsNone(_tokenfather.today_summary(_tokenfather.decode(zero_today)))
        self.assertIsNone(_tokenfather.today_summary(None))


class DiscoveryAndSettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="godfather-tokens-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _write_replies(self, replies: dict[str, Any]) -> None:
        folder = self.root / "tokenfather"
        folder.mkdir(exist_ok=True)
        (folder / "replies.json").write_text(json.dumps(replies), encoding="utf-8")

    def test_discovery_states_absent_ok_stale_unsupported(self) -> None:
        runner = sources.FixtureRunner(self.root)
        # absent
        client = sources.ToolClient("tokenfather", _tokenfather, runner=runner)
        self.assertEqual("absent", client.refresh().state)

        # unsupported
        self._write_replies({"capabilities --json": {"code": 0, "json": tokenfather_caps(versions=[2])}})
        client = sources.ToolClient("tokenfather", _tokenfather, runner=runner)
        unsup = client.refresh()
        self.assertEqual("unsupported", unsup.state)
        self.assertIn("needs a newer godfather", unsup.problem or "")

        # ok -> stale (retaining last good snapshot)
        self._write_replies({
            "capabilities --json": {"code": 0, "json": tokenfather_caps()},
            "status --json": {"code": 0, "json": sample_snapshot()},
        })
        client = sources.ToolClient("tokenfather", _tokenfather, runner=runner)
        ok_state = client.refresh()
        self.assertEqual("ok", ok_state.state)
        self.assertEqual("tokn", ok_state.tag)
        self.assertEqual(10.0, ok_state.poll_interval)
        self.assertIsNotNone(ok_state.snapshot)

        # Now status fails -> stale, last good snapshot preserved
        self._write_replies({
            "capabilities --json": {"code": 0, "json": tokenfather_caps()},
            "status --json": {"code": 1, "stderr": "rollup unreadable"},
        })
        stale_state = client.refresh()
        self.assertEqual("stale", stale_state.state)
        self.assertIn("rollup unreadable", stale_state.problem or "")
        self.assertIsNotNone(stale_state.snapshot)

    def test_settings_status_shows_tokenfather_without_empty_section(self) -> None:
        panel = settings_model.opened([], settings_model.Context(), 0.0)
        # Absent: hidden
        absent_ctx = settings_model.Context(tools={"tokenfather": state.Tool("tokenfather", "absent")})
        absent_lines = settings_layout.lines(panel, absent_ctx, 60)
        self.assertFalse(any(line.kind == "status" and line.parts[0][1] == "tokenfather" for line in absent_lines))

        # ok, stale, unsupported: one non-selectable status line under GODFATHER, no TOKENFATHER section
        for st, problem, expected_text, expected_style in (
            ("ok", None, "ok", "ok"),
            ("stale", "timeout", "stale · timeout", "warn"),
            (
                "unsupported",
                "tokenfather 0.0.1: no dashboard contract",
                "tokenfather 0.0.1: no dashboard contract",
                "bad",
            ),
        ):
            with self.subTest(state=st):
                ctx = settings_model.Context(tools={"tokenfather": state.Tool("tokenfather", st, problem)})
                rendered = settings_layout.lines(panel, ctx, 60)
                titles = [line.parts[0][1] for line in rendered if line.kind == "title"]
                self.assertEqual(["GODFATHER"], titles)
                status = [line for line in rendered if line.kind == "status" and line.parts[0][1] == "tokenfather"]
                self.assertEqual(1, len(status))
                self.assertIsNone(status[0].focus)
                self.assertEqual((expected_text, expected_style), (status[0].parts[1][1], status[0].parts[1][2]))

        # Screen.settings_sections() skips tokenfather
        self._write_replies({"capabilities --json": {"code": 0, "json": tokenfather_caps()}})
        with app.Screen(runner=sources.FixtureRunner(self.root)) as screen:
            sections = screen.settings_sections()
            self.assertEqual([], [sec.tool for sec in sections])


class ViewsAndEventsTests(unittest.TestCase):
    def test_overview_details_and_lane_details_render_tokens_row(self) -> None:
        tokens = _tokenfather.decode(sample_snapshot())
        lane: dict[str, Any] = {
            "id": "gf-tokenfather",
            "key": ("/state/fathers", "gf-tokenfather"),
            "project": "Fathers Display",
            "state_dir": "/state/fathers",
            "repository": None,
            "checkout": "/Users/maxwish/fathers",
            "status": "active",
            "ticket": {"number": "269", "url": None},
            "branch": "lane/gf-tokenfather",
            "base": "integrate/2026-12-04",
            "worktree": "/Users/maxwish/fathers/.claude/worktrees/lane-gf-tokenfather",
            "claims": ["godfather/**"],
            "after": [],
            "created": NOW,
            "receipt": {"status": "green", "tree_match": True, "path": None},
            "post_merge": None,
            "review": {"status": "not started", "open": 0, "findings": 0},
            "logs": {},
            "outcome": None,
        }
        # Overview DETAILS via lanefather.as_summary() preserves checkout for fallback join.
        summary = _lanefather.as_summary(lane)
        self.assertEqual("/Users/maxwish/fathers", summary["checkout"])
        ov_facts = _details.lane_facts({"lane": "gf-tokenfather"}, summary, 50, tokens)
        ov_tokens = [parts for name, parts in ov_facts if name == "tokens"]
        self.assertEqual([[("14 reqs · 36u · 2 cache misses", "text")]], ov_tokens)

        # Page 2 LANE DETAILS
        page_facts = _pages.lane_facts(cast(Any, lane), None, [], tokens)
        page_tokens = [parts for name, parts, _ in page_facts if name == "tokens"]
        self.assertEqual([[("14 reqs · 36u · 2 cache misses", "text")]], page_tokens)

        # Zero requests hides the row
        zero_snap = sample_snapshot()
        zero_snap["lanes"][0]["requests"] = 0
        zero_tokens = _tokenfather.decode(zero_snap)
        self.assertEqual(
            [],
            [parts for name, parts in _details.lane_facts({"lane": "gf-tokenfather"}, summary, 50, zero_tokens)
             if name == "tokens"],
        )
        self.assertEqual(
            [],
            [parts for name, parts, _ in _pages.lane_facts(cast(Any, lane), None, [], zero_tokens)
             if name == "tokens"],
        )

    def test_tokenfather_event_formatting_and_tokens_log_border(self) -> None:
        collected = events.tokenfather_shown(
            "usage.collected",
            {
                "message": "prose never parsed",
                "requests": 12,
                "files_updated": 2,
                "by_provider": {"codex": 5, "claude-code": 7},
            },
        )
        assert collected is not None
        self.assertEqual("collected", collected.event)
        self.assertEqual(("12 reqs · 2 files · claude-code, codex", "dim"), collected.detail[0])

        daily = events.tokenfather_shown(
            "usage.daily",
            {
                "message": "prose never parsed",
                "requests": 42,
                "weighted_units": 128.5,
                "cache_read_pct": 78.2,
                "cache_misses": 1,
            },
        )
        assert daily is not None
        self.assertEqual("daily", daily.event)
        self.assertEqual(("42 reqs · 128.5u · cache 78.2% · 1 cache miss", "dim"), daily.detail[0])

        raw = [
            logged("usage.collected", NOW, source="tokenfather", ident="2026-12-04",
                   requests=12, files_updated=2, by_provider={"claude-code": 12}, message="ignored"),
            logged("usage.daily", NOW, source="tokenfather", ident="2026-12-04",
                   requests=42, weighted_units=128.5, cache_read_pct=78.2, cache_misses=3, message="ignored"),
        ]
        tags = {"slotfather": "slot", "tokenfather": "tokn"}
        model = {
            "events": rows_of(raw, tags),
            "sources": [("slotfather", "slot"), ("tokenfather", "tokn")],
        }
        tokens = _tokenfather.decode(sample_snapshot())
        canvas = Canvas(120, 10)
        _events_view.draw_events(canvas, Rect(0, 0, 10, 120), model, NOW, events.Filter("tokenfather"), tokens=tokens)
        rendered = canvas.render(False).splitlines()
        self.assertIn("❮ TOKENS LOG ❯", rendered[0])
        self.assertIn("today 42 reqs · 128.5u · cache 78.2%", rendered[0])
        body = "\n".join(rendered[2:-1])
        self.assertIn("collected", body)
        self.assertIn("daily", body)

        # FULL LOG shows `tokn` rows in `source-token` style
        full_canvas = Canvas(120, 10)
        _events_view.draw_events(full_canvas, Rect(0, 0, 10, 120), model, NOW, events.Filter("all"), tokens=tokens)
        full_lines = full_canvas.render(False).splitlines()
        self.assertIn("❮ FULL LOG ❯", full_lines[0])
        row_idx = next(i for i, line in enumerate(full_lines) if "tokn collected" in line)
        self.assertEqual("source-token", full_canvas.cells[row_idx][full_lines[row_idx].index("tokn collected")][1])

        # Narrow TOKENS LOG keeps active text filter visible ahead of today_summary
        narrow = Canvas(57, 10)
        _events_view.draw_events(narrow, Rect(0, 0, 10, 57), model, NOW, events.Filter("tokenfather", "zzz"),
                                 tokens=tokens)
        narrow_top = narrow.render(False).splitlines()[0]
        self.assertIn('"zzz"', narrow_top)

    def test_whats_new_merges_tokenfather_and_omits_when_absent(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="godfather-tokn-news-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        runner = sources.FixtureRunner(root)
        # Absent: omitted from overlay filters
        absent_news = news.load("# GF\n\n## 0.1.0 - 2026-11-12\n\n### Added\n\n- hi.\n", stale=False, runner=runner)
        self.assertNotIn("tokenfather", overlay_text.filters(absent_news))

        # Present with entries: merged and shown in filters
        (root / "tokenfather").mkdir()
        (root / "tokenfather" / "replies.json").write_text(json.dumps({
            "changelog --json": {
                "code": 0,
                "json": {
                    "v": 1,
                    "tool": "tokenfather",
                    "version": "0.1.0",
                    "source": "/x/tokenfather/CHANGELOG.md",
                    "entries": [
                        {"version": "0.1.0", "date": "2026-12-04", "section": "Added", "text": "status --json."}
                    ],
                },
            },
        }), encoding="utf-8")
        present_news = news.load("# GF\n\n## 0.1.0 - 2026-11-12\n\n### Added\n\n- hi.\n", stale=False, runner=runner)
        self.assertIn("tokenfather", overlay_text.filters(present_news))
        self.assertTrue(
            any(item.tool == "tokenfather" and item.text == "status --json." for item in present_news.items),
        )

    def test_whats_new_five_tools_shows_filter_bar_and_hit_targets(self) -> None:
        found = news.News(
            tuple(news.Installed(tool, "0.1.0", "ok") for tool in news.TOOLS),
            tuple(news.Item(tool, "0.1.0", "2026-12-04", "Added", f"{tool} entry.") for tool in news.TOOLS),
        )
        wide = Canvas(156, 43)
        _overlays.draw_changelog(wide, 0, 0, found, {})
        wide_view = wide.help_view
        self.assertIsInstance(wide_view, overlay_text.OverlayView)
        assert isinstance(wide_view, overlay_text.OverlayView)
        top_border = wide.render(False).splitlines()[wide_view.y]
        self.assertIn("Tokenfather", top_border)
        self.assertEqual(6, len(wide.filter_hits))

        # Narrow terminal falls back to compact labels while preserving all 6 clickable filter tabs
        narrow = Canvas(80, 24)
        _overlays.draw_changelog(narrow, 0, 0, found, {})
        narrow_view = narrow.help_view
        self.assertIsInstance(narrow_view, overlay_text.OverlayView)
        assert isinstance(narrow_view, overlay_text.OverlayView)
        narrow_border = narrow.render(False).splitlines()[narrow_view.y]
        self.assertIn("Token", narrow_border)
        self.assertEqual(6, len(narrow.filter_hits))


class EndToEndFixtureTests(unittest.TestCase):
    def test_once_and_events_cli_with_tokenfather_fixture(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="godfather-tokn-e2e-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "lanes"
        shutil.copytree(ROOT / "tests" / "fixtures" / "lanes", root)
        # Read a real lane from the lanes fixture so our tokenfather snapshot joins it cleanly.
        lf_replies = json.loads((root / "lanefather" / "replies.json").read_text(encoding="utf-8"))
        project = lf_replies["status --json"]["json"]["projects"][0]
        lane_id = project["lanes"][0]["id"]
        proj_name = project["project"]
        snap = sample_snapshot(lanes=[{
            "project": proj_name,
            "lane_id": lane_id,
            "requests": 21,
            "weighted_units": 64.5,
            "output_tokens": 3100,
            "cache_misses": 1,
        }])
        tf_dir = root / "tokenfather"
        tf_dir.mkdir()
        (tf_dir / "replies.json").write_text(json.dumps({
            "capabilities --json": {"code": 0, "json": tokenfather_caps()},
            "status --json": {"code": 0, "json": snap},
        }), encoding="utf-8")
        host = json.loads((root / "host.json").read_text(encoding="utf-8"))["host"]
        (tf_dir / "events.jsonl").write_text(
            json.dumps({
                "v": 1,
                "time": "2026-11-04T09:59:38.000Z",
                "host": host,
                "source": "tokenfather",
                "kind": "usage.collected",
                "subject": {"type": "rollup", "id": "2026-11-04"},
                "actor": {"type": "tool", "name": "tokenfather"},
                "details": {"requests": 21, "files_updated": 3, "by_provider": {"claude-code": 21}},
            }) + "\n",
            encoding="utf-8",
        )
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GODFATHER_", "NO_COLOR"))}
        env.update(
            GODFATHER_FIXTURES=str(root),
            PYTHONPATH=f"{ROOT / 'src'}{os.pathsep}{ROOT.parent / 'common'}",
            TZ="UTC",
        )

        # Screen.load() follows tokenfather events and exposes TOKENS LOG / FULL LOG tokn rows
        with mock.patch.dict(os.environ, {"GODFATHER_FIXTURES": str(root)}), app.Screen() as screen:
            model, err = screen.load()
            self.assertIsNone(err)
            assert model is not None
            self.assertIn(("tokenfather", "tokn"), model.get("sources") or [])
            self.assertIn("tokenfather", events.views(model))
            self.assertTrue(any(row["source"] == "tokenfather" for row in model.get("events") or []))

        # godfather --once --page lanes shows the `tokens` row in LANE DETAILS
        lanes_out = subprocess.run(
            [sys.executable, "-m", "godfather", "--once", "--page", "lanes", "--width", "156", "--height", "43"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(0, lanes_out.returncode, lanes_out.stderr)
        self.assertIn("21 reqs · 64.5u · 1 cache miss", lanes_out.stdout)

        # godfather --once (overview) succeeds cleanly with tokenfather present
        ov_out = subprocess.run(
            [sys.executable, "-m", "godfather", "--once", "--width", "156", "--height", "43"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(0, ov_out.returncode, ov_out.stderr)

        # godfather events --source tokenfather prints the formatted tokn line
        ev_out = subprocess.run(
            [sys.executable, "-m", "godfather", "events", "--source", "tokenfather"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(0, ev_out.returncode, ev_out.stderr)
        self.assertIn("tokn  usage.collected", ev_out.stdout)
        self.assertIn("21 reqs · 3 files · claude-code", ev_out.stdout)


if __name__ == "__main__":
    unittest.main()
