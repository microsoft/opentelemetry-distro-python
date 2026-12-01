# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.

"""Tests for payload byte-size chunking in the Agent365 exporter."""

from __future__ import annotations

import json
import unittest
from unittest.mock import Mock, patch

from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExportResult
from opentelemetry.trace import StatusCode

from microsoft.opentelemetry.a365.core.exporters.agent365_exporter import (
    _Agent365Exporter,
)
from microsoft.opentelemetry.a365.core.exporters.durable_delivery import (
    DeliveryDisposition,
    DeliveryResult,
)
from microsoft.opentelemetry.a365.core.exporters.utils import (
    chunk_by_size,
    estimate_span_bytes,
    estimate_value_bytes,
    truncate_span,
)


def _make_otlp_span(attrs: dict, name: str = "test") -> dict:
    return {
        "traceId": "00000000000000000000000000000001",
        "spanId": "0000000000000002",
        "name": name,
        "kind": "INTERNAL",
        "startTimeUnixNano": 1000000000,
        "endTimeUnixNano": 2000000000,
        "attributes": attrs,
        "events": None,
        "links": None,
        "status": {"code": "UNSET", "message": ""},
    }


class TestEstimateSpanBytes(unittest.TestCase):
    def test_over_estimates_relative_to_actual_json_size(self) -> None:
        span = _make_otlp_span(
            {
                "gen_ai.system": "openai",
                "gen_ai.tool.arguments": "x" * 1000,
                "gen_ai.tool.call_result": "y" * 1000,
            }
        )
        actual = len(json.dumps(span).encode("utf-8"))
        self.assertGreaterEqual(estimate_span_bytes(span), actual)

    def test_grows_with_attribute_content(self) -> None:
        small = _make_otlp_span({"key": "val"})
        large = _make_otlp_span({"key": "x" * 10000})
        self.assertGreater(estimate_span_bytes(large), estimate_span_bytes(small))

    def test_accounts_for_events(self) -> None:
        base = _make_otlp_span({})
        with_events = {**base, "events": [{"name": "ev", "attributes": {"k": "v"}}]}
        self.assertGreater(estimate_span_bytes(with_events), estimate_span_bytes(base))


class TestEstimateValueBytes(unittest.TestCase):
    def test_handles_all_value_types(self) -> None:
        self.assertEqual(estimate_value_bytes("hello"), 40 + int(5 * 1.1))
        self.assertEqual(estimate_value_bytes([]), 60)
        self.assertEqual(estimate_value_bytes(["a", "bb"]), 60 + (40 + int(1 * 1.1)) + (40 + int(2 * 1.1)))
        self.assertEqual(estimate_value_bytes([1, 2]), 60 + 50 * 2)
        self.assertEqual(estimate_value_bytes(True), 40)
        self.assertEqual(estimate_value_bytes(42), 40)
        self.assertEqual(estimate_value_bytes(None), 40)


class TestChunkBySize(unittest.TestCase):
    def _get_size(self, item: dict) -> int:
        return int(item["size"])

    def test_empty_input_returns_empty_output(self) -> None:
        self.assertEqual(chunk_by_size([], self._get_size, 900_000), [])

    def test_small_items_fit_in_one_chunk(self) -> None:
        items = [{"id": f"s{i}", "size": 100} for i in range(10)]
        chunks = chunk_by_size(items, self._get_size, 900_000)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(len(chunks[0]), 10)

    def test_splits_when_cumulative_exceeds_limit_and_preserves_order(self) -> None:
        items = [{"id": f"s{i}", "size": 300_000} for i in range(5)]
        chunks = chunk_by_size(items, self._get_size, 900_000)
        self.assertGreaterEqual(len(chunks), 2)
        flat_ids = [item["id"] for chunk in chunks for item in chunk]
        self.assertEqual(flat_ids, ["s0", "s1", "s2", "s3", "s4"])

    def test_oversize_single_item_gets_its_own_chunk(self) -> None:
        chunks = chunk_by_size([{"id": "big", "size": 2_000_000}], self._get_size, 900_000)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0][0]["id"], "big")

    def test_multi_item_chunks_respect_limit_no_chunk_is_empty(self) -> None:
        items = [{"id": f"s{i}", "size": 200_000} for i in range(5)]
        chunks = chunk_by_size(items, self._get_size, 500_000)
        for chunk in chunks:
            self.assertGreater(len(chunk), 0)
            if len(chunk) > 1:
                total = sum(self._get_size(item) for item in chunk)
                self.assertLessEqual(total, 500_000)

    def test_rejects_zero_max_chunk_bytes(self) -> None:
        with self.assertRaises(ValueError):
            chunk_by_size([{"id": "s", "size": 1}], self._get_size, 0)

    def test_rejects_negative_max_chunk_bytes(self) -> None:
        with self.assertRaises(ValueError):
            chunk_by_size([{"id": "s", "size": 1}], self._get_size, -1)

    def test_rejects_negative_item_size(self) -> None:
        with self.assertRaises(ValueError):
            chunk_by_size([{"id": "s", "size": -1}], self._get_size, 100)


class TestTruncateSpanVerification(unittest.TestCase):
    MAX = 1_310_720

    def test_leaves_small_span_unchanged(self) -> None:
        span = _make_otlp_span({"k": "small"})
        self.assertEqual(truncate_span(span)["attributes"]["k"], "small")

    def test_shrinks_oversize_span_below_limit(self) -> None:
        span = _make_otlp_span({"small": "ok", "fat": "x" * 1_400_000})
        result = truncate_span(span)
        self.assertLessEqual(len(json.dumps(result).encode("utf-8")), self.MAX)
        self.assertEqual(result["attributes"]["small"], "ok")
        self.assertEqual(result["attributes"]["fat"], "TRUNCATED")

    def test_truncates_only_above_exact_serialized_byte_threshold(self) -> None:
        for delta in (-1, 0, 1):
            with self.subTest(delta=delta):
                span = _make_otlp_span({"payload": ""})
                overhead = len(json.dumps(span, separators=(",", ":")).encode("utf-8"))
                value = "x" * (self.MAX + delta - overhead)
                span["attributes"]["payload"] = value

                result = truncate_span(span)

                if delta <= 0:
                    self.assertTrue(result is span, "Spans at or below the threshold must remain untouched")
                    self.assertEqual(result["attributes"]["payload"], value)
                else:
                    self.assertEqual(result["attributes"]["payload"], "TRUNCATED")
                    self.assertEqual(span["attributes"]["payload"], value)


class TestExporterChunking(unittest.TestCase):
    """End-to-end test: the exporter splits oversized batches into multiple HTTP requests."""

    def setUp(self) -> None:
        self.token_resolver = Mock(return_value="test_token")

    def _make_span(self, span_id: int, attribute_size: int, resource_attributes: dict | None = None) -> ReadableSpan:
        mock_span = Mock(spec=ReadableSpan)
        mock_span.name = f"span_{span_id}"

        ctx = Mock()
        ctx.trace_id = 0x1
        ctx.span_id = span_id
        mock_span.context = ctx
        mock_span.get_span_context.return_value = ctx
        mock_span.parent = None
        mock_span.start_time = 1640995200000000000
        mock_span.end_time = 1640995260000000000

        status = Mock()
        status.status_code = StatusCode.OK
        status.description = ""
        mock_span.status = status

        kind = Mock()
        kind.name = "INTERNAL"
        mock_span.kind = kind

        mock_span.attributes = {
            "microsoft.tenant.id": "tenant-1",
            "gen_ai.agent.id": "agent-1",
            "gen_ai.operation.name": "chat",
            "payload": "x" * attribute_size,
        }
        mock_span.events = []
        mock_span.links = []

        scope = Mock()
        scope.name = "test.scope"
        scope.version = "1.0"
        mock_span.instrumentation_scope = scope

        resource = Mock()
        resource.attributes = resource_attributes if resource_attributes is not None else {"service.name": "test"}
        mock_span.resource = resource
        return mock_span

    @patch.dict("os.environ", {}, clear=True)
    def test_oversized_batch_is_split_into_multiple_requests(self) -> None:
        exporter = _Agent365Exporter(
            token_resolver=self.token_resolver,
            cluster_category="test",
            enable_durable_delivery=False,
        )
        self.addCleanup(exporter.shutdown)

        # Three ~600 KB spans fit below the fixed 2 MiB estimated target.
        spans = [self._make_span(span_id=i + 1, attribute_size=600_000) for i in range(6)]

        with patch.object(
            exporter, "_post_once", return_value=DeliveryResult(DeliveryDisposition.DELIVERED)
        ) as mock_post:
            result = exporter.export(spans)

        self.assertEqual(result, SpanExportResult.SUCCESS)
        self.assertEqual(mock_post.call_count, 2)

        # Each chunk body must be valid JSON with the expected envelope structure.
        sent_names = []
        for call in mock_post.call_args_list:
            _, body, _ = call.args
            data = json.loads(body)
            self.assertIn("resourceSpans", data)
            scope_spans = data["resourceSpans"][0]["scopeSpans"]
            chunk_spans = [span for ss in scope_spans for span in ss["spans"]]
            self.assertEqual(len(chunk_spans), 3)
            self.assertLessEqual(sum(estimate_span_bytes(span) for span in chunk_spans), 2_097_152)
            for span in chunk_spans:
                self.assertEqual(span["attributes"]["payload"], "x" * 600_000)
                sent_names.append(span["name"])
        self.assertEqual(sent_names, [span.name for span in spans])

    @patch.dict("os.environ", {}, clear=True)
    def test_chunks_only_above_exact_estimated_batch_target(self) -> None:
        exporter = _Agent365Exporter(
            token_resolver=self.token_resolver,
            enable_durable_delivery=False,
        )
        self.addCleanup(exporter.shutdown)
        spans = [self._make_span(span_id=i + 1, attribute_size=100) for i in range(3)]
        with (
            patch(
                "microsoft.opentelemetry.a365.core.exporters.agent365_exporter.estimate_span_bytes",
                side_effect=[1_048_576, 1_048_576, 1],
            ),
            patch.object(
                exporter, "_post_once", return_value=DeliveryResult(DeliveryDisposition.DELIVERED)
            ) as mock_post,
        ):
            result = exporter.export(spans)

        self.assertEqual(result, SpanExportResult.SUCCESS)
        chunk_sizes = [
            sum(len(scope["spans"]) for scope in json.loads(call.args[1])["resourceSpans"][0]["scopeSpans"])
            for call in mock_post.call_args_list
        ]
        self.assertEqual(chunk_sizes, [2, 1])

    @patch.dict("os.environ", {}, clear=True)
    def test_envelope_exceeding_target_warns_but_is_sent(self) -> None:
        exporter = _Agent365Exporter(
            token_resolver=self.token_resolver,
            enable_durable_delivery=False,
        )
        self.addCleanup(exporter.shutdown)
        span = self._make_span(span_id=1, attribute_size=100, resource_attributes={"large.resource": "x" * 2_097_152})

        with (
            self.assertLogs("microsoft.opentelemetry.a365.core.exporters.agent365_exporter", level="WARNING") as logs,
            patch.object(
                exporter, "_post_once", return_value=DeliveryResult(DeliveryDisposition.DELIVERED)
            ) as mock_post,
        ):
            result = exporter.export([span])

        self.assertEqual(result, SpanExportResult.SUCCESS)
        mock_post.assert_called_once()
        self.assertGreater(len(mock_post.call_args.args[1].encode("utf-8")), 2_097_152)
        self.assertTrue(any("exceeds estimated batch payload target (2097152)" in line for line in logs.output))

    @patch.dict("os.environ", {}, clear=True)
    def test_chunk_failure_short_circuits_remaining_chunks(self) -> None:
        exporter = _Agent365Exporter(
            token_resolver=self.token_resolver,
            cluster_category="test",
            enable_durable_delivery=False,
        )
        self.addCleanup(exporter.shutdown)
        spans = [self._make_span(span_id=i + 1, attribute_size=600_000) for i in range(6)]

        # A retryable failure blocks the identity gate; with durable storage
        # disabled the payload cannot be stored, so the export fails and the
        # remaining chunks are gated off (persisted-or-dropped, never sent).
        with patch.object(
            exporter, "_post_once", return_value=DeliveryResult(DeliveryDisposition.RETRYABLE)
        ) as mock_post:
            result = exporter.export(spans)

        self.assertEqual(result, SpanExportResult.FAILURE)
        # First chunk is sent; the gate blocks the rest, so no further sends.
        self.assertEqual(mock_post.call_count, 1)

    @patch.dict("os.environ", {}, clear=True)
    def test_small_batch_uses_single_request(self) -> None:
        exporter = _Agent365Exporter(
            token_resolver=self.token_resolver,
            cluster_category="test",
            enable_durable_delivery=False,
        )
        spans = [self._make_span(span_id=1, attribute_size=100)]

        with patch.object(
            exporter, "_post_once", return_value=DeliveryResult(DeliveryDisposition.DELIVERED)
        ) as mock_post:
            result = exporter.export(spans)

        self.assertEqual(result, SpanExportResult.SUCCESS)
        self.assertEqual(mock_post.call_count, 1)


if __name__ == "__main__":
    unittest.main()
