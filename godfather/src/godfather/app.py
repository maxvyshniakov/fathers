"""godfather: one terminal dashboard for the tools that share a development machine.

  godfather [--interval S]                                         live view: ? lists the keys, q quits
  godfather --once [--page overview|lanes|spawns] [--width N] [--height N] [--color]   one frame as text
  godfather events [--source NAME]... [--follow] [--json]          the tools' events, newest last
  godfather --version

The main screen is Slotfather's dashboard, moved here unchanged: it is drawn from `slotfather status --json --full`
and Settings goes through each present tool's `settings` CLI (SPEC.md, Settings contract). Everything slow runs in the
background, so a key moves the selection within one frame. A fault here ends the view, never a tool's work.
"""
from __future__ import annotations

from collections.abc import Mapping
import contextlib
import datetime
import json
import math
import os
from pathlib import Path
import select
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
from typing import Any, cast

from fathers_common.atomic import atomic_write
from fathers_common.cli import format_top_help
from fathers_common.errors import FAILED, Refused, Usage, refuse, say

from . import actions as _actions
from . import entries as _entries
from . import events as _events
from . import news as _news
from . import reducer as _reducer
from . import settings_model as _settings_model
from . import sources as _sources
from . import state as _state
from . import theme as _theme
from . import version as _version
from .adapters import lanefather as _lanefather
from .adapters import slotfather as _slotfather
from .adapters import spawnfather as _spawnfather
from .adapters import tokenfather as _tokenfather
from .adapters.settings import Conflict, ReadOnly, SettingsClient, SettingsError
from .adapters.slotfather import Unsupported
from .model import Dashboard, PsRow, Request, TreeRow
from .sources import SnapshotError, ToolClient, ToolState
from .tui import Canvas, Jobs, Loader, full_screen, read_keys, suspended
from .views import common as _common
from .views import details as _details
from .views import events as _events_view
from .views import machine as _machine
from .views import overview as _overview

USAGE = format_top_help(
    (
        "godfather [options]",
        "godfather events [--source NAME]... [--follow] [--json]",
    ),
    "Live terminal dashboard for Slotfather, Lanefather, Spawnfather and Tokenfather.",
    (
        ("commands", (("events", "stream or dump events across tools"),)),
    ),
    (
        ("--interval SECONDS", "refresh interval for the live view"),
        ("--once", "render one snapshot and exit"),
        ("--page NAME", "initial page for --once: overview, lanes, spawns"),
        ("--width N", "viewport width in columns for --once"),
        ("--height N", "viewport height in rows for --once"),
        ("--color", "emit ANSI color sequences in --once"),
        ("-h, --help", "show this help and exit"),
        ("--version", "show version and exit"),
    ),
    "Run 'godfather events --help' for event filter options.",
).rstrip("\n")

EVENTS_USAGE = format_top_help(
    "godfather events [--source NAME]... [--follow] [--json]",
    "Stream or dump unified events across installed fathers tools.",
    (),
    (
        ("--source NAME", "tool: slotfather, lanefather, spawnfather, tokenfather"),
        ("--follow", "keep streaming new events"),
        ("--json", "print one JSON event per line"),
        ("-h, --help", "show this help and exit"),
    ),
).rstrip("\n")

UsageError = Usage


def log_path() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return Path(base) / "godfather" / "godfather.log"


def logged_traceback(words: list[str]) -> None:
    """Append the active exception's traceback to godfather.log; never raises."""
    with contextlib.suppress(Exception):
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8", errors="backslashreplace") as handle:
            handle.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} godfather {shlex.join(words)}\n"
                         f"{traceback.format_exc()}\n")


# Godfather's own settings (SPEC 22): Refresh every and Colour theme, kept between runs

def config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(base) / "godfather" / "settings.json"


def load_choices() -> dict[str, Any]:
    """The saved Refresh every and Colour theme; {} when there are none or they cannot be read."""
    with contextlib.suppress(OSError, ValueError):
        found = json.loads(config_path().read_text(encoding="utf-8"))
        if isinstance(found, dict):
            return cast(dict[str, Any], found)
    return {}


def save_choices(interval: float, theme: str) -> None:
    """Writes them atomically via `fathers_common.atomic.atomic_write`; a failure leaves the old file."""
    with contextlib.suppress(OSError):
        atomic_write(config_path(), json.dumps({"v": 1, "interval": interval, "theme": theme}, indent=1) + "\n")


def starting_choices(interval: float | None) -> tuple[float, str]:
    """Refresh every: --interval, else the saved value, else 1 s. Colour theme: GODFATHER_THEME (SLOTFATHER_THEME
    where unset), else the saved one, else auto."""
    saved = load_choices()
    if interval is None:
        value = saved.get("interval")
        interval = float(value) if isinstance(value, (int, float)) and 0.1 <= value <= 60 else 1.0
    variable, named = _theme.setting("THEME", os.environ)
    if named:
        theme = _theme.checked_mode(named, variable)
    else:
        try:
            theme = _theme.checked_mode(saved.get("theme") if isinstance(saved.get("theme"), str) else None)
        except ValueError:
            theme = _theme.DEFAULT_MODE
    return interval, theme


ALL_ADAPTERS: dict[str, Any] = {
    "slotfather": _slotfather,
    "lanefather": _lanefather,
    "spawnfather": _spawnfather,
    "tokenfather": _tokenfather,
}
TOOL_ADAPTERS: dict[str, Any] = {
    "lanefather": _lanefather,
    "spawnfather": _spawnfather,
    "tokenfather": _tokenfather,
}  # the other tools, by name


class Screen:
    """The overview's data: one thread-safe ToolClient per tool, rediscovered as SPEC's discovery rules say, polled
    one call at a time on each loader's thread; the last good model stays, marked stale, after a failed poll."""

    def __init__(
        self,
        clients: Mapping[str, ToolClient] | None = None,
        *,
        runner: _sources.Runner | None = None,
        show_cache: _lanefather.ShowCache | None = None,
    ) -> None:
        self._runner = runner
        self.clients: dict[str, ToolClient] = dict(clients) if clients is not None else {
            name: ToolClient(name, adapter, runner=runner) for name, adapter in ALL_ADAPTERS.items()
        }
        self.show_cache = show_cache if show_cache is not None else _lanefather.ShowCache()
        self.feed = _events.Feed()
        self.lock = threading.Lock()
        self.closed = False
        self.rows: list[dict[str, Any]] = []
        self.followed: tuple[tuple[str, str], ...] = ()
        self.skipped: dict[str, dict[str, int]] = {}
        self.fresh: set[str] = set()  # the sources whose log gained a line in the last load: polled again soon
        self.table: list[PsRow] | None = None  # the machine's processes, read while unleased load is high
        self.table_at = -math.inf
        self.ws_ports: int | None = None  # macOS WindowServer Mach port count, sampled on a slow background thread
        self.ws_ports_at = -math.inf
        self.ws_ports_misses = 0
        self.ws_ports_inflight = False

    @property
    def runner(self) -> _sources.Runner:
        return self._runner if self._runner is not None else _sources.default_runner()

    def close(self) -> None:
        """Closes every followed event-log handle; an in-flight load cannot reopen or read one after this."""
        with self.lock:
            self.closed = True
            self.feed.close()

    def __enter__(self) -> Screen:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _follow_locked(self) -> tuple[tuple[str, str], ...]:
        found: list[tuple[str, str]] = []
        runner = self.runner
        for name in _sources.TOOLS:
            client = self.clients.get(name)
            if client is None:
                continue
            state = client.state()
            log = state.event_log
            self.feed.follow(name, str(runner.event_log(name, log)) if log else None)
            if log:
                found.append((name, state.tag))
        return tuple(found)

    def events(self) -> list[dict[str, Any]]:
        """EVENTS' rows from every followed log, built again only when a log gained a line or a source came or
        went."""
        if self.closed:
            return self.rows
        for name in _sources.TOOLS:
            if name == "slotfather":
                continue
            if self.closed:
                return self.rows
            client = self.clients.get(name)
            if client is not None:
                client.discover()
        with self.lock:
            if self.closed:
                return self.rows
            followed = self._follow_locked()
            polled = self.feed.poll()
            self.fresh = {event.source for event in polled}
            self.skipped = self.feed.skipped()
            if polled or followed != self.followed:
                self.followed = followed
                self.rows = _events.rows(self.feed.events(), dict(followed))
            return self.rows

    def load(self, _: Any = None) -> tuple[Dashboard | None, str | None]:
        """(the model to draw, the refresh error for the footer); discovery first when it is due."""
        if self.closed:
            return None, None
        state = self.clients["slotfather"].refresh()
        if self.closed or state.state in ("absent", "unsupported"):
            return None, None
        if state.snapshot is None:
            return None, state.problem
        model = cast(Dashboard, dict(state.snapshot))  # decode() made it (fathers#142); a copy to add this load's
        model["installed"] = _version.installed_source()
        # EVENTS (fathers#84): every source's log, never the snapshot's described events; a Slotfather whose
        # capabilities name no log shows none and says why
        model["events"] = self.events()
        model["sources"] = list(self.followed)
        model["events_skipped"] = dict(self.skipped)
        model["fresh_sources"] = sorted(self.fresh)  # an event polls its source at once, debounced (SPEC 9)
        model["uid"] = os.geteuid()  # whose requests can be reprioritized (fathers#88)
        model["actions"] = list(_actions.offered(state.actions))
        if not state.event_log:  # no event log of a version this Godfather reads: why
            named = isinstance(_events.dashboard_block(state.capabilities).get("events"), dict)
            model["events_note"] = _events_view.TOO_NEW if named else _events_view.TOO_OLD
        # This frame's colours and lanes stay off the cached snapshot
        model["holders"] = [item.copy() for item in model["holders"]]
        model["waiters"] = [item.copy() for item in model["waiters"]]
        top = self.unleased(model)
        if top is not None:
            model["unleased_top"] = top
        ws_ports = self.windowserver_ports()
        if ws_ports is not None:
            model["windowserver_ports"] = ws_ports
        if state.state == "stale" and state.failed_at is not None:
            model["stale_since"] = datetime.datetime.fromtimestamp(state.failed_at, datetime.UTC)
        return model, state.problem if state.state == "stale" else None

    def unleased(self, model: Dashboard) -> list[TreeRow] | None:
        """MACHINE's top unleased processes (fathers#203), on the model loader's thread: the machine's process table
        is read with `ps` only while unleased load is high, at most every UNLEASED_EVERY seconds, and the running
        leases' processes left out of it each load; None while the load is not high or `ps` failed."""
        if self.closed:
            return None
        if not _machine.unleased_high(model):
            self.table, self.table_at = None, -math.inf
            return None
        now = time.monotonic()
        if now - self.table_at >= UNLEASED_EVERY:
            table = self._runner.process_table() if self._runner is not None else _sources.process_table()
            self.table, self.table_at = table, now
        if self.table is None:
            return None
        return _machine.unleased_top(self.table, model["holders"])

    def _record_windowserver_ports(self, ports: int | None, now: float) -> None:
        """Applies one WindowServer sample under `self.lock`: keeps the last good count across transient misses."""
        with self.lock:
            self.ws_ports_inflight = False
            if self.closed:
                return
            self.ws_ports_at = now
            if ports is not None:
                self.ws_ports = ports
                self.ws_ports_misses = 0
                return
            self.ws_ports_misses += 1
            if self.ws_ports_misses >= WINDOWSERVER_MAX_MISSES:
                self.ws_ports = None

    def _poll_windowserver_ports(self) -> None:
        ports: int | None = None
        try:
            ports = self._runner.windowserver_ports() if self._runner is not None else _sources.windowserver_ports()
        except Exception:
            ports = None
        self._record_windowserver_ports(ports, time.monotonic())

    def _windowserver_sync(self) -> bool:
        """Fixture mode reads a local JSON file (instant); live mode samples on its own background thread."""
        if isinstance(self._runner, _sources.FixtureRunner):
            return True
        return self._runner is None and _sources.fixtures() is not None

    def windowserver_ports(self) -> int | None:
        """macOS WindowServer Mach port count, sampled off-thread at most every WINDOWSERVER_EVERY seconds so slow
        `top` probes never stall `load()`. Keeps the last good count across transient misses up to
        WINDOWSERVER_MAX_MISSES; None outside macOS or before the first live sample completes."""
        with self.lock:
            if self.closed:
                return None
            now = time.monotonic()
            due = not self.ws_ports_inflight and (now - self.ws_ports_at >= WINDOWSERVER_EVERY)
            if not due:
                return self.ws_ports
            self.ws_ports_inflight = True
            current = self.ws_ports
        if self._windowserver_sync():
            self._poll_windowserver_ports()
            with self.lock:
                return None if self.closed else self.ws_ports
        threading.Thread(target=self._poll_windowserver_ports, name="godfather-ws-ports", daemon=True).start()
        return current

    def load_tool(self, name: str) -> _state.Tool:
        """Another tool's snapshot, polled once (discovery first when it is due): its Tool for the reducer."""
        state = self.clients[name].refresh()
        if state.state == "absent":
            return _state.Tool(name)
        if state.state == "unsupported":
            return _state.Tool(name, "unsupported", state.problem)
        since = datetime.datetime.fromtimestamp(state.failed_at, datetime.UTC) \
            if state.state == "stale" and state.failed_at is not None else None
        return _state.Tool(name, state.state, state.problem, state.snapshot, since,
                           state.actions, state.show_supported)

    def revalidated(self, action: _actions.Action) -> _actions.Action | None:
        """The action as its row offers it in a fresh snapshot of its source (SPEC 23, step 3), read via
        ToolClient.poll_fresh() without touching the cached snapshot; None where the row is gone, changed or
        no longer in the state the action needs."""
        page = action.identity[0] if action.identity else ""
        name = {
            "overview": "slotfather",
            "spawns": "spawnfather",
            "processes": "spawnfather",
            "lanes": "lanefather",
        }.get(page)
        if name is None:
            return None
        client = self.clients.get(name)
        if client is None:
            return None
        try:
            return _actions.revalidate(action, client.poll_fresh(), os.geteuid())
        except (SnapshotError, Unsupported):
            return None

    def act(self, action: _actions.Action, reason: str) -> _state.ActionDone | _state.HandOff:
        """An action: the row checked again, then the command run (30 s, GODFATHER_ACTOR); the tool's first stdout
        line on success, its first stderr line on failure, never a retry. An opener is started and left to run
        (`xdg-open` may wait for the program it opens); the pager is handed back to the screen to run."""
        key = _state.action_key(action)
        fresh = self.revalidated(action)
        if fresh is None:
            return _state.ActionDone(action.tool, False, f"{action.name}: the row changed or is gone; nothing run",
                                     key)
        if fresh.kind == "pager":
            return _state.HandOff(fresh, key)
        client = self.clients.get(fresh.tool)
        executable = client.state().executable if client is not None else None
        argv = list(fresh.command(reason)[1:] if fresh.tool else fresh.command(reason))
        reply = self.runner.act(fresh.tool, argv, ACTOR, executable, detach=fresh.kind == "open")
        first = next((line for line in (reply.stdout if reply.code == 0 else reply.stderr).splitlines()
                      if line.strip()), "")
        if reply.code != 0:
            return _state.ActionDone(fresh.tool, False, first or f"{fresh.shown(reason)} exited {reply.code}", key)
        return _state.ActionDone(fresh.tool, True, first or f"{fresh.name}: done", key)

    def poll_every(self, name: str) -> float:
        """Seconds between a tool's polls: its capabilities' hint clamped to 5–10 (SPEC 9)."""
        client = self.clients.get(name)
        return client.state().poll_interval if client is not None else 5.0

    def load_details(self, item: Request) -> tuple[Any, str | None]:
        """A request's slow facts, off the main thread (#15): its holder's directory (lsof or /proc) and, where
        Lanefather's status snapshot does not join it to a lane, its lane from `lanefather show` when Lanefather
        advertises it (fathers#85)."""
        return load_details(item, self.clients["lanefather"].discover(), runner=self._runner, cache=self.show_cache)

    def load_news(self, _: Any = None) -> _news.News:
        """What's new from every tool, off the main thread, reusing discovered executables and versions."""
        discovered = {name: client.discover() for name, client in self.clients.items()}
        return _news.load(discovered=discovered, runner=self.runner)

    def notice(self) -> list[str] | None:
        """What the screen says instead of the overview: the tools looked for, or why Slotfather is unsupported."""
        state = self.clients["slotfather"].state()
        if state.state == "absent":
            runner = self.runner
            where = "GODFATHER_FIXTURES" if runner.is_fixture else "PATH"
            return ["No tool found. Godfather looked for these on " + where + ":"] + [
                f"{tool}  {'found' if (self.clients[tool].state().executable or runner.which(tool)) else 'not found'}"
                for tool in _sources.TOOLS]
        if state.state == "unsupported":
            return [str(state.problem)]
        return None

    def settings_client(self, tool: str) -> SettingsClient:
        client = self.clients.get(tool)
        return SettingsClient(client.state().executable if client is not None else None, tool, runner=self.runner)

    def settings_sections(self) -> list[_settings_model.Section]:
        """Settings as it opens (fathers#87): a section for each present tool, read once now; one without a settings
        contract this Godfather reads says why in its section, an absent one has none."""
        found: list[_settings_model.Section] = []
        for name in _sources.TOOLS:
            if name not in _settings_model.ORDER:
                continue
            client = self.clients.get(name)
            if client is None:
                continue
            state = client.discover()
            if state.state == "absent":
                continue
            if not state.settings_supported:
                found.append(_settings_model.Section(name, problem=state.settings_problem, readable=False))
                continue
            try:
                found.append(_settings_model.Section(name, reply=self.settings_client(name).read()))
            except SettingsError as error:
                found.append(_settings_model.Section(name, problem=str(error)))
        return found

    def settings_call(self, request: _settings_model.Request) -> _state.Event:
        """One settings call for the panel, answered as the event the reducer takes."""
        if request.kind == "open":
            return _state.SettingsSections(tuple(self.settings_sections()))
        client = self.settings_client(request.tool)
        if request.kind == "read":
            try:
                return _state.SettingsRead(request.tool, request.generation, client.read())
            except SettingsError as error:
                return _state.SettingsRead(request.tool, request.generation, None, str(error))
        if request.kind == "check":
            try:
                reply = client.check(str(request.key), str(request.value))
            except SettingsError as error:
                reply = {"ok": False, "error": str(error), "preview": None}
            return _state.SettingsChecked(request.tool, str(request.key), str(request.value), request.revision, reply)
        try:
            if request.kind == "set":
                reply = client.set(str(request.key), str(request.value), request.revision)
            else:
                reply = client.reset(request.key, request.revision)
        except Conflict as conflict:
            return _state.SettingsWritten(request, "conflict", conflict.reply, str(conflict))
        except ReadOnly as refusal:
            return _state.SettingsWritten(request, "read-only", None, str(refusal))
        except SettingsError as error:
            return _state.SettingsWritten(request, "refused", None, str(error))
        return _state.SettingsWritten(request, "ok", reply)


def settings_failed(request: _settings_model.Request, failure: BaseException) -> _state.Event:
    """A settings call that raised what settings_call() does not expect: its answer, a failure."""
    why = str(failure) or type(failure).__name__
    if request.kind == "open":
        return _state.SettingsSections((), why)
    if request.kind == "read":
        return _state.SettingsRead(request.tool, request.generation, None, why)
    if request.kind == "check":
        return _state.SettingsChecked(request.tool, str(request.key), str(request.value), request.revision,
                                      {"ok": False, "error": why, "preview": None})
    return _state.SettingsWritten(request, "failed", None, why)


def load_details(
    item: Request,
    lanes: ToolState | ToolClient | None = None,
    *,
    runner: _sources.Runner | None = None,
    cache: _lanefather.ShowCache | None = None,
) -> tuple[Any, str | None]:
    """A request's slow facts, off the main thread (#15): its holder's directory (lsof or /proc) and its lane from
    `lanefather show` where Lanefather's status snapshot (`lanes`, its source) does not join it already."""
    state = lanes.state() if isinstance(lanes, ToolClient) else lanes
    found = item.copy()
    if item.get("kind") != "waiting":
        cwd = runner.process_cwd(item["pid"]) if runner is not None else _sources.process_cwd(item["pid"])
    else:
        cwd = None
    snapshot = state.snapshot if state is not None else None
    if _lanefather.lane_of(found, snapshot, cwd) is None:
        _details.enrich_details(
            found,
            state.capabilities if state is not None else None,
            executable=state.executable if state is not None else None,
            runner=runner,
            cache=cache,
        )
    return found.get("lane"), cwd


def load_news(_: Any = None) -> _news.News:
    """What's new from every tool, off the main thread."""
    return _news.load()


class Live:
    """The live view's loop around the one state and its reducer (state.py): what the terminal, the loaders and the
    clock say goes in as events; what reduce() asks for is carried out here; the screen is drawn from the state,
    only the rows that changed written."""

    def __init__(self, fd_in: int, fd_out: int, screen: Screen, interval: float, theme: str,
                 reload_entry: str | None = None) -> None:
        self.fd_in, self.fd_out, self.screen = fd_in, fd_out, screen
        self.reload_entry = reload_entry
        self.reloaded_from = os.environ.pop(RELOAD_FROM_ENV, None)
        resumed = os.environ.pop(RESUME_PAGE_ENV, None)
        self.resume_page: str | None = resumed if resumed in _state.PAGES and resumed != "overview" else None
        self.reload_requested = False
        self.colour = not os.environ.get("NO_COLOR")
        # What the terminal says about its colours (#14) and how wide it draws 👨‍🦳 (#15): asked with colour off too
        self.answers = _theme.Answers()
        self.ascii_only = "utf" not in (sys.stdout.encoding or "").lower()
        self.theme = _theme.from_environment(answers=self.answers, mode=theme)  # each canvas is drawn in it
        self.state = _state.AppState(interval=interval, theme=theme, read=_news.load_read())
        self.saved = (interval, theme)  # Refresh every and Colour theme as saved; a change is written back
        self.shown: list[str] = []
        self.drawn_size: Any = None
        self.resized = True  # SIGWINCH came (fathers#143): the size is read again at the next pass
        self.drawn = 0.0
        self.glowing: set[str] = set()  # the thumbs drawn in the foreground
        self.dirty, self.done = True, False
        self.wake_read, self.wake_write = os.pipe()
        # The signal handler writes here too: a full pipe must not block it (the loop is woken already)
        os.set_blocking(self.wake_write, False)
        # Everything slow runs in the background, so a key moves the selection within one frame (#15)
        self.models = Loader(self._poll_model, self.wake_write)
        self.details = Loader(screen.load_details, self.wake_write)
        # Lanefather's snapshot (fathers#85) on a worker of its own, every 5–10 s and soon after one of its events
        self.tools = {name: Loader(screen.load_tool, self.wake_write) for name in TOOL_ADAPTERS}
        self.tool_fetched = {name: -math.inf for name in TOOL_ADAPTERS}
        self.tool_due: dict[str, float] = {}  # an event's poll, debounced: when it runs
        self.news = Loader(screen.load_news, self.wake_write)  # what's new: on start and each time it opens
        self.settings = Jobs(self.settings_work, self.wake_write)  # Settings' calls, in order (fathers#87)
        self.acting = Jobs(self.action_work, self.wake_write)  # row actions, in order, in the background (fathers#88)
        self.asked = 0
        self.fetched = 0.0

    def _poll_model(self, _: Any = None) -> tuple[Dashboard | None, str | None, tuple[str, ...] | None]:
        model, problem = self.screen.load()
        if model is not None or self.screen.closed:
            return model, problem, None
        notice = self.screen.notice()
        return model, problem, tuple(notice) if notice else None

    def close(self) -> None:
        self.screen.close()
        for fd in (self.wake_read, self.wake_write):
            with contextlib.suppress(OSError):
                os.close(fd)

    def apply_theme(self) -> None:
        self.theme = _theme.from_environment(answers=self.answers, mode=self.state.theme)

    def marks(self) -> _common.Marks:
        return terminal_marks(self.ascii_only, self.answers)

    def canvas(self, width: int, height: int) -> Canvas:
        return Canvas(width, height, self.theme, self.marks())

    def send(self, event: _state.Event) -> None:
        """One event through the reducer, and its effects carried out; any change is drawn at the next pass."""
        before = self.state
        self.state, effects = _reducer.reduce(self.state, event, time.monotonic())
        self.dirty = self.dirty or self.state is not before
        for effect in effects:
            self.carry_out(effect)

    def carry_out(self, effect: _state.Effect) -> None:
        kind = effect.kind
        if kind == "quit":
            self.done = True
        elif kind == "load-model":
            self.load_model()
        elif kind == "load-details":
            if not self.details.wants(effect.key):
                self.details.request(effect.key, effect.item)
        elif kind == "load-news":
            self.news.request("news")
        elif kind == "save-read":
            _news.save_read(self.state.read)
        elif kind == "apply-theme":
            self.apply_theme()
        elif kind == "repaint":
            self.shown, self.dirty = [], True
        elif kind == "remember":
            current = (self.state.interval, self.state.theme)
            if current != self.saved:
                save_choices(*current)
                self.saved = current
        elif kind == "settings":
            self.asked += 1
            self.settings.request(self.asked, effect.item)
        elif kind == "action":
            action, reason = effect.item
            self.asked += 1  # checked on the worker first; the pager comes back as a hand-off
            self.acting.request(self.asked, (action, reason))
        elif kind == "hand-off":  # the terminal is the pager's until it quits
            self.send(self.page_file(*effect.item))
        elif kind == "poll":
            if effect.key == "slotfather":
                self.load_model()
            elif effect.key in self.tools:
                self.tool_due[effect.key] = time.monotonic()
        elif kind == "open-settings":  # at once; the tools' sections come from Settings' worker (fathers#87 review)
            self.send(_state.SettingsOpened((), loading=True))

    def action_work(self, job: tuple[_actions.Action, str]) -> _state.Event:
        try:
            return self.screen.act(*job)
        except Exception as failure:
            return _state.ActionDone(job[0].tool, False, str(failure) or type(failure).__name__,
                                     _state.action_key(job[0]))

    def page_file(self, action: _actions.Action, key: tuple[Any, ...]) -> _state.ActionDone:
        """The latest log in $PAGER, already checked by the action worker: the screen handed over and taken back
        (kitty keyboard mode too), GODFATHER_ACTOR in its environment, no time limit (it is read for as long as the
        reader wants). Under GODFATHER_FIXTURES its argv is recorded, never run."""
        try:
            command = list(action.command())
        except ValueError as error:  # a malformed $PAGER
            return _state.ActionDone("", False, f"PAGER: {error}", key)
        screen = getattr(self, "screen", None)
        runner = screen.runner if isinstance(screen, Screen) else _sources.default_runner()
        if runner.is_fixture:
            runner.act("", command, ACTOR)
            return _state.ActionDone("", True, f"recorded: {' '.join(command)}", key)
        with suspended(self.fd_in, self.fd_out, self.answers):
            try:
                code = subprocess.call(command, env=dict(os.environ, GODFATHER_ACTOR=ACTOR))
            except OSError as error:
                code, why = -1, f"cannot run {command[0]}: {error.strerror or error}"
            else:
                why = "" if code == 0 else f"{command[0]} exited {code}"
        self.shown, self.dirty = [], True
        return _state.ActionDone("", code == 0, why, key)

    def settings_work(self, request: _settings_model.Request) -> _state.Event:
        try:
            return self.screen.settings_call(request)
        except Exception as failure:
            return settings_failed(request, failure)

    def load_model(self) -> None:
        self.models.request("model")
        self.fetched = time.monotonic()

    def take(self) -> None:
        """What the loaders finished, and the clock: a model polled every Refresh every."""
        now = time.monotonic()
        for _, value, failure in self.models.take():
            if failure is not None:
                self.send(_state.ModelFailed(str(failure)))
            else:
                model, problem, *rest = value
                notice = rest[0] if rest else None
                fresh = cast(dict[str, Any], model or {}).get("fresh_sources")
                for name in cast(list[str], fresh or []):
                    if name in self.tools:
                        self.tool_due[name] = now + TOOL_DEBOUNCE
                self.send(_state.ModelLoaded(model, self.theme.holders(), problem, notice))
        for name, loader in self.tools.items():
            for _, tool, failure in loader.take():
                self.send(_state.ToolLoaded(tool if failure is None else _state.Tool(name, "stale", str(failure))))
            due = self.tool_due.get(name)
            if (now - self.tool_fetched[name] >= self.screen.poll_every(name) or (due is not None and now >= due)) \
                    and not loader.wants(name):
                self.tool_due.pop(name, None)
                self.tool_fetched[name] = now
                loader.request(name, name)
        for _, answer, _ in self.acting.take():
            if answer is not None:
                self.send(answer)
        for _, answer, _ in self.settings.take():
            if answer is not None:
                self.send(answer)
        for _, value, failure in self.news.take():
            if failure is None:  # a failed load leaves what's new as it was
                self.send(_state.NewsLoaded(value))
        for key, value, failure in self.details.take():
            lane, cwd = value if failure is None and value else (None, None)
            self.send(_state.DetailsLoaded(key, lane, cwd, None if failure is None else str(failure) or
                                           type(failure).__name__))
        if self.resume_page is not None:
            tool_name = _state.PAGE_TOOLS.get(self.resume_page)
            if tool_name and tool_name in self.state.tools:
                if self.state.tools[tool_name].present:
                    self.state = _reducer.open_page(self.state, self.resume_page)
                    self.dirty = True
                self.resume_page = None
        self.send(_state.Tick(datetime.datetime.now(datetime.UTC)))
        if time.monotonic() - self.fetched >= self.state.interval and not self.models.wants("model"):
            self.load_model()

    def on_resize(self, *_: Any) -> None:
        """SIGWINCH: the size is read again, and the loop woken to draw it now."""
        self.resized = True
        with contextlib.suppress(OSError):  # a full pipe already wakes the loop
            os.write(self.wake_write, b"w")

    @contextlib.contextmanager
    def resizes(self) -> Any:
        """SIGWINCH handled by on_resize() while inside; the previous handler back on the way out."""
        previous = signal.signal(signal.SIGWINCH, self.on_resize)
        try:
            yield
        finally:
            signal.signal(signal.SIGWINCH, previous)

    def draw(self) -> bool:
        """The screen when something changed, a second passed or the details' spinner turns; only the rows that
        changed are written, all of them in one synchronized update (fathers#143). Every row is written again only
        after a resize, a theme change or Ctrl-L. True while the spinner turns."""
        clear = b""
        if self.resized:
            self.resized = False  # before the read: a resize meanwhile is read at the next pass
            size = terminal_size(self.fd_out)
            if size != self.drawn_size:
                # A terminal reflows its own screen on resize: clear it and draw every row.
                clear = b"\x1b[2J"
                self.shown, self.drawn_size, self.dirty = [], size, True
        size = self.drawn_size
        now = time.monotonic()
        glowing = _state.glowing(self.state, now)
        if glowing != self.glowing:  # a thumb lit up or faded back
            self.glowing, self.dirty = glowing, True
        loading = self.loading()
        if not (self.dirty or loading or now - self.drawn >= 1 or not self.shown):
            return loading
        canvas = self.canvas(size.columns, size.lines)
        _overview.render(canvas, self.state, now)
        self.send(_state.Drawn(_state.Frame(canvas.width, canvas.height, canvas.tables, canvas.version_at,
                                            tuple(canvas.hint_hits), canvas.order, tuple(canvas.filter_hits),
                                            canvas.switch_at, tuple(canvas.targets))))
        lines = canvas.lines(self.colour, self.ascii_only, place=True)
        # Only rows that changed are written: a second's tick usually touches the clock and a few ages.
        frame = "".join(f"\x1b[{row + 1};1H{line}" for row, line in enumerate(lines)
                        if row >= len(self.shown) or self.shown[row] != line)
        if frame or clear:
            os.write(self.fd_out, SYNC_ON + clear + frame.encode("utf-8", "replace") + SYNC_OFF)
        self.shown, self.drawn, self.dirty = lines, time.monotonic(), False
        return loading

    def loading(self) -> bool:
        """The selected request's details are loading: the spinner turns at ten frames a second."""
        found = _state.items(self.state)
        if not found or self.state.ui.shows == "events":  # DETAILS shows an event (fathers#152): nothing loads
            return False
        item = found[self.state.selection.index]
        return _state.details_key(item, cast(Any, self.state.selection.key)) not in self.state.details

    def read(self, wait: float) -> None:
        """Waits for a key, a loader or the moment a thumb fades, then takes the keys and what the terminal said."""
        fade = _state.fade(self.state, time.monotonic())  # one wake when a scrolled thumb goes back, not a poll
        ready = select.select([self.fd_in, self.wake_read], [], [], wait if fade is None else min(wait, fade))[0]
        if self.wake_read in ready:
            os.read(self.wake_read, 4096)
        if self.fd_in not in ready:
            return
        reports: list[str] = []
        pressed = read_keys(self.fd_in, reports)
        if reports and theme_reports(reports, self.answers, self.fd_out):
            self.apply_theme()
            self.shown, self.dirty = [], True  # every row's colours changed
        for key in pressed:
            self.dirty = True
            self.send(_state.Mouse(key[1], key[2], key[3], key[4]) if isinstance(key, tuple) else _state.Key(key))
            if self.done:
                return

    def run(self) -> None:
        with full_screen(self.fd_in, self.fd_out, self.answers, _common.MARKS["legacy"][0]):
            self.apply_theme()
            self.load_model()
            self.news.request("news")
            with self.resizes():
                self.loop()

    def should_reload(self) -> bool:
        """True when a newer installed release can seamlessly replace this process via os.execve: idle (no open modal,
        no in-flight action), running from an installed entry point, and not already reloaded from this digest."""
        if os.environ.get("GODFATHER_NO_AUTO_RELOAD"):
            return False
        if not _common.stale_install(self.state.model):
            return False
        if self.state.ui.modal is not None or self.state.acting:
            return False
        running = _version.running_source()
        if not running or running == self.reloaded_from:
            return False
        return bool(self.reload_entry and Path(self.reload_entry).is_file())

    def loop(self) -> None:
        while not self.done:
            self.take()
            if self.should_reload():
                self.reload_requested = True
                self.done = True
                break
            loading = self.draw()
            self.read(0.1 if loading else 0.25)


# A frame as one synchronized update (fathers#143): the terminal paints it whole; one without mode 2026 ignores both
SYNC_ON, SYNC_OFF = b"\x1b[?2026h", b"\x1b[?2026l"


def terminal_size(fd: int) -> os.terminal_size:
    return os.get_terminal_size(fd)


ACTOR = f"godfather/{_version.VERSION}"  # GODFATHER_ACTOR for every action (SPEC 24)
TOOL_DEBOUNCE = 0.25  # seconds after a tool's event before its snapshot is polled (SPEC 9)
UNLEASED_EVERY = 5.0  # seconds between looks at the machine's processes while unleased load is high (fathers#203)
WINDOWSERVER_EVERY = 180.0  # seconds between macOS WindowServer Mach port samples
WINDOWSERVER_MAX_MISSES = 3  # consecutive misses before clearing the last good WindowServer port count
RELOAD_FROM_ENV = "GODFATHER_RELOADED_FROM"
RESUME_PAGE_ENV = "GODFATHER_RESUME_PAGE"


def dashboard_live(interval: float, theme: str = _theme.DEFAULT_MODE, screen: Screen | None = None) -> None:
    entry = sys.argv[0] if sys.argv else None
    live = Live(sys.stdin.fileno(), sys.stdout.fileno(), screen or Screen(), interval, theme, reload_entry=entry)
    try:
        live.run()
    finally:
        live.close()
    if live.reload_requested and live.reload_entry:
        env = dict(os.environ)
        running = _version.running_source()
        if running:
            env[RELOAD_FROM_ENV] = running
        if live.state.ui.page != "overview":
            env[RESUME_PAGE_ENV] = live.state.ui.page
        os.execve(sys.executable, [sys.executable, live.reload_entry, *sys.argv[1:]], env)


def terminal_marks(ascii_only: bool, answers: _theme.Answers) -> _common.Marks:
    """The marks this terminal draws: ASCII without UTF-8; 👨‍🦳 is one glyph where the cursor ended two cells on
    (column 3), and without an answer it is assumed to be."""
    return _common.marks_for(ascii_only, joined=answers.column in (None, 3))


def theme_reports(reports: list[str], answers: _theme.Answers, fd_out: int) -> bool:
    """Takes what the terminal reported; True when a colour or the width of 👨‍🦳 changed: everything is drawn
    again. A colour-scheme change notification (mode 2031) asks for the colours again: their answers arrive with
    later keys. A width reply later than ask() waited for (a slow link) still picks the glyph (#15): the marks
    follow `answers` (Live.marks())."""
    changed = False
    for report in reports:
        column = answers.column
        changed = answers.feed(report) or changed
        if answers.column != column:
            changed = True
        if _theme.SCHEME_REPLY.match(report):
            os.write(fd_out, _theme.QUERY)
    return changed



def once(width: int | None, height: int | None, colour: bool | None, interval: float,
         theme: _theme.Theme | None = None, page: str = "overview") -> int:
    """One frame of the overview, as `slotfather dashboard --once` printed it, in `theme`; or of a page (fathers#85),
    with the row the first request links to selected, else its first row. A page whose tool is absent is the
    overview, as its key would leave it."""
    theme = theme if theme is not None else _theme.from_environment()
    with Screen() as screen:
        model, error = screen.load()
        items: list[Request] = (model["holders"] + model["waiters"]) if model else []
        tools = {name: screen.load_tool(name) for name in TOOL_ADAPTERS}
        cwd = None
        if model:
            _entries.dashboard_colours(model, {}, theme.holders())
            if items:
                cwd = _sources.process_cwd(items[0]["pid"]) if items[0]["kind"] != "waiting" else None
                lanes = screen.clients["lanefather"].state()
                if _lanefather.lane_of(items[0], lanes.snapshot, cwd) is None:
                    _details.enrich_details(
                        items[0],
                        lanes.capabilities,
                        executable=lanes.executable,
                        cache=screen.show_cache,
                    )
        state = _reducer.open_page(_state.settle(_state.AppState(model=model, tools=tools), 0.0)[0], page)
        ascii_only = "utf" not in (sys.stdout.encoding or "").lower()
        size_now = shutil.get_terminal_size((120, 40))
        canvas = Canvas(width or size_now.columns, height or size_now.lines, theme, _common.marks_for(ascii_only))
        canvas.focus = state.ui.focus
        page_row = _state.page_index(state, state.ui.page) if state.ui.page != "overview" else None
        _overview.dashboard_draw(canvas, model, error=error, cwd=cwd, notice=screen.notice(),
                                 moment=datetime.datetime.now(datetime.UTC), tools=tools, page=state.ui.page,
                                 page_row=page_row)
    tty = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    print(canvas.render(colour if colour is not None else tty, ascii_only))
    return 1 if model is None else 0  # the frame says why: no tool, no contract, or a failed snapshot


def event_text(event: _events.Event, tag: str) -> str:
    """One `godfather events` line: the local time, the source tag, the kind, the subject's label or id and the
    one-line detail EVENTS shows. The validator let no control character through; none is printed."""
    shown = _events.shown(event)  # the detail EVENTS shows (fathers#84), from the event's fields
    detail = "".join(text for text, _ in shown.detail)
    fields = [event.when.astimezone().strftime("%Y-%m-%d %H:%M:%S"), f"{tag:<4}", f"{event.kind:<22}",
              shown.label or _events.subject_label(event), detail]
    return _events.CONTROL.sub(" ", "  ".join(field for field in fields if field).rstrip())


def split_options(argv: list[str], value_options: frozenset[str]) -> list[str]:
    """`--opt=value` as `--opt value` (docs/cli.md) for value-taking options, stopping at `--`."""
    found: list[str] = []
    for index, arg in enumerate(argv):
        if arg == "--":
            found.extend(argv[index:])
            break
        if arg.startswith("--") and "=" in arg:
            name, value = arg.split("=", 1)
            if name in value_options:
                found.extend((name, value))
                continue
        found.append(arg)
    return found


EVENTS_VALUE_OPTIONS = frozenset({"--source"})
COMMAND_VALUE_OPTIONS = frozenset({"--interval", "--width", "--height", "--page"})


def events_command(argv: list[str]) -> int:
    """`godfather events [--source NAME]... [--follow] [--json]`: every present source's events merged, newest last;
    --follow keeps printing what the logs gain (checked every 250 ms), --json prints the lines as read. An absent
    source is left out; a present one that is unsupported is named on stderr. Never in colour."""
    argv = split_options(argv, EVENTS_VALUE_OPTIONS)
    names: list[str] = []
    follow = as_json = False
    while argv:
        if argv[0] == "--":
            if len(argv) > 1:
                raise UsageError(f"events: unexpected argument {argv[1]!r}", "events")
            break
        if argv[0] == "--source":
            if len(argv) < 2:
                raise UsageError("--source requires a value", "events")
            source = "spawnfather" if argv[1] == "junkfather" else argv[1]
            if source not in _sources.TOOLS:
                raise UsageError(f"--source takes {', '.join(_sources.TOOLS)}, not {argv[1]!r}", "events")
            names, argv = names + [source], argv[2:]
        elif argv[0] == "--follow":
            follow, argv = True, argv[1:]
        elif argv[0] == "--json":
            as_json, argv = True, argv[1:]
        elif argv[0] in ("--help", "-h"):
            print(EVENTS_USAGE)
            return 0
        else:
            raise UsageError(f"events: unknown argument {argv[0]!r}", "events")
    runner = _sources.default_runner()
    feed: _events.Feed = _events.Feed()
    tags: dict[str, str] = {}
    for name in [tool for tool in _sources.TOOLS if not names or tool in names]:
        state = ToolClient(name, ALL_ADAPTERS[name], runner=runner).discover()
        if state.state == "absent":
            continue
        if not state.event_log:
            say("godfather", state.event_problem or f"{name}: no event log")
            continue
        tags[name] = state.tag
        feed.follow(name, str(runner.event_log(name, state.event_log)))

    def show(found: list[_events.Event]) -> None:
        for event in found:
            print(event.line if as_json else event_text(event, tags[event.source]), flush=follow)

    try:
        show(feed.poll())
        while follow:
            time.sleep(_events.POLL)
            show(feed.poll())
    except KeyboardInterrupt:
        pass
    except BrokenPipeError:  # `godfather events | head`
        with contextlib.suppress(OSError):  # the interpreter's own flush at exit then writes nowhere
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
            os.close(devnull)
    finally:
        feed.close()
    return 0


def command(argv: list[str]) -> int:
    if argv[:1] == ["events"]:
        return events_command(argv[1:])
    argv = split_options(argv, COMMAND_VALUE_OPTIONS)
    interval, run_once, colour, width, height, page = None, False, None, None, None, "overview"
    while argv:
        if argv[0] == "--":
            if len(argv) > 1:
                raise UsageError(f"unexpected argument {argv[1]!r}")
            break
        if argv[0] == "--once":
            run_once, argv = True, argv[1:]
        elif argv[0] == "--color":
            colour, argv = True, argv[1:]
        elif argv[0] in ("--version", "-V"):
            if run_once or colour is not None or interval is not None or width is not None or height is not None \
                    or page != "overview":
                raise UsageError(f"{argv[0]} cannot be combined with other options")
            if len(argv) > 1:
                raise UsageError(f"unexpected argument {argv[1]!r}")
            version_text = (
                _version.text(_version.running_identity())
                if _version.running_source()
                else f"godfather {_version.VERSION}"
            )
            print(version_text)
            return 0
        elif argv[0] in ("--help", "-h"):
            print(USAGE)
            return 0
        elif argv[0] == "--page":
            if len(argv) < 2:
                raise UsageError("--page requires a value")
            chosen = "spawns" if argv[1] == "processes" else argv[1]
            if chosen not in _state.PAGES:
                raise UsageError(f"--page takes {', '.join(_state.PAGES)}, not {argv[1]!r}")
            page, argv = chosen, argv[2:]
        elif argv[0] in ("--interval", "--width", "--height"):
            if len(argv) < 2:
                raise UsageError(f"{argv[0]} requires a value")
            try:
                value = float(argv[1])
            except ValueError:
                value = math.nan
            if argv[0] == "--interval":
                if not 0.1 <= value <= 60:
                    raise UsageError("--interval takes seconds from 0.1 to 60")
                interval = value
            elif not (value.is_integer() and 5 <= value <= 1000):
                raise UsageError(f"{argv[0]} takes a whole number of cells from 5 to 1000")
            elif argv[0] == "--width":
                width = int(value)
            else:
                height = int(value)
            argv = argv[2:]
        else:
            raise UsageError(f"unknown argument {argv[0]!r}")
    try:
        interval, theme = starting_choices(interval)
        resolved = _theme.from_environment(mode=theme)  # --once cannot ask the terminal: GODFATHER_TERMINAL_BG/_FG
    except ValueError as error:
        raise UsageError(str(error)) from None
    if run_once:
        return once(width, height, colour, interval, resolved, page)
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return refuse("godfather", Usage("the live view needs an interactive terminal; --once prints one frame"))
    with contextlib.suppress(KeyboardInterrupt):
        dashboard_live(interval, theme)
    return 0


def main(argv: list[str] | None = None) -> int:
    words = list(sys.argv[1:] if argv is None else argv)
    try:
        return command(words)
    except Refused as error:
        return refuse("godfather", error)
    except Exception as error:
        logged_traceback(words)
        detail = " ".join(str(error).split())
        summary = f"{type(error).__name__}: {detail}" if detail else type(error).__name__
        say("godfather", f"internal error: {summary}")
        return FAILED
