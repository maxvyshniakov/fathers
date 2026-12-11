"""Tests for managed Git hooks (`lanefather.hooks`, fathers#303)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

from support import run_in_process_streams

from lanefather import config, hooks, slots, stamp


def _hermetic_env(tmp: Path, state_dir: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("LANEFATHER_", "STRAYLIGHT_", "SLOTFATHER_", "GIT_"))
    }
    path_dirs = [d for d in env.get("PATH", "").split(os.pathsep) if d and not (Path(d) / "slotfather").is_file()]
    py_dir = str(Path(sys.executable).parent)
    if py_dir not in path_dirs:
        path_dirs.insert(0, py_dir)
    env["PATH"] = os.pathsep.join(path_dirs)
    env.update(
        LANEFATHER_STATE=str(state_dir),
        LANEFATHER_REGISTRY=str(tmp / "projects.json"),
        LANEFATHER_EVENTS=str(tmp / "events.jsonl"),
        LANEFATHER_SETTINGS=str(tmp / "settings.json"),
    )
    return env


def _git(cwd: Path, env: dict[str, str], *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


class HooksTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lanefather-hooks-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.state_dir = self.tmp / "state"
        self.state_dir.mkdir()
        self.env = _hermetic_env(self.tmp, self.state_dir)
        patcher = mock.patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        _git(self.repo, self.env, "init", "-q", "-b", "dev")
        _git(self.repo, self.env, "config", "user.name", "Test")
        _git(self.repo, self.env, "config", "user.email", "test@example.com")

    def write_files(self, files: dict[str, str], message: str = "commit") -> str:
        for rel, content in files.items():
            dest = self.repo / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(textwrap.dedent(content), encoding="utf-8")
        _git(self.repo, self.env, "add", "-A")
        _git(self.repo, self.env, "commit", "-q", "-m", message)
        return _git(self.repo, self.env, "rev-parse", "HEAD")

    def test_sync_check_install_unmanaged_refusal_and_path_confinement(self) -> None:
        self.write_files(
            {
                ".lanefather.toml": """\
                    project = "hook-demo"
                    [[checks.steps]]
                    name = "ok"
                    command = ["python3", "-c", "pass"]
                    """,
            },
            "init",
        )
        # --check reports drift and writes zero files.
        code_chk, out_chk, _err_chk = run_in_process_streams(["hooks", "sync", "--check", "--json"], self.repo, self.env)
        self.assertEqual(code_chk, 1)
        data_chk = json.loads(out_chk)
        self.assertFalse(data_chk["ok"])
        self.assertFalse((self.repo / ".githooks").exists())

        # install writes both hooks executable, reports ok=True, and configures core.hooksPath.
        code_ins, out_ins, err_ins = run_in_process_streams(["hooks", "install", "--json"], self.repo, self.env)
        self.assertEqual(code_ins, 0, err_ins)
        data_ins = json.loads(out_ins)
        self.assertTrue(data_ins["ok"])
        self.assertEqual(data_ins["hooks_path_configured"], ".githooks")
        self.assertEqual(_git(self.repo, self.env, "config", "core.hooksPath"), ".githooks")
        ref_tx = self.repo / ".githooks" / "reference-transaction"
        pre_push = self.repo / ".githooks" / "pre-push"
        self.assertTrue(ref_tx.is_file())
        self.assertTrue(pre_push.is_file())
        self.assertTrue(bool(ref_tx.stat().st_mode & stat.S_IXUSR))
        self.assertTrue(bool(pre_push.stat().st_mode & stat.S_IXUSR))
        self.assertIn(hooks.MANAGED_MARKER, pre_push.read_text(encoding="utf-8"))

        # Subsequent --check is green.
        code_ok, out_ok, _err_ok = run_in_process_streams(["hooks", "sync", "--check", "--json"], self.repo, self.env)
        self.assertEqual(code_ok, 0)
        self.assertTrue(json.loads(out_ok)["ok"])

        # Unmanaged pre-push hook is refused without --force, never overwritten.
        pre_push.write_text("#!/bin/sh\necho custom\n", encoding="utf-8")
        code_ref, _out_ref, err_ref = run_in_process_streams(["hooks", "sync"], self.repo, self.env)
        self.assertEqual(code_ref, 1)
        self.assertIn("--force", err_ref)
        self.assertIn("echo custom", pre_push.read_text(encoding="utf-8"))

        # --force overwrites unmanaged hook and removes obsolete package-kit lane-check shim.
        shim = self.repo / ".githooks" / "lane-check"
        shim.write_text(f"#!/bin/sh\n{hooks.PACKAGE_KIT_MARKER}\nexec bun run verify\n", encoding="utf-8")
        code_f, out_f, err_f = run_in_process_streams(["hooks", "sync", "--force", "--json"], self.repo, self.env)
        self.assertEqual(code_f, 0, err_f)
        data_f = json.loads(out_f)
        self.assertTrue(data_f["ok"])
        self.assertIn(".githooks/lane-check", data_f["removed"])
        self.assertFalse(shim.exists())
        self.assertIn(hooks.MANAGED_MARKER, pre_push.read_text(encoding="utf-8"))

        # Traversal pre_push_hook is refused and never writes outside the repo.
        (self.repo / ".lanefather.toml").write_text('[gate]\npre_push_hook = "../escape/pre-push"\n', encoding="utf-8")
        code_esc, _out_esc, err_esc = run_in_process_streams(["hooks", "sync"], self.repo, self.env)
        self.assertEqual(code_esc, 1)
        self.assertIn("repo-relative", err_esc)
        self.assertFalse((self.tmp / "escape").exists())

    def test_pre_push_clean_worktree_ignores_dirty_files_runs_prepare_and_cleans_up_on_failure(self) -> None:
        prep_marker = self.tmp / "prepare-ran.txt"
        self.write_files(
            {
                ".lanefather.toml": f"""\
                    project = "prepush-demo"
                    [checks]
                    prepare = ["{sys.executable}", "-c", "import pathlib; pathlib.Path({str(prep_marker)!r}).write_text('yes')"]

                    [[checks.steps]]
                    name = "check-clean"
                    command = ["{sys.executable}", "-c", "import pathlib, sys; sys.exit(0 if pathlib.Path('src/ok.txt').read_text().strip() == 'committed' else 1)"]
                    inputs = ["src/**"]

                    [[checks.steps]]
                    name = "other-step"
                    command = ["{sys.executable}", "-c", "import sys; sys.exit(1)"]
                    inputs = ["other/**"]
                    """,
                "src/ok.txt": "committed\n",
                "other/a.txt": "a\n",
            },
            "base commit",
        )
        # Set up origin/dev so feature-branch push exercises the --changed path (skipping other-step).
        base_sha = _git(self.repo, self.env, "rev-parse", "HEAD")
        _git(self.repo, self.env, "update-ref", "refs/remotes/origin/dev", base_sha)

        # Feature branch modifying only src/ok.txt (still 'committed') -> --changed selects only check-clean, passes!
        _git(self.repo, self.env, "checkout", "-q", "-b", "feat/x")
        feat_sha = self.write_files({"src/ok.txt": "committed\n\n"}, "feat commit")
        # Dirty working tree would fail check-clean if pre-push did not run in a detached clean worktree.
        (self.repo / "src" / "ok.txt").write_text("DIRTY\n", encoding="utf-8")

        cfg = config.load(self.repo / ".lanefather.toml")
        stdin_feat = f"refs/heads/feat/x {feat_sha} refs/heads/feat/x {'0' * 40}\n"
        with mock.patch.object(slots, "command", return_value=None):
            rc_feat = hooks.run_pre_push(stdin_feat, ["origin", "file:///tmp/remote"], cfg, cwd=self.repo, env=self.env)
        self.assertEqual(rc_feat, 0)
        self.assertTrue(prep_marker.is_file())

        # Full push to promoted branch dev stamps the tree when all steps pass.
        _git(self.repo, self.env, "checkout", "-q", "-f", "dev")
        good_sha = self.write_files(
            {
                ".lanefather.toml": f"""\
                    project = "prepush-demo"
                    [checks]
                    prepare = ["{sys.executable}", "-c", "import pathlib; pathlib.Path({str(prep_marker)!r}).write_text('yes')"]

                    [[checks.steps]]
                    name = "check-clean"
                    command = ["{sys.executable}", "-c", "import pathlib, sys; sys.exit(0 if pathlib.Path('src/ok.txt').read_text().strip() == 'committed' else 1)"]
                    inputs = ["src/**"]
                    """,
                "src/ok.txt": "committed\n",
            },
            "good dev commit",
        )
        cfg = config.load(self.repo / ".lanefather.toml")
        stdin_good = f"refs/heads/dev {good_sha} refs/heads/dev {'0' * 40}\n"
        with mock.patch.object(slots, "command", return_value=None):
            rc = hooks.run_pre_push(stdin_good, ["origin", "file:///tmp/remote"], cfg, cwd=self.repo, env=self.env)
        self.assertEqual(rc, 0)
        common = _git(self.repo, self.env, "rev-parse", "--path-format=absolute", "--git-common-dir")
        self.assertTrue(stamp.check_tree(str(self.repo), common, good_sha).verified)

        # Second push of the same stamped SHA takes the zero-lease fast path without creating a worktree.
        prep_marker.unlink()
        with mock.patch.object(slots, "command", return_value="/bin/slotfather") as slot_cmd:
            rc2 = hooks.run_pre_push(stdin_good, ["origin", "file:///tmp/remote"], cfg, cwd=self.repo, env=self.env)
        self.assertEqual(rc2, 0)
        self.assertFalse(prep_marker.exists(), "stamped fast path must not re-run prepare or worktree")
        slot_cmd.assert_not_called()

        # Failing commit cleans up its temporary worktree and admin entry.
        bad_sha = self.write_files({"src/ok.txt": "broken\n"}, "bad commit")
        stdin_bad = f"refs/heads/dev {bad_sha} refs/heads/dev {good_sha}\n"
        with mock.patch.object(slots, "command", return_value=None):
            rc_bad = hooks.run_pre_push(stdin_bad, ["origin", "file:///tmp/remote"], cfg, cwd=self.repo, env=self.env)
        self.assertEqual(rc_bad, 1)
        wt_admin = Path(common) / "worktrees"
        leftover = [p.name for p in wt_admin.iterdir()] if wt_admin.is_dir() else []
        self.assertEqual([n for n in leftover if n.startswith("lanefather-pre-push-")], [])

    def test_pre_push_verifies_markdown_named_as_source_and_skips_other_markdown(self) -> None:
        """fathers#308: the managed hook reads `[gate] md_source` like `stamp check` and promote."""
        marker = self.tmp / "verified.txt"
        base = self.write_files(
            {
                ".lanefather.toml": f"""\
                    [gate]
                    md_source = ["release-notes/**"]

                    [[checks.steps]]
                    name = "app"
                    command = ["{sys.executable}", "-c", "import pathlib; pathlib.Path({str(marker)!r}).write_text('yes')"]
                    """,
            },
            "base",
        )
        cfg = config.load(self.repo / ".lanefather.toml")
        common = _git(self.repo, self.env, "rev-parse", "--path-format=absolute", "--git-common-dir")
        stamp.add(common, _git(self.repo, self.env, "rev-parse", f"{base}^{{tree}}"), base)

        def push(sha: str) -> int:
            with mock.patch.object(slots, "command", return_value=None):
                return hooks.run_pre_push(
                    f"refs/heads/dev {sha} refs/heads/dev {base}\n", ["origin", "file:///remote"], cfg,
                    cwd=self.repo, env=self.env,
                )

        self.assertEqual(push(self.write_files({"docs/guide.md": "guide\n"}, "documentation")), 0)
        self.assertFalse(marker.exists(), "documentation Markdown reuses the stamp")
        self.assertEqual(push(self.write_files({"release-notes/1.0.0.md": "notes\n"}, "release notes")), 0)
        self.assertTrue(marker.exists(), "Markdown named as source is verified")

    def test_pre_push_lease_requests_min_slots_floor(self) -> None:
        fixture = Path(__file__).resolve().parent / "fixtures" / "sid-kit.lanefather.toml"
        sid_cfg = config.load(fixture)
        captured: list[tuple[int | str, dict[str, object] | None]] = []

        def fake_wrap(
            count: int | str,
            label: str,
            argv: list[str],
            *,
            priority: str = "normal",
            meta: dict[str, object] | None = None,
            **_kwargs: object,
        ) -> list[str]:
            del label, argv, priority
            captured.append((count, meta))
            return [sys.executable, "-c", "import sys; sys.stdin.read(); sys.exit(0)"]

        with (
            mock.patch.object(slots, "command", return_value="/usr/bin/slotfather"),
            mock.patch.object(slots, "leased", return_value=False),
            mock.patch.object(slots, "total", return_value=6),
            mock.patch.object(slots, "wrap", side_effect=fake_wrap),
        ):
            rc = hooks._lease_pre_push(self.repo, sid_cfg, "", ["origin", "url"], self.env)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(rc, 0)
        self.assertEqual(captured[-1], (4, {"phase": "pre-push", "min_slots": 4}))

        # Explicit [checks] slots = 6 above the 4 floor requests 6.
        cfg_six = config.parse(
            {
                "project": "sid-kit",
                "checks": {
                    "verify": "scripts/verify.mjs",
                    "slots": 6,
                    "min_slots": {"verify:unit%20tests": 4},
                },
            }
        )
        with (
            mock.patch.object(slots, "command", return_value="/usr/bin/slotfather"),
            mock.patch.object(slots, "leased", return_value=False),
            mock.patch.object(slots, "total", return_value=6),
            mock.patch.object(slots, "wrap", side_effect=fake_wrap),
        ):
            rc_six = hooks._lease_pre_push(self.repo, cfg_six, "", ["origin", "url"], self.env)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(rc_six, 0)
        self.assertEqual(captured[-1], (6, {"phase": "pre-push", "min_slots": 4}))

        # Machine with fewer slots than the floor clamps to machine capacity instead of queueing forever.
        with (
            mock.patch.object(slots, "command", return_value="/usr/bin/slotfather"),
            mock.patch.object(slots, "leased", return_value=False),
            mock.patch.object(slots, "total", return_value=3),
            mock.patch.object(slots, "wrap", side_effect=fake_wrap),
        ):
            rc_clamped = hooks._lease_pre_push(self.repo, sid_cfg, "", ["origin", "url"], self.env)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(rc_clamped, 0)
        self.assertEqual(captured[-1], (3, {"phase": "pre-push", "min_slots": 4}))


if __name__ == "__main__":
    unittest.main()
