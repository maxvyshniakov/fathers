"""Tests for `lanefather.worktrees._prune_admin_entry` via `fathers_common.worktrees` (fathers#300)."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

from lanefather import worktrees


class WorktreesAdminPruneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.common = self.tmp / ".git"
        self.worktrees_dir = self.common / "worktrees"
        self.worktrees_dir.mkdir(parents=True)

    def _add_admin(self, name: str, gitdir_bytes: bytes) -> Path:
        admin = self.worktrees_dir / name
        admin.mkdir()
        (admin / "gitdir").write_bytes(gitdir_bytes)
        return admin

    def test_symlinked_worktrees_dir_is_skipped(self) -> None:
        real_wt_dir = self.tmp / "real-worktrees"
        real_wt_dir.mkdir()
        stale = real_wt_dir / "stale"
        stale.mkdir()
        target = self.tmp / "gone-target"
        (stale / "gitdir").write_text(f"{target / '.git'}\n", encoding="utf-8")

        sym_common = self.tmp / "sym-git"
        sym_common.mkdir()
        (sym_common / "worktrees").symlink_to(real_wt_dir)

        worktrees._prune_admin_entry(str(sym_common), target)  # pyright: ignore[reportPrivateUsage]
        self.assertTrue(stale.is_dir())

    def test_guards_locked_symlink_fifo_non_utf8_live_broken_symlink_and_eloop(self) -> None:
        locked_target = self.tmp / "wt-locked"
        locked_admin = self._add_admin("locked-admin", f"{locked_target / '.git'}\n".encode())
        (locked_admin / "locked").symlink_to(self.tmp / "missing-lock-target")

        sym_target = self.tmp / "wt-sym"
        real_gitdir = self.tmp / "external-gitdir"
        real_gitdir.write_text(f"{sym_target / '.git'}\n", encoding="utf-8")
        sym_admin = self.worktrees_dir / "sym-gitdir"
        sym_admin.mkdir()
        (sym_admin / "gitdir").symlink_to(real_gitdir)

        fifo_admin = self.worktrees_dir / "fifo-gitdir"
        fifo_admin.mkdir()
        os.mkfifo(fifo_admin / "gitdir")

        non_utf8_admin = self._add_admin("non-utf8", b"/tmp/wt-\xff/.git\n")

        live_target = self.tmp / "wt-live"
        live_target.mkdir()
        live_admin = self._add_admin("live-admin", f"{live_target / '.git'}\n".encode())

        broken_target = self.tmp / "wt-broken"
        broken_target.symlink_to(self.tmp / "missing-target")
        broken_admin = self._add_admin("broken-admin", f"{broken_target / '.git'}\n".encode())

        loop_dir = self.tmp / "loop"
        loop_dir.symlink_to(loop_dir)
        loop_wt = f"{loop_dir}/other"
        loop_admin = self._add_admin("loop-admin", f"{loop_wt}/.git\n".encode())

        rel_target = self.tmp / "wt-rel"
        rel_admin = self._add_admin("rel-admin", b"../../../wt-rel/.git\n")

        probed: list[str] = []
        real_lexists = os.path.lexists

        def spy_lexists(path: str | bytes | os.PathLike[str] | os.PathLike[bytes]) -> bool:
            probed.append(os.fsdecode(path))
            return real_lexists(path)

        with mock.patch("os.path.lexists", side_effect=spy_lexists):
            worktrees._prune_admin_entry(  # pyright: ignore[reportPrivateUsage]
                str(self.common),
                locked_target,
                sym_target,
                live_target,
                broken_target,
                rel_target,
            )

        self.assertFalse(rel_admin.exists(), "relative stale target should be pruned")
        self.assertTrue(locked_admin.is_dir(), "dangling-symlink locked entry must be preserved")
        self.assertTrue(sym_admin.is_dir(), "symlinked gitdir must be skipped")
        self.assertTrue(fifo_admin.is_dir(), "FIFO gitdir must be skipped without blocking")
        self.assertTrue(non_utf8_admin.is_dir(), "unrelated non-UTF-8 entry must be preserved")
        self.assertTrue(live_admin.is_dir(), "live worktree target must be preserved")
        self.assertTrue(broken_admin.is_dir(), "broken-symlink worktree target must be preserved")
        self.assertTrue(loop_admin.is_dir(), "unrelated ELOOP entry must be preserved")
        self.assertNotIn(loop_wt, probed)


if __name__ == "__main__":
    unittest.main()
