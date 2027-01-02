"""The client of slotfather, the machine-wide scheduler of slot requests and leases."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from typing import Any, cast

from . import config, settings
from .errors import LaneError

TIMED_OUT = 75
PRIORITIES = config.PRIORITIES
PHASES = config.SLOT_PHASES
DEFAULT_PRIORITIES = {"check": "normal", "gate": "interactive", "perf": "batch"}
PRIORITY_META = "lanefather.priority"
META_KEY = re.compile(r"[a-z0-9_.-]{1,32}")
META_VALUE_LIMIT, META_KEYS_LIMIT = 200, 16


class Unavailable(Exception):
    """slotfather is not installed or did not answer."""


def command() -> str | None:
    return shutil.which("slotfather")


def leased() -> bool:
    return bool(os.environ.get("SLOTFATHER_LEASE"))


def lease_count() -> int | None:
    if not leased():
        return None
    for var in ("SLOTFATHER_SLOTS", "SLOTFATHER_COUNT"):
        value = os.environ.get(var, "")
        if value.isdigit() and int(value) > 0:
            return int(value)
    return None


def warn_outer_lease(cmd: str, wanted: int | None = None, *, prog: str = "lanefather") -> bool:
    if not leased():
        return False
    held = lease_count()
    if held is not None:
        slot_word = "slot" if held == 1 else "slots"
        budget = f" (needed {wanted})" if wanted is not None and held < wanted else ""
        detail = f"an outer Slotfather lease of {held} {slot_word}{budget}"
    else:
        detail = "an outer Slotfather lease"
    print(
        f"lane: warning: `{prog} {cmd}` is running inside {detail}; `{prog} {cmd}` leases for itself",
        file=sys.stderr,
    )
    return True


def priority_setting(phase: str) -> str:
    return "PRIORITY_" + phase.upper().replace("-", "_")


def phase_priority(phase: str, fallback: str | None = None, *,
                   project: config.Config = config.DEFAULT) -> tuple[str, str]:
    if phase not in PHASES:
        raise ValueError(f"unknown slot phase {phase!r}")
    known = {"LANEFATHER_" + priority_setting(name) for name in (*PHASES, "post-merge", "rerun")}
    stray = sorted(key for key in os.environ if key.startswith("LANEFATHER_PRIORITY_") and key not in known)
    if stray:
        raise LaneError(f"{', '.join(stray)} names no phase; the phases are {', '.join(sorted(known))}")
    for setting in (priority_setting(phase), "PRIORITY"):
        found = project.lookup(setting)
        if found and found[1]:
            if found[1] not in PRIORITIES:
                raise LaneError(f"{found[0]}={found[1]!r} is not a Slotfather priority; use {', '.join(PRIORITIES)}")
            return found[1], found[0]
    machine = settings.value(f"slots.priority.{phase}")
    if machine in PRIORITIES:
        return machine, f"lanefather settings slots.priority.{phase}"
    table = dict(project.slot_priority)
    for key in (phase, "default"):
        if key in table:
            return table[key], f"{config.CONFIG_NAME} [slots.priority] {key}"
    return fallback or DEFAULT_PRIORITIES[phase], "built-in"


def priority_meta(priority: str, source: str) -> dict[str, str]:
    return {PRIORITY_META: f"{priority} ({source})"}


def clean_meta(meta: dict[str, Any]) -> dict[str, str]:
    result: dict[str, str] = {}
    for key, value in meta.items():
        if key in ("class", "priority", "ticket"):
            raise ValueError(f"{key} is a request field, not metadata")
        if value is None or value == "" or not META_KEY.fullmatch(str(key)):
            continue
        result[str(key)] = "".join(c if c.isprintable() else " " for c in str(value))[:META_VALUE_LIMIT]
    return dict(list(result.items())[:META_KEYS_LIMIT])


def lease_meta(meta: dict[str, Any] | None = None) -> dict[str, str]:
    found: dict[str, Any] = {}
    session = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if session:
        found["session"] = session
    found.update(meta or {})
    return clean_meta(found)


def ticket_value(ticket: str | None) -> str | None:
    if not ticket or ticket == "none":
        return None
    if len(ticket) > META_VALUE_LIMIT or not ticket.isprintable():
        raise ValueError("ticket must be a short printable identifier")
    return ticket.lstrip("#") if ticket.lstrip("#").isdigit() else ticket


def wrap(count: int | str, label: str, argv: list[str], wait: float | None = None,
         meta: dict[str, Any] | None = None, priority: str = "normal", yieldable: bool = False,
         ticket: str | None = None, required: bool = False, min_count: int | None = None) -> list[str]:
    if priority not in PRIORITIES:
        raise ValueError(f"request priority {priority!r} is not one of {', '.join(PRIORITIES)}")
    ticket = ticket_value(ticket)
    tags = lease_meta(meta)
    found = command()
    if required and found is None:
        raise Unavailable("slotfather is not on PATH; a required execution lease cannot be acquired")
    if found is None or (leased() and not required):
        return list(argv)
    slot_spec = (f"{max(1, min_count)}-{count}"
                 if min_count is not None and type(count) is int and 1 <= min_count < count and supports_range()
                 else str(count))
    flags = [part for key, value in tags.items() for part in ("--meta", f"{key}={value}")]
    return [found, "run", "-n", slot_spec, "--label", label, *flags, "--priority", priority,
            *(("--ticket", ticket) if ticket else ()),
            *(("--yieldable",) if yieldable else ()), *(("--wait", f"{wait:g}") if wait is not None else ()),
            "--", *argv]


def queue_environment(label: str, priority: str = "normal", yieldable: bool = False, *,
                      project: config.Config = config.DEFAULT, ticket: str | None = None,
                      min_jobs: int | None = None, **meta: Any) -> dict[str, str]:
    if priority not in PRIORITIES:
        raise ValueError(f"request priority {priority!r} is not one of {', '.join(PRIORITIES)}")
    prefix = project.slot_env
    env = {
        f"{prefix}_LABEL": label,
        f"{prefix}_PRIORITY": priority,
        f"{prefix}_TICKET": ticket_value(ticket) or "",
        f"{prefix}_META": json.dumps(clean_meta(meta), sort_keys=True),
        f"{prefix}_YIELDABLE": "1" if yieldable else "",
    }
    if min_jobs is not None:
        env[f"{prefix}_MIN_JOBS"] = str(min_jobs)
    return env


def queue_wait(project: config.Config) -> float | None:
    """Seconds a run waits for its lease before it gives up (`<slot_env>_WAIT`), or None: as long as it takes."""
    value = os.environ.get(f"{project.slot_env}_WAIT", "").strip()
    return float(value) if value.isdigit() and int(value) > 0 else None


def ask(*args: str) -> str:
    found = command()
    if found is None:
        raise Unavailable("slotfather is not on PATH")
    try:
        result = subprocess.run([found, *args], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as error:
        raise Unavailable(f"slotfather {' '.join(args)}: {error}") from None
    if result.returncode:
        raise Unavailable(f"slotfather {' '.join(args)} exited {result.returncode}: "
                          f"{(result.stderr or result.stdout).strip()[:300]}")
    return result.stdout


def advise(maximum: int | None = None, exclusive: bool = False) -> dict[str, Any]:
    output = ask("advise", *(("--max", str(maximum)) if maximum else ()), *(("--exclusive",) if exclusive else ()))
    try:
        advice = json.loads(output)
        int(advice["jobs"])
    except (ValueError, KeyError, TypeError):
        raise Unavailable(f"slotfather advise printed no worker budget: {output.strip()[:300]}") from None
    return advice


def total() -> int:
    output = ask("slots")
    found = re.match(r"\s*(\d+)", output)
    if not found:
        raise Unavailable(f"slotfather slots printed no capacity: {output.strip()[:300]}")
    return int(found.group(1))


def known_total() -> int | None:
    """The machine's slots, or None when Slotfather is missing, too old to say or has none."""
    try:
        return total() or None
    except Unavailable:
        return None


def capabilities(timeout: float = 2.0) -> dict[str, Any] | None:
    found = command()
    if found is None:
        return None
    try:
        result = subprocess.run([found, "capabilities", "--json"], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode:
        return None
    try:
        data: Any = json.loads(result.stdout)
    except ValueError:
        return None
    return cast(dict[str, Any], data) if isinstance(data, dict) else None


def supports_range() -> bool:
    data = capabilities()
    if not data:
        return False
    features: Any = data.get("features")
    if isinstance(features, list) and "slot-range" in features:
        return True
    run_info: Any = data.get("run")
    return isinstance(run_info, dict) and cast(dict[str, Any], run_info).get("slot_range") is True
