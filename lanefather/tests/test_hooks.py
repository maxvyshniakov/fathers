"""Tests for managed Git hooks (`lanefather.hooks`, fathers#303)."""
from __future__ import annotations

import contextlib
import io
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

from support import path_without_slotfather, run_in_process_streams

from lanefather import config, hooks, slots, stamp


def _hermetic_env(tmp: Path, state_dir: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("LANEFATHER_", "STRAYLIGHT_", "SLOTFATHER_", "GIT_"))
    }
    env["PATH"] = path_without_slotfather(tmp, env.get("PATH", ""))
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


class HooksTestCase(unittest.TestCase):
    """A hermetic repository on `dev`; the test classes below share it."""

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


class HermeticPathTests(unittest.TestCase):
    def test_python_installed_beside_slotfather_does_not_bring_it_back(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lanefather-hooks-path-") as raw:
            tmp = Path(raw)
            shared = tmp / "local-bin"
            shared.mkdir()
            python = shared / "python3"
            python.symlink_to(sys.executable)
            live = shared / "slotfather"
            live.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            live.chmod(0o755)
            with (
                mock.patch.object(sys, "executable", str(python)),
                mock.patch.dict(os.environ, {"PATH": os.pathsep.join([str(shared), "/usr/bin", "/bin"])}),
            ):
                path = _hermetic_env(tmp, tmp / "state")["PATH"]
            self.assertIsNone(shutil.which("slotfather", path=path))
            found = shutil.which("python3", path=path)
            assert found is not None
            self.assertEqual(os.path.realpath(found), os.path.realpath(sys.executable))


class HooksTests(HooksTestCase):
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
            rc = hooks._lease_pre_push(  # pyright: ignore[reportPrivateUsage]
                self.repo, sid_cfg, "", ["origin", "url"], self.env, [sid_cfg], 0
            )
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
            rc_six = hooks._lease_pre_push(  # pyright: ignore[reportPrivateUsage]
                self.repo, cfg_six, "", ["origin", "url"], self.env, [cfg_six], 0
            )
        self.assertEqual(rc_six, 0)
        self.assertEqual(captured[-1], (6, {"phase": "pre-push", "min_slots": 4}))

        # Machine with fewer slots than the floor clamps to machine capacity instead of queueing forever.
        with (
            mock.patch.object(slots, "command", return_value="/usr/bin/slotfather"),
            mock.patch.object(slots, "leased", return_value=False),
            mock.patch.object(slots, "total", return_value=3),
            mock.patch.object(slots, "wrap", side_effect=fake_wrap),
        ):
            rc_clamped = hooks._lease_pre_push(  # pyright: ignore[reportPrivateUsage]
                self.repo, sid_cfg, "", ["origin", "url"], self.env, [sid_cfg], 0
            )
        self.assertEqual(rc_clamped, 0)
        self.assertEqual(captured[-1], (3, {"phase": "pre-push", "min_slots": 4}))


ZERO = "0" * 40


class PerPushStepTests(HooksTestCase):
    """fathers#330: a `per_push` step sees every commit a push adds, whatever the pushed tree or its stamp says."""

    # Fails on a commit of the range that adds the word, as a secret scanner does; notes each range it was given.
    SCAN = """\
        import os, pathlib, subprocess, sys
        with open(os.environ["SCAN_LOG"], "a") as log:
            print(os.environ["LANEFATHER_PUSH_BASE"], os.environ["LANEFATHER_PUSH_HEAD"], file=log)
        patch = subprocess.run(["git", "log", "-p", "--format=%H", os.environ["LANEFATHER_PUSH_RANGE"]],
                               capture_output=True, text=True, check=True).stdout
        sys.exit("\\n+TOKEN=" in patch)
        """
    CONFIG = """\
        [checks]
        prepare = ["python3", "-c", "import os, pathlib; pathlib.Path(os.environ['PREPARED']).touch()"]

        [[checks.steps]]
        name = "tree"
        command = ["python3", "-c", "import os, sys; sys.exit('LANEFATHER_PUSH_HEAD' in os.environ)"]

        [[checks.steps]]
        name = "secrets"
        command = ["python3", "scan.py"]
        per_push = true
        """

    def setUp(self) -> None:
        super().setUp()
        self.scan_log = self.tmp / "scans.txt"
        self.prepared = self.tmp / "prepared"
        self.env.update(SCAN_LOG=str(self.scan_log), PREPARED=str(self.prepared))
        self.base = self.write_files({".lanefather.toml": self.CONFIG, "scan.py": self.SCAN}, "base")

    def track(self, sha: str, ref: str = "origin/dev") -> None:
        _git(self.repo, self.env, "update-ref", f"refs/remotes/{ref}", sha)

    def cancelled(self) -> str:
        """A secret added and taken out again: the last tree is that of the commit before."""
        self.write_files({"env.txt": "TOKEN=1\n"}, "add")
        (self.repo / "env.txt").unlink()
        return self.write_files({}, "remove")

    def stamp(self, sha: str) -> None:
        common = _git(self.repo, self.env, "rev-parse", "--path-format=absolute", "--git-common-dir")
        stamp.add(common, _git(self.repo, self.env, "rev-parse", f"{sha}^{{tree}}"), sha)

    def push(self, *refs: tuple[str, str, str], remote: str = "origin") -> tuple[int, list[list[str]], str]:
        """The exit code, the ranges scanned by this push, and stderr."""
        self.scan_log.write_text("", encoding="utf-8")
        err = io.StringIO()
        text = "".join(f"refs/heads/{name} {sha} refs/heads/{name} {old}\n" for name, sha, old in refs)
        cfg = config.load(self.repo / ".lanefather.toml")
        with (
            mock.patch.object(slots, "command", return_value=None),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(err),
        ):
            rc = hooks.run_pre_push(text, [remote, "file:///remote"], cfg, cwd=self.repo, env=self.env)
        return rc, [line.split() for line in self.scan_log.read_text(encoding="utf-8").splitlines()], err.getvalue()

    def test_cancelled_secret_is_refused_though_its_tree_is_stamped(self) -> None:
        self.stamp(self.base)
        head = self.cancelled()
        rc, scans, err = self.push(("dev", head, self.base))
        self.assertEqual((rc, scans), (1, [[self.base, head]]))
        self.assertIn(f"per-push steps failed on {self.base[:10]}..{head[:10]}; nothing was pushed", err)
        self.assertFalse(self.prepared.exists(), "a scan of commits needs no prepared tree")

        # Commits the remote already has are not scanned again.
        after = self.write_files({"notes.txt": "x\n"}, "clean")
        self.stamp(after)
        self.assertEqual(self.push(("dev", after, head))[:2], (0, [[head, after]]))

    def test_new_branch_is_scanned_from_its_fork_point_and_wholly_without_one(self) -> None:
        self.track(self.base)
        head = self.cancelled()
        self.assertEqual(self.push(("feat/x", head, ZERO))[:2], (1, [[self.base, head]]))
        # A remote commit this clone lacks (somebody else's push) falls back to the fork point too.
        self.assertEqual(self.push(("feat/x", head, "1" * 40))[:2], (1, [[self.base, head]]))
        # What origin has, another remote may lack: a private history must not count as published there.
        self.track(head)
        self.assertEqual(self.push(("feat/x", head, ZERO), remote="public")[:2], (1, [[ZERO, head]]))

    def test_each_pushed_ref_gets_its_own_range_and_equal_ones_run_once(self) -> None:
        middle = self.cancelled()
        head = self.write_files({"notes.txt": "x\n"}, "clean")
        self.stamp(head)
        rc, scans, _ = self.push(("dev", head, middle), ("copy", head, middle), ("main", head, self.base))
        self.assertEqual((rc, scans), (1, [[middle, head], [self.base, head]]))
        self.assertEqual(self.push(("dev", ZERO, head))[:2], (0, []), "a deletion pushes no commit")

    def test_unstamped_push_scans_then_verifies_and_stamps_without_the_range(self) -> None:
        head = self.write_files({"notes.txt": "x\n"}, "clean")
        self.assertEqual(self.push(("dev", head, self.base))[:2], (0, [[self.base, head]]))
        self.assertTrue(self.prepared.exists())
        common = _git(self.repo, self.env, "rev-parse", "--path-format=absolute", "--git-common-dir")
        self.assertTrue(stamp.check_tree(str(self.repo), common, head).verified)

    def test_push_without_a_new_commit_scans_nothing(self) -> None:
        head = self.write_files({"notes.txt": "x\n"}, "clean")
        self.stamp(self.base)
        self.stamp(head)
        self.track(head)
        for name, refs in {
            "new branch at origin/dev": ("feat/x", head, ZERO),
            "new branch behind origin/dev": ("feat/y", self.base, ZERO),
            "force-push back to an older commit": ("dev", self.base, head),
        }.items():
            with self.subTest(name), mock.patch.object(hooks, "run_push_steps", return_value=1) as steps:
                self.assertEqual(self.push(refs)[0], 0)
                steps.assert_not_called()

    def test_interrupted_steps_are_not_reported_as_failed(self) -> None:
        with mock.patch.object(hooks, "run_push_steps", return_value=130):
            rc, _, err = self.push(("dev", self.base, ZERO))
        self.assertEqual(rc, 130)
        self.assertIn("pre-push: interrupted (signal 2); nothing was pushed.", err)
        self.assertNotIn("failed", err)

    def test_stamped_push_leases_only_what_its_per_push_steps_use(self) -> None:
        floor = "[checks.min_slots]\ndefault = 3\n[checks]\nslots = 4\n"
        config_text = textwrap.dedent(self.CONFIG).replace("[checks]\n", floor, 1)
        head = self.write_files({".lanefather.toml": config_text}, "slots")
        leases: list[tuple[object, object]] = []

        def fake_wrap(count: object, *_args: object, meta: object = None, **_kwargs: object) -> list[str]:
            leases.append((count, meta))
            return [sys.executable, "-c", "import sys; sys.stdin.read()"]

        cfg = config.load(self.repo / ".lanefather.toml")
        with (
            mock.patch.object(slots, "command", return_value="/usr/bin/slotfather"),
            mock.patch.object(slots, "leased", return_value=False),
            mock.patch.object(slots, "total", return_value=8),
            mock.patch.object(slots, "wrap", side_effect=fake_wrap),
        ):
            for _ in range(2):  # the tree has no stamp, then it has one
                line = f"refs/heads/dev {head} refs/heads/dev {self.base}\n"
                self.assertEqual(hooks.run_pre_push(line, ["origin", "url"], cfg, cwd=self.repo, env=self.env), 0)
                self.stamp(head)
        self.assertEqual(leases, [(4, {"phase": "pre-push", "min_slots": 3}), (1, {"phase": "pre-push"})])


class StampKindPrePushTests(HooksTestCase):
    def test_short_stamp_passes_no_push_and_a_foreign_full_one_none_to_main(self) -> None:
        sha = self.write_files({".lanefather.toml": """\
            [checks]
            fast = ["ok"]
            [[checks.steps]]
            name = "ok"
            command = ["python3", "-c", "pass"]
            """}, "base")
        common = Path(_git(self.repo, self.env, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        row = f"{_git(self.repo, self.env, 'rev-parse', f'{sha}^{{tree}}')} {sha} 2027-01-02T00:00:00Z"
        for ledger, platform, branch, gated in (
            (config.FAST_STAMP_FILE, "", "dev", True), (config.FAST_STAMP_FILE, "", "main", True),
            ("verified-trees", " plan9-mips", "dev", False), ("verified-trees", " plan9-mips", "main", True),
            ("verified-trees", f" {stamp.PLATFORM}", "main", False), ("verified-trees", "", "main", False),
        ):
            with (self.subTest(ledger=ledger, platform=platform, branch=branch),
                  mock.patch.object(slots, "command", return_value=None), contextlib.redirect_stdout(io.StringIO()),
                  mock.patch.object(hooks, "_verify_sha_in_worktree", return_value=0) as gate):
                (common / ledger).write_text(f"{row}{platform}\n", encoding="utf-8")
                ref = f"refs/heads/{branch}"
                self.assertEqual(hooks.run_pre_push(f"{ref} {sha} {ref} {ZERO}\n", ["origin", "url"],
                                                    config.load(self.repo / ".lanefather.toml"), cwd=self.repo,
                                                    env=self.env), 0)
                self.assertEqual(gate.called, gated)
                (common / ledger).unlink()


class CommitRulesPrePushTests(HooksTestCase):
    """A push is held to the `.lanefather.toml` of the pushed commit, whatever the checkout has (fathers#339)."""

    def setUp(self) -> None:
        super().setUp()
        step = '[[checks.steps]]\nname = "ok"\ncommand = ["python3", "-c", "pass"]\n'
        self.old = self.write_files({".lanefather.toml": step, "notes.md": "one\n"}, "old rules")
        self.new = self.write_files({".lanefather.toml": (
            f'[checks]\nslots = 5\nmin_slots = {{ ok = 3 }}\n{step}'
            '[gate]\nstamp_file = "own-trees"\nmd_source = ["notes.md"]\n'
            '[promote]\nbranches = ["dev", "prod"]\n'
        )}, "new rules")
        self.edited = self.write_files({"notes.md": "two\n"}, "a source")
        _git(self.repo, self.env, "checkout", "-q", "--detach", self.old)
        self.common = Path(_git(self.repo, self.env, "rev-parse", "--path-format=absolute", "--git-common-dir"))

    def gated(self, sha: str, branch: str) -> bool:
        ref = f"refs/heads/{branch}"
        with (mock.patch.object(slots, "command", return_value=None), contextlib.redirect_stdout(io.StringIO()),
              mock.patch.object(hooks, "_verify_sha_in_worktree", return_value=0) as gate):
            self.assertEqual(hooks.run_pre_push(f"{ref} {sha} {ref} {ZERO}\n", ["origin", "url"],
                                                config.load(self.repo / ".lanefather.toml"), cwd=self.repo,
                                                env=self.env), 0)
        return gate.called

    def test_stamps_are_judged_by_the_ledger_branches_and_sources_of_the_commit(self) -> None:
        row = f"{_git(self.repo, self.env, 'rev-parse', f'{self.new}^{{tree}}')} {self.new} 2027-01-02T00:00:00Z"
        for ledger, platform, sha, branch, gated in (
            ("own-trees", "", self.new, "dev", False),
            ("verified-trees", "", self.new, "dev", True),
            ("own-trees", " plan9-mips", self.new, "prod", True),
            ("own-trees", " plan9-mips", self.new, "main", False),
            ("own-trees", "", self.edited, "dev", True),
        ):
            with self.subTest(ledger=ledger, platform=platform, sha=sha, branch=branch):
                (self.common / ledger).write_text(f"{row}{platform}\n", encoding="utf-8")
                self.assertEqual(self.gated(sha, branch), gated)
                (self.common / ledger).unlink()

    def test_lease_has_the_slots_the_commit_asks_for(self) -> None:
        asked: list[tuple[object, object]] = []

        def fake_wrap(count: object, *_args: object, meta: object = None, **_kwargs: object) -> list[str]:
            asked.append((count, meta))
            return [sys.executable, "-c", "import sys; sys.stdin.read()"]

        ref = "refs/heads/dev"
        with (mock.patch.object(slots, "command", return_value="/usr/bin/slotfather"),
              mock.patch.object(slots, "leased", return_value=False),
              mock.patch.object(slots, "total", return_value=8),
              mock.patch.object(slots, "wrap", side_effect=fake_wrap)):
            rc = hooks.run_pre_push(f"{ref} {self.new} {ref} {ZERO}\n", ["origin", "url"],
                                    config.load(self.repo / ".lanefather.toml"), cwd=self.repo, env=self.env)
        self.assertEqual(rc, 0)
        self.assertEqual(asked, [(5, {"phase": "pre-push", "min_slots": 3})])

    def test_push_of_several_commits_leases_the_most_and_gives_each_its_own_jobs(self) -> None:
        step = '[[checks.steps]]\nname = "ok"\ncommand = ["python3", "-c", "pass"]\n'
        scans = "".join(f'[[checks.steps]]\nname = "scan{n}"\nper_push = true\ncommand = ["python3", "-c", "pass"]\n'
                        for n in range(4))
        _git(self.repo, self.env, "checkout", "-q", "-b", "sizes", self.old)
        small = self.write_files({".lanefather.toml": f"[checks]\nslots = 2\n{step}"}, "small")
        script = self.write_files({".lanefather.toml": '[checks]\nslots = 3\nverify = "verify.sh"\n', "verify.sh": ""},
                                  "script")
        scanned = self.write_files({".lanefather.toml": f"[checks]\nslots = 6\n{step}{scans}"}, "scanned")
        common = Path(_git(self.repo, self.env, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        (common / "verified-trees").write_text(
            f"{_git(self.repo, self.env, 'rev-parse', f'{scanned}^{{tree}}')} {scanned} 2027-01-02T00:00:00Z\n",
            encoding="utf-8")
        pushed = "".join(f"refs/heads/b{n} {sha} refs/heads/b{n} {ZERO}\n"
                         for n, sha in enumerate((small, script, scanned)))
        project = config.load(self.repo / ".lanefather.toml")
        asked: list[object] = []

        def fake_wrap(count: object, *_args: object, **_kwargs: object) -> list[str]:
            asked.append(count)
            return [sys.executable, "-c", "import sys; sys.stdin.read()"]

        with (mock.patch.object(slots, "command", return_value="/usr/bin/slotfather"),
              mock.patch.object(slots, "total", return_value=8),
              mock.patch.object(slots, "wrap", side_effect=fake_wrap)):
            self.assertEqual(hooks.run_pre_push(pushed, ["origin", "url"], project, cwd=self.repo, env=self.env), 0)
        self.assertEqual(asked, [4], "the 4 per-push steps of one commit, not the 3 slots of another")

        jobs: dict[str, str] = {}

        def built_in(argv: list[str], *, cwd: Path, env: dict[str, str]) -> tuple[int, None]:
            jobs[_git(cwd, env, "rev-parse", "HEAD")] = argv[argv.index("--jobs") + 1]
            return 0, None

        def scripted(argv: list[str], *, cwd: Path, env: dict[str, str]) -> tuple[int, None, str]:
            return (*built_in(argv, cwd=cwd, env=env), "")

        for granted, expected in (("6", {small: "2", script: "3", scanned: "4"}),
                                  ("2", {small: "2", script: "2", scanned: "4"})):
            with (self.subTest(granted=granted),
                  mock.patch.dict(os.environ, {"SLOTFATHER_LEASE": "x", "SLOTFATHER_SLOTS": granted}),
                  mock.patch.object(hooks, "_run_subprocess_forwarding", side_effect=built_in),
                  mock.patch.object(hooks, "_run_subprocess_tee", side_effect=scripted),
                  contextlib.redirect_stdout(io.StringIO())):
                self.assertEqual(hooks.run_pre_push(pushed, ["origin", "url"], project, cwd=self.repo, env=self.env), 0)
                self.assertEqual(jobs, expected)


class ReviewUiPrePushTests(HooksTestCase):
    """`[gate] review_ui_paths`: a push that changes a UI path needs a `review-ui` stamp for the pushed tree."""

    UI_CONFIG = """\
        project = "ui-demo"
        [gate]
        review_ui_paths = ["apps/web/**", "packages/ui"]

        [[checks.steps]]
        name = "ok"
        command = ["python3", "-c", "pass"]
        """
    PLAIN_CONFIG = """\
        project = "plain-demo"

        [[checks.steps]]
        name = "ok"
        command = ["python3", "-c", "pass"]
        """

    def common(self) -> str:
        return _git(self.repo, self.env, "rev-parse", "--path-format=absolute", "--git-common-dir")

    def tree(self, sha: str) -> str:
        return _git(self.repo, self.env, "rev-parse", f"{sha}^{{tree}}")

    def verified(self, sha: str) -> str:
        """Record `sha` as verified, so a push of it reaches no verification run: only the UI gate decides."""
        stamp.add(self.common(), self.tree(sha), sha)
        return sha

    def push(self, sha: str, remote_sha: str = ZERO, ref: str = "refs/heads/dev",
             remote_args: tuple[str, ...] = ("origin", "file:///remote")) -> tuple[int, str, str]:
        cfg = config.load(self.repo / ".lanefather.toml")
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(slots, "command", return_value=None),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            rc = hooks.run_pre_push(f"{ref} {sha} {ref} {remote_sha}\n", list(remote_args), cfg,
                                    cwd=self.repo, env=self.env)
        return rc, out.getvalue(), err.getvalue()

    def ui_stamp(self, sha: str) -> None:
        stamp.record_review_ui(str(self.repo), self.common(), sha)

    def test_repository_without_review_ui_paths_pushes_ui_files_as_before(self) -> None:
        base = self.verified(self.write_files({".lanefather.toml": self.PLAIN_CONFIG, "apps/web/a.tsx": "a\n"}, "base"))
        tip = self.verified(self.write_files({"apps/web/a.tsx": "b\n"}, "screen"))
        rc, out, err = self.push(tip, base)
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(out, f"pre-push: {tip[:10]} already verified (stamped)\n")
        self.assertFalse((Path(self.common()) / "reviewed-ui-trees").exists())

    def test_push_that_changes_no_ui_path_needs_no_stamp(self) -> None:
        base = self.verified(self.write_files(
            {".lanefather.toml": self.UI_CONFIG, "apps/web/a.tsx": "a\n", "server/api.py": "x = 1\n"}, "base"))
        tip = self.verified(self.write_files({"server/api.py": "x = 2\n", "apps/webhooks/h.py": "y\n"}, "server"))
        rc, out, err = self.push(tip, base)
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(out, f"pre-push: {tip[:10]} already verified (stamped)\n")

    def test_ui_change_without_a_stamp_is_refused_before_any_verification_and_names_the_command(self) -> None:
        base = self.write_files(
            {".lanefather.toml": self.UI_CONFIG.replace('project = "ui-demo"', 'command = "tools/lane"'),
             "apps/web/a.tsx": "a\n"},
            "base",
        )
        tip = self.write_files({"apps/web/a.tsx": "b\n", "packages/ui/button.css": "c\n", "server/api.py": "x\n"},
                               "screen")
        with mock.patch.object(hooks, "_verify_sha_in_worktree", return_value=0) as verify_run:
            rc, _out, err = self.push(tip, base)
            self.assertEqual(rc, 1)
            verify_run.assert_not_called()  # the refusal comes before the verification run
            self.assertIn(f"pre-push: {tip[:10]} changes UI paths (apps/web/a.tsx, packages/ui/button.css)", err)
            self.assertIn("no review-ui stamp", err)
            self.assertIn("nothing was pushed", err)
            self.assertIn(f"`tools/lane stamp review-ui {tip[:10]}`", err)
            self.assertNotIn("server/api.py", err)

            # The command the refusal names lets the same push through, and only then is the tree verified.
            self.ui_stamp(tip)
            rc_ok, out_ok, err_ok = self.push(tip, base)
            self.assertEqual((rc_ok, err_ok), (0, ""))
            self.assertIn(f"pre-push: {tip[:10]} UI review stamped", out_ok)
            verify_run.assert_called_once()

    def test_verified_tree_still_needs_its_review_ui_and_other_stamp_kinds_do_not_count(self) -> None:
        base = self.verified(self.write_files({".lanefather.toml": self.UI_CONFIG, "apps/web/a.tsx": "a\n"}, "base"))
        tip = self.verified(self.write_files({"apps/web/a.tsx": "b\n"}, "screen"))
        # A verified-tree stamp and a blind-review stamp are there; neither is a look at the screens.
        stamp.record_review(str(self.repo), self.common(), tip)
        self.assertTrue(stamp.check_review(str(self.repo), self.common(), tip).verified)
        rc, _out, err = self.push(tip, base)
        self.assertEqual(rc, 1)
        self.assertIn(f"stamp review-ui {tip[:10]}", err)

        self.ui_stamp(tip)
        self.assertEqual(self.push(tip, base)[0], 0)
        # The UI review ledger says nothing about the other two kinds.
        self.assertEqual([e.tree for e in stamp.read_entries(self.common())], [self.tree(base), self.tree(tip)])
        self.assertEqual([e.tree for e in stamp.read_entries(self.common(), stamp_file="reviewed-trees")],
                         [self.tree(tip)])

    def test_stamp_of_another_tree_counts_only_while_no_ui_path_differs(self) -> None:
        base = self.verified(self.write_files(
            {".lanefather.toml": self.UI_CONFIG, "apps/web/a.tsx": "a\n", "server/api.py": "x = 1\n"}, "base"))
        seen = self.verified(self.write_files({"apps/web/a.tsx": "b\n"}, "screen"))
        self.ui_stamp(seen)

        # A later commit outside the UI paths: the screens are the ones that were looked at.
        server = self.verified(self.write_files({"server/api.py": "x = 2\n"}, "server fix"))
        rc, out, err = self.push(server, base)
        self.assertEqual((rc, err), (0, ""))
        self.assertIn(f"{self.tree(seen)[:10]}, no UI path differs", out)

        # A later UI change makes that stamp stale: it is of another tree with other screens.
        stale = self.verified(self.write_files({"apps/web/a.tsx": "c\n"}, "screen again"))
        rc_stale, _out, err_stale = self.push(stale, base)
        self.assertEqual(rc_stale, 1)
        self.assertIn(f"stamp review-ui {stale[:10]}", err_stale)
        # Also when the push itself only carries that one commit.
        self.assertEqual(self.push(stale, server)[0], 1)

    def test_range_is_what_the_remote_lacks_not_the_last_commit(self) -> None:
        base = self.verified(self.write_files({".lanefather.toml": self.UI_CONFIG, "apps/web/a.tsx": "a\n"}, "base"))
        screen = self.verified(self.write_files({"apps/web/a.tsx": "b\n"}, "screen"))
        tip = self.verified(self.write_files({"server/api.py": "x\n"}, "server"))
        # The tip commit is server-only, but the remote lacks the screen commit below it too.
        rc, _out, err = self.push(tip, base)
        self.assertEqual(rc, 1)
        self.assertIn("apps/web/a.tsx", err)
        # Once the remote has the screen commit, the same tip carries no UI change.
        self.assertEqual(self.push(tip, screen)[0], 0)
        # A removed UI file is a UI change; a change undone within the range is none.
        removed = self.verified(self.write_files({"server/api.py": "y\n"}, "more"))
        (self.repo / "apps/web/a.tsx").unlink()
        _git(self.repo, self.env, "commit", "-q", "-am", "remove screen")
        gone = self.verified(_git(self.repo, self.env, "rev-parse", "HEAD"))
        self.assertEqual(self.push(gone, removed)[0], 1)
        back = self.verified(self.write_files({"apps/web/a.tsx": "b\n"}, "screen back"))
        self.assertEqual(self.push(back, removed)[0], 0)

    def test_new_branch_is_measured_from_its_fork_point_and_from_nothing_without_one(self) -> None:
        base = self.verified(self.write_files({".lanefather.toml": self.UI_CONFIG, "apps/web/a.tsx": "a\n"}, "base"))
        _git(self.repo, self.env, "checkout", "-q", "-b", "feat/server")
        server = self.verified(self.write_files({"server/api.py": "x\n"}, "server"))

        # No remote-tracking branch to measure from: the whole tree is new to the remote, UI files included.
        rc_all, _out, err_all = self.push(server, ref="refs/heads/feat/server")
        self.assertEqual(rc_all, 1)
        self.assertIn("apps/web/a.tsx", err_all)

        # With the promoted branch known for the remote, only what the branch adds since the fork point counts.
        _git(self.repo, self.env, "update-ref", "refs/remotes/origin/dev", base)
        self.assertEqual(self.push(server, ref="refs/heads/feat/server")[0], 0)
        screen = self.verified(self.write_files({"packages/ui/button.css": "c\n"}, "button"))
        rc_ui, _out, err_ui = self.push(screen, ref="refs/heads/feat/server")
        self.assertEqual(rc_ui, 1)
        self.assertIn("(packages/ui/button.css)", err_ui)
        # A remote commit this clone does not have is measured the same way.
        self.assertEqual(self.push(screen, "1" * 40, ref="refs/heads/feat/server")[0], 1)
        self.assertEqual(self.push(server, "1" * 40, ref="refs/heads/feat/server")[0], 0)
        # Another remote has no branch of that name here: its push falls back to origin's.
        self.assertEqual(self.push(server, ref="refs/heads/feat/server", remote_args=("backup", "file:///b"))[0], 0)

    def test_rules_come_from_the_pushed_commit_not_from_the_checkout(self) -> None:
        # Checked out: an older commit whose `.lanefather.toml` names no UI paths. Pushed: a branch that does.
        base = self.verified(self.write_files({".lanefather.toml": self.PLAIN_CONFIG, "apps/web/a.tsx": "a\n"}, "base"))
        _git(self.repo, self.env, "update-ref", "refs/remotes/origin/dev", base)
        _git(self.repo, self.env, "checkout", "-q", "-b", "feat/ui")
        ui_config = """\
            command = "tools/lane"
            [gate]
            review_ui_paths = ["apps/web/**"]
            review_ui_stamp_file = "screens-seen"

            [[checks.steps]]
            name = "ok"
            command = ["python3", "-c", "pass"]
            """
        feat = self.verified(self.write_files({".lanefather.toml": ui_config, "apps/web/a.tsx": "b\n"}, "screen"))
        self.assertEqual(config.load(self.repo / ".lanefather.toml").review_ui_stamp_file, "screens-seen")
        _git(self.repo, self.env, "checkout", "-q", "dev")
        self.assertEqual(config.load(self.repo / ".lanefather.toml").review_ui_paths, ())

        rc, _out, err = self.push(feat, ref="refs/heads/feat/ui")
        self.assertEqual(rc, 1)
        self.assertIn("changes UI paths (apps/web/a.tsx)", err)
        self.assertIn("no review-ui stamp in screens-seen", err)
        # The checkout's own ledger is another file, so the command names the pushed commit's.
        self.assertIn(f"`tools/lane stamp review-ui {feat[:10]} --file screens-seen`", err)
        # A stamp in the checkout's ledger is not the one the pushed commit asks for.
        self.ui_stamp(feat)
        self.assertEqual(self.push(feat, ref="refs/heads/feat/ui")[0], 1)
        stamp.record_review_ui(str(self.repo), self.common(), feat, stamp_file="screens-seen")
        self.assertEqual(self.push(feat, ref="refs/heads/feat/ui")[0], 0)

        # The reverse: the checkout names UI paths (uncommitted), the pushed commit does not.
        plain = self.verified(self.write_files({"apps/web/a.tsx": "c\n"}, "screen without rules"))
        (self.repo / ".lanefather.toml").write_text(textwrap.dedent(self.UI_CONFIG), encoding="utf-8")
        self.assertEqual(self.push(plain, base), (0, f"pre-push: {plain[:10]} already verified (stamped)\n", ""))

    def test_commit_without_a_config_follows_the_checkout_and_an_unreadable_one_is_refused(self) -> None:
        base = self.verified(self.write_files({"apps/web/a.tsx": "a\n"}, "base without a config"))
        tip = self.verified(self.write_files({"apps/web/a.tsx": "b\n"}, "screen"))
        (self.repo / ".lanefather.toml").write_text(textwrap.dedent(self.UI_CONFIG), encoding="utf-8")
        rc, _out, err = self.push(tip, base)
        self.assertEqual(rc, 1)
        self.assertIn(f"`lanefather stamp review-ui {tip[:10]}`", err)

        for broken, why in (("[gate\n", "not TOML"), ("[gate]\nreview_ui_paths = 3\n", "a refused value")):
            with self.subTest(why=why):
                bad = self.verified(self.write_files({".lanefather.toml": broken, "apps/web/a.tsx": why}, why))
                (self.repo / ".lanefather.toml").write_text(textwrap.dedent(self.UI_CONFIG), encoding="utf-8")
                rc_bad, _out, err_bad = self.push(bad, tip)
                self.assertEqual(rc_bad, 1)
                self.assertIn(f"pre-push: cannot read .lanefather.toml of {bad[:10]}", err_bad)
                self.assertIn("nothing was pushed", err_bad)
                _git(self.repo, self.env, "checkout", "-q", "--", ".lanefather.toml")
                _git(self.repo, self.env, "reset", "-q", "--hard", tip)

    def test_stamp_checks_read_this_repository_when_the_hook_environment_names_another(self) -> None:
        """Git runs hooks with `GIT_DIR` and friends set; the stamp checks must not follow them elsewhere."""
        other = self.tmp / "other"
        other.mkdir()
        _git(other, self.env, "init", "-q", "-b", "dev")
        base = self.verified(self.write_files({".lanefather.toml": self.UI_CONFIG, "apps/web/a.tsx": "a\n"}, "base"))
        tip = self.verified(self.write_files({"apps/web/a.tsx": "b\n"}, "screen"))
        server = self.verified(self.write_files({"server/api.py": "x\n"}, "server"))
        cfg = config.load(self.repo / ".lanefather.toml")
        hook_env = dict(self.env, GIT_DIR=str(other / ".git"), GIT_WORK_TREE=str(other))

        def run(sha: str, remote_sha: str) -> tuple[int, str, str]:
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch.dict(os.environ, hook_env, clear=True),
                mock.patch.object(slots, "command", return_value=None),
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
            ):
                # No `env`: the hook reads the process environment, as when Git runs it.
                rc = hooks.run_pre_push(f"refs/heads/dev {sha} refs/heads/dev {remote_sha}\n",
                                        ["origin", "file:///remote"], cfg, cwd=self.repo)
            return rc, out.getvalue(), err.getvalue()

        rc, _out, err = run(tip, base)
        self.assertEqual(rc, 1)
        self.assertIn(f"pre-push: {tip[:10]} changes UI paths (apps/web/a.tsx)", err)
        self.assertIn(f"tree {self.tree(tip)[:10]} has no review-ui stamp", err)

        self.ui_stamp(tip)
        self.assertEqual(run(tip, base), (0, f"pre-push: {tip[:10]} UI review stamped (tree {self.tree(tip)[:10]})\n"
                                             f"pre-push: {tip[:10]} already verified (stamped)\n", ""))
        # The equivalence diff (`git diff-tree` of two trees) reads this repository too.
        rc_server, out_server, _err = run(server, base)
        self.assertEqual(rc_server, 0)
        self.assertIn(f"matches {self.tree(tip)[:10]}, no UI path differs", out_server)
        # The verified-tree check of a commit that changes no UI path: the `.md`-only diff, same environment.
        docs = self.write_files({"docs/notes.md": "n\n"}, "docs")
        self.assertEqual(run(docs, server), (0, f"pre-push: {docs[:10]} already verified (stamped)\n", ""))

    def test_new_branch_is_measured_from_the_nearest_promoted_branch(self) -> None:
        promoted = self.UI_CONFIG.replace('project = "ui-demo"', 'project = "ui-demo"\n[promote]\nbranches = ["dev", "main"]')
        base = self.verified(self.write_files({".lanefather.toml": promoted, "apps/web/a.tsx": "a\n"}, "base"))
        screen = self.verified(self.write_files({"apps/web/a.tsx": "b\n"}, "screen, already on one promoted branch"))
        _git(self.repo, self.env, "checkout", "-q", "-b", "feat/server")
        server = self.verified(self.write_files({"server/api.py": "x\n"}, "server"))

        def push_new() -> tuple[int, str, str]:
            return self.push(server, ref="refs/heads/feat/server")

        # The remote's `main` already has the screen commit; `dev`, named first, is behind it. The branch adds only
        # the server commit to what the remote has, whichever promoted branch is named first.
        _git(self.repo, self.env, "update-ref", "refs/remotes/origin/dev", base)
        _git(self.repo, self.env, "update-ref", "refs/remotes/origin/main", screen)
        self.assertEqual(push_new()[0], 0)
        _git(self.repo, self.env, "update-ref", "refs/remotes/origin/dev", screen)
        _git(self.repo, self.env, "update-ref", "refs/remotes/origin/main", base)
        self.assertEqual(push_new()[0], 0)
        # One promoted branch missing on the remote does not hide the other.
        _git(self.repo, self.env, "update-ref", "-d", "refs/remotes/origin/dev")
        _git(self.repo, self.env, "update-ref", "refs/remotes/origin/main", screen)
        self.assertEqual(push_new()[0], 0)
        # No promoted branch has the screen commit: it is part of what this push adds.
        _git(self.repo, self.env, "update-ref", "refs/remotes/origin/main", base)
        rc, _out, err = push_new()
        self.assertEqual(rc, 1)
        self.assertIn("(apps/web/a.tsx)", err)
        # The pushed remote's branches come before origin's: `backup` has less than `origin`.
        _git(self.repo, self.env, "update-ref", "refs/remotes/origin/dev", screen)
        _git(self.repo, self.env, "update-ref", "refs/remotes/backup/dev", base)
        self.assertEqual(push_new()[0], 0)
        self.assertEqual(self.push(server, ref="refs/heads/feat/server", remote_args=("backup", "file:///b"))[0], 1)

    def test_tags_and_deletions_are_left_alone_and_every_refused_ref_is_named(self) -> None:
        base = self.verified(self.write_files({".lanefather.toml": self.UI_CONFIG, "apps/web/a.tsx": "a\n"}, "base"))
        one = self.verified(self.write_files({"apps/web/a.tsx": "b\n"}, "one"))
        two = self.verified(self.write_files({"apps/web/b.tsx": "b\n"}, "two"))
        cfg = config.load(self.repo / ".lanefather.toml")

        def run(stdin: str) -> tuple[int, str]:
            err = io.StringIO()
            with (mock.patch.object(slots, "command", return_value=None), contextlib.redirect_stdout(io.StringIO()),
                  contextlib.redirect_stderr(err)):
                rc = hooks.run_pre_push(stdin, ["origin", "file:///remote"], cfg, cwd=self.repo, env=self.env)
            return rc, err.getvalue()

        self.assertEqual(run(f"refs/tags/v1 {two} refs/tags/v1 {ZERO}\n(delete) {ZERO} refs/heads/old {one}\n"),
                         (0, ""))
        rc, err = run(f"refs/heads/a {one} refs/heads/a {base}\nrefs/heads/b {two} refs/heads/b {base}\n")
        self.assertEqual(rc, 1)
        self.assertIn(f"stamp review-ui {one[:10]}", err)
        self.assertIn(f"stamp review-ui {two[:10]}", err)
        # Long lists of changed paths are cut short.
        many = self.verified(self.write_files({f"apps/web/p{i}.tsx": "x\n" for i in range(9)}, "many"))
        rc_many, err_many = run(f"refs/heads/dev {many} refs/heads/dev {two}\n")
        self.assertEqual(rc_many, 1)
        self.assertIn("apps/web/p4.tsx, ... 4 more)", err_many)

    def test_cli_pre_push_refuses_on_stdin_like_git_calls_it(self) -> None:
        base = self.verified(self.write_files({".lanefather.toml": self.UI_CONFIG, "apps/web/a.tsx": "a\n"}, "base"))
        tip = self.verified(self.write_files({"apps/web/a.tsx": "b\n"}, "screen"))
        env = dict(self.env, PYTHONPATH=str(Path(__file__).resolve().parent.parent))

        def hook() -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-m", "lanefather", "hooks", "pre-push", "origin", "file:///remote"],
                cwd=self.repo, env=env, capture_output=True, text=True,
                input=f"refs/heads/dev {tip} refs/heads/dev {base}\n",
            )

        refused = hook()
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn(f"`lanefather stamp review-ui {tip[:10]}`", refused.stderr)
        stamped = subprocess.run([sys.executable, "-m", "lanefather", "stamp", "review-ui", tip[:10]],
                                 cwd=self.repo, env=env, capture_output=True, text=True)
        self.assertEqual(stamped.returncode, 0, stamped.stderr)
        self.assertEqual(hook().returncode, 0)

    def test_pre_push_custom_verifier_archives_report_summary_before_worktree_cleanup(self) -> None:
        script = textwrap.dedent("""\
            #!/usr/bin/env python3
            import json, pathlib, sys
            report = pathlib.Path.cwd() / ".pre-push-report" / "report.json"
            report.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "v": 1,
                "jobs": 2,
                "checks": [
                    {"id": "lint", "suite": "lint", "status": "passed", "seconds": 0.42},
                    {"id": "unit", "suite": "unit", "status": "passed", "seconds": 1.75},
                ],
            }
            report.write_text(json.dumps(payload), encoding="utf-8")
            print(f"Verification report: {report}", flush=True)
            sys.exit(0)
            """)
        sha = self.write_files(
            {
                ".lanefather.toml": 'project = "hook-custom"\n[checks]\nverify = "verify.sh"\n',
                "verify.sh": script,
            },
            "custom verifier",
        )
        (self.repo / "verify.sh").chmod(0o755)
        _git(self.repo, self.env, "add", "verify.sh")
        _git(self.repo, self.env, "commit", "--amend", "--no-edit", "-q")
        sha = _git(self.repo, self.env, "rev-parse", "HEAD")

        cfg = config.load(self.repo / ".lanefather.toml")
        with (
            mock.patch.object(slots, "command", return_value=None),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            rc = hooks.run_pre_push(
                f"refs/heads/dev {sha} refs/heads/dev {ZERO}\n",
                ["origin", "file:///remote"],
                cfg,
                cwd=self.repo,
                env=self.env,
            )
        self.assertEqual(rc, 0)

        archived_files = sorted((self.state_dir / "reports").glob("*.json")) if (self.state_dir / "reports").exists() else []
        self.assertEqual(len(archived_files), 1)
        summary = json.loads(archived_files[0].read_text(encoding="utf-8"))
        self.assertEqual(summary["phase"], "pre-push")
        self.assertEqual(summary["label"], f"pre-push-{sha[:10]}")
        self.assertEqual(summary["sha"], sha[:10])
        self.assertEqual(summary["exit"], 0)
        self.assertEqual(summary["jobs"], 2)
        self.assertEqual(
            summary["checks"],
            [
                {"id": "lint", "suite": "lint", "status": "passed", "seconds": 0.42},
                {"id": "unit", "suite": "unit", "status": "passed", "seconds": 1.75},
            ],
        )


class CustomVerifierPrePushTests(HooksTestCase):
    """A custom `[checks] verify` gets only the forms of the check contract (fathers#341)."""

    def setUp(self) -> None:
        super().setUp()
        self.calls, self.plan = self.tmp / "calls.jsonl", self.tmp / "plan.json"
        common = os.path.realpath(_git(self.repo, self.env, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        script = self.repo / "verify.sh"
        # Refuses what tools/lane-check refuses, and a plan run that could stamp the tree.
        script.write_text(textwrap.dedent(f"""\
            #!{sys.executable}
            import json, os, pathlib, sys
            argv = sys.argv[1:]
            partial = os.environ.get({stamp.PARTIAL_RUN_ENV!r}) == {common!r}
            if "--plan" in argv:
                if argv != ["--changed", "--base", argv[2], "--plan", "--json"]:
                    sys.exit("a plan takes --changed --base REF --plan --json")
                if not partial:
                    sys.exit("a plan run must not be able to stamp")
                print(pathlib.Path({str(self.plan)!r}).read_text())
                sys.exit(0)
            if "--changed" in argv or ("--base" in argv and "--checks" not in argv):
                sys.exit("plan flags require --plan")
            with open({str(self.calls)!r}, "a") as out:
                out.write(json.dumps([argv, partial]) + "\\n")
            """), encoding="utf-8")
        script.chmod(0o755)

    def configure(self, checks: str) -> None:
        """Commit `checks` as the `[checks]` of `origin/dev`, and a feature commit on it to push."""
        self.base = self.write_files({".lanefather.toml": f'[checks]\nverify = "verify.sh"\n{checks}'}, "base")
        _git(self.repo, self.env, "update-ref", "refs/remotes/origin/dev", self.base)
        self.sha = self.write_files({"src/a.txt": f"{self.base}\n"}, "feature")

    def push(self, answer: str) -> list[object]:
        """Push the feature commit to a verifier that plans `answer`: each run as [argv, partial]."""
        self.calls.write_text("", encoding="utf-8")
        self.plan.write_text(answer, encoding="utf-8")
        with (mock.patch.object(slots, "command", return_value=None), contextlib.redirect_stdout(io.StringIO()),
              contextlib.redirect_stderr(io.StringIO())):
            rc = hooks.run_pre_push(f"refs/heads/feat {self.sha} refs/heads/feat {ZERO}\n", ["origin", "url"],
                                    config.load(self.repo / ".lanefather.toml"), cwd=self.repo, env=self.env)
        self.assertEqual(rc, 0)
        return [json.loads(line) for line in self.calls.read_text(encoding="utf-8").splitlines()]

    def test_feature_push_runs_what_the_plan_selects(self) -> None:
        self.configure("slots = 2\n")
        rows = [{"id": "lint"}, {"id": "unit"}]
        for name, plan, selection in (
            ("checks", {"full": False, "checks": rows, "suites": ["verify"], "unowned": []}, ["--checks", "lint,unit"]),
            ("no capabilities", {"full": False, "checks": rows, "capabilities": None}, ["--checks", "lint,unit"]),
            ("takes a base", {"full": False, "checks": rows, "capabilities": ["base"]},
             ["--checks", "lint,unit", "--base", self.base]),
            ("whole suites", {"full": False, "checks": [], "suites": ["verify", "browser"], "capabilities": ["base"]},
             ["--suites", "verify,browser"]),
        ):
            with self.subTest(name):
                self.assertEqual(self.push(json.dumps(plan)), [[[*selection, "--keep-going", "--jobs", "2"], True]])

    def test_feature_push_runs_nothing_only_for_a_plan_that_names_nothing(self) -> None:
        self.configure("slots = 2\n")
        for answer in ('{"full": false, "checks": []}',
                       '{"full": false, "checks": [], "suites": [], "unowned": []}'):
            with self.subTest(answer=answer):
                self.assertEqual(self.push(answer), [])

    def test_feature_push_runs_the_full_gate_for_a_full_or_unusable_plan(self) -> None:
        self.configure("slots = 2\n")
        rows = [{"id": "lint"}]
        plans: list[object] = [
            [],
            {"full": True, "checks": rows},
            {"full": False, "checks": rows, "unowned": ["new.txt"]},
            {"full": False, "checks": [], "unowned": ["new.txt"]},
            {"full": False, "checks": [], "unowned": "new.txt"},
            {"checks": rows},
            {"full": None, "checks": []},
            {"full": 0, "checks": rows},
            {"full": False, "suites": ["verify"]},
            {"full": False, "checks": {}},
            {"full": False, "checks": ["lint"]},
            {"full": False, "checks": [{"id": 7}]},
            {"full": False, "checks": [{"id": ""}]},
            {"full": False, "checks": [{"id": "lint,unit"}]},
            {"full": False, "checks": [], "suites": "verify"},
            {"full": False, "checks": [], "suites": [""]},
            {"full": False, "checks": rows, "capabilities": "rebase"},
            {"full": False, "checks": rows, "capabilities": [1]},
        ]
        for answer in ("all tests passed", *map(json.dumps, plans)):
            with self.subTest(answer=answer):
                self.assertEqual(self.push(answer), [[["--keep-going", "--jobs", "2"], False]])

    def test_jobs_are_named_without_configured_slots(self) -> None:
        """Without `--jobs`, a script may take the full gate for a run by hand and leave suites out."""
        self.configure("")
        self.assertEqual(self.push("no plan"), [[["--keep-going", "--jobs", "2"], False]])
        self.configure("min_slots = { unit = 3 }\n")
        for name, answer, leased, selection, jobs in (
            ("full", "no plan", {}, [], "3"),
            ("selected", '{"full": false, "checks": [{"id": "unit"}]}', {}, ["--checks", "unit"], "3"),
            ("smaller lease", "no plan", {"SLOTFATHER_LEASE": "x", "SLOTFATHER_SLOTS": "1"}, [], "1"),
        ):
            with self.subTest(name), mock.patch.dict(os.environ, leased):
                self.assertEqual(self.push(answer), [[[*selection, "--keep-going", "--jobs", jobs], bool(selection)]])


if __name__ == "__main__":
    unittest.main()
