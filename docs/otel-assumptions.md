# OpenTelemetry ingest assumptions for the `--ingest-mode otel` mapping

Research date: 2 November 2026. Public sources only. Nothing here has been tested against a tenant.

Status key: CONFIRMED means the source states it directly. INFERRED means it follows from confirmed statements but is not stated. UNVERIFIED means a source hints at it, or none was found, and it must be tested in a trial tenant.

## Summary

If Prometheus metrics reach Dynatrace through an OpenTelemetry Collector, the metric key in Grail is, in the default configuration, the Prometheus name unchanged: the `prometheus` receiver does not strip `_total` or unit suffixes unless `trim_metric_suffixes` is switched on (default `false`). Dynatrace only accepts delta temporality, so a `cumulativetodelta` processor is mandatory, and monotonic counters then arrive as delta counters. In DQL a PromQL `rate(x[5m])` therefore becomes `timeseries sum(x, rate:1s)`, and `increase(x[1h])` becomes a plain `sum(x)` over a one-hour interval. Gauges map directly to gauges. Explicit-bucket histograms are ingested and queryable with `percentile()`, but the receiver folds `_bucket`/`_sum`/`_count` into a single histogram, so `histogram_quantile` translates to `percentile(<base_name>, 95)` rather than operating on `_bucket` series. Summaries are not supported at all. Labels become dimensions (keys lowercased by default), and `job`/`instance` are carried as resource attributes `service.name` and `service.instance.id`, not as `job`/`instance` dimensions. Several details (exact histogram key, colon handling, resource-attribute dimension names) are UNVERIFIED and are listed for a trial tenant.

## Assumption register

| ID | Assumption | Status | Source | Impact on the tool |
|----|------------|--------|--------|--------------------|
| O1 | Dynatrace OTLP metrics endpoint is `https://<env>.live.dynatrace.com/api/v2/otlp` (exporter appends `/v1/metrics`); HTTP only, binary protobuf, no gRPC, no JSON | CONFIRMED | https://docs.dynatrace.com/docs/ingest-from/opentelemetry/getting-started/otlp-export | None on conversion; matters only for the reference config. |
| O2 | Current docs use a platform token (`Authorization: Bearer`) with scope `openpipeline:metrics:ingest`. Older classic docs use an API token (`Api-Token`) with `metrics.ingest` | CONFIRMED | https://docs.dynatrace.com/docs/ingest-from/opentelemetry/getting-started/otlp-export ; https://docs.dynatrace.com/docs/dynatrace-api/environment-api/opentelemetry/post-metrics | None. Config documentation only. |
| O3 | Recommended pipeline: `prometheus` receiver, then `metric_start_time`, then `cumulativetodelta` (`max_staleness` above scrape interval; Dynatrace example uses 25h), then OTLP/HTTP exporter. Run one Collector per scrape target to avoid duplicate data and cost | CONFIRMED | https://docs.dynatrace.com/docs/ingest-from/opentelemetry/collector/use-cases/prometheus/simplified | If the organisation's Collector lacks `cumulativetodelta`, counters would be rejected (see O8). Ask them. |
| O4 | Dynatrace publishes its own Collector distribution (v0.41.0+ referenced) containing these components; Contrib or a custom build also works | CONFIRMED | https://docs.dynatrace.com/docs/ingest-from/opentelemetry/collector/use-cases/prometheus/simplified | None. |
| O5 | The `prometheus` receiver keeps the Prometheus metric name as the OTLP name; `trim_metric_suffixes` is experimental and defaults to `false`. The OTel spec says the name "SHOULD NOT be altered" | CONFIRMED | https://github.com/open-telemetry/opentelemetry-collector-contrib/blob/main/receiver/prometheusreceiver/README.md ; https://opentelemetry.io/docs/specs/otel/compatibility/prometheus_and_openmetrics/ | Default rule: Grail key equals the Prometheus name, `_total` included. If the organisation sets `trim_metric_suffixes: true`, the tool needs a flag (see naming function). |
| O6 | The Prometheus-to-OTel *translator* package drops `_total` and moves OpenMetrics units out of the name; this applies to the pkg translator and to exporters in the other direction, not to the receiver default | INFERRED | https://github.com/open-telemetry/opentelemetry-collector-contrib/tree/main/pkg/translator/prometheus (page does not name the feature gates or defaults) | Risk that some Collector versions or other receivers (e.g. OTLP from a Prometheus remote-write receiver) behave differently. Verify with `fetch metric.series`. |
| O7 | Dynatrace metric-key rules: dot-separated sections, letters/digits/hyphens/underscores, must start with a letter, invalid characters become underscores; `dt.` prefix is reserved and dropped. Dimension keys are lowercased by default (any ASCII with "Advanced OTLP metric dimensions") | CONFIRMED | https://docs.dynatrace.com/docs/ingest-from/opentelemetry/getting-started/metrics/ingest | Naming function sanitises names. Colons (recording-rule names) become `_` (INFERRED). Metric-key case folding is not stated, so mixed-case names such as `node_memory_MemAvailable_bytes` are UNVERIFIED (see Q1). |
| O8 | Dynatrace works only with delta values; cumulative counters and cumulative histograms are not ingested | CONFIRMED | https://docs.dynatrace.com/docs/ingest-from/opentelemetry/getting-started/metrics/ingest | Counters only appear in otel mode if the pipeline converts them. The tool must assume delta semantics. |
| O9 | Delta monotonic sum becomes a Dynatrace counter, gauge becomes gauge, UpDownCounter becomes counter (delta) or gauge (cumulative) | CONFIRMED | same as O8 | Gauge queries use `avg`/`max`; counters use `sum`. |
| O10 | `cumulativetodelta` converts monotonic sums, histograms and exponential histograms only; non-monotonic sums and gauges pass through. First observed point is sent only if its start time is set (`initial_value: auto`), so the first interval after a restart can be lost. Default `max_staleness` is 1h. State is per Collector instance | CONFIRMED | https://github.com/open-telemetry/opentelemetry-collector-contrib/blob/main/processor/cumulativetodeltaprocessor/README.md | Short gaps or missing first points after restarts are expected; avoid very short rate windows when comparing to Grafana. |
| O11 | DQL `timeseries` supports `rate:` per aggregation: result is (value / interval) x rate. Example: `sum(dt.requests.failed, rate:1s)` | CONFIRMED | https://docs.dynatrace.com/docs/platform/grail/dynatrace-query-language/commands/metric-commands | Core of the `rate()` translation. |
| O12 | `rollup:` accepts `min`, `max`, `sum`, `avg`, `total` | CONFIRMED | same as O11 | Used for gauge-over-time functions (`max_over_time` etc.). |
| O13 | Stored granularity is one minute (forum statement, not official docs) | UNVERIFIED | https://community.dynatrace.com/t5/DQL/Use-Rate-and-Bin-Functions-in-DQL-Time-Series-Queries/m-p/281964 | Do not translate sub-minute windows; clamp to 1m minimum. |
| O14 | Explicit-bucket histograms (delta) are ingested; percentile calculation works only for these. Exponential histograms keep only min/max/sum/count. Max 12 buckets per data point, no negative bounds, data points without a sum dropped (12-bucket and `.histogram` suffix details come from a search summary, not a page read directly) | CONFIRMED for ingest and exponential limits; UNVERIFIED for 12 buckets and `.histogram` suffix | https://docs.dynatrace.com/docs/ingest-from/opentelemetry/getting-started/metrics/ingest ; https://docs.dynatrace.com/docs/analyze-explore-automate/metrics/histograms | Standard Prometheus histograms often have more than 12 buckets: percentile accuracy and even acceptance need testing. Native (exponential) histograms would lose percentiles. |
| O15 | `timeseries percentile(metric, 99)` works on histogram metrics (docs example uses `http_request_duration_seconds_bucket` from the Prometheus operator route); estimate accurate to about 2.2%; requires the Metrics powered by Grail rate card | CONFIRMED | https://docs.dynatrace.com/docs/analyze-explore-automate/metrics/histograms ; https://docs.dynatrace.com/docs/platform/grail/dynatrace-query-language/commands/metric-commands | `histogram_quantile` maps to `percentile`. Exact key under the OTLP route is UNVERIFIED (Q3). |
| O16 | The receiver turns Prometheus histograms into one OTLP histogram (the `+Inf` bucket is dropped, buckets are differenced), so `_bucket`, `_sum`, `_count` series do not exist as separate metrics | CONFIRMED | https://opentelemetry.io/docs/specs/otel/compatibility/prometheus_and_openmetrics/ | Strip `_bucket` and the `le` label from any translated query. Queries on `x_sum`/`x_count` need histogram aggregations (Q4). |
| O17 | Summaries: Dynatrace does not support summary metrics | CONFIRMED | https://docs.dynatrace.com/docs/ingest-from/opentelemetry/getting-started/metrics/ingest ; https://docs.dynatrace.com/docs/ingest-from/opentelemetry/otel-consumption | Mark `{quantile="..."}` queries unconvertible in otel mode. Note that the receiver emits `_sum`/`_count` inside the summary too, so these are lost as well. |
| O18 | Untyped Prometheus metrics become OTLP gauges | CONFIRMED | https://opentelemetry.io/docs/specs/otel/compatibility/prometheus_and_openmetrics/ | Without `# TYPE` lines, treat as gauge. |
| O19 | `job` becomes resource attribute `service.name` (automatic from `job_name`); `service.instance.id` defaults to `<host>:<port>` of the scraped URL. `instance` is not preserved as a label | CONFIRMED for the spec; the receiver README only mentions `service.name` | https://opentelemetry.io/docs/specs/otel/compatibility/prometheus_and_openmetrics/ ; receiver README | `job="x"` filters become `service.name == "x"` (or similar), subject to O20. |
| O20 | Resource attributes are shown as dimensions in Grail metrics. Dynatrace states precedence data point > scope > resource attributes on name collision, which implies resource attributes are merged into dimensions | INFERRED | https://docs.dynatrace.com/docs/ingest-from/opentelemetry/getting-started/metrics/ingest | Dimension names would be `service.name`, `service.instance.id`. Verify in Q5. Colliding labels (e.g. a data-point label named `service.name`) win. |
| O21 | Limits (default / with Advanced OTLP metric dimensions): dimension key 1-100 / 1-350 chars; value 1-255 / 1-2,048; 50 / 100 dimensions per data point (over the limit drops the whole data point); 100,000 active metric keys per environment; 1,000,000 tuples per metric per month (default only); 4 MB and 15,000 data points per request | CONFIRMED | https://docs.dynatrace.com/docs/ingest-from/opentelemetry/getting-started/metrics/ingest | node_exporter metrics with many labels (filesystem, netstat) are unlikely to exceed 50, but high-cardinality ones may hit the tuple limit. |
| O22 | Billing: OTel metrics are billed per data point, in blocks of 100,000, as Metrics - Ingest & Process; dimensions are not billed directly; histogram data points may count as more than one (classic page says 10) | CONFIRMED (per data point); UNVERIFIED (histogram weighting on current rate card) | https://docs.dynatrace.com/docs/ingest-from/opentelemetry/otel-consumption ; https://docs.dynatrace.com/license/metrics/dps-metrics-ingest | Volume warnings: node_exporter at 60s scrape across many hosts adds up. Allow `--filter` to limit imported metrics. |
| O23 | Native Dynatrace Prometheus scraping (pod annotation `metrics.dynatrace.com/scrape`, ActiveGate in cluster) also ingests Prometheus metrics; counters are stored as deltas; Dynatrace appends suffixes to some keys depending on type; limits of 1,000 exporter pods, 1,000 metrics per pod. Dynatrace recommends the OTel Collector for new or large setups | CONFIRMED (existence, deltas, suffix behaviour); UNVERIFIED (exact suffix table) | https://docs.dynatrace.com/docs/observe/infrastructure-monitoring/container-platform-monitoring/kubernetes-monitoring/monitor-prometheus-metrics | Names may differ from the OTLP route, notably histograms (`.histogram`, `_bucket` retained). Do not reuse the otel-mode mapping for native scraping without testing. |
| O24 | The organisation exports to Dynatrace via OTLP at all | ASSUMPTION from brief, not researchable | n/a | If they only export to Prometheus/Grafana, otel mode has no data. Confirm first. |

## Translation rules for the engineer

Dynatrace stores deltas, so every counter query uses `sum` with an explicit `rate:`, never `avg`. All rules assume the default Collector config (O5) and `<key>` means `prom_name_to_grail(name, type)`.

| PromQL pattern | DQL pattern (otel mode) | Notes |
|----------------|-------------------------|-------|
| `rate(x_total[5m])` | `timeseries sum(x_total, rate:1s)` | Result in events per second. The window `[5m]` has no direct equivalent; the chart interval controls smoothing. Where the dashboard fixes the range, add `, interval:5m`. |
| `irate(x_total[5m])` | Same as `rate`, with `, interval:1m` | No instant rate exists; best effort. Flag as approximate. |
| `increase(x_total[1h])` | `timeseries sum(x_total), interval:1h` | Delta sum per slot is the increase. |
| `sum(rate(x_total[5m]))` | `timeseries sum(x_total, rate:1s)` | Aggregation across series is the default. |
| `sum by (mode) (rate(x_total[5m]))` | `timeseries sum(x_total, rate:1s), by:{mode}` | Label becomes a dimension. Keys are lowercased by default (O7). |
| `avg by (instance) (rate(x[5m]))` | `timeseries sum(x, rate:1s), by:{service.instance.id}` then `avg` only if per-series average is needed | `instance` maps to `service.instance.id` (O19, O20). UNVERIFIED. |
| Gauge `x` | `timeseries avg(x)` | Default for gauges. |
| `max_over_time(x[5m])` | `timeseries max(x)` | Or `rollup:max` with a different outer aggregation. |
| `avg_over_time(x[5m])` | `timeseries avg(x, rollup:avg)` | |
| `sum by (job) (x)` (gauge) | `timeseries sum(x), by:{service.name}` | `job` maps to `service.name` (O19). |
| UpDownCounter-style gauges | `timeseries sum(x)` or `avg(x)` | Arrives as counter if delta, gauge if cumulative (O9). Test. |
| `x{label="v"}` | `timeseries avg(x, filter:{label == "v"})` | Filter inside the aggregation. Regex `=~`: use `matchesValue(label, "re")` with caution (UNVERIFIED syntax; check the DQL function reference). |
| `x{job="node"}` | `filter:{service.name == "node"}` | UNVERIFIED (Q5). |
| `histogram_quantile(0.95, sum by (le) (rate(x_bucket[5m])))` | `timeseries percentile(x, 95)` | No `_bucket`, no `le`, no `rate`: the percentile is computed per time slot from the delta buckets. Key may carry a `.histogram` suffix (Q3). |
| `histogram_quantile(0.95, sum by (le, handler) (rate(x_bucket[5m])))` | `timeseries percentile(x, 95), by:{handler}` | |
| `rate(x_sum[5m]) / rate(x_count[5m])` | Average from a histogram: UNVERIFIED | Dynatrace stores sum and count for histograms but the DQL accessors for them were not found (Q4). Mark as unconvertible until tested. |
| `x{quantile="0.99"}` (summary) | Not convertible | Summaries are not supported (O17). |
| `x_created` | Drop | The receiver uses it as start time, not as a metric (spec). |
| Metric name with `_total` suffix | Keep the suffix in the key unless `trim_metric_suffixes` is on | See naming function. |

### Metric-key naming function

```python
import re

def prom_name_to_grail(name: str, mtype: str, trimmed_suffixes: bool = False,
                       histogram_suffix: str = "") -> str:
    """
    mtype: "counter" | "gauge" | "histogram" | "summary" | "untyped"
    trimmed_suffixes: True if the Collector's prometheus receiver has
        trim_metric_suffixes: true (default False).
    histogram_suffix: set to ".histogram" if the trial tenant shows Dynatrace
        appends it (UNVERIFIED, Q3).
    """
    if mtype == "summary":
        raise ValueError("summaries are not supported by Dynatrace OTLP ingest")

    base = name
    if mtype == "histogram":
        # the receiver merges _bucket/_sum/_count into one histogram
        base = re.sub(r"_(bucket|sum|count)$", "", base)

    if trimmed_suffixes:
        # approximation of the receiver's trimming; counters lose _total,
        # and a trailing OpenMetrics unit word is removed (UNVERIFIED list)
        base = re.sub(r"_total$", "", base)
        base = re.sub(r"_(seconds|bytes|ratio|percent)$", "", base)

    # Dynatrace: letters, digits, hyphen, underscore, dot; invalid -> underscore
    base = re.sub(r"[^A-Za-z0-9_.\-]", "_", base)
    if not base[:1].isalpha():
        base = "m" + base          # must start with a letter (INFERRED fix-up)

    return base + (histogram_suffix if mtype == "histogram" else "")
```

Worked examples (default Collector config, no trimming):

| Prometheus name | Type | Grail key (expected) | Status |
|-----------------|------|----------------------|--------|
| `node_cpu_seconds_total` | counter | `node_cpu_seconds_total` | INFERRED from O5 |
| `node_memory_MemAvailable_bytes` | gauge | `node_memory_MemAvailable_bytes` (case kept) | UNVERIFIED (metric-key case folding not documented) |
| `node_netstat_Tcp_CurrEstab` | gauge | `node_netstat_Tcp_CurrEstab` | UNVERIFIED (case) |
| `node_sockstat_TCP_inuse` | gauge | `node_sockstat_TCP_inuse` | UNVERIFIED (case) |
| `http_request_duration_seconds_bucket` (family `http_request_duration_seconds`) | histogram | `http_request_duration_seconds` (+ `.histogram` possibly) | UNVERIFIED |
| `job:node_cpu:rate5m` (recording rule) | gauge | `job_node_cpu_rate5m` | INFERRED |

If the trial shows Dynatrace lowercases keys, add `base = base.lower()` and apply the same function to the dashboard side. To be safe, make the tool look up the real key through `fetch metric.series` output, and fall back to case-insensitive matching.

Dimension keys: `label.lower()`, characters outside `[a-z0-9._-]` replaced with `_` (CONFIRMED for the default mode, O7).

## Reference Collector config

Based on Dynatrace's simplified Prometheus guide (O3). Placeholders only; never commit a real token. The `metric_start_time` processor exists in recent Collector builds (Dynatrace Collector v0.41.0+ or a matching Contrib release); drop it if your build lacks it.

```yaml
receivers:
  prometheus:
    config:
      scrape_configs:
        - job_name: node-exporter          # becomes service.name
          scrape_interval: 60s
          static_configs:
            - targets: ["localhost:9100"]

processors:
  metric_start_time: {}                    # needed for correct delta conversion
  cumulativetodelta:
    max_staleness: 25h                     # must exceed the scrape interval
    # initial_value: auto (default)
  batch: {}

exporters:
  otlphttp/dynatrace:
    endpoint: ${env:DT_ENDPOINT}           # https://<env-id>.live.dynatrace.com/api/v2/otlp
    headers:
      Authorization: "Bearer ${env:DT_PLATFORM_TOKEN}"   # scope: openpipeline:metrics:ingest
      # Classic alternative: "Api-Token ${env:DT_API_TOKEN}" with scope metrics.ingest

service:
  pipelines:
    metrics:
      receivers: [prometheus]
      processors: [metric_start_time, cumulativetodelta, batch]
      exporters: [otlphttp/dynatrace]
```

Do not use the `.apps.dynatrace.com` hostname; the OTLP paths return 404 there.

## Open questions to verify in a trial tenant

Run these in a Notebook after ingesting node_exporter for at least ten minutes.

| ID | Question | DQL to run | What to look for |
|----|----------|------------|------------------|
| Q1 | What keys actually appear, and is case preserved? | `fetch metric.series \| filter startsWith(metric.key, "node_") \| summarize count(), by:{metric.key}` and `timeseries avg(node_memory_MemAvailable_bytes)` | Whether the key is `node_memory_MemAvailable_bytes` or lowercased; `_total` retained. |
| Q2 | Are counters delta, and does `rate:` give sensible values? | `timeseries sum(node_cpu_seconds_total, rate:1s), by:{cpu, mode}` | Values per CPU between 0 and 1 across modes summing to about 1. Compare with `rate()` in Grafana. |
| Q3 | Histogram key and suffix | `fetch metric.series \| filter contains(metric.key, "duration")` then `timeseries percentile(<key>, 95)` | Whether `.histogram` is appended; whether the series is accepted with more than 12 buckets (check the OTLP partial-success response in the Collector logs for rejections). |
| Q4 | Can histogram sum and count be queried? | `timeseries sum(<histogram key>)`; try `count`, `avg` on the same key | Whether average latency can replace `x_sum / x_count`. |
| Q5 | How are `job` and `instance` exposed? | `timeseries sum(node_cpu_seconds_total, rate:1s), by:{service.name, service.instance.id, job, instance}` | Which of these dimension names resolve. |
| Q6 | Are label names lowercased and sanitised? | `fetch metric.series \| filter metric.key == "node_filesystem_avail_bytes" \| fields dimensions` (adjust field names to the schema of your tenant) | `mountpoint`, `fstype`, `device` present; any camelCase label lowered. |
| Q7 | Units and metadata | `fetch metric.series \| filter startsWith(metric.key, "node_cpu") \| fields metric.key, unit, description` (field names may differ) | Whether the unit is stored separately and affects display only. |
| Q8 | Gauge UpDownCounter behaviour (for example `node_netstat_Tcp_CurrEstab`) | `timeseries avg(node_netstat_Tcp_CurrEstab)` and `timeseries sum(node_netstat_Tcp_CurrEstab)` | Plausible values under both; confirms gauge type. |
| Q9 | First-point loss and restart behaviour | Restart the Collector; run `timeseries sum(node_cpu_seconds_total, rate:1s)` over 30 minutes | Gap or spike at restart. |
| Q10 | Minimum sensible interval | `timeseries sum(node_cpu_seconds_total, rate:1s), interval:30s` versus `interval:1m` | Whether sub-minute intervals add detail (O13). |
| Q11 | Does the organisation's Collector actually include `cumulativetodelta`, and is `trim_metric_suffixes` set? | Not DQL: ask for the Collector config. | Settles O3, O5, O6, O24. |
| Q12 | Native scraping naming difference (O23), only if used | `fetch metric.series \| filter contains(metric.key, "<known metric>")` | Compare with the OTLP result for the same exporter. |

## Source list

- https://docs.dynatrace.com/docs/ingest-from/opentelemetry/getting-started/metrics/ingest
- https://docs.dynatrace.com/docs/ingest-from/opentelemetry/getting-started/otlp-export
- https://docs.dynatrace.com/docs/ingest-from/opentelemetry/collector/use-cases/prometheus/simplified
- https://docs.dynatrace.com/docs/dynatrace-api/environment-api/opentelemetry/post-metrics
- https://docs.dynatrace.com/docs/platform/grail/dynatrace-query-language/commands/metric-commands
- https://docs.dynatrace.com/docs/analyze-explore-automate/metrics/histograms
- https://docs.dynatrace.com/docs/ingest-from/opentelemetry/otel-consumption
- https://docs.dynatrace.com/license/metrics/dps-metrics-ingest
- https://docs.dynatrace.com/docs/observe/infrastructure-monitoring/container-platform-monitoring/kubernetes-monitoring/monitor-prometheus-metrics
- https://github.com/open-telemetry/opentelemetry-collector-contrib/blob/main/receiver/prometheusreceiver/README.md
- https://github.com/open-telemetry/opentelemetry-collector-contrib/blob/main/processor/cumulativetodeltaprocessor/README.md
- https://github.com/open-telemetry/opentelemetry-collector-contrib/tree/main/pkg/translator/prometheus
- https://opentelemetry.io/docs/specs/otel/compatibility/prometheus_and_openmetrics/
- https://community.dynatrace.com/t5/DQL/Use-Rate-and-Bin-Functions-in-DQL-Time-Series-Queries/m-p/281964 (forum, not official)
