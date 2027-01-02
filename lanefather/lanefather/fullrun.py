"""The full run in the background: what `[checks] fast` leaves out of a promote, on the newest `dev` (fathers#335).

`promote` starts one detached process (`lanefather full run`) for each push that only the short gate opened. The
process waits for the lock of the machine, so at most one full run goes on, all repositories together, and then verifies
the newest `dev` until that has a result; a process that finds one has nothing to do. So no push is missed, whichever
process was killed: the next one starts from what the files say.

`<git common dir>/full-run.json` holds, under its own lock: the promotes without a result (also those on their way to
the push), the run that goes on with its first red, the newest result and who took it, and the last full green. Only
the process that holds `<git common dir>/full-run.lock` runs, so a killed run is told from a live one without its pid.
Its verifier holds both locks too: when the process alone is killed, no second run starts beside what it left behind.

Results: `green` (the first run; the tree has its full stamp), `unstable` (the checks that failed passed when run once
more on the same tree; no stamp) and `red` (they failed again, or one that `[checks] no_rerun` names failed).
"""
from __future__ import annotations

from collections.abc import Generator
import contextlib
import dataclasses
from dataclasses import dataclass, field
import fcntl
import getpass
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, TypeVar, cast

from . import builtin_verify, config, events, gate, hooks, journal, slots, state, verify
from .errors import LaneError, LaneUsageError
from .gate import commit_config, pid_alive
from .gitops import commits as counted
from .gitops import common_dir, git, git_ok, main_checkout, tracking

VERSION = 1
LIMIT = 5  # promotes without a full result
GREEN, UNSTABLE, RED = "green", "unstable", "red"
_SHOWN = 50  # commits kept with a red result
_POLL = 2.0  # seconds between two looks of a waiting promote
# What ties a process to the session or the lease it was started in, and a detached run has to leave behind.
_SESSION_ENV = ("SLOTFATHER_LEASE", "SLOTFATHER_SLOTS", "SLOTFATHER_COUNT", "SLOTFATHER_LEASE_CORES",
                builtin_verify.YIELD_ENV, "LANDING_TOKEN", "LANEFATHER_LANE", "SPAWNFATHER_LANE", "JUNKFATHER_LANE",
                "SPAWNFATHER_AGENT", "JUNKFATHER_AGENT", "GODFATHER_ACTOR", "CODEX_SESSION_ID", "CLAUDE_PID",
                "ANTIGRAVITY_AGENT", "ANTIGRAVITY_PID", "T3_ACP_MCP_ENDPOINT", "T3_PID", "T3CODE_PID",
                *(name for name, _ in events.AGENTS))


@dataclass
class Promote:
    sha: str
    pid: int


@dataclass
class Running:
    """A run that was started; `failed`, `log` and `again` are its first red and what the rerun takes, when known."""
    sha: str
    tree: str
    pid: int
    started: str
    failed: list[str] = field(default_factory=lambda: [])
    again: list[str] = field(default_factory=lambda: [])
    extra_args: list[str] = field(default_factory=lambda: [])
    log: str | None = None


@dataclass
class Result:
    status: str
    sha: str
    tree: str
    at: str
    failed_checks: list[str]
    last_green: str | None  # the newest commit below `sha` with a full stamp
    commits: list[str]  # those since, newest first
    log: str | None
    taken_by: str | None = None
    taken_at: str | None = None

    def __post_init__(self) -> None:
        if self.status not in (GREEN, UNSTABLE, RED):
            raise ValueError(f"Result.status {self.status!r}")


@dataclass
class Green:
    sha: str
    at: str


@dataclass
class Book:
    promotes: list[Promote] = field(default_factory=lambda: [])
    running: Running | None = None
    result: Result | None = None
    last_green: Green | None = None
    stopped: str | None = None  # why the newest run ended without a result


_Row = TypeVar("_Row", Promote, Running, Result, Green)


def _is(kind: str, value: object) -> bool:
    """Whether a JSON value has the type a column of these rows declares."""
    if kind == "list[str]":
        return isinstance(value, list) and all(isinstance(item, str) for item in cast(list[object], value))
    if kind == "int":
        return type(value) is int
    return isinstance(value, str) or (kind == "str | None" and value is None)


def _row(kind: type[_Row], raw: object) -> _Row:
    if not isinstance(raw, dict):
        raise ValueError(f"{kind.__name__} is no object")
    data = cast(dict[str, Any], raw)
    for column in dataclasses.fields(kind):
        if column.name not in data or not _is(str(column.type), data[column.name]):
            raise ValueError(f"{kind.__name__}.{column.name}")
    return kind(**{column.name: data[column.name] for column in dataclasses.fields(kind)})


def book_path(common: str) -> Path:
    return Path(common) / "full-run.json"


def read(common: str) -> Book:
    """The repository's book. One that cannot be read refuses: an empty one would forget a red."""
    path = book_path(common)
    try:
        raw: Any = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("no object")
        data = cast(dict[str, Any], raw)
        if data.get("v") != VERSION:
            raise ValueError(f"version {data.get('v')!r}")
        promotes, stopped = data.get("promotes"), data.get("stopped")
        if not isinstance(promotes, list) or not _is("str | None", stopped):
            raise ValueError("promotes or stopped")
        running, result, green = (data.get(key) for key in ("running", "result", "last_green"))
        return Book([_row(Promote, one) for one in cast(list[object], promotes)],
                    None if running is None else _row(Running, running),
                    None if result is None else _row(Result, result),
                    None if green is None else _row(Green, green), stopped)
    except FileNotFoundError:
        return Book()
    except (OSError, ValueError) as error:
        raise LaneError(f"cannot read the state of the full run in {path}: {error}") from None


@contextlib.contextmanager
def _locked(path: Path) -> Generator[int]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield handle.fileno()


@contextlib.contextmanager
def change(common: str) -> Generator[Book]:
    """The book, written back when the block ends without an error."""
    path = book_path(common)
    with _locked(path.with_name("full-run.json.lock")):
        book = read(common)
        before = dataclasses.asdict(book)
        yield book
        if dataclasses.asdict(book) != before:
            state.write_json(path, {"v": VERSION, **dataclasses.asdict(book)})


def _run_lock(common: str) -> Path:
    return Path(common) / "full-run.lock"


def _runs(common: str) -> bool:
    """Whether a live process runs here. A shared lock, so that two readers do not see each other."""
    try:
        with open(_run_lock(common)) as handle:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


def report(common: str) -> dict[str, Any] | None:
    """What `lanefather status` shows of a repository: None when nothing was ever run or promoted here."""
    if not book_path(common).exists():
        return None
    book = read(common)
    shown: dict[str, Any] = {
        "last_green": dataclasses.asdict(book.last_green) if book.last_green else None, "running": None, "result": None,
        "promotes": len({one.sha for one in book.promotes}), "limit": LIMIT, "stopped": book.stopped,
    }
    if book.running and _runs(common):
        shown["running"] = {"sha": book.running.sha, "pid": book.running.pid, "started": book.running.started,
                            "phase": "rerun" if book.running.failed else "full",
                            "failed_checks": book.running.failed}
    if book.result:
        result = dataclasses.asdict(book.result)
        by, at = result.pop("taken_by"), result.pop("taken_at")
        shown["result"] = {**result, "taken": {"by": by, "at": at} if by else None}
    return shown


def report_lines(shown: dict[str, Any]) -> list[str]:
    green, running, result = shown["last_green"], shown["running"], shown["result"]
    lines = [f"last full green: {green['sha'][:10]} at {green['at']}" if green else "last full green: none"]
    if running:
        failed = f", after {', '.join(running['failed_checks'])} failed" if running["failed_checks"] else ""
        lines.append(f"running: the {running['phase']} run of {running['sha'][:10]} since {running['started']}{failed}")
    if result and result["status"] != GREEN:
        taken = result["taken"]
        who = "" if result["status"] != RED else f"; taken by {taken['by']}" if taken else "; nobody has taken it"
        lines.append(f"{result['status']}: {result['sha'][:10]}, {_names(result['failed_checks'])}{who}")
    if shown["promotes"]:
        lines.append(f"promotes without a full result: {shown['promotes']} of {shown['limit']}")
    if shown["stopped"]:
        lines.append(f"the newest run ended without a result: {shown['stopped']}")
    return lines


def _names(checks: list[str]) -> str:
    return ", ".join(checks) or "no check named (see the log)"


# ---- promote -------------------------------------------------------------------------------------------------------

def start(common: str, remote: str, branch: str, project: config.Config) -> subprocess.Popen[bytes]:
    """`lanefather full run` in a session of its own, from the main checkout: the worktree of the promote, its agent's
    session and its lease may all be gone before the run is."""
    env = {key: value for key, value in hooks.clean_git_env().items()
           if key not in _SESSION_ENV and not key.startswith(f"{project.slot_env}_")}
    with open(Path(common) / "full-run.log", "a", encoding="utf-8") as log:
        return subprocess.Popen(
            [sys.executable, "-P", "-m", "lanefather", "full", "run", "--remote", remote, "--branch", branch],
            cwd=main_checkout(common), env=builtin_verify.python_module_env(env), stdin=subprocess.DEVNULL,
            stdout=log, stderr=log, start_new_session=True,
        )


def let_go(runner: subprocess.Popen[bytes]) -> int:
    """Leave a runner to itself, and say its pid. It outlives this process on purpose: `Popen` reports that as a
    `ResourceWarning`, unless it takes the process for ended."""
    if runner.returncode is None:
        runner.returncode = 0
    return runner.pid


def _stop_on_red(book: Book, branch: str, prog: str) -> None:
    found = book.result
    if found is None or found.status != RED or found.taken_by is not None:
        return
    since = (f"{counted(len(found.commits))}{' or more' if len(found.commits) == _SHOWN else ''} since the last full "
             f"green {found.last_green[:10]}" if found.last_green else "no earlier commit has a full green")
    raise LaneError(
        f"promote refused: {branch} is red. The full run of {found.sha[:10]} failed: {_names(found.failed_checks)}; "
        f"{since}. Log: {found.log}\n  Take it with `{prog} full take`, then promote the fix"
    )


def admit(common: str, remote: str, branch: str, sha: str, *, reserve: bool,
          project: config.Config = config.DEFAULT) -> None:
    """Let a promote of `sha` pass: refuse on a red nobody took, and wait while `LIMIT` others have no full result.
    With `reserve` it counts from here on, before its push, so that two promotes cannot both take the last place."""
    runner: subprocess.Popen[bytes] | None = None
    try:
        while True:
            ended = runner.poll() if runner else None  # before the book: a runner writes, then ends
            with change(common) as book:
                _stop_on_red(book, branch, project.command)
                if len({one.sha for one in book.promotes} - {sha}) < LIMIT:
                    if reserve:
                        book.promotes.append(Promote(sha, os.getpid()))
                    return
                stopped = book.stopped
            if ended:
                raise LaneError(
                    f"promote refused: {LIMIT} promotes have no full result, and the full run ended without one: "
                    f"{stopped or 'it was killed'} (log {Path(common) / 'full-run.log'}). Promote again to start "
                    "another"
                )
            if runner is None:
                print(f"lane: {LIMIT} promotes have no full result yet; waiting for the full run of {branch} "
                      f"(`{project.command} status`)", flush=True)
            elif ended == 0:  # the newest commit has its result: the others are still on their way to the push
                time.sleep(_POLL)
            if runner is None or ended == 0:
                runner = start(common, remote, branch, project)
            with contextlib.suppress(subprocess.TimeoutExpired):
                runner.wait(timeout=_POLL)
    finally:
        if runner:
            let_go(runner)


def withdraw(cwd: str, common: str, remote: str, branch: str, sha: str) -> None:
    """Forget this process's reservation after a failed push, unless another promote has brought `sha` to the branch."""
    _, tip = tracking(cwd, remote, branch)
    if tip and git_ok(cwd, "merge-base", "--is-ancestor", sha, tip):
        return
    with change(common) as book:
        book.promotes = [one for one in book.promotes if (one.sha, one.pid) != (sha, os.getpid())]


def take(common: str, by: str) -> Result:
    """Claim the red result: promotes go on, and everybody sees who works on it."""
    with change(common) as book:
        found = book.result
        if found is None or found.status != RED:
            raise LaneError("full take refused: the newest full result is not red")
        if found.taken_by not in (None, by):
            raise LaneError(f"full take refused: {found.taken_by} took it at {found.taken_at}")
        if found.taken_by is None:
            found.taken_by, found.taken_at = by, journal.now()
    return found


def command(args: Any, store: state.Store) -> int:
    """CLI handler for `lanefather full`."""
    cwd = os.getcwd()
    common = common_dir(cwd)
    if args.action == "run":
        if args.by is not None or args.json:
            raise LaneUsageError("--by and --json go with 'full take'")
        return run(cwd, common, args.remote or "origin", args.branch or store.project.promoted[0], store.project)
    if args.remote is not None or args.branch is not None:
        raise LaneUsageError("--remote and --branch go with 'full run'")
    if args.by is not None and not (args.by.strip() and args.by.isprintable()):
        raise LaneUsageError("--by takes a name")
    actor = events.actor()
    session = f"{actor['name']} {actor['session']}" if actor["type"] == "agent" else None
    found = take(common, args.by or session or getpass.getuser())
    journal.ledger(
        f"full-run {found.sha} taken by {found.taken_by}", kind="full.taken",
        subject={"type": "commit", "id": found.sha},
        details={"by": found.taken_by, "failed_checks": found.failed_checks}, store=store,
    )
    if args.json:
        print(json.dumps({"v": VERSION, "sha": found.sha, "failed_checks": found.failed_checks,
                          "taken": {"by": found.taken_by, "at": found.taken_at}}, sort_keys=True))
    else:
        print(f"lane: {found.taken_by} took the red full run of {found.sha[:10]} ({_names(found.failed_checks)}); "
              "promotes go on")
    return 0


# ---- the run -------------------------------------------------------------------------------------------------------

def run(cwd: str, common: str, remote: str, branch: str, project: config.Config) -> int:
    """Verify the newest `branch` until it has a result. Another repository may come between two runs."""
    while True:
        with _locked(events.machine_dir() / "full-run.lock") as machine, _locked(_run_lock(common)) as here:
            try:
                if not _run_newest(cwd, common, remote, branch, project, (machine, here)):
                    return 0
            except LaneError as error:
                with change(common) as book:
                    book.stopped = str(error)
                    if book.running and not book.running.failed:
                        book.running = None
                raise


def _run_newest(
    cwd: str, common: str, remote: str, branch: str, project: config.Config, locks: tuple[int, int],
) -> bool:
    """One run of the newest commit, or False when that has a result."""
    gone = [one for one in read(common).promotes if not pid_alive(one.pid)]  # before the fetch, which shows their push
    try:
        git(cwd, "fetch", "--prune", remote)
    except LaneError as error:  # a machine that just woke up has no network; each promote left its push here
        print(f"lane: warning: {error}; going on with {remote}/{branch} as last fetched", file=sys.stderr)
        gone = []  # nothing tells whether their push arrived
    sha = tracking(cwd, remote, branch)[1]
    if sha is None:
        raise LaneError(f"full run refused: there is no {remote}/{branch}")
    tree = git(cwd, "rev-parse", sha + "^{tree}")
    project = commit_config(cwd, sha, project)
    store = state.Store(project)
    with change(common) as book:
        book.promotes = [one for one in book.promotes
                         if one not in gone or git_ok(cwd, "merge-base", "--is-ancestor", one.sha, sha)]
        known = book.result.status if book.result and book.result.tree == tree else None
    if gate.find_stamp(cwd, common, sha, project, full=True).verified:
        # Also the run that stamped the tree and was killed before it said so, and the full gate of a ship.
        _settle(store, cwd, common, GREEN, sha, tree, [], None)
        return False
    if known in (UNSTABLE, RED):
        _cover(cwd, common, sha)
        return False
    with change(common) as book:
        before = book.running
        mine = Running(sha, tree, os.getpid(), journal.now())
        if before and before.tree == tree:
            mine = dataclasses.replace(mine, failed=before.failed, again=before.again, extra_args=before.extra_args,
                                       log=before.log)
        book.running, book.stopped = mine, None
    if not mine.failed:
        green, outcome = gate.background_gate(store, cwd, common, sha, pass_fds=locks)
        if green or outcome is None:
            _settle(store, cwd, common, GREEN, sha, tree, [], None)
            return True
        _refuse_cut_short(outcome, sha)
        mine.log = str(outcome.log)
        if not outcome.failed_checks or _never_again(outcome, project):
            _settle(store, cwd, common, RED, sha, tree, outcome.failed_checks, mine.log)
            return True
        advertised = (outcome.report or {}).get("capabilities")
        mine.failed, mine.again = outcome.failed_checks, [*outcome.failed_checks, *outcome.blocked_checks]
        mine.extra_args = ["--no-reuse"] if isinstance(advertised, list) and "no-reuse" in advertised else []
        with change(common) as book:
            book.running = mine
    green, outcome = gate.background_gate(store, cwd, common, sha, mine.again, mine.extra_args, pass_fds=locks)
    if green or outcome is None:
        _settle(store, cwd, common, UNSTABLE, sha, tree, mine.failed, mine.log)
        return True
    _refuse_cut_short(outcome, sha)
    _settle(store, cwd, common, RED, sha, tree, outcome.failed_checks or mine.failed, str(outcome.log))
    return True


def _refuse_cut_short(outcome: verify.Outcome, sha: str) -> None:
    """A verifier that a signal or its queue stopped says nothing about the tree."""
    if outcome.exit < 0 or outcome.exit >= 128 or outcome.exit == slots.TIMED_OUT:
        raise LaneError(f"the verifier of {sha[:10]} was stopped (exit {outcome.exit}); log {outcome.log}")


def _never_again(outcome: verify.Outcome, project: config.Config) -> bool:
    """Whether a check failed that `[checks] no_rerun` names by id or suite: with new random seeds, a law that passes
    the second time was still broken the first."""
    rows = verify.parse_report_checks(outcome.report)[0]
    return any({row.get("id"), row.get("suite")} & set(project.check_no_rerun)
               for row in rows if row.get("id") in outcome.failed_checks)


def record_green(store: state.Store, cwd: str, common: str, sha: str) -> None:
    """The full gate of a promote is the full run of the commit it brought to `dev`."""
    _settle(store, cwd, common, GREEN, sha, git(cwd, "rev-parse", sha + "^{tree}"), [], None)


def last_green(cwd: str, common: str, sha: str, project: config.Config) -> str | None:
    known = read(common).last_green
    return gate.last_full_green(cwd, common, sha, project, known.sha if known else None)


def _cover(cwd: str, common: str, sha: str) -> None:
    """The result of `sha` is that of every promote it contains."""
    with change(common) as book:
        _drop_covered(book, cwd, sha)


def _drop_covered(book: Book, cwd: str, sha: str) -> None:
    book.promotes = [one for one in book.promotes if not git_ok(cwd, "merge-base", "--is-ancestor", one.sha, sha)]


def _settle(store: state.Store, cwd: str, common: str, status: str, sha: str, tree: str, failed: list[str],
            log: str | None) -> None:
    now = journal.now()
    with change(common) as book:
        # Under the lock: a ship stamps the tree before it writes its green here, so one of the two sees the other.
        if status != GREEN and gate.find_stamp(cwd, common, sha, store.project, full=True).verified:
            status, failed, log = GREEN, [], None  # the same commit was green in a full gate, and that is final
        found = Result(status, sha, tree, now, failed, None, [], log)
        if status == RED:
            found.last_green = last_green(cwd, common, sha, store.project)
            if found.last_green:
                since = f"{found.last_green}..{sha}"
                found.commits = git(cwd, "log", f"-n{_SHOWN}", "--format=%H", since).splitlines()
        before = book.result
        if before and before.sha != sha and git_ok(cwd, "merge-base", "--is-ancestor", sha, before.sha):
            return  # a ship brought a newer commit to `dev` during this run
        if before and before.status == status == GREEN and before.sha == sha:
            found = before  # said already: a runner that came too late adds nothing
        elif before and before.status == status == RED and failed and set(failed) <= set(before.failed_checks):
            found.taken_by, found.taken_at = before.taken_by, before.taken_at  # the same red, further on
        book.result, book.running, book.stopped = found, None, None
        if status == GREEN and found is not before:
            book.last_green = Green(sha, now)
        _drop_covered(book, cwd, sha)
    if found is before:
        return
    journal.ledger(
        f"full-run {sha} {status}{' ' + ','.join(failed) if failed else ''}",
        kind="full.finished",
        level={GREEN: "info", UNSTABLE: "warn", RED: "error"}[status],
        subject={"type": "commit", "id": sha},
        details={"status": status, "failed_checks": failed, "last_green": found.last_green,
                 "commits": len(found.commits), "log": log},
        store=store,
    )
    print(f"lane: full run of {sha[:10]}: {status}{' (' + ', '.join(failed) + ')' if failed else ''}", flush=True)
