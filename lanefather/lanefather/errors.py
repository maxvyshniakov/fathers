"""The one error a command refuses with: its message names the rule and what to do."""
from __future__ import annotations


class LaneError(Exception):
    code = 1


class LaneRefused(LaneError):
    """A refusal by the current state that no override lifts (exit 3): Spawnfather, which removes a lane's things,
    is missing or too old (fathers#171)."""
    code = 3


class LaneUsageError(LaneError):
    """A CLI usage error detected after argument parsing (exit 2, formatted with the command's usage and help)."""
    code = 2


class LaneNotFound(LaneError):
    """The named lane or resource does not exist (exit 6, docs/cli.md)."""
    code = 6


class LandingLockHeld(LaneError):
    """The repository's landing lock is currently held by another process."""
    code = 1
