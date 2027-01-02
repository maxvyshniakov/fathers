"""Unit and CLI tests for `lanefather promote`, `lanefather sync`, and `lanefather shipped`."""
from __future__ import annotations

from collections.abc import Callable
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any
import unittest

from support import path_without_slotfather

from lanefather import config, fullrun, stamp, state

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
        self.env["PATH"] = path_without_slotfather(self.tmp, self.env.get("PATH", ""))
        self.env["PYTHONPATH"] = str(PACKAGE)
        self.env["LANEFATHER_STATE"] = str(self.state)
        self.env["LANEFATHER_EVENTS"] = str(self.tmp / "events.jsonl")
        self.env["LANEFATHER_REGISTRY"] = str(self.tmp / "projects.json")
        self.env["LANEFATHER_SETTINGS"] = str(self.tmp / "settings.json")
        self.env["HOME"] = str(self.tmp)
        # The machine's one full run: held, each run that a promote leaves behind waits until a test wants it.
        machine = self.tmp / ".local" / "state" / "lanefather" / "full-run.lock"
        machine.parent.mkdir(parents=True)
        self.full_runs = self.enterContext(open(machine, "a"))
        fcntl.flock(self.full_runs, fcntl.LOCK_EX)

    def _stop_full_run(self, pid: int) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pid, signal.SIGKILL)

    def run_cli(self, *args: str, cwd: Path | None = None, timeout: float = 60) -> subprocess.CompletedProcess[str]:
        done = subprocess.run(
            [sys.executable, "-m", "lanefather", *args],
            cwd=cwd or self.repo,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        for pid in re.findall(r"in the background \(pid (\d+),", done.stdout + done.stderr):
            self.addCleanup(self._stop_full_run, int(pid))
        return done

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

    def test_promote_names_the_flake_a_verify_rerun_left_on_its_tree(self) -> None:
        _git(self.repo, "checkout", "dev")
        vitest = PACKAGE / "tests" / "fixtures" / "failing-runs" / "vitest.txt"
        marker = self.tmp / "ran-once"
        script = (
            "import pathlib, sys\n"
            f"marker = pathlib.Path({str(marker)!r})\n"
            "if not marker.exists():\n"
            "    marker.touch()\n"
            f"    sys.stdout.buffer.write(pathlib.Path({str(vitest)!r}).read_bytes())\n"
            "    sys.exit(1)\n"
        )
        cfg = 'project = "demo"\n[[checks.steps]]\nname = "unit"\ncommand = ["python3", "unit.py"]\n'
        sha = self._commit({".lanefather.toml": cfg, "unit.py": script}, "feat")

        red = self.run_cli("verify")
        self.assertEqual(red.returncode, 1, red.stdout + red.stderr)
        self.assertNotIn("flake", red.stdout)
        report = json.loads(Path(red.stdout.split("Verification report: ")[1].splitlines()[0]).read_text())
        self.assertIn("src/a.test.ts > outer > each 1", report["checks"][0]["failed_tests"])

        line = "lane: flake: unit failed, then passed on the same tree"
        green = self.run_cli("verify")
        self.assertEqual(green.returncode, 0, green.stdout + green.stderr)
        self.assertIn(line, green.stdout)
        self.assertIn("src/a.test.ts > outer > each 1", green.stdout)

        promoted = self.run_cli("promote", sha)
        self.assertEqual(promoted.returncode, 0, promoted.stdout + promoted.stderr)
        self.assertIn("batch gate skipped", promoted.stdout)
        self.assertIn(line, promoted.stdout.splitlines()[-1])
        again = json.loads(self.run_cli("promote", sha, "--json").stdout)
        self.assertEqual([flake["check"] for flake in again["flakes"]], ["unit"])

    def test_promote_json_says_why_the_tests_of_a_flake_are_unknown(self) -> None:
        _git(self.repo, "checkout", "dev")
        marker = self.tmp / "ran-once"
        cfg = (
            'project = "demo"\n[[checks.steps]]\nname = "unit"\n'
            f"command = ['sh', '-c', 'test -e \"{marker}\" || {{ touch \"{marker}\"; exit 1; }}']\n"
            'report = {path = "out/junit.xml", format = "junit"}\n'
        )
        sha = self._commit({".lanefather.toml": cfg}, "feat")
        self.assertEqual(self.run_cli("verify").returncode, 1)
        self.assertEqual(self.run_cli("verify").returncode, 0)

        promoted = self.run_cli("promote", sha, "--json")
        self.assertEqual(promoted.returncode, 0, promoted.stdout + promoted.stderr)
        self.assertEqual(json.loads(promoted.stdout)["flakes"], [{
            "check": "unit", "cause": None, "failed_tests": None, "failed_tests_unknown": "out/junit.xml is missing",
        }])

    def test_promote_flags_a_flake_of_a_custom_verifier_from_its_logs(self) -> None:
        _git(self.repo, "checkout", "dev")
        pytest_run = PACKAGE / "tests" / "fixtures" / "failing-runs" / "pytest.txt"
        marker = self.tmp / "ran-once"
        script = (
            "#!/usr/bin/env python3\n"
            "import json, pathlib, sys, tempfile\n"
            f"marker = pathlib.Path({str(marker)!r})\n"
            "red = not marker.exists()\n"
            "marker.touch()\n"
            "out = pathlib.Path(tempfile.mkdtemp())\n"
            f"(out / 'unit.log').write_bytes(pathlib.Path({str(pytest_run)!r}).read_bytes() if red else b'')\n"
            "row = {'id': 'unit', 'status': 'failed' if red else 'passed', 'log': str(out / 'unit.log')}\n"
            "(out / 'report.json').write_text(json.dumps({'v': 1, 'checks': [row]}))\n"
            "print(f\"Verification report: {out / 'report.json'}\")\n"
            "sys.exit(red)\n"
        )
        (self.repo / "verify.sh").write_text(script, encoding="utf-8")
        (self.repo / "verify.sh").chmod(0o755)
        sha = self._commit({".lanefather.toml": 'project = "demo"\n[checks]\nverify = "verify.sh"\n',
                            "verify.sh": script}, "feat")
        self.assertEqual(self.run_cli("promote", sha).returncode, 1)
        green = self.run_cli("promote", sha)
        self.assertEqual(green.returncode, 0, green.stdout + green.stderr)
        self.assertIn("lane: flake: unit failed", green.stdout.splitlines()[-1])
        self.assertIn("test_a.py::TestX::test_p[b - c]", green.stdout.splitlines()[-1])

    def test_promote_archives_report_summary_surviving_gate_worktree_removal(self) -> None:
        _git(self.repo, "checkout", "dev")
        # Custom verifier writes report.json INSIDE the temporary gate worktree (deleted after run_verify).
        script = (
            "#!/usr/bin/env python3\n"
            "import json, pathlib, sys\n"
            "report = pathlib.Path.cwd() / '.verify-tmp' / 'report.json'\n"
            "report.parent.mkdir(parents=True, exist_ok=True)\n"
            "payload = {'v': 1, 'jobs': 2, 'checks': [\n"
            "    {'id': 'lint', 'suite': 'lint', 'status': 'passed', 'seconds': 0.75, 'log': str(report.parent / 'lint.log')},\n"
            "    {'id': 'unit', 'suite': 'unit', 'status': 'passed', 'seconds': 2.5, 'log': str(report.parent / 'unit.log')},\n"
            "]}\n"
            "report.write_text(json.dumps(payload), encoding='utf-8')\n"
            "print(f'Verification report: {report}')\n"
            "sys.exit(0)\n"
        )
        (self.repo / "verify.sh").write_text(script, encoding="utf-8")
        (self.repo / "verify.sh").chmod(0o755)
        sha = self._commit(
            {".lanefather.toml": 'project = "demo"\n[checks]\nverify = "verify.sh"\n', "verify.sh": script},
            "custom verifier",
        )

        res = self.run_cli("promote", sha, "--no-push")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        # Gate worktree was removed, so the verifier's own report path is gone, but the archived summary survived.
        gate_wts = list((self.state / "worktrees").glob("gate-*")) if (self.state / "worktrees").exists() else []
        self.assertEqual(gate_wts, [])

        archived_files = sorted((self.state / "reports").glob("*.json"))
        self.assertEqual(len(archived_files), 1)
        summary = json.loads(archived_files[0].read_text(encoding="utf-8"))
        self.assertEqual(summary["v"], 1)
        self.assertEqual(summary["phase"], "gate")
        self.assertEqual(summary["label"], f"promote-{sha[:10]}")
        self.assertEqual(summary["sha"], sha[:10])
        self.assertEqual(summary["exit"], 0)
        self.assertEqual(
            summary["checks"],
            [
                {"id": "lint", "suite": "lint", "status": "passed", "seconds": 0.75},
                {"id": "unit", "suite": "unit", "status": "passed", "seconds": 2.5},
            ],
        )

    def test_promote_with_builtin_verify_archives_summary_once(self) -> None:
        _git(self.repo, "checkout", "dev")
        cfg = (
            'project = "demo"\n'
            '[[checks.steps]]\n'
            'name = "ok"\n'
            'command = ["python3", "-c", "import os, sys; sys.exit(0 if \'_LANEFATHER_SKIP_REPORT_ARCHIVE\' not in os.environ else 2)"]\n'
        )
        sha = self._commit({".lanefather.toml": cfg, "app.py": "x = 1\n"}, "builtin verify")

        res = self.run_cli("promote", sha, "--no-push")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        archived_files = sorted((self.state / "reports").glob("*.json"))
        self.assertEqual(len(archived_files), 1, "promote with built-in verify must not double-archive")
        summary = json.loads(archived_files[0].read_text(encoding="utf-8"))
        self.assertEqual(summary["phase"], "gate")
        self.assertEqual(summary["label"], f"promote-{sha[:10]}")
        self.assertEqual([c["id"] for c in summary["checks"]], ["ok"])
        self.assertEqual(summary["checks"][0]["status"], "passed")

    def test_failed_promote_archives_summary_and_records_path_in_gate_event(self) -> None:
        _git(self.repo, "checkout", "dev")
        script = (
            "#!/usr/bin/env python3\n"
            "import json, pathlib, sys\n"
            "report = pathlib.Path.cwd() / '.verify-tmp' / 'report.json'\n"
            "report.parent.mkdir(parents=True, exist_ok=True)\n"
            "payload = {'v': 1, 'jobs': 1, 'checks': [\n"
            "    {'id': 'unit', 'status': 'failed', 'seconds': 1.25, 'failed_tests': ['tests/test_a.py::test_fail']},\n"
            "]}\n"
            "report.write_text(json.dumps(payload), encoding='utf-8')\n"
            "print(f'Verification report: {report}')\n"
            "sys.exit(1)\n"
        )
        (self.repo / "verify.sh").write_text(script, encoding="utf-8")
        (self.repo / "verify.sh").chmod(0o755)
        sha = self._commit(
            {".lanefather.toml": 'project = "demo"\n[checks]\nverify = "verify.sh"\n', "verify.sh": script},
            "failing custom verifier",
        )

        res = self.run_cli("promote", sha, "--no-push")
        self.assertNotEqual(res.returncode, 0)

        archived_files = sorted((self.state / "reports").glob("*.json"))
        self.assertEqual(len(archived_files), 1)
        summary = json.loads(archived_files[0].read_text(encoding="utf-8"))
        self.assertEqual(summary["phase"], "gate")
        self.assertEqual(summary["exit"], 1)
        self.assertEqual(
            summary["checks"],
            [{"id": "unit", "status": "failed", "seconds": 1.25, "failed_tests": ["tests/test_a.py::test_fail"]}],
        )

        events_path = Path(self.env["LANEFATHER_EVENTS"])
        events = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        gate_events = [ev for ev in events if ev.get("kind") == "gate.finished"]
        self.assertEqual(len(gate_events), 1)
        self.assertEqual(gate_events[0]["details"]["report_summary"], str(archived_files[0]))

    def test_promote_refuses_open_findings_and_prints_rejected_follow_ups_once(self) -> None:
        _git(self.repo, "checkout", "dev")
        cfg = ('project = "demo"\n[review]\nrequired = true\ndispositions = true\n'
               '[[checks.steps]]\nname = "ok"\ncommand = ["python3", "-c", "print(1)"]\n')
        sha = self._commit({".lanefather.toml": cfg, "app.py": "x = 1\n"}, "feat")
        report = self.tmp / "wave1.md"
        report.write_text("F1: wrong total\nW1: same bug in the export\n", encoding="utf-8")

        # A stamp from before the project asked for reports does not count for one.
        tree = _git(self.repo, "rev-parse", "HEAD^{tree}")
        (self.repo / ".git" / "reviewed-trees").write_text(f"{tree} {sha} 2026-12-25T00:00:00Z\n", encoding="utf-8")
        old = self.run_cli("promote", sha)
        self.assertEqual(old.returncode, 1)
        self.assertIn("no reviewer's report is recorded", old.stderr)

        self.assertEqual(self.run_cli("stamp", "review", sha, "--report", str(report)).returncode, 1)
        still_open = self.run_cli("promote", sha)
        self.assertEqual(still_open.returncode, 1)
        self.assertIn("wave1/F1, wave1/W1", still_open.stderr)
        self.assertNotEqual(_git(self.bare, "rev-parse", "refs/heads/dev"), sha)

        done = self.run_cli("stamp", "review", sha, "--disposition", "F1=rejected:the total is net",
                            "--disposition", "W1=rejected:export is going away")
        self.assertEqual(done.returncode, 0, done.stderr)
        # Markdown on top of the reviewed tree is covered by its stamp, and so by its report.
        docs = self._commit({"NOTES.md": "notes\n"}, "docs")
        ok = self.run_cli("promote", docs)
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertIn("lane: rejected follow-up wave1/W1: export is going away", ok.stdout)
        self.assertNotIn("wave1/F1", ok.stdout)

        # The next promote does not repeat what an earlier one published, nor does it ask twice.
        after = self._commit({"NOTES.md": "more notes\n"}, "docs 2")
        again = self.run_cli("promote", after, "--json")
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(json.loads(again.stdout)["rejected_follow_ups"], [])

    def test_promote_takes_the_fix_commit_and_refuses_one_without_the_fix(self) -> None:
        _git(self.repo, "checkout", "dev")
        cfg = ('project = "demo"\n[review]\nrequired = true\ndispositions = true\n'
               '[[checks.steps]]\nname = "ok"\ncommand = ["python3", "-c", "print(1)"]\n')
        reviewed = self._commit({".lanefather.toml": cfg, "app.py": "x = 1\n"}, "feat")
        clean, wave = self.tmp / "clean.md", self.tmp / "wave1.md"
        clean.write_text("approve: nothing found\n", encoding="utf-8")
        wave.write_text("F1: wrong total\n", encoding="utf-8")
        self.assertEqual(self.run_cli("stamp", "review", reviewed, "--report", str(clean)).returncode, 0)
        self.assertEqual(self.run_cli("stamp", "review", reviewed, "--report", str(wave)).returncode, 1)
        fix = self._commit({"app.py": "x = 2\n"}, "fix")
        stamped = self.run_cli("stamp", "review", fix, "--disposition", f"F1=fixed:{fix}")
        self.assertEqual(stamped.returncode, 0, stamped.stderr)

        # The reviewed commit has a stamp and a clean report, but not the fix.
        before = self._remote_dev()
        refused = self.run_cli("promote", reviewed)
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn(f"wave1/F1 (fixed:{fix[:10]} is not in {reviewed[:10]})", refused.stderr)
        self.assertEqual(self._remote_dev(), before)

        ok = self.run_cli("promote", fix)
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertEqual(self._remote_dev(), fix)

    def test_a_fix_on_another_branch_does_not_settle_a_published_finding(self) -> None:
        _git(self.repo, "checkout", "dev")
        cfg = 'project = "demo"\n[[checks.steps]]\nname = "ok"\ncommand = ["python3", "-c", "print(1)"]\n'
        reviewed = self._commit({".lanefather.toml": cfg}, "feat")
        self.assertEqual(self.run_cli("promote", reviewed).returncode, 0)
        report = self.tmp / "r.md"
        report.write_text("F1\n", encoding="utf-8")
        self.assertEqual(self.run_cli("stamp", "review", reviewed, "--report", str(report)).returncode, 1)
        _git(self.repo, "checkout", "-b", "fix")
        fix = self._commit({"app.py": "x = 2\n"}, "fix")
        self.assertEqual(self.run_cli("stamp", "review", fix, "--disposition", f"F1=fixed:{fix}").returncode, 0)
        _git(self.repo, "checkout", "dev")
        other = self._commit({"other.py": "1\n"}, "other")
        refused = self.run_cli("promote", other)
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("r/F1", refused.stderr)
        self.assertEqual(self._remote_dev(), reviewed)

    def test_open_findings_hold_a_promote_without_a_required_review_unless_skipped(self) -> None:
        _git(self.repo, "checkout", "dev")
        cfg = 'project = "demo"\n[[checks.steps]]\nname = "ok"\ncommand = ["python3", "-c", "print(1)"]\n'
        reviewed = self._commit({".lanefather.toml": cfg}, "feat")
        report = self.tmp / "r.md"
        report.write_text("W2 is open\n", encoding="utf-8")
        self.assertEqual(self.run_cli("stamp", "review", reviewed, "--report", str(report)).returncode, 1)
        later = self._commit({"app.py": "x = 2\n"}, "later")
        refused = self.run_cli("promote", later)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("r/W2", refused.stderr)
        skipped = self.run_cli("promote", later, "--skip-review", "owner said go")
        self.assertEqual(skipped.returncode, 0, skipped.stdout + skipped.stderr)
        self.assertIn("review dispositions skipped (owner said go)", skipped.stdout)
        self.assertIn("r/W2", (self.tmp / "events.jsonl").read_text(encoding="utf-8"))

    UI_CONFIG = (
        'project = "demo"\n'
        '[gate]\n'
        'review_ui_paths = ["apps/web/**"]\n'
        '[[checks.steps]]\n'
        'name = "ok"\n'
        'command = ["python3", "-c", "print(1)"]\n'
    )

    def _remote_dev(self) -> str:
        return _git(self.bare, "rev-parse", "refs/heads/dev")

    def _overrides(self) -> list[dict[str, object]]:
        path = self.tmp / "events.jsonl"
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
        return [row for row in rows if row.get("kind") == "override"]

    def test_promote_holds_a_ui_change_until_its_screens_were_looked_at(self) -> None:
        _git(self.repo, "checkout", "dev")
        base = self._commit({".lanefather.toml": self.UI_CONFIG, "server.py": "x = 1\n"}, "server only")
        plain = self.run_cli("promote", base)
        self.assertEqual(plain.returncode, 0, plain.stdout + plain.stderr)

        screen = self._commit({"apps/web/page.tsx": "a\n"}, "screen")
        below = self.repo / "apps"  # the gate reads the repository's top, wherever promote is started
        for args, cwd in ((("promote", screen), self.repo), (("promote", screen, "--ship"), below),
                          (("promote", screen, "--no-push"), self.repo)):
            with self.subTest(args=args):
                refused = self.run_cli(*args, cwd=cwd)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn("apps/web/page.tsx", refused.stderr)
                self.assertIn(f"lanefather stamp review-ui {screen[:10]}", refused.stderr)
                self.assertIn("--skip-review-ui", refused.stderr)
                self.assertEqual(self._remote_dev(), base)

        # Neither another kind of stamp nor the blind review's escape hatch answers for the screens.
        self.assertEqual(self.run_cli("stamp", "review", screen).returncode, 0)
        self.assertNotEqual(self.run_cli("promote", screen, "--skip-review", "docs").returncode, 0)
        self.assertEqual(self._remote_dev(), base)

        self.assertEqual(self.run_cli("stamp", "review-ui", screen).returncode, 0)
        ok = self.run_cli("promote", screen)
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertEqual(self._remote_dev(), screen)
        self.assertEqual(self._overrides(), [])

    def test_promote_runs_per_push_steps_on_what_the_remote_lacks_even_when_stamped(self) -> None:
        """fathers#330: the `--no-verify` push skips the hook, so promote itself scans the commits."""
        _git(self.repo, "checkout", "dev")
        scan = ("import os, subprocess, sys; sys.exit(chr(10) + '+TOKEN=' in subprocess.run(['git', 'log', '-p', "
                "os.environ['LANEFATHER_PUSH_RANGE']], capture_output=True, text=True, check=True).stdout)")
        base = self._commit({".lanefather.toml": (
            '[[checks.steps]]\nname = "ok"\ncommand = ["python3", "-c", "pass"]\n'
            f'[[checks.steps]]\nname = "secrets"\nper_push = true\ncommand = ["python3", "-c", "{scan}"]\n'
        ), "env.txt": "\n"}, "base")
        first = self.run_cli("promote", base, "--json")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertTrue(json.loads(first.stdout)["pushed"])

        self._commit({"env.txt": "TOKEN=1\n"}, "add")
        cancelled = self._commit({"env.txt": "\n"}, "remove")
        refused = self.run_cli("promote", cancelled)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(f"per-push steps failed on {base[:10]}..{cancelled[:10]}; nothing moved", refused.stderr)
        self.assertEqual(self._remote_dev(), base)

    PER_PUSH_CONFIG = (
        '[checks]\nslots = 4\n'
        '[[checks.steps]]\nname = "ok"\ncommand = ["python3", "-c", "pass"]\n'
        '[[checks.steps]]\nname = "secrets"\nper_push = true\ncommand = ["python3", "-c", "pass"]\n'
    )

    def test_ship_after_promote_scans_only_what_main_lacks(self) -> None:
        _git(self.repo, "checkout", "dev")
        old_main = _git(self.repo, "rev-parse", "origin/main")
        sha = self._commit({".lanefather.toml": self.PER_PUSH_CONFIG}, "base")
        self.assertEqual(self.run_cli("promote", sha).returncode, 0)

        def scans(*args: str) -> list[str]:
            res = self.run_cli("promote", sha, *args)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            return [line for line in res.stdout.splitlines() if "per-push steps on" in line]

        self.assertEqual(scans("--ship"), [f"lane: per-push steps on {old_main[:10]}..{sha[:10]}"])
        self.assertEqual(scans("--ship"), [])

    def test_per_push_steps_of_a_promote_lease_their_own_count_at_gate_priority(self) -> None:
        _git(self.repo, "checkout", "dev")
        sha = self._commit({".lanefather.toml": self.PER_PUSH_CONFIG}, "base")
        self.assertEqual(self.run_cli("stamp", "record", sha).returncode, 0)
        fake, log = self.tmp / "fake" / "slotfather", self.tmp / "leases.txt"
        fake.parent.mkdir()
        fake.write_text(
            f'#!/bin/sh\n[ "$1" = run ] || exit 1\necho "$@" >> {shlex.quote(str(log))}\n'
            'while [ "$1" != "--" ]; do shift; done\nshift\nSLOTFATHER_LEASE=1 exec "$@"\n', encoding="utf-8")
        fake.chmod(0o755)
        self.env["PATH"] = f"{fake.parent}{os.pathsep}{self.env['PATH']}"
        res = self.run_cli("promote", sha)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        leases = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(leases), 1, leases)
        self.assertRegex(leases[0], r"^run -n 1 .*--priority interactive ")

    def test_unreadable_config_does_not_drop_the_per_push_steps_of_the_branch_it_replaces(self) -> None:
        """The checkout has no per_push step, but dev does: the skips for the review gates do not cover its scan."""
        plain = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "checkout", "dev")
        base = self._commit({".lanefather.toml": self.PER_PUSH_CONFIG}, "base")
        _git(self.repo, "push", "origin", "dev")
        bad = self._commit({".lanefather.toml": "[review\n"}, "bad config")
        _git(self.repo, "checkout", "--detach", plain)
        self.assertEqual(self.run_cli("stamp", "record", bad).returncode, 0)
        refused = self.run_cli("promote", bad, "--skip-review", "hotfix", "--skip-review-ui", "hotfix")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("promote refused: cannot read .lanefather.toml", refused.stderr)
        self.assertEqual(self._remote_dev(), base)

    def test_ship_measures_ui_changes_against_main_too(self) -> None:
        """dev already has the screen (pushed without the gate), main does not: shipping still publishes it."""
        _git(self.repo, "checkout", "dev")
        screen = self._commit({".lanefather.toml": self.UI_CONFIG, "apps/web/page.tsx": "a\n"}, "screen")
        _git(self.repo, "push", "--no-verify", "origin", "dev")
        self.assertEqual(self.run_cli("promote", screen).returncode, 0)
        refused = self.run_cli("promote", screen, "--ship")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("review-ui", refused.stderr)
        self.assertNotEqual(_git(self.bare, "rev-parse", "refs/heads/main"), screen)

    def test_skip_review_ui_promotes_and_records_the_reason_only_when_it_overrode_the_gate(self) -> None:
        _git(self.repo, "checkout", "dev")
        screen = self._commit({".lanefather.toml": self.UI_CONFIG, "apps/web/page.tsx": "a\n"}, "screen")
        skipped = self.run_cli("promote", screen, "--skip-review-ui", "copy fix, no layout")
        self.assertEqual(skipped.returncode, 0, skipped.stdout + skipped.stderr)
        self.assertEqual(self._remote_dev(), screen)
        overrides = self._overrides()
        self.assertEqual(len(overrides), 1, overrides)
        self.assertIn("copy fix, no layout", json.dumps(overrides[0]))
        self.assertIn("--skip-review-ui", json.dumps(overrides[0]))

        server = self._commit({"server.py": "x = 2\n"}, "server")
        self.assertEqual(self.run_cli("promote", server, "--skip-review-ui", "not needed").returncode, 0)
        self.assertEqual(len(self._overrides()), 1)

    def test_promoted_commit_brings_its_own_ui_rules(self) -> None:
        _git(self.repo, "checkout", "dev")
        screen = self._commit({".lanefather.toml": self.UI_CONFIG, "apps/web/page.tsx": "a\n"}, "screen")
        # The checkout's edited file names no UI path; the commit's does.
        (self.repo / ".lanefather.toml").write_text(self.UI_CONFIG.replace("apps/web/**", "none/**"), encoding="utf-8")
        refused = self.run_cli("promote", screen)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("apps/web/page.tsx", refused.stderr)

    def test_promoted_commit_brings_its_own_review_policy(self) -> None:
        _git(self.repo, "checkout", "dev")
        loose_cfg = (
            'project = "demo"\n'
            '[[checks.steps]]\n'
            'name = "ok"\n'
            'command = ["python3", "-c", "print(1)"]\n'
        )
        base = self._commit({".lanefather.toml": loose_cfg, "sub/keep.txt": "1\n"}, "base")
        _git(self.repo, "push", "origin", "dev")

        # Feature commit enables [review] required = true and dispositions = true, while checkout HEAD on dev does not.
        _git(self.repo, "checkout", "-b", "strict-review")
        strict_cfg = (
            'project = "demo"\n'
            '[review]\n'
            'required = true\n'
            'dispositions = true\n'
            '[[checks.steps]]\n'
            'name = "ok"\n'
            'command = ["python3", "-c", "print(1)"]\n'
        )
        sha = self._commit({".lanefather.toml": strict_cfg, "app.py": "x = 1\n"}, "enable review gate")
        _git(self.repo, "checkout", "dev")

        # 1. Without a review stamp, promote refuses (even from a subdirectory).
        refused = self.run_cli("promote", sha, cwd=self.repo / "sub")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("no review stamp", refused.stderr)
        self.assertEqual(self._remote_dev(), base)

        # 2. A bare review stamp (no report) satisfies review.required, but dispositions = true still refuses.
        self.assertEqual(self.run_cli("stamp", "review", sha).returncode, 0)
        no_report = self.run_cli("promote", sha)
        self.assertNotEqual(no_report.returncode, 0)
        self.assertIn("no reviewer's report is recorded", no_report.stderr)
        self.assertEqual(self._remote_dev(), base)

        # 3. Recording a clean report satisfies both and promotes sha.
        report = self.tmp / "clean.md"
        report.write_text("approve: nothing found\n", encoding="utf-8")
        self.assertEqual(self.run_cli("stamp", "review", sha, "--report", str(report)).returncode, 0)
        ok = self.run_cli("promote", sha)
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertEqual(self._remote_dev(), sha)

    def test_promote_unreadable_commit_config_fails_closed_and_allows_skip_review(self) -> None:
        _git(self.repo, "checkout", "dev")
        valid_cfg = (
            'project = "demo"\n'
            '[[checks.steps]]\n'
            'name = "ok"\n'
            'command = ["python3", "-c", "print(1)"]\n'
        )
        base = self._commit({".lanefather.toml": valid_cfg, "app.py": "x = 1\n"}, "base")
        _git(self.repo, "push", "origin", "dev")

        # Commit an unreadable .lanefather.toml on a feature branch, pre-stamp its tree, and switch back to dev.
        _git(self.repo, "checkout", "-b", "bad-cfg")
        bad_sha = self._commit({".lanefather.toml": "[review\nbroken = true\n", "app.py": "x = 2\n"}, "bad config")
        _git(self.repo, "checkout", "dev")
        self.assertEqual(self.run_cli("stamp", "record", bad_sha).returncode, 0)

        # Without --skip-review, promote fails closed with the `promote refused:` prefix.
        refused = self.run_cli("promote", bad_sha)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("promote refused: cannot read .lanefather.toml", refused.stderr)
        self.assertIn("--skip-review", refused.stderr)
        self.assertEqual(self._remote_dev(), base)

        # With --skip-review (and --skip-review-ui for the UI gate reading the same unreadable config), promote succeeds
        # and logs audited overrides.
        skipped = self.run_cli(
            "promote", bad_sha, "--skip-review", "broken config hotfix", "--skip-review-ui", "broken config hotfix"
        )
        self.assertEqual(skipped.returncode, 0, skipped.stdout + skipped.stderr)
        self.assertEqual(self._remote_dev(), bad_sha)
        overrides = self._overrides()
        review_overrides = [row for row in overrides if '"--skip-review"' in json.dumps(row)]
        self.assertGreaterEqual(len(review_overrides), 2, overrides)
        self.assertIn("broken config hotfix", json.dumps(review_overrides))
        self.assertIn("cannot read .lanefather.toml", json.dumps(review_overrides))

    def test_ship_follows_the_ship_refuses_of_the_commit_not_of_the_checkout(self) -> None:
        steps = '[[checks.steps]]\nname = "ok"\ncommand = ["python3", "-c", "pass"]\n'
        plain = f'project = "demo"\n{steps}'
        holding = f'project = "demo"\n[promote]\nship_refuses = "HOLD"\nship_refusal = "finish it"\n{steps}'
        _git(self.repo, "checkout", "-b", "work", "dev")
        held = self._commit({".lanefather.toml": holding, "HOLD": "wait\n"}, "held")
        free = self._commit({".lanefather.toml": plain}, "no rule, same file")
        refused = self.run_cli("promote", held, "--ship")  # the checkout has no rule
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(f"promote --ship refused: HOLD exists in {held[:10]}; finish it", refused.stderr)
        _git(self.repo, "checkout", "--detach", held)  # and here only the checkout has one
        shipped = self.run_cli("promote", free, "--ship")
        self.assertEqual(shipped.returncode, 0, shipped.stdout + shipped.stderr)
        self.assertEqual(_git(self.bare, "rev-parse", "refs/heads/main"), free)

    def _new_rules(self, rules: str, steps: str = '[[checks.steps]]\nname = "ok"\ncommand = ["python3", "-c", "pass"]\n',
                   ) -> str:
        """A commit with `rules` in its config on a branch of its own, while the checkout stays at one without them."""
        _git(self.repo, "checkout", "-b", "work", "dev")
        old = self._commit({".lanefather.toml": f'project = "demo"\n{steps}', "notes.md": "one\n"}, "old rules")
        new = self._commit({".lanefather.toml": f'project = "demo"\n{steps}{rules}'}, "new rules")
        _git(self.repo, "checkout", "--detach", old)
        return new

    def test_ship_moves_the_branches_the_commit_names(self) -> None:
        main = self._remote_main()
        sha = self._new_rules('[promote]\nbranches = ["dev", "prod"]\n')
        shipped = self.run_cli("promote", sha, "--ship", "--json")
        self.assertEqual(shipped.returncode, 0, shipped.stdout + shipped.stderr)
        self.assertEqual(json.loads(shipped.stdout)["branches"], ["dev", "prod"])
        self.assertEqual((self._remote_dev(), _git(self.bare, "rev-parse", "refs/heads/prod"), self._remote_main()),
                         (sha, sha, main))

    def test_gate_writes_and_reads_the_ledger_the_commit_names(self) -> None:
        for steps in (None, ""):  # with a verifier, and without one
            with self.subTest(steps=steps):
                rules = '[gate]\nstamp_file = "own-trees"\n'
                sha = self._new_rules(rules) if steps is None else self._new_rules(rules, steps)
                done = self.run_cli("promote", sha)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                ledger = self.repo / ".git" / "own-trees"
                self.assertIn(_git(self.repo, "rev-parse", f"{sha}^{{tree}}"), ledger.read_text(encoding="utf-8"))
                self.assertFalse((self.repo / ".git" / "verified-trees").exists())
                again = self.run_cli("promote", sha)
                self.assertIn("batch gate skipped", again.stdout)
                _git(self.repo, "branch", "-D", "work")
                ledger.unlink()

    def test_markdown_the_commit_names_as_source_needs_a_gate(self) -> None:
        sha = self._new_rules('[gate]\nmd_source = ["notes.md"]\n')
        self.assertEqual(self.run_cli("promote", sha).returncode, 0)
        old = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "checkout", "work")
        edited = self._commit({"notes.md": "two\n"}, "a source")
        _git(self.repo, "checkout", "--detach", old)
        done = self.run_cli("promote", edited)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn("batch gate skipped", done.stdout)
        self.assertIn("batch gate green", done.stdout)

    def test_steps_after_a_promote_are_those_of_the_commit(self) -> None:
        after, installed = self.tmp / "after", self.tmp / "installed"
        sha = self._new_rules(f'[promote]\nafter = ["touch", "{after}"]\n'
                              f'[[promote.install]]\nname = "tool"\nargv = ["touch", "{installed}"]\n')
        done = self.run_cli("promote", sha, "--install")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual((after.exists(), installed.exists()), (True, True))

    def test_perf_suite_is_the_one_the_commit_has_not_the_checkout(self) -> None:
        steps = '[[checks.steps]]\nname = "ok"\ncommand = ["python3", "-c", "pass"]\n'
        speed = '[[checks.steps]]\nname = "speed"\nsuite = "perf"\ncommand = ["python3", "-c", "pass"]\n'
        _git(self.repo, "checkout", "-b", "work", "dev")
        without = self._commit({".lanefather.toml": f'project = "demo"\n{steps}'}, "no perf")
        measured = self._commit({".lanefather.toml": f'project = "demo"\n{steps}{speed}'}, "perf")
        nothing = self.run_cli("perf", without)
        self.assertEqual(nothing.returncode, 0, nothing.stdout + nothing.stderr)
        self.assertIn("has no perf suite configured", nothing.stdout)
        _git(self.repo, "checkout", "--detach", without)
        for args in (("perf", measured), ("promote", measured, "--ship")):
            with self.subTest(args=args[0]):
                done = self.run_cli(*args)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertIn("lane: perf suite green", done.stdout)

    def test_promote_review_remedy_names_commit_ledger_and_runs_verbatim(self) -> None:
        _git(self.repo, "checkout", "dev")
        base_cfg = (
            'project = "demo"\n'
            '[[checks.steps]]\n'
            'name = "ok"\n'
            'command = ["python3", "-c", "print(1)"]\n'
        )
        base = self._commit({".lanefather.toml": base_cfg, "app.py": "x = 1\n"}, "base")
        _git(self.repo, "push", "origin", "dev")

        # Feature commit requires review in a custom ledger while checkout HEAD keeps the default ledger.
        _git(self.repo, "checkout", "-b", "alt-ledger")
        alt_cfg = (
            'project = "demo"\n'
            '[gate]\n'
            'review_stamp_file = "alt-reviewed-trees"\n'
            '[review]\n'
            'required = true\n'
            '[[checks.steps]]\n'
            'name = "ok"\n'
            'command = ["python3", "-c", "print(1)"]\n'
        )
        sha = self._commit({".lanefather.toml": alt_cfg, "app.py": "x = 2\n"}, "custom review ledger")
        _git(self.repo, "checkout", "dev")

        refused = self.run_cli("promote", sha)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("--file alt-reviewed-trees", refused.stderr)
        self.assertEqual(self._remote_dev(), base)

        # Extract the printed `run `...`` command and execute it verbatim, then promote again.
        match = re.search(r"run `([^`]+)`", refused.stderr)
        assert match is not None, refused.stderr
        argv = shlex.split(match.group(1))
        self.assertEqual(argv[0], "lanefather")
        stamped = self.run_cli(*argv[1:])
        self.assertEqual(stamped.returncode, 0, stamped.stdout + stamped.stderr)

        ok = self.run_cli("promote", sha)
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertEqual(self._remote_dev(), sha)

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

    def test_promote_batch_gate_uses_per_run_worktree_and_does_not_wait_on_global_promote_lock(self) -> None:
        _git(self.repo, "checkout", "dev")
        cfg_text = (
            'project = "demo"\n'
            '[[checks.steps]]\n'
            'name = "ok"\n'
            'command = ["python3", "-c", "print(1)"]\n'
        )
        sha = self._commit({".lanefather.toml": cfg_text, "app.py": "1\n"}, "parallel promote test")
        # Plant a dead-PID gate worktree to verify stale gate-* cleanup.
        stale = self.state / "worktrees" / f"gate-{sha[:10]}-999999"
        stale.mkdir(parents=True, exist_ok=True)
        (stale / "leftover.txt").write_text("stale\n", encoding="utf-8")

        # Hold the legacy global .promote.lock as another repo's promote would:
        # this promote has a distinct SHA and must enter its own gate worktree without blocking.
        store = state.Store(config.Config(state_dir=str(self.state)), directory=self.state)
        with store.locked("promote"):
            res = self.run_cli("promote", sha, timeout=30)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn(f"gate-{sha[:10]}-", res.stdout)
        self.assertFalse(stale.exists(), "dead-PID gate worktree must be swept")
        self.assertEqual(
            list((self.state / "worktrees").glob("gate-*")),
            [],
            "per-run gate worktree must be removed after batch gate completes",
        )

        # Same-SHA lock still serializes concurrent promotes of the same commit.
        sha2 = self._commit({"app.py": "2\n"}, "same-sha lock test")
        lock_name = f"promote-{sha2[:10]}"
        waiting_line = ""
        with store.locked(lock_name):
            proc = subprocess.Popen(
                [sys.executable, "-m", "lanefather", "promote", sha2],
                cwd=self.repo,
                env=self.env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert proc.stdout is not None
                ready, _, _ = select.select([proc.stdout], [], [], 15.0)
                self.assertTrue(ready, "second promote did not report waiting on per-SHA lock")
                waiting_line = proc.stdout.readline()
                self.assertIn(f"waiting for another promote of {sha2[:10]}", waiting_line)
                self.assertEqual(self.run_cli("stamp", "record", sha2, timeout=30).returncode, 0)
            except BaseException:
                proc.kill()
                proc.communicate()
                raise
        rest_out, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 0, waiting_line + rest_out + err)
        self.assertIn("verified while this promote waited", rest_out)

    def _fast_repo(self, fast: str = 'fast = ["types"]\n', more: str = "") -> str:
        """A commit on dev whose steps run `more`, with their name as `$0`, and write their names to `ran.txt`; its
        short gate is `types` and what that needs."""
        _git(self.repo, "checkout", "dev")
        command = f'{more}echo $0 >> "{self.tmp}/ran.txt"; test ! -e "{self.tmp}/red-$0"'
        steps = "".join(
            f'[[checks.steps]]\nname = "{name}"\nsuite = "{suite}"\n{needs}'
            f"command = {json.dumps(['sh', '-c', command, name])}\n"
            for name, suite, needs in (("install", "setup", ""), ("types", "static", 'needs = ["install"]\n'),
                                      ("browser", "browser", "")))
        return self._commit({".lanefather.toml": f'project = "demo"\n[checks]\nslots = 1\n{fast}{steps}'}, "feat")

    def _ran(self) -> list[str]:
        """The steps run since the last call."""
        path = self.tmp / "ran.txt"
        names = path.read_text(encoding="utf-8").split() if path.exists() else []
        path.unlink(missing_ok=True)
        return names

    def _has_full_stamp(self, sha: str) -> bool:
        res = self.run_cli("stamp", "check", sha, "--kind", "full", "--json")
        self.assertEqual(res.returncode, 0 if json.loads(res.stdout)["verified"] else 1)
        return res.returncode == 0

    def _remote_main(self) -> str:
        return _git(self.bare, "rev-parse", "refs/heads/main")

    def test_short_gate_opens_dev_and_only_the_full_one_opens_main(self) -> None:
        sha = self._fast_repo()
        old_main = self._remote_main()
        short = self.run_cli("promote", sha)
        self.assertEqual(short.returncode, 0, short.stdout + short.stderr)
        self.assertEqual(self._ran(), ["install", "types"])
        self.assertEqual((self._remote_dev(), self._remote_main()), (sha, old_main))
        self.assertIn("short gate green", short.stdout)
        self.assertFalse(self._has_full_stamp(sha))
        self.assertEqual(self.run_cli("stamp", "check", sha).returncode, 1)

        # The short stamp spares dev a second short gate, also under new Markdown, and never answers for main.
        docs = self._commit({"NOTES.md": "notes\n"}, "docs")
        again = self.run_cli("promote", docs)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn("gate skipped", again.stdout)
        self.assertEqual(self._ran(), [])
        ship = self.run_cli("promote", docs, "--ship")
        self.assertEqual(ship.returncode, 0, ship.stdout + ship.stderr)
        self.assertEqual(sorted(self._ran()), ["browser", "install", "types"])
        self.assertEqual(self._remote_main(), docs)
        self.assertTrue(self._has_full_stamp(docs))

        events = [json.loads(line) for line in (self.tmp / "events.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([event["details"]["gate"] for event in events if event.get("kind") == "gate.finished"],
                         ["short", "full"])

    def test_red_checks_hold_dev_in_the_short_gate_and_main_in_the_full_one(self) -> None:
        sha = self._fast_repo()
        before = self._remote_dev(), self._remote_main()
        (self.tmp / "red-types").touch()
        red = self.run_cli("promote", sha)
        self.assertEqual(red.returncode, 1, red.stdout + red.stderr)
        self.assertIn("the short gate did not stamp", red.stderr)
        self.assertEqual((self._remote_dev(), self._remote_main()), before)
        self.assertFalse((self.repo / ".git" / config.FAST_STAMP_FILE).exists())

        (self.tmp / "red-types").unlink()
        (self.tmp / "red-browser").touch()
        self.assertEqual(self.run_cli("promote", sha).returncode, 0)
        ship = self.run_cli("promote", sha, "--ship")
        self.assertEqual(ship.returncode, 1, ship.stdout + ship.stderr)
        self.assertEqual((self._remote_dev(), self._remote_main()), (sha, before[1]))

    def _let_full_runs_go(self) -> None:
        fcntl.flock(self.full_runs, fcntl.LOCK_UN)

    def _until(self, done: Callable[[], bool], what: str) -> None:
        deadline = time.monotonic() + 30
        while not done():
            self.assertLess(time.monotonic(), deadline, what)
            time.sleep(0.05)

    def _full_run(self) -> dict[str, Any]:
        shown = json.loads(self.run_cli("status", "--json").stdout)["projects"]
        return next(one["full_run"] for one in shown if one["full_run"])

    def _ended(self, pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    def test_full_run_goes_on_without_its_promote_and_opens_main(self) -> None:
        sha = self._fast_repo(more="env > ENV;".replace("ENV", str(self.tmp / "env.txt")))
        session = ("CLAUDE_CODE_SESSION_ID", "CODEX_SESSION_ID", "SLOTFATHER_LEASE", "SLOTFATHER_SLOTS",
                   "SLOTFATHER_LEASE_CORES", "LANEFATHER_LANE", "SPAWNFATHER_LANE", "JUNKFATHER_LANE",
                   "SPAWNFATHER_AGENT", "JUNKFATHER_AGENT", "GODFATHER_ACTOR", "CLAUDE_PID", "ANTIGRAVITY_AGENT",
                   "ANTIGRAVITY_PID", "T3_ACP_MCP_ENDPOINT", "T3_PID", "T3CODE_PID")
        self.env.update(dict.fromkeys(session, "1"), PYTHONWARNINGS="default::ResourceWarning")
        promoted = self.run_cli("promote", sha, "--json")
        self.assertEqual(promoted.returncode, 0, promoted.stderr)
        self.assertNotIn("ResourceWarning", promoted.stderr)
        pid = json.loads(promoted.stdout)["full_run"]["pid"]
        self.assertEqual((self._remote_dev(), self._ran()), (sha, ["install", "types"]))
        self.assertEqual(self._full_run()["promotes"], 1)
        self._let_full_runs_go()
        self._until(lambda: self._ended(pid), "the full run did not end")
        self.assertEqual(sorted(self._ran()), ["browser", "install", "types"])
        self.assertTrue(self._has_full_stamp(sha))
        seen = {line.split("=")[0] for line in (self.tmp / "env.txt").read_text(encoding="utf-8").splitlines()}
        self.assertEqual(seen & set(session), set())
        shown = self._full_run()
        self.assertEqual((shown["last_green"]["sha"], shown["result"]["status"], shown["promotes"]), (sha, "green", 0))
        self.assertIn(f"last full green: {sha[:10]}", self.run_cli("status").stdout)
        ship = self.run_cli("promote", sha, "--ship")
        self.assertEqual((ship.returncode, self._ran(), self._remote_main()), (0, [], sha), ship.stderr)

    def test_red_full_run_holds_promotes_until_it_is_taken(self) -> None:
        sha = self._fast_repo()
        self._let_full_runs_go()
        (self.tmp / "red-browser").touch()
        pid = json.loads(self.run_cli("promote", sha, "--json").stdout)["full_run"]["pid"]
        self._until(lambda: self._ended(pid), "the full run did not end")
        self.assertEqual(sorted(self._ran()), ["browser", "browser", "install", "install", "types", "types"])
        self.assertFalse(self._has_full_stamp(sha))

        fix = self._commit({"app.py": "fixed\n"}, "fix")
        held = self.run_cli("promote", fix)
        self.assertEqual(held.returncode, 1, held.stdout)
        for said in ("dev is red", "failed: browser", "lanefather full take"):
            self.assertIn(said, held.stderr)
        self.assertEqual((self._ran(), self._remote_dev()), ([], sha))
        self.assertIn(f"red: {sha[:10]}, browser; nobody has taken it", self.run_cli("status").stdout)

        self.assertEqual(self.run_cli("full", "take", "--by", "ann").returncode, 0)
        again = self.run_cli("full", "take", "--by", "bob")
        self.assertEqual(again.returncode, 1, again.stdout)
        self.assertIn("ann took it", again.stderr)
        self.assertIn("taken by ann", self.run_cli("status").stdout)
        (self.tmp / "red-browser").unlink()
        self.assertEqual(self.run_cli("promote", fix).returncode, 0)
        self.assertEqual(self.run_cli("full", "run").returncode, 0)
        self.assertEqual(self._full_run()["result"]["status"], "green")
        self.assertTrue(self._has_full_stamp(fix))

    def test_a_check_that_fails_once_is_unstable_unless_it_is_never_rerun(self) -> None:
        for never, status, ran in (("", "unstable", 2), ('no_rerun = ["browser"]\n', "red", 1)):
            with self.subTest(never=never):
                once = self.tmp / f"failed-once-{status}"
                sha = self._fast_repo('fast = ["types"]\n' + never, more=f'[ $0 != browser ] || [ -e "{once}" ] || '
                                      f'{{ touch "{once}"; echo browser >> "{self.tmp}/ran.txt"; exit 1; }};')
                self.assertEqual(self.run_cli("promote", sha).returncode, 0)
                self._ran()
                self._let_full_runs_go()
                self.assertEqual(self.run_cli("full", "run").returncode, 0)
                shown = self._full_run()["result"]
                self.assertEqual((shown["sha"], shown["status"], shown["failed_checks"]), (sha, status, ["browser"]))
                self.assertEqual(self._ran().count("browser"), ran)
                self.assertFalse(self._has_full_stamp(sha))
                fcntl.flock(self.full_runs, fcntl.LOCK_EX)

    def test_what_a_killed_full_run_leaves_behind_keeps_the_machine_until_it_ends(self) -> None:
        hold = self.tmp / "hold"
        hold.touch()
        sha = self._fast_repo(more=f'[ $0 != browser ] || {{ echo up > "{self.tmp}/up"; '
                                   f'while [ -e "{hold}" ]; do sleep 0.05; done; }};')
        self._let_full_runs_go()
        pid = json.loads(self.run_cli("promote", sha, "--json").stdout)["full_run"]["pid"]
        self._until((self.tmp / "up").exists, "the full run did not start")
        running = self._full_run()["running"]
        self.assertEqual((running["sha"], running["pid"], running["phase"]), (sha, pid, "full"))
        os.kill(pid, signal.SIGKILL)
        self._until(lambda: self._ended(pid), "the full run was not killed")
        with self.assertRaises(BlockingIOError):
            fcntl.flock(self.full_runs, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual(self._full_run()["promotes"], 1)
        # Another gate clears away what dead ones left, and not the worktree that verifier is still in.
        newer = self._commit({"app.py": "x = 2\n"}, "newer")
        self.assertEqual(self.run_cli("promote", newer).returncode, 0)
        hold.unlink()
        self.assertEqual(self.run_cli("full", "run").returncode, 0)
        self.assertTrue(self._has_full_stamp(sha))
        shown = self._full_run()
        self.assertEqual((shown["running"], shown["result"]["sha"], shown["result"]["status"], shown["promotes"]),
                         (None, newer, "green", 0))
        self.assertEqual(self._ran().count("browser"), 2)
        self.assertEqual(self.run_cli("promote", self._commit({"app.py": "x = 3\n"}, "newest")).returncode, 0)
        self.assertEqual(list(self.state.glob("worktrees/gate-*")), [])

    def test_a_ship_neither_waits_for_the_full_run_of_its_commit_nor_loses_its_green_to_it(self) -> None:
        up, hold = self.tmp / "up", self.tmp / "hold"
        hold.touch()
        sha = self._fast_repo(more=f'if [ $0 = browser ] && mkdir "{up}" 2>/dev/null; then '
                                   f'while [ -e "{hold}" ]; do sleep 0.05; done; exit 1; fi;')
        self._let_full_runs_go()
        pid = json.loads(self.run_cli("promote", sha, "--json").stdout)["full_run"]["pid"]
        self._until(up.exists, "the full run did not start")
        ship = self.run_cli("promote", sha, "--ship", timeout=20)
        self.assertEqual((ship.returncode, self._remote_main()), (0, sha), ship.stdout + ship.stderr)
        hold.unlink()
        self._until(lambda: self._ended(pid), "the full run did not end")
        self.assertEqual(self._full_run()["result"]["status"], "green")
        self.assertEqual(self._ran().count("browser"), 1)

    def test_full_run_takes_the_config_of_its_commit_whatever_the_checkout_holds(self) -> None:
        sha = self._fast_repo()
        self.assertEqual(self.run_cli("promote", sha).returncode, 0)
        committed = (self.repo / ".lanefather.toml").read_text(encoding="utf-8")
        (self.repo / ".lanefather.toml").write_text("[checks\n", encoding="utf-8")
        self._let_full_runs_go()
        ran = self.run_cli("full", "run")
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertEqual(self.run_cli("full", "take").returncode, 1)
        (self.repo / ".lanefather.toml").write_text(committed, encoding="utf-8")
        self.assertEqual(self._full_run()["result"]["status"], "green")

    def test_a_full_gate_settles_a_red_when_the_short_gate_is_gone(self) -> None:
        sha = self._fast_repo()
        self.assertEqual(self.run_cli("promote", sha).returncode, 0)
        (self.tmp / "red-browser").touch()
        self._let_full_runs_go()
        self.assertEqual(self.run_cli("full", "run").returncode, 0)
        self.assertEqual(self.run_cli("full", "take", "--by", "ann").returncode, 0)
        (self.tmp / "red-browser").unlink()
        fix = self._fast_repo("")
        self.assertEqual(self.run_cli("promote", fix).returncode, 0)
        shown = self._full_run()
        self.assertEqual((shown["result"]["sha"], shown["result"]["status"], shown["last_green"]["sha"]),
                         (fix, "green", fix))

    def test_last_full_green_is_one_that_counts_here(self) -> None:
        project, common, ledger = config.DEFAULT, str(self.repo / ".git"), self.repo / ".git" / "verified-trees"
        _git(self.repo, "checkout", "dev")
        green, docs, foreign, tip = (self._commit({name: name}, name) for name in ("a.py", "b.md", "c.py", "d.py"))

        def last() -> str | None:
            return fullrun.last_green(str(self.repo), common, tip, project)

        def tree(sha: str) -> str:
            return _git(self.repo, "rev-parse", f"{sha}^{{tree}}")

        self.assertIsNone(last())
        ledger.write_text(f"{tree(foreign)} {foreign} 2027-01-02T00:00:00Z plan9-mips\n", encoding="utf-8")
        self.assertIsNone(last())
        stamp.add(common, tree(green), green)
        self.assertEqual(last(), docs)
        # The ledger may have lost the stamp that the newest green run left.
        ledger.unlink()
        with fullrun.change(common) as book:
            book.last_green = fullrun.Green(green, "2027-01-02T00:00:00Z")
        self.assertEqual(last(), docs)

    def test_full_run_of_a_verify_script_leases_two_yieldable_batch_slots_and_reruns_by_check(self) -> None:
        calls, argv = self.tmp / "calls.jsonl", self.tmp / "argv.txt"
        bin_dir = self.tmp / "fake"
        bin_dir.mkdir()
        shutil.copy(PACKAGE / "tests" / "fixtures" / "slotfather", bin_dir / "slotfather")
        self.env.update(PATH=f"{bin_dir}{os.pathsep}{self.env['PATH']}", FAKE_SLOTFATHER_LOG=str(calls),
                        FAKE_SLOTFATHER_RANGE="1")
        _git(self.repo, "checkout", "dev")
        red = json.dumps({"capabilities": ["no-reuse"], "checks": [
            {"id": "e2e:a", "suite": "e2e", "status": "failed"}, {"id": "e2e:b", "suite": "e2e", "status": "blocked"},
            {"id": "unit", "suite": "unit", "status": "passed"}]})
        green = json.dumps({"checks": [{"id": name, "suite": "e2e", "status": "passed"} for name in ("e2e:a", "e2e:b")]})
        script = (f"#!/bin/sh\necho \"$@\" >> {shlex.quote(str(argv))}\nreport={shlex.quote(str(self.tmp))}/r.json\n"
                  f"case $1 in --suites) exit 0 ;; --checks) echo '{green}' > $report; code=0 ;;\n"
                  f"*) echo '{red}' > $report; code=1 ;; esac\necho \"Verification report: $report\"\nexit $code\n")
        (self.repo / "verify.sh").write_text(script, encoding="utf-8")
        (self.repo / "verify.sh").chmod(0o755)
        cfg = 'project = "demo"\n[checks]\nverify = "verify.sh"\nfast = ["unit"]\n'
        sha = self._commit({".lanefather.toml": cfg, "verify.sh": script}, "feat")
        self.assertEqual(self.run_cli("promote", sha).returncode, 0)
        for old in (calls, argv):
            old.unlink()
        self._let_full_runs_go()
        ran = self.run_cli("full", "run")
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertEqual(argv.read_text(encoding="utf-8").splitlines(),
                         ["--keep-going --jobs 2", "--checks e2e:a,e2e:b --keep-going --no-reuse --jobs 2"])
        rows = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]
        runs = [row["args"] for row in rows if row["command"] == "run"]
        self.assertEqual(len(runs), 2)
        for run in runs:
            self.assertEqual((run[run.index("-n") + 1], run[run.index("--priority") + 1]), ("2", "batch"))
            self.assertIn("--yieldable", run)
        self.assertEqual(self._full_run()["result"]["status"], "unstable")
        self.assertFalse(self._has_full_stamp(sha))

    def test_full_run_leases_the_fewest_slots_its_gate_would(self) -> None:
        calls, bin_dir, script = self.tmp / "calls.jsonl", self.tmp / "fake", "#!/bin/sh\n"
        bin_dir.mkdir()
        shutil.copy(PACKAGE / "tests" / "fixtures" / "slotfather", bin_dir / "slotfather")
        self.env.update(PATH=f"{bin_dir}{os.pathsep}{self.env['PATH']}", FAKE_SLOTFATHER_LOG=str(calls))
        _git(self.repo, "checkout", "dev")
        (self.repo / "verify.sh").write_text(script, encoding="utf-8")
        (self.repo / "verify.sh").chmod(0o755)
        self._let_full_runs_go()
        for config_text, slot_range, asked in (
            ("slots = 1\n", "1", "1"),
            ("slots = 1\n", "", "1"),
            ("slots = 3\n", "1", "2"),
            ("slots = 3\n", "", "2"),
            ('[checks.min_slots]\n"verify:unit" = 3\n', "1", "3"),
        ):
            with self.subTest(config=config_text, slot_range=slot_range):
                self.env["FAKE_SLOTFATHER_RANGE"] = slot_range
                self._commit({".lanefather.toml": f'project = "demo"\n[checks]\nverify = "verify.sh"\n{config_text}',
                              "verify.sh": script, "nonce": str(time.monotonic_ns())}, "full run slots")
                _git(self.repo, "push", "-q", "origin", "dev")
                calls.unlink(missing_ok=True)
                ran = self.run_cli("full", "run")
                self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
                rows = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]
                runs = [row["args"] for row in rows if row["command"] == "run"]
                self.assertEqual([run[run.index("-n") + 1] for run in runs], [asked])

    def test_an_unreadable_full_run_state_holds_a_promote_and_is_shown(self) -> None:
        sha = self._fast_repo()
        self.assertEqual(self.run_cli("promote", sha).returncode, 0)
        result: dict[str, Any] = {"status": "grey", "sha": sha, "tree": sha, "at": "", "failed_checks": [], "last_green": None,
                  "commits": [], "log": None, "taken_by": None, "taken_at": None}
        for text in ("{", '{"v": 2}', '{"v": 1, "promotes": [{"sha": 1, "pid": 2}]}',
                     json.dumps({"v": 1, "promotes": [], "result": result})):
            with self.subTest(text=text):
                (self.repo / ".git" / "full-run.json").write_text(text, encoding="utf-8")
                held = self.run_cli("promote", self._commit({"app.py": text}, "next"))
                self.assertEqual(held.returncode, 1, held.stdout)
                self.assertIn("cannot read the state of the full run", held.stderr)
                self.assertIn("full-run.json", self._full_run()["error"])

    def test_short_gate_of_a_verify_script_runs_its_suites_and_is_not_its_full_run(self) -> None:
        _git(self.repo, "checkout", "dev")
        script = f'#!/bin/sh\necho "$@" >> {shlex.quote(str(self.tmp / "argv.txt"))}\n'
        (self.repo / "verify.sh").write_text(script, encoding="utf-8")
        (self.repo / "verify.sh").chmod(0o755)
        cfg = 'project = "demo"\n[checks]\nverify = "verify.sh"\nfast = ["verify", "docs"]\n'
        sha = self._commit({".lanefather.toml": cfg, "verify.sh": script}, "feat")
        for args, full in (((), False), (("--ship",), True)):
            res = self.run_cli("promote", sha, *args)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual(self._has_full_stamp(sha), full)
        self.assertEqual((self.tmp / "argv.txt").read_text(encoding="utf-8").splitlines(),
                         ["--suites verify,docs --keep-going --jobs 2", "--keep-going --jobs 2"])

    def test_full_stamp_of_another_platform_opens_dev_but_not_main(self) -> None:
        for fast in ('fast = ["types"]\n', ""):
            with self.subTest(fast=fast):
                sha = self._fast_repo(fast + f"# {time.monotonic_ns()}\n")
                tree = _git(self.repo, "rev-parse", f"{sha}^{{tree}}")
                (self.repo / ".git" / "verified-trees").write_text(
                    f"{tree} {sha} 2027-01-02T00:00:00Z plan9-mips\n", encoding="utf-8")
                self.assertFalse(self._has_full_stamp(sha))
                self.assertEqual(self.run_cli("promote", sha).returncode, 0)
                self.assertEqual(self._ran(), [])
                self.assertEqual(self.run_cli("promote", sha, "--ship").returncode, 0)
                self.assertEqual(sorted(self._ran()), ["browser", "install", "types"])
                self.assertTrue(self._has_full_stamp(sha))

    def test_ship_of_a_commit_dev_has_passed_moves_main_alone(self) -> None:
        older = self._fast_repo()
        self.assertEqual(self.run_cli("promote", older).returncode, 0)
        newer = self._commit({"app.py": "x = 2\n"}, "newer")
        self.assertEqual(self.run_cli("promote", newer).returncode, 0)
        self._ran()

        ship = self.run_cli("promote", older, "--ship", "--json")
        self.assertEqual(ship.returncode, 0, ship.stdout + ship.stderr)
        self.assertEqual(json.loads(ship.stdout)["branches"], ["main"])
        self.assertEqual(sorted(self._ran()), ["browser", "install", "types"])
        self.assertEqual((self._remote_dev(), self._remote_main()), (newer, older))
        self.assertEqual(_git(self.repo, "rev-parse", "dev", "main").split(), [newer, older])

        # Main never goes back, and dev alone is still not moved to a commit it has passed.
        self.assertEqual(self.run_cli("promote", newer, "--ship").returncode, 0)
        for args in (("--ship",), ()):
            back = self.run_cli("promote", older, *args)
            self.assertEqual(back.returncode, 1, back.stdout)
            self.assertIn("is not a fast-forward of", back.stderr)
        self.assertEqual((self._remote_dev(), self._remote_main()), (newer, newer))

    def test_ship_of_a_passed_commit_does_not_depend_on_the_config_of_the_checkout(self) -> None:
        for fast in ('fast = ["types"]\n', ""):
            with self.subTest(fast=fast):
                older = self._fast_repo(fast + f"# {time.monotonic_ns()}\n")
                self.assertEqual(self.run_cli("promote", older).returncode, 0)
                newer = self._commit({"app.py": f"{time.monotonic_ns()}\n"}, "newer")
                self.assertEqual(self.run_cli("promote", newer).returncode, 0)
                _git(self.repo, "checkout", "main")
                ship = self.run_cli("promote", older, "--ship")
                self.assertEqual(ship.returncode, 0, ship.stdout + ship.stderr)
                self.assertEqual((self._remote_dev(), self._remote_main()), (newer, older))

    def _ship_held_at_its_gate(self, sha: str, meanwhile: Callable[[], None]) -> tuple[int, str]:
        """Ship `sha`, do `meanwhile` once it has come to its batch gate, and let it finish: exit code and output."""
        store = state.Store(config.Config(state_dir=str(self.state)), directory=self.state)
        with store.locked(f"promote-{sha[:10]}"):
            proc = subprocess.Popen([sys.executable, "-m", "lanefather", "promote", sha, "--ship"], cwd=self.repo,
                                    env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.addCleanup(proc.communicate)
            self.addCleanup(proc.kill)
            assert proc.stdout is not None
            self.assertTrue(select.select([proc.stdout], [], [], 15.0)[0], "the ship did not wait for the lock")
            self.assertIn("waiting for another promote", proc.stdout.readline())
            meanwhile()
        out, err = proc.communicate(timeout=30)
        return proc.returncode, out + err

    def test_ship_that_waited_for_a_short_gate_of_its_commit_still_runs_the_full_one(self) -> None:
        sha = self._fast_repo()

        def short_stamp() -> None:
            stamped = self.run_cli("stamp", "record", sha, "--file", config.FAST_STAMP_FILE)
            self.assertEqual(stamped.returncode, 0, stamped.stderr)

        code, output = self._ship_held_at_its_gate(sha, short_stamp)
        self.assertEqual(code, 0, output)
        self.assertEqual(sorted(self._ran()), ["browser", "install", "types"])

    def test_dev_moving_on_during_a_ship_leaves_main_to_it_and_a_rewritten_dev_stops_it(self) -> None:
        sha = self._fast_repo()
        self.assertEqual(self.run_cli("promote", sha).returncode, 0)
        child = self._commit({"app.py": "x = 2\n"}, "child")
        code, output = self._ship_held_at_its_gate(
            sha, lambda: self.assertEqual(self.run_cli("promote", child).returncode, 0))
        self.assertEqual(code, 0, output)
        self.assertIn(f"promoted {sha[:10]} to origin (main)", output)
        self.assertEqual((self._remote_dev(), self._remote_main()), (child, sha))
        self.assertEqual(_git(self.repo, "rev-parse", "dev", "main").split(), [child, sha])

        tip = self._commit({"app.py": "x = 3\n"}, "tip")
        fork = _git(self.repo, "commit-tree", "-p", child, "-m", "fork", f"{child}^{{tree}}")
        code, output = self._ship_held_at_its_gate(
            tip, lambda: self.assertEqual(_git(self.repo, "push", "origin", f"{fork}:refs/heads/dev"), ""))
        self.assertEqual(code, 1, output)
        self.assertIn("is not a fast-forward of origin/dev", output)
        self.assertEqual((self._remote_dev(), self._remote_main()), (fork, sha))

    def test_ship_keeps_unpushed_work_on_local_dev(self) -> None:
        """Local dev is ahead: main may take what the remote dev has, and nothing it lacks."""
        sha = self._fast_repo()
        self._commit({"app.py": "x = 2\n"}, "unpushed")
        refused = self.run_cli("promote", sha, "--ship")
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn("has commits not in", refused.stderr)
        self.assertNotEqual(self._remote_main(), sha)

        _git(self.repo, "push", "--no-verify", "origin", f"{sha}:refs/heads/dev")
        ship = self.run_cli("promote", sha, "--ship")
        self.assertEqual(ship.returncode, 0, ship.stdout + ship.stderr)
        self.assertEqual((self._remote_dev(), self._remote_main()), (sha, sha))

    def test_a_verify_script_cannot_stamp_its_short_run(self) -> None:
        _git(self.repo, "checkout", "dev")
        cfg = 'project = "demo"\n[checks]\nverify = "verify.sh"\nfast = ["verify"]\n'
        record = f"{shlex.quote(sys.executable)} -m lanefather stamp"
        for name, command in (("record", f"{record} record HEAD"),
                              ("finish", f'{record} finish "$({record} start)"'),
                              ("short ledger", f"{record} record HEAD --file {config.FAST_STAMP_FILE}")):
            for handled, code in (("", 1), (" || true", 0)):
                with self.subTest(name=name, handled=handled):
                    script = f"#!/bin/sh\n{command}{handled}\n"
                    (self.repo / "verify.sh").write_text(script, encoding="utf-8")
                    (self.repo / "verify.sh").chmod(0o755)
                    sha = self._commit({".lanefather.toml": cfg, "verify.sh": script}, "script")
                    res = self.run_cli("promote", sha, "--no-push")
                    self.assertEqual(res.returncode, code, res.stdout + res.stderr)
                    self.assertFalse(self._has_full_stamp(sha))
                    # Only a green run is stamped, and by the gate.
                    short = self.run_cli("stamp", "check", sha, "--file", config.FAST_STAMP_FILE)
                    self.assertEqual(short.returncode, code)

    def test_a_short_run_may_stamp_another_repository(self) -> None:
        """A suite that tests stamping does so in repositories of its own."""
        other, _ = _init_repo_with_remote(self.tmp / "other")
        _git(self.repo, "checkout", "dev")
        script = f"#!/bin/sh\ncd {shlex.quote(str(other))} && {shlex.quote(sys.executable)} -m lanefather stamp record\n"
        (self.repo / "verify.sh").write_text(script, encoding="utf-8")
        (self.repo / "verify.sh").chmod(0o755)
        cfg = 'project = "demo"\n[checks]\nverify = "verify.sh"\nfast = ["verify"]\n'
        res = self.run_cli("promote", self._commit({".lanefather.toml": cfg, "verify.sh": script}, "x"), "--no-push")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertTrue((other / ".git" / "verified-trees").exists())

    def test_short_stamp_counts_only_while_the_commit_has_a_short_gate(self) -> None:
        sha = self._fast_repo(fast="")
        self.assertEqual(self.run_cli("stamp", "record", sha, "--file", config.FAST_STAMP_FILE).returncode, 0)
        res = self.run_cli("promote", sha)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(sorted(self._ran()), ["browser", "install", "types"])

    def test_fast_without_a_verifier_is_red_and_stamps_nothing(self) -> None:
        _git(self.repo, "checkout", "dev")
        sha = self._commit({".lanefather.toml": '[checks]\nfast = ["types"]\n'}, "no verifier")
        for args in ((), ("--ship",)):
            with self.subTest(args=args):
                res = self.run_cli("promote", sha, "--no-push", *args)
                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                self.assertIn("verify command not found", res.stderr)
                self.assertFalse(self._has_full_stamp(sha))

    def test_a_repository_with_one_promoted_branch_runs_the_full_gate(self) -> None:
        sha = self._fast_repo('fast = ["types"]\n[promote]\nbranches = ["main"]\n')
        self.assertEqual(self.run_cli("promote", sha).returncode, 0)
        self.assertEqual(sorted(self._ran()), ["browser", "install", "types"])
        self.assertEqual(self._remote_main(), sha)
        self.assertFalse((self.repo / ".git" / "full-run.json").exists())

    def _slot_gate(self, *args: str, config_text: str = "", **fake: str) -> tuple[list[str], str, dict[str, object]]:
        """Promote a commit with a custom verifier through the fake queue: the slots each `slotfather run` asked for,
        the `--jobs` the verifier got, and the details of the `gate.finished` event."""
        seen, calls = self.tmp / "jobs.txt", self.tmp / "calls.jsonl"
        for stale in (seen, calls, Path(self.env["LANEFATHER_EVENTS"])):
            stale.unlink(missing_ok=True)
        bin_dir = self.tmp / "fake"
        bin_dir.mkdir(exist_ok=True)
        shutil.copy(PACKAGE / "tests" / "fixtures" / "slotfather", bin_dir / "slotfather")
        self.env["PATH"] = f"{bin_dir}{os.pathsep}{self.env['PATH']}"
        self.env = {k: v for k, v in self.env.items() if not k.startswith("FAKE_SLOTFATHER_")}
        self.env.update({f"FAKE_SLOTFATHER_{key}": value for key, value in fake.items()}, FAKE_SLOTFATHER_LOG=str(calls))
        script = f'#!/bin/sh\necho "$@" > {shlex.quote(str(seen))}\n'
        (self.repo / "verify.sh").write_text(script, encoding="utf-8")
        (self.repo / "verify.sh").chmod(0o755)
        sha = self._commit({".lanefather.toml": f'project = "demo"\n[checks]\nverify = "verify.sh"\n{config_text}',
                            "verify.sh": script, "nonce": str(time.monotonic_ns())}, "gate slots")
        res = self.run_cli("promote", sha, "--no-push", *args)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.gate_output = res.stdout
        rows = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()] if calls.exists() else []
        runs = [row["args"] for row in rows if row["command"] == "run"]
        for run in runs:
            self.assertEqual(run[run.index("--priority") + 1], "interactive")
            self.assertNotIn("--yieldable", run)
        events = [json.loads(line) for line in Path(self.env["LANEFATHER_EVENTS"]).read_text("utf-8").splitlines()]
        details = [event["details"] for event in events if event.get("kind") == "gate.finished"]
        self.assertEqual(len(details), 1)
        return [run[run.index("-n") + 1] for run in runs], seen.read_text(encoding="utf-8").strip(), details[0]

    def test_batch_gate_takes_the_free_slots_and_hands_the_verifier_what_it_got(self) -> None:
        _git(self.repo, "checkout", "dev")
        floor = '[checks.min_slots]\n"verify:unit" = {}\n'
        cases: list[tuple[str, tuple[str, ...], str, dict[str, str], str, int]] = [
            ("idle", (), "", {"RANGE": "1"}, "2-4", 4),
            ("two slots held", (), "", {"RANGE": "1", "HELD": "2"}, "2-4", 2),
            ("--slots pins", ("--slots", "3"), "", {"RANGE": "1"}, "3", 3),
            ("[checks] slots is the most", (), "slots = 3\n", {"RANGE": "1"}, "2-3", 3),
            ("[checks] slots = 1", (), "slots = 1\n", {"RANGE": "1"}, "1", 1),
            ("no slot-range", (), "", {}, "2", 2),
            ("[checks.min_slots] raises the fewest", (), floor.format(3), {"RANGE": "1", "HELD": "2"}, "3-4", 3),
            ("[checks.min_slots] above 4", (), floor.format(5), {"RANGE": "1", "TOTAL": "8"}, "5", 5),
            ("[checks.min_slots] without slot-range", (), floor.format(3), {}, "3", 3),
            ("[checks.min_slots] above the machine", (), floor.format(5), {"RANGE": "1"}, "4", 4),
            ("[checks.min_slots] above the machine without slot-range", (), floor.format(5), {}, "4", 4),
            ("[checks] slots above the machine", (), "slots = 6\n", {"RANGE": "1"}, "2-4", 4),
            ("a machine of one slot", (), "", {"RANGE": "1", "TOTAL": "1"}, "1", 1),
            ("a Slotfather that does not tell its total", (), floor.format(5), {"RANGE": "1", "SLOTS_FAIL": "1"}, "5", 4),
            ("--slots below [checks.min_slots]", ("--slots", "1"), floor.format(3), {"RANGE": "1"}, "1", 1),
        ]
        for name, args, config_text, fake, asked, granted in cases:
            with self.subTest(case=name):
                runs, argv, details = self._slot_gate(*args, config_text=config_text, **fake)
                self.assertEqual(runs, [asked])
                self.assertEqual(argv, f"--keep-going --jobs {granted}")
                self.assertEqual(details["jobs"], granted)

    def test_promote_names_the_floor_that_takes_the_whole_machine(self) -> None:
        _git(self.repo, "checkout", "dev")
        floors = '[checks.min_slots]\n"verify:lint" = 1\n"verify:unit" = {}\n'
        cases: list[tuple[str, tuple[str, ...], int, dict[str, str], int | None]] = [
            ("all of 4", (), 4, {}, 4),
            ("more than the machine has", (), 6, {}, 4),
            ("one slot is left", (), 3, {}, None),
            ("a machine of two", (), 2, {"TOTAL": "2"}, None),
            ("--slots overrides the floor", ("--slots", "1"), 4, {}, None),
            ("the total is unknown", (), 4, {"SLOTS_FAIL": "1"}, None),
            ("an outer lease waits for nothing", (), 4, {"SLOTFATHER_LEASE": "outer", "SLOTFATHER_SLOTS": "4"}, None),
        ]
        clean = dict(self.env)
        for name, args, floor, settings, total in cases:
            with self.subTest(case=name):
                self.env = {**clean, **{key: value for key, value in settings.items() if key.startswith("SLOTFATHER_")}}
                fake = {key: value for key, value in settings.items() if not key.startswith("SLOTFATHER_")}
                self._slot_gate(*args, config_text=floors.format(floor), RANGE="1", **fake)
                said = [line for line in self.gate_output.splitlines() if "min_slots" in line]
                self.assertEqual(said, [] if total is None else [
                    f'lane: [checks.min_slots] "verify:unit" = {floor} takes all {total} slots of this machine: '
                    "the batch gate starts only when nothing else holds one",
                ])

    def test_batch_gate_under_an_outer_lease_runs_with_the_slots_it_holds(self) -> None:
        _git(self.repo, "checkout", "dev")
        clean = dict(self.env)
        for name, held, granted in (
            ("slots", {"SLOTFATHER_LEASE": "outer", "SLOTFATHER_SLOTS": "3", "SLOTFATHER_COUNT": "4"}, 3),
            ("count alone", {"SLOTFATHER_LEASE": "outer", "SLOTFATHER_COUNT": "3"}, 3),
            ("slots is no number", {"SLOTFATHER_LEASE": "outer", "SLOTFATHER_SLOTS": "all", "SLOTFATHER_COUNT": "3"}, 3),
            ("slots is zero", {"SLOTFATHER_LEASE": "outer", "SLOTFATHER_SLOTS": "0"}, 2),
        ):
            with self.subTest(case=name):
                self.env = {**clean, **held}
                runs, argv, details = self._slot_gate(RANGE="1")
                self.assertEqual(runs, [])
                self.assertEqual(argv, f"--keep-going --jobs {granted}")
                self.assertEqual(details["jobs"], granted)

    def test_batch_gate_ignores_slots_left_in_the_environment_without_a_lease(self) -> None:
        _git(self.repo, "checkout", "dev")
        self.env["SLOTFATHER_SLOTS"] = "4"
        runs, argv, _ = self._slot_gate(RANGE="1", BYPASS="1")
        self.assertEqual(runs, ["2-4"])
        # The fake, as SLOTFATHER_POLICY=bypass, hands out no lease: the fewest slots is what the gate may count on.
        self.assertEqual(argv, "--keep-going --jobs 2")

    def test_batch_gate_reads_the_slots_of_the_promoted_commit(self) -> None:
        _git(self.repo, "checkout", "dev")
        runs, _, _ = self._slot_gate(config_text="slots = 3\n", RANGE="1")
        self.assertEqual(runs, ["2-3"])
        promoted = _git(self.repo, "rev-parse", "HEAD")
        self._commit({".lanefather.toml": 'project = "demo"\n[checks]\nverify = "verify.sh"\nslots = 1\n'}, "checkout")
        calls = self.tmp / "calls.jsonl"
        calls.unlink()
        (self.repo / ".git" / "verified-trees").unlink()  # the first gate stamped the tree
        res = self.run_cli("promote", promoted, "--no-push")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        rows = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]
        (run,) = [row["args"] for row in rows if row["command"] == "run"]
        self.assertEqual(run[run.index("-n") + 1], "2-3")

    def test_batch_gate_gives_up_after_the_wait_of_the_slot_environment(self) -> None:
        _git(self.repo, "checkout", "dev")
        self.env["DEMO_SLOT_WAIT"] = "45"
        self._slot_gate(config_text='slot_env = "DEMO_SLOT"\n', RANGE="1")
        rows = [json.loads(line) for line in (self.tmp / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
        (run,) = [row["args"] for row in rows if row["command"] == "run"]
        self.assertEqual(run[run.index("--wait") + 1], "45")

        self.env["FAKE_SLOTFATHER_BUSY"] = "1"
        res = self.run_cli("promote", self._commit({"app.py": "2\n"}, "busy"), "--no-push")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("within 45 s (DEMO_SLOT_WAIT); nothing was verified", res.stderr)

    def _stoppable(self, name: str) -> tuple[str, Path, Path, Path]:
        """A Python program that runs until SIGTERM and then drains until it may go: its source, and the files it makes
        when it runs, drains and has ended, where removing `drains` lets it go."""
        runs, drains, ended = (self.tmp / f"{name}-{what}" for what in ("runs", "drains", "ended"))
        source = (
            "#!/usr/bin/env python3\nimport pathlib, signal, sys, time\n"
            f"runs, drains, ended = map(pathlib.Path, {[str(runs), str(drains), str(ended)]!r})\n"
            "def stop(*_):\n"
            "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "    drains.touch()\n"
            "    while drains.exists():\n        time.sleep(0.02)\n"
            "    ended.touch()\n    sys.exit(1)\n"
            "signal.signal(signal.SIGTERM, stop)\nsignal.signal(signal.SIGALRM, signal.SIG_DFL)\nsignal.alarm(60)\n"
            "runs.touch()\nwhile True:\n    signal.pause()\n")
        return source, runs, drains, ended

    def _wait_for(self, path: Path, why: str) -> None:
        deadline = time.monotonic() + 30
        while not path.exists():
            self.assertLess(time.monotonic(), deadline, why)
            time.sleep(0.02)

    def _terminate(self, command: str, sha: str, *args: str, program: tuple[str, Path, Path, Path]) -> None:
        """Run `command`, stop it twice while its verifier runs and drains, and see it wait for the verifier to end and
        leave no worktree behind."""
        _, runs, drains, ended = program
        temp = self.tmp / "temp"
        temp.mkdir()
        proc = subprocess.Popen([sys.executable, "-m", "lanefather", command, sha, *args], cwd=self.repo,
                                env={**self.env, "TMPDIR": str(temp)}, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        self._wait_for(runs, "the verifier did not start")
        proc.terminate()
        self._wait_for(drains, "the verifier was not asked to stop")
        proc.terminate()
        drains.unlink()
        self.assertEqual(proc.wait(timeout=30), 128 + signal.SIGTERM)
        self.assertTrue(ended.exists(), "the verifier outlived the command that started it")
        self.assertEqual(len(_git(self.repo, "worktree", "list").splitlines()), 1)
        self.assertEqual(list(temp.glob("lanefather-perf-*")), [])

    def _custom_gate(self, script: str) -> str:
        _git(self.repo, "checkout", "dev")
        (self.repo / "verify.sh").write_text(script, encoding="utf-8")
        (self.repo / "verify.sh").chmod(0o755)
        return self._commit({".lanefather.toml": 'project = "demo"\n[checks]\nverify = "verify.sh"\n',
                             "verify.sh": script}, "stoppable gate")

    def test_terminated_promote_stops_the_verifier_its_lease_runs(self) -> None:
        program = self._stoppable("verifier")
        bin_dir = self.tmp / "fake"
        bin_dir.mkdir()
        # Like the real one, this slotfather runs its command in a session of its own and forwards SIGTERM to it.
        (bin_dir / "slotfather").write_text(
            "#!/usr/bin/env python3\nimport os, signal, subprocess, sys\n"
            "if sys.argv[1] != 'run':\n    sys.exit(1)\n"
            "signal.signal(signal.SIGTERM, lambda *_: os.killpg(child.pid, signal.SIGTERM))\n"
            "child = subprocess.Popen(sys.argv[sys.argv.index('--') + 1:], start_new_session=True)\n"
            "sys.exit(child.wait())\n", encoding="utf-8")
        (bin_dir / "slotfather").chmod(0o755)
        self.env["PATH"] = f"{bin_dir}{os.pathsep}{self.env['PATH']}"
        self._terminate("promote", self._custom_gate(program[0]), "--no-push", program=program)

    def test_terminated_promote_under_an_outer_lease_stops_what_a_script_started(self) -> None:
        program = self._stoppable("child")
        child = self.tmp / "child.py"
        child.write_text(program[0], encoding="utf-8")
        self.env.update(SLOTFATHER_LEASE="outer", SLOTFATHER_SLOTS="2")
        sha = self._custom_gate(f"#!/bin/sh\npython3 {shlex.quote(str(child))}\nexit $?\n")
        self._terminate("promote", sha, "--no-push", program=program)

    def test_terminated_perf_stops_its_steps_and_removes_its_worktree(self) -> None:
        program = self._stoppable("perf")
        _git(self.repo, "checkout", "dev")
        sha = self._commit({"perf.py": program[0], ".lanefather.toml": 'project = "demo"\n[[checks.steps]]\n'
                            'name = "speed"\nsuite = "perf"\ncommand = ["python3", "perf.py"]\n'}, "perf")
        self._terminate("perf", sha, program=program)


if __name__ == "__main__":
    unittest.main()
