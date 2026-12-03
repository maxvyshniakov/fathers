#!/usr/bin/env python3
"""Install one tool from this checkout: python3 install.py PACKAGE [ARGS...]

PACKAGE is slotfather, lanefather, spawnfather or godfather. The package's own installer, PACKAGE/install.py, does
the work on the interpreter running this script; ARGS go to it unchanged (`python3 install.py slotfather --help`).
Each installer copies only its own package into an immutable release and swaps its command in one rename, so the
tools install and upgrade independently: a CI runner can install Slotfather alone.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "common"))

from fathers_common.installer import HOOKS_PATH_CHECKED_ENV, ensure_hooks_path, git_toplevel  # noqa: E402

PACKAGES = ("slotfather", "lanefather", "spawnfather", "godfather", "tokenfather")
ALIASES = {"junkfather": "spawnfather"}


def main(argv: list[str]) -> int:
    target = ALIASES.get(argv[0], argv[0]) if argv else ""
    if not argv or target not in PACKAGES:
        print((__doc__ or "").strip(), file=sys.stderr)
        return 0 if argv[:1] in (["-h"], ["--help"]) else 2
    if argv[0] in ALIASES:
        print(f"install: {argv[0]} is deprecated; installing {target}", file=sys.stderr)
    if not any(arg in ("-h", "--help") for arg in argv[1:]):
        top = git_toplevel(ROOT)
        if top is not None and os.environ.get(HOOKS_PATH_CHECKED_ENV) != str(top):
            ensure_hooks_path(top, tool="install")
            os.environ[HOOKS_PATH_CHECKED_ENV] = str(top)
    installer = ROOT / target / "install.py"
    os.execv(sys.executable, [sys.executable, str(installer), *argv[1:]])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
