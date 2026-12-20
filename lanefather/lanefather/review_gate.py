"""The review gate (fathers#109, #74, #252): `gate_report`, `review_refusals`, `covering_batch_review`, `findings`."""
from __future__ import annotations

from collections.abc import Sequence
import json
import os
from typing import Any, cast

from . import config, journal, review_class, review_record, scope, state
from .errors import LaneError
from .gitops import common_dir, git, git_ok, main_checkout
from .state import Record


def finding_line(record: Record, finding: dict[str, Any], *, prog: str = "lanefather") -> str:
    """A finding and the two commands that mark it (fathers#109)."""
    lane_id, n = record["id"], finding.get("n")
    where = ""
    raw_file = finding.get("file")
    if isinstance(raw_file, str) and raw_file:
        raw_line = finding.get("line")
        line_part = f":{raw_line}" if isinstance(raw_line, int) and not isinstance(raw_line, bool) else ""
        where = f" {raw_file}{line_part}"
    sev = finding.get("severity") if isinstance(finding.get("severity"), str) else "P2"
    title = finding.get("title") if isinstance(finding.get("title"), str) else ""
    return (f"lane {lane_id} ({scope.display_ticket(record['ticket'])}): finding #{n} {sev}"
            f"{where} {title}: {prog} review {lane_id} --mark {n} fixed:<merge> | "
            f"{prog} review {lane_id} --mark {n} rejected:<reason>")


def _batch_finding_line(batch_label: str, tip: str, finding: dict[str, Any], *, prog: str = "lanefather") -> str:
    n = finding.get("n")
    where = ""
    raw_file = finding.get("file")
    if isinstance(raw_file, str) and raw_file:
        raw_line = finding.get("line")
        line_part = f":{raw_line}" if isinstance(raw_line, int) and not isinstance(raw_line, bool) else ""
        where = f" {raw_file}{line_part}"
    sev = finding.get("severity") if isinstance(finding.get("severity"), str) else "P2"
    title = finding.get("title") if isinstance(finding.get("title"), str) else ""
    return (
        f"batch review {batch_label}: finding #{n} {sev}{where} "
        f"{title}: {prog} review --overall {tip[:10]} --mark {n} fixed:<merge> | "
        f"{prog} review --overall {tip[:10]} --mark {n} rejected:<reason>"
    )


def _batch_verdict_rank(verdict: review_record.ReviewVerdict) -> int:
    if isinstance(verdict, review_record.Complete):
        return 5
    if isinstance(verdict, review_record.Unmarked):
        return 4
    if isinstance(verdict, review_record.PartialPanel):
        return 3
    if isinstance(verdict, review_record.Running):
        return 2
    if isinstance(verdict, review_record.Died):
        return 1
    return 0


def _batch_timestamp(rev: review_record.ReviewRecord) -> str:
    if rev.raw is None:
        return ""
    for key in ("finished", "started"):
        val = rev.raw.get(key)
        if isinstance(val, str):
            return val
    return ""


def _batch_covers_lane(cwd: str, merge: str, prev_sha: str, b_base: str, b_tip: str) -> bool:
    """Verify `b_base..b_tip` actually encloses the lane's merge (strictly after `b_base`, with `b_base` an ancestor
    of the lane's pre-merge commit `prev_sha`)."""
    if not b_base or not prev_sha:
        return False
    return (
        git_ok(cwd, "merge-base", "--is-ancestor", merge, b_tip)
        and not git_ok(cwd, "merge-base", "--is-ancestor", merge, b_base)
        and git_ok(cwd, "merge-base", "--is-ancestor", b_base, prev_sha)
    )


def _batch_coverages(
    store: state.Store, cwd: str, sha: str | None = None
) -> dict[str, list[tuple[review_record.ReviewRecord, str, str]]]:
    """Map lane id -> list of `(overall_review, base, tip)` ordered best-verdict-first (fathers#252)."""
    by_lane: dict[str, list[tuple[review_record.ReviewRecord, str, str]]] = {}
    for rev in review_record.ReviewRecord.all(store):
        raw = rev.raw
        if not raw or raw.get("kind") != "overall":
            continue
        raw_covers: Any = raw.get("covers")
        if not isinstance(raw_covers, list) or not raw_covers:
            continue
        raw_tip = raw.get("tip") if isinstance(raw.get("tip"), str) else raw.get("sha")
        if not isinstance(raw_tip, str) or not raw_tip:
            continue
        if sha is not None and not git_ok(cwd, "merge-base", "--is-ancestor", raw_tip, sha):
            continue
        raw_base = raw.get("base")
        batch_base = raw_base if isinstance(raw_base, str) else ""
        for item in cast(list[Any], raw_covers):
            if isinstance(item, str) and item:
                by_lane.setdefault(item, []).append((rev, batch_base, raw_tip))
    for entries in by_lane.values():
        entries.sort(key=lambda item: (_batch_verdict_rank(item[0].verdict), _batch_timestamp(item[0])), reverse=True)
    return by_lane


def covering_batch_review(store: state.Store, record: Record) -> review_record.ReviewRecord | None:
    """Return a batch review covering a landed `record` (if any), for `done --finished` (fathers#252)."""
    raw_landed: Any = record.get("landed")
    if not isinstance(raw_landed, dict):
        return None
    landed_info = cast(dict[str, Any], raw_landed)
    merge = landed_info.get("merge")
    prev_sha = landed_info.get("previous")
    common = record.get("common_dir")
    if not isinstance(merge, str) or not merge or not isinstance(prev_sha, str) or not prev_sha:
        return None
    if not isinstance(common, str) or not common or not os.path.isdir(common):
        return None
    cwd = main_checkout(common)
    lane_id = str(record["id"])
    batches = _batch_coverages(store, cwd, sha=None)
    for b_rev, b_base, b_tip in batches.get(lane_id, ()):
        if _batch_covers_lane(cwd, merge, prev_sha, b_base, b_tip):
            return b_rev
    return None


def _lane_effective_class(record: Record) -> str | None:
    raw_landed: Any = record.get("landed")
    if isinstance(raw_landed, dict):
        raw_cls = cast(dict[str, Any], raw_landed).get("review_class")
        if isinstance(raw_cls, str) and raw_cls in review_class.CLASS_RANK:
            return raw_cls
    return review_class.declared_class(record)


def shipped_ref(cwd: str, project: config.Config = config.DEFAULT, remote: str = "origin") -> str | None:
    """The remote tip of the final promoted branch (e.g. `origin/main`), or None when absent."""
    if not project.promoted:
        return None
    branch = project.promoted[-1]
    return (
        git(cwd, "rev-parse", "--verify", "--quiet", f"refs/remotes/{remote}/{branch}^{{commit}}", check=False)
        or None
    )


def is_shipped(cwd: str, record: Record, shipped: str | None) -> bool:
    """True when `record` has a landed merge commit that is already an ancestor of `shipped` (`origin/main`)."""
    if not shipped:
        return False
    raw_landed: Any = record.get("landed")
    if not isinstance(raw_landed, dict):
        return False
    merge = cast(dict[str, Any], raw_landed).get("merge")
    if not isinstance(merge, str) or not merge:
        return False
    return git_ok(cwd, "merge-base", "--is-ancestor", merge, shipped)



def _collect_audit_alerts(store: state.Store, common: str) -> list[dict[str, Any]]:
    """Collect unmarked P0/P1 audit findings across landed lanes of `common` (fathers#252)."""
    common = os.path.realpath(common)
    alerts: list[dict[str, Any]] = []
    seen: set[tuple[str, Any]] = set()
    for record in store.lanes():
        if record.get("common_dir") != common:
            continue
        lane_id = str(record["id"])
        audit_rev = review_record.ReviewRecord.load(
            store, review_class.audit_label(lane_id), record=record,
        )
        if not audit_rev.has_finished_receipt:
            continue
        raw = audit_rev.raw or {}
        raw_cls = raw.get("review_class")
        cls = raw_cls if isinstance(raw_cls, str) and raw_cls in review_class.CLASS_RANK else (
            _lane_effective_class(record) or "none"
        )
        raw_why = raw.get("review_reason")
        reason = raw_why if isinstance(raw_why, str) and raw_why else "no review required"
        ticket_ref = scope.display_ticket(record["ticket"])
        for finding in audit_rev.findings:
            if isinstance(finding.get("mark"), dict):
                continue
            sev = finding.get("severity") if isinstance(finding.get("severity"), str) else ""
            if sev not in review_class.AUDIT_SEVERITIES:
                continue
            key = (lane_id, finding.get("n"))
            if key in seen:
                continue
            seen.add(key)
            title = finding.get("title") if isinstance(finding.get("title"), str) else ""
            alerts.append({
                "lane": lane_id,
                "ticket": record["ticket"],
                "review_class": cls,
                "reason": reason,
                "n": finding.get("n"),
                "severity": sev,
                "title": title,
                "text": (
                    f"lane {lane_id} ({ticket_ref}, allowed through by review class {cls!r}: {reason}) "
                    f"has {sev} audit finding #{finding.get('n')}: {title}"
                ),
            })
    return alerts


# Tiny non-lane housekeeping edits (outside steering/oracle/double surfaces) pass without an overall review;
# larger non-lane changes (e.g. `iterate` checkpoints) require `lanefather review --overall --record`.
DIRECT_EXEMPT_MAX_LINES = 30
DIRECT_EXEMPT_MAX_FILES = 3


def _overall_covers_non_lane(
    cwd: str, base: str, sha: str, rev: review_record.ReviewRecord, raw_base: str, raw_tip: str
) -> bool:
    """Whether an `--overall` review of `raw_base..raw_tip` covers non-lane commits `base..sha`.

    Covers `base..sha` when `raw_base` is at or before `base`, `raw_tip` is an ancestor of `sha`, and either
    `raw_tip` matches `sha` (commit or tree) or every trailing commit in `raw_tip..sha` is directly named by a
    `fixed:<commit>` mark on that review that strictly advances past `raw_tip` and lies in `sha`.
    """
    if not raw_tip or not raw_base:
        return False
    if not git_ok(cwd, "merge-base", "--is-ancestor", raw_base, base):
        return False
    if not git_ok(cwd, "merge-base", "--is-ancestor", raw_tip, sha):
        return False
    if raw_tip == sha:
        return True
    raw_tip_tree = git(cwd, "rev-parse", "--verify", "--quiet", f"{raw_tip}^{{tree}}", check=False)
    sha_tree = git(cwd, "rev-parse", "--verify", "--quiet", f"{sha}^{{tree}}", check=False)
    if raw_tip_tree and raw_tip_tree == sha_tree:
        return True
    fix_commits: set[str] = set()
    for finding in rev.findings:
        raw_mark: Any = finding.get("mark")
        if not isinstance(raw_mark, dict):
            continue
        mark_dict = cast(dict[str, Any], raw_mark)
        if mark_dict.get("kind") != "fixed":
            continue
        raw_merge: Any = mark_dict.get("merge")
        if isinstance(raw_merge, str) and raw_merge:
            resolved = git(cwd, "rev-parse", "--verify", "--quiet", f"{raw_merge}^{{commit}}", check=False)
            if (
                resolved
                and resolved != raw_tip
                and git_ok(cwd, "merge-base", "--is-ancestor", raw_tip, resolved)
                and git_ok(cwd, "merge-base", "--is-ancestor", resolved, sha)
            ):
                fix_commits.add(resolved)
    if not fix_commits:
        return False
    trailing = git(cwd, "rev-list", f"{raw_tip}..{sha}", check=False).split()
    return bool(trailing) and all(commit in fix_commits for commit in trailing)


def _find_covering_overalls(
    store: state.Store, cwd: str, base: str, sha: str
) -> list[tuple[review_record.ReviewRecord, str]]:
    """All full-diff `--overall` reviews covering non-lane commits `base..sha`, newest first."""
    candidates: list[tuple[review_record.ReviewRecord, str]] = []
    for rev in review_record.ReviewRecord.all(store):
        raw = rev.raw
        if not raw or raw.get("kind") != "overall" or rev.is_recovered:
            continue
        if raw.get("paths") or raw.get("area"):
            continue
        raw_tip = raw.get("tip") if isinstance(raw.get("tip"), str) else raw.get("sha")
        raw_base = raw.get("base")
        if not isinstance(raw_tip, str) or not isinstance(raw_base, str):
            continue
        if _overall_covers_non_lane(cwd, base, sha, rev, raw_base, raw_tip):
            candidates.append((rev, raw_tip))
    candidates.sort(key=lambda item: (_batch_timestamp(item[0]), _batch_verdict_rank(item[0].verdict)), reverse=True)
    return candidates


def _commits_diff_stats(cwd: str, commits: Sequence[str]) -> review_class.DiffStats:
    """Aggregate diff stats across a list of standalone non-lane commits (each diffed against its first parent)."""
    paths_seen: dict[str, None] = {}
    lines = 0
    binary_files = 0
    for commit in commits:
        parent = git(cwd, "rev-parse", "--verify", "--quiet", f"{commit}^", check=False)
        if not parent:
            continue
        part = review_class.diff_stats(cwd, parent, commit)
        for p in part.paths:
            paths_seen[p] = None
        lines += part.lines
        binary_files += part.binary_files
    all_paths = tuple(paths_seen.keys())
    return review_class.DiffStats(paths=all_paths, files=len(all_paths), lines=lines, binary_files=binary_files)


def _is_sync_merge(cwd: str, commit: str, base: str) -> bool:
    """Whether `commit` is a merge whose non-first parents are all already in `base` (e.g. `git merge origin/dev`)."""
    line = git(cwd, "rev-list", "--parents", "-n", "1", commit, check=False)
    parts = line.split()
    if len(parts) < 3:
        return False
    return all(git_ok(cwd, "merge-base", "--is-ancestor", parent, base) for parent in parts[2:])


def gate_report(store: state.Store, cwd: str, common: str, sha: str,
                since: str | None = None) -> dict[str, Any]:
    """The reviews of the lanes landed in the SHA and not in `since` (local dev by default), as the batch gate,
    promote and a publish read them (#570, fathers#109, fathers#252):
    {v, sha, since, blocks, unfinished, blocking, reported, unknown, exempt_lanes, audit_alerts}."""
    promoted = store.project.promoted
    common = os.path.realpath(common)
    base = (since or git(cwd, "rev-parse", "--verify", "--quiet", f"refs/heads/{promoted[0]}^{{commit}}", check=False)
            or None)
    shipped = None if since is not None else shipped_ref(cwd, store.project)
    blocks = store.project.review_blocks
    report: dict[str, Any] = {
        "v": 1, "sha": sha, "since": base, "blocks": list(blocks), "unfinished": [],
        "blocking": [], "reported": [], "unknown": [],
        "exempt_lanes": [], "audit_alerts": _collect_audit_alerts(store, common),
    }
    batches = _batch_coverages(store, cwd, sha)
    reported_batches: set[str] = set()
    known = 0
    known_merges: set[str] = set()
    known_lane_fix_commits: set[str] = set()
    for record in store.lanes():
        raw_landed: Any = record.get("landed")
        landed_info = cast(dict[str, Any], raw_landed) if isinstance(raw_landed, dict) else {}
        raw_merge = landed_info.get("merge")
        merge = raw_merge if isinstance(raw_merge, str) else ""
        if not merge or record.get("common_dir") != common:
            continue
        if not git_ok(cwd, "merge-base", "--is-ancestor", merge, sha):
            continue
        if base and git_ok(cwd, "merge-base", "--is-ancestor", merge, base):
            continue
        known += 1
        known_merges.add(merge)
        if shipped and git_ok(cwd, "merge-base", "--is-ancestor", merge, shipped):
            continue
        lane_id = str(record["id"])
        ticket_ref = scope.display_ticket(record["ticket"])
        raw_prev = landed_info.get("previous")
        prev_sha = raw_prev if isinstance(raw_prev, str) else ""
        eff_cls = _lane_effective_class(record)
        ex = review_class.exemption(record, store)
        if ex is not None and ex.kind != "fix":
            report["exempt_lanes"].append({
                "lane": lane_id,
                "ticket": record["ticket"],
                "review_class": ex.review_class,
                "reason": ex.reason,
                "merge": merge,
            })
        rev = review_record.ReviewRecord.load(store, lane_id, record=record)
        verdict = rev.verdict
        _, words = rev.summary(prog=store.prog)
        if isinstance(verdict, review_record.Exempt) or (
            isinstance(verdict, review_record.Absent) and ex is not None
        ):
            continue
        if isinstance(
            verdict,
            (review_record.Absent, review_record.Failed, review_record.Died),
        ) and lane_id in batches:
            covering = next(
                (
                    (b_rev, b_base, b_tip)
                    for b_rev, b_base, b_tip in batches[lane_id]
                    if _batch_covers_lane(cwd, merge, prev_sha, b_base, b_tip)
                ),
                None,
            )
            if covering is not None:
                b_rev, _, b_tip = covering
                if eff_cls == "double" and b_rev.has_finished_receipt:
                    double_err = review_class.double_review_problem(b_rev.raw, label=lane_id, prog=store.prog)
                    if double_err is not None:
                        report["unfinished"].append({
                            "lane": lane_id, "ticket": record["ticket"], "batch": b_rev.label,
                            "text": f"lane {lane_id} ({ticket_ref}): batch review {b_rev.label}: {double_err}",
                        })
                if b_rev.label not in reported_batches:
                    reported_batches.add(b_rev.label)
                    b_verdict = b_rev.verdict
                    _, b_words = b_rev.summary(prog=store.prog)
                    if isinstance(
                        b_verdict,
                        (review_record.Absent, review_record.Running, review_record.Died, review_record.Failed),
                    ):
                        report["unfinished"].append({
                            "lane": lane_id, "ticket": record["ticket"], "batch": b_rev.label,
                            "text": f"batch review {b_rev.label} (covering {lane_id}): {b_words}",
                        })
                    else:
                        if isinstance(b_verdict, review_record.PartialPanel):
                            report["unfinished"].append({
                                "lane": lane_id, "ticket": record["ticket"], "batch": b_rev.label,
                                "text": f"batch review {b_rev.label} (covering {lane_id}): {b_words}",
                            })
                        for finding in b_rev.findings:
                            raw_mark: Any = finding.get("mark")
                            mark = cast(dict[str, Any], raw_mark) if isinstance(raw_mark, dict) else {}
                            sev = finding.get("severity") if isinstance(finding.get("severity"), str) else "P2"
                            title = finding.get("title") if isinstance(finding.get("title"), str) else ""
                            entry = {
                                "lane": lane_id, "ticket": record["ticket"], "batch": b_rev.label,
                                "n": finding.get("n"), "severity": sev,
                                "title": title, "file": finding.get("file"),
                                "line": finding.get("line"),
                                "text": _batch_finding_line(b_rev.label, b_tip, finding, prog=store.prog),
                            }
                            held = review_class.blocks_gate(sev, blocks)
                            raw_fix_merge = mark.get("merge")
                            fix_merge = raw_fix_merge if isinstance(raw_fix_merge, str) else ""
                            if not mark:
                                report["blocking" if held else "reported"].append(entry)
                            elif mark.get("kind") == "fixed":
                                resolved_fix = (
                                    git(cwd, "rev-parse", "--verify", "--quiet", f"{fix_merge}^{{commit}}", check=False)
                                    if fix_merge
                                    else ""
                                )
                                if not resolved_fix or not git_ok(
                                    cwd, "merge-base", "--is-ancestor", resolved_fix, sha
                                ):
                                    report["blocking" if held else "reported"].append(dict(entry, text=(
                                        f"batch review {b_rev.label}: finding #{finding.get('n')} "
                                        f"is marked fixed by {fix_merge[:10]}, which is not in {sha[:10]}"
                                    )))
                                else:
                                    known_lane_fix_commits.add(resolved_fix)
                continue
        if isinstance(
            verdict,
            (review_record.Absent, review_record.Running, review_record.Died, review_record.Failed),
        ):
            hint = (
                f" (or recover historical evidence: {store.prog} review {lane_id} --recover)"
                if not isinstance(verdict, review_record.Running)
                else ""
            )
            report["unfinished"].append({"lane": record["id"], "ticket": record["ticket"],
                                         "text": f"lane {record['id']} ({ticket_ref}): {words}{hint}"})
            continue
        if isinstance(verdict, (review_record.PartialPanel, review_record.PartialEvidence, review_record.Stale)):
            report["unfinished"].append({"lane": record["id"], "ticket": record["ticket"],
                                         "text": f"lane {record['id']} ({ticket_ref}): {words}"})
            if isinstance(verdict, review_record.PartialEvidence):
                continue
        if eff_cls == "double":
            double_err = review_class.double_review_problem(rev.raw, label=lane_id, prog=store.prog)
            if double_err is not None:
                report["unfinished"].append({
                    "lane": record["id"], "ticket": record["ticket"],
                    "text": f"lane {record['id']} ({ticket_ref}): {double_err}",
                })
        for finding in verdict.findings:
            raw_mark = finding.get("mark")
            mark = cast(dict[str, Any], raw_mark) if isinstance(raw_mark, dict) else {}
            sev = finding.get("severity") if isinstance(finding.get("severity"), str) else "P2"
            title = finding.get("title") if isinstance(finding.get("title"), str) else ""
            entry = {"lane": record["id"], "ticket": record["ticket"], "n": finding.get("n"),
                     "severity": sev, "title": title,
                     "file": finding.get("file"), "line": finding.get("line"),
                     "text": finding_line(record, finding, prog=store.prog)}
            held = review_class.blocks_gate(sev, blocks)
            raw_fix_merge = mark.get("merge")
            fix_merge = raw_fix_merge if isinstance(raw_fix_merge, str) else ""
            if not mark:
                report["blocking" if held else "reported"].append(entry)
            elif mark.get("kind") == "fixed":
                resolved_fix = (
                    git(cwd, "rev-parse", "--verify", "--quiet", f"{fix_merge}^{{commit}}", check=False)
                    if fix_merge
                    else ""
                )
                if not resolved_fix or not git_ok(cwd, "merge-base", "--is-ancestor", resolved_fix, sha):
                    report["blocking" if held else "reported"].append(dict(entry, text=(
                        f"lane {record['id']} ({ticket_ref}): finding #{finding.get('n')} "
                        f"is marked fixed by {fix_merge[:10]}, which is not in {sha[:10]}")))
                else:
                    known_lane_fix_commits.add(resolved_fix)
    effective_base = base
    if (
        shipped
        and base
        and git_ok(cwd, "merge-base", "--is-ancestor", base, shipped)
        and git_ok(cwd, "merge-base", "--is-ancestor", shipped, sha)
    ):
        effective_base = shipped
    if not known:
        merges = git(cwd, "rev-list", "--merges", f"{base}..{sha}" if base else sha, check=False).split()
        report["unknown"] = [{"merge": m, "text": f"merge {m[:10]}: no lane state here knows it; run where the lanes' "
                                                  "state lives"} for m in merges[:20]]
    if (
        effective_base
        and effective_base != sha
        and not git_ok(cwd, "merge-base", "--is-ancestor", sha, effective_base)
        and not (shipped and git_ok(cwd, "merge-base", "--is-ancestor", sha, shipped))
    ):
        accounted = known_merges | known_lane_fix_commits
        first_parents = git(cwd, "rev-list", "--first-parent", f"{effective_base}..{sha}", check=False).split()
        uncovered = [
            commit
            for commit in first_parents
            if commit not in accounted and not _is_sync_merge(cwd, commit, effective_base)
        ]
        if uncovered:
            cover_base = (
                effective_base
                if not known
                else (git(cwd, "rev-parse", "--verify", "--quiet", f"{uncovered[-1]}^", check=False) or effective_base)
            )
            stats = (
                review_class.diff_stats(cwd, effective_base, sha)
                if not known
                else _commits_diff_stats(cwd, uncovered)
            )
            req = review_class.required_class(
                stats.paths,
                lines=stats.lines,
                files=stats.files,
                binary_files=stats.binary_files,
                project=store.project,
                root=cwd,
            )
            coverings = _find_covering_overalls(store, cwd, cover_base, sha)
            if coverings:
                report["unknown"] = []
                finished_coverings = [
                    (o_rev, o_tip)
                    for o_rev, o_tip in coverings
                    if isinstance(
                        o_rev.verdict,
                        (review_record.Complete, review_record.Unmarked, review_record.PartialPanel,
                         review_record.PartialEvidence),
                    )
                ]
                if not finished_coverings:
                    o_rev, _ = coverings[0]
                    _, o_words = o_rev.summary(prog=store.prog)
                    report["unfinished"].append({
                        "lane": None, "ticket": None, "batch": o_rev.label,
                        "text": f"overall review {o_rev.label}: {o_words}",
                    })
                else:
                    if req.min_class == "double":
                        double_problems = [
                            review_class.double_review_problem(o_rev.raw, label=o_rev.label, prog=store.prog)
                            for o_rev, _ in finished_coverings
                        ]
                        if all(err is not None for err in double_problems) and double_problems[0] is not None:
                            report["unfinished"].append({
                                "lane": None, "ticket": None, "batch": finished_coverings[0][0].label,
                                "text": f"overall review {finished_coverings[0][0].label}: {double_problems[0]}",
                            })
                    sha_tree = git(cwd, "rev-parse", "--verify", "--quiet", f"{sha}^{{tree}}", check=False)
                    for o_rev, o_tip in finished_coverings:
                        o_verdict = o_rev.verdict
                        _, o_words = o_rev.summary(prog=store.prog)
                        if isinstance(o_verdict, (review_record.PartialPanel, review_record.PartialEvidence)):
                            report["unfinished"].append({
                                "lane": None, "ticket": None, "batch": o_rev.label,
                                "text": f"overall review {o_rev.label}: {o_words}",
                            })
                            if isinstance(o_verdict, review_record.PartialEvidence):
                                continue
                        o_tip_tree = git(cwd, "rev-parse", "--verify", "--quiet", f"{o_tip}^{{tree}}", check=False)
                        for finding in o_rev.findings:
                            raw_mark = finding.get("mark")
                            mark = cast(dict[str, Any], raw_mark) if isinstance(raw_mark, dict) else {}
                            sev = finding.get("severity") if isinstance(finding.get("severity"), str) else "P2"
                            title = finding.get("title") if isinstance(finding.get("title"), str) else ""
                            entry = {
                                "lane": None, "ticket": None, "batch": o_rev.label,
                                "n": finding.get("n"), "severity": sev,
                                "title": title, "file": finding.get("file"),
                                "line": finding.get("line"),
                                "text": _batch_finding_line(o_rev.label, o_tip, finding, prog=store.prog),
                            }
                            held = review_class.blocks_gate(sev, blocks)
                            raw_fix_merge = mark.get("merge")
                            fix_merge = raw_fix_merge if isinstance(raw_fix_merge, str) else ""
                            if not mark:
                                report["blocking" if held else "reported"].append(entry)
                            elif mark.get("kind") == "fixed":
                                resolved_fix = (
                                    git(cwd, "rev-parse", "--verify", "--quiet", f"{fix_merge}^{{commit}}", check=False)
                                    if fix_merge
                                    else ""
                                )
                                if not resolved_fix or not git_ok(
                                    cwd, "merge-base", "--is-ancestor", resolved_fix, sha
                                ):
                                    report["blocking" if held else "reported"].append(dict(entry, text=(
                                        f"overall review {o_rev.label}: finding #{finding.get('n')} "
                                        f"is marked fixed by {fix_merge[:10]}, which is not in {sha[:10]}"
                                    )))
                                else:
                                    fix_tree = git(
                                        cwd, "rev-parse", "--verify", "--quiet", f"{resolved_fix}^{{tree}}", check=False
                                    )
                                    advances = (
                                        resolved_fix != o_tip
                                        and git_ok(cwd, "merge-base", "--is-ancestor", o_tip, resolved_fix)
                                    )
                                    changed_tree = (
                                        bool(fix_tree)
                                        and bool(o_tip_tree)
                                        and bool(sha_tree)
                                        and o_tip_tree not in {fix_tree, sha_tree}
                                    )
                                    if not advances or not changed_tree:
                                        report["blocking" if held else "reported"].append(dict(entry, text=(
                                            f"overall review {o_rev.label}: finding #{finding.get('n')} "
                                            f"is marked fixed by {fix_merge[:10]}, which does not advance past "
                                            f"reviewed tip {o_tip[:10]} with a changed tree"
                                        )))
            elif not report["unknown"]:
                explicit_full_hit = any(
                    any(
                        review_class.path_matches_glob(g, p, root=cwd, project=store.project)
                        for g in store.project.review_classes.full
                    )
                    for p in stats.paths
                )
                tiny_housekeeping = (
                    stats.files <= DIRECT_EXEMPT_MAX_FILES
                    and stats.lines <= DIRECT_EXEMPT_MAX_LINES
                    and stats.binary_files == 0
                    and not req.steering_touched
                    and not req.oracle_touched
                    and not explicit_full_hit
                    and req.min_class != "double"
                )
                if req.min_class != "none" and not tiny_housekeeping:
                    report["unfinished"].append({
                        "lane": None, "ticket": None,
                        "text": (
                            f"unreviewed non-lane change {cover_base[:10]}..{sha[:10]} "
                            f"({stats.files} file(s), {stats.lines} line(s); {req.reason}): "
                            f"record a review with `{store.prog} review --overall {sha[:10]} --since {cover_base[:10]} "
                            "--record <file> --reviewer <alias>`"
                        ),
                    })
    return report


def review_refusals(store: state.Store, cwd: str, common: str, sha: str) -> list[str]:
    """What holds the move of dev: each lane whose review is unfinished, each blocking finding with its mark
    commands, and any unknown merge not covered by an overall review (fathers#109)."""
    report = gate_report(store, cwd, common, sha)
    return (
        [e["text"] for e in report["unfinished"]]
        + [e["text"] for e in report["blocking"]]
        + [e["text"] for e in report["unknown"]]
    )


def findings(args: Any, store: state.Store) -> int:
    """`lanefather findings <sha>`: the review gate as the batch gate and promote apply it, for a publish that
    Lanefather does not run (Repo-Kit's release:publish). Exit 0 when nothing holds the SHA, 1 when a review is
    unfinished or a blocking finding is unmarked; --force-reason answers 0 and logs the override."""
    cwd = os.getcwd()
    sha = git(cwd, "rev-parse", "--verify", "--quiet", args.sha + "^{commit}", check=False)
    if not sha:
        if state.ID.match(args.sha) and state.read_json(store.record_path(args.sha)) is not None:
            raise LaneError(
                f"findings: {args.sha} is a lane id, not a commit; "
                f"run `{store.prog} review {args.sha} --show` to inspect a lane's review"
            )
        raise LaneError(f"findings: {args.sha} is not a commit here")
    since = None
    if args.since:
        since = git(cwd, "rev-parse", "--verify", "--quiet", args.since + "^{commit}", check=False)
        if not since:
            raise LaneError(f"findings: --since {args.since} is not a commit here")
    report = gate_report(store, cwd, common_dir(cwd), sha, since)
    held = [e["text"] for e in report["unfinished"] + report["blocking"] + report["unknown"]]
    if held and args.force_reason:
        journal.override("findings", None, args.force_reason, held, subject={"type": "commit", "id": sha}, store=store)
    report["held"] = bool(held) and not args.force_reason
    if args.json:
        print(json.dumps(report, sort_keys=True))
    else:
        for entry in report["unfinished"] + report["blocking"] + report["unknown"]:
            print(f"held: {entry['text']}")
        for entry in report["reported"]:
            print(f"reported ({entry['severity']}, does not block): {entry['text']}")
        for alert in cast(list[dict[str, Any]], report.get("audit_alerts") or []):
            print(f"audit alert: {alert['text']}")
        if not held:
            print(f"lane: no review holds {sha[:10]}")
        elif args.force_reason:
            print(f"lane: {len(held)} held, overridden: {args.force_reason} (logged)")
    return 1 if report["held"] else 0
