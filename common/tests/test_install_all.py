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
        self.assertEqual(["ssh", "--", "vm110", "sh", "-lc"], calls[0][:5])
        self.assertEqual(["ssh", "--", "vm111", "sh", "-lc"], calls[1][:5])
        self.assertIn("--expect", calls[0][5])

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
        self.assertEqual([["ssh", "--", "build-box", "sh", "-lc"]], [c[:5] for c in calls])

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
        self.assertEqual(2, len(calls))
        self.assertEqual([sys.executable, str(ROOT / "slotfather" / "install.py"), "--host", "vm110"], calls[1])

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


class SystemdUnitsTests(unittest.TestCase):
    def test_renders_and_writes_units_and_handles_enable_on_macos_and_linux(self) -> None:
        service, timer = INSTALL.render_systemd_units(
            ROOT,
            python="/usr/bin/python3",
            interval="15min",
            installed_only=True,
        )
        self.assertIn("Type=oneshot", service)
        self.assertIn(f"ExecStart=/usr/bin/python3 {ROOT.resolve() / 'install.py'} all --sync --installed-only", service)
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


if __name__ == "__main__":
    unittest.main()
