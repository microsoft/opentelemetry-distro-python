# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Route traces, span events, and logs to two resources. See the adjacent README."""

import logging
import os

from opentelemetry import trace

from microsoft.opentelemetry import use_microsoft_opentelemetry


def main() -> None:
    os.environ["APPLICATIONINSIGHTS_EXPERIMENTAL_FEATURES"] = "multi_endpoint_routing"
    use_microsoft_opentelemetry(
        enable_azure_monitor=True,
        azure_monitor_enable_live_metrics=False,
    )
    tracer = trace.get_tracer(__name__)
    logger = logging.getLogger("routing-sample")
    logger.setLevel(logging.INFO)
    for name in ("ONE", "TWO"):
        role = f"routing-{name.lower()}"
        destination = {
            "microsoft.instrumentation_key": os.environ[f"ROUTING_{name}_INSTRUMENTATION_KEY"],
            "microsoft.ingestion_endpoint": os.environ[f"ROUTING_{name}_INGESTION_ENDPOINT"],
            "microsoft.multi_endpoint_cloud_role": role,
        }
        with tracer.start_as_current_span(f"routing-operation-{name.lower()}", attributes=destination) as span:
            span.add_event("routed-event")
            logger.info("Routed log for %s", role, extra=destination)

    print("Telemetry recorded for the two destinations. The SDK handles export on normal process exit.")


if __name__ == "__main__":
    main()
