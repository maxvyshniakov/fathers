"""The lanefather command line: one table of commands (COMMANDS) gives top-level help, each command's
usage and example for its own --help, and the two lines a misused command prints (docs/cli.md).
"""
from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
import os
from pathlib import Path
import sys
import traceback
from typing import NoReturn

from fathers_common.cli import UsageParser, format_did_you_mean, format_top_help, suggest_word

from . import (
    __version__,
    builtin_verify,
    changelog,
    config,
    fullrun,
    gate,
    gc,
    github,
    hooks,
    journal,
    promote,
    registry,
    runtime,
    settings,
    stamp,
    state,
    status,
)
from .errors import LaneError, LaneUsageError
from .gitops import normalize_process_tmpdir


def _built_commit() -> str | None:
    try:
        text = (Path(__file__).with_name("COMMIT")).read_text().strip()
        return text or None
    except OSError:
        return None


def version() -> str:
    built = _built_commit() or "from a checkout"
    return f"lanefather {__version__} ({built})"


class Command:
    def __init__(self, summary: str, usage: str, example: str):
        self.summary, self.usage, self.example = summary, usage, example


COMMANDS: dict[str, Command] = {
    "verify": Command("run declarative [[checks.steps]] verification or print its plan",
                      "[--changed [--base REF] | --smoke | --checks A,B [--base REF] | --suites S,T] "
                      "[--plan] [--keep-going] [--jobs N] [--json]",
                      "--changed --plan --json"),
    "stamp": Command("verified-tree, review-tree and UI-review-tree stamp ledgers: record, review, review-ui, "
                     "check, list, lifecycle",
                     "record|review|review-ui|check [REV] [--kind verify|review|review-ui] [--review] "
                     "(check also: --kind full) "
                     "[--token HEX32] [--file NAME] [--json] | "
                     "review [REV] [--report FILE [--label NAME]] "
                     "[--disposition [LABEL/]ID=fixed:SHA|ticket:URL|rejected:REASON]... | "
                     "list [--kind KIND] [--review] [--file NAME] [--json] | "
                     "start | finish STATE [--token HEX32] | abort|complete TOKEN",
                     "check HEAD --json"),
    "hooks": Command("sync or install managed Git hooks, or run the pre-push gate",
                     "sync [--check] [--force] [--json] | install [--force] [--json] | pre-push [REMOTE] [URL]",
                     "install"),
    "promote": Command("run the batch gate on a SHA, check review and UI review stamps, and move dev (and main)",
                       "<sha> [--ship] [--no-push] [--slots N] [--remote NAME] [--wait SECONDS] "
                       "[--install [--deploy HOST]] [--skip-review REASON] [--skip-review-ui REASON] "
                       "[--force-reason REASON] [--json]",
                       "1a2b3c4 --no-push"),
    "full": Command("the full run in the background: take a red one, or run it here",
                    "take [--by NAME] [--json] | run [--remote NAME] [--branch NAME]", "take --by ann"),
    "sync": Command("fast-forward local dev and main to the remote",
                    "[--drop-local] [--remote NAME] [--wait SECONDS]", ""),
    "perf": Command("run the perf suite on a SHA, alone on the machine", "<sha> [--remote NAME]", "1a2b3c4"),
    "shipped": Command("comment a published version on the issues it fixes",
                       "<version> --since REF [--head REF]", "v1.4.0 --since v1.3.0"),
    "tickets": Command("report where commits and open GitHub issues disagree; changes neither",
                       "[--check] [--json]", "--check"),
    "gc": Command("delegate worktree garbage collection to spawnfather gc", "[--dry-run] [--json]", "--dry-run"),
    "settings": Command("this machine's settings: show, check, set, reset",
                        "[check|set|reset KEY [VALUE]] [--all] [--revision R] [--json]",
                        "set slots.priority.gate interactive"),
    "status": Command("registered projects on this machine", "[--json]", "--json"),
    "capabilities": Command("versioned capabilities and installed identity", "[--json]", "--json"),
    "changelog": Command("the installed release's changes, Unreleased first", "[--json] [--since VERSION]",
                         "--since 0.1.0"),
    "help": Command("show top-level or command help", "[<command>]", "promote"),
    "version": Command("show version and installed commit", "[--json]", "--json"),
}

HELP_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("verify & hooks", ("verify", "stamp", "hooks")),
    ("release", ("promote", "full", "sync", "perf", "shipped", "tickets")),
    ("system", ("gc", "settings", "status", "capabilities", "changelog", "help", "version")),
)


def format_help(prog: str = "lanefather") -> str:
    groups = [(title, [(name, COMMANDS[name].summary) for name in names]) for title, names in HELP_GROUPS]
    options = (
        ("-h, --help", "show this help and exit"),
        ("--config PATH", "project .lanefather.toml (or LANEFATHER_CONFIG)"),
        ("--version", "show version and exit"),
    )
    return format_top_help(
        f"{prog} [--config PATH] <command> ...",
        "Harness-agnostic verification, tree stamping, Git hooks, and atomic branch promotion.",
        groups,
        options,
        f"Run '{prog} <command> --help' for options and examples.",
    )


def command_help(name: str, prog: str = "lanefather") -> str:
    entry = COMMANDS[name]
    usage = f"usage: {prog} {name}" + (f" {entry.usage}" if entry.usage else "")
    lines = [usage, "", entry.summary]
    if entry.example:
        lines += ["", f"example: {prog} {name} {entry.example}"]
    return "\n".join(lines)


class _Parser(UsageParser):
    active_command: str | None = None

    def error(self, message: str) -> NoReturn:
        cmd = self.prog.split()[-1] if " " in self.prog else None
        if cmd not in COMMANDS:
            cmd = self.active_command if self.active_command in COMMANDS else None
        hint = ""
        if "invalid choice:" in message:
            word = message.split("invalid choice:", 1)[1].strip().split()[0].strip("',\"")
            suggestion = suggest_word(word, list(COMMANDS))
            if suggestion:
                hint = format_did_you_mean(suggestion)
        print(f"lanefather: {message}{hint}", file=sys.stderr)
        print(f"Try 'lanefather {cmd} --help'." if cmd else "Try 'lanefather --help'.", file=sys.stderr)
        raise SystemExit(2)


def _positive_int(raw: str) -> int:
    try:
        val = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected positive integer, got {raw!r}") from None
    if val < 1:
        raise argparse.ArgumentTypeError(f"expected positive integer, got {raw!r}")
    return val


def build_parser() -> _Parser:
    parser = _Parser(prog="lanefather", add_help=False)
    parser.add_argument("--config", help="project .lanefather.toml")
    parser.add_argument("-h", "--help", action="store_true")
    parser.add_argument("--version", action="store_true")
    sub = parser.add_subparsers(dest="command")

    # verify
    p = sub.add_parser("verify", add_help=False)
    p.add_argument("-h", "--help", action="store_true")
    p.add_argument("--changed", action="store_true")
    p.add_argument("--base")
    p.add_argument("--smoke", action="store_true")
    p.add_argument("--checks")
    p.add_argument("--suites")
    p.add_argument("--plan", action="store_true")
    p.add_argument("--keep-going", action="store_true")
    p.add_argument("--jobs", type=_positive_int)
    p.add_argument("--json", action="store_true")

    # stamp
    p = sub.add_parser("stamp", add_help=False)
    p.add_argument("-h", "--help", action="store_true")
    p.add_argument(
        "action",
        nargs="?",
        choices=("record", "review", "review-ui", "check", "list", "start", "finish", "abort", "complete"),
    )
    p.add_argument("target", nargs="?")
    p.add_argument("--kind", choices=(*stamp.KINDS, stamp.KIND_FULL))
    p.add_argument("--review", action="store_true")
    p.add_argument("--token")
    p.add_argument("--file")
    p.add_argument("--report", type=Path)
    p.add_argument("--label")
    p.add_argument("--disposition", action="append", default=[])
    p.add_argument("--json", action="store_true")

    # hooks
    p = sub.add_parser("hooks", add_help=False)
    p.add_argument("-h", "--help", action="store_true")
    p.add_argument("action", nargs="?", choices=("sync", "install", "pre-push"))
    p.add_argument("remote_args", nargs="*")
    p.add_argument("--check", action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument("--json", action="store_true")

    # promote
    p = sub.add_parser("promote", add_help=False)
    p.add_argument("-h", "--help", action="store_true")
    p.add_argument("sha", nargs="?")
    p.add_argument("--ship", action="store_true")
    p.add_argument("--no-push", action="store_true")
    p.add_argument("--slots", type=_positive_int)
    p.add_argument("--remote", default="origin")
    p.add_argument("--wait", type=float, default=30.0)
    p.add_argument("--install", action="store_true")
    p.add_argument("--deploy")
    p.add_argument("--skip-review")
    p.add_argument("--skip-review-ui")
    p.add_argument("--force-reason")
    p.add_argument("--json", action="store_true")

    # full
    p = sub.add_parser("full", add_help=False)
    p.add_argument("-h", "--help", action="store_true")
    p.add_argument("action", nargs="?", choices=("take", "run"))
    p.add_argument("--by")
    p.add_argument("--remote")
    p.add_argument("--branch")
    p.add_argument("--json", action="store_true")

    # sync
    p = sub.add_parser("sync", add_help=False)
    p.add_argument("-h", "--help", action="store_true")
    p.add_argument("--drop-local", action="store_true")
    p.add_argument("--remote", default="origin")
    p.add_argument("--wait", type=float, default=30.0)

    # perf
    p = sub.add_parser("perf", add_help=False)
    p.add_argument("-h", "--help", action="store_true")
    p.add_argument("sha", nargs="?")
    p.add_argument("--remote", default="origin")

    # shipped
    p = sub.add_parser("shipped", add_help=False)
    p.add_argument("-h", "--help", action="store_true")
    p.add_argument("version", nargs="?")
    p.add_argument("--since")
    p.add_argument("--head", default="HEAD")

    # tickets
    p = sub.add_parser("tickets", add_help=False)
    p.add_argument("-h", "--help", action="store_true")
    p.add_argument("--check", action="store_true")
    p.add_argument("--json", action="store_true")

    # gc
    p = sub.add_parser("gc", add_help=False)
    p.add_argument("-h", "--help", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--json", action="store_true")

    # settings
    p = sub.add_parser("settings", add_help=False)
    p.add_argument("-h", "--help", action="store_true")
    p.add_argument("action", nargs="?", choices=("check", "set", "reset"))
    p.add_argument("key", nargs="?")
    p.add_argument("value", nargs="?")
    p.add_argument("--all", action="store_true")
    p.add_argument("--revision")
    p.add_argument("--json", action="store_true")

    # status
    p = sub.add_parser("status", add_help=False)
    p.add_argument("-h", "--help", action="store_true")
    p.add_argument("--json", action="store_true")

    # capabilities
    p = sub.add_parser("capabilities", add_help=False)
    p.add_argument("-h", "--help", action="store_true")
    p.add_argument("--json", action="store_true")

    # changelog
    p = sub.add_parser("changelog", add_help=False)
    p.add_argument("-h", "--help", action="store_true")
    p.add_argument("--since")
    p.add_argument("--json", action="store_true")

    # help
    p = sub.add_parser("help", add_help=False)
    p.add_argument("-h", "--help", action="store_true")
    p.add_argument("topic", nargs="?")

    # version
    p = sub.add_parser("version", add_help=False)
    p.add_argument("-h", "--help", action="store_true")
    p.add_argument("--json", action="store_true")

    return parser


def _usage_fail(reason: str, command: str | None = None) -> int:
    print(f"lanefather: {reason}", file=sys.stderr)
    print(f"Try 'lanefather {command} --help'." if command else "Try 'lanefather --help'.", file=sys.stderr)
    return 2


def main(argv: Sequence[str] | None = None) -> int:
    normalize_process_tmpdir()
    raw = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()

    if not raw:
        return _usage_fail("a command is required")
    if raw in (["-h"], ["--help"]):
        print(format_help())
        return 0
    if raw == ["--version"]:
        print(version())
        return 0

    for tok in raw:
        if tok in COMMANDS:
            parser.active_command = tok
            break
        if not tok.startswith("-"):
            break
    args = parser.parse_args(raw)

    if args.version and not args.command:
        print(version())
        return 0
    if args.help and not args.command:
        print(format_help())
        return 0
    if not args.command:
        return _usage_fail("a command is required")

    cmd: str = args.command
    if getattr(args, "help", False):
        print(command_help(cmd))
        return 0

    if cmd == "help":
        topic = getattr(args, "topic", None)
        if topic is None:
            print(format_help())
            return 0
        if topic not in COMMANDS:
            suggestion = suggest_word(topic, list(COMMANDS))
            hint = format_did_you_mean(suggestion) if suggestion else ""
            return _usage_fail(f"unknown command {topic!r}{hint}", "help")
        print(command_help(topic))
        return 0

    if cmd == "version":
        if args.json:
            print(json.dumps({"v": 1, "tool": "lanefather", "version": __version__, "commit": _built_commit()},
                             sort_keys=True))
        else:
            print(version())
        return 0

    try:
        cfg_path = Path(args.config) if args.config else config.find(os.getcwd())
        readable = True
        try:
            project = config.load(cfg_path)
        except LaneError:
            # The run in the background verifies a commit by the config in it, whatever the checkout holds by then.
            if cmd != "full" or args.action != "run" or args.config:
                raise
            project, readable = config.DEFAULT, False
        store = state.Store(project)
        if readable and cmd not in registry.READ_ONLY:
            registry.register(project, store)

        if cmd == "capabilities":
            return runtime.capabilities(args, project)
        if cmd == "changelog":
            return changelog.command(args)
        if cmd == "settings":
            return settings.command(args, project)
        if cmd == "status":
            return status.command(args, project)
        if cmd == "gc":
            return gc.gc(args, store, project)
        if cmd == "stamp":
            if not args.action:
                raise LaneUsageError(
                    "stamp requires an action (record, review, review-ui, check, list, start, finish, abort, "
                    "complete)"
                )
            return stamp.command(args, project)
        if cmd == "hooks":
            if not args.action:
                raise LaneUsageError("hooks requires an action (sync, install, pre-push)")
            return hooks.command(args, project)
        if cmd == "verify":
            return builtin_verify.command(args, store)
        if cmd == "promote":
            if not args.sha:
                raise LaneUsageError("promote requires a commit SHA")
            return promote.promote(args, store)
        if cmd == "full":
            if not args.action:
                raise LaneUsageError("full requires an action (take, run)")
            return fullrun.command(args, store)
        if cmd == "sync":
            return promote.sync(args, store)
        if cmd == "perf":
            if not args.sha:
                raise LaneUsageError("perf requires a commit SHA")
            return gate.perf(args, store)
        if cmd == "shipped":
            if not args.version or not args.since:
                raise LaneUsageError("shipped requires <version> and --since REF")
            return github.shipped(args, store)
        if cmd == "tickets":
            return github.tickets(args, store)
        return _usage_fail(f"unknown command {cmd!r}")
    except LaneUsageError as error:
        return _usage_fail(str(error), cmd)
    except LaneError as error:
        print(f"lanefather: {error}", file=sys.stderr)
        return error.code
    except Exception as error:
        journal.ledger(
            f"internal error in {cmd}: {error}",
            kind="cli.internal_error",
            level="error",
            details={"command": cmd, "error": str(error)},
        )
        print(f"lanefather: internal error: {error}", file=sys.stderr)
        if os.environ.get("LANEFATHER_TRACEBACK"):
            traceback.print_exc()
        return 1
