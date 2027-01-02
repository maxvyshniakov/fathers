"""`lanefather status`: the registered projects of this machine, each with its full run (`fullrun`)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import config, events, fullrun, journal, registry
from .errors import LaneError

VERSION = 1
POLL = 5


def _full_run(common: Any) -> dict[str, Any] | None:
    if not isinstance(common, str):
        return None
    try:
        return fullrun.report(common)
    except LaneError as error:  # one broken repository does not hide the others
        return {"error": str(error)}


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
            "full_run": _full_run(entry.get("common_dir")),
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
            full = item["full_run"]
            if full is not None:
                lines = [full["error"]] if "error" in full else fullrun.report_lines(full)
                print("\n".join(f"    {line}" for line in lines))
    return 0
