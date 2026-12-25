"""Review findings and what became of each (fathers#316).

A reviewer's report names its findings `F1`, `F2`, ... and its follow-ups `W1`, `W2`, .... `lanefather stamp review
--report FILE` records every ID the report names, under the review's label, in `<git common dir>/review-findings.json`,
and stamps the tree only when each has a disposition:

- `fixed:<sha>`: a commit the stamped one contains, checked whenever a stamp is asked for
- `ticket:<url>`: a GitHub issue of this repository or of one in `[review] ticket_repos` (the form only, no network)
- `rejected:<reason>`

The IDs are recorded before anything is refused, so a later command cannot leave one out. A review holds for every
commit that contains a commit it was recorded for, and for every tree it was recorded for (an amended message). Its
report covers the trees it was recorded for and those of the commits its `fixed:` dispositions name, once stamped.
"""
from __future__ import annotations

from collections.abc import Collection, Generator, Iterable, Sequence
import contextlib
from dataclasses import dataclass, field
import fcntl
import hashlib
import json
from pathlib import Path
import re
from typing import Any, cast

from fathers_common.atomic import atomic_write

from . import config, github
from .errors import LaneError, LaneUsageError
from .gitops import git, git_ok, resolve

VERSION = 1
FINDINGS_FILE = "review-findings.json"
MAX_CLOSED = 50  # reviews with every ID disposed; one with an open ID is never dropped
MAX_RANGE = 100
_ID = r"([FW])0{0,2}([1-9]\d{0,3})"
# Every ID the report names counts, wherever it stands: one that is missed is lost, one too many is a rejection away.
_NAMED = re.compile(rf"(?<![A-Za-z0-9]){_ID}(?![A-Za-z0-9])")
_RANGE = re.compile(rf"(?<![A-Za-z0-9]){_ID}[*_`]*\s*(?:-|–|—|\.\.\.?|…)\s*[*_`]*{_ID}(?![A-Za-z0-9])")
_FINDING_ID = re.compile(r"[FW][1-9]\d{0,3}")
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_SHA = re.compile(r"[0-9a-f]{7,64}")
_HASH = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_ISSUE = re.compile(
    r"https://github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38}/(?!\.\.?/)[A-Za-z0-9_.-]{1,100})/issues/[1-9]\d*/?"
)


@dataclass
class Review:
    """One report: its label, the digest of its text, and its IDs with their dispositions (None: open)."""
    label: str
    digest: str
    findings: dict[str, str | None]
    commits: list[str] = field(default_factory=lambda: [])
    trees: list[str] = field(default_factory=lambda: [])

    @property
    def open(self) -> list[str]:
        return [f"{self.label}/{name}" for name, value in self.findings.items() if value is None]

    @property
    def rejected_follow_ups(self) -> list[dict[str, str]]:
        return [
            {"label": self.label, "id": name, "reason": value.removeprefix("rejected:")}
            for name, value in self.findings.items()
            if name.startswith("W") and value is not None and value.startswith("rejected:")
        ]


def _order(name: str) -> tuple[str, int]:
    return name[0], int(name[1:])


def finding_ids(text: str) -> list[str]:
    """The `F*` and `W*` IDs `text` names, `F1-F4` and `W1..W3` included with what lies between."""
    found = {f"{kind}{number}" for kind, number in _NAMED.findall(text)}
    for kind, first, other, last in _RANGE.findall(text):
        if kind == other and 0 < int(last) - int(first) <= MAX_RANGE:
            found.update(f"{kind}{number}" for number in range(int(first), int(last) + 1))
    return sorted(found, key=_order)


def read_report(path: Path) -> tuple[str, list[str]]:
    """The digest and the IDs of a reviewer's report file."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise LaneUsageError(f"cannot read the review report {path}: {error}") from None
    if not text.strip():
        raise LaneUsageError(f"the review report {path} is empty")
    return hashlib.sha256(text.encode()).hexdigest(), finding_ids(text)


def report_label(path: Path, given: str | None) -> str:
    """`given`, or the report's file name without its extension."""
    label = given if given is not None else re.sub(r"[^A-Za-z0-9._-]+", "-", path.stem).strip("-._")[:64]
    if not _LABEL.fullmatch(label):
        raise LaneUsageError(f"review label {label!r} must be 1 to 64 letters, digits, '.', '_' or '-': pass --label")
    return label


def parse_dispositions(items: Sequence[str]) -> list[tuple[str | None, str, str]]:
    """`[LABEL/]ID=VALUE` arguments as (label, ID, value)."""
    parsed: list[tuple[str | None, str, str]] = []
    for item in items:
        name, equals, value = item.partition("=")
        label, slash, finding = name.strip().rpartition("/")
        if not equals or not _FINDING_ID.fullmatch(finding) or (slash and not _LABEL.fullmatch(label)):
            raise LaneUsageError(
                f"--disposition {item!r} must be [LABEL/]ID=fixed:<sha>|ticket:<url>|rejected:<reason>, "
                "with an ID such as F1 or W2"
            )
        parsed.append((label if slash else None, finding, value.strip()))
    return parsed


# ---- the ledger ----------------------------------------------------------------------------------------------------

def _strings(value: Any, pattern: re.Pattern[str]) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and pattern.fullmatch(item) for item in cast(list[Any], value)
    ):
        raise ValueError("a list of hashes is expected")
    return cast(list[str], value)


def _review(raw: Any) -> Review:
    if not isinstance(raw, dict):
        raise ValueError("a review must be an object")
    row = cast(dict[str, Any], raw)
    label, digest, findings = row.get("label"), row.get("digest"), row.get("findings")
    if not isinstance(label, str) or not _LABEL.fullmatch(label) or not isinstance(digest, str):
        raise ValueError("a review needs a label and a digest")
    if not isinstance(findings, dict):
        raise ValueError(f"review {label} needs its findings")
    for name, value in cast(dict[str, Any], findings).items():
        if not _FINDING_ID.fullmatch(name) or not (value is None or isinstance(value, str)):
            raise ValueError(f"review {label} has an invalid finding {name!r}")
    return Review(label, digest, cast(dict[str, str | None], findings), _strings(row.get("commits"), _HASH),
                  _strings(row.get("trees"), _HASH))


def read_reviews(common: Path | str) -> list[Review]:
    """Every recorded review, oldest first. A file that cannot be read refuses: its open IDs would be lost."""
    path = Path(common) / FINDINGS_FILE
    try:
        data: Any = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as error:
        raise LaneError(f"cannot read the review findings in {path}: {error}") from None
    try:
        if not isinstance(data, dict):
            raise ValueError("an object is expected")
        version, rows = cast(dict[str, Any], data).get("v"), cast(dict[str, Any], data).get("reviews")
        if type(version) is not int or version != VERSION or not isinstance(rows, list):
            raise ValueError(f"version {VERSION} with a list of reviews is expected")
        return [_review(row) for row in cast(list[Any], rows)]
    except ValueError as error:
        raise LaneError(f"cannot read the review findings in {path}: {error}") from None


def _write_reviews(common: Path | str, reviews: Sequence[Review]) -> None:
    closed = [index for index, review in enumerate(reviews) if not review.open]
    dropped = set(closed[:-MAX_CLOSED])
    rows = [
        {"label": r.label, "digest": r.digest, "findings": r.findings, "commits": r.commits, "trees": r.trees}
        for index, r in enumerate(reviews) if index not in dropped
    ]
    atomic_write(Path(common) / FINDINGS_FILE, json.dumps({"v": VERSION, "reviews": rows}, indent=2) + "\n")


@contextlib.contextmanager
def _locked(common: Path | str) -> Generator[None]:
    with (Path(common) / f"{FINDINGS_FILE}.lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _tree(cwd: str, commit: str) -> str:
    return git(cwd, "rev-parse", "--verify", "--quiet", f"{commit}^{{tree}}", check=False)


def _contains(cwd: str, commit: str, ancestor: str) -> bool:
    return ancestor == commit or git_ok(cwd, "merge-base", "--is-ancestor", ancestor, commit)


def reviews_of(cwd: str, reviews: Iterable[Review], commit: str) -> list[Review]:
    """The reviews that hold for `commit`."""
    tree = _tree(cwd, commit)
    return [
        review for review in reviews
        if tree in review.trees or any(_contains(cwd, commit, reviewed) for reviewed in review.commits)
    ]


def has_report(reviews: Iterable[Review], trees: Collection[str | None]) -> bool:
    """Whether a reviewer's report covers one of `trees` (`_cover` records which it does)."""
    return any(tree in trees for review in reviews for tree in review.trees)


def _cover(held: Iterable[Review], commit: str, tree: str) -> bool:
    """Let the report of each review with a finding `fixed:<commit>` cover `tree`, that commit's; whether one is new.

    The fix answers the report, so it needs no report of its own; a commit after it does.
    """
    fixed = [review for review in held if f"fixed:{commit}" in review.findings.values() and tree not in review.trees]
    for review in fixed:
        review.trees.append(tree)
    return bool(fixed)


def unsatisfied(cwd: str, review: Review, commit: str) -> list[tuple[str, str | None]]:
    """The findings of `review` that hold `commit` back, as (LABEL/ID, why); no reason: it has no disposition.

    A fix made on another branch, or rebased away, is not in the commit.
    """
    found: list[tuple[str, str | None]] = []
    for finding, value in review.findings.items():
        name = f"{review.label}/{finding}"
        if value is None:
            found.append((name, None))
        elif value.startswith("fixed:"):
            fix = value.removeprefix("fixed:")
            if not _HASH.fullmatch(fix) or not _contains(cwd, commit, fix):
                found.append((name, f"fixed:{fix[:10]} is not in {commit[:10]}"))
    return found


# ---- dispositions --------------------------------------------------------------------------------------------------

def ticket_repos(common: Path | str, project: config.Config) -> tuple[str, ...]:
    """The repositories a `ticket:` may name: this one and `[review] ticket_repos`."""
    own = github.repository(str(common), project.tickets)
    return (*((own,) if own else ()), *project.review_ticket_repos)


def _checked(cwd: str, commit: str, value: str, repos: Sequence[str]) -> str:
    """The disposition `value` as it is recorded; ValueError says what is wrong with it."""
    kind, _, rest = value.partition(":")
    rest = rest.strip()
    if kind == "fixed":
        found = resolve(cwd, rest) if _SHA.fullmatch(rest) else None
        if found is None or not found.startswith(rest):
            raise ValueError(f"fixed:{rest} names no commit here")
        if not _contains(cwd, commit, found):
            raise ValueError(f"fixed:{rest} is not in {commit[:10]}")
        return f"fixed:{found}"
    if kind == "ticket":
        issue = _ISSUE.fullmatch(rest)
        if not issue:
            raise ValueError(f"ticket:{rest} is not https://github.com/<owner>/<repo>/issues/<number>")
        if issue.group(1).lower() not in {repo.lower() for repo in repos}:
            raise ValueError(f"ticket:{rest} is in none of {', '.join(repos) or 'the known repositories'}; "
                             "name its repository in [review] ticket_repos")
        return f"ticket:{rest.rstrip('/')}"
    if kind == "rejected":
        reason = " ".join("".join(char if char.isprintable() else " " for char in rest).split())
        if not reason:
            raise ValueError("rejected: needs a reason")
        return f"rejected:{reason}"
    raise ValueError(f"{value!r} is not fixed:<sha>, ticket:<url> or rejected:<reason>")


def _target(held: Sequence[Review], current: Review | None, label: str | None, finding: str) -> Review:
    """The review whose `finding` an argument means: the named one (its newest, an open one first), the report given
    in the same command, or the only one with it."""
    if label is None and current is not None:
        found = [current]
    else:
        found = [review for review in held if label in (None, review.label)]
    found = [review for review in found if finding in review.findings]
    found = [review for review in found if review.findings[finding] is None] or found
    name = f"{label}/{finding}" if label else finding
    if not found:
        raise ValueError(f"{name} is not a recorded finding")
    if label is None and len({review.label for review in found}) > 1:
        raise ValueError(f"{name} is in {', '.join(sorted({review.label for review in found}))}: name it LABEL/{name}")
    return found[-1]


def _recorded(reviews: list[Review], held: Sequence[Review], report: Path, label: str) -> Review:
    """The review of this report file, added when it is new."""
    digest, ids = read_report(report)
    same = next((review for review in reviews if (review.label, review.digest) == (label, digest)), None)
    if same is not None:
        return same
    clash = next((review for review in held if review.label == label and review.open), None)
    if clash is not None:
        raise LaneError(
            f"review label {label!r} names another report with open findings ({', '.join(clash.open)}); "
            "dispose of them, or pass another --label"
        )
    review = Review(label, digest, dict.fromkeys(ids))
    reviews.append(review)
    return review


def settle(
    cwd: str,
    common: Path | str,
    rev: str,
    project: config.Config,
    *,
    report: Path | None = None,
    label: str | None = None,
    dispositions: Sequence[str] = (),
) -> list[Review]:
    """Record `report` and `dispositions` for `rev`; refuse unless every ID that holds for it then has a valid one.

    Without a report, dispositions or recorded reviews this does nothing, unless `[review] dispositions` asks for a
    report.
    """
    given = parse_dispositions(dispositions)
    commit = resolve(cwd, rev)
    changing = report is not None or bool(given)
    if not changing and not project.review_dispositions and not (Path(common) / FINDINGS_FILE).exists():
        return []
    if commit is None:
        raise LaneUsageError(f"stamp: {rev} names no commit here; review findings are kept per commit")
    tree = _tree(cwd, commit)
    problems: list[str] = []
    with _locked(common):
        reviews = read_reviews(common)
        held = reviews_of(cwd, reviews, commit)
        current: Review | None = None
        if report is not None:
            current = _recorded(reviews, held, report, report_label(report, label))
            if commit not in current.commits:
                current.commits.append(commit)
            if tree not in current.trees:
                current.trees.append(tree)
            if not any(review is current for review in held):
                held.append(current)
        repos = ticket_repos(common, project) if given else ()
        for named, finding, value in given:
            try:
                review = _target(held, current, named, finding)
                review.findings[finding] = _checked(cwd, commit, value, repos)
            except ValueError as error:
                problems.append(f"{f'{named}/' if named else ''}{finding}: {error}")
        problems += [f"{name}: {why or 'no disposition'}"
                     for review in held for name, why in unsatisfied(cwd, review, commit)]
        if (not problems and _cover(held, commit, tree)) or changing:
            _write_reviews(common, reviews)
    if problems:
        raise LaneError(
            f"review stamp refused for {commit[:10]}:\n  " + "\n  ".join(problems)
            + f"\ngive each with `{project.command} stamp review {commit[:10]} --disposition LABEL/ID=fixed:<sha>|"
            "ticket:<url>|rejected:<reason>`"
        )
    if project.review_dispositions and not has_report(held, {tree}):
        raise LaneError(
            f"review stamp refused: [review] dispositions asks for the reviewer's report on {commit[:10]}; run "
            f"`{project.command} stamp review {commit[:10]} --report <file>`"
        )
    return held
