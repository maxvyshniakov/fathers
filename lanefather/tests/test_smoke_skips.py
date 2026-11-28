"""Cheaper post-merge smokes (fathers#94): a smoke check the merge does not change and that passed on the previous
tip does not run, and a project can leave its tooling self-tests to the batch gate."""
from __future__ import annotations

import json
from typing import Any
import unittest
import unittest.mock

from support import LaneCase


class SmokeSkipTests(LaneCase):
    def post(self, lane_id: str) -> dict[str, Any]:
        return json.loads((self.state / f"{lane_id}.post-merge.json").read_text())

    def first_lane_smoked_whole(self) -> str:
        """Lane a lands after the integration moved with a change every check reads: its whole smoke runs and passes
        on the merge tree, which the results store keeps."""
        worktree = self.created("a", "lib/**")
        self.commit(worktree, {"lib/api.txt": "foo\nbaz\n"})
        self.lane("check", "a")
        self.integration_moves()
        self.lane("land", "a", "--force-reason", "test")
        self.assertEqual(self.verify_runs()[-1], "checks structure-check,lib-check")
        return self.git(self.integration, "rev-parse", "HEAD^{tree}")

    def test_a_check_the_merge_does_not_change_reuses_the_previous_tips_pass(self):
        previous = self.first_lane_smoked_whole()
        worktree = self.created("b", "docs/**")
        self.commit(worktree, {"docs/install.md": "journey\n"})
        self.lane("check", "b")
        runs = len(self.verify_runs())
        output = self.lane("land", "b", "--force-reason", "test")
        # lib-check is in the smoke but not in b's plan; the merge changes nothing it reads, and it passed on the
        # previous tip's tree.
        self.assertEqual(len(self.verify_runs()), runs)
        self.assertIn(f"lib-check: the merge changes nothing it reads, and it passed on the previous tip's tree "
                      f"{previous[:10]} (post-merge)", output)
        post = self.post("b")
        self.assertEqual((post["kind"], post["status"]), ("skip", "green"))
        self.assertEqual((post["check_results"]["lib-check"]["reused_by"],
                          post["check_results"]["lib-check"]["reused_from"]), ("previous-tip", previous))
        self.assertIn("lib-check", post["skipped"])
        self.assertRegex((self.state / "ledger.log").read_text(), r"post-merge b green skip .*not_rerun=1 ")

    def test_a_check_the_merge_changes_runs_although_it_passed_on_the_previous_tip(self):
        self.first_lane_smoked_whole()
        worktree = self.created("b", "calls/**")
        self.commit(worktree, {"calls/main.txt": "foo\n\n"})
        self.lane("check", "b")
        self.commit(self.integration, {"tooling/moved.txt": "moved again\n"}, "the integration moves again")
        self.lane("land", "b", "--force-reason", "test")
        self.assertEqual(self.verify_runs()[-1], "checks structure-check,lib-check")

    def test_tooling_self_tests_leave_the_smoke_for_the_batch_gate(self):
        config = (self.integration / ".lanefather.toml").read_text()
        config = config.replace('verify = "verify.sh"\n', 'verify = "verify.sh"\ngate_only = ["lib-*"]\n')
        self.commit(self.integration, {".lanefather.toml": config}, "lib-check is a self-test of the tooling")
        worktree = self.created("a", "lib/**")
        self.commit(worktree, {"lib/api.txt": "foo\nbaz\n"})
        self.lane("check", "a")
        self.integration_moves()
        output = self.lane("land", "a", "--force-reason", "test")
        self.assertEqual(self.verify_runs()[-1], "checks structure-check")
        self.assertIn("lib-check: left to the batch gate ([checks] gate_only)", output)
        post = self.post("a")
        self.assertNotIn("lib-check", post["check_results"])
        self.lane("review", "a")
        self.git(self.repo, "branch", "dev", "main")
        self.lane("promote", self.tip(), "--no-push", "--wait", "0")
        self.assertEqual(self.verify_runs()[-1], "FULL structure,lib,native,host-journeys")


class SmokeReuseTableTests(unittest.TestCase):
    """smoke_reuse as a table: what the merged plan selects, what passed where, and gate_only (review of #94)."""

    def run_table(self, passed: dict[str, set[str]], merged: dict[str, Any] | None, gate_only: tuple[str, ...] = (),
                  ) -> tuple[str, list[str], dict[str, str]]:
        from lanefather import config, plan, state
        rows: list[dict[str, Any]] = [{"id": c, "suite": "s", "paths": []} for c in ("lint", "unit", "tools/test-lane.py")]

        def reuse_from_tree(
            _store: state.Store,
            wanted: dict[str, str],
            tree: str,
            _toolchain: Any,
            *,
            platform: str | None = None,
        ) -> dict[str, dict[str, Any]]:
            del platform
            return {c: {"suite": s, "status": "passed", "reused_from": tree, "reused_source": "check"}
                    for c, s in wanted.items() if c in passed.get(tree, set())}

        store = state.Store(config.Config(gate_only=gate_only))
        with unittest.mock.patch.object(plan, "reuse_from_tree", reuse_from_tree):
            kind, kept, _, skips = plan.smoke_reuse(store, "smoke", rows, "M" * 40, None, merged, "P" * 40)
        return kind, [r["id"] for r in kept or []], skips

    def test_the_table(self):
        selects_unit = {"full": False, "selection": [{"id": "unit"}]}
        rows: list[tuple[dict[str, set[str]], dict[str, Any] | None, tuple[str, ...], list[str]]] = [
            # (passed by tree, the merged plan, gate_only, the checks that still run)
            ({}, selects_unit, (), ["lint", "unit", "tools/test-lane.py"]),
            ({"P" * 40: {"lint", "unit"}}, selects_unit, (), ["unit", "tools/test-lane.py"]),  # unit is selected
            ({"P" * 40: {"lint"}}, {"full": True, "selection": []}, (), ["lint", "unit", "tools/test-lane.py"]),
            ({"P" * 40: {"lint"}}, {"full": False, "selection": None}, (), ["lint", "unit", "tools/test-lane.py"]),
            ({"M" * 40: {"unit"}}, selects_unit, (), ["lint", "tools/test-lane.py"]),  # passed on the merge tree
            ({}, selects_unit, ("tools/test-*",), ["lint", "unit"]),
            ({"P" * 40: {"lint"}}, selects_unit, ("tools/test-*",), ["unit"]),
        ]
        for passed, merged, gate_only, running in rows:
            with self.subTest(passed=passed, merged=merged, gate_only=gate_only):
                kind, kept, skips = self.run_table(passed, merged, gate_only)
                self.assertEqual(kept, running)
                self.assertEqual(kind, "smoke")
                self.assertEqual(sorted(skips), sorted({"lint", "unit", "tools/test-lane.py"} - set(running)))
        kind, kept, skips = self.run_table({"P" * 40: {"lint", "unit"}}, selects_unit | {"selection": []},
                                           ("tools/test-*",))
        self.assertEqual((kind, kept), ("skip", []))
        self.assertIn("previous tip", skips["lint"])
        self.assertIn("passed on this merge tree", self.run_table({"M" * 40: {"lint"}}, selects_unit)[2]["lint"])

    def test_unified_reuse_from_receipt_and_checkout_single_load_cache(self):
        import pathlib
        import shutil
        import tempfile

        from lanefather import config, plan, results

        tmp = pathlib.Path(tempfile.mkdtemp(prefix="lane-plan-cache-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "tools").mkdir()
        load_log = tmp / "loads.txt"
        (tmp / "tools" / "verification_plan.py").write_text(
            f"import pathlib\n"
            f"with pathlib.Path({str(load_log)!r}).open('a') as _f:\n"
            f"    _f.write('loaded\\n')\n"
            "SUITES = ('structure', 'lib')\n"
            "class _C:\n"
            "    def __init__(self, cid, suite): self.id, self.suite = cid, suite\n"
            "def checks(root, scratch, selected, keep_going, native_only, jobs=4, **_):\n"
            "    return [c for c in [_C('structure-check', 'structure'), _C('lib-check', 'lib')] if c.suite in selected]\n"
            "def smoke(root): return ['structure-check', 'lib-check']\n"
        )
        cfg = config.Config(plan_module="tools/verification_plan.py")
        checkout = plan.Checkout(cfg, tmp)
        # Multiple queries on the same Checkout load the plan module and checks list only once.
        self.assertEqual(checkout.smoke_checks(), ["structure-check", "lib-check"])
        self.assertEqual(checkout.known_checks(), {"structure-check", "lib-check"})
        self.assertEqual(checkout.suite_owners(["structure", "lib"]),
                         {"structure": {"structure-check"}, "lib": {"lib-check"}})
        self.assertEqual(checkout.smoke_rows(), [
            {"id": "structure-check", "suite": "structure", "paths": []},
            {"id": "lib-check", "suite": "lib", "paths": []},
        ])
        self.assertEqual(len(load_log.read_text().splitlines()), 1)

        # Unified reuse_from_receipt handles both previous-receipt and parent-receipt reuse, including legacy
        # receipts without an explicit `platform` field when `worktree` exists on this host.
        host_plat = results.host_platform(cfg)
        legacy_parent: dict[str, Any] = {
            "lane": "parent-a",
            "head": "1" * 40,
            "tree": "2" * 40,
            "toolchain": None,
            "check_results": {
                "structure-check": {"suite": "structure", "status": "passed"},
                "lib-check": {"suite": "lib", "status": "passed"},
            },
        }
        delta = {"full": False, "selection": [{"id": "structure-check", "suite": "structure", "paths": ["README.md"]}]}
        with (
            unittest.mock.patch.object(checkout, "plan_for", return_value=delta),
            unittest.mock.patch.object(plan.gitops, "git_ok", return_value=True),
        ):
            reused = plan.reuse_from_receipt(
                checkout,
                legacy_parent,
                {"structure-check", "lib-check"},
                toolchain=None,
                worktree=tmp,
                reused_by="parent",
                lane="parent-a",
                receipt_path=str(tmp / "parent-a.receipt.json"),
                platform=host_plat,
            )
        self.assertEqual(list(reused), ["lib-check"])
        self.assertEqual(reused["lib-check"]["reused_by"], "parent")
        self.assertEqual(reused["lib-check"]["reused_lane"], "parent-a")
        self.assertEqual(reused["lib-check"]["reused_receipt"], str(tmp / "parent-a.receipt.json"))


if __name__ == "__main__":
    unittest.main()
