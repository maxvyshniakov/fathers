"""The event log: one JSON line per ledger entry, in Godfather's shared event schema, version 1."""
from __future__ import annotations

import datetime
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from fathers_common import events as _common_events

SCHEMA = _common_events.SCHEMA_VERSION
SOURCE = "lanefather"
TAG = "lane"
AGENTS = (
    ("ANTIGRAVITY_CONVERSATION_ID", "antigravity"),
    ("ANTIGRAVITY_SESSION_ID", "antigravity"),
    ("CODEX_THREAD_ID", "codex"),
    ("CLAUDE_CODE_SESSION_ID", "claude-code"),
    ("T3CODE_THREAD_ID", "t3-code"),
    ("T3_THREAD_ID", "t3-code"),
    ("T3_CODE_THREAD_ID", "t3-code"),
    ("T3_SESSION_ID", "t3-code"),
)
MAX_LINE = _common_events.MAX_LINE
ROTATE_AT = _common_events.ROTATE_AT
MAX_DEPTH = _common_events.MAX_DEPTH
MAX_STRING = _common_events.MAX_STRING
MAX_COMMAND = _common_events.MAX_COMMAND
LOCK_WAIT = _common_events.LOCK_WAIT

KINDS: dict[str, str] = {
    "gate.finished": "the batch gate finished (error when red)",
    "full.finished": "the full run of dev has a result (warn when unstable, error when red)",
    "full.taken": "somebody took a red full run",
    "perf.finished": "the perf suite finished (error when red)",
    "promote.step": "an install or deploy step finished (error on a non-zero exit)",
    "promote.finished": "promote moved dev (and main) (warn when a local branch did not move)",
    "sync.finished": "sync moved the local branches (warn when one failed)",
    "landing.lock_taken": "a stale landing lock was taken over (warn)",
    "ticket.release_commented": "a release commented on the issues it fixes",
    "ticket.failed": "a ticket rule failed; the action went on (warn)",
    "override": "an escape hatch overrode a refusal (warn)",
    "cli.internal_error": "an unexpected exception stopped a command (error)",
}


def machine_dir() -> Path:
    return Path.home() / ".local" / "state" / "lanefather"


def path() -> Path:
    configured = os.environ.get("LANEFATHER_EVENTS")
    return Path(os.path.expanduser(configured)) if configured else machine_dir() / "events.jsonl"


def temporary(directory: Path) -> bool:
    try:
        resolved = directory.expanduser().resolve()
    except OSError:
        return False
    roots = {Path(tempfile.gettempdir()).resolve(), Path("/tmp").resolve(), Path("/var/folders").resolve()}
    return any(resolved == root or root in resolved.parents for root in roots)


def host_name() -> str:
    return _common_events.host_name()


def timestamp(moment: datetime.datetime) -> str:
    return _common_events.timestamp(moment)


def actor() -> dict[str, Any]:
    """Who causes the event: the agent session this process runs for, else the process. A command Godfather runs
    carries `via: godfather` (`GODFATHER_ACTOR` is `godfather/<version>`)."""
    found: dict[str, Any] = {"type": "process", "pid": os.getpid()}
    for var, name in AGENTS:
        session = os.environ.get(var, "").strip()
        if session:
            found.update(type="agent", session=_common_events.clean(session, 1, 200), name=name)
            break
    via = os.environ.get("GODFATHER_ACTOR", "").split("/", 1)[0].strip()
    if re.fullmatch(r"[a-z][a-z0-9-]{0,31}", via):
        found["via"] = via
    return found


def event(
    kind: str,
    subject: dict[str, Any],
    details: dict[str, Any],
    level: str = "info",
    moment: datetime.datetime | None = None,
) -> dict[str, Any]:
    return _common_events.build_event(
        SOURCE,
        kind,
        subject,
        actor(),
        details,
        level=level,
        moment=moment,
    )


def append(record: dict[str, Any], target: Path | None = None) -> bool:
    return _common_events.append_event(target or path(), record)
