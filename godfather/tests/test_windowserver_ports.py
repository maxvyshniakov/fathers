"""macOS WindowServer Mach port gauge in MACHINE: read-only sampling via pgrep/top, async 180 s sampling,
normal/warn/critical thresholds against XNU's 0x4aaaa (305,834) limit, and rendering across layouts."""
from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any, cast
import unittest
from unittest import mock

import helpers  # noqa: F401  # pyright: ignore[reportUnusedImport] - src/ on sys.path

from godfather import app, layout, sources
from godfather.layout import Rect
from godfather.model import Dashboard
from godfather.tui import Canvas
from godfather.views import common as views_common
from godfather.views import machine

NOW = datetime.datetime(2026, 12, 15, 12, 0, tzinfo=datetime.UTC)
TOP_SAMPLE = """\
Processes: 675 total, 16 running, 659 sleeping, 6007 threads
2026/12/15 15:28:04
Load Avg: 5.10, 4.41, 4.20
CPU usage: 15.68% user, 4.28% sys, 80.04% idle

PID    #PORTS
27644  8921
"""


def model(**extra: Any) -> Dashboard:
    found: dict[str, Any] = dict(
        slots=8, cores=12, averages=(4.2, 4.0, 3.8), admission=4, advice={"unleased_load": 0.4, "jobs": 1},
        memory_block=None, used=2, free=6, holders=[], waiters=[], draining=0,
        memory={"level": 1, "used": 512, "total": 1024, "swap_total": 1024, "swap_free": 800, "low": False,
                "swap_low": False},
        history=[(NOW - datetime.timedelta(minutes=5), NOW, 2)],
    )
    found.update(extra)
    return cast(Dashboard, found)


def render_canvas(found: Dashboard, width: int = 62, height: int = 7, ascii_only: bool = False) -> Canvas:
    canvas = Canvas(width, height, marks=views_common.marks_for(ascii_only))
    machine.draw_machine(canvas, Rect(0, 0, height, width), found)
    return canvas


def row_styles(canvas: Canvas, row: int, needle: str) -> list[str]:
    cells = canvas.cells[row]
    for col in range(len(cells) - len(needle) + 1):
        if all(str(cells[col + offset][0]) == ch for offset, ch in enumerate(needle)):
            return [str(cells[col + offset][1]) for offset in range(len(needle))]
    raise AssertionError(f"{needle!r} not found in row {row}")


class ParsingTests(unittest.TestCase):
    def test_parse_windowserver_pid(self) -> None:
        self.assertEqual(27644, sources.parse_windowserver_pid("27644\n"))
        self.assertEqual(412, sources.parse_windowserver_pid("\n  412 \n 999\n"))
        self.assertIsNone(sources.parse_windowserver_pid(""))
        self.assertIsNone(sources.parse_windowserver_pid("0\n"))
        self.assertIsNone(sources.parse_windowserver_pid("not-a-pid\n"))

    def test_parse_windowserver_ports(self) -> None:
        self.assertEqual(8921, sources.parse_windowserver_ports(TOP_SAMPLE, 27644))
        self.assertEqual(125432, sources.parse_windowserver_ports("PID #PORTS\n27644 125432+\n", 27644))
        self.assertEqual(210000, sources.parse_windowserver_ports("PID #PORTS\n27644 210000-\n", 27644))
        self.assertIsNone(sources.parse_windowserver_ports(TOP_SAMPLE, 99999))
        self.assertIsNone(sources.parse_windowserver_ports("PID #PORTS\n27644 N/A\n", 27644))
        self.assertIsNone(sources.parse_windowserver_ports("", 27644))


class CollectorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="godfather-ws-ports-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def test_non_darwin_returns_none_without_running_subprocesses(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.object(sources.sys, "platform", "linux"), \
                mock.patch.object(sources.subprocess, "run") as run:
            os.environ.pop("GODFATHER_FIXTURES", None)
            self.assertIsNone(sources.windowserver_ports())
            run.assert_not_called()

    def test_darwin_reads_pgrep_and_top(self) -> None:
        replies = [
            subprocess.CompletedProcess([], 0, "27644\n", ""),
            subprocess.CompletedProcess([], 0, TOP_SAMPLE, ""),
        ]
        with mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.object(sources.sys, "platform", "darwin"), \
                mock.patch.object(sources.subprocess, "run", side_effect=replies) as run:
            os.environ.pop("GODFATHER_FIXTURES", None)
            self.assertEqual(8921, sources.windowserver_ports())
        self.assertEqual(2, run.call_count)
        self.assertEqual(["pgrep", "-x", "WindowServer"], run.call_args_list[0].args[0])
        self.assertEqual(["top", "-l", "1", "-pid", "27644", "-stats", "pid,ports"], run.call_args_list[1].args[0])

    def test_darwin_errors_and_timeouts_fall_back_to_none(self) -> None:
        cases: list[tuple[str, Any]] = [
            ("pgrep OSError", OSError("no pgrep")),
            ("pgrep timeout", subprocess.TimeoutExpired("pgrep", 2.0)),
            ("pgrep nonzero", [subprocess.CompletedProcess([], 1, "", "")]),
            ("pgrep empty", [subprocess.CompletedProcess([], 0, "", "")]),
            ("top OSError", [subprocess.CompletedProcess([], 0, "27644\n", ""), OSError("no top")]),
            ("top timeout", [subprocess.CompletedProcess([], 0, "27644\n", ""),
                             subprocess.TimeoutExpired("top", 2.0)]),
            ("top nonzero", [subprocess.CompletedProcess([], 0, "27644\n", ""),
                             subprocess.CompletedProcess([], 1, "", "err")]),
            ("top unparseable", [subprocess.CompletedProcess([], 0, "27644\n", ""),
                                 subprocess.CompletedProcess([], 0, "PID #PORTS\n", "")]),
        ]
        for name, effect in cases:
            with self.subTest(name), \
                    mock.patch.dict(os.environ, {}, clear=False), \
                    mock.patch.object(sources.sys, "platform", "darwin"), \
                    mock.patch.object(sources.subprocess, "run", side_effect=effect):
                os.environ.pop("GODFATHER_FIXTURES", None)
                self.assertIsNone(sources.windowserver_ports())

    def test_fixture_mode_reads_host_json_and_defaults_to_none(self) -> None:
        with mock.patch.dict(os.environ, {"GODFATHER_FIXTURES": str(self.root)}):
            self.assertIsNone(sources.windowserver_ports(), "no host.json")
            (self.root / "host.json").write_text(json.dumps({"host": "mbp"}))
            self.assertIsNone(sources.windowserver_ports(), "missing key")
            (self.root / "host.json").write_text(json.dumps({"windowserver_ports": 145_000}))
            self.assertEqual(145_000, sources.windowserver_ports())
            for bad in (True, -1, "100", None):
                (self.root / "host.json").write_text(json.dumps({"windowserver_ports": bad}))
                self.assertIsNone(sources.windowserver_ports(), f"reject {bad!r}")


class ThresholdTests(unittest.TestCase):
    def test_limit_and_severity_thresholds(self) -> None:
        self.assertEqual(0x4AAAA, machine.WINDOWSERVER_PORT_LIMIT)
        self.assertEqual(305_834, machine.WINDOWSERVER_PORT_LIMIT)
        for ports, expected in (
            (0, "ok"),
            (8_921, "ok"),
            (99_999, "ok"),
            (100_000, "warn"),
            (150_000, "warn"),
            (199_999, "warn"),
            (200_000, "critical"),
            (305_834, "critical"),
            (400_000, "critical"),
        ):
            with self.subTest(ports=ports):
                self.assertEqual(expected, machine.windowserver_port_level(ports))

    def test_ports_text_formatting(self) -> None:
        self.assertEqual("0", machine.ports_text(0))
        self.assertEqual("950", machine.ports_text(950))
        self.assertEqual("8.9k", machine.ports_text(8_921))
        self.assertEqual("42k", machine.ports_text(42_100))
        self.assertEqual("125k", machine.ports_text(125_000))
        self.assertEqual("306k", machine.ports_text(machine.WINDOWSERVER_PORT_LIMIT))


class CachingTests(unittest.TestCase):
    def screen(self, *, runner: sources.Runner | None = None) -> app.Screen:
        found = app.Screen(runner=runner)
        self.addCleanup(found.close)
        return found

    def _wait_idle(self, screen: app.Screen, timeout: float = 2.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with screen.lock:
                if not screen.ws_ports_inflight:
                    return
            time.sleep(0.01)
        self.fail("WindowServer background probe did not finish")

    def test_screen_throttles_sampling_to_windowserver_every(self) -> None:
        screen = self.screen()
        clock = [100.0]
        with mock.patch.object(sources, "windowserver_ports", side_effect=[9_000, 120_000]) as probe, \
                mock.patch.object(app.time, "monotonic", side_effect=lambda: clock[0]):
            self.assertIsNone(screen.windowserver_ports(), "first live call kicks off async probe without blocking")
            self._wait_idle(screen)
            self.assertEqual(9_000, screen.windowserver_ports())
            self.assertEqual(1, probe.call_count)
            clock[0] += 60.0
            self.assertEqual(9_000, screen.windowserver_ports())
            self.assertEqual(1, probe.call_count, "cached within WINDOWSERVER_EVERY")
            clock[0] += app.WINDOWSERVER_EVERY - 60.0
            self.assertEqual(9_000, screen.windowserver_ports(), "returns last good value while refreshing async")
            self._wait_idle(screen)
            self.assertEqual(120_000, screen.windowserver_ports())
            self.assertEqual(2, probe.call_count, "refreshed after WINDOWSERVER_EVERY")

    def test_failure_after_success_keeps_value_until_max_misses(self) -> None:
        screen = self.screen()
        clock = [100.0]
        samples = [145_000, None, None, None]
        with mock.patch.object(sources, "windowserver_ports", side_effect=samples) as probe, \
                mock.patch.object(app.time, "monotonic", side_effect=lambda: clock[0]):
            screen.windowserver_ports()
            self._wait_idle(screen)
            self.assertEqual(145_000, screen.windowserver_ports())
            for miss in range(1, app.WINDOWSERVER_MAX_MISSES):
                clock[0] += app.WINDOWSERVER_EVERY
                self.assertEqual(145_000, screen.windowserver_ports())
                self._wait_idle(screen)
                self.assertEqual(145_000, screen.windowserver_ports(), f"kept after miss {miss}")
            clock[0] += app.WINDOWSERVER_EVERY
            screen.windowserver_ports()
            self._wait_idle(screen)
            self.assertIsNone(screen.windowserver_ports(), "cleared after WINDOWSERVER_MAX_MISSES consecutive misses")
            self.assertEqual(1 + app.WINDOWSERVER_MAX_MISSES, probe.call_count)

    def test_slow_probe_does_not_delay_screen(self) -> None:
        screen = self.screen()
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def slow_probe() -> int:
            started.set()
            release.wait(timeout=30.0)
            finished.set()
            return 88_000

        with mock.patch.object(sources, "windowserver_ports", side_effect=slow_probe):
            first = screen.windowserver_ports()
            self.assertIsNone(first)
            self.assertFalse(finished.is_set(), "returned before the blocked background probe finished")
            self.assertTrue(started.wait(timeout=5.0), "background thread started")
            # Second call while probe is still running returns immediately without spawning another thread
            self.assertIsNone(screen.windowserver_ports())
            self.assertFalse(finished.is_set())
            release.set()
            self._wait_idle(screen)
            self.assertEqual(88_000, screen.windowserver_ports())

    def test_screen_caches_none_and_skips_when_closed(self) -> None:
        screen = self.screen()
        clock = [50.0]
        with mock.patch.object(sources, "windowserver_ports", return_value=None) as probe, \
                mock.patch.object(app.time, "monotonic", side_effect=lambda: clock[0]):
            self.assertIsNone(screen.windowserver_ports())
            self._wait_idle(screen)
            clock[0] += 5.0
            self.assertIsNone(screen.windowserver_ports())
            self.assertEqual(1, probe.call_count, "None result is also throttled")
            screen.close()
            clock[0] += app.WINDOWSERVER_EVERY + 1.0
            self.assertIsNone(screen.windowserver_ports())
            self.assertEqual(1, probe.call_count, "closed screen does not sample")


class DrawTests(unittest.TestCase):
    def test_absent_or_none_leaves_machine_unchanged(self) -> None:
        base = "\n".join(render_canvas(model()).lines(False))
        with_none = "\n".join(render_canvas(model(windowserver_ports=None)).lines(False))
        self.assertEqual(base, with_none)
        self.assertNotIn(" ws ", base)
        self.assertNotIn("WindowServer", base)
        self.assertEqual(3, len(machine.machine_resources(model())))

    def test_ok_level_draws_fourth_row_without_warning_border(self) -> None:
        canvas = render_canvas(model(windowserver_ports=8_921), width=62, height=7)
        lines = canvas.lines(False)
        text = "\n".join(lines)
        self.assertIn("🆗 ws", text)
        self.assertIn("8.9k/306k", text)
        self.assertIn("slots held", text)
        self.assertIn("now", text)
        self.assertNotIn("WindowServer", text)
        ws_row = next(i for i, line in enumerate(lines) if "8.9k/306k" in line)
        self.assertEqual(["text"] * len("8.9k/306k"), row_styles(canvas, ws_row, "8.9k/306k"))

    def test_warn_level_uses_warn_styling_and_border_notice(self) -> None:
        canvas = render_canvas(model(windowserver_ports=125_000), width=62, height=7)
        lines = canvas.lines(False)
        text = "\n".join(lines)
        self.assertIn("⚠️ ws", text)
        self.assertIn("125k/306k", text)
        self.assertIn("WindowServer ports high", lines[-1])
        ws_row = next(i for i, line in enumerate(lines) if "125k/306k" in line)
        self.assertEqual(["warn"] * len("125k/306k"), row_styles(canvas, ws_row, "125k/306k"))
        self.assertEqual(["warn"] * len("WindowServer ports high"),
                         row_styles(canvas, len(lines) - 1, "WindowServer ports high"))

    def test_critical_level_uses_bad_styling_and_relogin_notice(self) -> None:
        canvas = render_canvas(model(windowserver_ports=210_000), width=62, height=7)
        lines = canvas.lines(False)
        text = "\n".join(lines)
        self.assertIn("🔥 ws", text)
        self.assertIn("210k/306k", text)
        self.assertIn("WindowServer ports critical · relogin recommended", lines[-1])
        ws_row = next(i for i, line in enumerate(lines) if "210k/306k" in line)
        self.assertEqual(["bad"] * len("210k/306k"), row_styles(canvas, ws_row, "210k/306k"))
        notice = "WindowServer ports critical · relogin recommended"
        self.assertEqual(["bad"] * len(notice), row_styles(canvas, len(lines) - 1, notice))

    def test_stacked_and_compact_layouts_with_ws_ports(self) -> None:
        stacked = render_canvas(model(windowserver_ports=220_000), width=50, height=11)
        stacked_lines = stacked.lines(False)
        self.assertIn("220k/306k", "\n".join(stacked_lines))
        self.assertIn("slots held", stacked_lines[-1])
        self.assertIn("relogin", stacked_lines[-1])
        compact = render_canvas(model(windowserver_ports=220_000), width=60, height=3)
        compact_text = "\n".join(compact.lines(False))
        self.assertIn("ws", compact_text)
        self.assertIn("220k", compact_text)
        self.assertIn("relogin", compact.lines(False)[-1])
        # Narrow compact: critical ws is placed first so its count is never clipped to "ws 2…";
        # normal ws is omitted cleanly instead of mid-number truncation.
        narrow_crit = "\n".join(render_canvas(model(windowserver_ports=220_000), width=40, height=3).lines(False))
        self.assertIn("ws 220k", narrow_crit)
        narrow_ok = "\n".join(render_canvas(model(windowserver_ports=8_921), width=40, height=3).lines(False))
        self.assertNotIn("ws ", narrow_ok)

    def test_layout_machine_keeps_side_by_side_for_four_rows_at_62x7(self) -> None:
        inside = layout.machine(Rect(0, 0, 7, 62), values=9, rows=4)
        self.assertTrue(inside.side)
        self.assertEqual(Rect(2, 3, 4, 30), inside.rows)
        self.assertEqual(Rect(2, 35, 3, 24), inside.chart)

    def test_ascii_mode_renders_plain_marks(self) -> None:
        ok_text = "\n".join(render_canvas(model(windowserver_ports=5_000), ascii_only=True).lines(False, True))
        warn_text = "\n".join(render_canvas(model(windowserver_ports=120_000), ascii_only=True).lines(False, True))
        crit_text = "\n".join(render_canvas(model(windowserver_ports=220_000), ascii_only=True).lines(False, True))
        self.assertIn("+  ws", ok_text)
        self.assertIn("!  ws", warn_text)
        self.assertIn("!  ws", crit_text)


if __name__ == "__main__":
    unittest.main()
