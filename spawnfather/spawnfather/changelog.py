"""The installed release's CHANGELOG.md as entries, for `spawnfather changelog --json` (Godfather's what's new;
godfather/docs/contracts/changelog.md), backed by `fathers_common.changelog` (fathers#119, fathers#117)."""
from __future__ import annotations

from typing import Any

from fathers_common.changelog import (
    entries,
    valid_version,
    version_key,
)
from fathers_common.changelog import (
    report as _report,
)

from . import __version__
from .release import changelog_path, installed_commit

__all__ = ["contract", "entries", "text", "valid_version", "version_key"]


def contract(since: str | None = None, path: str | None = None,
             commit: str | None = None) -> dict[str, Any]:
    """Godfather's changelog contract reply for Spawnfather."""
    chosen = changelog_path() if path is None else path
    built = installed_commit() if commit is None and path is None else commit
    return _report("spawnfather", __version__, chosen, since=since, commit=built)


def text(found: list[dict[str, Any]]) -> str:
    """Changelog entries for people: a heading per release (Unreleased first), then `  Section: text` lines."""
    lines: list[str] = []
    heading: str | None = None
    for item in found:
        release = "Unreleased" if item.get("unreleased") else f"{item['version']} - {item['date']}"
        if release != heading:
            lines += [""] * bool(lines) + [release]
            heading = release
        lines.append(f"  {item['section']}: {item['text']}")
    return "\n".join(lines)
