"""Tests for stable-by-default patch repository release selection."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest
import requests
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from main import parse_yaml  # noqa: E402
from morphe import Morphe  # noqa: E402
from repo_releases import normalize_release_channel, repo_release_changed, select_github_release  # noqa: E402


def make_release(
    tag: str,
    *,
    prerelease: bool,
    published_at: str,
    draft: bool = False,
    asset: bool = True,
):
    assets = (
        [{"name": "patches.mpp", "browser_download_url": f"https://example.test/{tag}.mpp"}]
        if asset else []
    )
    return {
        "tag_name": tag,
        "prerelease": prerelease,
        "draft": draft,
        "published_at": published_at,
        "assets": assets,
    }


class TestReleaseSelection(unittest.TestCase):
    def test_omitted_channel_defaults_to_stable(self) -> None:
        self.assertEqual(normalize_release_channel(), "stable")
        self.assertEqual(normalize_release_channel(None), "stable")
        self.assertEqual(normalize_release_channel(" STABLE "), "stable")

    def test_invalid_channel_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "Invalid release channel"):
            normalize_release_channel("beta")

    def test_prerelease_selects_newest_published_prerelease_with_mpp_asset(self) -> None:
        payload = [
            make_release("v3.0.0-dev.9", prerelease=True, published_at="2026-12-10T09:00:00Z"),
            make_release("v3.0.0-dev.10", prerelease=True, published_at="2026-12-10T10:00:00Z"),
            make_release("v3.0.0-dev.11", prerelease=True, published_at="2026-12-10T11:00:00Z", draft=True),
            make_release("v3.0.0-dev.12", prerelease=True, published_at="2026-12-10T12:00:00Z", asset=False),
            make_release("v2.9.0", prerelease=False, published_at="2026-12-10T13:00:00Z"),
        ]
        selected = select_github_release(payload, "prerelease")
        self.assertIsNotNone(selected)
        self.assertEqual(selected["tag_name"], "v3.0.0-dev.10")

    def test_prerelease_does_not_fall_back_to_stable(self) -> None:
        payload = [make_release("v3.0.0", prerelease=False, published_at="2026-12-10T10:00:00Z")]
        self.assertIsNone(select_github_release(payload, "prerelease"))

    def test_stable_rejects_prerelease_objects(self) -> None:
        payload = make_release("v3.0.0-dev.10", prerelease=True, published_at="2026-12-10T10:00:00Z")
        self.assertIsNone(select_github_release(payload, "stable"))

    def test_latest_stable_object_is_accepted(self) -> None:
        payload = make_release("v3.0.0", prerelease=False, published_at="2026-12-10T10:00:00Z")
        selected = select_github_release(payload, "stable")
        self.assertEqual(selected["tag_name"], "v3.0.0")


class TestReleaseCacheIdentity(unittest.TestCase):
    def test_exact_tag_identity_detects_stable_prerelease_switches(self) -> None:
        self.assertTrue(repo_release_changed("v2.6.0", "v2.6.0-dev.8"))
        self.assertTrue(repo_release_changed("v2.6.0-dev.8", "v2.6.0"))
        self.assertTrue(repo_release_changed("v2.6.0-dev.8", "v2.6.0-dev.9"))
        self.assertFalse(repo_release_changed("v2.6.0", "v2.6.0"))

    def test_legacy_numeric_cache_remains_valid_for_plain_stable_tag(self) -> None:
        self.assertFalse(repo_release_changed([2, 6, 0], "v2.6.0"))

    def test_legacy_numeric_cache_refreshes_for_suffixed_tag(self) -> None:
        self.assertTrue(repo_release_changed([2, 6, 0, 8], "v2.6.0-dev.8"))


class TestRepoReleaseConfig(unittest.TestCase):
    def _base_config(self, url: str) -> dict:
        return {
            "architecture": "arm64-v8a",
            "striplibs": True,
            "packages": [{"package_name": "com.example.app", "repos": [url]}],
        }

    def test_stable_is_default_and_prerelease_override_is_per_repository(self) -> None:
        github_url = "https://github.com/MorpheApp/morphe-patches"
        other_url = "https://github.com/example/other-patches"
        conf = {
            "architecture": "arm64-v8a",
            "striplibs": True,
            "packages": [
                {"package_name": "com.example.app", "repos": [github_url, other_url]},
            ],
            "repo_release_channels": {github_url: "prerelease"},
        }
        repo_details = parse_yaml(conf)[3]
        self.assertEqual(repo_details[github_url]["release_channel"], "prerelease")
        self.assertEqual(repo_details[other_url]["release_channel"], "stable")

    def test_trailing_slash_in_repo_channel_key_is_normalized(self) -> None:
        github_url = "https://github.com/MorpheApp/morphe-patches"
        conf = self._base_config(github_url)
        conf["repo_release_channels"] = {github_url + "/": "prerelease"}
        self.assertEqual(parse_yaml(conf)[3][github_url]["release_channel"], "prerelease")

    def test_prerelease_is_rejected_for_gitlab(self) -> None:
        gitlab_url = "https://gitlab.com/example/patches"
        conf = self._base_config(gitlab_url)
        conf["repo_release_channels"] = {gitlab_url: "prerelease"}
        with self.assertRaisesRegex(ValueError, "only supported for GitHub"):
            parse_yaml(conf)

    def test_unknown_channel_is_rejected(self) -> None:
        github_url = "https://github.com/example/patches"
        conf = self._base_config(github_url)
        conf["repo_release_channels"] = {github_url: "beta"}
        with self.assertRaisesRegex(ValueError, "Invalid release channel"):
            parse_yaml(conf)


class TestMorpheReleaseDiscovery(unittest.TestCase):
    def test_prerelease_uses_github_releases_list_and_keeps_selected_metadata(self) -> None:
        repo = "https://github.com/MorpheApp/morphe-patches"
        payload = [
            make_release("v2.6.0-dev.7", prerelease=True, published_at="2026-12-09T10:00:00Z"),
            make_release("v2.6.0-dev.8", prerelease=True, published_at="2026-12-10T10:00:00Z"),
        ]
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = payload

        morphe = Morphe.__new__(Morphe)
        morphe.repo_details = {
            repo: {
                "owner": "MorpheApp",
                "repo_name": "morphe-patches",
                "repo_type": "github",
                "release_channel": "prerelease",
            }
        }

        with patch("morphe.requests.get", return_value=response) as get:
            versions = morphe.find_repo_version()

        self.assertEqual(versions, {repo: "v2.6.0-dev.8"})
        self.assertTrue(get.call_args.args[0].endswith("/releases?per_page=100"))
        self.assertEqual(morphe.repo_details[repo]["release_data"]["tag_name"], "v2.6.0-dev.8")

    def test_build_cache_uses_selected_release_and_removes_old_cache_after_success(self) -> None:
        repo = "https://github.com/example/patches"
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            cache_dir = root / "tools" / "morphe-data" / "patches" / "example-patches"
            cache_dir.mkdir(parents=True)
            old_bundle = cache_dir / "v1.0.0__patches.mpp"
            old_bundle.write_bytes(b"old bundle")

            selected = make_release(
                "v2.0.0-dev.1",
                prerelease=True,
                published_at="2026-12-10T10:00:00Z",
            )
            selected["assets"][0]["browser_download_url"] = "https://example.test/selected.mpp"

            morphe = Morphe.__new__(Morphe)
            morphe.project_root = root
            morphe.repo_details = {
                repo: {
                    "owner": "example",
                    "repo_name": "patches",
                    "repo_type": "github",
                    "release_channel": "prerelease",
                    "release_data": selected,
                }
            }

            stream = MagicMock()
            stream.__enter__.return_value = stream
            stream.__exit__.return_value = False
            stream.iter_content.return_value = [b"new bundle"]

            with patch("morphe.requests.get", return_value=stream) as get:
                cached = morphe.build_repo_cache({repo: {"com.example.app"}})

            self.assertEqual(cached, {repo})
            self.assertEqual(get.call_args.args[0], "https://example.test/selected.mpp")
            bundles = list(cache_dir.glob("*.mpp"))
            self.assertEqual(len(bundles), 1)
            self.assertEqual(bundles[0].name, "v2.0.0-dev.1__patches.mpp")
            self.assertEqual(bundles[0].read_bytes(), b"new bundle")

    def test_failed_new_bundle_download_preserves_previous_cache_and_retries(self) -> None:
        repo = "https://github.com/example/patches"
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            cache_dir = root / "tools" / "morphe-data" / "patches" / "example-patches"
            cache_dir.mkdir(parents=True)
            old_bundle = cache_dir / "v1.0.0__patches.mpp"
            old_bundle.write_bytes(b"old bundle")

            selected = make_release(
                "v2.0.0-dev.1",
                prerelease=True,
                published_at="2026-12-10T10:00:00Z",
            )
            selected["assets"][0]["browser_download_url"] = "https://example.test/selected.mpp"

            morphe = Morphe.__new__(Morphe)
            morphe.project_root = root
            morphe.repo_details = {
                repo: {
                    "owner": "example",
                    "repo_name": "patches",
                    "repo_type": "github",
                    "release_channel": "prerelease",
                    "release_data": selected,
                }
            }

            stream = MagicMock()
            stream.__enter__.return_value = stream
            stream.__exit__.return_value = False
            stream.raise_for_status.side_effect = requests.exceptions.Timeout("network timeout")

            with patch("morphe.requests.get", return_value=stream):
                cached = morphe.build_repo_cache({repo: {"com.example.app"}})

            self.assertEqual(cached, set())
            self.assertEqual(old_bundle.read_bytes(), b"old bundle")
            self.assertEqual(list(cache_dir.glob("*.mpp")), [old_bundle])
            self.assertEqual(list(cache_dir.glob("*.tmp")), [])

    def test_scan_updates_does_not_record_release_when_bundle_download_fails(self) -> None:
        repo = "https://github.com/example/patches"
        with tempfile.TemporaryDirectory():
            morphe = Morphe.__new__(Morphe)
            morphe.repo_details = {repo: {"owner": "example", "release_channel": "prerelease"}}
            morphe.find_repo_version = MagicMock(return_value={repo: "v2.0.0-dev.1"})
            morphe.check_repo_update = MagicMock(return_value={repo: {"com.example.app"}})
            morphe.build_repo_cache = MagicMock(return_value=set())
            morphe.write_repo_versions_json = MagicMock()
            morphe.check_options_change = MagicMock(return_value={repo: {"com.example.app"}})

            self.assertEqual(morphe.scan_updates(), {})
            self.assertIn(repo, morphe.repo_release_failures)
            morphe.write_repo_versions_json.assert_called_once_with({})

    def test_missing_prerelease_does_not_reuse_configured_stable_cache(self) -> None:
        repo = "https://github.com/example/patches"
        morphe = Morphe.__new__(Morphe)
        morphe.repo_details = {repo: {"owner": "example", "release_channel": "prerelease"}}
        morphe.find_repo_version = MagicMock(return_value={})
        morphe.check_repo_update = MagicMock(return_value={})
        morphe.check_options_change = MagicMock(return_value={repo: {"com.example.app"}})

        self.assertEqual(morphe.scan_updates(), {})
        self.assertIn(repo, morphe.repo_release_failures)

    def test_forced_build_does_not_readd_prerelease_repository_after_resolution_failure(self) -> None:
        repo = "https://github.com/example/patches"
        morphe = Morphe.__new__(Morphe)
        morphe.force = True
        morphe.detailed_patch_list = {
            "com.example.app": {"repos": [repo]}
        }
        morphe.repo_release_failures = {repo}
        morphe.scan_updates = MagicMock(return_value={})
        morphe.options_main = MagicMock(return_value=({}, set()))
        morphe.get_patch_versions_main = MagicMock(return_value=({}, {}))

        self.assertIsNone(morphe.package_req_main())
        self.assertEqual(morphe.repo_search, {})

    def test_stable_uses_existing_latest_release_endpoint(self) -> None:
        repo = "https://github.com/example/patches"
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = make_release(
            "v2.5.0", prerelease=False, published_at="2026-12-01T10:00:00Z"
        )

        morphe = Morphe.__new__(Morphe)
        morphe.repo_details = {
            repo: {
                "owner": "example",
                "repo_name": "patches",
                "repo_type": "github",
            }
        }

        with patch("morphe.requests.get", return_value=response) as get:
            versions = morphe.find_repo_version()

        self.assertEqual(versions, {repo: "v2.5.0"})
        self.assertTrue(get.call_args.args[0].endswith("/releases/latest"))


if __name__ == "__main__":
    unittest.main()
