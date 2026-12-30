"""The review gate's law over any history of commits, reports, dispositions and stamps (fathers#314).

The gate is what `lanefather stamp review` and `lanefather promote` decide together (stamp.py, dispositions.py,
promote.py). The reference here is a separate reading of their documentation over an in-memory commit graph:

- a report holds for every commit that contains one it was recorded for, and for every tree it was recorded for;
- a tree is stamped only when every finding of every report that holds has a disposition, a `fixed:` commit being
  contained in the stamped one; what a refused command recorded stays recorded;
- with `[review] required` a promoted tree is stamped, or differs from a stamped one only in Markdown that is no source;
- with `[review] dispositions` a report covers that stamped tree: it was recorded for it, or a finding is fixed by it;
- a promote passes only when all of that holds for its commit, whatever was stamped before.

Git is a stand-in that answers from the graph (SnapshotTests holds it to the real one), so a run tries thousands of
histories. Hypothesis's built-in `ci` profile derandomizes them and prints a failing one as a program."""
from __future__ import annotations

from collections import Counter
import contextlib
from dataclasses import dataclass, field
import hashlib
import io
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from typing import Any, ClassVar
import unittest
from unittest import mock

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, precondition, rule, run_state_machine_as_test

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import support  # the package's folder on sys.path, and the machine's own files out of reach

from lanefather import config, dispositions, gitops, promote, stamp, state
from lanefather.errors import LaneError

settings.load_profile("ci")

SOURCE_DOC = "prompts/spec.md"  # Markdown that `[gate] md_source` names: it is code to the gate
FILES = ("app.py", "README.md", SOURCE_DOC)
TICKET = "https://github.com/acme/app/issues/7"
POLICIES: tuple[dict[str, bool], ...] = ({}, {"required": True}, {"required": True, "dispositions": True})
PICK = st.integers(0, 99)
ANSWERS = st.sampled_from(("fixed", "fixed", "ticket", "rejected"))


@dataclass(frozen=True)
class Commit:
    parents: tuple[str, ...]
    files: tuple[tuple[str, int], ...]

    @property
    def tree(self) -> str:
        return hashlib.sha1(repr(self.files).encode()).hexdigest()


class Graph:
    """Commits in memory, and the answers of the Git calls the gate makes about them."""

    def __init__(self) -> None:
        self.commits: dict[str, Commit] = {}
        self.above: dict[str, frozenset[str]] = {}  # a commit and everything it contains
        self.trees: dict[str, dict[str, int]] = {}
        self.published: str | None = None

    def commit(self, parents: tuple[str, ...], files: dict[str, int]) -> str:
        sha = hashlib.sha1(f"commit {len(self.commits)}".encode()).hexdigest()
        self.commits[sha] = made = Commit(parents, tuple(sorted(files.items())))
        self.above[sha] = frozenset({sha}).union(*(self.above[parent] for parent in parents))
        self.trees[made.tree] = files
        return sha

    def differ(self, one: str, other: str) -> list[str]:
        return [name for name in sorted(FILES) if self.trees[one].get(name) != self.trees[other].get(name)]

    def resolve(self, _cwd: Any, ref: str) -> str | None:
        found = [sha for sha in self.commits if ref and sha.startswith(ref)]
        return found[0] if len(found) == 1 else None

    def git(self, _cwd: Any, *args: str, check: bool = True, env: Any = None) -> str:
        del check, env
        if args[:3] == ("rev-parse", "--verify", "--quiet") and args[3].endswith("^{tree}"):
            sha = self.resolve(None, args[3].removesuffix("^{tree}"))
            return self.commits[sha].tree if sha else ""
        raise AssertionError(f"the gate asked Git something new: {args}")

    def git_ok(self, _cwd: Any, *args: str) -> bool:
        if args[:2] == ("merge-base", "--is-ancestor"):
            return args[2] in self.above[args[3]]
        raise AssertionError(f"the gate asked Git something new: {args}")

    def diff_paths(self, _cwd: str, one: str, other: str, _env: Any = None) -> list[str]:
        return self.differ(one, other)

    def tracking(self, _cwd: str, _remote: str, _branch: str) -> tuple[str | None, str | None]:
        return None, self.published

    def patches(self) -> list[Any]:
        found = [mock.patch.object(module, name, getattr(self, name))
                 for module, names in ((dispositions, ("git", "git_ok", "resolve")), (stamp, ("git", "resolve")),
                                       (promote, ("tracking",)))
                 for name in names]
        return [*found, mock.patch.object(stamp, "_diff_paths", self.diff_paths)]


@dataclass
class Report:
    """A reviewer's report as the reference knows it."""
    label: str
    path: Path
    findings: dict[str, str | None]
    commits: set[str] = field(default_factory=lambda: set[str]())
    trees: set[str] = field(default_factory=lambda: set[str]())


class ReviewGate(RuleBasedStateMachine):
    reached: ClassVar[Counter[str]] = Counter()  # what the histories led to

    def __init__(self) -> None:
        super().__init__()
        self.folder = tempfile.TemporaryDirectory(dir=support.MACHINE)
        self.tmp = Path(self.folder.name)
        self.graph = Graph()
        self.shas: list[str] = []
        self.reports: list[Report] = []
        self.stamped: list[str] = []  # trees, the newest stamp last
        self.project = config.DEFAULT
        self.patches: list[Any] = [*self.graph.patches(),
                        mock.patch.object(stamp, "common_dir", return_value=str(self.tmp)),
                        mock.patch.object(dispositions.github, "repository", return_value="acme/app"),
                        # The other gates of a promote have tests of their own.
                        mock.patch.object(promote, "verified", return_value=True),
                        mock.patch.object(promote, "verified_why", return_value="stamped"),
                        mock.patch.object(promote, "ahead_lines", return_value=[]),
                        mock.patch.object(promote, "_commit_config", side_effect=self._commit_config),
                        mock.patch.object(promote, "_check_ui_review_stamp", return_value=None),
                        mock.patch.object(promote, "_check_push_steps", return_value=None),
                        mock.patch.object(promote.journal, "ledger", return_value=None)]
        for patch in self.patches:
            patch.start()

    @staticmethod
    def _commit_config(run: promote.PromoteRun) -> config.Config:
        return run.store.project

    def teardown(self) -> None:
        for patch in self.patches:
            patch.stop()
        self.folder.cleanup()

    @initialize(policy=st.sampled_from(POLICIES))
    def repository(self, policy: dict[str, bool]) -> None:
        self.project = self.configured(policy)
        self.shas.append(self.graph.commit((), dict.fromkeys(FILES, 0)))

    @staticmethod
    def configured(policy: dict[str, bool]) -> config.Config:
        return config.parse({"review": policy, "gate": {"md_source": ["prompts/**"]}})

    # ---- the reference ---------------------------------------------------------------------------------------------

    def holding(self, sha: str) -> list[Report]:
        return [report for report in self.reports
                if report.commits & self.graph.above[sha] or self.graph.commits[sha].tree in report.trees]

    def unsettled(self, sha: str) -> list[tuple[Report, str]]:
        return [(report, name) for report in self.holding(sha) for name, value in report.findings.items()
                if value is None or (value.startswith("fixed:") and value[6:] not in self.graph.above[sha])]

    def reported(self, tree: str) -> bool:
        return any(tree in report.trees for report in self.reports)

    def passes(self, sha: str) -> tuple[bool, str]:
        """Whether a promote of `sha` passes, and what decides it."""
        tree = self.graph.commits[sha].tree
        same = [one for one in reversed(self.stamped)
                if all(name.endswith(".md") and name != SOURCE_DOC for name in self.graph.differ(one, tree))]
        if self.project.review_required and not same:
            return False, "no stamp"
        if open_ones := self.unsettled(sha):
            missing = all(report.findings[name] is not None for report, name in open_ones)
            return False, "a fix that is not in it" if missing else "an open finding"
        by = tree if tree in self.stamped or not same else same[0]  # its own stamp, else the newest that covers it
        if self.project.review_dispositions and not (self.reported(tree) or self.reported(by)):
            return False, "no report"
        return True, "exact stamp" if tree in self.stamped else "Markdown only" if same else "nothing asked"

    # ---- the commands, beside the reference ------------------------------------------------------------------------

    def stamp_review(self, sha: str, report: Report | None, given: list[tuple[Report, str, str]]) -> None:
        """`lanefather stamp review`, refused exactly when the reference says so."""
        args = SimpleNamespace(action="review", target=sha, token=None, json=False, file=None,
                               report=report.path if report else None, label=None,
                               disposition=[f"{held.label}/{name}={value}" for held, name, value in given])
        tree = self.graph.commits[sha].tree
        if report is not None:
            if report not in self.reports:
                self.reports.append(report)
            report.commits.add(sha)
            report.trees.add(tree)
        valid = True
        for held, name, value in given:
            if any(held is one for one in self.holding(sha)) and name in held.findings and (
                    not value.startswith("fixed:") or value[6:] in self.graph.above[sha]):
                held.findings[name] = value
            else:
                valid = False
        settled = valid and not self.unsettled(sha)
        if settled:
            for held in self.holding(sha):
                if f"fixed:{sha}" in held.findings.values() and tree not in held.trees:
                    held.trees.add(tree)
                    self.reached["a fix covered by its report"] += 1
        accepted = settled and (not self.project.review_dispositions or self.reported(tree))
        if accepted:
            self.stamped = [*(one for one in self.stamped if one != tree), tree]
        with contextlib.redirect_stdout(io.StringIO()):
            try:
                stamp.command(args, self.project)
                refusal = None
            except LaneError as error:
                refusal = str(error)
        self.reached[f"stamp {'accepted' if accepted else 'refused'}"] += 1
        assert (refusal is None) == accepted, f"stamp of {sha[:7]}: expected {accepted}, got {refusal or 'a stamp'}"
        assert stamp.stamped_trees(self.tmp, stamp_file=self.project.review_stamp_file) == set(self.stamped)
        recorded = {review.label: review for review in dispositions.read_reviews(self.tmp)}
        for one in self.reports:
            assert one.label in recorded, f"report {one.label} was lost"
            assert recorded[one.label].findings == one.findings
            assert set(recorded[one.label].commits) == one.commits
            assert set(recorded[one.label].trees) == one.trees

    def at(self, pick: int) -> str:
        """A commit, a late one more often than not."""
        return self.shas[-1 - pick % min(3, len(self.shas))] if pick < 70 else self.shas[pick % len(self.shas)]

    # ---- what may happen -------------------------------------------------------------------------------------------

    @rule(parent=PICK, name=st.sampled_from(FILES), value=st.integers(0, 2))
    def commit(self, parent: int, name: str, value: int) -> None:
        """One file changed, or a commit of the same tree, or one back to an earlier tree."""
        sha = self.at(parent)
        self.shas.append(self.graph.commit((sha,), {**dict(self.graph.commits[sha].files), name: value}))

    @rule(one=PICK, other=PICK, from_other=st.sets(st.sampled_from(FILES)))
    def merge(self, one: int, other: int, from_other: set[str]) -> None:
        first, second = self.at(one), self.at(other)
        theirs = dict(self.graph.commits[second].files)
        files = {**dict(self.graph.commits[first].files), **{name: theirs[name] for name in from_other}}
        self.shas.append(self.graph.commit((first, second), files))

    @rule(pick=PICK)
    def amend(self, pick: int) -> None:
        """The same parents and tree under another message."""
        old = self.graph.commits[self.at(pick)]
        self.shas.append(self.graph.commit(old.parents, dict(old.files)))

    @rule(policy=st.sampled_from(POLICIES))
    def policy_changes(self, policy: dict[str, bool]) -> None:
        self.project = self.configured(policy)

    @rule(pick=PICK, name=st.sampled_from(FILES))
    def ask_for_reports_after_a_stamp(self, pick: int, name: str) -> None:
        sha = self.at(pick)
        self.project = self.configured(POLICIES[1])
        new = self.graph.commit((sha,), {**dict(self.graph.commits[sha].files), name: 6})
        self.shas.append(new)
        self.stamp_review(new, None, [])
        self.project = self.configured(POLICIES[2])
        self.promote_commit(self.shas[-1])

    @precondition(lambda self: len(self.reports) < 6)
    @rule(pick=PICK, names=st.sets(st.sampled_from(("F1", "F2", "W1")), max_size=3))
    def review(self, pick: int, names: set[str]) -> None:
        self.report_on(self.at(pick), names)

    def report_on(self, sha: str, names: set[str]) -> Report:
        path = self.tmp / f"wave{len(self.reports)}.md"
        path.write_text(f"Report {len(self.reports)}\n" + "".join(f"- {name}: text\n" for name in sorted(names)))
        report = Report(path.stem, path, dict.fromkeys(sorted(names)))
        self.stamp_review(sha, report, [])
        return report

    @precondition(lambda self: len(self.reports) < 6)
    @rule(pick=PICK, name=st.sampled_from(FILES))
    def fix_on_one_branch_and_promote_another(self, pick: int, name: str) -> None:
        reviewed = self.at(pick)
        self.stamp_review(reviewed, None, [])
        report = self.report_on(reviewed, {"F1"})
        self.promote_commit(reviewed)
        files = dict(self.graph.commits[reviewed].files)
        fix, other = (self.graph.commit((reviewed,), {**files, name: value}) for value in (3, 4))
        self.shas += [other, fix]
        for sha in (other, fix):  # refused, then right
            self.stamp_review(sha, None, [(report, "F1", f"fixed:{fix}")])
        self.promote_commit(other)

    @precondition(lambda self: len(self.reports) < 6)
    @rule(pick=PICK)
    def reject_a_follow_up_and_promote_twice(self, pick: int) -> None:
        sha = self.at(pick)
        report = self.report_on(sha, {"W1"})
        self.stamp_review(sha, None, [(report, "W1", "rejected:by design")])
        self.promote_commit(sha)
        self.promote_commit(sha)

    @rule(pick=PICK, name=st.sampled_from(FILES))
    def promote_a_change_after_a_stamp(self, pick: int, name: str) -> None:
        sha = self.at(pick)
        self.stamp_review(sha, None, [])
        self.shas.append(self.graph.commit((sha,), {**dict(self.graph.commits[sha].files), name: 5}))
        self.promote_commit(self.shas[-1])

    @precondition(lambda self: bool(self.reports))
    @rule(pick=PICK, which=PICK)
    def record_the_report_for_another_commit(self, pick: int, which: int) -> None:
        self.stamp_review(self.at(pick), self.reports[which % len(self.reports)], [])

    @rule(pick=PICK)
    def stamp_again(self, pick: int) -> None:
        self.stamp_review(self.at(pick), None, [])

    @precondition(lambda self: bool(self.reports))
    @rule(pick=PICK, answers=st.lists(st.tuples(ANSWERS, PICK), min_size=1, max_size=4))
    def answer_what_is_open(self, pick: int, answers: list[tuple[str, int]]) -> None:
        """Valid dispositions for what holds the commit back, all of it when the answers suffice."""
        sha = self.at(pick)
        inside = [one for one in self.shas if one in self.graph.above[sha]]
        self.stamp_review(sha, None, [
            (report, name, self.value(kind, inside[-1 - chosen % min(2, len(inside))]))
            for (report, name), (kind, chosen) in zip(self.unsettled(sha), answers, strict=False)])

    @precondition(lambda self: bool(self.reports))
    @rule(pick=PICK, which=PICK, name=st.sampled_from(("F1", "F2", "W1")), kind=ANSWERS, fix=PICK)
    def answer_anything(self, pick: int, which: int, name: str, kind: str, fix: int) -> None:
        """A disposition for any finding, open or not, maybe of a report that does not hold or a fix from elsewhere."""
        self.stamp_review(self.at(pick), None, [
            (self.reports[which % len(self.reports)], name, self.value(kind, self.at(fix)))])

    @staticmethod
    def value(kind: str, fix: str) -> str:
        return {"fixed": f"fixed:{fix}", "ticket": f"ticket:{TICKET}", "rejected": "rejected:by design"}[kind]

    @rule(pick=PICK, skip=st.sampled_from((None, None, None, "urgent")))
    def promote(self, pick: int, skip: str | None) -> None:
        self.promote_commit(self.at(pick), skip)

    def promote_commit(self, sha: str, skip: str | None = None) -> None:
        expected, why = self.passes(sha)
        run = promote.PromoteRun(store=state.Store(self.project, self.tmp / "state"), cwd="", common=str(self.tmp),
                                 sha=sha, remote="origin", no_push=True, skip_review=skip)
        with contextlib.redirect_stdout(io.StringIO()):
            try:
                promote.promote_sha(run)
                refusal = None
            except LaneError as error:
                refusal = str(error)
        if skip is None:
            self.reached[f"promote {'passed' if expected else 'refused'}: {why}"] += 1
        assert (refusal is None) == (expected or skip is not None), f"{sha[:7]}: {why}; got {refusal or 'a promote'}"
        if skip is None and why == "a fix that is not in it":
            assert "is not in" in (refusal or ""), f"{sha[:7]}: {why}; refused for {refusal}"
        if refusal is not None:
            return
        known = self.holding(self.graph.published) if self.graph.published else []
        rejected = {(report.label, name): any(report is one for one in known) for report in self.holding(sha)
                    for name, value in report.findings.items() if name[0] == "W" and (value or "")[:8] == "rejected"}
        told = {(item["label"], item["id"]) for item in run.rejected_follow_ups}
        assert told == {name for name, published in rejected.items() if not published}
        self.reached["a rejected follow-up was told"] += bool(told)
        self.reached["a published follow-up was not told again"] += bool(rejected.keys() - told)
        self.graph.published = sha


class ReviewGateOracleTests(unittest.TestCase):
    def test_any_history_is_stamped_and_promoted_by_the_law(self) -> None:
        ReviewGate.reached.clear()
        run_state_machine_as_test(ReviewGate, settings=settings(  # pyright: ignore[reportUnknownMemberType]
            max_examples=200, stateful_step_count=25))
        for effect in ("stamp accepted", "stamp refused", "a fix covered by its report", "promote refused: no stamp",
                       "promote refused: an open finding", "promote refused: a fix that is not in it",
                       "promote refused: no report", "promote passed: exact stamp", "promote passed: Markdown only",
                       "a rejected follow-up was told", "a published follow-up was not told again"):
            self.assertGreater(ReviewGate.reached[effect], 0, f"no history reached: {effect}; {ReviewGate.reached}")


class SnapshotTests(unittest.TestCase):
    def test_the_stand_in_answers_as_git_does(self) -> None:
        """A fork, its merge, a commit of the same tree and an unrelated root, asked of both."""
        tmp = Path(tempfile.mkdtemp(prefix="lanefather-oracle-git-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)

        def git(*args: str) -> str:
            return subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.com", *args], cwd=tmp,
                                  capture_output=True, text=True, check=True).stdout.strip()

        git("init", "-q")
        graph, real, fakes = Graph(), dict[str, str](), dict[str, str]()
        base: dict[str, int] = dict.fromkeys(FILES, 0)
        for name, parents, files in (("root", (), base), ("left", ("root",), {**base, "app.py": 1}),
                                     ("right", ("root",), {**base, "README.md": 1, SOURCE_DOC: 2}),
                                     ("merge", ("left", "right"), {"app.py": 1, "README.md": 1, SOURCE_DOC: 2}),
                                     ("same", ("left",), {**base, "app.py": 1}), ("other", (), base)):
            for path, value in files.items():
                (tmp / path).parent.mkdir(exist_ok=True)
                (tmp / path).write_text(f"{value}\n")
            git("add", "-A")
            made = git("commit-tree", "-m", name, *(part for one in parents for part in ("-p", real[one])),
                       git("write-tree"))
            real[name] = made
            fakes[name] = graph.commit(tuple(fakes[one] for one in parents), files)
        for one in real:
            for other in real:
                with self.subTest(one=one, other=other):
                    asked = ("merge-base", "--is-ancestor")
                    self.assertEqual(gitops.git_ok(tmp, *asked, real[one], real[other]),
                                     graph.git_ok(None, *asked, fakes[one], fakes[other]))
                    trees = [gitops.git(tmp, "rev-parse", "--verify", "--quiet", f"{real[name]}^{{tree}}")
                             for name in (one, other)]
                    shown = [graph.git(None, "rev-parse", "--verify", "--quiet", f"{fakes[name]}^{{tree}}")
                             for name in (one, other)]
                    self.assertEqual(trees[0] == trees[1], shown[0] == shown[1])
                    listed = stamp._diff_paths(str(tmp), trees[0], trees[1])  # pyright: ignore[reportPrivateUsage]
                    self.assertEqual(listed, graph.differ(*shown))
        for name, sha in real.items():
            tree = git("rev-parse", f"{sha}^{{tree}}")
            fake, shown_tree = fakes[name], graph.commits[fakes[name]].tree
            for ref, shown_ref, found, shown_found in ((sha, fake, sha, fake), (sha[:12], fake[:12], sha, fake),
                                                       (tree, shown_tree, None, None)):
                with self.subTest(name=name, ref=ref):
                    self.assertEqual(gitops.resolve(tmp, ref), found)
                    self.assertEqual(graph.resolve(None, shown_ref), shown_found)
        for ref in ("", "0" * 40):
            with self.subTest(ref=ref):
                self.assertIsNone(gitops.resolve(tmp, ref))
                self.assertIsNone(graph.resolve(None, ref))


if __name__ == "__main__":
    unittest.main()
