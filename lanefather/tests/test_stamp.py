"""Tests for Lanefather's built-in verified-tree stamp ledger and CLI (lanefather.stamp, fathers#48)."""
from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from support import ROOT

from lanefather import config, gate, stamp, verify
from lanefather.errors import LaneError

PACKAGE = ROOT
FIXTURE_LEDGER = ROOT / "tests" / "fixtures" / "verified-tree-ledger.py"


def _run_git(cwd: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return result.stdout.strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _run_git(path, "init", "-q", "-b", "main")
    _run_git(path, "config", "user.name", "Test")
    _run_git(path, "config", "user.email", "test@example.com")
    return path


def _commit_files(repo: Path, files: dict[str, str | None], message: str = "change") -> tuple[str, str]:
    for rel, content in files.items():
        target = repo / rel
        if content is None:
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-q", "-m", message)
    return _run_git(repo, "rev-parse", "HEAD"), _run_git(repo, "rev-parse", "HEAD^{tree}")


class StampUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lanefather-stamp-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = _init_repo(self.tmp / "repo")
        self.common = Path(_run_git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))

    def test_a_stamp_names_its_platform_and_an_older_row_counts_as_made_here(self) -> None:
        sha, tree = _commit_files(self.repo, {"app.py": "1\n"}, "first")
        token = "a" * 32
        ledger = self.common / "verified-trees"
        stamp.add(self.common, tree, sha, "2027-01-02T00:00:00Z")
        stamp.add(self.common, tree, sha, "2027-01-02T00:00:01Z", token=token)
        rows = ledger.read_text(encoding="utf-8").splitlines()
        self.assertEqual(rows, [f"{tree} {sha} 2027-01-02T00:00:00Z {stamp.PLATFORM}",
                                f"{tree} {sha} 2027-01-02T00:00:01Z {token} {stamp.PLATFORM}"])
        self.assertRegex(stamp.PLATFORM, r"^[a-z0-9]+-(arm64|x64|\w+)$")
        self.assertEqual([entry.format_row() for entry in stamp.read_entries(self.common)], rows)
        stamp.abort(self.common, token)
        self.assertEqual(ledger.read_text(encoding="utf-8").splitlines(), rows[:1])

        _, docs = _commit_files(self.repo, {"NOTES.md": "n\n"}, "docs")
        for tail, here in (("", True), (f" {token}", True), (f" {stamp.PLATFORM}", True), (" plan9-mips", False),
                           (f" {token} plan9-mips", False)):
            ledger.write_text(f"{tree} {sha} 2027-01-02T00:00:00Z{tail}\n", encoding="utf-8")
            for rev in (tree, docs):  # the stamped tree, and Markdown on top of it
                with self.subTest(tail=tail, rev=rev):
                    self.assertTrue(stamp.check_tree(str(self.repo), self.common, rev).verified)
                    self.assertEqual(stamp.check_tree(str(self.repo), self.common, rev, platform=stamp.PLATFORM).verified,
                                     here)

    def test_record_and_exact_match_and_amend_invariance(self) -> None:
        sha1, tree1 = _commit_files(self.repo, {"app.py": "print('hi')\n"}, "initial")
        before = stamp.check_tree(str(self.repo), self.common, "HEAD")
        self.assertFalse(before.verified)
        self.assertIsNone(before.match)

        entry = stamp.add(self.common, tree1, sha1)
        self.assertEqual(entry.tree, tree1)
        self.assertEqual(entry.commit, sha1)

        exact = stamp.check_tree(str(self.repo), self.common, "HEAD")
        self.assertTrue(exact.verified)
        self.assertEqual(exact.match, "exact")
        self.assertEqual(exact.matched_tree, tree1)

        # Amending the commit message changes commit SHA but keeps tree hash identical.
        _run_git(self.repo, "commit", "--amend", "-q", "-m", "amended message")
        sha2 = _run_git(self.repo, "rev-parse", "HEAD")
        self.assertNotEqual(sha1, sha2)
        after_amend = stamp.check_tree(str(self.repo), self.common, sha2)
        self.assertTrue(after_amend.verified)
        self.assertEqual(after_amend.match, "exact")

    def test_md_only_change_counts_as_verified_and_code_change_invalidates(self) -> None:
        sha1, tree1 = _commit_files(self.repo, {"src/lib.py": "x = 1\n", "README.md": "v1\n"}, "base")
        stamp.add(self.common, tree1, sha1)

        # Adding and editing lowercase .md files only still counts as verified.
        sha_md, tree_md = _commit_files(
            self.repo,
            {"README.md": "v2\n", "docs/guide.md": "guide\n"},
            "docs update",
        )
        self.assertNotEqual(tree_md, tree1)
        md_result = stamp.check_tree(str(self.repo), self.common, sha_md)
        self.assertTrue(md_result.verified)
        self.assertEqual(md_result.match, "md-only")
        self.assertEqual(md_result.matched_tree, tree1)
        self.assertEqual(set(md_result.md_paths), {"README.md", "docs/guide.md"})

        # Uppercase .MD is not matched (case-sensitive .md rule).
        sha_upper_md, _ = _commit_files(self.repo, {"docs/NOTES.MD": "upper\n"}, "upper md")
        self.assertFalse(stamp.check_tree(str(self.repo), self.common, sha_upper_md).verified)
        _run_git(self.repo, "reset", "--hard", "-q", sha_md)

        # A non-.md change invalidates the stamp, even alongside a .md change.
        sha_code, _ = _commit_files(
            self.repo,
            {"README.md": "v3\n", "src/lib.py": "x = 2\n"},
            "code change",
        )
        code_result = stamp.check_tree(str(self.repo), self.common, sha_code)
        self.assertFalse(code_result.verified)
        self.assertIsNone(code_result.match)

        # A .mdx file is not .md and must not count as .md-only.
        _run_git(self.repo, "reset", "--hard", "-q", sha_md)
        sha_mdx, _ = _commit_files(self.repo, {"docs/page.mdx": "# mdx\n"}, "mdx change")
        self.assertFalse(stamp.check_tree(str(self.repo), self.common, sha_mdx).verified)

    def test_markdown_named_as_source_needs_its_own_verification(self) -> None:
        sha_base, tree_base = _commit_files(
            self.repo, {"app.py": "1\n", "release-notes/1.0.0.md": "one\n", "guide.md": "guide\n"}, "base"
        )
        stamp.add(self.common, tree_base, sha_base)

        def match(changes: Mapping[str, str | None], *md_source: str) -> str | None:
            _run_git(self.repo, "reset", "--hard", "-q", sha_base)
            sha, _ = _commit_files(self.repo, dict(changes))
            return stamp.check_tree(str(self.repo), self.common, sha, md_source=md_source).match

        notes = "release-notes/**"
        cases: dict[str, dict[str, str | None]] = {
            "added below": {"release-notes/unreleased/308.md": "new\n"},
            "changed": {"release-notes/1.0.0.md": "two\n"},
            "removed": {"release-notes/1.0.0.md": None},
            "moved out": {"release-notes/1.0.0.md": None, "docs/1.0.0.md": "one\n"},
            "beside documentation": {"release-notes/1.0.0.md": "two\n", "guide.md": "new\n"},
        }
        for name, changes in cases.items():
            with self.subTest(name):
                self.assertIsNone(match(changes, notes))
                self.assertEqual(match(changes), "md-only")  # without the key, as before
        self.assertEqual(match({"guide.md": "new\n", "docs/release-notes/a.md": "new\n"}, notes), "md-only")

        # The glob rules of the other path keys: `*` stays in a segment, a name without wildcards is a file or a folder.
        nested = {"release-notes/unreleased/308.md": "new\n"}
        self.assertEqual(match(nested, "release-notes/*"), "md-only")
        for pattern in ("release-notes", "release-notes/", "release-*/", "**/unreleased/*.md", "{app,release-notes}/**"):
            with self.subTest(pattern):
                self.assertIsNone(match(nested, pattern))
        self.assertIsNone(match({"guide.md": "new\n"}, "docs/**", "guide.md"))

    def test_missing_stamped_tree_in_ledger_is_skipped_cleanly(self) -> None:
        sha1, tree1 = _commit_files(self.repo, {"a.py": "1\n"}, "base")
        stamp.add(self.common, "0" * 40, "1" * 40, "2026-01-01T00:00:00Z")
        stamp.add(self.common, tree1, sha1)
        sha_md, _ = _commit_files(self.repo, {"NOTES.md": "hi\n"}, "notes")
        result = stamp.check_tree(str(self.repo), self.common, sha_md)
        self.assertTrue(result.verified)
        self.assertEqual(result.match, "md-only")
        self.assertEqual(result.matched_tree, tree1)

    def test_retention_and_transaction_abort_and_complete_match_fixture_contract(self) -> None:
        ledger_dir = self.tmp / "ledger"
        ledger_dir.mkdir()
        for index in range(52):
            stamp.add(ledger_dir, f"{index:040x}", f"{index:040x}", f"2026-01-01T00:00:{index % 60:02d}Z")
        entries = stamp.read_entries(ledger_dir)
        self.assertEqual(len(entries), 50)
        self.assertEqual(entries[0].tree, f"{2:040x}")
        self.assertEqual(entries[-1].tree, f"{51:040x}")

        token_a = "a" * 32
        token_b = "b" * 32
        before_rows = (ledger_dir / "verified-trees").read_text(encoding="utf-8").splitlines()
        stamp.add(ledger_dir, "c" * 40, "c" * 40, "2026-01-02T00:00:00Z", token=token_a)
        self.assertTrue(stamp.journal_path(ledger_dir, token_a).exists())
        # Duplicate token is refused.
        with self.assertRaisesRegex(ValueError, "already used"):
            stamp.add(ledger_dir, "d" * 40, "d" * 40, "2026-01-02T00:00:01Z", token=token_a)

        # Interleaved second writer commits and completes, then first aborts and restores its evicted row.
        stamp.add(ledger_dir, "e" * 40, "e" * 40, "2026-01-02T00:00:02Z", token=token_b)
        stamp.complete(ledger_dir, token_b)
        self.assertFalse(stamp.journal_path(ledger_dir, token_b).exists())

        stamp.abort(ledger_dir, token_a)
        self.assertFalse(stamp.journal_path(ledger_dir, token_a).exists())
        after_rows = (ledger_dir / "verified-trees").read_text(encoding="utf-8").splitlines()
        self.assertFalse(any(token_a in row for row in after_rows))
        self.assertIn(before_rows[0], after_rows)
        self.assertTrue(any(token_b in row for row in after_rows))

    def test_start_and_finish_enforce_clean_unchanged_tree_and_match_verify_regex(self) -> None:
        _, tree1 = _commit_files(self.repo, {"app.py": "v1\n"}, "base")
        snap = " ".join(stamp.snapshot(str(self.repo)))
        self.assertEqual(snap, f"{tree1} clean")

        # Clean run stamps and emits standard line parsed by verify.stamp_result.
        ok, reason, entry = stamp.finish(str(self.repo), self.common, snap)
        self.assertTrue(ok)
        self.assertEqual(reason, "")
        assert entry is not None
        line = stamp.stamp_line(entry.tree)
        self.assertEqual(verify.stamp_of(line + "\n"), {"stamped": True, "tree": tree1, "reason": None})

        # Dirtying a tracked file during the run prevents stamping.
        (self.repo / "app.py").write_text("dirty\n", encoding="utf-8")
        ok_dirty, reason_dirty, entry_dirty = stamp.finish(str(self.repo), self.common, snap)
        self.assertFalse(ok_dirty)
        self.assertIsNone(entry_dirty)
        self.assertIn("tracked files changed during the run", reason_dirty)
        not_line = stamp.not_stamped_line(reason_dirty)
        self.assertEqual(
            verify.stamp_of(not_line + "\n"),
            {"stamped": False, "tree": None, "reason": "tracked files changed during the run"},
        )

    def test_malformed_and_option_like_ledger_rows_cannot_inject_or_bypass(self) -> None:
        _commit_files(self.repo, {"app.py": "1\n"}, "base")
        pwned = self.tmp / "pwned-output"
        ledger = self.common / "verified-trees"
        ledger.write_text(
            f"--output={pwned} - x\n"
            "not-a-valid-sha - 2026-01-01T00:00:00Z\n"
            "--stat - 2026-01-01T00:00:00Z\n",
            encoding="utf-8",
        )
        self.assertEqual(stamp.read_entries(self.common), [])
        result = stamp.check_tree(str(self.repo), self.common, "HEAD")
        self.assertFalse(result.verified)
        self.assertIsNone(result.match)
        self.assertFalse(pwned.exists())

    def test_config_rejects_stamp_file_path_traversal_and_dotfiles(self) -> None:
        for bad in ("../../escaped", "sub/ledger", r"sub\ledger", ".hidden", "..", ""):
            with self.subTest(stamp_file=bad), self.assertRaisesRegex(LaneError, "stamp_file"):
                config.parse({"gate": {"stamp_file": bad}})

    def test_config_reads_md_source_and_refuses_values_that_name_no_path(self) -> None:
        self.assertEqual(config.parse({}).md_source, ())
        self.assertEqual(config.parse({"gate": {"md_source": "notes/**"}}).md_source, ("notes/**",))
        self.assertEqual(config.parse({"gate": {"md_source": ["a/**", "B.md"]}}).md_source, ("a/**", "B.md"))
        for bad in (True, 3, {"a": "b"}, ["a/**", 3], "", ["a/**", " "], ["/"], ["./a/**"], ["../a/**"], ["!a/**"],
                    [" a/**"], [r"a\**"], ["{a/**"]):
            with self.subTest(md_source=bad), self.assertRaisesRegex(LaneError, r"\[gate\] md_source "):
                config.parse({"gate": {"md_source": bad}})

    def test_config_reads_review_ui_paths_and_keeps_the_review_ui_ledger_apart(self) -> None:
        default = config.parse({})
        self.assertEqual(default.review_ui_paths, ())
        self.assertEqual(default.review_ui_stamp_file, "reviewed-ui-trees")
        named = config.parse({"gate": {"review_ui_paths": ["apps/web/**", "packages/ui"],
                                       "review_ui_stamp_file": "screens-seen"}})
        self.assertEqual(named.review_ui_paths, ("apps/web/**", "packages/ui"))
        self.assertEqual(named.review_ui_stamp_file, "screens-seen")
        self.assertEqual(config.parse({"gate": {"review_ui_paths": "apps/web/**"}}).review_ui_paths, ("apps/web/**",))
        for bad in (True, 3, ["apps/**", 3], "", ["/"], ["./apps/**"], ["../apps/**"], ["!apps/**"], [r"apps\**"],
                    ["{apps/**"]):
            with self.subTest(review_ui_paths=bad), self.assertRaisesRegex(LaneError, r"\[gate\] review_ui_paths "):
                config.parse({"gate": {"review_ui_paths": bad}})
        for bad_file in ("../escaped", ".hidden", ""):
            with self.subTest(review_ui_stamp_file=bad_file), self.assertRaisesRegex(LaneError, "review_ui_stamp_file"):
                config.parse({"gate": {"review_ui_stamp_file": bad_file}})
        # A verification or blind-review ledger never doubles as the UI review ledger.
        for shared in ({"review_ui_stamp_file": "verified-trees"}, {"review_ui_stamp_file": "reviewed-trees"},
                       {"review_stamp_file": "seen", "review_ui_stamp_file": "seen"},
                       {"stamp_file": "reviewed-ui-trees"}):
            with self.subTest(gate=shared), self.assertRaisesRegex(LaneError, "review_ui_stamp_file"):
                config.parse({"gate": shared})

    def test_config_refuses_stamp_ledgers_that_are_one_file_where_case_does_not_count(self) -> None:
        """macOS opens `Seen` and `seen` as one file, and two names that differ in Unicode composition likewise."""
        for names, keys in (
            ({"stamp_file": "seen", "review_stamp_file": "seen"}, "review_stamp_file .* stamp_file"),
            ({"stamp_file": "Fast-Verified-Trees"}, "stamp_file .* short gate"),
            ({"stamp_file": "Reviewed-Trees"}, "review_stamp_file .* stamp_file"),
            ({"review_stamp_file": "VERIFIED-trees"}, "review_stamp_file .* stamp_file"),
            ({"review_ui_stamp_file": "Verified-Trees"}, "review_ui_stamp_file .* stamp_file"),
            ({"review_stamp_file": "Seen", "review_ui_stamp_file": "sEEN"}, "review_ui_stamp_file .* review_stamp_file"),
            ({"stamp_file": "caf\u00e9", "review_stamp_file": "cafe\u0301"}, "review_stamp_file .* stamp_file"),
        ):
            with self.subTest(gate=names), self.assertRaisesRegex(LaneError, keys):
                config.parse({"gate": names})
        apart = config.parse({"gate": {"stamp_file": "A", "review_stamp_file": "b", "review_ui_stamp_file": "C"}})
        self.assertEqual((apart.stamp_file, apart.review_stamp_file, apart.review_ui_stamp_file), ("A", "b", "C"))

    def test_review_ui_stamp_covers_trees_whose_ui_paths_are_unchanged(self) -> None:
        ui = ("apps/web/**", "packages/ui")
        sha1, tree1 = _commit_files(self.repo, {"apps/web/page.tsx": "a\n", "server/api.py": "x = 1\n"}, "screen")

        def check(rev: str = "HEAD", paths: tuple[str, ...] = ui) -> stamp.CheckResult:
            return stamp.check_review_ui(str(self.repo), self.common, rev, ui_paths=paths)

        self.assertFalse(check().verified)
        entry = stamp.record_review_ui(str(self.repo), self.common, sha1)
        self.assertEqual((entry.tree, entry.commit), (tree1, sha1))
        self.assertEqual([e.tree for e in stamp.read_entries(self.common, stamp_file="reviewed-ui-trees")], [tree1])
        # The other ledgers stay empty: a UI review is neither a verification nor a blind review.
        self.assertEqual(stamp.read_entries(self.common), [])
        self.assertEqual(stamp.read_entries(self.common, stamp_file=stamp.REVIEW_STAMP_FILE), [])
        exact = check()
        self.assertEqual((exact.verified, exact.match, exact.matched_tree), (True, "exact", tree1))

        # A change outside the UI paths leaves the reviewed screens as they were.
        _commit_files(self.repo, {"server/api.py": "x = 2\n", "docs/notes.md": "n\n"}, "server")
        same_ui = check()
        self.assertEqual((same_ui.verified, same_ui.match, same_ui.matched_tree), (True, "ui-unchanged", tree1))

        # Any UI path that differs needs its own look: an edit, a new file, Markdown below a UI path, a removal.
        cases: tuple[tuple[dict[str, str | None], str], ...] = (
            ({"apps/web/page.tsx": "b\n"}, "edit"),
            ({"packages/ui/button.css": "c\n"}, "new file"),
            ({"apps/web/content/intro.md": "d\n"}, "Markdown below a UI path"),
            ({"apps/web/page.tsx": None}, "removal"),
        )
        for files, why in cases:
            with self.subTest(why=why):
                _commit_files(self.repo, files, why)
                changed = check()
                self.assertFalse(changed.verified)
                self.assertIsNone(changed.match)
                _run_git(self.repo, "reset", "-q", "--hard", "HEAD~1")

        # Without UI paths the ledger reads like the others: exact, or `.md`-only.
        self.assertFalse(check(paths=()).verified)
        _run_git(self.repo, "reset", "-q", "--hard", sha1)
        _commit_files(self.repo, {"docs/notes.md": "n\n"}, "docs")
        self.assertEqual(check(paths=()).match, "md-only")

    def test_square_brackets_in_a_glob_are_literal_so_a_route_directory_names_everything_below_it(self) -> None:
        """Brackets are no wildcard here (`*`, `?`, `**`, `{a,b}` are): `app/[id]` is a directory like any other."""
        below = ["apps/web/app/[id]/page.tsx", "apps/web/app/[id]/edit/form.tsx", "apps/web/app/[id]"]
        self.assertEqual(stamp.named_paths(below, ["apps/web/app/[id]"]), below)
        self.assertEqual(stamp.named_paths(below, ["apps/web/app/[id]/"]), below)
        self.assertEqual(stamp.named_paths(below, ["apps/web/app/[id]/**"]), below)
        self.assertEqual(stamp.named_paths(["apps/web/[slug].tsx"], ["apps/web/[slug].tsx"]), ["apps/web/[slug].tsx"])
        # Literal: the brackets are not a character class, and a sibling is not named.
        self.assertEqual(stamp.named_paths(["apps/web/app/i/page.tsx", "apps/web/app/[idx]/page.tsx"],
                                           ["apps/web/app/[id]"]), [])
        # A real wildcard still keeps the pattern as written.
        self.assertEqual(stamp.named_paths(["apps/web/app/[id]/page.tsx", "apps/web/app/[id]/a/page.tsx"],
                                           ["apps/web/app/[id]/*.tsx"]), ["apps/web/app/[id]/page.tsx"])
        # The same grammar decides which Markdown is source.
        self.assertFalse(stamp.is_md_path("notes/[draft]/a.md", ["notes/[draft]"]))
        self.assertTrue(stamp.is_md_path("notes/other/a.md", ["notes/[draft]"]))

    def test_differential_parity_with_fixture_ledger(self) -> None:
        shipped_dir = self.tmp / "shipped"
        fixture_dir = self.tmp / "fixture"
        shipped_dir.mkdir()
        fixture_dir.mkdir()

        def apply(op: str, *args: str) -> None:
            stamp.mutate(shipped_dir, op, list(args))
            res = subprocess.run(
                [sys.executable, str(FIXTURE_LEDGER), str(fixture_dir), op, *args],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)

        for index in range(52):
            apply("add", f"{index:040x}", f"{index:040x}", f"2026-01-01T00:00:{index % 60:02d}Z")
        token_a = "1" * 32
        token_b = "2" * 32
        token_c = "3" * 32
        apply("add", "a" * 40, "a" * 40, "2026-01-02T00:00:00Z", token_a)
        apply("add", "b" * 40, "b" * 40, "2026-01-02T00:00:01Z", token_b)
        apply("complete", token_b)
        apply("add", "c" * 40, "c" * 40, "2026-01-02T00:00:02Z", token_c)
        apply("abort", token_a)
        apply("abort", token_c)

        self.assertEqual(
            (shipped_dir / "verified-trees").read_bytes(),
            (fixture_dir / "verified-trees").read_bytes(),
        )
        self.assertEqual(
            sorted(p.name for p in shipped_dir.glob("verified-tree-transaction-*.json")),
            sorted(p.name for p in fixture_dir.glob("verified-tree-transaction-*.json")),
        )

    def test_gate_and_promote_support_builtin_stamp_tool(self) -> None:
        sha1, tree1 = _commit_files(self.repo, {"verify.sh": "#!/bin/sh\nexit 0\n", "app.py": "1\n"}, "base")
        cfg = config.parse({"gate": {"stamp_tool": "builtin"}})
        self.assertFalse(gate.verified(str(self.repo), str(self.common), sha1, cfg))

        stamp.add(self.common, tree1, sha1)
        self.assertTrue(gate.verified(str(self.repo), str(self.common), sha1, cfg))

        # .md-only commit is verified under stamp_tool = "builtin" without an external pre-push script.
        sha_md, _ = _commit_files(self.repo, {"CHANGELOG.md": "- note\n"}, "docs")
        self.assertTrue(gate.verified(str(self.repo), str(self.common), sha_md, cfg))

        # Non-.md commit is not verified.
        sha_code, _ = _commit_files(self.repo, {"app.py": "2\n"}, "code")
        self.assertFalse(gate.verified(str(self.repo), str(self.common), sha_code, cfg))


class StampCLITests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lanefather-stamp-cli-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = _init_repo(self.tmp / "repo")
        self.env = {
            k: v for k, v in os.environ.items()
            if not k.startswith(("LANEFATHER_", "STRAYLIGHT_"))
        }
        self.env["PYTHONPATH"] = str(PACKAGE)
        self.env["HOME"] = str(self.tmp)

    def run_cli(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "lanefather", *args],
            cwd=cwd or self.repo,
            env=self.env,
            capture_output=True,
            text=True,
        )

    def test_kind_full_answers_for_a_full_stamp_made_here(self) -> None:
        sha, tree = _commit_files(self.repo, {"app.py": "1\n"}, "first")
        ledger = self.repo / ".git" / "verified-trees"
        for row, verified in (("", False), (f"{tree} {sha} 2027-01-02T00:00:00Z plan9-mips\n", False),
                              (f"{tree} {sha} 2027-01-02T00:00:00Z\n", True)):
            with self.subTest(row=row):
                ledger.write_text(row, encoding="utf-8")
                res = self.run_cli("stamp", "check", sha, "--kind", "full", "--json")
                self.assertEqual(res.returncode, 0 if verified else 1, res.stderr)
                data = json.loads(res.stdout)
                self.assertEqual((data["v"], data["kind"], data["verified"], data["platform"], data["reviewed"]),
                                 (1, "full", verified, stamp.PLATFORM, None))
        for args in (("record",), ("list",), ("review",), ("check", "--review"),
                     ("check", "--file", config.FAST_STAMP_FILE)):
            with self.subTest(args=args):
                self.assertEqual(self.run_cli("stamp", *args, "--kind", "full").returncode, 2)

    def test_cli_record_check_list_and_json(self) -> None:
        sha1, tree1 = _commit_files(self.repo, {"main.py": "print(1)\n"}, "initial")

        # Unstamped check exits 1 with valid v=1 JSON.
        miss = self.run_cli("stamp", "check", "--json")
        self.assertEqual(miss.returncode, 1)
        miss_data = json.loads(miss.stdout)
        self.assertEqual(miss_data["v"], 1)
        self.assertFalse(miss_data["verified"])
        self.assertEqual(miss_data["tree"], tree1)

        # Record emits standard stamp line parseable by verify.stamp_of.
        rec = self.run_cli("stamp", "record")
        self.assertEqual(rec.returncode, 0, rec.stderr)
        self.assertEqual(verify.stamp_of(rec.stdout), {"stamped": True, "tree": tree1, "reason": None})

        # Check exits 0 for exact match.
        hit = self.run_cli("stamp", "check", sha1, "--json")
        self.assertEqual(hit.returncode, 0, hit.stderr)
        hit_data = json.loads(hit.stdout)
        self.assertEqual(hit_data["v"], 1)
        self.assertTrue(hit_data["verified"])
        self.assertEqual(hit_data["match"], "exact")

        # .md-only change exits 0 with match="md-only".
        _, tree_md = _commit_files(self.repo, {"README.md": "docs\n"}, "readme")
        md_hit = self.run_cli("stamp", "check", "--json")
        self.assertEqual(md_hit.returncode, 0, md_hit.stderr)
        md_data = json.loads(md_hit.stdout)
        self.assertEqual(md_data["match"], "md-only")
        self.assertEqual(md_data["tree"], tree_md)
        self.assertEqual(md_data["matched_tree"], tree1)
        self.assertEqual(md_data["md_paths"], ["README.md"])

        # `[gate] md_source` names Markdown that counts as source; an invalid value is refused, not ignored.
        (self.repo / ".lanefather.toml").write_text('[gate]\nmd_source = ["README.md"]\n', encoding="utf-8")
        source = self.run_cli("stamp", "check", "--json")
        self.assertEqual(source.returncode, 1, source.stderr)
        self.assertFalse(json.loads(source.stdout)["verified"])
        (self.repo / ".lanefather.toml").write_text('[gate]\nmd_source = 3\n', encoding="utf-8")
        invalid = self.run_cli("stamp", "check")
        self.assertEqual((invalid.returncode, invalid.stdout), (1, ""))
        self.assertIn("[gate] md_source", invalid.stderr)
        (self.repo / ".lanefather.toml").unlink()

        # List shows the recorded entry in text and JSON.
        listed = self.run_cli("stamp", "list", "--json")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        list_data = json.loads(listed.stdout)
        self.assertEqual(list_data["v"], 1)
        self.assertEqual(len(list_data["entries"]), 1)
        self.assertEqual(list_data["entries"][0]["tree"], tree1)

    def test_cli_start_finish_abort_and_usage_errors(self) -> None:
        _, tree1 = _commit_files(self.repo, {"main.py": "print(1)\n"}, "initial")
        started = self.run_cli("stamp", "start")
        self.assertEqual(started.returncode, 0, started.stderr)
        token = "0123456789abcdef0123456789abcdef"

        finished = self.run_cli("stamp", "finish", started.stdout.strip(), "--token", token)
        self.assertEqual(finished.returncode, 0, finished.stderr)
        self.assertEqual(verify.stamp_of(finished.stdout), {"stamped": True, "tree": tree1, "reason": None})
        self.assertEqual(self.run_cli("stamp", "check").returncode, 0)

        aborted = self.run_cli("stamp", "abort", token)
        self.assertEqual(aborted.returncode, 0, aborted.stderr)
        self.assertEqual(self.run_cli("stamp", "check").returncode, 1)

        # Usage errors exit 2.
        bad_token = self.run_cli("stamp", "record", "--token", "not-hex")
        self.assertEqual(bad_token.returncode, 2)
        bad_flag = self.run_cli("stamp", "check", "--token", token)
        self.assertEqual(bad_flag.returncode, 2)
        bad_file = self.run_cli("stamp", "check", "--file", "../../escaped")
        self.assertEqual(bad_file.returncode, 2)
        bad_dotfile = self.run_cli("stamp", "list", "--file", ".hidden")
        self.assertEqual(bad_dotfile.returncode, 2)
        bad_rev = self.run_cli("stamp", "check", "nonexistent-ref-xyz")
        self.assertEqual(bad_rev.returncode, 2)
        other_token = "fedcba9876543210fedcba9876543210"
        conflict = self.run_cli("stamp", "abort", token, "--token", other_token)
        self.assertEqual(conflict.returncode, 2)

        # Ledger-state error (reused token) exits 1 (LaneError), not 2 (LaneUsageError).
        first_rec = self.run_cli("stamp", "record", "--token", other_token)
        self.assertEqual(first_rec.returncode, 0, first_rec.stderr)
        dup_rec = self.run_cli("stamp", "record", "--token", other_token)
        self.assertEqual(dup_rec.returncode, 1)
        self.assertIn("already used", dup_rec.stderr)

        # Outside a git repo exits 1 cleanly.
        outside = self.tmp / "not-a-repo"
        outside.mkdir()
        out_res = self.run_cli("stamp", "check", cwd=outside)
        self.assertEqual(out_res.returncode, 1)
        self.assertIn("not in a Git repository", out_res.stderr)

    def test_cli_review_stamp_and_check_review(self) -> None:
        sha1, tree1 = _commit_files(self.repo, {"app.py": "x = 1\n"}, "feat")

        miss = self.run_cli("stamp", "check", "--review", "--json")
        self.assertEqual(miss.returncode, 1)
        miss_data = json.loads(miss.stdout)
        self.assertEqual(miss_data["kind"], "review")
        self.assertFalse(miss_data["reviewed"])
        self.assertFalse(miss_data["verified"])

        rec = self.run_cli("stamp", "review", sha1, "--json")
        self.assertEqual(rec.returncode, 0, rec.stderr)
        rec_data = json.loads(rec.stdout)
        self.assertEqual(rec_data["kind"], "review")
        self.assertEqual(rec_data["tree"], tree1)
        self.assertTrue(rec_data["ledger"].endswith("reviewed-trees"))

        # Verified-trees ledger is still empty (review and verify stamps stay separate).
        self.assertEqual(self.run_cli("stamp", "check").returncode, 1)

        # Review stamp matches exact tree and .md-only changes.
        hit = self.run_cli("stamp", "check", "--review", "--json")
        self.assertEqual(hit.returncode, 0, hit.stderr)
        self.assertTrue(json.loads(hit.stdout)["reviewed"])

        _commit_files(self.repo, {"NOTES.md": "doc update\n"}, "docs")
        md_hit = self.run_cli("stamp", "check", "--review", "--json")
        self.assertEqual(md_hit.returncode, 0, md_hit.stderr)
        self.assertEqual(json.loads(md_hit.stdout)["match"], "md-only")

        _commit_files(self.repo, {"app.py": "x = 2\n"}, "code change")
        self.assertEqual(self.run_cli("stamp", "check", "--review").returncode, 1)

        listed = self.run_cli("stamp", "list", "--review", "--json")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(len(json.loads(listed.stdout)["entries"]), 1)

    def test_cli_review_ui_stamp_kind_keeps_the_other_kinds_as_they_were(self) -> None:
        (self.repo / ".lanefather.toml").write_text('[gate]\nreview_ui_paths = ["web/**"]\n', encoding="utf-8")
        sha1, tree1 = _commit_files(self.repo, {"web/page.tsx": "a\n", "app.py": "x = 1\n"}, "screen")

        miss = self.run_cli("stamp", "check", "--kind", "review-ui", "--json")
        self.assertEqual(miss.returncode, 1)
        miss_data = json.loads(miss.stdout)
        self.assertEqual((miss_data["kind"], miss_data["verified"], miss_data["reviewed"]), ("review-ui", False, False))
        self.assertIn("is not UI-reviewed", self.run_cli("stamp", "check", "--kind", "review-ui").stdout)

        rec = self.run_cli("stamp", "review-ui", sha1, "--json")
        self.assertEqual(rec.returncode, 0, rec.stderr)
        rec_data = json.loads(rec.stdout)
        self.assertEqual((rec_data["kind"], rec_data["tree"]), ("review-ui", tree1))
        self.assertTrue(rec_data["ledger"].endswith("/reviewed-ui-trees"))
        self.assertEqual(rec_data["line"], f"UI-reviewed tree {tree1} stamped.")

        # The three ledgers stay apart: a UI review is no verification and no blind review, nor the reverse.
        self.assertEqual(self.run_cli("stamp", "check").returncode, 1)
        self.assertEqual(self.run_cli("stamp", "check", "--review").returncode, 1)
        self.assertEqual(self.run_cli("stamp", "check", "--kind", "review").returncode, 1)
        hit = self.run_cli("stamp", "check", "--kind", "review-ui", "--json")
        self.assertEqual(hit.returncode, 0, hit.stderr)
        self.assertEqual(json.loads(hit.stdout)["match"], "exact")

        # A tree that differs outside `[gate] review_ui_paths` keeps the stamp; one that differs inside loses it.
        _commit_files(self.repo, {"app.py": "x = 2\n"}, "server")
        kept = self.run_cli("stamp", "check", "--kind", "review-ui", "--json")
        self.assertEqual(kept.returncode, 0, kept.stderr)
        kept_data = json.loads(kept.stdout)
        self.assertEqual((kept_data["match"], kept_data["matched_tree"]), ("ui-unchanged", tree1))
        self.assertIn("no UI path differs", self.run_cli("stamp", "check", "--kind", "review-ui").stdout)
        sha3, tree3 = _commit_files(self.repo, {"web/page.tsx": "b\n"}, "screen again")
        self.assertEqual(self.run_cli("stamp", "check", "--kind", "review-ui").returncode, 1)

        # `record --kind` is the long form of the `review` and `review-ui` actions.
        long_ui = self.run_cli("stamp", "record", sha3, "--kind", "review-ui", "--json")
        self.assertEqual(long_ui.returncode, 0, long_ui.stderr)
        self.assertEqual((json.loads(long_ui.stdout)["kind"], json.loads(long_ui.stdout)["tree"]), ("review-ui", tree3))
        long_review = self.run_cli("stamp", "record", "--kind", "review", "--json")
        self.assertEqual(long_review.returncode, 0, long_review.stderr)
        self.assertEqual(json.loads(long_review.stdout)["line"], f"Reviewed tree {tree3} stamped.")
        self.assertEqual(self.run_cli("stamp", "check", "--review").returncode, 0)
        self.assertEqual(self.run_cli("stamp", "check").returncode, 1)

        listed = json.loads(self.run_cli("stamp", "list", "--kind", "review-ui", "--json").stdout)
        self.assertEqual((listed["kind"], [e["tree"] for e in listed["entries"]]), ("review-ui", [tree1, tree3]))
        self.assertEqual(json.loads(self.run_cli("stamp", "list", "--json").stdout)["entries"], [])

        # Two kinds in one command, or a token on the review actions, are usage errors.
        for argv in (
            ("stamp", "review", "--kind", "review-ui"),
            ("stamp", "review-ui", "--kind", "review"),
            ("stamp", "review-ui", "--review"),
            ("stamp", "check", "--review", "--kind", "review-ui"),
            ("stamp", "check", "--kind", "screens"),
            ("stamp", "review-ui", "--token", "0123456789abcdef0123456789abcdef"),
        ):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cli(*argv).returncode, 2)

    def test_cli_finish_names_the_kind_it_stamped_like_record_does(self) -> None:
        _sha, tree = _commit_files(self.repo, {"web/page.tsx": "a\n"}, "screen")
        snapshot = self.run_cli("stamp", "start").stdout.strip()
        self.assertEqual(snapshot, f"{tree} clean")

        for kind, label, ledger in (("review-ui", "UI-reviewed", "reviewed-ui-trees"),
                                    ("review", "Reviewed", "reviewed-trees"),
                                    ("verify", "Verified", "verified-trees")):
            with self.subTest(kind=kind):
                done = self.run_cli("stamp", "finish", snapshot, "--kind", kind, "--json")
                self.assertEqual(done.returncode, 0, done.stderr)
                data = json.loads(done.stdout)
                self.assertEqual((data["stamped"], data["kind"], data["tree"]), (True, kind, tree))
                self.assertEqual(data["line"], f"{label} tree {tree} stamped.")
                self.assertTrue(data["ledger"].endswith(f"/{ledger}"))
                self.assertEqual(self.run_cli("stamp", "finish", snapshot, "--kind", kind).stdout.strip(),
                                 f"{label} tree {tree} stamped.")
        self.assertEqual(self.run_cli("stamp", "check", "--kind", "review-ui").returncode, 0)

        # Without a kind the line stays the one `lanefather.verify` parses, also with the old `--review`.
        plain = json.loads(self.run_cli("stamp", "finish", snapshot, "--json").stdout)
        self.assertEqual((plain["kind"], plain["line"]), ("verify", f"Verified tree {tree} stamped."))
        flagged = json.loads(self.run_cli("stamp", "finish", snapshot, "--review", "--json").stdout)
        self.assertEqual((flagged["kind"], flagged["line"]), ("verify", f"Verified tree {tree} stamped."))
        self.assertTrue(flagged["ledger"].endswith("/reviewed-trees"))

        # A refused stamp names its kind too.
        (self.repo / "web/page.tsx").write_text("dirty\n", encoding="utf-8")
        for kind, label in (("review-ui", "UI-reviewed"), ("review", "Reviewed"), ("verify", "Verified")):
            with self.subTest(refused=kind):
                refused = json.loads(self.run_cli("stamp", "finish", snapshot, "--kind", kind, "--json").stdout)
                self.assertEqual((refused["stamped"], refused["kind"]), (False, kind))
                self.assertEqual(refused["line"], f"{label} tree not stamped: tracked files changed during the run.")
        self.assertEqual(verify.stamp_of(self.run_cli("stamp", "finish", snapshot).stdout),
                         {"stamped": False, "tree": None, "reason": "tracked files changed during the run"})

    def test_cli_record_with_the_review_flag_reads_as_before(self) -> None:
        """`record --review` only ever chose the ledger file: its line and kind stay the verification ones."""
        _sha, tree = _commit_files(self.repo, {"app.py": "x = 1\n"}, "feat")
        rec = self.run_cli("stamp", "record", "--review", "--json")
        self.assertEqual(rec.returncode, 0, rec.stderr)
        data = json.loads(rec.stdout)
        self.assertEqual((data["kind"], data["line"]), ("verify", f"Verified tree {tree} stamped."))
        self.assertTrue(data["ledger"].endswith("/reviewed-trees"))
        verify_kind = self.run_cli("stamp", "record", "--kind", "verify", "--json")
        self.assertEqual(verify_kind.returncode, 0, verify_kind.stderr)
        self.assertTrue(json.loads(verify_kind.stdout)["ledger"].endswith("/verified-trees"))


if __name__ == "__main__":
    unittest.main()
