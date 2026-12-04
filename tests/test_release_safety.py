"""Regression tests for release safety and legacy registry migration."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import github_release  # noqa: E402
from migrate_patched_json import migrate_patched_json  # noqa: E402


class TestReleaseSafetyRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_release_state_write_is_atomic_and_valid_json(self) -> None:
        target = self.root / "state" / "github_releases.json"
        payload = {"com.example.app": {"1.2.3": {"sha256": "abc"}}}

        github_release._write_json(payload, target)

        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), payload)
        self.assertEqual(list(target.parent.glob("*.tmp")), [])
        self.assertEqual(list(target.parent.glob(".*.tmp")), [])

    def test_missing_new_certificate_fails_closed_for_existing_release(self) -> None:
        apk = self.root / "app.apk"
        apk.write_bytes(b"not-a-real-apk")
        entry = {
            "package": {
                "clean_name": "Example",
                "patched_package_name": "com.example.app",
                "arch": "arm64-v8a",
                "source_version_code": 10,
            },
            "file": {
                "location": str(apk),
                "sha256": "b" * 64,
            },
            "patch": {"applied_patches": {}},
        }
        state = {
            "com.example.app": {
                "1.0.0": {
                    "version_name": "1.0.0",
                    "cert_sha256": "a" * 64,
                    "published_at": "2026-01-01T00:00:00+00:00",
                }
            }
        }
        mismatches: list[dict] = []

        with patch.object(github_release, "_inspect_apk_manifest", return_value={"package_name": "com.example.app"}), \
             patch.object(github_release, "_extract_apk_cert_sha256", return_value=None), \
             patch.object(github_release, "_upsert_release_and_upload") as upload:
            result = github_release.publish_package(
                package_name="com.example.app",
                version_name="2.0.0",
                version_entry=entry,
                repo="owner/builds",
                token="token",
                release_state=state,
                cert_mismatches=mismatches,
            )

        self.assertFalse(result)
        self.assertEqual(len(mismatches), 1)
        self.assertIn("Could not extract", mismatches[0]["reason"])
        upload.assert_not_called()

    def test_failed_asset_promotion_restores_previous_download(self) -> None:
        apk = self.root / "new.apk"
        apk.write_bytes(b"new-apk")

        def response(status: int, data: dict | None = None, error: Exception | None = None):
            item = MagicMock()
            item.status_code = status
            item.json.return_value = data or {}
            if error:
                item.raise_for_status.side_effect = error
            return item

        release = response(200, {
            "id": 100,
            "html_url": "https://github.com/owner/builds/releases/tag/app-v1.0",
            "assets": [{"id": 200, "name": "app.apk"}],
        })
        upload = response(201, {"id": 300})
        patch_responses = [
            response(200),  # Update release metadata
            response(200),  # Rename previous asset to backup
            response(422, error=github_release.requests.HTTPError("promotion failed")),
            response(200),  # Restore previous asset name
        ]

        with patch.object(github_release.requests, "get", return_value=release), \
             patch.object(github_release.requests, "post", return_value=upload), \
             patch.object(github_release.requests, "patch", side_effect=patch_responses) as patch_api, \
             patch.object(github_release.requests, "delete", return_value=response(204)) as delete_api:
            with self.assertRaises(github_release.requests.HTTPError):
                github_release._upsert_release_and_upload(
                    repo="owner/builds",
                    token="token",
                    tag="app-v1.0",
                    title="App 1.0",
                    body="release notes",
                    asset_path=apk,
                    asset_name="app.apk",
                    content_type="application/vnd.android.package-archive",
                )

        self.assertEqual(patch_api.call_count, 4)
        self.assertEqual(patch_api.call_args_list[1].kwargs["json"]["name"].split(".previous-")[0], ".app.apk")
        self.assertEqual(patch_api.call_args_list[3].kwargs["json"], {"name": "app.apk"})
        delete_api.assert_called_once()

    def test_legacy_registry_migration_creates_backup(self) -> None:
        target = self.root / "patched.json"
        target.write_text(json.dumps({
            "com.example.app": {
                "1.0.0": {
                    "time": "2026-01-01 12:00:00",
                    "location": "/apps/patched/com.example.app/1.0.0/app.apk",
                    "version_code": 42,
                    "applied_patches": {"Patch A": {}},
                }
            }
        }), encoding="utf-8")

        self.assertTrue(migrate_patched_json(target, backup=True))
        migrated = json.loads(target.read_text(encoding="utf-8"))
        self.assertIn("package", migrated["com.example.app"]["1.0.0"])
        self.assertTrue(target.with_suffix(".json.bak").is_file())
        self.assertEqual(
            migrated["com.example.app"]["1.0.0"]["package"]["source_version_code"],
            42,
        )


    def test_active_package_filter_supports_current_and_legacy_config(self) -> None:
        config_path = self.root / "tools" / "automorph-data" / "config.yaml"
        config_path.parent.mkdir(parents=True, exist_ok=True)

        config_path.write_text(
            "packages:\\n"
            "  - package_name: com.example.current\\n"
            "  # - package_name: com.example.disabled\\n",
            encoding="utf-8",
        )
        self.assertEqual(
            github_release._get_active_packages(self.root),
            {"com.example.current"},
        )

        config_path.write_text(
            "apps:\\n"
            "  - package: com.example.legacy\\n"
            "  # - package: com.example.legacy-disabled\\n",
            encoding="utf-8",
        )
        self.assertEqual(
            github_release._get_active_packages(self.root),
            {"com.example.legacy"},
        )

    def test_active_package_filter_fails_closed_for_invalid_config(self) -> None:
        config_path = self.root / "tools" / "automorph-data" / "config.yaml"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text("packages: not-a-list\\n", encoding="utf-8")

        self.assertEqual(github_release._get_active_packages(self.root), set())


if __name__ == "__main__":
    unittest.main()
