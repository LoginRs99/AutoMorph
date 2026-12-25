"""Regression checks for the manually controlled upstream sync and pinned Morphe engine."""

from __future__ import annotations

from pathlib import Path
import unittest

import yaml


ROOT = Path(__file__).resolve().parent.parent


class TestUpstreamSyncWorkflow(unittest.TestCase):
    def test_upstream_sync_is_manual_only_and_serialized(self) -> None:
        workflow = yaml.load(
            (ROOT / ".github" / "workflows" / "upstream-sync.yaml").read_text(encoding="utf-8"),
            Loader=yaml.BaseLoader,
        )
        triggers = workflow["on"]
        self.assertIn("workflow_dispatch", triggers)
        self.assertNotIn("schedule", triggers)
        self.assertEqual(
            workflow["concurrency"],
            {"group": "upstream-main-sync", "cancel-in-progress": "false"},
        )

    def test_morphe_desktop_version_is_checksum_pinned(self) -> None:
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("ARG MORPHE_VERSION=2.8.0", dockerfile)
        self.assertIn(
            "ARG MORPHE_SHA256=75553a93e8fe8e12032a0e0ce1129191a8acd6e8198362e43dc2611214e5ead0",
            dockerfile,
        )
        self.assertIn("sha256sum -c -", dockerfile)


if __name__ == "__main__":
    unittest.main()
