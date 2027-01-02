"""Versioned capabilities and installed payload identity."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
from typing import Any, cast

from . import __version__, config, events
from .errors import LaneError

MANIFEST = "INSTALL.json"
CAPABILITIES = (
    "canonical-reference-transaction",
    "promote.step-leases",
    "slots.priority",
    "dashboard.events",
    "dashboard.status",
    "dashboard.settings",
    "verified-tree.stamp",
    "verified-tree.full",
    "review-tree.stamp",
    "review.dispositions",
    "review-ui-tree.stamp",
    "verify.history",
    "checks.fast",
    "checks.full-run",
    "checks.no-rerun",
    "checks.per-push",
    "checks.steps.not-with",
    "checks.steps.report",
    "tickets.outcomes",
)
DASHBOARD = 1


def shipping_files(root: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    for directory in ("lanefather", "hooks", "fathers_common"):
        base = root / directory
        if not base.exists():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
                continue
            if path.parent == root / "lanefather" and path.name in ("COMMIT", MANIFEST):
                continue
            files[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


def payload_digest(files: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def installed_identity(root: Path) -> dict[str, Any]:
    package = root / "lanefather"
    manifest_path = package / MANIFEST
    if not manifest_path.exists() and not (package / "COMMIT").exists():
        return {"installed": False, "verified": False, "commit": None, "sha256": None}
    try:
        data: Any = json.loads(manifest_path.read_text())
        if not isinstance(data, dict):
            raise ValueError("manifest must be an object")
        manifest = cast(dict[str, Any], data)
        if type(manifest.get("v")) is not int or manifest["v"] != 1:
            raise ValueError("unknown manifest version")
        commit = manifest.get("commit")
        if not isinstance(commit, str) or not re.fullmatch("[0-9a-f]{40}", commit):
            raise ValueError("invalid source commit")
        if (package / "COMMIT").read_text().strip() != commit:
            raise ValueError("source commit differs")
        actual = shipping_files(root)
        if manifest.get("files") != actual or manifest.get("sha256") != payload_digest(actual):
            raise ValueError("file digest differs")
        return {"installed": True, "verified": True, "commit": commit, "sha256": payload_digest(actual)}
    except (OSError, ValueError) as error:
        raise LaneError(f"installed payload cannot be verified: {error}; reinstall committed source") from None


def dashboard() -> dict[str, Any]:
    from . import settings, status
    return {
        "v": DASHBOARD,
        "tag": events.TAG,
        "events": {"path": str(events.path().absolute()), "versions": [events.SCHEMA]},
        "snapshot": {"argv": ["status", "--json"], "versions": [status.VERSION], "poll": status.POLL},
        "settings": {"versions": [settings.VERSION]},
    }


def policy_summary(project: config.Config | None = None) -> dict[str, Any]:
    cfg = project or config.DEFAULT
    return {
        "promoted": list(cfg.promoted),
        "review_required": cfg.review_required,
        "review_dispositions": cfg.review_dispositions,
        "review_ticket_repos": list(cfg.review_ticket_repos),
        "review_ui_paths": list(cfg.review_ui_paths),
        "min_slots": dict(cfg.min_slots),
        "pre_push_slots": cfg.pre_push_slots,
    }


def capabilities(args: argparse.Namespace, project: config.Config | None = None) -> int:
    report = {
        "v": 1,
        "tool": "lanefather",
        "version": __version__,
        "state_schema": 1,
        "slotfather_query_versions": [1, 2],
        "capabilities": CAPABILITIES,
        "dashboard": dashboard(),
        "policy": policy_summary(project),
        "source": installed_identity(Path(__file__).resolve().parent.parent),
    }
    print(json.dumps(report, sort_keys=True) if args.json else json.dumps(report, indent=2, sort_keys=True))
    return 0
