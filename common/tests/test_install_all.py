"""Unit tests for root `install.py all` (idempotent upgrade, sync, deploy, systemd units; fathers#274)."""
from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import ModuleType
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]


def _load_root_install() -> ModuleType:
    spec = importlib.util.spec_from_file_location("fathers_root_install", ROOT / "install.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["fathers_root_install"] = module
    spec.loader.exec_module(module)
    return module


INSTALL = _load_root_install()


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "core.hooksPath=/dev/null",
            *args,
        ],
        capture_output=True,
        text=True,
        check=True,
    )


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _init_fake_repo(base: Path) -> Path:
    repo = base / "fathers"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    files = {
        "README.md": "# fathers\n",
        "common/fathers_common/__init__.py": "",
        "common/eventcheck.py": "# eventcheck\n",
        "slotfather/install.py": "# stub\n",
        "slotfather/src/slotfather/cli.py": "v = 1\n",
        "slotfather/CHANGELOG.md": "# sf\n",
        "lanefather/install.py": "# stub\n",
        "lanefather/lanefather/cli.py": "v = 1\n",
        "lanefather/CHANGELOG.md": "# lf\n",
        "spawnfather/install.py": "# stub\n",
        "spawnfather/spawnfather/cli.py": "v = 1\n",
        "spawnfather/CHANGELOG.md": "# sp\n",
        "godfather/install.py": "# stub\n",
        "godfather/src/godfather/app.py": "v = 1\n",
        "godfather/CHANGELOG.md": "# gf\n",
        "godfather/LICENSE": "MIT\n",
        "tokenfather/install.py": "# stub\n",
        "tokenfather/tokenfather/cli.py": "v = 1\n",
        "tokenfather/CHANGELOG.md": "# tf\n",
    }
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "initial")
    return repo


def _write_wrapper(
    bin_dir: Path,
    package: str,
    release_dir: Path,
    *,
    python: str | None = None,
    link_via: Path | None = None,
    companions: bool = True,
) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    py = sys.executable if python is None else python
    if link_via is not None:
        link_via.parent.mkdir(parents=True, exist_ok=True)
        if link_via.is_symlink() or link_via.exists():
            link_via.unlink()
        link_via.symlink_to(release_dir)
        target_literal = str(link_via)
    else:
        target_literal = str(release_dir)
    body = f"#!{py}\nimport sys\nsys.path.insert(0, {target_literal!r})\n"
    for cmd in INSTALL.PACKAGE_COMMANDS[package] if companions else (package,):
        path = bin_dir / cmd
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)


def _seed_commit_release(
    root: Path,
    bin_dir: Path,
    package: str,
    commit: str,
    *,
    style: str = "commit",
    dirty: object = False,
    install_json: object | None = None,
    python: str | None = None,
    companions: bool = True,
) -> Path:
    release_dir = root / "releases" / f"{package}-{commit[:12]}"
    pkg_dir = release_dir / package
    pkg_dir.mkdir(parents=True, exist_ok=True)
    if style == "commit":
        (pkg_dir / "COMMIT").write_text(commit + "\n", encoding="utf-8")
        if install_json is not None:
            (pkg_dir / "INSTALL.json").write_text(json.dumps(install_json), encoding="utf-8")
        link_via = root / "share" / package / "current"
        _write_wrapper(bin_dir, package, release_dir, python=python, link_via=link_via, companions=companions)
    elif style in ("version.json", "PROVENANCE.json"):
        (pkg_dir / style).write_text(
            json.dumps({"v": 1, "commit": commit, "dirty": dirty}),
            encoding="utf-8",
        )
        _write_wrapper(bin_dir, package, release_dir, python=python, companions=companions)
    else:
        raise ValueError(style)
    return release_dir


class InstalledReleaseInfoTests(unittest.TestCase):
    def test_reads_commit_and_install_json_through_current_symlink(self) -> None:
        commit = "a" * 40
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bin_dir = base / "bin"
            rel = _seed_commit_release(
                base,
                bin_dir,
                "lanefather",
                commit,
                style="commit",
                install_json={"v": 1, "commit": commit},
            )
            info = INSTALL.installed_release_info(bin_dir, "lanefather")
            self.assertIsNotNone(info)
            assert info is not None
            self.assertEqual("lanefather", info.package)
            self.assertEqual(commit, info.commit)
            self.assertEqual(sys.executable, info.python)
            self.assertEqual(rel.resolve(), info.release_dir)

    def test_reads_version_json_and_provenance_json_for_direct_releases(self) -> None:
        commit = "b" * 40
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bin_dir = base / "bin"
            for pkg, style in (("slotfather", "version.json"), ("godfather", "PROVENANCE.json")):
                with self.subTest(pkg=pkg, style=style):
                    rel = _seed_commit_release(base, bin_dir, pkg, commit, style=style, dirty=False)
                    info = INSTALL.installed_release_info(bin_dir, pkg)
                    self.assertIsNotNone(info)
                    assert info is not None
                    self.assertEqual(commit, info.commit)
                    self.assertEqual(rel.resolve(), info.release_dir)

    def test_strict_json_boundary_rejects_dirty_and_wrong_types(self) -> None:
        commit = "c" * 40
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bin_dir = base / "bin"
            cases: list[tuple[str, object]] = [
                ("dirty-true", {"v": 1, "commit": commit, "dirty": True}),
                ("dirty-string", {"v": 1, "commit": commit, "dirty": "false"}),
                ("commit-int", {"v": 1, "commit": 12345, "dirty": False}),
                ("commit-short", {"v": 1, "commit": "abc1234", "dirty": False}),
                ("not-a-dict", ["commit", commit]),
            ]
            for label, payload in cases:
                with self.subTest(label=label):
                    rel = base / "releases" / label
                    (rel / "slotfather").mkdir(parents=True)
                    (rel / "slotfather" / "version.json").write_text(json.dumps(payload), encoding="utf-8")
                    _write_wrapper(bin_dir, "slotfather", rel)
                    self.assertIsNone(INSTALL.installed_release_info(bin_dir, "slotfather"))

            # Mismatched INSTALL.json alongside COMMIT must also be rejected.
            _seed_commit_release(
                base,
                bin_dir,
                "lanefather",
                commit,
                style="commit",
                install_json={"v": 1, "commit": "d" * 40},
            )
            self.assertIsNone(INSTALL.installed_release_info(bin_dir, "lanefather"))

    def test_binary_non_utf8_and_nul_files_return_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bin_dir = base / "bin"
            bin_dir.mkdir(parents=True)

            # Non-UTF-8 binary executable in bin_dir must return None instead of crashing.
            (bin_dir / "slotfather").write_bytes(b"\xff\xfe\x00\x01")
            self.assertIsNone(INSTALL.installed_release_info(bin_dir, "slotfather"))

            # Valid UTF-8 header followed by NUL byte must return None (ast.parse ValueError on 3.11+).
            (bin_dir / "slotfather").write_bytes(b"#!/usr/bin/python3\n\x00sys.path.insert(0, '/tmp')\n")
            self.assertIsNone(INSTALL.installed_release_info(bin_dir, "slotfather"))

            # Oversized binary/file in bin_dir must return None without reading unbounded memory.
            (bin_dir / "slotfather").write_bytes(b"#!/usr/bin/python3\n" + b"a" * (INSTALL.MAX_WRAPPER_BYTES + 16))
            self.assertIsNone(INSTALL.installed_release_info(bin_dir, "slotfather"))

            # Non-UTF-8 COMMIT metadata must return None cleanly.
            rel = base / "releases" / "bad-commit"
            (rel / "lanefather").mkdir(parents=True)
            (rel / "lanefather" / "COMMIT").write_bytes(b"\xff\xfe\x00\x01")
            _write_wrapper(bin_dir, "lanefather", rel)
            self.assertIsNone(INSTALL.installed_release_info(bin_dir, "lanefather"))


class NeedsUpgradeTests(unittest.TestCase):
    def test_detects_shipping_changes_companion_commands_and_interpreter_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_fake_repo(base)
            bin_dir = base / "bin"
            base_sha = _head(repo)

            _seed_commit_release(base, bin_dir, "slotfather", base_sha, style="version.json")
            _seed_commit_release(base, bin_dir, "lanefather", base_sha, style="commit")
            _seed_commit_release(base, bin_dir, "godfather", base_sha, style="version.json")

            # Identical commit -> no upgrade.
            sf_info = INSTALL.installed_release_info(bin_dir, "slotfather")
            stale, _ = INSTALL.needs_upgrade(repo, "slotfather", base_sha, sf_info, sys.executable, bin_dir=bin_dir)
            self.assertFalse(stale)

            # Missing companion command triggers upgrade.
            (bin_dir / "slotfather-sweep").unlink()
            stale, reason = INSTALL.needs_upgrade(
                repo, "slotfather", base_sha, sf_info, sys.executable, bin_dir=bin_dir,
            )
            self.assertTrue(stale)
            self.assertIn("slotfather-sweep", reason)
            _write_wrapper(bin_dir, "slotfather", sf_info.release_dir)

            # Explicit interpreter change triggers upgrade.
            stale, reason = INSTALL.needs_upgrade(
                repo,
                "slotfather",
                base_sha,
                sf_info,
                "/other/python3",
                bin_dir=bin_dir,
                explicit_python=True,
            )
            self.assertTrue(stale)
            self.assertIn("interpreter changed", reason)

            # Commit touching only lanefather leaves slotfather and godfather up to date.
            (repo / "lanefather" / "lanefather" / "cli.py").write_text("v = 2\n", encoding="utf-8")
            _git(repo, "commit", "-qam", "lanefather change")
            sha2 = _head(repo)

            lf_info = INSTALL.installed_release_info(bin_dir, "lanefather")
            gf_info = INSTALL.installed_release_info(bin_dir, "godfather")
            self.assertTrue(INSTALL.needs_upgrade(repo, "lanefather", sha2, lf_info, sys.executable)[0])
            self.assertFalse(INSTALL.needs_upgrade(repo, "slotfather", sha2, sf_info, sys.executable)[0])
            self.assertFalse(INSTALL.needs_upgrade(repo, "godfather", sha2, gf_info, sys.executable)[0])

            # Commit touching common/eventcheck.py triggers godfather only, not slotfather.
            (repo / "common" / "eventcheck.py").write_text("# eventcheck v2\n", encoding="utf-8")
            _git(repo, "commit", "-qam", "eventcheck change")
            sha3 = _head(repo)
            self.assertTrue(INSTALL.needs_upgrade(repo, "godfather", sha3, gf_info, sys.executable)[0])
            self.assertFalse(INSTALL.needs_upgrade(repo, "slotfather", sha3, sf_info, sys.executable)[0])

    def test_missing_commit_and_dirty_shipping_paths_trigger_upgrade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_fake_repo(base)
            bin_dir = base / "bin"
            head = _head(repo)

            # Unknown commit (e.g. shallow clone) triggers upgrade.
            missing_sha = "f" * 40
            _seed_commit_release(base, bin_dir, "slotfather", missing_sha, style="version.json")
            missing_info = INSTALL.installed_release_info(bin_dir, "slotfather")
            stale, reason = INSTALL.needs_upgrade(
                repo, "slotfather", head, missing_info, sys.executable, bin_dir=bin_dir,
            )
            self.assertTrue(stale)
            self.assertIn("not found in checkout", reason)

            # Dirty shipping path triggers upgrade for affected package only.
            _seed_commit_release(base, bin_dir, "slotfather", head, style="version.json")
            _seed_commit_release(base, bin_dir, "godfather", head, style="version.json")
            sf_info = INSTALL.installed_release_info(bin_dir, "slotfather")
            gf_info = INSTALL.installed_release_info(bin_dir, "godfather")
            (repo / "slotfather" / "src" / "slotfather" / "cli.py").write_text("v = 999\n", encoding="utf-8")
            stale_sf, reason_sf = INSTALL.needs_upgrade(
                repo, "slotfather", head, sf_info, sys.executable, bin_dir=bin_dir,
            )
            self.assertTrue(stale_sf)
            self.assertIn("uncommitted shipping inputs", reason_sf)
            self.assertFalse(
                INSTALL.needs_upgrade(repo, "godfather", head, gf_info, sys.executable, bin_dir=bin_dir)[0]
            )


class SyncOriginTests(unittest.TestCase):
    def _make_clone_pair(self, base: Path) -> tuple[Path, Path]:
        upstream = _init_fake_repo(base / "up")
        clone = base / "clone"
        subprocess.run(["git", "clone", "-q", str(upstream), str(clone)], check=True)
        return upstream, clone

    def test_fast_forwards_clean_main_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            upstream, clone = self._make_clone_pair(base)
            (upstream / "README.md").write_text("# updated\n", encoding="utf-8")
            _git(upstream, "commit", "-qam", "upstream update")
            expected = _head(upstream)

            synced = INSTALL.sync_origin(clone, lock_path=base / "sync.lock")
            self.assertEqual(expected, synced)
            self.assertEqual(expected, _head(clone))

    def test_refuses_dirty_wrong_branch_detached_untracked_shipping_and_diverged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            upstream, clone = self._make_clone_pair(base)
            initial = _head(clone)
            lock_path = base / "sync.lock"

            # 1. Tracked modification.
            (clone / "README.md").write_text("# dirty\n", encoding="utf-8")
            with self.assertRaises(INSTALL.SyncRefusal):
                INSTALL.sync_origin(clone, lock_path=lock_path)
            _git(clone, "checkout", "--", "README.md")

            # 2. Untracked file under shipping paths.
            untracked = clone / "slotfather" / "src" / "extra.py"
            untracked.write_text("x = 1\n", encoding="utf-8")
            with self.assertRaises(INSTALL.SyncRefusal):
                INSTALL.sync_origin(clone, lock_path=lock_path)
            untracked.unlink()

            # 3. Wrong branch.
            _git(clone, "checkout", "-q", "-b", "dev")
            with self.assertRaises(INSTALL.SyncRefusal):
                INSTALL.sync_origin(clone, lock_path=lock_path)

            # 4. Detached HEAD.
            _git(clone, "checkout", "-q", "--detach", initial)
            with self.assertRaises(INSTALL.SyncRefusal):
                INSTALL.sync_origin(clone, lock_path=lock_path)
            _git(clone, "checkout", "-q", "main")

            # 5. Local commit ahead of origin/main (diverged).
            (clone / "README.md").write_text("# local\n", encoding="utf-8")
            _git(clone, "commit", "-qam", "local commit")
            local_sha = _head(clone)
            (upstream / "README.md").write_text("# remote\n", encoding="utf-8")
            _git(upstream, "commit", "-qam", "remote commit")
            with self.assertRaises(INSTALL.SyncRefusal):
                INSTALL.sync_origin(clone, lock_path=lock_path)
            self.assertEqual(local_sha, _head(clone))

    def test_fast_forwards_single_branch_clone_via_fetch_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            upstream = _init_fake_repo(base / "up")
            _git(upstream, "branch", "dev")
            clone = base / "clone"
            subprocess.run(
                ["git", "clone", "-q", "--single-branch", "-b", "dev", str(upstream), str(clone)],
                check=True,
            )
            _git(clone, "checkout", "-q", "-b", "main")
            (upstream / "README.md").write_text("# single-branch upstream\n", encoding="utf-8")
            _git(upstream, "commit", "-qam", "upstream main commit")
            expected = _head(upstream)

            synced = INSTALL.sync_origin(clone, lock_path=base / "sync.lock")
            self.assertEqual(expected, synced)
            self.assertEqual(expected, _head(clone))


class InstallAllTests(unittest.TestCase):
    def _write_stub_installer(self, repo: Path, pkg: str, *, fail: bool = False) -> None:
        script = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "py = args[args.index('--python') + 1]\n"
            "bin_dir = Path(args[args.index('--bin') + 1])\n"
            f"if {fail!r}:\n"
            "    print('stub failure', file=sys.stderr)\n"
            "    sys.exit(7)\n"
            "import subprocess\n"
            "repo = Path(__file__).resolve().parents[1]\n"
            "sha = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()\n"
            f"pkg = {pkg!r}\n"
            "rel = bin_dir.parent / 'releases' / f'{pkg}-{sha[:12]}'\n"
            "(rel / pkg).mkdir(parents=True, exist_ok=True)\n"
            "(rel / pkg / 'COMMIT').write_text(sha + '\\n', encoding='utf-8')\n"
            "bin_dir.mkdir(parents=True, exist_ok=True)\n"
            "cmds = {\n"
            "    'slotfather': ('slotfather', 'slotfather-stats', 'slotfather-sweep'),\n"
            "    'spawnfather': ('spawnfather', 'junkfather'),\n"
            "}.get(pkg, (pkg,))\n"
            "for cmd in cmds:\n"
            "    p = bin_dir / cmd\n"
            "    p.write_text(f'#!{py}\\nimport sys\\nsys.path.insert(0, {str(rel)!r})\\n', encoding='utf-8')\n"
            "    p.chmod(0o755)\n"
        )
        (repo / pkg / "install.py").write_text(script, encoding="utf-8")

    def test_selective_upgrade_expect_installed_only_and_partial_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_fake_repo(base)
            for pkg in INSTALL.PACKAGES:
                self._write_stub_installer(repo, pkg)
            _git(repo, "commit", "-qam", "stub installers")
            sha1 = _head(repo)
            bin_dir = base / "bin"

            with mock.patch.object(INSTALL, "_validate_target_interpreter", return_value=sys.executable), \
                    mock.patch("sys.stdout", new_callable=io.StringIO):
                rc = INSTALL.install_all(repo, bin_dir=bin_dir, expect_sha=sha1)
            self.assertEqual(0, rc)
            for pkg in INSTALL.PACKAGES:
                info = INSTALL.installed_release_info(bin_dir, pkg)
                self.assertIsNotNone(info)
                assert info is not None
                self.assertEqual(sha1, info.commit)

            # --check-installed passes at sha1, fails on wrong sha.
            with mock.patch("sys.stdout", new_callable=io.StringIO), \
                    mock.patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(0, INSTALL.install_all(repo, bin_dir=bin_dir, check_installed_sha=sha1))
                self.assertEqual(1, INSTALL.install_all(repo, bin_dir=bin_dir, check_installed_sha="0" * 40))

            # Change only tokenfather; install_all upgrades only tokenfather and skips the other 4.
            (repo / "tokenfather" / "tokenfather" / "cli.py").write_text("v = 2\n", encoding="utf-8")
            _git(repo, "commit", "-qam", "tokenfather v2")
            sha2 = _head(repo)
            out = io.StringIO()
            with mock.patch.object(INSTALL, "_validate_target_interpreter", return_value=sys.executable), \
                    mock.patch("sys.stdout", out):
                rc = INSTALL.install_all(repo, bin_dir=bin_dir, expect_sha=sha2)
            self.assertEqual(0, rc)
            self.assertIn("upgraded 1, skipped 4", out.getvalue())
            tf_info = INSTALL.installed_release_info(bin_dir, "tokenfather")
            assert tf_info is not None
            self.assertEqual(sha2, tf_info.commit)

            # --installed-only on a fresh bin dir with only slotfather installs only slotfather.
            runner_bin = base / "runner-bin"
            _seed_commit_release(base / "runner", runner_bin, "slotfather", sha1, style="version.json")
            (repo / "slotfather" / "src" / "slotfather" / "cli.py").write_text("v = 2\n", encoding="utf-8")
            _git(repo, "commit", "-qam", "slotfather v2")
            sha3 = _head(repo)
            with mock.patch.object(INSTALL, "_validate_target_interpreter", return_value=sys.executable), \
                    mock.patch("sys.stdout", new_callable=io.StringIO):
                rc = INSTALL.install_all(repo, bin_dir=runner_bin, installed_only=True, expect_sha=sha3)
            self.assertEqual(0, rc)
            self.assertTrue((runner_bin / "slotfather").is_file())
            self.assertFalse((runner_bin / "godfather").exists())

            # Partial failure stops at failing package and resumes cleanly on rerun.
            partial_bin = base / "partial-bin"
            self._write_stub_installer(repo, "lanefather", fail=True)
            _git(repo, "commit", "-qam", "break lanefather installer")
            with mock.patch.object(INSTALL, "_validate_target_interpreter", return_value=sys.executable), \
                    mock.patch("sys.stdout", new_callable=io.StringIO), \
                    mock.patch("sys.stderr", new_callable=io.StringIO):
                rc = INSTALL.install_all(repo, bin_dir=partial_bin)
            self.assertEqual(7, rc)
            self.assertTrue((partial_bin / "slotfather").is_file())
            self.assertFalse((partial_bin / "lanefather").exists())
            self.assertFalse((partial_bin / "spawnfather").exists())

            self._write_stub_installer(repo, "lanefather", fail=False)
            _git(repo, "commit", "-qam", "fix lanefather installer")
            sha_fixed = _head(repo)
            out2 = io.StringIO()
            with mock.patch.object(INSTALL, "_validate_target_interpreter", return_value=sys.executable), \
                    mock.patch("sys.stdout", out2):
                rc = INSTALL.install_all(repo, bin_dir=partial_bin, expect_sha=sha_fixed)
            self.assertEqual(0, rc)
            self.assertIn("slotfather: skipped", out2.getvalue())
            self.assertIn("lanefather: upgrading", out2.getvalue())

    def test_venv_interpreter_rejected_before_any_package_installs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_fake_repo(base)
            bin_dir = base / "bin"
            err = io.StringIO()
            with mock.patch.object(
                INSTALL,
                "resolve_interpreter",
                side_effect=INSTALL.InstallError("belongs to a virtual environment"),
            ) as mocked_resolve, \
                    mock.patch("sys.stderr", err):
                rc = INSTALL.install_all(repo, bin_dir=bin_dir, python="/tmp/fake/.venv/bin/python3")
            self.assertEqual(1, rc)
            self.assertIn("virtual environment", err.getvalue())
            self.assertFalse(bin_dir.exists())
            _, kwargs = mocked_resolve.call_args
            self.assertFalse(kwargs["allow_venv"])
            self.assertFalse(kwargs["allow_explicit_venv"])

    def test_all_subcommand_aliases_help_exits_0(self) -> None:
        for alias in ("all", "install-all", "--all"):
            with self.subTest(alias=alias):
                done = subprocess.run(
                    [sys.executable, str(ROOT / "install.py"), alias, "--help"],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(0, done.returncode, done.stderr)
                self.assertIn("--sync", done.stdout)

    def test_refuses_dirty_shipping_paths_before_mutating_bin_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_fake_repo(base)
            for pkg in INSTALL.PACKAGES:
                self._write_stub_installer(repo, pkg)
            _git(repo, "commit", "-qam", "stub installers")
            bin_dir = base / "bin"

            # Dirty slotfather shipping file refuses install_all before mutating bin_dir.
            (repo / "slotfather" / "src" / "slotfather" / "cli.py").write_text("v = 'dirty'\n", encoding="utf-8")
            err = io.StringIO()
            with mock.patch.object(INSTALL, "_validate_target_interpreter", return_value=sys.executable), \
                    mock.patch("sys.stderr", err):
                rc = INSTALL.install_all(repo, bin_dir=bin_dir)
            self.assertEqual(1, rc)
            self.assertIn("uncommitted shipping inputs", err.getvalue())
            self.assertFalse((bin_dir / "slotfather").exists())

            # Unrelated clean package can still be installed when explicitly scoped.
            with mock.patch.object(INSTALL, "_validate_target_interpreter", return_value=sys.executable), \
                    mock.patch("sys.stdout", new_callable=io.StringIO):
                rc = INSTALL.install_all(repo, bin_dir=bin_dir, packages=["tokenfather"])
            self.assertEqual(0, rc)
            self.assertTrue((bin_dir / "tokenfather").is_file())
            self.assertFalse((bin_dir / "slotfather").exists())

            # Dirty godfather shipping file also refuses before mutating bin_dir.
            _git(repo, "checkout", "--", "slotfather/src/slotfather/cli.py")
            (repo / "godfather" / "src" / "godfather" / "app.py").write_text("v = 'dirty'\n", encoding="utf-8")
            err2 = io.StringIO()
            with mock.patch.object(INSTALL, "_validate_target_interpreter", return_value=sys.executable), \
                    mock.patch("sys.stderr", err2):
                rc = INSTALL.install_all(repo, bin_dir=bin_dir, packages=["godfather"])
            self.assertEqual(1, rc)
            self.assertIn("uncommitted shipping inputs", err2.getvalue())
            self.assertFalse((bin_dir / "godfather").exists())

    def test_relative_bin_dir_resolved_to_absolute_for_installers_and_systemd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_fake_repo(base)
            # Stub godfather installer that enforces absolute --bin just like the real one.
            (repo / "godfather" / "install.py").write_text(
                "import sys\n"
                "from pathlib import Path\n"
                "args = sys.argv[1:]\n"
                "bin_dir = Path(args[args.index('--bin') + 1])\n"
                "if not bin_dir.is_absolute():\n"
                "    print('godfather install: --bin takes an absolute directory', file=sys.stderr)\n"
                "    sys.exit(2)\n"
                "bin_dir.mkdir(parents=True, exist_ok=True)\n"
                "(bin_dir / 'godfather').write_text('#!/usr/bin/python3\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            _git(repo, "commit", "-qam", "strict absolute bin stub")
            caller_cwd = base / "caller-cwd"
            caller_cwd.mkdir()
            prev_cwd = os.getcwd()
            try:
                os.chdir(caller_cwd)
                expected_bin = Path(os.path.abspath("./rel-bin"))

                out = io.StringIO()
                with mock.patch.object(INSTALL, "_validate_target_interpreter", return_value=sys.executable), \
                        mock.patch("sys.stdout", out):
                    rc = INSTALL._main_all(["--bin", "./rel-bin", "--print-systemd"], root=repo)
                self.assertEqual(0, rc)
                self.assertIn(f"--bin {expected_bin}", out.getvalue())

                with mock.patch.object(INSTALL, "_validate_target_interpreter", return_value=sys.executable), \
                        mock.patch("sys.stdout", new_callable=io.StringIO):
                    rc = INSTALL.install_all(repo, bin_dir=Path("./rel-bin"), packages=["godfather"])
                self.assertEqual(0, rc)
                self.assertTrue((expected_bin / "godfather").is_file())
            finally:
                os.chdir(prev_cwd)

    def test_conflicting_mode_flags_exit_2(self) -> None:
        sha = "a" * 40
        cases = [
            ["all", "--deploy", "vm110", "--check-installed", sha],
            ["all", "--deploy", "vm110", "--packages", "slotfather"],
            ["all", "--deploy", "vm110", "--bin", "/tmp/bin"],
            ["all", "--deploy", "vm110", "--python", sys.executable],
            ["all", "--deploy", "vm110", "--force"],
            ["all", "--deploy", "vm110", "--sync"],
            ["all", "--deploy", "vm110", "--installed-only"],
            ["all", "--print-systemd", "--systemd-user"],
            ["all", "--print-systemd", "--systemd-user", "--enable"],
            ["all", "--print-systemd", "--sync"],
            ["all", "--systemd-user", "--expect", sha],
            ["all", "--check-installed", sha, "--sync"],
            ["all", "--check-installed", sha, "--expect", sha],
            ["all", "--check-installed", sha, "--force"],
        ]
        for argv in cases:
            with self.subTest(argv=argv), \
                    mock.patch.object(
                        INSTALL.subprocess, "run", side_effect=AssertionError("subprocess must not run"),
                    ), \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                rc = INSTALL.main(argv)
            self.assertEqual(2, rc, err.getvalue())
            self.assertIn("cannot be combined", err.getvalue())


class DeployRemoteTests(unittest.TestCase):
    def test_rejects_invalid_hosts_before_spawning_ssh(self) -> None:
        for bad_host in ("-oProxyCommand=id", "host;rm", "a b", "good,-bad", ""):
            with self.subTest(bad_host=bad_host), \
                    mock.patch.object(INSTALL.subprocess, "run", side_effect=AssertionError("ssh must not run")), \
                    mock.patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(2, INSTALL.deploy_remote(ROOT, bad_host))

    def test_resolves_hosts_from_env_and_config_file_and_passes_double_dash(self) -> None:
        calls: list[list[str]] = []

        def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

        with mock.patch.dict(os.environ, {"FATHERS_DEPLOY_HOSTS": "vm110, vm111"}), \
                mock.patch.object(INSTALL.subprocess, "run", side_effect=fake_run), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            rc = INSTALL.deploy_remote(ROOT, "all", expect_sha="a" * 40)
        self.assertEqual(0, rc)
        self.assertEqual(2, len(calls))
        self.assertEqual(["ssh", "--", "vm110"], calls[0][:3])
        self.assertEqual(["ssh", "--", "vm111"], calls[1][:3])
        self.assertEqual(4, len(calls[0]))
        self.assertTrue(calls[0][3].startswith("sh -lc "))
        self.assertIn("--expect", calls[0][3])

        calls.clear()
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "fathers" / "hosts"
            cfg.parent.mkdir(parents=True)
            cfg.write_text("# comment\nbuild-box  # inline\n\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"FATHERS_DEPLOY_HOSTS": "", "XDG_CONFIG_HOME": tmp}), \
                    mock.patch.object(INSTALL.subprocess, "run", side_effect=fake_run), \
                    mock.patch("sys.stdout", new_callable=io.StringIO):
                rc = INSTALL.deploy_remote(ROOT, "configured")
        self.assertEqual(0, rc)
        self.assertEqual([["ssh", "--", "build-box"]], [c[:3] for c in calls])
        self.assertTrue(calls[0][3].startswith("sh -lc "))

    def test_ssh_wire_command_executes_under_posix_sh(self) -> None:
        captured: list[list[str]] = []

        def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            captured.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        sha = "a" * 40
        with mock.patch.object(INSTALL.subprocess, "run", side_effect=fake_run):
            rc = INSTALL.deploy_remote(ROOT, "devbox", expect_sha=sha)
        self.assertEqual(0, rc)
        self.assertEqual(1, len(captured))
        wire_cmd = " ".join(captured[0][3:])

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            fathers_dir = home / "fathers"
            (fathers_dir / ".git").mkdir(parents=True)
            marker = home / "invoked.json"
            (fathers_dir / "install.py").write_text(
                "import json, sys\n"
                "from pathlib import Path\n"
                f"Path({str(marker)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n",
                encoding="utf-8",
            )
            env = {
                "HOME": str(home),
                "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
            }
            done = subprocess.run(["/bin/sh", "-c", wire_cmd], env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(0, done.returncode, done.stderr)
            self.assertEqual(
                ["all", "--sync", "--installed-only", "--remote", "origin", "--branch", "main", "--expect", sha],
                json.loads(marker.read_text(encoding="utf-8")),
            )

        # Without ~/fathers/.git, the same wire command exits NO_CHECKOUT_EXIT with found tools.
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            sf_bin = home / ".local" / "bin" / "slotfather"
            sf_bin.parent.mkdir(parents=True)
            sf_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            sf_bin.chmod(0o755)
            env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
            done = subprocess.run(["/bin/sh", "-c", wire_cmd], env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(INSTALL.NO_CHECKOUT_EXIT, done.returncode, done.stderr)
            self.assertIn("FATHERS_NO_CHECKOUT=slotfather", done.stdout)

    def test_no_remote_checkout_delegates_slotfather_only_or_fails_closed(self) -> None:
        calls: list[list[str]] = []

        def fake_slotfather_only(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            if argv[0] == "ssh":
                return subprocess.CompletedProcess(
                    argv, INSTALL.NO_CHECKOUT_EXIT, stdout="FATHERS_NO_CHECKOUT=slotfather\n", stderr="",
                )
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        with mock.patch.object(INSTALL.subprocess, "run", side_effect=fake_slotfather_only), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            rc = INSTALL.deploy_remote(ROOT, "vm110")
        self.assertEqual(0, rc)
        self.assertEqual([sys.executable, str(ROOT / "slotfather" / "install.py"), "--host", "vm110"], calls[-1])

        def fake_multi_tools(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                argv,
                INSTALL.NO_CHECKOUT_EXIT,
                stdout="FATHERS_NO_CHECKOUT=slotfather,lanefather\n",
                stderr="",
            )

        err = io.StringIO()
        with mock.patch.object(INSTALL.subprocess, "run", side_effect=fake_multi_tools), \
                mock.patch("sys.stderr", err):
            rc = INSTALL.deploy_remote(ROOT, "devbox")
        self.assertEqual(3, rc)
        self.assertIn("git clone https://github.com/maxvyshniakov/fathers.git ~/fathers", err.getvalue())

    def test_slotfather_fallback_refuses_expect_mismatch_and_dirty_tree(self) -> None:
        real_run = subprocess.run
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_fake_repo(Path(tmp))
            head = _head(repo)

            def fake_ssh_only(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                if argv[0] == "ssh":
                    return subprocess.CompletedProcess(
                        argv, INSTALL.NO_CHECKOUT_EXIT, stdout="FATHERS_NO_CHECKOUT=slotfather\n", stderr="",
                    )
                if argv[0] == "git":
                    return real_run(argv, **kwargs)  # type: ignore[call-overload]
                raise AssertionError(f"slotfather/install.py must not run: {argv}")

            # 1. --expect mismatch must refuse before running slotfather/install.py --host.
            err = io.StringIO()
            with mock.patch.object(INSTALL.subprocess, "run", side_effect=fake_ssh_only), \
                    mock.patch("sys.stderr", err):
                rc = INSTALL.deploy_remote(repo, "vm110", expect_sha="0" * 40)
            self.assertEqual(1, rc)
            self.assertIn("expected HEAD", err.getvalue())

            # 2. Dirty slotfather shipping path must refuse even when HEAD matches --expect.
            (repo / "slotfather" / "src" / "slotfather" / "cli.py").write_text("v = 'dirty'\n", encoding="utf-8")
            err2 = io.StringIO()
            with mock.patch.object(INSTALL.subprocess, "run", side_effect=fake_ssh_only), \
                    mock.patch("sys.stderr", err2):
                rc = INSTALL.deploy_remote(repo, "vm110", expect_sha=head)
            self.assertEqual(1, rc)
            self.assertIn("dirty slotfather shipping inputs", err2.getvalue())


class SystemdUnitsTests(unittest.TestCase):
    def test_renders_and_writes_units_and_handles_enable_on_macos_and_linux(self) -> None:
        service, timer = INSTALL.render_systemd_units(
            ROOT,
            python="/usr/bin/python3",
            interval="15min",
            installed_only=True,
        )
        self.assertIn("Type=oneshot", service)
        expected_exec = f"ExecStart=/usr/bin/python3 {ROOT.resolve() / 'install.py'} all --sync --installed-only"
        self.assertIn(expected_exec, service)
        self.assertIn("OnBootSec=2min", timer)
        self.assertIn("OnUnitActiveSec=15min", timer)
        self.assertIn("Persistent=true", timer)
        self.assertIn("WantedBy=timers.target", timer)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            # Writing without --enable succeeds on any OS.
            with mock.patch("sys.stdout", new_callable=io.StringIO):
                rc = INSTALL.install_systemd_user(
                    ROOT, python="/usr/bin/python3", installed_only=True, enable=False, config_home=cfg,
                )
            self.assertEqual(0, rc)
            self.assertEqual(service, (cfg / "systemd" / "user" / "fathers-sync.service").read_text(encoding="utf-8"))
            self.assertEqual(timer, (cfg / "systemd" / "user" / "fathers-sync.timer").read_text(encoding="utf-8"))

            # --enable on macOS refuses cleanly with exit 3.
            err = io.StringIO()
            with mock.patch.object(INSTALL.sys, "platform", "darwin"), \
                    mock.patch("sys.stdout", new_callable=io.StringIO), \
                    mock.patch("sys.stderr", err):
                rc = INSTALL.install_systemd_user(
                    ROOT, python="/usr/bin/python3", enable=True, config_home=cfg,
                )
            self.assertEqual(3, rc)
            self.assertIn("Linux", err.getvalue())

            # --enable on Linux without systemctl refuses cleanly with exit 3.
            err = io.StringIO()
            with mock.patch.object(INSTALL.sys, "platform", "linux"), \
                    mock.patch.object(INSTALL.shutil, "which", return_value=None), \
                    mock.patch("sys.stdout", new_callable=io.StringIO), \
                    mock.patch("sys.stderr", err):
                rc = INSTALL.install_systemd_user(
                    ROOT, python="/usr/bin/python3", enable=True, config_home=cfg,
                )
            self.assertEqual(3, rc)
            self.assertIn("systemctl not found", err.getvalue())

            # --enable on Linux with systemctl runs daemon-reload and enable --now.
            calls: list[list[str]] = []

            def fake_systemctl(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                calls.append(argv)
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

            with mock.patch.object(INSTALL.sys, "platform", "linux"), \
                    mock.patch.object(INSTALL.shutil, "which", return_value="/usr/bin/systemctl"), \
                    mock.patch.object(INSTALL.subprocess, "run", side_effect=fake_systemctl), \
                    mock.patch("sys.stdout", new_callable=io.StringIO):
                rc = INSTALL.install_systemd_user(
                    ROOT, python="/usr/bin/python3", enable=True, config_home=cfg,
                )
            self.assertEqual(0, rc)
            self.assertEqual(
                [
                    ["/usr/bin/systemctl", "--user", "daemon-reload"],
                    ["/usr/bin/systemctl", "--user", "enable", "--now", "fathers-sync.timer"],
                ],
                calls,
            )

    def test_enable_without_systemd_user_exits_2(self) -> None:
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            rc = INSTALL.main(["all", "--enable"])
        self.assertEqual(2, rc)
        self.assertIn("--enable requires --systemd-user", err.getvalue())


class RealInstallerContractTests(unittest.TestCase):
    @staticmethod
    def _load_package_installer(pkg: str) -> ModuleType:
        mod_name = f"fathers_contract_{pkg}_install"
        if mod_name in sys.modules:
            return sys.modules[mod_name]
        spec = importlib.util.spec_from_file_location(mod_name, ROOT / pkg / "install.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        pkg_dir = str(ROOT / pkg)
        saved_path = list(sys.path)
        sys.path.insert(0, pkg_dir)
        # Clear any namespace package shadowed by ROOT/<pkg> when cwd == ROOT.
        existing = sys.modules.get(pkg)
        if existing is not None and getattr(existing, "__file__", None) is None:
            sys.modules.pop(pkg, None)
        try:
            sys.modules[mod_name] = module
            spec.loader.exec_module(module)
        finally:
            sys.path[:] = saved_path
        return module

    @staticmethod
    def _normalize_rel(pkg: str, raw_paths: list[str] | tuple[str, ...]) -> set[str]:
        pkg_root = (ROOT / pkg).resolve()
        repo_root = ROOT.resolve()
        normalized: set[str] = set()
        for entry in raw_paths:
            path = Path(entry)
            resolved = path.resolve() if path.is_absolute() else (pkg_root / path).resolve()
            normalized.add(resolved.relative_to(repo_root).as_posix())
        return normalized

    def test_package_commands_and_shipping_paths_match_real_installers(self) -> None:
        sf = self._load_package_installer("slotfather")
        lf = self._load_package_installer("lanefather")
        sp = self._load_package_installer("spawnfather")
        gf = self._load_package_installer("godfather")
        tf = self._load_package_installer("tokenfather")

        # 1. PACKAGE_COMMANDS lockstep with real package installers.
        self.assertEqual(tuple(sf.COMMANDS), INSTALL.PACKAGE_COMMANDS["slotfather"])
        self.assertEqual(("lanefather",), INSTALL.PACKAGE_COMMANDS["lanefather"])
        self.assertEqual(tuple(sp.TOOL_NAMES), INSTALL.PACKAGE_COMMANDS["spawnfather"])
        self.assertEqual((gf.COMMAND,), INSTALL.PACKAGE_COMMANDS["godfather"])
        self.assertEqual(("tokenfather",), INSTALL.PACKAGE_COMMANDS["tokenfather"])

        # 2. SHIPPING_PATHS lockstep with each real installer's shipping/status inputs.
        captured_sf: list[str] = []

        def capture_identity(
            _root: object,
            _files: object,
            status_paths: list[str],
            **_kwargs: object,
        ) -> dict[str, object]:
            captured_sf.extend(status_paths)
            return {}

        with mock.patch.object(sf, "git_source_identity", side_effect=capture_identity):
            sf.source_identity(ROOT / "slotfather")
        self.assertEqual(
            self._normalize_rel("slotfather", captured_sf),
            set(INSTALL.SHIPPING_PATHS["slotfather"]),
        )

        captured_gf: list[str] = []

        def capture_gf_identity(
            _root: object,
            _files: object,
            status_paths: list[str],
            **_kwargs: object,
        ) -> dict[str, object]:
            captured_gf.extend(status_paths)
            return {}

        with mock.patch.object(gf, "git_source_identity", side_effect=capture_gf_identity):
            gf.source_identity(ROOT / "godfather")
        self.assertEqual(
            self._normalize_rel("godfather", captured_gf),
            set(INSTALL.SHIPPING_PATHS["godfather"]),
        )

        captured_lf: list[str] = []

        def capture_lf_commit(_src: object, paths: tuple[str, ...], **_kwargs: object) -> str:
            captured_lf.extend(paths)
            return "a" * 40

        with mock.patch.object(lf, "committed_head", side_effect=capture_lf_commit):
            lf.commit()
        self.assertEqual(
            self._normalize_rel("lanefather", captured_lf),
            set(INSTALL.SHIPPING_PATHS["lanefather"]),
        )

        captured_sp: list[str] = []

        def capture_sp_commit(_src: object, paths: tuple[str, ...], **_kwargs: object) -> str:
            captured_sp.extend(paths)
            return "a" * 40

        with mock.patch.object(sp, "committed_head", side_effect=capture_sp_commit):
            sp.commit()
        # spawnfather/install.py also copies CHANGELOG.md into the release in populate().
        self.assertEqual(
            self._normalize_rel("spawnfather", captured_sp) | {"spawnfather/CHANGELOG.md"},
            set(INSTALL.SHIPPING_PATHS["spawnfather"]),
        )

        self.assertEqual(
            self._normalize_rel("tokenfather", tf.SHIPPING),
            set(INSTALL.SHIPPING_PATHS["tokenfather"]),
        )

    def test_installed_release_info_parses_real_package_wrappers(self) -> None:
        sf = self._load_package_installer("slotfather")
        lf = self._load_package_installer("lanefather")
        sp = self._load_package_installer("spawnfather")
        gf = self._load_package_installer("godfather")
        tf = self._load_package_installer("tokenfather")

        commit = "e" * 40
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bin_dir = base / "bin"
            bin_dir.mkdir(parents=True)

            # slotfather: package_wrapper + ENV_SHEBANG replacement + version.json
            sf_rel = base / "lib" / "slotfather" / "releases" / "rel1"
            (sf_rel / "slotfather").mkdir(parents=True)
            (sf_rel / "slotfather" / "version.json").write_text(
                json.dumps({"v": 1, "commit": commit, "dirty": False}),
                encoding="utf-8",
            )
            sf_payload = sf.package_wrapper(sf_rel, "slotfather")
            assert sf_payload.startswith(sf.ENV_SHEBANG)
            sf_payload = b"#!" + os.fsencode(sys.executable) + b"\n" + sf_payload[len(sf.ENV_SHEBANG) :]
            (bin_dir / "slotfather").write_bytes(sf_payload)

            # godfather: wrapper() + version.json
            gf_rel = base / "lib" / "godfather" / "releases" / "rel1"
            (gf_rel / "godfather").mkdir(parents=True)
            (gf_rel / "godfather" / "version.json").write_text(
                json.dumps({"v": 1, "commit": commit, "dirty": False}),
                encoding="utf-8",
            )
            (bin_dir / "godfather").write_bytes(gf.wrapper(gf_rel, sys.executable))

            # lanefather, spawnfather, tokenfather: LAUNCHER + share/<pkg>/current symlink + COMMIT
            expected_rels: dict[str, Path] = {"slotfather": sf_rel, "godfather": gf_rel}
            for pkg, mod in (("lanefather", lf), ("spawnfather", sp), ("tokenfather", tf)):
                rel = base / "share" / pkg / "releases" / "rel1"
                (rel / pkg).mkdir(parents=True)
                (rel / pkg / "COMMIT").write_text(commit + "\n", encoding="utf-8")
                current = base / "share" / pkg / "current"
                current.symlink_to(rel)
                (bin_dir / pkg).write_text(
                    mod.LAUNCHER.format(python=sys.executable, current=str(current)),
                    encoding="utf-8",
                )
                expected_rels[pkg] = rel

            for pkg, rel in expected_rels.items():
                with self.subTest(pkg=pkg):
                    info = INSTALL.installed_release_info(bin_dir, pkg)
                    self.assertIsNotNone(info)
                    assert info is not None
                    self.assertEqual(pkg, info.package)
                    self.assertEqual(commit, info.commit)
                    self.assertEqual(sys.executable, info.python)
                    self.assertEqual(rel.resolve(), info.release_dir)


if __name__ == "__main__":
    unittest.main()
