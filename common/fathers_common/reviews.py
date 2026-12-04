"""Shared review label and checkout naming helpers for Lanefather and Tokenfather (fathers#273).

Imports only `re`.
"""
from __future__ import annotations

import re

AUDIT_LABEL_PREFIX = "_audit."
DELTA_LABEL_SUFFIX = "-delta"
CHECKOUT_INFIX = "-checkout-"
CHECKOUT_DIR_RE = re.compile(r"^(.+)-checkout-(\d+)$")
CHECKOUT_PATH_RE = re.compile(r"^(.+/[^/]+-checkout-\d+)(?:/.*)?$")

__all__ = [
    "AUDIT_LABEL_PREFIX",
    "CHECKOUT_DIR_RE",
    "CHECKOUT_INFIX",
    "CHECKOUT_PATH_RE",
    "DELTA_LABEL_SUFFIX",
    "audit_label",
    "candidate_lane_ids_from_review_label",
    "delta_label",
    "extract_review_checkout_root",
    "parse_review_checkout_name",
    "review_checkout_glob",
    "review_checkout_name",
]


def audit_label(lane_id: str) -> str:
    """Receipt label for a post-hoc audit review; cannot collide with any valid lane id."""
    return f"{AUDIT_LABEL_PREFIX}{lane_id}"


def delta_label(label: str) -> str:
    """Label for a delta review checkout or receipt."""
    return f"{label}{DELTA_LABEL_SUFFIX}"


def review_checkout_name(label: str, pid: int, *, delta: bool = False) -> str:
    """Directory name of a detached review checkout worktree."""
    base = delta_label(label) if delta else label
    return f"{base}{CHECKOUT_INFIX}{pid}"


def review_checkout_glob(label: str) -> str:
    """Glob matching all review checkout directories for `label`."""
    return f"{label}{CHECKOUT_INFIX}*"


def parse_review_checkout_name(name: str) -> tuple[str, int] | None:
    """Parse `<label>-checkout-<pid>` into `(label, pid)`, or None if `name` does not match."""
    match = CHECKOUT_DIR_RE.match(name)
    if not match:
        return None
    return match.group(1), int(match.group(2))


def extract_review_checkout_root(path: str) -> str:
    """Return the `<...>/<label>-checkout-<pid>` root prefix from a path, or `""` if absent."""
    match = CHECKOUT_PATH_RE.match(path)
    return match.group(1) if match else ""


def candidate_lane_ids_from_review_label(label: str) -> list[str]:
    """Return candidate lane IDs from a review checkout or review.json label.

    Strips `-delta` suffixes and leading `_audit.` prefixes while preserving the raw label first.
    """
    candidates: list[str] = []

    def _add(val: str) -> None:
        cleaned = val.strip()
        if cleaned and cleaned not in candidates:
            candidates.append(cleaned)

    _add(label)
    cur = label
    if cur.endswith(DELTA_LABEL_SUFFIX):
        cur = cur[: -len(DELTA_LABEL_SUFFIX)]
        _add(cur)
    if cur.startswith(AUDIT_LABEL_PREFIX):
        _add(cur[len(AUDIT_LABEL_PREFIX) :])
    if label.startswith(AUDIT_LABEL_PREFIX):
        stripped = label[len(AUDIT_LABEL_PREFIX) :]
        _add(stripped)
        if stripped.endswith(DELTA_LABEL_SUFFIX):
            _add(stripped[: -len(DELTA_LABEL_SUFFIX)])
    return candidates
