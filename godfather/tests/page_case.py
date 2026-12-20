"""Shared page/fixture test harness for Godfather reducer and action tests."""
from __future__ import annotations

import dataclasses
import json
from typing import Any, cast
import unittest

import helpers
from helpers import ROOT
from test_state import entry, model

from godfather import reducer, tui
from godfather import state as state_module
from godfather.adapters import lanefather
from godfather.model import Dashboard, Lanes
from godfather.views import overview

LANES = ROOT / "tests" / "fixtures" / "lanes"
STRAYLIGHT = "/fixture/straylight/lanes"


def snapshot() -> dict[str, Any]:
    replies = json.loads((LANES / "lanefather" / "replies.json").read_text())
    return replies["status --json"]["json"]


def decoded() -> Lanes:
    return lanefather.decode(snapshot())


def request(lane: str = "", state_dir: str = "", workdir: str = "", **fields: Any) -> dict[str, Any]:
    context = {"lane": lane} if lane else {}
    if state_dir:
        context["lanefather.state"] = state_dir
    return entry(0, context=context, workdir=workdir, **fields)


class Case(unittest.TestCase):
    """The reducer over the fixture snapshot and a drawn screen."""

    def setUp(self) -> None:
        self.tools = {"lanefather": state_module.Tool("lanefather", "ok", None, decoded())}

    def screen(
        self,
        items: list[dict[str, Any]] | None = None,
        width: int = 156,
        height: int = 43,
        **fields: Any,
    ) -> Any:
        found = model(items if items is not None else [request("644-build-once", STRAYLIGHT), entry(1)])
        state = dataclasses.replace(state_module.AppState(), tools=self.tools, **fields)
        state, _ = reducer.reduce(state, state_module.ModelLoaded(cast(Dashboard, found), 8), 0.0)
        return self.draw(self.loaded(state), width, height)

    def loaded(self, state: Any) -> Any:
        item = state_module.selected_item(state)
        if item is None:
            return state
        key = state_module.details_key(item, state.selection.key)
        return reducer.reduce(state, state_module.DetailsLoaded(key), 0.0)[0]

    def draw(self, state: Any, width: int = 156, height: int = 43) -> Any:
        canvas = tui.Canvas(width, height)
        overview.render(canvas, state, 0.0)
        self.canvas = canvas
        state, _ = reducer.reduce(state, state_module.Drawn(helpers.frame_of(canvas)), 0.0)
        return state

    def keys(self, state: Any, *keys: str) -> Any:
        for key in keys:
            state, _ = reducer.reduce(state, state_module.Key(key), 0.0)
            state = self.draw(self.loaded(state))
        return state

    def click(self, state: Any, x: int, y: int) -> Any:
        state, _ = reducer.reduce(state, state_module.Mouse(0, x, y, True), 0.0)
        return self.draw(state)

    def text(self) -> str:
        return self.canvas.render(False)

    def at(self, text: str) -> tuple[int, int]:
        for y, row in enumerate(self.canvas.cells):
            line = "".join(str(cell[0]) for cell in row)
            x = line.find(text)
            if x != -1:
                return x, y
        raise AssertionError(f"{text!r} not drawn:\n{self.text()}")
