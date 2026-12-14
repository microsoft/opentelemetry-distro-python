# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.

import os
import unittest
from unittest.mock import MagicMock, patch

from microsoft.opentelemetry.a365 import (
    A365Handlers,
    create_a365_components,
    is_a365_enabled,
)


class TestIsA365Enabled(unittest.TestCase):
    def test_disabled_by_default(self):
        self.assertFalse(is_a365_enabled())

    def test_enabled_when_true(self):
        self.assertTrue(is_a365_enabled(enable_a365=True))

    def test_disabled_when_false(self):
        self.assertFalse(is_a365_enabled(enable_a365=False))


class TestCreateA365Components(unittest.TestCase):
    @patch.dict(os.environ, {"ENABLE_A365_OBSERVABILITY_EXPORTER": "true"})
    def test_creates_handlers_with_processors(self):
        handlers = create_a365_components()
        self.assertIsInstance(handlers, A365Handlers)
        self.assertEqual(len(handlers.span_processors), 2)

    @patch.dict(os.environ, {"ENABLE_A365_OBSERVABILITY_EXPORTER": "false"})
    def test_returns_empty_when_exporter_disabled(self):
        handlers = create_a365_components()
        self.assertIsInstance(handlers, A365Handlers)
        self.assertEqual(len(handlers.span_processors), 0)

    @patch.dict(
        os.environ,
        {
            "ENABLE_A365_OBSERVABILITY_EXPORTER": "true",
            "A365_CLUSTER_CATEGORY": "staging",
            "A365_USE_S2S_ENDPOINT": "true",
            "A365_SUPPRESS_INVOKE_AGENT_INPUT": "true",
        },
    )
    def test_reads_options_from_env_vars(self):
        handlers = create_a365_components()
        self.assertEqual(len(handlers.span_processors), 2)

    @patch.dict(
        os.environ,
        {
            "ENABLE_A365_OBSERVABILITY_EXPORTER": "true",
            "A365_TENANT_ID": "t1",
            "A365_AGENT_ID": "a1",
        },
    )
    def test_env_tenant_and_agent_ids_not_propagated_to_span_processor(self):
        handlers = create_a365_components()
        from microsoft.opentelemetry.a365.core.exporters.span_processor import A365SpanProcessor

        span_proc = handlers.span_processors[1]
        self.assertIsInstance(span_proc, A365SpanProcessor)
        self.assertIsNone(span_proc._tenant_id)
        self.assertIsNone(span_proc._agent_id)

    @patch.dict(os.environ, {"ENABLE_A365_OBSERVABILITY_EXPORTER": "true"}, clear=False)
    def test_identity_defaults_to_none_when_env_not_set(self):
        # Remove env vars if present
        env = os.environ.copy()
        env.pop("A365_TENANT_ID", None)
        env.pop("A365_AGENT_ID", None)
        with patch.dict(os.environ, env, clear=True):
            os.environ["ENABLE_A365_OBSERVABILITY_EXPORTER"] = "true"
            handlers = create_a365_components()

            span_proc = handlers.span_processors[1]
            self.assertIsNone(span_proc._tenant_id)
            self.assertIsNone(span_proc._agent_id)

    @patch.dict(os.environ, {"ENABLE_A365_OBSERVABILITY_EXPORTER": "true"})
    def test_baggage_processor_is_a365_span_processor(self):
        handlers = create_a365_components()
        from microsoft.opentelemetry.a365.core.exporters.span_processor import A365SpanProcessor

        span_proc = handlers.span_processors[1]
        self.assertIsInstance(span_proc, A365SpanProcessor)


class TestA365HandlersDefault(unittest.TestCase):
    def test_default_empty(self):
        handlers = A365Handlers()
        self.assertEqual(handlers.span_processors, [])


class TestA365ExporterOptionsOfflineStorage(unittest.TestCase):
    """Tests that Agent365ExporterOptions exposes offline-storage config."""

    def test_disable_offline_storage_defaults_false(self):
        from microsoft.opentelemetry.a365.core.exporters.agent365_exporter_options import Agent365ExporterOptions

        opts = Agent365ExporterOptions()
        self.assertFalse(opts.disable_offline_storage)

    def test_storage_directory_defaults_none(self):
        from microsoft.opentelemetry.a365.core.exporters.agent365_exporter_options import Agent365ExporterOptions

        opts = Agent365ExporterOptions()
        self.assertIsNone(opts.storage_directory)

    def test_disable_offline_storage_can_be_set_true(self):
        from microsoft.opentelemetry.a365.core.exporters.agent365_exporter_options import Agent365ExporterOptions

        opts = Agent365ExporterOptions(disable_offline_storage=True)
        self.assertTrue(opts.disable_offline_storage)

    def test_storage_directory_can_be_set(self):
        from microsoft.opentelemetry.a365.core.exporters.agent365_exporter_options import Agent365ExporterOptions

        opts = Agent365ExporterOptions(storage_directory="C:\\telemetry")
        self.assertEqual(opts.storage_directory, "C:\\telemetry")

    def test_empty_storage_directory_is_deferred_until_storage_initialization(self):
        from microsoft.opentelemetry.a365.core.exporters.agent365_exporter_options import Agent365ExporterOptions

        opts = Agent365ExporterOptions(storage_directory="")
        self.assertEqual(opts.storage_directory, "")

    def test_explicit_disablement_accepts_unused_blank_storage_directory(self):
        from microsoft.opentelemetry.a365.core.exporters.agent365_exporter_options import Agent365ExporterOptions

        opts = Agent365ExporterOptions(disable_offline_storage=True, storage_directory="   ")
        self.assertTrue(opts.disable_offline_storage)


class TestA365PayloadConfigurationRemoval(unittest.TestCase):
    def test_options_reject_removed_payload_limit(self):
        from microsoft.opentelemetry.a365.core.exporters.agent365_exporter_options import Agent365ExporterOptions

        with self.assertRaisesRegex(TypeError, "max_payload_bytes"):
            Agent365ExporterOptions(  # pylint: disable=unexpected-keyword-arg
                max_payload_bytes=2_097_152,  # type: ignore[call-arg]
            )

    @patch.dict(os.environ, {"ENABLE_A365_OBSERVABILITY_EXPORTER": "true"}, clear=True)
    def test_factory_does_not_forward_payload_limit(self):
        with (
            patch("microsoft.opentelemetry.a365.core.exporters.agent365_exporter._Agent365Exporter") as exporter_mock,
            patch("microsoft.opentelemetry.a365.core.exporters.enriching_span_processor._EnrichingBatchSpanProcessor"),
        ):
            create_a365_components(token_resolver=lambda a, t: "token")

        self.assertNotIn("max_payload_bytes", exporter_mock.call_args.kwargs)


class TestCreateA365ComponentsOfflineStorage(unittest.TestCase):
    """Tests that create_a365_components forwards offline-storage options."""

    @patch.dict(os.environ, {"ENABLE_A365_OBSERVABILITY_EXPORTER": "true"})
    def test_disable_offline_storage_forwarded_to_exporter(self):
        with patch("microsoft.opentelemetry.a365.core.exporters.agent365_exporter._Agent365Exporter") as exporter_mock:
            exporter_mock.return_value = MagicMock()
            create_a365_components(disable_offline_storage=True)
        _, kwargs = exporter_mock.call_args
        self.assertFalse(kwargs["enable_durable_delivery"])

    @patch.dict(os.environ, {"ENABLE_A365_OBSERVABILITY_EXPORTER": "true"})
    def test_storage_directory_forwarded_to_exporter_as_path(self):
        from pathlib import Path

        with patch("microsoft.opentelemetry.a365.core.exporters.agent365_exporter._Agent365Exporter") as exporter_mock:
            exporter_mock.return_value = MagicMock()
            create_a365_components(storage_directory="C:\\telemetry")
        _, kwargs = exporter_mock.call_args
        self.assertEqual(kwargs["storage_directory"], Path("C:\\telemetry"))

    @patch.dict(os.environ, {"ENABLE_A365_OBSERVABILITY_EXPORTER": "true"})
    def test_durable_delivery_enabled_by_default(self):
        with patch("microsoft.opentelemetry.a365.core.exporters.agent365_exporter._Agent365Exporter") as exporter_mock:
            exporter_mock.return_value = MagicMock()
            create_a365_components()
        _, kwargs = exporter_mock.call_args
        self.assertTrue(kwargs["enable_durable_delivery"])

    @patch.dict(os.environ, {"ENABLE_A365_OBSERVABILITY_EXPORTER": "true"})
    def test_storage_directory_none_by_default(self):
        with patch("microsoft.opentelemetry.a365.core.exporters.agent365_exporter._Agent365Exporter") as exporter_mock:
            exporter_mock.return_value = MagicMock()
            create_a365_components()
        _, kwargs = exporter_mock.call_args
        self.assertIsNone(kwargs["storage_directory"])

    @patch.dict(os.environ, {"ENABLE_A365_OBSERVABILITY_EXPORTER": "true"})
    def test_empty_storage_directory_disables_only_buffering_end_to_end(self):
        from microsoft.opentelemetry.a365.core.exporters.agent365_exporter import logger

        handlers = create_a365_components(token_resolver=lambda a, t: "token", storage_directory="")
        exporter = handlers.span_processors[0].span_exporter
        try:
            with self.assertLogs(logger, level="ERROR") as logs:
                exporter._ensure_durable_initialized()
            self.assertIn("Durable delivery disabled", "\n".join(logs.output))
            self.assertFalse(exporter._enable_durable_delivery)
            self.assertIsNone(exporter._storage)
        finally:
            for processor in handlers.span_processors:
                processor.shutdown()


if __name__ == "__main__":
    unittest.main()
