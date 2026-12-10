"""Integration tests for Morphe compatibility discovery and pipeline behavior."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from compatibility import CompatibilityProfile, PatchCompatibility
from morphe import Morphe


class TestMorpheCompatibilityIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.options_dir = self.root / "tools" / "automorph-data" / "options"
        self.state_dir = self.root / "tools" / "automorph-data" / "state"
        self.patched_dir = self.root / "apps" / "patched"
        self.options_dir.mkdir(parents=True)
        self.state_dir.mkdir(parents=True)
        self.patched_dir.mkdir(parents=True)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_morphe_cli_parser_keeps_all_version_targets(self) -> None:
        repo = "https://github.com/crimera/piko"
        cli_output = """Index: 0
Name: Shared patch
Enabled: true
Compatible packages:
\tPackage name: com.twitter.android
\tCompatible versions:
\t\t12.19.1-release.0
\tPackage name: com.twitter.android
\tCompatible versions:
\t\t12.45.1-prod.01
\t\t12.46.1-prod.01
\t\t12.47.0-prod.01
\t\t12.48.1-prod.01
"""
        morphe = Morphe.__new__(Morphe)
        morphe.morphe_location = self.root / "morphe.jar"
        morphe.get_cached_repo = MagicMock(return_value=self.root / "piko.mpp")
        enabled = {
            "com.twitter.android": {
                "shared": {repo: "Shared patch"},
            }
        }

        with patch("morphe.subprocess.run", return_value=MagicMock(
            returncode=0, stdout=cli_output, stderr=""
        )):
            parsed = morphe.get_patch_versions({repo}, enabled)

        self.assertEqual(
            parsed["com.twitter.android"]["shared"][repo].versions,
            (
                "12.19.1-release.0",
                "12.45.1-prod.01",
                "12.46.1-prod.01",
                "12.47.0-prod.01",
                "12.48.1-prod.01",
            ),
        )

    def test_previous_success_selects_profile_and_latest_version_in_that_profile(self) -> None:
        package = "com.example.app"
        self.state_dir.joinpath("patched.json").write_text(
            json.dumps({
                package: {
                    "1.0.0": {"metadata": {"time_ms": 1000}},
                }
            }),
            encoding="utf-8",
        )
        morphe = Morphe.__new__(Morphe)
        morphe.state_dir = self.state_dir
        morphe.patched_dir = self.patched_dir
        morphe.detailed_patch_list = {package: {"repos": ["repo"], "preferred_version": None}}
        morphe.compatibility_profiles = {}

        enabled = {
            package: {
                "shared": {
                    "repo": PatchCompatibility("Shared patch", "repo", ("1.0.0", "2.0.0")),
                },
                "feature": {
                    "repo": PatchCompatibility("Feature patch", "repo", ("1.0.0", "2.0.0")),
                },
            }
        }
        requirements = morphe.find_package_req(enabled)

        self.assertEqual(requirements[package], ["2.0.0", "1.0.0"])
        self.assertEqual(morphe.compatibility_profiles[package].versions, ("2.0.0", "1.0.0"))

    def test_unknown_preferred_version_skips_package_instead_of_switching_profile(self) -> None:
        package = "com.example.app"
        morphe = Morphe.__new__(Morphe)
        morphe.state_dir = self.state_dir
        morphe.patched_dir = self.patched_dir
        morphe.detailed_patch_list = {
            package: {"repos": ["repo"], "preferred_version": "99.0.0"}
        }
        morphe.compatibility_profiles = {}
        enabled = {
            package: {
                "feature": {
                    "repo": PatchCompatibility("Feature patch", "repo", ("1.0.0",)),
                }
            }
        }

        self.assertEqual(morphe.find_package_req(enabled), {})
        self.assertNotIn(package, morphe.compatibility_profiles)

    def test_target_options_filter_patches_without_mutating_source_files(self) -> None:
        package = "com.example.app"
        repo_a = "https://github.com/example/repo-a"
        repo_b = "https://github.com/example/repo-b"
        app_options_dir = self.options_dir / package
        app_options_dir.mkdir(parents=True)
        source_a = [{
            "meta": {"sha256": "bundle-a"},
            "patches": {
                "Legacy patch": {"enabled": True},
                "NewX patch": {"enabled": True},
            },
        }]
        source_b = [{
            "meta": {"sha256": "bundle-b"},
            "patches": {
                "Shared patch": {"enabled": True},
                "Unselected patch": {"enabled": True},
            },
        }]
        file_a = app_options_dir / "owner-a_options.json"
        file_b = app_options_dir / "owner-b_options.json"
        file_a.write_text(json.dumps(source_a), encoding="utf-8")
        file_b.write_text(json.dumps(source_b), encoding="utf-8")
        original_a = file_a.read_text(encoding="utf-8")
        original_b = file_b.read_text(encoding="utf-8")

        selected = {
            "legacy": PatchCompatibility("Legacy patch", repo_a, ("12.19.1",)),
            "shared": PatchCompatibility("Shared patch", repo_b, ("12.19.1",)),
        }
        profile = CompatibilityProfile(("12.19.1",), selected)

        morphe = Morphe.__new__(Morphe)
        morphe.options_dir = self.options_dir
        morphe.repo_details = {
            repo_a: {"owner": "owner-a"},
            repo_b: {"owner": "owner-b"},
        }
        morphe.detailed_patch_list = {package: {"repos": [repo_a, repo_b]}}
        morphe.compatibility_profiles = {package: profile}

        repos, options_path = morphe.check_options_to_use(package, "12.19.1")
        self.assertEqual(repos, {repo_a, repo_b})
        self.assertTrue(options_path.is_file())

        generated = json.loads(options_path.read_text(encoding="utf-8"))
        patch_states = {
            patch_name: details["enabled"]
            for bundle in generated
            for patch_name, details in bundle["patches"].items()
        }
        self.assertTrue(patch_states["Legacy patch"])
        self.assertFalse(patch_states["NewX patch"])
        self.assertTrue(patch_states["Shared patch"])
        self.assertFalse(patch_states["Unselected patch"])

        self.assertEqual(file_a.read_text(encoding="utf-8"), original_a)
        self.assertEqual(file_b.read_text(encoding="utf-8"), original_b)

    def test_target_outside_selected_profile_is_rejected(self) -> None:
        package = "com.example.app"
        morphe = Morphe.__new__(Morphe)
        morphe.compatibility_profiles = {
            package: CompatibilityProfile(
                ("1.0.0",),
                {"only": PatchCompatibility("Only patch", "repo", ("1.0.0",))},
            )
        }

        with self.assertRaisesRegex(ValueError, "Refusing to cross profiles"):
            morphe.check_options_to_use(package, "2.0.0")


if __name__ == "__main__":
    unittest.main()
