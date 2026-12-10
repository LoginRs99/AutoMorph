"""Regression tests for generic Morphe compatibility profiles and options isolation."""

from __future__ import annotations

import sys
from pathlib import Path
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from compatibility import (  # noqa: E402
    LATEST_VERSION_SENTINEL,
    PatchCompatibility,
    build_compatibility_profiles,
    build_target_options,
    parse_morphe_patch_compatibility,
    select_compatibility_profile,
    versions_for_package,
)


PIKO_LIST_PATCHES = """Index: 0
Name: Disable Play Store updates
Description: Disables Play Store updates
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

Index: 1
Name: Legacy timeline tools
Enabled: true
Compatible packages:
\tPackage name: com.twitter.android
\tCompatible versions:
\t\t12.19.1-release.0

Index: 2
Name: NewX timeline tools
Enabled: true
Compatible packages:
\tPackage name: com.twitter.android
\tCompatible versions:
\t\t12.45.1-prod.01
\t\t12.46.1-prod.01
\t\t12.47.0-prod.01
\t\t12.48.1-prod.01

Index: 3
Name: Universal helper
Enabled: true

Index: 4
Name: Restricted helper
Enabled: true
Compatible packages:
\tPackage name: com.example.other
\tCompatible versions:
\t\t1.0.0
"""


class TestMorpheCompatibilityParser(unittest.TestCase):
    def test_reads_all_versions_and_repeated_same_package_entries(self) -> None:
        parsed = parse_morphe_patch_compatibility(PIKO_LIST_PATCHES)
        versions = versions_for_package(parsed["Disable Play Store updates"], "com.twitter.android")
        self.assertEqual(
            versions,
            (
                "12.19.1-release.0",
                "12.45.1-prod.01",
                "12.46.1-prod.01",
                "12.47.0-prod.01",
                "12.48.1-prod.01",
            ),
        )

    def test_accepts_morphe_logger_prefix_before_first_index(self) -> None:
        logger_prefixed = PIKO_LIST_PATCHES.replace("Index: 0", "INFO: Index: 0", 1)
        parsed = parse_morphe_patch_compatibility(logger_prefixed)
        self.assertEqual(
            versions_for_package(parsed["Disable Play Store updates"], "com.twitter.android"),
            (
                "12.19.1-release.0",
                "12.45.1-prod.01",
                "12.46.1-prod.01",
                "12.47.0-prod.01",
                "12.48.1-prod.01",
            ),
        )

    def test_distinguishes_universal_from_unrelated_package(self) -> None:
        parsed = parse_morphe_patch_compatibility(PIKO_LIST_PATCHES)
        self.assertEqual(versions_for_package(parsed["Universal helper"], "com.twitter.android"), ())
        self.assertIsNone(versions_for_package(parsed["Restricted helper"], "com.twitter.android"))
        self.assertEqual(versions_for_package(parsed["Restricted helper"], "com.example.other"), ("1.0.0",))

    def test_package_specific_unversioned_entry_means_any_version(self) -> None:
        parsed = parse_morphe_patch_compatibility(
            "Index: 0\nName: Any app version\nCompatible packages:\n"
            "\tPackage name: com.example.app\n"
        )
        self.assertEqual(versions_for_package(parsed["Any app version"], "com.example.app"), ())

    def test_empty_or_unparseable_output_is_safe(self) -> None:
        self.assertEqual(parse_morphe_patch_compatibility(""), {})
        self.assertEqual(parse_morphe_patch_compatibility("No compatible patches found"), {})


class TestCompatibilityProfiles(unittest.TestCase):
    def setUp(self) -> None:
        self.patches = {
            "shared": {
                "piko": PatchCompatibility("Disable Play Store updates", "piko", (
                    "12.19.1-release.0", "12.45.1-prod.01", "12.46.1-prod.01", "12.47.0-prod.01", "12.48.1-prod.01"
                )),
            },
            "legacy-a": {
                "piko": PatchCompatibility("Legacy timeline tools", "piko", ("12.19.1-release.0",)),
            },
            "legacy-b": {
                "piko": PatchCompatibility("Legacy search tools", "piko", ("12.19.1-release.0",)),
            },
            "legacy-c": {
                "piko": PatchCompatibility("Legacy media tools", "piko", ("12.19.1-release.0",)),
            },
            "newx-a": {
                "piko": PatchCompatibility("NewX timeline tools", "piko", (
                    "12.45.1-prod.01", "12.46.1-prod.01", "12.47.0-prod.01", "12.48.1-prod.01"
                )),
            },
            "newx-b": {
                "piko": PatchCompatibility("NewX drawer tools", "piko", (
                    "12.45.1-prod.01", "12.46.1-prod.01", "12.47.0-prod.01", "12.48.1-prod.01"
                )),
            },
            "universal": {
                "common": PatchCompatibility("Universal helper", "common"),
            },
        }

    def test_groups_versions_by_exact_patch_profile(self) -> None:
        profiles = build_compatibility_profiles(self.patches, ["piko", "common"])
        by_versions = {profile.versions: profile for profile in profiles}
        legacy = by_versions[("12.19.1-release.0",)]
        newx = by_versions[("12.48.1-prod.01", "12.47.0-prod.01", "12.46.1-prod.01", "12.45.1-prod.01")]
        self.assertEqual(set(legacy.patches), {"shared", "legacy-a", "legacy-b", "legacy-c", "universal"})
        self.assertEqual(set(newx.patches), {"shared", "newx-a", "newx-b", "universal"})

    def test_configured_preference_beats_previous_build_and_coverage(self) -> None:
        profiles = build_compatibility_profiles(self.patches)
        choice = select_compatibility_profile(
            profiles,
            preferred_version="12.48.1-prod.01",
            previous_versions=["12.19.1-release.0"],
        )
        self.assertIsNotNone(choice)
        self.assertEqual(choice.ordered_versions[0], "12.48.1-prod.01")
        self.assertIn("configured preferred version", choice.reason)

    def test_previous_successful_version_preserves_compatibility_track(self) -> None:
        profiles = build_compatibility_profiles(self.patches)
        choice = select_compatibility_profile(profiles, previous_versions=["12.19.1-release.0"])
        self.assertIsNotNone(choice)
        self.assertEqual(choice.ordered_versions, ("12.19.1-release.0",))
        self.assertIn("previous successful compatibility profile", choice.reason)

    def test_first_build_chooses_profile_with_most_enabled_aliases(self) -> None:
        profiles = build_compatibility_profiles(self.patches)
        choice = select_compatibility_profile(profiles)
        self.assertIsNotNone(choice)
        self.assertEqual(choice.ordered_versions, ("12.19.1-release.0",))

    def test_previous_success_preserves_profile_but_prefers_newest_version(self) -> None:
        patches = {
            "shared": {"r": PatchCompatibility("Shared", "r", ("1.0.0", "2.0.0"))},
            "feature": {"r": PatchCompatibility("Feature", "r", ("1.0.0", "2.0.0"))},
        }
        profiles = build_compatibility_profiles(patches)
        choice = select_compatibility_profile(profiles, previous_versions=["1.0.0"])
        self.assertEqual(choice.ordered_versions, ("2.0.0", "1.0.0"))
        self.assertIn("previous successful compatibility profile", choice.reason)

    def test_unknown_explicit_preference_fails_closed(self) -> None:
        profiles = build_compatibility_profiles(self.patches)
        self.assertIsNone(select_compatibility_profile(profiles, preferred_version="99.0.0"))

    def test_preferred_version_is_allowed_for_unrestricted_profile(self) -> None:
        profiles = build_compatibility_profiles(
            {"one": {"repo": PatchCompatibility("Universal", "repo")}}
        )
        choice = select_compatibility_profile(profiles, preferred_version="9.8.7")
        self.assertEqual(choice.ordered_versions, ("9.8.7",))

    def test_previous_success_matches_unrestricted_profile(self) -> None:
        profiles = build_compatibility_profiles(
            {"one": {"repo": PatchCompatibility("Universal", "repo")}}
        )
        choice = select_compatibility_profile(profiles, previous_versions=["9.8.7"])
        self.assertEqual(choice.ordered_versions, (LATEST_VERSION_SENTINEL,))
        self.assertIn("previous successful unrestricted profile", choice.reason)

    def test_equal_coverage_tie_breaks_toward_newest_version(self) -> None:
        patches = {
            "old": {"r": PatchCompatibility("Old patch", "r", ("1.0.0",))},
            "new": {"r": PatchCompatibility("New patch", "r", ("2.0.0",))},
        }
        profiles = build_compatibility_profiles(patches)
        choice = select_compatibility_profile(profiles)
        self.assertEqual(choice.ordered_versions[0], "2.0.0")

    def test_universal_only_profiles_resolve_latest_sentinel(self) -> None:
        profiles = build_compatibility_profiles(
            {"one": {"repo": PatchCompatibility("Universal", "repo")}}
        )
        self.assertEqual(profiles[0].versions, (LATEST_VERSION_SENTINEL,))

    def test_repository_priority_selects_first_compatible_implementation(self) -> None:
        profiles = build_compatibility_profiles(
            {
                "feature": {
                    "second": PatchCompatibility("Feature", "second", ("1.0.0",)),
                    "first": PatchCompatibility("Feature", "first", ("1.0.0",)),
                }
            },
            ["first", "second"],
        )
        self.assertEqual(profiles[0].patches["feature"].repo, "first")



class TestVersionOrdering(unittest.TestCase):
    def test_unqualified_release_precedes_suffixed_variant_on_numeric_tie(self) -> None:
        patches = {
            "shared": {
                "repo": PatchCompatibility(
                    "Shared patch",
                    "repo",
                    ("21.49.127-SECONDARY", "21.49.127"),
                ),
            },
        }

        profiles = build_compatibility_profiles(patches)

        self.assertEqual(len(profiles), 1)
        self.assertEqual(
            profiles[0].versions,
            ("21.49.127", "21.49.127-SECONDARY"),
        )

    def test_numeric_version_still_outweighs_release_variant_preference(self) -> None:
        patches = {
            "shared": {
                "repo": PatchCompatibility(
                    "Shared patch",
                    "repo",
                    (
                        "21.49.127-SECONDARY",
                        "21.49.127",
                        "21.50.0-beta",
                        "21.50.0",
                    ),
                ),
            },
        }

        profiles = build_compatibility_profiles(patches)

        self.assertEqual(
            profiles[0].versions,
            (
                "21.50.0",
                "21.50.0-beta",
                "21.49.127",
                "21.49.127-SECONDARY",
            ),
        )

    def test_explicit_preference_can_still_select_suffixed_variant(self) -> None:
        patches = {
            "shared": {
                "repo": PatchCompatibility(
                    "Shared patch",
                    "repo",
                    ("21.49.127-SECONDARY", "21.49.127"),
                ),
            },
        }

        profiles = build_compatibility_profiles(patches)
        choice = select_compatibility_profile(
            profiles,
            preferred_version="21.49.127-SECONDARY",
        )

        self.assertIsNotNone(choice)
        self.assertEqual(choice.ordered_versions[0], "21.49.127-SECONDARY")


class TestTargetOptions(unittest.TestCase):
    def test_profile_filtering_does_not_mutate_saved_options(self) -> None:
        source = [{
            "meta": {"sha256": "bundle-a"},
            "patches": {
                "Legacy patch": {"enabled": True, "options": {"mode": "legacy"}},
                "NewX patch": {"enabled": True},
                "User-disabled patch": {"enabled": False},
            },
        }]
        selected = {"legacy": PatchCompatibility("Legacy patch", "piko", ("12.19.1",))}
        output = build_target_options({"piko": source}, selected)

        self.assertTrue(output[0]["patches"]["Legacy patch"]["enabled"])
        self.assertFalse(output[0]["patches"]["NewX patch"]["enabled"])
        self.assertFalse(output[0]["patches"]["User-disabled patch"]["enabled"])
        self.assertTrue(source[0]["patches"]["NewX patch"]["enabled"])

    def test_duplicate_bundle_unions_selected_patch_names(self) -> None:
        first = [{"meta": {"sha256": "same"}, "patches": {"Patch A": {"enabled": True}, "Patch B": {"enabled": True}}}]
        second = [{"meta": {"sha256": "same"}, "patches": {"Patch A": {"enabled": True}, "Patch B": {"enabled": True}}}]
        selected = {
            "a": PatchCompatibility("Patch A", "repo-a", ("1.0.0",)),
            "b": PatchCompatibility("Patch B", "repo-b", ("1.0.0",)),
        }
        output = build_target_options({"repo-a": first, "repo-b": second}, selected)
        self.assertEqual(len(output), 1)
        self.assertTrue(output[0]["patches"]["Patch A"]["enabled"])
        self.assertTrue(output[0]["patches"]["Patch B"]["enabled"])

    def test_bundles_without_hash_are_not_collapsed(self) -> None:
        first = [{"patches": {"Patch A": {"enabled": True}}}]
        second = [{"patches": {"Patch B": {"enabled": True}}}]
        selected = {
            "a": PatchCompatibility("Patch A", "repo-a", ("1.0.0",)),
            "b": PatchCompatibility("Patch B", "repo-b", ("1.0.0",)),
        }
        output = build_target_options({"repo-a": first, "repo-b": second}, selected)
        self.assertEqual(len(output), 2)
        self.assertTrue(output[0]["patches"]["Patch A"]["enabled"])
        self.assertTrue(output[1]["patches"]["Patch B"]["enabled"])


if __name__ == "__main__":
    unittest.main()
