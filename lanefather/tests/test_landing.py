"""Tests for `lanefather.landing`: the landing lock (B2)."""
from __future__ import annotations

from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest

PACKAGE = Path(__file__).resolve().parent.parent
if str(PACKAGE) not in sys.path:
    sys.path.insert(0, str(PACKAGE))

from lanefather import config, landing, state  # noqa: E402
from lanefather.errors import LandingLockHeld  # noqa: E402


class LandingLockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lanefather-landing-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.common = self.tmp / "git-common"
        self.common.mkdir()
        self.store = state.Store(config.Config(), directory=self.tmp / "state")

    def test_landing_acquires_releases_and_refuses_while_held(self) -> None:
        lock_file = self.common / "landing.lock"
        with landing.landing(str(self.common), "first", 0.0, store=self.store) as env:
            self.assertIn("LANDING_TOKEN", env)
            fields = landing.read_landing(lock_file)
            assert fields is not None
            self.assertEqual(fields["token"], env["LANDING_TOKEN"])
            with (
                self.assertRaises(LandingLockHeld),
                landing.landing(str(self.common), "second", 0.0, store=self.store),
            ):
                pass
        self.assertFalse(lock_file.exists())

    def test_landing_takes_over_expired_or_malformed_lock(self) -> None:
        lock_file = self.common / "landing.lock"
        old = int(time.time()) - landing.LANDING_TTL - 10
        lock_file.write_text(f"token old\nholder gone\nacquired {old}\npid 999999\nhost other\n", encoding="utf-8")
        with landing.landing(str(self.common), "new-holder", 0.0, store=self.store) as env:
            fields = landing.read_landing(lock_file)
            assert fields is not None
            self.assertEqual(fields["holder"], "new-holder")
            self.assertEqual(fields["token"], env["LANDING_TOKEN"])
        self.assertFalse(lock_file.exists())


if __name__ == "__main__":
    unittest.main()
