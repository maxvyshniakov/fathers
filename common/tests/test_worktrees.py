"""Tests for `fathers_common.worktrees` (fathers#283, fathers#300)."""
from __future__ import annotations

import errno
import os
import pathlib
import shutil
import sys
import tempfile
import unittest
from unittest import mock

COMMON = pathlib.Path(__file__).resolve().parents[1]
if str(COMMON) not in sys.path:
    sys.path.insert(0, str(COMMON))

from fathers_common.worktrees import (  # noqa: E402
    PORCELAIN_Z_ARGS,
    PorcelainWorktree,
    PrunedWorktreeAdmin,
    WorktreeAdminPruneResult,
    nested_repository,
    parse_worktree_porcelain_z,
    prune_worktree_admin_entries,
    prune_worktree_admin_for_paths,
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


if __name__ == "__main__":
    unittest.main()
