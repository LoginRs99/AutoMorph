"""Tests for safe GitHub release identifiers derived from Android version names."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import github_release  # noqa: E402


class TestReleaseIdentity(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.apk = self.root / "smart-launcher.apk"
        self.apk.write_bytes(b"fixture-apk")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_android_build_version_is_normalized_only_for_git_tag_and_asset(self) -> None:
        version = "6.6 build 029"
        package = "ginlemon.flowerfree"
        entry = {
            "package": {
                "clean_name": "Smart Launcher",
                "patched_package_name": package,
                "arch": "arm64-v8a",
                "source_version_code": 660029,
                "patched_version_code": 660029,
                "min_sdk": 23,
                "target_sdk": 35,
            },
            "file": {
                "location": str(self.apk),
                "sha256": "a" * 64,
                "size_bytes": self.apk.stat().st_size,
            },
            "patch": {"applied_patches": {"Premium features": {}, "Hide ads": {}}},
        }
        release_state = {}

        with (
            patch.object(github_release, "_inspect_apk_manifest", return_value={
                "package_name": package,
                "application_label": "Smart Launcher",
            }),
            patch.object(github_release, "_extract_apk_cert_sha256", return_value=None),
            patch.object(github_release, "_upsert_release_and_upload", return_value=(
                123, "https://github.com/user/builds/releases/tag/smart-launcher-v6.6-build-029"
            )) as upload,
        ):
            published = github_release.publish_package(
                package_name=package,
                version_name=version,
                version_entry=entry,
                repo="user/builds",
                token="token",
                release_state=release_state,
                slug="smart-launcher",
            )

        self.assertIsInstance(published, dict)
        self.assertEqual(upload.call_args.kwargs["tag"], "smart-launcher-v6.6-build-029")
        self.assertEqual(
            upload.call_args.kwargs["asset_name"],
            "smart-launcher-6.6-build-029-arm64-v8a-morphe.apk",
        )
        self.assertEqual(published["version_name"], version)
        self.assertEqual(published["tag"], "smart-launcher-v6.6-build-029")
        self.assertEqual(release_state[package][version]["version_name"], version)
        obtainium_entry = github_release._build_obtainium_app_entry(
            patched_package_name=package,
            clean_name="Smart Launcher",
            slug="smart-launcher",
            latest_version=version,
            repo="user/builds",
        )
        self.assertEqual(obtainium_entry["latestVersion"], version)

    def test_normalized_version_tag_collisions_get_stable_suffixes(self) -> None:
        package = "ginlemon.flowerfree"
        version = "6.6 build 029"
        state = {
            package: {
                "6.6-build-029": {
                    "slug": "smart-launcher",
                    "tag": "smart-launcher-v6.6-build-029",
                }
            }
        }
        token = github_release._resolve_release_version_token(
            package, version, "smart-launcher", state
        )
        self.assertTrue(token.startswith("6.6-build-029-"))
        self.assertNotEqual(f"smart-launcher-v{token}", state[package]["6.6-build-029"]["tag"])
        self.assertEqual(
            token,
            github_release._resolve_release_version_token(
                package, version, "smart-launcher", state
            ),
        )

    def test_release_version_tokens_are_git_ref_safe(self) -> None:
        cases = {
            "6.6 build 029": "6.6-build-029",
            "1..2": "1.2",
            "release/2026\\beta": "release-2026-beta",
            "version.lock": "version-lock",
            "...": None,
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                token = github_release._normalize_release_version(raw)
                if expected is not None:
                    self.assertEqual(token, expected)
                self.assertTrue(token)
                self.assertNotIn(" ", token)
                self.assertNotIn("/", token)
                self.assertNotIn("\\", token)
                self.assertNotIn("..", token)
                self.assertFalse(token.startswith("."))
                self.assertFalse(token.endswith("."))
                self.assertFalse(token.lower().endswith(".lock"))
                forbidden = ("~", "^", ":", "?", "*", "[", "]", "\\\\")
                self.assertTrue(all(char not in token for char in forbidden))


if __name__ == "__main__":
    unittest.main()
