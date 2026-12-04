#!/usr/bin/env python3
"""Delegate this package's Ruff + Pyright lint gate to the shared engine in tools/package_check.py."""
from __future__ import annotations

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

import package_check

if __name__ == "__main__":
    sys.exit(package_check.main(Path(__file__).resolve().parents[1]))
