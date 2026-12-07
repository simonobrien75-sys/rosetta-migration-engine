# Evidence summary: all three donor systems (2026-11-02)

All figures are offline, on public or synthetic data. Nothing has yet been deployed to a Dynatrace tenant or run against real source systems. Details, method and threats to validity are in `evidence-grafana.md`, `evidence-appd.md` and `evidence-opsview.md`. Each figure can be reproduced with `python scripts/evidence_<tool>.py`.

## How the figures were protected from bias
- **Held-back data.** Each tool was tested on new material that was not used to build or tune it: 12 more Grafana dashboards, 52 more AppDynamics rules and a new set of 129 Opsview checks.
- **Pre-registration.** Expected outcomes were written before the tool was run. The AppDynamics expectations are hashed so they can't be changed silently.
- **Untuned first.** The headline figure is the score before any fix. Scores after fixes are reported separately, because they are no longer held out.
- **Ranges, not single numbers.** Every figure has a 95% interval: a bootstrap over dashboards, rules or templates, and a Wilson interval for proportions.

## The measures used (they are not interchangeable)

| Measure | Meaning | Grafana figure | Basis |
|---|---|---|---|
| Converted | The tool produced a Dynatrace equivalent for a query | **77.3%** of 1,127 queries (95% range 61–88%) | 18 public dashboards, held-back data scored first. Supersedes the earlier 84%. |
| Returned data | A converted tile ran in the tenant and showed values | **96.8%** (209 of 216 tiles) | Day 2 trial, stand-in data with the real metric names |
| Verified correct | A tile the tool marks as correct matched a real Prometheus exactly | **39 of 39** (95% lower bound about 91%) | Synthetic deterministic data. Fixes were made on the same data, so this is in-sample. |
| Automatic outcome | An alert rule converted or correctly marked "covered by Davis" | AppDynamics 73.1%, Opsview 26.4% | Synthetic rules and checks |

## Results

| Donor | Sample | Untuned on held-back data | All data, after generic fixes | 95% range |
|---|---|---|---|---|
| **Grafana**, OpenTelemetry mode | 18 public dashboards, 1,127 queries | 71.2% (12 new dashboards) | **77.3%** converted (was 83.6% before the trial-tenant fixes, see `trial-stress-results.md`) | 61–88% |
| Grafana, agent metrics only | same | 5.6% | 18.6% | 8–30% |
| **AppDynamics** | 67 synthetic health rules | 71.2% (52 new rules) | **73.1%** automatic outcome | 62–82% |
| AppDynamics, no human work | same | 42.3% | 40.3% | 29–52% |
| **Opsview** | 129 synthetic service checks, 15 templates | 16.3% | **26.4%** automatic outcome | 20–35% (Wilson) |

Testing: **1,229 automated tests** pass (up from 312), plus 5 known gaps marked as expected failures. These include seeded randomised ("fuzz") tests on the PromQL parser, AppDynamics rules and Nagios thresholds.

## What the evidence says

1. **AppDynamics holds up.** The automatic-outcome rate on 52 unseen rules (71%) matches the original 15 (73%). The pre-registered decision matched for 52 of 52 rules after fixes, and 50 of 52 before them. The main cost is not conversion but the service-mapping sheet: with a complete map, 48% of rules need no human work; with only suggestions, 15%.
2. **Grafana depends on one decision.** With metrics forwarded through OpenTelemetry, 84% of queries convert, and the lower end of the range is still 72%. With Dynatrace's agent metrics only, the figure is about 19%, and the earlier 29.5% turned out to be optimistic. About two thirds of the OpenTelemetry conversions rest on metric-naming assumptions that a one-hour trial-tenant test can settle.
3. **Opsview is the weakest, for a clear reason.** The earlier "85–95% likely" was an estimate and is withdrawn. Of the 86 checks the tool sends to manual:
   - about 22 are network and service probes (HTTP, TCP, DNS, TLS certificates, SMTP, SSH and similar). These would map to Dynatrace synthetic monitors, which the tool does not yet produce.
   - about 13 are database checks (MySQL, PostgreSQL, Oracle). These would map to Dynatrace database extensions.
   - about 23 are in-house scripts or passive checks. They have no automatic equivalent.
   - the remaining 28 or so are standard host checks with unusual arguments, per-host macros or no Grail equivalent.

   Adding synthetic-monitor and extension outputs could plausibly lift Opsview to around 50%. That is a projection, not a measurement.
4. **The testing found and fixed real defects.** Untuned, the Opsview path crashed on 13 checks and silently dropped 37. AppDynamics had three scoping errors, one of which widened a query to a whole application. Grafana had a parser crash and two translation gaps. All were fixed generically, with tests.

## Threats to validity (common to all three)
- Community dashboards and synthetic rules and checks are not an enterprise estate. The engineers who wrote the synthetic data also wrote the expectations, so agreement is partly circular.
- "Converted" means a well-formed equivalent was produced, not that it was proven to behave identically in a tenant.
- The sample sizes are modest (18 dashboards, 67 rules, 15 templates), which is why the ranges are wide.

## Trial tenant results (3 November 2026)
- **Deploy (Day 1, `trial-results-day1.md`):** all 27 ready configs were accepted (22 Davis detectors, 3 teams, 2 Gen3 dashboards), and a re-run created no duplicates. Two issues were found and fixed: empty team descriptions, and under-documented token scopes.
- **OpenTelemetry (Day 2, `trial-results-day2.md`):** all 317 Prometheus names were stored unchanged, including case and `_total`. Counters, `rate:1s` and the `service.name` mapping all work. **209 of 216 generated Grafana tiles ran in the tenant and returned data (96.8%).**
- **Stress test (`trial-stress-results.md`):** hard synthetic content for all three donors, no crashes, and every config marked ready was accepted. Four translator defects were found and fixed, including filters being silently dropped. After the fixes, every converted stress tile ran with correct values. Grafana OTel conversion was re-measured at 77.3%, lower because the tool no longer claims tiles that the tenant rejects.

- **Differential test against a real Prometheus (`differential-results.md`):** the same deterministic data went to Prometheus 3.15.1 and to Dynatrace, and every converted tile was compared value by value. Of the tiles the tool **claims** are correct, **39 of 39 testable tiles matched Prometheus exactly**. Every mismatch was on a tile already flagged for review, and 86 of 99 flagged tiles were already right. Eight more defects were fixed, including gauge sums inflated 4× and counter averages taken over samples instead of series.

- **Terraform output (`trial-terraform-results.md`):** Terraform is a common route for automating Dynatrace configuration, so the engine also writes metadata YAML plus a reusable module for the official provider. On the trial the same 27 items applied with no errors, a re-run showed no changes, tampering was repaired and destroy removed everything. Classic dashboards could not be tested: this new trial environment has no classic dashboard API at all, a sign that classic dashboards are being retired.

## Not yet tested
- ~~A real deploy~~: done on a trial tenant.
- ~~The OpenTelemetry naming checks~~: done for a default Collector. Each organisation's own Collector settings still need checking (Q11).
- **Real estate content:** figures from real, non-public dashboards, rules and checks, in place of synthetic data. Contributions of anonymised results are welcome.
- **Opsview scope:** synthetic-monitor and extension outputs are not yet generated.
