# Azure Monitor multi-endpoint routing sample

The [app](app.py) sends traces, span events, and logs to two Application Insights
resources using one distro setup call.

## Prerequisites

- Python 3.10 or later with a routing-enabled build of `microsoft-opentelemetry`
  installed. The exporter is included as a distro dependency.
- Two Application Insights resources with local authentication enabled.

## Configure and run

Run these commands from the repository root. Replace the placeholders with
`InstrumentationKey` and `IngestionEndpoint` values from each resource's connection
string. The commands use the repository's `.venv`; use your distro environment
if different. Running the sample **sends real telemetry** to these resources.

```powershell
$env:ROUTING_ONE_INSTRUMENTATION_KEY = "<resource-one-instrumentation-key>"
$env:ROUTING_ONE_INGESTION_ENDPOINT = "https://<resource-one-ingestion-host>/"
$env:ROUTING_TWO_INSTRUMENTATION_KEY = "<resource-two-instrumentation-key>"
$env:ROUTING_TWO_INGESTION_ENDPOINT = "https://<resource-two-ingestion-host>/"
$env:OTEL_TRACES_SAMPLER = "always_on"

.\.venv\Scripts\python.exe .\samples\distro\multi_endpoint_routing\app.py
```

The app enables `multi_endpoint_routing` before configuring the distro.

## Verify the results

Each resource receives a span, a `routed-event` span event, and a log:

- Resource one: cloud role `routing-one`.
- Resource two: cloud role `routing-two`.

Allow for ingestion delay, then run this query in each resource's Logs:

```kusto
union dependencies, traces
| where timestamp > ago(15m)
| where cloud_RoleName in ("routing-one", "routing-two")
| order by timestamp desc
```

For routing options and limitations, see the
[Azure Monitor exporter documentation](https://github.com/Azure/azure-sdk-for-python/blob/main/sdk/monitor/azure-monitor-opentelemetry-exporter/README.md#multi-endpoint-routing-preview).
