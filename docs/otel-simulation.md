# Offline simulation of the OpenTelemetry deployment scenarios

Purpose: show what breaks in `--ingest-mode otel` output if an assumption in `docs/otel-assumptions.md` is wrong, before any tenant exists. Nothing here has been run against Dynatrace.

## Method

1. `scripts/make_otel_catalogue.py` extracts Prometheus metric names and the labels used with them from the `expr` fields of `fixtures/real/grafana/*.json` and writes one simulated Grail catalogue per scenario to `fixtures/otel/catalogue-<scenario>.json` (317 metrics in the default scenario: 197 gauges, 120 counters; no histograms, because the corpus contains no `_bucket` series).
2. `scripts/otel_catalogue_check.py <out-dir> <catalogue>` reads every tile query in a Monaco output folder and reports each tile as OK, MISSING (metric key absent) or DIMENSION-MISSING (a `by:{}` or filter dimension absent from that metric). Matching is exact and case-sensitive. Use `--json` for machine output and `--fail-on-missing` for a non-zero exit.
3. Pipeline per scenario:

```
python -m dtmigrate run --source fixtures/real --out out/otel-<naming> --ingest-mode otel --otel-naming <naming>
python scripts/otel_catalogue_check.py out/otel-<naming> fixtures/otel/catalogue-<scenario>.json
```

Limitation: the dimension lists are the labels the dashboards use, not everything node_exporter really emits, so DIMENSION-MISSING can only catch dimensions the dashboards rely on. `job` and `instance` are deliberately absent and replaced by `service.name` and `service.instance.id` (O19, O20).

## Scenario matrix

| Scenario | Assumption tested | What the catalogue models | Metrics in catalogue |
|----------|-------------------|---------------------------|----------------------|
| `default` | O5, O16, O19 | Names preserved including `_total`; job/instance become resource attributes | 317 |
| `trim-suffixes` | O5, O6 | Receiver `trim_metric_suffixes: true`: `_total` and a trailing unit word removed | 315 (two names collide after trimming) |
| `lowercase` | O7 | Dynatrace lowercases metric keys (107 of the 317 names contain capitals, almost all `node_memory_*`) | 317 |
| `no-delta` | O3, O8, O10 | No `cumulativetodelta`: all counters rejected | 197 (all gauges) |
| `partial-scrape` | O24 | Only `node_*` (plus `up`, `scrape_*`) forwarded | 236 |

Percentage of generated otel-mode tiles that resolve (OK tiles / tiles that reference a metric):

| Naming option used to generate | default | trim-suffixes | lowercase | no-delta | partial-scrape |
|--------------------------------|---------|---------------|-----------|----------|----------------|
| `default` | **96.3%** | 29.8% | 78.0% | 55.0% | 61.9% |
| `trim-suffixes` | 30.7% | **96.3%** | 22.9% | 23.9% | 22.0% |
| `lowercase` | 78.0% | 22.9% | **96.3%** | 42.2% | 43.6% |

**Measured 2026-11-02** on the six real community dashboards (218 otel-mode tiles that reference a metric), generated with `--ingest-mode otel --otel-naming <option>`.

How to read it:
- **The diagonal (96.3%) is close to circular**: the catalogues were built from the same dashboards, so a matching naming option is bound to resolve. The remaining 3.7% are two metrics and six `id` dimensions the generator does not model. It shows the tool is internally consistent, not that Dynatrace will hold these metrics.
- **The off-diagonal cells are the useful result.** They show how much of the migrated estate goes blank, with no translation error, if one assumption is wrong:
  - wrong guess about suffix trimming (O5): about 70% of tiles go blank;
  - Dynatrace lowercases keys and we didn't (O7): 22% go blank;
  - no `cumulativetodelta` in the Collector (O3): 45% go blank, because every counter is rejected;
  - only node_exporter forwarded (O24): 38% go blank.
- So the naming option must be set from a real check (Q1, Q2) before any bulk migration, and the Collector pipeline must be confirmed (Q11). Both are cheap to settle with a trial-tenant test.

## Which wrong assumption causes which failure

| If this is wrong | Symptom in Dynatrace | Expected effect on the matrix | Cheapest real-tenant check |
|------------------|----------------------|-------------------------------|----------------------------|
| O3/O8/O10: `cumulativetodelta` absent | Every counter tile (all `rate()`/`increase()` panels, 120 metrics here) is empty; gauges still work | `no-delta` column loses all counter tiles, typically the majority of node_exporter panels | Q11 (read the Collector config), or Q2: `timeseries sum(node_cpu_seconds_total, rate:1s)` returns data |
| O5/O6: receiver trims suffixes | Counter and unit-suffixed keys missing (`node_cpu_seconds_total` becomes `node_cpu`) while untouched gauges resolve | `default`-named tiles fail on the `trim-suffixes` column for every `_total` and `_bytes`/`_seconds` metric | Q1: `fetch metric.series \| filter startsWith(metric.key, "node_cpu")` |
| O7: metric keys lowercased | Mixed-case keys (`node_memory_MemAvailable_bytes`) not found; lower-case ones fine | Only the roughly one third of names containing capitals fail, concentrated in memory panels | Q1: `timeseries avg(node_memory_MemAvailable_bytes)` |
| O19/O20: resource attributes not exposed as dimensions | Tiles filtering `service.name` or grouping by `service.instance.id` return nothing or error | Not modelled by the catalogue (it always assumes they exist); reveals itself as DIMENSION-MISSING if you remove them from a catalogue | Q5: `by:{service.name, service.instance.id, job, instance}` |
| O24: org does not forward the exporter | Whole families (cAdvisor, kube-state, JVM) absent | `partial-scrape` column loses every non-`node_` tile | Ask which Collectors and receivers exist; then Q1 with `startsWith(metric.key, "kube_")` |
| O14/O17: histogram or summary handling | Latency panels empty; Micrometer `*_seconds_count`/`_sum`/`_max` series are Prometheus summaries, which Dynatrace does not ingest | Not visible here: the corpus has no `_bucket` series, so histogram merging is only unit-tested | Q3 and Q4 on one histogram-exporting service |

## Riskiest assumption

O24 together with O3: whether the organisation forwards these exporters through a Collector that includes `cumulativetodelta`. Either failure silently empties large parts of the migrated dashboards without any translation error, and neither can be detected from the dashboards alone. Q11 (asking for the Collector config) settles both in minutes. Next in line is O7 (key case), settled by one `timeseries avg(node_memory_MemAvailable_bytes)` query.
