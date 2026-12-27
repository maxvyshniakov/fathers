"""Project state directory: locks, promote records, logs, and verify-history."""
from __future__ import annotations

from collections.abc import Generator
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any

from fathers_common.atomic import atomic_write as _atomic_write

from . import config
from .errors import LaneError

SCHEMA = 1
_LOCKED = threading.local()


@contextlib.contextmanager
def quiet_stdout() -> Generator[None, None, None]:
    """Redirect Python and subprocess stdout to stderr so a `--json` command emits only its JSON object on stdout."""
    sys.stdout.flush()
    saved_fd: int | None = None
    try:
        saved_fd = os.dup(1)
        os.dup2(2, 1)
    except OSError:
        if saved_fd is not None:
            os.close(saved_fd)
            saved_fd = None
    try:
        with contextlib.redirect_stdout(sys.stderr):
            yield
    finally:
        with contextlib.suppress(OSError, ValueError):
            sys.stdout.flush()
        if sys.__stdout__ is not None:
            with contextlib.suppress(OSError, ValueError):
                sys.__stdout__.flush()
        if saved_fd is not None:
            os.dup2(saved_fd, 1)
            os.close(saved_fd)


class Store:
    """A project's state directory for promote runs, logs, verify history, and locks."""

    def __init__(self, project: config.Config, directory: Path | None = None):
        self.project = project
        self.directory = directory or Path(os.path.expanduser(project.env("STATE") or project.state_dir))

    @property
    def prog(self) -> str:
        return self.project.command

    @property
    def promote_dir(self) -> Path:
        return self.directory / "promote"

    def promote_run_path(self, sha: str) -> Path:
        return self.promote_dir / f"promote-{sha}.json"

    @property
    def verify_history_path(self) -> Path:
        return self.directory / "verify-history.jsonl"

    @property
    def reports_dir(self) -> Path:
        return self.directory / "reports"

    @property
    def release_worktrees_dir(self) -> Path:
        return self.directory / "worktrees"

    def release_worktree_path(self, sha: str) -> Path:
        if not sha or not re.fullmatch(r"[0-9a-fA-F]{7,64}", sha):
            raise LaneError(f"release worktree sha {sha!r} must be a hex commit OID")
        return self.release_worktrees_dir / f"release-{sha[:10]}"

    def logs_dir(self) -> Path:
        path = self.directory / "logs"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def log_path(self, label: str) -> Path:
        return self.logs_dir() / f"{label}-{time.strftime('%Y%m%dT%H%M%S')}.log"

    @contextlib.contextmanager
    def locked(self, name: str, waiting: str | None = None) -> Generator[None]:
        self.directory.mkdir(parents=True, exist_ok=True)
        lock_path = (self.directory / f".{name}.lock").resolve()
        held: set[Path] | None = getattr(_LOCKED, "paths", None)
        if held is None:
            held = set()
            _LOCKED.paths = held
        if lock_path in held:
            yield
            return
        with open(lock_path, "a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if waiting:
                    print(waiting, flush=True)
                fcntl.flock(handle, fcntl.LOCK_EX)
            held.add(lock_path)
            try:
                yield
            finally:
                held.discard(lock_path)


def read_json(path: Path) -> dict[str, Any] | None:
    """The JSON object in the file; None for a missing or unreadable file, or one that holds no object."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None  # pyright: ignore[reportUnknownVariableType]


def atomic_write(path: Path, text: str, mode: int | None = None) -> None:
    _atomic_write(path, text, mode=mode)


def write_json(path: Path, data: Any) -> None:
    atomic_write(path, json.dumps(data, indent=2) + "\n")
