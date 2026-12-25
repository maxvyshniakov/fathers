"""Shared test helpers for lanefather's unit and CLI tests."""
from __future__ import annotations

import atexit
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
from typing import Any
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

MACHINE = pathlib.Path(tempfile.mkdtemp(prefix="lanefather-machine-"))
atexit.register(shutil.rmtree, MACHINE, True)
MACHINE_FILES = {
    "LANEFATHER_EVENTS": "events.jsonl",
    "LANEFATHER_REGISTRY": "projects.json",
    "LANEFATHER_SETTINGS": "settings.json",
}
for _name, _file in MACHINE_FILES.items():
    os.environ[_name] = str(MACHINE / _file)


def path_without_slotfather(tmp: pathlib.Path, path: str) -> str:
    """`path` without the folders that hold a `slotfather`, and with this Python in front.

    Python comes as a link in a folder of its own, not as the folder it is installed in: `~/.local/bin` holds both
    `python3` and the live `slotfather`, and a test that found that one would queue for the machine's slots.
    """
    python_only = tmp / "python-only-bin"
    python_only.mkdir(exist_ok=True)
    for name in {"python3", pathlib.Path(sys.executable).name}:
        link = python_only / name
        if not link.is_symlink():
            link.symlink_to(sys.executable)
    kept = [d for d in path.split(os.pathsep) if d and not (pathlib.Path(d) / "slotfather").is_file()]
    return os.pathsep.join([str(python_only), *kept])


class InProcessTimeout(TimeoutError):
    """Raised when an in-process CLI invocation exceeds its timeout."""


def run_in_process_streams(
    argv: list[str],
    cwd: Any,
    env: dict[str, str],
    timeout: float = 120,
) -> tuple[int, str, str]:
    """Run `lanefather.cli.main(argv)` in-process with isolated cwd/env/stdio, returning `(code, stdout, stderr)`."""
    from lanefather import cli

    saved_env, saved_cwd, saved_path = dict(os.environ), os.getcwd(), list(sys.path)

    def expired(_signum: int, _frame: Any) -> None:
        raise InProcessTimeout(f"lanefather {' '.join(argv)} ran longer than {timeout:g} s")

    with tempfile.TemporaryFile() as out_file, tempfile.TemporaryFile() as err_file:
        previous_alarm = signal.signal(signal.SIGALRM, expired)
        signal.setitimer(signal.ITIMER_REAL, timeout)
        saved_fds = [os.dup(1), os.dup(2)]
        sys.stdout.flush()
        sys.stderr.flush()
        code = 1
        try:
            os.environ.clear()
            os.environ.update(env)
            os.chdir(cwd)
            os.dup2(out_file.fileno(), 1)
            os.dup2(err_file.fileno(), 2)
            try:
                code = cli.main(argv)
            except SystemExit as error:
                if isinstance(error.code, str):
                    print(error.code, file=sys.stderr)
                code = error.code if isinstance(error.code, int) else 0 if error.code is None else 1
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous_alarm)
            sys.stdout.flush()
            sys.stderr.flush()
            os.dup2(saved_fds[0], 1)
            os.dup2(saved_fds[1], 2)
            os.close(saved_fds[0])
            os.close(saved_fds[1])
            os.chdir(saved_cwd)
            os.environ.clear()
            os.environ.update(saved_env)
            sys.path[:] = saved_path
        out_file.seek(0)
        err_file.seek(0)
        return code, out_file.read().decode("utf-8", "replace"), err_file.read().decode("utf-8", "replace")


def run_in_process(argv: list[str], cwd: Any, env: dict[str, str], timeout: float = 120) -> tuple[int, str]:
    code, stdout, stderr = run_in_process_streams(argv, cwd, env, timeout)
    return code, stdout + stderr


class ScratchCase(unittest.TestCase):
    """Lightweight scratch directory and isolated CLI environment."""

    process_cli = False

    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="lane-scratch-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.state = self.tmp / "state" / "lanes"
        self.events = self.tmp / "machine" / "events.jsonl"
        self.env: dict[str, str] = {
            k: v for k, v in os.environ.items()
            if not k.startswith(("STRAYLIGHT_", "LANEFATHER_", "SLOTFATHER_", "GIT_", "FIXTURE_",
                                 "ANTIGRAVITY_", "AGY_", "T3_", "T3CODE_", "CLAUDE_", "CODEX_", "SPAWNFATHER_"))
            and k not in ("PYTHONPATH",)
        }
        self.env.update({name: str(self.tmp / "machine" / file) for name, file in MACHINE_FILES.items()})
        self.env.update(
            PYTHONPATH=str(ROOT),
            GIT_CEILING_DIRECTORIES=str(self.tmp.parent),
            LANEFATHER_STATE=str(self.state),
        )

    def write(self, base: Any, name: str, text: str) -> pathlib.Path:
        path = pathlib.Path(base) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def lane(
        self,
        *args: str,
        cwd: Any = None,
        ok: bool | None = True,
        timeout: float = 120,
        process: bool | None = None,
    ) -> str:
        if process is None:
            process = self.process_cli or bool(os.environ.get("LANEFATHER_TEST_PROCESS"))
        if process:
            proc = subprocess.run(
                [sys.executable, "-m", "lanefather", *args],
                cwd=cwd or self.tmp,
                env=self.env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            code, output = proc.returncode, proc.stdout + proc.stderr
        else:
            code, output = run_in_process(list(args), cwd or self.tmp, self.env, timeout)
        if ok is not None:
            self.assertEqual(code == 0, ok, f"lane {' '.join(args)} exit {code}:\n{output}")
        return output
