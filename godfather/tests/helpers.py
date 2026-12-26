"""Shared test seams: the package on sys.path, a time zone, a fake Slotfather on PATH."""
from __future__ import annotations

from collections.abc import Generator
import contextlib
import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for _extra in (ROOT.parent / "common", ROOT / "src"):
    if _extra.is_dir() and str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))
FAKE = ROOT / "tests" / "fake_slotfather.py"


@contextlib.contextmanager
def timezone(name: str) -> Generator[None, None, None]:
    before = os.environ.get("TZ")
    os.environ["TZ"] = name
    time.tzset()
    try:
        yield
    finally:
        if before is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = before
        time.tzset()


class FakeSlotfather:
    """tests/fake_slotfather.py as `slotfather` on PATH, with its state (queue, settings) in a temporary
    directory: the CLI contracts of SF-1 and SF-2, nothing else."""

    def __init__(self, state: dict[str, Any] | None = None) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.state = self.root / "state.json"
        self.calls = self.root / "calls.jsonl"
        self.write(dict({"cores": 12, "memory_gib": 64, "capacity": None, "order": {},
                         "environment": ["SLOTFATHER_CORES", "SLOTFATHER_MEMORY_GIB"], "writable": True},
                        **(state or {})))
        command = self.bin / "slotfather"
        command.write_text(f"#!/bin/sh\nexec {sys.executable} {FAKE} \"$@\"\n")
        command.chmod(0o755)

    def write(self, state: dict[str, Any]) -> None:
        self.state.write_text(json.dumps(state))

    def read(self) -> dict[str, Any]:
        return json.loads(self.state.read_text())

    def update(self, **changes: Any) -> None:
        state = self.read()
        state.update(changes)
        self.write(state)

    def argv(self) -> list[list[str]]:
        if not self.calls.exists():
            return []
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def environ(self) -> dict[str, str]:
        return {"PATH": f"{self.bin}:/usr/bin:/bin", "FAKE_SLOTFATHER_STATE": str(self.state),
                "FAKE_SLOTFATHER_CALLS": str(self.calls), "HOME": str(self.root),
                "XDG_CONFIG_HOME": str(self.root / "config")}

    @contextlib.contextmanager
    def active(self) -> Generator[FakeSlotfather, None, None]:
        with mock.patch.dict(os.environ, self.environ()):
            os.environ.pop("GODFATHER_FIXTURES", None)
            yield self

    def close(self) -> None:
        self.tmp.cleanup()


class FakeTool:
    """tests/fake_tool.py as `lanefather` or `spawnfather` in `bin` (a FakeSlotfather's, so all three are on PATH),
    its state and argv log beside it: capabilities and the settings CLI, nothing else."""

    def __init__(self, tool: str, bin_dir: Path, **state: Any) -> None:
        self.tool, self.root = tool, bin_dir.parent
        self.state = self.root / f"{tool}.json"
        self.calls = self.root / f"{tool}-calls.jsonl"
        self.write(dict({"tool": tool, "values": {}, "environment": {}, "writable": True}, **state))
        command = bin_dir / tool
        command.write_text(f"#!/bin/sh\nFAKE_TOOL_STATE={self.state} FAKE_TOOL_CALLS={self.calls} "
                           f"exec {sys.executable} {ROOT / 'tests' / 'fake_tool.py'} \"$@\"\n")
        command.chmod(0o755)

    def write(self, state: dict[str, Any]) -> None:
        self.state.write_text(json.dumps(state))

    def read(self) -> dict[str, Any]:
        return json.loads(self.state.read_text())

    def update(self, **changes: Any) -> None:
        state = self.read()
        state.update(changes)
        self.write(state)

    def argv(self) -> list[list[str]]:
        if not self.calls.exists():
            return []
        return [json.loads(line) for line in self.calls.read_text().splitlines()]


def lines_within(stream: Any, count: int, seconds: float = 30.0) -> list[str]:
    """`count` lines from a child's stdout, waited for on a thread up to a functional deadline (a hung reader fails
    the test instead of hanging the suite); what arrives is the condition, not how fast."""
    import threading

    found: list[str] = []
    reader = threading.Thread(target=lambda: found.extend(stream.readline() for _ in range(count)), daemon=True)
    reader.start()
    reader.join(seconds)
    if reader.is_alive():
        raise AssertionError(f"{count} lines did not arrive within {seconds:g} s; got {found!r}")
    return found


def reload(name: str) -> Any:
    return importlib.reload(importlib.import_module(name))


# The reducer as the drawing tests drive it: a state over the frame a canvas drew, and an event through reduce()

def frame_of(canvas: Any) -> Any:
    """What a drawn canvas placed, as the live loop hands it to the reducer (state.Drawn)."""
    state = importlib.import_module("godfather.state")
    return state.Frame(canvas.width, canvas.height, dict(canvas.tables), canvas.version_at, tuple(canvas.hint_hits),
                       canvas.order, tuple(canvas.filter_hits), canvas.switch_at, tuple(canvas.targets))


def drawn_state(canvas: Any, model: dict[str, Any] | None = None, selected: int = 0, **fields: Any) -> Any:
    """An app state with `selected` selected in `model`, over the frame `canvas` drew."""
    import dataclasses

    events = importlib.import_module("godfather.events")
    state = importlib.import_module("godfather.state")
    found = state.move(state.AppState(model=model), selected)
    ui = fields.pop("ui", None)
    focus = fields.pop("focus", None)
    shows = fields.pop("shows", "")
    page = fields.pop("page", "overview")
    came_from = fields.pop("came_from", ())
    modal = fields.pop("modal", fields.pop("overlay", None))
    events_filter = fields.pop("events_filter", fields.pop("filter", events.Filter()))
    if ui is None:
        screen = (
            state.OverviewScreen(focus or "requests", shows)
            if page == "overview"
            else state.PageScreen(page, focus or "", came_from)
        )
        ui = state.UiState(screen, modal, events_filter)
    return dataclasses.replace(found, frame=frame_of(canvas), ui=ui, **fields)


def mouse(canvas: Any, event: tuple[str, int, int, int, bool], scroll: dict[str, int], selected: int = 0,
          model: dict[str, Any] | None = None) -> int:
    """One mouse event through the reducer on the frame `canvas` drew: `scroll` takes the panels' offsets after it;
    the selected index after it."""
    state = importlib.import_module("godfather.state")
    reducer = importlib.import_module("godfather.reducer")
    found, _ = reducer.reduce(drawn_state(canvas, model, selected, scroll=dict(scroll)),
                            state.Mouse(event[1], event[2], event[3], event[4]), 0.0)
    scroll.clear()
    scroll.update(found.scroll)
    return found.selection.index


# EVENTS' rows as the dashboard builds them from the tools' event logs (fathers#84)

def logged(kind: str, when: Any, label: str = "", pid: int | None = None, source: str = "slotfather",
           level: str | None = None, ident: str | None = None, **details: Any) -> dict[str, Any]:
    """One event as a tool logs it (docs/events.md), `when` an aware datetime."""
    from godfather import events

    subject: dict[str, Any] = {"type": "request", "id": ident or f"r-{pid or label or kind}"}
    if label:
        subject["label"] = label
    if pid:
        subject["pid"] = pid
    found: dict[str, Any] = {"v": 1, "time": events.stamp(when), "host": "mbp", "source": source, "kind": kind,
                             "subject": subject, "actor": {"type": "tool"}, "details": details}
    if level:
        found["level"] = level
    return found


def rows_of(logged_events: list[dict[str, Any]], tags: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """EVENTS' rows for logged events, in their order, as Screen.load() hands them to the model."""
    from godfather import events

    found = [events.Event(item["source"], order, events.parse_time(item["time"]) or item["time"], item,
                          json.dumps(item)) for order, item in enumerate(logged_events, 1)]
    return events.rows(events.merged(found), tags or {})
