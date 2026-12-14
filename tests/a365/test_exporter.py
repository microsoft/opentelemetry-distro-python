# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import microsoft.opentelemetry.a365.core.exporters.agent365_exporter as exporter_module
from opentelemetry.sdk.trace.export import SpanExportResult
from opentelemetry.trace import SpanKind, StatusCode

from microsoft.opentelemetry.a365.core.exporters.agent365_exporter import (
    _Agent365Exporter,
)
from microsoft.opentelemetry.a365.core.exporters.durable_delivery import (
    DeliveryDisposition,
    DeliveryResult,
    IdentityKey,
)
from microsoft.opentelemetry.a365.core.exporters.persistent_storage import DurableRecord


def _make_span(
    tenant_id="t1",
    agent_id="a1",
    name="test_span",
    trace_id=0x1234,
    span_id=0x5678,
    operation_name="invoke_agent",
):
    span = MagicMock()
    span.name = name
    attrs = {
        "microsoft.tenant.id": tenant_id,
        "gen_ai.agent.id": agent_id,
    }
    if operation_name is not None:
        attrs["gen_ai.operation.name"] = operation_name
    span.attributes = attrs

    ctx = MagicMock()
    ctx.trace_id = trace_id
    ctx.span_id = span_id
    span.context = ctx
    span.get_span_context.return_value = ctx

    span.parent = None
    span.kind = SpanKind.INTERNAL
    span.start_time = 1000000000
    span.end_time = 2000000000

    status = MagicMock()
    status.status_code = StatusCode.OK
    status.description = ""
    span.status = status

    span.events = []
    span.links = []

    scope = MagicMock()
    scope.name = "test_scope"
    scope.version = "1.0"
    span.instrumentation_scope = scope

    resource = MagicMock()
    resource.attributes = {"service.name": "test-service"}
    span.resource = resource

    return span


def make_exporter(token_resolver=None, **kwargs):
    """Build an exporter with durable delivery disabled by default.

    Durable delivery is disabled so tests do not create a real on-disk queue
    or spawn a replay thread. Durability-specific tests opt back in by setting
    ``exporter._storage`` (or passing ``enable_durable_delivery=True``).
    """
    if token_resolver is None and "contextual_token_resolver" not in kwargs:

        def default_token_resolver(_agent_id, _tenant_id):
            return "token"

        token_resolver = default_token_resolver

    kwargs.setdefault("enable_durable_delivery", False)
    return _Agent365Exporter(token_resolver=token_resolver, **kwargs)


def _delivered():
    return DeliveryResult(DeliveryDisposition.DELIVERED)


def _permanent():
    return DeliveryResult(DeliveryDisposition.PERMANENT)


def _retryable(retry_after=None):
    return DeliveryResult(DeliveryDisposition.RETRYABLE, retry_after)


def _make_durable_record(
    payload='{"resourceSpans":[]}',
    tenant_id="t1",
    agent_id="a1",
    agentic_user_id=None,
    use_s2s_endpoint=False,
):
    return DurableRecord(
        schema_version=2,
        tenant_id=tenant_id,
        agent_id=agent_id,
        agentic_user_id=agentic_user_id,
        use_s2s_endpoint=use_s2s_endpoint,
        payload=payload,
        created_at=1.0,
        record_id=1,
    )


class TestAgent365ExporterInit(unittest.TestCase):
    def test_raises_on_none_resolver(self):
        with self.assertRaises(ValueError):
            _Agent365Exporter(token_resolver=None)

    def test_rejects_removed_max_payload_bytes_option(self):
        with self.assertRaisesRegex(TypeError, "max_payload_bytes"):
            exporter = _Agent365Exporter(  # pylint: disable=unexpected-keyword-arg
                token_resolver=lambda a, t: "token",
                max_payload_bytes=2_097_152,  # type: ignore[call-arg]
            )
            exporter.shutdown()

    def test_creates_with_valid_resolver(self):
        exporter = make_exporter()
        self.assertIsNotNone(exporter)
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_pid_change_abandons_inherited_resources_and_reinitializes(self):
        exporter = make_exporter(enable_durable_delivery=True)
        old_session = MagicMock()
        old_storage = MagicMock()
        old_replay = MagicMock()
        exporter._session = old_session
        exporter._storage = old_storage
        exporter._replay = old_replay
        exporter._replay_started = True
        exporter._pid = -1

        exporter._check_fork_reinit()

        self.assertIsNot(exporter._session, old_session)
        self.assertIsNone(exporter._storage)
        self.assertIsNone(exporter._replay)
        self.assertFalse(exporter._replay_started)
        self.assertIn(old_session, exporter._fork_abandoned_resources)
        self.assertIn(old_storage, exporter._fork_abandoned_resources)
        self.assertIn(old_replay, exporter._fork_abandoned_resources)
        old_session.close.assert_not_called()
        old_storage.close.assert_not_called()
        old_replay.shutdown.assert_not_called()
        exporter.shutdown()

    @unittest.skipUnless(hasattr(os, "fork"), "requires POSIX fork")
    @patch.dict(os.environ, {}, clear=True)
    def test_forked_child_reopens_durable_resources_without_closing_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            exporter = _Agent365Exporter(
                token_resolver=lambda a, t: "token",
                storage_directory=Path(tmp),
                enable_durable_delivery=True,
            )
            exporter._ensure_durable_initialized()
            parent_storage = exporter._storage
            self.assertIsNotNone(parent_storage)
            read_fd, write_fd = os.pipe()
            child_pid = getattr(os, "fork")()
            if child_pid == 0:
                os.close(read_fd)
                try:
                    exporter._check_fork_reinit()
                    exporter._ensure_durable_initialized()
                    child_storage = exporter._storage
                    if child_storage is None or child_storage is parent_storage:
                        raise AssertionError("child did not reopen durable storage")
                    identity = IdentityKey("child-tenant", "child-agent", None, False)
                    if not child_storage.store(DurableRecord.new(identity, '{"child":true}')):
                        raise AssertionError("child could not persist after fork")
                    exporter.shutdown()
                    os.write(write_fd, b"ok")
                except BaseException as exc:  # pylint: disable=broad-exception-caught
                    # POSIX-only child diagnostics must report every failure
                    # before os._exit() bypasses normal test exception handling.
                    os.write(write_fd, repr(exc).encode("utf-8", errors="replace"))
                finally:
                    os.close(write_fd)
                    os._exit(0)

            os.close(write_fd)
            try:
                child_result = os.read(read_fd, 4096)
                _, status = os.waitpid(child_pid, 0)
                self.assertEqual(status, 0)
                self.assertEqual(child_result, b"ok")
                identity = IdentityKey("parent-tenant", "parent-agent", None, False)
                self.assertTrue(parent_storage.store(DurableRecord.new(identity, '{"parent":true}')))
            finally:
                os.close(read_fd)
                exporter.shutdown()


class TestAgent365ExporterExport(unittest.TestCase):
    @patch.dict(os.environ, {}, clear=True)
    def test_export_success(self):
        exporter = make_exporter()
        exporter._post_once = MagicMock(return_value=_delivered())
        result = exporter.export([_make_span()])
        self.assertEqual(result, SpanExportResult.SUCCESS)
        exporter._post_once.assert_called_once()
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_export_failure(self):
        exporter = make_exporter()
        exporter._post_once = MagicMock(return_value=_permanent())
        result = exporter.export([_make_span()])
        self.assertEqual(result, SpanExportResult.FAILURE)
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_export_no_identity_spans(self):
        exporter = make_exporter()
        span = MagicMock()
        span.attributes = {}
        result = exporter.export([span])
        self.assertEqual(result, SpanExportResult.SUCCESS)
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_export_after_shutdown(self):
        exporter = make_exporter()
        exporter.shutdown()
        result = exporter.export([_make_span()])
        self.assertEqual(result, SpanExportResult.FAILURE)

    @patch.dict(os.environ, {}, clear=True)
    def test_export_partitions_by_identity(self):
        exporter = make_exporter()
        exporter._post_once = MagicMock(return_value=_delivered())
        s1 = _make_span(tenant_id="t1", agent_id="a1")
        s2 = _make_span(tenant_id="t2", agent_id="a2")
        result = exporter.export([s1, s2])
        self.assertEqual(result, SpanExportResult.SUCCESS)
        self.assertEqual(exporter._post_once.call_count, 2)
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_permanent_first_chunk_stops_identity_but_later_identity_continues(self):
        exporter = make_exporter()
        exporter._post_once = MagicMock(side_effect=[_permanent(), _delivered(), _delivered()])
        first_identity_spans = [
            _make_span(tenant_id="t1", agent_id="a1", trace_id=1, span_id=1),
            _make_span(tenant_id="t1", agent_id="a1", trace_id=2, span_id=2),
        ]
        later_identity_span = _make_span(tenant_id="t2", agent_id="a2", trace_id=3, span_id=3)

        def split_first_identity(mapped_spans, *_args):
            if len(mapped_spans) == 2:
                return [[mapped_spans[0]], [mapped_spans[1]]]
            return [mapped_spans]

        with patch.object(exporter_module, "chunk_by_size", side_effect=split_first_identity):
            result = exporter.export([*first_identity_spans, later_identity_span])

        self.assertEqual(result, SpanExportResult.FAILURE)
        self.assertEqual(exporter._post_once.call_count, 2)
        second_url = exporter._post_once.call_args_list[1].args[0]
        self.assertIn("/tenants/t2/", second_url)
        self.assertIn("/agents/a2/", second_url)
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_token_resolver_called_with_agent_tenant(self):
        resolver = MagicMock(return_value="token123")
        exporter = make_exporter(token_resolver=resolver)
        exporter._post_once = MagicMock(return_value=_delivered())
        exporter.export([_make_span(tenant_id="my_tenant", agent_id="my_agent")])
        resolver.assert_called_once_with("my_agent", "my_tenant")
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_token_resolution_failure_without_storage_is_failure(self):
        resolver = MagicMock(side_effect=Exception("auth error"))
        exporter = make_exporter(token_resolver=resolver)
        exporter._post_once = MagicMock()
        result = exporter.export([_make_span()])
        self.assertEqual(result, SpanExportResult.FAILURE)
        exporter._post_once.assert_not_called()
        exporter.shutdown()

    @patch.dict(os.environ, {"A365_OBSERVABILITY_DOMAIN_OVERRIDE": "https://custom.host.com"})
    def test_domain_override(self):
        exporter = make_exporter()
        exporter._post_once = MagicMock(return_value=_delivered())
        exporter.export([_make_span()])
        url_arg = exporter._post_once.call_args[0][0]
        self.assertIn("custom.host.com", url_arg)
        exporter.shutdown()

    @patch.dict(os.environ, {"A365_OBSERVABILITY_DOMAIN_OVERRIDE": "http://plaintext.example.test"})
    def test_non_https_live_endpoint_fails_before_resolving_token(self):
        resolver = MagicMock(return_value="token")
        exporter = make_exporter(token_resolver=resolver)
        exporter._post_once = MagicMock(return_value=_delivered())
        result = exporter.export([_make_span()])
        self.assertEqual(result, SpanExportResult.FAILURE)
        resolver.assert_not_called()
        exporter._post_once.assert_not_called()
        exporter.shutdown()

    def test_dot_segment_identity_is_dropped_without_blocking_other_groups(self):
        for bad_tenant, bad_agent in ((".", "a1"), ("..", "a1"), ("t1", "."), ("t1", "..")):
            with self.subTest(tenant=bad_tenant, agent=bad_agent):
                resolver = MagicMock(return_value="token")
                exporter = make_exporter(token_resolver=resolver)
                exporter._post_once = MagicMock(return_value=_delivered())
                result = exporter.export(
                    [_make_span(tenant_id=bad_tenant, agent_id=bad_agent), _make_span(tenant_id="t2", agent_id="a2")]
                )
                self.assertEqual(result, SpanExportResult.FAILURE)
                resolver.assert_called_once_with("a2", "t2")
                self.assertEqual(exporter._post_once.call_count, 1)
                self.assertIn("/tenants/t2/", exporter._post_once.call_args[0][0])
                exporter.shutdown()

    def test_post_once_disables_redirects_and_keeps_response_detail_out_of_error_logs(self):
        exporter = make_exporter()
        exporter._session = MagicMock()
        exporter._session.post.return_value = _make_response(
            400, headers={"www-authenticate": "secret-challenge"}, text="secret-body"
        )
        logger_name = "microsoft.opentelemetry.a365.core.exporters.agent365_exporter"
        with self.assertLogs(logger_name, level="INFO") as logs:
            exporter._post_once("https://example.test/traces", "{}", {})
        self.assertFalse(exporter._session.post.call_args.kwargs["allow_redirects"])
        joined = "\n".join(logs.output)
        self.assertNotIn("secret-body", joined)
        self.assertNotIn("secret-challenge", joined)
        exporter.shutdown()


class TestAgent365ExporterBuildRequest(unittest.TestCase):
    @patch.dict(os.environ, {}, clear=True)
    def test_build_export_request_structure(self):
        exporter = make_exporter()
        span = _make_span()
        mapped_spans = exporter._map_and_truncate_spans([span])
        resource_attrs = exporter._get_resource_attributes([span])
        payload = exporter._build_envelope(mapped_spans, resource_attrs)
        self.assertIn("resourceSpans", payload)
        resource_spans = payload["resourceSpans"]
        self.assertEqual(len(resource_spans), 1)
        self.assertIn("scopeSpans", resource_spans[0])
        self.assertIn("resource", resource_spans[0])
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_map_span_basic_fields(self):
        exporter = make_exporter()
        span = _make_span(name="my_span")
        mapped = exporter._map_span(span)
        self.assertEqual(mapped["name"], "my_span")
        self.assertIn("traceId", mapped)
        self.assertIn("spanId", mapped)
        self.assertIn("status", mapped)
        self.assertIn("startTimeUnixNano", mapped)
        self.assertIn("endTimeUnixNano", mapped)
        exporter.shutdown()


class TestAgent365ExporterForceFlush(unittest.TestCase):
    @patch.dict(os.environ, {}, clear=True)
    def test_force_flush_returns_true(self):
        exporter = make_exporter()
        self.assertTrue(exporter.force_flush())
        exporter.shutdown()


class TestAgent365ExporterShutdown(unittest.TestCase):
    @patch.dict(os.environ, {}, clear=True)
    def test_double_shutdown_safe(self):
        exporter = make_exporter()
        exporter.shutdown()
        exporter.shutdown()  # should not raise

    @patch.dict(os.environ, {}, clear=True)
    def test_shutdown_closes_replay_storage_and_session_once(self):
        exporter = make_exporter()
        replay = MagicMock()
        storage = MagicMock()
        session = MagicMock()
        exporter._replay = replay
        exporter._storage = storage
        exporter._session = session

        exporter.shutdown()
        exporter.shutdown()

        replay.shutdown.assert_called_once()
        storage.close.assert_called_once()
        session.close.assert_called_once()


class TestAgent365ExporterActiveReplayShutdown(unittest.TestCase):
    """Active replay work must never observe closed storage/session, and
    concurrent exporter.shutdown() callers must close resources exactly once.

    These use a real ReplayCoordinator/PersistentStorage (not mocks) so the
    thread ordering, not just call counts, is what is actually verified.
    """

    def _make_durable_exporter_with_pending_record(self, storage_dir):
        storage_dir.mkdir(parents=True, exist_ok=True)
        exporter = _Agent365Exporter(
            token_resolver=lambda a, t: "token",
            storage_directory=storage_dir,
            enable_durable_delivery=True,
        )
        exporter._ensure_durable_initialized()
        identity = IdentityKey(tenant_id="t1", agent_id="a1", agentic_user_id=None, use_s2s_endpoint=False)
        stored = exporter._storage.store(DurableRecord.new(identity, '{"resourceSpans":[]}'))
        self.assertTrue(stored)
        return exporter

    @staticmethod
    def _block_replay_send(exporter):
        """Make the *coordinator's* send callable block on an event.

        Patching ``coordinator._send`` (read fresh on every ``run_once()``
        call) rather than ``exporter._replay_record`` (already captured by
        value when the coordinator was constructed) so the blocking stub is
        guaranteed to be what the replay thread actually invokes.
        """
        entered = threading.Event()
        release = threading.Event()

        def blocking_send(record):
            del record
            entered.set()
            release.wait()
            return _delivered()

        exporter._replay._send = blocking_send
        return entered, release

    @patch.dict(os.environ, {}, clear=True)
    def test_shutdown_waits_for_active_replay_send_before_closing_storage_and_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            exporter = self._make_durable_exporter_with_pending_record(Path(tmp))
            entered, release = self._block_replay_send(exporter)

            storage_close = MagicMock(wraps=exporter._storage.close)
            exporter._storage.close = storage_close
            session_close = MagicMock(wraps=exporter._session.close)
            exporter._session.close = session_close

            exporter._replay.start()
            self.assertTrue(entered.wait(5.0), "replay never reached the blocking send")

            shutdown_thread = threading.Thread(target=exporter.shutdown)
            shutdown_thread.start()
            try:
                # Outlast the old fixed five-second bounded join: a correct
                # implementation must keep waiting for the active replay send
                # indefinitely instead of giving up and closing anyway.
                time.sleep(5.5)
                self.assertTrue(shutdown_thread.is_alive())
                storage_close.assert_not_called()
                session_close.assert_not_called()
            finally:
                release.set()
                shutdown_thread.join(5.0)

            self.assertFalse(shutdown_thread.is_alive())
            storage_close.assert_called_once()
            session_close.assert_called_once()

    @patch.dict(os.environ, {}, clear=True)
    def test_concurrent_shutdown_callers_close_storage_and_session_exactly_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            exporter = self._make_durable_exporter_with_pending_record(Path(tmp))
            entered, release = self._block_replay_send(exporter)

            storage_close = MagicMock(wraps=exporter._storage.close)
            exporter._storage.close = storage_close
            session_close = MagicMock(wraps=exporter._session.close)
            exporter._session.close = session_close

            exporter._replay.start()
            self.assertTrue(entered.wait(5.0), "replay never reached the blocking send")

            shutdown_threads = [threading.Thread(target=exporter.shutdown) for _ in range(2)]
            for thread in shutdown_threads:
                thread.start()
            try:
                time.sleep(0.3)
                for thread in shutdown_threads:
                    self.assertTrue(thread.is_alive())
                storage_close.assert_not_called()
                session_close.assert_not_called()
            finally:
                release.set()
                for thread in shutdown_threads:
                    thread.join(5.0)

            for thread in shutdown_threads:
                self.assertFalse(thread.is_alive())
            storage_close.assert_called_once()
            session_close.assert_called_once()

    @patch.dict(os.environ, {}, clear=True)
    def test_shutdown_sets_completion_event_when_owner_cleanup_raises_baseexception(self):
        class CleanupInterrupted(BaseException):
            pass

        exporter = make_exporter()
        replay = MagicMock()
        storage = MagicMock()
        exporter._replay = replay
        exporter._storage = storage

        owner_started = threading.Event()
        owner_errors = []

        def raising_shutdown(_timeout):
            owner_started.set()
            raise CleanupInterrupted("owner cleanup interrupted")

        replay.shutdown.side_effect = raising_shutdown

        def call_owner_shutdown():
            try:
                exporter.shutdown()
            except BaseException as exc:  # pylint: disable=broad-exception-caught
                owner_errors.append(exc)

        owner_thread = threading.Thread(target=call_owner_shutdown)
        owner_thread.start()
        self.assertTrue(owner_started.wait(5.0), "shutdown owner never reached replay cleanup")

        follower_done = threading.Event()
        follower_errors = []

        def call_follower_shutdown():
            try:
                exporter.shutdown()
            except BaseException as exc:  # pylint: disable=broad-exception-caught
                follower_errors.append(exc)
            finally:
                follower_done.set()

        follower_thread = threading.Thread(target=call_follower_shutdown)
        follower_thread.start()

        owner_thread.join(5.0)
        follower_thread.join(5.0)

        self.assertFalse(owner_thread.is_alive())
        self.assertFalse(follower_thread.is_alive(), "future shutdown caller blocked forever")
        self.assertEqual(len(owner_errors), 1)
        self.assertIsInstance(owner_errors[0], CleanupInterrupted)
        self.assertEqual(follower_errors, [])
        storage.close.assert_not_called()


class TestAgent365ExporterS2S(unittest.TestCase):
    @patch.dict(os.environ, {}, clear=True)
    def test_s2s_endpoint_url(self):
        exporter = make_exporter(use_s2s_endpoint=True)
        exporter._post_once = MagicMock(return_value=_delivered())
        exporter.export([_make_span()])
        url_arg = exporter._post_once.call_args[0][0]
        self.assertIn("/observabilityService/", url_arg)
        exporter.shutdown()


class TestAgent365ExporterFiltering(unittest.TestCase):
    @patch.dict(os.environ, {}, clear=True)
    def test_export_no_eligible_spans_logs_info(self):
        exporter = make_exporter()
        span = MagicMock()
        span.attributes = {}
        with patch("microsoft.opentelemetry.a365.core.exporters.agent365_exporter.logger") as mock_logger:
            result = exporter.export([span])
        self.assertEqual(result, SpanExportResult.SUCCESS)
        mock_logger.info.assert_called_with("No eligible genAI spans to export; nothing exported.")
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_export_filters_out_non_genai_spans(self):
        """Spans without a known gen_ai.operation.name are filtered out."""
        exporter = make_exporter()
        exporter._post_once = MagicMock(return_value=_delivered())
        genai_span = _make_span(name="genai_span", trace_id=1, span_id=2)
        no_op_span = _make_span(name="http_span", trace_id=3, span_id=4, operation_name=None)
        unknown_op_span = _make_span(name="db_span", trace_id=5, span_id=6, operation_name="some_random_op")

        result = exporter.export([genai_span, no_op_span, unknown_op_span])

        self.assertEqual(result, SpanExportResult.SUCCESS)
        exporter._post_once.assert_called_once()
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_export_filters_out_only_non_genai_spans_returns_success(self):
        """When all spans are filtered out, export returns SUCCESS without HTTP call."""
        exporter = make_exporter()
        exporter._post_once = MagicMock(return_value=_delivered())
        spans = [
            _make_span(name="http_span", operation_name=None),
            _make_span(name="db_span", operation_name="other"),
        ]

        result = exporter.export(spans)

        self.assertEqual(result, SpanExportResult.SUCCESS)
        exporter._post_once.assert_not_called()
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_export_includes_inference_operation_type_chat_spans(self):
        """Spans with InferenceOperationType.CHAT value ('Chat') are kept without normalization."""
        exporter = make_exporter()
        exporter._post_once = MagicMock(return_value=_delivered())
        chat_span = _make_span(name="chat_span", trace_id=1, span_id=2, operation_name="Chat")

        result = exporter.export([chat_span])

        self.assertEqual(result, SpanExportResult.SUCCESS)
        exporter._post_once.assert_called_once()
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_export_filters_out_legacy_non_chat_operation_names(self):
        """Noncanonical TextCompletion / GenerateContent names remain filtered out."""
        exporter = make_exporter()
        exporter._post_once = MagicMock(return_value=_delivered())
        text_completion_span = _make_span(
            name="text_completion_span", trace_id=3, span_id=4, operation_name="TextCompletion"
        )
        generate_content_span = _make_span(
            name="generate_content_span", trace_id=5, span_id=6, operation_name="GenerateContent"
        )

        result = exporter.export([text_completion_span, generate_content_span])

        self.assertEqual(result, SpanExportResult.SUCCESS)
        exporter._post_once.assert_not_called()
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_export_does_not_normalize_canonical_operation_names(self):
        """Canonical operation names, including non-chat inference, are exported unchanged."""
        exporter = make_exporter()
        exporter._post_once = MagicMock(return_value=_delivered())
        try:
            for op in (
                "invoke_agent",
                "execute_tool",
                "output_messages",
                "chat",
                "text_completion",
                "generate_content",
            ):
                with self.subTest(operation_name=op):
                    exporter._post_once.reset_mock()
                    span = _make_span(name=f"{op}_span", trace_id=1, span_id=2, operation_name=op)
                    result = exporter.export([span])
                    self.assertEqual(result, SpanExportResult.SUCCESS)
                    exporter._post_once.assert_called_once()
                    self.assertEqual(span.attributes["gen_ai.operation.name"], op)
        finally:
            exporter.shutdown()


# ---------------------------------------------------------------------------
# Durable delivery integration (classified single-send + storage + gate).
# ---------------------------------------------------------------------------


class TestAgent365ExporterDurableDelivery(unittest.TestCase):
    @patch.dict(os.environ, {}, clear=True)
    def test_retryable_failure_returns_success_when_payload_is_stored(self):
        exporter = make_exporter()
        exporter._post_once = MagicMock(return_value=_retryable(30))
        exporter._storage = MagicMock()
        exporter._storage.store.return_value = True
        self.assertIs(exporter.export([_make_span()]), SpanExportResult.SUCCESS)
        exporter._storage.store.assert_called_once()
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_retryable_failure_returns_failure_when_storage_unavailable(self):
        exporter = make_exporter()
        exporter._post_once = MagicMock(return_value=_retryable(30))
        exporter._storage = MagicMock()
        exporter._storage.store.return_value = False
        self.assertIs(exporter.export([_make_span()]), SpanExportResult.FAILURE)
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_retryable_failure_is_failure_when_storage_disabled(self):
        # Durable delivery disabled => _storage is None => must surface failure.
        exporter = make_exporter()
        self.assertIsNone(exporter._storage)
        exporter._post_once = MagicMock(return_value=_retryable(30))
        self.assertIs(exporter.export([_make_span()]), SpanExportResult.FAILURE)
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_permanent_failure_is_not_stored(self):
        exporter = make_exporter()
        exporter._post_once = MagicMock(return_value=_permanent())
        exporter._storage = MagicMock()
        self.assertIs(exporter.export([_make_span()]), SpanExportResult.FAILURE)
        exporter._storage.store.assert_not_called()
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_token_resolver_exception_is_stored_and_returns_success(self):
        resolver = MagicMock(side_effect=Exception("auth error"))
        exporter = make_exporter(token_resolver=resolver)
        exporter._post_once = MagicMock()
        exporter._storage = MagicMock()
        exporter._storage.store.return_value = True
        self.assertIs(exporter.export([_make_span()]), SpanExportResult.SUCCESS)
        exporter._storage.store.assert_called_once()
        exporter._post_once.assert_not_called()
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_empty_token_is_permanent_and_not_sent_or_stored(self):
        exporter = make_exporter(token_resolver=lambda a, t: None)
        exporter._post_once = MagicMock()
        exporter._storage = MagicMock()
        self.assertIs(exporter.export([_make_span()]), SpanExportResult.FAILURE)
        exporter._post_once.assert_not_called()
        exporter._storage.store.assert_not_called()
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_gate_rejection_persists_without_sending(self):
        exporter = make_exporter()
        exporter._gate = MagicMock()
        exporter._gate.try_acquire.return_value = False
        exporter._post_once = MagicMock()
        exporter._storage = MagicMock()
        exporter._storage.store.return_value = True
        self.assertIs(exporter.export([_make_span()]), SpanExportResult.SUCCESS)
        exporter._post_once.assert_not_called()
        exporter._storage.store.assert_called_once()
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_successful_persistence_wakes_replay(self):
        exporter = make_exporter()
        exporter._post_once = MagicMock(return_value=_retryable(30))
        exporter._storage = MagicMock()
        exporter._storage.store.return_value = True
        exporter._replay = MagicMock()
        exporter.export([_make_span()])
        exporter._replay.wake.assert_called()
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_post_once_exception_releases_probe_and_persists(self):
        """If _post_once raises unexpectedly, the acquired gate probe must be
        released (so the identity is not permanently blocked) and the payload
        must be persisted for later replay."""
        exporter = make_exporter()
        exporter._gate = MagicMock()
        exporter._gate.try_acquire.return_value = True
        exporter._post_once = MagicMock(side_effect=RuntimeError("boom"))
        exporter._storage = MagicMock()
        exporter._storage.store.return_value = True

        # A stored payload after an unexpected send error counts as success.
        self.assertIs(exporter.export([_make_span()]), SpanExportResult.SUCCESS)
        exporter._storage.store.assert_called_once()
        exporter._gate.release_probe.assert_called_once()
        # The probe we acquired must not be recorded as a success/failure.
        exporter._gate.record_success.assert_not_called()
        exporter._gate.record_retryable_failure.assert_not_called()
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_post_once_exception_is_failure_when_storage_unavailable(self):
        """An unexpected _post_once error with no durable storage still releases
        the probe and surfaces failure (payload dropped)."""
        exporter = make_exporter()
        exporter._gate = MagicMock()
        exporter._gate.try_acquire.return_value = True
        exporter._post_once = MagicMock(side_effect=RuntimeError("boom"))
        exporter._storage = MagicMock()
        exporter._storage.store.return_value = False

        self.assertIs(exporter.export([_make_span()]), SpanExportResult.FAILURE)
        exporter._gate.release_probe.assert_called_once()
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_probe_not_leaked_across_exports_when_post_once_raises(self):
        """A real gate must remain acquirable after an unexpected send error,
        proving the half-open probe is not leaked."""
        exporter = make_exporter()
        exporter._storage = MagicMock()
        exporter._storage.store.return_value = True
        exporter._post_once = MagicMock(side_effect=RuntimeError("boom"))

        # First export: the send raises; the probe must be released.
        exporter.export([_make_span()])

        # Second export with a working send must be able to acquire the probe
        # (the real gate would refuse if the probe were still held).
        exporter._post_once = MagicMock(return_value=_delivered())
        self.assertIs(exporter.export([_make_span()]), SpanExportResult.SUCCESS)
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_replay_rebuilds_endpoint_from_current_exporter_settings(self):
        exporter = make_exporter()
        exporter._domain_override = "https://current.example.test"
        exporter._post_once = MagicMock(return_value=_delivered())

        result = exporter._replay_record(_make_durable_record())

        self.assertIs(result.disposition, DeliveryDisposition.DELIVERED)
        sent_url = exporter._post_once.call_args[0][0]
        expected_url = "https://current.example.test/observability/tenants/t1/" + (
            "otlp/agents/a1/traces?api-version=1"
        )
        self.assertEqual(
            sent_url,
            expected_url,
        )
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_plaintext_replay_endpoint_raises_before_resolving_token_or_sending(self):
        resolver = MagicMock(return_value="token")
        exporter = make_exporter(token_resolver=resolver)
        exporter._domain_override = "http://plaintext.example.test"
        exporter._post_once = MagicMock()

        self.assertTrue(hasattr(exporter_module, "ReplayEndpointError"))
        with self.assertRaises(exporter_module.ReplayEndpointError):
            exporter._replay_record(_make_durable_record())

        resolver.assert_not_called()
        exporter._post_once.assert_not_called()
        exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_dot_segment_replay_identity_is_dropped_before_resolving_token(self):
        for bad_tenant, bad_agent in ((".", "a1"), ("..", "a1"), ("t1", "."), ("t1", "..")):
            with self.subTest(tenant=bad_tenant, agent=bad_agent):
                resolver = MagicMock(return_value="token")
                exporter = make_exporter(token_resolver=resolver)
                exporter._post_once = MagicMock()
                result = exporter._replay_record(_make_durable_record(tenant_id=bad_tenant, agent_id=bad_agent))
                self.assertIs(result.disposition, DeliveryDisposition.PERMANENT)
                resolver.assert_not_called()
                exporter._post_once.assert_not_called()
                exporter.shutdown()


class TestAgent365ExporterStorageDirectory(unittest.TestCase):
    """End-to-end behavior of the storage_directory option and no-leak checks."""

    @patch.dict(os.environ, {}, clear=True)
    def test_invalid_roots_disable_only_offline_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            file_root = root / "file"
            file_root.touch()
            for storage_dir in ("", "  ", 123, file_root):
                with self.subTest(storage_directory=storage_dir):
                    exporter = _Agent365Exporter(
                        token_resolver=lambda a, t: "token",
                        storage_directory=storage_dir,
                        enable_durable_delivery=True,
                    )
                    exporter._post_once = MagicMock(return_value=_delivered())  # type: ignore[method-assign]
                    try:
                        with self.assertLogs(exporter_module.logger, level="ERROR") as logs:
                            self.assertIs(exporter.export([_make_span()]), SpanExportResult.SUCCESS)
                        self.assertIn("Durable delivery disabled", "\n".join(logs.output))
                        self.assertFalse(exporter._enable_durable_delivery)
                        self.assertIsNone(exporter._storage)
                        self.assertIsNone(exporter._replay)
                        with patch.object(exporter_module, "PersistentStorage") as storage:
                            self.assertIs(exporter.export([_make_span()]), SpanExportResult.SUCCESS)
                            storage.assert_not_called()
                        exporter._post_once.return_value = _retryable(30)
                        self.assertIs(exporter.export([_make_span()]), SpanExportResult.FAILURE)
                    finally:
                        exporter.shutdown()
            self.assertEqual([p.name for p in root.iterdir()], ["file"])

    @patch.dict(os.environ, {}, clear=True)
    @unittest.skipIf(os.name == "nt", "Unix configured-root validation")
    def test_symlinked_root_disables_only_offline_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            target.mkdir(mode=0o750)
            root = Path(tmp) / "root"
            root.symlink_to(target, target_is_directory=True)
            before = target.stat().st_mode
            exporter = _Agent365Exporter(token_resolver=lambda a, t: "token", storage_directory=root)
            exporter._post_once = MagicMock(return_value=_delivered())  # type: ignore[method-assign]
            try:
                with self.assertLogs(exporter_module.logger, level="ERROR") as logs:
                    self.assertIs(exporter.export([_make_span()]), SpanExportResult.SUCCESS)
                self.assertIn("storage root", "\n".join(logs.output))
                self.assertFalse(exporter._enable_durable_delivery)
                self.assertIsNone(exporter._storage)
                self.assertIsNone(exporter._replay)
            finally:
                exporter.shutdown()
            self.assertEqual(target.stat().st_mode, before)
            self.assertEqual(list(target.iterdir()), [])

    @patch.dict(os.environ, {}, clear=True)
    def test_storage_initialization_failure_keeps_online_export_running(self):
        exporter = _Agent365Exporter(token_resolver=lambda a, t: "token")
        exporter._post_once = MagicMock(return_value=_delivered())  # type: ignore[method-assign]
        try:
            with (
                patch.object(exporter_module, "PersistentStorage", side_effect=OSError("disk unavailable")) as storage,
                self.assertLogs(exporter_module.logger, level="ERROR") as logs,
            ):
                self.assertIs(exporter.export([_make_span()]), SpanExportResult.SUCCESS)
                self.assertIs(exporter.export([_make_span()]), SpanExportResult.SUCCESS)
                storage.assert_called_once()
            self.assertIn("disk unavailable", "\n".join(logs.output))
            self.assertIsNone(exporter._storage)
            self.assertIsNone(exporter._replay)
        finally:
            exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_storage_directory_is_honored_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage_dir = Path(tmp) / "queue"
            storage_dir.mkdir()
            exporter = _Agent365Exporter(
                token_resolver=lambda a, t: "token",
                storage_directory=storage_dir,
                enable_durable_delivery=True,
            )
            exporter._ensure_durable_initialized()
            self.assertEqual(exporter._storage.directory, storage_dir / "a365")
            self.assertTrue((storage_dir / "a365").is_dir())
            exporter.shutdown()

    def test_explicit_disablement_bypasses_invalid_storage_configuration(self):
        for root in (None, "", " ", "relative-root"):
            with self.subTest(root=root):
                exporter = _Agent365Exporter(
                    token_resolver=lambda a, t: "token",
                    storage_directory=root,
                    enable_durable_delivery=False,
                )
                exporter._post_once = MagicMock(return_value=_delivered())  # type: ignore[method-assign]
                try:
                    with patch.object(exporter_module, "PersistentStorage") as storage:
                        self.assertIs(exporter.export([_make_span()]), SpanExportResult.SUCCESS)
                        storage.assert_not_called()
                        self.assertIsNone(exporter._replay)
                finally:
                    exporter.shutdown()

    @patch.dict(os.environ, {}, clear=True)
    def test_no_disk_writes_when_durable_delivery_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage_dir = Path(tmp) / "queue"
            exporter = _Agent365Exporter(
                token_resolver=lambda a, t: "token",
                storage_directory=storage_dir,
                enable_durable_delivery=False,
            )
            exporter._post_once = MagicMock(return_value=_retryable(30))  # type: ignore[method-assign]
            # A retryable failure with storage disabled must surface FAILURE and
            # must not create any on-disk queue.
            self.assertIs(exporter.export([_make_span()]), SpanExportResult.FAILURE)
            self.assertIsNone(exporter._storage)
            self.assertFalse(storage_dir.exists())
            exporter.shutdown()


# ---------------------------------------------------------------------------
# Network statsbeat — recorded inside the classified single-send _post_once.
# ---------------------------------------------------------------------------


def _make_response(status_code, headers=None, text=""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.text = text
    return resp


class TestNetworkStatsbeatHook(unittest.TestCase):
    URL = "https://agent365.svc.cloud.microsoft/api/v1/spans"
    HOST = "agent365.svc.cloud.microsoft"
    ENDPOINT = "a365"

    def setUp(self):
        from microsoft.opentelemetry._sdkstats._utils import reset_all

        reset_all()

    def tearDown(self):
        from microsoft.opentelemetry._sdkstats._utils import reset_all

        reset_all()

    @patch("microsoft.opentelemetry.a365.core.exporters.agent365_exporter.is_sdkstats_enabled", return_value=True)
    def test_success_records_success(self, _enabled):
        from microsoft.opentelemetry._sdkstats._utils import REQUEST_SUCCESS_NAME, drain

        exporter = make_exporter()
        exporter._session = MagicMock()
        exporter._session.post.return_value = _make_response(200)
        result = exporter._post_once(self.URL, "{}", {})
        self.assertIs(result.disposition, DeliveryDisposition.DELIVERED)
        self.assertEqual(drain(REQUEST_SUCCESS_NAME), {(self.ENDPOINT, self.HOST): 1})
        exporter.shutdown()

    @patch("microsoft.opentelemetry.a365.core.exporters.agent365_exporter.is_sdkstats_enabled", return_value=True)
    def test_non_2xx_does_not_record_success(self, _enabled):
        from microsoft.opentelemetry._sdkstats._utils import REQUEST_SUCCESS_NAME, drain

        exporter = make_exporter()
        exporter._session = MagicMock()
        exporter._session.post.return_value = _make_response(404)
        exporter._post_once(self.URL, "{}", {})
        self.assertEqual(drain(REQUEST_SUCCESS_NAME), {})
        exporter.shutdown()

    @patch("microsoft.opentelemetry.a365.core.exporters.agent365_exporter.is_sdkstats_enabled", return_value=False)
    def test_disabled_does_not_record(self, _enabled):
        from microsoft.opentelemetry._sdkstats._utils import REQUEST_SUCCESS_NAME, drain

        exporter = make_exporter()
        exporter._session = MagicMock()
        exporter._session.post.return_value = _make_response(200)
        exporter._post_once(self.URL, "{}", {})
        self.assertEqual(drain(REQUEST_SUCCESS_NAME), {})
        exporter.shutdown()

    @patch("microsoft.opentelemetry.a365.core.exporters.agent365_exporter.is_sdkstats_enabled", return_value=True)
    def test_success_records_duration(self, _enabled):
        from microsoft.opentelemetry._sdkstats._utils import REQUEST_DURATION_NAME, drain

        exporter = make_exporter()
        exporter._session = MagicMock()
        exporter._session.post.return_value = _make_response(200)
        exporter._post_once(self.URL, "{}", {})

        snap = drain(REQUEST_DURATION_NAME)
        self.assertEqual(set(snap.keys()), {(self.ENDPOINT, self.HOST)})
        total_seconds, count = snap[(self.ENDPOINT, self.HOST)]
        self.assertEqual(count, 1)
        self.assertGreaterEqual(total_seconds, 0)
        exporter.shutdown()

    @patch("microsoft.opentelemetry.a365.core.exporters.agent365_exporter.is_sdkstats_enabled", return_value=True)
    def test_permanent_status_records_failure(self, _enabled):
        from microsoft.opentelemetry._sdkstats._utils import REQUEST_FAILURE_NAME, drain

        exporter = make_exporter()
        exporter._session = MagicMock()
        exporter._session.post.return_value = _make_response(400)
        result = exporter._post_once(self.URL, "{}", {})
        self.assertIs(result.disposition, DeliveryDisposition.PERMANENT)
        self.assertEqual(drain(REQUEST_FAILURE_NAME), {(self.ENDPOINT, self.HOST, 400): 1})
        exporter.shutdown()

    @patch("microsoft.opentelemetry.a365.core.exporters.agent365_exporter.is_sdkstats_enabled", return_value=True)
    def test_throttle_status_records_throttle(self, _enabled):
        from microsoft.opentelemetry._sdkstats._utils import REQUEST_THROTTLE_NAME, drain

        exporter = make_exporter()
        exporter._session = MagicMock()
        exporter._session.post.return_value = _make_response(402)
        result = exporter._post_once(self.URL, "{}", {})
        self.assertIs(result.disposition, DeliveryDisposition.PERMANENT)
        self.assertEqual(drain(REQUEST_THROTTLE_NAME), {(self.ENDPOINT, self.HOST, 402): 1})
        exporter.shutdown()

    @patch("microsoft.opentelemetry.a365.core.exporters.agent365_exporter.is_sdkstats_enabled", return_value=True)
    def test_retryable_5xx_records_retry(self, _enabled):
        from microsoft.opentelemetry._sdkstats._utils import REQUEST_RETRY_NAME, drain

        exporter = make_exporter()
        exporter._session = MagicMock()
        exporter._session.post.return_value = _make_response(503)
        result = exporter._post_once(self.URL, "{}", {})
        self.assertIs(result.disposition, DeliveryDisposition.RETRYABLE)
        self.assertEqual(drain(REQUEST_RETRY_NAME), {(self.ENDPOINT, self.HOST, 503): 1})
        exporter.shutdown()

    @patch("microsoft.opentelemetry.a365.core.exporters.agent365_exporter.is_sdkstats_enabled", return_value=True)
    def test_retryable_401_records_retry(self, _enabled):
        from microsoft.opentelemetry._sdkstats._utils import REQUEST_RETRY_NAME, drain

        exporter = make_exporter()
        exporter._session = MagicMock()
        exporter._session.post.return_value = _make_response(401)
        result = exporter._post_once(self.URL, "{}", {})
        self.assertIs(result.disposition, DeliveryDisposition.RETRYABLE)
        self.assertEqual(drain(REQUEST_RETRY_NAME), {(self.ENDPOINT, self.HOST, 401): 1})
        exporter.shutdown()

    @patch("microsoft.opentelemetry.a365.core.exporters.agent365_exporter.is_sdkstats_enabled", return_value=True)
    def test_retry_after_header_is_parsed_without_sleeping(self, _enabled):
        exporter = make_exporter()
        exporter._session = MagicMock()
        exporter._session.post.return_value = _make_response(429, headers={"Retry-After": "42"})
        with patch("microsoft.opentelemetry.a365.core.exporters.agent365_exporter.time.sleep") as mock_sleep:
            result = exporter._post_once(self.URL, "{}", {})
        self.assertIs(result.disposition, DeliveryDisposition.RETRYABLE)
        self.assertEqual(result.retry_after, 42.0)
        mock_sleep.assert_not_called()
        exporter.shutdown()

    @patch("microsoft.opentelemetry.a365.core.exporters.agent365_exporter.is_sdkstats_enabled", return_value=True)
    def test_request_exception_records_exception_and_duration(self, _enabled):
        import requests

        from microsoft.opentelemetry._sdkstats._utils import (
            REQUEST_DURATION_NAME,
            REQUEST_EXCEPTION_NAME,
            drain,
        )

        exporter = make_exporter()
        exporter._session = MagicMock()
        exporter._session.post.side_effect = requests.ConnectionError("boom")
        result = exporter._post_once(self.URL, "{}", {})

        self.assertIs(result.disposition, DeliveryDisposition.RETRYABLE)
        # Single send => exception recorded exactly once.
        self.assertEqual(
            drain(REQUEST_EXCEPTION_NAME),
            {(self.ENDPOINT, self.HOST, "ConnectionError"): 1},
        )
        snap = drain(REQUEST_DURATION_NAME)
        self.assertEqual(set(snap.keys()), {(self.ENDPOINT, self.HOST)})
        _total, count = snap[(self.ENDPOINT, self.HOST)]
        self.assertEqual(count, 1)
        exporter.shutdown()

    @patch("microsoft.opentelemetry.a365.core.exporters.agent365_exporter.is_sdkstats_enabled", return_value=False)
    def test_403_insufficient_scope_logs_actionable_message(self, _enabled):
        """HTTP 403 with insufficient_scope logs an actionable message with doc links."""
        exporter = make_exporter()
        exporter._session = MagicMock()
        exporter._session.post.return_value = _make_response(
            403,
            headers={
                "www-authenticate": (
                    'Bearer error="insufficient_scope", '
                    'error_description="Required app role: Agent365.Observability.OtelWrite", '
                    'scope="Agent365.Observability.OtelWrite"'
                ),
                "x-ms-correlation-id": "test-correlation-id",
            },
        )
        with self.assertLogs("microsoft.opentelemetry.a365.core.exporters.agent365_exporter", level="ERROR") as log:
            result = exporter._post_once(self.URL, "{}", {})

        self.assertIs(result.disposition, DeliveryDisposition.PERMANENT)
        self.assertEqual(len(log.output), 1)
        msg = log.output[0]
        self.assertIn("Agent365.Observability.OtelWrite", msg)
        self.assertIn("https://aka.ms/a365-403", msg)
        self.assertIn("https://aka.ms/foundry-grant-agent-365-permissions", msg)
        self.assertIn("Foundry", msg)
        exporter.shutdown()

    @patch("microsoft.opentelemetry.a365.core.exporters.agent365_exporter.is_sdkstats_enabled", return_value=False)
    def test_disabled_records_no_metrics(self, _enabled):
        """When sdkstats is disabled, none of the helpers fire."""
        from microsoft.opentelemetry._sdkstats._utils import (
            REQUEST_DURATION_NAME,
            REQUEST_FAILURE_NAME,
            REQUEST_RETRY_NAME,
            REQUEST_THROTTLE_NAME,
            drain,
        )

        exporter = make_exporter()
        exporter._session = MagicMock()
        exporter._session.post.return_value = _make_response(503)
        exporter._post_once(self.URL, "{}", {})

        self.assertEqual(drain(REQUEST_DURATION_NAME), {})
        self.assertEqual(drain(REQUEST_FAILURE_NAME), {})
        self.assertEqual(drain(REQUEST_RETRY_NAME), {})
        self.assertEqual(drain(REQUEST_THROTTLE_NAME), {})
        exporter.shutdown()


if __name__ == "__main__":
    unittest.main()
