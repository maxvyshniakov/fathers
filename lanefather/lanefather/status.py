"""`lanefather status --json`: minimal compatibility snapshot of registered projects on this machine."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import config, events, journal, registry

VERSION = 1
POLL = 5


def snapshot(registry_path: Path | None = None) -> dict[str, Any]:
    """Read-only snapshot of registered projects; returns empty `lanes` lists for backwards compatibility."""
    target = registry_path or registry.path()
    projects: list[dict[str, Any]] = []
    for entry in registry.read(target):
        state_dir = str(entry.get("state_dir") or "")
        project_name = str(entry.get("project") or Path(state_dir).name or "unknown")
        projects.append({
            "project": project_name,
            "state_dir": state_dir,
            "config": entry.get("config"),
            "repository": entry.get("repository"),
            "checkout": entry.get("common_dir"),
            "active": 0,
            "planned": 0,
            "gate": None,
            "lanes": [],
        })
    return {
        "v": VERSION,
        "host": events.host_name(),
        "time": journal.now(),
        "registry": str(target),
        "projects": projects,
    }


def command(args: Any, project: config.Config = config.DEFAULT) -> int:
    _ = project
    report = snapshot()
    if getattr(args, "json", False):
        print(json.dumps(report, sort_keys=True))
    else:
        print(f"lanefather on {report['host']}: {len(report['projects'])} registered project(s)")
        for item in report["projects"]:
            print(f"  {item['project']}  {item['state_dir']}")
    return 0
