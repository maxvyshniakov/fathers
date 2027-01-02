"""The snapshot model (fathers#142): what each adapter builds from its tool's snapshot, typed. An adapter checks a
snapshot once, when it decodes it: unknown keys are ignored, a missing optional one takes its documented default, and
a missing required one (`missing()`) is the source's notice, as an unknown version is, never a KeyError at draw time.
Past the adapter the screen reads these shapes and nothing else of the tools' JSON.

Python 3.9 has no NotRequired: a shape's optional keys are a `total=False` subclass of its required ones."""
from __future__ import annotations

from collections.abc import Mapping
import datetime
from typing import Any, Literal, TypedDict

Moment = datetime.datetime | None
TreeRow = tuple[int, float, int, str]  # pid, cpu %, rss KB, name
PsRow = tuple[int, int, float, int, str]  # pid, parent pid, cpu %, rss KB, name: a row of `ps` (fathers#203)


def missing(raw: Mapping[str, Any], required: tuple[str, ...]) -> str | None:
    """The first of `required` that `raw` lacks or holds as null, None when it has them all."""
    return next((key for key in required if raw.get(key) is None), None)


# Slotfather: `status --json --full` (docs/contracts/slotfather.md)

class Expected(TypedDict):
    """A run type's expected run time (fathers#106)."""
    key: str
    p50: float
    p90: float
    runs: int
    fallback: bool


class _Request(TypedDict):
    key: Any  # the lease id, else (pid, since) from an older Slotfather: the row's identity
    kind: str  # held · legacy · waiting
    count: int
    pid: int
    procs: int
    yields: int
    cpu: float | None
    rss: int
    tree: list[TreeRow]
    queue: str
    label: str
    cmd: str
    meta: str
    workdir: str
    asked: str
    context: dict[str, Any]
    priority: str
    since: Moment
    granted: Moment
    asked_at: Moment
    idle_since: Moment
    est_start: Moment
    lease_id: str | None
    expected: Expected | None
    overrun: bool
    start: str | None
    style: str  # the holder colour, the app's: `legacy` and `text` until it assigns one


class Request(_Request, total=False):
    """A QUEUE row: a running lease or a waiting request."""
    ticket: str | None
    lock: str  # the lock this lease waits on, if any
    served: str | None
    reprioritized: str | None
    yieldable: bool
    passable: bool
    all: bool
    lane: Any  # the lane summary DETAILS fetched for it
    uid: int  # the holder's uid, where Slotfather gives it


# The keys a request must carry in the snapshot; the others have defaults (docs/contracts/slotfather.md, item)
REQUEST_REQUIRED = ("kind", "count", "pid", "procs", "yields", "rss")

HistoryStep = tuple[datetime.datetime, datetime.datetime, int]  # held slots from start to end


class _Dashboard(TypedDict):
    v: int
    directory: str
    slots: int
    cores: int
    saved: bool
    basis: dict[str, Any]
    averages: tuple[float, ...]
    draining: int
    advice: dict[str, Any]
    holders: list[Request]
    waiters: list[Request]
    used: int
    free: int
    memory_block: str | None
    admission: int | None
    order: str
    start: Moment
    reserved: Moment
    limit: float
    memory: dict[str, Any]
    history: list[HistoryStep]
    events: list[dict[str, Any]]
    updated: datetime.datetime
    overtake_window: float
    host: str | None


class Dashboard(_Dashboard, total=False):
    """The overview's model: Slotfather's dashboard block decoded, plus what the app adds each load."""
    installed: Any
    sources: list[tuple[str, str]]
    events_skipped: dict[str, dict[str, int]]  # lines skipped per source and why
    fresh_sources: list[str]
    uid: int
    actions: list[str]
    events_note: str
    stale_since: datetime.datetime
    history_window: float  # the chart's span, set only by the demo scene and its goldens
    unleased_top: list[TreeRow]  # MACHINE's top processes outside leases while unleased load is high (fathers#203)
    windowserver_ports: int | None  # macOS WindowServer Mach port count; None on other platforms or on error
    # fathers#206: why CPU load or the expected-peak memory budget holds new leases beside running ones; the adapter
    # always sets them (None from an older Slotfather), models drawn by tests and the demo may leave them out
    load_block: str | None
    memory_budget_block: str | None


DASHBOARD_REQUIRED = ("slots", "cores", "used", "free", "advice", "memory", "overtake_window")
ADVICE_REQUIRED = ("unleased_load",)  # what MACHINE's border reads of `advice`


# Lanefather: `lanefather status --json` (docs/contracts/lanefather.md); a missing field reads as empty

LaneKey = tuple[str, str]  # (the project's state directory, the lane id)


class Ticket(TypedDict):
    number: str | None
    url: str | None


class Receipt(TypedDict):
    status: str
    tree_match: bool | None
    path: str | None


class Review(TypedDict):
    status: str
    open: int
    findings: int


class Lane(TypedDict):
    id: str
    key: LaneKey
    project: str
    state_dir: str
    repository: str | None
    checkout: str | None  # its project's main checkout: the project a Spawnfather lane owner names
    status: str
    ticket: Ticket
    branch: str | None
    base: str | None
    worktree: str | None
    claims: list[str]
    after: list[str]
    created: Moment
    receipt: Receipt
    post_merge: str | None
    review: Review
    logs: dict[str, str]
    outcome: Any


class Gate(TypedDict):
    status: str | None
    sha: str | None
    at: Moment


class FullRun(TypedDict):
    """The full run in the background: its newest result (green, unstable or red), or why its state is unreadable."""
    status: str | None
    error: str | None


class _Project(TypedDict):
    project: str
    state_dir: str
    repository: str | None
    checkout: str | None  # its main checkout's real path (Lanefather `checkout`); None from an older Lanefather
    lanes: list[Lane]


class Project(_Project, total=False):
    """A registered project: its lanes, or the error that kept them from being read."""
    error: str
    cap: int | None
    active: int
    planned: int
    gate: Gate | None
    full_run: FullRun | None  # None where there never was one, and from an older Lanefather


class Lanes(TypedDict):
    time: Moment
    projects: list[Project]


class LaneRow(Lane):
    """A lane as a LANES row."""
    kind: Literal["lane"]


class ProjectRow(TypedDict):
    """A project as LANES' unselectable heading row."""
    kind: Literal["project"]
    project: str
    state_dir: str
    error: str | None
    active: int
    cap: int | None
    count: int


LaneTableRow = ProjectRow | LaneRow


# Spawnfather: `spawnfather status --json` (docs/contracts/spawnfather.md); a missing field reads as empty

class Resource(TypedDict):
    kind: str | None
    id: str | None
    name: str | None


class Entry(TypedDict):
    """An owned entry."""
    id: str
    key: tuple[str, str]  # ("entry", id)
    kind: Literal["entry"]
    phase: str
    owner: str
    session: str | None
    agent: str | None
    lane: str | None
    owner_kind: str | None  # claude · codex · shell · lane; None from an older Spawnfather
    lane_project: str | None  # a lane owner's project (its main checkout), or a tagged entry's lane's
    owner_alive: bool | None
    age: float
    ttl: float | None
    ttl_left: float
    no_ttl: bool
    keep: str | None
    pid: int | None
    pgid: int | None
    processes: int | None
    label: str | None
    mode: str | None
    cwd: str | None
    argv: list[str]
    log: str | None
    resource: Resource | None
    state: str  # running · orphan · expired


class Unowned(TypedDict):
    """A process the last sweep found that no entry owns."""
    kind: Literal["unowned"]
    key: tuple[str, int, str]  # ("pid", pid, start)
    pid: int
    start: str
    cmd: str
    cwd: str | None
    root: str | None
    why: str
    age: float | None
    alive: bool | None


class UnownedResource(TypedDict):
    """A resource the last sweep found that no entry owns (a worktree, a browser session)."""
    kind: Literal["resource"]
    key: tuple[str, str, str]  # ("resource", kind, id)
    resource_kind: str
    id: str
    name: str | None
    why: str
    branch: str | None
    repo: str | None
    age: float | None
    size: float | None


class Separator(TypedDict):
    """SPAWNS' unselectable heading row for a sweep section."""
    kind: Literal["separator"]
    label: str


ProcessRow = Entry | Unowned | UnownedResource
ProcessTableRow = Entry | Separator | Unowned | UnownedResource


class Sweep(TypedDict):
    time: str | None
    result: Any


class Processes(TypedDict):
    time: Moment
    entries: list[Entry]
    unowned: list[Unowned]
    unowned_resources: list[UnownedResource]
    sweep: Sweep
    errors: list[str]


# Tokenfather: `tokenfather status --json` (tokenfather/report.py build_status)

class TokenToday(TypedDict):
    day: str
    requests: int
    weighted_units: float
    input_tokens: int
    output_tokens: int
    cache_read_pct: float
    cache_misses: int


class TokenLane(TypedDict):
    project: str
    lane_id: str
    requests: int
    weighted_units: float
    output_tokens: int
    cache_misses: int


class TokenUsage(TypedDict):
    v: int
    today: TokenToday
    lanes: list[TokenLane]
