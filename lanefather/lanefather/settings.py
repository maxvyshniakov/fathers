"""Machine-local settings: `~/.config/lanefather/settings.json` (`LANEFATHER_SETTINGS` names another).

  lanefather settings [--json]                                  the schema and the current values
  lanefather settings check KEY VALUE [--json]                  validate without saving
  lanefather settings set KEY VALUE [--revision R] [--json]     save; refused when R no longer matches
  lanefather settings reset (KEY | --all) [--revision R] [--json]

Exit codes: 0 done, 2 invalid, 3 conflict (stale --revision), 5 read-only.
"""
from __future__ import annotations

from collections.abc import Callable
import contextlib
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any, cast

from . import config, state

VERSION = 1
CONFLICT, INVALID, READ_ONLY = 3, 2, 5


class SettingError(Exception):
    def __init__(self, message: str, code: int = INVALID):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Knob:
    key: str
    label: str
    type: str
    default: Any
    variables: tuple[str, ...]
    description: str
    choices: tuple[tuple[str, str], ...] = ()


def priority_knob(phase: str) -> Knob:
    setting = "PRIORITY_" + phase.upper().replace("-", "_")
    return Knob(
        f"slots.priority.{phase}",
        f"{phase} priority",
        "choice",
        "project",
        (setting, "PRIORITY"),
        f"The Slotfather priority of this machine's {phase} runs; project follows [slots.priority] and the built-in.",
        (("project", "Project"), ("interactive", "Interactive"), ("normal", "Normal"), ("batch", "Batch")),
    )


KNOBS: tuple[Knob, ...] = tuple(priority_knob(phase) for phase in config.SLOT_PHASES)
BY_KEY = {knob.key: knob for knob in KNOBS}


def path() -> Path:
    configured = os.environ.get("LANEFATHER_SETTINGS")
    if configured:
        return Path(os.path.expanduser(configured))
    return Path.home() / ".config" / "lanefather" / "settings.json"


def _raw() -> bytes:
    try:
        return path().read_bytes()
    except FileNotFoundError:
        return b""
    except OSError as error:
        raise SettingError(f"{path()}: {error}", READ_ONLY) from None


def revision(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def parse(knob: Knob, raw_value: str) -> Any:
    cleaned = raw_value.strip().lower()
    valid = {choice for choice, _ in knob.choices}
    if cleaned not in valid:
        raise SettingError(f"{knob.key}: expected one of {', '.join(sorted(valid))}, got {raw_value!r}")
    return cleaned


def stored(raw: bytes) -> dict[str, Any]:
    """Strictly parse the settings file's `settings` map (preserving unknown keys); refuse corrupt JSON or v != 1."""
    if not raw.strip():
        return {}
    try:
        data: Any = json.loads(raw)
    except ValueError as error:
        raise SettingError(f"{path()}: corrupt settings JSON ({error}); refusing to overwrite", READ_ONLY) from None
    if not isinstance(data, dict):
        raise SettingError(f"{path()}: settings file must be a JSON object; refusing to overwrite", READ_ONLY)
    doc = cast(dict[str, Any], data)
    ver = doc.get("v")
    if type(ver) is not int or ver != VERSION:
        raise SettingError(f"{path()}: unsupported settings version {ver!r}; refusing to overwrite", READ_ONLY)
    values = doc.get("settings")
    if not isinstance(values, dict):
        raise SettingError(f"{path()}: settings field must be an object; refusing to overwrite", READ_ONLY)
    return dict(cast(dict[str, Any], values))


def saved(raw: bytes | None = None) -> dict[str, Any]:
    try:
        content = path().read_bytes() if raw is None else raw
    except OSError:
        return {}
    try:
        values = stored(content)
    except SettingError:
        return {}
    found: dict[str, Any] = {}
    for key, val in values.items():
        knob = BY_KEY.get(key)
        with contextlib.suppress(SettingError):
            if knob is not None:
                found[key] = parse(knob, str(val))
    return found


def value(key: str) -> Any:
    knob = BY_KEY.get(key)
    if knob is None:
        return None
    return saved().get(key, knob.default)


def _env_override(knob: Knob, project: config.Config) -> tuple[str, str] | None:
    for var in knob.variables:
        found = project.lookup(var)
        if found and found[1]:
            return found
    return None


def snapshot(project: config.Config | None = None, *, raw: bytes | None = None) -> dict[str, Any]:
    cfg = project or config.DEFAULT
    content = _raw() if raw is None else raw
    rev = revision(content)
    current = saved(content)
    rows: list[dict[str, Any]] = []
    for knob in KNOBS:
        env_hit = _env_override(knob, cfg)
        if env_hit is not None:
            val, source, writable = env_hit[1], f"env:{env_hit[0]}", False
        elif knob.key in current:
            val, source, writable = current[knob.key], "saved", True
        else:
            val, source, writable = knob.default, "default", True
        rows.append({
            "key": knob.key,
            "label": knob.label,
            "type": knob.type,
            "value": val,
            "default": knob.default,
            "source": source,
            "writable": writable,
            "revision": rev,
            "description": knob.description,
            "choices": [{"value": k, "label": label} for k, label in knob.choices],
        })
    return {
        "v": VERSION,
        "tool": "lanefather",
        "path": str(path()),
        "revision": rev,
        "sections": [{"name": "Slots", "settings": rows}],
        "settings": rows,
    }


def _mutate(
    project: config.Config,
    expected_revision: str | None,
    change: Callable[[dict[str, Any]], dict[str, Any]],
) -> tuple[int, dict[str, Any]]:
    target = path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        lock_path = target.with_name("settings.lock")
        with open(lock_path, "a", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            raw = _raw()
            if expected_revision is not None and revision(raw) != expected_revision:
                return CONFLICT, snapshot(project, raw=raw)
            current = stored(raw)
            updated = change(current)
            payload = json.dumps({"v": VERSION, "settings": updated}, indent=2, sort_keys=True) + "\n"
            state.atomic_write(target, payload, mode=0o600)
            return 0, snapshot(project, raw=payload.encode("utf-8"))
    except OSError as error:
        raise SettingError(f"{target}: {error}", READ_ONLY) from None


def command(args: Any, project: config.Config = config.DEFAULT) -> int:
    action: str | None = getattr(args, "action", None)
    key: str | None = getattr(args, "key", None)
    raw_value: str | None = getattr(args, "value", None)
    reset_all: bool = bool(getattr(args, "all", False))
    expected_rev: str | None = getattr(args, "revision", None)
    as_json: bool = bool(getattr(args, "json", False))

    try:
        if action is None:
            report = snapshot(project)
            if as_json:
                print(json.dumps(report, sort_keys=True))
            else:
                for row in report["settings"]:
                    print(f"{row['key']} = {row['value']} ({row['source']})")
            return 0

        if action in ("check", "set"):
            if not key or raw_value is None:
                raise SettingError(f"settings {action} requires KEY and VALUE")
            knob = BY_KEY.get(key)
            if knob is None:
                raise SettingError(f"unknown setting {key!r}")
            env_hit = _env_override(knob, project)
            if env_hit is not None:
                raise SettingError(f"{key} is set by {env_hit[0]} in the environment", READ_ONLY)
            parsed = parse(knob, raw_value)
            if action == "check":
                reply = {"v": VERSION, "ok": True, "key": key, "value": parsed, "valid": True}
                print(json.dumps(reply, sort_keys=True) if as_json else f"{key} = {parsed}")
                return 0
            code, report = _mutate(project, expected_rev, lambda cur: {**cur, key: parsed})
            if as_json:
                print(json.dumps(report, sort_keys=True))
            elif code == CONFLICT:
                print(f"lanefather: settings changed (revision {report['revision']})", file=sys.stderr)
            else:
                print(f"{key} = {parsed}")
            return code

        if action == "reset":
            if reset_all and key is not None:
                raise SettingError("settings reset takes either KEY or --all, not both")
            if reset_all:
                code, report = _mutate(
                    project,
                    expected_rev,
                    lambda cur: {k: v for k, v in cur.items() if k not in BY_KEY},
                )
            else:
                if not key or key not in BY_KEY:
                    raise SettingError(f"unknown setting {key!r}")
                env_hit = _env_override(BY_KEY[key], project)
                if env_hit is not None:
                    raise SettingError(f"{key} is set by {env_hit[0]} in the environment", READ_ONLY)
                code, report = _mutate(project, expected_rev, lambda cur: {k: v for k, v in cur.items() if k != key})
            if as_json:
                print(json.dumps(report, sort_keys=True))
            elif code == CONFLICT:
                print(f"lanefather: settings changed (revision {report['revision']})", file=sys.stderr)
            else:
                print("settings reset" if reset_all else f"{key} reset")
            return code
    except SettingError as error:
        if as_json:
            print(json.dumps({"v": VERSION, "ok": False, "error": str(error), "code": error.code}, sort_keys=True))
        else:
            print(f"lanefather: {error}", file=sys.stderr)
        return error.code
    except OSError as error:
        if as_json:
            print(json.dumps({"v": VERSION, "ok": False, "error": str(error), "code": READ_ONLY}, sort_keys=True))
        else:
            print(f"lanefather: {error}", file=sys.stderr)
        return READ_ONLY

    raise SettingError(f"unknown settings action {action!r}")
