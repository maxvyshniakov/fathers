"""Shared NUL-delimited `git worktree list --porcelain -z` parser (fathers#283).

Used by both Spawnfather and Lanefather so lock/prunable reasons containing blank lines (`\\n\\n`) and paths
containing spaces, quotes, UTF-8 or newlines parse identically across tools.
"""
from __future__ import annotations

from dataclasses import dataclass

PORCELAIN_Z_ARGS: tuple[str, ...] = ("-c", "core.quotePath=false", "worktree", "list", "--porcelain", "-z")


@dataclass(frozen=True, slots=True)
class PorcelainWorktree:
    """One stanza from `git -c core.quotePath=false worktree list --porcelain -z`."""

    listed: str
    head: str = ""
    branch: str | None = None
    bare: bool = False
    detached: bool = False
    locked: str | None = None
    prunable: str | None = None


def parse_worktree_porcelain_z(text: str) -> list[PorcelainWorktree]:
    """Parse stdout of `git -c core.quotePath=false worktree list --porcelain -z`.

    Splits strictly on NUL (`\\0`) without stripping `text` or individual records, preserving embedded newlines in
    paths and in `locked`/`prunable` reasons. `locked` and `prunable` are `None` when absent, `""` when present
    without a reason, or the exact reason string.
    """
    found: list[PorcelainWorktree] = []
    listed: str | None = None
    head = ""
    branch: str | None = None
    bare = False
    detached = False
    locked: str | None = None
    prunable: str | None = None

    def flush() -> None:
        nonlocal listed, head, branch, bare, detached, locked, prunable
        if listed is not None:
            found.append(
                PorcelainWorktree(
                    listed=listed,
                    head=head,
                    branch=branch,
                    bare=bare,
                    detached=detached,
                    locked=locked,
                    prunable=prunable,
                )
            )
        listed = None
        head = ""
        branch = None
        bare = False
        detached = False
        locked = None
        prunable = None

    for record in text.split("\0"):
        if record == "":
            flush()
        elif record.startswith("worktree "):
            if listed is not None:
                flush()
            listed = record[len("worktree "):]
        elif record.startswith("HEAD "):
            head = record[len("HEAD "):]
        elif record.startswith("branch "):
            branch = record[len("branch "):].removeprefix("refs/heads/")
        elif record == "bare":
            bare = True
        elif record == "detached":
            detached = True
        elif record == "locked":
            locked = ""
        elif record.startswith("locked "):
            locked = record[len("locked "):]
        elif record == "prunable":
            prunable = ""
        elif record.startswith("prunable "):
            prunable = record[len("prunable "):]

    flush()
    return found
