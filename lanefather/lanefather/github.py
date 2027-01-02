"""Tickets: the outcome a push names for each one, the release comments, and the read-only `lanefather tickets`.

The outcome grammar and its gate read commit messages only and never the network. `gh` runs for release comments and
for the report.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import datetime
import json
import os
import re
import shlex
import subprocess
from typing import Any, cast

from . import config, journal, state
from .errors import LaneError
from .gitops import commits, common_dir, git, main_checkout, resolve

# GitHub's closing words, each also with a colon (`Fixes: #5`).
_FIXES_WORD = r"\b(?:fix(?:es|ed)?|close[sd]?|resolve[sd]?)(?::\s*|\s+)"
_FIXES_RE = re.compile(
    rf"(?im){_FIXES_WORD}"
    r"(?:([A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100})?#([1-9]\d*))"
)
# `<scheme>://[user@]github.com/<owner>/<repo>` or `[user@]github.com:<owner>/<repo>`, also on a subdomain.
_ORIGIN_RE = re.compile(
    r"(?:[A-Za-z][A-Za-z0-9+.-]*://)?(?:[^/@]+@)?(?:[^/@:]+\.)?github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?"
)


_TICKET_RE = re.compile(r"#([1-9][0-9]*)(?!\w)")
_PREFIX_RE = re.compile(r"[\w./&-]*$")
_FIXES_BEFORE = re.compile(rf"(?i){_FIXES_WORD}$")
_REFS_BEFORE = re.compile(r"(?i)\brefs(?::\s*|\s+)$")
_PR_BEFORE = re.compile(r"(?i)\b(?:PRs?|pull\s+requests?)\s+$")
_COMMA_RE = re.compile(r"\s*,\s*")
_LOOK_BEHIND = 200  # longer than any keyword or owner/name before a number; keeps a long line linear
_TASK_RE = re.compile(r"(?m)^[ \t]*(?:[-*+]|[0-9]+[.)])[ \t]+\[([ xX])\](?=\s|$)")
_FENCE_RE = re.compile(r"([ \t]*)(`{3,}(?=[^`]*$)|~{3,})")
_CODE_SPAN_RE = re.compile(r"(?s)(?<!`)(`+)(?!`)(?:(?!\n[ \t]*\n).)*?(?<!`)\1(?!`)")
_IN_URL_RE = re.compile(r"://[^\s,;()<>\[\]\"'`]*$")
_FOREIGN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}")
_COLOR_DIGITS = (6, 8)  # `#333333`, `#10182880`: a CSS color, not a ticket, unless a keyword precedes it


def gh_command(project: config.Config | None = None) -> str:
    return (project or config.DEFAULT).env("GH") or "gh"


def origin_repo(common: str, env: Mapping[str, str] | None = None) -> str | None:
    origin = git(main_checkout(common), "remote", "get-url", "origin", check=False, env=env)
    found = _ORIGIN_RE.fullmatch(origin.strip())
    return found.group(1) if found else None


def repository(
    common: str,
    rule: config.Tickets | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    active_rule = rule or config.DEFAULT.tickets
    return active_rule.repo or origin_repo(common, env)


def run_gh(
    args: Sequence[str],
    *,
    project: config.Config | None = None,
    repo: str | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = 30.0,
) -> subprocess.CompletedProcess[str]:
    argv = [gh_command(project), *args]
    if repo:
        argv.extend(["--repo", repo])
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        env=dict(env) if env is not None else None,
        timeout=timeout,
    )


def fixed_issues(cwd: str, base: str, head: str, *, default_repo: str | None = None) -> list[tuple[str | None, str]]:
    """Return unique `(repo_or_none, number)` pairs referenced by `Fixes/Closes/Resolves #N` in `base..head`."""
    log = git(cwd, "log", "--format=%B", f"{base}..{head}", check=False)
    seen: set[tuple[str | None, str]] = set()
    found: list[tuple[str | None, str]] = []
    for match in _FIXES_RE.finditer(log):
        repo_part, number = match.group(1), match.group(2)
        if repo_part and default_repo and repo_part.lower() == default_repo.lower():
            repo_part = None
        key = (repo_part.lower() if repo_part else None, number)
        if key not in seen:
            seen.add(key)
            found.append((repo_part, number))
    return found


def _is_umbrella(repo_part: str | None, number: str, rule: config.Tickets, default_repo: str | None) -> bool:
    for entry in rule.umbrella:
        if "#" in entry:
            u_repo, u_num = entry.split("#", 1)
            target_repo = repo_part or default_repo or ""
            if u_num == number and u_repo.lower() == target_repo.lower():
                return True
        elif repo_part is None and entry == number:
            return True
    return False


def _blank(text: str) -> str:
    return re.sub(r"[^\n]", " ", text)


def without_fences(text: str) -> str:
    """`text` with its fenced code blocks blanked, every other character at its place (CommonMark's fence rules)."""
    lines: list[str] = []
    fence = ""
    indent = 0
    for line in text.split("\n"):
        if fence:
            bare = line.strip()
            deep = len(line) - len(line.lstrip()) > indent + 3
            closes = len(bare) >= len(fence) and not bare.strip(fence[0]) and not deep
            lines.append(_blank(line))
            fence = "" if closes else fence
        elif opened := _FENCE_RE.match(line):
            indent, fence = len(opened.group(1)), opened.group(2)
            lines.append(_blank(line))
        else:
            lines.append(line)
    return "\n".join(lines)


def _without_code(text: str) -> str:
    return _CODE_SPAN_RE.sub(lambda span: _blank(span.group()), without_fences(text))


def mentions(message: str, own: str | None = None) -> list[tuple[str, str]]:
    """Each ticket `message` names, in order: `("fixes" | "refs" | "bare", number)` for one of this repository, and
    `("foreign", "owner/other#N")` for one a closing word closes elsewhere.

    A closing word covers the one number after it, as on GitHub; `Refs` covers a comma-separated list. Pull requests
    (`PR #N`), URLs and other mentions of other trackers are left out; `own` (`owner/name`) is not another one. A
    keyword counts inside code too, since GitHub closes from there; a number without one does not.
    """
    found: list[tuple[str, str]] = []
    prose = _without_code(message)
    listed_to: int | None = None  # where the last item of a `Refs` list ends
    for match in _TICKET_RE.finditer(message):
        start = match.start()
        window = message[max(0, start - _LOOK_BEHIND):start]
        prefix_match = _PREFIX_RE.search(window)
        prefix = prefix_match.group() if prefix_match else ""
        named = not prefix or bool(own and prefix.lower() == own.lower())
        before = window[:len(window) - len(prefix)]
        in_list = listed_to is not None and bool(_COMMA_RE.fullmatch(message[listed_to:start - len(prefix)]))
        refs = in_list or bool(_REFS_BEFORE.search(before))
        listed_to = match.end() if refs else None
        closing = bool(_FIXES_BEFORE.search(before))
        number = match.group(1)
        if closing and not named and _FOREIGN_RE.fullmatch(prefix):
            found.append(("foreign", f"{prefix}#{number}"))
        elif named and (refs or closing):
            found.append(("refs" if refs else "fixes", number))
        elif (
            # `#5/#6` and `-#5` name a ticket; `docs/#5`, `other#5` and `&#39;` do not.
            (named or not (re.search(r"[^\W\d]|[0-9&]$", prefix)))
            and not _IN_URL_RE.search(window)
            and not _PR_BEFORE.search(before)
            and len(number) not in _COLOR_DIGITS
            and prose[start] == "#"
        ):
            found.append(("bare", number))
    return found


@dataclass(frozen=True)
class CommitMessage:
    sha: str
    time: datetime.datetime
    text: str


def commit_messages(
    cwd: str, base: str | None, head: str, env: Mapping[str, str] | None = None, *, without: Sequence[str] = (),
) -> list[CommitMessage]:
    """The commits of `base..head` (all of `head`'s history without a base) that no ref of `without` has."""
    span = f"{base}..{head}" if base else head
    proc = subprocess.run(
        ["git", "log", "--no-show-signature", "--no-color", "--format=%H %cI%n%B%x00", "--end-of-options", span,
         *(f"^{ref}" for ref in without), "--"],
        cwd=cwd, env=dict(env) if env is not None else None, capture_output=True,
    )
    if proc.returncode:
        raise LaneError(f"cannot read the commits of {span}: {proc.stderr.decode('utf-8', 'replace').strip()}")
    found: list[CommitMessage] = []
    for entry in proc.stdout.decode("utf-8", "replace").split("\0"):
        header, _, text = entry.lstrip("\n").partition("\n")
        if header:
            sha, _, time = header.partition(" ")
            found.append(CommitMessage(sha, datetime.datetime.fromisoformat(time), text))
    return found


def _commit_map() -> dict[str, list[CommitMessage]]:
    return {}


@dataclass(frozen=True)
class Outcomes:
    """The tickets a commit range names, each with the commits that name it so, newest first. `foreign` has those of
    other repositories it closes, as `owner/other#N`."""

    fixes: dict[str, list[CommitMessage]] = field(default_factory=_commit_map)
    refs: dict[str, list[CommitMessage]] = field(default_factory=_commit_map)
    bare: dict[str, list[CommitMessage]] = field(default_factory=_commit_map)
    foreign: dict[str, list[CommitMessage]] = field(default_factory=_commit_map)

    @property
    def unnamed(self) -> dict[str, list[CommitMessage]]:
        """The tickets without an outcome anywhere in the range."""
        return {n: found for n, found in self.bare.items() if n not in self.fixes and n not in self.refs}

    @property
    def open_refs(self) -> list[str]:
        """The tickets that stay open: `Fixes` wins over `Refs`."""
        return sorted((n for n in self.refs if n not in self.fixes), key=int)


def outcomes(messages: Sequence[CommitMessage], own: str | None) -> Outcomes:
    found = Outcomes()
    maps = {"fixes": found.fixes, "refs": found.refs, "bare": found.bare, "foreign": found.foreign}
    for commit in messages:
        for kind, number in dict.fromkeys(mentions(commit.text, own)):
            maps[kind].setdefault(number, []).append(commit)
    return found


def outcome_problem(found: Outcomes, rule: config.Tickets, own: str | None, span: str, default: str) -> str | None:
    """Why `found`, the outcomes of the push range `span`, does not say what happens to each ticket, and the remedy."""
    parts: list[str] = []
    unnamed = sorted(found.unnamed, key=int)
    if unnamed:
        counts = [len(found.unnamed[n]) for n in unnamed]
        named = [f"#{n} ({commits(c) if i == 0 else c})" for i, (n, c) in enumerate(zip(unnamed, counts, strict=True))]
        closable = [n for n in unnamed if not _is_umbrella(None, n, rule, own)]
        # One ticket is suggested as `Refs`: a remedy pasted unread must not close it.
        fixed = closable[0] if closable and len(unnamed) > 1 else None
        remedy = " ".join(f'-m "{"Fixes" if n == fixed else "Refs"} #{n}"' for n in unnamed)
        width = len(f"Fixes #{(closable or unnamed)[0]}")
        lines = [f"{span} mentions {', '.join(named)} without an outcome"]
        if closable:
            lines.append(f"  Fixes #{closable[0]}   done; closes when it reaches {default}")
        lines.append(f"  {f'Refs #{(closable or unnamed)[0]}':<{width}}   work or context; stays open")
        lines.append(f'  no rewrite needed: git commit --allow-empty -m "chore(tickets): outcomes" {remedy}')
        parts.append("\n".join(lines))
    closed = [(f"#{n}", found.fixes[n]) for n in sorted(found.fixes, key=int) if _is_umbrella(None, n, rule, own)]
    for ref, naming in sorted(found.foreign.items()):
        repo_part, _, number = ref.partition("#")
        if _is_umbrella(repo_part, number, rule, own):
            closed.append((ref, naming))
    for ref, naming in closed:
        shas = ", ".join(commit.sha[:10] for commit in naming)
        parts.append(
            f"{span} says Fixes {ref} ({shas}), but {ref} is an umbrella ticket and stays open\n"
            f"  reword to Refs {ref}: GitHub closes it when that commit reaches {default}, later commits or not"
            f"\n  or, when the umbrella itself is done, drop {ref} from [tickets] umbrella"
        )
    return "\n".join(parts) or None


def default_branch(cwd: str, remote: str = "origin", env: Mapping[str, str] | None = None) -> str | None:
    """The remote's default branch as last fetched (`refs/remotes/<remote>/HEAD`), or None when it is not known."""
    prefix = f"refs/remotes/{remote}/"
    ref = git(cwd, "symbolic-ref", "--quiet", prefix + "HEAD", check=False, env=env)
    return ref.removeprefix(prefix) if ref.startswith(prefix) else None


def outcome_summary(found: Outcomes, default: str | None, *, reached: bool) -> str | None:
    """One line on what a finished push does to its tickets; `reached` when it moved the default branch."""
    parts: list[str] = []
    closes = " ".join(f"#{n}" for n in sorted(found.fixes, key=int))
    if closes:
        parts.append(f"closes {closes} ({default})" if reached
                     else f"closes when {default or 'the default branch'} receives it: {closes}")
    if found.open_refs:
        parts.append(f"stays open {' '.join(f'#{n}' for n in found.open_refs)}: comment what remains")
    return "tickets: " + " · ".join(parts) if parts else None


def release_comments(
    store: state.Store,
    cwd: str,
    common: str,
    base: str,
    head: str,
    version: str | None = None,
    *,
    rule: config.Tickets,
) -> int:
    """Comment on each issue fixed in `base..head` when `rule` has `release_comment = true`."""
    if not rule.release_comment:
        return 0
    repo = repository(common, rule)
    issues = [
        (r, n) for r, n in fixed_issues(cwd, base, head, default_repo=repo)
        if not _is_umbrella(r, n, rule, repo)
    ]
    if not issues:
        return 0
    what = f"release {version or head[:10]}"
    if not repo:
        print(f"lane: warning: {what}: no GitHub repository configured for release comments")
        return 0
    link = f"[`{head[:10]}`](https://github.com/{repo}/commit/{head})"
    body = f"Released in `{version}` ({link})." if version else f"Shipped to the default branch as {link}."
    commented = 0
    problems: list[str] = []
    refs: list[str] = []
    for repo_part, number in issues:
        target = repo_part or repo
        ref = f"{repo_part}#{number}" if repo_part else f"#{number}"
        refs.append(ref)
        proc = run_gh(["issue", "comment", number, "--body", body], project=store.project, repo=target)
        if proc.returncode != 0:
            problems.append(f"{ref}: {(proc.stderr or proc.stdout).strip() or f'exit {proc.returncode}'}")
        else:
            commented += 1
    journal.ledger(
        f"tickets {what}: commented {commented} of {len(issues)} fixed issues ({', '.join(refs)}) in {repo}",
        kind="ticket.release_commented",
        subject={"type": "commit", "id": head},
        details={"version": version, "issues": refs, "commented": commented, "repository": repo},
        store=store,
    )
    print(f"lane: {what}: commented on {commented} of {len(issues)} issues it fixes ({', '.join(refs)})")
    for problem in problems:
        print(f"lane: warning: {problem}")
    return commented


def shipped(args: Any, store: state.Store) -> int:
    """CLI handler for `lanefather shipped <version> --since REF [--head REF]`."""
    cwd = os.getcwd()
    if not store.project.tickets.release_comment:
        print(f"lane: [tickets] release_comment is off in {config.CONFIG_NAME}; nothing to comment")
        return 0
    head = git(cwd, "rev-parse", "--verify", args.head + "^{commit}")
    base = git(cwd, "rev-parse", "--verify", args.since + "^{commit}")
    release_comments(store, cwd, common_dir(cwd), base, head, args.version, rule=store.project.tickets)
    return 0


_ISSUES_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef { name }
    issues(states: OPEN, first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number title url body lastEditedAt
        labels(first: 100) { nodes { name } }
        comments(last: 1) { nodes { createdAt } }
        timelineItems(last: 1, itemTypes: [REOPENED_EVENT]) { nodes { ... on ReopenedEvent { createdAt } } }
      }
    }
  }
}
"""
SIGNALS = {
    "fixed_but_open": True,
    "refs_without_note": True,
    "missing_checklist": True,
    "checklist_complete_but_open": True,
    "waiting_for_release": False,  # information: the next release closes it
}


@dataclass(frozen=True)
class Issue:
    """An open issue, as far as the report needs it."""

    number: str
    title: str
    url: str
    body: str
    labels: tuple[str, ...]
    noted: datetime.datetime | None  # the latest comment or body edit
    reopened: datetime.datetime | None


@dataclass(frozen=True)
class Finding:
    signal: str
    issue: Issue
    detail: str
    command: str
    commit: str | None = None

    def as_json(self) -> dict[str, Any]:
        return {"signal": self.signal, "fails": SIGNALS[self.signal], "number": int(self.issue.number),
                "title": self.issue.title, "url": self.issue.url, "detail": self.detail, "commit": self.commit,
                "command": self.command}


class _BadAnswer(Exception):
    """A GitHub answer without the shape the query asks for."""


def _get(table: Any, key: str, *kinds: type) -> Any:
    """`table[key]` when it is one of `kinds`; anything else is refused, not coerced."""
    value: Any = cast(dict[str, Any], table).get(key) if isinstance(table, dict) else None
    if not isinstance(value, kinds) or (isinstance(value, bool) and bool not in kinds):
        raise _BadAnswer(key)
    return value


def _time(table: Any, key: str) -> datetime.datetime | None:
    value = _get(table, key, str, type(None))
    if value is None:
        return None
    try:
        found = datetime.datetime.fromisoformat(value)
    except ValueError:
        raise _BadAnswer(key) from None
    if found.tzinfo is None:
        raise _BadAnswer(key)
    return found


def _latest(table: Any, key: str) -> datetime.datetime | None:
    nodes = cast(list[Any], _get(_get(table, key, dict), "nodes", list))
    return max((time for node in nodes if (time := _time(node, "createdAt"))), default=None)


def _issue(node: Any) -> Issue:
    noted = [time for time in (_time(node, "lastEditedAt"), _latest(node, "comments")) if time]
    return Issue(
        number=str(_get(node, "number", int)),
        title="".join(c for c in _get(node, "title", str) if c.isprintable()),
        url=_get(node, "url", str),
        body=_get(node, "body", str),
        labels=tuple(_get(label, "name", str) for label in _get(_get(node, "labels", dict), "nodes", list)),
        noted=max(noted, default=None),
        reopened=_latest(node, "timelineItems"),
    )


def open_issues(repo: str, project: config.Config) -> tuple[str | None, list[Issue]]:
    """The default branch and every open issue of `repo`, read through `gh api graphql`."""
    owner, _, name = repo.partition("/")
    issues: list[Issue] = []
    cursor: str | None = None
    while True:
        args = ["api", "graphql", "-f", f"query={_ISSUES_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}"]
        if cursor:
            args += ["-f", f"cursor={cursor}"]
        try:
            proc = run_gh(args, project=project)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise LaneError(f"tickets: cannot read the issues of {repo}: {error}") from None
        if proc.returncode:
            why = (proc.stderr or proc.stdout).strip() or f"gh exited {proc.returncode}"
            raise LaneError(f"tickets: cannot read the issues of {repo}: {why}")
        try:
            found = _get(_get(json.loads(proc.stdout), "data", dict), "repository", dict)
            ref = _get(found, "defaultBranchRef", dict, type(None))
            page = _get(found, "issues", dict)
            issues += [_issue(node) for node in _get(page, "nodes", list)]
            info = _get(page, "pageInfo", dict)
            following = _get(info, "endCursor", str) if _get(info, "hasNextPage", bool) else None
            default = _get(ref, "name", str) if ref is not None else None
        except json.JSONDecodeError:
            raise LaneError(f"tickets: gh answered no JSON for {repo}") from None
        except _BadAnswer as error:
            raise LaneError(f"tickets: gh answered an unexpected {error} for {repo}") from None
        if following is None or following == cursor:
            return default, issues
        cursor = following


def checklist(body: str) -> tuple[int, int]:
    """The checked and all items of a body's Markdown task list, outside code fences."""
    marks = _TASK_RE.findall(without_fences(body.replace("\r\n", "\n")))
    return sum(mark != " " for mark in marks), len(marks)


def _gh(repo: str, *args: str) -> str:
    return shlex.join(["gh", "issue", *args, "--repo", repo])


def _standing_fix(named: Outcomes, issue: Issue) -> CommitMessage | None:
    """The latest commit that says `Fixes` for `issue`, unless the issue was reopened after it."""
    commit = max(named.fixes.get(issue.number, ()), key=lambda commit: commit.time, default=None)
    return None if commit and issue.reopened and issue.reopened >= commit.time else commit


def findings(
    issues: Sequence[Issue],
    on_default: Outcomes,
    on_everyday: Outcomes,
    rule: config.Tickets,
    repo: str,
    *,
    default: str,
    everyday: str,
) -> list[Finding]:
    """What commits and open issues disagree on. An issue reopened after its `Fixes` commit is open on purpose, and an
    umbrella ticket is never closed by one."""
    found: list[Finding] = []
    for issue in sorted(issues, key=lambda issue: int(issue.number)):
        number = issue.number
        umbrella = _is_umbrella(None, number, rule, repo)
        landed = None if umbrella else _standing_fix(on_default, issue)
        waiting = None if umbrella or landed else _standing_fix(on_everyday, issue)
        if landed:
            sha = landed.sha[:10]
            found.append(Finding(
                "fixed_but_open", issue, f"{sha} on {default} says Fixes #{number}, but it is open",
                _gh(repo, "close", number, "--comment", f"Fixed by {landed.sha} on {default}."), landed.sha,
            ))
        elif waiting:
            found.append(Finding(
                "waiting_for_release", issue, f"{waiting.sha[:10]} on {everyday} closes it when {default} receives it",
                _gh(repo, "view", number, "--comments"), waiting.sha,
            ))
        else:
            latest = max(on_everyday.refs.get(number, ()), key=lambda commit: commit.time, default=None)
            if latest and not (issue.noted and issue.noted >= latest.time):
                found.append(Finding(
                    "refs_without_note", issue,
                    f"{latest.sha[:10]} on {everyday} says Refs #{number}, and nothing since says what remains",
                    _gh(repo, "comment", number, "--body", f"Landed in {latest.sha}. Remains: <what remains>"),
                    latest.sha,
                ))
        checked, items = checklist(issue.body)
        fixed = landed or waiting  # its `Fixes` closes it: the finding above is the one to settle
        if not items and (umbrella or ("audit" in issue.labels and not fixed)):
            why = "an umbrella ticket" if umbrella else "labelled audit"
            # Edit only after a good read: a failed one would replace the whole body.
            read = _gh(repo, "view", number, "--json", "body", "--jq", ".body")
            found.append(Finding(
                "missing_checklist", issue, f"it is {why} without a task list",
                f"body=$({read}) && {_gh(repo, 'edit', number)} --body \"$body\"$'\\n\\n- [ ] <first open item>'",
            ))
        elif items and checked == items and not fixed:
            found.append(Finding(
                "checklist_complete_but_open", issue, f"all {items} checklist items are done, but it is open",
                _gh(repo, "close", number, "--comment", "Every checklist item is done."),
            ))
    order = list(SIGNALS)
    return sorted(found, key=lambda item: order.index(item.signal))


def tickets(args: Any, store: state.Store) -> int:
    """CLI handler for `lanefather tickets [--check] [--json]`: reads commits and issues, changes neither."""
    cwd, project = os.getcwd(), store.project
    rule = project.tickets
    repo = repository(common_dir(cwd), rule)
    if not repo:
        raise LaneError(f"tickets: origin is no GitHub repository; set [tickets] repo in {config.CONFIG_NAME}")
    answered, issues = open_issues(repo, project)
    default = answered or default_branch(cwd)  # the local origin/HEAD outlives a changed default branch
    if not default:
        raise LaneError(f"tickets: {repo} has no default branch")
    everyday = project.promoted[0]
    named: dict[str, Outcomes] = {}
    for branch in dict.fromkeys((default, everyday)):
        tip = resolve(cwd, f"refs/remotes/origin/{branch}")
        if not tip:
            raise LaneError(f"tickets: origin/{branch} is not here; run `git fetch origin` first")
        named[branch] = outcomes(commit_messages(cwd, None, tip), repo)
    found = findings(issues, named[default], named[everyday], rule, repo, default=default, everyday=everyday)
    failing = [item for item in found if SIGNALS[item.signal]]
    if args.json:
        print(json.dumps({
            "v": 1, "repository": repo, "default_branch": default, "everyday_branch": everyday,
            "ok": not failing, "findings": [item.as_json() for item in found],
        }, sort_keys=True))
    else:
        for item in found:
            print(f"{item.signal}  #{item.issue.number} {item.issue.title}\n  {item.detail}\n  {item.command}")
        print(f"tickets: {repo}: {len(failing)} to settle, {len(found) - len(failing)} waiting for a release, "
              f"{len(issues)} open")
    return 1 if args.check and failing else 0
