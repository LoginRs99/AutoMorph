"""Regression tests for the FastAPI/OpenTelemetry runtime configuration."""

from __future__ import annotations

import unittest

from web.backend.main import app


class TestApiTelemetryConfiguration(unittest.TestCase):
    def test_native_otel_logging_is_disabled(self) -> None:
        # AutoMorph does not configure OTel log export. Leaving FastAPI's native
        # OTel log bridge enabled breaks against opentelemetry-api 1.46+.
        self.assertIs(app._telemetry["logs"], False)


if __name__ == "__main__":
    unittest.main()
