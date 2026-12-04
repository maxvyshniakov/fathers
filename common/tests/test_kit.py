"""Unit tests for the shared runtime kit in `common/fathers_common` (fathers#117)."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import eventcheck
from fathers_common import atomic, changelog, cli, errors, events, installer


class FormatTopHelpTests(unittest.TestCase):
    def test_formats_grouped_commands_and_options_with_aligned_columns(self) -> None:
        text = cli.format_top_help(
            ("tool <command>", "tool --version"),
            "One-line summary.",
            (("core", (("run", "run a command"), ("capabilities", "show capabilities"))),),
            (("-h, --help", "show this help and exit"),),
            "Run 'tool <command> --help' for details.",
        )
        lines = text.splitlines()
        self.assertEqual("usage: tool <command>", lines[0])
        self.assertEqual("       tool --version", lines[1])
        self.assertIn("  run           run a command", lines)
        self.assertIn("  capabilities  show capabilities", lines)
        self.assertIn("  -h, --help    show this help and exit", lines)
        self.assertEqual("Run 'tool <command> --help' for details.", lines[-1])


class ErrorsTests(unittest.TestCase):
    def test_exit_codes_and_refusals_follow_cli_convention(self) -> None:
        self.assertEqual((0, 1, 2, 3, 4, 5, 6, 75), (
            errors.OK, errors.FAILED, errors.USAGE, errors.REFUSED,
            errors.FOREIGN, errors.READ_ONLY, errors.NOT_FOUND, errors.TEMPORARY,
        ))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = errors.refuse("spawnfather", errors.Refused("entry j1 is not running", errors.REFUSED))
        self.assertEqual(3, code)
        self.assertEqual(["spawnfather: entry j1 is not running"], err.getvalue().splitlines())

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = errors.refuse("godfather", errors.Usage("unknown option --bad", "events"), command="ignored")
        self.assertEqual(2, code)
        self.assertEqual(["godfather: unknown option --bad", "Try 'godfather events --help'."],
                         err.getvalue().splitlines())

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = errors.refuse("slotfather", errors.Usage("no command"), command="run")
        self.assertEqual(2, code)
        self.assertEqual(["slotfather: no command", "Try 'slotfather run --help'."], err.getvalue().splitlines())


class AtomicTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="common-atomic-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_atomic_write_syncs_file_then_directory_and_uses_unique_temp_names(self) -> None:
        target = self.tmp / "nested" / "record.json"
        synced: list[str] = []
        temps: list[str] = []
        real_fsync, real_replace = os.fsync, os.replace

        def spy_fsync(fd: int) -> None:
            synced.append("dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
            real_fsync(fd)

        def spy_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            temps.append(os.fspath(src))
            real_replace(src, dst)

        with mock.patch("os.fsync", side_effect=spy_fsync), mock.patch("os.replace", side_effect=spy_replace):
            atomic.atomic_write(target, '{"v": 1}\n')
            atomic.atomic_write(target, b'{"v": 2}\n', mode=0o600)
        self.assertEqual('{"v": 2}\n', target.read_text(encoding="utf-8"))
        self.assertEqual(0o600, stat.S_IMODE(target.stat().st_mode))
        self.assertEqual(["file", "dir", "file", "dir"], synced)
        self.assertEqual(2, len(set(temps)))
        self.assertTrue(all(name.endswith(".tmp") and not name.endswith(".json") for name in temps))
        self.assertEqual(["record.json"], [p.name for p in target.parent.iterdir()])

    def test_failed_or_short_write_leaves_target_and_cleans_temp_file(self) -> None:
        target = self.tmp / "state.json"
        atomic.atomic_write(target, "original\n")
        real_write = os.write

        def half_write(fd: int, data: bytes) -> int:
            return real_write(fd, data[: len(data) // 2])

        with mock.patch("os.write", side_effect=half_write), self.assertRaises(OSError):
            atomic.atomic_write(target, "replacement payload\n")
        self.assertEqual("original\n", target.read_text(encoding="utf-8"))
        self.assertEqual(["state.json"], [p.name for p in self.tmp.iterdir()])

        real_fsync = os.fsync

        def dir_fsync_error(code: int):
            def _fsync(fd: int) -> None:
                if stat.S_ISDIR(os.fstat(fd).st_mode):
                    raise OSError(code, os.strerror(code))
                real_fsync(fd)
            return _fsync

        with mock.patch("os.fsync", side_effect=dir_fsync_error(errno.EINVAL)):
            atomic.atomic_write(target, "unsyncable-dir-ok\n")
        self.assertEqual("unsyncable-dir-ok\n", target.read_text(encoding="utf-8"))
        with mock.patch("os.fsync", side_effect=dir_fsync_error(errno.EIO)), self.assertRaises(OSError):
            atomic.atomic_write(target, "dir-eio\n")

    def test_atomic_symlink_swaps_target(self) -> None:
        r1 = self.tmp / "releases" / "r1"
        r2 = self.tmp / "releases" / "r2"
        r1.mkdir(parents=True)
        r2.mkdir(parents=True)
        current = self.tmp / "current"
        atomic.atomic_symlink(current, r1, relative_to=self.tmp)
        self.assertEqual(Path("releases/r1"), Path(os.readlink(current)))
        atomic.atomic_symlink(current, r2, relative_to=self.tmp)
        self.assertEqual(r2.resolve(), current.resolve())


class EventsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="common-events-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.log = self.tmp / "events.jsonl"

    def test_sanitizes_control_separators_caps_and_passes_strict_validator(self) -> None:
        ev = events.build_event(
            "slotfather",
            "lease.granted",
            {"type": "request", "id": "r1", "label": "a\x1b[31mb\u2028c\u2029d", "none": None},
            {"type": "process", "pid": 42},
            {
                "cmd": events.command(["python3", "x" * 600]),
                "long": "z" * 1500,
                "nan": float("nan"),
                "inf": float("inf"),
                "deep": {"a": {"b": {"c": {"d": 1}}}},
            },
        )
        self.assertTrue(events.append_event(self.log, ev))
        self.assertEqual([], eventcheck.validate_file(str(self.log), strict=True))
        self.assertEqual(0o600, stat.S_IMODE(self.log.stat().st_mode))
        raw_lines = self.log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(1, len(raw_lines))
        decoded = json.loads(raw_lines[0])
        self.assertEqual("a [31mb c d", decoded["subject"]["label"])
        self.assertNotIn("none", decoded["subject"])
        self.assertEqual(events.MAX_COMMAND, len(decoded["details"]["cmd"]))
        self.assertEqual(events.MAX_STRING, len(decoded["details"]["long"]))
        self.assertIsNone(decoded["details"]["nan"])
        self.assertIsNone(decoded["details"]["inf"])
        self.assertIsInstance(decoded["details"]["deep"]["a"]["b"], str)

    def test_oversized_payload_truncates_details_and_bounded_lock_drops_when_held(self) -> None:
        huge = events.build_event(
            "lanefather",
            "lane.checked",
            {"type": "lane", "id": "l1"},
            {"type": "process", "pid": 1},
            {"message": "kept message", "items": ["x" * 1000 for _ in range(100)]},
        )
        self.assertTrue(events.append_event(self.log, huge))
        self.assertEqual([], eventcheck.validate_file(str(self.log), strict=True))
        decoded = json.loads(self.log.read_text(encoding="utf-8"))
        self.assertEqual({"truncated": True, "message": "kept message"}, decoded["details"])

        with open(self.tmp / "events.lock", "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertFalse(events.append_event(self.log, huge, lock_wait=0.05))

    def test_rotates_and_repairs_torn_trailing_line(self) -> None:
        self.log.write_bytes(b'{"torn":1}')  # no trailing newline
        ev = events.build_event("spawnfather", "sweep.finished", {"type": "sweep", "id": "s1"}, {"type": "tool"})
        self.assertTrue(events.append_event(self.log, ev))
        lines = self.log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(2, len(lines))
        self.assertEqual([], eventcheck.validate_line(lines[1], strict=True))

        for index in range(5):
            item = events.build_event("spawnfather", "sweep.finished", {"type": "sweep", "id": f"s-{index}"},
                                      {"type": "tool"}, {"i": index})
            self.assertTrue(events.append_event(self.log, item, rotate_at=350))
        self.assertTrue((self.tmp / "events.jsonl.1").is_file())


class ChangelogTests(unittest.TestCase):
    def test_report_parses_unreleased_builds_and_validates_since(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            md = Path(raw) / "CHANGELOG.md"
            md.write_text(
                "# Tool Changelog\n\n## Unreleased\n\n### Added\n\n- Next\n  line.\n\n"
                "## 0.1.0+b2 - 2026-11-12\n\n### Fixed\n\n- Build fix.\n\n"
                "## 0.1.0 - 2026-11-10\n\n### Added\n\n- Initial.\n",
                encoding="utf-8",
            )
            full = changelog.report("slotfather", "0.1.0", md, commit="deadbeef1234")
            self.assertEqual(3, len(full["entries"]))
            self.assertEqual("Next line.", full["entries"][0]["text"])
            self.assertEqual("deadbeef1234", full["entries"][0]["source"])
            self.assertNotIn("unreleased", full["entries"][1])
            filtered = changelog.report("slotfather", "0.1.0", md, since="0.1.0")
            self.assertEqual([None, "0.1.0+b2"], [e["version"] for e in filtered["entries"]])
            missing = changelog.report("slotfather", "0.1.0", Path(raw) / "missing.md")
            self.assertEqual({"source": None, "entries": []},
                             {"source": missing["source"], "entries": missing["entries"]})
            with self.assertRaisesRegex(ValueError, "--since"):
                changelog.report("slotfather", "0.1.0", md, since="bad")


class InstallerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="common-installer-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_stage_release_verifies_immutability_and_swap_commands_rolls_back(self) -> None:
        releases = self.tmp / "releases"
        pkg = self.tmp / "pkg"
        pkg.mkdir()
        (pkg / "mod.py").write_text("X = 1\n", encoding="utf-8")

        def populate(pending: Path) -> None:
            installer.copy_python_tree(pkg, pending / "pkg")

        rel = installer.stage_release(releases, "0.1.0-abc", populate, world_readable=True)
        self.assertEqual(0o644, stat.S_IMODE((rel / "pkg" / "mod.py").stat().st_mode))
        self.assertEqual(rel, installer.stage_release(releases, "0.1.0-abc", populate, world_readable=True))
        (rel / "pkg" / "mod.py").write_text("tampered\n", encoding="utf-8")
        with self.assertRaisesRegex(installer.InstallError, "immutable installed release differs"):
            installer.stage_release(releases, "0.1.0-abc", populate)

        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "cmd-a").write_text("old-a\n", encoding="utf-8")
        (bin_dir / "cmd-b").write_text("old-b\n", encoding="utf-8")

        def fail_b(_target: Path) -> None:
            raise OSError("disk full")

        with self.assertRaisesRegex(installer.InstallError, "restored previous commands"):
            installer.swap_commands(
                bin_dir,
                [
                    ("cmd-a", lambda target: installer.write_launcher(target, "new-a\n")),
                    ("cmd-b", fail_b),
                ],
            )
        self.assertEqual("old-a\n", (bin_dir / "cmd-a").read_text(encoding="utf-8"))
        self.assertEqual("old-b\n", (bin_dir / "cmd-b").read_text(encoding="utf-8"))

    def test_swap_commands_rolls_back_symlinks_and_refuses_directories(self) -> None:
        bin_dir = self.tmp / "swap-bin"
        bin_dir.mkdir()
        share = self.tmp / "swap-share"
        r1 = share / "releases" / "r1"
        r2 = share / "releases" / "r2"
        r1.mkdir(parents=True)
        r2.mkdir(parents=True)
        current = share / "current"
        installer.switch_symlink(current, r1, relative_to=share)
        (bin_dir / "cmd-a").write_text("v1-a\n", encoding="utf-8")
        (bin_dir / "cmd-b").write_text("v1-b\n", encoding="utf-8")

        def fail_second(_target: Path) -> None:
            raise OSError("write failed")

        with self.assertRaisesRegex(installer.InstallError, "restored previous commands"):
            installer.swap_commands(
                bin_dir,
                [
                    ("cmd-a", lambda target: installer.write_launcher(target, "v2-a\n")),
                    ("cmd-b", fail_second),
                ],
                symlinks=[(current, r2, share)],
            )
        self.assertEqual(r1.resolve(), current.resolve())
        self.assertEqual("v1-a\n", (bin_dir / "cmd-a").read_text(encoding="utf-8"))
        self.assertEqual("v1-b\n", (bin_dir / "cmd-b").read_text(encoding="utf-8"))

        # BaseException (e.g. KeyboardInterrupt) also rolls back before reraising.
        def interrupt_second(_target: Path) -> None:
            raise KeyboardInterrupt("aborted")

        with self.assertRaises(KeyboardInterrupt):
            installer.swap_commands(
                bin_dir,
                [
                    ("cmd-a", lambda target: installer.write_launcher(target, "v2-a\n")),
                    ("cmd-b", interrupt_second),
                ],
                symlinks=[(current, r2, share)],
            )
        self.assertEqual(r1.resolve(), current.resolve())
        self.assertEqual("v1-a\n", (bin_dir / "cmd-a").read_text(encoding="utf-8"))

        # Refuses real directory at symlink or command target before mutating anything.
        dir_target = bin_dir / "dir-cmd"
        dir_target.mkdir()
        with self.assertRaisesRegex(installer.InstallError, "refusing to replace directory"):
            installer.swap_commands(
                bin_dir,
                [("cmd-a", lambda target: installer.write_launcher(target, "v2-a\n")),
                 ("dir-cmd", lambda target: installer.write_launcher(target, "x\n"))],
                symlinks=[(current, r2, share)],
            )
        self.assertEqual(r1.resolve(), current.resolve())
        self.assertEqual("v1-a\n", (bin_dir / "cmd-a").read_text(encoding="utf-8"))

        dir_link = share / "dir-link"
        dir_link.mkdir()
        with self.assertRaisesRegex(installer.InstallError, "refusing to replace directory"):
            installer.swap_commands(
                bin_dir,
                [("cmd-a", lambda target: installer.write_launcher(target, "v2-a\n"))],
                symlinks=[(dir_link, r2, share)],
            )
        self.assertEqual("v1-a\n", (bin_dir / "cmd-a").read_text(encoding="utf-8"))

        # Directory refusal does not create a previously absent bin_dir.
        absent_bin = self.tmp / "never-created-bin"
        with self.assertRaisesRegex(installer.InstallError, "refusing to replace directory"):
            installer.swap_commands(
                absent_bin,
                [("cmd-a", lambda target: installer.write_launcher(target, "v2-a\n"))],
                symlinks=[(dir_link, r2, share)],
            )
        self.assertFalse(absent_bin.exists())

        # First-install rollback unlinks previously absent current symlink and command wrapper.
        fresh_bin = self.tmp / "fresh-bin"
        fresh_current = share / "fresh-current"
        with self.assertRaisesRegex(installer.InstallError, "restored previous commands"):
            installer.swap_commands(
                fresh_bin,
                [
                    ("cmd-a", lambda target: installer.write_launcher(target, "v1-a\n")),
                    ("cmd-b", fail_second),
                ],
                symlinks=[(fresh_current, r2, share)],
            )
        self.assertFalse(os.path.lexists(fresh_current))
        self.assertFalse(os.path.lexists(fresh_bin / "cmd-a"))
        self.assertFalse(os.path.lexists(fresh_bin / "cmd-b"))

        # Rollback restores across regular-file vs symlink state transitions.
        mixed_bin = self.tmp / "mixed-bin"
        mixed_bin.mkdir()
        link_was_file = share / "current-was-file"
        link_was_file.write_bytes(b"legacy-file\n")
        link_was_file.chmod(0o640)
        wrapper_target = self.tmp / "orig-target"
        wrapper_target.write_text("orig\n", encoding="utf-8")
        cmd_was_symlink = mixed_bin / "cmd-a"
        cmd_was_symlink.symlink_to(wrapper_target)
        with self.assertRaisesRegex(installer.InstallError, "restored previous commands"):
            installer.swap_commands(
                mixed_bin,
                [
                    ("cmd-a", lambda target: installer.write_launcher(target, "new-file\n")),
                    ("cmd-b", fail_second),
                ],
                symlinks=[(link_was_file, r2, share)],
            )
        self.assertFalse(link_was_file.is_symlink())
        self.assertEqual(b"legacy-file\n", link_was_file.read_bytes())
        self.assertEqual(0o640, link_was_file.stat().st_mode & 0o777)
        self.assertTrue(cmd_was_symlink.is_symlink())
        self.assertEqual(str(wrapper_target), os.readlink(cmd_was_symlink))

    def test_resolve_common_tree_and_hardened_copy_python_tree(self) -> None:
        real_common = self.tmp / "repo" / "common" / "fathers_common"
        real_common.mkdir(parents=True)
        (real_common / "__init__.py").write_text("", encoding="utf-8")
        (real_common / "mod.py").write_text("VAL = 1\n", encoding="utf-8")

        # Sibling ../common/fathers_common
        pkg_sibling = self.tmp / "repo" / "tool_a"
        pkg_sibling.mkdir(parents=True)
        self.assertEqual(real_common.resolve(), installer.resolve_common_tree(pkg_sibling))

        # src/fathers_common symlink
        pkg_src = self.tmp / "repo" / "tool_b"
        (pkg_src / "src").mkdir(parents=True)
        (pkg_src / "src" / "fathers_common").symlink_to(real_common)
        self.assertEqual(real_common.resolve(), installer.resolve_common_tree(pkg_src))

        # Dereferenced copy has zero symlinks
        linked_file = self.tmp / "external.py"
        linked_file.write_text("EXT = 2\n", encoding="utf-8")
        (real_common / "linked.py").symlink_to(linked_file)
        dest = self.tmp / "staged_common"
        installer.copy_python_tree(pkg_src / "src" / "fathers_common", dest)
        self.assertFalse(any(p.is_symlink() for p in dest.rglob("*")))
        self.assertEqual("EXT = 2\n", (dest / "linked.py").read_text(encoding="utf-8"))

        # Dangling symlink converts to InstallError
        dangling_pkg = self.tmp / "dangling"
        (dangling_pkg / "src").mkdir(parents=True)
        (dangling_pkg / "src" / "fathers_common").symlink_to(self.tmp / "does-not-exist")
        with self.assertRaisesRegex(installer.InstallError, "broken fathers_common"):
            installer.resolve_common_tree(dangling_pkg)

        dangling_src = self.tmp / "dangling_src"
        dangling_src.mkdir()
        (dangling_src / "broken.py").symlink_to(self.tmp / "missing-target.py")
        with self.assertRaisesRegex(installer.InstallError, "failed to copy Python source tree"):
            installer.copy_python_tree(dangling_src, self.tmp / "out_dangling")

        # Missing altogether
        isolated = self.tmp / "isolated" / "pkg"
        isolated.mkdir(parents=True)
        with self.assertRaisesRegex(installer.InstallError, "cannot locate fathers_common"):
            installer.resolve_common_tree(isolated)

    def test_clean_stale_pending_stage_smoke_check_version_and_prune(self) -> None:
        releases = self.tmp / "rels"
        releases.mkdir()
        stale = releases / ".pending-99999999-abc"
        stale.mkdir()
        (stale / "junk").write_text("x", encoding="utf-8")
        live = releases / f".pending-{os.getpid()}-keep"
        live.mkdir()
        cleaned = installer.clean_stale_pending(releases)
        self.assertEqual([stale], cleaned)
        self.assertFalse(stale.exists())
        self.assertTrue(live.is_dir())
        live.rmdir()

        # stage_release cleans up new release when smoke_check fails, but keeps pre-existing release.
        def populate_ok(pending: Path) -> None:
            pkg = pending / "demo"
            pkg.mkdir()
            (pkg / "__init__.py").write_text('__version__ = "1.2.3"  # comment\n', encoding="utf-8")
            (pkg / "cli.py").write_text(
                "import json, os, sys\n"
                "def main():\n"
                "    if '--version' in sys.argv:\n"
                "        print('demo 1.2.3')\n"
                "        return 0\n"
                "    print(json.dumps({'ok': True, 'stripped': 'DEMO_BAD' not in os.environ, "
                "'extra': os.environ.get('DEMO_EXTRA')}))\n"
                "    return 0\n",
                encoding="utf-8",
            )

        with self.assertRaisesRegex(installer.InstallError, "forced smoke failure"):
            installer.stage_release(
                releases,
                "1.2.3-bad",
                populate_ok,
                smoke_check=lambda _rel: (_ for _ in ()).throw(installer.InstallError("forced smoke failure")),
            )
        self.assertFalse((releases / "1.2.3-bad").exists())
        self.assertEqual([], list(releases.glob(".pending-*")))

        with mock.patch.dict(os.environ, {"DEMO_BAD": "leak"}, clear=False):
            staged = installer.stage_release(
                releases,
                "1.2.3-good",
                populate_ok,
                smoke_check=lambda rel: installer.smoke_check_release(
                    rel,
                    sys.executable,
                    ((["--version"], False), (["capabilities", "--json"], True)),
                    entry_module="demo.cli",
                    env_overrides=lambda scratch: {"DEMO_EXTRA": str(scratch)},
                    strip_prefixes=("DEMO_",),
                ),
            )
        self.assertTrue(staged.is_dir())

        # Ambient PYTHONPATH is stripped when entry_module is set so missing vendored deps cannot pass.
        leak_dir = self.tmp / "ambient-pypath"
        leak_dir.mkdir()
        (leak_dir / "external_leak_mod.py").write_text("VALUE = 1\n", encoding="utf-8")
        broken_rel = releases / "broken-pypath"
        (broken_rel / "demo").mkdir(parents=True)
        (broken_rel / "demo" / "__init__.py").write_text("", encoding="utf-8")
        (broken_rel / "demo" / "cli.py").write_text(
            "import external_leak_mod\ndef main():\n    print(external_leak_mod.VALUE)\n    return 0\n",
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"PYTHONPATH": str(leak_dir)}, clear=False):
            with self.assertRaisesRegex(installer.InstallError, "smoke check failed"):
                installer.smoke_check_release(
                    broken_rel,
                    sys.executable,
                    ((["--version"], False),),
                    entry_module="demo.cli",
                )
        shutil.rmtree(broken_rel)

        # Pre-existing release stays intact if a subsequent smoke_check fails.
        with self.assertRaisesRegex(installer.InstallError, "smoke boom"):
            installer.stage_release(
                releases,
                "1.2.3-good",
                populate_ok,
                smoke_check=lambda _rel: (_ for _ in ()).throw(installer.InstallError("smoke boom")),
            )
        self.assertTrue(staged.is_dir())

        # prune_old_releases keeps newest `keep` plus `protected`.
        r_old = releases / "r-old"
        r_mid = releases / "r-mid"
        r_new = releases / "r-new"
        for idx, path in enumerate((r_old, r_mid, r_new), start=1):
            path.mkdir()
            os.utime(path, (1000 + idx * 10, 1000 + idx * 10))
        os.utime(staged, (1005, 1005))
        removed = installer.prune_old_releases(releases, 1, protected={r_old})
        self.assertIn(r_mid, removed)
        self.assertIn(staged, removed)
        self.assertTrue(r_new.is_dir())
        self.assertTrue(r_old.is_dir())
        self.assertFalse(r_mid.exists())

        # Failed rmtree does not report still-existing directories as removed/cleaned.
        stuck_pending = releases / ".pending-99999998-stuck"
        stuck_pending.mkdir()
        stuck_old = releases / "r-stuck"
        stuck_old.mkdir()
        os.utime(stuck_old, (500, 500))
        def _noop_rmtree(*_args: object, **_kwargs: object) -> None:
            return None

        with mock.patch.object(installer.shutil, "rmtree", _noop_rmtree):
            self.assertEqual([], installer.clean_stale_pending(releases))
            self.assertEqual([], installer.prune_old_releases(releases, 1, protected={r_old}))
        self.assertTrue(stuck_pending.is_dir())
        self.assertTrue(stuck_old.is_dir())
        stuck_pending.rmdir()
        stuck_old.rmdir()

    def test_install_lock_times_out_when_held(self) -> None:
        lock_file = self.tmp / "install.lock"
        with lock_file.open("a", encoding="utf-8") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(installer.InstallError, "in progress"), \
                    installer.install_lock(lock_file, wait=0.05):
                pass

    def _init_git_repo(self, path: Path, *, with_hook: bool = True) -> list[str]:
        path.mkdir(parents=True, exist_ok=True)
        git = [
            "git", "-C", str(path),
            "-c", "user.name=Fixture",
            "-c", "user.email=fixture@example.invalid",
        ]
        subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
        if with_hook:
            (path / ".githooks").mkdir()
            (path / ".githooks" / "pre-push").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        (path / "slotfather").mkdir()
        (path / "slotfather" / "install.py").write_text("# stub\n", encoding="utf-8")
        subprocess.run([*git, "add", "."], check=True)
        subprocess.run([*git, "commit", "-qm", "init"], check=True)
        return git

    def _get_hooks_path(self, repo: Path) -> tuple[int, str]:
        res = subprocess.run(
            ["git", "-C", str(repo), "config", "--local", "--get", "core.hooksPath"],
            capture_output=True,
            text=True,
        )
        return res.returncode, res.stdout.strip()

    def test_ensure_hooks_path_handles_unset_configured_custom_worktrees_and_non_git(self) -> None:
        repo = self.tmp / "repo"
        git = self._init_git_repo(repo, with_hook=True)
        pkg_dir = repo / "slotfather"

        # 1. Unset -> configures local core.hooksPath to .githooks silently.
        self.assertEqual((1, ""), self._get_hooks_path(repo))
        err = io.StringIO()
        installer.ensure_hooks_path(pkg_dir, tool="slotfather", err=err)
        self.assertEqual("", err.getvalue())
        self.assertEqual((0, ".githooks"), self._get_hooks_path(repo))

        # 2. Already .githooks -> silent no-op.
        err = io.StringIO()
        installer.ensure_hooks_path(pkg_dir, tool="slotfather", err=err)
        self.assertEqual("", err.getvalue())
        self.assertEqual((0, ".githooks"), self._get_hooks_path(repo))

        # 3. Custom value -> preserved, exact stderr warning.
        subprocess.run([*git, "config", "--local", "core.hooksPath", "/custom/hooks"], check=True)
        err = io.StringIO()
        installer.ensure_hooks_path(pkg_dir, tool="slotfather", err=err)
        self.assertEqual(
            "slotfather: warning: git core.hooksPath is '/custom/hooks', not '.githooks'\n",
            err.getvalue(),
        )
        self.assertEqual((0, "/custom/hooks"), self._get_hooks_path(repo))

        # 4. Linked worktree (.git is a file) -> resolves repo and sets/warns properly.
        wt = self.tmp / "wt"
        subprocess.run([*git, "worktree", "add", "-q", "-b", "wt-branch", str(wt)], check=True)
        subprocess.run([*git, "config", "--local", "--unset", "core.hooksPath"], check=True)
        err = io.StringIO()
        installer.ensure_hooks_path(wt / "slotfather", tool="lanefather", err=err)
        self.assertEqual("", err.getvalue())
        self.assertEqual((0, ".githooks"), self._get_hooks_path(wt))

        # 5. Repo without .githooks/pre-push -> silent no-op, leaves config unset.
        no_hook_repo = self.tmp / "no-hook"
        self._init_git_repo(no_hook_repo, with_hook=False)
        err = io.StringIO()
        installer.ensure_hooks_path(no_hook_repo / "slotfather", tool="slotfather", err=err)
        self.assertEqual("", err.getvalue())
        self.assertEqual((1, ""), self._get_hooks_path(no_hook_repo))

        # 6. Non-git directory -> silent no-op.
        plain = self.tmp / "plain"
        plain.mkdir()
        err = io.StringIO()
        installer.ensure_hooks_path(plain, tool="slotfather", err=err)
        self.assertEqual("", err.getvalue())

        # 7. Deduplicated across resolve_interpreter + committed_head in one process.
        subprocess.run([*git, "config", "--local", "core.hooksPath", "/other/hooks"], check=True)
        err = io.StringIO()
        with mock.patch("sys.stderr", err), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(installer.HOOKS_PATH_CHECKED_ENV, None)
            installer.resolve_interpreter(sys.executable, (3, 11), tool="slotfather", source_dir=pkg_dir)
            installer.committed_head(pkg_dir, ("install.py",), tool="slotfather")
        self.assertEqual(
            "slotfather: warning: git core.hooksPath is '/other/hooks', not '.githooks'\n",
            err.getvalue(),
        )

        # 8. Locked .git/config while core.hooksPath is unset -> emits warning without raising.
        subprocess.run([*git, "config", "--local", "--unset", "core.hooksPath"], check=True)
        lock = repo / ".git" / "config.lock"
        lock.write_text("", encoding="utf-8")
        try:
            err = io.StringIO()
            installer.ensure_hooks_path(pkg_dir, tool="slotfather", err=err)
        finally:
            lock.unlink(missing_ok=True)
        self.assertEqual((1, ""), self._get_hooks_path(repo))
        self.assertIn("slotfather: warning: could not set git core.hooksPath to '.githooks'", err.getvalue())


if __name__ == "__main__":
    unittest.main()
