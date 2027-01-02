"""The root check entry: which checks a change selects, the plan Lanefather reads, and the repository rules that
hold the four packages to one lint gate (fathers#116). Run: python3 -m unittest discover -s tools -p 'test_*.py'."""
from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterable
import difflib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import checks  # tools/checks.py, beside this file
import hygiene  # tools/hygiene.py, beside this file
import prepush  # tools/prepush.py, beside this file
import verify  # tools/verify.py, beside this file

ROOT = Path(__file__).resolve().parents[1]
ALWAYS = {"tools", "test hygiene"}


def package(name: str) -> set[str]:
    return {f"{name} lint", f"{name} tests"}


class SelectionTests(unittest.TestCase):
    def selected(self, *paths: str) -> set[str]:
        return set(checks.select(list(paths)).checks)

    def test_a_package_change_selects_that_package_and_the_cheap_root_checks(self) -> None:
        self.assertEqual(
            package("spawnfather")
            | {"slotfather tests", "lanefather tests", "godfather tests", "common tests"}
            | ALWAYS,
            self.selected("spawnfather/spawnfather/reap.py"),
        )
        self.assertEqual(package("lanefather") | package("godfather") | ALWAYS,
                         self.selected("lanefather/README.md", "godfather/src/godfather/views/lanes.py"))

    def test_cross_package_sources_select_dependent_contract_tests(self) -> None:
        self.assertEqual(package("slotfather") | {"godfather tests", "lanefather tests", "common tests"} | ALWAYS,
                         self.selected("slotfather/src/slotfather/state.py"))
        self.assertEqual(package("slotfather") | {"godfather tests", "lanefather tests"} | ALWAYS,
                         self.selected("slotfather/slotfather"))
        self.assertEqual(package("slotfather") | ALWAYS, self.selected("slotfather/tests/test_usage.py"))
        for path in ("spawnfather/spawnfather/events.py", "spawnfather/spawnfather/dashboard.py"):
            with self.subTest(path=path):
                self.assertEqual(
                    package("spawnfather")
                    | {"slotfather tests", "godfather tests", "lanefather tests", "common tests"}
                    | ALWAYS,
                    self.selected(path),
                )
        for path in ("lanefather/lanefather/events.py", "lanefather/lanefather/dashboard.py",
                     "lanefather/lanefather/cli.py"):
            with self.subTest(path=path):
                self.assertEqual(package("lanefather") | {"godfather tests"} | ALWAYS, self.selected(path))
        self.assertEqual(
            package("godfather") | {"tokenfather tests"} | ALWAYS,
            self.selected("godfather/tests/fixtures/changelog/sample.md"),
        )

    def test_common_selects_every_package(self) -> None:
        every = set().union(*(package(name) for name in checks.PACKAGES))
        self.assertEqual(every | package("common") | ALWAYS, self.selected("common/eventcheck.py"))

    def test_shared_rules_select_every_lint_gate(self) -> None:
        lint = {f"{name} lint" for name in checks.PACKAGES}
        self.assertEqual(lint | {"common lint"} | ALWAYS, self.selected("tools/ruff.toml"))
        self.assertEqual(lint | ALWAYS, self.selected("tools/package_check.py"))

    def test_a_workflow_selects_its_package(self) -> None:
        self.assertEqual(package("slotfather") | ALWAYS, self.selected(".github/workflows/slotfather.yml"))
        self.assertEqual(package("common") | ALWAYS, self.selected(".github/workflows/common.yml", "install.py"))
        self.assertEqual(ALWAYS, self.selected(".github/workflows/package.yml"))
        self.assertEqual(ALWAYS, self.selected(".github/workflows/tools.yml"))

    def test_documentation_selects_only_the_cheap_root_checks(self) -> None:
        plan = checks.select(["AGENTS.md", "docs/agents/checks.md", "notes/sha-map.md", "LICENSE"])
        self.assertFalse(plan.full)
        self.assertEqual(ALWAYS, set(plan.checks))

    def test_package_documentation_selects_only_the_cheap_root_checks(self) -> None:
        plan = checks.select(["lanefather/GLOSSARY.md", "slotfather/docs/api.md",
                              "lanefather/docs/adr/0001-real-adapters-before-general-ports.md"])
        self.assertFalse(plan.full)
        self.assertEqual(ALWAYS, set(plan.checks))
        for path in ("lanefather/hooks/pre-commit", "lanefather/tests/fixtures/notes.md"):
            with self.subTest(path=path):
                self.assertEqual(package("lanefather") | ALWAYS, self.selected(path))
        self.assertEqual(package("lanefather") | {"common tests"} | ALWAYS, self.selected("lanefather/install.py"))
        for path in ("lanefather/lanefather/cli.py", "lanefather/lanefather/README.md"):
            with self.subTest(path=path):
                self.assertEqual(package("lanefather") | {"godfather tests"} | ALWAYS, self.selected(path))
        for path, extra in (
            ("lanefather/CHANGELOG.md", package("lanefather")),
            ("slotfather/CHANGELOG.md", package("slotfather")),
            ("slotfather/pyproject.toml", package("slotfather")),
            ("godfather/install.py", package("godfather")),
            ("slotfather/src/slotfather/version.py", package("slotfather") | {"godfather tests", "lanefather tests"}),
            ("spawnfather/spawnfather/__init__.py",
             package("spawnfather") | {"slotfather tests", "lanefather tests", "godfather tests"}),
        ):
            with self.subTest(changelog_path=path):
                self.assertEqual(extra | {"common tests"} | ALWAYS, self.selected(path))

    def test_a_path_no_rule_knows_selects_everything(self) -> None:
        plan = checks.select(["slotfather/x.py", "Makefile"])
        self.assertTrue(plan.full)
        self.assertEqual(["Makefile"], plan.unowned)
        self.assertEqual([check.name for check in checks.CHECKS], list(plan.checks))

    def test_each_check_remembers_the_paths_that_chose_it(self) -> None:
        plan = checks.select(["slotfather/src/slotfather/cli.py", "README.md"])
        self.assertEqual(["slotfather/src/slotfather/cli.py"], plan.checks["godfather tests"])
        self.assertEqual(["slotfather/src/slotfather/cli.py"], plan.checks["lanefather tests"])
        self.assertEqual(["README.md", "slotfather/src/slotfather/cli.py"], plan.checks["tools"])

    def test_root_tooling_selects_the_root_checks_and_gate_runner_edits_select_everything(self) -> None:
        self.assertEqual(ALWAYS, self.selected("tools/prepush.py", "tools/hygiene.py", ".githooks/pre-push",
                                               ".lanefather.toml"))
        for path in ("tools/checks.py", "tools/verify.py"):
            with self.subTest(path=path):
                self.assertEqual(set(checks.NAMES), self.selected(path))
        for path in ("package.json", "bun.lock", "Makefile"):
            with self.subTest(path=path):
                self.assertTrue(checks.select([path]).full)

    def test_cache_keys_isolate_unrelated_packages_and_invalidate_on_declared_inputs(self) -> None:
        root = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ["rm", "-rf", str(root)], check=False)
        git = ["git", "-C", str(root), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
               "-c", "core.hooksPath=/dev/null"]
        subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
        for rel, body in (
            ("lanefather/lanefather/cli.py", "x = 1\n"),
            ("lanefather/lanefather/events.py", "e = 1\n"),
            ("slotfather/src/slotfather/cli.py", "s = 1\n"),
            ("godfather/src/godfather/app.py", "g = 1\n"),
            ("spawnfather/spawnfather/cli.py", "p = 1\n"),
            ("common/eventcheck.py", "c = 1\n"),
            ("tools/checks.py", "# checks\n"),
            ("tools/verify.py", "# verify\n"),
            ("tools/ruff.toml", "# ruff\n"),
        ):
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body)
        subprocess.run([*git, "add", "."], check=True)
        subprocess.run([*git, "commit", "-qm", "base"], check=True)

        def head_tree() -> str:
            return subprocess.run(
                [*git, "rev-parse", "HEAD^{tree}"], capture_output=True, text=True, check=True,
            ).stdout.strip()

        tree1 = head_tree()
        keys1 = checks.cache_keys(root, tree1, checks.NAMES)
        self.assertEqual(tree1, keys1["tools"])
        self.assertEqual(tree1, keys1["test hygiene"])
        self.assertTrue(keys1["lanefather tests"].startswith("inputs:"))

        # Editing lanefather/README.md invalidates lanefather & root checks, not sibling packages.
        (root / "lanefather/README.md").write_text("# lanefather\n")
        subprocess.run([*git, "add", "lanefather/README.md"], check=True)
        subprocess.run([*git, "commit", "-qm", "edit lanefather readme"], check=True)
        tree2 = head_tree()
        keys2 = checks.cache_keys(root, tree2, checks.NAMES)
        self.assertNotEqual(keys1["lanefather tests"], keys2["lanefather tests"])
        self.assertNotEqual(keys1["lanefather lint"], keys2["lanefather lint"])
        self.assertNotEqual(keys1["tools"], keys2["tools"])
        self.assertEqual(keys1["slotfather tests"], keys2["slotfather tests"])
        self.assertEqual(keys1["godfather tests"], keys2["godfather tests"])
        self.assertEqual(keys1["spawnfather tests"], keys2["spawnfather tests"])

        # Editing lanefather/lanefather/cli.py DOES invalidate godfather tests too (not slotfather/spawnfather).
        (root / "lanefather/lanefather/cli.py").write_text("x = 2\n")
        subprocess.run([*git, "commit", "-qam", "edit lanefather cli"], check=True)
        tree3 = head_tree()
        keys3 = checks.cache_keys(root, tree3, checks.NAMES)
        self.assertNotEqual(keys2["godfather tests"], keys3["godfather tests"])
        self.assertEqual(keys2["slotfather tests"], keys3["slotfather tests"])
        self.assertEqual(keys2["spawnfather tests"], keys3["spawnfather tests"])

        # full_tree=True (unowned root files) keys every check on full HEAD^{tree}.
        full_keys = checks.cache_keys(root, tree3, checks.NAMES, full_tree=True)
        self.assertTrue(all(value == tree3 for value in full_keys.values()))

    def test_sibling_package_test_references_are_declared_in_check_inputs(self) -> None:
        """Drift guard: any package test referencing a sibling package directory must declare it in Check.inputs."""
        missing: list[str] = []
        for pkg in checks.PACKAGES:
            declared = checks.CHECKS_BY_NAME[f"{pkg} tests"].inputs
            tests = ROOT / pkg / "tests"
            for path in sorted(tests.rglob("*.py")):
                if "fixtures" in path.relative_to(tests).parts:
                    continue
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                for node in ast.walk(tree):
                    if not (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div)):
                        continue
                    if not (isinstance(node.right, ast.Constant) and isinstance(node.right.value, str)):
                        continue
                    sibling = node.right.value
                    if sibling not in checks.PACKAGES or sibling == pkg:
                        continue
                    left = ast.unparse(node.left)
                    if not (left.endswith(".parent") or ".parents[" in left or left in ("REPOSITORY", "REPO")):
                        continue
                    if not any(spec.startswith(f"{sibling}/") for spec in declared):
                        rel = path.relative_to(ROOT)
                        missing.append(f"{rel}:{node.lineno} references {sibling} ({left} / {sibling!r})")
        self.assertEqual([], missing, "undeclared sibling-package test inputs")


class PlanTests(unittest.TestCase):
    """The answer to `tools/lane-check --changed --base B --plan --json` (lanefather/docs/reference.md)."""

    def repository(self) -> Path:
        root = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ["rm", "-rf", str(root)], check=False)
        git = ["git", "-C", str(root), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
               "-c", "core.hooksPath=/dev/null"]
        subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
        (root / "README.md").write_text("fathers\n")
        subprocess.run([*git, "add", "."], check=True)
        subprocess.run([*git, "commit", "-qm", "base"], check=True)
        (root / "spawnfather").mkdir()
        (root / "spawnfather/reap.py").write_text("")
        subprocess.run([*git, "add", "."], check=True)
        subprocess.run([*git, "commit", "-qm", "change"], check=True)
        (root / "lanefather").mkdir()
        (root / "lanefather/new.py").write_text("")  # untracked: the plan counts it too
        return root

    def test_the_plan_names_lanefather_check_ids_with_the_paths_that_chose_them(self) -> None:
        root = self.repository()
        plan = checks.plan(root, "HEAD~1")
        self.assertEqual({"v": 1, "full": False, "unowned": [], "suites": ["verify"],
                          "paths": ["lanefather/new.py", "spawnfather/reap.py"], "capabilities": ["base"]},
                         {key: plan[key] for key in ("v", "full", "unowned", "suites", "paths", "capabilities")})
        rows = {row["id"]: row for row in plan["checks"]}
        self.assertEqual({"id": "verify:spawnfather%20lint", "suite": "verify", "paths": ["spawnfather/reap.py"],
                          "producer": False}, rows["verify:spawnfather%20lint"])
        self.assertIn("verify:lanefather%20tests", rows)
        self.assertNotIn("verify:slotfather%20tests", rows)
        self.assertEqual(sorted(rows), sorted(f"verify:{checks.encode(name)}" for name in
                                              package("spawnfather") | package("lanefather") | ALWAYS))

    def test_the_plan_for_package_documentation_only_skips_package_checks(self) -> None:
        root = self.repository()
        git = ["git", "-C", str(root), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
               "-c", "core.hooksPath=/dev/null"]
        (root / "lanefather/new.py").unlink()
        (root / "lanefather/GLOSSARY.md").write_text("# Glossary\n")
        subprocess.run([*git, "add", "lanefather/GLOSSARY.md"], check=True)
        subprocess.run([*git, "commit", "-qm", "docs"], check=True)
        plan = checks.plan(root, "HEAD~1")
        self.assertFalse(plan["full"])
        self.assertEqual(["lanefather/GLOSSARY.md"], plan["paths"])
        self.assertEqual(sorted(f"verify:{checks.encode(name)}" for name in ALWAYS),
                         sorted(row["id"] for row in plan["checks"]))

    def test_the_command_line_prints_the_plan_as_json(self) -> None:
        root = self.repository()
        result = subprocess.run([sys.executable, str(ROOT / "tools/lane-check"), "--changed", "--base", "HEAD~1",
                                 "--plan", "--json"], cwd=root, capture_output=True, text=True, check=True)
        self.assertEqual(checks.plan(root, "HEAD~1"), json.loads(result.stdout))

    def test_a_plan_without_its_arguments_is_refused(self) -> None:
        result = subprocess.run([sys.executable, str(ROOT / "tools/lane-check"), "--plan", "--json"],
                                capture_output=True, text=True)
        self.assertEqual(1, result.returncode)
        self.assertIn("--changed --base REF --plan --json", result.stderr)

    def test_a_run_refuses_an_unknown_check_before_it_leases(self) -> None:
        result = subprocess.run([sys.executable, str(ROOT / "tools/lane-check"), "--checks", "verify:nope"],
                                capture_output=True, text=True)
        self.assertEqual((1, "lane-check: unknown check selection\n"), (result.returncode, result.stderr))

    def test_a_run_knows_every_check_by_its_plan_id(self) -> None:
        # The catalog tools/lane-check builds: every check, under the id the plan names it by.
        ids = [f"verify:{checks.encode(check.name)}" for check in checks.CHECKS]
        selection = verify.lane_selection(verify.lane_arguments(["--checks", ",".join(ids)]),
                                          [(i, checks.step(c)) for i, c in zip(ids, checks.CHECKS, strict=True)])
        self.assertEqual(ids, [check_id for check_id, _ in selection])

    def test_ids_are_encoded_as_encode_uri_component_encodes_names(self) -> None:
        self.assertEqual("godfather%20tests", checks.encode("godfather tests"))
        self.assertEqual("a%3Ab-c_d.e!~*'()", checks.encode("a:b-c_d.e!~*'()"))


class SelectedTests(unittest.TestCase):
    """What `checks.py verify` runs: checks.selected, as runner steps."""

    def test_all_selects_every_check_with_its_memory_and_timeout(self) -> None:
        self.assertEqual(checks.CHECKS, checks.selected({"FATHERS_CHECKS": "all"}))
        for check in checks.CHECKS:
            step = checks.step(check)
            self.assertEqual([sys.executable, str(ROOT / "tools/checks.py"), "run", check.name], step.argv)
            self.assertEqual((ROOT, check.memory, check.timeout), (step.cwd, step.memory, step.timeout))
            self.assertGreater(check.memory, 0, check)
        self.assertEqual(30, checks.step(next(c for c in checks.CHECKS if c.name == "lanefather tests")).timeout)

    def test_a_base_narrows_the_selection_to_the_changed_packages(self) -> None:
        names = {check.name for check in checks.selected({"FATHERS_CHECK_BASE": "HEAD"})}
        self.assertTrue(ALWAYS <= names <= set(checks.NAMES))

    def test_no_such_base_selects_everything(self) -> None:
        self.assertEqual(checks.CHECKS, checks.selected({"FATHERS_CHECK_BASE": "refs/heads/no-such-base-235"}))

    def test_an_unknown_selection_is_refused(self) -> None:
        result = subprocess.run([sys.executable, str(ROOT / "tools/checks.py"), "verify"], cwd=ROOT,
                                env={**os.environ, "FATHERS_CHECKS": "some"}, capture_output=True, text=True)
        self.assertEqual(2, result.returncode)
        self.assertIn("FATHERS_CHECKS", result.stderr)

    def test_an_unknown_verify_option_is_refused(self) -> None:
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(2, checks.main(["verify", "--release"]))
        self.assertIn("verify takes --keep-going and --fresh", err.getvalue())

    def test_verify_warns_on_missing_or_custom_hooks_path_without_changing_exit_code(self) -> None:
        root = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ["rm", "-rf", str(root)], check=False)
        git = ["git", "-C", str(root)]
        subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
        (root / ".githooks").mkdir()
        (root / ".githooks" / "pre-push").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        expected_warning = (
            "checks: warning: git core.hooksPath is not '.githooks'; run 'git config core.hooksPath .githooks'\n"
        )

        def run_verify(*, leased: int | None = None) -> tuple[int, str]:
            err = io.StringIO()
            with mock.patch.object(checks, "ROOT", root), \
                    mock.patch.object(checks, "_selected_with_full_tree", return_value=([], False)), \
                    mock.patch.object(checks.runner, "lease_self", return_value=leased), \
                    mock.patch.object(checks.runner, "gate", return_value=0), \
                    mock.patch("sys.stderr", err):
                code = checks.verify([])
            return code, err.getvalue()

        # 1. Unset -> warns once, exit code unchanged.
        code, stderr = run_verify()
        self.assertEqual(0, code)
        self.assertEqual(expected_warning, stderr)

        # 2. Outer lease re-exec -> does not warn before slotfather re-runs verify.
        code, stderr = run_verify(leased=0)
        self.assertEqual(0, code)
        self.assertEqual("", stderr)

        # 3. Configured to .githooks -> silent.
        subprocess.run([*git, "config", "--local", "core.hooksPath", ".githooks"], check=True)
        code, stderr = run_verify()
        self.assertEqual(0, code)
        self.assertEqual("", stderr)

        # 4. Custom value -> warns once and leaves custom value untouched.
        subprocess.run([*git, "config", "--local", "core.hooksPath", "/custom/hooks"], check=True)
        code, stderr = run_verify()
        self.assertEqual(0, code)
        self.assertEqual(expected_warning, stderr)
        configured = subprocess.run(
            [*git, "config", "--local", "--get", "core.hooksPath"], capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertEqual("/custom/hooks", configured)

        # 5. Non-git directory -> silent no-op.
        non_git = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ["rm", "-rf", str(non_git)], check=False)
        (non_git / ".githooks").mkdir()
        (non_git / ".githooks" / "pre-push").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            checks.warn_hooks_path(non_git, dict(os.environ))
        self.assertEqual("", err.getvalue())


WORKFLOWS = ROOT / ".github/workflows"
CALLERS = (*checks.PACKAGES, "common")


def floor(text: str) -> str:
    found = re.search(r"^\s+floor: '(3\.\d+)'$", text, re.M)
    assert found, "no floor"
    return found[1]


def parse_workflow_event_paths(text: str) -> dict[str, list[str]]:
    """Extract `on.push.paths` and `on.pull_request.paths` from a caller workflow without PyYAML."""
    events: dict[str, list[str]] = {"push": [], "pull_request": []}
    in_on = False
    event: str | None = None
    in_paths = False
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if indent == 0:
            in_on = stripped == "on:"
            event = None
            in_paths = False
            continue
        if not in_on:
            continue
        if indent == 2:
            in_paths = False
            key = stripped.partition(":")[0]
            event = key if key in events else None
            continue
        if event is None:
            continue
        if indent == 4:
            in_paths = stripped == "paths:"
            continue
        if in_paths and indent >= 6:
            match = re.match(r"-\s+(?:'([^']+)'|\"([^\"]+)\"|(\S+))\s*$", stripped)
            if match:
                events[event].append(match.group(1) or match.group(2) or match.group(3))
    return events


def uncovered_workflow_inputs(workflow: str, text: str, inputs: Iterable[str]) -> list[str]:
    """Return human-readable failures for any Check.inputs entry not covered by push and pull_request paths."""
    event_paths = parse_workflow_event_paths(text)
    failures: list[str] = []
    for event in ("push", "pull_request"):
        raw_globs = event_paths.get(event, ())
        for glob in raw_globs:
            if glob.startswith("!"):
                failures.append(f"{workflow}.yml ({event}): negated path pattern {glob!r} is not allowed")
        patterns = [hygiene.glob_pattern(glob) for glob in raw_globs if not glob.startswith("!")]
        for spec in inputs:
            if spec.endswith("/"):
                shallow = f"{spec}__probe__"
                deep = f"{spec}nested/deep/__probe__"
                covered = any(pattern.match(shallow) and pattern.match(deep) for pattern in patterns)
            else:
                covered = any(pattern.match(spec) for pattern in patterns)
            if not covered:
                failures.append(f"{workflow}.yml ({event}): uncovered input {spec!r}")
    return failures


class WorkflowTests(unittest.TestCase):
    """One reusable workflow (package.yml) the five call with their name, paths and floor (fathers#120)."""

    def test_the_five_workflows_differ_only_in_package_name_paths_and_floor(self) -> None:
        def shape(name: str) -> str:
            text = (WORKFLOWS / f"{name}.yml").read_text().replace(name, "PACKAGE")
            text = re.sub(r"^\s+- '[^']+'\n", "", text, flags=re.M)  # the paths that trigger it
            return re.sub(r"^(\s+floor: )'3\.\d+'$", r"\1FLOOR", text, flags=re.M)
        reference = shape("slotfather")
        self.assertIn("uses: ./.github/workflows/package.yml", reference)
        for name in CALLERS:
            with self.subTest(workflow=name):
                self.assertEqual(reference, shape(name))

    def test_each_floor_is_the_installers_and_the_pyprojects(self) -> None:
        for name in checks.PACKAGES:
            with self.subTest(package=name):
                wanted = floor((WORKFLOWS / f"{name}.yml").read_text())
                installer = re.search(r"^MIN_PYTHON = \((\d+), (\d+)\)$", (ROOT / name / "install.py").read_text(),
                                      re.M)
                assert installer, f"{name}/install.py has no MIN_PYTHON"
                self.assertEqual(wanted, f"{installer[1]}.{installer[2]}")
                declared = re.search(r'^requires-python = ">=(3\.\d+)"(?:\s|$)',
                                     (ROOT / name / "pyproject.toml").read_text(), re.M)
                if declared:
                    self.assertEqual(wanted, declared[1])
        self.assertEqual("3.11", floor((WORKFLOWS / "common.yml").read_text()))  # common/ and install.py: 3.11

    # One case per package, so a regression in one is not hidden behind another's expected failure.
    def declares_requires_python(self, name: str) -> None:
        text = (ROOT / name / "pyproject.toml").read_text()
        self.assertRegex(text, r'(?m)^requires-python = ">=3\.\d+"(?:\s|$)', name)

    def test_slotfather_declares_requires_python(self) -> None:
        self.declares_requires_python("slotfather")

    def test_lanefather_declares_requires_python(self) -> None:
        self.declares_requires_python("lanefather")

    def test_spawnfather_declares_requires_python(self) -> None:
        self.declares_requires_python("spawnfather")

    def test_godfather_declares_requires_python(self) -> None:
        self.declares_requires_python("godfather")

    def test_tokenfather_declares_requires_python(self) -> None:
        self.declares_requires_python("tokenfather")

    def test_the_reusable_workflow_runs_only_the_two_ubuntu_jobs(self) -> None:
        text = (WORKFLOWS / "package.yml").read_text()
        legs = re.findall(r"- os: (\S+)\n\s+python: \$\{\{ inputs\.(floor|newest) \}\}(\n\s+lint: true)?", text)
        self.assertEqual(["ubuntu-24.04", "ubuntu-latest"], re.findall(r"^\s*- os: (\S+)$", text, re.M))
        self.assertEqual([("ubuntu-24.04", "floor", ""), ("ubuntu-latest", "newest", "\n            lint: true")], legs)
        steps = re.findall(r"^      - name: .+\n(?:        if: (.+)\n)?        run: (.+)$", text, re.M)
        self.assertEqual([("", 'python -m pip install -r "$PACKAGE/requirements-dev.txt"'),
                          ("matrix.lint", 'python tools/checks.py run "$PACKAGE lint"'),
                          ("", 'python tools/checks.py run "$PACKAGE tests"')], steps)
        for name in CALLERS:
            self.assertIn(f"{name} lint", checks.NAMES)
            self.assertIn(f"{name} tests", checks.NAMES)

    def test_caller_workflows_cover_all_declared_check_inputs(self) -> None:
        for name in CALLERS:
            with self.subTest(workflow=name):
                declared = dict.fromkeys((
                    *checks.CHECKS_BY_NAME[f"{name} lint"].inputs,
                    *checks.CHECKS_BY_NAME[f"{name} tests"].inputs,
                ))
                text = (WORKFLOWS / f"{name}.yml").read_text(encoding="utf-8")
                self.assertEqual([], uncovered_workflow_inputs(name, text, declared))

        # Negative test: dropping a cross-package path fails naming the workflow and uncovered input.
        slotfather_text = (WORKFLOWS / "slotfather.yml").read_text(encoding="utf-8")
        slotfather_inputs = dict.fromkeys((
            *checks.CHECKS_BY_NAME["slotfather lint"].inputs,
            *checks.CHECKS_BY_NAME["slotfather tests"].inputs,
        ))
        dropped = slotfather_text.replace("      - 'spawnfather/spawnfather/**'\n", "")
        self.assertEqual(
            [
                "slotfather.yml (push): uncovered input 'spawnfather/spawnfather/'",
                "slotfather.yml (pull_request): uncovered input 'spawnfather/spawnfather/'",
            ],
            uncovered_workflow_inputs("slotfather", dropped, slotfather_inputs),
        )
        # Shallow glob (`dir/*`) must not satisfy a directory prefix (`dir/`).
        shallow = slotfather_text.replace(
            "      - 'spawnfather/spawnfather/**'\n", "      - 'spawnfather/spawnfather/*'\n",
        )
        self.assertEqual(
            [
                "slotfather.yml (push): uncovered input 'spawnfather/spawnfather/'",
                "slotfather.yml (pull_request): uncovered input 'spawnfather/spawnfather/'",
            ],
            uncovered_workflow_inputs("slotfather", shallow, slotfather_inputs),
        )
        # Negated path patterns (`!pattern`) must be rejected.
        negated = slotfather_text.replace(
            "      - 'spawnfather/spawnfather/**'\n",
            "      - 'spawnfather/spawnfather/**'\n      - '!spawnfather/spawnfather/**'\n",
        )
        self.assertEqual(
            [
                "slotfather.yml (push): negated path pattern '!spawnfather/spawnfather/**' is not allowed",
                "slotfather.yml (pull_request): negated path pattern '!spawnfather/spawnfather/**' is not allowed",
            ],
            uncovered_workflow_inputs("slotfather", negated, slotfather_inputs),
        )

    def test_tools_workflow_runs_unfiltered_on_push_and_pull_request(self) -> None:
        text = (WORKFLOWS / "tools.yml").read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^  push:$")
        self.assertRegex(text, r"(?m)^  pull_request:$")
        self.assertEqual({"push": [], "pull_request": []}, parse_workflow_event_paths(text))
        self.assertIn('python tools/checks.py run "tools"', text)
        self.assertIn('python tools/checks.py run "test hygiene"', text)


RECURSIVE_CHECK_OK_RE = re.compile(r"#[ \t]*recursive-check-ok:[ \t]*\S+")
COPY_OK_RE = re.compile(r"#[ \t]*copy-ok:[ \t]*\S+")
SLEEP_OK_RE = re.compile(r"#[ \t]*sleep-ok:[ \t]*\S+")
SHELL_SLEEP_RE = re.compile(r"\bsleep\s+(\d+(?:\.\d+)?|\.\d+)\b")
TOKEN_RE = re.compile(r"\w+|\S")
NEAR_COPY_THRESHOLD = 0.85
PACKAGE_NAME_RE = re.compile(r"(?i)\b(?:" + "|".join(checks.PACKAGES) + r")\b")
# Shrink-only ratchet for embedded shell sleeps (0.2s <= s < 30s) in executed test scripts (fathers#219, #289).
EMBEDDED_SHELL_SLEEP_BASELINE: dict[str, int] = {
    "slotfather/tests/test_session.py": 1,
    "slotfather/tests/test_usage.py": 1,
}
DATA_ONLY_CALLEES = frozenset({"proc", "Proc", "_replace", "new_request", "markers", "self_matching", "owns_itself"})
EQUALITY_ASSERTS = frozenset({"assertEqual", "assertNotEqual"})


def find_recursive_checks_run_violations(source: str) -> list[str]:
    """Lines in `source` that spawn `checks.py run ...` without `# recursive-check-ok: <reason>`."""
    lines = source.splitlines()
    tree = ast.parse(source)
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func_text = ast.unparse(node.func)
        subprocess_calls = ("run", "Popen", "call", "check_output", "check_call")
        if not (func_text.startswith("subprocess.") or func_text in subprocess_calls):
            continue
        arg_node = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "args"), None)
        if arg_node is None:
            continue
        first_arg = ast.unparse(arg_node)
        if "checks.py" not in first_arg:
            continue
        if not re.search(r"""['"]run['"]|\brun\b""", first_arg):
            continue
        start = node.lineno
        end = getattr(node, "end_lineno", start) or start
        snippet = "\n".join(lines[max(0, start - 2) : end])
        if not RECURSIVE_CHECK_OK_RE.search(snippet):
            violations.append(f"line {start}: {lines[start - 1].strip()}")
    return violations


def _call_name(call: ast.Call) -> tuple[str | None, str | None]:
    """(receiver_name_or_none, callee_name) for an ast.Call."""
    func = call.func
    if isinstance(func, ast.Name):
        return None, func.id
    if isinstance(func, ast.Attribute):
        recv = func.value.id if isinstance(func.value, ast.Name) else None
        return recv, func.attr
    return None, None


def _extract_target_names(target: ast.AST) -> set[str] | None:
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, (ast.Tuple, ast.List)):
        names: set[str] = set()
        for elt in target.elts:
            sub = _extract_target_names(elt)
            if sub is None:
                return None
            names.update(sub)
        return names or None
    return None


def _is_bool_assert_message(node: ast.AST, call: ast.Call) -> bool:
    recv, name = _call_name(call)
    if recv != "self" or name not in ("assertTrue", "assertFalse"):
        return False
    if len(call.args) >= 2 and call.args[1] is node:
        return True
    return any(kw.arg == "msg" and kw.value is node for kw in call.keywords)


def _use_feeds_data_only_call(
    use: ast.AST,
    parents: dict[ast.AST, ast.AST],
    local_call_helpers: set[str],
) -> bool:
    child: ast.AST = use
    cursor = parents.get(use)
    while cursor is not None:
        if isinstance(cursor, ast.keyword):
            child = cursor
            cursor = parents.get(cursor)
            continue
        if isinstance(cursor, ast.Call):
            if _is_data_only_call(cursor, local_call_helpers):
                return True
            arg = child.value if isinstance(child, ast.keyword) else child
            return _is_bool_assert_message(arg, cursor)
        if isinstance(cursor, (ast.Tuple, ast.List)):
            child = cursor
            cursor = parents.get(cursor)
            continue
        return False
    return False


def _for_loop_uses_are_data_only(
    loop: ast.For,
    parents: dict[ast.AST, ast.AST],
    local_call_helpers: set[str],
) -> bool:
    target_names = _extract_target_names(loop.target)
    if not target_names:
        return False
    target_uses = [
        n
        for stmt in (*loop.body, *loop.orelse)
        for n in ast.walk(stmt)
        if isinstance(n, ast.Name) and n.id in target_names and isinstance(n.ctx, ast.Load)
    ]
    return bool(target_uses) and all(
        _use_feeds_data_only_call(t_use, parents, local_call_helpers) for t_use in target_uses
    )


def _is_data_only_call(call: ast.Call, local_call_helpers: set[str]) -> bool:
    recv, name = _call_name(call)
    if name in DATA_ONLY_CALLEES:
        return True
    if name in EQUALITY_ASSERTS and recv == "self":
        return True
    return name == "call" and recv != "subprocess" and "call" in local_call_helpers


def _dict_string_keys(node: ast.Dict) -> set[str]:
    return {k.value for k in node.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}


def _is_non_executed_string(
    node: ast.Constant,
    parents: dict[ast.AST, ast.AST],
    local_call_helpers: set[str],
    tree: ast.AST,
) -> bool:
    parent = parents.get(node)
    # 1. Dict keys, or "command" values inside JSON-fixture dicts containing "type"/"input" (or nested under "input").
    if isinstance(parent, ast.Dict):
        if any(key is node for key in parent.keys):
            return True
        for key, value in zip(parent.keys, parent.values, strict=False):
            if value is node and isinstance(key, ast.Constant) and key.value == "command":
                keys = _dict_string_keys(parent)
                if "type" in keys or "input" in keys:
                    return True
                grand = parents.get(parent)
                if isinstance(grand, ast.Dict):
                    grand_keys = _dict_string_keys(grand)
                    if "type" in grand_keys and any(
                        isinstance(gk, ast.Constant) and gk.value == "input" and gv is parent
                        for gk, gv in zip(grand.keys, grand.values, strict=False)
                    ):
                        return True
    # 2. Direct or keyword argument to a provably non-executed constructor / classifier / equality assert.
    cursor: ast.AST | None = parent
    while cursor is not None:
        if isinstance(cursor, ast.keyword):
            cursor = parents.get(cursor)
            continue
        if isinstance(cursor, ast.Call) and _is_data_only_call(cursor, local_call_helpers):
            return True
        if isinstance(cursor, (ast.Tuple, ast.List)):
            cursor = parents.get(cursor)
            continue
        break
    # 3. Assigned to a local variable `x = "...{}..."` whose only uses are `x.format(...)` inside a data-only call,
    #    or inside a tuple/list `xs = (...)` whose only use is `for item in xs:` feeding a data-only call.
    assign = parent
    in_collection = False
    if isinstance(assign, (ast.Tuple, ast.List)):
        assign = parents.get(assign)
        in_collection = True
    if isinstance(assign, ast.Assign) and len(assign.targets) == 1:
        target = assign.targets[0]
        if isinstance(target, ast.Name):
            var_name = target.id
            enclosing: ast.AST | None = assign
            scope_types = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)
            while enclosing is not None and not isinstance(enclosing, scope_types):
                enclosing = parents.get(enclosing)
            if enclosing is not None:
                uses = [
                    n for n in ast.walk(enclosing)
                    if isinstance(n, ast.Name) and n.id == var_name and isinstance(n.ctx, ast.Load)
                ]
                if uses and not in_collection and assign.value is node:
                    all_data_only = True
                    for use in uses:
                        use_parent = parents.get(use)
                        if (
                            isinstance(use_parent, ast.Attribute)
                            and use_parent.attr == "format"
                            and isinstance(parents.get(use_parent), ast.Call)
                        ):
                            fmt_call = parents[use_parent]
                            outer = parents.get(fmt_call)
                            if isinstance(outer, ast.keyword):
                                outer = parents.get(outer)
                            if isinstance(outer, ast.Call) and _is_data_only_call(outer, local_call_helpers):
                                continue
                        all_data_only = False
                        break
                    if all_data_only:
                        return True
                if (
                    uses
                    and in_collection
                    and assign.value is parent
                    and all(
                        isinstance(parents.get(use), ast.For)
                        and parents[use].iter is use  # type: ignore[attr-defined]
                        and _for_loop_uses_are_data_only(
                            parents[use], parents, local_call_helpers  # type: ignore[arg-type]
                        )
                        for use in uses
                    )
                ):
                    return True
    return False


def find_embedded_shell_sleeps(source: str) -> list[tuple[int, str]]:
    """String literals in `source` with embedded shell `sleep <0.2..29.9>` without `# sleep-ok: <reason>`."""
    lines = source.splitlines()
    tree = ast.parse(source)
    parents: dict[ast.AST, ast.AST] = {}
    local_call_helpers: set[str] = set()
    for parent in ast.walk(tree):
        if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)) and parent.name == "call":
            local_call_helpers.add("call")
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        secs = [float(match.group(1)) for match in SHELL_SLEEP_RE.finditer(node.value)]
        if not any(0.2 <= value < 30.0 for value in secs):
            continue
        if _is_non_executed_string(node, parents, local_call_helpers, tree):
            continue
        start = node.lineno
        end = getattr(node, "end_lineno", start) or start
        snippet = "\n".join(lines[max(0, start - 2) : end])
        if not SLEEP_OK_RE.search(snippet):
            found.append((start, node.value))
    return found


def normalize_test_source(text: str) -> str:
    """Normalize package names and strip comments/blank lines for cross-package near-copy detection."""
    replaced = PACKAGE_NAME_RE.sub("PACKAGE", text)
    kept = [
        line.strip()
        for line in replaced.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    return "\n".join(kept)


def find_near_copy_test_files(
    files_by_package: dict[str, dict[str, str]],
    threshold: float = NEAR_COPY_THRESHOLD,
) -> list[tuple[str, str, float]]:
    """Cross-package test file pairs whose normalized token similarity exceeds `threshold` without `# copy-ok:`."""
    entries: list[tuple[str, str, list[str], int, Counter[str]]] = []
    for pkg, pkg_files in sorted(files_by_package.items()):
        for rel_path, raw_text in sorted(pkg_files.items()):
            if COPY_OK_RE.search(raw_text):
                continue
            tokens = TOKEN_RE.findall(normalize_test_source(raw_text))
            entries.append((pkg, rel_path, tokens, len(tokens), Counter(tokens)))

    violations: list[tuple[str, str, float]] = []
    for index, (_pkg_a, path_a, tok_a, len_a, cnt_a) in enumerate(entries):
        for _pkg_b, path_b, tok_b, len_b, cnt_b in entries[index + 1 :]:
            total = len_a + len_b
            if total == 0 or 2 * min(len_a, len_b) <= threshold * total:
                continue
            common = sum(count if count < cnt_b[tok] else cnt_b[tok] for tok, count in cnt_a.items() if tok in cnt_b)
            if 2 * common <= threshold * total:
                continue
            ratio = difflib.SequenceMatcher(None, tok_a, tok_b).ratio()
            if ratio > threshold:
                violations.append((path_a, path_b, ratio))
    return violations


class CommandTests(unittest.TestCase):
    def test_commands_maps_checks_to_their_working_directory_and_argv(self) -> None:
        self.assertEqual(
            (ROOT, [[sys.executable, "-m", "unittest", "discover", "-s", "common/tests"]]),
            checks.commands("common tests"),
        )
        self.assertEqual(
            (ROOT / "slotfather", [[sys.executable, "tools/check.py"]]),
            checks.commands("slotfather lint"),
        )
        self.assertEqual(
            (ROOT / "godfather", [[sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", "tests"]]),
            checks.commands("godfather tests"),
        )
        self.assertEqual((ROOT, [[sys.executable, "tools/hygiene.py"]]), checks.commands("test hygiene"))
        self.assertIn(".githooks/pre-push", checks.commands("tools")[1][-1])
        with self.assertRaisesRegex(ValueError, "unknown check"):
            checks.commands("nosuch check")

    def test_run_dispatches_in_process_without_spawning_real_suites(self) -> None:
        calls: list[tuple[list[str], Path, dict[str, str]]] = []
        hygiene = ROOT, [[sys.executable, "tools/hygiene.py"]]

        def fake_run(argv: list[str], *, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
            calls.append((argv, cwd, env))
            return subprocess.CompletedProcess(argv, 0)

        with mock.patch.object(checks.subprocess, "run", side_effect=fake_run), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(0, checks.run("test hygiene"))

        self.assertEqual(1, len(calls))
        argv, cwd, env = calls[0]
        self.assertEqual(hygiene, (cwd, [argv]))
        self.assertEqual("1", env.get("PYRIGHT_PYTHON_IGNORE_WARNINGS"))

        with mock.patch.object(checks, "run_unittest_parallel", return_value=0) as parallel_mock, \
                mock.patch.object(checks.subprocess, "run", side_effect=AssertionError("unexpected subprocess")), \
                mock.patch.dict(os.environ, {"FATHERS_TEST_WORKERS": "3"}):
            for pkg in checks.PACKAGES:
                self.assertIn(pkg, checks.PARALLEL_TEST_PACKAGES)
                self.assertEqual(0, checks.run(f"{pkg} tests"))
            self.assertEqual(len(checks.PACKAGES), parallel_mock.call_count)
            parallel_mock.reset_mock()
            self.assertEqual(0, checks.run("common tests"))
        parallel_mock.assert_called_once()
        self.assertEqual((ROOT, ["-s", "common/tests"]), parallel_mock.call_args.args[:2])
        self.assertEqual("1", parallel_mock.call_args.args[2].get("PYRIGHT_PYTHON_IGNORE_WARNINGS"))
        common = {key: parallel_mock.call_args.kwargs[key] for key in ("package", "home", "requirements")}
        self.assertEqual({"package": "common", "home": ROOT / "common",
                          "requirements": ROOT / "common" / "requirements-dev.txt"}, common)

    def test_a_property_test_of_common_runs_with_commons_pins_from_the_root(self) -> None:
        """fathers#322: they run from the root, which has no requirements-dev.txt of its own."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests = root / "common" / "tests"
            tests.mkdir(parents=True)
            plain, properties = tests / "test_plain.py", tests / "test_plan_properties.py"
            properties.write_text("from hypothesis import given\n")
            through_uv = ["uv", "run", "--quiet", "--no-project", "--python", sys.executable, "--with-requirements",
                          str(root / "common" / "requirements-dev.txt"), "python"]

            def ran() -> dict[str, list[str]]:
                """The interpreter `common tests` runs each file (or the folder) with."""
                found: dict[str, list[str]] = {}

                def fake_run(argv: list[str], *, cwd: Path, **_kwargs: object) -> subprocess.CompletedProcess[str]:
                    self.assertEqual(root, cwd)
                    found[argv[-1]] = argv[:argv.index("-m")]
                    self.assertEqual(["-m", "unittest", "discover", "-s", "common/tests"],
                                     argv[argv.index("-m"):][:5])
                    return subprocess.CompletedProcess(argv, 0, stdout="", stderr="Ran 1 test in 0.010s\n\nOK\n")

                with mock.patch.object(checks, "ROOT", root), \
                        mock.patch.object(checks.importlib.util, "find_spec", return_value=None), \
                        mock.patch.object(checks.shutil, "which", return_value="/bin/uv"), \
                        mock.patch.object(checks.subprocess, "run", side_effect=fake_run), \
                        mock.patch.object(checks, "_test_timings_path", return_value=None), \
                        mock.patch.dict(os.environ, {"FATHERS_TEST_WORKERS": "2"}), \
                        mock.patch("sys.stdout", new_callable=io.StringIO), \
                        mock.patch("sys.stderr", new_callable=io.StringIO):
                    self.assertEqual(0, checks.run("common tests"))
                return found

            self.assertEqual({"common/tests": through_uv}, ran())
            plain.write_text("import unittest\n")
            self.assertEqual({plain.name: [sys.executable], properties.name: through_uv}, ran())

    def test_no_recursive_checks_run_subprocesses_in_test_checks(self) -> None:
        own_source = Path(__file__).read_text(encoding="utf-8")
        self.assertEqual([], find_recursive_checks_run_violations(own_source))

        bad_source = (
            "import subprocess, sys\n"
            'subprocess.run([sys.executable, "tools/checks.py", "run", "common tests"])\n'
        )
        self.assertEqual(1, len(find_recursive_checks_run_violations(bad_source)))

        empty_reason = bad_source.strip() + "  # recursive-check-ok:   \n"
        self.assertEqual(1, len(find_recursive_checks_run_violations(empty_reason)))

        exempt_source = bad_source.strip() + "  # recursive-check-ok: intentional recursion test\n"
        self.assertEqual([], find_recursive_checks_run_violations(exempt_source))


class ParallelRunnerTests(unittest.TestCase):
    """Safe parallel test-file execution in tools/checks.py (fathers#209)."""

    def test_workers_default_is_bounded_and_env_overridable(self) -> None:
        default = checks.test_workers({})
        self.assertGreaterEqual(default, 1)
        self.assertLessEqual(default, checks.MAX_DEFAULT_TEST_WORKERS)
        self.assertEqual(1, checks.test_workers({"FATHERS_TEST_WORKERS": "1"}))
        self.assertEqual(3, checks.test_workers({"FATHERS_TEST_WORKERS": "3"}))
        self.assertEqual(6, checks.test_workers({"FATHERS_TEST_WORKERS": "6", "SLOTFATHER_SLOTS": "2"}))
        with mock.patch.object(checks.os, "cpu_count", return_value=8):
            self.assertEqual(2, checks.test_workers({"SLOTFATHER_SLOTS": "1"}))
            self.assertEqual(2, checks.test_workers({"SLOTFATHER_SLOTS": "2"}))
            self.assertEqual(3, checks.test_workers({"SLOTFATHER_SLOTS": "3"}))
            self.assertEqual(4, checks.test_workers({"SLOTFATHER_SLOTS": "8"}))
            self.assertEqual(2, checks.test_workers({"SLOTFATHER_LEASE": "lease-1", "SLOTFATHER_COUNT": "2"}))
            self.assertEqual(2, checks.test_workers({"FATHERS_VERIFY_SLOTS": "2"}))
            self.assertEqual(4, checks.test_workers({"SLOTFATHER_COUNT": "2"}))  # ignored without SLOTFATHER_LEASE
            for invalid in ("", "0", "-1", "abc"):
                with self.subTest(invalid_slot=invalid):
                    self.assertEqual(4, checks.test_workers({"SLOTFATHER_SLOTS": invalid}))
                    self.assertEqual(
                        4, checks.test_workers({"SLOTFATHER_LEASE": "lease-1", "SLOTFATHER_COUNT": invalid}),
                    )
                    self.assertEqual(4, checks.test_workers({"FATHERS_VERIFY_SLOTS": invalid}))
        for bad in ("0", "-2", "lots"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                checks.test_workers({"FATHERS_TEST_WORKERS": bad})

    def test_discover_test_files_sorts_and_skips_non_package_subdirectories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests = root / "tests"
            (tests / "fixtures").mkdir(parents=True)
            (tests / "pkg").mkdir()
            (tests / "pkg" / "__init__.py").write_text("")
            (tests / "test_b.py").write_text("")
            (tests / "test_a.py").write_text("")
            (tests / "support.py").write_text("")
            (tests / "fixtures" / "test_ignored.py").write_text("")
            (tests / "pkg" / "test_nested.py").write_text("")
            found, top = checks.discover_test_files(root, ["-s", "tests", "-p", "test_*.py"])
            self.assertIsNone(top)
            self.assertEqual(["tests/pkg/test_nested.py", "tests/test_a.py", "tests/test_b.py"],
                             [path.relative_to(root).as_posix() for path in found])

    def test_every_test_file_of_a_package_is_discovered(self) -> None:
        """fathers#314: discovery passes over a folder without `__init__.py` in silence, and an oracle in it would
        never run. Fixtures are no tests of ours, and `perf/` suites are run by hand."""
        for name in checks.PACKAGES:
            tests = checks.ROOT / name / "tests"
            found, _ = checks.discover_test_files(checks.ROOT / name, checks.TESTS[name])
            written = {path for path in tests.rglob("test_*.py")
                       if not {"fixtures", "perf"} & set(path.relative_to(tests).parts)}
            with self.subTest(package=name):
                self.assertEqual(set(), written - set(found), "add an __init__.py to its folder")

    def test_a_property_test_runs_with_the_packages_pins_and_other_files_with_this_python(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests = root / "tests"
            tests.mkdir()
            plain, properties = tests / "test_plain.py", tests / "test_plan_properties.py"
            plain.write_text('NOTE = "from hypothesis import given"\n')
            properties.write_text("import unittest\n\nfrom hypothesis import given\n")
            through_uv = ["uv", "run", "--quiet", "--no-project", "--python", sys.executable, "--with-requirements",
                          str(root / "requirements-dev.txt"), "python"]
            for installed, uv, expected in ((None, "/bin/uv", through_uv), (object(), "/bin/uv", [sys.executable]),
                                            (None, None, [sys.executable])):
                with self.subTest(installed=installed is not None, uv=uv), \
                        mock.patch.object(checks.importlib.util, "find_spec", return_value=installed), \
                        mock.patch.object(checks.shutil, "which", return_value=uv):
                    self.assertEqual([sys.executable], checks.test_python(root, [plain]))
                    self.assertEqual(expected, checks.test_python(root, [plain, properties]))
                    argv = checks._file_unittest_argv(root, properties, None)
                    self.assertEqual([*expected, "-m", "unittest", "discover", "-s", "tests", "-p", properties.name],
                                     argv)

    def test_one_worker_runs_only_the_property_tests_through_uv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            (root / "tests" / "test_install.py").write_text("import unittest\n")
            (root / "tests" / "test_plan_properties.py").write_text("from hypothesis import given\n")
            ran: dict[str, str] = {}

            def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                ran[argv[-1]] = argv[0]
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="Ran 1 test in 0.010s\n\nOK\n")

            with mock.patch.object(checks.importlib.util, "find_spec", return_value=None), \
                    mock.patch.object(checks.shutil, "which", return_value="/bin/uv"), \
                    mock.patch.object(checks.subprocess, "run", side_effect=fake_run), \
                    mock.patch("sys.stdout", new_callable=io.StringIO), \
                    mock.patch("sys.stderr", new_callable=io.StringIO):
                code = checks.run_unittest_parallel(root, ["-s", "tests", "-p", "test_*.py"], {}, workers=1,
                                                    max_workers=1, timings_path=root / checks.TEST_TIMINGS_RECORD)
            self.assertEqual(0, code)
            self.assertEqual({"test_install.py": sys.executable, "test_plan_properties.py": "uv"}, ran)

    def _run_parallel_helper(self, root: Path, workers: int,
                             home: Path | None = None) -> subprocess.CompletedProcess[str]:
        script = (
            f"import os, pathlib, sys; sys.path.insert(0, {str(ROOT / 'tools')!r}); "
            "import checks; "
            f"sys.exit(checks.run_unittest_parallel(pathlib.Path({str(root)!r}), "
            f"['-s', 'tests', '-p', 'test_*.py'], dict(os.environ), {workers}, "
            f"home={'None' if home is None else f'pathlib.Path({str(home)!r})'}))"
        )
        return subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60)

    def test_parallel_runner_aggregates_passing_files_and_skips(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests = root / "tests"
            tests.mkdir()
            (tests / "test_a.py").write_text(
                "import unittest\n"
                "class A(unittest.TestCase):\n"
                "    def test_one(self): self.assertEqual(1, 1)\n"
                "    @unittest.skip('demo')\n"
                "    def test_skip(self): pass\n"
            )
            (tests / "test_b.py").write_text(
                "import unittest\n"
                "class B(unittest.TestCase):\n"
                "    def test_two(self): self.assertEqual(2, 2)\n"
            )
            result = self._run_parallel_helper(root, workers=2)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertRegex(result.stderr, r"(?m)^Ran 3 tests in ")
            self.assertIn("OK (skipped=1)", result.stderr)

    def test_parallel_runner_reports_failures_in_deterministic_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests = root / "tests"
            tests.mkdir()
            (tests / "test_a.py").write_text(
                "import unittest\n"
                "class A(unittest.TestCase):\n"
                "    def test_fail_a(self): self.fail('boom-a')\n"
            )
            (tests / "test_b.py").write_text(
                "import unittest\n"
                "class B(unittest.TestCase):\n"
                "    def test_ok(self): pass\n"
            )
            (tests / "test_c.py").write_text(
                "import unittest\n"
                "class C(unittest.TestCase):\n"
                "    def test_fail_c(self): self.fail('boom-c')\n"
            )
            result = self._run_parallel_helper(root, workers=3)
            self.assertNotEqual(0, result.returncode)
            pos_a = result.stderr.find("=== FAIL: tests/test_a.py")
            pos_c = result.stderr.find("=== FAIL: tests/test_c.py")
            self.assertGreaterEqual(pos_a, 0, result.stderr)
            self.assertGreater(pos_c, pos_a, result.stderr)
            self.assertIn("boom-a", result.stderr)
            self.assertIn("boom-c", result.stderr)
            self.assertIn("FAILED (files=2: tests/test_a.py, tests/test_c.py)", result.stderr)

    def test_schedule_prefers_recorded_timings_over_file_size(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests = root / "tests"
            tests.mkdir()
            small_slow = tests / "test_a_small_slow.py"
            large_fast = tests / "test_b_large_fast.py"
            medium = tests / "test_c_medium.py"
            small_slow.write_text("# tiny\n")
            large_fast.write_text("# " + ("x" * 2000) + "\n")
            medium.write_text("# " + ("y" * 500) + "\n")
            files = [small_slow, large_fast, medium]

            # Without timings, largest file schedules first.
            size_order = [files[i].name for i in checks.schedule_test_files(root, files, {})]
            self.assertEqual(["test_b_large_fast.py", "test_c_medium.py", "test_a_small_slow.py"], size_order)

            # With recorded timings, slower small file schedules before larger-but-faster file.
            timings = {
                "tests/test_a_small_slow.py": 8.5,
                "tests/test_b_large_fast.py": 0.4,
                "tests/test_c_medium.py": 2.1,
            }
            timed_order = [files[i].name for i in checks.schedule_test_files(root, files, timings)]
            self.assertEqual(["test_a_small_slow.py", "test_c_medium.py", "test_b_large_fast.py"], timed_order)

    def test_missing_or_corrupt_timings_file_falls_back_to_size_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests = root / "tests"
            tests.mkdir()
            small = tests / "test_a_small.py"
            large = tests / "test_b_large.py"
            small.write_text("# small\n")
            large.write_text("# " + ("x" * 1000) + "\n")
            files = [small, large]

            missing = root / "missing-timings.json"
            missing_timings = checks.load_test_timings(missing, "lanefather")
            self.assertEqual({}, missing_timings)
            self.assertEqual(
                ["test_b_large.py", "test_a_small.py"],
                [files[i].name for i in checks.schedule_test_files(root, files, missing_timings)],
            )

            corrupt = root / "corrupt-timings.json"
            corrupt_payloads = (
                "{not valid json",
                "[]",
                '{"v": 1, "packages": "nope"}',
                '{"v": 1, "packages": {"lanefather": {"tests/test_a_small.py": "bad"}}}',
            )
            for payload in corrupt_payloads:
                with self.subTest(payload=payload):
                    corrupt.write_text(payload, encoding="utf-8")
                    loaded = checks.load_test_timings(corrupt, "lanefather")
                    self.assertEqual({}, loaded)
                    self.assertEqual(
                        ["test_b_large.py", "test_a_small.py"],
                        [files[i].name for i in checks.schedule_test_files(root, files, loaded)],
                    )

    def test_parallel_runner_persists_timings_and_uses_them_on_next_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests = root / "tests"
            tests.mkdir()
            timings_path = root / checks.TEST_TIMINGS_RECORD
            (tests / "test_a_small.py").write_text(
                "import unittest\n"
                "class A(unittest.TestCase):\n"
                "    def test_one(self): self.assertEqual(1, 1)\n"
            )
            (tests / "test_b_large.py").write_text(
                "import unittest\n"
                "# " + ("x" * 1500) + "\n"
                "class B(unittest.TestCase):\n"
                "    def test_two(self): self.assertEqual(2, 2)\n"
            )
            # Pre-seed an unrelated package to verify persistence preserves other packages.
            timings_path.write_text(
                json.dumps({"v": 1, "packages": {"other": {"tests/test_other.py": 1.25}}}),
                encoding="utf-8",
            )
            with mock.patch("sys.stdout", new_callable=io.StringIO), \
                    mock.patch("sys.stderr", new_callable=io.StringIO):
                code = checks.run_unittest_parallel(
                    root, ["-s", "tests", "-p", "test_*.py"], dict(os.environ), workers=2,
                    timings_path=timings_path, package="sample",
                )
            self.assertEqual(0, code)
            saved = json.loads(timings_path.read_text(encoding="utf-8"))
            self.assertEqual(1, saved["v"])
            self.assertEqual({"tests/test_other.py": 1.25}, saved["packages"]["other"])
            sample_timings = saved["packages"]["sample"]
            self.assertEqual({"tests/test_a_small.py", "tests/test_b_large.py"}, set(sample_timings))
            self.assertTrue(all(isinstance(v, (int, float)) and v >= 0 for v in sample_timings.values()))

            # Corrupt the file and verify run_unittest_parallel still succeeds and heals it.
            timings_path.write_text("{corrupt", encoding="utf-8")
            with mock.patch("sys.stdout", new_callable=io.StringIO), \
                    mock.patch("sys.stderr", new_callable=io.StringIO):
                code = checks.run_unittest_parallel(
                    root, ["-s", "tests", "-p", "test_*.py"], dict(os.environ), workers=2,
                    timings_path=timings_path, package="sample",
                )
            self.assertEqual(0, code)
            healed = json.loads(timings_path.read_text(encoding="utf-8"))
            self.assertEqual({"tests/test_a_small.py", "tests/test_b_large.py"}, set(healed["packages"]["sample"]))

            # Verify dispatch order respects recorded timings when workers=2 runs with mocked subprocess.run.
            timings_path.write_text(
                json.dumps({"v": 1, "packages": {"sample": {
                    "tests/test_a_small.py": 12.0,
                    "tests/test_b_large.py": 0.2,
                }}}),
                encoding="utf-8",
            )
            submitted_indices: list[int] = []
            real_submit = checks.ThreadPoolExecutor.submit

            def recording_submit(
                pool: object, fn: object, *args: object, **kwargs: object,
            ) -> object:
                if args and isinstance(args[0], int):
                    submitted_indices.append(args[0])
                return real_submit(pool, fn, *args, **kwargs)  # type: ignore[arg-type]

            def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="Ran 1 test in 0.010s\n\nOK\n")

            with mock.patch.object(checks.ThreadPoolExecutor, "submit", recording_submit), \
                    mock.patch.object(checks.subprocess, "run", side_effect=fake_run), \
                    mock.patch("sys.stdout", new_callable=io.StringIO), \
                    mock.patch("sys.stderr", new_callable=io.StringIO):
                code = checks.run_unittest_parallel(
                    root, ["-s", "tests", "-p", "test_*.py"], dict(os.environ), workers=2,
                    timings_path=timings_path, package="sample",
                )
            self.assertEqual(0, code)
            # Sorted discovered files are [test_a_small.py (0), test_b_large.py (1)]; recorded timings put 0 first.
            self.assertEqual([0, 1], submitted_indices)

    def test_elastic_workers_scale_up_as_sibling_verify_steps_finish(self) -> None:
        with mock.patch.object(checks.os, "cpu_count", return_value=10):
            self.assertEqual(6, checks.max_test_workers({"SLOTFATHER_SLOTS": "2"}, available_slots=4))
            self.assertEqual(8, checks.max_test_workers({"SLOTFATHER_SLOTS": "3"}, available_slots=5))
            self.assertEqual(8, checks.max_test_workers({}))
            self.assertEqual(3, checks.max_test_workers({"FATHERS_TEST_WORKERS": "3", "SLOTFATHER_SLOTS": "2"}))
        with mock.patch.object(checks.os, "cpu_count", return_value=4):
            self.assertEqual(4, checks.max_test_workers({}))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests = root / "tests"
            tests.mkdir()
            running_dir = root / "running"
            running_dir.mkdir()
            for marker in ("0", "1", "2"):
                (running_dir / marker).write_text("")
            self.assertEqual(2, checks.target_test_workers(2, 6, str(running_dir)))
            (running_dir / "2").unlink()
            self.assertEqual(4, checks.target_test_workers(2, 6, str(running_dir)))
            (running_dir / "1").unlink()
            self.assertEqual(6, checks.target_test_workers(2, 6, str(running_dir)))
            self.assertEqual(6, checks.target_test_workers(2, 6, None))

            # Verify run_unittest_parallel scales concurrency from 2 -> 6 when sibling markers disappear.
            for idx in range(8):
                (tests / f"test_{idx:02d}.py").write_text(
                    "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n"
                )
            for marker in ("0", "1", "2"):
                (running_dir / marker).write_text("")

            import threading
            lock = threading.Lock()
            active = 0
            max_seen = 0
            started_count = 0
            gate = threading.Event()
            reached_six = threading.Event()

            def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                nonlocal active, max_seen, started_count
                with lock:
                    active += 1
                    started_count += 1
                    max_seen = max(max_seen, active)
                    seq = started_count
                    if active >= 6:
                        reached_six.set()
                if seq == 1:
                    # Drop sibling markers while the first two workers are active -> pool should scale to 6.
                    (running_dir / "1").unlink(missing_ok=True)
                    (running_dir / "2").unlink(missing_ok=True)
                    reached_six.wait(timeout=5.0)
                    gate.set()
                else:
                    gate.wait(timeout=5.0)
                with lock:
                    active -= 1
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="Ran 1 test in 0.010s\n\nOK\n")

            env = {**os.environ, "FATHERS_VERIFY_RUNNING_DIR": str(running_dir)}
            with mock.patch.object(checks.subprocess, "run", side_effect=fake_run), \
                    mock.patch("sys.stdout", new_callable=io.StringIO), \
                    mock.patch("sys.stderr", new_callable=io.StringIO):
                code = checks.run_unittest_parallel(
                    root, ["-s", "tests", "-p", "test_*.py"], env, workers=2, max_workers=6,
                    timings_path=root / "timings.json", package="elastic",
                )
            self.assertEqual(0, code)
            self.assertGreaterEqual(max_seen, 6, f"expected scale-up to 6 workers, observed max={max_seen}")

    def test_slotfather_available_gates_elastic_workers_and_fails_closed(self) -> None:
        with mock.patch.object(checks.os, "cpu_count", return_value=12):
            # 2-slot lease without SLOTFATHER_LEASE_CORES: defaults to 3 cores/slot, capped at slots * 3 = 6.
            for avail, expected in ((0, 2), (1, 5), (2, 6), (4, 6)):
                with self.subTest(slots=2, avail=avail):
                    self.assertEqual(
                        expected,
                        checks.max_test_workers({"SLOTFATHER_SLOTS": "2"}, available_slots=avail),
                    )
            # 12-core 4-slot automatic queue (SLOTFATHER_SLOTS=2, SLOTFATHER_LEASE_CORES=6).
            for avail, expected in ((0, 2), (1, 5), (2, 6)):
                with self.subTest(queue="auto-12c-4s", avail=avail):
                    self.assertEqual(
                        expected,
                        checks.max_test_workers(
                            {"SLOTFATHER_SLOTS": "2", "SLOTFATHER_LEASE_CORES": "6"},
                            available_slots=avail,
                        ),
                    )
            # 12-core 12-slot fixed 1-core/slot queue: bounded below 1.5 * SLOTFATHER_LEASE_CORES = 3.
            self.assertEqual(
                3,
                checks.max_test_workers(
                    {"SLOTFATHER_SLOTS": "2", "SLOTFATHER_LEASE_CORES": "2"},
                    available_slots=4,
                ),
            )
            # Invalid or non-positive SLOTFATHER_LEASE_CORES falls back to 3 cores/slot.
            for bad in ("0", "-4", "abc"):
                with self.subTest(bad_lease_cores=bad):
                    self.assertEqual(
                        5,
                        checks.max_test_workers(
                            {"SLOTFATHER_SLOTS": "2", "SLOTFATHER_LEASE_CORES": bad},
                            available_slots=1,
                        ),
                    )
            # 3-slot lease: capped at MAX_SOLO_TEST_WORKERS = 8.
            self.assertEqual(3, checks.max_test_workers({"SLOTFATHER_LEASE": "l", "SLOTFATHER_COUNT": "3"},
                                                        available_slots=0))
            self.assertEqual(8, checks.max_test_workers({"SLOTFATHER_LEASE": "l", "SLOTFATHER_COUNT": "3"},
                                                        available_slots=2))
            # FATHERS_VERIFY_SLOTS alone is not gated on slotfather available.
            with mock.patch.object(checks, "_slotfather_available", side_effect=AssertionError("should not probe")):
                self.assertEqual(6, checks.max_test_workers({"FATHERS_VERIFY_SLOTS": "2"}))

        # 8-core 2-slot full-machine lease (avail=0 because this lease owns all slots): scales to 6.
        with mock.patch.object(checks.os, "cpu_count", return_value=8):
            self.assertEqual(
                6,
                checks.max_test_workers(
                    {"SLOTFATHER_SLOTS": "2", "SLOTFATHER_LEASE_CORES": "8"},
                    available_slots=0,
                ),
            )

        # _slotfather_available fails closed to 0 on missing binary, error, timeout, or non-integer stdout.
        self.assertEqual(0, checks._slotfather_available({"PATH": ""}))
        with mock.patch.object(checks.shutil, "which", return_value="/fake/slotfather"):
            with mock.patch.object(
                checks, "_REAL_SUBPROCESS_RUN",
                return_value=subprocess.CompletedProcess(["slotfather", "available"], 0, "5\n", ""),
            ):
                self.assertEqual(5, checks._slotfather_available({}))
            for side_effect in (
                OSError("exec failed"),
                subprocess.TimeoutExpired(["slotfather", "available"], 1.5),
            ):
                with self.subTest(exc=type(side_effect).__name__), \
                        mock.patch.object(checks, "_REAL_SUBPROCESS_RUN", side_effect=side_effect):
                    self.assertEqual(0, checks._slotfather_available({}))
            for code, stdout in ((1, "5\n"), (0, "not-a-number\n"), (0, ""), (0, "-3\n")):
                with self.subTest(code=code, stdout=stdout), mock.patch.object(
                    checks, "_REAL_SUBPROCESS_RUN",
                    return_value=subprocess.CompletedProcess(["slotfather", "available"], code, stdout, ""),
                ):
                    self.assertEqual(0, checks._slotfather_available({}))

    def test_ceiling_fn_throttles_and_expands_parallel_runner_live(self) -> None:
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests = root / "tests"
            tests.mkdir()
            for idx in range(6):
                (tests / f"test_{idx:02d}.py").write_text(
                    "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n"
                )

            lock = threading.Lock()
            current_limit = 2
            active = 0
            max_while_throttled = 0
            max_overall = 0
            throttled_phase = True
            started_two = threading.Event()
            release_throttled = threading.Event()
            reached_five = threading.Event()
            release_all = threading.Event()

            def ceiling_fn() -> int:
                with lock:
                    return current_limit

            def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                nonlocal active, max_while_throttled, max_overall, current_limit, throttled_phase
                with lock:
                    active += 1
                    if throttled_phase:
                        max_while_throttled = max(max_while_throttled, active)
                    max_overall = max(max_overall, active)
                    now_active = active
                    if now_active == 2 and throttled_phase:
                        started_two.set()
                    if now_active >= 5:
                        reached_five.set()
                if now_active == 1 and throttled_phase:
                    started_two.wait(timeout=5.0)
                    # While throttled at 2, give the dispatch loop a moment to confirm no 3rd starts.
                    release_throttled.wait(timeout=0.15)
                    with lock:
                        throttled_phase = False
                        current_limit = 6
                    reached_five.wait(timeout=5.0)
                    release_all.set()
                else:
                    release_all.wait(timeout=5.0)
                with lock:
                    active -= 1
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="Ran 1 test in 0.010s\n\nOK\n")

            out = io.StringIO()
            env = {k: v for k, v in os.environ.items() if k != "FATHERS_VERIFY_RUNNING_DIR"}
            with mock.patch.object(checks.subprocess, "run", side_effect=fake_run), \
                    mock.patch("sys.stdout", out), \
                    mock.patch("sys.stderr", new_callable=io.StringIO):
                code = checks.run_unittest_parallel(
                    root, ["-s", "tests", "-p", "test_*.py"], env,
                    workers=2, max_workers=6, timings_path=root / "timings.json",
                    package="gated", ceiling_fn=ceiling_fn,
                )
            self.assertEqual(0, code)
            self.assertIn("(6 files, 2..6 workers)", out.getvalue())
            self.assertEqual(2, max_while_throttled)
            self.assertGreaterEqual(max_overall, 5)

    def test_direct_leased_run_keeps_potential_ceiling_when_avail_is_zero_at_start(self) -> None:
        captured: dict[str, object] = {}

        def fake_parallel(
            directory: Path, discover_args: list[str], environment: dict[str, str], workers: int, *,
            max_workers: int | None = None, ceiling_fn: object = None, **_kwargs: object,
        ) -> int:
            captured["directory"] = directory
            captured["workers"] = workers
            captured["max_workers"] = max_workers
            captured["ceiling_fn"] = ceiling_fn
            return 0

        env = {"PATH": os.environ.get("PATH", ""), "SLOTFATHER_SLOTS": "2", "SLOTFATHER_LEASE_CORES": "6"}
        avail_values = iter([0, 2])
        clock_values = iter([100.0, 100.5, 103.0])
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(checks.os, "cpu_count", return_value=12), \
                mock.patch.object(checks, "_slotfather_available", side_effect=lambda _env: next(avail_values)), \
                mock.patch.object(checks.time, "monotonic", side_effect=lambda: next(clock_values)), \
                mock.patch.object(checks, "run_unittest_parallel", side_effect=fake_parallel):
            self.assertEqual(0, checks.run("lanefather tests"))
            self.assertEqual(2, captured["workers"])
            self.assertEqual(6, captured["max_workers"])
            ceiling_fn = captured["ceiling_fn"]
            assert callable(ceiling_fn)
            self.assertEqual(2, ceiling_fn())  # T=100.0 -> avail=0 -> 2
            self.assertEqual(2, ceiling_fn())  # T=100.5 -> cached
            self.assertEqual(6, ceiling_fn())  # T=103.0 -> TTL expired, avail=2 -> expands to 6

    def test_parallel_runner_fails_and_reaps_leaked_background_child(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests = root / "tests"
            tests.mkdir()
            pid_env_file = root / "leaked-env.pid"
            pid_scrub_file = root / "leaked-scrub.pid"
            (tests / "test_leak_env.py").write_text(
                "import pathlib, subprocess, sys, unittest\n"
                "class LeakEnv(unittest.TestCase):\n"
                "    def test_leak(self):\n"
                "        p = subprocess.Popen(\n"
                "            [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
                "            start_new_session=True,\n"
                "            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
                "        )\n"
                f"        pathlib.Path({str(pid_env_file)!r}).write_text(str(p.pid), encoding='utf-8')\n"
            )
            (tests / "test_leak_scrubbed.py").write_text(
                "import pathlib, subprocess, sys, tempfile, unittest\n"
                "class LeakScrubbed(unittest.TestCase):\n"
                "    def test_leak(self):\n"
                "        sub = tempfile.mkdtemp()  # mkdtemp-ok: cleaned by runner file_tmp\n"
                "        p = subprocess.Popen(\n"
                "            [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
                "            cwd=sub, env={}, start_new_session=True,\n"
                "            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
                "        )\n"
                f"        pathlib.Path({str(pid_scrub_file)!r}).write_text(str(p.pid), encoding='utf-8')\n"
            )

            def _cleanup_pids() -> None:
                import contextlib
                import signal
                for pf in (pid_env_file, pid_scrub_file):
                    if pf.exists():
                        with contextlib.suppress(OSError, ValueError):
                            os.kill(int(pf.read_text(encoding="utf-8").strip()), signal.SIGKILL)

            self.addCleanup(_cleanup_pids)

            result = self._run_parallel_helper(root, workers=2)
            self.assertNotEqual(0, result.returncode, result.stderr)
            pid_env = int(pid_env_file.read_text(encoding="utf-8").strip())
            pid_scrub = int(pid_scrub_file.read_text(encoding="utf-8").strip())
            self.assertIn("tests/test_leak_env.py", result.stderr)
            self.assertIn("tests/test_leak_scrubbed.py", result.stderr)
            self.assertIn(f"pid={pid_env}", result.stderr)
            self.assertIn(f"pid={pid_scrub}", result.stderr)
            for pid in (pid_env, pid_scrub):
                with self.subTest(pid=pid), self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)

    def test_stage_b_reaps_only_under_home(self) -> None:
        """fathers#322: `common tests` runs from the root, where a sibling package's checks run too."""
        import contextlib
        import signal

        def kill(pid_file: Path) -> None:
            with contextlib.suppress(OSError, ValueError):
                os.kill(int(pid_file.read_text(encoding="utf-8")), signal.SIGKILL)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            pids = {name: root / f"{name}.pid" for name in ("common", "sibling")}
            for name, pid_file in pids.items():
                (root / name).mkdir()
                (root / "tests" / f"test_{name}.py").write_text(  # env={}: no token, so only Stage B can find it
                    "import pathlib, subprocess, sys, unittest\n"
                    "class Leak(unittest.TestCase):\n"
                    "    def test_leak(self):\n"
                    "        p = subprocess.Popen(\n"
                    "            [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
                    f"            cwd={str(root / name)!r}, env={{}}, start_new_session=True,\n"
                    "            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
                    "        )\n"
                    f"        pathlib.Path({str(pid_file)!r}).write_text(str(p.pid), encoding='utf-8')\n"
                )
            result = self._run_parallel_helper(root, workers=2, home=root / "common")
            leaked, spared = (int(pids[name].read_text(encoding="utf-8")) for name in ("common", "sibling"))
            try:
                self.assertEqual(1, result.returncode, result.stderr)
                self.assertIn("suite leaked 1 orphan process(es)", result.stderr)
                self.assertIn(f"pid={leaked} ", result.stderr)
                self.assertNotIn(f"pid={spared} ", result.stderr)
                with self.assertRaises(ProcessLookupError):
                    os.kill(leaked, 0)
                os.kill(spared, 0)  # still runs
            finally:
                kill(pids["common"])
                kill(pids["sibling"])

    def test_stage_b_ignores_preexisting_process_reparented_mid_suite(self) -> None:
        import contextlib
        import signal

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests = root / "tests"
            tests.mkdir()
            parent = subprocess.Popen(
                [
                    sys.executable, "-c",
                    (
                        "import signal, subprocess, sys, threading; "
                        "child = subprocess.Popen("
                        "[sys.executable, '-c', 'import time; time.sleep(60)'], "
                        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
                        "print(child.pid, flush=True); "
                        "stop = threading.Event(); "
                        "signal.signal(signal.SIGTERM, lambda *_: stop.set()); "
                        "stop.wait(60)"
                    ),
                ],
                cwd=root,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            assert parent.stdout is not None
            child_pid = int(parent.stdout.readline().strip())
            parent.stdout.close()

            def _cleanup() -> None:
                with contextlib.suppress(OSError):
                    os.kill(child_pid, signal.SIGKILL)
                with contextlib.suppress(OSError):
                    parent.kill()
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    parent.wait(timeout=5)

            self.addCleanup(_cleanup)

            (tests / "test_reparent.py").write_text(
                "import os, signal, subprocess, threading, unittest\n"
                "class Reparent(unittest.TestCase):\n"
                "    def test_reparent_parent_exits(self):\n"
                f"        os.kill({parent.pid}, signal.SIGTERM)\n"
                "        for _ in range(100):\n"
                f"            cmd = ['ps', '-o', 'ppid=', '-p', {str(child_pid)!r}]\n"
                "            out = subprocess.check_output(cmd, text=True)\n"
                f"            if out.strip() and out.strip() != {str(parent.pid)!r}:\n"
                "                break\n"
                "            threading.Event().wait(0.02)\n"
                "        ppid = out.strip()\n"
                f"        self.assertTrue(ppid and ppid != {str(parent.pid)!r}, ppid)\n"
                "        self.assertNotEqual(str(os.getpid()), ppid)\n"
            )
            (tests / "test_peer.py").write_text(
                "import unittest\nclass Peer(unittest.TestCase):\n    def test_ok(self): pass\n"
            )

            result = self._run_parallel_helper(root, workers=2)
            self.assertEqual(0, result.returncode, result.stderr)
            # Pre-existing process reparented to PID 1 mid-suite must still be alive.
            os.kill(child_pid, 0)


class RepositoryRuleTests(unittest.TestCase):
    """One lint gate for the four packages: the same file, the same pinned tools, the shared Ruff rules."""

    def test_no_node_or_bun_tooling(self) -> None:
        # The installed commands and their checks are standard-library Python (fathers#235).
        for name in ("package.json", "bun.lock", "bunfig.toml", "repo-kit.config.mjs", "test-hygiene-baseline.json"):
            with self.subTest(file=name):
                self.assertFalse((ROOT / name).exists())

    def test_the_hooks_are_one_executable_python_pre_push(self) -> None:
        self.assertEqual(["pre-push"], sorted(path.name for path in (ROOT / ".githooks").iterdir()))
        hook = ROOT / ".githooks/pre-push"
        self.assertTrue(os.access(hook, os.X_OK))
        self.assertTrue(hook.read_text().startswith("#!/usr/bin/env python3\n"))
        self.assertIn("import prepush", hook.read_text())

    def test_lanefather_names_lane_leases_with_the_runners_prefix(self) -> None:
        text = (ROOT / ".lanefather.toml").read_text()
        self.assertIn(f'slot_env = "{verify.SLOT_ENV}"', text)
        self.assertIn('verify = "tools/lane-check"', text)

    def test_every_run_of_this_repositorys_checks_asks_for_the_configured_slots(self) -> None:
        configured = tomllib.loads((ROOT / ".lanefather.toml").read_text(encoding="utf-8"))["checks"]["slots"]
        asked: list[str | int] = []

        def lease(slots: str | int, *_: object, **__: object) -> int:
            asked.append(slots)
            return 0

        tip = "refs/heads/dev " + "a" * 40 + " refs/heads/dev " + "0" * 40 + "\n"
        environment = {key: value for key, value in os.environ.items() if key != "FATHERS_VERIFY_SLOTS"}
        with mock.patch.object(verify, "lease_self", lease), mock.patch.object(prepush, "pending", return_value=None), \
                mock.patch.dict(os.environ, environment, clear=True):
            checks.verify([])
            prepush.main(tip, ["pre-push"])
            verify.lane(["--jobs", "4"], [("verify:a", verify.Step("a", ["true"]))], root=ROOT, command=["lane-check"])
        self.assertEqual([configured] * 3, [int(slots) for slots in asked])

    def test_lanefather_config_wires_promote_install_and_deploy_steps(self) -> None:
        data = tomllib.loads((ROOT / ".lanefather.toml").read_text(encoding="utf-8"))
        self.assertNotIn("install", data)
        promote = data.get("promote")
        self.assertIsInstance(promote, dict)
        assert isinstance(promote, dict)
        self.assertEqual(
            [{"name": "install", "argv": ["python3", "install.py", "all", "--expect", "{sha}"]}],
            promote.get("install"),
        )
        self.assertEqual(
            [{"name": "deploy", "argv": ["python3", "install.py", "all", "--deploy", "{host}", "--expect", "{sha}"]}],
            promote.get("deploy"),
        )

    def test_the_packages_carry_one_check_py(self) -> None:
        reference = (ROOT / "slotfather/tools/check.py").read_bytes()
        self.assertLessEqual(len(reference.splitlines()), 15)
        self.assertIn(b"package_check", reference)
        for name in checks.PACKAGES:
            with self.subTest(package=name):
                self.assertEqual(reference, (ROOT / name / "tools/check.py").read_bytes())

    def test_the_packages_pin_the_same_ruff_and_pyright(self) -> None:
        pins: dict[str, set[str]] = {"ruff": set(), "pyright": set()}
        for name in (*checks.PACKAGES, "common"):
            text = (ROOT / name / "requirements-dev.txt").read_text()
            for tool, versions in pins.items():
                found = re.search(rf"^{tool}==(\S+)", text, re.M)
                self.assertIsNotNone(found, f"{name}/requirements-dev.txt pins no {tool}")
                assert found
                versions.add(found[1])
        self.assertEqual({"ruff": 1, "pyright": 1}, {tool: len(versions) for tool, versions in pins.items()}, pins)

    def test_property_tests_run_one_pinned_hypothesis_on_the_fixed_profile(self) -> None:
        """fathers#302: a package with property tests pins Hypothesis, all of them the same; each such file loads the
        derandomized `ci` profile; nothing outside a tests directory imports it."""
        pins: dict[str, str] = {}
        for name in (*checks.PACKAGES, "common"):
            found = re.search(r"^hypothesis==(\S+)$", (ROOT / name / "requirements-dev.txt").read_text(), re.M)
            if found:
                pins[name] = found[1]
        self.assertLessEqual(len(set(pins.values())), 1, pins)
        with_properties: set[str] = set()
        for path in sorted(path for name in (*checks.PACKAGES, "common") for path in (ROOT / name).rglob("*.py")):
            relative = path.relative_to(ROOT)
            source = path.read_text(encoding="utf-8")
            if ".venv" in relative.parts or not re.search(r"^\s*(?:from|import) hypothesis\b", source, re.M):
                continue
            with self.subTest(file=relative.as_posix()):
                self.assertEqual("tests", relative.parts[1], "only a test may import Hypothesis")
                self.assertRegex(source, checks.PROPERTY_TEST_RE, "the runner looks for a top-level import")
                self.assertRegex(source, r'(?m)^settings\.load_profile\("ci"\)$')
                with_properties.add(relative.parts[0])
        self.assertEqual(set(pins), with_properties)
        self.assertLessEqual({"slotfather", "godfather", "lanefather"}, with_properties)

    def test_every_package_extends_the_shared_ruff_rules_without_its_own_selection(self) -> None:
        for name in checks.PACKAGES:
            with self.subTest(package=name):
                text = (ROOT / name / "pyproject.toml").read_text()
                self.assertIn('extend = "../tools/ruff.toml"', text)
                self.assertNotRegex(text, r"(?m)^(extend-)?select\s*=")

    def test_no_package_carries_a_type_baseline(self) -> None:
        for name in checks.PACKAGES:
            with self.subTest(package=name):
                self.assertFalse(
                    (ROOT / name / "tools/type-baseline.json").exists(),
                    f"{name}/tools/type-baseline.json must not exist; all packages run at zero baseline",
                )

    def test_no_package_overrides_shared_ruff_ignores(self) -> None:
        for name in checks.PACKAGES:
            with self.subTest(package=name):
                data = tomllib.loads((ROOT / name / "pyproject.toml").read_text(encoding="utf-8"))
                lint = data.get("tool", {}).get("ruff", {}).get("lint", {})
                self.assertNotIn(
                    "ignore",
                    lint,
                    f"{name}/pyproject.toml must not define tool.ruff.lint.ignore (clobbers ../tools/ruff.toml)",
                )
                self.assertFalse(
                    lint.get("extend-ignore"),
                    f"{name}/pyproject.toml must not define a non-empty tool.ruff.lint.extend-ignore",
                )

    def test_no_cross_package_near_copy_test_files(self) -> None:
        files_by_package: dict[str, dict[str, str]] = {}
        for pkg in checks.PACKAGES:
            pkg_root = ROOT / pkg
            files_by_package[pkg] = {
                path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8")
                for path in checks.discover_test_files(pkg_root, checks.TESTS[pkg])[0]
            }
        files_by_package["common"] = {
            path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8")
            for path in checks.discover_test_files(ROOT, ["-s", "common/tests"])[0]
        }
        files_by_package["tools"] = {
            path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8")
            for path in checks.discover_test_files(ROOT, ["-s", "tools", "-p", "test_*.py"])[0]
        }

        violations = find_near_copy_test_files(files_by_package)
        self.assertEqual(
            [],
            [f"{a} <-> {b} ({ratio:.3f} > {NEAR_COPY_THRESHOLD})" for a, b, ratio in violations],
        )

        sample_a = "\n".join(f"    assert slot_helper({i}) == expected({i})" for i in range(10))
        sample_b = "\n".join(f"    assert spawn_helper({i}) == expected({i})" for i in range(10))
        synthetic = {
            "slotfather": {"slotfather/tests/test_dup.py": sample_a},
            "spawnfather": {"spawnfather/tests/test_dup.py": sample_b},
        }
        self.assertEqual(1, len(find_near_copy_test_files(synthetic)))
        same_pkg = {
            "slotfather": {
                "slotfather/tests/test_dup_a.py": sample_a,
                "slotfather/tests/test_dup_b.py": sample_a,
            }
        }
        self.assertEqual(1, len(find_near_copy_test_files(same_pkg)))
        self.assertEqual(
            [],
            find_near_copy_test_files(
                {
                    "slotfather": {
                        "slotfather/tests/test_dup_a.py": "# copy-ok: intentional sibling\n" + sample_a,
                        "slotfather/tests/test_dup_b.py": sample_a,
                    }
                }
            ),
        )
        self.assertEqual(
            1,
            len(
                find_near_copy_test_files(
                    {
                        "slotfather": {"slotfather/tests/test_dup.py": "# copy-ok:   \n" + sample_a},
                        "spawnfather": {"spawnfather/tests/test_dup.py": sample_b},
                    }
                )
            ),
        )
        self.assertEqual(
            [],
            find_near_copy_test_files(
                {
                    "slotfather": {"slotfather/tests/test_dup.py": "# copy-ok: shared contract wrapper\n" + sample_a},
                    "spawnfather": {"spawnfather/tests/test_dup.py": sample_b},
                }
            ),
        )

    def test_embedded_shell_sleep_ratchet(self) -> None:
        counts: dict[str, int] = {}
        for path in sorted(ROOT.glob("*/tests/**/test*.py")):
            hits = find_embedded_shell_sleeps(path.read_text(encoding="utf-8"))
            if hits:
                counts[path.relative_to(ROOT).as_posix()] = len(hits)
        over_budget = [
            f"{rel}: {count} > baseline {EMBEDDED_SHELL_SLEEP_BASELINE.get(rel, 0)}"
            for rel, count in sorted(counts.items())
            if count > EMBEDDED_SHELL_SLEEP_BASELINE.get(rel, 0)
        ]
        self.assertEqual(
            [],
            over_budget,
            "new embedded shell sleep in test string; use `# sleep-ok: <reason>` if needed",
        )
        stale = [
            f"{rel}: {counts.get(rel, 0)} < baseline {base}"
            for rel, base in sorted(EMBEDDED_SHELL_SLEEP_BASELINE.items())
            if counts.get(rel, 0) < base
        ]
        self.assertEqual([], stale, "shrink EMBEDDED_SHELL_SLEEP_BASELINE when embedded shell sleeps are removed")
        self.assertEqual(1, len(find_embedded_shell_sleeps('cmd = "sleep 1.5"\n')))
        self.assertEqual([], find_embedded_shell_sleeps('cmd = "sleep 1.5"  # sleep-ok: intentional\n'))
        self.assertEqual([], find_embedded_shell_sleeps('cmd = "sleep 600"\n'))
        self.assertEqual(
            1,
            len(
                find_embedded_shell_sleeps(
                    "import subprocess, unittest\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_x(self):\n"
                    '        xs = ("sleep 1.5",)\n'
                    "        for s in xs:\n"
                    '            r = subprocess.run(["sh", "-c", s])\n'
                    "            self.assertEqual(0, r.returncode)\n"
                )
            ),
        )


if __name__ == "__main__":
    unittest.main()
