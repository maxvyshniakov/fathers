"""The project registry: every project whose configuration a command on this machine loaded."""
from __future__ import annotations

import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any, cast

from . import config, events, journal, state
from .gitops import main_checkout

VERSION = 1
REFRESH = 600
FORGET = 7 * 86400
READ_ONLY = ("capabilities", "status", "settings", "changelog", "help", "version", "tickets")


def path() -> Path:
    configured = os.environ.get("LANEFATHER_REGISTRY")
    return Path(os.path.expanduser(configured)) if configured else events.machine_dir() / "projects.json"


def read(registry_path: Path | None = None) -> list[dict[str, Any]]:
    data = state.read_json(registry_path or path())
    if data is None or data.get("v") != VERSION or not isinstance(data.get("projects"), list):
        return []
    entries = cast(list[Any], data["projects"])
    return [
        cast(dict[str, Any], entry)
        for entry in entries
        if isinstance(entry, dict) and isinstance(cast(dict[str, Any], entry).get("state_dir"), str)
    ]


def repository(root: Path) -> str | None:
    try:
        origin = subprocess.run(["git", "-C", str(root), "remote", "get-url", "origin"], capture_output=True,
                                text=True, timeout=2).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.fullmatch(
        r"(?:git@github\.com:|https://github\.com/|ssh://git@github\.com/)([\w.-]+/[\w.-]+?)(?:\.git)?/?",
        origin,
    )
    return match[1] if match else None


def age(entry: dict[str, Any], now: datetime.datetime) -> float:
    try:
        return (now - journal.parse_time(str(entry.get("seen")))).total_seconds()
    except ValueError:
        return float("inf")


def _same_path(left: Path, right: Path) -> bool:
    try:
        return left.expanduser().resolve() == right.expanduser().resolve()
    except OSError:
        return left.expanduser().absolute() == right.expanduser().absolute()


def register(project: config.Config, store: state.Store, cwd: Path | None = None) -> None:
    """Record this project in the machine registry unless it is a temporary directory."""
    if not os.environ.get("LANEFATHER_REGISTRY") and events.temporary(store.directory):
        return
    here = cwd or Path.cwd()
    common = journal.git_output(here, "rev-parse", "--path-format=absolute", "--git-common-dir")
    root = Path(main_checkout(common)) if common else (project.path.parent if project.path else here)
    if not os.environ.get("LANEFATHER_REGISTRY") and events.temporary(root):
        return
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.datetime.now(datetime.UTC)
    entry: dict[str, Any] = {
        "state_dir": str(store.directory),
        "common_dir": os.path.realpath(common) if common else None,
        "config": str(project.path) if project.path else None,
        "repository": repository(root),
        "project": journal.project_name(project),
        "seen": journal.now(),
    }
    lock_path = target.with_name("projects.lock")
    try:
        with open(lock_path, "a", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            entries = read(target)
            updated: list[dict[str, Any]] = []
            matched = False
            for existing in entries:
                same_state = _same_path(Path(str(existing["state_dir"])), store.directory)
                same_common = existing.get("common_dir") == entry["common_dir"]
                if same_state and same_common:
                    if age(existing, now) < REFRESH and existing.get("config") == entry["config"]:
                        return
                    updated.append(entry)
                    matched = True
                elif age(existing, now) < FORGET or Path(str(existing["state_dir"])).exists():
                    updated.append(existing)
            if not matched:
                updated.append(entry)
            state.atomic_write(target, json.dumps({"v": VERSION, "projects": updated}, indent=2) + "\n")
    except OSError:
        return
