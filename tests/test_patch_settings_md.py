"""Unit tests for scripts/patch_settings_md.py."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import patch_settings_md  # noqa: E402


class TestPatchSettingsMarkdown(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.options_dir = Path(self._tmp.name) / "options"
        app_dir = self.options_dir / "com.twitter.android"
        app_dir.mkdir(parents=True)
        self.opt_file = app_dir / "crimera_options.json"
        self.initial_data = [
            {
                "meta": {"sha256": "deadbeef", "version": "1.0.0"},
                "patches": {
                    "Hide ads": {"enabled": True, "options": {}},
                    "Block redirecting to X Lite": {"enabled": True, "options": {}},
                    "Custom header": {
                        "enabled": False,
                        "options": {
                            "headerText": "Twitter",
                            "maxItems": 10,
                            "compact": False,
                        },
                    },
                },
            }
        ]
        self.opt_file.write_text(json.dumps(self.initial_data, indent=2), encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_export_dry_run_and_import_preserves_meta_and_writes_backup(self) -> None:
        md, stats = patch_settings_md.export_markdown(self.options_dir)
        self.assertEqual(stats, {"packages": 1, "files": 1, "patches": 3})
        self.assertIn("## com.twitter.android (`crimera`)", md)
        self.assertIn("- [x] Block redirecting to X Lite", md)
        self.assertIn('"headerText": "Twitter"', md)

        edited = (
            md.replace("- [x] Block redirecting to X Lite", "- [ ] Block redirecting to X Lite")
            .replace("- [ ] Custom header", "- [x] Custom header")
            .replace('"headerText": "Twitter"', '"headerText": "X"')
        )

        # Dry run must not touch the JSON or create .bak
        dry = patch_settings_md.apply_markdown_import(edited, self.options_dir, dry_run=True)
        self.assertEqual(len(dry["changes"]), 3)
        self.assertFalse(self.opt_file.with_name("crimera_options.json.bak").exists())
        self.assertEqual(json.loads(self.opt_file.read_text(encoding="utf-8")), self.initial_data)

        # Real import creates .bak, preserves meta, and applies changes
        real = patch_settings_md.apply_markdown_import(edited, self.options_dir, dry_run=False)
        self.assertEqual(len(real["files_written"]), 1)
        bak_path = self.opt_file.with_name("crimera_options.json.bak")
        self.assertTrue(bak_path.is_file())
        self.assertEqual(json.loads(bak_path.read_text(encoding="utf-8")), self.initial_data)

        updated = json.loads(self.opt_file.read_text(encoding="utf-8"))
        self.assertEqual(updated[0]["meta"], {"sha256": "deadbeef", "version": "1.0.0"})
        patches = updated[0]["patches"]
        self.assertFalse(patches["Block redirecting to X Lite"]["enabled"])
        self.assertTrue(patches["Custom header"]["enabled"])
        self.assertEqual(patches["Custom header"]["options"]["headerText"], "X")
        self.assertTrue(patches["Hide ads"]["enabled"])

    def test_rejects_unknown_patch_type_mismatch_and_path_traversal(self) -> None:
        # Unknown patch name
        bad_patch = "## com.twitter.android (`crimera`)\n\n- [x] Nonexistent patch\n"
        with self.assertRaises(patch_settings_md.ValidationError):
            patch_settings_md.apply_markdown_import(bad_patch, self.options_dir)

        # Option type mismatch (string where bool expected)
        bad_type = (
            "## com.twitter.android (`crimera`)\n\n"
            "- [x] Custom header\n"
            "  ```json\n"
            '  {"compact": "yes"}\n'
            "  ```\n"
        )
        with self.assertRaises(patch_settings_md.ValidationError):
            patch_settings_md.apply_markdown_import(bad_type, self.options_dir)

        # Unknown option key
        bad_key = (
            "## com.twitter.android (`crimera`)\n\n"
            "- [x] Custom header\n"
            "  ```json\n"
            '  {"bogusKey": 1}\n'
            "  ```\n"
        )
        with self.assertRaises(patch_settings_md.ValidationError):
            patch_settings_md.apply_markdown_import(bad_key, self.options_dir)

        # Bool vs int mismatch
        bad_bool_int = (
            "## com.twitter.android (`crimera`)\n\n"
            "- [x] Custom header\n"
            "  ```json\n"
            '  {"maxItems": true}\n'
            "  ```\n"
        )
        with self.assertRaises(patch_settings_md.ValidationError):
            patch_settings_md.apply_markdown_import(bad_bool_int, self.options_dir)

        # Path traversal attempt
        traversal = "## ../secret (`evil`)\n\n- [x] Hide ads\n"
        with self.assertRaises(patch_settings_md.ValidationError):
            patch_settings_md.apply_markdown_import(traversal, self.options_dir)

        # Duplicate section
        dup = (
            "## com.twitter.android (`crimera`)\n- [x] Hide ads\n\n"
            "## com.twitter.android (`crimera`)\n- [ ] Hide ads\n"
        )
        with self.assertRaises(patch_settings_md.ValidationError):
            patch_settings_md.apply_markdown_import(dup, self.options_dir)

        # Original file must remain completely untouched after all failed imports
        self.assertEqual(json.loads(self.opt_file.read_text(encoding="utf-8")), self.initial_data)

    def test_enabled_only_partial_import_keeps_omitted_patches(self) -> None:
        md, stats = patch_settings_md.export_markdown(self.options_dir, enabled_only=True)
        self.assertEqual(stats["patches"], 2)
        self.assertNotIn("Custom header", md)
        edited = md.replace("- [x] Hide ads", "- [ ] Hide ads")
        patch_settings_md.apply_markdown_import(edited, self.options_dir)
        updated = json.loads(self.opt_file.read_text(encoding="utf-8"))
        self.assertFalse(updated[0]["patches"]["Hide ads"]["enabled"])
        self.assertEqual(updated[0]["patches"]["Custom header"]["options"]["headerText"], "Twitter")

    def test_rich_export_includes_agent_guide_descriptions_versions_and_option_schema(self) -> None:
        sample_cli = (
            "Index: 0\n"
            "Name: Custom header\n"
            "Description: Replaces the app header title.\n"
            "Package name: com.twitter.android\n"
            "Compatible versions:\n"
            "\t12.19.1-release.0\n"
            "\t12.19.0\n"
            "Options:\n"
            "\tKey: headerText\n"
            "\tDescription: Text displayed in top bar.\n"
            "\tType: String\n"
            "\tDefault: Twitter\n"
            "\tKey: compact\n"
            "\tDescription: Use compact spacing.\n"
            "\tType: Boolean\n"
        )
        fake_meta = patch_settings_md._parse_list_patches_output(sample_cli)
        self.assertEqual(fake_meta["Custom header"]["description"], "Replaces the app header title.")
        self.assertEqual(fake_meta["Custom header"]["versions"]["com.twitter.android"], ["12.19.1-release.0", "12.19.0"])
        self.assertEqual(fake_meta["Custom header"]["options"]["headerText"]["type"], "String")

        from unittest.mock import patch
        with patch.object(patch_settings_md, "_load_bundle_patch_metadata", return_value=fake_meta):
            md, _ = patch_settings_md.export_markdown(self.options_dir, with_descriptions=True)

        self.assertIn("**AI Agent Editing Guide", md)
        self.assertIn("> **Bundle:** version `1.0.0` · sha256 `deadbeef`", md)
        self.assertIn("> **Description:** Replaces the app header title.", md)
        self.assertIn("> **Compatible versions:** `12.19.1-release.0`, `12.19.0`", md)
        self.assertIn("> **Options schema:**", md)
        self.assertIn("> - `headerText` (`String`, default: `Twitter`): Text displayed in top bar.", md)
        self.assertIn("> - `compact` (`Boolean`): Use compact spacing.", md)

        # Round-trip import must safely ignore all `>` read-only guide/metadata lines
        res = patch_settings_md.apply_markdown_import(
            md.replace("- [ ] Custom header", "- [x] Custom header"),
            self.options_dir,
            dry_run=True,
        )
        self.assertEqual(len(res["changes"]), 1)
        self.assertIn("ENABLED: Custom header", res["changes"][0])


if __name__ == "__main__":
    unittest.main()
