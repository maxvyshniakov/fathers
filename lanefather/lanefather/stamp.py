"""Tree stamp ledgers: verified, reviewed and UI-reviewed trees.

One ledger per stamp kind (`KINDS`), so a stamp of one kind never stands in for another:

- `verify`, verified trees: `<git common dir>/<stamp_file>` (default `verified-trees`); a stamp also covers a tree
  that differs from the stamped one only in `.md` files
- `review`, reviewed trees: `<git common dir>/<review_stamp_file>` (default `reviewed-trees`); `.md`-only as above
- `review-ui`, UI-reviewed trees: `<git common dir>/<review_ui_stamp_file>` (default `reviewed-ui-trees`); with
  `[gate] review_ui_paths` a stamp covers every tree that differs from the stamped one in none of those paths, and
  the `.md`-only rule is not used

A full verification writes `verify`. The short gate of `[checks] fast` writes `<git common dir>/fast-verified-trees`,
which only `lanefather promote` reads, and only for the first promoted branch. `stamp check --kind full` asks what the
others need: a `verify` stamp made on this platform.

Row format (at most 50 entries retained, oldest evicted first):
  <tree> <commit> <timestamp>[ <token>] <platform>

Rows from before stamps named their platform have none and count as made here.

When a 32-hex transaction token is supplied, evictions are journaled in
`<git common dir>/verified-tree-transaction-<token>.json` before publication so `abort` can roll back only that
run's stamp without losing earlier stamps.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import datetime
import fcntl
import json
import os
from pathlib import Path
import platform as host
import re
import shlex
import subprocess
import sys
from typing import Any

from fathers_common.atomic import atomic_write

from . import config, dispositions
from .errors import LaneError, LaneUsageError
from .gitops import common_dir, git, resolve
from .globs import matches_any

VERSION = 1
BUILTIN = "builtin"
DEFAULT_STAMP_FILE = "verified-trees"
REVIEW_STAMP_FILE = "reviewed-trees"
REVIEW_UI_STAMP_FILE = "reviewed-ui-trees"
KIND_VERIFY = "verify"
KIND_REVIEW = "review"
KIND_REVIEW_UI = "review-ui"
KINDS = (KIND_VERIFY, KIND_REVIEW, KIND_REVIEW_UI)
KIND_FULL = "full"  # what `stamp check` alone asks of the `verify` ledger
_STAMPED_LABEL = {KIND_VERIFY: "Verified", KIND_REVIEW: "Reviewed", KIND_REVIEW_UI: "UI-reviewed"}
_NOT_STAMPED = {KIND_VERIFY: "stamped", KIND_REVIEW: "reviewed", KIND_REVIEW_UI: "UI-reviewed"}
MAX_ENTRIES = 50
_ARCHITECTURES = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64"}
_MACHINE = host.machine().lower()
PLATFORM = f"{sys.platform}-{_ARCHITECTURES.get(_MACHINE, _MACHINE)}"  # such as darwin-arm64 or linux-x64
# Set for a verifier that runs only some suites, to the Git common directory it checks: nothing in it stamps there. A
# suite that tests stamping in repositories of its own is left alone.
PARTIAL_RUN_ENV = "_LANEFATHER_PARTIAL_RUN"
TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")
TREE_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")


class StampStateError(ValueError):
    """Raised when a ledger operation conflicts with current ledger state (e.g. reused token)."""


@dataclass(frozen=True)
class Entry:
    """One row of a tree stamp ledger."""

    tree: str
    commit: str = "-"
    timestamp: str = ""
    token: str | None = None
    platform: str | None = None

    def format_row(self) -> str:
        parts = [self.tree, self.commit, self.timestamp]
        if self.token is not None:
            parts.append(self.token)
        if self.platform is not None:
            parts.append(self.platform)
        return " ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"tree": self.tree, "commit": self.commit, "timestamp": self.timestamp}
        if self.token is not None:
            data["token"] = self.token
        if self.platform is not None:
            data["platform"] = self.platform
        return data


@dataclass(frozen=True)
class CheckResult:
    """Whether a target tree is stamped in the ledger: `match` is `exact`, `md-only` or `ui-unchanged`."""

    verified: bool
    tree: str
    match: str | None = None
    matched_tree: str | None = None
    md_paths: tuple[str, ...] = ()
    ledger: Path | None = None


def utc_now() -> str:
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def stamp_line(tree: str, kind: str = KIND_VERIFY) -> str:
    return f"{_STAMPED_LABEL[kind]} tree {tree} stamped."


def stamp_command(kind: str, sha: str, commit_cfg: config.Config, checkout: config.Config) -> str:
    """`stamp <kind>` writes to the checkout's ledger: the commit's is named when it is another file."""
    if kind == KIND_REVIEW:
        ledger, checkout_ledger = commit_cfg.review_stamp_file, checkout.review_stamp_file
    elif kind == KIND_REVIEW_UI:
        ledger, checkout_ledger = commit_cfg.review_ui_stamp_file, checkout.review_ui_stamp_file
    else:
        raise ValueError(f"unsupported stamp command kind: {kind!r}")
    command = f"{commit_cfg.command} stamp {kind} {sha[:10]}"
    return command if ledger == checkout_ledger else f"{command} --file {shlex.quote(ledger)}"


def not_stamped_line(reason: str, kind: str = KIND_VERIFY) -> str:
    return f"{_STAMPED_LABEL[kind]} tree not stamped: {reason}."


def validate_stamp_file(name: str) -> str:
    if not name or "/" in name or "\\" in name or ".." in name or name.startswith("."):
        raise ValueError(
            f"invalid stamp file {name!r}: must be a plain filename without path separators, '..' or leading '.'"
        )
    return name


def ledger_path(common: Path | str, stamp_file: str = DEFAULT_STAMP_FILE) -> Path:
    return Path(common) / validate_stamp_file(stamp_file)


def lock_path(common: Path | str, stamp_file: str = DEFAULT_STAMP_FILE) -> Path:
    return Path(common) / f"{validate_stamp_file(stamp_file)}.lock"


def journal_path(common: Path | str, token: str) -> Path:
    return Path(common) / f"verified-tree-transaction-{token}.json"


def _owned(row: str, token: str) -> bool:
    fields = row.split()
    return len(fields) > 3 and fields[3] == token


def _validate_token(token: str | None) -> None:
    if token is not None and not TOKEN_RE.fullmatch(token):
        raise ValueError("invalid verification stamp token")


def read_entries(
    common: Path | str, *, stamp_file: str = DEFAULT_STAMP_FILE, platform: str | None = None,
) -> list[Entry]:
    """The stamps of a ledger, oldest first. With `platform`, only those made on it and those that name none."""
    path = ledger_path(common, stamp_file)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    entries: list[Entry] = []
    for line in lines:
        fields = line.split()
        if not fields or not TREE_RE.fullmatch(fields[0]):
            continue
        tree = fields[0]
        commit = fields[1] if len(fields) > 1 else "-"
        timestamp = fields[2] if len(fields) > 2 else ""
        token, *rest = fields[3:] if TOKEN_RE.fullmatch("".join(fields[3:4])) else (None, *fields[3:])
        entries.append(Entry(tree, commit, timestamp, token, platform=rest[0] if rest else None))
    return [entry for entry in entries if platform is None or entry.platform in (None, platform)]


def stamped_trees(
    common: Path | str, *, stamp_file: str = DEFAULT_STAMP_FILE, platform: str | None = None,
) -> set[str]:
    return {entry.tree for entry in read_entries(common, stamp_file=stamp_file, platform=platform)}


def mutate(
    directory: Path,
    operation: str,
    arguments: Sequence[str],
    *,
    stamp_file: str = DEFAULT_STAMP_FILE,
    platform: str | None = None,
) -> None:
    ledger = ledger_path(directory, stamp_file)
    token: str | None = (
        arguments[3]
        if operation == "add" and len(arguments) == 4
        else arguments[0]
        if operation != "add" and arguments
        else None
    )
    _validate_token(token)
    journal = journal_path(directory, token) if token else None
    directory.mkdir(parents=True, exist_ok=True)
    with lock_path(directory, stamp_file).open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        rows = ledger.read_text(encoding="utf-8").splitlines() if ledger.exists() else []
        if operation == "add":
            if len(arguments) not in (3, 4):
                raise ValueError("add requires tree, commit, timestamp and optional token")
            record = " ".join([*arguments, *([platform] if platform else [])])
            keep = MAX_ENTRIES - 1
            if journal and token is not None:
                if journal.exists() or any(_owned(row, token) for row in rows):
                    raise StampStateError("verification stamp token already used")
                atomic_write(journal, json.dumps({"before": rows, "pruned": rows[:-keep]}) + "\n")
            atomic_write(ledger, "\n".join(rows[-keep:] + [record]) + "\n")
        elif operation == "abort":
            if token is None:
                raise ValueError("abort requires a verification stamp token")
            published = any(_owned(row, token) for row in rows)
            kept = [row for row in rows if not _owned(row, token)]
            if published and journal and journal.exists():
                transaction = json.loads(journal.read_text(encoding="utf-8"))
                before: list[str] = list(transaction["before"])
                pruned: list[str] = list(transaction["pruned"])
                index = next((kept.index(row) for row in before[len(pruned):] if row in kept), 0)
                kept[index:index] = pruned
            if kept != rows:
                atomic_write(ledger, "\n".join(kept) + ("\n" if kept else ""))
            if journal:
                journal.unlink(missing_ok=True)
        elif operation == "complete":
            if token is None:
                raise ValueError("complete requires a verification stamp token")
            if journal:
                journal.unlink(missing_ok=True)
        else:
            raise ValueError("unknown stamp operation")


def add(
    directory: Path | str,
    tree: str,
    commit: str = "-",
    timestamp: str | None = None,
    *,
    token: str | None = None,
    stamp_file: str = DEFAULT_STAMP_FILE,
) -> Entry:
    ts = timestamp if timestamp is not None else utc_now()
    args = [tree, commit, ts] if token is None else [tree, commit, ts, token]
    mutate(Path(directory), "add", args, stamp_file=stamp_file, platform=PLATFORM)
    return Entry(tree=tree, commit=commit, timestamp=ts, token=token, platform=PLATFORM)


def abort(directory: Path | str, token: str, *, stamp_file: str = DEFAULT_STAMP_FILE) -> None:
    mutate(Path(directory), "abort", [token], stamp_file=stamp_file)


def complete(directory: Path | str, token: str, *, stamp_file: str = DEFAULT_STAMP_FILE) -> None:
    mutate(Path(directory), "complete", [token], stamp_file=stamp_file)


def snapshot(cwd: str) -> tuple[str, str]:
    tree = git(cwd, "rev-parse", "-q", "--verify", "HEAD^{tree}", check=False) or "none"
    changes = git(cwd, "--no-optional-locks", "status", "--porcelain", "--untracked-files=no", check=False)
    return tree, ("clean" if not changes else "dirty")


def finish(
    cwd: str,
    common: Path | str,
    start_state_text: str,
    *,
    token: str | None = None,
    stamp_file: str = DEFAULT_STAMP_FILE,
) -> tuple[bool, str, Entry | None]:
    parts = start_state_text.split()
    start_tree = parts[0] if parts else ""
    start_state = parts[1] if len(parts) > 1 else ""
    end_tree, end_state = snapshot(cwd)
    reason = ""
    if not start_tree or start_tree == "none":
        reason = "no Git commit was checked out"
    elif start_state != "clean":
        reason = "uncommitted changes to tracked files at the start"
    elif end_tree != start_tree:
        reason = "HEAD's tree changed during the run"
    elif end_state != "clean":
        reason = "tracked files changed during the run"
    if reason:
        return False, reason, None
    commit = resolve(cwd, "HEAD") or "-"
    entry = add(common, start_tree, commit, token=token, stamp_file=stamp_file)
    return True, "", entry


def named_paths(paths: Sequence[str], globs: Sequence[str]) -> list[str]:
    """The `paths` that one of the repository-top `globs` names (the grammar of `[gate] md_source`)."""
    return [path for path in paths if matches_any(globs, path)]


def is_md_path(path: str, md_source: Sequence[str] = ()) -> bool:
    return path.endswith(".md") and not matches_any(md_source, path)


def _diff_paths(cwd: str, tree_a: str, tree_b: str, env: Mapping[str, str] | None = None) -> list[str] | None:
    if not TREE_RE.fullmatch(tree_a) or not TREE_RE.fullmatch(tree_b):
        return None
    result = subprocess.run(
        ["git", "diff-tree", "-r", "--name-only", "-z", "--end-of-options", tree_a, tree_b],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=None if env is None else dict(env),
    )
    if result.returncode != 0:
        return None
    return [path for path in result.stdout.split("\0") if path]


def check_tree(
    cwd: str,
    common: Path | str,
    rev: str = "HEAD",
    *,
    stamp_file: str = DEFAULT_STAMP_FILE,
    md_source: Sequence[str] = (),
    ui_paths: Sequence[str] = (),
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
) -> CheckResult:
    """Whether `rev`'s tree is in the ledger, or equivalent to a tree that is.

    Equivalent is `.md`-only: every differing path is Markdown that `md_source` does not name. With `ui_paths` (the
    UI review ledger) it is `ui-unchanged` instead: no differing path is one `ui_paths` names, Markdown included.
    With `platform`, only stamps made on it count, and those that name none.
    `env` is the environment of the Git calls: a hook passes one without Git's own `GIT_DIR` and the like, which
    would point them at another repository or index than `cwd`'s.
    """
    tree = git(cwd, "rev-parse", "--verify", "--quiet", f"{rev}^{{tree}}", check=False, env=env)
    if not tree:
        raise LaneUsageError(f"stamp: {rev} names no tree here")
    ledger = ledger_path(common, stamp_file)
    entries = read_entries(common, stamp_file=stamp_file, platform=platform)
    newest_first = list(dict.fromkeys(reversed([entry.tree for entry in entries])))
    if tree in newest_first:
        return CheckResult(verified=True, tree=tree, match="exact", matched_tree=tree, ledger=ledger)
    for candidate in newest_first:
        if not TREE_RE.fullmatch(candidate) or candidate == tree:
            continue
        paths = _diff_paths(cwd, candidate, tree, env)
        if not paths:
            continue
        if ui_paths:
            if not named_paths(paths, ui_paths):
                return CheckResult(
                    verified=True, tree=tree, match="ui-unchanged", matched_tree=candidate, ledger=ledger,
                )
            continue
        if all(is_md_path(path, md_source) for path in paths):
            return CheckResult(
                verified=True,
                tree=tree,
                match="md-only",
                matched_tree=candidate,
                md_paths=tuple(paths),
                ledger=ledger,
            )
    return CheckResult(verified=False, tree=tree, match=None, matched_tree=None, ledger=ledger)


def record_review(
    cwd: str,
    common: Path | str,
    rev: str = "HEAD",
    *,
    stamp_file: str = REVIEW_STAMP_FILE,
) -> Entry:
    """Record `rev`'s tree in `<common>/<stamp_file>` (default `reviewed-trees`)."""
    tree = git(cwd, "rev-parse", "--verify", "--quiet", f"{rev}^{{tree}}", check=False)
    if not tree:
        raise LaneUsageError(f"stamp: {rev} names no tree here")
    commit = resolve(cwd, rev) or "-"
    return add(common, tree, commit, stamp_file=stamp_file)


def check_review(
    cwd: str,
    common: Path | str,
    rev: str = "HEAD",
    *,
    stamp_file: str = REVIEW_STAMP_FILE,
    md_source: Sequence[str] = (),
) -> CheckResult:
    """Check whether `rev`'s tree is recorded in `reviewed-trees` (or `.md`-only equivalent)."""
    return check_tree(cwd, common, rev, stamp_file=stamp_file, md_source=md_source)


def record_review_ui(
    cwd: str,
    common: Path | str,
    rev: str = "HEAD",
    *,
    stamp_file: str = REVIEW_UI_STAMP_FILE,
) -> Entry:
    """Record `rev`'s tree in `<common>/<stamp_file>` (default `reviewed-ui-trees`)."""
    return record_review(cwd, common, rev, stamp_file=stamp_file)


def check_review_ui(
    cwd: str,
    common: Path | str,
    rev: str = "HEAD",
    *,
    stamp_file: str = REVIEW_UI_STAMP_FILE,
    ui_paths: Sequence[str] = (),
    md_source: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
) -> CheckResult:
    """Check whether the screens of `rev`'s tree were looked at.

    True when the tree is recorded in `reviewed-ui-trees`, or differs from a recorded tree in no path `ui_paths`
    names (`[gate] review_ui_paths`). Without `ui_paths` the ledger reads like the others: exact, or `.md`-only.
    """
    return check_tree(cwd, common, rev, stamp_file=stamp_file, md_source=md_source, ui_paths=ui_paths, env=env)


def _require_common_dir(cwd: str) -> Path:
    try:
        return Path(common_dir(cwd))
    except LaneError:
        raise LaneError("stamp: not in a Git repository") from None


def command(args: Any, project: config.Config = config.DEFAULT) -> int:
    """CLI handler for `lanefather stamp`."""
    action: str = args.action
    target: str | None = args.target
    token: str | None = args.token
    as_json: bool = bool(args.json)
    review_flag: bool = bool(getattr(args, "review", False))
    flag_kind: str | None = getattr(args, "kind", None)
    if flag_kind == KIND_FULL and (action != "check" or review_flag or args.file is not None):
        raise LaneUsageError("--kind full goes with 'stamp check', without --review or --file")
    platform = PLATFORM if flag_kind == KIND_FULL else None
    if platform:
        flag_kind = KIND_VERIFY
    action_kind = action if action in (KIND_REVIEW, KIND_REVIEW_UI) else None
    if action_kind and flag_kind not in (None, action_kind):
        raise LaneUsageError(f"--kind {flag_kind} does not go with {action}")
    # The kind the command names; a bare `--review` only ever chose the ledger file.
    named_kind = action_kind or flag_kind
    if review_flag and named_kind not in (None, KIND_REVIEW):
        raise LaneUsageError(f"--review does not go with {'--kind ' if flag_kind else ''}{named_kind}")
    kind = named_kind or (KIND_REVIEW if review_flag else KIND_VERIFY)
    # What `record` and `finish` say they stamped: a bare `--review` keeps the verification line.
    recorded_kind = named_kind or KIND_VERIFY
    if args.file is not None:
        raw_file = args.file
    elif kind == KIND_REVIEW:
        raw_file = project.review_stamp_file or REVIEW_STAMP_FILE
    elif kind == KIND_REVIEW_UI:
        raw_file = project.review_ui_stamp_file or REVIEW_UI_STAMP_FILE
    else:
        raw_file = project.stamp_file or DEFAULT_STAMP_FILE
    try:
        stamp_file = validate_stamp_file(raw_file)
    except ValueError as error:
        raise LaneUsageError(str(error)) from None
    cwd = os.getcwd()
    report: Path | None = getattr(args, "report", None)
    label: str | None = getattr(args, "label", None)
    given: list[str] = getattr(args, "disposition", None) or []
    if action != KIND_REVIEW and (report is not None or label is not None or given):
        raise LaneUsageError("--report, --label and --disposition go with 'stamp review'")
    if label is not None and report is None:
        raise LaneUsageError("--label goes with --report")

    if action in ("check", "list", "start", KIND_REVIEW, KIND_REVIEW_UI) and token is not None:
        raise LaneUsageError(f"--token does not go with {action}")
    if action in ("list", "start") and target is not None:
        raise LaneUsageError(f"{action} takes no positional argument")

    if action == "start":
        tree, state_text = snapshot(cwd)
        if as_json:
            print(json.dumps({"v": VERSION, "tree": tree, "state": state_text}))
        else:
            print(f"{tree} {state_text}")
        return 0

    common = _require_common_dir(cwd)
    if action in ("record", "finish", KIND_REVIEW, KIND_REVIEW_UI) and os.environ.get(PARTIAL_RUN_ENV) == str(common):
        raise LaneError(f"stamp {action} refused: this verification runs only some suites, which stamps nothing")

    if action in ("record", KIND_REVIEW, KIND_REVIEW_UI):
        rev = target or "HEAD"
        tree = git(cwd, "rev-parse", "--verify", "--quiet", f"{rev}^{{tree}}", check=False)
        if not tree:
            raise LaneUsageError(f"stamp: {rev} names no tree here")
        commit = resolve(cwd, rev) or "-"
        settled = (
            dispositions.settle(cwd, common, rev, project, report=report, label=label, dispositions=given)
            if kind == KIND_REVIEW else []
        )
        try:
            entry = add(common, tree, commit, token=token, stamp_file=stamp_file)
        except StampStateError as error:
            raise LaneError(str(error)) from None
        except ValueError as error:
            raise LaneUsageError(str(error)) from None
        line = stamp_line(entry.tree, recorded_kind)
        if as_json:
            print(json.dumps({
                "v": VERSION,
                "stamped": True,
                "kind": recorded_kind,
                "tree": entry.tree,
                "commit": entry.commit,
                "timestamp": entry.timestamp,
                "token": entry.token,
                "ledger": str(ledger_path(common, stamp_file)),
                "line": line,
                **({"reviews": [{"label": r.label, "findings": r.findings} for r in settled]} if settled else {}),
            }))
        else:
            print(line)
            for review in settled:
                shown = ", ".join(f"{name} {value}" for name, value in review.findings.items())
                print(f"  {review.label}: {shown or 'no findings'}")
        return 0

    if action == "finish":
        if not target:
            raise LaneUsageError("finish requires the snapshot printed by 'stamp start'")
        if kind == KIND_REVIEW:
            dispositions.settle(cwd, common, "HEAD", project)
        try:
            ok, reason, entry = finish(cwd, common, target, token=token, stamp_file=stamp_file)
        except StampStateError as error:
            raise LaneError(str(error)) from None
        except ValueError as error:
            raise LaneUsageError(str(error)) from None
        if ok and entry is not None:
            line = stamp_line(entry.tree, recorded_kind)
        else:
            line = not_stamped_line(reason, recorded_kind)
        if as_json:
            print(json.dumps({
                "v": VERSION,
                "stamped": ok,
                "kind": recorded_kind,
                "tree": entry.tree if entry is not None else None,
                "commit": entry.commit if entry is not None else None,
                "timestamp": entry.timestamp if entry is not None else None,
                "reason": None if ok else reason,
                "ledger": str(ledger_path(common, stamp_file)),
                "line": line,
            }))
        else:
            print(line)
        return 0

    if action == "check":
        rev = target or "HEAD"
        result = check_tree(
            cwd, common, rev, stamp_file=stamp_file, md_source=project.md_source,
            ui_paths=project.review_ui_paths if kind == KIND_REVIEW_UI else (), platform=platform,
        )
        label = _STAMPED_LABEL[kind]
        if as_json:
            print(json.dumps({
                "v": VERSION,
                "verified": result.verified,
                "reviewed": result.verified if kind != KIND_VERIFY else None,
                "kind": KIND_FULL if platform else kind,
                **({"platform": platform} if platform else {}),
                "rev": rev,
                "tree": result.tree,
                "match": result.match,
                "matched_tree": result.matched_tree,
                "md_paths": list(result.md_paths),
                "ledger": str(result.ledger),
            }))
        elif result.verified:
            if result.match == "md-only" and result.matched_tree is not None:
                shown = ", ".join(result.md_paths[:5]) + (", ..." if len(result.md_paths) > 5 else "")
                print(f"{label} tree {result.tree} matches stamped tree {result.matched_tree} (.md-only: {shown}).")
            elif result.match == "ui-unchanged" and result.matched_tree is not None:
                print(f"{label} tree {result.tree} matches stamped tree {result.matched_tree} (no UI path differs).")
            else:
                print(f"{label} tree {result.tree} is stamped.")
        elif platform:
            print(f"Tree {result.tree} has no full stamp made on {platform}.")
        else:
            print(f"Tree {result.tree} is not {_NOT_STAMPED[kind]}.")
        return 0 if result.verified else 1

    if action == "list":
        entries = read_entries(common, stamp_file=stamp_file)
        if as_json:
            print(json.dumps({
                "v": VERSION,
                "kind": kind,
                "ledger": str(ledger_path(common, stamp_file)),
                "entries": [entry.to_dict() for entry in entries],
            }))
        else:
            for entry in entries:
                print(entry.format_row())
        return 0

    if action in ("abort", "complete"):
        if token is not None and target is not None and token != target:
            raise LaneUsageError(f"{action}: positional token and --token differ")
        chosen_token = token if token is not None else target
        if not chosen_token:
            raise LaneUsageError(f"{action} requires a 32-hex verification stamp token")
        try:
            if action == "abort":
                abort(common, chosen_token, stamp_file=stamp_file)
            else:
                complete(common, chosen_token, stamp_file=stamp_file)
        except StampStateError as error:
            raise LaneError(str(error)) from None
        except ValueError as error:
            raise LaneUsageError(str(error)) from None
        if as_json:
            print(json.dumps({"v": VERSION, "action": action, "token": chosen_token, "ok": True}))
        return 0

    raise LaneUsageError(f"unknown stamp action {action!r}")
