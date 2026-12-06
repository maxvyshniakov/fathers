"""Tests for `fathers_common.worktrees` (fathers#283)."""
from __future__ import annotations

import pathlib
import sys
import unittest

COMMON = pathlib.Path(__file__).resolve().parents[1]
if str(COMMON) not in sys.path:
    sys.path.insert(0, str(COMMON))

from fathers_common.worktrees import (  # noqa: E402
    PORCELAIN_Z_ARGS,
    PorcelainWorktree,
    parse_worktree_porcelain_z,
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


if __name__ == "__main__":
    unittest.main()
