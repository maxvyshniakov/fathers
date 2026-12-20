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

    def test_promote_custom_verify_script_stamps_tree_and_missing_script_is_clean_error(self) -> None:
        _git(self.repo, "checkout", "dev")
        ok_script = self.repo / "ok.sh"
        ok_script.write_text("#!/bin/sh\necho 'all checks green'\nexit 0\n", encoding="utf-8")
        ok_script.chmod(0o755)
        cfg_text = 'project = "custom"\n[checks]\nverify = "ok.sh"\n'
        sha = self._commit({".lanefather.toml": cfg_text, "ok.sh": ok_script.read_text()}, "custom verify")
        # Ensure executable bit is recorded in Git too.
        _git(self.repo, "update-index", "--chmod=+x", "ok.sh")
        _git(self.repo, "commit", "--amend", "--no-edit")
        sha = _git(self.repo, "rev-parse", "HEAD")

        res = self.run_cli("promote", sha, "--no-push", "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        checked = self.run_cli("stamp", "check", sha, "--json")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertTrue(json.loads(checked.stdout)["verified"])

        # Missing custom verify script produces a clean LaneError, never an internal error.
        bad_sha = self._commit({".lanefather.toml": 'project = "custom"\n[checks]\nverify = "missing.sh"\n'}, "missing")
        bad = self.run_cli("promote", bad_sha, "--no-push")
        self.assertNotEqual(bad.returncode, 0)
        self.assertNotIn("internal error", bad.stderr)

    def test_promote_refuses_diverged_local_dev_before_push_and_fails_on_dirty_checked_out_dev(self) -> None:
        # 1. Non-checked-out local `dev` diverges from the promoted commit on a feature branch.
        _git(self.repo, "checkout", "dev")
        _ = self._commit({"unpushed.txt": "local-only\n"}, "unpushed on dev")
        _git(self.repo, "checkout", "-b", "feat", "origin/dev")
        cfg_text = (
            'project = "demo"\n'
            '[[checks.steps]]\n'
            'name = "ok"\n'
            'command = ["python3", "-c", "print(1)"]\n'
        )
        feat_sha = self._commit({".lanefather.toml": cfg_text, "feat.py": "1\n"}, "feat commit")
        origin_dev_before = _git(self.bare, "rev-parse", "refs/heads/dev")

        refused = self.run_cli("promote", feat_sha)
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(_git(self.bare, "rev-parse", "refs/heads/dev"), origin_dev_before)

        # 2. Dirty checked-out local `dev` fails local FF and exits non-zero.
        _git(self.repo, "checkout", "dev")
        _git(self.repo, "reset", "--hard", "origin/dev")
        # Create a worktree on a new commit so `dev` stays checked out in self.repo and dirty.
        wt = self.tmp / "wt-feat"
        _git(self.repo, "worktree", "add", "-b", "feat2", str(wt), "origin/dev")
        (wt / ".lanefather.toml").write_text(cfg_text, encoding="utf-8")
        (wt / "README.md").write_text("conflicting change\n", encoding="utf-8")
        _git(wt, "add", ".lanefather.toml", "README.md")
        _git(wt, "commit", "-m", "feat2")
        feat2_sha = _git(wt, "rev-parse", "HEAD")
        # Dirty README.md in self.repo where `dev` is checked out.
        (self.repo / "README.md").write_text("uncommitted dirty edit\n", encoding="utf-8")

        dirty_res = self.run_cli("promote", feat2_sha, cwd=wt)
        self.assertNotEqual(dirty_res.returncode, 0, "failed local FF must not exit 0")

    def test_promote_install_step_does_not_remove_existing_gate_worktree(self) -> None:
        _git(self.repo, "checkout", "dev")
        cfg_text = (
            'project = "demo"\n'
            '[[checks.steps]]\n'
            'name = "ok"\n'
            'command = ["python3", "-c", "print(1)"]\n'
            '[[promote.install]]\n'
            'name = "noop"\n'
            'argv = ["python3", "-c", "print(1)"]\n'
        )
        sha = self._commit({".lanefather.toml": cfg_text, "app.py": "1\n"}, "install test")
        # Pre-stamp so batch gate is skipped and create a sentinel in <state>/worktrees/gate.
        self.assertEqual(self.run_cli("stamp", "record", sha).returncode, 0)
        gate_dir = self.state / "worktrees" / "gate"
        gate_dir.mkdir(parents=True, exist_ok=True)
        sentinel = gate_dir / "active-gate.sentinel"
        sentinel.write_text("in use\n", encoding="utf-8")

        res = self.run_cli("promote", sha, "--install")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertTrue(sentinel.exists(), "_run_config_step must not wipe <state>/worktrees/gate")


if __name__ == "__main__":
    unittest.main()
