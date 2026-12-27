#!/usr/bin/env python3
"""slotfather-stats: request resource use and machine occupancy; `slotfather stats` runs it.

  slotfather stats [--since WHEN] [--label GLOB] [--by both|exact|label|kind|priority|ticket|family|derived|meta.KEY]
                   [--host HOST] [--top N] [--json]

Reads history.jsonl (one line per request that left the queue; version 2 lines carry what a `run` used) and
machine.jsonl (samples of the machine while leases ran), each with its rotated .1 part. WHEN is an age (90m, 36h,
7d) or a local date or time (2026-11-02, 2026-11-02T15:00); GLOB matches labels (fnmatch). By default (`--by both`),
requests group by normalized family/phase (explicit `meta.family`/`meta.kind`, derived ` · ` labels with lane/ticket
IDs stripped, else `runtype.family(label)`) and command kind (`bun run-browser-checks.mjs`, `verify.sh --checks [95]`);
use `--by exact` for raw label × kind, `--by label` for raw labels, `--by family` for label/metadata family, or
`--by ticket` / `--by meta.KEY` (requests without that key group under "-"). Per group: median and 90th percentile of
wait and run, cores used per slot held (CPU seconds over wall seconds times slots), per-lease active-core percentiles
(`active_cores_p10`/`p50`/`p90`), budget time (`under_budget_s`/`over_budget_s`), and peak RSS. The machine part
gives the share of sampled time the one-minute load stood over the cores (more runnable threads than cores) and under
them, the CPU busy share, and how often a slot's worth of cores sat idle. The sweeps (sweep.jsonl, `slotfather sweep`)
add what was found and stopped. `asks` compares, per family, the slots asked with the cores used (runtype.py).
`--host HOST` reads the history imported from HOST (`slotfather history import HOST`). It only reads; it lives apart
from the queue and loads the slotfather beside it.
"""
from __future__ import annotations

from collections.abc import Iterable
import fnmatch
import itertools
import json
import math
from pathlib import Path
import sys
import time
from typing import Any, cast

from . import config as _config
from . import durations as _durations
from . import entry as _entry
from . import runtype as _runtype
from . import settings as _settings
from . import state as _state

GAP = 60.0  # seconds; a longer gap between machine samples means no lease ran, and counts as this long
USAGE = (
    "usage: slotfather stats [--since WHEN] [--label GLOB] "
    "[--by both|exact|label|kind|priority|ticket|family|derived|meta.KEY] "
    "[--host HOST] [--top N] [--json]\n"
    "       slotfather stats --trend [--project P] [--phase X] [--since WHEN] [--json]"
)


class StatsError(Exception):
    pass


def percentile(values: Iterable[Any], q: float) -> float | None:
    """The q-th percentile (0-100) by linear interpolation, or None for no values."""
    ordered: list[float] = sorted(float(v) for v in values if v is not None)
    if not ordered:
        return None
    rank = (len(ordered) - 1) * q / 100
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


kind = _runtype.kind  # the command kind the queue's run-time estimates use too


def parse_since(text: str, moment: float | None = None) -> float:
    """--since: an age (90m, 36h, 7d) before now, or a local ISO date or time, as epoch seconds (durations.since())."""
    try:
        return _durations.since(text, moment)
    except ValueError:
        raise StatsError(f"--since takes an age like 36h or 7d or a date like 2026-11-02, not {text!r}") from None


def wall_of(item: dict[str, Any]) -> float | None:
    """Seconds the lease held its slots: its wall (else its run) less the time it yielded them back (#643)."""
    value = item.get("wall")
    if not isinstance(value, (int, float)):
        value = item.get("ran")
    if not isinstance(value, (int, float)):
        return None
    away = item.get("yielded")
    return max(0.0, float(value) - (float(away) if isinstance(away, (int, float)) else 0.0))


def measured(item: dict[str, Any]) -> bool:
    return isinstance(item.get("cpu"), (int, float)) and bool(wall_of(item))


def _finite_number(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if math.isfinite(number):
            return number
    return None


def usage_of(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Waits, runs and use of a set of requests."""
    ran = [i for i in items if i.get("granted") and isinstance(i.get("ran"), (int, float))]
    counted = [i for i in items if measured(i)]
    cpu = sum(float(i["cpu"]) for i in counted)
    wall = sum(wall_of(i) or 0.0 for i in counted)
    slot_wall = sum((wall_of(i) or 0.0) * (int(i.get("count") or 1)) for i in counted)
    per_lease = [float(i["cpu"]) / (wall_of(i) or 1.0) for i in counted]
    peaks: list[float] = []
    for item, mean_cores in zip(counted, per_lease, strict=True):
        peak_val = _finite_number(item.get("cores_peak"))
        if peak_val is not None:
            peaks.append(max(peak_val, mean_cores) if math.isfinite(mean_cores) else peak_val)
        elif math.isfinite(mean_cores):
            peaks.append(mean_cores)
    p10_vals = [val for i in counted if (val := _finite_number(i.get("cores_p10"))) is not None and val >= 0]
    p50_vals = [val for i in counted if (val := _finite_number(i.get("cores_p50"))) is not None and val >= 0]
    p90_vals = [val for i in counted if (val := _finite_number(i.get("cores_p90"))) is not None and val >= 0]
    under_vals = [val for i in counted if (val := _finite_number(i.get("under_budget_s"))) is not None and val >= 0]
    over_vals = [val for i in counted if (val := _finite_number(i.get("over_budget_s"))) is not None and val >= 0]
    rss_peaks = [val for i in counted if (val := _finite_number(i.get("rss_peak_mb"))) is not None and val >= 0]
    rss_means = [val for i in counted if (val := _finite_number(i.get("rss_mean_mb"))) is not None and val >= 0]
    over_cores_runs = sum(_state.over_cores_facts(i) is not None for i in items)
    exit_nonzero = sum(i.get("outcome") == "released" and i.get("status") not in (0, None) for i in items)
    reaped_held = sum(
        i.get("outcome") == "reaped" and (bool(i["was_held"]) if "was_held" in i else bool(i.get("granted")))
        for i in items
    )
    reaped_waiting = sum(
        i.get("outcome") == "reaped" and not (bool(i["was_held"]) if "was_held" in i else bool(i.get("granted")))
        for i in items
    )
    left_count = sum(i.get("outcome") == "left" for i in items)
    refused_count = sum(i.get("outcome") == "refused" for i in items)
    reaped_total = reaped_held + reaped_waiting
    active_p10 = percentile(p10_vals, 50)
    active_p50 = percentile(p50_vals, 50)
    active_p90 = percentile(p90_vals, 50)
    found: dict[str, Any] = {
        "requests": len(items),
        "released": sum(i.get("outcome") == "released" for i in items),
        "left": left_count,
        "reaped": reaped_total,
        "reaped_held": reaped_held,
        "reaped_waiting": reaped_waiting,
        "refused": refused_count,
        "exit_nonzero": exit_nonzero,
        "failed": exit_nonzero,
        "outcomes": {
            "exit_nonzero": exit_nonzero,
            "reaped": {"total": reaped_total, "held": reaped_held, "waiting": reaped_waiting},
            "gave_up": left_count,
            "refused": refused_count,
        },
        "wait_p50": percentile([i.get("waited") for i in items], 50),
        "wait_p90": percentile([i.get("waited") for i in items], 90),
        "run_p50": percentile([i["ran"] for i in ran], 50),
        "run_p90": percentile([i["ran"] for i in ran], 90),
        "slots_p50": percentile([i.get("count") for i in items if isinstance(i.get("count"), int)], 50),
        "slot_hours": round(sum(i["ran"] * (i.get("count") or 1) for i in ran) / 3600, 3),
        "measured": len(counted),
        "cpu_hours": round(cpu / 3600, 3),
        "cores": round(cpu / wall, 2) if wall else None,
        "cores_p90": None if not per_lease else round(percentile(per_lease, 90) or 0.0, 2),
        "cores_peak": round(max(peaks), 2) if peaks else None,
        "active_cores_p10": None if active_p10 is None else round(active_p10, 2),
        "active_cores_p50": None if active_p50 is None else round(active_p50, 2),
        "active_cores_p90": None if active_p90 is None else round(active_p90, 2),
        "under_budget_s": round(sum(under_vals), 1) if under_vals else None,
        "over_budget_s": round(sum(over_vals), 1) if over_vals else None,
        "cores_per_slot": round(cpu / slot_wall, 2) if slot_wall else None,
        "over_cores_runs": over_cores_runs,
        "rss_peak_mb": max(rss_peaks, default=None),
        "rss_peak_mb_p50": percentile(rss_peaks, 50),
        "rss_peak_mb_p90": percentile(rss_peaks, 90),
        "rss_mean_mb_p50": percentile(rss_means, 50),
    }
    return found


def recorded_capacity(items: list[dict[str, Any]], current: int) -> int:
    """The capacity most requests saw when they left (version 2 lines record it), else the current one."""
    seen = [int(i["capacity"]) for i in items if isinstance(i.get("capacity"), int) and i["capacity"] > 0]
    p50 = percentile(seen, 50)
    return int(p50) if p50 is not None else current


def held_time(items: list[dict[str, Any]], since: float | None, until: float, capacity: int) -> dict[str, Any]:
    """Slots held over time, from the grant and end of every request that ran: while any lease ran, the mean held
    and the share of that time every slot was held."""
    steps: list[tuple[float, int]] = []
    for item in items:
        start, end = _config.seconds(item.get("granted")), _config.seconds(item.get("ended"))
        if start is None or end is None or end <= start:
            continue
        start = max(start, since) if since is not None else start
        if end > start:
            count = int(item.get("count") or 1)
            steps += [(start, count), (min(end, until), -count)]
    steps.sort()
    busy = full = area = 0.0
    level = 0
    previous: float | None = None
    for moment, delta in steps:
        if previous is not None and level > 0:
            span_s = moment - previous
            busy += span_s
            area += span_s * level
            full += span_s if level >= capacity else 0.0
        level, previous = level + delta, moment
    return {"busy_hours": round(busy / 3600, 3), "held_mean": round(area / busy, 2) if busy else None,
            "all_held": round(full / busy, 3) if busy else None}


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def weighed(samples: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[float]]:
    """The timed samples in order, each with the seconds it stands for: the time to the next one, at most GAP; the
    last stands for the usual gap."""
    samples = sorted((s for s in samples if _is_number(s.get("at"))), key=lambda s: float(s["at"]))
    gaps = [float(b["at"]) - float(a["at"]) for a, b in itertools.pairwise(samples)]
    usual = min(percentile(gaps, 50) or _config.MACHINE_EVERY, GAP)
    return samples, ([min(g, GAP) for g in gaps] + [usual] if samples else [])


def machine(samples: list[dict[str, Any]], cores: int, capacity: int) -> dict[str, Any]:
    """The machine while leases ran: each sample stands for the time to the next one, at most GAP seconds."""
    samples, weights = weighed(samples)
    if not samples:
        return {"samples": 0}
    total_weight = sum(weights) or 1.0
    load1: list[float | None] = [
        float(raw[0]) if isinstance(raw := s.get("load"), list) and raw and isinstance(raw[0], (int, float)) else None
        for s in samples
    ]
    over = sum(w for w, load_val, s in zip(weights, load1, samples, strict=True)
               if load_val is not None and load_val > float(s.get("cores") or cores))
    under = sum(w for w, load_val, s in zip(weights, load1, samples, strict=True)
                if load_val is not None and load_val < float(s.get("cores") or cores))
    busy: list[float] = []
    busy_weight = busy_sum = idle_slot = held_area = busy_area = 0.0
    for (a, b), w in zip(itertools.pairwise(samples), weights, strict=False):
        if not (a.get("ticks") and b.get("ticks")) or len(a["ticks"]) != 4 or len(b["ticks"]) != 4:
            continue
        if float(b["at"]) - float(a["at"]) > GAP:
            continue  # no lease ran in between: the ticks would average idle time into the busy share
        delta = [(int(y) - int(x)) % (1 << 32) for x, y in zip(a["ticks"], b["ticks"], strict=True)]
        if not sum(delta):
            continue
        share_busy = 1.0 - delta[2] / sum(delta)
        here = int(a.get("cores") or cores)
        busy.append(share_busy)
        busy_weight += w
        busy_sum += w * share_busy
        idle_slot += w if (1.0 - share_busy) * here >= here / int(a.get("capacity") or capacity) else 0.0
        if a.get("held"):
            held_area += w * float(a["held"])
            busy_area += w * share_busy * here
    swap_free: list[float | None] = [
        float(s["swap_free_mb"]) if isinstance(s.get("swap_free_mb"), (int, float)) else None
        for s in samples if s.get("swap_total_mb")
    ]
    memory_free: list[float | None] = [
        float(s["memory_free_pct"]) if isinstance(s.get("memory_free_pct"), (int, float)) else None
        for s in samples
    ]
    available: list[float | None] = [
        float(s["memory_available_mb"]) if isinstance(s.get("memory_available_mb"), (int, float)) else None
        for s in samples
    ]

    def elevated(sample: dict[str, Any]) -> bool:
        """macOS: the pressure level above normal; Linux: PSI memory avg10 at the guard's limits."""
        level, some, full_psi = (sample.get(k) for k in ("pressure", "psi_some", "psi_full"))
        return bool(
            (isinstance(level, (int, float)) and level > 1)
            or (isinstance(some, (int, float)) and some >= _config.MAX_PSI_SOME)
            or (isinstance(full_psi, (int, float)) and full_psi >= _config.MAX_PSI_FULL)
        )
    return {
        "samples": len(samples), "hours": round(total_weight / 3600, 3),
        "load1_p50": percentile(load1, 50), "load1_p90": percentile(load1, 90),
        "over_cores": round(over / total_weight, 3), "under_cores": round(under / total_weight, 3),
        "busy_p50": None if not busy else round(percentile(busy, 50) or 0.0, 3),
        "busy_mean": None if not busy_weight else round(busy_sum / busy_weight, 3),
        "slot_idle": None if not busy_weight else round(idle_slot / busy_weight, 3),
        "busy_cores_per_held_slot": round(busy_area / held_area, 2) if held_area else None,
        "pressure_elevated": round(
            sum(w for w, s in zip(weights, samples, strict=True) if elevated(s)) / total_weight, 3
        ),
        "memory_free_pct_min": min(
            (int(m) if m.is_integer() else m for m in memory_free if m is not None), default=None
        ),
        "swap_free_mb_min": min((int(f) if f.is_integer() else f for f in swap_free if f is not None), default=None),
        "memory_available_mb_min": min(
            (int(a) if a.is_integer() else a for a in available if a is not None), default=None
        ),
    }


def outside(samples: list[dict[str, Any]], top: int = 25) -> dict[str, Any]:
    """Use outside leases (fathers#239): core-hours by command family and by owner over the samples that stored
    what ran outside the leases (version 2 lines taken at a core or more of it; older lines store none), each sample
    standing for the time to the next one, at most GAP seconds. A family or owner past a sample's top groups is in
    its total but not in its rows."""
    hours = core_hours = 0.0
    count = 0
    families: dict[str, float] = {}
    owners: dict[str | None, float] = {}
    for sample, weight in zip(*weighed(samples), strict=True):
        found: Any = sample.get("outside")
        record = cast(dict[str, Any], found) if isinstance(found, dict) else {}
        if not _is_number(record.get("cpu")):
            continue
        count += 1
        hours += weight / 3600
        core_hours += float(record["cpu"]) * weight / 3600
        rows: Any = record.get("top")
        for row in cast(list[Any], rows if isinstance(rows, list) else []):
            item = cast(dict[str, Any], row) if isinstance(row, dict) else {}
            if not _is_number(item.get("cpu")):
                continue
            area = float(item["cpu"]) * weight / 3600
            raw_family = item.get("family")
            name = raw_family if isinstance(raw_family, str) and raw_family else "?"
            raw_owner = item.get("owner")
            who = raw_owner if isinstance(raw_owner, str) and raw_owner else None
            families[name] = families.get(name, 0.0) + area
            owners[who] = owners.get(who, 0.0) + area

    def ranked(totals: dict[Any, float], key: str) -> list[dict[str, Any]]:
        order = sorted(totals.items(), key=lambda item: (-item[1], str(item[0] or "")))
        return [{key: name, "core_hours": round(value, 3)} for name, value in order[:top]]
    return {"samples": count, "hours": round(hours, 3), "core_hours": round(core_hours, 3),
            "families": ranked(families, "family"), "owners": ranked(owners, "owner")}


SWEPT = ("removed", "orphan", "dev-server")


def sweeps(items: list[dict[str, Any]]) -> dict[str, Any]:
    """What `slotfather sweep` found and stopped (sweep.jsonl, #662): runs, live runs, processes stopped per class,
    stops that failed, resident memory freed, and what the latest run found."""
    stopped = {
        c: sum(int(cast(dict[str, Any], i.get("stopped") or {}).get(c, 0)) for i in items)
        for c in SWEPT
    }
    last: dict[str, Any] = items[-1] if items else {}
    return {"runs": len(items), "live": sum(bool(i.get("live")) for i in items), "stopped": stopped,
            "failed": sum(int(i.get("failed") or 0) for i in items),
            "freed_mb": round(sum(float(i.get("freed_mb") or 0) for i in items), 1),
            "last_at": last.get("at"),
            "last_found": last.get("last_found") if "last_found" in last else last.get("found"),
            "last_live": last.get("live")}


def group_label(item: dict[str, Any]) -> str:
    """Normalized label for default `--by both` grouping (fathers#328): explicit string `meta.family`/`meta.kind`,
    else for a derived ` · ` label the parts without lane/ticket IDs (preserving distinct phases), else
    `runtype.family(label)`."""
    raw_meta = item.get("meta")
    if isinstance(raw_meta, dict):
        typed_meta = cast(dict[str, Any], raw_meta)
        for key in ("family", "kind"):
            val = typed_meta.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    raw_label = item.get("label")
    label = raw_label if isinstance(raw_label, str) else ""
    if " · " in label:
        parts = [
            part for part in label.split(" · ")
            if not (part.startswith("lane ") or part.startswith("#"))
        ]
        if parts:
            return " · ".join(parts)
    return _runtype.family(label)


def summarize(directory: Path | None = None, since: float | None = None, label: str | None = None,
              by: str = "both", moment: float | None = None, host: str | None = None) -> dict[str, Any]:
    """With `host`, the history another host's lines were imported into (`history import HOST`), its cores and
    capacity those the lines recorded; its machine samples and sweeps are not kept here."""
    directory = directory or _config.state_dir()
    if host is not None:
        from .archive import host_dir
        directory = host_dir(host, directory)
        if not (directory / "history.jsonl").exists():
            raise StatsError(f"no history of {host} was imported here (slotfather history import {host})")
    moment = time.time() if moment is None else moment
    items: list[dict[str, Any]] = []
    for item in cast(Iterable[dict[str, Any]], _state.history_items(directory)):
        ended = _config.seconds(item.get("ended"))
        if since is not None and (ended is None or ended < since):
            continue
        if label is not None and not fnmatch.fnmatchcase(str(item.get("label")), label):
            continue
        items.append(item)
    groups: dict[tuple[Any, Any], list[dict[str, Any]]] = {}
    meta_key = by[5:] if by.startswith("meta.") else None
    field = by if by in ("priority", "ticket", "family", "derived") else None
    for item in items:
        if field:
            value = _entry.priority_of(item) if field == "priority" else _entry.ticket_of(item) \
                if field == "ticket" else _runtype.family_of(item) if field == "family" \
                else item.get("label_derived") or item.get("label")
            key = (value, None)
        elif meta_key:
            key = (_entry.meta_of(item).get(meta_key), None)
        elif by == "both":
            key = (group_label(item), kind(item.get("cmd")))
        elif by == "exact":
            key = (item.get("label"), kind(item.get("cmd")))
        else:
            key = (item.get("label") if by != "kind" else None, kind(item.get("cmd")) if by != "label" else None)
        groups.setdefault(key, []).append(item)
    rows: list[dict[str, Any]] = []
    for (name, what), members in groups.items():
        row: dict[str, Any] = (
            {"label": None, "kind": None, "meta": {meta_key: name}}
            if meta_key
            else {"label": name, "kind": what}
        )
        if field:
            row = {"label": None, "kind": None, field: name}
        rows.append({**row, **usage_of(members)})
    rows.sort(key=lambda r: (-float(r["slot_hours"]), -int(r["requests"])))
    try:
        capacity, saved = _settings.capacity()
    except _config.SlotError:
        capacity, saved = _settings.automatic_capacity(), False
    cores = _config.cores()
    automatic = _settings.automatic_capacity()
    if host is not None:
        capacity = automatic = recorded_capacity(items, capacity)
        seen = [i["cores"] for i in items if isinstance(i.get("cores"), int) and i["cores"] > 0]
        cores, saved = (int(percentile(seen, 50) or cores) if seen else cores), False
    samples = [s for s in _state.journal(directory / "machine.jsonl")
               if since is None or (_is_number(s.get("at")) and s["at"] >= since)]
    overall = usage_of(items)
    per_slot = overall["cores_per_slot"]
    swept = [i for i in _state.journal(directory / "sweep.jsonl")
             if since is None or (_is_number(i.get("at")) and i["at"] >= since)]
    return {
        "since": since, "label": label, "by": by, "cores": cores, "capacity": capacity, "saved": saved,
        "automatic": automatic, "host": host,
        "first": items[0].get("ended") if items else None, "last": items[-1].get("ended") if items else None,
        "versions": {str(v): sum((i.get("v") or 1) == v for i in items)
                     for v in sorted({i.get("v") or 1 for i in items})},
        "overall": overall, "held": held_time(items, since, moment, recorded_capacity(items, capacity)),
        "machine": machine(samples, cores, capacity),
        "outside": outside(samples),
        "fill_slots": round(cores / per_slot, 1) if per_slot else None,
        "sweeps": sweeps(swept),
        "asks": _runtype.by_family(items, cores / max(1, capacity)),
        "groups": rows,
    }


def span(value: float | None) -> str:
    return "-" if value is None else _config.duration(value)


def number(value: float | None, digits: int = 1) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def share(value: float | None) -> str:
    return "-" if value is None else f"{value * 100:.0f}%"


def local(stamp: Any) -> str:
    moment = _config.seconds(stamp)
    return "?" if moment is None else time.strftime("%m-%d %H:%M", time.localtime(moment))


def report(summary: dict[str, Any], top: int = 25) -> str:
    o, h, m = summary["overall"], summary["held"], summary["machine"]
    lines = [f"slotfather stats{' of ' + summary['host'] if summary.get('host') else ''} · {o['requests']} requests"
             + (f" ended {local(summary['first'])} to {local(summary['last'])}" if summary["first"] else "")
             + f" · {summary['cores']} cores, {summary['capacity']} slots "
             + ("(saved; automatic " + str(summary["automatic"]) + ")" if summary["saved"] else "(automatic)")]
    reaped_detail = (f" ({o['reaped_held']} held, {o['reaped_waiting']} waiting)"
                     if o["reaped"] else "")
    lines.append(f"ran {o['released']} (exit nonzero {o['exit_nonzero']}), "
                 f"reaped {o['reaped']}{reaped_detail}, "
                 f"gave up {o['left']}, refused {o['refused']} · "
                 f"wait p50 {span(o['wait_p50'])} p90 {span(o['wait_p90'])} · {o['slot_hours']:.1f} slot-hours held"
                 f" · usage measured for {o['measured']}")
    if h["busy_hours"]:
        lines.append(f"while any lease ran ({h['busy_hours']:.1f} h): {number(h['held_mean'])} slots held on average, "
                     f"every slot held {share(h['all_held'])} of the time")
    meta_key = summary["by"][5:] if summary["by"].startswith("meta.") else None

    field: str | None = str(summary["by"]) if summary["by"] in ("priority", "ticket", "family", "derived") else None
    grouped = bool(meta_key or field)
    def first(row: dict[str, Any]) -> str:
        if field:
            return "-" if row[field] is None else str(row[field])
        if meta_key:
            value = row["meta"].get(meta_key)
            return "-" if value is None else str(value)
        return str(row["label"])
    title = str(summary["by"]).upper() if grouped else "LABEL"
    width = max([len(first(r)) for r in summary["groups"][:top]] + [len(title)])
    width = min(width, 34)
    kinds = max([len(str(r["kind"] or "")) for r in summary["groups"][:top]] + [4])
    kinds = min(kinds, 40)
    head: list[str] = []
    if summary["by"] != "kind":
        head.append(f"{title:<{width}}")
    if summary["by"] not in ("label",) and not grouped:
        head.append(f"{'KIND':<{kinds}}")
    head.append(f"{'RUNS':>5} {'WAIT p50':>8} {'p90':>6} {'RUN p50':>7} {'p90':>6} {'SLOTS':>5} {'CORES':>5} "
                f"{'PER SLOT':>8} {'PEAK MB':>7}")
    lines += ["", "  ".join(head)]
    for row in summary["groups"][:top]:
        cells: list[str] = []
        if summary["by"] != "kind":
            cells.append(f"{first(row)[:width]:<{width}}")
        if summary["by"] != "label" and not grouped:
            cells.append(f"{str(row['kind'])[:kinds]:<{kinds}}")
        cells.append(f"{row['requests']:>5} {span(row['wait_p50']):>8} {span(row['wait_p90']):>6} "
                     f"{span(row['run_p50']):>7} {span(row['run_p90']):>6} {number(row['slots_p50'], 0):>5} "
                     f"{number(row['cores']):>5} {number(row['cores_per_slot']):>8} "
                     f"{number(row['rss_peak_mb'], 0):>7}")
        lines.append("  ".join(cells))
    if len(summary["groups"]) > top:
        lines.append(f"… {len(summary['groups']) - top} more groups (--top N, or --json)")
    lines.append("")
    if o["measured"]:
        lines.append(f"measured requests used {number(o['cores_per_slot'], 2)} cores per slot held "
                     f"({summary['cores']} cores / {summary['capacity']} slots = "
                     f"{summary['cores'] / summary['capacity']:.1f} per slot); the cores fill at "
                     f"{number(summary['fill_slots'])} slots of that use")
        if o.get("active_cores_p50") is not None:
            budget_part = ""
            if o.get("under_budget_s") is not None or o.get("over_budget_s") is not None:
                budget_part = (
                    f" (under budget {span(o.get('under_budget_s'))}, "
                    f"over budget {span(o.get('over_budget_s'))})"
                )
            lines.append(
                f"active cores (median across measured leases): p10 {number(o.get('active_cores_p10'))} / "
                f"p50 {number(o.get('active_cores_p50'))} / p90 {number(o.get('active_cores_p90'))}, "
                f"peak {number(o.get('cores_peak'))} cores{budget_part}"
            )
    else:
        lines.append("no request in range recorded its usage (history lines before version 2, or holders older "
                     "than this slotfather)")
    if m.get("samples"):
        lines.append(f"machine, {m['hours']:.1f} h sampled while leases ran: load1 p50 {number(m['load1_p50'])} "
                     f"p90 {number(m['load1_p90'])}; over {summary['cores']} cores {share(m['over_cores'])} of the "
                     f"time, under {share(m['under_cores'])}; CPU busy mean {share(m['busy_mean'])}, a slot's cores "
                     f"idle {share(m['slot_idle'])}; {number(m['busy_cores_per_held_slot'])} busy cores per held slot; "
                     f"memory pressure above normal {share(m['pressure_elevated'])}"
                     + ("" if m["swap_free_mb_min"] is None else f"; least free swap {m['swap_free_mb_min']} MB")
                     + ("" if m.get("memory_available_mb_min") is None
                        else f"; least available memory {m['memory_available_mb_min']} MB"))
    else:
        lines.append("no machine samples in range")
    over = [r for r in cast(list[dict[str, Any]], summary.get("asks") or []) if r["over_ask"]]
    if over:
        lines.append("asks far above use (median slots asked, cores used of the cores asked, slots that use needs):")
        for row in over[:top]:
            lines.append(f"  {row['family']}: {number(row['slots_p50'], 0)} slots, {number(row['cores_p50'])} of "
                         f"{number(row['cores_asked_p50'])} cores over {row['measured']} runs; -n "
                         f"{row['slots_needed']} would hold it")
    under = [r for r in cast(list[dict[str, Any]], summary.get("asks") or []) if r.get("under_ask")]
    if under:  # fathers#148: requests that run far more than their slots hold keep the load above the cores
        lines.append("asks far below use (median slots asked, cores used (p90) of the cores asked, slots that use "
                     "needs):")
        for row in under[:top]:
            lines.append(f"  {row['family']}: {number(row['slots_p50'], 0)} slots, {number(row['cores_p50'])} "
                         f"({number(row['cores_p90'])}) of {number(row['cores_asked_p50'])} cores over "
                         f"{row['measured']} runs; -n {row['slots_needed']} would hold it")
    over_runs = int(o.get("over_cores_runs") or 0)
    if over_runs:
        peak_part = f", peak {number(o.get('cores_peak'))} cores" if o.get("cores_peak") is not None else ""
        lines.append(f"over-cores runs: {over_runs} of {o['measured']} measured{peak_part}")
    out = cast(dict[str, Any], summary.get("outside") or {})
    if out.get("samples"):  # fathers#239: who kept the cores busy outside the leases
        lines.append(f"outside leases, {out['hours']:.2f} h sampled at a core or more: {out['core_hours']:.2f} "
                     "core-hours")
        lines.append("  by family: " + ", ".join(f"{row['family']} {row['core_hours']:.2f}"
                                                 for row in out["families"][:top]))
        lines.append("  by owner: " + ", ".join(f"{row['owner'] or '(none)'} {row['core_hours']:.2f}"
                                                for row in out["owners"][:top]))
    w = cast(dict[str, Any], summary.get("sweeps") or {})
    if w.get("runs"):
        found = cast(dict[str, Any], w.get("last_found") or {})
        lines.append(f"sweeps: {w['runs']} ({w['live']} live); stopped "
                     + ", ".join(f"{w['stopped'][c]} {c}" for c in SWEPT)
                     + f", {w['failed']} failed, {w['freed_mb']:.0f} MB resident freed; the last "
                     + ("live " if w.get("last_live") else "dry ") + "run at "
                     + time.strftime("%m-%d %H:%M", time.localtime(w["last_at"] or 0)) + " found "
                     + ", ".join(f"{found.get(c, 0)} {c}" for c in (*SWEPT, "container")))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    since = label = host = project = phase = None
    trend = False
    by, top, as_json = "both", 25, False
    try:
        while argv:
            option = argv.pop(0)
            if option == "--since" and argv:
                since = parse_since(argv.pop(0))
            elif option == "--label" and argv:
                label = argv.pop(0)
            elif option == "--by" and argv and (
                argv[0] in ("both", "exact", "label", "kind", "priority", "ticket", "family", "derived") or (
                    argv[0].startswith("meta.") and argv[0][5:] not in ("class", "priority", "ticket")
                    and _config.META_KEY.fullmatch(argv[0][5:]))):
                by = argv.pop(0)
            elif option == "--trend":
                trend = True
            elif option == "--project" and argv:
                project = argv.pop(0)
            elif option == "--phase" and argv:
                phase = argv.pop(0)
            elif option == "--host" and argv:
                host = argv.pop(0)
            elif option == "--top" and argv and argv[0].isdigit():
                top = int(argv.pop(0))
            elif option == "--json":
                as_json = True
            elif option in ("-h", "--help"):
                print(__doc__)
                return 0
            else:
                raise StatsError(f"unknown or incomplete option {option}")
        if trend:
            found = _runtype.report(since=since, project=project, phase=phase)
            print(json.dumps(found, sort_keys=True) if as_json else _runtype.report_text(found))
            return 0
        summary = summarize(since=since, label=label, by=by, host=host)
    except (StatsError, _config.SlotError) as error:
        print(f"slotfather stats: {error}\n{USAGE}", file=sys.stderr)
        return 2
    print(json.dumps(summary, sort_keys=True) if as_json else report(summary, top))
    return 0
