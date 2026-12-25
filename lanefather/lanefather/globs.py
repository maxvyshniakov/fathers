"""The one path-glob matcher of `.lanefather.toml` keys (fathers#318).

Patterns and paths are relative to the repository top:

- `*` and `?` stay within a path segment, `**` spans segments; `**/` and a final `/**` also match nothing
- `{a,b}` is expanded, nested braces too; braces around one name also stand for themselves
- a pattern without `*` and `?` is that file or everything below that directory; a final `/` names what is below

Square brackets differ by key. In `[checks]` globs (`char_classes=True`) `[ab]` and `[!a]` are character classes. In
`[gate]` globs they are literal, since `app/[id]` is a route directory: read as a class it would name `app/i` and let
a change of the real directory past the gate.
"""
from __future__ import annotations

from collections.abc import Sequence
import functools
import re

_BRACES_RE = re.compile(r"\{([^{}]+)\}")


def normalize_relpath(raw: str, *, convert_backslash: bool = False) -> str:
    text = raw.replace("\\", "/") if convert_backslash else raw
    while text.startswith("./"):
        text = text[2:]
    return text.lstrip("/")


def _expand_braces(pattern: str, start: int = 0) -> list[str]:
    match = _BRACES_RE.search(pattern, start)
    if not match:
        return [pattern]
    prefix, suffix = pattern[:match.start()], pattern[match.end():]
    options = match.group(1).split(",")
    out: list[str] = []
    for option in options:
        out.extend(_expand_braces(prefix + option + suffix))
    if len(options) == 1:
        out.extend(_expand_braces(pattern, match.end()))
    return out


def _class_end(text: str, start: int) -> int | None:
    """The index of the `]` that closes the character class opened at `start`, or None when nothing does."""
    first = start + 1
    if text.startswith(("!", "^"), first):
        first += 1
    end = text.find("]", first + 1)  # a `]` right after the opening is a member of the class
    return None if end < 0 else end


def _regex(pattern: str, *, char_classes: bool) -> str:
    out: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        if pattern.startswith("**/", i):
            out.append("(?:.+/)?")
            i += 3
        elif pattern.startswith("/**", i) and i + 3 == n:
            out.append("(?:/.*)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        elif char_classes and pattern[i] == "[" and (end := _class_end(pattern, i)) is not None:
            body = pattern[i + 1:end].replace("\\", "\\\\")
            if body.startswith("!"):
                body = "^" + body[1:]
            out.append(f"(?!/)[{body}]")
            i = end + 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return "".join(out)


@functools.lru_cache(maxsize=512)
def _compile(pattern: str, char_classes: bool) -> re.Pattern[str]:
    alternatives: list[str] = []
    for expanded in _expand_braces(normalize_relpath(pattern, convert_backslash=True)):
        below = expanded.endswith("/") or not any(char in expanded for char in "*?")
        whole = expanded.rstrip("/") + "/**" if below else expanded
        alternatives.append(_regex(whole, char_classes=char_classes))
    return re.compile("|".join(f"(?:{alternative})" for alternative in alternatives), re.DOTALL)


def match_glob(pattern: str, path: str, *, char_classes: bool = False) -> bool:
    """Whether `pattern` names the repository-relative `path`."""
    return _compile(pattern, char_classes).fullmatch(normalize_relpath(path)) is not None


def matches_any(patterns: Sequence[str], path: str, *, char_classes: bool = False) -> bool:
    return any(match_glob(pattern, path, char_classes=char_classes) for pattern in patterns)
