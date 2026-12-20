"""Thin wrapper delegating `lanefather gc` to `spawnfather gc` when installed."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from typing import Any

from . import config, state
from .errors import LaneRefused

VERSION = 1


def spawnfather_command() -> str | None:
    return shutil.which("spawnfather")


def gc(args: Any, store: state.Store, project: config.Config | None = None) -> int:
    """Delegate worktree garbage collection to `spawnfather gc`."""
    _ = store, project
    as_json = bool(getattr(args, "json", False))
    dry_run = bool(getattr(args, "dry_run", False))
    found = spawnfather_command()
    if found is None:
        message = "spawnfather is not on PATH; install spawnfather to run worktree gc"
        if as_json:
            print(json.dumps({"v": VERSION, "delegated": False, "error": message}))
            return 3
        raise LaneRefused(message)
    argv = [found, "gc"]
    if dry_run:
        argv.append("--dry-run")
    if as_json:
        argv.append("--json")
    proc = subprocess.run(argv, capture_output=True, text=True)
    if proc.stdout:
        sys.stdout.write(proc.stdout)
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    return proc.returncode
