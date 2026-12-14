# -------------------------------------------------------------------------
# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License. See License.txt in the project root for
# license information.
# --------------------------------------------------------------------------

"""Configuration options for the Agent365 span exporter.

Defines the tunable settings—such as the ingestion endpoint, authentication
token resolvers, and span-count batch limits—used to construct an Agent365
exporter.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Optional

from microsoft.opentelemetry.a365.core.exporters.token_resolver_context import TokenResolverContext


class Agent365ExporterOptions:
    """Configuration for Agent365Exporter.

    Either ``token_resolver`` or ``contextual_token_resolver`` must be set.
    When both are set, ``contextual_token_resolver`` takes precedence.

    Span truncation uses a fixed 1.25 MiB (1,310,720-byte) threshold, and
    estimated batch payloads target 2 MiB (2,097,152 bytes). These byte
    thresholds are internal and cannot be configured.
    """

    def __init__(
        self,
        cluster_category: str = "prod",
        token_resolver: Optional[Callable[[str, str], Optional[str]]] = None,
        contextual_token_resolver: Optional[Callable[[TokenResolverContext], Optional[str]]] = None,
        use_s2s_endpoint: bool = False,
        max_queue_size: int = 2048,
        scheduled_delay_ms: int = 5000,
        exporter_timeout_ms: int = 30000,
        max_export_batch_size: int = 512,
        disable_offline_storage: bool = False,
        storage_directory: Optional[str] = None,
    ):
        """
        Args:
            cluster_category: Cluster region argument. Defaults to 'prod'.
            token_resolver: Callable(agent_id, tenant_id) -> token string or None.
                Either this or ``contextual_token_resolver`` must be set.
                When both are set, ``contextual_token_resolver`` takes precedence.
            contextual_token_resolver: Callable(TokenResolverContext) -> token string or None.
                Provides rich context including the agentic user ID.
                Takes precedence over ``token_resolver`` when set.
            use_s2s_endpoint: Use the S2S endpoint instead of standard endpoint.
            max_queue_size: Maximum queue size for the batch processor.
            scheduled_delay_ms: Delay between export batches (ms).
            exporter_timeout_ms: Timeout for the export operation (ms).
            max_export_batch_size: Maximum batch size for export operations.
            disable_offline_storage: When True, disables durable delivery (no disk writes or
                replay). Defaults to False (storage enabled).
            storage_directory: Root for an Agent365-only ``a365`` cache subdirectory.
                None selects Azure Monitor's default path resolver with an Agent365
                namespace. Invalid configuration is logged during lazy initialization
                and disables only offline delivery. Defaults to None.
                Use separate sibling roots for Agent365 and Azure Monitor;
                shared or overlapping cache paths are unsupported and are not rejected.
        """
        self.cluster_category = cluster_category
        self.token_resolver = token_resolver
        self.contextual_token_resolver = contextual_token_resolver
        self.use_s2s_endpoint = use_s2s_endpoint
        self.max_queue_size = max_queue_size
        self.scheduled_delay_ms = scheduled_delay_ms
        self.exporter_timeout_ms = exporter_timeout_ms
        self.max_export_batch_size = max_export_batch_size
        self.disable_offline_storage = disable_offline_storage
        self.storage_directory = storage_directory
