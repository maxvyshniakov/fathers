"""Minimal GitHub CLI (`gh`) adapter for `lanefather shipped` release comments."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
import re
import subprocess
from typing import Any

from . import config, journal, state
from .gitops import common_dir, git, main_checkout

_FIXES_RE = re.compile(
    r"(?im)\b(?:fix(?:es|ed)?|close[sd]?|resolve[sd]?)\s+"
    r"(?:([A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100})?#([1-9]\d*))"
)
# `<scheme>://[user@]github.com/<owner>/<repo>` or `[user@]github.com:<owner>/<repo>`, also on a subdomain.
_ORIGIN_RE = re.compile(
    r"(?:[A-Za-z][A-Za-z0-9+.-]*://)?(?:[^/@]+@)?(?:[^/@:]+\.)?github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?"
)


def gh_command(project: config.Config | None = None) -> str:
    return (project or config.DEFAULT).env("GH") or "gh"


def origin_repo(common: str) -> str | None:
    origin = git(main_checkout(common), "remote", "get-url", "origin", check=False)
    found = _ORIGIN_RE.fullmatch(origin.strip())
    return found.group(1) if found else None


def repository(common: str, rule: config.Tickets | None = None) -> str | None:
    active_rule = rule or config.DEFAULT.tickets
    return active_rule.repo or origin_repo(common)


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


def release_comments(
    store: state.Store,
    cwd: str,
    common: str,
    base: str,
    head: str,
    version: str | None = None,
) -> int:
    """Comment on each issue fixed in `base..head` when `[tickets] release_comment = true`."""
    rule = store.project.tickets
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
    release_comments(store, cwd, common_dir(cwd), base, head, args.version)
    return 0
