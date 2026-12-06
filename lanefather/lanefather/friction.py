"""Fail-open agent-friction journal writer for `package-misuse` review findings (fathers#111).

Implements `friction-contract.json` v1 directly in standard-library Python without subprocesses:
each `package-misuse` finding naming a package appends one compact JSON line to `$FRICTION_JOURNAL`
or `$XDG_STATE_HOME/friction/events.jsonl` when Mastack friction is configured on the machine.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any, cast

from . import events, journal, state

SCHEMA = 1
FIELDS = (
    "v",
    "ts",
    "project",
    "package",
    "kind",
    "component",
    "rule",
    "detail",
    "session",
    "source",
    "why",
    "file",
    "fingerprint",
)
DETAIL_LIMIT = 500
LINE_LIMIT = 4000
SESSION_ENV = ("FRICTION_SESSION", "CLAUDE_CODE_SESSION_ID", "CODEX_SESSION_ID")
TAIL_SCAN_BYTES = 4 * 1024 * 1024
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def _units(text: str) -> int:
    """Length in UTF-16 code units, matching JavaScript string length."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _cut(text: str, units: int) -> str:
    """First `units` UTF-16 code units (may leave half a surrogate pair, escaped on JSON output)."""
    return text.encode("utf-16-le", "surrogatepass")[: 2 * units].decode("utf-16-le", "surrogatepass")


def _json_line(item: dict[str, Any]) -> str:
    text = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
    return _LONE_SURROGATE.sub(lambda match: f"\\u{ord(match.group()):04x}", text)


def format_line(item: Mapping[str, Any]) -> str:
    """Serialize one event in exact schema key order; trim `detail` once if the line exceeds 4000 UTF-16 units."""
    ready: dict[str, Any] = {name: item.get(name) for name in FIELDS}
    if isinstance(ready["detail"], str):
        ready["detail"] = _cut(ready["detail"], DETAIL_LIMIT)
    text = _json_line(ready)
    over = _units(text) - LINE_LIMIT
    if over <= 0 or not isinstance(ready["detail"], str):
        return text
    ready["detail"] = _cut(ready["detail"], max(0, _units(ready["detail"]) - over))
    return _json_line(ready)


def _target_path(store: state.Store, env: Mapping[str, str]) -> Path | None:
    raw = env.get("FRICTION_JOURNAL")
    if raw == "off":
        return None
    if raw:
        return Path(raw).expanduser()
    if events.temporary(store.directory):
        return None
    state_base = (
        Path(env["XDG_STATE_HOME"]).expanduser()
        if env.get("XDG_STATE_HOME")
        else Path.home() / ".local" / "state"
    )
    target = state_base / "friction" / "events.jsonl"
    if env.get("MASTACK_CONFIG"):
        mastack_dir = Path(env["MASTACK_CONFIG"]).expanduser()
    else:
        cfg_base = Path(env["XDG_CONFIG_HOME"]).expanduser() if env.get("XDG_CONFIG_HOME") else Path.home() / ".config"
        mastack_dir = cfg_base / "mastack"
    if target.exists() or target.parent.is_dir() or (mastack_dir / "friction.json").is_file():
        return target
    return None


def _normalize_file(raw: Any, main: str | None) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned:
        return None
    if os.path.isabs(cleaned):
        if not main:
            return None
        try:
            rel = Path(os.path.realpath(cleaned)).relative_to(Path(os.path.realpath(main))).as_posix()
        except ValueError:
            return None
        return None if rel in ("", ".") else rel
    parts: list[str] = []
    for part in cleaned.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
            continue
        parts.append(part)
    return "/".join(parts) or None


def _fingerprint(project: str, package: str, rel_file: str | None, title: str) -> str:
    norm_title = re.sub(r"\d+", "N", " ".join(title.lower().split()))
    payload = "\0".join((project, package, "review-finding", "package-misuse", rel_file or "", norm_title))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _existing_keys(target: Path, run_tag: str) -> set[tuple[str, str, str, str]]:
    found: set[tuple[str, str, str, str]] = set()
    if not target.is_file():
        return found
    marker = f"lanefather review {run_tag} ("
    with open(target, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        if size > TAIL_SCAN_BYTES:
            handle.seek(size - TAIL_SCAN_BYTES)
            handle.readline()
        else:
            handle.seek(0)
        for raw_line in handle:
            if b'"source":"lanefather"' not in raw_line:
                continue
            try:
                decoded: Any = json.loads(raw_line.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if not isinstance(decoded, dict):
                continue
            row = cast(dict[str, Any], decoded)
            if row.get("source") != "lanefather":
                continue
            project = row.get("project")
            package = row.get("package")
            fp = row.get("fingerprint")
            why = row.get("why")
            if (
                isinstance(project, str)
                and isinstance(package, str)
                and isinstance(fp, str)
                and isinstance(why, str)
                and why.startswith(marker)
            ):
                found.add((project, package, fp, run_tag))
    return found


def log_review_findings(
    findings: Sequence[Mapping[str, Any]],
    *,
    label: str,
    tip: str,
    main: str | None,
    reviewer_name: str | None,
    store: state.Store,
    env: Mapping[str, str] | None = None,
) -> int:
    """Append `package-misuse` findings from a finished review to the agent-friction journal.

    Fail-open: catches any exception and returns 0 without printing or affecting the review.
    """
    try:
        active_env = os.environ if env is None else env
        target = _target_path(store, active_env)
        if target is None:
            return 0
        project = os.path.basename(os.path.realpath(main)) if main else journal.project_name(store.project)
        session = next((active_env[name] for name in SESSION_ENV if active_env.get(name)), None)
        ts = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        run_tag = f"{label}@{tip[:12]}"
        reviewer_label = reviewer_name.strip() if isinstance(reviewer_name, str) and reviewer_name.strip() else "-"
        seen = _existing_keys(target, run_tag)
        lines: list[str] = []
        for item in findings:
            if item.get("category") != "package-misuse":
                continue
            raw_package = item.get("package")
            if not isinstance(raw_package, str) or not raw_package.strip():
                continue
            package = raw_package.strip()
            raw_component = item.get("component")
            component = raw_component.strip() if isinstance(raw_component, str) and raw_component.strip() else None
            raw_title = item.get("title")
            title = raw_title.strip() if isinstance(raw_title, str) else ""
            raw_detail = item.get("detail")
            detail_body = raw_detail.strip() if isinstance(raw_detail, str) else ""
            if title and detail_body and title != detail_body:
                detail = f"{title}: {detail_body}"
            else:
                detail = title or detail_body
            raw_sev = item.get("severity")
            sev = raw_sev.strip() if isinstance(raw_sev, str) and raw_sev.strip() else "?"
            rel_file = _normalize_file(item.get("file"), main)
            fp = _fingerprint(project, package, rel_file, title or detail_body)
            dedupe_key = (project, package, fp, run_tag)
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            event: dict[str, Any] = {
                "v": SCHEMA,
                "ts": ts,
                "project": project,
                "package": package,
                "kind": "review-finding",
                "component": component,
                "rule": "package-misuse",
                "detail": _cut(detail, DETAIL_LIMIT),
                "session": session,
                "source": "lanefather",
                "why": f"lanefather review {run_tag} ({sev}, reviewer {reviewer_label})",
                "file": rel_file,
                "fingerprint": fp,
            }
            lines.append(format_line(event) + "\n")
        if not lines:
            return 0
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(target, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, "".join(lines).encode("utf-8"))
        finally:
            os.close(fd)
        return len(lines)
    except Exception:
        return 0
