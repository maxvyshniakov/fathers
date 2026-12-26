"""The root's scripts as commands: common/eventcheck.py and install.py, on every Python CI runs (fathers#120).

These were the shell smoke steps of .github/workflows/common.yml; as tests they run in the `common tests` check
locally too. Run from the repository root: python3 -m unittest discover -s common/tests
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


def run(*argv: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, *argv], cwd=ROOT, capture_output=True, text=True, timeout=60, check=False)


class EventCheckScript(unittest.TestCase):
    def test_a_bad_log_exits_1_in_strict_mode(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "bad.jsonl"
            log.write_text("{}\n")
            done = run("common/eventcheck.py", "--strict", str(log))
        self.assertEqual(1, done.returncode, done.stderr)
        self.assertIn("bad.jsonl:1:", done.stdout + done.stderr)


class InstallDispatch(unittest.TestCase):
    def test_without_a_known_package_it_prints_its_usage_and_exits_2(self) -> None:
        for argv in ((), ("nosuch",)):
            with self.subTest(argv=argv):
                done = run("install.py", *argv)
                self.assertEqual(2, done.returncode)
                self.assertIn("python3 install.py PACKAGE", done.stderr)

    def test_help_exits_0(self) -> None:
        self.assertEqual(0, run("install.py", "--help").returncode)

    def test_a_package_gets_the_arguments(self) -> None:
        done = run("install.py", "godfather", "--help")
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertIn("--bin DIR", done.stdout + done.stderr)  # godfather/install.py's usage, not the root's
        self.assertNotIn("PACKAGE", done.stdout + done.stderr)

    def test_install_dispatcher_bootstraps_hooks_path_and_warns_once_across_execv(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw) / "repo"
            repo.mkdir()
            git = [
                "git", "-C", str(repo),
                "-c", "user.name=Fixture",
                "-c", "user.email=fixture@example.invalid",
            ]
            subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
            (repo / ".githooks").mkdir()
            (repo / ".githooks" / "pre-push").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            shutil.copy2(ROOT / "install.py", repo / "install.py")
            (repo / "common").symlink_to(ROOT / "common")
            (repo / "tokenfather").mkdir()
            (repo / "tokenfather" / "install.py").write_text(
                "import sys\n"
                "from pathlib import Path\n"
                "if '--help' in sys.argv[1:] or '-h' in sys.argv[1:]:\n"
                "    sys.exit(0)\n"
                "sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'common'))\n"
                "from fathers_common.installer import resolve_interpreter\n"
                "resolve_interpreter(\n"
                "    sys.executable, (3, 11), tool='tokenfather', source_dir=Path(__file__).resolve().parent\n"
                ")\n",
                encoding="utf-8",
            )
            env = {key: val for key, val in os.environ.items() if key != "FATHERS_HOOKS_PATH_CHECKED"}

            # 0. --help does not mutate core.hooksPath or warn.
            done = subprocess.run(
                [sys.executable, str(repo / "install.py"), "tokenfather", "--help"],
                cwd=repo, capture_output=True, text=True, env=env, timeout=60, check=False,
            )
            self.assertEqual(0, done.returncode, done.stderr)
            self.assertEqual("", done.stderr)
            unset = subprocess.run(
                [*git, "config", "--local", "--get", "core.hooksPath"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(1, unset.returncode)

            # 1. Unset -> configured to .githooks silently.
            done = subprocess.run(
                [sys.executable, str(repo / "install.py"), "tokenfather"],
                cwd=repo, capture_output=True, text=True, env=env, timeout=60, check=False,
            )
            self.assertEqual(0, done.returncode, done.stderr)
            self.assertEqual("", done.stderr)
            configured = subprocess.run(
                [*git, "config", "--local", "--get", "core.hooksPath"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            self.assertEqual(".githooks", configured)

            # 2. Already .githooks -> silent.
            done = subprocess.run(
                [sys.executable, str(repo / "install.py"), "tokenfather"],
                cwd=repo, capture_output=True, text=True, env=env, timeout=60, check=False,
            )
            self.assertEqual(0, done.returncode, done.stderr)
            self.assertEqual("", done.stderr)

            # 3. Custom value -> warns once (not twice across os.execv) and preserves custom value.
            subprocess.run([*git, "config", "--local", "core.hooksPath", "/custom/hooks"], check=True)
            done = subprocess.run(
                [sys.executable, str(repo / "install.py"), "tokenfather"],
                cwd=repo, capture_output=True, text=True, env=env, timeout=60, check=False,
            )
            self.assertEqual(0, done.returncode, done.stderr)
            self.assertEqual(
                "install: warning: git core.hooksPath is '/custom/hooks', not '.githooks'\n",
                done.stderr,
            )
            still_custom = subprocess.run(
                [*git, "config", "--local", "--get", "core.hooksPath"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            self.assertEqual("/custom/hooks", still_custom)

            # 4. --help and pre-set FATHERS_HOOKS_PATH_CHECKED stay silent even with custom core.hooksPath.
            done = subprocess.run(
                [sys.executable, str(repo / "install.py"), "tokenfather", "--help"],
                cwd=repo, capture_output=True, text=True, env=env, timeout=60, check=False,
            )
            self.assertEqual(0, done.returncode, done.stderr)
            self.assertEqual("", done.stderr)
            checked_env = {**env, "FATHERS_HOOKS_PATH_CHECKED": str(repo.resolve())}
            done = subprocess.run(
                [sys.executable, str(repo / "install.py"), "tokenfather"],
                cwd=repo, capture_output=True, text=True, env=checked_env, timeout=60, check=False,
            )
            self.assertEqual(0, done.returncode, done.stderr)
            self.assertEqual("", done.stderr)


if __name__ == "__main__":
    unittest.main()
