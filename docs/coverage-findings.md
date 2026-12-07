# PromQL coverage findings (real community dashboards)

Date: 2026-11-02. Scope: Grafana PromQL → Gen3 DQL tiles / Davis detectors.

## TL;DR

- PromQL is now parsed into a real AST (`dtmigrate/promql.py`) and translated into DQL by composition
  (`dtmigrate/transform/translate.py`, re-exported from `transform/queries.py`). The translator handles
  functions, aggregations with by/without, arithmetic between selectors, scalar arithmetic, offset, comparison
  filters, `histogram_quantile`, `F_sum/F_count`, and Rosetta `algebra` idioms such as "used = total − free".
- The scoring is now **honest**. A query counts as converted only if it is *exact* or *approximate with a stated
  reason*. Low-confidence (guessed) Grail keys are counted separately. Everything else is *unconvertible*, stays
  visible as a `Requires_Manual_Review` placeholder and is listed with its reason.
- Across the 6-dashboard corpus (613 queries), coverage is **29.5%** (1 exact, 180 approximate, 432 unconvertible).
  Node Exporter Full (1860) went from 12.3% to **14.6%**.
- **80% is not reachable on these dashboards with a OneAgent target, however good the parser.** About 70% of the
  remaining queries use metric families that OneAgent does not collect at all (netstat, sockstat, meminfo internals,
  vmstat, timex, pressure, systemd, cAdvisor network/fs, blackbox probes). The parser is no longer the bottleneck.
  The target metric model is. See the recommendations.

## Corpus

Downloaded from `https://grafana.com/api/dashboards/<id>/revisions/latest/download` into `fixtures/real/grafana/`
and treated as data only (JSON parsed with `python -I`, nothing executed). The source URL is in
`_dtmigrate_fixture_source`.

| ID | File | Title | Queries |
|---|---|---|---|
| 1860 | node-exporter-full-1860.json | Node Exporter Full | 301 |
| 11074 | node-exporter-en-11074.json | Node Exporter Dashboard EN (StarsL) | 83 |
| 15661 | k8s-dashboard-15661.json | K8S Dashboard | 129 |
| 315 | kubernetes-cluster-315.json | Kubernetes cluster monitoring (via Prometheus) | 33 |
| 4701 | jvm-micrometer-4701.json | JVM (Micrometer) | 57 |
| 7587 | blackbox-exporter-7587.json | Prometheus Blackbox Exporter | 10 |

315 and 4701 use the pre-schema-16 `rows[]` layout. They were first upgraded to `panels[]` by hand. **Update 2026-11-02:** the Grafana extractor now upgrades `rows[]` natively (`layout.upgrade_rows`), so both fixtures were re-downloaded and restored to their original form (plus the `_dtmigrate_fixture_source` key). Query counts and coverage floors are unchanged (33 and 57 queries).

## Before / after per dashboard

"Before" is the old pipeline's `mapped` figure. It did not separate exact from approximate, and it **over-counted**.
A query was "mapped" whenever its base metric had an entry, even when arithmetic, ratios or grouping were
silently dropped ("Dynatrace query shows base metric only"). Some dashboards (315) therefore score lower now. That
is the inflation being removed, not a regression.

| Dashboard | Before: converted % (old rule) | After: exact % | After: approximate % | After: unconvertible % | After: converted % | of which low-confidence |
|---|---|---|---|---|---|---|
| 1860 Node Exporter Full | 12.3 | 0.0 | 14.6 | 85.4 | **14.6** | 19 |
| 11074 Node Exporter EN | 48.2 | 1.2 | 50.6 | 48.2 | **51.8** | 9 |
| 15661 K8S Dashboard | 12.4 | 0.0 | 55.0 | 45.0 | **55.0** | 56 |
| 315 Kubernetes cluster | 42.4 | 0.0 | 12.1 | 87.9 | **12.1** | 2 |
| 4701 JVM (Micrometer) | 0.0 | 0.0 | 33.3 | 66.7 | **33.3** | 16 |
| 7587 Blackbox exporter | 0.0 | 0.0 | 0.0 | 100.0 | **0.0** | 0 |
| **Corpus (613 queries)** | 17.5 (107) | 0.2 | 29.4 | 70.5 | **29.5** (181) | 102 |
| Demo fixtures (48 queries, all sources) | 83.3 | 8.3 | 66.7 | 25.0 | **75.0** | 0 |

Why "exact" is nearly zero: almost every node_exporter/cAdvisor counter goes through `rate()`, and the PromQL
window never equals Dynatrace per-interval values. Most research mappings are themselves marked approximate. I did
not relax that. The demo dropped from 83.3% to 75.0% for the same reason old 315 was inflated. For example,
`sum by(instance)(irate(cpu{mode="system"}))` is CPU-seconds summed over cores, and Dynatrace only has host %.

The floors are enforced in `tests/test_coverage_real.py`. Each dashboard checks its total query count (nothing
dropped), converted ≥ floor, exact ≥ floor, a reason on every non-exact query, and one review item per
unconvertible query.

## What the translator does (and refuses)

| PromQL idiom | DQL | Status |
|---|---|---|
| `rate(counter[w])` where Grail is a per-second gauge | `avg(dt.host.disk.bytes_read)` | approximate (window) |
| `rate(counter[w])` where Grail is a delta count | `sum(dt.service.request.count, rate:1s)` | approximate |
| `increase(x[1h])` | gauge × 3600, or per-interval `sum()` for counts | approximate |
| `sum/avg/max/min by (…)` / `without (…)` | aggregation + `by:{…}`. An unmappable `by` label → unconvertible | sum of a gauge → approximate (DQL sums within buckets) |
| `a / b`, `a - b` with matching dimensions | `timeseries {A_1=…, A_2=…}` + `fieldsAdd A = A_1[] / A_2[]` | per inputs |
| scalar `*100`, `/1024`, `*8` | folded with exact fractions. Unit conversions are inverted so values stay in source units | per inputs |
| `offset 1h` | `shift:-1h` | approximate |
| `histogram_quantile(q, sum by (le) (rate(F_bucket)))` | `percentile(<metric>, q·100)` | approximate, low |
| `sum(rate(F_sum))/sum(rate(F_count))` | `avg(<metric>)` | approximate |
| `sum(rate(cpu{mode=M}))/count(count(cpu) by (cpu))` | `avg(dt.host.cpu.<M>)/100` | approximate |
| used = total − free / avail ratios (memory, filesystem, df Use%) | Rosetta `algebra` → `dt.host.memory.usage`, `dt.host.disk.used.percent`, `dt.host.disk.free` | approximate |
| `x > 0` comparison filters | ignored, with reason | approximate |
| `bool`, `and/or/unless`, `group_left/right` joins, `topk`, `count()` of series, `time()`, `label_replace`, subqueries | — | unconvertible |

Label policy: literal `=` → filter; dashboard variable → `filter:`/entity-name filter plus a Gen3 variable;
regex/negative → split, with reason; cAdvisor dedupe filters (`container!=""`, `!="POD"`) → silent; unknown labels
with a literal value → unconvertible (the selection would change); unknown variable labels → dropped, with reason.

## Top remaining unconvertible patterns (corpus, first reason per query)

| Count | Pattern | Nature |
|---|---|---|
| 49 | `node_netstat_*` (TCP/UDP/ICMP/IP counters) | no OneAgent metric |
| 48 | `node_memory_*` meminfo internals (Active, Slab, Dirty, HugePages…) | no OneAgent metric |
| 26 | `node_sockstat_*` | no OneAgent metric |
| 26 | `container_network_*` (cAdvisor) | Grail key not researched |
| 20 | `count()` of series (CPU count, pods/containers/secrets per namespace…) | needs entity queries (`fetch dt.entity.*`) |
| 13 | `container_fs_*` | Grail key not researched |
| 13 | `node_network_*` (fifo, frame, carrier, mtu, speed…) | no OneAgent metric |
| 13 | `node_tcp_connection_states` | no OneAgent metric |
| 12 / 12 | `node_filesystem_*` (size, files, readonly) / `node_disk_*` (merged, discards, flush, weighted io) | no Grail metric |
| 10 | `node_pressure_*` (PSI) | no OneAgent metric |
| 9 | `node_memory_MemTotal_bytes` | classic-only key, no Grail equivalent (research) |
| 8 each | `node_vmstat_*`, `node_timex_*`, `node_systemd_*`, `container_memory_*` (rss/cache) | none |
| 10 | blackbox `probe_*` | needs a Synthetic HTTP monitor, not a metric mapping |
| 8 | `area="heap"/"nonheap"` on JVM memory | Grail JVM pool key and dimension unknown |
| 5 | `node_cpu_seconds_total{mode=irq/nice/softirq}` | DT has no per-mode metric |

## Top approximation reasons

`sum()` of a gauge (71), the `$origin_prometheus` cluster variable not applied (71 + 12), rate window (68),
`$Container`/`$Pod` variables not applied (28 + 14: no Dynatrace entity lists their values), guessed k8s Grail keys
(~60), Micrometer `application` selector dropped (19), irate (13). The full list is in every run's
`migration-report.md` under "Approximation reasons".

## By ingest mode

`--ingest-mode` changes the *target* of the translation, so the same six dashboards (613 queries) score very
differently. **These figures rest on the assumptions in [otel-assumptions.md](otel-assumptions.md) (O1 to O24), none
of which has been tested against a tenant.** If the organisation does not forward Prometheus metrics through an OTel
Collector with `cumulativetodelta` (O3, O24), the otel and hybrid columns have no data behind them.

Cells are exact / approximate / unconvertible (converted %), then the number of converted queries carrying a
low-confidence flag. Measured with `rosetta/` at this date and enforced by `tests/test_otel_mode.py`.

| Dashboard | Queries | oneagent | otel | hybrid |
|---|---|---|---|---|
| 1860 Node Exporter Full | 301 | 0 / 44 / 257 (14.6%), 19 low | 0 / 277 / 24 (92.0%), 277 low | 0 / 285 / 16 (94.7%), 260 low |
| 11074 Node Exporter EN | 83 | 1 / 42 / 40 (51.8%), 9 low | 0 / 71 / 12 (85.5%), 71 low | 1 / 73 / 9 (89.2%), 40 low |
| 15661 K8S Dashboard | 129 | 0 / 71 / 58 (55.0%), 56 low | 0 / 94 / 35 (72.9%), 0 low | 0 / 95 / 34 (73.6%), 56 low |
| 315 Kubernetes cluster | 33 | 0 / 4 / 29 (12.1%), 2 low | 0 / 33 / 0 (100.0%), 0 low | 0 / 21 / 12 (63.6%), 2 low |
| 4701 JVM (Micrometer) | 57 | 0 / 19 / 38 (33.3%), 16 low | 0 / 50 / 7 (87.7%), 50 low | 0 / 45 / 12 (78.9%), 42 low |
| 7587 Blackbox exporter | 10 | 0 / 0 / 10 (0.0%), 0 low | 0 / 9 / 1 (90.0%), 9 low | 0 / 9 / 1 (90.0%), 9 low |
| **Corpus** | **613** | 1 / 180 / 432 (**29.5%**), 102 low | 0 / 534 / 79 (**87.1%**), 407 low | 1 / 528 / 84 (**86.3%**), 409 low |

How to read it:

- Otel converts almost everything because the target is the metric's own name, so no research mapping is needed.
  Zero exact queries in the corpus is expected: nearly every query has a `$node`/`$job` filter (not applied, because
  there are no entity variables) or a `rate()` window, and each carries a stated reason.
- The large low-confidence count is the honest cost of the unverified assumptions: every query touching `job` or
  `instance` (O19, O20), a mixed-case metric name such as `node_memory_MemAvailable_bytes` (O7), or a histogram (O14,
  O16) is flagged. Confirming Q1, Q3 and Q5 in a trial tenant would clear most flags.
- Hybrid scores slightly below otel here: OneAgent entries bring their own label limits (19 queries with a selection that has no OneAgent dimension). Its value is that host metrics OneAgent already collects need no Collector pipeline.
- The comparison of "converted" is not a comparison of correctness. Otel mode needs the Collector pipeline in place;
  oneagent mode needs nothing but is limited by what OneAgent measures.

Top remaining unconvertible patterns under otel (79 queries, first reason per query):

| Count | Pattern | Why |
|---|---|---|
| 28 | `count()` of series (CPU counts, pods and containers per namespace, `count(count(x) by (cpu))`, and the node CPU "sum over CPUs / CPU count" idiom) | no Grail metric holds a series count; needs an entity or `summarize count()` query. The OneAgent CPU-average idiom is not applied in otel mode |
| 17 | `group_left`/`group_right` joins on info metrics (`node_hwmon_chip_names`, `kube_pod_info`, cAdvisor labels) | DQL `timeseries` has no join; needs a `lookup` |
| 7 | operands with different intervals (an `increase([1h])` or `irate` combined with a plain `rate`) | one `timeseries` command has one interval |
| 6 | `_count`/`_sum` of histograms in `rate()` (Micrometer `http_server_requests_seconds_count`) | the receiver folds them into one histogram; the DQL accessors are unverified (Q4) |
| 4 | `time() - x` (uptime) | no equivalent |

Not translated, as in oneagent mode: `topk`/`bottomk`, `clamp_*`, `bool` comparisons, nested aggregations,
subqueries and `scalar()` of per-entity series.

## Recommendations

1. **Decide the ingest mode before chasing 80% (a project-wide decision).** With OneAgent as the target, the realistic
   ceiling on the corpus is around 35–40%, even with every plausible host metric guessed. If the exporters stay
   and Prometheus metrics are ingested into Grail (OTel collector / Prometheus scraping), the mapping becomes close
   to identity and most of the 70% becomes convertible. Add the `target_ingest_mode` axis (research-findings §4)
   and a second Rosetta. The AST translator already supports this: it only needs entries whose Grail metric is the
   ingested Prometheus name.
2. **Verify the 102 low-confidence Grail keys in a tenant** (k8s `requests_cpu/limits_memory/*_allocatable`, JVM
   `dt.runtime.jvm.*`, disk ops/latency, NIC packets, swap total, CPU steal). Each verified key promotes many
   queries from low to medium confidence. Use `fetch metric.series | filter startsWith(metric.key, "dt.kubernetes")`.
3. **Count-of-series panels (20)** should become entity queries (`fetch dt.entity.kubernetes_node | summarize
   count()`, host `cpuCores`) rather than metric queries. Needs a new tile path.
4. **Variables on string dimensions** (`$Pod`, `$Container`) need Gen3 variables built from a timeseries
   `by:{k8s.pod.name}` query. This would remove ~40 approximation reasons on 15661.
5. **Blackbox / Synthetic** belongs in a separate feature: create HTTP monitors from probe targets, then map
   `probe_*` to the synthetic metrics.
6. **Extractor:** support legacy `rows[]` dashboards (315, 4701 needed a fixture upgrade).
7. **Not verified on a tenant:** DQL `shift:`, `timeseries … filter:{in(dim, array($v))}`, `| append [...]`, and
   Davis detectors whose query ends in `fieldsAdd`/`fieldsRemove`. Deploy one example of each to a sandbox
   before relying on them.
