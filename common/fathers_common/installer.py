"""Shared release installer primitives for the fathers tools (fathers#117).

Provides interpreter checking, Git checkout/dirty inspection, deterministic source digests, immutable release staging
with byte-for-byte verification, atomic `current` symlink switching, and multi-command wrapper swapping with rollback.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
import contextlib
from contextlib import contextmanager
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, TextIO, cast

from .atomic import atomic_symlink, atomic_write, sync_directory


class InstallError(Exception):
    """Raised when an installer check, staging step, or command swap refuses to proceed."""


HOOKS_PATH_CHECKED_ENV = "FATHERS_HOOKS_PATH_CHECKED"
_CHECKED_HOOK_ROOTS: set[Path] = set()


def clean_git_env() -> dict[str, str]:
    """Environment stripped of `GIT_*` bindings so hook invocations still inspect the target checkout."""
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def git_toplevel(source_dir: Path, environment: Mapping[str, str] | None = None) -> Path | None:
    """Resolved Git checkout root enclosing `source_dir`, or None outside Git or when git is unavailable."""
    cwd = source_dir if source_dir.is_dir() else source_dir.parent
    if not cwd.is_dir():
        return None
    env = clean_git_env() if environment is None else dict(environment)
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=cwd,
            capture_output=True,
            text=True,
            env=env,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    raw = result.stdout.strip()
    return Path(raw).resolve() if raw else None


def ensure_hooks_path(source_dir: Path, *, tool: str, err: TextIO | None = None) -> None:
    """Ensure local `core.hooksPath` is `.githooks` when `source_dir` is in a repo shipping `.githooks/pre-push`."""
    environment = clean_git_env()
    top = git_toplevel(source_dir, environment)
    if top is None or not (top / ".githooks" / "pre-push").is_file():
        return
    try:
        result = subprocess.run(
            ["git", "config", "--local", "--get", "core.hooksPath"],
            cwd=top,
            capture_output=True,
            text=True,
            env=environment,
        )
    except OSError:
        return
    if result.returncode == 1:
        stream = sys.stderr if err is None else err
        try:
            written = subprocess.run(
                ["git", "config", "--local", "core.hooksPath", ".githooks"],
                cwd=top,
                capture_output=True,
                text=True,
                env=environment,
            )
        except OSError as error:
            print(f"{tool}: warning: could not set git core.hooksPath to '.githooks': {error}", file=stream)
            return
        if written.returncode != 0:
            detail = (written.stderr or written.stdout).strip()
            suffix = f": {detail}" if detail else f" (exit {written.returncode})"
            print(f"{tool}: warning: could not set git core.hooksPath to '.githooks'{suffix}", file=stream)
        return
    if result.returncode != 0:
        return
    current = result.stdout.rstrip("\r\n")
    if current == ".githooks":
        return
    stream = sys.stderr if err is None else err
    print(f"{tool}: warning: git core.hooksPath is '{current}', not '.githooks'", file=stream)


def _ensure_hooks_path_once(source_dir: Path, *, tool: str, err: TextIO | None = None) -> None:
    """Run `ensure_hooks_path` at most once per resolved checkout root per process (and across `install.py` execv)."""
    top = git_toplevel(source_dir)
    if top is None:
        return
    if os.environ.get(HOOKS_PATH_CHECKED_ENV) == str(top) or top in _CHECKED_HOOK_ROOTS:
        return
    _CHECKED_HOOK_ROOTS.add(top)
    ensure_hooks_path(top, tool=tool, err=err)


@contextmanager
def install_lock(path: Path, wait: float = 15.0, *, label: str = "install") -> Iterator[None]:
    """Acquire an exclusive flock at `path`, retrying for up to `wait` seconds before raising `InstallError`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        deadline = time.monotonic() + max(0.0, wait)
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                pass
            except OSError as error:
                if error.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                    raise
            if time.monotonic() >= deadline:
                raise InstallError(
                    f"{label} in progress at {path} for {wait:g} s; nothing was changed: retry after it finishes"
                )
            time.sleep(0.05)
        yield


def resolve_interpreter(
    python: str | None,
    min_python: tuple[int, int],
    *,
    tool: str,
    allow_venv: bool = True,
    allow_explicit_venv: bool = True,
    resolve_which: bool = False,
    source_dir: Path | None = None,
) -> str:
    """Validate and return the interpreter path for installed commands."""
    explicit = bool(python)
    if python:
        chosen = (
            os.path.abspath(shutil.which(python) or os.path.expanduser(python))
            if resolve_which
            else os.path.abspath(os.path.expanduser(python))
        )
    elif not allow_venv and sys.prefix != sys.base_prefix:
        raise InstallError(
            "this Python belongs to a virtual environment; run install.py with a Python outside it, "
            "or name one with --python"
        )
    else:
        chosen = os.path.abspath(shutil.which(sys.executable) or sys.executable) if resolve_which else sys.executable
    try:
        probe = subprocess.run(
            [chosen, "-c", "import sys; print('%d.%d' % sys.version_info[:2], sys.prefix != sys.base_prefix)"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if probe.returncode:
            raise ValueError("probe exited nonzero")
        found, _, inside = probe.stdout.strip().partition(" ")
        version = tuple(int(part) for part in found.split("."))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        if allow_venv:
            min_text = f"{min_python[0]}.{min_python[1]}"
            raise InstallError(f"{python or sys.executable} is not Python {min_text} or newer") from None
        raise InstallError(f"cannot run {chosen} as Python") from None
    if inside == "True" and ((not explicit and not allow_venv) or (explicit and not allow_explicit_venv)):
        raise InstallError(f"{chosen} belongs to a virtual environment; name a Python outside it")
    if version < min_python:
        if allow_venv:
            raise InstallError(f"{python or sys.executable} is not Python {min_python[0]}.{min_python[1]} or newer")
        raise InstallError(f"{chosen} is Python {found}; {tool} needs {min_python[0]}.{min_python[1]} or later")
    if source_dir is not None:
        _ensure_hooks_path_once(source_dir, tool=tool)
    return chosen


def committed_head(
    source_dir: Path,
    shipping_paths: Sequence[str | Path],
    *,
    unversioned_message: str = "install from a committed Git checkout",
    dirty_message: str = "uncommitted shipping inputs: commit them before installing; nothing was changed",
    tool: str | None = None,
) -> str:
    """Verify `source_dir` is a committed Git checkout with no uncommitted changes in `shipping_paths`."""
    environment = clean_git_env()
    head = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD"],
        cwd=source_dir,
        capture_output=True,
        text=True,
        env=environment,
    )
    if head.returncode:
        raise InstallError(unversioned_message)
    _ensure_hooks_path_once(source_dir, tool=tool or source_dir.resolve().name or "install")
    changed = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all", "--", *(str(p) for p in shipping_paths)],
        cwd=source_dir,
        capture_output=True,
        text=True,
        env=environment,
    )
    if changed.returncode:
        raise InstallError("cannot inspect shipping inputs; the installed release was not changed")
    if changed.stdout.strip():
        raise InstallError(dirty_message)
    return head.stdout.strip()


def files_digest(root: Path, files: Sequence[Path]) -> str:
    """Length-prefixed SHA-256 over `(relative_path, file_bytes)` for `files` under `root`."""
    digest = hashlib.sha256()
    for path in files:
        if not path.is_file():
            raise InstallError(f"source file missing: {path}")
        rel = (
            path.relative_to(root).as_posix()
            if path.is_relative_to(root)
            else Path(os.path.relpath(path, root)).as_posix()
        )
        name = rel.encode("utf-8")
        payload = path.read_bytes()
        digest.update(len(name).to_bytes(8, "big") + name)
        digest.update(len(payload).to_bytes(8, "big") + payload)
    return digest.hexdigest()


def git_source_identity(
    root: Path,
    files: Sequence[Path],
    status_paths: Sequence[str | Path],
    *,
    supplied_file: Path | None = None,
    tool: str | None = None,
) -> dict[str, Any]:
    """Compute `{v, commit, dirty, source_sha256}` for `files`, or verify a streamed `supplied_file`."""
    digest = files_digest(root, files)
    if supplied_file is not None and supplied_file.is_file():
        data = cast(dict[str, Any], json.loads(supplied_file.read_text(encoding="utf-8")))
        if data.get("source_sha256") != digest:
            raise InstallError("streamed source does not match its recorded digest")
        return data
    _ensure_hooks_path_once(root, tool=tool or root.resolve().name or "install")
    environment = clean_git_env()
    result = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        env=environment,
    )
    commit = result.stdout.strip() if result.returncode == 0 else None
    changed = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "status",
            "--porcelain",
            "--untracked-files=normal",
            "--",
            *(str(p) for p in status_paths),
        ],
        capture_output=True,
        text=True,
        env=environment,
    )
    return {
        "v": 1,
        "commit": commit,
        "dirty": bool(changed.stdout.strip()) or commit is None,
        "source_sha256": digest,
    }


_PENDING_DIR = re.compile(r"^\.pending-(\d+)(?:-.*)?$")


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read_package_version(path: Path, attr: str = "__version__") -> str:
    """Read a non-empty string version literal assigned to `attr` in Python source file `path`."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError, UnicodeError) as error:
        raise InstallError(f"cannot read {attr} from {path}: {error}") from None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == attr:
                    if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str) and node.value.value:
                        return node.value.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == attr:
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str) and node.value.value:
                return node.value.value
    raise InstallError(f"{path} names no {attr}")


def resolve_common_tree(source_dir: Path) -> Path:
    """Locate `fathers_common` across `src/fathers_common`, `fathers_common`, and `../common/fathers_common`."""
    candidates = (
        source_dir / "src" / "fathers_common",
        source_dir / "fathers_common",
        source_dir.parent / "common" / "fathers_common",
    )
    for candidate in candidates:
        if candidate.is_symlink() or candidate.exists():
            try:
                resolved = candidate.resolve(strict=True)
            except OSError as error:
                raise InstallError(f"broken fathers_common path at {candidate}: {error}") from None
            if not resolved.is_dir():
                raise InstallError(f"fathers_common path is not a directory: {candidate}")
            return resolved
    raise InstallError(f"cannot locate fathers_common from {source_dir}")


def copy_python_tree(source: Path, destination: Path) -> None:
    """Copy a Python package or directory into a staged release, dereferencing symlinks and skipping bytecode."""
    try:
        resolved = source.resolve(strict=True)
    except OSError as error:
        raise InstallError(f"cannot resolve Python source tree {source}: {error}") from None
    if not resolved.is_dir():
        raise InstallError(f"Python source tree is not a directory: {source}")
    try:
        shutil.copytree(resolved, destination, symlinks=False, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    except (shutil.Error, OSError) as error:
        raise InstallError(f"failed to copy Python source tree {source}: {error}") from None
    for item in destination.rglob("*"):
        if item.is_symlink():
            raise InstallError(f"staged release contains unexpected symlink: {item}")


def clean_stale_pending(releases_dir: Path) -> list[Path]:
    """Remove stale `.pending-<pid>-*` entries in `releases_dir` whose owning process is no longer alive."""
    if not releases_dir.is_dir():
        return []
    cleaned: list[Path] = []
    for entry in list(releases_dir.iterdir()):
        match = _PENDING_DIR.fullmatch(entry.name)
        if not match:
            continue
        pid = int(match[1])
        if pid == os.getpid() or _pid_alive(pid):
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            entry.unlink(missing_ok=True)
        cleaned.append(entry)
    return cleaned


def smoke_check_release(
    release: Path,
    python: str,
    checks: Sequence[tuple[Sequence[str], bool]],
    *,
    entry_module: str | None = None,
    env_overrides: Mapping[str, str] | Callable[[Path], Mapping[str, str]] | None = None,
    strip_prefixes: Sequence[str] = (),
    timeout: float = 20.0,
) -> None:
    """Run smoke checks against a staged `release` using `python` in an isolated scratch directory."""
    with tempfile.TemporaryDirectory(prefix="fathers-smoke-") as tmp_dir:
        scratch = Path(tmp_dir)
        env = {
            key: value
            for key, value in os.environ.items()
            if not any(key.startswith(prefix) for prefix in strip_prefixes)
        }
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        if entry_module is None:
            env["PYTHONPATH"] = str(release)
        if env_overrides is not None:
            overrides = env_overrides(scratch) if callable(env_overrides) else env_overrides
            env.update(overrides)
        bootstrap = (
            f"import sys; sys.dont_write_bytecode = True; "
            f"sys.path.insert(0, {str(release)!r}); "
            f"from {entry_module} import main; sys.exit(main())"
            if entry_module is not None
            else None
        )
        for args, expect_json in checks:
            label = " ".join(args)
            cmd = [python, "-c", bootstrap, *args] if bootstrap is not None else [python, *args]
            try:
                result = subprocess.run(cmd, cwd=scratch, env=env, capture_output=True, text=True, timeout=timeout)
            except (OSError, subprocess.TimeoutExpired) as error:
                raise InstallError(f"smoke check failed for {release.name} ({label}): {error}") from None
            if result.returncode != 0:
                detail = (result.stderr or result.stdout).strip().splitlines()
                reason = detail[0] if detail else f"exit {result.returncode}"
                raise InstallError(f"smoke check failed for {release.name} ({label}): {reason}")
            if not result.stdout.strip():
                raise InstallError(f"smoke check failed for {release.name} ({label}): empty output")
            if expect_json:
                try:
                    parsed: object = json.loads(result.stdout)
                except ValueError as error:
                    raise InstallError(f"smoke check failed for {release.name} ({label}): invalid JSON: {error}") from None
                if not isinstance(parsed, dict):
                    raise InstallError(f"smoke check failed for {release.name} ({label}): expected a JSON object")


def prune_old_releases(
    releases_dir: Path,
    keep: int,
    *,
    protected: Iterable[Path | str] = (),
) -> list[Path]:
    """Remove older release directories beyond `keep` newest (by mtime), never deleting `protected` releases."""
    if not releases_dir.is_dir():
        return []
    protected_paths: set[Path] = set()
    protected_names: set[str] = set()
    for item in protected:
        if isinstance(item, Path):
            protected_paths.add(item.resolve())
            protected_names.add(item.name)
        else:
            protected_names.add(item)
    candidates = sorted(
        (p for p in releases_dir.iterdir() if p.is_dir() and not p.is_symlink() and not p.name.startswith(".")),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    removed: list[Path] = []
    for old in candidates[max(0, keep):]:
        if old.name in protected_names or old.resolve() in protected_paths:
            continue
        shutil.rmtree(old, ignore_errors=True)
        removed.append(old)
    return removed


def release_bytes(directory: Path) -> dict[str, bytes]:
    """Map relative file paths inside `directory` to their bytes, ignoring bytecode caches."""
    return {
        str(path.relative_to(directory)): path.read_bytes()
        for path in sorted(directory.rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"
    }


def stage_release(
    releases_dir: Path,
    release_name: str,
    populate: Callable[[Path], None],
    *,
    verify_existing: Callable[[Path, Path], None] | None = None,
    world_readable: bool = False,
    smoke_check: Callable[[Path], None] | None = None,
) -> Path:
    """Build a complete immutable release in a private directory and publish or verify `releases_dir / release_name`."""
    releases_dir.mkdir(parents=True, exist_ok=True)
    clean_stale_pending(releases_dir)
    if world_readable:
        releases_dir.parent.chmod(0o755)
        releases_dir.chmod(0o755)
    release = releases_dir / release_name
    existed = release.exists()
    pending = Path(tempfile.mkdtemp(prefix=f".pending-{os.getpid()}-", dir=releases_dir))
    try:
        populate(pending)
        if world_readable:
            for item in pending.rglob("*"):
                item.chmod(0o755 if item.is_dir() else 0o644)
            pending.chmod(0o755)
        if release.exists():
            existed = True
            if verify_existing is not None:
                verify_existing(release, pending)
            elif release_bytes(release) != release_bytes(pending):
                raise InstallError(f"immutable installed release differs from source: {release}")
        else:
            os.replace(pending, release)
            sync_directory(releases_dir)
        if smoke_check is not None:
            try:
                smoke_check(release)
            except BaseException:
                if not existed:
                    shutil.rmtree(release, ignore_errors=True)
                raise
        return release
    finally:
        if pending.exists():
            shutil.rmtree(pending, ignore_errors=True)


def switch_symlink(link_path: Path, target: Path, *, relative_to: Path | None = None) -> None:
    """Atomically switch `link_path` to point at `target`."""
    atomic_symlink(link_path, target, relative_to=relative_to)


def write_launcher(target: Path, payload: str | bytes, mode: int = 0o755) -> None:
    """Atomically write an executable launcher script at `target`."""
    atomic_write(target, payload, mode=mode)


def _snapshot_command(path: Path) -> tuple[str, bytes | str | None, int]:
    if path.is_symlink():
        return ("symlink", os.readlink(path), 0)
    if path.is_file():
        return ("file", path.read_bytes(), path.stat().st_mode & 0o777)
    return ("absent", None, 0)


def _restore_command(path: Path, snapshot: tuple[str, bytes | str | None, int]) -> None:
    kind, data, mode = snapshot
    if kind == "absent":
        path.unlink(missing_ok=True)
    elif kind == "symlink" and isinstance(data, str):
        atomic_symlink(path, data)
    elif kind == "file" and isinstance(data, bytes):
        atomic_write(path, data, mode=mode)


def swap_commands(
    bin_dir: Path,
    writers: Sequence[tuple[str, Callable[[Path], None]]],
    *,
    symlinks: Sequence[tuple[Path, Path, Path | None]] = (),
) -> None:
    """Atomically switch `symlinks` and replace `writers` in `bin_dir`, restoring all prior state on failure."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    for link_path, _, _ in symlinks:
        if link_path.is_dir() and not link_path.is_symlink():
            raise InstallError(f"refusing to replace directory with symlink: {link_path}")
    for name, _ in writers:
        target = bin_dir / name
        if target.is_dir() and not target.is_symlink():
            raise InstallError(f"refusing to replace directory with command wrapper: {target}")

    symlink_snapshots = [(link_path, _snapshot_command(link_path)) for link_path, _, _ in symlinks]
    writer_snapshots = [(bin_dir / name, _snapshot_command(bin_dir / name)) for name, _ in writers]
    changed: list[tuple[Path, tuple[str, bytes | str | None, int]]] = []

    def _rollback(failed_target: Path, failed_snap: tuple[str, bytes | str | None, int]) -> None:
        with contextlib.suppress(OSError):
            _restore_command(failed_target, failed_snap)
        for prev_path, prev_snap in reversed(changed):
            with contextlib.suppress(OSError):
                _restore_command(prev_path, prev_snap)

    for (link_path, target, relative_to), (_, snap) in zip(symlinks, symlink_snapshots):
        try:
            switch_symlink(link_path, target, relative_to=relative_to)
            changed.append((link_path, snap))
        except (InstallError, OSError) as error:
            _rollback(link_path, snap)
            raise InstallError(f"symlink swap failed for {link_path.name}; restored previous state: {error}") from None
        except BaseException:
            _rollback(link_path, snap)
            raise

    for (name, write_fn), (target, snap) in zip(writers, writer_snapshots):
        try:
            write_fn(target)
            changed.append((target, snap))
        except (InstallError, OSError) as error:
            _rollback(target, snap)
            raise InstallError(f"wrapper swap failed for {name}; restored previous commands: {error}") from None
        except BaseException:
            _rollback(target, snap)
            raise
