#!/usr/bin/env python3
"""Install one tool or all changed tools from this checkout:

  python3 install.py PACKAGE [ARGS...]
  python3 install.py all [OPTIONS]

PACKAGE is slotfather, lanefather, spawnfather, godfather or tokenfather. The package's own installer,
PACKAGE/install.py, does the work on the interpreter running this script; ARGS go to it unchanged
(`python3 install.py slotfather --help`). Each installer copies only its own package into an immutable release and
swaps its command in one rename, so the tools install and upgrade independently: a CI runner can install Slotfather
alone.

`python3 install.py all` upgrades every package whose shipping inputs changed since its installed release, and supports
`--sync` (fast-forward a clean checkout from origin/main), `--expect SHA`, `--installed-only`, `--deploy HOST`, and
`--systemd-user` / `--print-systemd` (`python3 install.py all --help`).
"""
from __future__ import annotations

import argparse
import ast
from collections.abc import Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from typing import cast

ROOT = Path(__file__).resolve().parent
if str(ROOT / "common") not in sys.path:
    sys.path.insert(0, str(ROOT / "common"))

from fathers_common.atomic import atomic_write  # noqa: E402
from fathers_common.installer import (  # noqa: E402
    HOOKS_PATH_CHECKED_ENV,
    InstallError,
    clean_git_env,
    ensure_hooks_path,
    git_toplevel,
    install_lock,
    resolve_interpreter,
)

PACKAGES = ("slotfather", "lanefather", "spawnfather", "godfather", "tokenfather")
ALIASES = {"junkfather": "spawnfather"}
ALL_SUBCOMMANDS = ("all", "install-all", "--all")
MIN_PYTHON = (3, 11)

SHIPPING_PATHS: dict[str, tuple[str, ...]] = {
    "slotfather": (
        "slotfather/install.py",
        "slotfather/slotfather",
        "slotfather/slotfather-stats",
        "slotfather/slotfather-sweep",
        "slotfather/src",
        "slotfather/CHANGELOG.md",
        "slotfather/PROVENANCE.json",
        "common/fathers_common",
    ),
    "lanefather": (
        "lanefather/lanefather",
        "lanefather/hooks",
        "lanefather/install.py",
        "lanefather/CHANGELOG.md",
        "common/fathers_common",
    ),
    "spawnfather": (
        "spawnfather/spawnfather",
        "spawnfather/install.py",
        "spawnfather/CHANGELOG.md",
        "common/fathers_common",
    ),
    "godfather": (
        "godfather/install.py",
        "godfather/CHANGELOG.md",
        "godfather/LICENSE",
        "godfather/src",
        "common/fathers_common",
        "common/eventcheck.py",
    ),
    "tokenfather": (
        "tokenfather/tokenfather",
        "tokenfather/install.py",
        "tokenfather/CHANGELOG.md",
        "common/fathers_common",
    ),
}

PACKAGE_COMMANDS: dict[str, tuple[str, ...]] = {
    "slotfather": ("slotfather", "slotfather-stats", "slotfather-sweep"),
    "lanefather": ("lanefather",),
    "spawnfather": ("spawnfather", "junkfather"),
    "godfather": ("godfather",),
    "tokenfather": ("tokenfather",),
}

HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@:-]*$")
REF_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]*$")
INTERVAL_RE = re.compile(r"^[0-9]+(s|sec|m|min|h|hr|d)?$")
NO_CHECKOUT_EXIT = 42
NO_CHECKOUT_MARKER = "FATHERS_NO_CHECKOUT="
CLONE_HINT = "git clone https://github.com/maxvyshniakov/fathers.git ~/fathers"
MAX_WRAPPER_BYTES = 64 * 1024


class SyncRefusal(InstallError):
    """Raised when --sync refuses to mutate a dirty, detached, non-target-branch, or diverged checkout (exit 3)."""


@dataclass(frozen=True)
class InstalledRelease:
    package: str
    commit: str
    python: str
    release_dir: Path


def _is_executable(path_str: str) -> bool:
    path = Path(path_str)
    return path.is_file() and os.access(path, os.X_OK)


def _normalize_bin_dir(path: str | Path) -> Path:
    return Path(os.path.abspath(os.path.expanduser(str(path))))


def _extract_sys_path_insert(source: str) -> str | None:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (
            isinstance(func, ast.Attribute)
            and func.attr == "insert"
            and isinstance(func.value, ast.Attribute)
            and func.value.attr == "path"
            and isinstance(func.value.value, ast.Name)
            and func.value.value.id == "sys"
        ):
            continue
        if len(node.args) != 2:
            continue
        idx_arg, path_arg = node.args
        if (
            isinstance(idx_arg, ast.Constant)
            and type(idx_arg.value) is int
            and idx_arg.value == 0
            and isinstance(path_arg, ast.Constant)
            and isinstance(path_arg.value, str)
            and path_arg.value
        ):
            return path_arg.value
    return None


def _read_json_object(path: Path) -> dict[str, object] | None:
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    return cast(dict[str, object], raw)


def _read_release_commit(release_dir: Path, package: str) -> str | None:
    pkg_dir = release_dir / package
    commit_file = pkg_dir / "COMMIT"
    if commit_file.is_file():
        try:
            commit_text = commit_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError, ValueError):
            return None
        if not HEX40_RE.fullmatch(commit_text):
            return None
        install_meta = pkg_dir / "INSTALL.json"
        if install_meta.is_file():
            meta = _read_json_object(install_meta)
            if meta is None:
                return None
            meta_commit = meta.get("commit")
            if not isinstance(meta_commit, str) or meta_commit != commit_text:
                return None
        return commit_text

    for filename in ("version.json", "PROVENANCE.json"):
        meta_file = pkg_dir / filename
        if not meta_file.is_file():
            continue
        meta = _read_json_object(meta_file)
        if meta is None:
            return None
        if meta.get("dirty") is not False:
            return None
        meta_commit = meta.get("commit")
        if not isinstance(meta_commit, str) or not HEX40_RE.fullmatch(meta_commit):
            return None
        return meta_commit

    return None


def installed_release_info(bin_dir: Path, package: str) -> InstalledRelease | None:
    """Inspect `<bin_dir>/<package>` and return its installed release commit, interpreter, and resolved directory."""
    wrapper = bin_dir / package
    if not wrapper.is_file():
        return None
    try:
        with wrapper.open("rb") as handle:
            raw = handle.read(MAX_WRAPPER_BYTES + 1)
    except OSError:
        return None
    if len(raw) > MAX_WRAPPER_BYTES:
        return None
    try:
        text = raw.decode("utf-8")
    except (UnicodeDecodeError, ValueError):
        return None
    lines = text.splitlines()
    if not lines or not lines[0].startswith("#!"):
        return None
    python = lines[0][2:].strip()
    if not python:
        return None
    insert_path = _extract_sys_path_insert(text)
    if insert_path is None:
        return None
    try:
        release_dir = Path(insert_path).resolve()
    except OSError:
        return None
    if not release_dir.is_dir():
        return None
    commit = _read_release_commit(release_dir, package)
    if commit is None:
        return None
    return InstalledRelease(package=package, commit=commit, python=python, release_dir=release_dir)


def _git_head(root: Path) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", "HEAD"],
        capture_output=True,
        text=True,
        env=clean_git_env(),
    )
    if result.returncode != 0:
        raise InstallError(f"not a committed Git checkout: {root}")
    head = result.stdout.strip()
    if not HEX40_RE.fullmatch(head):
        raise InstallError(f"unexpected HEAD commit in {root}: {head!r}")
    return head


def _shipping_paths_for(packages: Sequence[str]) -> tuple[str, ...]:
    seen: list[str] = []
    for pkg in packages:
        for path in SHIPPING_PATHS[pkg]:
            if path not in seen:
                seen.append(path)
    return tuple(seen)


def _dirty_shipping_entries(root: Path, paths: Sequence[str]) -> list[str]:
    status = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "core.quotePath=false",
            "status",
            "--porcelain",
            "-z",
            "--untracked-files=all",
            "--",
            *paths,
        ],
        capture_output=True,
        text=True,
        env=clean_git_env(),
    )
    if status.returncode != 0:
        raise InstallError(f"cannot inspect shipping paths in {root}")
    if not status.stdout:
        return []
    entries: list[str] = []
    tokens = status.stdout.split("\0")
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if not entry:
            continue
        entries.append(entry[3:] if len(entry) > 3 else entry)
        if len(entry) >= 2 and (entry[0] in ("R", "C") or entry[1] in ("R", "C")):
            idx += 1
    return entries


def needs_upgrade(
    root: Path,
    package: str,
    head: str,
    current: InstalledRelease | None,
    python: str,
    *,
    bin_dir: Path | None = None,
    explicit_python: bool = False,
) -> tuple[bool, str]:
    """Return `(False, reason)` only when `package` and its companion commands are intact and match `head`."""
    try:
        if _dirty_shipping_entries(root, SHIPPING_PATHS[package]):
            return (True, "uncommitted shipping inputs")
    except InstallError:
        return (True, "cannot inspect shipping inputs")
    if current is None:
        return (True, "not installed")
    if bin_dir is not None:
        for cmd in PACKAGE_COMMANDS[package]:
            cmd_path = bin_dir / cmd
            if not cmd_path.is_file() or not os.access(cmd_path, os.X_OK):
                return (True, f"missing command {cmd}")
    if not _is_executable(current.python):
        return (True, f"interpreter not executable: {current.python}")
    if explicit_python and os.path.abspath(current.python) != os.path.abspath(python):
        return (True, f"interpreter changed ({current.python} -> {python})")

    env = clean_git_env()
    known = subprocess.run(
        ["git", "-C", str(root), "cat-file", "-e", f"{current.commit}^{{commit}}"],
        capture_output=True,
        text=True,
        env=env,
    )
    if known.returncode != 0:
        return (True, f"installed commit {current.commit[:12]} not found in checkout")
    if current.commit == head:
        return (False, f"up to date ({head[:12]})")

    diff = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "core.quotePath=false",
            "diff",
            "--name-only",
            "--no-renames",
            "-z",
            current.commit,
            head,
            "--",
            *SHIPPING_PATHS[package],
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    if diff.returncode != 0:
        return (True, f"cannot diff shipping inputs from {current.commit[:12]}")
    if diff.stdout:
        return (True, f"shipping inputs changed since {current.commit[:12]}")
    return (False, f"no shipping changes since {current.commit[:12]}")


def _default_sync_lock() -> Path:
    state_home = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state")).expanduser()
    return state_home / "fathers-sync.lock"


def _all_shipping_paths() -> tuple[str, ...]:
    seen: list[str] = []
    for paths in SHIPPING_PATHS.values():
        for path in paths:
            if path not in seen:
                seen.append(path)
    return tuple(seen)


def sync_origin(
    root: Path,
    *,
    remote: str = "origin",
    branch: str = "main",
    lock_path: Path | None = None,
) -> str:
    """Fast-forward a clean checkout on `branch` from `<remote>/<branch>` under an exclusive sync lock."""
    if not REF_TOKEN_RE.fullmatch(remote) or not REF_TOKEN_RE.fullmatch(branch):
        raise SyncRefusal(f"invalid remote/branch name: {remote!r} / {branch!r}")
    effective_lock = _default_sync_lock() if lock_path is None else lock_path
    env = clean_git_env()

    with install_lock(effective_lock, wait=30.0, label="fathers sync"):
        sym = subprocess.run(
            ["git", "-C", str(root), "symbolic-ref", "--quiet", "--short", "HEAD"],
            capture_output=True,
            text=True,
            env=env,
        )
        current_branch = sym.stdout.strip() if sym.returncode == 0 else ""
        if sym.returncode != 0 or current_branch != branch:
            shown = current_branch or "detached HEAD"
            raise SyncRefusal(f"refusing sync: checkout is on {shown}, expected branch {branch}")

        tracked = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"],
            capture_output=True,
            text=True,
            env=env,
        )
        if tracked.returncode != 0:
            raise SyncRefusal("refusing sync: cannot inspect working tree status")
        if tracked.stdout.strip():
            raise SyncRefusal("refusing sync: working tree has uncommitted changes")

        shipping = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "status",
                "--porcelain",
                "--untracked-files=all",
                "--",
                *_all_shipping_paths(),
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        if shipping.returncode != 0:
            raise SyncRefusal("refusing sync: cannot inspect shipping paths")
        if shipping.stdout.strip():
            raise SyncRefusal("refusing sync: untracked or modified files under shipping paths")

        fetched = subprocess.run(
            ["git", "-C", str(root), "fetch", "--quiet", remote, branch],
            capture_output=True,
            text=True,
            env=env,
        )
        if fetched.returncode != 0:
            detail = (fetched.stderr or fetched.stdout).strip()
            raise SyncRefusal(f"git fetch {remote} {branch} failed" + (f": {detail}" if detail else ""))

        remote_ref = f"{remote}/{branch}"
        ancestor = subprocess.run(
            ["git", "-C", str(root), "merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD"],
            capture_output=True,
            text=True,
            env=env,
        )
        if ancestor.returncode == 1:
            raise SyncRefusal(f"refusing sync: local {branch} has commits not in {remote_ref}")
        if ancestor.returncode != 0:
            detail = (ancestor.stderr or ancestor.stdout).strip()
            raise SyncRefusal(
                f"refusing sync: cannot compare HEAD with {remote_ref}" + (f": {detail}" if detail else "")
            )

        merged = subprocess.run(
            ["git", "-C", str(root), "merge", "--ff-only", "--quiet", "FETCH_HEAD"],
            capture_output=True,
            text=True,
            env=env,
        )
        if merged.returncode != 0:
            detail = (merged.stderr or merged.stdout).strip()
            raise SyncRefusal(f"git merge --ff-only {remote_ref} failed" + (f": {detail}" if detail else ""))

        return _git_head(root)


def _validate_target_interpreter(python: str | None, packages: Sequence[str]) -> str:
    need_non_venv = any(pkg in ("godfather", "slotfather") for pkg in packages)
    allow_venv = not need_non_venv
    allow_explicit_venv = "godfather" not in packages
    return resolve_interpreter(
        python,
        MIN_PYTHON,
        tool="install",
        allow_venv=allow_venv,
        allow_explicit_venv=allow_explicit_venv,
        resolve_which=True,
    )


def _parse_packages(raw: str | None) -> list[str]:
    if raw is None:
        return list(PACKAGES)
    chosen: list[str] = []
    for token in raw.split(","):
        name = token.strip()
        if not name:
            continue
        resolved = ALIASES.get(name, name)
        if resolved not in PACKAGES:
            raise ValueError(f"unknown package {name!r}; expected one of {', '.join(PACKAGES)}")
        if resolved not in chosen:
            chosen.append(resolved)
    if not chosen:
        raise ValueError("--packages requires at least one package name")
    return chosen


def _parse_hosts(host_arg: str) -> list[str]:
    cleaned = host_arg.strip()
    if not cleaned:
        raise ValueError("--deploy requires a host name, comma-separated hosts, or 'all'")
    if cleaned.lower() in ("all", "configured"):
        env_hosts = os.environ.get("FATHERS_DEPLOY_HOSTS", "")
        hosts = [tok for tok in re.split(r"[\s,]+", env_hosts.strip()) if tok]
        if not hosts:
            config_home = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")).expanduser()
            hosts_file = config_home / "fathers" / "hosts"
            if hosts_file.is_file():
                try:
                    hosts_text = hosts_file.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError) as error:
                    raise ValueError(f"cannot read deploy hosts file {hosts_file}: {error}") from None
                for line in hosts_text.splitlines():
                    entry = line.split("#", 1)[0].strip()
                    if entry:
                        hosts.append(entry)
        if not hosts:
            raise ValueError(
                "no deploy hosts configured; set FATHERS_DEPLOY_HOSTS or add host lines to ~/.config/fathers/hosts"
            )
    else:
        raw_tokens = [tok.strip() for tok in cleaned.split(",")]
        if any(not tok for tok in raw_tokens):
            raise ValueError(f"invalid empty host in --deploy {host_arg!r}")
        hosts = raw_tokens

    for host in hosts:
        if not HOST_RE.fullmatch(host):
            raise ValueError(f"invalid host {host!r}; must match {HOST_RE.pattern}")
    return hosts


def _remote_deploy_script(expect_sha: str | None, remote: str, branch: str) -> str:
    install_cmd = [
        "python3",
        "install.py",
        "all",
        "--sync",
        "--installed-only",
        "--remote",
        remote,
        "--branch",
        branch,
    ]
    if expect_sha is not None:
        install_cmd.extend(["--expect", expect_sha])
    exec_line = " ".join(shlex.quote(part) for part in install_cmd)
    pkgs = " ".join(PACKAGES)
    return (
        'dir="${FATHERS_REMOTE_DIR:-$HOME/fathers}"; '
        'if [ -e "$dir/.git" ]; then '
        f'cd "$dir" && exec {exec_line}; '
        "fi; "
        'found=""; '
        f"for p in {pkgs}; do "
        'if command -v "$p" >/dev/null 2>&1 || [ -x "$HOME/.local/bin/$p" ]; then '
        'found="${found:+${found},}$p"; '
        "fi; "
        "done; "
        f'printf "{NO_CHECKOUT_MARKER}%s\\n" "$found"; '
        f"exit {NO_CHECKOUT_EXIT}"
    )


def deploy_remote(
    root: Path,
    host_arg: str,
    *,
    expect_sha: str | None = None,
    remote: str = "origin",
    branch: str = "main",
) -> int:
    """Deploy updated fathers tools to one or more remote hosts over SSH."""
    if expect_sha is not None and not HEX40_RE.fullmatch(expect_sha):
        print(f"install: --expect requires a 40-character commit SHA, got {expect_sha!r}", file=sys.stderr)
        return 2
    if not REF_TOKEN_RE.fullmatch(remote) or not REF_TOKEN_RE.fullmatch(branch):
        print(f"install: invalid remote/branch name: {remote!r} / {branch!r}", file=sys.stderr)
        return 2
    try:
        hosts = _parse_hosts(host_arg)
    except ValueError as error:
        print(f"install: {error}", file=sys.stderr)
        return 2

    script = _remote_deploy_script(expect_sha, remote, branch)
    remote_cmd = f"sh -lc {shlex.quote(script)}"
    for host in hosts:
        result = subprocess.run(
            ["ssh", "--", host, remote_cmd],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            if result.stdout:
                sys.stdout.write(result.stdout)
            if result.stderr:
                sys.stderr.write(result.stderr)
            continue
        if result.returncode == NO_CHECKOUT_EXIT:
            found_raw = ""
            for line in result.stdout.splitlines():
                if line.startswith(NO_CHECKOUT_MARKER):
                    found_raw = line[len(NO_CHECKOUT_MARKER) :].strip()
                    break
            found = [item for item in found_raw.split(",") if item]
            if found == ["slotfather"]:
                try:
                    if expect_sha is not None:
                        local_head = _git_head(root)
                        if local_head != expect_sha:
                            print(
                                f"install: {host}: refusing slotfather/install.py --host: "
                                f"expected HEAD {expect_sha}, found {local_head}",
                                file=sys.stderr,
                            )
                            return 1
                    dirty = _dirty_shipping_entries(root, SHIPPING_PATHS["slotfather"])
                except InstallError as error:
                    print(f"install: {host}: {error}", file=sys.stderr)
                    return 1
                if dirty:
                    sample = ", ".join(dirty[:3])
                    print(
                        f"install: {host}: refusing to stream dirty slotfather shipping inputs ({sample})",
                        file=sys.stderr,
                    )
                    return 1
                print(f"install: {host}: no remote checkout; delegating to slotfather/install.py --host {host}")
                streamed = subprocess.run(
                    [sys.executable, str(root / "slotfather" / "install.py"), "--host", host],
                    cwd=root,
                )
                if streamed.returncode != 0:
                    print(
                        f"install: {host}: slotfather/install.py --host failed (exit {streamed.returncode})",
                        file=sys.stderr,
                    )
                    return streamed.returncode
                continue
            installed_desc = ", ".join(found) if found else "no tools"
            print(
                f"install: {host}: no remote checkout at ~/fathers (found {installed_desc}); "
                f"create one first with: {CLONE_HINT}",
                file=sys.stderr,
            )
            return 3
        if result.stdout:
            sys.stdout.write(result.stdout)
        if result.stderr:
            sys.stderr.write(result.stderr)
        print(f"install: deploy to {host} failed (exit {result.returncode})", file=sys.stderr)
        return result.returncode
    return 0


def render_systemd_units(
    root: Path,
    *,
    python: str,
    interval: str = "15min",
    bin_dir: Path | None = None,
    installed_only: bool = False,
    packages: Sequence[str] | None = None,
    remote: str = "origin",
    branch: str = "main",
) -> tuple[str, str]:
    """Render deterministic `(fathers-sync.service, fathers-sync.timer)` unit contents."""
    if not INTERVAL_RE.fullmatch(interval):
        raise ValueError(f"invalid --interval {interval!r}; expected a systemd span like 15m or 15min")
    if not REF_TOKEN_RE.fullmatch(remote) or not REF_TOKEN_RE.fullmatch(branch):
        raise ValueError(f"invalid remote/branch name: {remote!r} / {branch!r}")

    exec_parts: list[str] = [python, str(root.resolve() / "install.py"), "all", "--sync"]
    if remote != "origin":
        exec_parts.extend(["--remote", remote])
    if branch != "main":
        exec_parts.extend(["--branch", branch])
    if bin_dir is not None:
        exec_parts.extend(["--bin", str(_normalize_bin_dir(bin_dir))])
    if installed_only:
        exec_parts.append("--installed-only")
    if packages is not None:
        exec_parts.extend(["--packages", ",".join(packages)])

    exec_start = " ".join(shlex.quote(part) for part in exec_parts)
    service = (
        "[Unit]\n"
        "Description=Sync fathers checkout and upgrade changed tools\n"
        "After=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart={exec_start}\n"
    )
    timer = (
        "[Unit]\n"
        "Description=Periodically sync fathers checkout and upgrade changed tools\n"
        "\n"
        "[Timer]\n"
        "OnBootSec=2min\n"
        f"OnUnitActiveSec={interval}\n"
        "Persistent=true\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    return service, timer


def install_systemd_user(
    root: Path,
    *,
    python: str,
    interval: str = "15min",
    bin_dir: Path | None = None,
    installed_only: bool = False,
    packages: Sequence[str] | None = None,
    remote: str = "origin",
    branch: str = "main",
    enable: bool = False,
    config_home: Path | None = None,
) -> int:
    """Write `fathers-sync.service` and `fathers-sync.timer` under systemd user config; optionally enable via systemctl."""
    try:
        service_text, timer_text = render_systemd_units(
            root,
            python=python,
            interval=interval,
            bin_dir=bin_dir,
            installed_only=installed_only,
            packages=packages,
            remote=remote,
            branch=branch,
        )
    except ValueError as error:
        print(f"install: {error}", file=sys.stderr)
        return 2

    base = (
        Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")).expanduser()
        if config_home is None
        else config_home
    )
    unit_dir = base / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    service_path = unit_dir / "fathers-sync.service"
    timer_path = unit_dir / "fathers-sync.timer"
    atomic_write(service_path, service_text, mode=0o644)
    atomic_write(timer_path, timer_text, mode=0o644)
    print(f"install: wrote {service_path} and {timer_path}")

    if not enable:
        return 0

    if not sys.platform.startswith("linux"):
        print(
            "install: --enable requires Linux with systemd --user (unit files were written)",
            file=sys.stderr,
        )
        return 3
    systemctl = shutil.which("systemctl")
    if systemctl is None:
        print(
            "install: systemctl not found; cannot enable fathers-sync.timer (unit files were written)",
            file=sys.stderr,
        )
        return 3

    for args in (["--user", "daemon-reload"], ["--user", "enable", "--now", "fathers-sync.timer"]):
        done = subprocess.run([systemctl, *args], capture_output=True, text=True)
        if done.returncode != 0:
            detail = (done.stderr or done.stdout).strip()
            print(
                f"install: systemctl {' '.join(args)} failed (exit {done.returncode})"
                + (f": {detail}" if detail else ""),
                file=sys.stderr,
            )
            return 3
    print("install: enabled fathers-sync.timer")
    return 0


def _ensure_hooks_once(root: Path) -> None:
    top = git_toplevel(root)
    if top is not None and os.environ.get(HOOKS_PATH_CHECKED_ENV) != str(top):
        ensure_hooks_path(top, tool="install")
        os.environ[HOOKS_PATH_CHECKED_ENV] = str(top)


def _verify_expected(
    root: Path,
    bin_dir: Path,
    packages: Sequence[str],
    expect_sha: str,
    python: str,
    *,
    explicit_python: bool,
) -> int:
    head = _git_head(root)
    if head != expect_sha:
        print(
            f"install: expected HEAD {expect_sha}, found {head}",
            file=sys.stderr,
        )
        return 1
    failures: list[str] = []
    for pkg in packages:
        current = installed_release_info(bin_dir, pkg)
        stale, reason = needs_upgrade(
            root,
            pkg,
            expect_sha,
            current,
            python,
            bin_dir=bin_dir,
            explicit_python=explicit_python,
        )
        if stale:
            failures.append(f"{pkg} ({reason})")
    if failures:
        print(
            f"install: post-check failed for {expect_sha[:12]}: {', '.join(failures)}",
            file=sys.stderr,
        )
        return 1
    return 0


def install_all(
    root: Path,
    *,
    bin_dir: Path,
    python: str | None = None,
    packages: Sequence[str] | None = None,
    installed_only: bool = False,
    sync: bool = False,
    remote: str = "origin",
    branch: str = "main",
    expect_sha: str | None = None,
    check_installed_sha: str | None = None,
    force: bool = False,
    lock_path: Path | None = None,
) -> int:
    """Install or upgrade all changed target packages from `root` into `bin_dir`."""
    if expect_sha is not None and not HEX40_RE.fullmatch(expect_sha):
        print(f"install: --expect requires a 40-character commit SHA, got {expect_sha!r}", file=sys.stderr)
        return 2
    if check_installed_sha is not None and not HEX40_RE.fullmatch(check_installed_sha):
        print(
            f"install: --check-installed requires a 40-character commit SHA, got {check_installed_sha!r}",
            file=sys.stderr,
        )
        return 2

    bin_dir = _normalize_bin_dir(bin_dir)
    target_packages = list(PACKAGES) if packages is None else list(packages)
    if installed_only:
        target_packages = [
            pkg for pkg in target_packages if (bin_dir / pkg).is_file() or (bin_dir / pkg).is_symlink()
        ]

    try:
        if sync:
            head = sync_origin(root, remote=remote, branch=branch, lock_path=lock_path)
        else:
            head = _git_head(root)
    except SyncRefusal as error:
        print(f"install: {error}", file=sys.stderr)
        return 3
    except InstallError as error:
        print(f"install: {error}", file=sys.stderr)
        return 1

    if check_installed_sha is not None:
        check_python = (
            os.path.abspath(shutil.which(python) or os.path.expanduser(python))
            if python
            else sys.executable
        )
        return _verify_expected(
            root,
            bin_dir,
            target_packages,
            check_installed_sha,
            check_python,
            explicit_python=bool(python),
        )

    if expect_sha is not None and head != expect_sha:
        print(f"install: expected HEAD {expect_sha}, found {head}", file=sys.stderr)
        return 1

    if not target_packages:
        print(f"install: no packages installed in {bin_dir}")
        return 0

    try:
        dirty = _dirty_shipping_entries(root, _shipping_paths_for(target_packages))
    except InstallError as error:
        print(f"install: {error}", file=sys.stderr)
        return 1
    if dirty:
        sample = ", ".join(dirty[:5])
        print(
            f"install: refusing install: uncommitted shipping inputs ({sample}); "
            "commit or stash them before installing",
            file=sys.stderr,
        )
        return 1

    try:
        chosen_python = _validate_target_interpreter(python, target_packages)
    except InstallError as error:
        print(f"install: {error}", file=sys.stderr)
        return 1

    _ensure_hooks_once(root)
    child_env = dict(os.environ)

    upgraded: list[str] = []
    skipped: list[str] = []
    for pkg in target_packages:
        current = installed_release_info(bin_dir, pkg)
        stale, reason = needs_upgrade(
            root,
            pkg,
            head,
            current,
            chosen_python,
            bin_dir=bin_dir,
            explicit_python=bool(python),
        )
        if not force and not stale:
            skipped.append(pkg)
            print(f"install: {pkg}: skipped ({reason})")
            continue
        why = "forced" if force and not stale else reason
        print(f"install: {pkg}: upgrading ({why})", flush=True)
        installer = root / pkg / "install.py"
        done = subprocess.run(
            [chosen_python, str(installer), "--python", chosen_python, "--bin", str(bin_dir)],
            cwd=root,
            env=child_env,
        )
        if done.returncode != 0:
            print(f"install: {pkg} failed (exit {done.returncode})", file=sys.stderr)
            return done.returncode
        upgraded.append(pkg)

    if expect_sha is not None:
        verify_rc = _verify_expected(
            root,
            bin_dir,
            target_packages,
            expect_sha,
            chosen_python,
            explicit_python=bool(python),
        )
        if verify_rc != 0:
            return verify_rc

    summary = f"upgraded {len(upgraded)}, skipped {len(skipped)} at {head[:12]}"
    print(f"install: done ({summary})")
    return 0


def _build_all_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 install.py all",
        description="Idempotently install or upgrade changed fathers packages from this checkout.",
    )
    parser.add_argument("--python", default=None, help="Interpreter for installed commands (Python 3.11+)")
    parser.add_argument("--bin", dest="bin_dir", default=None, help="Target bin directory (default: ~/.local/bin)")
    parser.add_argument(
        "--packages",
        default=None,
        help="Comma-separated subset of packages (slotfather,lanefather,spawnfather,godfather,tokenfather)",
    )
    parser.add_argument(
        "--installed-only",
        action="store_true",
        help="Only upgrade packages already present in --bin",
    )
    parser.add_argument(
        "--sync",
        action="store_true",
        help="Fetch and fast-forward a clean checkout from --remote/--branch before installing",
    )
    parser.add_argument("--remote", default="origin", help="Git remote for --sync (default: origin)")
    parser.add_argument("--branch", default="main", help="Git branch for --sync (default: main)")
    parser.add_argument("--expect", default=None, metavar="SHA", help="Verify HEAD and installed releases match SHA")
    parser.add_argument(
        "--check-installed",
        default=None,
        metavar="SHA",
        help="Verify HEAD and installed releases match SHA without installing",
    )
    parser.add_argument(
        "--deploy",
        default=None,
        metavar="HOST",
        help="Deploy to HOST, comma-separated hosts, or 'all'/'configured' over SSH",
    )
    parser.add_argument(
        "--print-systemd",
        action="store_true",
        help="Print fathers-sync.service and fathers-sync.timer to stdout",
    )
    parser.add_argument(
        "--systemd-user",
        action="store_true",
        help="Write fathers-sync.service and fathers-sync.timer under ~/.config/systemd/user",
    )
    parser.add_argument(
        "--enable",
        action="store_true",
        help="With --systemd-user, run systemctl --user daemon-reload and enable --now fathers-sync.timer",
    )
    parser.add_argument(
        "--interval",
        default="15min",
        help="Timer interval for systemd units (default: 15min)",
    )
    parser.add_argument("--force", action="store_true", help="Reinstall target packages even when already up to date")
    return parser


def _main_all(argv: list[str], *, root: Path = ROOT) -> int:
    parser = _build_all_parser()
    try:
        ns = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2

    python_arg = cast(str | None, ns.python)
    bin_arg = cast(str | None, ns.bin_dir)
    packages_arg = cast(str | None, ns.packages)
    installed_only = bool(ns.installed_only)
    sync = bool(ns.sync)
    remote = str(ns.remote)
    branch = str(ns.branch)
    expect_sha = cast(str | None, ns.expect)
    check_installed_sha = cast(str | None, ns.check_installed)
    deploy_host = cast(str | None, ns.deploy)
    print_systemd = bool(ns.print_systemd)
    systemd_user = bool(ns.systemd_user)
    enable = bool(ns.enable)
    interval = str(ns.interval)
    force = bool(ns.force)

    if enable and not systemd_user:
        print("install: --enable requires --systemd-user", file=sys.stderr)
        return 2
    if print_systemd and systemd_user:
        print("install: --print-systemd cannot be combined with --systemd-user", file=sys.stderr)
        return 2
    if deploy_host is not None:
        conflicts: list[str] = []
        if print_systemd:
            conflicts.append("--print-systemd")
        if systemd_user:
            conflicts.append("--systemd-user")
        if check_installed_sha is not None:
            conflicts.append("--check-installed")
        if packages_arg is not None:
            conflicts.append("--packages")
        if bin_arg is not None:
            conflicts.append("--bin")
        if python_arg is not None:
            conflicts.append("--python")
        if force:
            conflicts.append("--force")
        if sync:
            conflicts.append("--sync")
        if installed_only:
            conflicts.append("--installed-only")
        if conflicts:
            print(f"install: --deploy cannot be combined with {', '.join(conflicts)}", file=sys.stderr)
            return 2
    if print_systemd or systemd_user:
        mode = "--print-systemd" if print_systemd else "--systemd-user"
        conflicts = []
        if sync:
            conflicts.append("--sync")
        if expect_sha is not None:
            conflicts.append("--expect")
        if check_installed_sha is not None:
            conflicts.append("--check-installed")
        if force:
            conflicts.append("--force")
        if conflicts:
            print(f"install: {mode} cannot be combined with {', '.join(conflicts)}", file=sys.stderr)
            return 2
    if check_installed_sha is not None:
        conflicts = []
        if sync:
            conflicts.append("--sync")
        if expect_sha is not None:
            conflicts.append("--expect")
        if force:
            conflicts.append("--force")
        if conflicts:
            print(f"install: --check-installed cannot be combined with {', '.join(conflicts)}", file=sys.stderr)
            return 2

    try:
        parsed_packages = _parse_packages(packages_arg) if packages_arg is not None else None
    except ValueError as error:
        print(f"install: {error}", file=sys.stderr)
        return 2

    explicit_bin_dir = _normalize_bin_dir(bin_arg) if bin_arg is not None else None
    bin_dir = explicit_bin_dir if explicit_bin_dir is not None else _normalize_bin_dir(Path.home() / ".local" / "bin")

    if print_systemd:
        try:
            chosen_python = _validate_target_interpreter(python_arg, parsed_packages or PACKAGES)
            service_text, timer_text = render_systemd_units(
                root,
                python=chosen_python,
                interval=interval,
                bin_dir=explicit_bin_dir,
                installed_only=installed_only,
                packages=parsed_packages,
                remote=remote,
                branch=branch,
            )
        except (InstallError, ValueError) as error:
            print(f"install: {error}", file=sys.stderr)
            return 2 if isinstance(error, ValueError) else 1
        sys.stdout.write(f"# fathers-sync.service\n{service_text}\n# fathers-sync.timer\n{timer_text}")
        return 0

    if systemd_user:
        try:
            chosen_python = _validate_target_interpreter(python_arg, parsed_packages or PACKAGES)
        except InstallError as error:
            print(f"install: {error}", file=sys.stderr)
            return 1
        return install_systemd_user(
            root,
            python=chosen_python,
            interval=interval,
            bin_dir=explicit_bin_dir,
            installed_only=installed_only,
            packages=parsed_packages,
            remote=remote,
            branch=branch,
            enable=enable,
        )

    if deploy_host is not None:
        return deploy_remote(root, deploy_host, expect_sha=expect_sha, remote=remote, branch=branch)

    return install_all(
        root,
        bin_dir=bin_dir,
        python=python_arg,
        packages=parsed_packages,
        installed_only=installed_only,
        sync=sync,
        remote=remote,
        branch=branch,
        expect_sha=expect_sha,
        check_installed_sha=check_installed_sha,
        force=force,
    )


def main(argv: list[str]) -> int:
    if argv and argv[0] in ALL_SUBCOMMANDS:
        return _main_all(argv[1:])
    target = ALIASES.get(argv[0], argv[0]) if argv else ""
    if not argv or target not in PACKAGES:
        print((__doc__ or "").strip(), file=sys.stderr)
        return 0 if argv[:1] in (["-h"], ["--help"]) else 2
    if argv[0] in ALIASES:
        print(f"install: {argv[0]} is deprecated; installing {target}", file=sys.stderr)
    if not any(arg in ("-h", "--help") for arg in argv[1:]):
        _ensure_hooks_once(ROOT)
    installer = ROOT / target / "install.py"
    os.execv(sys.executable, [sys.executable, str(installer), *argv[1:]])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
