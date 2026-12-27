"""Run-time estimates (fathers#35): how long a request is expected to run, from the history's finished runs of
the closest kind (Estimates), kept in estimates.json beside the history, and the one estimator() the scheduler is
handed. A run type's expectations (runtype.py, fathers#106) stay their own module and cache; estimator() asks them
first for a request that names a phase. The scheduler reads none of this itself: its callers hand it an estimate.

This module loads only when an estimate is first asked (leases.estimator()): `run` on a queue with nothing ahead of
it never does, which keeps the admission path's imports as they were."""
from __future__ import annotations

from collections.abc import Iterable
import contextlib
import json
import os
from pathlib import Path
import re
from typing import Any, cast

from . import config as _config
from . import entry as _entry
from . import runtype as _runtype
from . import schedule as _schedule
from . import state as _state

Key = tuple[str | None, ...]  # ("label", label, kind), ("family", family, kind), ("kind", kind), ...
Run = tuple[str | None, str | None, float]  # (label, command, seconds it ran)


class Estimates:
    """Run times of finished requests, for how long a request will run: the median of the last ESTIMATE_RUNS runs
    of the closest kind that ran before (same label and command kind; same label family and command kind; the same
    family with a check list of about the same size; the command kind under any label; about the same size under
    any label; same label; same family), or None for a request like nothing before."""

    def __init__(self, runs: Iterable[Any] = ()) -> None:  # Run tuples, as the history or a replay gives them
        self.runs: dict[Key, list[float]] = {}
        self.failed_runs: dict[Key, list[float]] = {}  # non-zero exit runs, used only when no exit-0 run matches
        self.peaks: dict[Key, list[float]] = {}  # peak RSS (MB) of recent runs by label/family/run_type/tag (fathers#9)
        self.slot_peaks: dict[str, list[float]] = {}  # per-slot peak RSS (MB) per label (fathers#251)
        for label, command, ran in cast(Iterable[Run], runs):
            self.add(label, command, ran)

    @staticmethod
    def keys(label: str | None, command: str | None) -> list[Key]:
        found: list[Key] = []
        if command:
            what = _runtype.kind(command)
            # A list of checks keeps its size within a factor of two: 140 checks are not 4.
            rough = re.sub(r" \[(\d+)\]$", lambda m: f" [~{int(m[1]).bit_length()}]", what)
            found += [
                ("label", label, what), ("family", _runtype.family(label), what),
                ("family", _runtype.family(label), rough),
                      ("kind", what), ("rough", rough)]
        return found + [("label", label), ("family", _runtype.family(label))]

    @classmethod
    def memory_keys(cls, label: str | None, command: str | None, meta: dict[str, str] | None = None,
                    run_key: str | None = None) -> list[Key]:
        """Lookup order for peak memory estimates: run_key, family+phase tag, then the run-time keys."""
        found: list[Key] = []
        if run_key:
            found.append(("run_key", run_key))
        phase = (meta or {}).get("phase")
        if phase:
            found.append(("family_phase", _runtype.family_of(label, meta=meta), phase))
        return found + cls.keys(label, command)

    def add(self, label: str | None, command: str | None, ran: float, *, failed: bool = False) -> None:
        target = self.failed_runs if failed else self.runs
        for key in self.keys(label, command):
            recent = target.setdefault(key, [])
            recent.append(float(ran))
            del recent[:-_config.ESTIMATE_RUNS]

    def add_memory(self, label: str | None, command: str | None, peak_mb: float, *,
                   meta: dict[str, str] | None = None, run_key: str | None = None,
                   count: int = 1) -> None:
        """Record a finished run's peak RSS (MB) for memory-aware admission (fathers#9, fathers#251)."""
        if peak_mb <= 0:
            return
        for key in self.memory_keys(label, command, meta=meta, run_key=run_key):
            recent = self.peaks.setdefault(key, [])
            recent.append(float(peak_mb))
            del recent[:-_config.ESTIMATE_RUNS]
        slots = count if type(count) is int and count >= 1 else 1
        bucket = self.slot_peaks.setdefault(label or "", [])
        bucket.append(float(peak_mb) / slots)
        del bucket[:-_config.ESTIMATE_RUNS]

    def save(self) -> dict[str, list[float]]:
        return {json.dumps(key): runs for key, runs in self.runs.items()}

    def save_failed(self) -> dict[str, list[float]]:
        return {json.dumps(key): runs for key, runs in self.failed_runs.items()}

    def save_peaks(self) -> dict[str, list[float]]:
        return {json.dumps(key): peaks for key, peaks in self.peaks.items()}

    def save_slot_peaks(self) -> dict[str, list[float]]:
        return {label: list(vals) for label, vals in self.slot_peaks.items()}

    @classmethod
    def load(cls, saved: dict[str, Any], peaks: dict[str, Any] | None = None,
             slot_peaks: dict[str, Any] | None = None,
             failed_runs: dict[str, Any] | None = None) -> Estimates:
        found = cls()
        found.runs = {tuple(cast(list[Any], json.loads(key))): [float(v) for v in cast(list[Any], runs)]
                      for key, runs in saved.items()}
        if isinstance(failed_runs, dict):
            found.failed_runs = {tuple(cast(list[Any], json.loads(key))): [float(v) for v in cast(list[Any], runs)]
                                 for key, runs in failed_runs.items()}
        if isinstance(peaks, dict):
            found.peaks = {tuple(cast(list[Any], json.loads(key))): [float(v) for v in cast(list[Any], vals)]
                           for key, vals in peaks.items()}
        if isinstance(slot_peaks, dict):
            found.slot_peaks = {str(label): [float(v) for v in cast(list[Any], vals)]
                                for label, vals in slot_peaks.items()}
        return found

    def peak_mb(self, label: str | None, command: str | None, *,
                meta: dict[str, str] | None = None, run_key: str | None = None) -> float | None:
        """Expected peak RSS (MB) from the 90th percentile of recent matching runs; None when unknown."""
        for key in self.memory_keys(label, command, meta=meta, run_key=run_key):
            recent = self.peaks.get(key)
            if recent:
                return _runtype.percentile(recent, 90)
        return None

    def recommended_gib_per_slot(self) -> float | None:
        """Recommended GiB per slot from per-slot peak RSS (rss_peak_mb / count): takes each label's p90 so
        frequent labels do not skew rarer ones, then the 90th percentile across labels (rounded up to 0.5 GiB,
        at least 1.0 GiB), or None when history has no recorded peaks."""
        import math
        per_label: list[float] = []
        for vals in self.slot_peaks.values():
            if vals:
                label_p90 = _runtype.percentile(vals, 90)
                if label_p90 is not None:
                    per_label.append(float(label_p90))
        if not per_label:
            return None
        p90_mb = _runtype.percentile(per_label, 90)
        if p90_mb is None:
            return None
        p90_gib = float(p90_mb) / 1024.0
        return max(1.0, math.ceil(p90_gib * 2.0) / 2.0)

    def _recent(self, label: str | None, command: str | None) -> list[float] | None:
        lookup = self.keys(label, command)
        for bucket in (self.runs, self.failed_runs):
            for key in lookup:
                recent = bucket.get(key)
                if recent:
                    return recent
        return None

    def p90(self, label: str | None, command: str | None) -> float | None:
        """The 90th percentile (runtype.percentile()) of the closest kind's last runs, as of() finds them; None for
        a request like nothing before. The bound a request that passes a blocked head runs by (fathers#160)."""
        recent = self._recent(label, command)
        return _runtype.percentile(recent, 90) if recent else None

    def of(self, label: str | None, command: str | None) -> float | None:
        recent = self._recent(label, command)
        if not recent:
            return None
        ordered = sorted(recent)
        middle = len(ordered) // 2
        return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2


def _succeeded(item: dict[str, Any]) -> bool:
    """Whether a finished history entry exited 0 (or predates status recording)."""
    status = item.get("status")
    return status is None or status == 0


def history_estimates(directory: Path) -> Estimates:
    """Estimates from the end of history.jsonl (ESTIMATE_BYTES of it): every request that was granted and ran to its
    release. A reaped lease is left out: its holder died, and its time runs to whenever a look noticed, such as an
    orphan of a hung CI job that kept its slots for most of an hour; so is one that gave up (`left`). Requests whose
    holder ran a slotfather that records no history (before #635) are not in it."""
    path = directory / "history.jsonl"
    found = Estimates()
    for part in (path.with_name(path.name + ".1"), path):
        try:
            with open(part, "rb") as handle:
                end = handle.seek(0, os.SEEK_END)
                handle.seek(max(0, end - _config.ESTIMATE_BYTES))
                lines = handle.read().splitlines()
        except FileNotFoundError:
            continue
        for item in _state.objects(lines[1:] if end > _config.ESTIMATE_BYTES else lines):
            if item.get("outcome") in _config.UNFINISHED:
                continue
            if isinstance(item.get("ran"), (int, float)) and item.get("granted"):
                found.add(item.get("label"), item.get("cmd"), float(item["ran"]), failed=not _succeeded(item))
            peak = item.get("rss_peak_mb")
            if isinstance(peak, (int, float)) and not isinstance(peak, bool) and peak > 0:
                run_key = item.get("run_key")
                raw_count = item.get("count")
                slot_count = (
                    raw_count
                    if isinstance(raw_count, int) and not isinstance(raw_count, bool) and raw_count >= 1
                    else 1
                )
                found.add_memory(item.get("label"), item.get("cmd"), float(peak),
                                 meta=_entry.meta_of(item),
                                 run_key=run_key if isinstance(run_key, str) else None,
                                 count=slot_count)
    return found


# History files' (size, mtime) -> Estimates, so a waiter's repeated looks read the history once.
_estimates: dict[str, Estimates] = {}


def cached_estimates(directory: Path) -> Estimates:
    """history_estimates(), kept in this process and in estimates.json beside the history, both keyed by the
    history files' size and modification time: a new process, a release or `available` reads the small file
    instead of the history until the history changes. A file another version wrote (its "v" differs) is worked out
    again, so runs that version counted (reaped leases, before version 2) do not linger until the history changes;
    an older client reads past the "v"."""
    path = directory / "history.jsonl"
    stamp: list[list[Any]] = []
    for part in (path.with_name(path.name + ".1"), path):
        with contextlib.suppress(OSError):
            info = part.stat()
            stamp.append([part.name, info.st_size, info.st_mtime_ns])
    key = json.dumps(stamp)
    if key in _estimates:
        return _estimates[key]
    cache = directory / "estimates.json"
    found: Estimates | None = None
    with contextlib.suppress(OSError, ValueError, TypeError, AttributeError, KeyError):
        saved: dict[str, Any] = json.loads(cache.read_text())
        if saved["stamp"] == stamp and saved.get("v") == _config.ESTIMATES_VERSION:
            found = Estimates.load(saved["runs"], saved.get("peaks"), saved.get("slot_peaks"),
                                   saved.get("failed_runs"))
    if found is None:
        found = history_estimates(directory)
        if _state.foreign_owner(directory) is None:
            with contextlib.suppress(OSError):
                _state.write(cache, {"v": _config.ESTIMATES_VERSION, "stamp": stamp, "runs": found.save(),
                                     "failed_runs": found.save_failed(), "peaks": found.save_peaks(),
                                     "slot_peaks": found.save_slot_peaks()})
    _estimates.clear()
    _estimates[key] = found
    return found


def estimator(directory: Path) -> _schedule.Estimate:
    """estimate(entry) from cached_estimates(), read only when plan() first asks (a head waits and a later
    request fits)."""
    def estimate(entry: _schedule.Entry) -> float | None:
        spec = entry.get("session")
        expect = cast(dict[str, Any], spec).get("expect") if isinstance(spec, dict) else None
        if isinstance(expect, (int, float)) and not isinstance(expect, bool) and expect > 0:
            return float(expect)  # a session's own estimate (`session start --expect`) before its kind's history
        if _entry.meta_of(entry).get("phase"):  # a run type (fathers#106): its project, phase and plan
            with contextlib.suppress(Exception):
                from . import runtype as _runtype
                found = _runtype.expected_of(entry, _runtype.peek(directory))  # under the lock: never rebuilt
                if found is not None and found["p50"] is not None and not found["fallback"]:
                    return float(found["p50"])
        return cached_estimates(directory).of(entry.get("label"), entry.get("cmd"))
    return estimate


def p90_estimator(directory: Path) -> _schedule.Estimate:
    """estimate(entry) of its 90th percentile run (fathers#160): a run type's p90 (runtype.py) where its series
    knows it, else the history's (Estimates.p90()); a session's own `--expect`; None for a request like nothing
    before."""
    def estimate(entry: _schedule.Entry) -> float | None:
        spec = entry.get("session")
        expect = cast(dict[str, Any], spec).get("expect") if isinstance(spec, dict) else None
        if isinstance(expect, (int, float)) and not isinstance(expect, bool) and expect > 0:
            return float(expect)
        if _entry.meta_of(entry).get("phase"):
            with contextlib.suppress(Exception):
                found = _runtype.expected_of(entry, _runtype.peek(directory))
                if found is not None and found["p90"] is not None and not found["fallback"]:
                    return float(found["p90"])
        return cached_estimates(directory).p90(entry.get("label"), entry.get("cmd"))
    return estimate


def memory_estimator(directory: Path) -> _schedule.Estimate:
    """estimate(entry) of its expected peak RSS in MB from history (fathers#9), or None when unknown."""
    def estimate(entry: _schedule.Entry) -> float | None:
        meta = _entry.meta_of(entry)
        run_key = entry.get("run_key")
        return cached_estimates(directory).peak_mb(
            entry.get("label"), entry.get("cmd"), meta=meta,
            run_key=run_key if isinstance(run_key, str) else None)
    return estimate
