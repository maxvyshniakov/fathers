"""Process-tree CPU and RSS accounting plus periodic machine-occupancy sampling while a lease runs."""
from __future__ import annotations

from collections.abc import Callable
import contextlib
import fcntl
import json
import math
import os
from pathlib import Path
import signal
import threading
import time
from typing import Any, cast

from . import config as _config
from . import entry as _entry
from . import idle as _idle
from . import lineage as _lineage
from . import outside as _outside
from . import platform as _platform
from . import process as _process
from . import settings as _settings
from . import state as _state


class TreeUsage:
    """CPU and memory of one command's process tree, from snapshots of the process table.

    A process is the lease's while it descends from the command (attached), and stays the lease's after its parent
    exits and launchd adopts it (detached); a child of launchd started during the lease joins it when its
    environment carries the lease (`marked`). CPU time of every process an attached parent reaps reaches the
    command's own rusage at its exit, so it is not summed here; a detached process is reaped by launchd, so its CPU
    is the last sample of its own time (Linux: init and `systemd --user` adopt and reap, as launchd does; an orphan
    adopted by another child subreaper is followed only once seen in the tree). Processes born and gone
    between two samples outside the attached tree are not seen, nor is a child that exits unwaited-for before its
    parent exits (launchd reaps that zombie). Resident
    memory is the sum over the tree's processes (shared pages count once per process)."""

    def __init__(self, root: int, since: float, marked: Callable[[list[int]], set[int]] | None = None,
                 uid: int | None = None,
                 attributed: Callable[[list[int], dict[int, tuple[Any, ...]]], set[int]] | None = None) -> None:
        self.root, self.since = root, since
        def _none_marked(pids: list[int]) -> set[int]:
            return set()
        self.marked: Callable[[list[int]], set[int]] = marked or _none_marked
        self.attributed = attributed
        self.uid = os.getuid() if uid is None else uid
        self.root_start: str | None = None
        self.root_gone = False  # set once wait4 has reaped the command: its pid may then be another process
        # (pid, start) -> [own CPU seconds at the last sample, attached]
        self.members: dict[tuple[int, str], list[Any]] = {}
        self.parents: dict[tuple[int, str], int] = {}  # (pid, start) -> ppid at the last sample
        self.checked: set[tuple[int, str]] = set()  # (pid, start) of adopter children already considered
        self._adopters_checked: dict[tuple[int, str], bool] = {}  # (pid, start) -> whether Linux systemd --user
        self.detached_gone = 0.0
        self.processes = self.samples = 0
        self.rss_peak = 0  # KB
        self.rss_area = self.span = 0.0  # KB x seconds, seconds
        self.last: tuple[float, int] | None = None  # (moment, resident KB) of the previous sample

    def _adopters(self, table: dict[int, tuple[Any, ...]]) -> set[int]:
        """PIDs that adopt detached orphans for this user: init/launchd (1), plus Linux `systemd --user`."""
        adopters = {1}
        if _platform.linux():
            for pid, row in table.items():
                if row[0] == 1 and row[2] == self.uid:
                    key = (pid, str(row[1]))
                    is_manager = self._adopters_checked.get(key)
                    if is_manager is None:
                        checked = _platform.is_systemd_user(pid)
                        if checked is not None:
                            self._adopters_checked[key] = checked
                            is_manager = checked
                    if is_manager:
                        adopters.add(pid)
        return adopters

    def candidates(self, table: dict[int, tuple[Any, ...]]) -> list[int]:
        """Children of launchd/init (or a Linux `systemd --user` subreaper) started during the lease that have not
        been considered yet; each is returned once, for `marked` to say whether it carries the lease."""
        adopters = self._adopters(table)
        fresh: list[int] = []
        for pid, row in table.items():
            key = (pid, str(row[1]))
            if row[0] in adopters and row[2] == self.uid and key not in self.members and key not in self.checked:
                self.checked.add(key)
                begun = _platform.started_at(str(row[1]))
                if begun is not None and begun >= self.since - 1:
                    fresh.append(pid)
        return fresh

    def observe(self, moment: float, table: dict[int, tuple[Any, ...]], adopted: set[int] | None = None) -> None:
        """Takes in one process table. `adopted` are the candidates() of this table that carry the lease; without
        it observe asks `marked` itself."""
        if adopted is None:
            fresh = self.candidates(table)
            empty_adopted: set[int] = set()
            adopted = self.marked(fresh) if fresh else empty_adopted
            if fresh and self.attributed is not None:
                remaining = [pid for pid in fresh if pid not in adopted]
                if remaining:
                    adopted = adopted | self.attributed(remaining, table)
        for key in list(self.members):
            row = table.get(key[0])
            if row is None or row[1] != key[1]:
                cpu, attached = self.members.pop(key)
                self.parents.pop(key, None)
                if not attached:
                    self.detached_gone += cpu
        children = _lineage.children_of(_lineage.parents_of(table))

        def tree(roots: list[int]) -> set[int]:
            return set(_lineage.tree(children, roots, table.__contains__))

        if self.root_start is None and self.root in table and not self.root_gone:
            self.root_start = table[self.root][1]
        attached: set[int] = (
            set() if self.root_gone or self.root not in table or table[self.root][1] != self.root_start
            else tree([self.root])
        )
        adopted = {pid for pid in adopted if pid in table}
        detached = tree([pid for pid, _ in self.members if pid not in attached] + list(adopted)) - attached
        resident = 0
        for pid in attached | detached:
            row = table[pid]
            key = (pid, row[1])
            if key not in self.members:
                self.processes += 1
            self.members[key] = [row[4], pid in attached]
            self.parents[key] = int(row[0])
            resident += row[3]
        if self.last is not None:
            self.rss_area += self.last[1] * (moment - self.last[0])
            self.span += moment - self.last[0]
        self.last = (moment, resident)
        self.rss_peak = max(self.rss_peak, resident)
        self.samples += 1

    def detached(self) -> float:
        """CPU seconds of processes that left the attached tree: gone, and still running at the last sample."""
        return self.detached_gone + sum(cpu for cpu, attached in self.members.values() if not attached)

    def result(self, reaped_cpu: float, reaped_peak_kb: int = 0, wall: float | None = None) -> dict[str, Any]:
        """Usage for the history, once the command has exited and the last sample was taken after its exit:
        `reaped_cpu` and `reaped_peak_kb` come from the command's rusage."""
        detached = self.detached()
        mean = self.rss_area / self.span if self.span > 0 else (self.last[1] if self.last else 0)
        found: dict[str, Any] = {
            "cpu": round(reaped_cpu + detached, 2), "cpu_detached": round(detached, 2),
            "rss_peak_mb": round(max(self.rss_peak, reaped_peak_kb) / 1024, 1),
            "rss_mean_mb": round(mean / 1024, 1), "processes": self.processes, "samples": self.samples,
        }
        if wall is not None:
            found["wall"] = round(wall, 2)
        return found


def weighted_percentile(samples: list[tuple[float, float]], q: float) -> float | None:
    """Time-weighted q-th percentile (0-100) over `(value, weight)` pairs with positive finite weights."""
    ordered = sorted(
        (val, weight) for val, weight in samples
        if math.isfinite(val) and math.isfinite(weight) and weight > 0
    )
    if not ordered:
        return None
    total = sum(weight for _, weight in ordered)
    if total <= 0:
        return None
    target = total * q / 100.0
    cumulative = 0.0
    for val, weight in ordered:
        cumulative += weight
        if cumulative >= target:
            return val
    return ordered[-1][0]


class Watch(threading.Thread):
    """The holder's sampler: looks at the command's tree, first after SAMPLE_FIRST seconds and then half as long
    again each time up to SLOTFATHER_SAMPLE_MAX, and samples the machine when no holder has lately. A fault here
    never reaches the lease: the history then lacks what could not be measured."""

    def __init__(self, usage: TreeUsage, directory: Path, entry: Path | None = None,
                 over_limit: float | None = None, cores_budget: float | None = None):
        super().__init__(daemon=True, name="slotfather-watch")
        self.usage, self.directory, self.entry = usage, directory, entry
        self.over_limit = over_limit
        self.cores_budget = cores_budget
        self.idle = _idle.Tracker()  # since when the tree has been low (#12), recorded beside the entry
        self.most = _config.sample_max()
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        self._last_children: dict[tuple[int, str], float] = {}
        self._last_total: dict[tuple[int, str], float] = {}
        self._parent_keys: dict[tuple[int, str], tuple[int, str] | None] = {}
        self._roots_gone: float = 0.0
        self._prev_moment: float | None = None
        self._high_water: float = 0.0
        self.cores_peak: float = 0.0
        self.rate_samples: int = 0
        self._rate_series: list[tuple[float, float]] = []
        self._was_yielded: bool = False
        self.over_cores_samples: int = 0
        self.over_cores_s: float = 0.0
        self.under_budget_s: float = 0.0
        self.over_budget_s: float = 0.0

    def observe(self) -> None:
        """One look at the tree. The ps calls run outside the lock, so finish() never waits on a slow ps for it."""
        moment, table = time.time(), _process.usage_table()
        with self.lock:
            fresh = self.usage.candidates(table)
        empty_adopted: set[int] = set()
        adopted = self.usage.marked(fresh) if fresh else empty_adopted
        if fresh and self.usage.attributed is not None:
            remaining = [pid for pid in fresh if pid not in adopted]
            if remaining:
                adopted = adopted | self.usage.attributed(remaining, table)
        with self.lock:
            self.usage.observe(moment, table, adopted)

    def look(self) -> None:
        with contextlib.suppress(Exception):
            self.observe()
        with contextlib.suppress(Exception):
            self.record_idle()
        with contextlib.suppress(Exception):
            sample_machine(self.directory)

    def record_idle(self) -> None:
        """Records since when the command's tree has been low, by the queue's saved threshold, beside the entry,
        and tracks peak / over-cores CPU rate from the same sample (fathers#260)."""
        usage = cast(Any, self.usage)
        if usage.last is None or (self.entry is None and self.over_limit is None and self.cores_budget is None):
            return
        with self.lock:
            moment = float(usage.last[0])
            known = cast(dict[tuple[int, str], list[Any]], usage.members)
            members = {key: float(value[0]) for key, value in known.items()}
            parents = dict(cast(dict[tuple[int, str], int], getattr(usage, "parents", {})))
        gone_keys = [key for key in self._last_total if key not in members]
        for key in gone_keys:
            last_total = self._last_total.pop(key)
            self._last_children.pop(key, None)
            seen_anc: set[tuple[int, str]] = {key}
            ancestor = self._parent_keys.get(key)
            has_live_ancestor = False
            while ancestor is not None and ancestor not in seen_anc:
                if ancestor in members:
                    has_live_ancestor = True
                    break
                seen_anc.add(ancestor)
                ancestor = self._parent_keys.get(ancestor)
            if not has_live_ancestor:
                self._roots_gone += last_total
        for key in gone_keys:
            self._parent_keys.pop(key, None)
        pid_to_key = {key[0]: key for key in members}
        for key in members:
            ppid = parents.get(key)
            self._parent_keys[key] = pid_to_key.get(ppid) if ppid is not None else None
        # Add each process's reaped children CPU: workers born and gone between looks.
        for key, own in list(members.items()):
            children = _platform.children_cpu(key[0])
            if children is not None:
                self._last_children[key] = max(self._last_children.get(key, 0.0), children)
            else:
                children = self._last_children.get(key)
            total = own + (children if children is not None else 0.0)
            members[key] = total
            self._last_total[key] = total
        cumulative = self._roots_gone + sum(members.values())
        entry_data = _state.read_entry(self.entry) if self.entry is not None else None
        is_yielded = entry_data is not None and entry_data.get("state") == _entry.WAITING
        with self.lock:
            if is_yielded:
                self._prev_moment = moment
                self._high_water = max(self._high_water, cumulative)
                self._was_yielded = True
            elif self._prev_moment is None or self._was_yielded:
                self._prev_moment = moment
                self._high_water = max(self._high_water, cumulative)
                self._was_yielded = False
            elif moment > self._prev_moment:
                elapsed = moment - self._prev_moment
                rate = max(0.0, cumulative - self._high_water) / elapsed
                self._high_water = max(self._high_water, cumulative)
                self._prev_moment = moment
                self.cores_peak = max(self.cores_peak, rate)
                self.rate_samples += 1
                self._rate_series.append((rate, elapsed))
                if self.over_limit is not None and rate >= self.over_limit:
                    self.over_cores_samples += 1
                    self.over_cores_s += elapsed
                if self.cores_budget is not None and self.cores_budget > 0:
                    if rate < _config.CORES_UNDER * self.cores_budget:
                        self.under_budget_s += elapsed
                    elif rate > self.cores_budget:
                        self.over_budget_s += elapsed
        if self.entry is None:
            return
        threshold = float(_settings.order_settings(self.directory, environment=False)["idle_cpu"])
        since = self.idle.observe(moment, members, threshold)
        if since is not None and any(_idle.container(command)
                                     for command in _process.commands(key[0] for key in members).values()):
            since = self.idle.since = None  # a container or VM runs in the tree: its work uses no host CPU (#159)
        if self.entry.exists():  # a release removes the entry, and with it the record
            _idle.record(self.entry, since, self.idle.rate, moment)

    def run(self) -> None:
        # Signals for the holder (forwarded to its command) must interrupt the holder's wait4, not this thread.
        with contextlib.suppress(AttributeError, OSError, ValueError):
            signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGHUP, signal.SIGINT})
        interval = min(_config.SAMPLE_FIRST, self.most)
        while not self.stopped.wait(interval):
            self.look()
            interval = min(interval * 1.5, self.most)

    def stop(self) -> None:
        """Stops the sampler thread and takes a final look before any surviving group members are torn down. Waits at
        most WATCH_JOIN seconds for the sampler, and skips the last look when it is still stuck."""
        self.usage.root_gone = True
        self.stopped.set()
        self.join(timeout=_config.WATCH_JOIN)
        if not self.is_alive():
            with contextlib.suppress(Exception):
                self.observe()

    def finish(self, rusage: Any, wall: float) -> dict[str, Any] | None:
        """Stops sampling (if not already stopped), takes the last look (after the command exited) and returns the
        usage. Waits at most WATCH_JOIN seconds for the sampler, and skips the last look when it is still stuck: the
        release goes on."""
        if not self.stopped.is_set():
            self.stop()
        if rusage is None or not self.lock.acquire(timeout=_config.WATCH_JOIN):
            return None
        try:
            peak = _platform.ru_maxrss_kb(rusage.ru_maxrss)
            found = self.usage.result(rusage.ru_utime + rusage.ru_stime, peak, wall)
            if wall > 0 or self.rate_samples > 0:
                mean_rate = float(found["cpu"]) / wall if wall > 0 else 0.0
                found["cores_peak"] = round(max(self.cores_peak, mean_rate), 2)
            if self._rate_series:
                p10 = weighted_percentile(self._rate_series, 10)
                p50 = weighted_percentile(self._rate_series, 50)
                p90 = weighted_percentile(self._rate_series, 90)
                if p10 is not None and p50 is not None and p90 is not None:
                    found["cores_p10"] = round(p10, 2)
                    found["cores_p50"] = round(p50, 2)
                    found["cores_p90"] = round(p90, 2)
                if self.cores_budget is not None and self.cores_budget > 0:
                    found["under_budget_s"] = round(self.under_budget_s, 2)
                    found["over_budget_s"] = round(self.over_budget_s, 2)
            if self.over_limit is not None and self.over_cores_samples > 0:
                found["over_cores_s"] = round(self.over_cores_s, 2)
                found["over_cores_samples"] = self.over_cores_samples
            return found
        except Exception:
            return None
        finally:
            self.lock.release()


def machine_facts(directory: Path) -> dict[str, Any]:
    """One machine sample: load, cumulative CPU ticks (busy is the change between two samples), memory pressure,
    swap and the slots held, and while the one-minute load is a core or more, what runs outside the leases when
    that comes to a core (outside.py); a fault measuring that leaves it out, never the sample."""
    pairs = [(path, e) for path, e in _state.entries(directory) if _entry.is_held(e)]
    held = [e for _, e in pairs]
    load = os.getloadavg()
    snap = _platform.memory_snapshot(include_free_pct=True, honor_memory_file=False)
    item: dict[str, Any] = {
        "v": _config.MACHINE_VERSION, "t": _config.now(), "at": round(time.time(), 2),
        "load": [round(v, 2) for v in load], "ticks": _platform.cpu_ticks(), "cores": _config.cores(),
        "pressure": snap.pressure_level, "memory_free_pct": snap.free_pct,
        "swap_total_mb": None if snap.swap_total_mb is None else round(snap.swap_total_mb),
        "swap_free_mb": None if snap.swap_total_mb is None else round(snap.swap_free_mb or 0.0),
        "held": sum(int(e["count"]) for e in held), "leases": len(held),
    }
    if _platform.linux():
        item.update(
            memory_available_mb=None if snap.available_mb is None else round(float(snap.available_mb)),
            psi_some=snap.psi_some,
            psi_full=snap.psi_full,
        )
        if snap.cgroup:
            item.update(
                cgroup=snap.cgroup,
                cgroup_max_mb=None if snap.cgroup_max_mb is None else round(float(snap.cgroup_max_mb)),
                cgroup_available_mb=(
                    None if snap.cgroup_available_mb is None else round(float(snap.cgroup_available_mb))
                ),
            )
    with contextlib.suppress(_config.SlotError):
        item["capacity"] = _settings.total()
    try:  # SLOTFATHER_LOADAVG stands for the load here, as for admission
        found = _outside.sample(pairs) if _platform.loads()[0] >= _outside.LOAD_MIN else None
    except Exception:
        found = None
    if found is not None:
        item["outside"] = found
    return item


def sample_machine(directory: Path) -> bool:
    """Appends a machine sample unless one was taken in the last SLOTFATHER_MACHINE_EVERY seconds; holders share
    the duty through machine.jsonl's age and a lock of its own, never the queue's."""
    path = directory / "machine.jsonl"
    try:
        every = float(_config.setting("MACHINE_EVERY") or _config.MACHINE_EVERY)
    except ValueError:
        every = _config.MACHINE_EVERY

    def due() -> bool:
        try:
            return time.time() - path.stat().st_mtime >= every
        except FileNotFoundError:
            return True
    if not due():
        return False
    with open(directory / ".machine.lock", "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        if not due():
            return False
        _state.append_bounded(path, json.dumps(machine_facts(directory)) + "\n", _config.MACHINE_MAX)
        return True
