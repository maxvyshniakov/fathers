"""Unit and CLI tests for `lanefather promote`, `lanefather sync`, and `lanefather shipped`."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

PACKAGE = Path(__file__).resolve().parent.parent


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_repo_with_remote(root: Path) -> tuple[Path, Path]:
    bare = root / "origin.git"
    bare.mkdir(parents=True)
    _git(bare, "init", "--bare", "-b", "main")

    repo = root / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "remote", "add", "origin", str(bare))

    (repo / "README.md").write_text("# test\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial")
    _git(repo, "branch", "dev")
    _git(repo, "push", "-u", "origin", "main", "dev")
    return repo, bare


class PromoteAndSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lanefather-promote-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo, self.bare = _init_repo_with_remote(self.tmp)
        self.state = self.tmp / "state"
        self.env = {
            k: v for k, v in os.environ.items()
            if not k.startswith(("LANEFATHER_", "STRAYLIGHT_", "SLOTFATHER_", "LANDING_"))
        }
        self.env["PYTHONPATH"] = str(PACKAGE)
        self.env["LANEFATHER_STATE"] = str(self.state)
        self.env["LANEFATHER_EVENTS"] = str(self.tmp / "events.jsonl")
        self.env["LANEFATHER_REGISTRY"] = str(self.tmp / "projects.json")
        self.env["LANEFATHER_SETTINGS"] = str(self.tmp / "settings.json")
        self.env["HOME"] = str(self.tmp)

    def run_cli(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "lanefather", *args],
            cwd=cwd or self.repo,
            env=self.env,
            capture_output=True,
            text=True,
        )

    def _commit(self, files: dict[str, str], msg: str) -> str:
        for rel, content in files.items():
            target = self.repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            _git(self.repo, "add", rel)
        _git(self.repo, "commit", "-m", msg)
        return _git(self.repo, "rev-parse", "HEAD")

    def test_promote_runs_batch_gate_and_moves_dev_then_ship_moves_main(self) -> None:
        _git(self.repo, "checkout", "dev")
        (self.repo / ".lanefather.toml").write_text(
            'project = "demo"\n'
            '[[checks.steps]]\n'
            'name = "ok"\n'
            'command = ["python3", "-c", "print(1)"]\n',
            encoding="utf-8",
        )
        sha = self._commit({"app.py": "print('hello')\n", ".lanefather.toml": (self.repo / ".lanefather.toml").read_text()}, "feat")

        res = self.run_cli("promote", sha, "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["sha"], sha)
        self.assertEqual(data["branches"], ["dev"])
        self.assertTrue(data["pushed"])
        self.assertEqual(_git(self.bare, "rev-parse", "refs/heads/dev"), sha)
        self.assertNotEqual(_git(self.bare, "rev-parse", "refs/heads/main"), sha)

        # Now ship: tree is already stamped so batch gate is skipped, and both dev + main advance.
        ship = self.run_cli("promote", sha, "--ship", "--json")
        self.assertEqual(ship.returncode, 0, ship.stdout + ship.stderr)
        ship_data = json.loads(ship.stdout)
        self.assertEqual(ship_data["branches"], ["dev", "main"])
        self.assertEqual(_git(self.bare, "rev-parse", "refs/heads/main"), sha)
        self.assertEqual(_git(self.repo, "rev-parse", "refs/heads/main"), sha)

    def test_promote_enforces_review_stamp_when_required_and_allows_skip_review(self) -> None:
        _git(self.repo, "checkout", "dev")
        cfg_text = (
            'project = "demo"\n'
            '[review]\n'
            'required = true\n'
            '[[checks.steps]]\n'
            'name = "ok"\n'
            'command = ["python3", "-c", "print(1)"]\n'
        )
        sha = self._commit({".lanefather.toml": cfg_text, "app.py": "x = 1\n"}, "feat")

        # Without review stamp, promote refuses.
        refused = self.run_cli("promote", sha)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("no review stamp", refused.stderr)
        self.assertNotEqual(_git(self.bare, "rev-parse", "refs/heads/dev"), sha)

        # With --skip-review, promote succeeds and logs the override.
        skipped = self.run_cli("promote", sha, "--skip-review", "trivial formatting")
        self.assertEqual(skipped.returncode, 0, skipped.stdout + skipped.stderr)
        self.assertEqual(_git(self.bare, "rev-parse", "refs/heads/dev"), sha)

        # With an actual review stamp, promote succeeds without --skip-review.
        sha2 = self._commit({"app.py": "x = 2\n"}, "feat 2")
        self.assertEqual(self.run_cli("stamp", "review", sha2).returncode, 0)
        ok = self.run_cli("promote", sha2)
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertEqual(_git(self.bare, "rev-parse", "refs/heads/dev"), sha2)

    def test_promote_runs_install_and_deploy_steps(self) -> None:
        _git(self.repo, "checkout", "dev")
        marker = self.tmp / "steps.log"
        cfg_text = (
            'project = "demo"\n'
            '[[checks.steps]]\n'
            'name = "ok"\n'
            'command = ["python3", "-c", "print(1)"]\n'
            '[[promote.install]]\n'
            'name = "local-install"\n'
            f'argv = ["python3", "-c", "import pathlib; pathlib.Path({str(marker)!r}).write_text(\'install:{{sha}}\')"]\n'
            '[[promote.deploy]]\n'
            'name = "remote-deploy"\n'
            f'argv = ["python3", "-c", "import pathlib; p = pathlib.Path({str(marker)!r}); p.write_text(p.read_text() + \'|deploy:{{host}}:{{short}}\')"]\n'
        )
        sha = self._commit({".lanefather.toml": cfg_text, "app.py": "x = 1\n"}, "installable")
        res = self.run_cli("promote", sha, "--install", "--deploy", "box.local", "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["steps_run"], ["local-install", "remote-deploy"])
        self.assertEqual(marker.read_text(encoding="utf-8"), f"install:{sha}|deploy:box.local:{sha[:10]}")

    def test_sync_fast_forwards_and_drop_local_saves_backup(self) -> None:
        _git(self.repo, "checkout", "dev")
        local_ahead = self._commit({"local.txt": "ahead\n"}, "local only")

        # Remote advances independently from another clone.
        other = self.tmp / "other"
        _git(self.tmp, "clone", str(self.bare), str(other))
        _git(other, "config", "user.name", "Other")
        _git(other, "config", "user.email", "other@example.com")
        _git(other, "checkout", "dev")
        (other / "remote.txt").write_text("from remote\n", encoding="utf-8")
        _git(other, "add", "remote.txt")
        _git(other, "commit", "-m", "remote commit")
        remote_sha = _git(other, "rev-parse", "HEAD")
        _git(other, "push", "origin", "dev")

        # Without --drop-local, sync refuses because local dev is ahead.
        refused = self.run_cli("sync")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("--drop-local", refused.stderr)

        # With --drop-local, sync saves backup/dev-... and resets dev to origin/dev.
        ok = self.run_cli("sync", "--drop-local")
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertEqual(_git(self.repo, "rev-parse", "refs/heads/dev"), remote_sha)
        backups = _git(self.repo, "branch", "--list", "backup/dev-*")
        self.assertTrue(backups, "expected a backup/dev-* branch")
        backup_branch = backups.strip().lstrip("* ")
        self.assertEqual(_git(self.repo, "rev-parse", backup_branch), local_ahead)


if __name__ == "__main__":
    unittest.main()
