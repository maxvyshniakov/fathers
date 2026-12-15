"""The project registry: every project whose configuration a command on this machine loaded, so `lanefather status`
reports all of them from anywhere.

  ~/.local/state/lanefather/projects.json   {"v": 1, "projects": [{"state_dir", "common_dir", "config", "repository",
                                                                    "project", "seen"}]}

`LANEFATHER_REGISTRY` names another file. One entry per state directory and repository (its Git common directory):
projects that keep the default state_dir share the directory, and lane ids repeat across projects. A command in a
lane's worktree registers the main checkout's configuration. A command refreshes its project's entry at most every
ten minutes, under an `flock` on `projects.lock`, with an atomic rename; the read-only commands (capabilities, status,
settings, show) never write it.
An entry whose configuration file (or repository, when unconfigured) is missing and that no command has seen for 7
days is dropped; on the default registry, dead temporary entries and vanished ad-hoc `LANEFATHER_STATE` overrides
(whose config names another absolute `state_dir`, unless on an unmounted `/Volumes`, `/mnt`, or `/media` volume) are
dropped immediately, while a missing `state_dir` that still matches its existing config is spared. A project whose
state directory, repository, or config is in a temporary directory — or an ad-hoc `LANEFATHER_STATE` override — is
not registered unless `LANEFATHER_REGISTRY` names the file (put a lasting override in `state_dir` or set
`LANEFATHER_REGISTRY`).
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass
import datetime
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any, cast

from . import config, events, journal, state
from .errors import LaneError
from .gitops import main_checkout

VERSION = 1
REFRESH = 600
FORGET = 7 * 86400
READ_ONLY = ("capabilities", "status", "settings", "show", "stats", "changelog", "wait", "help", "version")


def path() -> Path:
    configured = os.environ.get("LANEFATHER_REGISTRY")
    return Path(os.path.expanduser(configured)) if configured else events.machine_dir() / "projects.json"


def read(registry: Path | None = None) -> list[dict[str, Any]]:
    """The registered projects; a missing or unreadable registry has none."""
    data = state.read_json(registry or path())
    if data is None or data.get("v") != VERSION or not isinstance(data.get("projects"), list):
        return []
    entries = cast(list[Any], data["projects"])
    return [cast(dict[str, Any], entry) for entry in entries
            if isinstance(entry, dict) and isinstance(cast(dict[str, Any], entry).get("state_dir"), str)]


def repository(root: Path) -> str | None:
    """owner/name of the GitHub origin of the checkout at `root`, without a network call."""
    try:
        origin = subprocess.run(["git", "-C", str(root), "remote", "get-url", "origin"], capture_output=True,
                                text=True, timeout=2).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.fullmatch(r"(?:git@github\.com:|https://github\.com/|ssh://git@github\.com/)([\w.-]+/[\w.-]+?)"
                         r"(?:\.git)?/?", origin)
    return match[1] if match else None


def age(entry: dict[str, Any], now: datetime.datetime) -> float:
    """Seconds since a command last saw the entry's project; an unreadable time counts as long ago."""
    try:
        return (now - journal.parse_time(str(entry.get("seen")))).total_seconds()
    except ValueError:
        return float("inf")


def _is_temp_entry(entry: dict[str, Any]) -> bool:
    return any(
        events.temporary(Path(raw))
        for raw in (entry.get("state_dir"), entry.get("config"), entry.get("common_dir"))
        if isinstance(raw, str) and raw
    )


def _on_unmounted_volume(path: Path) -> bool:
    """True when `path` sits under a removable/external mount root (`/Volumes/<name>`, `/mnt/<name>`,
    `/media/<name>`) whose mount point directory does not currently exist."""
    parts = path.parts
    if len(parts) >= 3 and parts[0] == os.sep and parts[1] in ("Volumes", "mnt", "media"):
        return not Path(os.sep, parts[1], parts[2]).is_dir()
    return False


def _same_path(left: Path, right: Path) -> bool:
    try:
        return left.expanduser().resolve() == right.expanduser().resolve()
    except OSError:
        return left.expanduser().absolute() == right.expanduser().absolute()


def _overridden_state_dir(entry: dict[str, Any], configured_cache: dict[str, Path | None] | None = None) -> bool:
    """True when `entry` names a readable config file whose own absolute `state_dir` differs from
    `entry["state_dir"]` (e.g. a one-off `LANEFATHER_STATE` test override that leaked into the registry)."""
    configured = entry.get("config")
    raw_state = entry.get("state_dir")
    if not isinstance(configured, str) or not isinstance(raw_state, str):
        return False
    cfg_path = Path(configured)
    if not cfg_path.is_file():
        return False
    expected: Path | None
    if configured_cache is not None and configured in configured_cache:
        expected = configured_cache[configured]
    else:
        try:
            loaded = config.load(cfg_path)
            expanded = Path(os.path.expanduser(loaded.state_dir))
            expected = expanded if expanded.is_absolute() else None
        except Exception:
            expected = None
        if configured_cache is not None:
            configured_cache[configured] = expected
    if expected is None:
        return False
    return not _same_path(Path(raw_state), expected)


def forgotten(
    entry: dict[str, Any],
    now: datetime.datetime,
    *,
    configured_cache: dict[str, Path | None] | None = None,
) -> bool:
    """True when a registry entry should be dropped (fathers#313):
    - missing config (or repo when unconfigured): immediately on the default registry if temporary, else after 7 days;
    - missing `state_dir` with an existing target: on the default registry, immediately if temporary or if its
      `state_dir` differs from the project's readable absolute config `state_dir` (7 days when on an unmounted
      `/Volumes`, `/mnt`, or `/media` mount); spared when `state_dir` still matches the project's config."""
    configured, common = entry.get("config"), entry.get("common_dir")
    raw_state = entry.get("state_dir")
    missing_target = (not Path(configured).is_file() if isinstance(configured, str)
                      else isinstance(common, str) and not Path(common).is_dir())
    state_path = Path(raw_state) if isinstance(raw_state, str) and raw_state else None
    missing_state = state_path is not None and not state_path.is_dir()
    default_registry = not os.environ.get("LANEFATHER_REGISTRY")
    if missing_target:
        if default_registry and _is_temp_entry(entry):
            return True
        return age(entry, now) > FORGET
    if missing_state and state_path is not None:
        if default_registry and _is_temp_entry(entry):
            return True
        if default_registry and _overridden_state_dir(entry, configured_cache):
            if _on_unmounted_volume(state_path):
                return age(entry, now) > FORGET
            return True
    return False


def checkout(project: config.Config) -> tuple[str | None, Path | None]:
    """The Git common directory of the project's repository and its configuration in the main checkout: a command
    run in a lane's worktree registers the project, not the worktree."""
    where = project.path.parent if project.path is not None else Path.cwd()
    try:
        found = subprocess.run(["git", "-C", str(where), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                               capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        return None, project.path
    if found.returncode:
        return None, project.path
    common = found.stdout.strip()
    main = Path(main_checkout(common))
    if project.path is not None and (main / project.path.name).is_file():
        return common, main / project.path.name
    return common, project.path


def _state_overridden(project: config.Config, directory: Path) -> bool:
    """True when the environment overrides `state_dir` to a directory different from `project.state_dir`."""
    if not project.env("STATE"):
        return False
    configured_dir = Path(os.path.expanduser(project.state_dir))
    return not _same_path(directory, configured_dir)


def note(project: config.Config) -> None:
    """Record or refresh `project` as a command loads it. Never fails or stalls the command: a command outside a
    Git repository registers nothing, temporary projects and ad-hoc `LANEFATHER_STATE` overrides stay out of the
    default user registry, and a registry lock held for more than a second skips the refresh (fathers#313)."""
    with contextlib.suppress(Exception):
        directory = state.Store(project).directory.expanduser().absolute()
        registry = path()
        explicit_registry = bool(os.environ.get("LANEFATHER_REGISTRY"))
        if not explicit_registry and (events.temporary(directory) or _state_overridden(project, directory)):
            return
        now = datetime.datetime.now(datetime.UTC)
        known = read(registry)
        cfg_cache: dict[str, Path | None] = {}
        stale = any(forgotten(entry, now, configured_cache=cfg_cache) for entry in known)
        # The common case without a git call: a fresh entry for this state directory and configuration file.
        if project.path is not None and not stale and any(
                entry["state_dir"] == str(directory) and entry.get("config") == str(project.path)
                and age(entry, now) < REFRESH for entry in known):
            return
        common, configured_path = checkout(project)
        if common is None:
            return
        if not explicit_registry and (
            events.temporary(Path(common))
            or (configured_path is not None and events.temporary(configured_path))
        ):
            return
        configured = str(configured_path) if configured_path is not None else None
        key = (str(directory), common)
        name = journal.project_name(project)
        found = next((entry for entry in known if identity(entry) == key), None)
        if (found is not None and found.get("config") == configured and found.get("project") == name
                and age(found, now) < REFRESH and not stale):
            return
        registry.parent.mkdir(parents=True, exist_ok=True)
        with open(registry.with_name("projects.lock"), "a") as lock:
            if not events.hold(lock, events.LOCK_WAIT):
                return
            lock_cache: dict[str, Path | None] = {}
            entries = [
                entry for entry in read(registry)
                if identity(entry) != key and not forgotten(entry, now, configured_cache=lock_cache)
            ]
            entries.append({"state_dir": key[0], "common_dir": common, "config": configured, "project": name,
                            "repository": repository(Path(main_checkout(common))),
                            "seen": now.strftime(journal.LEDGER_TIME)})
            entries.sort(key=lambda entry: (entry["state_dir"], str(entry.get("common_dir"))))
            # 0600 as the temporary file it was written through before fathers#129.
            state.atomic_write(registry, json.dumps({"v": VERSION, "projects": entries}, indent=2) + "\n", mode=0o600)


def identity(entry: dict[str, Any]) -> tuple[str, str | None]:
    """A project is its state directory and its repository: projects that leave state_dir at the default share
    the directory, and lane ids repeat across projects."""
    common = entry.get("common_dir")
    return str(entry["state_dir"]), common if isinstance(common, str) else None


@dataclass(frozen=True)
class Project:
    """A registered project as the commands that act across projects read it: its configuration, its state
    directory and its repository (fathers#157). `configured` is the configuration file's path, None without one."""
    name: str
    config: config.Config
    directory: Path
    common: str | None
    configured: str | None
    repository: str | None


def projects(registry: Path | None = None) -> list[tuple[dict[str, Any], Project | None, str | None]]:
    """Each registered project that is not forgotten: (its entry, the project, None), or (its entry, None, why it
    cannot be read). status and done --finished read the registry through this one resolution."""
    now = datetime.datetime.now(datetime.UTC)
    found: list[tuple[dict[str, Any], Project | None, str | None]] = []
    cfg_cache: dict[str, Path | None] = {}
    for entry in read(registry):
        if forgotten(entry, now, configured_cache=cfg_cache):
            continue
        directory = Path(entry["state_dir"])
        configured = entry.get("config") if isinstance(entry.get("config"), str) else None
        try:
            if configured is not None and not Path(configured).is_file():
                raise LaneError(f"config not found at {configured}")
            project = config.load(Path(configured)) if configured is not None else config.Config()
            if not directory.is_dir():
                raise LaneError(f"state directory {directory} not found")
        except LaneError as error:
            found.append((entry, None, str(error)))
            continue
        common = entry.get("common_dir") if isinstance(entry.get("common_dir"), str) else None
        name = (journal.project_name(project) if configured is not None
                else str(entry.get("project") or project.project))
        repository = entry.get("repository") if isinstance(entry.get("repository"), str) else None
        found.append((entry, Project(name, project, directory, common, configured, repository), None))
    return found
