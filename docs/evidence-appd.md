# AppDynamics workstream: evidence and confidence

AppDynamics Test Engineer, 2026-11-02. This extends `docs/appd-results.md`, which reported 15 synthetic rules
that the tool had been calibrated against. Fifteen in-sample rules cannot support a percentage, so this note adds
a 52-rule holdout set with expectations written first, reports the untuned result separately from the
after-fix result, and puts intervals and a sensitivity analysis around the headline figure.
Reproduce everything with `python scripts/evidence_appd.py` (add `--json` for machine output).

## 1. Method

1. **Write the holdout and its expectations before running anything.** `fixtures/appd-holdout/` holds 52 synthetic
   health rules for one invented application (`retail-platform`, six tiers, eight nodes, nine BTs, three backends),
   three dashboards, inventory files, a Dynatrace entity export and two entity maps. Each rule carries an
   `_expected` block (decision ID, disposition, analyzer and outcome bucket) taken from the decision table in
   `docs/appd-workstream.md` §3.2, applied to the entity map written alongside it. Dashboards carry the expected
   mapped/unmapped state of every series. The files were then hashed (`PREREGISTRATION.sha256`, checked by a test).
2. **Run the tool untuned.** The numbers in §3 were taken before any code change. The raw result is kept in
   `docs/evidence-appd-untuned.json`.
3. **Fix only generic defects**, then report "after fixes" separately (§4).
4. **Interval and sensitivity analysis** over all 67 rules (15 extended plus 52 holdout) in §5 and §6.

**Definitions** (unchanged from `appd-results.md`). *Automatic outcome*: the rule lands in fully handled,
needs-edit or do-not-migrate, i.e. anything except manual. *No human work*: fully handled (generated and
deployable) or do-not-migrate (Davis already covers it). The second is the stricter and more useful figure.

**Entity map used for the headline.** The mixed map `appd_entity_map.example.csv` (33 rows). The application tag
and most tiers, nodes and BTs are `approved`. Catalog's tier rows and three BT or backend rows are `suggested`.
Reporting, `orders-node-02` and Billing's process group have no row. This is a plausible mid-migration state,
not a best case and not a worst case.

## 2. Rule mix and its public grounding

| Family | Rules | Basis |
|---|---|---|
| Business transaction performance | 16 | Largest family. AppD's BT metrics are ART, CPM, errors per minute, percentiles, slow/stall counts. The BT scopes (all, specific, in tiers, pattern, tags) are the API's `businessTransactionScope` values |
| Tier / node transaction | 5 | `TIER_NODE_TRANSACTION_PERFORMANCE`, all-tiers and specific tiers |
| Tier / node hardware (JVM, CLR, CPU) | 7 | Heap %, GC time, threads, CLR GC, host CPU; `evalMatchingCriteria` `ANY_NODE` and `PERCENTAGE_NODES` |
| Servers (hardware, disk, availability) | 3 | `SERVERS_IN_APPLICATION` |
| Overall application | 5 | static, default-shape baseline, expression ratio, expression with baseline, slow calls |
| Service endpoints, backends, errors | 3 + 3 + 2 | all-errors and specific-error scopes |
| JMX, custom metric, EUM (x3), information point, database, overage | 8 | the long tail the API lists as `affectedEntityType` values |

Shape mix: 41 rules use a static comparison, 13 use a baseline condition (some rules use both), 5 combine several conditions (ALL, ANY or CUSTOM), 4 carry a warning criteria, 1 is disabled and 1 uses a non-default schedule.
Thresholds are round numbers, so no rule is tuned to a boundary.

**Grounding is thinner than the brief asked for.** The entity-type, scope, aggregation and comparator values come
from the Health Rule API reference already cited in `appd-workstream.md` §1.2. The default rules that AppD ships
(a baseline rule on BT response time with a load guard, one on BT error rate, node CPU/memory/disk and
availability rules) come from practitioner knowledge, which `appd-workstream.md` already flags as unverified.
Two attempts to fetch the public default-health-rules page failed (one 404, one expired certificate), so I did not
confirm the mix against the current docs. The family proportions are therefore my judgement of a typical estate,
and I have no population figure for one. They deliberately over-represent hard cases (about 27% are in the
manual-by-design long tail), because a holdout made only of easy rules would flatter the tool.

## 3. Pre-registered versus untuned actual (52 rules)

| Measure | Result |
|---|---|
| Bucket agreement with `_expected` | **48 / 52 (92.3%)** |
| Decision agreement (rule ID, disposition, analyzer) | **50 / 52 (96.2%)** |
| Both | 48 / 52 |

| Untuned outcome | Rules | % |
|---|---|---|
| Fully handled | 14 | 26.9 |
| Generated, needs edit | 15 | 28.8 |
| Do not migrate (Davis covers) | 8 | 15.4 |
| Manual | 15 | 28.8 |
| **Automatic outcome** | **37 / 52** | **71.2** (Wilson 57.7 to 81.7) |
| **No human work** | **22 / 52** | **42.3** (Wilson 29.9 to 55.8) |

The four misses, all recorded before any change:

| Rule | Expected | Got | Verdict |
|---|---|---|---|
| 305 regex BT pattern | manual | needs edit | **Tool defect.** The regex was dropped and the query fell back to every endpoint in the application. It was `skip: true`, so not dangerous, but silently wider than the source |
| 328 host CPU baseline on node hardware | needs edit (adaptive) | do not migrate | **Tool defect.** The built-in row ignored the condition shape, so a baseline rule was "covered" |
| 329 machine availability below 1 | do not migrate | manual | **Tool defect.** A `BELOW` comparator was counted as "stricter than the default", which sent availability to a metric with no query |
| 341 backend errors per minute | needs edit | manual | **My expectation was wrong.** The metric map row is a span query, not a timeseries, so no detector is possible and manual is correct |

Dashboards: **18 / 24 series mapped, matching the pre-registered 18 / 24** (per-dashboard 7/8, 5/6, 6/10).

## 4. After fixes

Three generic changes, none keyed to a rule ID or name:

1. `dtmigrate/appd/scope.py`: a BT pattern with no DQL form (regex) now yields an `UNMAPPED:bt-pattern` sentinel
   scope instead of reusing the broader tier/application scope.
2. `dtmigrate/transform/appd_rules.py`: `D-NODE-HW-BUILTIN` applies only to static conditions, as the design
   table says. Baselines on node hardware go to `D-NODE-HW-BASELINE`.
3. `dtmigrate/transform/appd_rules.py`: availability metrics are never "stricter than the default", whatever the
   comparator.

| After fixes | Fully | Edit | Davis | Manual | Automatic | No human work |
|---|---|---|---|---|---|---|
| Holdout (52) | 14 | 16 | 8 | 14 | **38 / 52 = 73.1%** (Wilson 59.7 to 83.2) | **22 / 52 = 42.3%** (29.9 to 55.8) |

Agreement with the pre-registered expectations rises to decision 52 / 52 and bucket 50 / 52. The two remaining
bucket misses (305, 341) are errors in my expectations, not tool faults, and I have left the fixture unchanged
and encoded them as known misses in `tests/test_evidence_appd.py`. The fixes moved the headline by under two
points and the no-human-work figure by none. They matter more for correctness than for the number. The
extended-set figures are unchanged (73.3% / 33.3%) and the full suite stays green.

Note that I corrected two defects the holdout exposed; I did not look for others after seeing the answers. A
second reviewer using a fresh holdout would probably find more.

## 5. Confidence intervals

Wilson 95% interval for the proportion, and a rule-level percentile bootstrap (seed 20261102, 10,000 draws).

| Set | Measure | Point | Wilson 95% | Bootstrap 95% |
|---|---|---|---|---|
| Holdout, 52 | Automatic outcome | 73.1% | 59.7 to 83.2 | 61.5 to 84.6 |
| Holdout, 52 | No human work | 42.3% | 29.9 to 55.8 | 28.8 to 55.8 |
| Extended, 15 (in-sample) | Automatic outcome | 73.3% | 48.0 to 89.1 | 46.7 to 93.3 |
| Extended, 15 (in-sample) | No human work | 33.3% | 15.2 to 58.3 | 13.3 to 60.0 |
| **Pooled, 67** (after fixes) | **Automatic outcome** | 73.1% | **61.5 to 82.3** | 62.7 to 83.6 |
| **Pooled, 67** (after fixes) | **No human work** | 40.3% | **29.4 to 52.3** | 28.4 to 52.2 |

The untuned pooled figures were 71.6% (Wilson 59.9 to 81.0) and 40.3%. The honest reading: the automatic
figure is about 60 to 80%, and the share needing no human work is about 30 to 50%. The earlier "73%" was an
automatic-outcome figure; the no-human-work figure was always about a third. The two sets are synthetic and not
a random sample of any estate, so the intervals describe sampling noise over *these rules*, not uncertainty
about a real controller.

## 6. Entity-map sensitivity (holdout, 52 rules)

| Map | Fully | Edit | Davis | Manual | Automatic | No human work | Dashboard series |
|---|---|---|---|---|---|---|---|
| (a) Complete: every usable row approved | 17 | 13 | 8 | 14 | 73.1% | 48.1% | 20 / 24 |
| Headline: mixed (as §1) | 14 | 16 | 8 | 14 | 73.1% | 42.3% | 18 / 24 |
| (b) Suggestions only: every row `suggested` | 0 | 30 | 8 | 14 | 73.1% | 15.4% | 18 / 24 |
| (c) Empty | 0 | 30 | 8 | 14 | 73.1% | 15.4% | 0 / 24 |

Reading the table:

- **The automatic-outcome figure does not move with the map**, by construction: the map decides whether a
  generated detector may deploy, not whether one is generated. Quoting only that figure hides the real cost.
- **No human work swings from 15% to 48%** on mapping alone. With no approvals nothing deploys; the 8
  Davis-covered rules are the whole "no work" set.
- The gap between (a) and the headline (3 rules) is small here because the unmapped entities touch few rules.
  On a real estate with partial OneAgent coverage it will not be.
- With an empty map every dashboard series becomes a placeholder (0 / 24), versus 18 to 20 with a map.
- Even a complete map leaves 13 rules needing edits (baselines, percentage-of-nodes, review-gated backends and
  errors) and 14 manual: the ceiling is about 48% no-human-work, not 100%.
- Extended set, for comparison: 2 / 0 / 0 fully handled under headline, suggestions-only and empty; 6 / 8 / 8
  needs-edit.

## 7. Threats to validity

1. **Synthetic rules are not a controller estate.** I wrote both the rules and the expectations. Real exports
   contain unusual metric paths, nested expressions, hundreds of near-duplicate rules and whatever people did in
   2017. The holdout measures whether the tool matches its own design on plausible inputs, which is necessary
   but not sufficient.
2. **Same author, same design.** The expectations come from the decision table the tool implements, so agreement
   is partly circular. The informative result is the four disagreements, three of which were real defects. The
   holdout cannot show that the decision table itself is right (for example, whether Davis really covers load
   drops, or whether the 60% violating-samples ratio is faithful).
3. **Entity mapping effort is the real cost.** The headline depends on an entity map I authored. Producing and
   approving that map for hundreds of BTs, nodes and tiers is human work this metric does not count. Section 6
   shows how much the result depends on it.
4. **Payload formats are unverified until a tenant deploy.** Detectors over computed series, `classicEntitySelector`
   inside detector filters, `endpoint.name` patterns, Grail units, the `numberOfSignalFluctuations` direction and
   Workflow skeletons are all still listed in `appd-results.md` §4. "Fully handled" means "generated, deployable by
   the tool's own rules and passes offline validation", not "verified to deploy and alert correctly in Dynatrace".
5. **Counting rules, not effort or risk.** A needs-edit rule can be a ten-second approval or an afternoon.
   Rules are also not equally important: BT baselines in the default set matter more than a stray JMX rule.
6. **Grounding of the mix is partial** (§2). Proportions are my judgement; I have not been able to cite a public
   distribution.
7. **Small intervals still assume independence.** Real estates have many near-identical rules, which makes the
   effective sample smaller than the rule count and the true interval wider than Wilson suggests.
8. **Dashboards are counted per series**, not per widget layout fidelity, and the AppD dashboard export schema is
   itself unverified.

## 8. What would raise the credibility further

- A blind holdout written by someone who has not read the decision table.
- A real, anonymised controller export (rules only) mapped and approved by hand, with approval time recorded.
- One tenant deploy of a representative sample to settle the payload items in threat 4.

## Files

- `fixtures/appd-holdout/`: rules, three dashboards, inventory, entity maps (`.example.csv` mixed, `.complete.csv`),
  `PREREGISTRATION.sha256`.
- `docs/evidence-appd-untuned.json`: the untuned run.
- `scripts/evidence_appd.py`: the harness.
- `tests/test_evidence_appd.py` and `tests/test_appd_fuzz.py`: per-rule expectations, sensitivity, statistics and
  seeded property tests (433 test cases).
