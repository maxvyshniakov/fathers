"""Package entry point, also usable by launchd without PYTHONPATH."""
from pathlib import Path
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from slotfather.cli import main

if __name__ == "__main__":
    sys.exit(main())
