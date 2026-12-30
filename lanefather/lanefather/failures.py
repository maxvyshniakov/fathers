"""The failing tests a check's log names: Vitest, unittest, pytest, node:test (spec and TAP) and `bun test`.

Each reader takes a runner's own failure section, not any line that looks like one, so output a test prints is not read
as a failure. A log none of them knows gives no names: the check stays red, only without a list.
"""
from __future__ import annotations

from collections.abc import Iterator, Sequence
from itertools import pairwise
import os
from pathlib import Path
import re
from typing import Any, cast

MAX_TESTS = 50
MAX_NAME = 300
MAX_LOG_BYTES = 8 * 1024 * 1024  # the end of a longer log: runners print their failures last
HEAD_BYTES = 4096  # and the runner's header, which the readers of TAP and `bun test` ask for, from its start
_TAP_HEADER = "TAP version "
_BUN_HEADER = "bun test v"

_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_VITEST_HEADER = re.compile(r"⎯ Failed (?:Suites|Tests) \d+ ⎯")
_VITEST_FAIL = re.compile(r"^(?:\S.{0,80}?: )? FAIL  (\S.*)$")  # `pnpm -r` puts `<package> <script>: ` in front
_VITEST_END = re.compile(r"^(?:\S.{0,80}?: )?\s*Test Files  ")
_VITEST_SUITE = re.compile(r"^(.*\S)\s+\[ .+ \]$")
_VITEST_ERROR_FILE = re.compile(r'This error originated in "(.+?)" test file\.')
_VITEST_ERROR_TEST = re.compile(r'The last test to run before this error was "(.+)"\. This means')
_UNITTEST_FAIL = re.compile(r"^(?:FAIL|ERROR): (.+)$")
_UNITTEST_ID = re.compile(r"^(\S+) \(([^()\s]+)\)")
_UNITTEST_LOADER = "unittest.loader._FailedTest."
_PYTEST_HEADER = re.compile(r"^=+ short test summary info =+$")
_PYTEST_FAIL = re.compile(r"^(?:FAILED|ERROR|SUBFAILED(?:\(.*?\)|\[.*?\])*) (\S.*)$")
_PYTEST_ID = re.compile(r"^(\S+?(?:::[^\s\[]+)*(?:\[.*?\](?= - |$))?)(?: - .*)?$")
_NODE_HEADER = re.compile(r"^✖ failing tests:$")
_NODE_AT = re.compile(r"^test at (.+?):\d+:\d+$")
_NODE_FAIL = re.compile(r"^✖ (.+?)(?: \([\d.]+ms\))?$")
_TAP_FAIL = re.compile(r"^(\s*)not ok \d+(?: - (.*))?$")
_TAP_DIRECTIVE = re.compile(r"\s#\s*(?:TODO|SKIP)\b", re.IGNORECASE)
_TAP_LOCATION = re.compile(r"^\s*location: '(.+?):\d+:\d+'$")
_BUN_FILE = re.compile(r"^(\S.*\.[cm]?[jt]sx?):$")
_BUN_FAIL = re.compile(r"^\(fail\) (.+?)(?: \[[\d.]+m?s\])?$")


def _vitest(lines: Sequence[str]) -> Iterator[str]:
    inside = False
    for line in lines:
        if _VITEST_HEADER.search(line):
            inside = True
        elif _VITEST_END.match(line):
            inside = False
        elif inside and (found := _VITEST_FAIL.match(line)):
            suite = _VITEST_SUITE.match(found.group(1))
            yield suite.group(1) if suite else found.group(1)


def _vitest_unhandled(lines: Sequence[str]) -> Iterator[str]:
    """An error outside any test makes a run red whose tests all passed; Vitest names the file and the last test."""
    for line, after in pairwise([*lines, ""]):
        if found := _VITEST_ERROR_FILE.search(line):
            last = _VITEST_ERROR_TEST.search(after)
            yield f"{found.group(1)} > {last.group(1) if last else ''} (unhandled error)".replace(" >  (", " (")


def _unittest(lines: Sequence[str]) -> Iterator[str]:
    for before, line in pairwise(lines):
        found = _UNITTEST_FAIL.match(line) if before == "=" * 70 else None
        if not found:
            continue
        named = _UNITTEST_ID.match(found.group(1))
        if not named:
            yield found.group(1)
            continue
        # `test_a (mod.Case.test_a) (i=1)`; `setUpClass (mod.Case)`, and Python before 3.11 for a test too.
        method, owner = named.groups()
        dotted = owner if owner.endswith(f".{method}") else f"{owner}.{method}"
        yield dotted.removeprefix(_UNITTEST_LOADER)


def _pytest(lines: Sequence[str]) -> Iterator[str]:
    inside = False
    for line in lines:
        if _PYTEST_HEADER.match(line):
            inside = True
        elif inside and line.startswith(("=", "!")):
            inside = False
        elif inside and (found := _PYTEST_FAIL.match(line)):
            named = _PYTEST_ID.match(found.group(1))
            yield named.group(1) if named else found.group(1)


def _node_spec(lines: Sequence[str]) -> Iterator[str]:
    inside = False
    path = ""
    for line in lines:
        if _NODE_HEADER.match(line):
            inside, path = True, ""
        elif inside and (at := _NODE_AT.match(line)):
            path = at.group(1)
        elif inside and path:
            found = _NODE_FAIL.match(line)
            if found:
                yield f"{path} > {found.group(1)}"
            path = ""


def _node_tap(lines: Sequence[str]) -> Iterator[str]:
    if not any(line.startswith(_TAP_HEADER) for line in lines):
        return
    for index, line in enumerate(lines):
        found = _TAP_FAIL.match(line)
        name = (found.group(2) or "").strip() if found else ""
        if not name or _TAP_DIRECTIVE.search(line):
            continue
        path = ""
        parent = False
        if index + 1 < len(lines) and lines[index + 1].strip() == "---":
            for detail in lines[index + 2:index + 60]:
                if detail.strip() == "...":
                    break
                parent = parent or detail.strip() == "failureType: 'subtestsFailed'"
                located = _TAP_LOCATION.match(detail)
                path = path or (located.group(1) if located else "")
        if not parent:  # a suite is red only for the tests in it, which have their own lines
            yield f"{path} > {name}" if path else name


def _bun(lines: Sequence[str]) -> Iterator[str]:
    if not any(line.startswith(_BUN_HEADER) for line in lines):
        return
    path = ""
    for line in lines:
        if header := _BUN_FILE.match(line):
            path = header.group(1)
        elif found := _BUN_FAIL.match(line):
            yield f"{path} > {found.group(1)}" if path else found.group(1)


_READERS = (_vitest, _vitest_unhandled, _unittest, _pytest, _node_spec, _node_tap, _bun)


def printable(name: str) -> str:
    """`name` on one line, without control characters or space around it."""
    return "".join(char if char.isprintable() else " " for char in name).strip()


def clean_names(names: Sequence[Any]) -> list[str]:
    """The strings among `names`, each once, printable and of bounded length and number."""
    found: dict[str, None] = {}
    for name in names:
        if isinstance(name, str):
            text = printable(name)
            if text:
                found.setdefault(text if len(text) <= MAX_NAME else text[:MAX_NAME - 1] + "…")
    return list(found)[:MAX_TESTS]


def relative_names(names: Sequence[str], root: Path) -> list[str]:
    """`names`, those that start with a path below `root` given relative to it."""
    tops = {f"{root}{os.sep}", f"{os.path.realpath(root)}{os.sep}"}
    found = list(names)
    for top in sorted(tops, key=len, reverse=True):
        found = [name.removeprefix(top) for name in found]
    return found


def unknown_reason(row: dict[str, Any]) -> str:
    """Why the failing tests of a red row are unknown (`failed_tests_unknown`), or "" when it names one or gives no
    reason."""
    tests = row.get("failed_tests")
    if isinstance(tests, list) and clean_names(cast(list[Any], tests)):
        return ""
    return next(iter(clean_names([row.get("failed_tests_unknown")])), "")


def failed_tests(output: str, root: Path | None = None) -> list[str]:
    """The failing tests `output` names, in its order; a path below `root` is given relative to it."""
    lines = [line.rstrip() for line in _ANSI.sub("", output).split("\n")]
    names = [name for read in _READERS for name in read(lines)]
    if root is not None:
        names = relative_names(names, root)
    return clean_names(names)


def read_log(path: Path) -> str:
    """The log, or the end of a long one below the runner headers of its start. The rest of the start is left out: a
    file or section it names is not the one the end begins in."""
    try:
        if not path.is_file():
            return ""
        with path.open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            handle.seek(0)
            if size <= MAX_LOG_BYTES:
                return handle.read().decode("utf-8", "replace")
            start = _ANSI.sub("", handle.read(HEAD_BYTES).decode("utf-8", "replace")).split("\n")
            headers = [f"{line}\n" for line in start if line.startswith((_TAP_HEADER, _BUN_HEADER))]
            handle.seek(size - MAX_LOG_BYTES)
            return "".join(headers) + handle.read().decode("utf-8", "replace")
    except OSError:
        return ""


def name_failed_tests(rows: Sequence[dict[str, Any]], root: Path) -> None:
    """Give each failed row of a report without `failed_tests` the ones its `log` names (relative to `root`), unless
    it says that they are unknown."""
    for row in rows:
        log = row.get("log")
        if row.get("status") in ("failed", "error", "timed_out") and not row.get("failed_tests") \
                and not unknown_reason(row) and isinstance(log, str) and log:
            row["failed_tests"] = failed_tests(read_log(root / log), root)
