"""Tests for `lanefather gc` thin delegation to `spawnfather gc`."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

PACKAGE = Path(__file__).resolve().parent.parent


class GCTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lanefather-gc-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.bin_dir = self.tmp / "bin"
        self.bin_dir.mkdir()
        self.env = {
            k: v for k, v in os.environ.items()
            if not k.startswith(("LANEFATHER_", "STRAYLIGHT_"))
        }
        self.env["PYTHONPATH"] = str(PACKAGE)
        self.env["HOME"] = str(self.tmp)
        self.env["LANEFATHER_REGISTRY"] = str(self.tmp / "projects.json")
        self.env["LANEFATHER_EVENTS"] = str(self.tmp / "events.jsonl")

    def run_cli(self, *args: str, path_env: str) -> subprocess.CompletedProcess[str]:
        env = dict(self.env, PATH=path_env)
        return subprocess.run(
            [sys.executable, "-m", "lanefather", *args],
            cwd=self.tmp,
            env=env,
            capture_output=True,
            text=True,
        )

    def test_gc_delegates_to_spawnfather_gc(self) -> None:
        stub = self.bin_dir / "spawnfather"
        stub.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            "if '--json' in args:\n"
            "    print(json.dumps({'v': 1, 'delegated_args': args}))\n"
            "else:\n"
            "    print('spawnfather:' + ' '.join(args))\n",
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)

        res = self.run_cli("gc", "--dry-run", "--json", path_env=f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["delegated_args"], ["gc", "--dry-run", "--json"])

        text_res = self.run_cli("gc", "--dry-run", path_env=f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        self.assertEqual(text_res.returncode, 0, text_res.stderr)
        self.assertIn("spawnfather:gc --dry-run", text_res.stdout)

    def test_gc_refuses_cleanly_when_spawnfather_is_missing(self) -> None:
        empty_bin = self.tmp / "empty-bin"
        empty_bin.mkdir()
        res = self.run_cli("gc", "--json", path_env=str(empty_bin))
        self.assertEqual(res.returncode, 3)
        data = json.loads(res.stdout)
        self.assertEqual(data["v"], 1)
        self.assertFalse(data["delegated"])
        self.assertIn("spawnfather", data["error"])


if __name__ == "__main__":
    unittest.main()
