"""macOS admission uses live memory pressure, not free space in allocated swap."""
from __future__ import annotations

import importlib
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
platform = importlib.import_module("slotfather.platform")


class MacosMemoryGuardTests(unittest.TestCase):
    def short(self, level: str | None, free: float = 460.81) -> str | None:
        environment = {k: v for k, v in os.environ.items() if not k.startswith("SLOTFATHER_")}

        def sysctl(name: str) -> str | None:
            return {
                "vm.swapusage": f"total = 3072.00M  used = 2611.19M  free = {free}M  (encrypted)",
                "kern.memorystatus_vm_pressure_level": level,
            }.get(name)

        with mock.patch.dict(os.environ, environment, clear=True), \
                mock.patch.object(sys, "platform", "darwin"), \
                mock.patch.object(platform, "sysctl", side_effect=sysctl):
            return platform.memory_short()

    def test_normal_pressure_does_not_treat_current_swap_allocation_as_a_limit(self):
        self.assertIsNone(self.short("1"))
        self.assertIsNone(self.short("1", free=0))

    def level(self, level: str | None, free: float = 460.81) -> tuple[str, str | None]:
        environment = {k: v for k, v in os.environ.items() if not k.startswith("SLOTFATHER_")}

        def sysctl(name: str) -> str | None:
            return {
                "vm.swapusage": f"total = 3072.00M  used = 2611.19M  free = {free}M  (encrypted)",
                "kern.memorystatus_vm_pressure_level": level,
            }.get(name)

        with mock.patch.dict(os.environ, environment, clear=True), \
                mock.patch.object(sys, "platform", "darwin"), \
                mock.patch.object(platform, "sysctl", side_effect=sysctl):
            return platform.memory_level()

    def test_warning_and_critical_still_block_even_with_free_swap(self):
        for level, kind, word in (("2", "warning", "warning"), ("4", "short", "critical")):
            for free in (0, 460.81, 8000):
                with self.subTest(level=level, free=free):
                    reason = f"memory pressure level {level} ({word})"
                    self.assertEqual(reason, self.short(level, free))
                    self.assertEqual((kind, reason), self.level(level, free),
                                     "allocated swap neither stops nor eases a known pressure level")
        self.assertEqual(("normal", None), self.level("1", free=0))

    def test_unknown_pressure_keeps_the_conservative_swap_fallback(self):
        for level in (None, "unavailable", "0"):
            with self.subTest(level=level):
                self.assertEqual("free swap 461 MB is under 512 MB", self.short(level))
                self.assertIsNone(self.short(level, free=8000))

    def test_explicit_diagnostic_seam_keeps_its_swap_floor(self):
        with tempfile.TemporaryDirectory() as directory:
            memory = Path(directory) / "memory"
            memory.write_text("460.81 1\n")
            with mock.patch.dict(os.environ, {"SLOTFATHER_MEMORY_FILE": str(memory), "SLOTFATHER_DIR": directory}), \
                    mock.patch.object(sys, "platform", "darwin"):
                self.assertEqual("free swap 461 MB is under 512 MB", platform.memory_short())
                memory.write_text("460.81 2\n")
                self.assertEqual(("short", "free swap 461 MB is under 512 MB"), platform.memory_level(),
                                 "a swap floor under warning stops")
                for text, found in (("8000 2", ("warning", "memory pressure level 2 (warning)")),
                                    ("8000 4", ("short", "memory pressure level 4 (critical)")),
                                    ("8000 1", ("normal", None)), ("garbage", ("normal", None))):
                    memory.write_text(text + "\n")
                    self.assertEqual(found, platform.memory_level(), text)

    def test_free_pct_and_swap_used_trigger_even_at_pressure_level_1(self) -> None:
        ram_bytes = str(32 * 1024 * 1024 * 1024)  # 32 GiB
        with tempfile.TemporaryDirectory() as directory:
            env = {k: v for k, v in os.environ.items() if not k.startswith("SLOTFATHER_")}
            env["SLOTFATHER_DIR"] = directory

            def check(level: str, free_pct: str, used_mb: float) -> tuple[str, str | None]:
                values = {
                    "kern.memorystatus_vm_pressure_level": level,
                    "kern.memorystatus_level": free_pct,
                    "hw.memsize": ram_bytes,
                    "vm.swapusage": f"total = 32768.00M  used = {used_mb:.2f}M  free = 1024.00M  (encrypted)",
                }
                with (
                    mock.patch.dict(os.environ, env, clear=True),
                    mock.patch.object(sys, "platform", "darwin"),
                    mock.patch.object(platform, "sysctl", side_effect=values.get),
                ):
                    return platform.memory_level(directory=Path(directory))

            # Healthy: level=1, free_pct=40%, swap=10 GiB (31.25% of 32 GiB)
            self.assertEqual(("normal", None), check("1", "40", 10240.0))
            # free_pct < 25% -> warning even at level=1
            kind, reason = check("1", "22", 4096.0)
            self.assertEqual("warning", kind)
            self.assertIn("free memory 22%", reason or "")
            # free_pct < 15% -> short even at level=1
            kind, reason = check("1", "14", 4096.0)
            self.assertEqual("short", kind)
            self.assertIn("free memory 14%", reason or "")
            # swap_used >= 50% RAM (16 GiB) -> warning even at level=1
            kind, reason = check("1", "45", 16384.0)
            self.assertEqual("warning", kind)
            self.assertIn("swap used 16.0 GB", reason or "")
            # swap_used >= 65% RAM (20.8 GiB) -> short even at level=1
            kind, reason = check("1", "45", 24371.2)
            self.assertEqual("short", kind)
            self.assertIn("swap used 23.8 GB", reason or "")
            # level >= 2 AND swap_used >= 50% RAM -> short
            kind, reason = check("2", "45", 16384.0)
            self.assertEqual("short", kind)
            self.assertIn("memory pressure level 2 with swap used", reason or "")

    def test_hysteresis_deadband_and_stale_expiry(self) -> None:
        state_mod = importlib.import_module("slotfather.state")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            memory = root / "memory"
            t0 = 1_800_000_000.0
            env = {k: v for k, v in os.environ.items() if not k.startswith("SLOTFATHER_")}
            env.update(SLOTFATHER_DIR=str(root), SLOTFATHER_MEMORY_FILE=str(memory))
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(sys, "platform", "darwin"):
                # 5-token seam: free_swap level free_pct swap_used_mb total_ram_mb
                # Enter short via swap >= 65% (22 GiB of 32 GiB = 68.75%)
                memory.write_text("4000 1 40 22528 32768\n")
                kind, why = platform.memory_level(directory=root, now=t0)
                self.assertEqual("short", kind)
                state_mod.write_memory_hold(root, kind, why, now=t0)

                # Swap drops to 58% (19005 MB): still >= 55% stepdown deadband -> holds short
                memory.write_text("4000 1 40 19005 32768\n")
                kind, why = platform.memory_level(directory=root, now=t0 + 10)
                self.assertEqual("short", kind)
                self.assertIn("holding (short)", why or "")

                # Swap drops to 52% (17039 MB): < 55% stepdown, >= 50% warning -> steps down to warning
                memory.write_text("4000 1 40 17039 32768\n")
                kind, why = platform.memory_level(directory=root, now=t0 + 20)
                self.assertEqual("warning", kind)
                state_mod.write_memory_hold(root, kind, why, now=t0 + 20)

                # Swap drops to 45% (14746 MB): < 50% raw, >= 40% clear deadband -> holds warning
                memory.write_text("4000 1 40 14746 32768\n")
                kind, why = platform.memory_level(directory=root, now=t0 + 30)
                self.assertEqual("warning", kind)
                self.assertIn("holding until swap used < 40%", why or "")

                # Free % in deadband (27% < 30%) also holds warning even when swap is low
                memory.write_text("4000 1 27 4096 32768\n")
                kind, why = platform.memory_level(directory=root, now=t0 + 40)
                self.assertEqual("warning", kind)
                self.assertIn("holding until free memory >= 30%", why or "")

                # Stale latch (> 300s) expires automatically
                kind, why = platform.memory_level(directory=root, now=t0 + 400)
                self.assertEqual(("normal", None), (kind, why))

                # Fresh latch clears cleanly once both free_pct >= 30% and swap < 40%
                memory.write_text("4000 1 31 12288 32768\n")
                kind, why = platform.memory_level(directory=root, now=t0 + 50)
                self.assertEqual(("normal", None), (kind, why))
                state_mod.write_memory_hold(root, kind, why, now=t0 + 50)
                self.assertFalse((root / "memory_hold.json").exists())

    def test_compound_level_and_swap_hysteresis_deadband(self) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith("SLOTFATHER_")}
        with mock.patch.dict(os.environ, env, clear=True):
            # Latched short at level=2 with swap just under 50% (16380 / 32768 ~= 49.99%) stays short
            kind, why = platform.classify_macos_memory(
                level=2.0,
                free_pct=35,
                swap_used=16380.0,
                total_ram_mb=32768.0,
                latched_level="short",
            )
            self.assertEqual("short", kind)
            self.assertIn("holding (short) at level 2 until swap used < 40%", why or "")

            # At level=2 and swap at 40% boundary, still holds short
            kind, why = platform.classify_macos_memory(
                level=2.0,
                free_pct=35,
                swap_used=13108.0,
                total_ram_mb=32768.0,
                latched_level="short",
            )
            self.assertEqual("short", kind)

            # Dropping swap below 40% while still at level=2 steps down to warning
            kind, why = platform.classify_macos_memory(
                level=2.0,
                free_pct=35,
                swap_used=12779.0,
                total_ram_mb=32768.0,
                latched_level="short",
            )
            self.assertEqual(("warning", "memory pressure level 2 (warning)"), (kind, why))

            # Dropping level back to 1 while swap is in [40%, 55%) steps down to warning (clear deadband)
            kind, why = platform.classify_macos_memory(
                level=1.0,
                free_pct=35,
                swap_used=16380.0,
                total_ram_mb=32768.0,
                latched_level="short",
            )
            self.assertEqual("warning", kind)
            self.assertIn("holding until swap used < 40%", why or "")

            # Once level=1 and swap < 40%, clears to normal
            kind, why = platform.classify_macos_memory(
                level=1.0,
                free_pct=35,
                swap_used=12779.0,
                total_ram_mb=32768.0,
                latched_level="short",
            )
            self.assertEqual(("normal", None), (kind, why))

    def test_sysctl_uses_ctypes_with_zero_subprocesses_and_falls_back_on_oserror(self) -> None:
        if sys.platform == "darwin":
            with mock.patch("subprocess.run", side_effect=AssertionError("subprocess should not run")):
                self.assertIsNotNone(platform.pressure_level())
                self.assertIsNotNone(platform.macos_free_memory_pct())
                self.assertIsNotNone(platform.total_memory_mb())
                detail = platform.swap_usage_detail()
                self.assertIsNotNone(detail)
                assert detail is not None
                self.assertEqual(3, len(detail))

        # Fallback to subprocess sysctl when ctypes.CDLL raises OSError
        completed = mock.Mock(returncode=0, stdout="42\n")
        with (
            mock.patch.object(sys, "platform", "darwin"),
            mock.patch("ctypes.CDLL", side_effect=OSError("no dylib")),
            mock.patch("subprocess.run", return_value=completed) as run_mock,
        ):
            self.assertEqual("42", platform.sysctl("kern.memorystatus_level"))
            self.assertEqual(1, run_mock.call_count)


if __name__ == "__main__":
    unittest.main()
