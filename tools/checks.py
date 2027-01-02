#!/usr/bin/env python3
"""The repository's checks and which of them a change selects (fathers#116, fathers#235).

The checks run through tools/verify.py: this command's `verify`, the pre-push gate (.githooks/pre-push,
tools/prepush.py) and Lanefather's lane checks (tools/lane-check). This file names them and chooses each changed
package's checks from the changed paths.

  python3 tools/checks.py verify [--keep-going] [--fresh]
                                           the selected checks under one machine lease, side by side; a check that
                                           passed on this clean tree before is skipped (--fresh runs it again).
                                           FATHERS_CHECKS=all selects every check, FATHERS_CHECK_BASE names the base
                                           (default origin/main)
  python3 tools/checks.py run NAME         run one check (each verify step runs this)
  python3 tools/checks.py plan BASE        Lanefather's plan for the changes since BASE (tools/lane-check answers it)

A change under a package selects its lint gate and tests, except package documentation (GLOSSARY.md, docs/**); one
under common/ selects every package; cross-package contract edges (Slotfather and Spawnfather sources -> Lanefather
tests; Slotfather, Spawnfather and Lanefather sources -> Godfather tests; Spawnfather sources -> Slotfather tests;
package installers, versions and changelogs -> common tests) come from each check's declared `inputs`. Changes to
`tools/checks.py` or `tools/verify.py` select every check. Documentation selects only the cheap root checks, which
every selection includes. A path no rule knows selects everything. A tree without changes since its base verifies
everything.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
import contextlib
from dataclasses import dataclass, field
import fnmatch
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "common"))

from fathers_common import proc as common_proc  # noqa: E402
import verify as runner  # noqa: E402  # tools/verify.py: the step runner, its lease and cache

PACKAGES = ("slotfather", "lanefather", "spawnfather", "godfather", "tokenfather")
# Packages whose test files use isolated tempdirs and can run in parallel across workers (fathers#209, #219, #263).
PARALLEL_TEST_PACKAGES = frozenset(PACKAGES)
MAX_DEFAULT_TEST_WORKERS = 4
MAX_SOLO_TEST_WORKERS = 8
SLOTFATHER_AVAILABLE_TIMEOUT = 1.5
SLOTFATHER_AVAILABLE_TTL = 2.0
ORPHAN_TOKEN_ENV = "FATHERS_TEST_FILE_TOKEN"
_REAL_SUBPROCESS_RUN = subprocess.run
TEST_TIMINGS_RECORD = "fathers-test-timings.json"
RAN_TESTS_RE = re.compile(r"^Ran (\d+) tests? in ", re.M)
SKIPPED_TESTS_RE = re.compile(r"\bskipped=(\d+)\b")
PROPERTY_TEST_RE = re.compile(r"^(?:from|import) hypothesis\b", re.M)  # a test file that needs Hypothesis
DEFAULT_BASE = "origin/main"
# Paths that no check reads: they select only the root checks every selection runs.
DOCUMENTATION = ("LICENSE", ".gitignore", ".github/dependabot.yml")
# Package documentation that no package check or installer reads (fathers#193).
PACKAGE_DOCUMENTATION = ("GLOSSARY.md",)
# Root configuration the root tool tests cover. A file not named here (a package.json, say) selects everything.
ROOT_CONFIG = (".lanefather.toml",)
# Gate and runner files: a change to either selects every check and invalidates every check's cache key.
RUNNER_INPUTS = ("tools/checks.py", "tools/verify.py")


@dataclass(frozen=True)
class Check:
    name: str
    memory: float  # GiB at its peak, what the runner fits beside the others (measured 2026-11-13: lint 0.4-0.6,
    # tests 0.1-0.2)
    timeout: int = 15  # minutes
    inputs: tuple[str, ...] = ()  # repo-relative paths/prefixes (ending in '/'); empty => full HEAD^{tree}


TESTS = {
    "slotfather": ["-s", "tests"],
    "lanefather": ["-s", "tests", "-p", "test_*.py"],
    "spawnfather": ["-s", "tests"],
    "godfather": ["-s", "tests", "-t", "tests"],
    "tokenfather": ["-s", "tests"],
}
COMMON_TESTS = ["-s", "common/tests"]  # from the root
COMMON_PACKAGE_INPUTS = tuple(
    path for pkg in PACKAGES for path in (
        f"{pkg}/CHANGELOG.md",
        f"{pkg}/pyproject.toml",
        f"{pkg}/install.py",
        f"{pkg}/src/{pkg}/version.py",
        f"{pkg}/{pkg}/__init__.py",
    )
)


def _package_inputs(name: str, kind: str) -> tuple[str, ...]:
    base = (f"{name}/", "common/", *RUNNER_INPUTS, f".github/workflows/{name}.yml")
    if kind == "lint":
        return (*base, "tools/ruff.toml", "tools/package_check.py")
    if name == "slotfather":
        return (*base, "spawnfather/spawnfather/")
    if name == "lanefather":
        return (*base, "slotfather/slotfather", "slotfather/src/", "spawnfather/spawnfather/")
    if name == "godfather":
        return (
            *base,
            "slotfather/slotfather",
            "slotfather/src/",
            "spawnfather/spawnfather/",
            "lanefather/lanefather/",
            "tokenfather/tokenfather/",
        )
    if name == "tokenfather":
        return (*base, "godfather/tests/fixtures/changelog/")
    return base


CHECKS = [
    *(check for name in PACKAGES for check in (
        Check(f"{name} lint", 0.7, inputs=_package_inputs(name, "lint")),
        Check(f"{name} tests", 0.3, 30 if name == "lanefather" else 15, inputs=_package_inputs(name, "tests")),
    )),
    Check("common lint", 0.4, inputs=("common/", "install.py", ".github/workflows/common.yml", "tools/ruff.toml",
                                      *RUNNER_INPUTS)),
    Check("common tests", 0.2, inputs=(
        "common/", "install.py", ".github/workflows/common.yml", *RUNNER_INPUTS,
        "slotfather/src/", "spawnfather/spawnfather/", *COMMON_PACKAGE_INPUTS,
    )),
    Check("tools", 0.2),
    Check("test hygiene", 0.2),
]
CHECKS_BY_NAME = {check.name: check for check in CHECKS}
ALWAYS = ("tools", "test hygiene")
NAMES = [check.name for check in CHECKS]


def _matches_input(path: str, spec: str) -> bool:
    return path.startswith(spec) if spec.endswith("/") else path == spec


def owners(path: str) -> set[str] | None:
    """The checks a changed path selects besides the root checks; None for a path no rule knows."""
    first, _, rest = path.partition("/")
    if first in PACKAGES and (rest in PACKAGE_DOCUMENTATION or rest.startswith("docs/")):
        return set()
    matched = {check.name for check in CHECKS if any(_matches_input(path, spec) for spec in check.inputs)}
    if matched:
        return matched
    if first == "tools" or path in (".github/workflows/package.yml", ".github/workflows/tools.yml"):
        return set()
    if path in ROOT_CONFIG or first == ".githooks":
        return set()
    if path in DOCUMENTATION or first in ("docs", "notes") or ("/" not in path and path.endswith(".md")):
        return set()
    return None


@dataclass
class Selection:
    full: bool = False
    unowned: list[str] = field(default_factory=list)
    checks: dict[str, list[str]] = field(default_factory=dict)  # name -> the paths that chose it


def select(paths: list[str]) -> Selection:
    """The checks `paths` select, in CHECKS order."""
    chosen: dict[str, list[str]] = {}
    unowned: list[str] = []
    for path in sorted(set(paths)):
        found = owners(path)
        if found is None:
            unowned.append(path)
            continue
        for name in found | set(ALWAYS):
            chosen.setdefault(name, []).append(path)
    for name in ALWAYS:
        chosen.setdefault(name, [])
    if unowned:
        return Selection(True, unowned, {name: chosen.get(name, []) for name in NAMES})
    return Selection(False, [], {name: chosen[name] for name in NAMES if name in chosen})


def git(root: Path, *arguments: str) -> str:
    return subprocess.run(["git", *arguments], cwd=root, capture_output=True, text=True, check=True).stdout


def changed_paths(root: Path, base: str) -> list[str]:
    """The paths the checkout changes since `base`: committed, uncommitted and untracked."""
    revision = git(root, "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}").strip()
    listed = git(root, "diff", "--name-only", "-z", revision, "--").split("\0")
    listed += git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
    return sorted({path for path in listed if path})


def encode(name: str) -> str:
    """A check's name as its Lanefather id carries it (JavaScript's encodeURIComponent, as Repo-Kit gave them)."""
    return quote(name, safe="-_.!~*'()")


def plan(root: Path, base: str) -> dict[str, object]:
    """Lanefather's check contract: {v, full, paths, unowned, suites, reasons, checks: [{id, suite, paths,
    producer}]}, with the ids tools/lane-check runs them by."""
    paths = changed_paths(root, base)
    selection = select(paths)
    why = (["A path no rule knows changed: every check runs."] if selection.full
           else ["Each changed package's checks, and the root checks."])
    return {"v": 1, "full": selection.full, "paths": paths, "unowned": selection.unowned, "suites": ["verify"],
            "reasons": {"verify": why}, "capabilities": ["base"],
            "checks": [{"id": f"verify:{encode(name)}", "suite": "verify", "paths": chosen, "producer": False}
                       for name, chosen in selection.checks.items()]}


def _selected_with_full_tree(environment: Mapping[str, str]) -> tuple[list[Check], bool]:
    wanted = environment.get("FATHERS_CHECKS", "")
    if wanted not in ("", "all"):
        raise ValueError(f"FATHERS_CHECKS must be 'all' or unset, not {wanted!r}")
    names = NAMES
    full_tree = False
    if wanted != "all":
        base = environment.get("FATHERS_CHECK_BASE") or DEFAULT_BASE
        try:
            merge_base = git(ROOT, "merge-base", "HEAD", base).strip()
            paths = changed_paths(ROOT, merge_base)
        except subprocess.CalledProcessError:
            paths = []  # no such base here: verify everything
        if paths:
            selection = select(paths)
            names = list(selection.checks)
            full_tree = bool(selection.unowned)
    return [check for check in CHECKS if check.name in names], full_tree


def selected(environment: Mapping[str, str]) -> list[Check]:
    """The checks to run, in CHECKS order: every one (FATHERS_CHECKS=all), or those the changes since the merge-base
    with FATHERS_CHECK_BASE (default origin/main) select; everything when nothing changed or there is no such base."""
    return _selected_with_full_tree(environment)[0]


def step(check: Check) -> runner.Step:
    """A check as the runner's step: `checks.py run NAME` in the root, with its memory, timeout and cache inputs."""
    return runner.Step(check.name, [sys.executable, str(ROOT / "tools/checks.py"), "run", check.name], check.memory,
                       check.timeout, ROOT, check.inputs)


def cache_keys(root: Path, tree: str, names: Iterable[str], *, full_tree: bool = False,
               env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Per-check cache keys for `tree`, from each check's declared `inputs` (or full `tree` when `full_tree`)."""
    if full_tree:
        return {name: tree for name in names}
    steps = [step(CHECKS_BY_NAME[name]) if name in CHECKS_BY_NAME else runner.Step(name, []) for name in names]
    return runner.tree_keys(root, tree, steps, env=env)


def warn_hooks_path(root: Path, environment: Mapping[str, str]) -> None:
    """Warn once on stderr when `root` ships `.githooks/pre-push` and local `core.hooksPath` is not `.githooks`."""
    if not (root / ".githooks" / "pre-push").is_file():
        return
    try:
        result = subprocess.run(
            ["git", "config", "--local", "--get", "core.hooksPath"],
            cwd=root,
            capture_output=True,
            text=True,
            env=runner.clean_environment(environment),
        )
    except OSError:
        return
    if result.returncode == 0 and result.stdout.rstrip("\r\n") == ".githooks":
        return
    if result.returncode not in (0, 1):
        return
    print(
        "checks: warning: git core.hooksPath is not '.githooks'; run 'git config core.hooksPath .githooks'",
        file=sys.stderr,
    )


def verify(arguments: list[str]) -> int:
    """`checks.py verify [--keep-going] [--fresh]`: the selected checks under one lease, skipping those whose inputs
    passed already (--fresh runs them again)."""
    unknown = [argument for argument in arguments if argument not in ("--keep-going", "--fresh")]
    if unknown:
        raise ValueError(f"verify takes --keep-going and --fresh, not {' '.join(unknown)}")
    environment = dict(os.environ)
    checks, full_tree = _selected_with_full_tree(environment)
    slots = environment.get("FATHERS_VERIFY_SLOTS") or runner.SLOTS
    leased = runner.lease_self(slots, "verify", [sys.executable, str(ROOT / "tools/checks.py"), "verify", *arguments],
                               root=ROOT, environment=environment)
    if leased is not None:
        return leased
    warn_hooks_path(ROOT, environment)
    environment.setdefault("FATHERS_HOOKS_PATH_CHECKED", str(ROOT.resolve()))
    return runner.gate([step(check) for check in checks], root=ROOT, keep_going="--keep-going" in arguments,
                       use_cache="--fresh" not in arguments, full_tree=full_tree, env=environment)


def lint_tools(*arguments: str) -> list[str]:
    """Ruff or Pyright for the root's own files: on PATH, else common/requirements-dev.txt's pins (through uv)."""
    tool = arguments[0]
    if shutil.which(tool):
        return list(arguments)
    return ["uv", "run", "--quiet", "--no-project", "--with-requirements", "common/requirements-dev.txt",
            *arguments]


def commands(name: str) -> tuple[Path, list[list[str]]]:
    """Where a check runs and its commands, in order."""
    owner, _, kind = name.partition(" ")
    if owner in PACKAGES and kind == "lint":
        return ROOT / owner, [[sys.executable, "tools/check.py"]]
    if owner in PACKAGES and kind == "tests":
        return ROOT / owner, [[sys.executable, "-m", "unittest", "discover", *TESTS[owner]]]
    if name == "common lint":
        return ROOT, [lint_tools("ruff", "check", "--config", "tools/ruff.toml", "common", "install.py"),
                      lint_tools("pyright", "-p", "common")]
    if name == "common tests":  # the CLI convention's helper (docs/cli.md)
        return ROOT, [[sys.executable, "-m", "unittest", "discover", *COMMON_TESTS]]
    if name == "test hygiene":
        return ROOT, [[sys.executable, "tools/hygiene.py"]]
    if name == "tools":
        return ROOT, [[sys.executable, "-m", "unittest", "discover", "-s", "tools", "-p", "test_*.py"],
                      lint_tools("ruff", "check", "--config", "tools/ruff.toml", "tools", "tools/lane-check",
                                 ".githooks/pre-push")]
    raise ValueError(f"unknown check {name!r}; one of: {', '.join(NAMES)}")


@dataclass(frozen=True)
class FileTestResult:
    index: int
    relative: str
    returncode: int
    stdout: str
    stderr: str
    elapsed: float
    ran: int
    skipped: int


def _positive_int(raw: str) -> int | None:
    try:
        value = int(raw.strip())
    except ValueError:
        return None
    return value if value > 0 else None


def _has_slotfather_lease(environment: Mapping[str, str]) -> bool:
    return (
        _positive_int(environment.get("SLOTFATHER_SLOTS", "")) is not None
        or (
            bool(environment.get("SLOTFATHER_LEASE"))
            and _positive_int(environment.get("SLOTFATHER_COUNT", "")) is not None
        )
    )


def _slotfather_available(environment: Mapping[str, str], *, timeout: float = SLOTFATHER_AVAILABLE_TIMEOUT) -> int:
    """Free Slotfather slots right now; fails closed to 0 on missing binary, error, timeout or bad output."""
    exe = (
        shutil.which("slotfather", path=environment.get("PATH"))
        if "PATH" in environment else shutil.which("slotfather")
    )
    if not exe:
        return 0
    try:
        completed = _REAL_SUBPROCESS_RUN(
            [exe, "available"],
            env={**os.environ, **environment},
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return 0
    if completed.returncode != 0:
        return 0
    try:
        return max(0, int(completed.stdout.strip()))
    except ValueError:
        return 0


def _leased_slots(environment: Mapping[str, str]) -> int | None:
    slots = _positive_int(environment.get("SLOTFATHER_SLOTS", ""))
    if slots is None and environment.get("SLOTFATHER_LEASE"):
        slots = _positive_int(environment.get("SLOTFATHER_COUNT", ""))
    if slots is None:
        slots = _positive_int(environment.get("FATHERS_VERIFY_SLOTS", ""))
    return slots


def test_workers(environment: Mapping[str, str] | None = None) -> int:
    """Bounded worker count for parallel test-file execution; FATHERS_TEST_WORKERS overrides the default.
    Under a Slotfather lease or FATHERS_VERIFY_SLOTS, scales to max(2, min(MAX_DEFAULT_TEST_WORKERS, slots))
    (bounded by CPU count) so concurrent package suites do not oversubscribe a small lease."""
    env = os.environ if environment is None else environment
    raw = env.get("FATHERS_TEST_WORKERS", "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            raise ValueError(f"FATHERS_TEST_WORKERS must be a positive integer, not {raw!r}") from None
        if value < 1:
            raise ValueError(f"FATHERS_TEST_WORKERS must be a positive integer, not {raw!r}")
        return value
    cpus = os.cpu_count() or 1
    slots = _leased_slots(env)
    if slots is not None:
        return min(cpus, max(2, min(MAX_DEFAULT_TEST_WORKERS, slots)))
    return min(MAX_DEFAULT_TEST_WORKERS, cpus)


def max_test_workers(environment: Mapping[str, str] | None = None, *, available_slots: int | None = None) -> int:
    """Elastic worker ceiling when a test suite runs alone (or once sibling verify steps finish)."""
    env = os.environ if environment is None else environment
    if env.get("FATHERS_TEST_WORKERS", "").strip():
        return test_workers(env)
    cpus = os.cpu_count() or 1
    slots = _leased_slots(env)
    if slots is not None:
        if _has_slotfather_lease(env):
            avail = _slotfather_available(env) if available_slots is None else max(0, available_slots)
            base = test_workers(env)
            lease_cores = _positive_int(env.get("SLOTFATHER_LEASE_CORES", ""))
            if lease_cores is not None and lease_cores >= cpus:
                return max(base, min(cpus, MAX_SOLO_TEST_WORKERS, slots * 3, lease_cores))
            cores_per_slot = max(1, lease_cores // slots) if lease_cores is not None else 3
            over_cap = max(base, int(lease_cores * 1.5)) if lease_cores is not None else slots * 3
            return max(base, min(cpus, MAX_SOLO_TEST_WORKERS, slots * 3, over_cap, base + avail * cores_per_slot))
        return min(cpus, MAX_SOLO_TEST_WORKERS, max(MAX_DEFAULT_TEST_WORKERS, slots * 3))
    return max(1, min(MAX_SOLO_TEST_WORKERS, cpus if cpus <= 4 else cpus - 2))


def target_test_workers(base: int, ceiling: int, running_dir: str | None) -> int:
    """Current worker target between `base` and `ceiling` based on active sibling step markers in `running_dir`."""
    if ceiling <= base:
        return base
    if not running_dir:
        return ceiling
    try:
        active = sum(1 for _ in os.scandir(running_dir))
    except OSError:
        return base
    if active <= 1:
        return ceiling
    if active == 2:
        return min(ceiling, max(base, (base + ceiling) // 2))
    return base


def discover_test_files(directory: Path, discover_args: list[str]) -> tuple[list[Path], str | None]:
    """Test files under `directory` matching `unittest discover` arguments, plus any `-t` top-level directory."""
    start = "."
    pattern = "test*.py"
    top_level: str | None = None
    index = 0
    while index < len(discover_args):
        arg = discover_args[index]
        if arg in ("-s", "--start-directory") and index + 1 < len(discover_args):
            start = discover_args[index + 1]
            index += 2
        elif arg in ("-p", "--pattern") and index + 1 < len(discover_args):
            pattern = discover_args[index + 1]
            index += 2
        elif arg in ("-t", "--top-level-directory") and index + 1 < len(discover_args):
            top_level = discover_args[index + 1]
            index += 2
        else:
            index += 1
    base = directory / start
    if not base.is_dir():
        return [], top_level
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(base):
        current = Path(dirpath)
        if current != base and not (current / "__init__.py").is_file():
            dirnames[:] = []
            continue
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__" and (current / d / "__init__.py").is_file())
        for filename in sorted(filenames):
            if fnmatch.fnmatchcase(filename, pattern):
                found.append(current / filename)
    return sorted(found), top_level


def test_python(directory: Path, files: Iterable[Path], requirements: Path | None = None) -> list[str]:
    """The interpreter command that runs `files`: this Python, or, where one is a property test (it imports
    Hypothesis, fathers#302) and this Python has no Hypothesis, the same Python through uv with the pins of the
    package's requirements-dev.txt (`requirements`, else the one in `directory`). Without uv the file fails on its
    import: a property test is never skipped."""
    if (importlib.util.find_spec("hypothesis") is not None or shutil.which("uv") is None
            or not any(PROPERTY_TEST_RE.search(file.read_text(encoding="utf-8")) for file in files)):
        return [sys.executable]
    return ["uv", "run", "--quiet", "--no-project", "--python", sys.executable,
            "--with-requirements", str(requirements or directory / "requirements-dev.txt"), "python"]


def _file_unittest_argv(directory: Path, file: Path, top_level: str | None,
                        requirements: Path | None = None) -> list[str]:
    start_dir = file.parent.relative_to(directory).as_posix()
    argv = [*test_python(directory, [file], requirements), "-m", "unittest", "discover", "-s", start_dir]
    if top_level is not None:
        argv.extend(["-t", top_level])
    argv.extend(["-p", file.name])
    return argv


def _parse_unittest_counts(stderr: str) -> tuple[int, int]:
    ran_match = RAN_TESTS_RE.search(stderr)
    ran = int(ran_match.group(1)) if ran_match else 0
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    skipped = 0
    if lines and lines[-1].startswith(("OK", "FAILED")):
        skip_match = SKIPPED_TESTS_RE.search(lines[-1])
        if skip_match:
            skipped = int(skip_match.group(1))
    return ran, skipped


def _test_timings_path(directory: Path, environment: Mapping[str, str]) -> Path | None:
    """`<git common dir>/fathers-test-timings.json`, or None when `directory` is outside a Git repository."""
    try:
        common = runner.common_dir(directory, runner.clean_environment(environment))
    except (OSError, subprocess.CalledProcessError):
        return None
    return common / TEST_TIMINGS_RECORD


def _read_timings_document(path: Path) -> dict[str, dict[str, float]]:
    """Parsed `{package: {relative_path: elapsed_seconds}}` from `path`, or `{}` when missing or corrupt."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    packages_raw = raw.get("packages")
    if not isinstance(packages_raw, dict):
        return {}
    packages: dict[str, dict[str, float]] = {}
    for pkg, entries in packages_raw.items():
        if not isinstance(pkg, str) or not isinstance(entries, dict):
            continue
        cleaned: dict[str, float] = {}
        for rel, elapsed in entries.items():
            if (isinstance(rel, str) and isinstance(elapsed, (int, float))
                    and not isinstance(elapsed, bool) and math.isfinite(elapsed) and elapsed >= 0):
                cleaned[rel] = float(elapsed)
        if cleaned:
            packages[pkg] = cleaned
    return packages


def load_test_timings(path: Path | None, package: str) -> dict[str, float]:
    """Recorded per-file elapsed seconds for `package`, or `{}` when unavailable or corrupt."""
    if path is None:
        return {}
    return _read_timings_document(path).get(package, {})


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        pending.write_text(text, encoding="utf-8")
        os.replace(pending, path)
    except BaseException:
        pending.unlink(missing_ok=True)
        raise


def save_test_timings(path: Path | None, package: str, results: Iterable[FileTestResult]) -> None:
    """Atomically persist per-file elapsed timings for `package`, failing open silently on I/O errors."""
    if path is None:
        return
    items = list(results)
    if not items:
        return
    try:
        packages = _read_timings_document(path)
        previous = packages.get(package, {})
        updated: dict[str, float] = {}
        for item in items:
            if item.returncode == 0 and math.isfinite(item.elapsed) and item.elapsed >= 0:
                updated[item.relative] = round(item.elapsed, 4)
            elif item.relative in previous:
                updated[item.relative] = previous[item.relative]
        if updated:
            packages[package] = updated
        else:
            packages.pop(package, None)
        payload = json.dumps({"v": 1, "packages": packages}, indent=2, sort_keys=True) + "\n"
        _atomic_write_text(path, payload)
    except OSError:
        return


def schedule_test_files(directory: Path, files: list[Path], timings: Mapping[str, float]) -> list[int]:
    """Indices of `files` ordered longest-first by recorded elapsed time, falling back to file size."""
    sizes = [file.stat().st_size for file in files]
    relatives = [file.relative_to(directory).as_posix() for file in files]
    recorded_seconds = 0.0
    recorded_bytes = 0
    for rel, size in zip(relatives, sizes, strict=True):
        if rel in timings:
            recorded_seconds += timings[rel]
            recorded_bytes += size
    rate = recorded_seconds / recorded_bytes if recorded_bytes > 0 else None

    def sort_key(index: int) -> tuple[float, int, int]:
        rel = relatives[index]
        size = sizes[index]
        if rel in timings:
            estimate = timings[rel]
        elif rate is not None:
            estimate = size * rate
        else:
            estimate = float(size)
        return (-estimate, -size, index)

    return sorted(range(len(files)), key=sort_key)


@dataclass(frozen=True)
class _ProcInfo:
    pid: int
    ppid: int
    pgid: int
    uid: int
    stat: str
    lstart: str
    started_epoch: float | None
    cmd: str


def _list_user_procs(uid: int) -> list[_ProcInfo]:
    """Non-zombie processes owned by `uid` (excluding this process), read via `ps` in C/UTC."""
    try:
        completed = _REAL_SUBPROCESS_RUN(
            ["ps", "-e", "-ww", "-o", "pid=,ppid=,pgid=,uid=,stat=,lstart=,command="],
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if completed.returncode != 0:
        return []
    me = os.getpid()
    found: list[_ProcInfo] = []
    for raw_line in completed.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 10)
        if len(parts) < 11:
            continue
        pid_s, ppid_s, pgid_s, uid_s, stat = parts[0], parts[1], parts[2], parts[3], parts[4]
        if not (pid_s.isdigit() and ppid_s.isdigit() and pgid_s.isdigit() and uid_s.isdigit()):
            continue
        pid, puid = int(pid_s), int(uid_s)
        if puid != uid or pid == me or stat.startswith("Z"):
            continue
        lstart = " ".join(parts[5:10])
        parsed_epoch = common_proc.parse_lstart(lstart, "utc")
        found.append(_ProcInfo(
            pid=pid, ppid=int(ppid_s), pgid=int(pgid_s), uid=puid, stat=stat,
            lstart=lstart, started_epoch=None if parsed_epoch is None else float(parsed_epoch), cmd=parts[10],
        ))
    return found


def _read_proc_cwds(pids: Iterable[int]) -> dict[int, str]:
    """Working directory for each live pid in `pids` (`/proc/<pid>/cwd` on Linux, `lsof -p` elsewhere)."""
    return common_proc.pid_working_dirs(pids, timeout=15, strict=False, runner=_REAL_SUBPROCESS_RUN)


def _read_proc_tokens(procs: Iterable[_ProcInfo], token_name: str = ORPHAN_TOKEN_ENV) -> dict[int, str]:
    """Value of `token_name` in each process's environment (`/proc` on Linux, `ps -E` on macOS)."""
    items = list(procs)
    if not items:
        return {}
    env_map = common_proc.environments(
        {proc.pid: proc.cmd for proc in items},
        (token_name,),
        timeout=15,
        verify_cmd=False,
        runner=_REAL_SUBPROCESS_RUN,
    )
    found: dict[int, str] = {}
    for pid, values in env_map.items():
        if values and token_name in values and values[token_name]:
            found[pid] = values[token_name][0]
    return found


def _path_within(path: str, root: str) -> bool:
    if not path or not root:
        return False
    norm_path = path.rstrip(os.sep) or os.sep
    norm_root = root.rstrip(os.sep) or os.sep
    return norm_path == norm_root or norm_path.startswith(norm_root + os.sep)


def _reap_orphans(orphans: list[tuple[_ProcInfo, str]]) -> None:
    """Terminate and SIGKILL leaked orphan processes (and their process group when `pgid == pid`)."""
    if not orphans:
        return
    my_pgrp = os.getpgrp()

    def _send(proc: _ProcInfo, sig: int) -> None:
        if proc.pgid == proc.pid and proc.pgid != my_pgrp:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(proc.pgid, sig)
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.kill(proc.pid, sig)

    for proc, _ in orphans:
        _send(proc, signal.SIGTERM)
    deadline = time.monotonic() + 0.3
    while time.monotonic() < deadline:
        alive = False
        for proc, _ in orphans:
            try:
                os.kill(proc.pid, 0)
                alive = True
            except ProcessLookupError:
                pass
            except PermissionError:
                alive = True
        if not alive:
            return
        time.sleep(0.05)
    for proc, _ in orphans:
        _send(proc, signal.SIGKILL)


def _find_file_orphans(uid: int, token: str, file_tmp: Path, started_epoch: float) -> list[tuple[_ProcInfo, str]]:
    """Stage A: processes still alive after a test file exits that carry `token` or reference `file_tmp`."""
    tmp_variants = {str(file_tmp), str(file_tmp.resolve())}

    def _scan() -> list[tuple[_ProcInfo, str]]:
        candidates = [
            proc for proc in _list_user_procs(uid)
            if proc.started_epoch is None or proc.started_epoch >= started_epoch - 2.0
        ]
        if not candidates:
            return []
        tokens = _read_proc_tokens(candidates)
        cwds = _read_proc_cwds(proc.pid for proc in candidates)
        matched: list[tuple[_ProcInfo, str]] = []
        for proc in candidates:
            cwd = cwds.get(proc.pid, "")
            cwd_real = os.path.realpath(cwd) if cwd else ""
            if (
                tokens.get(proc.pid) == token
                or any(variant in proc.cmd for variant in tmp_variants)
                or any(_path_within(cwd, variant) or _path_within(cwd_real, variant) for variant in tmp_variants)
            ):
                matched.append((proc, cwd))
        return matched

    found = _scan()
    if not found:
        return []
    deadline = time.monotonic() + 0.5
    while found and time.monotonic() < deadline:
        time.sleep(0.05)
        found = _scan()
    return found


def _format_orphan_report(label: str, orphans: list[tuple[_ProcInfo, str]]) -> str:
    lines = [f"checks: {label} leaked {len(orphans)} orphan process(es) (reaped):"]
    for proc, cwd in orphans:
        lines.append(f"  pid={proc.pid} ppid={proc.ppid} cwd={cwd or '?'} cmd={proc.cmd[:200]}")
    return "\n".join(lines) + "\n"


def run_unittest_parallel(directory: Path, discover_args: list[str], environment: dict[str, str],
                          workers: int, *, max_workers: int | None = None, timings_path: Path | None = None,
                          package: str | None = None, ceiling_fn: Callable[[], int] | None = None,
                          requirements: Path | None = None, home: Path | None = None) -> int:
    """Run independent unittest files across a bounded subprocess pool with deterministic output and exit code.
    The tests run in `directory`; `home` is the package's own folder where that is another one: a process left there
    is the suite's to reap, one elsewhere in `directory` may be a sibling check's."""
    files, top_level = discover_test_files(directory, discover_args)
    ceiling = min(max(workers, max_workers or workers), len(files)) if files else 0
    python = test_python(directory, files, requirements)
    # One process for all, unless uv would run it: its virtual environment is for the property tests alone.
    if len(files) <= 1 or (ceiling <= 1 and python == [sys.executable]):
        argv = [*python, "-m", "unittest", "discover", *discover_args]
        print("+", " ".join(argv), flush=True)
        return subprocess.run(argv, cwd=directory, env=environment).returncode

    base = min(workers, ceiling)
    running_dir = environment.get("FATHERS_VERIFY_RUNNING_DIR") or None
    initial_workers = target_test_workers(base, ceiling, running_dir)
    if initial_workers > base and ceiling_fn is not None:
        initial_workers = min(initial_workers, max(base, ceiling_fn()))
    worker_label = f"{initial_workers}..{ceiling} workers" if ceiling > initial_workers else f"{ceiling} workers"
    print(f"+ {sys.executable} -m unittest discover {' '.join(discover_args)} "
          f"({len(files)} files, {worker_label})", flush=True)
    # Schedule longest test files first (measured LPT, falling back to file size) while reporting in sorted order.
    resolved_timings_path = _test_timings_path(directory, environment) if timings_path is None else timings_path
    package_key = package or directory.name
    schedule = schedule_test_files(directory, files, load_test_timings(resolved_timings_path, package_key))
    started = time.monotonic()
    suite_started_epoch = time.time()
    detect_orphans = subprocess.run is _REAL_SUBPROCESS_RUN
    uid = os.getuid()
    before_procs = (
        {(proc.pid, proc.lstart) for proc in _list_user_procs(uid)}
        if detect_orphans else set()
    )

    def run_one(index: int) -> FileTestResult:
        file = files[index]
        relative = file.relative_to(directory).as_posix()
        argv = _file_unittest_argv(directory, file, top_level, requirements)
        token = f"{package_key}:{os.getpid()}:{index}:{secrets.token_hex(6)}"
        file_tmp = Path(tempfile.mkdtemp(prefix=f"fathers-ut-{index}-"))
        file_env = {
            **environment,
            ORPHAN_TOKEN_ENV: token,
            "TMPDIR": str(file_tmp),
            "TEMP": str(file_tmp),
            "TMP": str(file_tmp),
        }
        try:
            file_started = time.monotonic()
            file_started_epoch = time.time()
            completed = subprocess.run(argv, cwd=directory, env=file_env, capture_output=True, text=True)
            file_elapsed = time.monotonic() - file_started
            ran, skipped = _parse_unittest_counts(completed.stderr)
            code = 5 if completed.returncode == 0 and ran == 0 else completed.returncode
            stderr = completed.stderr
            if detect_orphans:
                orphans = _find_file_orphans(uid, token, file_tmp, file_started_epoch)
                if orphans:
                    _reap_orphans(orphans)
                    if stderr and not stderr.endswith("\n"):
                        stderr += "\n"
                    stderr += _format_orphan_report(relative, orphans)
                    code = 1
        finally:
            shutil.rmtree(file_tmp, ignore_errors=True)
        return FileTestResult(index=index, relative=relative, returncode=code, stdout=completed.stdout,
                              stderr=stderr, elapsed=file_elapsed, ran=ran, skipped=skipped)

    pending: deque[int] = deque(schedule)
    in_flight: set[Future[FileTestResult]] = set()
    collected: list[FileTestResult] = []
    peak_workers = 0
    with ThreadPoolExecutor(max_workers=ceiling) as pool:
        while pending or in_flight:
            limit = target_test_workers(base, ceiling, running_dir)
            if limit > base and ceiling_fn is not None:
                limit = min(limit, max(base, ceiling_fn()))
            while pending and len(in_flight) < limit:
                in_flight.add(pool.submit(run_one, pending.popleft()))
            peak_workers = max(peak_workers, len(in_flight))
            if not in_flight:
                break
            done, in_flight = wait(in_flight, timeout=0.5 if pending and len(in_flight) < ceiling else None,
                                   return_when=FIRST_COMPLETED)
            for future in done:
                collected.append(future.result())

    # Stage B: after all pool threads join, catch any new PPID=1 user process whose cwd is under this package root.
    suite_orphans: list[tuple[_ProcInfo, str]] = []
    if detect_orphans:
        new_ppid1 = [
            proc for proc in _list_user_procs(uid)
            if proc.ppid == 1
            and (proc.pid, proc.lstart) not in before_procs
            and (proc.started_epoch is None or proc.started_epoch >= suite_started_epoch - 2.0)
        ]
        if new_ppid1:
            pkg_root = str((home or directory).resolve())
            cwds = _read_proc_cwds(proc.pid for proc in new_ppid1)
            for proc in new_ppid1:
                cwd = cwds.get(proc.pid, "")
                cwd_real = os.path.realpath(cwd) if cwd else ""
                if _path_within(cwd_real, pkg_root):
                    suite_orphans.append((proc, cwd))
            if suite_orphans:
                _reap_orphans(suite_orphans)

    results = sorted(collected, key=lambda item: item.index)
    save_test_timings(resolved_timings_path, package_key, results)

    elapsed = time.monotonic() - started
    total_ran = sum(item.ran for item in results)
    total_skipped = sum(item.skipped for item in results)
    failed = [item for item in results if item.returncode != 0]

    for item in failed:
        print(f"=== FAIL: {item.relative} (exit {item.returncode}, {item.elapsed:.2f}s) ===", file=sys.stderr)
        if item.stdout:
            sys.stderr.write(item.stdout)
            if not item.stdout.endswith("\n"):
                sys.stderr.write("\n")
        if item.stderr:
            sys.stderr.write(item.stderr)
            if not item.stderr.endswith("\n"):
                sys.stderr.write("\n")
    if suite_orphans:
        sys.stderr.write(_format_orphan_report(f"{package_key} suite", suite_orphans))

    print("-" * 70, file=sys.stderr)
    test_word = "test" if total_ran == 1 else "tests"
    print(f"Ran {total_ran} {test_word} in {elapsed:.3f}s ({len(files)} files, {peak_workers} workers)",
          file=sys.stderr)
    print(file=sys.stderr)
    if failed or suite_orphans:
        names = ", ".join(item.relative for item in failed)
        if suite_orphans and not failed:
            print(f"FAILED (orphans={len(suite_orphans)})", file=sys.stderr)
            return 1
        print(f"FAILED (files={len(failed)}: {names})", file=sys.stderr)
        return 1 if failed[0].returncode < 0 else failed[0].returncode
    if total_skipped:
        print(f"OK (skipped={total_skipped})", file=sys.stderr)
    else:
        print("OK", file=sys.stderr)
    return 0


def run(name: str) -> int:
    owner, _, kind = name.partition(" ")
    environment = {**os.environ, "PYRIGHT_PYTHON_IGNORE_WARNINGS": "1"}
    environment.setdefault("FATHERS_HOOKS_PATH_CHECKED", str(ROOT.resolve()))
    if kind == "tests" and (owner in PARALLEL_TEST_PACKAGES or owner == "common"):
        workers = test_workers(environment)
        ceiling_fn: Callable[[], int] | None = None
        if not environment.get("FATHERS_TEST_WORKERS", "").strip() and _has_slotfather_lease(environment):
            leased = _leased_slots(environment) or workers
            potential = min(os.cpu_count() or 1, MAX_SOLO_TEST_WORKERS, max(workers, leased * 3))
            cached_at = 0.0
            cached_ceiling: int | None = None

            def _cached_ceiling() -> int:
                nonlocal cached_at, cached_ceiling
                now = time.monotonic()
                if cached_ceiling is None or now - cached_at >= SLOTFATHER_AVAILABLE_TTL:
                    cached_ceiling = max_test_workers(environment)
                    cached_at = now
                return cached_ceiling

            ceiling_fn = _cached_ceiling
            ceiling = potential
        else:
            ceiling = (max_test_workers(environment)
                       if environment.get("FATHERS_VERIFY_RUNNING_DIR") or _leased_slots(environment) is None
                       else workers)
        if owner == "common":  # its tests run from the root and read every package
            home = ROOT / "common"
            return run_unittest_parallel(
                ROOT, COMMON_TESTS, environment, workers, max_workers=ceiling, ceiling_fn=ceiling_fn,
                package="common", requirements=home / "requirements-dev.txt", home=home,
            )
        return run_unittest_parallel(
            ROOT / owner, TESTS[owner], environment, workers, max_workers=ceiling, ceiling_fn=ceiling_fn,
        )
    directory, argvs = commands(name)
    for argv in argvs:
        print("+", " ".join(argv), flush=True)
        status = subprocess.run(argv, cwd=directory, env=environment).returncode
        if status:
            return status
    return 0


def main(argv: list[str]) -> int:
    try:
        if argv[:1] == ["run"] and len(argv) == 2:
            return run(argv[1])
        if argv[:1] == ["verify"]:
            return verify(argv[1:])
        if argv[:1] == ["plan"] and len(argv) == 2:
            print(json.dumps(plan(Path(git(Path.cwd(), "rev-parse", "--show-toplevel").strip()), argv[1])))
            return 0
    except (ValueError, subprocess.CalledProcessError) as error:
        detail = getattr(error, "stderr", None) or error
        print(f"checks: {detail}", file=sys.stderr)
        return 2
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
