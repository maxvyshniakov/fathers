"""Tests for the one path-glob matcher (`lanefather.globs`, fathers#318)."""
from __future__ import annotations

import unittest

from support import ROOT  # noqa: F401  # pyright: ignore[reportUnusedImport]

from lanefather import globs
from lanefather.errors import LaneError


class GlobTests(unittest.TestCase):
    def assert_matches(self, pattern: str, named: list[str], other: list[str], *, char_classes: bool = False) -> None:
        got = [path for path in named + other if globs.match_glob(pattern, path, char_classes=char_classes)]
        self.assertEqual(got, named, f"{pattern!r} (char_classes={char_classes})")

    def test_the_grammar_both_kinds_of_key_share(self) -> None:
        cases: dict[str, tuple[list[str], list[str]]] = {
            "**": (["a", "a/b/c.py", "odd\nname/x"], []),
            "docs/**": (["docs", "docs/a.md", "docs/a/b.md"], ["src/docs/a.md", "docs2/a.md"]),
            "packages/*/src/**": (["packages/app/src/i.ts"], ["packages/a/b/src/i.ts"]),
            "**/AGENTS.md": (["AGENTS.md", "sub/dir/AGENTS.md"], ["sub/XAGENTS.md"]),
            "tsconfig*.json": (["tsconfig.base.json"], ["sub/tsconfig.json", "tsconfig.json/x"]),
            "src/?.py": (["src/a.py"], ["src/ab.py", "src//.py"]),
            "./README.md": (["README.md"], ["docs/README.md"]),
            # A name without wildcards, or any pattern with a final slash, is that path itself and everything below it.
            "packages/ui": (["packages/ui", "packages/ui/a/b.css"], ["packages/ui2/a.css", "x/packages/ui/a"]),
            "packages/ui/": (["packages/ui", "packages/ui/a/b.css"], ["packages/ui2/a.css"]),
            "release-*/": (["release-notes", "release-notes/a/1.md"], ["docs/release-notes/1.md"]),
            "{app,packages/{ui,web}}/**": (["app/a", "packages/ui/a", "packages/web/a"], ["packages/api/a"]),
            "{a,b}.md": (["a.md", "b.md"], ["c.md"]),
            "{a,}b": (["ab", "b"], ["{a,}b"]),
            # Braces without a comma of their own are literal: a template directory really is called that.
            "{{cookiecutter.slug}}/**": (["{{cookiecutter.slug}}/setup.py"],
                                         ["cookiecutter.slug/setup.py", "{cookiecutter.slug}/setup.py"]),
            "{a}/{b,c}": (["{a}/b", "{a}/c"], ["a/b", "{a}/{b,c}"]),
            "{a,{b}}": (["a", "{b}"], ["b", "{a}"]),
            "{{a,b}}": (["{a}", "{b}"], ["a", "{a,b}"]),
            "{a,{b,c}": (["{a,b", "{a,c"], ["a", "b"]),  # the first brace is never closed
        }
        for pattern, (named, other) in cases.items():
            for char_classes in (False, True):
                with self.subTest(pattern=pattern, char_classes=char_classes):
                    self.assert_matches(pattern, named, other, char_classes=char_classes)

    def test_square_brackets_are_a_class_only_where_the_key_says_so(self) -> None:
        self.assert_matches("src/[ab].py", ["src/b.py"], ["src/c.py", "src/[ab].py"], char_classes=True)
        self.assert_matches("src/[!a].py", ["src/b.py"], ["src/a.py"], char_classes=True)
        self.assert_matches("a[!x]b", [], ["a/b"], char_classes=True)
        self.assert_matches("app/[id]", ["app/[id]/page.tsx", "app/[id]"], ["app/i/page.tsx", "app/[idx]/page.tsx"])
        self.assert_matches("app/[id]/*.tsx", ["app/[id]/page.tsx"], ["app/[id]/a/page.tsx", "app/d/page.tsx"])

    def test_literal_braces_do_not_multiply_the_alternatives(self) -> None:
        pattern = "/".join(f"{{{name}}}" for name in "abcdefghijkl") + "/{x,y}"
        started = globs._expand_braces("{a}/{b}/{c}/{d}/{e}/{x,y}")  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(started, ["{a}/{b}/{c}/{d}/{e}/x", "{a}/{b}/{c}/{d}/{e}/y"])
        self.assertTrue(globs.match_glob(pattern, pattern.replace("{x,y}", "y")))

    def test_a_character_range_written_backwards_is_refused_by_name(self) -> None:
        with self.assertRaisesRegex(LaneError, r"src/\[z-a\]\.py.*bad character range"):
            globs.match_glob("src/[z-a].py", "src/b.py", char_classes=True)
        self.assert_matches("src/[z-a].py", ["src/[z-a].py"], ["src/b.py"])


if __name__ == "__main__":
    unittest.main()
