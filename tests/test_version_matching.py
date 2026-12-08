"""Regression tests for APK version matching with build numbers (e.g. Smart Launcher)."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

with patch.dict(sys.modules, {"bs4": MagicMock()}):
    import apkpure_fetcher  # noqa: E402


class TestVersionMatching(unittest.TestCase):
    def test_build_number_versions_do_not_collide(self) -> None:
        self.assertEqual(apkpure_fetcher.normalise_version("6.5 build 029"), "6.5.029")
        self.assertEqual(apkpure_fetcher.normalise_version("6.5 build 030"), "6.5.030")

        op, clean, tup = apkpure_fetcher.parse_version_constraint("6.5 build 029")
        self.assertEqual(op, "==")
        self.assertEqual(clean, "6.5.029")
        self.assertEqual(tup, (6, 5, 29))

        self.assertTrue(apkpure_fetcher.is_version_compatible("6.5 build 029", op, tup, "6.5 build 029"))
        self.assertTrue(apkpure_fetcher.is_version_compatible("6.5.029", op, tup, "6.5 build 029"))
        self.assertFalse(apkpure_fetcher.is_version_compatible("6.5 build 030", op, tup, "6.5 build 029"))
        self.assertFalse(apkpure_fetcher.is_version_compatible("6.5.030", op, tup, "6.5 build 029"))


if __name__ == "__main__":
    unittest.main()
