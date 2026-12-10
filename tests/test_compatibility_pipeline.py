"""Regression tests for the selected-profile pipeline and ordered fallbacks."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from main import check_patched_version, parse_yaml, patch_piepline  # noqa: E402


class TestCompatibilityPipeline(unittest.TestCase):
    def test_force_rebuild_preserves_resolver_version_order(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            package = "com.example.app"
            result = check_patched_version(
                {package: ["12.48.1-prod.01", "12.47.0-prod.01", "12.19.1-release.0"]},
                root / "patched",
                "arm64-v8a",
                root / "app_sources.yaml",
                force=True,
            )

        self.assertEqual(
            result[package]["target_versions"],
            [
                ("12.48.1-prod.01", False),
                ("12.47.0-prod.01", False),
                ("12.19.1-release.0", False),
            ],
        )

    def test_package_preferred_version_is_parsed(self) -> None:
        parsed = parse_yaml({
            "architecture": "arm64-v8a",
            "striplibs": True,
            "packages": [{
                "package_name": "com.example.app",
                "preferred_version": " 12.19.1-release.0 ",
                "repos": ["https://github.com/example/patches"],
            }],
        })
        detailed_apps = parsed[2]
        self.assertEqual(
            detailed_apps["com.example.app"]["preferred_version"],
            "12.19.1-release.0",
        )

    def test_patch_attempts_are_strict_and_fallback_stays_in_supplied_profile(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)

            class FakeDownloader:
                def download_package_main(self, package_name, target_version):
                    return (
                        {"package_name": package_name, "version_name": target_version},
                        None,
                        {"source_version": target_version},
                    )

            class FakeMorphe:
                def __init__(self):
                    self.options_versions = []
                    self.patch_calls = []

                def check_options_to_use(self, package_name, target_version):
                    self.options_versions.append(target_version)
                    return {"repo"}, root / f"{target_version}.json"

                def patch(self, package_name, target_version, repos, options, striplibs, strategy):
                    self.patch_calls.append((target_version, strategy))
                    if target_version == "12.48.1-prod.01":
                        return False, None, "simulated patch failure", None
                    return (
                        True,
                        root / "patched.apk",
                        root / "result.json",
                        {"time": "2026-12-10 12:00:00", "time_ms": 1796904000000},
                    )

            morphe = FakeMorphe()
            targets = [
                ("12.48.1-prod.01", False),
                ("12.47.1-prod.01", False),
            ]
            success, attempts, patched = patch_piepline(
                "com.example.app",
                {"target_versions": targets, "patch_attempt": 0},
                FakeDownloader(),
                morphe,
                {},
                root / "patched",
                striplibs=False,
                force=True,
            )

        self.assertTrue(success)
        self.assertEqual(morphe.options_versions, ["12.48.1-prod.01", "12.47.1-prod.01"])
        self.assertEqual(morphe.patch_calls, [
            ("12.48.1-prod.01", 2),
            ("12.47.1-prod.01", 2),
        ])
        self.assertEqual(patched["version_name"], "12.47.1-prod.01")
        self.assertEqual(patched["strat"], 2)
        self.assertEqual(len(attempts), 1)
        self.assertIn("simulated patch failure", attempts[0]["reason"])


if __name__ == "__main__":
    unittest.main()
