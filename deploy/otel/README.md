# Running the reference Collector against a Dynatrace trial

This folder holds a minimal Collector configuration that forwards node_exporter
metrics to Dynatrace over OTLP/HTTP. It exists to settle the trial-tenant
questions in `docs/otel-assumptions.md` (Q1-Q12) before the migration tool's
`--ingest-mode otel` output is trusted.

## What you need

- A Dynatrace trial (or sandbox) environment, and its URL in the form
  `https://<env-id>.live.dynatrace.com`. Do not use the `.apps.dynatrace.com`
  hostname: the OTLP paths return 404 there.
- A token with scope `openpipeline:metrics:ingest` (platform token), or an API
  token with `metrics.ingest` if you switch the header to `Api-Token`.
- An OpenTelemetry Collector that contains the `prometheus` receiver, the
  `cumulativetodelta` processor and the `otlphttp` exporter: the Dynatrace
  Collector distribution or the Contrib distribution.
- node_exporter listening on `localhost:9100`.

## Steps

1. Start node_exporter (Linux or macOS: `./node_exporter`).
   **Windows:** node_exporter does not run natively. Install
   [windows_exporter](https://github.com/prometheus-community/windows_exporter)
   instead; it listens on port 9182 and exposes `windows_*` metric names, not
   `node_*`. Change the target in `collector-config.yaml` to `localhost:9182`.
   Note that the Grafana node_exporter dashboards in `fixtures/real` will then
   not match; for a faithful test run node_exporter in WSL2 or a Linux VM.
2. Set the environment (PowerShell shown; use `export` on Linux):

   ```powershell
   $env:DT_ENV_URL    = "https://<env-id>.live.dynatrace.com"
   $env:DT_OTLP_TOKEN = "<paste token here, never commit it>"
   ```

3. Run the Collector:

   ```
   otelcol-contrib --config deploy/otel/collector-config.yaml
   ```

   Watch the log for `partial success` or rejected data points (histograms with
   more than 12 buckets, Q3) and for HTTP 401/403/404.
4. Leave it running for at least ten minutes (two or three scrape intervals
   are needed before the first delta appears).

## DQL checks to run afterwards

Run these in a Notebook. Each maps to a question in `docs/otel-assumptions.md`
and to a failure mode in `docs/otel-simulation.md`.

| Check | DQL | Settles |
|-------|-----|---------|
| Keys and case (Q1) | `fetch metric.series \| filter startsWith(metric.key, "node_") \| summarize count(), by:{metric.key}` | O5, O7: `_total` kept? mixed case kept? |
| Counters are delta (Q2) | `timeseries sum(node_cpu_seconds_total, rate:1s), by:{cpu, mode}` | O8, O9: if empty, `cumulativetodelta` is missing or failing |
| job/instance (Q5) | `timeseries sum(node_cpu_seconds_total, rate:1s), by:{service.name, service.instance.id}` | O19, O20 |
| Label names (Q6) | `fetch metric.series \| filter metric.key == "node_filesystem_avail_bytes"` | O7 dimension lowercasing |
| Gauge behaviour (Q8) | `timeseries avg(node_memory_MemAvailable_bytes)` | O7 case, O9 |

Then export the metric list for the offline checker:
`fetch metric.series | filter startsWith(metric.key, "node_") | summarize count(), by:{metric.key}`
and compare it with `fixtures/otel/catalogue-default.json`.
