# Trial tenant results: Day 2, OpenTelemetry path (3 November 2026)

Tenant: Dynatrace public trial `<trial-env-id>`. Collector: official `otelcol-contrib` 0.164.0 for Windows. The archive was checked against the published SHA-256, and the binary's hash is in `tools/otelcol/VERIFIED.txt`.

Config: `deploy/otel/collector-trial.yaml`, which is `collector-config.yaml` with a 15-second scrape. It uses the Prometheus receiver with default naming, `cumulativetodelta`, and OTLP/HTTP to `/api/v2/otlp` with a platform token.

Source: `scripts/fake_exporter.py`, a stand-in exporter that serves all **317 metric names** used by the six community Grafana dashboards, with their labels and synthetic values. No organisation data was used.

## What was confirmed

| Assumption | Question | Result |
|---|---|---|
| O5 | Prometheus names kept, including `_total` and unit suffixes | **Confirmed.** 317 of 317 names stored exactly. |
| O7 | Mixed-case keys kept (e.g. `node_memory_MemAvailable_bytes`) | **Confirmed.** No lowercasing. |
| O3, O8 | Counters accepted as deltas through `cumulativetodelta`; `rate:1s` works | **Confirmed.** `sum(node_cpu_seconds_total, rate:1s)` returns per-second rates. |
| O19, O20 | `job` becomes `service.name`; `instance` becomes `service.instance.id` | **Confirmed.** `node-exporter` and `127.0.0.1:9100`. |
| Labels | Prometheus labels become dimensions with the same names | **Confirmed.** For example `cpu` and `mode` on `node_cpu_seconds_total`. |
| Ingest | Rejected points | **None.** 0 refused, no export errors. |

The tool's default (`--otel-naming default`) is therefore the right setting for a Collector configured like this. The off-diagonal failure scenarios in `otel-simulation.md` (trimmed suffixes, lowercasing) did not occur.

## Dashboard queries executed in the tenant

`scripts/otel_trial_execute.py` ran all 218 generated tile queries (six dashboards, `--ingest-mode otel`) against Grail.

| Outcome | Tiles |
|---|---|
| Ran and returned data | **189** |
| Ran, returned data once label values matched the stand-in data | 20 |
| Ran, empty: a filter applied to several metrics at once (tool defect, below) | 5 |
| Ran, empty: Dynatrace built-in metric, no OneAgent or Kubernetes in the trial | 2 |
| Rejected by Grail (tool defect, below) | 2 |

- **209 of 216 applicable tiles work (96.8%).** The 2 built-in-metric tiles are excluded because the trial cannot test them. That agrees with the offline prediction of 96.3% (`otel_catalogue_check.py` against both the predicted and the observed catalogue).
- The 20 "matched values" tiles filter on real label values such as `area == "heap"`. The stand-in exporter serves placeholder values, so they were re-run with the values swapped in (`scripts/otel_trial_spotcheck.py`). This is a limitation of the test data, not of the tool.

## Defects found only by the tenant (not yet fixed)

1. **More than 10 metric keys in one `timeseries`** is rejected (`TOO_MANY_METRIC_KEYS_IN_TIMESERIES`). It affects 1 tile ("Network Sockstat"). Fix: split the tile, or send it to review.
2. **A `some` keyword in a generated expression** fails to parse. It affects 1 tile ("Pressure Stall Information").
3. **Filter scope in multi-metric queries.** PromQL label matchers apply per selector, but the generated `filter:` applies to every metric in a combined `timeseries`. Where only one metric has the label, the tile goes empty. It affects 5 tiles (Kubernetes and cAdvisor ratios).

All three are generic and fixable. Until they are, the tool should send those 7 tiles to human review, not mark them "converted".

## Limits

- The metric names came from the dashboards themselves, so this proves that Dynatrace stores what Prometheus sends unchanged. It does not prove what a given estate's exporters emit. If dashboards work in Grafana today, those names exist.
- One Collector configuration was tested. An organisation Collector with `trim_metric_suffixes: true`, extra processors or a different distribution must be checked: read its config (Q11).
- Histograms were not tested: the corpus has no `_bucket` series (Q3, Q4).
- Config note: Collector 0.164 warns that `otlphttp` and `cumulativetodelta` are deprecated aliases (`otlp_http` and `cumulative_to_delta`). They still work.
