"""The failed tests a step's report file names: JUnit XML and the JSON of Vitest (`--reporter=json`), Jest's too.

A `[[checks.steps]]` entry declares its file with `report = {path, format}` (fathers#331). The file is only read, never
removed: one that is the same file as before the step started is an earlier run's and gives no names. Whatever keeps the
names from being known is a reason, never an empty list.
"""
from __future__ import annotations

from collections.abc import Iterator
import json
import os
from pathlib import Path
import stat
from typing import Any, cast
from xml.etree import ElementTree

from . import config, failures

MAX_REPORT_BYTES = 32 * 1024 * 1024
_XML_CHUNK = 64 * 1024
_FAILED = ("failure", "error")

FileState = tuple[int, int, int, int, int]


class _UnreadableError(Exception):
    """Why a report gives no names."""


def _state(found: os.stat_result) -> FileState:
    return found.st_dev, found.st_ino, found.st_size, found.st_mtime_ns, found.st_ctime_ns


def _inside(root: Path, report: config.StepReport) -> str:
    """The real path of the report; a link that leaves the worktree is refused."""
    real = os.path.realpath(root / report.path)
    if not Path(real).is_relative_to(os.path.realpath(root)):
        raise _UnreadableError("is outside the worktree")
    return real


def file_state(root: Path, report: config.StepReport) -> FileState | None:
    """What tells the file now at the report's path from one the step is about to write; None without one."""
    try:
        return _state(os.stat(_inside(root, report)))
    except (OSError, _UnreadableError):
        return None


def _read(root: Path, report: config.StepReport, before: FileState | None) -> bytes:
    try:
        # Not blocking: opening a FIFO would wait for a writer.
        handle = os.open(_inside(root, report), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            found = os.fstat(handle)
            if not stat.S_ISREG(found.st_mode):
                raise _UnreadableError("is not a regular file")
            if _state(found) == before:
                raise _UnreadableError("was not written by this run")
            with os.fdopen(handle, "rb", closefd=False) as file:
                data = file.read(MAX_REPORT_BYTES + 1)
        finally:
            os.close(handle)
    except FileNotFoundError:
        raise _UnreadableError("is missing") from None
    except OSError as error:
        raise _UnreadableError(f"cannot be read ({error.strerror})") from None
    if len(data) > MAX_REPORT_BYTES:
        raise _UnreadableError(f"is larger than {MAX_REPORT_BYTES // (1024 * 1024)} MiB")
    return data


class _NoDoctype(ElementTree.TreeBuilder):
    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        """No JUnit writer declares a document type, and one could define entities that expand without end."""
        raise _UnreadableError("declares a document type")


def _junit(data: bytes) -> Iterator[str]:
    parser = ElementTree.XMLParser(target=_NoDoctype())
    for start in range(0, len(data), _XML_CHUNK):
        parser.feed(data[start:start + _XML_CHUNK])
    top = parser.close()
    if top.tag not in ("testsuites", "testsuite"):
        raise _UnreadableError("is not a JUnit report")
    waiting: list[tuple[ElementTree.Element, str, str]] = [(top, "", "")]  # with the file and name of its suite
    while waiting:
        element, file, suite = waiting.pop()
        if element.tag in ("testsuites", "testsuite"):
            file, suite = element.get("file") or file, element.get("name") or suite
            waiting.extend((child, file, suite) for child in reversed(element))
        elif element.tag == "testcase" and any(child.tag in _FAILED for child in element):
            name = element.get("name")
            if not name:
                raise _UnreadableError("has a failed test without a name")
            where = element.get("file") or file or element.get("classname") or suite
            # Vitest gives a file that does not load as a test named after it.
            yield f"{where} > {name}" if where and where != name else name


def _objects(table: dict[str, Any], key: str) -> list[dict[str, Any]]:
    rows = table.get(key)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in cast(list[Any], rows)):
        raise _UnreadableError(f"has no list of objects as {key}")
    return cast(list[dict[str, Any]], rows)


def _vitest_json(data: bytes) -> Iterator[str]:
    parsed: Any = json.loads(data)
    if not isinstance(parsed, dict):
        raise _UnreadableError("is not a Vitest JSON report")
    for suite in _objects(cast(dict[str, Any], parsed), "testResults"):
        file = suite.get("name")
        if not isinstance(file, str) or not file:
            raise _UnreadableError("has a test file without a name")
        failed = [test for test in _objects(suite, "assertionResults") if test.get("status") == "failed"]
        for test in failed:
            title, above = test.get("title"), test.get("ancestorTitles", [])
            if not isinstance(title, str) or not isinstance(above, list) \
                    or not all(isinstance(part, str) for part in cast(list[Any], above)):
                raise _UnreadableError("has a failed test without a name")
            yield " > ".join(part for part in (file, *cast(list[str], above), title) if part)
        if not failed and suite.get("status") == "failed":  # it does not load, or a hook of it failed
            yield file


_READERS = {"junit": _junit, "vitest-json": _vitest_json}


def failed_tests(root: Path, report: config.StepReport, before: FileState | None) -> tuple[list[str], str]:
    """The failed tests the report of a red step names, or none and the reason. `before` is its `file_state` from
    before the step started."""
    try:
        found = list(_READERS[report.format](_read(root, report, before)))
        names = failures.clean_names(failures.relative_names(found, root))
        if not names:
            raise _UnreadableError("names no failed test")
    except _UnreadableError as error:
        return [], f"{report.path} {error}"
    except (ElementTree.ParseError, ValueError, LookupError, RecursionError):  # LookupError: an unknown encoding
        return [], f"{report.path} is malformed"
    return names, ""
