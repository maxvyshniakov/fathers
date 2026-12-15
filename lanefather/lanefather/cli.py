"""The lanefather command line: one table of commands (COMMANDS) gives the one-screen top-level help, each command's
usage and example for its own --help, and the two lines a misused command prints (fathers#175, docs/cli.md).

--config PATH (or LANEFATHER_CONFIG) names the project's .lanefather.toml; by default it is read from the top of the
repository the command runs in. State: one JSON file per lane in the configured state directory (LANEFATHER_STATE
replaces it), receipts beside it, and every action and override in ledger.log. Refusals name the rule;
`--force-reason` overrides a cap or a missing receipt and is logged.
"""
from __future__ import annotations

import argparse
from collections.abc import Sequence
import contextlib
import json
import os
from pathlib import Path
import re
import sys
import textwrap
import traceback
from typing import Any, NoReturn

from fathers_common.cli import UsageParser, format_did_you_mean, format_top_help, suggest_word

from . import (
    __version__,
    admission,
    builtin_verify,
    changelog,
    checks,
    config,
    done,
    events,
    gate,
    gc,
    history,
    hooks,
    journal,
    land,
    lanes,
    lifecycle,
    postmerge,
    promote,
    receipts,
    registry,
    results,
    review,
    review_gate,
    runtime,
    settings,
    show,
    stamp,
    state,
    status,
    tickets,
    wait,
)
from .errors import LaneError, LaneUsageError
from .gitops import current_branch, git, normalize_process_tmpdir
from .host import CHECK_MAX_JOBS, GATE_MAX_JOBS, GATE_MIN_JOBS


def _built_commit() -> str | None:
    try:
        text = (Path(__file__).with_name("COMMIT")).read_text().strip()
        return text or None
    except OSError:
        return None


def version() -> str:
    """The version, and the commit install.py recorded beside the package (none in a checkout)."""
    built = _built_commit() or "from a checkout"
    return f"lanefather {__version__} ({built})"


class Command:
    """One row of the command table: the one-line summary the top-level help lists, the usage after the command's
    name, and one example of it."""

    def __init__(self, summary: str, usage: str, example: str):
        self.summary, self.usage, self.example = summary, usage, example


COMMANDS: dict[str, Command] = {
    "start": Command("register a lane, or activate a planned lane with --create",
                     "<id> --ticket N --claims GLOB... [--ticket N|--partial N...] [--decision URL...] "
                     "[--spec PATH...] [--specifier PATH [--specifier-session ID]|--no-specifier REASON] "
                     "[--review none|evidence|full|double] [--gate NAME] "
                     "[--review-decision TEXT] [--review-reason TEXT] [--base REF] [--branch NAME] "
                     "[--after ID...] [--scratch DIR...] [--fix-of ID,ID] [--agent KIND] "
                     "[--force-reason REASON] [--create | --no-worktree] [--json] | <id> --create [--json]",
                     "fix-login --ticket 12 --claims 'app/**' --specifier spec.md --create"),
    "next": Command("the first ready queue entry; --start registers it",
                    "[--start] [--base REF] [--create] [--force-reason REASON]",
                    "--start --create"),
    "adopt": Command("register the worktree an agent created", "<id> [<worktree>] [<branch>] [--agent KIND]",
                     'fix-login "$PWD" lane/fix-login'),
    "scope": Command("a lane's accepted scope: tickets, decisions, specs",
                     "<id> [--add-ticket N] [--add-partial N] [--add-decision URL] [--add-spec PATH] "
                     "[--mark-partial N] [--mark-complete N] [--add-gate NAME] [--add-review-decision TEXT] [--json]",
                     "fix-login --add-partial 64"),
    "check": Command("run the lane's checks; the receipt is the evidence",
                     "<id> [--rerun] [--agent KIND] [--slots N] [--json]",
                     "fix-login"),
    "wait": Command("block until a lane is registered, landed or done",
                    "<id> --for registered|landed|done [--timeout S] [--json]",
                    "fix-login --for landed --timeout 3600"),
    "land": Command("merge a green lane, smoke it, start its review",
                    "<id> [--into WORKTREE] [--keep] [--partial [--remaining TEXT]] [--repair] "
                    "[--slots N] [-m|--message TEXT] [--wait SECONDS] [--force-reason REASON] [--json]",
                    "fix-login --into .claude/worktrees/integrate"),
    "review": Command("a lane's review, its marks and its fix lane",
                      "<id> [--show] [--json] [--mark N fixed:<merge>|rejected:<reason>] [--fix-lane] [--compare] "
                      "[--record [FILE] --reviewer ALIAS [--verdict approve|changes_requested] [--ref URL] "
                      "[--note TEXT]] "
                      "[--recover [--source URL...] [--target REF] "
                      "[--reviewed-range BASE..TIP]] [--reviewer ALIAS|both] [--audit] [--force-reason REASON] | "
                      "--overall <sha> [--since <base>] [--lanes ID,ID] [--paths GLOB... | --areas FILE | --area NAME] "
                      "[--record [FILE] --reviewer ALIAS [--verdict approve|changes_requested] "
                      "[--ref URL] [--note TEXT]] [--force-reason REASON]",
                      "fix-login --mark 1 fixed:fix-login-review-fixes"),
    "done": Command("clean up a landed lane: worktree, branches, scratch",
                    "<id> [--force-reason REASON] [--json] | --finished [--dry-run] [--json]",
                    "fix-login"),
    "drop": Command("remove a lane that adds nothing to its base", "<id> [<id> ...]", "fix-login"),
    "park": Command("park a lane on park/<id>; frees cap, claims, worktree",
                    "<id> --reason REASON", "fix-login --reason 'waiting on API'"),
    "unpark": Command("resume a parked lane from park/<id>",
                      "<id> [--base REF] [--agent KIND] [--force-reason REASON]", "fix-login"),
    "abandon": Command("abandon an unlanded lane; remove worktree and claims",
                       "<id> --reason REASON [--keep-branch REF] [--force-reason REASON]",
                       "fix-login --reason 'superseded'"),
    "recheck": Command("deprecated: use 'smoke --rerun' (rerun red post-merge smoke)",
                       "<id> [--slots N]", "fix-login"),
    "smoke": Command("post-merge smoke status, rerun or accept",
                     "<id> [--rerun [--slots N] | --accept REASON] [--json]", "fix-login --rerun"),
    "keep": Command("keep a lane from auto-done; --off releases it", "<id> [--off]", "fix-login"),
    "list": Command("this repository's non-done lanes: claims, receipts, load",
                    "[--all] [--all-projects] [--json]", "--json"),
    "show": Command("one lane's details, read-only",
                    "<id> [--json] [--state-dir DIR] [--project-dir DIR]", "fix-login --json"),
    "status": Command("all registered projects' lanes (machine-wide; use 'list' here)", "[--json]", "--json"),
    "gc": Command("remove merged worktrees, branches, orphan scratch and old logs",
                  "[--dry-run] [--json]", "--dry-run"),
    "findings": Command("whether a review holds a SHA, for a publish",
                        "<sha> [--since REF] [--force-reason REASON] [--json]",
                        "HEAD --json"),
    "promote": Command("the batch gate on a SHA, then move dev (and main)",
                       "<sha> [--ship] [--no-push] [--slots N] [--remote NAME] [--wait SECONDS] "
                       "[--install [--deploy HOST]] [--force-reason REASON] [--worktree] [--json]",
                       "1a2b3c4 --no-push"),
    "sync": Command("fast-forward local dev and main to the remote",
                    "[--drop-local] [--remote NAME] [--wait SECONDS]", ""),
    "perf": Command("the perf suite on a SHA, alone on the machine", "<sha> [--remote NAME]", "1a2b3c4"),
    "shipped": Command("comment a published version on the issues it fixes",
                       "<version> --since REF [--head REF]", "v1.4.0 --since v1.3.0"),
    "results": Command("check results by tree and plan",
                       "key|lookup|record <rev> (--full | --checks A,B) [--status S] "
                       "[--source NAME] [--receipt PATH] [--platform OS-ARCH] [--json]",
                       "lookup HEAD --full"),
    "stamp": Command("verified-tree stamp ledger: record, check, list, lifecycle",
                     "record|check [REV] [--token HEX32] [--file NAME] [--json] | list [--file NAME] [--json] | "
                     "start | finish STATE [--token HEX32] | abort|complete TOKEN",
                     "check HEAD --json"),
    "verify": Command("run declarative [[checks.steps]] verification or print its plan",
                      "[--changed [--base REF] | --smoke | --checks A,B [--base REF] | --suites S,T] "
                      "[--plan] [--keep-going] [--jobs N] [--json]",
                      "--changed --plan --json"),
    "hooks": Command("sync or install managed Git hooks, or run the pre-push gate",
                     "sync [--check] [--force] [--json] | install [--force] [--json] | pre-push [REMOTE] [URL]",
                     "install"),
    "stats": Command("lane flow, outcomes, overrides, review and check health",
                     "[--days N | --since WHEN] [--lane ID] [--json]",
                     "--days 3 --json"),
    "settings": Command("this machine's settings: show, check, set, reset",
                        "[check|set|reset KEY [VALUE]] [--all] [--revision R] [--json]",
                        "set host.min_disk_gb 150"),
    "changelog": Command("the installed release's changes, Unreleased first", "[--json] [--since VERSION]",
                         "--since 0.1.0"),
    "capabilities": Command("versioned capabilities and installed identity", "[--json]", "--json"),
    "project-hook": Command("run one configured project policy", "<name> [-- ARGS...]", "readiness -- --json"),
    "help": Command("show top-level or command help", "[<command>]", "start"),
    "version": Command("show version and installed commit", "[--json]", "--json"),
}

HELP_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("workflow", ("start", "next", "adopt", "scope", "check", "wait", "land", "review", "done")),
    ("manage", ("drop", "park", "unpark", "abandon", "recheck", "smoke", "keep", "list", "show", "status", "gc")),
    ("release & system", ("findings", "promote", "sync", "perf", "shipped", "results", "stamp", "verify", "hooks",
                          "stats", "settings", "changelog", "capabilities", "project-hook", "help", "version")),
)

WIDTH = 78


def format_help(prog: str = "lanefather") -> str:
    """One-screen grouped top-level help generated from COMMANDS."""
    groups = [(title, [(name, COMMANDS[name].summary) for name in names]) for title, names in HELP_GROUPS]
    options = (
        ("-h, --help", "show this help and exit"),
        ("--config PATH", "project .lanefather.toml (or LANEFATHER_CONFIG)"),
        ("--version", "show version and exit"),
    )
    return format_top_help(
        f"{prog} [--config PATH] <command> ...",
        "Parallel changes in one repository: register, check, land, review, clean up.",
        groups,
        options,
        f"Run '{prog} <command> --help' for options and examples.",
    )


_COMMAND_HINTS: dict[str, str] = {
    "new": "start",
    "create": "start",
    "add": "start",
    "finish": "done",
    "close": "done",
    "cleanup": "done",
    "cancel": "abandon",
    "discard": "abandon",
    "resume": "unpark",
    "pause": "park",
    "test": "check",
    "info": "show",
    "merge": "land",
    "ls": "list",
    "ship": "promote",
}

_COMMAND_GUIDANCE: dict[str, str] = dict.fromkeys(
    ("rm", "remove", "delete"),
    "use 'done' (landed), 'drop' (empty), or 'abandon' (unlanded)",
)

_OPTION_HINTS: dict[str, str] = {
    "--issue": "--ticket",
    "--issues": "--ticket",
    "--branch": "--base",
    "--from": "--base",
    "--force": "--force-reason",
    "--keep": "--keep-branch",
}


class Parser(UsageParser):
    """An argparse parser whose usage errors follow docs/cli.md: `<tool>: <reason>` and one more line; for a command,
    that line gives its usage, one example and the pointer to its --help, so an agent recovers without a help turn
    (fathers#175)."""

    def __init__(self, *args: Any, row: Command | None = None, tool: str = "lanefather", **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.row, self.tool = row, tool
        self.children: dict[str, Parser] = {}
        # An option that is required unless one of these options is given (start's --ticket, or --partial).
        self.required_unless: list[tuple[argparse.Action, tuple[str, ...]]] = []

    def suggest_command(self, word: str) -> str | None:
        return suggest_word(word, self.children.keys(), hints=_COMMAND_HINTS)

    def _suggest_option(self, flag: str) -> str | None:
        options = [opt for action in self._actions for opt in action.option_strings]
        return suggest_word(flag, options, hints=_OPTION_HINTS)

    def unknown_option(self, word: str) -> NoReturn:
        flag = word.partition("=")[0]
        hint = self._suggest_option(flag)
        if hint:
            self.usage_error(
                f"unknown option {self.option_name(flag)}{format_did_you_mean(hint, quote=self.option_name)}"
            )
        super().unknown_option(word)

    def usage_error(self, message: str) -> NoReturn:
        unknown = re.match(r"argument <command>: invalid choice: '?([^' ]+)'?", message)
        if unknown:
            word = unknown.group(1)
            guidance = _COMMAND_GUIDANCE.get(word)
            if guidance:
                message = f"unknown command '{word}' ({guidance})"
            else:
                hint = self.suggest_command(word)
                message = f"unknown command '{word}'{format_did_you_mean(hint)}"
        if self.row is None:
            pointer = f"Try '{self.tool} --help'."
        else:
            example = f" Example: {self.prog} {self.row.example}".rstrip() + "." if self.row.example else ""
            pointer = f"Usage: {self.prog} {self.row.usage}.{example} Try '{self.prog} --help'."
        self.exit(2, f"{self.tool}: {message}\n{pointer}\n")

    def format_help(self) -> str:
        if self.row is None:
            return format_help(self.tool)
        return super().format_help()

    def option_name(self, name: str) -> str:
        return repr(name)


def add(root: Parser, commands: Any, name: str, details: str = "", *, prog: str = "lanefather") -> Parser:
    """A command's parser from its row: its usage line, its summary and details, and its example."""
    row = COMMANDS[name]
    text = row.summary[0].upper() + row.summary[1:] + "." + (" " + details if details else "")
    child: Parser = commands.add_parser(name, help=row.summary, row=row, tool=prog, prog=f"{prog} {name}",
                                        parent=root,
                                        usage=f"%(prog)s {row.usage}", description=textwrap.fill(text, WIDTH),
                                        epilog=f"example: {prog} {name} {row.example}".rstrip(),
                                        formatter_class=argparse.RawDescriptionHelpFormatter)
    root.children[name] = child
    return child


class ScopeIssue(argparse.Action):
    """--ticket and --partial (and scope's --add-ticket and --add-partial) append (number, partial) to one list, so
    the lane's scope keeps the order they were given in."""

    def __init__(self, option_strings: Sequence[str], dest: str, *, partial: bool = False, **kwargs: Any):
        super().__init__(option_strings, dest, **kwargs)
        self.partial = partial

    def __call__(self, parser: argparse.ArgumentParser, namespace: argparse.Namespace, values: Any,
                 option_string: str | None = None) -> None:
        given: list[tuple[str, bool]] = list(getattr(namespace, self.dest, None) or [])
        given.append((str(values), self.partial))
        setattr(namespace, self.dest, given)


def agent_kind(value: str) -> str:
    cleaned = value.strip().lower()
    if not events.AGENT_KIND_RE.fullmatch(cleaned):
        raise argparse.ArgumentTypeError(
            f"invalid agent kind {value!r}: use lowercase letters, digits, '.', '_' or '-'")
    return cleaned


def parser(project: config.Config = config.DEFAULT) -> Parser:
    prog = project.command
    blocks = project.review_blocks
    root = Parser(prog=prog, tool=prog, usage="%(prog)s [--config PATH] <command> ...",
                  description="Parallel changes in one repository: lanes registered, checked, landed, reviewed\n"
                              "and cleaned up.",
                  epilog=f"'{prog} <command> --help' gives a command's options and an example.\nRefusals name the "
                         "rule; --force-reason overrides one, logged.",
                  formatter_class=argparse.RawDescriptionHelpFormatter)
    root.add_argument("--config", metavar="PATH", help="the project's .lanefather.toml (or LANEFATHER_CONFIG)")
    root.add_argument("--version", action="version", version=version())
    commands = root.add_subparsers(dest="command", required=True, metavar="<command>", title="commands")
    p = add(root, commands, "start", "Prints the brief header for the lane's prompt and the lane's next commands. "
            "A fix lane named with --fix-of lands without a review of its own (fathers#174).", prog=prog)
    p.add_argument("id")
    ticket = p.add_argument("--ticket", dest="issues", action=ScopeIssue, required=True, metavar="N",
                            help="an issue the lane completes, its merge saying Fixes #N (repeatable; the first is "
                                 "the primary ticket), or none")
    p.required_unless.append((ticket, ("--partial", "--create")))
    p.add_argument("--partial", dest="issues", action=ScopeIssue, partial=True, metavar="N",
                   help="an issue the lane does only part of, its merge saying Refs #N (repeatable, in order with "
                        "--ticket)")
    p.add_argument("--decision", action="append", metavar="URL",
                   help="an owner or coordinator decision the lane answers to: the URL of one issue comment "
                        "(repeatable)")
    p.add_argument("--spec", action="append", metavar="PATH",
                   help="a spec file the lane answers to, relative to the repository (repeatable)")
    p.add_argument("--specifier", metavar="PATH",
                   help="pre-lane specifier note copied to <scratch>/specifier.md (UTF-8, <= 32 KiB)")
    p.add_argument("--specifier-session", dest="specifier_session", metavar="ID",
                   help="session or thread id/URI of the specifier run (stored under specifier.session)")
    p.add_argument("--no-specifier", metavar="REASON",
                   help="waive the pre-lane specifier note with a reason (at least 10 characters)")
    claims_arg = p.add_argument(
        "--claims", "--claim", dest="claims", nargs="+", action="extend", required=True, metavar="GLOB",
        help="glob patterns of paths this lane owns (repeatable or comma-separated; alias: --claim)",
    )
    p.required_unless.append((claims_arg, ("--create",)))
    p.add_argument("--base", help="integration branch or commit (default: this worktree's branch)")
    p.add_argument("--branch", help="lane branch (default: lane/<id>)")
    p.add_argument("--after", nargs="+", action="extend", default=[], metavar="ID",
                   help="land after these lanes; their claims may overlap (repeatable or comma-separated)")
    p.add_argument("--scratch", nargs="+", action="extend", default=[], metavar="DIR",
                   help="extra scratch dirs done removes (repeatable or comma-separated)")
    p.add_argument("--create", action="store_true",
                   help="create the worktree now instead of adopting one (or activate an existing planned lane)")
    p.add_argument("--no-worktree", action="store_true",
                   help="register a planned lane without creating a worktree "
                        "(current default when --create is omitted)")
    p.add_argument("--fix-of", action="append", metavar="ID,ID",
                   help="a fix lane for the review findings of these landed lanes: its land is exempt from review")
    p.add_argument("--review", choices=("none", "evidence", "full", "double"),
                   help="review risk class checked at land (none, evidence, full, double)")
    p.add_argument("--review-decision", metavar="TEXT",
                   help="with --review evidence: owner decision quote and date (or use --decision URL)")
    p.add_argument("--gate", "--evidence-check", dest="gate", metavar="NAME",
                   help="with --review evidence: check or test name that guards the change (alias: --evidence-check)")
    p.add_argument("--review-reason", metavar="TEXT",
                   help="optional reason for review class none or evidence, listed at promote")
    p.add_argument("--agent", type=agent_kind,
                   help="the agent starting the lane (e.g. claude-code, codex, antigravity, t3-code)")
    p.add_argument("--force-reason", help="start despite the lane cap or disk floor; logged")
    p.add_argument("--json", action="store_true", help="the version-1 start result as JSON")
    p.set_defaults(run=lanes.start)
    p = add(root, commands, "next", "Prints the first ready entry of the ranked queue as a brief header.", prog=prog)
    p.add_argument("--start", action="store_true", help="register the lane, as start would")
    p.add_argument("--base", help="integration branch (default: the queue's base, else this worktree's branch)")
    p.add_argument("--create", action="store_true", help="with --start: create the worktree now")
    p.add_argument("--force-reason", help="with --start: start despite the lane cap or disk floor; logged")
    p.set_defaults(run=lanes.next_lane)
    p = add(root, commands, "adopt", "Prints the lane's next commands.", prog=prog)
    p.add_argument("id")
    p.add_argument("worktree", nargs="?", help="worktree path (default: current working directory)")
    p.add_argument("branch", nargs="?", help="branch name (default: current git branch of worktree)")
    p.add_argument("--agent", type=agent_kind,
                   help="the agent adopting the worktree (e.g. claude-code, codex, antigravity, t3-code)")
    p.set_defaults(run=lanes.adopt)
    p = add(root, commands, "scope", "Prints the lane's tickets, decisions and specs in order, or changes a planned "
            "or active lane's: a ticket it completes lands as Fixes #N, a partial one as Refs #N; the first "
            "ticket it completes is the primary one (lanefather.scope).", prog=prog)
    p.add_argument("id")
    p.add_argument("--add-ticket", dest="add_issues", action=ScopeIssue, metavar="N",
                   help="add an issue the lane completes (repeatable)")
    p.add_argument("--add-partial", dest="add_issues", action=ScopeIssue, partial=True, metavar="N",
                   help="add an issue the lane does only part of (repeatable)")
    p.add_argument("--add-decision", action="append", metavar="URL",
                   help="add an owner or coordinator decision: the URL of one issue comment (repeatable)")
    p.add_argument("--add-spec", action="append", metavar="PATH",
                   help="add a spec file, relative to the repository (repeatable)")
    p.add_argument("--mark-partial", action="append", metavar="N", help="mark one of its tickets partial")
    p.add_argument("--mark-complete", action="append", metavar="N", help="mark one of its tickets complete")
    p.add_argument("--add-gate", "--set-gate", dest="add_gate", metavar="NAME",
                   help="set or update the guarding check/test name for --review evidence (alias: --set-gate)")
    p.add_argument("--add-review-decision", "--set-review-decision", dest="add_review_decision", metavar="TEXT",
                   help="set or update the inline owner decision quote+date for --review evidence "
                        "(alias: --set-review-decision)")
    p.add_argument("--json", action="store_true", help="the version-1 scope: lane, ticket and scope")
    p.set_defaults(run=lanes.scope_command)
    p = add(root, commands, "check", "In the lane's worktree, on a clean committed tree: the checks the tree's plan "
            "selects for the lane's diff, and the receipt for the tree (lanefather.checks). Leases Slotfather slots "
            "for itself; run directly, never wrapped in `slotfather run --`.", prog=prog)
    p.add_argument("id")
    p.add_argument("--rerun", action="store_true", help="run every suite even if a receipt covers the tree")
    p.add_argument("--agent", type=agent_kind,
                   help="the agent that built the lane, e.g. claude-code, codex, antigravity, t3-code "
                        "(default: the agent session this check runs in)")
    p.add_argument("--slots", "--jobs", dest="slots", type=int, choices=range(1, 5),
                   help="verification worker budget passed as verify --jobs (default: slotfather advise, at most "
                        f"{CHECK_MAX_JOBS}; alias: --jobs)")
    p.add_argument("--json", action="store_true", help="the version-1 check result as JSON")
    p.set_defaults(run=checks.check)
    p = add(root, commands, "wait", "Instead of a loop over list: sleeps with a growing pause and reads the lane's "
            "record. Exits 0 once the lane is in the state, 75 with the current state when the timeout passes "
            f"first (default {wait.DEFAULT_TIMEOUT:g} s; 0 answers at once), 3 when it cannot come (a dropped lane "
            "never lands). A lane done before the wait began is not taken for a new registration.", prog=prog)
    p.add_argument("id")
    p.add_argument("--for", dest="target", required=True, choices=wait.TARGETS)
    p.add_argument("--timeout", "--wait", dest="timeout", type=seconds, default=wait.DEFAULT_TIMEOUT, metavar="S",
                   help=f"give up after S seconds (default {wait.DEFAULT_TIMEOUT:g}; alias: --wait)")
    p.add_argument("--json", action="store_true", help="the version-1 reply: lane, for, status, reached, waited")
    p.set_defaults(run=wait.command)
    land_review = (
        f"Earlier finished reviews with unmarked {'/'.join(blocks)} findings hold the merge (fathers#177)."
        if blocks
        else "Unmarked findings from earlier finished reviews are reported without holding the merge (fathers#177)."
    )
    p = add(root, commands, "land", "After a current green receipt: merge, start the review and run the post-merge "
            f"smoke. {land_review} Leases Slotfather slots for itself; run directly, never wrapped in "
            "`slotfather run --`.", prog=prog)
    p.add_argument("id")
    p.add_argument("--into", help="integration worktree (default: the worktree on the lane's base branch)")
    p.add_argument("-m", "--message")
    p.add_argument("--slots", "--jobs", dest="slots", type=int, choices=range(1, 5),
                   help="worker budget passed as verify --jobs for the post-merge smoke "
                        "(default: slotfather advise --max 3; alias: --jobs)")
    p.add_argument("--keep", action="store_true",
                   help="leave the landed lane for done (another lane needs its artifacts)")
    p.add_argument("--partial", action="store_true",
                   help="treat this land as partial for every ticket of the lane: emit Refs #N and skip the "
                        "integrated label")
    p.add_argument("--remaining", metavar="TEXT",
                   help="with --partial: note what work remains open on the ticket in the land comment")
    p.add_argument("--repair", action="store_true",
                   help="finish landing an active lane whose branch is already merged into the integration worktree")
    p.add_argument("--force-reason", help="override a missing green receipt or a review hold, with a logged reason")
    p.add_argument("--wait", type=float, default=120, metavar="SECONDS", help="wait this long for the landing lock")
    p.add_argument("--json", action="store_true", help="the version-1 land result as JSON")
    p.set_defaults(run=land.land)
    p = add(root, commands, "review", "The lane's one independent review (Carbon or Fable, or the [review] panel), "
            "its marks and its fix lane; --overall for promote --ship (lanefather.review).", prog=prog)
    p.add_argument("id", nargs="?")
    p.add_argument("--show", action="store_true",
                   help="display existing review without running a new review")
    p.add_argument("--json", action="store_true",
                   help="emit review status, verdict and findings as version-1 JSON")
    p.add_argument("--mark", nargs=2, action="append", metavar=("N", "fixed:COMMIT|rejected:REASON"),
                   help="mark finding N fixed by a commit/merge (or lane id) or rejected with a reason")
    p.add_argument("--fix-lane", action="store_true",
                   help="register <id>-review-fixes on a landed lane's worktree (or open a pre-land fix round)")
    p.add_argument("--reviewer", metavar="ALIAS|both",
                   help="run this reviewer (a model alias, provider/CLI name or model id of the models file, such as "
                        "carbon, fable, opus, neon, antigravity, google, agy or gemini-4-carbon), or "
                        "both: the configured panel, else carbon and fable")
    p.add_argument("--compare", action="store_true",
                   help="each reviewer's findings side by side with their marks (fixed or rejected)")
    p.add_argument("--record", metavar="FILE", nargs="?", const=True,
                   help="record a review performed outside lanefather (requires --reviewer): its report FILE or '-' "
                        "for stdin (required on full/double lanes unless --force-reason is passed), or --verdict alone")
    p.add_argument("--verdict", choices=review.RECORD_VERDICTS,
                   help="with --record: approve (no findings) or changes_requested (one blocking finding, --note); "
                        "with a FILE, checked against its findings")
    p.add_argument("--ref", metavar="URL",
                   help="with --record: where the review lives (a PR comment, issue comment or thread link)")
    p.add_argument("--note", metavar="TEXT",
                   help="with --record: the reviewer's summary; required for --verdict changes_requested")
    p.add_argument("--recover", action="store_true",
                   help="recover historical review evidence from GitHub issue comments without rerunning the review")
    p.add_argument("--source", action="append", metavar="URL",
                   help="with --recover: GitHub issue comment URL with historical review dispositions (repeatable)")
    p.add_argument("--target", metavar="REF",
                   help="with --recover: target ref to verify fix commit ancestry against")
    p.add_argument("--reviewed-range", metavar="BASE..TIP",
                   help="with --recover: reviewed commit range to verify against the lane's landed scope")
    p.add_argument("--audit", action="store_true",
                   help="run or record a non-blocking post-hoc audit review of a none/evidence lane")
    p.add_argument("--overall", metavar="SHA",
                   help="the overall review of --since..SHA; its findings become one ticket")
    p.add_argument("--since", metavar="BASE", help="with --overall: the base, origin/main for promote --ship")
    p.add_argument("--lanes", action="append", metavar="ID,ID",
                   help="with --overall: landed lane ids covered by this batch review (satisfies each in review gate)")
    p.add_argument("--paths", nargs="+", action="extend", metavar="GLOB",
                   help="with --overall: restrict the review diff to paths matching these globs (repeatable)")
    p.add_argument("--areas", metavar="FILE",
                   help="with --overall: TOML or JSON file of named path groups; each area is reviewed separately "
                        "and its findings become one ticket with an area label")
    p.add_argument("--area", metavar="NAME",
                   help="with --overall: select one area receipt (for --mark or inspecting/retrying its ticket)")
    p.add_argument("--force-reason", help="review again although the lane has a review, or register the fix lane "
                                          "over the lane cap; logged")
    p.set_defaults(run=review.review)
    p = add(root, commands, "findings", "Unfinished reviews and unmarked blocking findings, as promote applies them "
            "(fathers#109).", prog=prog)
    p.add_argument("sha")
    p.add_argument("--since", metavar="REF", help="lanes landed after REF (default: local dev)")
    p.add_argument("--json", action="store_true", help="the version-1 report")
    p.add_argument("--force-reason", help="answer 0 although a review holds the SHA; logged")
    p.set_defaults(run=review_gate.findings)
    p = add(root, commands, "done", "After landing: stops what the lane left running, removes its worktree, branches, "
            "build directories and scratch. A red post-merge smoke that a later green gate or smoke on the "
            "integration branch cleared does not refuse. --finished: done on every finished lane of the registered "
            "projects.", prog=prog)
    p.add_argument("id", nargs="?")
    p.add_argument("--finished", action="store_true",
                   help="every finished lane of the registered projects: landed, smoke green, review finished or "
                        "exempt with every finding marked, not kept")
    p.add_argument("--dry-run", action="store_true", help="with --finished: list the lanes and sizes, remove nothing")
    p.add_argument("--force-reason", help="clean up a lane that is not landed or lacks a ticket comment; logged")
    p.add_argument("--json", action="store_true", help="the version-1 done result as JSON")
    p.set_defaults(run=done.done)
    p = add(root, commands, "drop", "A planned or active lane with no commits beyond its base, or commits that change "
            "nothing: done's cleanup, with no override; refuses otherwise. Several ids drop each in turn.", prog=prog)
    p.add_argument("id", nargs="+")
    p.set_defaults(run=done.drop)
    p = add(root, commands, "park", "Saves the lane's branch tip on park/<id>, removes its worktree and lane branch, "
            "keeps its receipts, and marks it done with outcome parked (does not satisfy --after).", prog=prog)
    p.add_argument("id")
    p.add_argument("--reason", required=True, help="why the lane is parked")
    p.set_defaults(run=_run_park)
    p = add(root, commands, "unpark", "Re-registers a parked lane from park/<id>, preserving its scope, claims and "
            "base, and creates a fresh worktree.", prog=prog)
    p.add_argument("id")
    p.add_argument("--base", help="integration branch or commit (default: the parked lane's base)")
    p.add_argument("--agent", type=agent_kind,
                   help="the agent unparking the lane (e.g. claude-code, codex, antigravity, t3-code)")
    p.add_argument("--force-reason", help="unpark despite the lane cap, disk floor, or abandoned --after; logged")
    p.set_defaults(run=lanes.unpark)
    p = add(root, commands, "abandon", "Marks a planned or active lane done with outcome abandoned and removes its "
            "worktree, branch, scratch and claims. Refuses when the branch has commits not merged anywhere unless "
            "--keep-branch or --force-reason is given.", prog=prog)
    p.add_argument("id")
    p.add_argument("--reason", required=True, help="why the lane is abandoned")
    p.add_argument("--keep-branch", metavar="REF",
                   help="save the lane's branch tip at REF (e.g. park/<id>) before removing it")
    p.add_argument("--force-reason", help="discard unmerged commits or uncommitted changes; logged")
    p.set_defaults(run=_run_abandon)
    p = add(root, commands, "recheck", "On the integration tip that holds its merge; green replaces the red result "
            "(lanefather.land).", prog=prog)
    p.add_argument("id")
    p.add_argument("--slots", "--jobs", dest="slots", type=int, choices=range(1, 5),
                   help="worker budget passed as verify --jobs (default: slotfather advise --max 3; alias: --jobs)")
    p.set_defaults(run=land.recheck)
    p = add(root, commands, "smoke", "Shows the lane's post-merge smoke status, reruns a red, killed or missing "
            "post-merge smoke (--rerun), or accepts a red, killed or missing smoke with an audited reason "
            "(--accept REASON).", prog=prog)
    p.add_argument("id")
    p.add_argument("--rerun", action="store_true",
                   help="rerun a red, killed or missing post-merge smoke")
    p.add_argument("--accept", metavar="REASON",
                   help="accept a red, killed or missing post-merge smoke with an audited reason")
    p.add_argument("--slots", "--jobs", dest="slots", type=int, choices=range(1, 5),
                   help="with --rerun: worker budget passed as verify --jobs "
                        "(default: slotfather advise --max 3; alias: --jobs)")
    p.add_argument("--json", action="store_true", help="the version-1 smoke status or action result as JSON")
    p.set_defaults(run=_run_smoke)
    p = add(root, commands, "keep", "Auto-done, done --finished and start's disk repair leave a kept lane (its scratch "
            "is in use).", prog=prog)
    p.add_argument("id")
    p.add_argument("--off", action="store_true", help="release the lane to auto-done again")
    p.set_defaults(run=done.keep)
    p = add(root, commands, "list", prog=prog)
    p.add_argument("--all", "--done", dest="all", action="store_true", help="include done lanes (alias: --done)")
    p.add_argument("--all-projects", action="store_true",
                   help="every repository's lanes in the Store, each naming its project (default: this repository's)")
    p.add_argument("--json", action="store_true", help="the lane records with their worktree and receipt state, the "
                                                        "cap and the host, as JSON")
    p.set_defaults(run=lanes.list_lanes)
    p = add(root, commands, "show", "For people and dashboards.", prog=prog)
    p.add_argument("id")
    p.add_argument("--json", action="store_true", help="version-1 lane summary")
    p.add_argument("--state-dir", metavar="DIR", help="explicit lane-state directory, without creating it")
    p.add_argument("--project-dir", metavar="DIR", help="resolve project config and verify lane repository identity")
    p.set_defaults(run=show.show)
    p = add(root, commands, "status", "Every registered project's lanes on this machine, for dashboards "
            "(lanefather.status).", prog=prog)
    p.add_argument("--json", action="store_true", help="the version-1 snapshot")
    p.set_defaults(run=status.status)
    p = add(root, commands, "gc", prog=prog)
    p.add_argument("--dry-run", action="store_true", help="report removals without changing anything")
    p.add_argument("--json", action="store_true", help="machine-readable removals, retained paths and errors")
    p.set_defaults(run=gc.collect)
    p = add(root, commands, "promote", "Fast-forwards local dev (and main) to the SHA and pushes it "
            "(lanefather.promote). Leases Slotfather slots for itself; run directly, never wrapped in "
            "`slotfather run --`.", prog=prog)
    p.add_argument("sha")
    p.add_argument("--ship", action="store_true", help="also main: pushes <sha>:dev and <sha>:main together")
    p.add_argument("--no-push", action="store_true",
                   help="move the local branches only, and only to a SHA the remote already has (#666)")
    p.add_argument("--slots", "--jobs", dest="jobs", type=int, choices=range(1, 9), metavar="{1..8}",
                   help="worker budget passed as verify --jobs for the batch gate "
                        f"(default: slotfather advise --max {GATE_MAX_JOBS} with a {GATE_MIN_JOBS}-slot floor on "
                        "multi-slot machines, sized after any load wait; alias: --jobs)")
    p.add_argument("--remote", default="origin")
    p.add_argument("--wait", type=float, default=120, metavar="SECONDS", help="wait this long for the landing lock")
    p.add_argument("--install", action="store_true",
                   help="then run the project's install steps from the gate worktree")
    p.add_argument("--deploy", metavar="HOST", help="with --install: then run the project's deploy steps for HOST")
    p.add_argument("--force-reason", help="move dev although a lane landed since dev lacks a finished, fully marked "
                                          "review; logged")
    p.add_argument("--worktree", action="store_true",
                   help="run in a durable release worktree under <state_dir>/worktrees/ (cleaned on completion)")
    p.add_argument("--json", action="store_true", help="the version-1 promote result as JSON")
    p.set_defaults(run=promote.promote)
    p = add(root, commands, "sync", "Fetches, then moves them under the landing lock; --drop-local resets them to the "
            "remote, keeping a backup branch.", prog=prog)
    p.add_argument("--drop-local", action="store_true",
                   help="reset local dev and main to the remote; the commits it lacks go to backup/<branch>-<date>")
    p.add_argument("--remote", default="origin")
    p.add_argument("--wait", type=float, default=120, metavar="SECONDS", help="wait this long for the landing lock")
    p.set_defaults(run=promote.sync)
    p = add(root, commands, "perf", "The perf suite (#579) in the gate worktree; moves nothing.", prog=prog)
    p.add_argument("sha")
    p.add_argument("--remote", default="origin", help="whose main a red run bisects from (default: origin)")
    p.set_defaults(run=gate.perf)
    p = add(root, commands, "shipped", "After a release publish: comments the version on each issue a Fixes #N line in "
            "REF..HEAD names (lanefather.tickets, [tickets] release_comment).", prog=prog)
    p.add_argument("version", help="the published version, for example v1.4.0")
    p.add_argument("--since", required=True, metavar="REF", help="the previous release (tag or commit)")
    p.add_argument("--head", default="HEAD", metavar="REF", help="the released commit (default: HEAD)")
    p.set_defaults(run=tickets.shipped)
    p = add(root, commands, "results", "The key, whether a plan is verified on a tree, or a result produced outside "
            "Lanefather (lanefather.results, docs/results.md).", prog=prog)
    p.add_argument("action", choices=("key", "lookup", "record"))
    p.add_argument("rev", help="a commit, branch or tree")
    p.add_argument("--full", action="store_true", help="the full gate")
    p.add_argument("--checks", metavar="A,B", help="check ids; for record, A=passed,B=failed")
    p.add_argument("--status", help="with record: green or red for --full, passed or failed for --checks")
    p.add_argument("--source", default="manual", help="with record: who produced the result (external:SOURCE)")
    p.add_argument("--receipt", help="with record: the report or run that holds the result")
    p.add_argument("--platform", help="the platform the result is for, <os>-<arch> such as linux-x64 (default: this "
                                      "host's); a result stands only for its own platform")
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=results.command)
    p = add(root, commands, "stamp", "Tree-keyed verified-tree stamp ledger in the Git common directory with "
            ".md-only equivalence (lanefather.stamp, fathers#48), except for Markdown that [gate] md_source names as "
            "source. Full verifiers call record (or start/finish) to emit "
            "the standard stamp line; pre-push hooks and promote call check.", prog=prog)
    p.add_argument("action", choices=("record", "check", "list", "start", "finish", "abort", "complete"))
    p.add_argument("target", nargs="?", metavar="REV|STATE|TOKEN",
                   help="rev for record/check (default HEAD), snapshot for finish, or 32-hex token for abort/complete")
    p.add_argument("--token", metavar="HEX32",
                   help="32-hex transaction token for transactional record/finish/abort/complete")
    p.add_argument("--file", metavar="NAME",
                   help="ledger filename in the Git common directory (default: [gate] stamp_file or verified-trees)")
    p.add_argument("--json", action="store_true", help="the version-1 JSON reply")
    p.set_defaults(run=stamp.command)
    p = add(root, commands, "verify", "Runs declarative [[checks.steps]] from .lanefather.toml with DAG needs, "
            "canary wave-0 barrier, memory admission, Slotfather leasing, report.json output, and verified-tree "
            "stamping on full runs (fathers#303).", prog=prog)
    p.add_argument("--changed", action="store_true", help="select steps affected by changes since --base")
    p.add_argument("--base", metavar="REF", help="comparison base ref for --changed (or passed with --checks)")
    p.add_argument("--plan", action="store_true", help="print the verification plan without running steps")
    p.add_argument("--smoke", action="store_true", help="select [checks] smoke steps and their needs closure")
    p.add_argument("--checks", metavar="A,B", help="run only these comma-separated step names")
    p.add_argument("--suites", metavar="S,T", help="run steps belonging to these comma-separated suites")
    p.add_argument("--keep-going", action="store_true", help="continue independent steps after a failure")
    p.add_argument("--jobs", "--slots", dest="jobs", type=int, metavar="N",
                   help="worker slot budget (alias: --slots)")
    p.add_argument("--json", action="store_true", help="with --plan: emit the check-contract plan JSON")
    p.set_defaults(run=builtin_verify.command)
    p = add(root, commands, "hooks", "Syncs managed reference-transaction and pre-push hooks, configures "
            "core.hooksPath (install), or runs the clean-worktree pre-push gate (fathers#303).", prog=prog)
    p.add_argument("action", choices=("sync", "install", "pre-push"))
    p.add_argument("remote_args", nargs="*", metavar="ARG",
                   help="with pre-push: remote name and URL passed by Git")
    p.add_argument("--check", action="store_true", help="with sync: report drift without writing files")
    p.add_argument("--force", action="store_true",
                   help="overwrite unmanaged hooks and remove obsolete package-kit lane-check shims")
    p.add_argument("--json", action="store_true", help="with sync/install: emit version-1 JSON")
    p.set_defaults(run=hooks.command)
    p = add(root, commands, "stats", "Lane flow, outcomes, overrides, review and per-check p50/p90 from lane records, "
            "receipts, events and run history (lanefather.history).", prog=prog)
    p.add_argument("--days", type=float, default=None, help="the window in days (default 7; 0: everything kept)")
    p.add_argument("--since", metavar="WHEN", help="window start age (e.g. 90m, 36h, 7d) or ISO date/time")
    p.add_argument("--lane", help="scope all stats blocks to this lane")
    p.add_argument("--json", action="store_true", help="the version-1 report")
    p.set_defaults(run=history.command)
    p = add(root, commands, "settings", "Review start, rerun wait, slot priorities, free-disk floor "
            "(lanefather.settings).", prog=prog)
    p.add_argument("action", nargs="?", choices=("check", "set", "reset"))
    p.add_argument("key", nargs="?")
    p.add_argument("value", nargs="?")
    p.add_argument("--all", action="store_true", help="with reset: every setting")
    p.add_argument("--revision", help="with set or reset: refuse when the settings changed since this revision")
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=settings.settings)
    p = add(root, commands, "changelog", "Godfather's what's new (docs/api.md).", prog=prog)
    p.add_argument("--json", action="store_true")
    p.add_argument("--since", metavar="VERSION", help="only releases newer than VERSION, and Unreleased")
    p.set_defaults(run=changelog.command)
    p = add(root, commands, "capabilities", "And the verified installed source identity, for project launchers.",
            prog=prog)
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=runtime.capabilities)
    p = add(root, commands, "project-hook", "In the installed runtime ([hooks.project]).", prog=prog)
    p.add_argument("name")
    p.add_argument("arguments", nargs=argparse.REMAINDER)
    p.set_defaults(run=runtime.project_hook)
    p = add(root, commands, "help", prog=prog)
    p.add_argument("topic", nargs="?", metavar="COMMAND", help="command to show help for")
    p.set_defaults(run=_run_help)
    p = add(root, commands, "version", prog=prog)
    p.add_argument("--json", action="store_true", help="version and installed commit as version-1 JSON")
    p.set_defaults(run=_run_version)
    return root


def seconds(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        number = -1.0
    if not number >= 0:
        raise argparse.ArgumentTypeError(f"takes a number of seconds, not {value!r}")
    return number


def config_option(argv: list[str]) -> str | None:
    """--config PATH or --config=PATH before the command, read before the parser so --help names the project's
    command."""
    for index, arg in enumerate(argv):
        if arg == "--config" and index + 1 < len(argv):
            return argv[index + 1]
        if arg.startswith("--config="):
            return arg.split("=", 1)[1]
        if not arg.startswith("-"):
            return None
    return None


def resolve_cli_config(argv: list[str], cwd: str) -> tuple[config.Config | None, LaneError | None]:
    """Load explicit `--config` immediately; otherwise try `config.find(cwd)` and defer any error for commands that
    can run without a project config (`changelog`, `status`, `capabilities`, `settings`, `show --state-dir`)."""
    given = config_option(argv)
    if given is not None:
        return config.load(Path(given)), None
    try:
        return config.load(config.find(cwd)), None
    except LaneError as error:
        return None, error


def parse(argv: list[str], project: config.Config = config.DEFAULT) -> argparse.Namespace:
    """The arguments, or a usage error (exit 2) that names the word it refuses, before any missing argument."""
    root = parser(project)
    for child in root.children.values():
        for action, alternatives in child.required_unless:
            if any(arg == option or arg.startswith(option + "=") for arg in argv for option in alternatives):
                action.required = False
    args, extra = root.parse_known_args(argv)
    if extra:
        chosen = command_parser(root, args.command)
        if chosen.rejects_option(extra[0]):
            chosen.unknown_option(extra[0])
        if args.command == "land" and getattr(args, "partial", False) and not extra[0].startswith("-"):
            chosen.usage_error(
                f"land --partial is a flag (takes no value, got {extra[0]!r}); "
                f"use --remaining TEXT to note open work, or `scope <id> --mark-partial {extra[0]}` "
                "to mark a ticket partial"
            )
        chosen.usage_error(f"unrecognized arguments: {' '.join(extra)}")
    return args


def command_parser(root: Parser, name: str) -> Parser:
    return root.children.get(name, root)


def _rerun_unrecorded_smoke(store: state.Store, record: state.Record, slots: int | None) -> int:
    """Rerun the initial post-merge smoke for a landed lane whose smoke was killed or never recorded."""
    lane_id = str(record["id"])
    landed_info = postmerge.landed(record)
    raw_merge = landed_info.get("merge")
    merge_sha = raw_merge if isinstance(raw_merge, str) and raw_merge else ""
    if not merge_sha:
        raise LaneError(f"smoke --rerun refused: lane {lane_id} has no recorded merge commit")
    integration = postmerge.integration_of(record)
    onto = ""
    tip: str | None = None
    recorded_integration: str | None = None
    if integration is None:
        fallback = postmerge.fallback_integration_checkout(record, store.project, merge_sha)
        if fallback is None:
            raise LaneError(f"smoke --rerun refused: lane {lane_id}'s integration worktree is gone")
        integration, tip, onto = fallback
        recorded_integration = postmerge.recorded_integration_of(record)
    else:
        onto = current_branch(integration)
    raw_prev = landed_info.get("previous")
    previous = raw_prev if isinstance(raw_prev, str) and raw_prev else git(
        integration, "rev-parse", "--verify", "--quiet", f"{merge_sha}^1", check=False,
    )
    if not previous:
        raise LaneError(f"smoke --rerun refused: cannot resolve parent commit of merge {merge_sha[:10]}")
    landed_obj = land.Landed(
        record=record,
        merge=merge_sha,
        previous=previous,
        integration=integration,
        onto=onto,
        keep=lifecycle.kept(record),
        receipt=receipts.read(store, lane_id, record=record),
        tip=tip,
        recorded_integration=recorded_integration,
    )
    smoke_result = land.post_merge(store, landed_obj, slots)
    return land.after_land(store, landed_obj, smoke_result)


def _run_help(args: Any, loaded_cfg: config.Config | None = None) -> int:
    """`lanefather help [command]`."""
    root = parser(loaded_cfg or config.DEFAULT)
    topic = getattr(args, "topic", None)
    if not topic:
        print(root.format_help(), end="")
        return 0
    child = root.children.get(topic)
    if child is None:
        guidance = _COMMAND_GUIDANCE.get(topic)
        if guidance:
            root.usage_error(f"unknown command '{topic}' ({guidance})")
        hint = root.suggest_command(topic)
        root.usage_error(f"unknown command '{topic}'{format_did_you_mean(hint)}")
    print(child.format_help(), end="")
    return 0


def _run_version(args: Any) -> int:
    """`lanefather version [--json]`."""
    built = _built_commit()
    if getattr(args, "json", False):
        print(json.dumps({
            "v": 1,
            "tool": "lanefather",
            "version": __version__,
            "commit": built,
            "checkout": built is None,
        }))
        return 0
    print(version())
    return 0


def _run_park(args: Any, store: state.Store) -> int:
    """`lanefather park <id> --reason REASON`."""
    done.park_lane(args.id, args.reason, store)
    return 0


def _run_abandon(args: Any, store: state.Store) -> int:
    """`lanefather abandon <id> --reason REASON [--keep-branch REF] [--force-reason REASON]`."""
    done.abandon_lane(args.id, args.reason, store, keep_branch=args.keep_branch, force_reason=args.force_reason)
    return 0


def _run_smoke(args: Any, store: state.Store) -> int:
    """`lanefather smoke <id> [--rerun [--slots N] | --accept REASON] [--json]`."""
    as_json = getattr(args, "json", False) is True
    if args.rerun and args.accept is not None:
        raise LaneUsageError("pass either --rerun or --accept, not both")
    if args.slots is not None and not args.rerun:
        raise LaneUsageError("--slots goes with --rerun")
    if args.accept is not None:
        pm = postmerge.PostMergeRecord.accept_smoke(store, args.id, reason=args.accept)
        saved_reason = postmerge.post_merge(pm.record).get("reason")
        shown_reason = saved_reason if isinstance(saved_reason, str) else args.accept
        if as_json:
            print(json.dumps({"v": 1, "lane": args.id, "status": "accepted", "reason": shown_reason}))
        else:
            print(f"Lane {args.id}: post-merge smoke accepted ({shown_reason}); "
                  f"run {store.prog} done {args.id} to finish")
        return 0
    if args.rerun:
        record = store.load(args.id)
        if not lifecycle.awaiting_done(record):
            raise LaneError(f"smoke --rerun refused: lane {args.id} is {record.get('status')}, not landed")
        phase, live_status = postmerge.live_phase(record)
        if phase is postmerge.PostMergePhase.RUNNING:
            raise LaneError(f"smoke --rerun refused: lane {args.id}'s post-merge smoke is already running")
        if phase in postmerge.SMOKE_OK_PHASES:
            shown = "green" if phase is postmerge.PostMergePhase.CLEARED else (live_status or "green")
            raise LaneError(f"smoke --rerun refused: lane {args.id}'s post-merge smoke is already {shown}")
        with state.quiet_stdout() if as_json else contextlib.nullcontext():
            if postmerge.red_receipt(record, store) is not None:
                code = land.recheck(args, store)
            else:
                code = _rerun_unrecorded_smoke(store, record, args.slots)
        if as_json:
            latest = state.read_json(store.record_path(args.id)) or record
            pm_after = postmerge.PostMergeRecord.load(store, latest)
            print(json.dumps({
                "v": 1,
                "lane": args.id,
                "status": pm_after.raw_status or ("green" if code == 0 else "red"),
                "phase": pm_after.phase.value,
                "exit_code": code,
            }))
        return code
    record = store.load(args.id)
    pm = postmerge.PostMergeRecord.load(store, record)
    shown = pm.raw_status or "not run"
    post = postmerge.post_merge(record)
    if as_json:
        print(json.dumps({
            "v": 1,
            "lane": args.id,
            "status": shown,
            "phase": pm.phase.value,
            "cleared_by": pm.cleared_by,
        }))
        return 0
    extra = ""
    if pm.phase is postmerge.PostMergePhase.RUNNING and isinstance(post.get("pid"), int):
        extra = f" (pid {post['pid']})"
    elif pm.phase is postmerge.PostMergePhase.ACCEPTED and isinstance(post.get("reason"), str):
        extra = f" ({post['reason']})"
    elif pm.phase is postmerge.PostMergePhase.CLEARED and pm.cleared_by:
        extra = f" (cleared by {postmerge.words(pm.cleared_by)})"
    print(f"Lane {args.id}: post-merge {shown}{extra}")
    return 0


# The commands that act on one registered lane (fathers#236): from another repository's checkout they refuse, as
# they would act from the wrong checkout. show is read-only and names the lane's project, so it reads any lane.
LANE_COMMANDS = (
    "check", "wait", "land", "review", "done", "drop", "park", "unpark", "abandon", "recheck", "smoke", "keep",
    "scope",
)


def lane_ids(args: Any) -> list[str]:
    value = getattr(args, "id", None)
    return [] if value is None else [value] if isinstance(value, str) else list(value)


def refuse_foreign(store: state.Store, command: str, lane_id: str) -> None:
    """Refuse a lane of another repository than the one the command runs in, naming where it runs."""
    admission.refuse_foreign(store, command, lane_id)


def main(argv: list[str] | None = None) -> int:
    normalize_process_tmpdir()
    argv = list(sys.argv[1:] if argv is None else argv)
    loaded_cfg: config.Config | None = None
    chosen_command: str | None = None
    store: state.Store | None = None
    try:
        loaded_cfg, cfg_err = resolve_cli_config(argv, os.getcwd())
        args = parse(argv, loaded_cfg or config.DEFAULT)
        chosen_command = args.command
        if args.command in ("changelog", "status", "version"):
            return args.run(args)
        if args.command == "help":
            return _run_help(args, loaded_cfg)
        if args.command in ("capabilities", "settings"):
            return args.run(args, loaded_cfg)
        if args.command == "show":
            return show.show(args, loaded_cfg, cfg_err)
        if args.command == "stamp":
            if cfg_err is not None:
                raise cfg_err
            return stamp.command(args, loaded_cfg or config.DEFAULT)
        if cfg_err is not None:
            raise cfg_err
        assert loaded_cfg is not None
        if args.command == "project-hook":
            return runtime.project_hook(args, loaded_cfg)
        is_read_only = (
            args.command in registry.READ_ONLY
            or (args.command == "verify" and bool(getattr(args, "plan", False)))
            or (
                args.command == "hooks"
                and getattr(args, "action", None) == "sync"
                and bool(getattr(args, "check", False))
            )
        )
        if not is_read_only:
            registry.note(loaded_cfg)
        if args.command == "hooks":
            return hooks.command(args, loaded_cfg)
        store = state.Store(loaded_cfg)
        if args.command in LANE_COMMANDS and args.command != "drop":
            for lane_id in lane_ids(args):
                refuse_foreign(store, args.command, lane_id)
        return args.run(args, store)
    except LaneUsageError as error:
        target = command_parser(parser(loaded_cfg or config.DEFAULT), chosen_command or "")
        target.usage_error(str(error))
    except LaneError as error:
        prog = loaded_cfg.command if loaded_cfg is not None else config.DEFAULT.command
        print(f"{prog}: {error}", file=sys.stderr)
        return error.code
    except Exception as error:
        prog = loaded_cfg.command if loaded_cfg is not None else config.DEFAULT.command
        tb = traceback.format_exc()
        summary = f"{type(error).__name__}: {error}" if str(error) else type(error).__name__
        print(f"{prog}: internal error: {summary}", file=sys.stderr)
        with contextlib.suppress(Exception):
            cfg = loaded_cfg or config.DEFAULT
            journal.ledger(
                f"internal-error {chosen_command or '-'}: {summary}",
                kind="cli.internal_error",
                level="error",
                details={"command": chosen_command, "error_type": type(error).__name__,
                         "error": str(error), "traceback": tb},
                store=store,
                project=cfg,
            )
        return 1
