"""Tests for `fathers_common.worktrees` (fathers#283, fathers#300)."""
from __future__ import annotations

import errno
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
from typing import ClassVar
import unittest
from unittest import mock

COMMON = pathlib.Path(__file__).resolve().parents[1]
if str(COMMON) not in sys.path:
    sys.path.insert(0, str(COMMON))

from fathers_common.worktrees import (  # noqa: E402
    PORCELAIN_Z_ARGS,
    PorcelainWorktree,
    PrunedWorktreeAdmin,
    T3MultiRepoThread,
    WorktreeAdminPruneResult,
    inspect_t3_multi_repo_thread,
    nested_repository,
    parse_worktree_porcelain_z,
    prune_worktree_admin_entries,
    prune_worktree_admin_for_paths,
    t3_multi_repo_thread_dir,
    t3_thread_sibling_refusal,
    t3_worktrees_root,
    worktree_activity,
    worktree_target_predicate,
)


class PorcelainZParserTests(unittest.TestCase):
    def test_porcelain_z_args_disables_path_quoting_and_uses_nul(self) -> None:
        self.assertEqual(
            PORCELAIN_Z_ARGS,
            ("-c", "core.quotePath=false", "worktree", "list", "--porcelain", "-z"),
        )

    def test_empty_input_returns_empty_list(self) -> None:
        self.assertEqual(parse_worktree_porcelain_z(""), [])
        self.assertEqual(parse_worktree_porcelain_z("\0\0"), [])

    def test_multiline_lock_reason_bare_locked_prunable_detached_and_bare(self) -> None:
        raw = "\0".join([
            "worktree /repo/bare.git",
            "bare",
            "",
            "worktree /repo/locked-multiline",
            "HEAD 1111111111111111111111111111111111111111",
            "branch refs/heads/feat/multi",
            "locked a\n\nb",
            "",
            "worktree /repo/locked-bare",
            "HEAD 2222222222222222222222222222222222222222",
            "detached",
            "locked",
            "",
            "worktree /repo/prunable-reason",
            "HEAD 3333333333333333333333333333333333333333",
            "branch refs/heads/t3/gone",
            "prunable gitdir file points to non-existent location",
            "",
            "worktree /repo/prunable-bare",
            "HEAD 4444444444444444444444444444444444444444",
            "prunable",
            "",
            "",
        ])
        parsed = parse_worktree_porcelain_z(raw)
        self.assertEqual(
            parsed,
            [
                PorcelainWorktree(listed="/repo/bare.git", bare=True),
                PorcelainWorktree(
                    listed="/repo/locked-multiline",
                    head="1111111111111111111111111111111111111111",
                    branch="feat/multi",
                    locked="a\n\nb",
                ),
                PorcelainWorktree(
                    listed="/repo/locked-bare",
                    head="2222222222222222222222222222222222222222",
                    detached=True,
                    locked="",
                ),
                PorcelainWorktree(
                    listed="/repo/prunable-reason",
                    head="3333333333333333333333333333333333333333",
                    branch="t3/gone",
                    prunable="gitdir file points to non-existent location",
                ),
                PorcelainWorktree(
                    listed="/repo/prunable-bare",
                    head="4444444444444444444444444444444444444444",
                    prunable="",
                ),
            ],
        )

    def test_paths_with_spaces_quotes_utf8_and_newlines_and_eof_flush(self) -> None:
        weird_path = '/tmp/café "quoted" dir\nline2/wt '
        raw = "\0".join([
            f"worktree {weird_path}",
            "HEAD aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "branch refs/heads/t3/weird",
            "locked  leading and trailing \n",
        ])
        parsed = parse_worktree_porcelain_z(raw)
        self.assertEqual(
            parsed,
            [
                PorcelainWorktree(
                    listed=weird_path,
                    head="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    branch="t3/weird",
                    locked=" leading and trailing \n",
                ),
            ],
        )


class WorktreeAdminPrunerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.common = self.tmp / ".git"
        self.worktrees_dir = self.common / "worktrees"
        self.worktrees_dir.mkdir(parents=True)

    def _add_admin(self, name: str, gitdir_bytes: bytes) -> pathlib.Path:
        admin = self.worktrees_dir / name
        admin.mkdir()
        (admin / "gitdir").write_bytes(gitdir_bytes)
        return admin

    def test_missing_and_symlinked_worktrees_dir_and_non_dir_or_symlink_admin(self) -> None:
        missing_common = self.tmp / "missing-git"
        self.assertEqual(
            prune_worktree_admin_entries(missing_common, lambda _a, _w: True),
            WorktreeAdminPruneResult(),
        )

        # Symlinked worktrees dir must be skipped completely.
        real_wt_dir = self.tmp / "real-worktrees"
        real_wt_dir.mkdir()
        stale_inside = real_wt_dir / "stale"
        stale_inside.mkdir()
        (stale_inside / "gitdir").write_text(f"{self.tmp / 'gone' / '.git'}\n", encoding="utf-8")
        sym_common = self.tmp / "sym-git"
        sym_common.mkdir()
        (sym_common / "worktrees").symlink_to(real_wt_dir)
        self.assertEqual(
            prune_worktree_admin_entries(sym_common, lambda _a, _w: True),
            WorktreeAdminPruneResult(),
        )
        self.assertTrue(stale_inside.is_dir())

        # Symlinked admin dir and regular-file admin entry are skipped; valid stale dir is pruned.
        ext_admin = self.tmp / "ext-admin"
        ext_admin.mkdir()
        (ext_admin / "gitdir").write_text(f"{self.tmp / 'gone-ext' / '.git'}\n", encoding="utf-8")
        sym_admin = self.worktrees_dir / "sym-admin"
        sym_admin.symlink_to(ext_admin)
        file_admin = self.worktrees_dir / "not-a-dir"
        file_admin.write_text("oops\n", encoding="utf-8")
        ok_admin = self._add_admin("ok", f"{self.tmp / 'gone-ok' / '.git'}\n".encode())

        result = prune_worktree_admin_entries(self.common, lambda _a, _w: True)
        self.assertEqual([p.admin_name for p in result.pruned], ["ok"])
        self.assertEqual(result.errors, ())
        self.assertFalse(ok_admin.exists())
        self.assertTrue(sym_admin.is_symlink())
        self.assertTrue(ext_admin.is_dir())
        self.assertTrue(file_admin.is_file())

    def test_locked_regular_file_and_dangling_symlink_are_preserved(self) -> None:
        reg_locked = self._add_admin("reg-locked", f"{self.tmp / 'gone-1' / '.git'}\n".encode())
        (reg_locked / "locked").write_text("reason\n", encoding="utf-8")
        sym_locked = self._add_admin("sym-locked", f"{self.tmp / 'gone-2' / '.git'}\n".encode())
        (sym_locked / "locked").symlink_to(self.tmp / "missing-lock-target")
        unlocked = self._add_admin("unlocked", f"{self.tmp / 'gone-3' / '.git'}\n".encode())

        result = prune_worktree_admin_entries(self.common, lambda _a, _w: True)
        self.assertEqual([p.admin_name for p in result.pruned], ["unlocked"])
        self.assertTrue(reg_locked.is_dir())
        self.assertTrue(sym_locked.is_dir())
        self.assertFalse(unlocked.exists())

    def test_symlinked_and_fifo_gitdir_are_skipped_without_opening(self) -> None:
        real_gitdir = self.tmp / "real-gitdir"
        real_gitdir.write_text(f"{self.tmp / 'gone-sym' / '.git'}\n", encoding="utf-8")
        sym_admin = self.worktrees_dir / "sym-gitdir"
        sym_admin.mkdir()
        (sym_admin / "gitdir").symlink_to(real_gitdir)

        fifo_admin = self.worktrees_dir / "fifo-gitdir"
        fifo_admin.mkdir()
        os.mkfifo(fifo_admin / "gitdir")

        result = prune_worktree_admin_entries(self.common, lambda _a, _w: True)
        self.assertEqual(result, WorktreeAdminPruneResult())
        self.assertTrue(sym_admin.is_dir())
        self.assertTrue(fifo_admin.is_dir())

    def test_gitdir_decoding_crlf_trailing_spaces_and_invalid_contents(self) -> None:
        non_utf8_wt = os.fsdecode(os.fsencode(str(self.tmp)) + b"/wt-\xff")
        non_utf8 = self._add_admin("01-non-utf8", os.fsencode(non_utf8_wt) + b"/.git\n")
        crlf = self._add_admin("02-crlf", f"{self.tmp / 'wt-crlf' / '.git'}\r\n".encode())
        trailing_space_wt = f"{self.tmp}/wt-space "
        trailing_space = self._add_admin("03-space", f"{trailing_space_wt}/.git\n".encode())

        invalid_cases = {
            "10-empty": b"\n",
            "11-embedded-lf": f"{self.tmp / 'a'}\n/.git\n".encode(),
            "12-embedded-cr": f"{self.tmp / 'a'}\r/.git\n".encode(),
            "13-embedded-nul": f"{self.tmp / 'a'}\x00/.git\n".encode(),
            "14-not-dotgit": f"{self.tmp / 'a' / 'notgit'}\n".encode(),
            "15-root-parent": b"/.git\n",
            "16-dotdot-parent": b"/tmp/../.git\n",
        }
        invalid_admins = {name: self._add_admin(name, raw) for name, raw in invalid_cases.items()}

        seen: list[tuple[str, str]] = []

        def record(admin_name: str, wt_path: str) -> bool:
            seen.append((admin_name, wt_path))
            return True

        result = prune_worktree_admin_entries(self.common, record)
        self.assertEqual(
            seen,
            [
                ("01-non-utf8", non_utf8_wt),
                ("02-crlf", str(self.tmp / "wt-crlf")),
                ("03-space", trailing_space_wt),
            ],
        )
        self.assertEqual([p.admin_name for p in result.pruned], ["01-non-utf8", "02-crlf", "03-space"])
        self.assertFalse(non_utf8.exists())
        self.assertFalse(crlf.exists())
        self.assertFalse(trailing_space.exists())
        for name, admin in invalid_admins.items():
            self.assertTrue(admin.is_dir(), f"invalid entry {name} must be skipped")

    def test_relative_gitdir_trailing_slashes_and_symlink_dotdot_preservation(self) -> None:
        rel_admin = self._add_admin("01-rel", b"../../../wt-rel/.git\n")
        slash_admin = self._add_admin("02-slash", f"{self.tmp / 'wt-slash' / '.git'}///\n".encode())

        # Symlink + '..' pointing to a LIVE worktree must NOT be collapsed lexically into a missing path.
        ext_root = self.tmp / "ext-root"
        ext_sub = ext_root / "sub"
        ext_sub.mkdir(parents=True)
        live_ext = ext_root / "live-wt"
        live_ext.mkdir()
        link = self.tmp / "link-to-sub"
        link.symlink_to(ext_sub)
        dotdot_live = self._add_admin("03-dotdot", f"{link}/../live-wt/.git\n".encode())

        result = prune_worktree_admin_entries(self.common, lambda _a, _w: True)
        self.assertEqual([p.admin_name for p in result.pruned], ["01-rel", "02-slash"])
        self.assertEqual(result.pruned[0].worktree_path, str(rel_admin / "../../../wt-rel"))
        self.assertEqual(result.pruned[1].worktree_path, str(self.tmp / "wt-slash"))
        self.assertFalse(rel_admin.exists())
        self.assertFalse(slash_admin.exists())
        self.assertTrue(dotdot_live.is_dir(), "live symlink/.. worktree must be preserved")

    def test_predicate_runs_before_lstat_and_never_probes_rejected_eloop_path(self) -> None:
        loop_dir = self.tmp / "loop"
        loop_dir.symlink_to(loop_dir)
        loop_wt = f"{loop_dir}/wt"
        loop_admin = self._add_admin("01-loop", f"{loop_wt}/.git\n".encode())
        target_wt = str(self.tmp / "target-wt")
        target_admin = self._add_admin("02-target", f"{target_wt}/.git\n".encode())

        probed: list[str] = []
        real_lstat = os.lstat

        def spy_lstat(
            path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
            *,
            dir_fd: int | None = None,
        ) -> os.stat_result:
            probed.append(os.fsdecode(path))
            return real_lstat(path, dir_fd=dir_fd)

        with mock.patch("os.lstat", side_effect=spy_lstat):
            result = prune_worktree_admin_entries(
                self.common,
                lambda admin_name, _wt: admin_name == "02-target",
            )

        self.assertEqual([p.admin_name for p in result.pruned], ["02-target"])
        self.assertTrue(loop_admin.is_dir())
        self.assertFalse(target_admin.exists())
        self.assertNotIn(loop_wt, probed)
        self.assertIn(target_wt, probed)

    def test_live_and_broken_symlink_worktrees_dry_run_and_rmtree_errors(self) -> None:
        live_wt = self.tmp / "live-wt"
        live_wt.mkdir()
        live_admin = self._add_admin("01-live", f"{live_wt / '.git'}\n".encode())

        broken_wt = self.tmp / "broken-wt"
        broken_wt.symlink_to(self.tmp / "nonexistent-target")
        broken_admin = self._add_admin("02-broken", f"{broken_wt / '.git'}\n".encode())

        stale_admin = self._add_admin("03-stale", f"{self.tmp / 'gone-stale' / '.git'}\n".encode())

        dry = prune_worktree_admin_entries(self.common, lambda _a, _w: True, dry_run=True)
        self.assertEqual(
            dry.pruned,
            (PrunedWorktreeAdmin("03-stale", stale_admin, str(self.tmp / "gone-stale")),),
        )
        self.assertEqual(dry.errors, ())
        self.assertTrue(stale_admin.is_dir(), "dry_run must leave disk untouched")
        self.assertTrue(live_admin.is_dir())
        self.assertTrue(broken_admin.is_dir())

        # Failing rmtree while admin_dir still exists records WorktreeAdminPruneError.
        boom = PermissionError(errno.EACCES, "denied")
        with mock.patch("shutil.rmtree", side_effect=boom):
            failed = prune_worktree_admin_entries(self.common, lambda _a, _w: True)
        self.assertEqual(failed.pruned, ())
        self.assertEqual(len(failed.errors), 1)
        self.assertEqual(failed.errors[0].admin_name, "03-stale")
        self.assertIs(failed.errors[0].error, boom)
        self.assertTrue(stale_admin.is_dir())

        # Concurrent removal (rmtree raises FileNotFoundError after admin_dir is already gone) counts as pruned.
        real_rmtree = shutil.rmtree

        def remove_then_raise(path: pathlib.Path) -> None:
            real_rmtree(path)
            raise FileNotFoundError(errno.ENOENT, "already gone", str(path))

        with mock.patch("shutil.rmtree", side_effect=remove_then_raise):
            concurrent = prune_worktree_admin_entries(self.common, lambda _a, _w: True)
        self.assertEqual([p.admin_name for p in concurrent.pruned], ["03-stale"])
        self.assertEqual(concurrent.errors, ())
        self.assertFalse(stale_admin.exists())
        self.assertTrue(live_admin.is_dir())
        self.assertTrue(broken_admin.is_dir())

    def test_target_predicate_and_prune_for_paths_resolve_parent_symlinks_and_gate_eloop(self) -> None:
        # Empty/invalid target paths return empty without touching worktrees_dir.
        with mock.patch.object(pathlib.Path, "iterdir", side_effect=AssertionError("must not read worktrees_dir")):
            self.assertEqual(prune_worktree_admin_for_paths(self.common, "", "/", "."), WorktreeAdminPruneResult())

        real_parent = self.tmp / "real-parent"
        real_parent.mkdir()
        link_parent = self.tmp / "link-parent"
        link_parent.symlink_to(real_parent)

        target_via_link = link_parent / "my-wt"
        target_via_real = real_parent / "my-wt"
        admin_match = self._add_admin("01-match", f"{target_via_real / '.git'}\n".encode())

        loop_dir = self.tmp / "loop-dir"
        loop_dir.symlink_to(loop_dir)
        loop_admin = self._add_admin("02-loop", f"{loop_dir / 'other-wt' / '.git'}\n".encode())

        pred = worktree_target_predicate(target_via_link)
        self.assertTrue(pred("01-match", str(target_via_real)))
        self.assertFalse(pred("02-loop", f"{loop_dir}/other-wt"))

        with mock.patch("os.path.realpath", wraps=os.path.realpath) as spy_realpath:
            result = prune_worktree_admin_for_paths(self.common, target_via_link)
        self.assertEqual([p.admin_name for p in result.pruned], ["01-match"])
        self.assertFalse(admin_match.exists())
        self.assertTrue(loop_admin.is_dir())
        for call in spy_realpath.call_args_list:
            self.assertNotIn("loop-dir", os.fsdecode(call.args[0]))

    def test_target_paths_do_not_lexically_collapse_symlink_dotdot(self) -> None:
        ext_root = self.tmp / "ext-root"
        ext_sub = ext_root / "sub"
        ext_sub.mkdir(parents=True)
        link = self.tmp / "link-to-sub"
        link.symlink_to(ext_sub)

        unrelated = self._add_admin("01-unrelated", f"{self.tmp / 'my-wt' / '.git'}\n".encode())
        target = self._add_admin("02-target", f"{ext_root / 'my-wt' / '.git'}\n".encode())

        result = prune_worktree_admin_for_paths(self.common, f"{link}/../my-wt")
        self.assertEqual([p.admin_name for p in result.pruned], ["02-target"])
        self.assertFalse(target.exists())
        self.assertTrue(unrelated.is_dir(), "symlink/.. in target_paths must not collapse to tmp/my-wt")

    def test_lstat_non_enoent_errors_fail_closed_on_wt_path_and_rmtree_failure(self) -> None:
        unreadable_wt = str(self.tmp / "secret" / "live-wt")
        unreadable_admin = self._add_admin("01-unreadable", f"{unreadable_wt}/.git\n".encode())
        err_wt = str(self.tmp / "gone-err")
        err_admin = self._add_admin("02-err", f"{err_wt}/.git\n".encode())

        real_lstat = os.lstat

        def guarded_lstat(
            path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
            *,
            dir_fd: int | None = None,
        ) -> os.stat_result:
            text = os.fsdecode(path)
            if dir_fd is None and (text == unreadable_wt or text == str(err_admin)):
                raise PermissionError(errno.EACCES, "denied", text)
            return real_lstat(path, dir_fd=dir_fd)

        boom = PermissionError(errno.EACCES, "rmtree denied")
        with mock.patch("os.lstat", side_effect=guarded_lstat), mock.patch("shutil.rmtree", side_effect=boom):
            result = prune_worktree_admin_entries(self.common, lambda _a, _w: True)

        self.assertEqual(result.pruned, ())
        self.assertEqual(len(result.errors), 1)
        self.assertEqual(result.errors[0].admin_name, "02-err")
        self.assertIs(result.errors[0].error, boom)
        self.assertTrue(unreadable_admin.is_dir(), "EACCES on wt_path must fail closed and preserve admin dir")
        self.assertTrue(err_admin.is_dir())


class WorktreeTreeHelperTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="fathers-common-wt-helpers-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_nested_repository_ignores_top_git_and_finds_nested_dir_or_file(self) -> None:
        wt = self.tmp / "wt"
        (wt / ".git").mkdir(parents=True)
        (wt / "src").mkdir()
        self.assertIsNone(nested_repository(wt))

        nested_file = wt / "sub" / "child-wt"
        nested_file.mkdir(parents=True)
        (nested_file / ".git").write_text("gitdir: /tmp/x\n", encoding="utf-8")
        self.assertEqual(nested_repository(wt), os.path.join("sub", "child-wt"))

        (nested_file / ".git").unlink()
        (nested_file / ".git").mkdir()
        self.assertEqual(nested_repository(wt), os.path.join("sub", "child-wt"))

    def test_worktree_activity_uses_max_mtime_and_fails_safe_when_missing(self) -> None:
        wt = self.tmp / "wt"
        wt.mkdir()
        gitdir = self.tmp / "gitdir"
        (gitdir / "logs").mkdir(parents=True)
        head = gitdir / "HEAD"
        head.write_text("ref: refs/heads/main\n", encoding="utf-8")
        os.utime(wt, (1_700_000_000, 1_700_000_000))
        os.utime(head, (1_700_000_500, 1_700_000_500))
        self.assertEqual(worktree_activity(wt, gitdir=gitdir), 1_700_000_500.0)

        # Missing worktree + empty gitdir fails safe to time.time() without raising.
        with mock.patch("fathers_common.worktrees.time.time", return_value=1_700_009_999.0):
            self.assertEqual(worktree_activity(self.tmp / "missing", gitdir=""), 1_700_009_999.0)


@unittest.skipUnless(shutil.which("git"), "no git here")
class T3MultiRepoThreadTests(unittest.TestCase):
    GIT_ENV: ClassVar[dict[str, str]] = {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }

    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="fathers-common-t3-multi-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.t3_home = self.tmp / "t3home"
        self.t3_root = self.t3_home / "worktrees"
        self.t3_root.mkdir(parents=True)

    def _git(self, where: pathlib.Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(where), *args],
            capture_output=True,
            text=True,
            timeout=30,
            env={**os.environ, **self.GIT_ENV},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.strip()

    def _make_repo_with_origin(self, name: str) -> pathlib.Path:
        origin = self.tmp / f"{name}-origin.git"
        repo = self.tmp / name
        self._git(self.tmp, "init", "-q", "--bare", "-b", "main", str(origin))
        self._git(self.tmp, "init", "-q", "-b", "main", str(repo))
        (repo / "README.md").write_text("hi\n", encoding="utf-8")
        self._git(repo, "add", ".")
        self._git(repo, "commit", "-q", "-m", "init")
        self._git(repo, "remote", "add", "origin", str(origin))
        self._git(repo, "push", "-q", "origin", "main")
        self._git(repo, "fetch", "-q", "origin")
        return repo

    def _age_worktree(self, wt: pathlib.Path, seconds_ago: float) -> None:
        old = time.time() - seconds_ago
        gitdir = self._git(wt, "rev-parse", "--absolute-git-dir")
        for candidate in [str(wt), *(os.path.join(gitdir, n) for n in ("HEAD", "index", "logs/HEAD"))]:
            if os.path.exists(candidate):
                os.utime(candidate, (old, old))

    def test_t3_multi_repo_thread_dir_structure_and_env(self) -> None:
        thread = self.t3_root / "proj" / "t3-abc123"
        repo_a = thread / "repo-a"
        repo_a.mkdir(parents=True)

        with mock.patch.dict(os.environ, {"T3_HOME": str(self.t3_home)}):
            self.assertEqual(t3_worktrees_root(), self.t3_root)
            self.assertEqual(t3_multi_repo_thread_dir(repo_a), str(thread.resolve()))
            # Missing repo under existing thread still matches structurally (for prunable entries).
            self.assertEqual(t3_multi_repo_thread_dir(thread / "gone-repo"), str(thread.resolve()))
            # Single-repo T3 worktree (<root>/<repo>/t3-<id>) does NOT match multi-repo shape.
            self.assertIsNone(t3_multi_repo_thread_dir(self.t3_root / "repo-a" / "t3-single"))
            # Deeper child path does NOT match.
            self.assertIsNone(t3_multi_repo_thread_dir(repo_a / "subdir"))
            # Empty id after t3- does NOT match.
            self.assertIsNone(t3_multi_repo_thread_dir(self.t3_root / "proj" / "t3-" / "repo-a"))
            # Outside T3 root does NOT match.
            self.assertIsNone(t3_multi_repo_thread_dir(self.tmp / "other" / "proj" / "t3-abc123" / "repo-a"))

    def test_inspect_t3_multi_repo_thread_enumerates_siblings_and_fails_closed(self) -> None:
        repo_a = self._make_repo_with_origin("repo-a")
        repo_b = self._make_repo_with_origin("repo-b")
        thread = self.t3_root / "proj" / "t3-xyz"
        wt_a = thread / "repo-a"
        wt_b = thread / "repo-b"
        self._git(repo_a, "worktree", "add", "-q", "-b", "feat/x", str(wt_a), "origin/main")
        self._git(repo_b, "worktree", "add", "-q", "-b", "feat/x", str(wt_b), "origin/main")
        # Regular metadata file and non-Git subdir are ignored.
        (thread / ".DS_Store").write_bytes(b"meta")
        (thread / "notes").mkdir()

        info = inspect_t3_multi_repo_thread(wt_a, t3_root=self.t3_root)
        self.assertIsNotNone(info)
        assert info is not None
        self.assertEqual(info.thread_dir, str(thread.resolve()))
        self.assertEqual(info.siblings, (str(wt_b.resolve()),))
        self.assertEqual(info.unreadable, ())

        # Symlinked sibling fails closed via unreadable.
        sym = thread / "repo-sym"
        sym.symlink_to(self.tmp / "outside")
        info_sym = inspect_t3_multi_repo_thread(wt_a, t3_root=self.t3_root)
        assert info_sym is not None
        self.assertEqual(info_sym.unreadable, (str(sym),))
        self.assertIn("unreadable sibling repo-sym", t3_thread_sibling_refusal(info_sym) or "")
        sym.unlink()

        # EACCES probing sibling/.git fails closed.
        real_lstat = os.lstat

        def deny_sib_git(path: os.PathLike[str] | str, *args: object, **kwargs: object) -> os.stat_result:
            if os.fsdecode(path) == str(wt_b / ".git"):
                raise PermissionError(errno.EACCES, "denied", os.fsdecode(path))
            return real_lstat(path, *args, **kwargs)

        with mock.patch("os.lstat", side_effect=deny_sib_git):
            info_eacces = inspect_t3_multi_repo_thread(wt_a, t3_root=self.t3_root)
        assert info_eacces is not None
        self.assertEqual(info_eacces.unreadable, (str(wt_b),))

        # Symlinked thread directory fails closed.
        real_thread = self.tmp / "real-thread"
        real_thread.mkdir()
        link_thread = self.t3_root / "proj" / "t3-link"
        link_thread.symlink_to(real_thread)
        info_link = inspect_t3_multi_repo_thread(link_thread / "repo-a", t3_root=self.t3_root)
        assert info_link is not None
        self.assertEqual(info_link.unreadable, (str(link_thread),))

    def test_t3_thread_sibling_refusal_checks_clean_merged_idle_lock_and_keep(self) -> None:
        repo_a = self._make_repo_with_origin("repo-a")
        repo_b = self._make_repo_with_origin("repo-b")
        thread = self.t3_root / "proj" / "t3-unit"
        wt_a = thread / "repo-a"
        wt_b = thread / "repo-b"
        self._git(repo_a, "worktree", "add", "-q", "-b", "feat/u", str(wt_a), "origin/main")
        self._git(repo_b, "worktree", "add", "-q", "-b", "feat/u", str(wt_b), "origin/main")

        info = inspect_t3_multi_repo_thread(wt_a, t3_root=self.t3_root)
        assert info is not None
        self.assertIsInstance(info, T3MultiRepoThread)

        # Fresh sibling is active (< 7200s).
        why_active = t3_thread_sibling_refusal(info, idle_seconds=7200)
        self.assertIsNotNone(why_active)
        assert why_active is not None
        self.assertIn("active", why_active)

        self._age_worktree(wt_b, 3 * 3600)
        self.assertIsNone(t3_thread_sibling_refusal(info, idle_seconds=7200))

        # Dirty sibling refuses even when idle.
        (wt_b / "untracked.txt").write_text("wip\n", encoding="utf-8")
        self._age_worktree(wt_b, 3 * 3600)
        self.assertIn("uncommitted or untracked", t3_thread_sibling_refusal(info, idle_seconds=7200) or "")
        (wt_b / "untracked.txt").unlink()
        self._age_worktree(wt_b, 3 * 3600)

        # .keep on sibling refuses even when idle.
        (wt_b / ".keep").write_text("hold\n", encoding="utf-8")
        self._age_worktree(wt_b, 3 * 3600)
        self.assertIn(".keep", t3_thread_sibling_refusal(info, idle_seconds=7200) or "")
        (wt_b / ".keep").unlink()
        self._age_worktree(wt_b, 3 * 3600)

        # Locked sibling refuses.
        sib_gitdir = pathlib.Path(self._git(wt_b, "rev-parse", "--absolute-git-dir"))
        (sib_gitdir / "locked").write_text("busy\n", encoding="utf-8")
        self.assertIn("locked", t3_thread_sibling_refusal(info, idle_seconds=7200) or "")
        (sib_gitdir / "locked").unlink()

        # Unmerged commit on sibling refuses.
        (wt_b / "work.txt").write_text("wip\n", encoding="utf-8")
        self._git(wt_b, "add", "work.txt")
        self._git(wt_b, "commit", "-q", "-m", "unmerged")
        self._age_worktree(wt_b, 3 * 3600)
        self.assertIn("unmerged commits", t3_thread_sibling_refusal(info, idle_seconds=7200) or "")

        # Once pushed to origin/main, sibling passes again.
        self._git(wt_b, "push", "-q", "origin", "HEAD:refs/heads/main")
        self._git(wt_b, "fetch", "-q", "origin")
        self._age_worktree(wt_b, 3 * 3600)
        self.assertIsNone(t3_thread_sibling_refusal(info, idle_seconds=7200))

    def test_t3_multi_repo_edge_cases_symlink_project_broken_git_dead_lock_env_and_heads(self) -> None:
        # 1. T3_HOME unset, empty, and tilde-prefixed.
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("T3_HOME", None)
            self.assertEqual(t3_worktrees_root(), pathlib.Path.home() / ".t3" / "worktrees")
        with mock.patch.dict(os.environ, {"T3_HOME": ""}, clear=False):
            self.assertEqual(t3_worktrees_root(), pathlib.Path.home() / ".t3" / "worktrees")
        with mock.patch.dict(os.environ, {"T3_HOME": "~/.custom-t3"}, clear=False):
            self.assertEqual(t3_worktrees_root(), pathlib.Path.home() / ".custom-t3" / "worktrees")

        # 2. Symlinked <project> directory still resolves and checks siblings (F1).
        repo_a = self._make_repo_with_origin("sym-a")
        repo_b = self._make_repo_with_origin("sym-b")
        ext_proj = self.tmp / "ext-disk-proj"
        ext_thread = ext_proj / "t3-ext1"
        wt_a = ext_thread / "sym-a"
        wt_b = ext_thread / "sym-b"
        self._git(repo_a, "worktree", "add", "-q", "-b", "feat/sym", str(wt_a), "origin/main")
        self._git(repo_b, "worktree", "add", "-q", "-b", "feat/sym", str(wt_b), "origin/main")
        sym_proj = self.t3_root / "proj-link"
        sym_proj.symlink_to(ext_proj)
        listed_a = sym_proj / "t3-ext1" / "sym-a"
        (wt_b / "dirty.txt").write_text("wip\n", encoding="utf-8")
        info_sym_proj = inspect_t3_multi_repo_thread(listed_a, t3_root=self.t3_root)
        self.assertIsNotNone(info_sym_proj)
        assert info_sym_proj is not None
        self.assertEqual(info_sym_proj.siblings, (str(wt_b.resolve()),))
        self.assertIn("uncommitted or untracked", t3_thread_sibling_refusal(info_sym_proj) or "")
        (wt_b / "dirty.txt").unlink()

        # 3. Dead agent lock callback allows dead lock, keeps real/unreadable lock (F6).
        sib_gitdir = pathlib.Path(self._git(wt_b, "rev-parse", "--absolute-git-dir"))
        lock_file = sib_gitdir / "locked"
        lock_file.write_text("claude agent (pid 999999)\n", encoding="utf-8")
        self.assertIn("locked", t3_thread_sibling_refusal(info_sym_proj) or "")
        self.assertIsNone(
            t3_thread_sibling_refusal(info_sym_proj, is_dead_lock=lambda reason: "pid 999999" in reason)
        )
        lock_file.write_text("manual lock\n", encoding="utf-8")
        self.assertIn(
            "locked",
            t3_thread_sibling_refusal(info_sym_proj, is_dead_lock=lambda reason: "pid 999999" in reason) or "",
        )
        lock_file.unlink()

        # 4. Sibling with broken .git inside an enclosing outer repo fails closed (F3).
        outer = self.tmp / "outer-dotfiles"
        self._git(self.tmp, "init", "-q", "-b", "main", str(outer))
        (outer / ".gitignore").write_text("*\n", encoding="utf-8")
        self._git(outer, "add", "-f", ".gitignore")
        self._git(outer, "commit", "-q", "-m", "dotfiles")
        outer_t3 = outer / "t3root"
        outer_thread = outer_t3 / "proj" / "t3-corrupt"
        broken_sib = outer_thread / "broken-repo"
        (broken_sib / ".git").mkdir(parents=True)
        good_wt = outer_thread / "sym-a"
        self._git(repo_a, "worktree", "add", "-q", "-b", "feat/corrupt", str(good_wt), "origin/main")
        info_broken = inspect_t3_multi_repo_thread(good_wt, t3_root=outer_t3)
        assert info_broken is not None
        self.assertIn("is unreadable", t3_thread_sibling_refusal(info_broken) or "")

        # 5. Sibling with no origin (local main), detached HEAD, and unborn HEAD (F10).
        thread_heads = self.t3_root / "proj" / "t3-heads"
        local_sib = thread_heads / "local-only"
        self._git(self.tmp, "init", "-q", "-b", "main", str(local_sib))
        (local_sib / "a.txt").write_text("a\n", encoding="utf-8")
        self._git(local_sib, "add", "a.txt")
        self._git(local_sib, "commit", "-q", "-m", "local init")
        self._git(local_sib, "checkout", "-q", "--detach", "HEAD")
        wt_h = thread_heads / "sym-a"
        self._git(repo_a, "worktree", "add", "-q", "-b", "feat/heads", str(wt_h), "origin/main")
        info_heads = inspect_t3_multi_repo_thread(wt_h, t3_root=self.t3_root)
        assert info_heads is not None
        self.assertIsNone(t3_thread_sibling_refusal(info_heads))

        unborn_sib = thread_heads / "unborn"
        self._git(self.tmp, "init", "-q", "-b", "main", str(unborn_sib))
        info_unborn = inspect_t3_multi_repo_thread(wt_h, t3_root=self.t3_root)
        assert info_unborn is not None
        self.assertIsNotNone(t3_thread_sibling_refusal(info_unborn))

        # 6. UnicodeDecodeError is impossible under surrogateescape (F4): raw non-UTF-8 bytes in output survive.
        with mock.patch("fathers_common.worktrees.subprocess.run") as fake_run:
            fake_run.return_value = subprocess.CompletedProcess(
                args=["git"], returncode=0, stdout="?? \udc80bad\0", stderr=""
            )
            fake_thread = T3MultiRepoThread(
                thread_dir=str(ext_thread), repo_dir=str(wt_a), siblings=(str(wt_b),)
            )
            # First call is show-toplevel -> match wt_b, second is gitdir, third is status --porcelain -z.
            fake_run.side_effect = [
                subprocess.CompletedProcess(args=["git"], returncode=0, stdout=str(wt_b) + "\n", stderr=""),
                subprocess.CompletedProcess(args=["git"], returncode=0, stdout=str(sib_gitdir) + "\n", stderr=""),
                subprocess.CompletedProcess(args=["git"], returncode=0, stdout="?? \udc80bad\0", stderr=""),
            ]
            self.assertIn("uncommitted or untracked", t3_thread_sibling_refusal(fake_thread) or "")


if __name__ == "__main__":
    unittest.main()
