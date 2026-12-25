"""Properties of reducer.reduce() over generated event sequences from each of the 14 modes (fathers#302): it answers
every event in every state, a key only takes a mode where the mode table lets it, and an action runs once, after what
it must ask first. Hypothesis's built-in `ci` profile derandomizes them: every run tries the same sequences
(docs/agents/checks.md, Property tests)."""
from __future__ import annotations

import dataclasses
import datetime
from typing import Any
import unittest

import helpers
from hypothesis import given, settings
from hypothesis import strategies as st
import test_state

from godfather import actions, keys, news, settings_model

settings.load_profile("ci")

NOON = datetime.datetime(2026, 11, 12, 12, tzinfo=datetime.UTC)
SCREENS = {"main", "overview-events", "overview-details", "page", "page-panel"}
TABLES = {"main", "page"}  # where a row's actions open
# Where one key can lead from each mode, besides the mode itself. Settings opens on its own event, never on a key.
LEADS = {
    "main": SCREENS | {"filter", "actions", "help", "news"},
    "overview-events": SCREENS | {"filter", "help", "news"},
    "overview-details": SCREENS | {"filter", "help", "news"},
    "page": SCREENS | {"actions", "help", "news"},
    "page-panel": SCREENS | {"help", "news"},
    "filter": {"main", "overview-events", "overview-details"},
    "actions": TABLES | {"reason", "confirm"},
    "reason": TABLES | {"confirm"},
    "confirm": TABLES,
    "help": SCREENS | {"news"},
    "news": SCREENS | {"help"},
    "settings": SCREENS | {"settings-edit"},
    "settings-edit": {"settings"},
    "settings-small": SCREENS,
}
EFFECTS = {"quit", "load-model", "load-details", "open-settings", "settings", "apply-theme", "remember", "repaint",
           "load-news", "save-read", "action", "poll", "hand-off"}
NAMED = ("up", "down", "left", "right", "page_up", "page_down", "home", "end", "esc", "back_tab", "\t", "\r", "\n",
         " ", "\x7f", "\x08", "\x15", "\x0c")
KEYS = (st.sampled_from(NAMED) | st.sampled_from("qjkhlgGaAyYnNfrvsSdD?/123059.-+йоы")
        | st.text(min_size=1, max_size=2))
SIZES = st.sampled_from(((156, 43), (156, 24), (100, 43), (90, 16), (70, 20), (20, 8), (1, 1)))
WORDS = st.text(max_size=12)

# An event as data: its kind and what it carries. build() makes it for the state it reaches, so that a click can land
# on what the last frame drew and an answer can be about what Settings shows.
Step = tuple[str, Any]
SETTING = st.fixed_dictionaries({
    "key": st.sampled_from(("order.safety", "order.limit", "capacity.mode")), "label": WORDS,
    "type": st.sampled_from(("duration", "number", "choice", "boolean", "unknown")),
    "value": st.sampled_from((60, 0.5, True, "auto", None)), "writable": st.booleans(), "revision": st.just("r1"),
})
REPLIES = st.none() | st.lists(SETTING, max_size=3).map(lambda rows: {
    "v": 1, "tool": "slotfather", "writable": True, "status": [], "sections": [{"id": "order", "settings": rows}]})
KEY_STEPS: st.SearchStrategy[Step] = st.tuples(st.just("key"), KEYS)
# The keys that take a row's action from its menu to its run
ACTING: st.SearchStrategy[Step] = st.tuples(st.just("key"), st.sampled_from(
    ("\r", "\r", "\r", "down", "down", "end", "y", "y", "\x7f", "x", " ", "n", "esc")))
STEPS: st.SearchStrategy[Step] = KEY_STEPS | st.one_of(
    st.tuples(st.just("mouse"), st.tuples(st.sampled_from((0, 1, 2, 3, 4, 16, 64, 65)), st.integers(-1, 157),
                                          st.integers(-1, 44), st.booleans())),
    st.tuples(st.just("click"), st.tuples(st.sampled_from((0, 0, 0, 2, 64, 65)), st.integers(0, 200))),
    st.tuples(st.just("model"), st.none() | st.tuples(st.integers(0, 4), st.integers(0, 3), st.integers(0, 60))),
    st.tuples(st.just("drawn"), SIZES),
    st.tuples(st.just("details"), st.none() | WORDS),
    st.tuples(st.just("tool"), st.sampled_from(("absent", "unsupported", "ok", "stale"))),
    st.tuples(st.just("news"), st.none() | st.integers(0, 3)),
    st.tuples(st.just("action-done"), st.tuples(st.booleans(), WORDS)),
    st.tuples(st.just("settings-opened"), REPLIES | st.just("loading")),
    st.tuples(st.just("settings-sections"), REPLIES),
    st.tuples(st.just("settings-read"), st.tuples(REPLIES, st.integers(0, 2))),
    st.tuples(st.just("settings-checked"), st.booleans()),
    st.tuples(st.just("settings-written"), st.sampled_from(("ok", "conflict", "read-only", "invalid", "failed"))),
    st.tuples(st.sampled_from(("model-failed", "settings-failed")), WORDS),
    st.tuples(st.just("hand-off"), st.none()),
    st.tuples(st.just("tick"), st.integers(0, 3)),
)


class ReducerProperties(unittest.TestCase):
    """Each property runs from every mode's canonical state (test_state.ModeTableTests.start())."""

    def setUp(self) -> None:
        self.modes = test_state.ModeTableTests()
        self.modes.setUp()
        self.addCleanup(self.modes.doCleanups)
        self.tool: Any = self.modes.tool
        from test_procs import decoded

        spawns = self.tool.Tool("spawnfather", "ok", None, decoded(), actions=("reap", "extend"))
        self.spawns = spawns
        self.starts: dict[str, Any] = {}
        for mode in self.tool.Mode:
            state = self.modes.start(mode)
            state = dataclasses.replace(state, tools={"spawnfather": spawns}, model=self.offering(state.model))
            self.starts[str(mode)] = self.reduce(state, self.tool.Tick(), 0.0)[0]
        self.assertEqual(14, len(self.starts))
        self.assertEqual(set(LEADS), set(self.starts))
        # Text fields one character short of full, a page's own action menu, and the cursor on an action already
        # running, one that asks for a confirmation and one that asks for a reason too.
        filtering, reason = self.starts["filter"], self.starts["reason"]
        self.starts["full filter"] = dataclasses.replace(filtering, ui=dataclasses.replace(
            filtering.ui, filter=self.tool.Filter(text="x" * (self.tool.FILTER_MAX - 1))))
        self.starts["full reason"] = self.tool.with_modal(reason, dataclasses.replace(
            reason.ui.modal, text="x" * (self.tool.REASON_MAX - 1)))
        self.starts["page actions"] = self.tool.reduce(self.starts["page"], self.tool.Key("\r"), 0.0)[0]
        self.assertEqual("actions", self.tool.mode_of(self.starts["page actions"]))
        running = self.starts["actions"].ui.modal.actions[0]
        reap, park = self.starts["confirm"].ui.modal.action, reason.ui.modal.action
        for cursor, name in enumerate(("running", "confirmed", "reasoned")):
            menu = self.tool.ActionMenu((running, reap, park), cursor)
            self.starts[f"{name} action"] = dataclasses.replace(
                self.tool.with_modal(self.starts["actions"], menu), acting=frozenset({self.tool.action_key(running)}))

    @staticmethod
    def offering(model: dict[str, Any]) -> dict[str, Any]:
        """`model` as of NOON, whatever the clock says, with rows that offer actions, and two logs for EVENTS to
        switch between."""
        rows = {group: [{**row, "start": "t0", "since": NOON, "granted": row["granted"] and NOON}
                        for row in model[group]] for group in ("holders", "waiters")}
        return {**model, **rows, "updated": NOON, "actions": ("reprioritize", "ask-yield"),
                "sources": [("slotfather", "slot"), ("spawnfather", "spawn")]}

    def build(self, state: Any, step: Step) -> Any:
        kind, given_ = step
        tool = self.tool
        if kind == "key":
            return tool.Key(given_)
        if kind == "mouse":
            return tool.Mouse(*given_)
        if kind == "click":  # on something the last frame drew: a hint, a link, a panel's row
            button, number = given_
            placed = (*state.frame.hints, *state.frame.targets)
            spots: list[tuple[int, int]] = [(start, row) for row, start, _, _ in placed]
            spots += [(int(view["x"]) + 1, int(view["top"]) + row) for view in state.frame.tables.values()
                      if "top" in view for row in range(3)]
            spots = spots or [(-1, -1)]
            return tool.Mouse(button, *spots[number % len(spots)], True)
        if kind == "model":
            if given_ is None:
                return tool.ModelLoaded(None, 8, "gone", ("Slotfather is absent",))
            holders, waiters, events = given_
            logged = [dict(when=NOON + datetime.timedelta(seconds=n), verb="granted", count=1, label=f"e{n}", pid=n,
                           delta=1, source="slotfather") for n in range(events)]
            return tool.ModelLoaded(self.offering(test_state.model(
                [test_state.entry(n) for n in range(holders)],
                [test_state.entry(n, "waiting") for n in range(4, 4 + waiters)], events=logged)), 8)
        if kind == "drawn":
            canvas = tool.Canvas(*given_)
            tool.render(canvas, state, 0.0)
            return tool.Drawn(helpers.frame_of(canvas))
        if kind == "details":
            key = state.selection.key or ((0, None), 0)
            return tool.DetailsLoaded((key, "lease"), None if given_ else {"id": "7"}, "/work", given_)
        if kind == "tool":
            return tool.ToolLoaded(dataclasses.replace(
                self.spawns, state=given_, snapshot=self.spawns.snapshot if given_ in ("ok", "stale") else None))
        if kind == "news":
            return tool.NewsLoaded(None if given_ is None else news.News((), tuple(
                news.Item(name, "1.0.0", "2026-11-01", "Added", "text")
                for name in ("slotfather", "godfather", "spawnfather")[:given_])))
        if kind == "action-done":
            return tool.ActionDone("slotfather", *given_, key=next(iter(state.acting), ()))
        if kind in ("settings-opened", "settings-sections"):
            sections = () if given_ in (None, "loading") else (settings_model.Section("slotfather", reply=given_),)
            if kind == "settings-opened":
                return tool.SettingsOpened(sections, given_ == "loading")
            return tool.SettingsSections(sections, None if sections else "no answer")
        if kind == "settings-read":
            reply, generation = given_
            return tool.SettingsRead("slotfather", generation, reply, None if reply else "no answer")
        if kind == "settings-checked":
            return tool.SettingsChecked("slotfather", "order.safety", "3", "r1", {"ok": given_, "message": "no"})
        if kind == "settings-written":
            return tool.SettingsWritten(settings_model.Request("set", "slotfather", "order.safety", "3", "r1"), given_)
        if kind == "model-failed":
            return tool.ModelFailed(given_)
        if kind == "settings-failed":
            return tool.SettingsFailed(given_)
        if kind == "hand-off":
            return tool.HandOff(actions.Action("lanefather", "Log", ("/log",), kind="pager"))
        return tool.Tick(NOON + datetime.timedelta(seconds=given_))

    def check_state(self, state: Any) -> None:
        """What holds after every event."""
        ui = state.ui
        self.assertEqual(ui, self.tool.UiState(ui.screen, ui.modal, ui.filter))  # raises on an impossible state
        self.assertIn(self.tool.mode_of(state), self.tool.MODES)
        self.assertTrue(ui.page == "overview" or self.tool.tool(state, "spawnfather").present, "an absent tool's page")
        if state.frame.width and "events" not in state.frame.tables:
            self.assertFalse(ui.focus == "events" and ui.page == "overview", "the focus is on a panel not drawn")
            self.assertNotIsInstance(ui.modal, self.tool.FilterEdit)
        self.assertLessEqual(len(ui.filter.text), self.tool.FILTER_MAX)
        self.assertTrue(all(offset >= 0 for offset in state.scroll.values()), state.scroll)
        found, ids = self.tool.entries(state)
        if found:
            self.assertEqual(ids[state.selection.index], state.selection.key)
        else:
            self.assertIsNone(state.selection.key)

    def check_actions(self, state: Any, event: Any, after: Any, effects: list[Any]) -> None:
        """An action starts only from its menu or its confirmation, with the reason it asks for, and not while the
        same one runs; one stops running only by its own ActionDone."""
        started = [effect.item for effect in effects if effect.kind == "action"]
        self.assertEqual([self.tool.action_key(action) for action, _ in started], list(after.acting - state.acting))
        ended = {event.key} if isinstance(event, self.tool.ActionDone) else set[Any]()
        self.assertEqual(state.acting & ended, state.acting - after.acting)
        modal = state.ui.modal
        for action, reason in started:
            if action.confirm:
                self.assertIsInstance(modal, self.tool.Confirm, "run without being confirmed")
                self.assertEqual((action, reason), (modal.action, modal.reason))
            else:
                self.assertIsInstance(modal, self.tool.ActionMenu)
            self.assertEqual(action.reason, bool(reason.strip()))

    def reduce(self, state: Any, event: Any, now: float) -> tuple[Any, list[Any]]:
        """One event, with what holds for any: the old state unchanged, only effects the app knows, a valid state, and
        an action run once and only after what it asks."""
        parts = ("scroll", "glow", "details", "colours", "read", "picked", "tools")
        before = {name: dict(getattr(state, name)) for name in parts}
        after, effects = self.tool.reduce(state, event, now)
        self.assertEqual(before, {name: getattr(state, name) for name in parts}, "the old state was changed")
        self.assertLessEqual({effect.kind for effect in effects}, EFFECTS)
        self.check_state(after)
        self.check_actions(state, event, after, effects)
        by_hand = isinstance(event, (self.tool.Key, self.tool.Mouse))
        if not by_hand and state.selection.key in self.tool.entries(after)[1]:
            self.assertEqual(state.selection.key, after.selection.key, "a refresh moved the selection")
        return after, effects

    @settings(max_examples=100)
    @given(steps=st.lists(st.tuples(STEPS, st.sampled_from((0.0, 0.1, 1.5, 6.0))), min_size=1, max_size=12))
    def test_every_event_sequence_is_answered_from_every_mode(self, steps: list[tuple[Step, float]]) -> None:
        for start in self.starts.values():
            state = start
            now = 0.0
            for step, seconds in steps:
                now += seconds
                state, _ = self.reduce(state, self.build(state, step), now)

    @settings(max_examples=100)
    @given(typed=st.lists(KEYS, min_size=1, max_size=10))
    def test_a_key_leads_only_where_its_mode_does(self, typed: list[str]) -> None:
        for start in self.starts.values():
            state = start
            for key in typed:
                mode = str(self.tool.mode_of(state))
                after, effects = self.reduce(state, self.tool.Key(key), 0.0)
                self.assertIn(str(self.tool.mode_of(after)), LEADS[mode] | {mode}, f"{key!r} in {mode}")
                kinds = [effect.kind for effect in effects]
                if mode in ("filter", "reason", "settings-edit", "confirm"):
                    self.assertNotIn("quit", kinds, f"{key!r} typed in {mode} quit")
                bound = key if mode in ("filter", "reason", "settings-edit") else keys.hotkey(key)
                if bound not in self.tool.MODES[self.tool.Mode(mode)] and mode not in ("filter", "reason", "settings"):
                    self.assertEqual(state.ui, after.ui, f"{key!r} is not bound in {mode}")
                if mode in ("filter", "reason") and len(key) == 1 and key.isprintable():
                    before, field, most = (state.ui.filter, after.ui.filter, self.tool.FILTER_MAX) \
                        if mode == "filter" else (state.ui.modal, after.ui.modal, self.tool.REASON_MAX)
                    self.assertEqual((before.text + key)[:most], field.text, "a typed character is itself")
                state = after

    @settings(max_examples=100)
    @given(steps=st.lists(ACTING | st.tuples(st.just("click"), st.tuples(st.just(0), st.integers(0, 200))),
                          min_size=1, max_size=10))
    def test_an_action_runs_once_and_only_after_what_it_asks(self, steps: list[Step]) -> None:
        """check_actions(), over the keys and clicks that take an action to its run: rare among STEPS."""
        for start in self.starts.values():
            state = start
            for step in steps:
                state, _ = self.reduce(state, self.build(state, step), 0.0)


if __name__ == "__main__":
    unittest.main()
