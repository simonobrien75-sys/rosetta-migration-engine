# Differential test: Dynatrace tiles against a real Prometheus (3 November 2026)

## Why

Every earlier test cycle found new defects because each one tested a new layer (structure, then acceptance, then execution), and none compared **values** against an independent truth. The tests were written by the same process that built the tool, and "converted" counted tiles that ran but were wrong. This test adds that missing truth. See the root-cause discussion in the session notes and section 4 below.

## Method

- **Same data, two engines.** One deterministic stand-in exporter (`scripts/fake_exporter.py`) gives every gauge series a fixed, distinct value and every counter series a fixed, distinct rate. It is scraped every 15 s by both:
  - an official **Prometheus 3.15.1** (`tools/prometheus`, checksum verified; config `deploy/prometheus/prometheus-diff.yml`);
  - the **OTel Collector**, sending to the trial tenant `<trial-env-id>`.
- **No hand-written expectations.** For every tile the tool converted (`scripts/differential_check.py`):
  - the original PromQL is evaluated in Prometheus;
  - the generated DQL is run in Grail;
  - the two sets of values are compared within a 2% tolerance.
  - Because the data is constant or linear, the exact sample time does not matter.
- **Coverage:** 3 stress dashboards and 6 real community dashboards.
- **What was skipped:**
  - tiles with Grafana variable windows (`[$__rate_interval]`), which follow the chart zoom;
  - look-backs longer than the run (`offset 1h`, `[1h]`, `predict_linear`);
  - ambiguous duplicate tile titles.
  - Other dashboard variables were set to "All".
- **Results are split by the tool's own confidence:** high or medium means it claims the tile is correct; low means it flags the tile for human review.

## Results

| | First comparison | Final, after fixes |
|---|---|---|
| Tiles the tool **claims** are correct that match Prometheus | not separable (mostly wrong windows and harness issues) | **39 of 40** (the 40th uses a Dynatrace built-in Kubernetes metric; the trial has no Kubernetes) |
| Tiles **flagged for review** that were already right | — | 86 of 99 (the other 13 needed the review they were flagged for) |
| All compared tiles matching | 5 of 24 (harness not yet fixed) | 125 of 139 (89.9%) |

**In this test, the tool is never confidently wrong.** Every mismatch is on a tile it had already sent to review.

## Defects found and fixed by this test

1. **Sums of gauges were too high by a factor equal to the samples per minute** (4× at a 15 s scrape). DQL's `sum(x)` also adds up samples over time. The tool now emits `sum(x, rollup:avg)`, which matches Prometheus exactly (196 and 210).
2. **Averages, minimums and maximums of counters averaged samples, not series** (0.75 where the correct value is 3.0). The tool now emits `avg(x, rate:1s, rollup:sum)`, which also matches exactly.
3. **One missing metric blanked every line of a multi-query tile.** Each source query now gets its own `timeseries` command, joined with `| append [...]`. This was verified in the tenant.
4. **Ungrouped queries merged lines that Prometheus shows separately.** The tool now splits by the Grafana legend labels, but always flags the tile for review, because a legend does not prove which labels tell the series apart.
5. **`sum without (...)`** merged all lines. It is now flagged for review.
6. **Dropped comparison filters** (`< 0.2`) were still counted as converted. They are now flagged for review.
7. **Label regexes with a redundant `^` or `$`** (such as `^k8s_.*`) were left untranslated. They are now translated.
8. **Confirmed assumptions no longer lower confidence.** O7 (mixed-case names kept) and O19/O20 (job and instance become `service.name` and `service.instance.id`) were verified on Day 2. Checking them once per estate, by reading its Collector config, replaces flagging every tile.

Tests: **1,209 pass**, plus 5 expected failures. All earlier tenant checks still hold:
- the stress output deploys with 41 of 41 accepted;
- 34 of 34 stress tiles execute;
- Grail rejects 0 of the 216 real tiles.

## What this means for the figures

- **Converted** (a query was produced): Grafana OTel stays at **77.3%** (95% range 61–88%).
- **Claimed correct without review** is a smaller share. In this comparison it was 40 of 139 tiles, and all 39 testable ones were right. Most converted tiles are drafts that need a quick human check, and about 87% of those drafts were already correct.
- In short: "The tool converts about three quarters of Grafana queries. When it says a tile is correct, it was right in every case tested against Prometheus. Everything else it marks for a human to check."

## Still not covered

- 87 tiles that cannot be compared fairly in a 25-minute run (zoom-dependent windows, long look-backs). A longer run, or a backfilled Prometheus, would cover them.
- Histograms (sent to review), and Dynatrace built-in metrics (need OneAgent or Kubernetes).
- AppDynamics and Opsview outputs. These have no reference engine on this PC; their values would need real source systems.
- Values on real, noisy data. This test uses constant and linear data, which proves the semantics but not edge cases such as counter resets combined with sparse data.
