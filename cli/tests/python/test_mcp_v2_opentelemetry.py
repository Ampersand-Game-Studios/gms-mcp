"""The SDK's built-in OpenTelemetry middleware remains observable in GMS MCP."""

from __future__ import annotations

import time
import unittest

from mcp.shared._otel import extract_trace_context


class MCPV2OpenTelemetryTests(unittest.IsolatedAsyncioTestCase):
    def test_a_crafted_traceparent_is_parsed_in_linear_time(self):
        # GHSA-mf5v-w3w3-f6cg: before opentelemetry-api 1.45.2 this took tens of seconds.
        traceparent = "00-" + "a" * 32 + "-" + "b" * 16 + "-01-" + " " * 100_000 + "\nx"
        started = time.perf_counter()
        context = extract_trace_context({"traceparent": traceparent})
        self.assertIsNone(context)
        self.assertLess(time.perf_counter() - started, 2.0)


if __name__ == "__main__":
    unittest.main()
