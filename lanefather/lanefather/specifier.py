"""Pre-lane Specifier gate: parsing, validation, scratch copy, derived view, and header line.

A lane may carry a pre-lane specifier note (`--specifier PATH`, copied to `<scratch[0]>/specifier.md` under the state
lock) or an explicit waiver (`--no-specifier REASON`, at least 10 characters after strip). Under
`[lane] specifier = "required"`, every new non-fix lane registration must supply one of the two; `--fix-of` and
`review --fix-lane` are exempt (flags accepted, never required). The specifier note is never added to scope or the
review prompt so review remains blind.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import stat
from typing import Any, cast

from fathers_common.atomic import atomic_write

from . import lifecycle, state
from .errors import LaneUsageError

MODES: tuple[str, str] = ("optional", "required")
MAX_BYTES: int = 32 * 1024
MIN_WAIVE_LEN: int = 10
NOTE_FILENAME: str = "specifier.md"
VIEWS: tuple[str, str, str, str] = ("note", "waived", "exempt", "undeclared")


@dataclass(frozen=True)
class SpecInput:
    """Validated specifier input before materialization into a lane's scratch directory."""

    status: str  # "note" | "waived"
    reason: str | None = None
    source: str | None = None
    sha256: str | None = None
    size: int | None = None
    content: bytes | None = None
    session: str | None = None

    def record_for(self, scratch_dir: str | Path) -> dict[str, Any]:
        """The JSON-serializable `specifier` record block for a lane whose primary scratch dir is `scratch_dir`."""
        if self.status == "note":
            dest = str(Path(scratch_dir) / NOTE_FILENAME)
            result: dict[str, Any] = {
                "status": "note",
                "path": dest,
                "source": self.source,
                "sha256": self.sha256,
                "bytes": self.size,
            }
            if self.session is not None:
                result["session"] = self.session
            return result
        return {
            "status": "waived",
            "reason": self.reason,
        }


def required_message(lane_id: str) -> str:
    return (
        f'start {lane_id}: [lane] specifier = "required": pass --specifier <note-file> '
        "(run scripts/role specify first when the ticket spans files or layers, changes a public/browser/a11y "
        'contract, or has unclear acceptance criteria) or --no-specifier "<reason>", e.g. '
        '"single-module, no contract change"'
    )


def validate_session(raw_session: str) -> str:
    """Validate `--specifier-session`: non-empty after trim, no whitespace or ASCII control characters."""
    cleaned = raw_session.strip()
    if not cleaned or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise LaneUsageError(
            "--specifier-session must be a non-empty session id or URI without whitespace or control characters"
        )
    return cleaned


def _validate_note(raw_path: str, *, session: str | None = None) -> SpecInput:
    if not raw_path or not raw_path.strip():
        raise LaneUsageError("--specifier requires a path to a regular UTF-8 note file")
    candidate = Path(os.path.expanduser(raw_path))
    try:
        st = candidate.stat()
    except OSError as error:
        raise LaneUsageError(f"--specifier {raw_path!r}: cannot read file ({error.strerror or error})") from None
    if not stat.S_ISREG(st.st_mode):
        raise LaneUsageError(f"--specifier {raw_path!r}: must be a regular file")
    if st.st_size > MAX_BYTES:
        raise LaneUsageError(
            f"--specifier {raw_path!r}: file is {st.st_size} bytes, exceeds {MAX_BYTES} bytes (32 KiB) limit"
        )
    try:
        raw = candidate.read_bytes()
    except OSError as error:
        raise LaneUsageError(f"--specifier {raw_path!r}: cannot read file ({error.strerror or error})") from None
    if len(raw) > MAX_BYTES:
        raise LaneUsageError(
            f"--specifier {raw_path!r}: file is {len(raw)} bytes, exceeds {MAX_BYTES} bytes (32 KiB) limit"
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise LaneUsageError(f"--specifier {raw_path!r}: file must be valid UTF-8") from None
    if not text.strip():
        raise LaneUsageError(f"--specifier {raw_path!r}: file is empty")
    return SpecInput(
        status="note",
        source=os.path.realpath(candidate),
        sha256=hashlib.sha256(raw).hexdigest(),
        size=len(raw),
        content=raw,
        session=session,
    )


def _validate_waiver(raw_reason: str) -> SpecInput:
    cleaned = raw_reason.strip()
    if len(cleaned) < MIN_WAIVE_LEN:
        raise LaneUsageError(
            f"--no-specifier reason must be at least {MIN_WAIVE_LEN} characters after trimming "
            f"(got {len(cleaned)})"
        )
    return SpecInput(status="waived", reason=cleaned)


def parse_optional(
    note_path: str | None,
    waive_reason: str | None,
    session: str | None = None,
) -> SpecInput | None:
    """Validate `--specifier` / `--no-specifier` / `--specifier-session` when supplied; returns None if none given."""
    if note_path is not None and waive_reason is not None:
        raise LaneUsageError("--specifier and --no-specifier are mutually exclusive")
    cleaned_session = validate_session(session) if session is not None else None
    if cleaned_session is not None and waive_reason is not None:
        raise LaneUsageError("--specifier-session cannot be combined with --no-specifier")
    if cleaned_session is not None and note_path is None:
        raise LaneUsageError("--specifier-session requires --specifier")
    if note_path is not None:
        return _validate_note(note_path, session=cleaned_session)
    if waive_reason is not None:
        return _validate_waiver(waive_reason)
    return None


def resolve(
    note_path: str | None,
    waive_reason: str | None,
    *,
    session: str | None = None,
    lane_id: str,
    required: bool,
    exempt: bool,
) -> SpecInput | None:
    """Validate specifier flags and enforce `[lane] specifier = "required"` for non-exempt registrations."""
    parsed = parse_optional(note_path, waive_reason, session=session)
    if parsed is None and required and not exempt:
        raise LaneUsageError(required_message(lane_id))
    return parsed


def write_note(spec: SpecInput, scratch_dir: str | Path) -> Path:
    """Copy a validated note into `<scratch_dir>/specifier.md` atomically. Call under the state lock."""
    assert spec.status == "note" and spec.content is not None
    dest = Path(scratch_dir) / NOTE_FILENAME
    atomic_write(dest, spec.content)
    return dest


def materialize(spec: SpecInput, scratch_dir: str | Path) -> dict[str, Any]:
    """Copy note if needed and return the record dict. Call under the state lock."""
    if spec.status == "note":
        write_note(spec, scratch_dir)
    return spec.record_for(scratch_dir)


def of(record: Mapping[str, Any]) -> dict[str, Any] | None:
    """The lane record's `specifier` dict if valid, else None."""
    raw: Any = record.get("specifier")
    if not isinstance(raw, dict):
        return None
    data = cast(dict[str, Any], raw)
    status = data.get("status")
    if status == "note":
        result: dict[str, Any] = {
            "status": "note",
            "path": data.get("path"),
            "source": data.get("source"),
            "sha256": data.get("sha256"),
            "bytes": data.get("bytes"),
        }
        session = data.get("session")
        if isinstance(session, str) and session:
            result["session"] = session
        return result
    if status == "waived":
        return {
            "status": "waived",
            "reason": data.get("reason"),
        }
    return None


def view(record: Mapping[str, Any]) -> str:
    """Derived specifier view for a lane record: `note | waived | exempt | undeclared`."""
    spec = of(record)
    if spec is not None:
        return str(spec["status"])
    rec = cast(state.Record, record)
    if lifecycle.is_fix_lane(rec) or bool(state.fix_parents(rec)):
        return "exempt"
    return "undeclared"


def header_line(record: Mapping[str, Any]) -> str | None:
    """The brief header line (placed after `Review:`), or None when no specifier is recorded."""
    spec = of(record)
    if spec is None:
        return None
    if spec["status"] == "note" and isinstance(spec.get("path"), str) and spec["path"]:
        return f"Specifier: {spec['path']} (read before the first edit)"
    if spec["status"] == "waived" and isinstance(spec.get("reason"), str) and spec["reason"]:
        return f"Specifier: none ({spec['reason']})"
    return None


def parse_activation(
    lane_id: str,
    record: Mapping[str, Any],
    note_path: str | None,
    waive_reason: str | None,
    raw_session: str | None = None,
) -> tuple[SpecInput | None, str | None]:
    """Validate specifier flags on `start <id> --create` against an existing planned lane.

    Returns `(spec_input, session_to_attach)`. Allows passing `--specifier-session` alone when the planned lane
    already has `specifier.status == "note"` with no session or the same session.
    """
    stored = of(record)
    if note_path is None and waive_reason is None and raw_session is not None:
        cleaned = validate_session(raw_session)
        if stored is None or stored["status"] != "note":
            raise LaneUsageError("--specifier-session requires --specifier")
        existing_session = stored.get("session")
        if existing_session is not None and existing_session != cleaned:
            raise LaneUsageError(
                f"start {lane_id} --create: --specifier-session differs from planned lane's specifier session; "
                "omit --specifier-session to keep it"
            )
        return None, (cleaned if existing_session is None else None)
    given = parse_optional(note_path, waive_reason, session=raw_session)
    check_activation(lane_id, record, given)
    session_to_attach = (
        given.session
        if given is not None and given.status == "note" and given.session is not None
        and stored is not None and stored.get("session") is None
        else None
    )
    return given, session_to_attach


def check_activation(lane_id: str, record: Mapping[str, Any], given: SpecInput | None) -> None:
    """Check specifier flags passed on `start <id> --create` against an existing planned lane record.

    If omitted, activation proceeds without re-asking. If absent on the record, the flag may add it.
    If already present on the record, a differing flag is refused with `LaneUsageError`.
    """
    if given is None:
        return
    stored = of(record)
    if stored is None:
        return
    if stored["status"] != given.status:
        raise LaneUsageError(
            f"start {lane_id} --create: specifier ({given.status}) differs from planned lane's specifier "
            f"({stored['status']}); omit --specifier/--no-specifier to keep it"
        )
    if given.status == "waived" and stored.get("reason") != given.reason:
        raise LaneUsageError(
            f"start {lane_id} --create: --no-specifier reason differs from planned lane's specifier; "
            "omit --no-specifier to keep it"
        )
    if given.status == "note" and stored.get("sha256") != given.sha256:
        raise LaneUsageError(
            f"start {lane_id} --create: --specifier note differs from planned lane's specifier; "
            "omit --specifier to keep it"
        )
    if (
        given.status == "note"
        and given.session is not None
        and stored.get("session") is not None
        and stored.get("session") != given.session
    ):
        raise LaneUsageError(
            f"start {lane_id} --create: --specifier-session differs from planned lane's specifier session; "
            "omit --specifier-session to keep it"
        )
