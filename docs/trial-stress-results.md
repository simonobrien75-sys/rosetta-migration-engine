# Stress test on the trial tenant, and other donor tools (3 November 2026)

## 1. Stress corpus

`scripts/make_stress_corpus.py` creates `fixtures/stress/`. It is seeded and contains only synthetic data, built to be harder than the earlier corpora.

| Donor | Content |
|---|---|
| Grafana | 3 dashboards and 45 distinct PromQL expressions. They cover histograms, summaries, subqueries, `on() group_left`, `offset`, `label_replace`, `predict_linear`, `bool` and set operators, `topk`, `absent`, `scalar`, Grafana variables, and a panel using more than 10 metrics. Panel types include modern, legacy graph and singlestat, heatmap and table, with nested collapsed rows, repeats and a legacy `rows[]` schema. There are also 12 unified alerts using math expressions, classic multi-condition OR, ranges, no-data handling and Unicode names. |
| AppDynamics | 69 hard variants of the held-back rules: CUSTOM `(A AND B) OR C`, ANY across 4 mixed conditions, warning-only, no-data triggers, edge thresholds (0, negative, 1e9), disabled rules with long names containing quotes, regex business-transaction scopes, and nested metric expressions. |
| Opsview | 49 awkward checks: Nagios ranges (`@`, `~`), macros (`$HOSTADDRESS$`, `%DISKWARN%`), SNMP v3 OIDs, NRPE and SSH wrappers, Windows `check_nt` and WMI, databases, JMX, queues, logs, cluster and custom scripts. |

The stand-in exporter (`scripts/fake_exporter.py`) also serves a 12-bucket latency histogram and a Prometheus summary. These go through the real Collector to the trial.

## 2. Results

**No crashes.** The tool turned the whole corpus into a Monaco project in seconds.

| Check | First run | After fixes |
|---|---|---|
| Configs marked ready that the tenant accepted | 42 of 42 | 41 of 41 |
| Converted stress tiles that ran in Grail and returned data | 34 of 43 (4 rejected, 5 empty) | **34 of 34** |
| Stress tiles with values matching the known stand-in rates | 1 of 3 checked (filters dropped) | **3 of 3** |
| Real Day 2 dashboards: tiles rejected by Grail | 2 | **0** (189 of 216 return data; the other 27 are explained in section 3) |
| Offline validator | Flagged 1 stress dashboard with overlapping tiles | Same. The overlap comes from the generated source layout. |

The tool held back 103 of 145 stress configs for human review rather than guessing. This is the intended behaviour for content this hard.

## 3. Defects found and fixed

1. **"Not equal" and pattern filters were silently dropped. This was the most serious defect.** `mode!="idle"` and `mode=~"user|system"` were noted in the report but still marked high confidence. The tiles showed plausible but wrong numbers: 36/s instead of 18/s.
   - The tool now translates `!=`, alternations (`a|b`), prefixes (`abc.*`), suffixes and contains patterns, and their negations, into DQL.
   - Anything else is marked low confidence and sent to review.
   - Verified in the tenant against known rates.
2. **Histogram percentiles came back empty.** Through the Collector, the tenant stored a Prometheus histogram as `<name>` (sum and count) plus `<name>_bucket` with an `le` dimension, and `percentile()` returned nothing.
   - `histogram_quantile` in OTel mode is now sent to review (Q3), with guidance.
   - Summaries were confirmed rejected by the tenant ("Unsupported metric").
3. **Panels with more than 10 metrics were rejected** (`TOO_MANY_METRIC_KEYS_IN_TIMESERIES`). These panels now go to review.
4. **Legend-based field names with spaces or slashes** ("CPU some", "I/O full") failed to parse. They are now wrapped in backticks.

Still open: when a filter applies to only one metric in a multi-metric query, the tile returns nothing (5 Kubernetes tiles). The other 22 empty tiles come from the stand-in data's placeholder label values (20) and from built-in metrics the trial lacks (2).

Tests: **1,200 pass** (16 new in `tests/test_trial_stress_fixes.py`), plus 5 expected failures.

**Effect on the evidence figures.** The Grafana OpenTelemetry figure falls from 83.6% to **77.3% converted (95% range 61–88%)** across 18 dashboards. On the original six it falls from 87.1% to 83.5%, and on the held-back twelve to 69.8%. The new figure is lower but more accurate: the tool no longer counts tiles that the tenant rejects or returns empty.

## 4. Other donor tools: research

No official Dynatrace converter was found for Grafana/PromQL, Nagios-family tools or AppDynamics. The Dynatrace community's advice for Grafana is to rebuild by hand ([community thread](https://community.dynatrace.com/t5/Dashboarding/How-to-convert-Grafana-Dashboard-to-Dynatrace/m-p/280523)). Dynatrace's own converter only handles its classic metric selectors ([docs](https://docs.dynatrace.com/docs/shortlink/metrics-selector-conversion)). Splunk and Elastic migrations are already served by the Dynatrace partner Crest Data, which reports about 70% of dashboards and 75% of alerts automated (vendor figures). See [Crest Data](https://www.crestdata.ai/splunk-to-dynatrace-migrations/) and [iTWire](https://itwire.com/it-industry-news/deals/dynatrace-and-crest-data-partner-to-accelerate-migrations-from-traditional-observability-solutions.html). For Datadog there are services ([Kolomolo, AWS Marketplace](https://aws.amazon.com/marketplace/pp/prodview-a5wgrmc5ucdtk) and [RapDev](https://www.rapdev.io/resources/datadog-tool-migration-dynatrace)) but no public converter. Users map monitors to Dynatrace metric events by hand ([community](https://community.dynatrace.com/t5/Open-Q-A/DataDog-migration-to-Dynatrace-Help-to-know-DataDog/m-p/278275)). Nagios-to-Zabbix migrations are done with custom scripts or by hand ([Zabbix blog](https://blog.zabbix.com/migrating-nagios-to-zabbix-lessons-learned/30917/)).

Candidates ranked by value for effort (my assessment):

| Rank | Donor | Why it fits | Effort |
|---|---|---|---|
| 1 | **Prometheus rule files** (alerting and recording rules, Alertmanager) | Same PromQL engine already built; only a small extractor is needed. Any Grafana/Prometheus estate has these. | Low |
| 2 | **Nagios Core, Icinga 2, Naemon, Checkmk** | Same plugin-and-threshold model as Opsview; the Nagios translator is reused, so only extractors are needed. No converters exist. | Low |
| 3 | **Prometheus/Grafana Loki (LogQL)** | Extends the Grafana path to log panels and log alerts; DQL has strong log support. | Medium |
| 4 | **Zabbix** | Widely used on-premises; no Dynatrace converter. Its own trigger expression language needs a new parser. | Medium |
| 5 | **Datadog** monitors and dashboards | Clear demand, only services available; simple JSON API, and the metric query language maps well to DQL. | Medium |
| 6 | **AWS CloudWatch alarms, Azure Monitor alerts** | Simple JSON; Dynatrace already ingests both clouds, so mapping is mostly metric names. | Low–medium |
| 7 | **New Relic** (NRQL) | SQL-like and translatable, but a larger grammar. | Medium–high |
| 8 | **Microsoft SCOM, SolarWinds** | Common in Windows-heavy and public-sector estates, but complex XML management packs or proprietary exports. | High |
| — | Splunk, Elastic | Already covered by a Dynatrace partner. Not worth competing. | — |

Recommendation: 1 and 2 cost little and widen coverage straight away. Pick 4–6 based on what the target estate actually runs.
