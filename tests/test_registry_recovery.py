"""Regression tests for recovering existing patched APKs into the publisher registry."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
import zipfile

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import manager  # noqa: E402


ANDROID_NS = "http://schemas.android.com/apk/res/android"
PKG = "ginlemon.flowerfree"
VERSION = "6.6 build 029"


class TextManifestPrinter:
    """Test double for the binary Android manifest parser."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    def get_xml_obj(self):
        return ET.fromstring(self.data.decode("utf-8"))


def write_fixture_apk(path: Path, version: str = VERSION, version_code: int = 660029) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest = (
        f'<manifest xmlns:android="{ANDROID_NS}" package="{PKG}" '
        f'android:versionCode="{version_code}" android:versionName="{version}">'
        f'<uses-sdk android:minSdkVersion="23" android:targetSdkVersion="35"/>'
        f'<application android:label="Smart Launcher"/>'
        "</manifest>"
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("AndroidManifest.xml", manifest.encode("utf-8"))
        archive.writestr("classes.dex", b"dex\n035\0fixture")


class TestPatchedRegistryRecovery(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.patched_dir = self.root / "apps" / "patched"
        self.state_dir = self.root / "tools" / "automorph-data" / "state"
        self.state_dir.mkdir(parents=True)
        self.patched_json = self.state_dir / "patched.json"
        self.patched_json.write_text("{}", encoding="utf-8")
        self.apk = self.patched_dir / PKG / VERSION / f"{PKG}_{VERSION}_patched.apk"
        write_fixture_apk(self.apk)
        (self.apk.parent / "result.json").write_text(
            json.dumps({"appliedPatches": ["Premium features", "Hide ads"]}),
            encoding="utf-8",
        )
        self.active_apps = {PKG: {"repos": ["https://github.com/example/smart-launcher-patches"], "patch_aliases": {}}}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_recovers_existing_apk_and_registers_complete_metadata(self) -> None:
        with patch.object(manager, "AXMLPrinter", TextManifestPrinter):
            recovered = manager.recover_unregistered_patched_builds(
                self.patched_dir, self.patched_json, self.active_apps, "arm64-v8a"
            )
            self.assertEqual(list(recovered), [PKG])
            self.assertEqual(recovered[PKG]["version_name"], VERSION)
            self.assertIsNone(recovered[PKG]["options"])

            manager.main(
                recovered,
                repo_details={},
                detailed_patch_list=self.active_apps,
                base_url="http://127.0.0.1:8080",
                morphe_location=self.root / "tools" / "morphe.jar",
                state_dir=self.state_dir,
                arch="arm64-v8a",
                enabled_patches_per_app={},
            )

        registry = json.loads(self.patched_json.read_text(encoding="utf-8"))
        entry = registry[PKG][VERSION]
        self.assertEqual(entry["package"]["clean_name"], "Smart Launcher")
        self.assertEqual(entry["package"]["source_version_code"], 660029)
        self.assertEqual(entry["package"]["patched_version_code"], 660029)
        self.assertEqual(entry["package"]["arch"], "arm64-v8a")
        self.assertEqual(set(entry["patch"]["applied_patches"]), {"Premium features", "Hide ads"})
        self.assertEqual(entry["file"]["location"], str(self.apk))
        self.assertEqual(entry["file"]["size_bytes"], self.apk.stat().st_size)
        self.assertEqual(len(entry["file"]["sha256"]), 64)

    def test_does_not_overwrite_an_existing_registry_version(self) -> None:
        self.patched_json.write_text(
            json.dumps({PKG: {VERSION: {"sentinel": "keep"}}}), encoding="utf-8"
        )
        with patch.object(manager, "AXMLPrinter", TextManifestPrinter):
            recovered = manager.recover_unregistered_patched_builds(
                self.patched_dir, self.patched_json, self.active_apps, "arm64-v8a"
            )
        self.assertEqual(recovered, {})
        self.assertEqual(json.loads(self.patched_json.read_text(encoding="utf-8"))[PKG][VERSION], {"sentinel": "keep"})

    def test_ignores_inactive_apps_and_invalid_or_incomplete_artifacts(self) -> None:
        with patch.object(manager, "AXMLPrinter", TextManifestPrinter):
            self.assertEqual(
                manager.recover_unregistered_patched_builds(
                    self.patched_dir, self.patched_json, {}, "arm64-v8a"
                ),
                {},
            )

        result_path = self.apk.parent / "result.json"
        result_path.write_text(json.dumps({"unexpected": []}), encoding="utf-8")
        with patch.object(manager, "AXMLPrinter", TextManifestPrinter):
            recovered = manager.recover_unregistered_patched_builds(
                self.patched_dir, self.patched_json, self.active_apps, "arm64-v8a"
            )
        self.assertEqual(recovered, {})

    def test_ignores_corrupt_apk_manifest(self) -> None:
        with zipfile.ZipFile(self.apk, "w") as archive:
            archive.writestr("AndroidManifest.xml", b"not-xml")
        with patch.object(manager, "AXMLPrinter", TextManifestPrinter):
            recovered = manager.recover_unregistered_patched_builds(
                self.patched_dir, self.patched_json, self.active_apps, "arm64-v8a"
            )
        self.assertEqual(recovered, {})


if __name__ == "__main__":
    unittest.main()
