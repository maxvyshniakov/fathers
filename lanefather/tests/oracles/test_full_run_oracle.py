"""The law of the full run in the background over any history of promotes, pushes, runs, claims and kills (fathers#335).

Each commit has a health of its own, decided when it is made: which checks are broken, which fail once and then pass,
and whether the law suite, which `[checks] no_rerun` names, is broken. The reference knows only that, the order of the
pushes, and docs/reference.md, "The full run in the background":

- a run verifies the newest `dev` in full, and every run holds the lock of the whole machine;
- green at the first run stamps the tree; red reruns what failed and what it blocked, once, and never a law suite;
  green then is `unstable` and red is `red`, and neither is ever stamped;
- a first red that was written down is never forgotten: a run killed after it goes on with the rerun;
- once the runners are done and none was killed, the newest `dev` has a result;
- `red` stops each promote until somebody takes it; a claim also covers a later red of the same checks;
- a result never gives way to one of an older commit, such as a run that a ship of a newer one has passed;
- at most 5 promotes are on `dev` or on their way without a result, whoever died in between.

A kill is a SIGKILL: what the process does while it unwinds reaches no file. A machine that sleeps changes nothing but
the clock and the network, so a fetch may fail. Git is a stand-in over one line of commits."""
from __future__ import annotations

from collections import Counter
import contextlib
from dataclasses import dataclass, field
import fcntl
import hashlib
import io
from pathlib import Path
import sys
import tempfile
from typing import Any, ClassVar
import unittest
from unittest import mock

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, precondition, rule, run_state_machine_as_test

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import support  # the package's folder on sys.path, and the machine's own files out of reach

from lanefather import config, fullrun, stamp, state, verify
from lanefather.errors import LaneError

settings.load_profile("ci")

LIMIT = 5  # the ticket's number, not the module's
CHECKS = ("lint", "unit")
LAW = "laws"
AFTER = "e2e"  # needs `unit`: blocked while that is red
PROJECT = config.parse({"checks": {"fast": ["lint"], "no_rerun": [LAW], "steps": [
    {"name": "lint", "command": ["true"]}, {"name": "unit", "command": ["true"]},
    {"name": AFTER, "command": ["true"], "needs": ["unit"]}, {"name": LAW, "command": ["true"]}]}})
NO_HEALTH: dict[str, str] = {}
HEALTH = st.one_of(st.just(NO_HEALTH), st.just(NO_HEALTH), st.dictionaries(st.sampled_from((*CHECKS, LAW)), st.sampled_from(("broken", "flaky")),
                                                min_size=1, max_size=2))
# What happens during the first verification of a runner, the second, and so on.
DURING = st.lists(st.sampled_from(("quiet", "promote", "promote", "push", "take", "kill", "stopped", "ship",
                                   "ship a newer one")), max_size=3)
KILL_AT = st.one_of(st.none(), st.none(), st.tuples(st.integers(1, 4), st.booleans()))


class Killed(BaseException):
    """SIGKILL of the process that runs now."""


class WouldWait(BaseException):
    """A promote has to wait for the run it is nested in."""


@dataclass
class Commit:
    sha: str
    tree: str
    health: dict[str, str]
    first_red: bool = False  # a full run of it was red, and the runner lived to write it down
    rerun: bool = False  # its rerun ended, and the runner lived to write that down


@dataclass
class Flight:
    sha: str
    pid: int


@dataclass
class World:
    """One line of commits, and the answers of the Git calls made about it."""
    commits: list[Commit] = field(default_factory=lambda: [])
    dev: int = 0  # the remote's dev, as an index
    seen: int = 0  # refs/remotes/origin/dev
    offline: bool = False

    def add(self, health: dict[str, str]) -> Commit:
        made = [hashlib.sha1(f"{kind} {len(self.commits)}".encode()).hexdigest() for kind in ("commit", "tree")]
        self.commits.append(Commit(made[0], made[1], health))
        return self.commits[-1]

    def at(self, sha: str) -> int:
        return next(i for i, commit in enumerate(self.commits) if sha in (commit.sha, commit.tree))

    def git(self, _cwd: Any, *args: str, check: bool = True, env: Any = None) -> str:
        del env
        if args[0] == "rev-parse" and args[-1].endswith("^{tree}"):
            return self.commits[self.at(args[-1].removesuffix("^{tree}"))].tree
        if args[0] == "fetch":
            if self.offline:
                raise LaneError("could not resolve host")
            self.seen = self.dev
            return ""
        if args[0] == "log":
            green, sha = args[-1].split("..")
            return "\n".join(c.sha for c in reversed(self.commits[self.at(green) + 1:self.at(sha) + 1]))
        raise AssertionError(f"the runner asked Git something new: {args} {check}")

    def git_ok(self, _cwd: Any, *args: str) -> bool:
        assert args[:2] == ("merge-base", "--is-ancestor"), args
        return self.at(args[2]) <= self.at(args[3])

    def tracking(self, _cwd: str, _remote: str, _branch: str) -> tuple[str | None, str | None]:
        return None, self.commits[self.seen].sha


class Child:
    """The detached runner a waiting promote started. It runs when the promote lets time pass."""

    def __init__(self, machine: FullRun) -> None:
        self.machine, self.code = machine, None

    def poll(self) -> int | None:
        return self.code

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        if self.machine.verifying:
            raise WouldWait
        self.machine.runners -= 1
        self.code = self.machine.serve([], None, None)
        return self.code


class FullRun(RuleBasedStateMachine):
    reached: ClassVar[Counter[str]] = Counter()

    def __init__(self) -> None:
        super().__init__()
        self.folder = tempfile.TemporaryDirectory(dir=support.MACHINE)
        self.tmp = Path(self.folder.name)
        self.world = World()
        self.world.add({})
        self.flights: list[Flight] = []
        self.counted: list[str] = []  # promotes on dev, in any order
        self.newest = -1  # the newest commit that ever had the result
        self.runners = 0  # started, and not yet run
        self.crashed = False  # a runner died, or none was started, since the newest dev had a runner of its own
        self.verifying: Commit | None = None
        self.events: list[str] = []
        self.kill: list[Any] | None = None  # [writes left, whether the last one still reaches the file]
        self.dead = False
        self.pid = 100
        self.alive: set[int] = set()
        self.claim: str | None = None
        self.unwritten: tuple[Commit, str] | None = None  # what a run found, lost if the process dies now
        self.write = state.atomic_write
        self.patches: list[Any] = [
            *(mock.patch.object(fullrun, name, getattr(self.world, name)) for name in ("git", "git_ok", "tracking")),
            mock.patch.object(stamp, "git", self.world.git),
            mock.patch.object(stamp, "_diff_paths", return_value=["app.py"]),
            mock.patch.object(fullrun, "commit_config", return_value=PROJECT),
            mock.patch.object(fullrun, "last_green", self.last_green),
            mock.patch.object(fullrun, "pid_alive", self.alive.__contains__),
            mock.patch.object(fullrun.os, "getpid", lambda: self.pid),
            mock.patch.object(fullrun, "start", self.start),
            mock.patch.object(fullrun.gate, "background_gate", self.verifier),
            mock.patch.object(fullrun.journal, "ledger", return_value=None),
            mock.patch.object(fullrun.events, "machine_dir", return_value=self.tmp / "machine"),
            mock.patch.object(state, "atomic_write", self.atomic_write),
        ]
        for patch in self.patches:
            patch.start()

    def teardown(self) -> None:
        for patch in self.patches:
            patch.stop()
        self.folder.cleanup()

    # ---- the world the runner acts on ------------------------------------------------------------------------------

    def atomic_write(self, path: Path, text: str, mode: int | None = None) -> None:
        if self.dead:
            return
        if self.kill is not None and self.verifying is None:
            self.kill[0] -= 1
            if self.kill[0] == 0:
                if self.kill[1]:
                    self.write(path, text, mode)
                    self.written()
                self.dead = True
                self.reached["killed at a write"] += 1
                raise Killed
        self.write(path, text, mode)
        if self.verifying is None:
            self.written()

    def written(self) -> None:
        settled = self.settled()
        assert settled >= self.newest, "an older result replaced a newer one"
        self.newest = settled
        if self.unwritten is not None:
            setattr(*self.unwritten, True)
            self.unwritten = None

    def start(self, *_args: Any, **_named: Any) -> Child:
        self.runners += 1
        return Child(self)

    def last_green(self, *_args: Any) -> str | None:
        stamped = self.stamped()
        return next((c.sha for c in reversed(self.world.commits[:self.world.seen + 1]) if c.tree in stamped), None)

    def stamped(self) -> set[str]:
        return stamp.stamped_trees(self.tmp)

    def verifier(self, _store: Any, _cwd: str, _common: str, sha: str, again: Any = (),
                 _extra: Any = (), *, pass_fds: tuple[int, ...]) -> Any:
        """Verify as the commit's health says, while `self.events` happen around it."""
        assert len(pass_fds) == 2, "a verifier that leaves the locks to a process that may be killed"
        commit = self.world.commits[self.world.at(sha)]
        with open(self.tmp / "machine" / "full-run.lock", "a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                raise AssertionError("a run without the lock of the machine")
        broken = {name for name, how in commit.health.items() if not again or how == "broken"}
        blocked = {AFTER} if "unit" in broken else set[str]()
        if again:
            first = set(commit.health)
            assert commit.first_red, "a rerun without a red first run"
            assert LAW not in first and LAW not in again, "a law suite was rerun"
            assert set(again) == first | ({AFTER} if "unit" in first else set()), f"rerun of {again}"
            assert not commit.rerun, "a second rerun"
        else:
            assert commit is self.world.commits[self.world.seen], "a run of an old dev"
            assert not commit.first_red, "a red tree was verified again from the start"
            assert commit.tree not in self.stamped(), "a stamped tree was verified again"
        assert self.shown()["running"]["sha"] == commit.sha
        self.verifying = commit
        try:
            events, self.events = self.events[:1], self.events[1:]
            for event in events:
                if event == "kill":
                    self.dead = True
                    self.reached["killed in a rerun" if again else "killed in a full run"] += 1
                    raise Killed
                if event == "stopped":
                    self.reached["the verifier was stopped"] += 1
                    return False, self.outcome(143, set(), set())
                if event == "promote":
                    self.promote_one({}, "a promote during a run")
                elif event == "push":
                    self.push_from_elsewhere({})
                elif event == "take":
                    self.take_it("bob")
                elif event == "ship a newer one":
                    self.ship()
                elif event == "ship" and not commit.health:
                    stamp.add(self.tmp, commit.tree, commit.sha)
        finally:
            self.verifying = None
        if again:
            self.unwritten = (commit, "rerun")
        elif broken:
            self.unwritten = (commit, "first_red")
        if not broken and not again and commit.tree not in self.stamped():
            stamp.add(self.tmp, commit.tree, commit.sha)
        return not broken, self.outcome(1 if broken else 0, broken, blocked)

    def outcome(self, code: int, failed: set[str], blocked: set[str]) -> verify.Outcome:
        rows = [{"id": name, "suite": name, "status": "failed" if name in failed else "blocked" if name in blocked
                 else "passed"} for name in (*CHECKS, AFTER, LAW)]
        return verify.Outcome(code, 1.0, self.tmp / "log", {"stamped": not code}, {"checks": rows}, sorted(failed),
                              sorted(blocked), "")

    # ---- the reference ---------------------------------------------------------------------------------------------

    def shown(self) -> dict[str, Any]:
        return fullrun.report(str(self.tmp)) or {"result": None, "promotes": 0, "running": None, "last_green": None}

    def settled(self) -> int:
        """The newest commit of dev with a result, as an index."""
        result = self.shown()["result"]
        return self.world.at(result["sha"]) if result else -1

    def without_result(self) -> set[str]:
        """The promotes on dev or on their way that no result covers; somebody's push may have brought one along."""
        settled = self.settled()
        return {sha for sha in (*self.counted, *(one.sha for one in self.flights)) if self.world.at(sha) > settled}

    @staticmethod
    def expected(commit: Commit) -> tuple[str, set[str]]:
        if not commit.health:
            return "green", set()
        if LAW in commit.health:
            return "red", set(commit.health)
        again = {name for name, how in commit.health.items() if how == "broken"}
        return ("red", again) if again else ("unstable", set(commit.health))

    def check_result(self) -> None:
        """What is shown is what the health of the commit says, and only green is stamped."""
        result = self.shown()["result"]
        for commit in self.world.commits:
            assert not commit.health or commit.tree not in self.stamped(), "a red or unstable tree is stamped"
        if result is None:
            return
        commit = self.world.commits[self.world.at(result["sha"])]
        status, failed = self.expected(commit)
        assert (result["status"], set(result["failed_checks"])) == (status, failed)
        if status == "red":
            green = result["last_green"]
            since = self.world.at(green) + 1 if green else None
            assert len(result["commits"]) == (self.world.at(commit.sha) + 1 - since if since is not None else 0)
        elif status == "green":
            assert commit.tree in self.stamped()
            assert self.shown()["last_green"]["sha"] == commit.sha

    # ---- promotes --------------------------------------------------------------------------------------------------

    def reserve(self, health: dict[str, str]) -> Flight | None:
        """A promote up to its push: admitted exactly when the reference says so."""
        commit = self.world.add(health)
        self.pid += 1
        mine = self.pid
        self.end_claim()
        result = self.shown()["result"]
        red = result is not None and result["status"] == "red" and self.claim is None
        full = len(self.without_result()) >= LIMIT
        self.alive.add(mine)
        said = io.StringIO()
        try:
            with contextlib.redirect_stdout(said):
                fullrun.admit(str(self.tmp), "origin", "dev", commit.sha, reserve=True)
        except WouldWait:
            assert full and not red, "a promote waited for nothing"
            self.reached["a promote waits for the running run"] += 1
        except LaneError as error:
            result = self.shown()["result"]
            stopped = bool(result) and result["status"] == "red" and self.claim is None
            assert stopped or full, f"a promote was refused for nothing: {error}"
            if stopped:
                assert all(name in str(error) for name in result["failed_checks"]), error
                self.reached["a promote stopped on red"] += 1
        else:
            assert not red, "a promote passed an unclaimed red"
            assert len(self.without_result()) < LIMIT, "a sixth promote without a result"
            self.reached["a promote waited and went on"] += full
            self.flights.append(Flight(commit.sha, mine))
            return self.flights[-1]
        self.alive.discard(mine)
        return None

    def land(self, flight: Flight) -> None:
        """The push of an admitted promote, which fails when dev has passed it."""
        self.flights.remove(flight)
        self.pid = flight.pid
        where = self.world.at(flight.sha)
        if where > self.world.dev:
            self.world.dev = self.world.seen = where
            self.counted.append(flight.sha)
            self.start()
            self.crashed = False
        else:
            if where <= self.world.seen:
                self.counted.append(flight.sha)  # a later promote brought it to dev
            fullrun.withdraw(str(self.tmp), str(self.tmp), "origin", "dev", flight.sha)
        self.alive.discard(flight.pid)

    def promote_one(self, health: dict[str, str], effect: str) -> None:
        pid = self.pid
        flight = self.reserve(health)
        if flight is not None:
            self.land(flight)
            self.reached[effect] += 1
        self.pid = pid

    @rule(health=HEALTH)
    def promote(self, health: dict[str, str]) -> None:
        self.promote_one(health, "a promote")

    @rule(health=HEALTH)
    def promote_six_times(self, health: dict[str, str]) -> None:
        """Faster than any run ends: only the limit holds the last one."""
        for _ in range(LIMIT + 1):
            self.promote_one(health, "a promote")

    @rule(health=HEALTH)
    def begin_a_promote(self, health: dict[str, str]) -> None:
        self.reserve(health)

    @rule(during=st.lists(st.sampled_from(("quiet", "promote", "kill")), min_size=1, max_size=3))
    def six_promotes_while_a_run_goes_on(self, during: list[str]) -> None:
        self.push_from_elsewhere({})
        self.serve([], None, False)
        for _ in range(LIMIT):
            self.promote_one({}, "a promote")
        self.runners = max(0, self.runners - 1)
        self.serve(during, None, False)

    @precondition(lambda self: bool(self.flights))
    @rule(which=st.integers(0, 9))
    def finish_a_promote(self, which: int) -> None:
        self.land(self.flights[which % len(self.flights)])

    @precondition(lambda self: bool(self.flights))
    @rule(which=st.integers(0, 9), pushed=st.booleans())
    def kill_a_promote(self, which: int, pushed: bool) -> None:
        """Killed before its push, or after it and before it started a runner."""
        flight = self.flights.pop(which % len(self.flights))
        self.alive.discard(flight.pid)
        if pushed and self.world.at(flight.sha) > self.world.dev:
            self.world.dev = self.world.at(flight.sha)
            self.crashed = True
        if self.world.at(flight.sha) <= self.world.dev:
            self.counted.append(flight.sha)
        else:
            self.reached["a promote died before its push"] += 1
            # Counted until a runner has looked: the next rule that compares is after one.
            self.sweep()

    def sweep(self) -> None:
        self.start()
        self.runners -= 1
        self.serve([], None, None)

    @rule(health=HEALTH)
    def push_from_elsewhere(self, health: dict[str, str]) -> None:
        """Dev moves without a promote, and nothing starts a run for it."""
        self.world.add(health)
        self.world.dev = len(self.world.commits) - 1
        self.crashed = True

    @rule()
    def ship(self) -> None:
        """The full gate of a ship: its stamp is the result of the commit it brings to dev, at once."""
        commit = self.world.add({})
        stamp.add(self.tmp, commit.tree, commit.sha)
        self.world.dev = self.world.seen = len(self.world.commits) - 1
        with contextlib.redirect_stdout(io.StringIO()):
            fullrun.record_green(state.Store(PROJECT, self.tmp / "state"), str(self.tmp), str(self.tmp), commit.sha)
        self.claim = None
        assert self.shown()["result"]["sha"] == commit.sha
        self.reached["a ship during a run"] += self.verifying is not None

    # ---- runs ------------------------------------------------------------------------------------------------------

    def serve(self, events: list[str], kill: tuple[int, bool] | None, offline: bool | None) -> int:
        self.events, self.kill, self.dead = list(events), list(kill) if kill else None, False
        self.world.offline = bool(offline)
        caller, self.pid = self.pid, 99
        before = self.shown()["result"]
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                code = fullrun.run(str(self.tmp), str(self.tmp), "origin", "dev", PROJECT)
        except Killed:
            code = -9
        except LaneError:
            code = 1
        finally:
            self.kill, self.dead, self.unwritten, self.world.offline = None, False, None, False
        self.pid = caller
        assert self.shown()["running"] is None, "a run is shown that nothing runs"
        self.check_result()
        self.claims(before)
        if code == 0:
            result = self.shown()["result"]
            newest = self.world.commits[self.world.seen]
            assert result is not None and result["sha"] == newest.sha, "a runner left the newest dev without a result"
            self.reached[f"{result['status']}"] += 1
            self.reached["went on with a newer dev"] += bool(events) and before != result
            if not offline:
                assert self.world.seen == self.world.dev
        else:
            self.crashed = True
        assert self.shown()["promotes"] == len(self.without_result())
        return code

    def end_claim(self) -> None:
        """Without this the reference would learn of a red inside a runner only when the runner is done."""
        result = self.shown()["result"]
        if result is None or result["status"] != "red" or result["taken"] is None:
            self.claim = None

    def claims(self, before: dict[str, Any] | None) -> None:
        """A claim ends with its red, except before a red of no other check."""
        result = self.shown()["result"]
        self.end_claim()
        if result is None or result["status"] != "red":
            return
        taken = result["taken"]
        assert taken is None or taken["by"] == self.claim, "a claim nobody made"
        if before and before["status"] == "red" and before["taken"] and before["sha"] != result["sha"]:
            self.reached[f"a claim {'kept' if taken else 'ended'} at the next red"] += 1

    @precondition(lambda self: self.runners > 0)
    @rule(events=DURING, kill=KILL_AT, offline=st.sampled_from((False, False, True)))
    def run_a_runner(self, events: list[str], kill: tuple[int, bool] | None, offline: bool) -> None:
        self.runners -= 1
        self.serve(events, kill, offline)

    @rule(health=HEALTH, events=DURING, kill=KILL_AT)
    def run_a_new_commit(self, health: dict[str, str], events: list[str], kill: tuple[int, bool] | None) -> None:
        self.push_from_elsewhere(health)
        self.serve(events, kill, False)

    @precondition(lambda self: self.runners > 0)
    @rule()
    def let_every_runner_finish(self) -> None:
        """No wake-up is lost: whatever was promoted has its result when the runners are done."""
        was_crashed = self.crashed
        while self.runners:
            self.runners -= 1
            self.serve([], None, False)
        if not was_crashed:
            self.reached["every runner finished"] += 1
        assert self.settled() == self.world.dev
        assert self.without_result() <= {one.sha for one in self.flights}

    @rule(health=HEALTH, during=st.sampled_from((["kill"], ["stopped"], ["quiet", "kill"], ["quiet", "stopped"])))
    def a_run_dies_and_the_next_goes_on(self, health: dict[str, str], during: list[str]) -> None:
        self.push_from_elsewhere(health)
        self.serve(during, None, False)
        self.serve([], None, False)
        assert self.settled() == self.world.dev

    @rule(how=st.sampled_from(("broken", "flaky")), writes=st.integers(1, 4), written=st.booleans())
    def a_red_run_dies_at_a_write(self, how: str, writes: int, written: bool) -> None:
        self.push_from_elsewhere({"unit": how})
        self.serve([], (writes, written), False)
        self.serve([], None, False)
        assert self.settled() == self.world.dev

    # ---- claims ----------------------------------------------------------------------------------------------------

    def take_it(self, who: str) -> None:
        self.end_claim()
        result = self.shown()["result"]
        red = result is not None and result["status"] == "red"
        try:
            fullrun.take(str(self.tmp), who)
        except LaneError:
            assert not red or self.claim not in (None, who), "a red could not be taken"
        else:
            assert red and self.claim in (None, who), "a claim of something else"
            self.claim = who
            self.reached["a red was taken"] += 1
            assert self.shown()["result"]["taken"]["by"] == who

    @rule(who=st.sampled_from(("ann", "bob")))
    def take(self, who: str) -> None:
        self.take_it(who)

    @rule(first=st.sampled_from(CHECKS), second=st.sampled_from(CHECKS))
    def take_a_red_and_promote_a_fix_that_is_red_too(self, first: str, second: str) -> None:
        self.push_from_elsewhere({first: "broken"})
        self.serve([], None, False)
        if self.claim is None:
            self.take_it("ann")
        who = self.claim
        self.push_from_elsewhere({second: "broken"})
        self.serve([], None, False)
        assert self.claim == (who if first == second else None)


class FullRunOracleTests(unittest.TestCase):
    def test_any_history_has_the_results_and_refusals_of_the_law(self) -> None:
        FullRun.reached.clear()
        run_state_machine_as_test(FullRun, settings=settings(  # pyright: ignore[reportUnknownMemberType]
            max_examples=200, stateful_step_count=25))
        for effect in ("green", "unstable", "red", "a promote", "a promote during a run", "a promote stopped on red",
                       "a promote waits for the running run", "a promote waited and went on",
                       "a promote died before its push", "a red was taken", "a claim kept at the next red",
                       "a claim ended at the next red", "killed in a full run", "killed in a rerun",
                       "killed at a write", "the verifier was stopped", "went on with a newer dev", "a ship during a run",
                       "every runner finished"):
            self.assertGreater(FullRun.reached[effect], 0, f"no history reached: {effect}; {FullRun.reached}")


if __name__ == "__main__":
    unittest.main()
