"""Shared state for the fake xcrun, docker, tailscale, open and osascript the resource tests put on PATH.

$SPAWNFATHER_FAKE_STATE is one JSON file: {"sims": {udid: {name, state}}, "containers": {id: {name, image,
running}}, "routes": {route: target}, "stp": [pid, ...], "fail": [command words that fail], "calls": [argv, ...]}.
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any


def _state_path() -> str:
    return os.environ.get("SPAWNFATHER_FAKE_STATE") or os.environ["JUNKFATHER_FAKE_STATE"]


def load() -> dict[str, Any]:
    with open(_state_path(), encoding="utf-8") as handle:
        return json.load(handle)


def save(state: dict[str, Any]) -> None:
    path = _state_path()
    with open(path + ".tmp", "w", encoding="utf-8") as handle:
        json.dump(state, handle)
    os.replace(path + ".tmp", path)


def begin(tool: str) -> tuple[dict[str, Any], list[str]]:
    state = load()
    args = sys.argv[1:]
    calls: list[list[str]] = state.setdefault("calls", [])
    calls.append([tool, *args])
    save(state)
    fails: list[list[str]] = state.get("fail") or []
    for failing in fails:
        if [tool, *args][:len(failing)] == failing:
            print(f"{tool}: failing on purpose", file=sys.stderr)
            sys.exit(3)
    return state, args
