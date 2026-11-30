"""Focused regression tests for the five Lanefather retro fixes:
1. Pre-verify fast-forward check in `promote`.
2. Stale `node_modules` sync / warning when `bun.lock` changes on `land` and `promote`.
3. `start` active `integrate/*` base guard when `--base` is omitted.
4. `TMPDIR` (> 60 bytes) normalization in subprocess env and `.claude/` in `.git/info/exclude`.
5. Scoping review-receipt gate (`land` and `promote`) to unshipped lanes since `origin/main`.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import unittest
from unittest import mock

from support import NO_FINDINGS, TWO_FINDINGS, LaneCase

from lanefather import cli, config, gitops, land, review, review_class, review_gate, state, verify, worktrees


def _setup_origin(case: LaneCase) -> Path:
    """Attach a bare `origin` remote tracking `dev` and `main` at the repo's current HEAD."""
    bare = case.tmp / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True, capture_output=True)
    case.git(case.repo, "branch", "-f", "dev")
    case.git(case.repo, "remote", "add", "origin", str(bare))
    case.git(case.repo, "push", "-q", "origin", "main", "dev")
    return bare


def _push_divergent(case: LaneCase, bare: Path, branch: str, filename: str = "upstream.txt") -> str:
    """Push a new commit directly to `branch` on `bare` so local work is non-fast-forward."""
    clone = case.tmp / f"upstream-{branch}"
    subprocess.run(["git", "clone", "-q", "-b", branch, str(bare), str(clone)], check=True, capture_output=True)
    case.git(clone, "config", "user.email", "upstream@example.test")
    case.git(clone, "config", "user.name", "Upstream")
    (clone / filename).write_text("from upstream\n")
    case.git(clone, "add", filename)
    case.git(clone, "commit", "-qm", f"upstream change on {branch}")
    case.git(clone, "push", "-q", "origin", branch)
    return case.git(clone, "rev-parse", "HEAD")


class PromoteFastForwardTests(LaneCase):
    def _land_clean(self, lane_id: str, changes: dict[str, str]) -> str:
        wt = self.created(lane_id, *changes)
        self.commit(wt, changes)
        self.lane("check", lane_id)
        self.lane("review", lane_id)
        self.lane("land", lane_id)
        return self.tip()

    def test_promote_fails_fast_before_batch_gate_when_origin_dev_diverged(self) -> None:
        bare = _setup_origin(self)
        tip = self._land_clean("a", {"lib/a.txt": "a\n"})
        _push_divergent(self, bare, "dev", "upstream-dev.txt")
        runs_before = len(self.verify_runs())

        out = self.lane("promote", tip, "--wait", "0", ok=False)
        self.assertIn("fast-forward", out.lower())
        self.assertIn("origin/dev", out)
        # Must fail BEFORE running the expensive FULL batch gate.
        self.assertEqual(self.verify_runs()[runs_before:], [])

    def test_promote_ship_fails_fast_before_batch_gate_when_origin_main_diverged(self) -> None:
        bare = _setup_origin(self)
        tip = self._land_clean("a", {"lib/a.txt": "a\n"})
        _push_divergent(self, bare, "main", "upstream-main.txt")
        runs_before = len(self.verify_runs())

        out = self.lane("promote", tip, "--ship", "--wait", "0", ok=False)
        self.assertIn("fast-forward", out.lower())
        self.assertIn("origin/main", out)
        self.assertIn("merge origin/main", out)
        self.assertEqual(self.verify_runs()[runs_before:], [])


class BunLockSyncTests(LaneCase):
    def _install_fake_bun(self) -> Path:
        log = self.tmp / "bun.log"
        fake_bun = self.tmp / "bin" / "bun"
        fake_bun.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            f"with open({str(log)!r}, 'a') as f:\n"
            "    f.write(json.dumps({'cwd': os.path.realpath(os.getcwd()), 'args': sys.argv[1:]}) + '\\n')\n"
        )
        fake_bun.chmod(fake_bun.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return log

    def test_land_runs_bun_install_only_when_bun_lock_changes_and_node_modules_exists(self) -> None:
        bun_log = self._install_fake_bun()
        (self.integration / "node_modules").mkdir()

        # Lane without bun.lock change -> bun must NOT run.
        wt1 = self.created("no-lock", "lib/nolock.txt")
        self.commit(wt1, {"lib/nolock.txt": "hello\n"})
        self.lane("check", "no-lock")
        self.lane("review", "no-lock")
        self.lane("land", "no-lock")
        self.assertFalse(bun_log.exists())

        # Lane changing bun.lock -> bun install --frozen-lockfile runs in integration worktree.
        wt2 = self.created("with-lock", "bun.lock")
        self.commit(wt2, {"bun.lock": "{ \"lockfileVersion\": 1 }\n"})
        self.lane("check", "with-lock")
        self.lane("review", "with-lock")
        out = self.lane("land", "with-lock")
        self.assertIn("bun install --frozen-lockfile", out)
        calls = [json.loads(line) for line in bun_log.read_text().splitlines()]
        self.assertTrue(
            any(c["cwd"] == os.path.realpath(self.integration) and c["args"] == ["install", "--frozen-lockfile"]
                for c in calls),
            calls,
        )

    def test_promote_runs_bun_install_in_checked_out_promoted_worktree(self) -> None:
        bun_log = self._install_fake_bun()
        bare = _setup_origin(self)
        self.git(self.repo, "checkout", "-q", "dev")
        (self.repo / "node_modules").mkdir()

        wt = self.created("lock-promo", "bun.lock")
        self.commit(wt, {"bun.lock": "{ \"lockfileVersion\": 2 }\n"})
        self.lane("check", "lock-promo")
        self.lane("review", "lock-promo")
        self.lane("land", "lock-promo")
        tip = self.tip()

        self.lane("promote", tip, "--wait", "0")
        calls = [json.loads(line) for line in bun_log.read_text().splitlines()]
        self.assertTrue(
            any(c["cwd"] == os.path.realpath(self.repo) and c["args"] == ["install", "--frozen-lockfile"]
                for c in calls),
            calls,
        )
        self.assertTrue(bare.exists())

    def test_sync_bun_lock_warns_when_bun_not_on_path(self) -> None:
        (self.integration / "node_modules").mkdir()
        old = self.tip()
        new = self.commit(self.integration, {"bun.lock": "{ \"lockfileVersion\": 3 }\n"})
        out = io.StringIO()
        err = io.StringIO()
        with mock.patch("shutil.which", return_value=None), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = worktrees.sync_bun_lock(str(self.integration), old, new)
        self.assertEqual(status, "warned")
        self.assertEqual(out.getvalue(), "")
        self.assertIn("bun.lock changed", err.getvalue())
        self.assertIn("bun install --frozen-lockfile", err.getvalue())

    def test_sync_bun_lock_writes_to_stderr_only_and_handles_timeout_and_oserror(self) -> None:
        self._install_fake_bun()
        (self.integration / "node_modules").mkdir()
        old = self.tip()
        new = self.commit(self.integration, {"bun.lock": "{ \"lockfileVersion\": 4 }\n"})

        # Success output goes to stderr, never stdout (protects --json callers).
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = worktrees.sync_bun_lock(str(self.integration), old, new, bun_cmd=str(self.tmp / "bin" / "bun"))
        self.assertEqual(status, "installed")
        self.assertEqual(out.getvalue(), "")
        self.assertIn("bun install --frozen-lockfile", err.getvalue())

        # TimeoutExpired is caught and warned on stderr (and default timeout=120 is passed).
        out = io.StringIO()
        err = io.StringIO()
        seen_timeouts: list[object] = []
        real_run = subprocess.run

        def fake_timeout(argv: list[str], *args: object, **kwargs: object) -> object:
            if argv and argv[0] == "/usr/bin/bun":
                seen_timeouts.append(kwargs.get("timeout"))
                raise subprocess.TimeoutExpired(argv, 120)
            return real_run(argv, *args, **kwargs)  # type: ignore[arg-type]

        with (
            mock.patch.object(subprocess, "run", side_effect=fake_timeout),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            status = worktrees.sync_bun_lock(str(self.integration), old, new, bun_cmd="/usr/bin/bun")
        self.assertEqual(status, "warned")
        self.assertEqual(seen_timeouts, [120])
        self.assertEqual(out.getvalue(), "")
        self.assertIn("timed out", err.getvalue().lower())

        # OSError is caught and warned on stderr.
        out = io.StringIO()
        err = io.StringIO()

        def fake_oserror(argv: list[str], *args: object, **kwargs: object) -> object:
            if argv and argv[0] == "/usr/bin/bun":
                raise OSError("exec format error")
            return real_run(argv, *args, **kwargs)  # type: ignore[arg-type]

        with (
            mock.patch.object(subprocess, "run", side_effect=fake_oserror),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            status = worktrees.sync_bun_lock(str(self.integration), old, new, bun_cmd="/usr/bin/bun")
        self.assertEqual(status, "warned")
        self.assertEqual(out.getvalue(), "")
        self.assertIn("exec format error", err.getvalue())

    def test_land_merge_runs_sync_bun_lock_after_finish_land_transition(self) -> None:
        (self.integration / "node_modules").mkdir()
        wt = self.created("after-transition", "bun.lock")
        self.commit(wt, {"bun.lock": "{ \"lockfileVersion\": 5 }\n"})
        self.lane("check", "after-transition")
        self.lane("review", "after-transition")

        store = state.Store(config.load(self.repo / ".lanefather.toml"), self.state)
        observed_status: list[str] = []

        def fake_sync(worktree: str, old_rev: str | None, new_rev: str, **kwargs: object) -> str:
            rec = store.load("after-transition")
            observed_status.append(str(rec.get("status")))
            return "installed"

        with mock.patch.object(worktrees, "sync_bun_lock", side_effect=fake_sync):
            land.merge(store, "after-transition", str(self.integration), None, False, None, 0)
        self.assertEqual(observed_status, ["landed"])


class StartIntegrateBaseGuardTests(LaneCase):
    def setUp(self) -> None:
        super().setUp()
        self.git(self.repo, "branch", "-f", "dev")
        self.git(self.repo, "checkout", "-q", "dev")

    def test_start_without_base_defaults_to_single_active_integrate_branch(self) -> None:
        # Make integrate/q active with a commit not yet in dev.
        self.commit(self.integration, {"lib/int-active.txt": "active\n"})
        # Running from self.repo (checked out on dev) while integrate/q is the sole active integrate/* branch.
        self.lane("start", "auto-base", "--ticket", "404", "--claims", "lib/a.txt", cwd=self.repo)
        rec = self.record("auto-base")
        self.assertEqual(rec["base"], "integrate/q")

    def test_start_without_base_refuses_when_multiple_integrate_branches_exist(self) -> None:
        self.commit(self.integration, {"lib/int-q.txt": "q\n"})
        other = self.repo / ".claude" / "worktrees" / "integrate-other"
        self.git(self.repo, "worktree", "add", "-q", "-b", "integrate/other", str(other))
        self.commit(other, {"lib/int-other.txt": "other\n"})
        out = self.lane("start", "ambig", "--ticket", "404", "--claims", "lib/b.txt", cwd=self.repo, ok=False)
        self.assertIn("--base", out)
        self.assertIn("integrate/other", out)
        self.assertIn("integrate/q", out)
        # Explicit --base still succeeds.
        self.lane("start", "explicit", "--ticket", "404", "--base", "integrate/other", "--claims", "lib/b.txt",
                  cwd=self.repo)
        self.assertEqual(self.record("explicit")["base"], "integrate/other")

    def test_start_without_base_ignores_merged_leftover_integrate_branch(self) -> None:
        # integrate/q is already merged into dev (no unmerged commits, no open lanes).
        self.lane("start", "on-dev-wt", "--ticket", "404", "--claims", "lib/c1.txt", cwd=self.repo)
        self.assertEqual(self.record("on-dev-wt")["base"], "dev")
        # Even after removing the worktree and leaving only the merged integrate/q ref behind.
        self.git(self.repo, "worktree", "remove", "--force", str(self.integration))
        self.lane("start", "on-dev-ref", "--ticket", "404", "--claims", "lib/c2.txt", cwd=self.repo)
        self.assertEqual(self.record("on-dev-ref")["base"], "dev")

    def test_activate_planned_with_empty_base_picks_sole_active_integrate_branch(self) -> None:
        # Register a planned lane, then clear its base to simulate an empty-base planned record.
        self.lane("start", "planned-empty", "--ticket", "404", "--claims", "lib/p.txt", cwd=self.repo)
        rec_path = self.state / "planned-empty.json"
        rec = json.loads(rec_path.read_text())
        rec["base"] = ""
        rec_path.write_text(json.dumps(rec))
        # Make integrate/q active with a commit not yet in dev.
        self.commit(self.integration, {"lib/int-planned.txt": "active\n"})
        self.lane("start", "planned-empty", "--create", cwd=self.repo)
        self.assertEqual(self.record("planned-empty")["base"], "integrate/q")

    def test_start_without_base_keeps_dev_default_when_no_integrate_branch_exists(self) -> None:
        self.git(self.repo, "worktree", "remove", "--force", str(self.integration))
        self.git(self.repo, "branch", "-D", "integrate/q")
        self.lane("start", "on-dev", "--ticket", "404", "--claims", "lib/c.txt", cwd=self.repo)
        self.assertEqual(self.record("on-dev")["base"], "dev")


class TmpdirAndClaudeExcludeTests(LaneCase):
    def test_normalize_tmpdir_shortens_paths_over_60_bytes_and_preserves_short(self) -> None:
        short_60 = "/" + "a" * 59
        self.assertEqual(len(short_60.encode("utf-8")), 60)
        self.assertEqual(gitops.normalize_tmpdir({"TMPDIR": short_60})["TMPDIR"], short_60)

        long_61 = "/" + "a" * 60
        self.assertEqual(len(long_61.encode("utf-8")), 61)
        self.assertEqual(gitops.normalize_tmpdir({"TMPDIR": long_61})["TMPDIR"], "/tmp")

        with mock.patch.dict(os.environ, {"TMPDIR": long_61}):
            env = verify.verify_env("lane-a", "check", project=config.DEFAULT)
        self.assertEqual(env["TMPDIR"], "/tmp")

    def test_normalize_tmpdir_handles_non_utf8_surrogate_bytes(self) -> None:
        short_non_utf8 = os.fsdecode(b"/t/\xff")
        self.assertEqual(gitops.normalize_tmpdir({"TMPDIR": short_non_utf8})["TMPDIR"], short_non_utf8)
        long_non_utf8 = os.fsdecode(b"/" + b"a" * 59 + b"\xff")
        self.assertEqual(gitops.normalize_tmpdir({"TMPDIR": long_non_utf8})["TMPDIR"], "/tmp")

    def test_cli_main_normalizes_process_tmpdir(self) -> None:
        long_61 = "/" + "a" * 60
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"TMPDIR": long_61}), contextlib.redirect_stdout(out):
            with contextlib.suppress(SystemExit):
                cli.main(["--version"])
            self.assertEqual(os.environ["TMPDIR"], "/tmp")

    def test_worktree_under_claude_worktrees_excludes_only_worktrees_in_git_info_exclude(self) -> None:
        # Remove .claude from .gitignore if template_repository ignores it, so we prove .git/info/exclude handles it.
        gitignore = self.repo / ".gitignore"
        if gitignore.exists():
            kept = [ln for ln in gitignore.read_text().splitlines() if ".claude" not in ln]
            gitignore.write_text("\n".join(kept) + ("\n" if kept else ""))
            self.git(self.repo, "add", ".gitignore")
            self.git(self.repo, "commit", "-qm", "drop .claude from .gitignore")
        exclude = self.repo / ".git" / "info" / "exclude"
        exclude.write_text("# default exclude\n")
        # Before creating a worktree, .claude/ is untracked in git status.
        self.assertIn(".claude/", self.git(self.repo, "status", "--porcelain"))

        self.created("excl-lane", "lib/excl.txt")
        lines = [line.strip() for line in exclude.read_text().splitlines() if line.strip() == ".claude/worktrees/"]
        self.assertEqual(lines, [".claude/worktrees/"])
        self.assertNotIn(".claude/\n", exclude.read_text())
        self.assertNotIn(".claude/", self.git(self.repo, "status", "--porcelain"))

        # An untracked file outside .claude/worktrees/ MUST still show up in git status --porcelain.
        skill_file = self.repo / ".claude" / "skills" / "x.md"
        skill_file.parent.mkdir(parents=True, exist_ok=True)
        skill_file.write_text("# skill\n")
        porcelain = self.git(self.repo, "status", "--porcelain", "-uall")
        self.assertIn(".claude/skills/x.md", porcelain)
        self.assertNotIn(".claude/worktrees/", porcelain)

        # Creating another worktree under .claude/worktrees/ is idempotent (no duplicate line).
        worktrees.gate_worktree(str(self.repo / ".git"), self.tip(), config.DEFAULT)
        lines_after = [
            line.strip() for line in exclude.read_text().splitlines() if line.strip() == ".claude/worktrees/"
        ]
        self.assertEqual(lines_after, [".claude/worktrees/"])

        # When .gitignore already ignores .claude/worktrees/, ensure_claude_excluded does not write to info/exclude.
        exclude.write_text("# clean exclude\n")
        gitignore.write_text(gitignore.read_text() + ".claude/worktrees/\n")
        wrote = worktrees.ensure_claude_excluded(
            str(self.repo / ".git"), self.repo / ".claude" / "worktrees" / "lane-other"
        )
        self.assertFalse(wrote)
        self.assertEqual(exclude.read_text(), "# clean exclude\n")


class ReviewGateOriginMainScopeTests(LaneCase):
    def test_land_and_promote_suppress_findings_from_lanes_already_in_origin_main(self) -> None:
        _setup_origin(self)

        # Wave 1 lane with unmarked P1/P2/P3 findings, overridden into integration and shipped to origin/main.
        self.review_text.write_text(TWO_FINDINGS)
        wt1 = self.created("wave1", "lib/wave1.txt")
        self.commit(wt1, {"lib/wave1.txt": "wave1\n"})
        self.lane("check", "wave1")
        self.lane("review", "wave1")
        self.lane("land", "wave1", "--force-reason", "shipped wave 1")
        wave1_tip = self.tip()
        self.lane("promote", wave1_tip, "--ship", "--force-reason", "ship wave 1", "--wait", "0")

        # Sanity: wave1 merge is now an ancestor of origin/main.
        w1_merge = self.record("wave1")["landed"]["merge"]
        self.assertTrue(gitops.git_ok(str(self.repo), "merge-base", "--is-ancestor", w1_merge, "origin/main"))

        # Wave 2 lane: clean review, land must NOT block on wave1's P1/P2 findings or emit wave1's P3 noise.
        self.review_text.write_text(NO_FINDINGS)
        wt2 = self.created("wave2", "lib/wave2.txt")
        self.commit(wt2, {"lib/wave2.txt": "wave2\n"})
        self.lane("check", "wave2")
        self.lane("review", "wave2")
        land_out = self.lane("land", "wave2")
        self.assertNotIn("wave1", land_out)

        # Even if local dev were behind origin/main, gate_report must not re-surface shipped wave1 findings
        # and must recognize wave1 as known (unknown == []) even when wave1 is the only merge in dev..sha.
        old_dev = self.git(self.repo, "rev-parse", "origin/main~1")
        self.git(self.repo, "branch", "-f", "dev", old_dev)
        store = state.Store(config.load(self.repo / ".lanefather.toml"), self.state)

        report_w1 = review_gate.gate_report(store, str(self.repo), str(self.repo / ".git"), wave1_tip)
        self.assertEqual([e["lane"] for e in report_w1["blocking"]], [])
        self.assertEqual([e["lane"] for e in report_w1["reported"]], [])
        self.assertEqual([e["lane"] for e in report_w1["unfinished"]], [])
        self.assertEqual(report_w1["unknown"], [])

        report = review_gate.gate_report(store, str(self.repo), str(self.repo / ".git"), self.tip())
        self.assertEqual([e["lane"] for e in report["blocking"]], [])
        self.assertEqual([e["lane"] for e in report["reported"]], [])
        self.assertEqual([e["lane"] for e in report["unfinished"]], [])
        self.assertEqual(report["unknown"], [])

        # Direct landing_findings check also skips shipped wave1.
        blockers, warnings = review.landing_findings(self.record("wave2"), store)
        self.assertEqual(blockers, [])
        self.assertEqual(warnings, [])

    def test_audit_alert_remains_visible_after_lane_ships_to_origin_main(self) -> None:
        _setup_origin(self)
        self.review_text.write_text(NO_FINDINGS)
        wt = self.created("audited", "lib/audited.txt")
        self.commit(wt, {"lib/audited.txt": "audited\n"})
        self.lane("check", "audited")
        self.lane("review", "audited")
        self.lane("land", "audited")
        tip = self.tip()
        self.lane("promote", tip, "--ship", "--wait", "0")

        store = state.Store(config.load(self.repo / ".lanefather.toml"), self.state)
        audit_label = review_class.audit_label("audited")
        audit_path = store.receipt_path(audit_label, "review")
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        audit_path.write_text(json.dumps({
            "version": 1,
            "lane": audit_label,
            "kind": "audit",
            "status": "finished",
            "review_class": "none",
            "review_reason": "docs only",
            "findings": [
                {"n": 1, "severity": "P1", "title": "Missed edge case after ship"},
            ],
        }))

        report = review_gate.gate_report(store, str(self.repo), str(self.repo / ".git"), tip)
        alerts = report["audit_alerts"]
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["lane"], "audited")
        self.assertEqual(alerts[0]["severity"], "P1")
        self.assertIn("Missed edge case after ship", alerts[0]["text"])


class CliDidYouMeanTests(unittest.TestCase):
    def _parse_error(self, argv: list[str]) -> str:
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf), self.assertRaises(SystemExit) as ctx:
            cli.parse(argv)
        self.assertEqual(ctx.exception.code, 2)
        return buf.getvalue()

    def test_unknown_command_suggests_canonical_synonym_and_typo(self) -> None:
        self.assertIn("unknown command 'new' (did you mean 'start'?)", self._parse_error(["new", "a"]))
        self.assertIn("unknown command 'strt' (did you mean 'start'?)", self._parse_error(["strt", "a"]))
        unrelated = self._parse_error(["zzzzz"])
        self.assertIn("unknown command 'zzzzz'", unrelated)
        self.assertNotIn("did you mean", unrelated)

    def test_unknown_option_suggests_canonical_synonym_and_typo(self) -> None:
        self.assertIn(
            "unknown option '--issue' (did you mean '--ticket'?)",
            self._parse_error(["start", "a", "--issue", "42"]),
        )
        self.assertIn(
            "unknown option '--tikcet' (did you mean '--ticket'?)",
            self._parse_error(["start", "a", "--tikcet", "42"]),
        )
        unrelated = self._parse_error(["start", "a", "--zzzzz"])
        self.assertIn("unknown option '--zzzzz'", unrelated)
        self.assertNotIn("did you mean", unrelated)


if __name__ == "__main__":
    unittest.main()
