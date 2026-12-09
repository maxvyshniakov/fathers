"""TypedDict contracts for Slotfather's persisted entries, JSON status snapshots, dashboard block, and events.jsonl.

The entry contract lives in `entry.py` (re-exported here as `Entry`); `StatusSnapshot`, `StatusEntry`, `FullSnapshot`,
`DashboardBlock`, `DashboardRow`, `DashboardUnknown`, `DashboardEvent`, and `Event` (with per-kind `Details` in `KINDS`)
define the JSON wire shapes documented in `docs/api.md` and guarded by `tests/test_contract.py` (fathers#125).
"""
from __future__ import annotations

from typing import Any, TypedDict

from .entry import Entry

__all__ = [
    "KINDS",
    "Actor",
    "AdviseReply",
    "Blocker",
    "CapacityChanged",
    "DashboardBlock",
    "DashboardEvent",
    "DashboardRow",
    "DashboardUnknown",
    "Details",
    "Empty",
    "Entry",
    "Event",
    "FullSnapshot",
    "Granted",
    "HeadDropped",
    "Left",
    "LegacyEntry",
    "LockEnded",
    "OrderChanged",
    "Outlier",
    "OverCores",
    "Peer",
    "PidQuery",
    "ReapResumed",
    "ReapSkipped",
    "Reaped",
    "Released",
    "Reprioritized",
    "SessionEnded",
    "SessionRun",
    "StatusEntry",
    "StatusSnapshot",
    "Subject",
    "Swept",
    "Trend",
    "TruncatedDetails",
    "WaitReply",
    "WaitingLong",
    "YieldAsked",
    "Yielded",
]


class PidQuery(TypedDict):
    """`status --json --pid PID`'s `query` object: the queried PID and its live `ps -o lstart=` (None if gone)."""
    pid: int
    start: str | None


class _LegacyEntryBase(TypedDict):
    id: str
    lease: str
    state: str
    count: int
    label: str | None
    pid: int | None
    pgid: int | None
    tree: list[int]


class LegacyEntry(_LegacyEntryBase, total=False):
    """An active lease in an earlier queue directory during migration (`status --json` `legacy`)."""
    via: str


class _StatusEntryBase(TypedDict):
    id: str
    lease_id: str
    lease: str
    state: Any
    phase: str
    count: Any
    label: Any
    pid: Any
    pgid: int | None
    start: Any
    uid: int | None
    since: Any
    granted: Any
    cmd: Any
    cwd: Any
    meta: dict[str, str]
    tree: list[int]
    priority: str
    ticket: str | None
    yieldable: bool
    yields: int
    yield_asked: dict[str, Any] | None
    position: int | None
    idle_since: float | None
    effective_priority: str
    aged: bool
    reprioritized: str | None
    est_start: str | None
    head: bool
    reserved: str | None
    waited: int | None
    long_wait: bool
    memory_wait: str | None
    load_wait: str | None
    group_wait: str | None


class StatusEntry(_StatusEntryBase, total=False):
    """One item in `status --json`'s `entries` list (known holder, waiter, or unknown entry)."""
    min_count: int
    max_count: int
    lock: str
    session: dict[str, Any]
    expected: dict[str, Any] | None
    overrun: bool
    est_memory_mb: float
    est_memory_source: str
    blocked_by: list[dict[str, Any]]
    idle_slots: int
    gave_way: list[dict[str, Any]]
    unknown: str | None
    holds: int
    warning: str
    via: str


class _StatusSnapshotBase(TypedDict):
    v: int
    slots: int
    held: int
    free: int
    draining: int
    entries: list[StatusEntry]
    legacy: list[LegacyEntry]


class StatusSnapshot(_StatusSnapshotBase, total=False):
    """`slotfather status --json` top-level response (version 2)."""
    query: PidQuery
    lease_unknown: list[int]
    group_caps: dict[str, int]


class DashboardRow(TypedDict):
    """One row of `holders` or `waiters` in `status --json --full`'s `dashboard` block."""
    tree: list[list[Any]]
    cpu: float
    rss: int
    procs: int
    key: list[Any]
    kind: str
    count: int
    queue: str
    label: str
    pid: int | None
    cmd: str
    since: str | None
    meta: str
    context: dict[str, str]
    workdir: str
    priority: str
    ticket: str | None
    yieldable: bool
    yields: int
    asked: str
    asked_at: str | None
    idle_since: str | None
    served: str | None
    reprioritized: str | None
    est_start: str | None
    granted: str | None
    passable: bool
    all: bool
    est_memory_mb: float
    est_memory_source: str
    lock: str


class _DashboardEventBase(TypedDict):
    when: str
    verb: str
    count: int
    label: str
    pid: int
    delta: int
    detail: str


class DashboardEvent(_DashboardEventBase, total=False):
    """One recent event in `status --json --full`'s `dashboard.events` list."""
    state: str
    unsure: bool


class DashboardUnknown(TypedDict):
    """One unknown entry summary in `status --json --full`'s `dashboard.unknown` list."""
    id: str
    lease: str
    label: str
    pid: Any
    state: Any
    count: Any
    reason: str | None
    holds: int
    warning: str


class DashboardBlock(TypedDict):
    """`status --json --full`'s `dashboard` block (version 1)."""
    v: int
    directory: str
    slots: int
    saved: bool
    basis: dict[str, Any]
    cores: int
    averages: list[float]
    draining: int
    advice: dict[str, Any]
    holders: list[DashboardRow]
    waiters: list[DashboardRow]
    used: int
    free: int
    memory_block: str | None
    load_block: str | None
    memory_budget_block: str | None
    memory_budget_mb: float | None
    memory_expected_mb: float
    admission: int
    order: str
    start: str | None
    reserved: str | None
    limit: float
    memory: dict[str, Any]
    history: list[list[Any]]
    events: list[DashboardEvent]
    updated: str
    unknown: list[DashboardUnknown]
    overtake_window: float


class FullSnapshot(StatusSnapshot):
    """`slotfather status --json --full` top-level response."""
    host: str
    time: str
    dashboard: DashboardBlock


class _AdviseReplyBase(TypedDict):
    v: int
    jobs: int
    maximum: int
    exclusive: bool
    cores: int
    total: int
    cores_per_slot: float
    held: int
    waiting: bool
    free: int
    load: float
    load1: float
    load5: float
    load15: float
    unleased_load: float
    capacity: int
    run_estimate: float | None
    capacity_mode: str
    gib_per_slot: float | None
    gib_per_slot_source: str | None
    memory_gib: float | None
    recommended_gib_per_slot: float | None
    memory_budget_mb: float | None
    memory_expected_mb: float
    memory_short: str | None
    memory_level: str
    memory_free_pct: int | None
    swap_used_mb: float | None
    load_block: str | None
    memory_budget_block: str | None
    group_cap_block: str | None


class AdviseReply(_AdviseReplyBase, total=False):
    """`slotfather advise [--json]` response (version 1); `weight` is added by the CLI (`source`:
    `"declared"`, `"history"`, `"calibrated"`, or `"default"`)."""
    weight: dict[str, Any]


class _WaitReplyBase(TypedDict):
    v: int
    ready: bool
    matched: bool
    waited: float
    slots: int
    held: int
    waiting: int
    available: int


class WaitReply(_WaitReplyBase, total=False):
    """`slotfather wait --json` response (version 1); `reason` is present on timeout (`ready: False`)."""
    reason: str


# events.jsonl contracts (Godfather shared event schema v1)


class Subject(TypedDict, total=False):
    """What an event is about: `type` and `id` always (a request's id is its entry's name), the rest where known."""
    type: str
    id: str
    label: str
    lease_id: str
    pid: int


class Actor(TypedDict, total=False):
    """Who caused it: `type` always (process, tool), `pid`, and `name`, `lane` and `via` where they apply."""
    type: str
    pid: int
    name: str
    lane: str
    via: str


class Peer(TypedDict, total=False):
    """Another request an event names: the waiter a yield is for, or the lock a lease yields to wait for."""
    id: str | None
    label: str | None
    priority: str


class Granted(TypedDict, total=False):
    count: int
    min_count: int
    max_count: int
    priority: str
    waited: int | None
    served: str
    resumed: bool
    meta: dict[str, str]
    session: str | None


class Released(TypedDict, total=False):
    count: int
    exit: int | None
    ran: float | None
    cpu: float | None
    rss_peak_mb: float | None
    unknown: bool


class OverCores(TypedDict):
    """lease.over_cores (fathers#260): a released lease spent significant time or mean CPU at or above
    CORES_OVER * held_cores."""
    count: int
    cores_held: float
    cores_mean: float
    cores_peak: float
    over_seconds: float


class Left(TypedDict, total=False):
    count: int
    gave_up_after: float | None
    reason: str


class Reaped(TypedDict):
    count: int | None
    ran: float | None
    waited: float | None
    reason: str


Reprioritized = TypedDict("Reprioritized", {"from": str, "to": str, "state": str | None})  # `from`: a keyword


class WaitingLong(TypedDict, total=False):
    waited: int
    est_start: str | None
    behind: dict[str, int]
    priority: str
    aged: bool


YieldAsked = TypedDict("YieldAsked", {"count": int, "for": Peer, "by_hand": bool}, total=False)  # `for`: a keyword


class Yielded(TypedDict, total=False):
    count: int
    to: Peer
    lock: str  # a lease that yields while its command waits on a lock (fathers#159)
    yields: int


class Blocker(TypedDict):
    id: str | None
    label: str | None
    pid: int | None


class HeadDropped(TypedDict):
    """request.head_dropped (fathers#160): a head gave way, `late` seconds past its reserved start, to the leases
    with no end estimate that hold its slots."""
    count: int
    late: int
    blocked_by: list[Blocker]


class LockEnded(TypedDict):
    """lease.lock_ended (fathers#159): a lease's wait for a lock is over: "took", "stopped", "resumed" (work went on
    under the lease) or "gone" (its waiter died); `yielded`: it had given up its slots; `waited`: seconds, if so."""
    lock: str
    why: str
    yielded: bool
    waited: int | None


class Empty(TypedDict):
    """An event whose subject says it all (lease.yield_withdrawn)."""


class CapacityChanged(TypedDict):
    saved: Any  # what capacity.json now holds, or None after a reset
    mode: str
    slots: int


class OrderChanged(TypedDict, total=False):
    saved: Any  # what order.json now holds
    reset: bool


Swept = TypedDict("Swept", {"action": str, "class": str, "kind": str, "age": int, "processes": int, "cmd": str})


class SessionRun(TypedDict, total=False):
    session: str
    run: Any


class SessionEnded(TypedDict):
    reason: str
    runs: int
    busy: Any
    held: int


class Outlier(TypedDict):
    lease_id: str | None
    ran: float
    p50: float
    p90: float
    ended: str | None
    later: list[float]


class Trend(TypedDict, total=False):
    verdict: str
    p50_recent: float | None
    p50_before: float | None
    ratio: float | None
    recent: int
    before: int
    plan_change: Any
    why: str | None


class ReapSkipped(TypedDict):
    reason: str


class ReapResumed(TypedDict):
    after: str


class TruncatedDetails(TypedDict):
    truncated: bool


Details = (Granted | Released | OverCores | Left | Reaped | Reprioritized | WaitingLong | YieldAsked | Yielded | Empty
           | CapacityChanged | OrderChanged | Swept | SessionRun | SessionEnded | Outlier | Trend | ReapSkipped
           | ReapResumed | HeadDropped | LockEnded)


class _EventBase(TypedDict):
    v: int
    time: str
    host: str
    source: str
    kind: str
    subject: Subject
    actor: Actor
    details: Details | TruncatedDetails | dict[str, Any]


class Event(_EventBase, total=False):
    """One JSON line in `events.jsonl` (Godfather shared event schema version 1)."""
    level: str


# The event-kind table: each kind this writer emits, with the shape of its details (godfather/docs/events.md).
KINDS: dict[str, type] = {
    "lease.granted": Granted, "lease.released": Released, "lease.over_cores": OverCores,
    "request.left": Left, "lease.reaped": Reaped,
    "request.reaped": Reaped, "request.reprioritized": Reprioritized, "request.waiting_long": WaitingLong,
    "lease.yield_asked": YieldAsked, "lease.yield_withdrawn": Empty, "lease.yielded": Yielded,
    "lease.lock_ended": LockEnded,
    "capacity.changed": CapacityChanged, "order.changed": OrderChanged, "process.swept": Swept,
    "session.run_started": SessionRun, "session.run_ended": SessionRun, "session.ended": SessionEnded,
    "request.head_dropped": HeadDropped, "run.outlier": Outlier, "run.trend": Trend,
    "reap.skipped": ReapSkipped, "reap.resumed": ReapResumed,
}
