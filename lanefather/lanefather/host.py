"""The machine: the lane cap, disk and load, and how many jobs a verify run takes.

The lane cap is a lane per 2 cores and per 4 GB of physical memory beyond 8 GB, whichever is fewer (#572); a project's
`[admission] cap` and above it LANEFATHER_CAP override it, and start logs the cap with its source. It counts one
repository's lanes (fathers#149); LANEFATHER_GLOBAL_CAP, when set, caps every project's together.
Load is advisory at registration (fathers#172). With LANEFATHER_LOAD_THROTTLE=1, each verify run waits until load15
is at or below 1.5 times the core count, for at most LANEFATHER_LOAD_WAIT seconds (#572).
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, replace
import os
from pathlib import Path
import shutil
import sys
import time
from typing import Any

from . import config, journal, lifecycle, settings, slots, state

# A lane per CORES_PER_LANE cores and per LANE_MEMORY_GB of the memory left after MEMORY_RESERVE_GB for the system
# and the owner's apps. 12 cores and 32 GB give 6.
CORES_PER_LANE = 2
LANE_MEMORY_GB = 4
MEMORY_RESERVE_GB = 8
# The free-disk floor under which start refuses a lane (fathers#157): a reserve for the system (swap, APFS
# snapshots) and the lane cap times the largest lane of recent ones, in decimal GB. The machine setting
# host.min_disk_gb sets it, and LANEFATHER_MIN_DISK_GB above that (fathers#163).
DISK_RESERVE_GB = 40.0
DEFAULT_LANE_PEAK_GB = 3.0
RECENT_LANES = 20
LOAD_FACTOR = 1.5
SMOKE_MAX_JOBS = 3
FALLBACK_JOBS = 2
GATE_MIN_JOBS = 2
GATE_MAX_JOBS = 4
# A lane check's default opportunistic ceiling: up to 4 slots when free via slot-range (minimum=1 so it never blocks
# waiting for extra slots and scales down when peer lanes are active), or higher when a selected step declares a
# [checks.min_slots] floor (fathers#173).
CHECK_MAX_JOBS = 4
DEFAULT_LOAD_WAIT = 3600.0
DEFAULT_LOAD_POLL = 30.0


def machine_cores(project: config.Config | None = None) -> int:
    """The core count; LANEFATHER_CORES stands in for it in tests."""
    stub = (project or config.DEFAULT).env("CORES")
    return int(stub) if stub and stub.isdigit() and int(stub) > 0 else os.cpu_count() or 1


def machine_memory_gb(project: config.Config | None = None) -> float:
    """Physical memory in GB; LANEFATHER_MEMORY_GB stands in for it in tests. macOS keeps its free page count near
    zero (the page cache holds the rest), so the cap counts the physical memory less a reserve."""
    stub = (project or config.DEFAULT).env("MEMORY_GB")
    if stub:
        with contextlib.suppress(ValueError):
            return float(stub)
    try:
        return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / 2**30
    except (OSError, ValueError):
        return 0.0


def derived_cap(cores: int, memory_gb: float) -> int:
    return max(1, min(cores // CORES_PER_LANE, int((memory_gb - MEMORY_RESERVE_GB) // LANE_MEMORY_GB)))


def positive(raw: str) -> int | None:
    """A cap setting's value: a positive whole number in decimal digits, spaces around it allowed; else None."""
    text = raw.strip()
    try:
        value = int(text) if text.isdecimal() else 0
    except ValueError:
        return None
    return value if value > 0 else None


def bad_setting(found: tuple[str, str], then: str, *, prog: str = "lanefather") -> None:
    """Warn of a cap setting that is set but not a positive whole number, and say what applies instead."""
    print(f"{prog}: warning: {found[0]}={found[1]!r} is not a positive whole number; {then}", file=sys.stderr)


def lane_cap(project: config.Config | None = None) -> tuple[int, str]:
    """A repository's lane cap and where it comes from, first set wins: LANEFATHER_CAP, which the owner may raise
    for a stretch and every start logs (exported, it overrides every project's cap); the project's `[admission]
    cap`; the machine's derived cap. It counts the planned and active lanes of one repository (fathers#149). An
    invalid value warns and falls back to the next, so a typo does not stop every run (#454)."""
    cfg = project or config.DEFAULT
    cores, memory = machine_cores(cfg), machine_memory_gb(cfg)
    derived = derived_cap(cores, memory)
    found = cfg.lookup("CAP")
    explicit = positive(found[1]) if found else None
    if found and explicit:
        return explicit, f"{found[0]} override; derived: {derived}"
    cap, source = ((cfg.lane_cap, f"{config.CONFIG_NAME} [admission] cap; derived: {derived}")
                   if cfg.lane_cap else (derived, f"derived from {cores} cores and {memory:.0f} GB of memory"))
    if found and found[1]:
        bad_setting(found, f"the cap is {cap}", prog=cfg.command)
    return cap, source


def cap_override(project: config.Config) -> tuple[str, str] | None:
    """The variable and raw value of the cap's explicit setting, else the project's `[admission] cap`: what the
    Slotfather lifetime query applies over its derived cap. An invalid LANEFATHER_CAP falls back to the project's
    cap when it has one, as lane_cap does; without one Slotfather gets the raw value and keeps its derived cap."""
    found = project.lookup("CAP")
    if not project.lane_cap or (found and positive(found[1])):
        return found
    if found and found[1]:
        bad_setting(found, f"the cap is {project.lane_cap}", prog=project.command)
    return f"{config.CONFIG_NAME} [admission] cap", str(project.lane_cap)


def global_cap(project: config.Config | None = None) -> tuple[int, str] | None:
    """The global ceiling over every project's planned and active lanes in the state directory, and its variable:
    only LANEFATHER_GLOBAL_CAP sets one (fathers#149). An invalid value warns and sets none."""
    found = (project or config.DEFAULT).lookup("GLOBAL_CAP")
    if not found or not found[1]:
        return None
    ceiling = positive(found[1])
    if ceiling:
        return ceiling, found[0]
    bad_setting(found, "no global ceiling")
    return None


def load15(project: config.Config | None = None) -> float:
    """The 15-minute load average; LANEFATHER_LOAD15 stands in for it in tests."""
    stub = (project or config.DEFAULT).env("LOAD15")
    return float(stub) if stub else os.getloadavg()[2]


def disk_free_gb(project: config.Config | None = None) -> float:
    disk = (project or config.DEFAULT).env("DISK_FREE_GB")
    return float(disk) if disk else shutil.disk_usage(Path.home()).free / 1e9


@dataclass(frozen=True)
class Floor:
    """The free disk start needs, in decimal GB, how it was reached, and the derived floor beside it."""
    gb: float
    reserve: float = DISK_RESERVE_GB
    cap: int = 0
    peak: float = DEFAULT_LANE_PEAK_GB
    source: str = "derived"
    # Why the cap start applies is unknown (Slotfather, its provider, did not answer), when it is: `cap` is then
    # the local derived cap standing in for it (fathers#163).
    cap_unknown: str = ""

    def derivation(self) -> str:
        """The derived floor and its terms, whatever sets the floor: 49 GB (10^9) = 40 reserve + 3 x 3.0 GB lane
        peak; with the cap unknown, which local cap stands in and why."""
        terms = (f"{self.reserve + self.cap * self.peak:.0f} GB (10^9) = {self.reserve:.0f} reserve + {self.cap} x "
                 f"{self.peak:.1f} GB lane peak")
        return f"cap unknown ({self.cap_unknown}); local cap {self.cap} gives {terms}" if self.cap_unknown else terms

    def words(self) -> str:
        return self.derivation() if self.source == "derived" else f"{self.gb:g} GB (10^9; {self.source})"


def lane_peak_gb(records: list[dict[str, Any]]) -> float:
    """The largest lane of the RECENT_LANES last done ones: what done freed of it (worktree, build directories,
    scratch); DEFAULT_LANE_PEAK_GB before any lane is done."""
    done = sorted((r for r in records if lifecycle.finished(r) and isinstance(r.get("freed_bytes"), int)),
                  key=lambda r: str(r.get("done") or ""), reverse=True)[:RECENT_LANES]
    sizes = [r["freed_bytes"] / 1e9 for r in done if r["freed_bytes"] > 0]
    return max(sizes) if sizes else DEFAULT_LANE_PEAK_GB


def disk_floor(project: config.Config, cap: int, records: list[dict[str, Any]], cap_unknown: str = "") -> Floor:
    """The free-disk floor for a repository whose lane cap is `cap`, first set wins (fathers#163):
    LANEFATHER_MIN_DISK_GB, the machine setting host.min_disk_gb, the derived reserve + cap x lane peak
    (fathers#157). Either setting takes auto (or 0) for the derived floor; an invalid variable warns and the next
    applies."""
    peak = lane_peak_gb(records)
    derived = Floor(DISK_RESERVE_GB + cap * peak, DISK_RESERVE_GB, cap, peak, cap_unknown=cap_unknown)
    knob = settings.BY_KEY[settings.MIN_DISK]
    found = project.lookup("MIN_DISK_GB")
    if found and found[1].strip():
        try:
            value = settings.parse(knob, found[1], environment=True)
        except settings.SettingError:
            print(f"{project.command}: warning: {found[0]}={found[1]!r} is not auto or a positive number of GB; "
                  f"the floor is {settings.MIN_DISK} or derived", file=sys.stderr)
        else:
            return replace(derived, gb=value, source=found[0]) if value else derived
    saved = settings.value(settings.MIN_DISK)
    return replace(derived, gb=saved, source=f"lanefather settings {settings.MIN_DISK}") if saved else derived


def host(project: config.Config | None = None) -> dict[str, Any]:
    return {"disk_free_gb": disk_free_gb(project),
            "load15": load15(project), "cores": machine_cores(project)}


def load_limit(cores: int) -> float:
    """The local load threshold for registration advice and the optional verify throttle."""
    return LOAD_FACTOR * cores


def host_fields(info: dict[str, Any]) -> str:
    """The host snapshot in ledger lines, which orchestration metrics read for disk and load peaks."""
    return f"disk_free_gb={info['disk_free_gb']:.0f} load15={info['load15']:.1f} cores={info['cores']}"


def host_line(info: dict[str, Any], floor: Floor) -> str:
    limit = info["load_limit"] if "load_limit" in info else load_limit(info["cores"])
    return (f"disk free {info['disk_free_gb']:.0f} GB (minimum {floor.gb:.0f} GB); load15 {info['load15']:.1f} on "
            f"{info['cores']} cores (advisory limit {limit:.1f})")


def jobs_decision(info: dict[str, Any], maximum: int, exclusive: bool = False) -> dict[str, Any]:
    """verify --jobs for a run, and why: `slotfather advise --max <maximum>` (#599, #619), which takes out the cores
    of load that no lease explains and, without --exclusive, the slots others hold. Without an answer (slotfather
    is not installed or failed), FALLBACK_JOBS, recording why. `info` is the host snapshot of the caller."""
    del info  # the snapshot the caller logs; slotfather reads the load itself
    try:
        return slots.advise(maximum, exclusive)
    except Exception as error:
        return {"jobs": min(FALLBACK_JOBS, maximum), "fallback": f"{type(error).__name__}: {error}"}


def post_merge_jobs(
    info: dict[str, Any], minimum: int = 1, min_for: list[str] | None = None,
) -> dict[str, Any]:
    """The post-merge smoke runs beside the lanes' checks: at most SMOKE_MAX_JOBS (or `minimum` when a selected step
    declares a higher `[checks.min_slots]` floor, matching `check_jobs`). Sized like a lane check (fathers#255): with
    Slotfather's `slot-range`, it queues for `minimum..max(SMOKE_MAX_JOBS, minimum)` and takes whatever is free when
    the lease is granted, rather than the advice of a busy moment at launch pinning it to one slot for its whole
    run; without it, the advice applies and honours `minimum`."""
    return ranged_jobs(info, max(SMOKE_MAX_JOBS, minimum), minimum, min_for)


def gate_jobs(info: dict[str, Any]) -> dict[str, Any]:
    """The batch gate is an ordinary full gate (#610): at most GATE_MAX_JOBS, and at least GATE_MIN_JOBS on a
    multi-slot machine (fathers#257) so transient peer leases do not freeze an hour-long promote at `--jobs 1`
    instead of waiting briefly at `interactive` priority for a second slot."""
    return ranged_jobs(info, GATE_MAX_JOBS, minimum=GATE_MIN_JOBS)


def check_jobs(info: dict[str, Any], minimum: int = 1, min_for: list[str] | None = None) -> dict[str, Any]:
    """A lane check shares the machine like the batch gate: at most CHECK_MAX_JOBS (or `minimum` when a selected
    step declares a higher slot floor, fathers#173)."""
    return ranged_jobs(info, max(CHECK_MAX_JOBS, minimum), minimum, min_for)


def ranged_jobs(info: dict[str, Any], maximum: int, minimum: int = 1,
                min_for: list[str] | None = None) -> dict[str, Any]:
    """A run sized at grant time: when Slotfather advertises `slot-range` (fathers#43), pass the maximum and let the
    verifier queue for `minimum-maximum` so the grant takes whatever is free then; otherwise size from `advise` and
    honour `minimum`."""
    decision = jobs_decision(info, maximum)
    raw_total = decision.get("slots") if type(decision.get("slots")) is int else decision.get("total")
    total_slots = raw_total if type(raw_total) is int and raw_total > 0 else None
    memory_level = decision.get("memory_level")
    if slots.supports_range() and "fallback" not in decision:
        effective_max = min(maximum, total_slots) if total_slots is not None else maximum
        effective_min = min(minimum, effective_max)
        if memory_level == "short":
            effective_max = effective_min
        elif memory_level == "warning":
            effective_max = max(effective_min, min(effective_max, 2))
        extra: dict[str, Any] = {"min_jobs": effective_min, "slot_range": True}
        if minimum > 1:
            extra["min_slots"] = effective_min
            if min_for:
                extra["min_slots_for"] = list(min_for)
        if decision["jobs"] != effective_max:
            return dict(decision, advised_jobs=decision["jobs"], jobs=effective_max, **extra)
        return dict(decision, **extra)
    if minimum > 1:
        effective = min(minimum, total_slots) if total_slots is not None else minimum
        extra = {"min_slots": effective, **({"min_slots_for": list(min_for)} if min_for else {})}
        if decision["jobs"] < effective:
            decision = dict(decision, advised_jobs=decision["jobs"], jobs=effective, **extra)
        else:
            decision = dict(decision, **extra)
    return decision


def given_jobs(jobs: int, option: str) -> dict[str, Any]:
    return {"jobs": jobs, "override": option}


def seconds_setting(name: str, default: float, project: config.Config = config.DEFAULT) -> float:
    try:
        value = float(project.env(name) or default)
    except ValueError:
        return default
    return value if value > 0 else default


def load_averages(project: config.Config = config.DEFAULT) -> list[float]:
    """The 1, 5 and 15-minute load averages; the last is load15(), which tests stub."""
    one, five, _ = os.getloadavg()
    return [round(one, 2), round(five, 2), round(load15(project), 2)]


def load_wait_enabled(project: config.Config = config.DEFAULT) -> bool:
    """Owner decision on the #572 review (2026-10-27): no load throttle by default; timing tests move to a perf
    suite that only the batch gate runs. LANEFATHER_LOAD_THROTTLE=1 turns the wait on."""
    return project.env("LOAD_THROTTLE") == "1"


def wait_for_load(store: state.Store, label: str) -> dict[str, Any]:
    """With the throttle on, wait until load15 is at or below the local limit before a verify run starts
    (#572); the wait for the receipt, which says whether it was on. It runs before verify asks for its slot lease,
    so it never holds a slot. A process that already runs under a lease does not wait: it would hold those slots
    idle. After LANEFATHER_LOAD_WAIT seconds (default 3600) the run starts anyway, marked gave_up."""
    project = store.project
    cores = machine_cores(project)
    limit = load_limit(cores)
    before = load15(project)
    wait: dict[str, Any] = {"enabled": load_wait_enabled(project), "limit": limit, "load15_before": before,
                            "load15": before, "seconds": 0.0}
    if before <= limit or not wait["enabled"]:
        return wait
    if os.environ.get("SLOTFATHER_LEASE"):
        return dict(wait, skipped="runs under a slot lease it holds; a wait would hold those slots idle")
    patience = seconds_setting("LOAD_WAIT", DEFAULT_LOAD_WAIT, project)
    poll = seconds_setting("LOAD_POLL", DEFAULT_LOAD_POLL, project)
    print(f"lane: load15 {before:.1f} is above the limit {limit:.1f} ({LOAD_FACTOR} x {cores} cores); "
          f"{label} waits for it to drop, at most {patience:.0f} s", flush=True)
    clock = time.monotonic()
    current = before
    while current > limit and time.monotonic() - clock < patience:
        time.sleep(max(0.0, min(poll, patience - (time.monotonic() - clock))))
        current = load15(project)
    wait.update(load15=current, seconds=round(time.monotonic() - clock, 1))
    if current > limit:
        wait["gave_up"] = True
    print(f"lane: {label} starts after {wait['seconds']:.0f} s at load15 {current:.1f}"
          + (" (still above the limit)" if current > limit else ""), flush=True)
    journal.ledger(f"load-wait {label} seconds={wait['seconds']} load15={before}->{current} limit={limit}"
                   + (" gave up" if current > limit else ""),
                   kind="load.waited", subject={"type": "run", "id": label},
                   details={"seconds": wait["seconds"], "load15_before": before, "load15": current,
                            "limit": limit, "gave_up": current > limit},
                   store=store)
    return wait
