"""The live view (#15 batch): details load in the background, panels take keyboard focus and scroll, EVENTS stays
put while scrolled, the footer's what's new opens it."""
from __future__ import annotations

from collections.abc import Callable
import dataclasses
import datetime
import os
import re
import select
import threading
from typing import Any, Protocol, cast
import unittest

from helpers import ROOT, drawn_state
import view as _view

from godfather import theme
from godfather.layout import Rect


def judged(memory: dict[str, Any]) -> dict[str, Any]:
    """Memory facts with Slotfather's judgement of them, as its snapshot carries it (docs/contracts/slotfather.md):
    low above pressure level 1, swap low under 512 MB free."""
    level, free = memory.get("level"), memory.get("swap_free")
    return dict(memory, low=None if level is None else level > 1,
                swap_low=bool(memory.get("swap_total")) and free is not None and free < 512)



DARK = {"SLOTFATHER_TERMINAL_BG": "#282c34", "SLOTFATHER_TERMINAL_FG": "#ffffff"}
PLAIN = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")


class Receive(Protocol):
    def __call__(self, check: Callable[[str], object], seconds: float = 8, what: str = "") -> str: ...


def tool() -> Any:
    found: Any = _view.fresh()
    found.set_theme(theme.resolve("auto", environ=DARK))
    return found


def event(n: int) -> dict[str, Any]:
    when = datetime.datetime(2026, 11, 11, 12, tzinfo=datetime.UTC) + datetime.timedelta(seconds=n)
    return {"when": when, "verb": "granted", "count": 1, "label": f"job{n}", "pid": 1000 + n, "delta": 1}


def frames_of(view: Any, canvas: Any) -> None:
    """QUEUE and DETAILS side by side over EVENTS, each in a shared Panel frame."""
    view.Panel(canvas, Rect(0, 0, 10, 40), "requests").frame("QUEUE")
    view.Panel(canvas, Rect(0, 40, 10, 40), "details").frame("DETAILS")
    view.Panel(canvas, Rect(10, 0, 10, 80), "events").frame("EVENTS")


def tabs(canvas: Any, key: str = "\t", presses: int = 3) -> list[str]:
    """The focus from QUEUE after each Tab (or Shift-Tab) through the reducer, over the frame `canvas` drew."""
    view = _view.current()
    state = drawn_state(canvas)
    order = [state.ui.focus]
    for _ in range(presses):
        state, _ = view.reduce(state, view.Key(key), 0.0)
        order.append(state.ui.focus)
    return order


class LoaderTests(unittest.TestCase):
    def test_the_newest_request_supersedes_one_that_waits(self) -> None:
        read, write = os.pipe()
        self.addCleanup(os.close, read)
        self.addCleanup(os.close, write)
        started, gate, seen = threading.Event(), threading.Event(), cast(list[str], [])

        def work(argument: str) -> str:
            seen.append(argument)
            if argument == "a":
                started.set()
                gate.wait(5)
            return argument.upper()

        tool_ = tool()
        loader = tool_.Loader(work, write)
        loader.request("a", "a")
        self.assertTrue(started.wait(5), "worker picked up a")
        loader.request("b", "b")  # waits behind a
        loader.request("c", "c")  # replaces b: quick moves load only the row they end on
        self.assertTrue(loader.wants("c"))
        self.assertFalse(loader.wants("b"))
        gate.set()
        results: list[Any] = []
        woke = False
        while len(results) < 2:
            ready = select.select([read], [], [], 5)[0]
            self.assertTrue(ready, "each result wakes the main loop")
            woke = True
            os.read(read, 64)
            results += loader.take()
        self.assertTrue(woke)
        self.assertEqual(["a", "c"], seen)
        self.assertEqual([("a", "A"), ("c", "C")], [(key, value) for key, value, _ in results])

    def test_a_result_is_kept_under_its_own_key_never_the_selected_one(self) -> None:
        view = tool()
        model = {"holders": [dict(key=(n, None), kind="held", pid=n) for n in (1, 2)], "waiters": []}
        state, effects = view.reduce(
            view.AppState(model=model), view.ModelLoaded(model, view.current_theme.holders()), 100.0,
        )
        a = view.details_key(model["holders"][0], ((1, None), 0))
        b = view.details_key(model["holders"][1], ((2, None), 0))
        self.assertEqual([a], [effect.key for effect in effects if effect.kind == "load-details"], "row a loads")
        state, _ = view.reduce(state, view.Key("j"), 100.0)  # the selection moves to b before a's load lands
        state, effects = view.reduce(state, view.DetailsLoaded(a, {"lane": "a"}, "/a"), 100.0)
        self.assertNotIn(b, state.details, "row b still loads: nothing of a's is painted on it")
        self.assertEqual([b], [effect.key for effect in effects if effect.kind == "load-details"])
        self.assertEqual(({"lane": "a"}, "/a"), (state.details[a].lane, state.details[a].cwd))
        state, effects = view.reduce(state, view.Key("k"), 100.0)
        self.assertEqual([], [effect for effect in effects if effect.kind == "load-details"], "fresh: shown as it is")
        state, effects = view.reduce(state, view.Tick(), 100.0 + view.DETAILS_FRESH + 1)
        self.assertEqual([a], [effect.key for effect in effects if effect.kind == "load-details"],
                         "older: shown at once and refreshed quietly")
        self.assertIn(a, state.details)


class DetailsPanelTests(unittest.TestCase):
    def model(self) -> dict[str, Any]:
        now = datetime.datetime.now(datetime.UTC)
        holder = dict(label="build", kind="held", count=1, pid=10, style="h0", cpu=50, since=now, granted=now,
                      rss=1024, procs=1, queue="", cmd="work", tree=[], key=(10, None), priority="normal", ticket=None,
                      meta="", context={}, workdir="", yieldable=False, yields=0, asked="", asked_at=None)
        return {"holders": [holder], "waiters": [], "slots": 4, "cores": 12, "free": 3, "used": 1}

    def test_a_spinner_while_loading_and_the_facts_once_they_are_there(self) -> None:
        view = tool()
        now = datetime.datetime.now(datetime.UTC)
        canvas = view.Canvas(60, 20)
        canvas.loading = 3
        view.draw_detail(canvas, Rect(0, 0, 20, 60), self.model(), 0, None, now)
        text = canvas.render(False)
        self.assertIn(view.SPINNER[3], text)
        self.assertIn("loading", text)
        self.assertNotIn("build", text.split("LEASE DETAILS")[1])
        spinner = next((y, line.index(view.SPINNER[3])) for y, line in enumerate(text.splitlines())
                       if view.SPINNER[3] in line)
        self.assertLessEqual(abs(spinner[1] - 29), 1, "centred")
        self.assertEqual("dim", canvas.cells[spinner[0]][spinner[1]][1])
        canvas = view.Canvas(60, 20)  # a cache hit: no spinner
        view.draw_detail(canvas, Rect(0, 0, 20, 60), self.model(), 0, None, now)
        text = canvas.render(False)
        self.assertNotIn("loading", text)
        self.assertRegex(text, r"label\s+build")


class FocusTests(unittest.TestCase):
    def test_the_focused_frame_is_the_accent_and_the_rest_muted(self) -> None:
        view = tool()
        for focus in view.PANELS:
            with self.subTest(focus=focus):
                canvas = view.Canvas(80, 20)
                canvas.focus = focus
                frames_of(view, canvas)
                frames = {"requests": canvas.cells[5][0], "details": canvas.cells[5][40], "events": canvas.cells[15][0]}
                for name, cell in frames.items():
                    self.assertEqual("accent" if name == focus else "frame", cell[1], name)
                self.assertEqual(
                    "\x1b[0;38;2;{};{};{}m".format(*view.current_theme.styles["accent"][0]),
                    view.sgr("accent", False),
                    "our accent blue",
                )

    def test_frames_are_light_and_rounded_and_focus_shows_by_colour_and_heavy_rules(self) -> None:
        view = tool()
        canvas = view.Canvas(80, 20)
        canvas.focus = "details"
        frames_of(view, canvas)
        rows = ["".join(cell[0] for cell in row) for row in canvas.cells]
        self.assertEqual(("╭", "╮", "╰", "╯"), (rows[0][0], rows[0][39], rows[9][0], rows[9][39]), "QUEUE")
        self.assertEqual(("│", "─"), (rows[5][0], rows[9][20]), "QUEUE")
        # fathers#139, fathers#165: the focused panel's frame is heavy on all four sides, corners too
        self.assertEqual(("┏", "┓", "┗", "┛"), (rows[0][40], rows[0][79], rows[9][40], rows[9][79]), "DETAILS")
        self.assertEqual(("┃", "┃", "━", "━"), (rows[5][40], rows[5][79], rows[0][60], rows[9][60]), "DETAILS")
        self.assertEqual(("╭", "╮"), (rows[10][0], rows[10][79]))
        rested = "".join(row[:40] for row in rows[:10]) + "".join(rows[10:])
        self.assertFalse(set("┏┓┗┛┃━┍┑┕┙") & set(rested), "the others: light and rounded")
        self.assertEqual({"accent"}, {cell[1] for cell in (canvas.cells[0][40], canvas.cells[0][79],
                                                            canvas.cells[5][40], canvas.cells[9][60])})
        self.assertEqual(
            {"frame"}, {cell[1] for cell in (canvas.cells[0][0], canvas.cells[5][39], canvas.cells[15][0])},
        )
        lines = canvas.lines(True)
        blue = view.sgr("accent", False)
        self.assertIn(blue + "┏", lines[0], "the focused corner in our blue")
        self.assertIn(blue + "┃", lines[5], "and its sides")
        self.assertEqual("DETAILS", "".join(cell[0] for cell in canvas.cells[0][43:50]))
        self.assertEqual("title", canvas.cells[0][43][1], "the title in the foreground (bold), as on every panel")

    def test_the_focused_panels_labels_are_in_the_foreground_and_the_others_muted(self) -> None:
        view = tool()
        placed = [("label", "label", 0, 10, False), ("pid", "pid", 12, 5, True)]
        for focus in ("requests", "events"):
            with self.subTest(focus=focus):
                canvas = view.Canvas(60, 6)
                canvas.focus = focus
                view.Table(placed).header(view.Panel(canvas, Rect(0, 0, 6, 60), "requests"), "QUEUE")
                x = "".join(cell[0] for cell in canvas.cells[0]).index("pid")
                self.assertEqual("text" if focus == "requests" else "dim", canvas.cells[0][x][1])
                self.assertEqual("title", canvas.cells[0][3][1])
                self.assertEqual("accent" if focus == "requests" else "frame", canvas.cells[0][0][1], "the frame")
        self.assertEqual("\x1b[0m", view.sgr("text", False), "the foreground token: no colour code")

    def test_a_click_focuses_the_panel_it_lands_in(self) -> None:
        view = tool()
        canvas = view.Canvas(80, 20)
        canvas.tables = {"requests": dict(x=0, y=0, width=40, height=10), "details": dict(x=40, y=0, width=40,
                         height=10), "events": dict(x=0, y=10, width=80, height=10)}
        state = drawn_state(canvas)
        self.assertEqual(("requests", "details", "events", None),
                         (view.panel_at(state, 5, 5), view.panel_at(state, 50, 2), view.panel_at(state, 70, 15),
                          view.panel_at(state, 90, 25)))
        canvas.tables = {name: dict(view, x=view["x"], top=view["y"] + 2, visible=6, count=0, offset=0)
                         for name, view in canvas.tables.items()}
        for x, y, focus in ((50, 2, "details"), (70, 15, "events"), (5, 5, "requests")):
            self.assertEqual(focus, view.reduce(drawn_state(canvas), view.Mouse(0, x, y, True), 0.0)[0].ui.focus)

    def test_scroll_keys_move_a_panel_and_its_thumb(self) -> None:
        view = tool()
        model = {"events": [event(n) for n in range(40)]}
        scroll: dict[str, int] = {}

        def draw() -> Any:
            canvas = view.Canvas(80, 14)
            canvas.scroll = scroll
            canvas.focus = "events"
            view.draw_events(canvas, Rect(0, 0, 14, 80), model)
            return canvas

        def thumb(canvas: Any) -> list[int]:
            return [y for y in range(1, 13) if canvas.cells[y][78][0] in "┃╻╹"]

        canvas = draw()
        top = thumb(canvas)
        self.assertEqual(2, top[0], "the first content row, under the padding row")
        # fathers#152: the keys move EVENTS' row cursor and the scroll follows it (ten rows show): the cursor, then
        # the offset; Home goes back to the newest, unscrolled
        picked: dict[str, Any] = {}
        for key, index, expected in (("down", 1, 0), ("j", 2, 0), ("page_down", 11, 2), ("up", 10, 2),
                                     ("end", 39, 30), ("home", 0, None)):
            state, _ = view.reduce(drawn_state(canvas, dict(model, holders=[], waiters=[]), focus="events",
                                               scroll=dict(scroll), picked=dict(picked)), view.Key(key), 0.0)
            scroll.clear()
            scroll.update(state.scroll)
            picked = dict(state.picked)
            self.assertEqual((index, expected), (view.event_index(state), scroll.get("events")), key)
            canvas = draw()
        scroll["events"] = 30
        last = draw()
        self.assertEqual(11, thumb(last)[-1], "the last page puts the thumb at the bottom of the rows")
        for padding in (1, 12):  # nothing draws on the padding rows, scrolled or not
            self.assertEqual(" " * 77, "".join(cell[0] for cell in last.cells[padding][1:78]), padding)
        state = drawn_state(canvas, focus="events", shows="events", scroll=dict(scroll))
        self.assertIs(state, view.reduce(state, view.Key("x"), 0.0)[0], "x is no scroll key")

    def test_events_follow_the_newest_at_the_top_and_stay_put_when_scrolled(self) -> None:
        view = tool()
        state = view.follow_events(view.AppState(), [event(n) for n in range(10)])
        state = view.follow_events(state, [event(n) for n in range(12)])
        self.assertEqual((0, None), (state.fresh_events, state.scroll.get("events")), "pinned to the newest at the top")
        state = dataclasses.replace(state, scroll={"events": 3})
        state = view.follow_events(state, [event(n) for n in range(15)])
        self.assertEqual((3, 6), (state.fresh_events, state.scroll["events"]),
                         "three new ones above: the same rows stay in view")
        canvas = view.Canvas(80, 14)
        canvas.scroll, canvas.fresh_events = state.scroll, state.fresh_events
        view.draw_events(canvas, Rect(0, 0, 14, 80), {"events": [event(n) for n in range(15)]})
        self.assertIn("↑ 3 new", canvas.render(False))
        state = dataclasses.replace(state, scroll={"events": 0})  # Home
        self.assertEqual(0, view.follow_events(state, [event(n) for n in range(15)]).fresh_events)
        self.assertEqual(0, view.settle(dataclasses.replace(state, fresh_events=3), 0.0)[0].fresh_events,
                         "at the top the count goes")


def sample_model() -> dict[str, Any]:
    now = datetime.datetime.now(datetime.UTC)
    holder = dict(label="build", kind="held", count=1, pid=10, style="h0", cpu=50, since=now, granted=now,
                  rss=1024, procs=1, queue="", cmd="work", tree=[], key=(10, None), priority="normal", ticket=None,
                  meta="", context={}, workdir="", yieldable=False, yields=0, asked="", asked_at=None)
    return dict(holders=[holder], waiters=[], slots=4, cores=12, saved=False, averages=(1.0, 1.0, 1.0),
                advice=dict(unleased_load=0, jobs=4, capacity=4), admission=3, memory_block=None,
                memory=judged(dict(level=1, used=512, total=1024, swap_total=0, swap_free=None)), history=[],
                events=[event(n) for n in range(5)], updated=now, order="backfill", start=None, limit=2700, used=1,
                free=3)


class FocusRestsOnDrawnPanelsTests(unittest.TestCase):
    """The audit's probe: with DETAILS focused while loading (or not drawn), j moved the QUEUE selection."""

    def model(self) -> dict[str, Any]:
        now = datetime.datetime.now(datetime.UTC)

        def holder(n: int) -> dict[str, Any]:
            return dict(label=f"row{n}", kind="held", count=1, pid=10 + n, style="h0", cpu=50, since=now,
                        granted=now, rss=1024, procs=1, queue="", cmd="work", tree=[], key=(10 + n, None),
                        priority="normal", ticket=None, meta="", context={}, workdir="", yieldable=False, yields=0,
                        asked="", asked_at=None, idle_since=None)

        return {"holders": [holder(n) for n in range(3)], "waiters": [], "slots": 4, "cores": 12, "free": 1,
                "used": 3}

    def test_details_loading_or_empty_still_take_their_keys(self) -> None:
        view = tool()
        now = datetime.datetime.now(datetime.UTC)
        empty: dict[str, Any] = {"holders": [], "waiters": [], "slots": 4, "cores": 12}
        for loading, model in ((1, self.model()), (None, empty)):
            canvas = view.Canvas(60, 20)
            canvas.focus, canvas.loading = "details", loading
            view.draw_detail(canvas, Rect(0, 0, 20, 60), model, 1, None, now)
            self.assertIn("details", canvas.tables, "drawn, so it can hold the focus")
            state = drawn_state(canvas, model if model["holders"] else None, 1, focus="details")
            for key in ("j", "k", "down", "page_down", "home"):
                after, _ = view.reduce(state, view.Key(key), 0.0)
                self.assertEqual((state.selection, "details"), (after.selection, after.ui.focus),
                                 f"{key} is the panel's: QUEUE's selection stays")

    def test_tab_goes_by_columns_from_the_layout(self) -> None:
        view = tool()
        canvas = view.Canvas(160, 40)
        view.dashboard_draw(canvas, sample_model())
        self.assertEqual(
            ["requests", "events", "details", "requests"], tabs(canvas), "left column down, then the right",
        )
        self.assertEqual("details", tabs(canvas, "back_tab")[1], "Shift-Tab backwards")
        narrow = view.Canvas(100, 60)
        view.dashboard_draw(narrow, sample_model())
        self.assertEqual(["requests", "events", "details"], tabs(narrow)[:3], "one column: in reading order")

    def test_one_column_puts_events_full_width_over_machine_and_details_or_drops_events(self) -> None:
        view = tool()
        for width, beside in ((109, True), (100, True), (83, True), (82, False), (60, False)):
            with self.subTest(width=width):
                canvas = view.Canvas(width, 60)
                view.dashboard_draw(canvas, sample_model())
                lines = canvas.render(False).splitlines()
                machine = next(y for y, line in enumerate(lines) if " MACHINE " in line)
                self.assertEqual(beside, " DETAILS " in lines[machine], "on MACHINE's row")
                self.assertEqual(beside, "events" in canvas.tables, "a hidden EVENTS is no Tab stop")
                self.assertTrue(
                    lines[machine].startswith("╭─ MACHINE "), "MACHINE on the left (alone: the whole width)",
                )
                order = tabs(canvas)
                expected = ["requests", "events", "details", "requests"] if beside else ["requests", "details",
                                                                                         "requests", "details"]
                self.assertEqual(expected, order, "in reading order: QUEUE, EVENTS, then DETAILS beside MACHINE")
                if beside:  # fathers#169: EVENTS the full width under QUEUE; MACHINE left and DETAILS right under it
                    events, details = canvas.tables["events"], canvas.tables["details"]
                    self.assertEqual((0, width), (events["x"], events["width"]))
                    self.assertEqual(machine, events["y"] + events["height"], "the bottom row right under EVENTS")
                    details_x = lines[machine].index("╭─", 1)
                    self.assertEqual(details_x, details["x"])
                    self.assertGreaterEqual(details_x - 1, view.NARROW_MACHINE, "MACHINE keeps its least width")
                    self.assertGreaterEqual(width - details_x, view.NARROW_DETAILS)
                    self.assertTrue(lines[machine].rstrip().endswith("╮"))

    def test_the_bottom_row_is_as_tall_as_details_key_fields_and_events_gets_the_rest(self) -> None:
        view = tool()
        for height in (60, 44, 40):  # shorter: the bottom row gives way first, then EVENTS (fathers#169)
            with self.subTest(height=height):
                canvas = view.Canvas(100, height)
                view.dashboard_draw(canvas, sample_model())
                lines = canvas.render(False).splitlines()
                top = next(y for y, line in enumerate(lines) if "╭─ MACHINE " in line)
                left = lines[top].index("╭─ MACHINE ")
                bottom = next(y for y in range(top + 1, height) if lines[y][left:].startswith("╰"))
                row = max(view.MACHINE_HEIGHT, view.framed(7))  # MACHINE's own, or DETAILS' 7 key fields
                self.assertEqual(row, bottom - top + 1, "MACHINE as tall as the row, its chart the taller")
                self.assertIn("now", lines[bottom - 1], "its axis right over the bottom border: no blank rows")
                details = canvas.tables["details"]
                self.assertEqual((top, row), (details["y"], details["height"]), "DETAILS beside it")
                events, queue = canvas.tables["events"], canvas.tables["requests"]
                self.assertEqual(top, events["y"] + events["height"], "EVENTS right above")
                self.assertEqual(height - 1 - 5 - queue["height"] - row, events["height"],
                                 "EVENTS takes what QUEUE and the bottom row leave")

    def test_a_scrolled_thumb_flashes_and_fades_with_one_wake(self) -> None:
        view = tool()
        self.assertAlmostEqual(0.28, view.SCROLL_GLOW)
        canvas = view.Canvas(80, 14)
        canvas.focus = "events"
        view.draw_events(canvas, Rect(0, 0, 14, 80), {"events": [event(n) for n in range(40)]})
        state = drawn_state(canvas, focus="events")
        self.assertEqual((set(), None), (view.glowing(state, 100.0), view.fade(state, 100.0)),
                         "nothing scrolled: no wake")
        wheel = view.Mouse(65, 5, 5, True)  # the wheel scrolls EVENTS; its keys move the cursor (fathers#152)
        state, _ = view.reduce(state, wheel, 100.0)
        self.assertEqual({"events"}, view.glowing(state, 100.0))
        state, _ = view.reduce(state, wheel, 100.2)  # still scrolling: the flash runs on from the last scroll
        self.assertEqual({"events"}, view.glowing(state, 100.4))
        self.assertAlmostEqual(0.08, cast(float, view.fade(state, 100.4)), places=6, msg="one wake, at the fade")
        self.assertEqual(set(), view.glowing(state, 100.48), "0.28 s after the last scroll: back to muted")
        self.assertIsNone(view.fade(state, 100.48), "and no more wakes")
        self.assertEqual({"events"}, view.scrolled({"events": 0, "details": 4}, {"events": 3, "details": 4}))
        self.assertEqual(set(), view.scrolled({"details": 5}, {}), "an offset dropped is no scroll")
        model = {"events": [event(n) for n in range(40)]}
        cases: list[tuple[set[str], bool, str]] = [(set(), False, "dim"), (set(), True, "dim"),
                                                   ({"events"}, False, "text"), ({"events"}, True, "text")]
        for lit, focused, style in cases:
            with self.subTest(lit=lit, focused=focused):
                canvas = view.Canvas(80, 14)
                canvas.scroll, canvas.glow = {"events": 3}, lit
                canvas.focus = "events" if focused else "requests"
                view.draw_events(canvas, Rect(0, 0, 14, 80), model)
                thumb = {canvas.cells[y][78][1] for y in range(14) if canvas.cells[y][78][0] in ("┃", "╻", "╹")}
                self.assertEqual({style}, thumb, "muted at rest, focused or not; the foreground while scrolling")
        for draw, name in ((view.draw_help, "help"), (view.draw_changelog, "changelog")):
            for lit, style in ((set[str](), "dim"), ({name}, "text")):
                with self.subTest(overlay=name, lit=lit):
                    canvas = view.Canvas(80, 20)
                    canvas.glow = lit
                    draw(canvas)
                    info = canvas.help_view
                    column = info.x + info.width - 2
                    thumb = {canvas.cells[y][column][1] for y in range(20)
                             if canvas.cells[y][column][0] in ("┃", "╻", "╹")}
                    self.assertEqual({style}, thumb, f"{name}: muted at rest, the foreground while scrolling")

    def test_tab_skips_panels_that_are_not_drawn(self) -> None:
        view = tool()
        canvas = view.Canvas(80, 20)
        canvas.tables = {"requests": {"x": 0, "y": 0}, "events": {"x": 0, "y": 10}}
        canvas.order = view.tab_order({"requests": Rect(0, 0, 10, 80), "events": Rect(10, 0, 10, 80)})
        self.assertEqual(["requests", "events", "requests", "events"], tabs(canvas))
        self.assertEqual("events", tabs(canvas, "back_tab")[1])
        state = drawn_state(canvas, focus="details")
        self.assertEqual("requests", view.reduce(state, view.Key("\t"), 0.0)[0].ui.focus, "a focus that lost its panel")
        self.assertEqual("requests", view.reduce(state, view.Drawn(state.frame), 0.0)[0].ui.focus,
                         "and a frame that no longer draws it gives the focus back to QUEUE")


class WhatsNewLayoutTests(unittest.TestCase):
    """The owner's layout for what's new (2026-11-12): `Tool version · date · installed`, one left column, caps
    section headings, a blank line after each heading and between entries, two between releases, dimmed ticket
    references, at most 72 cells; Unreleased only in Godfather's own view."""
    TEXT = """# Godfather Changelog

## Unreleased

### Fixed

- Not out yet.

## 0.2.0 - 2026-12-01

### Added

- A **new** thing with `code` and a [link](https://example.com),
  continued here (fathers#17).
- Second.

### Fixed

- A long entry that has to wrap because it says a great deal more than one line of the overlay can hold at all
  (fathers#21).

## 0.1.0 - 2026-11-11

### Removed

- An old key.
"""

    def news(self) -> Any:
        from godfather import news
        _, items = news.own(self.TEXT, stale=False)
        items = [dataclasses.replace(item, commit="81abd86") if item.unreleased else item for item in items]
        return news.News((news.Installed("godfather", "0.1.0", "ok"),), news.ordered(items))

    def lines(self, width: int, tool_filter: str = "all", read: Any = None) -> list[list[tuple[str, str]]]:
        return tool().news_lines(width, self.news(), read, tool_filter)

    def test_parsing_takes_markdown_out_and_joins_continuations(self) -> None:
        from godfather import news
        releases = news.parse_changelog(self.TEXT)
        self.assertEqual([("Unreleased", "", ""), ("0.2.0", "2026-12-01", ""), ("0.1.0", "2026-11-11", "")],
                         [(r.version, r.date, r.commit) for r in releases])
        self.assertEqual("A new thing with code and a link, continued here (fathers#17).",
                         releases[1].sections[0][1][0])
        shipped = news.parse_changelog((ROOT / "CHANGELOG.md").read_text())
        from godfather import version
        self.assertIn(version.VERSION, [r.version for r in shipped], "the running release has its section")

    def test_the_owners_layout(self) -> None:
        lines = self.lines(200, read={"godfather": "0.1.0"})
        text = ["".join(part[0] for part in parts) for parts in lines]
        start = text.index("Godfather 0.2.0 · 2026-12-01 · new")
        self.assertEqual([
            "Godfather 0.2.0 · 2026-12-01 · new", "", "ADDED", "",
            "• A new thing with code and a link, continued here.  fathers#17", "", "• Second.", "", "FIXED", "",
            "• A long entry that has to wrap because it says a great deal more than",
            "  one line of the overlay can hold at all.  fathers#21", "", "",
            "Godfather 0.1.0 · 2026-11-11", "", "REMOVED", "", "• An old key."], text[start:])
        self.assertTrue(all(len(line) <= 72 for line in text), "at most 72 cells, even in a wider overlay")
        title = dict((part[0], part[1]) for part in lines[start])
        self.assertEqual(("text", "bold", "dim", "ok"), (title["Godfather "], title["0.2.0"], title["2026-12-01"],
                                                         title["new"]))
        self.assertEqual(
            ["Godfather · unreleased · installed 81abd86 · new", "", "FIXED", "", "• Not out yet.", "", ""],
            text[:start], "an install from main: its Unreleased entries are what is installed",
        )
        self.assertEqual(("text", "bold", "accent"), tuple(dict(lines[0])[key] for key in
                                                           ("Godfather", "unreleased", "installed 81abd86")))
        self.assertEqual([("ADDED", "dim")], lines[start + 2], "caps, the dim label colour, not bold")
        bullet = lines[start + 4]
        self.assertEqual(("  fathers#17", "dim"), bullet[-1], "the reference dimmed, two cells after the text")
        self.assertFalse(any("**" in line or "`" in line or "](" in line for line in text), "no raw markdown")

    def test_godfathers_own_view_has_the_same_unreleased_header(self) -> None:
        text = ["".join(part[0] for part in parts) for parts in self.lines(70, "godfather")]
        self.assertEqual(["Godfather · unreleased · installed 81abd86 · new", "", "FIXED", "", "• Not out yet.", "",
                          "", "Godfather 0.2.0 · 2026-12-01 · new"], text[:8])
        self.assertNotIn("not released yet", text)

    def test_a_release_is_installed_when_the_tool_has_no_unreleased_entries(self) -> None:
        from godfather import news
        found = news.News((news.Installed("slotfather", "0.2.0", "ok"),),
                          (news.Item("slotfather", "0.2.0", "2026-11-12", "Added", "s2"),))
        text = ["".join(part[0] for part in parts) for parts in tool().news_lines(70, found, {"slotfather": "0.2.0"})]
        self.assertEqual("Slotfather 0.2.0 · 2026-11-12 · installed", text[0])

    def test_only_the_timeline_no_versions_block_even_for_a_stale_or_old_tool(self) -> None:
        from godfather import news
        found = news.News((news.Installed("godfather", "0.1.0", "stale"), news.Installed("slotfather", "0.2.0", "ok"),
                           news.Installed("lanefather", None, "absent"),
                           news.Installed("spawnfather", "0.1.0", "versions"),
                           news.Installed("nofather", None, "failed", "nofather changelog --json exited 1")), ())
        text = ["".join(part[0] for part in parts) for parts in tool().news_lines(70, found)]
        self.assertEqual(["Nothing in the changelogs yet."], text, "fathers#102: a stale install is the footer's ↻")
        text = ["".join(part[0] for part in parts) for parts in self.lines(200)]
        self.assertEqual("Godfather · unreleased · installed 81abd86 · new", text[0], "the timeline starts at the top")

    def test_whats_new_in_the_footer_is_the_click_target_and_the_dialog_closes(self) -> None:
        view = tool()
        canvas = view.Canvas(140, 30)
        view.dashboard_draw(canvas, None)
        row, start, end = canvas.version_at
        footer = "".join(cell[0] for cell in canvas.cells[row])
        self.assertEqual("Godfather what's new?", footer[start:end])
        for x in (start, end - 1):
            state, _ = view.reduce(drawn_state(canvas), view.Mouse(0, x, row, True), 0.0)
            self.assertEqual(view.Changelog(), state.ui.overlay, "a click on what's new opens it")
        canvas = view.Canvas(100, 30)
        view.dashboard_draw(canvas, None, overlay=view.Changelog())
        self.assertIn("WHAT'S NEW", canvas.render(False))
        self.assertIn("esc close", canvas.render(False))
        info = canvas.help_view
        state = drawn_state(canvas, overlay=view.Changelog())

        def after(event: Any) -> Any:
            return view.reduce(state, event, 0.0)[0].ui.overlay

        self.assertIsNone(after(view.Mouse(0, 0, 0, True)), "a click outside closes it")
        self.assertEqual(view.Changelog(), after(view.Mouse(0, info.x + 5, info.y + 3, True)), "one inside does not")
        self.assertEqual(view.Changelog(), after(view.Mouse(65, 0, 0, True)), "nor the wheel outside")
        self.assertIsNone(after(view.Key("esc")))
        self.assertEqual(view.Changelog(scroll=1), after(view.Key("down")))






if __name__ == "__main__":
    unittest.main()
