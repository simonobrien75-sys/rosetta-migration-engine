# Grafana conversion evidence: holdout corpus and confidence intervals

Date: 2026-11-02. Scope: PromQL dashboards to Gen3 DQL tiles, all three ingest modes.
Reproduce with `python scripts/evidence_grafana.py` (`--json` for machine output). Tests: `tests/test_evidence_grafana.py`,
`tests/test_promql_fuzz.py`.

## Headline

The six dashboards behind the earlier figures were the ones the translator was developed against, so they are a
*training* set. The 12 holdout dashboards below were chosen before the tool was run on them, and their untuned figures
are the credible ones. They are lower, and the oneagent figure is far lower.

| Corpus | Dashboards | Queries | oneagent | otel | hybrid |
|---|---|---|---|---|---|
| Original (developed against) | 6 | 613 | 29.5% | 87.1% | 86.3% |
| **Holdout, untuned** | 12 | 514 | **5.6%** | **71.2%** | **67.7%** |
| Holdout, after generic fixes | 12 | 514 | 5.6% | 79.4% | 75.9% |
| All 18, after fixes | 18 | 1,127 | 18.6% | 83.6% | 81.5% |

95% intervals are in the bootstrap section. Please quote the holdout-untuned row, with its interval, as the expected
result on unseen community dashboards.

## Method

1. **Selection before measurement.** Candidates were taken from the grafana.com catalogue by download count and by
   breadth of technology (listing metadata only: id, name, downloads). Twelve were downloaded. None was run through the
   tool before the list was fixed, and none was dropped afterwards, including the ones that scored 0%.
2. **Download.** `https://grafana.com/api/dashboards/<id>/revisions/latest/download`, 2026-11-02, treated as data
   (parsed as JSON, never executed). Each file carries `_dtmigrate_fixture_source` (id, title, URL, download date).
   They are in `fixtures/real/grafana-holdout/`. Prometheus datasource only (Loki and non-Prometheus candidates were not
   taken).
3. **Measure first.** All three modes were run and recorded before any code change (untuned table below).
4. **Fix generically afterwards.** Only parser or translator gaps with a general cause were fixed (see "After fixes").
   No dashboard-specific mapping rows were added.
5. **Intervals.** Dashboard-level bootstrap: resample the dashboards with replacement, recompute the pooled converted %
   (exact plus approximate over all queries), 10,000 draws, `random.Random(20261102)`, percentile interval (2.5th and
   97.5th). Resampling dashboards, not queries, respects that queries within a dashboard are strongly correlated.

Counting rules are unchanged: converted means exact or approximate with a stated reason; unconvertible queries stay
visible as review items; low-confidence flags are counted separately.

## Holdout list and why each was picked

| ID | Dashboard | Downloads (listing) | Why |
|---|---|---|---|
| 13332 | kube-state-metrics-v2 | about 30 million | Most-used Kubernetes object-state view (kube-state-metrics) |
| 6417 | Kubernetes Cluster (Prometheus) | about 22 million | Second very popular cluster view; a deliberate near-neighbour of 315 in the original set, to test the Kubernetes family on a different author |
| 12006 | Kubernetes apiserver | about 7.5 million | Control-plane histograms and request rates |
| 14282 | Cadvisor exporter | about 165 thousand | Container metrics outside Kubernetes |
| 893 | Docker and system monitoring | about 92 thousand | Docker host plus node metrics, older metric names |
| 7362 | MySQL Overview | about 21 million | The standard database-exporter dashboard |
| 9628 | PostgreSQL Database | about 13 million | Second database exporter, different conventions |
| 11835 | Redis Dashboard (redis-ha) | about 28 million | Cache; exporter with `topk` and `irate` |
| 10991 | RabbitMQ-Overview | about 52 million | Message broker; official dashboard |
| 12900 | SpringBoot APM Dashboard | about 44 thousand | JVM and Spring Boot (Micrometer), the second JVM view |
| 3662 | Prometheus 2.0 Overview | about 6.8 million | Prometheus self-monitoring; many counters and summaries |
| 14584 | ArgoCD | about 74 million | GitOps controller; Go-service metrics with Grafana variables |

Not covered: NGINX or ingress, Kafka, Windows exporter, Blackbox variants (the original set already has Blackbox
7587). Readers should treat those families as unmeasured.

## Untuned results (before any change)

Cells: exact / approximate / unconvertible, converted %, then low-confidence count (L).

| Dashboard | Queries | oneagent | otel | hybrid |
|---|---|---|---|---|
| 13332 kube-state-metrics-v2 | 53 | 0/9/44, 17.0%, L8 | 1/47/5, 90.6%, L0 | 1/40/12, 77.4%, L8 |
| 6417 Kubernetes Cluster | 36 | 0/0/36, 0.0%, L0 | 0/35/1, 97.2%, L0 | 0/28/8, 77.8%, L0 |
| 12006 Kubernetes apiserver | 14 | 0/0/14, 0.0%, L0 | 0/14/0, 100.0%, L12 | 0/14/0, 100.0%, L12 |
| 14282 Cadvisor exporter | 6 | 0/1/5, 16.7%, L1 | 0/5/1, 83.3%, L5 | 0/5/1, 83.3%, L5 |
| 893 Docker and system | 51 | 0/4/47, 7.8%, L4 | 13/33/5, 90.2%, L12 | 13/30/8, 84.3%, L16 |
| 7362 MySQL Overview | 86 | 0/1/85, 1.2%, L0 | 0/33/53, 38.4%, L33 | 0/33/53, 38.4%, L32 |
| 9628 PostgreSQL Database | 40 | 0/0/40, 0.0%, L0 | 0/40/0, 100.0%, L40 | 0/40/0, 100.0%, L40 |
| 11835 Redis (redis-ha) | 17 | 0/0/17, 0.0%, L0 | 0/16/1, 94.1%, L16 | 0/16/1, 94.1%, L16 |
| 10991 RabbitMQ-Overview | 49 | 0/0/49, 0.0%, L0 | 0/0/49, 0.0%, L0 | 0/0/49, 0.0%, L0 |
| 12900 SpringBoot APM | 51 | 0/11/40, 21.6%, L9 | 0/45/6, 88.2%, L45 | 0/44/7, 86.3%, L42 |
| 3662 Prometheus 2.0 Overview | 72 | 0/3/69, 4.2%, L3 | 0/55/17, 76.4%, L54 | 0/55/17, 76.4%, L54 |
| 14584 ArgoCD | 39 | 0/0/39, 0.0%, L0 | 0/29/10, 74.4%, L15 | 0/29/10, 74.4%, L15 |
| **Holdout total** | **514** | 0/29/485, **5.6%**, L25 | 14/352/148, **71.2%**, L232 | 14/334/166, **67.7%**, L240 |

Reading it: oneagent barely works on these because the exporters (database, broker, GitOps, Prometheus itself) have no
OneAgent equivalent at all. That is a property of the target model, not a parser weakness. Otel works wherever the
Collector pipeline exists, but 63% of converted queries (232 of 366) carry a low-confidence flag, which is the cost of the
unverified naming assumptions.

## After fixes (generic only)

Three defects were found; the first two changed the figures.

1. **`a or b` fallback idiom.** `rate(x[w]) or irate(x[w])` (MySQL, 48 queries) was rejected as a set operator. When both
   sides read the same selectors (same metric, same matchers), `or` only picks a fallback, so the left side is translated
   and a reason is recorded. Different series on either side remain unconvertible.
2. **Variable as grouping label.** `by ($grouping)` raised a parse error (3 ArgoCD queries). It now parses; the split is
   not applied and a reason says so. Those three queries still fail for a different reason (`round()` has no translation),
   so the figure did not change.
3. **Parser crash on truncated input.** `a offset` raised `IndexError` instead of `ParseError`. Found by the fuzz test;
   the token cursor now stays on the end token.

Only MySQL moved: otel 38.4% to 87.2%, hybrid 38.4% to 87.2%.

| Corpus | oneagent | otel | hybrid |
|---|---|---|---|
| Holdout, after fixes (514) | 0/29/485, 5.6%, L25 | 14/394/106, 79.4%, L274 | 14/376/124, 75.9%, L282 |
| Original six (613), after fixes | unchanged: 29.5% | unchanged: 87.1% | unchanged: 86.3% |

The after-fix figure is partly a consequence of looking at the holdout, so it is **not** held-out evidence any more.
The MySQL jump in particular rests on one idiom. The untuned row is the headline.

## Bootstrap intervals (95%, dashboard-level, 10,000 draws, seed 20261102)

| Group | Dashboards | Queries | oneagent | otel | hybrid |
|---|---|---|---|---|---|
| Original six | 6 | 613 | 29.5% [15.5, 50.7] | 87.1% [77.1, 92.6] | 86.3% [73.5, 93.1] |
| Holdout, after fixes | 12 | 514 | 5.6% [1.5, 10.6] | 79.4% [61.0, 91.5] | 75.9% [57.9, 87.4] |
| All 18, after fixes | 18 | 1,127 | 18.6% [8.1, 30.2] | 83.6% [72.3, 90.6] | 81.5% [68.9, 89.3] |

The untuned holdout intervals, from the first run (same seed and draws): oneagent 5.6% [1.5, 10.6], otel 71.2%
[51.6, 90.2], hybrid 67.7% [49.5, 84.9]. The intervals are wide because 12 dashboards is a small sample and the
dashboards differ greatly (RabbitMQ 0%, PostgreSQL 100%). The original-six and holdout oneagent intervals do not
overlap, so the earlier 29.5% should not be quoted as the expected oneagent rate. For otel the two intervals overlap,
so the data do not show a significant difference between the training and holdout sets, only a lower point estimate.

## Remaining unconvertible patterns (holdout, otel, after fixes: 106 queries)

| Count | Pattern | Nature |
|---|---|---|
| 38 | `group_left` joins to an info metric (`rabbitmq_identity_info`) | `timeseries` has no join; needs a `lookup` or entity attributes. 38 of 49 RabbitMQ queries use the idiom |
| 23 | `_sum`/`_count`/`_bucket` of histograms and summaries in `rate()`/`increase()` | the receiver folds them (O16); DQL accessors unverified (Q4) |
| 10 | `time() - x` (uptime, age) | no equivalent |
| 8 | counters queried without `rate()`/`increase()` | a raw counter value has no delta-store equivalent |
| 7 | `sum_over_time`, `changes`, `delta`, `round`, `clamp_max` | functions with no DQL translation |
| 6 | `count()` of series | no Grail series count; needs an entity query |
| 4 | `topk` | no `timeseries` equivalent |
| 4 | `or` between different series | one `timeseries` cannot union different metrics |
| 6 | one each (two for comparisons): summary quantile, series-to-series comparison (2), `min()` over a multi-metric expression, start-time series, operands with different dimension sets | various |

Under oneagent, 485 of 514 holdout queries are unconvertible, overwhelmingly "no Dynatrace mapping for `<exporter
metric>`".

## Simulation check

`scripts/make_otel_catalogue.py --grafana fixtures/real/grafana-holdout` followed by `otel_catalogue_check.py` on an
`--ingest-mode otel` run, default scenario: 238 OK, 2 dimension-missing, 0 missing, 99.2% of 240 tiles resolve. This is
circular: the catalogue is generated from the same dashboards under the same assumptions (O5, O16, O19), so it shows
only that the tool and the simulator agree, not that Grail does. The two misses are `id` on `process_cpu_seconds_total`
and `resource` on `kube_pod_info`, labels that no scenario models.

## Tests added

160 tests: `tests/test_evidence_grafana.py` (101: coverage floors for 12 dashboards by 3 modes, provenance, Prometheus-only
check, honesty invariants, golden translations, bootstrap and CLI checks) and `tests/test_promql_fuzz.py` (59: five
seeds of a PromQL generator over the supported grammar; the parser raises only `ParseError`; translation is always
classified, non-exact results always carry a reason, ok results render a `timeseries`; an otel translation never drops a
literal `label="value"` matcher without saying so; oneagent output is deterministic; malformed and truncated input).
Floors are about 5% below measured values. Full suite: 472 passing.

## Threats to validity

- **Community dashboards are not an enterprise estate.** They are generic and popular; an organisation's dashboards
  will have custom recording rules, custom exporters and different naming. The sample is 18 dashboards from 12 tool
  families chosen by one person; the families skew towards Kubernetes and databases.
- **Offline only.** Nothing was run against a Dynatrace tenant. "Converted" means the tool produced a query and a stated
  reason, not that the query returns the same numbers as Grafana. Exact is rare and approximate covers a lot.
- **Otel figures rest on unverified assumptions.** Metric names preserved (O5), case handling (O7), the histogram folding
  (O14, O16), `job`/`instance` mapping (O19, O20) and the existence of the Collector pipeline at all (O3, O24). About
  two thirds of converted holdout queries (274 of 408 after fixes) carry a low-confidence flag. If those assumptions fail, the otel and
  hybrid columns fall, possibly to near zero.
- **Oneagent mapping coverage is a research artefact**, built from public documentation by the same team; the holdout
  shows it does not extend to exporters it was not built for.
- **Selection and tuning bias.** The original six were used to develop the translator; only the untuned holdout row is
  unbiased, and only until the next tuning round. The near-duplicate Kubernetes dashboards (315 and 6417) are not
  independent in subject matter.
- **Small sample.** With 12 to 18 clusters the percentile bootstrap interval is itself approximate and tends to be
  slightly narrow. Dashboards with 6 to 14 queries weigh little in the pooled figure but count as much in the resample.
- **Counting unit.** Queries are counted, not panels or business value; one dashboard (Node Exporter Full) holds 301.
- **The simulation is circular** (see above) and the `or` fix is a judgement that the fallback idiom is equivalent.
