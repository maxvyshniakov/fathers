"""The sweep's three clean-ups beyond a plain unowned worktree, against temporary repositories with an origin: an
empty T3 Code thread folder (`t3-<id>/`), a merged branch that no worktree has, and a long-idle merged integrate/*
worktree. Each with what must stay."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import time
from typing import Any
from unittest import mock

from support import eventcheck
from test_worktrees import DAY, GIT_ENV, WorktreeCase

from spawnfather import resources, sweep, worktrees

HOUR = 3600.0


class SweepCase(WorktreeCase):
    def setUp(self) -> None:
        super().setUp()
        os.environ["SPAWNFATHER_REPOS"] = str(self.repo)
        self.t3 = self.tmp / "t3" / "worktrees"
        self.t3.mkdir(parents=True)
        os.environ["T3_WORKTREES_DIR"] = str(self.t3)

    def run_sweep(self, dry_run: bool = False, later: float = 0.0) -> dict[str, Any]:
        """One pass, `later` seconds from now (a branch's reflog cannot be made older, so the clock moves)."""
        from spawnfather import procs
        table, cwds = procs.Table.read(), procs.working_dirs_or_none(os.getuid())
        return sweep.sweep(self.store, dry_run=dry_run, table=table, cwds=cwds, sessions=[],
                           now=time.time() + later)

    def age(self, path: Path, seconds: float) -> None:
        old = time.time() - seconds
        os.utime(path, (old, old))

    def push_main(self, name: str) -> str:
        """A commit on main, pushed: origin/main moves past every branch made before."""
        sha = self.commit(self.repo, name)
        self.git(self.repo, "push", "-q", "origin", "main")
        return sha

    def merged_branch(self, name: str) -> str:
        """A branch with its own commit that origin/main has, by a fast-forward: a strict ancestor once main moves
        on."""
        self.git(self.repo, "switch", "-q", "-c", name)
        sha = self.commit(self.repo, f"{name.replace('/', '-')}.txt")
        self.git(self.repo, "switch", "-q", "main")
        self.git(self.repo, "merge", "-q", "--ff-only", name)
        self.push_main(f"after-{name.replace('/', '-')}.txt")
        return sha


class ThreadDirTests(SweepCase):
    def thread(self, name: str, project: str = "proj") -> Path:
        path = self.t3 / project / name
        path.mkdir(parents=True)
        return path

    def test_an_old_empty_thread_folder_goes_and_one_with_only_a_ds_store_too(self):
        empty = self.thread("t3-empty")
        littered = self.thread("t3-littered")
        (littered / ".DS_Store").write_bytes(b"\0")
        self.age(littered / ".DS_Store", 2 * HOUR)
        for path in (empty, littered):
            self.age(path, 2 * HOUR)
        planned = self.run_sweep(dry_run=True)["worktrees"]["thread_dirs"]
        self.assertEqual([(str(empty), "would-remove"), (str(littered), "would-remove")],
                         [(i["path"], i["result"]) for i in planned])
        self.assertTrue(empty.is_dir() and (littered / ".DS_Store").is_file(), "a dry run removes nothing")
        report = self.run_sweep()
        self.assertEqual([(str(empty), "removed"), (str(littered), "removed")],
                         [(i["path"], i["result"]) for i in report["worktrees"]["thread_dirs"]])
        self.assertFalse(empty.exists() or littered.exists())
        self.assertTrue((self.t3 / "proj").is_dir(), "the project folder stays")
        self.assertIn(f"removed empty folder {empty}", sweep.text(report))

    def test_what_keeps_a_thread_folder(self):
        fresh = self.thread("t3-fresh")  # under an hour old
        fresh_litter = self.thread("t3-fresh-litter")
        (fresh_litter / ".DS_Store").write_bytes(b"\0")  # the folder is old, what is in it is not
        notes = self.thread("t3-notes")
        (notes / "notes.txt").write_text("mine")
        both = self.thread("t3-both")
        (both / ".DS_Store").write_bytes(b"\0")
        (both / "plan.md").write_text("mine")
        folder = self.thread("t3-folder")
        (folder / "inner").mkdir()
        fake_litter = self.thread("t3-fake-litter")
        (fake_litter / ".DS_Store").mkdir()  # a folder of that name is not Finder's file
        linked_litter = self.thread("t3-linked-litter")
        (linked_litter / ".DS_Store").symlink_to(notes / "notes.txt")
        other = self.thread("lane-empty")  # not a thread folder
        target = self.tmp / "elsewhere"
        target.mkdir()
        link = self.t3 / "proj" / "t3-link"
        link.symlink_to(target)
        deep = self.t3 / "proj" / "group" / "t3-deep"  # not <root>/<project>/t3-<id>
        deep.mkdir(parents=True)
        self.age(deep, 2 * HOUR)
        old = [fresh_litter, notes, both, folder, fake_litter, linked_litter, other, target]
        for path in old:
            for inner in path.iterdir():
                if inner.name != ".DS_Store" or path is not fresh_litter:
                    stamp = time.time() - 2 * HOUR
                    os.utime(inner, (stamp, stamp), follow_symlinks=False)
            self.age(path, 2 * HOUR)
        for dry_run in (True, False):
            self.assertEqual([], self.run_sweep(dry_run=dry_run)["worktrees"]["thread_dirs"])
        for path in (fresh, *old, link, deep):
            self.assertTrue(os.path.lexists(path), path)
        self.assertEqual("mine", (notes / "notes.txt").read_text())
        self.assertEqual("mine", (both / "plan.md").read_text())
        self.assertTrue((both / ".DS_Store").is_file(), "a folder that stays keeps its .DS_Store")

    def test_no_thread_folder_goes_outside_the_configured_root(self):
        elsewhere = self.tmp / "other-t3" / "proj" / "t3-empty"
        elsewhere.mkdir(parents=True)
        self.age(elsewhere, 2 * HOUR)
        os.environ["T3_WORKTREES_DIR"] = ""  # T3 worktrees are not looked at
        self.assertEqual([], self.run_sweep()["worktrees"]["thread_dirs"])
        self.assertTrue(elsewhere.is_dir())

    def test_a_thread_folder_goes_with_its_last_worktree_only(self):
        thread = self.thread("t3-multi")
        first, second = thread / "repo", thread / "notes-repo"
        self.git(self.repo, "worktree", "add", "-q", "-b", "t3/first", str(first), "main")
        self.git(self.repo, "worktree", "add", "-q", "-b", "t3/second", str(second), "main")
        self.commit(second, "work.txt")  # unmerged: the sibling keeps the whole thread
        for path in (first, second):
            self.make_idle(path.resolve())
        report = self.run_sweep()
        self.assertEqual([], report["worktrees"]["removed"])
        self.assertEqual([], report["worktrees"]["thread_dirs"])
        self.git(second, "reset", "-q", "--hard", "main")
        (thread / ".DS_Store").write_bytes(b"\0")
        for path in (first, second):
            self.make_idle(path.resolve())
        report = self.run_sweep()
        self.assertEqual({str(first.resolve()), str(second.resolve())},
                         {i["id"] for i in report["worktrees"]["removed"]})
        # At once, not an hour later: the folder changed just now, when its worktrees went.
        self.assertEqual([{"path": str(thread.resolve()), "result": "removed"}], report["worktrees"]["thread_dirs"])
        self.assertFalse(thread.exists())

    def test_gc_removes_them_the_same_way(self):
        empty = self.thread("t3-empty")
        kept = self.thread("t3-kept")
        (kept / "notes.txt").write_text("mine")
        for path in (empty, kept):
            self.age(path, 2 * HOUR)
        planned = sweep.gc_worktrees(self.store, dry_run=True, t3_root_dir=str(self.t3))
        self.assertEqual([{"path": str(empty), "result": "would-remove"}], planned["thread_dirs"])
        self.assertIn(f"would remove empty folder {empty}", sweep.gc_text(planned))
        self.assertTrue(empty.is_dir())
        report = sweep.gc_worktrees(self.store, t3_root_dir=str(self.t3))
        self.assertEqual([{"path": str(empty), "result": "removed"}], report["thread_dirs"])
        self.assertFalse(empty.exists())
        self.assertTrue((kept / "notes.txt").is_file())

    def test_remove_empty_dir_never_removes_what_appeared_meanwhile(self):
        thread = self.thread("t3-race")
        (thread / ".DS_Store").write_bytes(b"\0")
        real_unlink = os.unlink

        def unlink_then_write(path: Any, *args: Any, **kwargs: Any) -> None:
            real_unlink(path, *args, **kwargs)
            (thread / "late.txt").write_text("mine")  # someone writes between the look and the rmdir

        with mock.patch.object(worktrees.os, "unlink", unlink_then_write):
            self.assertFalse(worktrees.remove_empty_dir(str(thread)))
        self.assertEqual("mine", (thread / "late.txt").read_text())


    def test_a_symbolic_link_with_a_trailing_slash_is_not_followed(self):
        target = self.tmp / "target"
        target.mkdir()
        (target / ".DS_Store").write_bytes(b"\0")
        link = self.t3 / "proj" / "t3-link"
        link.parent.mkdir(parents=True)
        link.symlink_to(target)
        for dry_run in (True, False):
            self.assertFalse(worktrees.remove_empty_dir(f"{link}/", dry_run=dry_run))
            self.assertFalse(worktrees.remove_empty_dir(str(link), dry_run=dry_run))
        self.assertTrue((target / ".DS_Store").is_file())
        self.assertTrue(link.is_symlink())
        real = self.thread("t3-real")
        (real / ".DS_Store").write_bytes(b"\0")
        self.assertTrue(worktrees.remove_empty_dir(f"{real}/"), "a real folder goes, trailing slash or not")
        self.assertFalse(real.exists())
        self.assertFalse(worktrees.remove_empty_dir("/"))


class OrphanBranchTests(SweepCase):
    def orphans(self, later: float = 2 * DAY) -> list[str]:
        found = worktrees.orphan_branches(str(self.repo), worktrees.common_dir(str(self.repo)) or "", DAY,
                                          time.time() + later)
        assert found is not None
        return [item["branch"] for item in found]

    def test_a_merged_branch_without_a_worktree_is_deleted_at_its_tip(self):
        sha = self.merged_branch("feat/done")
        planned = self.run_sweep(dry_run=True, later=2 * DAY)
        (row,) = planned["worktrees"]["branches"]
        self.assertEqual({"repo": str(self.repo), "branch": "feat/done", "sha": sha, "base": "origin/main",
                          "result": "would-delete"}, row)
        self.assertIn(f"would delete branch feat/done in {self.repo} (no worktree, merged into origin/main)",
                      sweep.text(planned))
        self.assertIn("feat/done", self.branches())
        self.assertEqual([], self.events())
        report = self.run_sweep(later=2 * DAY)
        self.assertEqual([{**row, "result": "deleted"}], report["worktrees"]["branches"])
        self.assertEqual(["main"], self.branches())
        self.assertEqual(0, subprocess.run(["git", "-C", str(self.repo), "merge-base", "--is-ancestor", sha,
                                            "origin/main"], env={**os.environ, **GIT_ENV}, check=False).returncode)
        (event,) = [e for e in self.events() if e["kind"] == "resource.stopped"]
        self.assertEqual({"type": "resource", "id": f"branch:{self.repo}:feat/done", "kind": "branch",
                          "label": "feat/done"}, event["subject"])
        self.assertEqual("stopped", event["details"]["result"])
        self.assertEqual(sha, event["details"]["resource"]["sha"])
        self.assertIn(f"update-ref --no-deref -d refs/heads/feat/done {sha}", event["details"]["steps"][0])
        for line in (self.state / "events.jsonl").read_text().splitlines():
            self.assertEqual([], eventcheck.validate_line(line, strict=True), line)
        self.assertEqual([], self.run_sweep(later=2 * DAY)["worktrees"]["branches"])

    def test_what_keeps_a_branch(self):
        self.merged_branch("feat/base")  # so that every branch below can be a strict ancestor
        self.git(self.repo, "branch", "integrate/batch", "main~1")
        self.git(self.repo, "branch", "dev", "main~1")
        self.git(self.repo, "branch", "master", "main~1")
        self.git(self.repo, "branch", "release", "main~1")
        self.git(self.repo, "push", "-q", "origin", "release")  # origin still has it
        self.git(self.repo, "switch", "-q", "-c", "unmerged")
        self.commit(self.repo, "unmerged.txt")
        self.git(self.repo, "switch", "-q", "-c", "squashed", "main")
        self.commit(self.repo, "squashed.txt")
        self.git(self.repo, "switch", "-q", "main")
        self.git(self.repo, "merge", "-q", "--squash", "squashed")
        self.git(self.repo, "commit", "-q", "-m", "squashed")
        self.git(self.repo, "push", "-q", "origin", "main")
        self.git(self.repo, "branch", "at-tip", "main")  # equal to origin/main: new and empty, not merged work
        self.git(self.repo, "branch", "in-worktree", "main~2")
        self.git(self.repo, "worktree", "add", "-q", str(self.tmp / "wt"), "in-worktree")
        self.git(self.repo, "worktree", "lock", str(self.tmp / "wt"))  # the worktree pass leaves it too
        self.git(self.repo, "branch", "in-missing-worktree", "main~2")
        missing = self.tmp / "missing"
        self.git(self.repo, "worktree", "add", "-q", str(missing), "in-missing-worktree")
        subprocess.run(["rm", "-rf", str(missing)], check=True)  # git still lists it, prunable
        self.git(self.repo, "branch", "aliased", "main~2")
        self.git(self.repo, "symbolic-ref", "refs/heads/alias", "refs/heads/aliased")  # would be left dangling
        self.assertEqual(["feat/base"], self.orphans())
        self.git(self.repo, "switch", "-q", "feat/base")  # checked out in the main worktree
        self.assertEqual([], self.orphans())
        self.git(self.repo, "switch", "-q", "main")
        self.assertEqual([], self.orphans(later=DAY / 2), "a branch that moved under a day ago stays")
        report = self.run_sweep(later=2 * DAY)
        self.assertEqual(["feat/base"], [i["branch"] for i in report["worktrees"]["branches"]])
        self.assertEqual(sorted(["alias", "aliased", "at-tip", "dev", "in-missing-worktree", "in-worktree",
                                 "integrate/batch", "main", "master", "release", "squashed", "unmerged"]),
                         sorted(self.branches()))

    def test_a_branch_a_rebase_will_return_to_stays(self):
        self.merged_branch("feat/rebasing")
        gitdir = Path(self.git(self.repo, "rev-parse", "--absolute-git-dir").strip())
        (gitdir / "rebase-merge").mkdir()
        (gitdir / "rebase-merge" / "head-name").write_text("refs/heads/feat/rebasing\n")
        self.assertEqual([], self.orphans())
        (gitdir / "rebase-merge" / "head-name").unlink()
        (gitdir / "rebase-merge").rmdir()
        (gitdir / "BISECT_START").write_text("feat/rebasing\n")
        self.assertEqual([], self.orphans())
        (gitdir / "BISECT_START").unlink()
        self.assertEqual(["feat/rebasing"], self.orphans())

    def test_a_repository_without_an_origin_base_loses_no_branch(self):
        self.merged_branch("feat/local")
        self.git(self.repo, "remote", "remove", "origin")  # merged into the local main only
        self.assertEqual([], self.orphans())
        self.assertEqual([], self.run_sweep(later=2 * DAY)["worktrees"]["branches"])
        self.assertIn("feat/local", self.branches())

    def test_a_commit_made_meanwhile_keeps_the_branch(self):
        self.merged_branch("feat/moving")
        real = worktrees.orphan_branches
        moved: list[str] = []

        def then_commit(*args: Any, **kwargs: Any) -> Any:
            found = real(*args, **kwargs)
            self.git(self.repo, "switch", "-q", "feat/moving")  # after the look, before the deletion
            moved.append(self.commit(self.repo, "late.txt"))
            self.git(self.repo, "switch", "-q", "main")
            return found

        with mock.patch.object(worktrees, "orphan_branches", then_commit):
            report = self.run_sweep(later=2 * DAY)
        (row,) = report["worktrees"]["branches"]
        self.assertEqual("kept", row["result"])
        self.assertIn("it moved meanwhile", row["why"])
        self.assertIn("kept branch feat/moving", sweep.text(report))
        self.assertEqual(moved[0], self.git(self.repo, "rev-parse", "refs/heads/feat/moving").strip())
        self.assertEqual([], [e for e in self.events() if e["kind"].startswith("resource.")])

    def test_a_checkout_made_meanwhile_keeps_the_branch(self):
        sha = self.merged_branch("feat/taken")
        real = worktrees.orphan_branches

        def then_check_out(*args: Any, **kwargs: Any) -> Any:
            found = real(*args, **kwargs)
            self.git(self.repo, "worktree", "add", "-q", str(self.tmp / "late"), "feat/taken")
            return found

        with mock.patch.object(worktrees, "orphan_branches", then_check_out):
            report = self.run_sweep(later=2 * DAY)
        (row,) = report["worktrees"]["branches"]
        self.assertEqual(("kept", "a worktree has it checked out"), (row["result"], row["why"]))
        self.assertEqual(sha, self.git(self.repo, "rev-parse", "refs/heads/feat/taken").strip())

    def test_the_deletion_compares_and_swaps(self):
        sha = self.merged_branch("feat/cas")
        self.git(self.repo, "switch", "-q", "feat/cas")
        newer = self.commit(self.repo, "newer.txt")
        self.git(self.repo, "switch", "-q", "main")
        common = worktrees.common_dir(str(self.repo)) or ""
        argv, why = worktrees.delete_branch(str(self.repo), common, "feat/cas", sha)  # the tip an earlier look saw
        self.assertEqual(["update-ref", "--no-deref", "-d", "refs/heads/feat/cas", sha], argv[3:])
        self.assertIn("it moved meanwhile", why or "")
        self.assertEqual(newer, self.git(self.repo, "rev-parse", "refs/heads/feat/cas").strip())


    def test_the_deletion_never_follows_a_symbolic_ref_or_takes_a_protected_branch(self):
        self.git(self.repo, "switch", "-q", "--detach")  # so that no worktree has main
        sha = self.git(self.repo, "rev-parse", "refs/heads/main").strip()
        self.git(self.repo, "symbolic-ref", "refs/heads/alias", "refs/heads/main")
        common = worktrees.common_dir(str(self.repo)) or ""
        worktrees.delete_branch(str(self.repo), common, "alias", sha)
        self.assertEqual(sha, self.git(self.repo, "rev-parse", "--verify", "refs/heads/main").strip())
        self.git(self.repo, "branch", "integrate/batch", sha)
        for name in ("main", "integrate/batch"):
            _, why = worktrees.delete_branch(str(self.repo), common, name, sha)
            self.assertEqual("a protected branch", why)
            self.assertEqual(sha, self.git(self.repo, "rev-parse", "--verify", f"refs/heads/{name}").strip())

    def test_a_worktrees_branch_is_deleted_without_following_a_symbolic_ref(self):
        path = self.worktree("wt", "feat/x")
        steps = worktrees.plan({"kind": "worktree", "id": str(path), "repo": str(self.repo)})
        self.assertEqual(["update-ref", "--no-deref", "-d", "refs/heads/feat/x"], steps[-1][3:7])

    def test_a_bare_repositorys_head_branch_stays(self):
        self.push_main("one.txt")
        self.push_main("two.txt")
        bare = (self.tmp / "bare.git").resolve()
        self.git(self.tmp, "init", "-q", "--bare", str(bare))
        self.git(bare, "remote", "add", "origin", str(self.origin))
        self.git(bare, "fetch", "-q", "origin")
        self.git(bare, "branch", "trunk", "origin/main~2")
        self.git(bare, "branch", "feat/stale", "origin/main~1")
        self.git(bare, "symbolic-ref", "HEAD", "refs/heads/trunk")
        trunk_sha = self.git(bare, "rev-parse", "refs/heads/trunk").strip()
        common = worktrees.common_dir(str(bare)) or ""
        found = worktrees.orphan_branches(str(bare), common, DAY, time.time() + 2 * DAY)
        assert found is not None
        self.assertEqual(["feat/stale"], [item["branch"] for item in found])
        _, why = worktrees.delete_branch(str(bare), common, "trunk", trunk_sha)
        self.assertEqual("HEAD points to it", why)
        self.assertEqual(trunk_sha, self.git(bare, "rev-parse", "--verify", "refs/heads/trunk").strip())
        os.environ["SPAWNFATHER_REPOS"] = str(bare)
        report = self.run_sweep(later=2 * DAY)
        self.assertEqual([("feat/stale", "deleted")],
                         [(row["branch"], row["result"]) for row in report["worktrees"]["branches"]])
        self.assertEqual(trunk_sha, self.git(bare, "rev-parse", "--verify", "refs/heads/trunk").strip())
        # Detached HEAD does not break orphan_branches.
        self.git(bare, "update-ref", "--no-deref", "HEAD", trunk_sha)
        found_detached = worktrees.orphan_branches(str(bare), common, DAY, time.time() + 2 * DAY)
        assert found_detached is not None
        self.assertEqual(["trunk"], [item["branch"] for item in found_detached])

    def test_a_bare_repositorys_head_branch_stays_when_its_linked_worktree_is_removed(self):
        self.push_main("one.txt")
        bare = (self.tmp / "bare-wt.git").resolve()
        self.git(self.tmp, "init", "-q", "--bare", str(bare))
        self.git(bare, "remote", "add", "origin", str(self.origin))
        self.git(bare, "fetch", "-q", "origin")
        self.git(bare, "branch", "trunk", "origin/main~1")
        self.git(bare, "branch", "feat/other", "origin/main~1")
        self.git(bare, "symbolic-ref", "HEAD", "refs/heads/trunk")
        trunk_sha = self.git(bare, "rev-parse", "refs/heads/trunk").strip()
        other_sha = self.git(bare, "rev-parse", "refs/heads/feat/other").strip()
        trunk_wt = (self.tmp / "wt-trunk").resolve()
        other_wt = (self.tmp / "wt-other").resolve()
        self.git(bare, "worktree", "add", "-q", str(trunk_wt), "trunk")
        self.git(bare, "worktree", "add", "-q", str(other_wt), "feat/other")
        items = worktrees.listing(str(bare))
        assert items is not None
        self.assertIsNone(worktrees.branch_tip(str(bare), "trunk", items, str(trunk_wt)))
        self.assertEqual(("feat/other", other_sha),
                         worktrees.branch_tip(str(bare), "feat/other", items, str(other_wt)))
        with mock.patch.object(worktrees, "_head_branch", return_value=(False, None)):
            self.assertIsNone(worktrees.branch_tip(str(bare), "feat/other", items, str(other_wt)))
        steps = worktrees.plan({"kind": "worktree", "id": str(trunk_wt), "repo": str(bare)})
        self.assertFalse(worktrees.deletes_branch(steps))
        for path in (trunk_wt, other_wt):
            self.make_idle(path)
        os.environ["SPAWNFATHER_REPOS"] = str(bare)
        report = self.run_sweep()
        by_id = {row["id"]: row for row in report["worktrees"]["removed"]}
        self.assertEqual({str(trunk_wt), str(other_wt)}, set(by_id))
        self.assertIsNone(by_id[str(trunk_wt)]["delete_branch"])
        self.assertEqual("feat/other", by_id[str(other_wt)]["delete_branch"])
        self.assertFalse(trunk_wt.exists() or other_wt.exists())
        self.assertEqual(trunk_sha, self.git(bare, "rev-parse", "--verify", "refs/heads/trunk").strip())
        self.assertEqual(trunk_sha, self.git(bare, "rev-parse", "--verify", "HEAD").strip())
        self.assertNotEqual(0, subprocess.run(
            ["git", "-C", str(bare), "rev-parse", "--verify", "-q", "refs/heads/feat/other"],
            env={**os.environ, **GIT_ENV}, check=False).returncode)

    def test_unreadable_head_fails_closed(self):
        not_a_repo = self.tmp / "not-a-repo"
        not_a_repo.mkdir()
        self.assertEqual((False, None), worktrees._head_branch(str(not_a_repo)))  # pyright: ignore[reportPrivateUsage]
        with mock.patch.object(worktrees, "git", return_value=(None, "timed out")):
            self.assertEqual((False, None), worktrees._head_branch(str(self.repo)))  # pyright: ignore[reportPrivateUsage]
        sha = self.merged_branch("feat/unreadable-head")
        common = worktrees.common_dir(str(self.repo)) or ""
        with mock.patch.object(worktrees, "_head_branch", return_value=(False, None)):
            self.assertIsNone(worktrees.orphan_branches(str(self.repo), common, DAY, time.time() + 2 * DAY))
            _, why = worktrees.delete_branch(str(self.repo), common, "feat/unreadable-head", sha)
        self.assertEqual("its repository's HEAD cannot be read", why)
        self.assertEqual(sha, self.git(self.repo, "rev-parse", "--verify", "refs/heads/feat/unreadable-head").strip())


class IntegrationWorktreeTests(SweepCase):
    def integration(self, name: str = "integrate/batch") -> Path:
        path = self.tmp / name.replace("/", "-")
        self.git(self.repo, "worktree", "add", "-q", "-b", name, str(path), "main")
        return path.resolve()

    def idle_for(self, path: Path, seconds: float) -> None:
        old = time.time() - seconds
        gitdir = self.git(path, "rev-parse", "--absolute-git-dir").strip()
        for candidate in [str(path), *(os.path.join(gitdir, n) for n in ("HEAD", "index", "logs/HEAD"))]:
            if os.path.exists(candidate):
                os.utime(candidate, (old, old))

    def why(self, report: dict[str, Any], path: Path) -> str:
        (item,) = [i for i in report["unowned_resources"] if i["id"] == str(path)]
        return item["why"]

    def test_a_merged_one_idle_for_a_week_goes_and_its_branch_stays(self):
        path = self.integration()
        sha = self.commit(path, "landed.txt")
        self.git(path, "push", "-q", "origin", "integrate/batch:main")  # promoted
        self.git(self.repo, "fetch", "-q", "origin")
        self.idle_for(path, 8 * DAY)
        planned = self.run_sweep(dry_run=True)
        (row,) = planned["worktrees"]["removed"]
        self.assertEqual((str(path), "would-remove", None), (row["id"], row["result"], row["delete_branch"]))
        self.assertTrue(path.is_dir())
        report = self.run_sweep()
        (row,) = report["worktrees"]["removed"]
        self.assertEqual((str(path), "removed", None), (row["id"], row["result"], row["delete_branch"]))
        self.assertFalse(path.exists())
        self.assertEqual(sha, self.git(self.repo, "rev-parse", "refs/heads/integrate/batch").strip())
        (event,) = [e for e in self.events() if e["kind"] == "resource.stopped"]
        self.assertEqual(1, len(event["details"]["steps"]), "only the worktree removal, no branch deletion")
        self.assertEqual([], self.run_sweep(later=30 * DAY)["worktrees"]["branches"], "nor later, as an orphan")
        self.assertIn("integrate/batch", self.branches())

    def test_one_idle_for_less_than_a_week_stays(self):
        path = self.integration()
        self.idle_for(path, 6 * DAY)  # long past the day a plain worktree needs
        for dry_run in (True, False):
            report = self.run_sweep(dry_run=dry_run)
            self.assertEqual([], report["worktrees"]["removed"])
            self.assertIn("(under 168 h)", self.why(report, path))
        self.assertTrue(path.is_dir())

    def test_an_unmerged_or_dirty_one_stays(self):
        unmerged = self.integration("integrate/unmerged")
        self.commit(unmerged, "pending.txt")
        dirty = self.integration("integrate/dirty")
        (dirty / "notes.txt").write_text("mine")
        locked = self.integration("integrate/locked")
        self.git(self.repo, "worktree", "lock", "--reason", "mine", str(locked))
        for path in (unmerged, dirty, locked):
            self.idle_for(path, 8 * DAY)
        report = self.run_sweep()
        self.assertEqual([], report["worktrees"]["removed"])
        self.assertIn("commits not in origin/main", self.why(report, unmerged))
        self.assertIn("uncommitted or untracked changes", self.why(report, dirty))
        self.assertIn("locked: mine", self.why(report, locked))
        for path in (unmerged, dirty, locked):
            self.assertTrue(path.is_dir())

    def test_one_stays_while_the_landing_lock_is_held(self):
        path = self.integration()
        self.idle_for(path, 8 * DAY)
        lock = Path(worktrees.common_dir(str(self.repo)) or "") / "landing.lock"
        lock.write_text("token 0\nholder lanefather promote\n")
        report = self.run_sweep()
        self.assertEqual([], report["worktrees"]["removed"])
        self.assertIn("Lanefather's landing lock is held", self.why(report, path))
        self.age(lock, 3 * HOUR)  # a lock that old is stale: Lanefather itself takes it over
        self.idle_for(path, 8 * DAY)
        self.assertEqual([str(path)], [i["id"] for i in self.run_sweep()["worktrees"]["removed"]])
        self.assertIn("integrate/batch", self.branches())

    def test_a_protected_branch_still_stays(self):
        path = self.tmp / "on-dev"
        self.git(self.repo, "worktree", "add", "-q", "-b", "dev", str(path), "main")
        self.idle_for(path.resolve(), 30 * DAY)
        report = self.run_sweep()
        self.assertEqual([], report["worktrees"]["removed"])
        self.assertIn("it has dev checked out", self.why(report, path.resolve()))

    def test_one_stays_when_its_git_common_dir_cannot_be_read(self):
        path = self.integration()
        self.idle_for(path, 8 * DAY)
        self.assertEqual("its repository's git common dir cannot be read, so neither can Lanefather's landing lock",
                         worktrees.landing_lock(None))
        with mock.patch.object(worktrees, "common_dir", return_value=None):
            for dry_run in (True, False):
                report = self.run_sweep(dry_run=dry_run)
                self.assertEqual([], report["worktrees"]["removed"])
                self.assertIn("git common dir cannot be read", self.why(report, path))
        self.assertTrue(path.is_dir())

    def test_a_landing_lock_taken_after_the_first_look_keeps_it(self):
        path = self.integration()
        self.idle_for(path, 8 * DAY)
        lock = Path(worktrees.common_dir(str(self.repo)) or "") / "landing.lock"
        real = worktrees.size

        def size_then_lock(given: str) -> Any:
            found = real(given)  # the slow step: a landing starts while du runs
            lock.write_text("token 0\nholder lanefather promote\n")
            return found

        with mock.patch.object(worktrees, "size", size_then_lock):
            report = self.run_sweep()
        self.assertEqual([], report["worktrees"]["removed"])
        self.assertIn("Lanefather's landing lock is held", self.why(report, path))
        self.assertTrue(path.is_dir())

    def test_plan_asks_the_landing_lock_for_the_sweep_only(self):
        path = self.integration()
        self.idle_for(path, 8 * DAY)
        resource = {"kind": "worktree", "id": str(path), "repo": str(self.repo)}
        lock = Path(worktrees.common_dir(str(self.repo)) or "") / "landing.lock"
        lock.write_text("token 0\nholder lanefather promote\n")
        evidence = worktrees.Evidence(keep_branch=True, allow_integration=True)
        with self.assertRaisesRegex(resources.Refused, "landing lock is held"):
            worktrees.plan(resource, idle=7 * DAY, evidence=evidence)
        # `reap --worktree --allow-integration` comes from the one that holds the lock: it is not asked.
        self.assertEqual(1, len(worktrees.plan(resource, evidence=evidence)))

    def test_a_dead_agents_lock_is_not_reported_as_a_branch_deletion(self):
        path = self.integration()
        self.git(self.repo, "worktree", "lock", "--reason", "claude agent test (pid 999999)", str(path))
        self.idle_for(path, 8 * DAY)
        for dry_run in (True, False):
            (row,) = self.run_sweep(dry_run=dry_run)["worktrees"]["removed"]
            self.assertIsNone(row["delete_branch"])
        self.assertFalse(path.exists())
        self.assertIn("integrate/batch", self.branches())
        plain = self.worktree("plain", "feat/plain")
        self.git(self.repo, "worktree", "lock", "--reason", "claude agent test (pid 999999)", str(plain))
        self.make_idle(plain)
        (row,) = self.run_sweep(dry_run=True)["worktrees"]["removed"]
        self.assertEqual("feat/plain", row["delete_branch"])
        os.environ["T3_WORKTREES_DIR"] = ""
        os.environ["SPAWNFATHER_REPOS"] = ""
        (row,) = sweep.gc_worktrees(self.store, dry_run=True, repos=[str(self.repo)], t3_root_dir=str(self.tmp),
                                    idle=0)["removed"]
        self.assertEqual((str(plain), "feat/plain"), (row["id"], row["delete_branch"]))
