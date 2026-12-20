"""The ledger: one line per action in <state>/ledger.log, mirrored to the machine-wide event log."""
from __future__ import annotations

import datetime
import os
from pathlib import Path
import subprocess
from typing import Any

from . import config, events, state
from .gitops import main_checkout

LEDGER_TIME = "%Y-%m-%dT%H:%M:%SZ"


def now() -> str:
    return datetime.datetime.now(datetime.UTC).strftime(LEDGER_TIME)


def parse_time(text: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))


def git_output(cwd: Path, *args: str) -> str:
    try:
        found = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return found.stdout.strip() if found.returncode == 0 else ""


def project_name(project: config.Config | None = None) -> str:
    cfg = project or config.DEFAULT
    if cfg.project != config.DEFAULT.project:
        return cfg.project
    if cfg.path is not None:
        return cfg.path.parent.name
    common = git_output(Path.cwd(), "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(main_checkout(common)).name if common else cfg.project


def ledger(
    message: str,
    *,
    kind: str,
    subject: dict[str, Any] | None = None,
    details: dict[str, Any] | None = None,
    level: str = "info",
    store: state.Store | None = None,
    directory: Path | None = None,
    project: config.Config | None = None,
) -> None:
    """Write one ledger line and mirror it to the machine-wide event log."""
    moment = datetime.datetime.now(datetime.UTC)
    cfg = store.project if store is not None else (project or config.DEFAULT)
    where = store.directory if store is not None else (directory or state.Store(cfg).directory)
    where.mkdir(parents=True, exist_ok=True)
    with open(where / "ledger.log", "a", encoding="utf-8") as handle:
        handle.write(f"{moment.strftime(LEDGER_TIME)} {message}\n")
    try:
        if events.temporary(where) and not os.environ.get("LANEFATHER_EVENTS"):
            return
        about = dict(subject if subject is not None else {"type": "project", "id": str(where)})
        about.setdefault("project", project_name(cfg))
        about.setdefault("state_dir", str(where))
        events.append(events.event(kind, about, {"message": message, **(details or {})}, level, moment))
    except Exception:
        return
