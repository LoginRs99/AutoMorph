"""Unit tests for scripts/github_release.py and fork configuration files."""

from __future__ import annotations

import ast
import base64
import hashlib
import inspect
import json
import os
from pathlib import Path
import py_compile
import re
import struct
import sys
import tempfile
import unittest
from urllib.parse import parse_qs, unquote, urlparse
from unittest.mock import MagicMock, patch
import zipfile

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import github_release  # noqa: E402


def _len_prefixed(data: bytes) -> bytes:
    return struct.pack("<I", len(data)) + data


def _build_signed_apk(apk_path: Path, cert_der: bytes) -> None:
    """
    Constructs a minimal valid ZIP file with an APK Signature Scheme v2
    Signing Block (magic `APK Sig Block 42`, ID `0x7109871a`) immediately
    before the Central Directory.
    """
    base_zip = apk_path.with_suffix(".base.zip")
    with zipfile.ZipFile(base_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("AndroidManifest.xml", b"<manifest/>")

    raw = base_zip.read_bytes()
    base_zip.unlink()

    eocd_pos = raw.rfind(b"PK\x05\x06")
    assert eocd_pos != -1
    cd_offset = struct.unpack_from("<I", raw, eocd_pos + 16)[0]

    digests = _len_prefixed(_len_prefixed(b"\x00" * 8))
    certs = _len_prefixed(_len_prefixed(cert_der))
    signed_data = digests + certs + _len_prefixed(b"")
    signer = _len_prefixed(signed_data) + _len_prefixed(b"") + _len_prefixed(b"")
    signers = _len_prefixed(_len_prefixed(signer))

    pair_id = 0x7109871A
    pair_body = struct.pack("<I", pair_id) + signers
    pair = struct.pack("<Q", len(pair_body)) + pair_body

    block_size = len(pair) + 24
    sig_block = (
        struct.pack("<Q", block_size)
        + pair
        + struct.pack("<Q", block_size)
        + b"APK Sig Block 42"
    )

    new_cd_offset = cd_offset + len(sig_block)
    new_eocd = (
        raw[eocd_pos : eocd_pos + 16]
        + struct.pack("<I", new_cd_offset)
        + raw[eocd_pos + 20 :]
    )
    new_raw = raw[:cd_offset] + sig_block + raw[cd_offset:eocd_pos] + new_eocd
    apk_path.write_bytes(new_raw)


def _make_patched_entry(
    pkg: str,
    ver: str,
    vc: int,
    apk_path: Path,
    patches: list[str],
    sha256: str = "a" * 64,
    clean_name: str = "Test App",
) -> dict:
    return {
        "metadata": {"time": "2026-11-26 12:00:00", "time_ms": 1795690800000},
        "package": {
            "clean_name": clean_name,
            "source_package_name": pkg,
            "patched_package_name": pkg,
            "patched_version_name": ver,
            "source_version_code": vc,
            "patched_version_code": vc,
            "arch": "arm64-v8a",
            "min_sdk": 26,
            "target_sdk": 35,
        },
        "file": {
            "file_name": apk_path.name,
            "location": str(apk_path),
            "size_bytes": 10485760,
            "file_size": "10.00 MB",
            "sha256": sha256,
        },
        "patch": {
            "applied_patches": {p: {"repo": "MorpheApp"} for p in patches},
            "repos": ["https://github.com/MorpheApp/morphe-patches"],
            "morphe_desktop_version": "2.3.0",
        },
    }


class TestGitHubRelease(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.state_dir = self.tmp / "tools" / "automorph-data" / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.tmp / "tools" / "automorph-data" / "config.yaml"
        self.patched_json = self.state_dir / "patched.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_1_extract_apk_cert_sha256(self) -> None:
        apk_path = self.tmp / "signed.apk"
        fake_cert = b"FAKE-X509-DER-CERTIFICATE-BYTES-123456"
        _build_signed_apk(apk_path, fake_cert)

        expected = hashlib.sha256(fake_cert).hexdigest().lower()
        actual = github_release._extract_apk_cert_sha256(apk_path)
        self.assertEqual(actual, expected)

    def test_2_signing_cert_mismatch_guard(self) -> None:
        apk_v1 = self.tmp / "app_v1.apk"
        apk_v2 = self.tmp / "app_v2.apk"
        cert_a = b"CERT-A-DER-BYTES"
        cert_b = b"CERT-B-DER-BYTES"
        _build_signed_apk(apk_v1, cert_a)
        _build_signed_apk(apk_v2, cert_b)

        release_state = {
            "com.example.app": {
                "1.0.0": {
                    "sha256": "1" * 64,
                    "cert_sha256": hashlib.sha256(cert_a).hexdigest().lower(),
                    "version_name": "1.0.0",
                    "applied_patches": ["Patch A"],
                    "tag": "test-app-v1.0.0",
                    "published_at": "2026-11-25T10:00:00+00:00",
                }
            }
        }
        entry_v2 = _make_patched_entry("com.example.app", "2.0.0", 200, apk_v2, ["Patch A"], sha256="2" * 64)

        mismatches: list[dict] = []
        with patch.object(github_release, "_upsert_release_and_upload") as mock_upload:
            res = github_release.publish_package(
                package_name="com.example.app",
                version_name="2.0.0",
                version_entry=entry_v2,
                repo="user/builds",
                token="tok",
                release_state=release_state,
                allow_cert_change=False,
                cert_mismatches=mismatches,
            )
            self.assertFalse(res)
            self.assertEqual(len(mismatches), 1)
            mock_upload.assert_not_called()

            mock_upload.return_value = (99, "https://github.com/user/builds/releases/tag/test-app-v2.0.0")
            res_allowed = github_release.publish_package(
                package_name="com.example.app",
                version_name="2.0.0",
                version_entry=entry_v2,
                repo="user/builds",
                token="tok",
                release_state=release_state,
                allow_cert_change=True,
                cert_mismatches=mismatches,
            )
            self.assertIsInstance(res_allowed, dict)
            mock_upload.assert_called_once()

    def test_3_slug_resolution_collision_and_obtainium_regex(self) -> None:
        dummy_apk = self.tmp / "dummy.apk"
        patched = {
            "com.zhiliaoapp.musically": {
                "44.6.3": _make_patched_entry("com.zhiliaoapp.musically", "44.6.3", 440, dummy_apk, ["P1"], clean_name="TikTok"),
            },
            "com.dup.one": {
                "1.0.0": _make_patched_entry("com.dup.one", "1.0.0", 100, dummy_apk, ["P1"], clean_name="Dup App!"),
            },
            "com.dup.two": {
                "2.0.0": _make_patched_entry("com.dup.two", "2.0.0", 200, dummy_apk, ["P1"], clean_name="Dup App!"),
            },
        }
        slugs = github_release._resolve_app_slugs(patched)
        self.assertEqual(slugs["com.zhiliaoapp.musically"], "tiktok")
        self.assertEqual(slugs["com.dup.one"], "com-dup-one")
        self.assertEqual(slugs["com.dup.two"], "com-dup-two")

        self.config_path.write_text(
            "packages:\n"
            "  - package_name: com.zhiliaoapp.musically\n"
            "  - package_name: com.dup.one\n"
            "  # - package_name: com.dup.two\n",
            encoding="utf-8",
        )
        self.patched_json.write_text(json.dumps(patched), encoding="utf-8")

        with patch.dict(os.environ, {"GITHUB_RELEASE_EXCLUDE": "com.dup.one"}):
            out = github_release.build_obtainium_github_export(
                self.state_dir, self.patched_json, "user/builds", project_root=self.tmp
            )
        self.assertIsNotNone(out)
        data = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(len(data["apps"]), 1)
        app_entry = data["apps"][0]
        self.assertEqual(app_entry["author"], "user")
        settings = json.loads(app_entry["additionalSettings"])
        self.assertFalse(settings["verifyLatestTag"])
        self.assertFalse(settings["releaseTitleAsVersion"])
        self.assertTrue(settings["versionDetection"])
        self.assertTrue(settings["autoApkFilterByArch"])
        self.assertEqual(settings["filterReleaseTitlesByRegEx"], "^TikTok v")
        self.assertNotIn("filterReleasesByRegEx", settings)
        self.assertEqual(settings["updateHealthFilteredReleases"], "off")
        self.assertEqual(app_entry["id"], "com.zhiliaoapp.musically")
        self.assertEqual(app_entry["name"], "TikTok")
        self.assertEqual(settings["appName"], "TikTok")
        self.assertEqual(app_entry["latestVersion"], "44.6.3")
        self.assertEqual(settings["apkFilterRegEx"], r"^tiktok-.*\.apk$")
        deeplink = github_release._build_obtainium_deeplink(app_entry)
        parsed_link = urlparse(deeplink)
        self.assertEqual(parsed_link.scheme, "https")
        self.assertEqual(parsed_link.netloc, "apps.obtainium.imranr.dev")
        self.assertEqual(parsed_link.path, "/redirect")
        redirect_uri = parse_qs(parsed_link.query).get("r", [""])[0]
        self.assertTrue(redirect_uri.startswith("obtainium://app/"))
        imported_entry = json.loads(unquote(redirect_uri.removeprefix("obtainium://app/")))
        self.assertEqual(imported_entry, app_entry)

    def test_obtainium_names_and_filters_preserve_release_identity(self) -> None:
        cases = [
            (
                "com.poncle.vampiresurvivors",
                "com.poncle.vampiresurvivors",
                "com-poncle-vampiresurvivors",
                "Vampire Survivors",
                "1.16.111",
                r"^com\.poncle\.vampiresurvivors v",
            ),
            (
                "com.yazio.android",
                "com.yazio.android",
                "com-yazio-android",
                "YAZIO",
                "26.47.2",
                r"^com\.yazio\.android v",
            ),
            (
                "com.alibaba.aliexpresshd",
                "com.alibaba.aliexpresshd",
                "com-alibaba-aliexpresshd",
                "AliExpress",
                "8.180.1",
                r"^com\.alibaba\.aliexpresshd v",
            ),
            (
                "ginlemon.flowerfree",
                "ginlemon.flowerfree",
                "ginlemon-flowerfree",
                "Smart Launcher",
                "6.6 build 029",
                r"^ginlemon\.flowerfree v",
            ),
            (
                "com.spotify.music",
                "Spotify",
                "spotify",
                "Spotify",
                "9.2.4.2644",
                r"^Spotify v",
            ),
            (
                "com.zhiliaoapp.musically",
                "TikTok",
                "tiktok",
                "TikTok",
                "48.1.3",
                r"^TikTok v",
            ),
        ]

        for (
            package_name,
            title_name,
            slug,
            display_name,
            version,
            title_filter,
        ) in cases:
            with self.subTest(package_name=package_name):
                entry = github_release._build_obtainium_app_entry(
                    patched_package_name=package_name,
                    clean_name=title_name,
                    slug=slug,
                    latest_version=version,
                    repo="user/builds",
                )
                settings = json.loads(entry["additionalSettings"])

                self.assertEqual(entry["id"], package_name)
                self.assertEqual(entry["name"], display_name)
                self.assertEqual(settings["appName"], display_name)
                self.assertEqual(entry["latestVersion"], version)
                self.assertEqual(settings["filterReleaseTitlesByRegEx"], title_filter)
                self.assertNotIn("filterReleasesByRegEx", settings)
                self.assertEqual(settings["updateHealthFilteredReleases"], "off")
                self.assertEqual(settings["apkFilterRegEx"], rf"^{re.escape(slug)}-.*\.apk$")

                title_pattern = re.compile(settings["filterReleaseTitlesByRegEx"])
                self.assertRegex(f"{title_name} v{version} (arm64-v8a)", title_pattern)
                if title_name != "TikTok":
                    self.assertNotRegex("TikTok v48.1.3 (arm64-v8a)", title_pattern)
                else:
                    self.assertNotRegex("Spotify v9.2.4.2644 (arm64-v8a)", title_pattern)

    def test_3a_unchanged_apk_refreshes_obtainium_release_link_without_reupload(self) -> None:
        apk_path = self.tmp / "unchanged.apk"
        apk_path.write_bytes(b"existing patched APK")
        version_entry = _make_patched_entry(
            "com.example.app", "1.2.3", 123, apk_path, ["Patch A"], clean_name="Example App"
        )
        existing_tag = "example-app-v1.2.3"
        release_state = {
            "com.example.app": {
                "1.2.3": {
                    "sha256": version_entry["file"]["sha256"],
                    "slug": "example-app",
                    "tag": existing_tag,
                    "release_id": 42,
                }
            }
        }
        old_url = "https://apps.obtainium.imranr.dev/redirect.html?r=obtainium://app/%7B%7D"
        old_body = f"**[📲 Add to Obtainium]({old_url})** · **[⬇ Download APK](https://example.test/app.apk)**"
        get_response = MagicMock(status_code=200)
        get_response.json.return_value = {"id": 42, "body": old_body}
        patch_response = MagicMock(status_code=200)

        with (
            patch("github_release._inspect_apk_manifest", return_value={"package_name": "com.example.app"}),
            patch("github_release.requests.get", return_value=get_response) as mock_get,
            patch("github_release.requests.patch", return_value=patch_response) as mock_patch,
            patch("github_release.requests.post") as mock_post,
        ):
            result = github_release.publish_package(
                package_name="com.example.app",
                version_name="1.2.3",
                version_entry=version_entry,
                repo="user/builds",
                token="token",
                release_state=release_state,
                slug="example-app",
                project_root=self.tmp,
                state_dir=self.state_dir,
            )

        self.assertFalse(result)
        mock_get.assert_called_once()
        mock_patch.assert_called_once()
        mock_post.assert_not_called()
        update_payload = mock_patch.call_args.kwargs["json"]
        self.assertIn("https://apps.obtainium.imranr.dev/redirect?r=obtainium://app/", update_payload["body"])
        self.assertNotIn("redirect.html", update_payload["body"])
        self.assertIn("https://example.test/app.apk", update_payload["body"])


    def test_4_prune_matches_slug_and_legacy_package_tags(self) -> None:
        mock_releases = [
            {"id": 1, "tag_name": "tiktok-v44.6.3", "created_at": "2026-11-26T12:00:00Z"},
            {"id": 2, "tag_name": "tiktok-v44.5.0", "created_at": "2026-11-25T12:00:00Z"},
            {"id": 3, "tag_name": "com.zhiliaoapp.musically-v44.4.0", "created_at": "2026-11-24T12:00:00Z"},
            {"id": 4, "tag_name": "automorph-config", "created_at": "2026-11-23T12:00:00Z"},
        ]
        get_resp = MagicMock(status_code=200)
        get_resp.json.return_value = mock_releases
        del_resp = MagicMock(status_code=204)

        release_state = {
            "com.zhiliaoapp.musically": {
                "44.6.3": {"tag": "tiktok-v44.6.3"},
                "44.5.0": {"tag": "tiktok-v44.5.0"},
                "44.4.0": {"tag": "com.zhiliaoapp.musically-v44.4.0"},
            }
        }
        with patch("github_release.requests.get", return_value=get_resp), \
             patch("github_release.requests.delete", return_value=del_resp):
            deleted = github_release.prune_old_releases(
                "com.zhiliaoapp.musically",
                "user/builds",
                "tok",
                keep=2,
                release_state=release_state,
                slug="tiktok",
            )
        self.assertEqual(deleted, ["com.zhiliaoapp.musically-v44.4.0"])
        self.assertNotIn("44.4.0", release_state["com.zhiliaoapp.musically"])
        self.assertIn("44.6.3", release_state["com.zhiliaoapp.musically"])

    def test_5_rich_readme_dashboard_and_skip(self) -> None:
        self.config_path.write_text("packages:\n  - package_name: com.zhiliaoapp.musically\n", encoding="utf-8")
        dummy_apk = self.tmp / "dummy.apk"
        self.patched_json.write_text(
            json.dumps({
                "com.zhiliaoapp.musically": {
                    "44.6.3": _make_patched_entry(
                        "com.zhiliaoapp.musically",
                        "44.6.3",
                        440603,
                        dummy_apk,
                        ["Remove ads", "Spoof client"],
                        clean_name="TikTok",
                    )
                }
            }),
            encoding="utf-8",
        )
        release_state = {
            "com.zhiliaoapp.musically": {
                "44.6.3": {
                    "slug": "tiktok",
                    "version_name": "44.6.3",
                    "sha256": "a" * 64,
                    "cert_sha256": "b" * 64,
                    "applied_patches": ["Remove ads", "Spoof client"],
                    "tag": "tiktok-v44.6.3",
                    "asset_name": "tiktok-44.6.3-arm64-v8a-morphe.apk",
                    "published_at": "2026-11-26T12:00:00+00:00",
                }
            }
        }
        get_resp = MagicMock(status_code=200)
        get_resp.json.return_value = {"sha": "oldreadme", "content": ""}
        put_resp = MagicMock(status_code=200)

        with patch.dict(os.environ, {"GITHUB_RELEASE_UPDATE_README": "true"}), \
             patch("github_release.requests.get", return_value=get_resp), \
             patch("github_release.requests.put", return_value=put_resp) as mock_put:
            updated = github_release.publish_repo_readme(
                self.state_dir, self.patched_json, release_state, "user/builds", "tok", project_root=self.tmp
            )
            self.assertTrue(updated)
            put_json = mock_put.call_args.kwargs["json"]
            decoded = base64.b64decode(put_json["content"]).decode("utf-8")
            self.assertIn("| App | Version | Size | Android SDK | Patches | Updated (UTC) | Links |", decoded)
            self.assertIn("img.shields.io/badge/Active_Apps-1", decoded)
            self.assertIn("> [!TIP]", decoded)
            self.assertIn("API 26–35", decoded)
            self.assertIn("| **TikTok** (`tiktok`) | `v44.6.3` | 10.00 MB | API 26–35 | 2 | 2026-11-26 |", decoded)
            self.assertIn("https://apps.obtainium.imranr.dev/redirect?r=", decoded)
            self.assertEqual(decoded.count("https://apps.obtainium.imranr.dev/redirect?r="), 1)
            self.assertIn("confirm the imported app list", decoded)
            self.assertNotIn("1-Click Obtainium", decoded)
            self.assertIn("<details><summary><strong>TikTok</strong>", decoded)
            self.assertIn("| **Source Package** | `com.zhiliaoapp.musically` |", decoded)
            self.assertIn("- Remove ads", decoded)

            updated_again = github_release.publish_repo_readme(
                self.state_dir, self.patched_json, release_state, "user/builds", "tok", project_root=self.tmp
            )
            self.assertFalse(updated_again)
            self.assertEqual(mock_put.call_count, 1)

    def test_6_changelog_cap_and_catalog_sha_skip(self) -> None:
        old_sections = "\n\n".join(f"## 2026-10-{i:02d} 00:00 UTC\n\n- Old {i}" for i in range(1, 56))
        existing_changelog = "# Changelog\n\nAutomated release history for patched APKs.\n\n" + old_sections + "\n"
        get_cl_resp = MagicMock(status_code=200)
        get_cl_resp.json.return_value = {
            "sha": "clsha",
            "content": base64.b64encode(existing_changelog.encode("utf-8")).decode("ascii"),
        }
        put_cl_resp = MagicMock(status_code=200)

        published_items = [{
            "package_name": "com.zhiliaoapp.musically",
            "clean_name": "TikTok",
            "tag": "tiktok-v44.6.3",
            "asset_name": "tiktok-44.6.3-arm64-v8a-morphe.apk",
            "diff_summary": "44.5.0 -> 44.6.3; no patch changes",
        }]
        with patch.dict(os.environ, {"GITHUB_RELEASE_UPDATE_CHANGELOG": "true"}), \
             patch("github_release.requests.get", return_value=get_cl_resp), \
             patch("github_release.requests.put", return_value=put_cl_resp) as mock_put_cl:
            changed = github_release.publish_repo_changelog(published_items, "user/builds", "tok")
            self.assertTrue(changed)
            cl_content = base64.b64decode(mock_put_cl.call_args.kwargs["json"]["content"]).decode("utf-8")
            section_count = sum(1 for line in cl_content.splitlines() if line.startswith("## "))
            self.assertEqual(section_count, 50)
            self.assertIn("**TikTok** (`tiktok-v44.6.3`)", cl_content)

        # catalog.json generation + SHA skip
        self.config_path.write_text("packages:\n  - package_name: com.zhiliaoapp.musically\n", encoding="utf-8")
        dummy_apk = self.tmp / "dummy.apk"
        self.patched_json.write_text(
            json.dumps({
                "com.zhiliaoapp.musically": {
                    "44.6.3": _make_patched_entry("com.zhiliaoapp.musically", "44.6.3", 440603, dummy_apk, ["P1"], clean_name="TikTok")
                }
            }),
            encoding="utf-8",
        )
        release_state = {
            "com.zhiliaoapp.musically": {
                "44.6.3": {
                    "slug": "tiktok",
                    "version_name": "44.6.3",
                    "sha256": "a" * 64,
                    "cert_sha256": "b" * 64,
                    "applied_patches": ["P1"],
                    "tag": "tiktok-v44.6.3",
                    "asset_name": "tiktok-44.6.3-arm64-v8a-morphe.apk",
                    "published_at": "2026-11-26T12:00:00+00:00",
                }
            }
        }
        get_cat_resp = MagicMock(status_code=404)
        put_cat_resp = MagicMock(status_code=201)
        with patch.dict(os.environ, {"GITHUB_RELEASE_UPDATE_CATALOG": "true"}), \
             patch("github_release.requests.get", return_value=get_cat_resp), \
             patch("github_release.requests.put", return_value=put_cat_resp) as mock_put_cat:
            cat_updated = github_release.publish_repo_catalog(
                self.state_dir, self.patched_json, release_state, "user/builds", "tok", project_root=self.tmp
            )
            self.assertTrue(cat_updated)
            cat_json = json.loads(base64.b64decode(mock_put_cat.call_args.kwargs["json"]["content"]).decode("utf-8"))
            self.assertEqual(cat_json["apps"][0]["slug"], "tiktok")
            self.assertEqual(cat_json["apps"][0]["patch_count"], 1)
            self.assertTrue(cat_json["apps"][0]["obtainium_add_url"].startswith("https://apps.obtainium.imranr.dev/redirect?r="))

            cat_again = github_release.publish_repo_catalog(
                self.state_dir, self.patched_json, release_state, "user/builds", "tok", project_root=self.tmp
            )
            self.assertFalse(cat_again)
            self.assertEqual(mock_put_cat.call_count, 1)

    def test_7_apprise_notifications_are_structured_and_accessible(self) -> None:
        mock_apprise_mod = MagicMock()
        mock_apobj = MagicMock()
        mock_apprise_mod.Apprise.return_value = mock_apobj
        mock_apprise_mod.NotifyFormat.MARKDOWN = "markdown"
        mock_apprise_mod.NotifyType.SUCCESS = "success"
        mock_apprise_mod.NotifyType.FAILURE = "failure"

        item1 = {
            "package_name": "com.a",
            "clean_name": "TikTok",
            "version_name": "44.6.3",
            "tag": "tiktok-v44.6.3",
            "version_transition": "44.5.0 -> 44.6.3",
            "patch_diff_short": "+1 / -0 patches",
            "diff_summary": "44.5.0 -> 44.6.3; +1 patch(es)",
        }
        item2 = {
            "package_name": "com.b",
            "clean_name": "YouTube",
            "version_name": "21.30.216",
            "tag": "youtube-v21.30.216",
            "version_transition": "Initial release (v21.30.216)",
            "patch_diff_short": "10 patches",
            "diff_summary": "Initial release (v21.30.216)",
        }

        with patch.object(github_release, "apprise", mock_apprise_mod), \
             patch.dict(os.environ, {"APPRISE_URL": "ntfy://topic1", "APPRISE_NOTIFY_ON_FAILURE": "true"}):
            github_release.send_apprise_notification([item1], "user/builds")
            github_release.send_apprise_notification([item1, item2], "user/builds")
            github_release.send_apprise_failure_notification(
                {"com.fail": {"target_versions": [("1.0", False)], "attempts": [{"stage": "DL", "reason": "404"}]}},
                [],
                "user/builds",
            )
            github_release.send_apprise_failure_notification(
                {"com.fail": {"target_versions": [("1.0", False)], "attempts": [{"stage": "DL", "reason": "404"}]}},
                [{"package_name": "com.cert", "clean_name": "CertApp", "version_name": "2.0", "old_cert": "aaa", "new_cert": "bbb"}],
                "user/builds",
            )

        calls = mock_apobj.notify.call_args_list
        self.assertEqual(len(calls), 4)

        # Success notifications expose clear counts, headings and descriptive links.
        self.assertEqual(calls[0].kwargs["title"], "AutoMorph: 1 GitHub release published")
        self.assertEqual(calls[0].kwargs["body_format"], "markdown")
        self.assertEqual(calls[0].kwargs["notify_type"], "success")
        self.assertIn("## GitHub releases published", calls[0].kwargs["body"])
        self.assertIn("**Published:** 1 app(s)", calls[0].kwargs["body"])
        self.assertIn("[Open GitHub release for TikTok](<https://github.com/user/builds/releases/tag/tiktok-v44.6.3>)", calls[0].kwargs["body"])
        self.assertIn("[Open user/builds](<https://github.com/user/builds>)", calls[0].kwargs["body"])
        self.assertIn("version 44.6.3", calls[0].kwargs["body"])

        self.assertEqual(calls[1].kwargs["title"], "AutoMorph: 2 GitHub releases published")
        self.assertIn("**Published:** 2 app(s)", calls[1].kwargs["body"])
        self.assertIn("1. **TikTok**", calls[1].kwargs["body"])
        self.assertIn("2. **YouTube**", calls[1].kwargs["body"])
        self.assertIn("tiktok-v44.6.3", calls[1].kwargs["body"])

        # Failures are categorized and use the failure notification type.
        self.assertEqual(calls[2].kwargs["title"], "AutoMorph: 1 build issue")
        self.assertEqual(calls[2].kwargs["notify_type"], "failure")
        self.assertIn("### Failed builds", calls[2].kwargs["body"])
        self.assertIn("Stage: DL", calls[2].kwargs["body"])
        self.assertIn("Reason: 404", calls[2].kwargs["body"])

        self.assertEqual(calls[3].kwargs["title"], "AutoMorph: 2 build issues")
        self.assertIn("**Build failures:** 1", calls[3].kwargs["body"])
        self.assertIn("**Signing certificate alerts:** 1", calls[3].kwargs["body"])
        self.assertIn("### Signing certificate alerts", calls[3].kwargs["body"])
        self.assertIn("Previous certificate: aaa", calls[3].kwargs["body"])
        self.assertIn("Upload blocked to protect update/signature compatibility.", calls[3].kwargs["body"])

        self.assertEqual(github_release._markdown_escape("Smart_Launcher"), r"Smart\_Launcher")

    def test_8_hook_signature_compile_and_yaml_validation(self) -> None:
        sig = inspect.signature(github_release.main)
        self.assertIn("patch_failures", sig.parameters)

        main_src = (SCRIPTS_DIR / "main.py").read_text(encoding="utf-8")
        tree = ast.parse(main_src)
        hook_calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "github_release"
            and node.func.attr == "main"
        ]
        self.assertEqual(len(hook_calls), 1)
        self.assertIn("patch_failures", {kw.arg for kw in hook_calls[0].keywords})

        pycache_dir = self.tmp / "pycache"
        for py_file in (SCRIPTS_DIR / "github_release.py", SCRIPTS_DIR / "main.py", Path(__file__)):
            cfile = pycache_dir / f"{py_file.stem}.pyc"
            cfile.parent.mkdir(parents=True, exist_ok=True)
            py_compile.compile(str(py_file), cfile=str(cfile), doraise=True)

        for yml_rel in ("default_compose.yaml", ".github/workflows/upstream-sync.yaml", ".github/workflows/docker-publish.yaml", ".github/workflows/ci.yaml"):
            parsed = yaml.safe_load((REPO_ROOT / yml_rel).read_text(encoding="utf-8"))
            self.assertIsInstance(parsed, dict)

    def test_9_same_version_rebuild_patches_release_body(self) -> None:
        apk_path = self.tmp / "tiktok.apk"
        apk_path.write_bytes(b"APKDATA")

        get_resp = MagicMock(status_code=200)
        get_resp.json.return_value = {
            "id": 777,
            "html_url": "https://github.com/user/builds/releases/tag/tiktok-v44.6.3",
            "assets": [{"id": 555, "name": "tiktok-44.6.3-arm64-v8a-morphe.apk"}],
        }
        del_resp = MagicMock(status_code=204)
        patch_resp = MagicMock(status_code=200)
        post_resp = MagicMock(status_code=201)
        post_resp.json.return_value = {"id": 888}

        with patch("github_release.requests.get", return_value=get_resp), \
             patch("github_release.requests.delete", return_value=del_resp) as mock_del, \
             patch("github_release.requests.patch", return_value=patch_resp) as mock_patch, \
             patch("github_release.requests.post", return_value=post_resp) as mock_post:
            rel_id, rel_url = github_release._upsert_release_and_upload(
                repo="user/builds",
                token="tok",
                tag="tiktok-v44.6.3",
                title="TikTok v44.6.3 (arm64-v8a)",
                body="#### What Changed\n- **Version:** Rebuild of v44.6.3\n  - `+ New patch`",
                asset_path=apk_path,
                asset_name="tiktok-44.6.3-arm64-v8a-morphe.apk",
                content_type="application/vnd.android.package-archive",
            )

        self.assertEqual(rel_id, 777)
        self.assertIn("tiktok-v44.6.3", rel_url)
        mock_del.assert_called_once()
        self.assertEqual(mock_patch.call_count, 3)
        release_patch = mock_patch.call_args_list[0].kwargs["json"]
        old_asset_patch = mock_patch.call_args_list[1].kwargs["json"]
        new_asset_patch = mock_patch.call_args_list[2].kwargs["json"]
        self.assertIn("Rebuild of v44.6.3", release_patch["body"])
        self.assertIn("+ New patch", release_patch["body"])
        self.assertTrue(old_asset_patch["name"].startswith(".tiktok-44.6.3-arm64-v8a-morphe.apk.previous-"))
        self.assertEqual(new_asset_patch["name"], "tiktok-44.6.3-arm64-v8a-morphe.apk")
        mock_post.assert_called_once()

    def test_10_manager_suffixed_version_lookup(self) -> None:
        fake_axml_mod = MagicMock()
        fake_pyaxml = MagicMock()
        fake_pyaxml.axmlprinter = fake_axml_mod
        with patch.dict(sys.modules, {"pyaxmlparser": fake_pyaxml, "pyaxmlparser.axmlprinter": fake_axml_mod}):
            import importlib
            import manager
            importlib.reload(manager)

            pkg_versions = {"12.19.1": {"version_code": 312190100}}
            self.assertEqual(manager._resolve_version_entry(pkg_versions, "12.19.1-release.0")["version_code"], 312190100)
            self.assertEqual(manager._resolve_version_entry(pkg_versions, "12.19.1")["version_code"], 312190100)
            self.assertEqual(manager._resolve_version_entry({}, "12.19.1-release.0"), {})

            apk_path = self.tmp / "com.twitter.android_12.19.1-release.0_patched.apk"
            with zipfile.ZipFile(apk_path, "w") as zf:
                zf.writestr("AndroidManifest.xml", b"<manifest/>")
            opts_path = self.tmp / "opts.json"
            opts_path.write_text("[]", encoding="utf-8")
            res_path = self.tmp / "result.json"
            res_path.write_text("{}", encoding="utf-8")

            root_elem = MagicMock()
            root_elem.attrib = {
                "package": "com.twitter.android",
                "{http://schemas.android.com/apk/res/android}versionCode": "312190100",
                "{http://schemas.android.com/apk/res/android}versionName": "12.19.1",
            }
            root_elem.find.return_value = None
            fake_axml_mod.AXMLPrinter.return_value.get_xml_obj.return_value = root_elem

            p = manager.Patched(
                repo_details={},
                detailed_patch_list={"com.twitter.android": {"patch_aliases": {}}},
                base_url="http://localhost:8080",
                morphe_location=self.tmp / "morphe-2.3.0.jar",
                patched_data={},
                arch="arm64-v8a",
                enabled_patches_per_app={},
            )
            p.make_patched_data("com.twitter.android", {
                "version_name": "12.19.1-release.0",
                "repos": set(),
                "strat": 1,
                "attempt": 1,
                "options": opts_path,
                "output_dest": apk_path,
                "results_dest": res_path,
                "package": {"com.twitter.android": pkg_versions},
                "time": {"time": "2026-11-26 15:00:00", "time_ms": 1795701600000},
            })
            self.assertEqual(
                p.patched_data["com.twitter.android"]["12.19.1"]["package"]["source_version_code"],
                312190100,
            )

    def test_11_friendly_display_names_and_custom_labels(self) -> None:
        dummy_apk = self.tmp / "dummy.apk"
        patched = {
            "com.zhiliaoapp.musically": {
                "44.6.3": _make_patched_entry("com.zhiliaoapp.musically", "44.6.3", 440, dummy_apk, ["P1"], clean_name="com.zhiliaoapp.musically"),
            },
            "com.reddit.frontpage": {
                "2026.40.0": _make_patched_entry("com.reddit.frontpage", "2026.40.0", 2026, dummy_apk, ["P1"], clean_name=""),
            },
            "com.google.android.youtube": {
                "21.30.216": _make_patched_entry("com.google.android.youtube", "21.30.216", 2130, dummy_apk, ["P1"], clean_name="YouTube LG"),
            },
        }
        slugs = github_release._resolve_app_slugs(patched)
        self.assertEqual(slugs["com.zhiliaoapp.musically"], "tiktok")
        self.assertEqual(slugs["com.reddit.frontpage"], "reddit")
        self.assertEqual(slugs["com.google.android.youtube"], "youtube-lg")
        self.assertEqual(github_release._resolve_display_name("com.zhiliaoapp.musically", "com.zhiliaoapp.musically"), "TikTok")
        self.assertEqual(github_release._resolve_display_name("com.reddit.frontpage", ""), "Reddit")
        self.assertEqual(github_release._resolve_display_name("com.google.android.youtube", "YouTube LG"), "YouTube LG")

    def test_12_rollback_selects_on_disk_and_prunes_higher_release(self) -> None:
        missing_apk = self.tmp / "apps" / "patched" / "com.twitter.android" / "12.38.1-prod.01" / "com.twitter.android_12.38.1-prod.01_patched.apk"
        present_apk = self.tmp / "apps" / "patched" / "com.twitter.android" / "12.19.1-release.0" / "com.twitter.android_12.19.1-release.0_patched.apk"
        present_apk.parent.mkdir(parents=True, exist_ok=True)
        present_apk.write_bytes(b"APK")

        versions = {
            "12.38.1-prod.01": _make_patched_entry("com.twitter.android", "12.38.1-prod.01", 312380100, missing_apk, ["P1"], clean_name="X LG"),
            "12.19.1-release.0": _make_patched_entry("com.twitter.android", "12.19.1-release.0", 312190100, present_apk, ["P1"], clean_name="X LG"),
        }
        selected = github_release._select_active_version_entry(versions, package_name="com.twitter.android", project_root=self.tmp)
        self.assertEqual(selected, "12.19.1-release.0")

        mock_releases = [
            {"id": 10, "tag_name": "x-lg-v12.38.1-prod.01", "created_at": "2026-11-26T12:00:00Z"},
            {"id": 11, "tag_name": "x-lg-v12.19.1-release.0", "created_at": "2026-11-25T12:00:00Z"},
        ]
        get_resp = MagicMock(status_code=200)
        get_resp.json.return_value = mock_releases
        del_resp = MagicMock(status_code=204)

        release_state = {
            "com.twitter.android": {
                "12.38.1-prod.01": {"tag": "x-lg-v12.38.1-prod.01"},
                "12.19.1-release.0": {"tag": "x-lg-v12.19.1-release.0"},
            }
        }
        with patch("github_release.requests.get", return_value=get_resp), \
             patch("github_release.requests.delete", return_value=del_resp):
            deleted = github_release.prune_old_releases(
                "com.twitter.android",
                "user/builds",
                "tok",
                keep=1,
                release_state=release_state,
                slug="x-lg",
                active_version="12.19.1-release.0",
            )
        self.assertEqual(deleted, ["x-lg-v12.38.1-prod.01"])
        self.assertNotIn("12.38.1-prod.01", release_state["com.twitter.android"])
        self.assertIn("12.19.1-release.0", release_state["com.twitter.android"])

    def test_13_inspect_apk_manifest_axml_and_obtainium_id(self) -> None:
        def _build_binary_axml(pkg: str, vc: int, vn: str, label: str, min_sdk: int, target_sdk: int) -> bytes:
            strings = [
                "manifest", "package", "versionCode", "versionName",
                "uses-sdk", "minSdkVersion", "targetSdkVersion",
                "application", "label",
                pkg, vn, label,
            ]
            idx = {s: i for i, s in enumerate(strings)}

            pool_bytes = bytearray()
            offsets = []
            for s in strings:
                offsets.append(len(pool_bytes))
                enc = s.encode("utf-8")
                pool_bytes.extend(bytes([len(s), len(enc)]) + enc + b"\x00")
            while len(pool_bytes) % 4 != 0:
                pool_bytes.append(0)

            sp_hdr_size = 28
            strings_start = sp_hdr_size + len(strings) * 4
            sp_size = strings_start + len(pool_bytes)
            sp_chunk = (
                struct.pack("<HHI", 0x0001, sp_hdr_size, sp_size)
                + struct.pack("<IIIII", len(strings), 0, 0x100, strings_start, 0)
                + b"".join(struct.pack("<I", o) for o in offsets)
                + bytes(pool_bytes)
            )

            def _start_elem(name: str, attrs: list[tuple[str, int, int, int]]) -> bytes:
                body = struct.pack("<iiHHH", -1, idx[name], 20, 20, len(attrs)) + struct.pack("<HHH", 0, 0, 0)
                for a_name, raw_idx, tv_type, tv_data in attrs:
                    body += struct.pack("<iiiHBBi", -1, idx[a_name], raw_idx, 8, 0, tv_type, tv_data)
                chunk_size = 16 + len(body)
                return struct.pack("<HHIII", 0x0102, 16, chunk_size, 1, 0xFFFFFFFF & -1) + body

            chunks = (
                sp_chunk
                + _start_elem("manifest", [
                    ("package", idx[pkg], 0x03, idx[pkg]),
                    ("versionCode", -1, 0x10, vc),
                    ("versionName", idx[vn], 0x03, idx[vn]),
                ])
                + _start_elem("uses-sdk", [
                    ("minSdkVersion", -1, 0x10, min_sdk),
                    ("targetSdkVersion", -1, 0x10, target_sdk),
                ])
                + _start_elem("application", [
                    ("label", idx[label], 0x03, idx[label]),
                ])
            )
            return struct.pack("<HHI", 0x0003, 8, 8 + len(chunks)) + chunks

        apk_path = self.tmp / "apps" / "patched" / "com.twitter.android" / "12.19.1-release.0" / "com.twitter.android_12.19.1-release.0_patched.apk"
        apk_path.parent.mkdir(parents=True, exist_ok=True)
        axml_bytes = _build_binary_axml("com.lg.android.piko", 312190100, "12.19.1", "X LG", 26, 35)
        with zipfile.ZipFile(apk_path, "w") as zf:
            zf.writestr("AndroidManifest.xml", axml_bytes)

        with patch("github_release.shutil.which", return_value=None):
            inspected = github_release._inspect_apk_manifest(apk_path)

        self.assertEqual(inspected["package_name"], "com.lg.android.piko")
        self.assertEqual(inspected["version_code"], 312190100)
        self.assertEqual(inspected["version_name"], "12.19.1")
        self.assertEqual(inspected["min_sdk"], 26)
        self.assertEqual(inspected["target_sdk"], 35)
        self.assertEqual(inspected["application_label"], "X LG")

        # Even if patched.json has stale source package ID as patched_package_name,
        # Obtainium export and deep-link must use inspected com.lg.android.piko.
        self.config_path.write_text("packages:\n  - package_name: com.twitter.android\n", encoding="utf-8")
        stale_entry = _make_patched_entry(
            "com.twitter.android", "12.19.1-release.0", 312190100, apk_path, ["Piko"], clean_name="X LG"
        )
        self.patched_json.write_text(
            json.dumps({"com.twitter.android": {"12.19.1-release.0": stale_entry}}),
            encoding="utf-8",
        )
        with patch("github_release.shutil.which", return_value=None):
            out = github_release.build_obtainium_github_export(
                self.state_dir, self.patched_json, "user/builds", project_root=self.tmp
            )
        self.assertIsNotNone(out)
        data = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(data["apps"][0]["id"], "com.lg.android.piko")
        deeplink = github_release._build_obtainium_deeplink(data["apps"][0])
        self.assertTrue(deeplink.startswith("https://apps.obtainium.imranr.dev/redirect?r="))
        self.assertIn("com.lg.android.piko", deeplink)

        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(github_release._parse_keep_env(), 1)

    def test_14_release_card_and_config_release_body(self) -> None:
        dummy_apk = self.tmp / "x-lg.apk"
        entry = _make_patched_entry(
            "com.twitter.android",
            "12.19.1-release.0",
            312190100,
            dummy_apk,
            ["Hide ads", "Piko settings"],
            sha256="c" * 64,
            clean_name="X LG",
        )
        diff_info = {
            "version_transition": "12.19.0 -> 12.19.1-release.0",
            "added_patches": ["Piko settings"],
            "removed_patches": ["Old patch"],
            "is_initial": False,
            "patch_diff_short": "+1 / -1 patches",
            "summary": "12.19.0 -> 12.19.1-release.0; +1 / -1 patch(es)",
        }
        body = github_release._build_release_body(
            package_name="com.twitter.android",
            version_name="12.19.1-release.0",
            version_entry=entry,
            diff_info=diff_info,
            cert_sha256="d" * 64,
            patched_package_name="com.lg.android.piko",
            slug="x-lg",
            repo="user/builds",
            tag="x-lg-v12.19.1-release.0",
            asset_name="x-lg-12.19.1-release.0-arm64-v8a-morphe.apk",
        )
        self.assertIn("https://img.shields.io/badge/Version-", body)
        self.assertIn("style=flat-square", body)
        self.assertIn("https://img.shields.io/badge/Package%20ID-com.lg.android.piko-6366F1?style=flat-square", body)
        self.assertIn("[📲 Add to Obtainium](https://apps.obtainium.imranr.dev/redirect?r=", body)
        self.assertIn("com.lg.android.piko", body)
        self.assertIn("> [!NOTE]", body)
        self.assertIn("**+1 added, -1 removed**", body)
        self.assertIn("`+ Piko settings`, `- Old patch`", body)
        self.assertIn("*(source: `com.twitter.android`)*", body)
        self.assertIn("<details><summary><strong>🧩 Applied Patches (2)</strong></summary>", body)
        self.assertIn("<details><summary><strong>🔐 Checksums &amp; Signing Certificate</strong></summary>", body)
        self.assertIn("sha256sum x-lg-12.19.1-release.0-arm64-v8a-morphe.apk", body)

        export_path = self.state_dir / "obtainium-github-export.json"
        export_path.write_text(
            json.dumps({
                "schemaVersion": 2,
                "apps": [
                    github_release._build_obtainium_app_entry(
                        "com.lg.android.piko", "X LG", "x-lg", "12.19.1-release.0", "user/builds"
                    )
                ],
            }),
            encoding="utf-8",
        )
        with patch.object(github_release, "_upsert_release_and_upload", return_value=(42, "https://github.com/user/builds/releases/tag/automorph-config")) as mock_up:
            github_release.publish_obtainium_config_release(export_path, "user/builds", "tok", release_state={})
        cfg_body = mock_up.call_args.kwargs["body"]
        self.assertIn("img.shields.io/badge/Active%20Apps-1-20cfce?style=flat-square", cfg_body)
        self.assertIn("Obtainium%20v1.x%20Export", cfg_body)
        expected_title_filter = f"^{re.escape('X LG')} v"
        self.assertIn(
            f"| **X LG** | `com.lg.android.piko` | `{expected_title_filter}` |",
            cfg_body,
        )

    def test_15_state_dir_apks_discovery_and_stale_prefix_rewrite(self) -> None:
        # Simulate container where patched.json has stale /automorph/apps/patched/...
        # locations, rolled-back 12.38.1-prod.01 was deleted from disk, and the real
        # active APK lives in state_dir.parent / "apks" / package / version.
        apks_root = self.state_dir.parent / "apks"
        active_apk = apks_root / "com.twitter.android" / "12.19.1-release.0" / "com.twitter.android_12.19.1-release.0_patched.apk"
        active_apk.parent.mkdir(parents=True, exist_ok=True)
        active_apk.write_bytes(b"FAKE-APK-BYTES")

        stale_missing = Path("/automorph/apps/patched/com.twitter.android/12.38.1-prod.01/com.twitter.android_12.38.1-prod.01_patched.apk")
        stale_active = Path("/automorph/apps/patched/com.twitter.android/12.19.1-release.0/com.twitter.android_12.19.1-release.0_patched.apk")

        versions = {
            "12.38.1-prod.01": _make_patched_entry("com.twitter.android", "12.38.1-prod.01", 312380100, stale_missing, ["P1"], sha256="1" * 64, clean_name="X LG"),
            "12.19.1-release.0": _make_patched_entry("com.twitter.android", "12.19.1-release.0", 312190100, stale_active, ["P1"], sha256="2" * 64, clean_name="X LG"),
        }

        selected = github_release._select_active_version_entry(
            versions,
            package_name="com.twitter.android",
            project_root=self.tmp,
            state_dir=self.state_dir,
        )
        self.assertEqual(selected, "12.19.1-release.0")

        resolved = github_release._resolve_apk_path(
            versions["12.19.1-release.0"],
            package_name="com.twitter.android",
            version_name="12.19.1-release.0",
            project_root=self.tmp,
            state_dir=self.state_dir,
        )
        self.assertEqual(resolved, active_apk)

        with patch.object(github_release, "_upsert_release_and_upload", return_value=(101, "https://github.com/user/builds/releases/tag/x-lg-v12.19.1-release.0")) as mock_up:
            res = github_release.publish_package(
                package_name="com.twitter.android",
                version_name="12.19.1-release.0",
                version_entry=versions["12.19.1-release.0"],
                repo="user/builds",
                token="tok",
                release_state={},
                slug="x-lg",
                project_root=self.tmp,
                state_dir=self.state_dir,
            )
        self.assertIsInstance(res, dict)
        self.assertEqual(mock_up.call_args.kwargs["asset_path"], active_apk)

    def test_16_end_to_end_container_layout_rollback_and_manifest(self) -> None:
        def _build_axml(pkg: str, vc: int, vn: str, label: str) -> bytes:
            strings = [
                "manifest", "package", "versionCode", "versionName",
                "uses-sdk", "minSdkVersion", "targetSdkVersion",
                "application", "label",
                pkg, vn, label,
            ]
            idx = {s: i for i, s in enumerate(strings)}
            pool = bytearray()
            offsets = []
            for s in strings:
                offsets.append(len(pool))
                enc = s.encode("utf-8")
                pool.extend(bytes([len(s), len(enc)]) + enc + b"\x00")
            while len(pool) % 4 != 0:
                pool.append(0)
            sp_hdr = 28
            str_start = sp_hdr + len(strings) * 4
            sp = (
                struct.pack("<HHI", 0x0001, sp_hdr, str_start + len(pool))
                + struct.pack("<IIIII", len(strings), 0, 0x100, str_start, 0)
                + b"".join(struct.pack("<I", o) for o in offsets)
                + bytes(pool)
            )

            def _elem(name: str, attrs: list[tuple[str, int, int, int]]) -> bytes:
                body = struct.pack("<iiHHH", -1, idx[name], 20, 20, len(attrs)) + struct.pack("<HHH", 0, 0, 0)
                for a_name, raw_idx, tv_type, tv_data in attrs:
                    body += struct.pack("<iiiHBBi", -1, idx[a_name], raw_idx, 8, 0, tv_type, tv_data)
                return struct.pack("<HHIII", 0x0102, 16, 16 + len(body), 1, 0xFFFFFFFF) + body

            chunks = (
                sp
                + _elem("manifest", [
                    ("package", idx[pkg], 0x03, idx[pkg]),
                    ("versionCode", -1, 0x10, vc),
                    ("versionName", idx[vn], 0x03, idx[vn]),
                ])
                + _elem("uses-sdk", [("minSdkVersion", -1, 0x10, 26), ("targetSdkVersion", -1, 0x10, 35)])
                + _elem("application", [("label", idx[label], 0x03, idx[label])])
            )
            return struct.pack("<HHI", 0x0003, 8, 8 + len(chunks)) + chunks

        def _write_apk(dest: Path, pkg: str, vc: int, vn: str, label: str) -> None:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(dest, "w") as zf:
                zf.writestr("AndroidManifest.xml", _build_axml(pkg, vc, vn, label))

        patched_root = self.state_dir.parent / "patched"
        _write_apk(patched_root / "com.zhiliaoapp.musically" / "47.9.3" / "com.zhiliaoapp.musically_47.9.3_patched.apk", "com.zhiliaoapp.musically", 470903, "47.9.3", "TikTok")
        _write_apk(patched_root / "com.google.android.youtube" / "21.45.82" / "com.google.android.youtube_21.45.82_patched.apk", "com.google.android.youtube", 214582, "21.45.82", "YouTube LG")
        _write_apk(patched_root / "com.twitter.android" / "12.19.1-release.0" / "com.twitter.android_12.19.1-release.0_patched.apk", "com.lg.android.piko", 312190100, "12.19.1", "X LG")
        _write_apk(patched_root / "com.reddit.frontpage" / "2026.45.0" / "com.reddit.frontpage_2026.45.0_patched.apk", "com.reddit.frontpage", 2026450, "2026.45.0", "Reddit")

        self.config_path.write_text(
            "packages:\n"
            "  - package_name: com.zhiliaoapp.musically\n"
            "  - package_name: com.google.android.youtube\n"
            "  - package_name: com.twitter.android\n"
            "  - package_name: com.reddit.frontpage\n",
            encoding="utf-8",
        )
        patched_data = {
            "com.zhiliaoapp.musically": {
                "47.9.3": _make_patched_entry("com.zhiliaoapp.musically", "47.9.3", 470903, Path("/automorph/apps/patched/com.zhiliaoapp.musically/47.9.3/com.zhiliaoapp.musically_47.9.3_patched.apk"), ["P1"], sha256="1" * 64, clean_name="com.zhiliaoapp.musically"),
            },
            "com.google.android.youtube": {
                "21.45.82": _make_patched_entry("com.google.android.youtube", "21.45.82", 214582, Path("/automorph/apps/patched/com.google.android.youtube/21.45.82/com.google.android.youtube_21.45.82_patched.apk"), ["P2"], sha256="2" * 64, clean_name="YouTube LG"),
            },
            "com.twitter.android": {
                "12.38.1-prod.01": _make_patched_entry("com.twitter.android", "12.38.1-prod.01", 312380100, Path("/automorph/apps/patched/com.twitter.android/12.38.1-prod.01/com.twitter.android_12.38.1-prod.01_patched.apk"), ["P3"], sha256="3" * 64, clean_name="X LG"),
                "12.19.1-release.0": _make_patched_entry("com.twitter.android", "12.19.1-release.0", 312190100, Path("/automorph/apps/patched/com.twitter.android/12.19.1-release.0/com.twitter.android_12.19.1-release.0_patched.apk"), ["P3"], sha256="4" * 64, clean_name="X LG"),
            },
            "com.reddit.frontpage": {
                "2026.48.0": _make_patched_entry("com.reddit.frontpage", "2026.48.0", 2026480, Path("/automorph/apps/patched/com.reddit.frontpage/2026.48.0/com.reddit.frontpage_2026.48.0_patched.apk"), ["P4"], sha256="5" * 64, clean_name=""),
                "2026.45.0": _make_patched_entry("com.reddit.frontpage", "2026.45.0", 2026450, Path("/automorph/apps/patched/com.reddit.frontpage/2026.45.0/com.reddit.frontpage_2026.45.0_patched.apk"), ["P4"], sha256="6" * 64, clean_name=""),
            },
        }
        self.patched_json.write_text(json.dumps(patched_data), encoding="utf-8")

        # Pre-seed github_releases.json with rolled-back x-lg-v12.38.1-prod.01
        state_file = self.state_dir / "github_releases.json"
        state_file.write_text(
            json.dumps({
                "com.twitter.android": {
                    "12.38.1-prod.01": {"tag": "x-lg-v12.38.1-prod.01", "published_at": "2026-11-25T10:00:00+00:00"},
                }
            }),
            encoding="utf-8",
        )

        published_bodies: dict[str, str] = {}
        deleted_tags: list[str] = []
        uploaded_files: dict[str, str] = {}
        mock_apprise_mod = MagicMock()
        mock_apobj = MagicMock()
        mock_apprise_mod.Apprise.return_value = mock_apobj

        def _fake_upsert(repo, token, tag, title, body, asset_path, asset_name, content_type):
            published_bodies[tag] = body
            return 100 + len(published_bodies), f"https://github.com/{repo}/releases/tag/{tag}"

        def _fake_get(url, headers=None, timeout=None):
            resp = MagicMock(status_code=200)
            if "/releases?per_page=100" in url:
                resp.json.return_value = [
                    {"id": 999, "tag_name": "x-lg-v12.38.1-prod.01", "created_at": "2026-11-25T10:00:00Z"},
                    {"id": 1000, "tag_name": "x-lg-v12.19.1-release.0", "created_at": "2026-11-26T10:00:00Z"},
                ]
            elif "/contents/" in url:
                resp.status_code = 404
            return resp

        def _fake_delete(url, headers=None, timeout=None):
            if "/git/refs/tags/" in url:
                deleted_tags.append(url.rsplit("/", 1)[-1])
            return MagicMock(status_code=204)

        def _fake_put(url, headers=None, json=None, timeout=None):
            fname = url.split("/contents/", 1)[1]
            uploaded_files[fname] = base64.b64decode(json["content"]).decode("utf-8")
            return MagicMock(status_code=201)

        with patch.dict(os.environ, {
            "GITHUB_RELEASE_REPO": "user/builds",
            "GITHUB_RELEASE_TOKEN": "tok",
            "APPRISE_URL": "ntfy://topic",
            "GITHUB_RELEASE_UPDATE_README": "true",
            "GITHUB_RELEASE_UPDATE_CHANGELOG": "true",
            "GITHUB_RELEASE_UPDATE_CATALOG": "true",
        }, clear=True), \
             patch("github_release.shutil.which", return_value=None), \
             patch("github_release.apprise", mock_apprise_mod), \
             patch("github_release._upsert_release_and_upload", side_effect=_fake_upsert), \
             patch("github_release.requests.get", side_effect=_fake_get), \
             patch("github_release.requests.delete", side_effect=_fake_delete), \
             patch("github_release.requests.put", side_effect=_fake_put):
            github_release.main({}, self.state_dir, self.patched_json, self.tmp)

        self.assertIn("x-lg-v12.38.1-prod.01", deleted_tags)
        for expected_tag in (
            "tiktok-v47.9.3",
            "youtube-lg-v21.45.82",
            "x-lg-v12.19.1-release.0",
            "reddit-v2026.45.0",
        ):
            self.assertIn(expected_tag, published_bodies)
            self.assertIn("<details><summary><strong>🧩 Applied Patches", published_bodies[expected_tag])

        self.assertIn("com.lg.android.piko", published_bodies["x-lg-v12.19.1-release.0"])
        export_data = json.loads((self.state_dir / "obtainium-github-export.json").read_text(encoding="utf-8"))
        by_name = {a["name"]: a for a in export_data["apps"]}
        self.assertEqual(by_name["X LG"]["id"], "com.lg.android.piko")
        x_settings = json.loads(by_name["X LG"]["additionalSettings"])
        self.assertFalse(x_settings["verifyLatestTag"])
        self.assertFalse(x_settings["releaseTitleAsVersion"])
        self.assertEqual(
            x_settings["filterReleaseTitlesByRegEx"],
            f"^{re.escape('X LG')} v",
        )
        self.assertEqual(x_settings["updateHealthFilteredReleases"], "off")

        self.assertIn("README.md", uploaded_files)
        self.assertIn("CHANGELOG.md", uploaded_files)
        self.assertIn("catalog.json", uploaded_files)
        self.assertIn("https://apps.obtainium.imranr.dev/redirect?r=obtainium://app/", uploaded_files["README.md"])
        cat = json.loads(uploaded_files["catalog.json"])
        self.assertTrue(any(a["patched_package"] == "com.lg.android.piko" for a in cat["apps"]))
        mock_apobj.notify.assert_called_once()
        self.assertEqual(mock_apobj.notify.call_args.kwargs["title"], "AutoMorph: 4 GitHub releases published")

    def test_17_goopdl_clears_stale_split_dir(self) -> None:
        fake_pyaxml = MagicMock()
        fake_apkpure = MagicMock()
        with patch.dict(sys.modules, {"pyaxmlparser": fake_pyaxml, "apkpure_fetcher": fake_apkpure}):
            import importlib
            import downloader
            importlib.reload(downloader)

            outer_dir = self.tmp / "apps" / "original" / "ginlemon.flowerfree" / "6.6 build 030"
            split_dir = outer_dir / "ginlemon.flowerfree"
            split_dir.mkdir(parents=True, exist_ok=True)
            stale_apk = split_dir / "ginlemon.flowerfree-660290-config.arm64_v8a.apk"
            stale_apk.write_bytes(b"STALE_660290")

            def fake_run(cmd, check=True, text=True, capture_output=True):
                new_apk = split_dir / "ginlemon.flowerfree-660300-config.arm64_v8a.apk"
                new_apk.write_bytes(b"NEW_660300")
                return MagicMock(returncode=0)

            dl = downloader.Downloader(self.tmp / "apps" / "original", "arm64-v8a", self.tmp)
            with patch("downloader.subprocess.run", side_effect=fake_run):
                ok, reason = dl.goopdl("ginlemon.flowerfree", "arm64-v8a", "660300", outer_dir, split_dir)

            self.assertTrue(ok)
            self.assertEqual(reason, "success")
            self.assertFalse(stale_apk.exists())
            xapk_path = outer_dir / "ginlemon.flowerfree.xapk"
            self.assertTrue(xapk_path.is_file())
            with zipfile.ZipFile(xapk_path, "r") as zf:
                names = zf.namelist()
            self.assertEqual(names, ["ginlemon.flowerfree-660300-config.arm64_v8a.apk"])

    def test_18_smart_digest_lagging_and_skip_reasons(self) -> None:
        mock_apprise_mod = MagicMock()
        mock_apobj = MagicMock()
        mock_apprise_mod.Apprise.return_value = mock_apobj
        mock_apprise_mod.NotifyFormat.MARKDOWN = "markdown"
        mock_apprise_mod.NotifyType.SUCCESS = "success"
        mock_apprise_mod.NotifyType.FAILURE = "failure"
        mock_apprise_mod.NotifyType.INFO = "info"

        release_state = {
            "com.twitter.android": {
                "12.19.1-release.0": {
                    "tag": "x-lg-v12.19.1-release.0",
                    "release_url": "https://github.com/user/builds/releases/tag/x-lg-v12.19.1-release.0",
                    "published_at": "2026-12-01T10:00:00+00:00",
                    "slug": "x-lg",
                    "sha256": "a" * 64,
                    "applied_patches": ["Piko"],
                    "asset_name": "x-lg-12.19.1-release.0-arm64-v8a-morphe.apk",
                }
            }
        }
        patch_failures = {
            "com.twitter.android": {
                "target_versions": [("12.45.1-prod.01", False)],
                "attempts": [{"stage": "Morphe Patching", "reason": "ERROR: Failed: Block redirecting to X Lite"}],
            }
        }
        skipped = [
            {"package_name": "com.zhiliaoapp.musically", "clean_name": "TikTok", "version_name": "47.9.3", "reason": "already_published"},
            {"package_name": "com.broken.app", "clean_name": "Broken", "version_name": "1.0", "reason": "missing_apk_file"},
        ]

        with patch.object(github_release, "apprise", mock_apprise_mod), \
             patch.dict(os.environ, {"APPRISE_URL": "discord://id/tok", "APPRISE_NOTIFY_ON_FAILURE": "true"}):
            # 1. Quiet run with APPRISE_NOTIFY_ON_SKIP unset (false) -> no notification
            github_release.send_apprise_notification([], "user/builds", skipped_items=skipped)
            self.assertEqual(mock_apobj.notify.call_count, 0)

            # 2. Failure alert includes Still serving tag + missing APK skip warning
            github_release.send_apprise_failure_notification(
                patch_failures, [], "user/builds", release_state=release_state, skipped_items=skipped
            )
            fail_body = mock_apobj.notify.call_args.kwargs["body"]
            self.assertIn("Still serving: [x-lg-v12.19.1-release.0](<https://github.com/user/builds/releases/tag/x-lg-v12.19.1-release.0>)", fail_body)
            self.assertIn("### Skipped (missing files/metadata)", fail_body)
            self.assertIn("Broken", fail_body)

            # 3. Release digest includes Unchanged / Skipped summary
            github_release.send_apprise_notification(
                [{"package_name": "com.reddit.frontpage", "clean_name": "Reddit", "version_name": "2026.45.0", "tag": "reddit-v2026.45.0", "diff_summary": "Updated"}],
                "user/builds",
                skipped_items=skipped,
            )
            pub_body = mock_apobj.notify.call_args.kwargs["body"]
            self.assertIn("### Unchanged / Skipped", pub_body)
            self.assertIn("**Already up to date:** 1 (TikTok)", pub_body)

        # 4. Quiet run with APPRISE_NOTIFY_ON_SKIP=true sends info digest
        with patch.object(github_release, "apprise", mock_apprise_mod), \
             patch.dict(os.environ, {"APPRISE_URL": "discord://id/tok", "APPRISE_NOTIFY_ON_SKIP": "true"}):
            github_release.send_apprise_notification([], "user/builds", skipped_items=skipped)
            self.assertEqual(mock_apobj.notify.call_args.kwargs["title"], "AutoMorph: 0 releases (2 skipped)")

        # 5. _record_failed_targets_state sets lagging_target and clears on publish
        github_release._record_failed_targets_state(release_state, patch_failures, [])
        self.assertEqual(release_state["_failed_targets"]["com.twitter.android"]["target_version"], "12.45.1-prod.01")

        self.config_path.write_text("packages:\n  - package_name: com.twitter.android\n", encoding="utf-8")
        dummy_apk = self.tmp / "x.apk"
        self.patched_json.write_text(
            json.dumps({
                "com.twitter.android": {
                    "12.19.1-release.0": _make_patched_entry("com.twitter.android", "12.19.1-release.0", 312190100, dummy_apk, ["Piko"], clean_name="X LG")
                }
            }),
            encoding="utf-8",
        )
        get_resp = MagicMock(status_code=404)
        put_resp = MagicMock(status_code=201)
        with patch.dict(os.environ, {"GITHUB_RELEASE_UPDATE_README": "true", "GITHUB_RELEASE_UPDATE_CATALOG": "true"}), \
             patch("github_release.requests.get", return_value=get_resp), \
             patch("github_release.requests.put", return_value=put_resp) as mock_put:
            github_release.publish_repo_readme(self.state_dir, self.patched_json, release_state, "user/builds", "tok", project_root=self.tmp)
            readme_dec = base64.b64decode(mock_put.call_args.kwargs["json"]["content"]).decode("utf-8")
            self.assertIn("*(⚠️ failed `v12.45.1-prod.01`)*", readme_dec)

            github_release.publish_repo_catalog(self.state_dir, self.patched_json, release_state, "user/builds", "tok", project_root=self.tmp)
            cat_dec = json.loads(base64.b64decode(mock_put.call_args.kwargs["json"]["content"]).decode("utf-8"))
            self.assertEqual(cat_dec["apps"][0]["lagging_target"], "12.45.1-prod.01")

        github_release._record_failed_targets_state(release_state, {}, [{"package_name": "com.twitter.android"}])
        self.assertNotIn("_failed_targets", release_state)


if __name__ == "__main__":
    unittest.main()
