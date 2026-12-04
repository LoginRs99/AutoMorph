"""Tests for version metadata resolution in the package manager."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from manager import _resolve_version_entry  # noqa: E402


class TestResolveVersionEntry(unittest.TestCase):
    def test_exact_and_suffix_versions_resolve_to_matching_metadata(self) -> None:
        versions = {
            "1.0.0": {"version_code": 100},
            "2.0.0": {"version_code": 200},
        }
        self.assertEqual(_resolve_version_entry(versions, "2.0.0"), {"version_code": 200})
        self.assertEqual(_resolve_version_entry(versions, "2.0.0-beta"), {"version_code": 200})

    def test_unmatched_version_does_not_return_arbitrary_last_entry(self) -> None:
        versions = {
            "1.0.0": {"version_code": 100},
            "2.0.0": {"version_code": 200},
        }
        self.assertEqual(_resolve_version_entry(versions, "9.0.0"), {})


if __name__ == "__main__":
    unittest.main()
