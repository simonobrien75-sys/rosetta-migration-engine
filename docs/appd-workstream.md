# AppDynamics → Dynatrace workstream: research and design

AppDynamics Migration Specialist, 2026-11-02. This doc is for the engineer implementing the AppD path in `dtmigrate`.
Companion files: `docs/appd-metric-map.csv` (57 metric-path rows) and `fixtures/appd-extended/` (test fixtures).
**UNVERIFIED** marks anything I could not confirm in an official source. A claim with no citation is my own
design inference.

## 0. Summary for decision-makers

- **Nothing official to buy or reuse.** Dynatrace publicly offers no AppD→Dynatrace converter or accelerator.
  The public material is marketing: a "switch from AppDynamics" whitepaper and comparison pages pointing to
  "Dynatrace ONE services". Those services cover onboarding and instrumentation at scale, not config
  conversion. Whether services teams have an internal tool is still **UNVERIFIED**. Ask the account team.
- **The only prior-art converter can't be reused.** `JD-DT94/migration-assistant` is under a
  **Non-Commercial License** (viewing and internal non-commercial evaluation only, no redistribution or
  derivatives). We can learn from its ideas but must not copy its code into this project. Its AppD
  logic is sensible but shallow. Baseline rules are all classified "covered by Davis", ALL-conditions go to
  manual, and **it never scopes detectors to entities**. It says outright that there is "no reliable offline
  mapping" to entities.
- **The biggest lever is entity mapping, not metric mapping.** A correctly mapped metric with the wrong scope
  either watches everything or watches nothing. This design adds an entity-map CSV plus a scored matcher that
  uses AppD node `machineName`/IP against DT hosts, then PG → service, then BT `internalName` against
  `endpoint.name`.
- **The second lever is not migrating.** AppD's default baseline rules map to Dynatrace's built-in service
  anomaly detection. So do host CPU, memory, disk and availability rules. Those should be dispositioned
  `covered_by_builtin`, not converted.
- **Projected coverage (§9):** about **55–65% of health rules fully handled** (covered, or deployed after a
  light review), 15–20% generated but needing edits, and about 20% manual. Dashboards: about 55–65% of
  widgets. Policies: routing plan only in phase 1. Today's figure is 1 exact mapping out of 9.

## 1. Findings

### 1.1 Current code gaps (read-only review of `dtmigrate/`)

| # | Gap | Where |
|---|---|---|
| G1 | Health-rule metric paths are **relative** to the affected entity, e.g. `Average Response Time (ms)` and `Calls per Minute` on BT, tier and service-endpoint rules. The rosetta regex `.*\|Average Response Time \(ms\)$` needs a `\|` before the leaf, so the AppD **default BT rules never map**. | `rosetta/metric_map.csv`, `extract/appd.py::normalise_rule` |
| G2 | Conditions are grouped by `metricPath` into separate alerts, ignoring `conditionAggregationType`. With ALL or CUSTOM, that turns AND into OR, so alerts fire too often. Metric-guard conditions (`Calls per Minute > 50`) become standalone alerts. | `normalise_rule` |
| G3 | `affects` is reduced to one label. BT, tier and node scope is lost, so every detector is unscoped. | `normalise_rule` |
| G4 | `BASELINE_TYPE` only adds a note. `METRIC_EXPRESSION` reads `metricPath`, which is empty for expressions, so the expression is lost. | `normalise_rule` |
| G5 | `samples()` sets violatingSamples = slidingWindow = N. That is "every minute of N violates", which is stricter than AppD's "aggregate over N minutes violates". | `transform/alerts.py::samples` |
| G6 | Only the static analyzer is emitted. | `transform/alerts.py` |
| G7 | Dashboards: only `metricPath` directly under `metricExpressionTemplate` is read. `relativeMetricPath` with `entityMatchCriteria`, Boolean expressions (`expression1/2`) and `CANVAS_TYPE_GRID` are ignored. `y` is divided by 38 px regardless of canvas. The widget-type map uses `Gauge`, but exports probably use `GaugeWidget` (**UNVERIFIED**). Match widget types tolerantly. | `normalise_dashboard` |
| G8 | Schedules, policies, actions and inventory (tiers, nodes, BTs, backends) are not extracted. | `extract/appd.py` |
| G9 | The file loader reads only `<source>/appd/*.json`. The new fixtures sit in `fixtures/appd-extended/`, and their inventory, policy and schedule files need new loaders. | `load_files` |

### 1.2 AppD health rule model (Alerting API)

Source: [Health Rule API 26.9](https://help.splunk.com/en/appdynamics-on-premises/extend-appdynamics/26.9.0/extend-splunk-appdynamics/splunk-appdynamics-apis/alert-and-respond-api/health-rule-api).

- **Top level:** `name`, `enabled`, `useDataFromLastNMinutes` (1–360; the docs say "1 to 9 or a multiple of
  10"), `waitTimeAfterViolation` (≥1), `scheduleName` (default `Always`), `affects`, and `evalCriterias`
  with `criticalCriteria`/`warningCriteria`.
- **`affectedEntityType`:** `OVERALL_APPLICATION_PERFORMANCE`, `BUSINESS_TRANSACTION_PERFORMANCE`,
  `TIER_NODE_TRANSACTION_PERFORMANCE`, `TIER_NODE_HARDWARE`, `SERVERS_IN_APPLICATION`, `BACKENDS`, `ERRORS`,
  `SERVICE_ENDPOINTS`, `INFORMATION_POINTS`, `CUSTOM`, `DATABASES`, `SERVERS`, `EUM_API_MON`,
  `EUM_BROWSER_APPS`, `EUM_MOBILE_APPS`, `ADVANCED_NETWORK`, `OVERAGE_EVENT_TYPE`, `JMX`.
- **Scope sub-objects:**
  - BT: `affectedBusinessTransactions.businessTransactionScope` is one of `ALL_BUSINESS_TRANSACTIONS`,
    `SPECIFIC_BUSINESS_TRANSACTIONS`, `BUSINESS_TRANSACTIONS_IN_SPECIFIC_TIERS`,
    `BUSINESS_TRANSACTIONS_MATCHING_PATTERN` or `BUSINESS_TRANSACTIONS_BY_TAGS`.
  - Tier/node: `affectedEntities.tierOrNode` is `TIER_AFFECTED_ENTITIES` or `NODE_AFFECTED_ENTITIES`, with
    `affectedTierScope` (`ALL_TIERS`, `SPECIFIC_TIERS`, `TIERS_BY_TAGS`), `typeofNode` (`ALL_NODES`,
    `JAVA_NODES`, `DOT_NET_NODES`, `PHP_NODES`) and `affectedNodeScope` (`ALL_NODES`, `SPECIFIC_NODES`,
    `NODES_OF_SPECIFIC_TIERS`, `NODES_MATCHING_PATTERN`, `NODE_PROPERTY_VARIABLE_MATCHER`, `NODES_BY_TAGS`).
  - Backends: `backendScope`. Errors: `errorScope` (`SPECIFIC_ERRORS` takes `errors` plus optional `tiers`).
    Service endpoints: `serviceEndpointScope`.
  - JMX: `jmxOrNode`, `affectedJmxInstanceScope`. CUSTOM: `entityScope` (`APPLICATION_PERFORMANCE` or
    `SPECIFIC_ENTITY_PERFORMANCE`) plus `entityType` (`BUSINESS_TRANSACTION`, `NODE` or `SERVER`) and
    `affectedEntityName`.
  - Pattern matcher: `matchTo` (`STARTS_WITH`, `ENDS_WITH`, `CONTAINS`, `EQUALS`, `MATCH_REG_EX`),
    `matchValue`, `shouldNot`.
- **Criteria:** `conditionAggregationType` is `ALL` (default), `ANY` or `CUSTOM` (with a `conditionExpression`
  over shortNames A–H). There are at most 8 conditions.
- **Condition:**
  - `evalDetailType` is `SINGLE_METRIC` or `METRIC_EXPRESSION` (`metricExpression` plus
    `metricExpressionVariables[]`).
  - `metricAggregateFunction` is one of `MINIMUM`, `MAXIMUM`, `VALUE`, `SUM`, `COUNT`, `CURRENT`,
    `GROUP_COUNT`.
  - `metricEvalDetailType` is `SPECIFIC_TYPE` (`compareCondition` `GREATER_THAN_SPECIFIC_VALUE` or
    `LESS_THAN_SPECIFIC_VALUE`, plus `compareValue` ≥ 0) or `BASELINE_TYPE`.
  - Baseline fields: `baselineCondition` (`WITHIN_BASELINE`, `NOT_WITHIN_BASELINE`, `GREATER_THAN_BASELINE`,
    `LESS_THAN_BASELINE`), `baselineName`, `baselineUnit` (`STANDARD_DEVIATIONS` or `PERCENTAGE`) and
    `compareValue`.
  - Node rules carry `evalMatchingCriteria.matchType`: `AVERAGE`, `ANY_NODE`, `PERCENTAGE_NODES` or
    `NUMBER_OF_NODES`, with `value`. Where this object sits inside the condition is **UNVERIFIED**; the
    fixtures put it on the condition.
  - Other fields: `evaluateToTrueOnNoData`, `triggerEnabled`/`minimumTriggers` (≤30).
- **Baselines:** the daily trend (last 30 days) is the default. A weekly trend uses the same hour and weekday
  over 90 days, and a monthly trend also exists. Baselines can be rolling or a fixed range
  ([Dynamic Baselines](https://help.splunk.com/en/appdynamics-saas/application-performance-monitoring/25.8.0/business-transactions/monitor-the-business-transaction-performance/dynamic-baselines)).
  So **most AppD baseline rules are seasonal (daily) by default**. Weekly baselines are seasonal too, and
  only "no trend" baselines are plain adaptive. The trend can't be read from the rule itself: resolve
  `baselineName` against the baseline list in the UI (**UNVERIFIED**: no documented baseline-list API found).
  The default when unresolved is daily → seasonal.
- **Schedules** ([Schedule API 26.9](https://help.splunk.com/en/appdynamics-on-premises/extend-appdynamics/26.9.0/extend-splunk-appdynamics/splunk-appdynamics-apis/alert-and-respond-api/schedule-api)):
  `/controller/alerting/rest/v1/applications/{id}/schedules` returns `name`, `timezone` and
  `scheduleConfiguration.scheduleFrequency`. Values: `DAILY`, `WEEKLY` (with `days`), `MONTHLY_SPECIFIC_DATE`,
  `MONTHLY_SPECIFIC_DAY` (`day` plus `occurrence`), `ONE_TIME`, and `CUSTOM` (`startCron`/`endCron`). Times
  are `HH:mm`. A schedule is the window **in which the rule evaluates**.
- **AppD default rule names** like "Business Transaction response time is much higher than normal" are
  practitioner knowledge, **UNVERIFIED** in current docs. The decision engine therefore keys on rule
  *shape* (baseline plus load guard), not on names.

### 1.3 Dynatrace Davis anomaly detectors

`builtin:davis.anomaly-detectors` uses `analyzer.name` with `analyzer.input` key/value strings. Source:
Dynatrace-published reference
[dynatrace-for-ai `dt-alerting/references/anomaly-detectors.md`](https://github.com/Dynatrace/dynatrace-for-ai/blob/main/skills/dt-alerting/references/anomaly-detectors.md).
This is a Dynatrace GitHub org, not docs.dynatrace.com, so treat it as high-but-not-official confidence.

| Analyzer `name` | Model-specific inputs | Shared inputs |
|---|---|---|
| `dt.statistics.ui.anomaly_detection.StaticThresholdAnomalyDetectionAnalyzer` | `threshold` | `query` (or `query.expression`), `alertCondition` (`ABOVE`/`BELOW`), `alertOnMissingData`, `violatingSamples`, `slidingWindow`, `dealertingSamples` |
| `dt.statistics.ui.anomaly_detection.AutoAdaptiveAnomalyDetectionAnalyzer` | `numberOfSignalFluctuations` | same; `query.filterSegments[0].id` optional |
| `dt.statistics.ui.anomaly_detection.SeasonalBaselineAnomalyDetectionAnalyzer` | `tolerance` (reference says default 4) | same |

- The official docs
  ([auto-adaptive thresholds](https://docs.dynatrace.com/docs/shortlink/anomaly-detection-adaptive-threshold))
  describe the adaptive model: the baseline is the p99 of the last 7 days, recalculated daily. Signal
  fluctuation is the IQR (p25–p75). The threshold is baseline + n × fluctuation. The sliding window is up to
  60 min, with a default of 3 of 5.
  - **Conflict:** the dynatrace-for-ai reference says "`1` = LOW, higher = more sensitive" for
    `numberOfSignalFluctuations`. The official formula says a higher n puts the threshold further out, which
    makes it **less** sensitive. Follow the official docs and confirm on a tenant.
- **`alertCondition: OUTSIDE`** for the adaptive and seasonal analyzers is **UNVERIFIED**; the reference
  lists only ABOVE/BELOW. Until confirmed, `WITHIN_BASELINE`/`NOT_WITHIN_BASELINE` emits two detectors
  (ABOVE + BELOW).
- **`event.type` values:** `AVAILABILITY_EVENT`, `ERROR_EVENT`, `PERFORMANCE_EVENT`,
  `RESOURCE_CONTENTION_EVENT`, `CUSTOM_ALERT`, `CUSTOM_INFO` (same reference). Recommendation: latency →
  `PERFORMANCE_EVENT`, errors → `ERROR_EVENT`, host/JVM → `RESOURCE_CONTENTION_EVENT`, warning severity →
  `CUSTOM_ALERT` (the current convention).
- **Built-in detection.** Davis automatically covers services (response-time degradation, failure-rate
  increase, load changes), hosts (CPU, memory, disk saturation) and databases (same reference, and the
  [anomaly detection overview](https://docs.dynatrace.com/docs/platform/davis-ai/anomaly-detection)).
  Whether load-drop detection is on by default is **UNVERIFIED**. Built-in JVM "high GC activity" detection
  is also **UNVERIFIED**.

### 1.4 Grail metrics (service, host, runtime)

- **Service:** `dt.service.request.count`, `dt.service.request.failure_count`,
  `dt.service.request.response_time`, `dt.service.database.query.count`. Dimensions include `endpoint.name`,
  `failed`, `http.response.status_code`, `dt.entity.service`/`dt.smartscape.service`, `db.system` and
  `db.namespace`. **Key requests are replaced by `endpoint.name` in Grail.** `builtin:service.dbChildCallTime`
  and non-DB child calls are **not supported** in Grail and must come from spans
  ([service metric migration](https://docs.dynatrace.com/docs/observe-and-explore/metrics/service-metric-migration)).
  `response_time` in microseconds is consistent with prior art and existing code but **UNVERIFIED** on a docs
  page in this pass.
- **Runtime:**
  - GC: `dt.runtime.jvm.gc.total_collection_time` (from `builtin:tech.jvm.memory.gc.collectionTime`),
    `dt.runtime.jvm.gc.collection_time` (from the pool variant) and `dt.runtime.jvm.gc.suspension_time`.
  - CLR: `dt.runtime.clr.gc.collection_count`, `dt.runtime.clr.memory.consumption` (by `generation`) and
    `dt.runtime.clr.threadpool.threads`
    ([runtime metric migration](https://docs.dynatrace.com/docs/observe-and-explore/metrics/runtime-metric-migration)).
  - Memory and threads: `dt.runtime.jvm.memory.{free,max,total}`, `memory_pool.{used,committed,max}`,
    `threads.count` and `dt.runtime.clr.gc.time_percentage`
    ([built-in metrics on Grail](https://docs.dynatrace.com/docs/shortlink/built-in-metrics-on-grail)).
  - **There is no heap-used-% metric**, so derive it as `(total − free) / max`.
- Units for runtime and host network/disk metrics are not stated in the docs pages read. They're marked
  **UNVERIFIED** in the CSV.

### 1.5 Prior art: `JD-DT94/migration-assistant`

- **Repo facts** (GitHub API, read 2026-11-02): personal account, 0 stars, 0 forks. Created 2026-07-23, last
  push 2026-09-28, Python. Its description is about Elastic/Kibana, but there is a real `src/e2d/appd/`
  package: `health_rules.py`, `metrics.py`, `dashboards.py`, `policies.py`, `schedules.py`, `inventory.py`,
  `catalogue.py`, `sequencing.py`, `request_attributes.py` and `instrumentation.py`.
- **Licence:** the custom "Non-Commercial License" (`LICENSE`) permits viewing, studying and internal
  non-commercial use. Commercial use, consulting deliverables, redistribution and derivatives need written
  consent. **Do not copy code.** Re-implement from this design.
- **Worth learning (ideas, not code):**
  1. Treat units explicitly as a scale factor per mapping, with one conversion function as the only path.
  2. Refuse to guess: an unknown leaf returns a reason, not a lookalike. A list of "known unmapped" leaves
     produces useful guidance (error %, slow calls, stall count, %Idle inversion).
  3. Classify each rule as `covered-by-davis`, `converted` or `manual`, and report that split as the
     headline number.
  4. ALL with more than one condition is not split, because that would create AND→OR noise.
  5. Diagnostic actions (diagnostic session, thread dump, snapshot) are reported as "nothing to rebuild".
  6. Dashboards parse defensively by walking the widget subtree for `metricPath`-like keys, and degrade to a
     placeholder tile.
  7. Inventory sizes OneAgent rollout by **host**, not by AppD node.
- **Where it falls short, and where we go further:**
  - It applies no entity scope. A note asks a human to add filters.
  - Every baseline rule becomes "covered", with no adaptive/seasonal emission. That's wrong for baselines on
    custom or JVM metrics that Davis doesn't watch.
  - It emits no combined-condition DQL.
  - It sets no `evalMatchingCriteria` split.
  - It generates maintenance windows from schedules, which broadens suppression to every alert on the
    entity. I recommend against that (§5.3).
  - Its comparator table uses enum names (`GREATER_THAN`, …) that are not the API's
    `GREATER_THAN_SPECIFIC_VALUE`. That suggests it wasn't tested against real exports (my inference).

### 1.6 Dynatrace public offerings for AppD migration

- [AppDynamics alternative page](https://www.dynatrace.com/platform/comparison/appdynamics-alternative/):
  a call to action plus a whitepaper link. No tool or service is named.
- [Whitepaper "Top reasons customers switch from AppDynamics"](https://cdn.dm.dynatrace.com/assets/documents/whitepapers/bae19472-wp-switch-from-appd.pdf):
  it says Dynatrace ONE services help customers "migrate from legacy monitoring tools", and that the
  services team instruments and onboards "applications, services, and hosts at scale". There is no mention of
  a converter.
- The [ACE/professional services catalogue](https://www.dynatrace.com/services-support/ace-services/) lists a
  Value Accelerator, Quick Start and a Logs Migration Service. **None is AppD-specific.**
- Community answers: "no direct conversion one-to-one for Business Transaction"; request naming is the
  closest equivalent
  ([community](https://community.dynatrace.com/questions/204930/how-to-create-business-transactions-and-reporting.html)).
- **Conclusion:** there's no public AppD→DT accelerator. An internal services tool is still possible and
  **UNVERIFIED**, so ask the account team before scaling the build. The independent
  `sonibh2686/appdynamics-migration-assessment` does assessment only.

## 2. Target architecture (AppD path)

```
inventory (apps/tiers/nodes/BTs/backends) ─┐
DT entities (DQL export or API) ───────────┼─► entity matcher ─► appd_entity_map.csv (human-approved)
health rules + schedules ──► normalise ──► decision engine (§3) ──► detectors (static/adaptive/seasonal)
                                              │                      + scope from entity map
                                              └─► covered_by_builtin / manual  ──► report
dashboards ──► normalise (grid/absolute, entity criteria) ──► Gen3 tiles (DQL from appd-metric-map)
policies + actions ──► routing plan (report) + optional disabled Workflow skeletons
```

## 3. Decision table: health rule → Dynatrace

Evaluate per criteria (critical/warning). In order: (1) the affects type picks the entity level and the
built-in candidate, (2) the condition shape picks the analyzer, (3) the metric-map row gives the DQL.

### 3.1 Condition shape → analyzer

| Shape | Analyzer | Inputs |
|---|---|---|
| `SPECIFIC_TYPE` GREATER/LESS | StaticThreshold | `threshold` = convert(compareValue); `alertCondition` ABOVE/BELOW |
| `BASELINE_TYPE` GREATER/LESS, baseline trend daily/weekly/monthly (default daily) | SeasonalBaseline | `tolerance` from §3.3; `alertCondition` ABOVE/BELOW |
| `BASELINE_TYPE`, baseline trend none | AutoAdaptive | `numberOfSignalFluctuations` from §3.3 |
| `BASELINE_TYPE` WITHIN / NOT_WITHIN | as above | two detectors ABOVE + BELOW (or `OUTSIDE` if verified); WITHIN_BASELINE (alert when *normal*) → manual |
| `METRIC_EXPRESSION` (arithmetic over ≤ 4 paths, + − * /) | StaticThreshold on a computed series | DQL `timeseries {a=…, b=…} \| fieldsAdd value = <expr with a[] b[]>` (whether detectors accept a fieldsAdd'ed series: **UNVERIFIED**, test on a tenant) |
| `METRIC_EXPRESSION` with baseline | manual (phase 1) | |
| ANY, n conditions | one detector per condition, same severity | |
| ALL/CUSTOM, all static | **one** detector: `fieldsAdd value = if(a[] > X and b[] > Y, 1, else: 0)`, threshold 0.5 ABOVE (**UNVERIFIED**: needs a tenant test; fallback is manual) | |
| ALL with baseline + static "load guard" (`Calls per Minute >`) | drop the guard, keep the baseline condition, note it | |
| `evaluateToTrueOnNoData` | `alertOnMissingData=true` | |
| `metricAggregateFunction` VALUE/CURRENT → avg; SUM → sum; MIN/MAX → min/max; COUNT/GROUP_COUNT → manual | DQL aggregation | |
| `useDataFromLastNMinutes` N | `slidingWindow=min(N,60)`, `violatingSamples=ceil(0.6*window)` (closer to "average violates" than all-of-N; documented approximation), `dealertingSamples=window` | |
| `waitTimeAfterViolation` | no equivalent; note | |

### 3.2 Affects type × condition → disposition (decision IDs are used in fixture `_expected`)

| ID | Affects | Condition | Disposition | DQL scope / split |
|---|---|---|---|---|
| D-BT-BASELINE-DEFAULT | BUSINESS_TRANSACTION_PERFORMANCE, ALL BTs (or all in tiers) | baseline on ART / Errors per Minute / CPM (± load guard) | **covered_by_builtin, do NOT migrate.** Davis service response-time / failure-rate / load anomaly detection; tune sensitivity per service instead | n/a |
| D-BT-BASELINE-SPECIFIC | BT, SPECIFIC/PATTERN | baseline | Seasonal (daily/weekly) or AutoAdaptive | `endpoint.name` filter; split `by:{dt.entity.service, endpoint.name}` |
| D-BT-STATIC | BT, any scope | static | StaticThreshold | SPECIFIC → `in(endpoint.name, array(...))` from the entity map; PATTERN → `startsWith/endsWith/contains/matchesPhrase`; ALL → split by endpoint |
| D-TIER-BASELINE-TREND | TIER_NODE_TRANSACTION_PERFORMANCE | baseline | Seasonal/AutoAdaptive. Covered_by_builtin if the metric is ART/errors on all tiers | `dt.entity.service` of the tier |
| D-TIER-STATIC | TIER_NODE_TRANSACTION_PERFORMANCE | static | StaticThreshold | tier → services |
| D-NODE-HW-STATIC | TIER_NODE_HARDWARE: JVM/CLR paths | static | StaticThreshold | `dt.entity.process_group_instance` (node → PGI). `ANY_NODE` → split by PGI; `AVERAGE` → avg by `dt.entity.process_group`; `PERCENTAGE_/NUMBER_OF_NODES` → static_review (detector per PGI, note the semantics change) |
| D-NODE-HW-BUILTIN | TIER_NODE_HARDWARE / SERVERS*: Hardware CPU %Busy, Memory Used %, Volumes Used %, availability | static ≥ built-in default | **covered_by_builtin** (host saturation / low disk / host and process availability). Emit only if the threshold is materially stricter: CPU < 85, mem < 85, disk used < 80 (my thresholds, tunable) | `dt.entity.host` |
| D-NODE-HW-BASELINE | TIER_NODE_HARDWARE | baseline | AutoAdaptive (resource metrics are rarely seasonal) | PGI/host |
| D-SERVER-BUILTIN | SERVERS_IN_APPLICATION, SERVERS | static/baseline on Hardware Resources | as D-NODE-HW-BUILTIN | host via machineName |
| D-EXPR-RATIO | OVERALL_APPLICATION_PERFORMANCE / BT / tier, METRIC_EXPRESSION | static | StaticThreshold on the computed series | app → services tagged `appd.application:<app>` |
| D-OAP-STATIC | OVERALL_APPLICATION_PERFORMANCE | static | StaticThreshold | `in(dt.entity.service, array({app_services}))`, no split (or split by service with a review note) |
| D-OAP-BASELINE | OVERALL_APPLICATION_PERFORMANCE | baseline | covered_by_builtin (per-service Davis) | |
| D-SE | SERVICE_ENDPOINTS | static / baseline | as D-BT-* (endpoint = endpoint.name) | |
| D-SE-BASELINE-CUSTOM | SERVICE_ENDPOINTS + CUSTOM aggregation | mixed | AutoAdaptive/Seasonal **adaptive_review**: a mixed baseline + static CUSTOM expression can't be one analyzer, so emit the baseline condition and note the guard | |
| D-BACKEND-STATIC | BACKENDS | static | StaticThreshold, **static_review** | DB backend → database service (`dt.entity.service` of type DATABASE_SERVICE); HTTP backend → callee service if monitored, else opaque service; ART for DB from spans (low) |
| D-ERRORS-SPECIFIC | ERRORS, SPECIFIC/PATTERN | any | **manual**: DT failure detection ≠ AppD error definitions; rebuild from span exception events or a log query | |
| D-ERRORS-ALL | ERRORS, ALL_ERRORS | static | StaticThreshold on `failure_count` per service, static_review | |
| D-JMX | JMX | any | **manual** unless the metric-map override exists (JMX extension metric) → then StaticThreshold per PGI | |
| D-CUSTOM-METRIC | CUSTOM, or any `Custom Metrics\|` path | any | **manual** until the metric is re-ingested and an override row is added; then StaticThreshold | |
| D-DB | DATABASES (DB visibility) | any | manual (DT DB extensions or database services) | |
| D-EUM | EUM_BROWSER_APPS / EUM_MOBILE_APPS / EUM_API_MON | any | manual: RUM/synthetic is a separate onboarding; built-in RUM anomaly detection covers baselines | |
| D-IP | INFORMATION_POINTS | any | manual → request attribute / business event | |
| D-OTHER | ADVANCED_NETWORK, OVERAGE_EVENT_TYPE | any | drop with note | |
| D-DISABLED | `enabled:false` | any | generate per the table but `skip:true` | |

### 3.3 Sensitivity mapping (approximate, documented in each detector description)

AppD's "n standard deviations" and DT's "n × IQR above p99" are different statistics. Start from these
defaults and expect to tune:

- `STANDARD_DEVIATIONS` n → `numberOfSignalFluctuations = max(1, round(n − 1))`. So 3 SD → 2, and 2 SD → 1.
  This is my calibration and **UNVERIFIED**. Rationale: p99 already sits about 2.3 SD above the mean for
  normal data.
- `STANDARD_DEVIATIONS` n → `tolerance = clamp(round(n + 1), 1, 6)` for seasonal (3 SD → 4, the reported
  default). **UNVERIFIED**.
- `PERCENTAGE` p → seasonal `tolerance = 4` if p ≥ 50, else 3, with confidence `low`. There's no
  percentage-band analyzer.

### 3.4 Schedules

Detectors have no schedule. Do **not** turn schedules into maintenance windows automatically: a window
suppresses *all* problems on those entities, inverts the window, and has timezone pitfalls. Phase 1:

1. `Always` or missing → nothing.
2. Otherwise add the schedule text to `event.description` and the report.
3. When a Workflow skeleton is generated (§5), add a trigger custom filter noting the window. Expressing
   time-of-day in a problem trigger filter is **UNVERIFIED**, so default to a Workflow JS/condition task.

## 4. Entity mapping

### 4.1 Concept mapping

| AppD | Dynatrace | Notes |
|---|---|---|
| Application | **No entity.** Use a tag/primary tag `appd.application:<name>` on hosts/PGs (host group, `DT_TAGS`, auto-tag rule) plus a **segment** per app | Not a Classic "application", which means RUM web app in DT, and not a management zone (MZs are being de-emphasised; the upgrade guide recommends tags) |
| Tier | **Service(s)**, and the **process group** hosting them | Many-to-many. A JVM tier usually equals one PG with 1..n services (web request + web service + method services). Prefer the entry service (WEB_REQUEST/WEB_SERVICE) for transaction metrics, and the PG for JVM metrics |
| Node | **Process group instance** on a **host** | node.machineName/IP → host; host + tier's PG → PGI |
| Machine (server visibility) | Host | |
| Business transaction | **Endpoint** (`endpoint.name` on the entry service); Classic: key request | BT `tierName` = entry tier. BT metrics are measured at the entry point, which matches endpoint metrics on the entry service. Custom BT detection (POJO, header, payload split) has no automatic equivalent: it needs DT request naming (SDv1) or endpoint rules (SDv2) first |
| BT group | list of endpoints | expand via entity map |
| Service endpoint | endpoint on the tier's service | |
| Backend (DB) | database service (`DATABASE_SERVICE`) | match on DB name + host |
| Backend (HTTP/other) | callee service, or opaque/external service | |
| Error | failure detection / exception span events | not 1:1 |
| Information point | request attribute / business event | ([community](https://community.dynatrace.com/t5/Open-Q-A/What-is-the-equivalent-of-Information-points-of-AppDynamics/m-p/268790)) |

**Key requests vs BTs.** A Classic key request is a request flagged for long-term per-request metrics
(`builtin:service.keyRequest.*`). Key request detection is name-based, so a request naming rule that renames
it breaks the flag. In Grail, all endpoints get `dt.service.request.*` with `endpoint.name`, and "endpoints
replace key requests"
([service metric migration](https://docs.dynatrace.com/docs/observe-and-explore/metrics/service-metric-migration)).
SDv1/SDv2 monitor all endpoints automatically, while key requests are manual
([services concepts](https://docs.dynatrace.com/docs/observe/application-observability/services-classic/services-concepts-classic)).
**Recommendation:** don't create key requests for Gen3 output. Only `--alert-format legacy` needs them; in
that case emit a checklist (the key request settings schema ID is **UNVERIFIED**). SDv1 tenants may need
"Enhanced endpoints" enabled to get an `endpoint.name` per request (community guide, **UNVERIFIED**).

**DQL scoping.** Use the entity **ID** in a `filter:` parameter, as in the CSV templates. That is stable and
cheaper than the `entityName()` lookup the current builder uses. Name-based filters stay as a fallback for
Gen3 variables.

### 4.2 Entity map file: `rosetta/appd_entity_map.csv`

Example: `fixtures/appd-extended/appd_entity_map.example.csv`. Columns:

| Column | Meaning |
|---|---|
| `appd_application` | AppD app name |
| `appd_kind` | `application`, `tier`, `node`, `bt`, `bt_group`, `service_endpoint`, `backend` |
| `appd_tier` | owning tier (blank for app/backend) |
| `appd_name` | entity name as it appears in AppD (BT name, node name, backend name) |
| `dt_entity_type` | `dt.entity.service`, `dt.entity.process_group`, `dt.entity.process_group_instance`, `dt.entity.host`, `endpoint`, `tag` |
| `dt_entity_id` | DT ID (for `endpoint`: the service ID) |
| `dt_entity_name` | display name (for humans and Gen3 variables) |
| `dt_endpoint` | `endpoint.name` when kind = bt/service_endpoint |
| `dql_filter` | optional explicit DQL predicate; overrides the generated one |
| `confidence` | `high`, `medium`, `low`, `none`, `skip`, `manual` |
| `score` | 0–1 from the matcher |
| `method` | which signals matched |
| `status` | `approved`, `suggested`, `unmapped`, `skip`. **Only `approved` rows scope deployable detectors**; `suggested` rows scope `skip:true` detectors |
| `owner` | team (feeds `dt.owner`) |
| `notes` | free text |

Multiple rows per AppD entity are allowed: a tier maps to a service *and* a PG. The resolver picks the row by
`dt_entity_type` according to the metric-map `entity_level`.

### 4.3 Automatic matcher (heuristic and score)

The input is the AppD inventory (`/controller/rest/applications/{app}/tiers|nodes|business-transactions|backends`;
fields per the
[Application Model API](https://help-preview.splunk.com/en/appdynamics-saas/extend-splunk-appdynamics/25.7.0/extend-splunk-appdynamics/splunk-appdynamics-apis/application-model-api))
plus a DT entity export. The export is the DQL `fetch dt.entity.host|process_group|process_group_instance|service`
with relationships, and endpoints from
`timeseries sum(dt.service.request.count), by:{dt.entity.service, endpoint.name}, from:-7d`. Fixture:
`fixtures/appd-extended/inventory/dynatrace-entities.json`, which also contains `_expected_matches`.

**Normalise a name:** lowercase, then split camelCase/`-_./ :` into tokens. Drop the stopwords `service`,
`svc`, `app`, `api`, `prod`, `prd`, `uat`, `tier`, `node`, `server`, technology words (`tomcat`, `jboss`,
`iis`, `apache`, `app pool`) and trailing digits for tiers. For hosts, take the short name before the first
`.`.

1. **Node → host** (do this first; it's the strongest signal):
   - short(machineName) == short(host.name) → 0.6.
   - Any AppD IP is in host.ipAddress → +0.35.
   - OS type agrees → +0.05.
2. **Node → PGI:** among PGIs on the matched host, choose the one whose PG matches the tier (step 3). If the
   host has exactly one PGI of the node's technology (AppD agentType APP_AGENT→JAVA, DOT_NET_APP_AGENT→DOTNET),
   score = host score.
3. **Tier → PG:** `0.5·hostVote + 0.3·nameSim + 0.2·techMatch`. `hostVote` is the share of the tier's nodes
   whose host carries this PG. `nameSim` is the max of the token Jaccard and a normalised
   Levenshtein/`difflib.SequenceMatcher` ratio.
4. **Tier → service:** among services that run on the chosen PG, use `0.4·pgScore + 0.4·nameSim +
   0.2·typePref`. `typePref` is 1 for WEB_REQUEST/WEB_SERVICE, 0.5 for others and 0 for JAVA_METHOD/internal.
5. **BT → endpoint** (only on services of the BT's tier):
   - Strip the HTTP method from the endpoint.
   - Exact path equality with BT `name` or `internalName` → 0.95.
   - Last segment of `internalName` (method name) equals the endpoint → 0.8.
   - Otherwise token Jaccard × 0.7.
   - Never map `_APPDYNAMICS_DEFAULT_TX_` (status `skip`). Background (`background:true`) and POJO BTs drop
     to max 0.5.
6. **Backend → DB service:** the DATABASE property equals the service name → 0.6, and the HOST property is in
   databaseHostNames → +0.35. HTTP: `host:port` equals the opaque service name → 0.9.
7. **Ambiguity penalty:** if the second-best score is within 0.05 of the best, subtract 0.15 and list both in
   `notes`.
8. **Bands:** ≥ 0.85 → `high`, status `approved` only if `--auto-approve-high`, otherwise `suggested`.
   0.6–0.85 → `medium`/`suggested`. 0.4–0.6 → `low`/`suggested`. Below 0.4 → `unmapped`.
9. **Idempotent merge:** never overwrite rows with `status=approved` or `method=manual`.

## 5. Policies and actions → Dynatrace

### 5.1 Source model

- **Policy API** ([Policy API 25.10](https://help.splunk.com/en/appdynamics-on-premises/extend-appdynamics/25.10.0/extend-splunk-appdynamics/splunk-appdynamics-apis/alert-and-respond-api/policy-api)),
  `/controller/alerting/rest/v1/applications/{id}/policies`: `name`, `enabled`, `executeActionsInBatch`,
  `actions[]{actionName, actionType}`, `events.healthRuleEvents{healthRuleEventTypes[], healthRuleScope{healthRuleScopeType ALL_/SPECIFIC_HEALTH_RULES, healthRules[]}}`,
  `otherEvents[]`, `anomalyEvents[]`, `customEvents[]`,
  `selectedEntities{selectedEntityType ANY_ENTITY|SPECIFIC_ENTITIES, entities[]}`.
- **actionType:** `SMS`, `EMAIL`, `CUSTOM_EMAIL`, `THREAD_DUMP`, `HTTP_REQUEST`, `CUSTOM`,
  `RUN_SCRIPT_ON_NODES`, `DIAGNOSTIC_BUSINESS_TRANSACTIONS`, `CREATE_UPDATE_JIRA`.
- **Action details:** come from the export `GET /controller/actions/{app_id}` (`actionType` such as
  EmailAction/DiagnosticSessionAction, `toAddress`, …). HTTP templates come from
  `/controller/actiontemplate/httprequest`
  ([Config import/export](https://help.splunk.com/en/appdynamics-on-premises/extend-appdynamics/26.9.0/extend-splunk-appdynamics/splunk-appdynamics-apis/configuration-import-and-export-api)).

### 5.2 Target options

The [notification upgrade guide](https://docs.dynatrace.com/docs/platform/upgrade/keep-problems-and-alerting-working/upgrade-guide-alert-notification)
says:

- Classic alerting profiles (`builtin:alerting.profile`) and problem notifications
  (`builtin:problem.notifications`) still work but **won't get new capabilities**. Each notification has
  exactly one profile with one MZ.
- **Simple workflows** filter in a Problem trigger: event state active/closed, event category, a DQL custom
  filter, primary tags, and "wait for root cause".
- Limits:
  - the filter budget is 1,000 characters
  - 1,000 executions per hour per workflow
  - 10,000 workflows per environment (100 on trials)
- Deprecated: `entity_tags`, `labels.alerting_profile`, `root_cause_entity_id` (use
  `root_cause.smartscape_entity`) and `affected_entity_ids` (use `smartscape.affected_entities`).

### 5.3 Phase-1 recommendation

Generate a **routing plan in the report**, plus **disabled (`skip: true`) Workflow skeletons**, one per
(destination × team). Don't make one per AppD policy, and don't generate alerting profiles at all.

| AppD | Phase 1 |
|---|---|
| policy → health rule list | Every detector generated from those rules gets `event.properties`: `migration.policy=<policy>`, `dt.owner`, `appd.application` |
| `HEALTH_RULE_OPEN_*`/`UPGRADED` | trigger state `active` |
| `*_CLOSE_*` present | `active or closed` |
| `CONTINUES_*`, `DOWNGRADED`, `CANCELED_*` | note (no equivalent) |
| `selectedEntities` tier/BT | trigger filter on primary tag (e.g. `appd.tier`). Whether custom event properties from the detector are filterable in the problem trigger is **UNVERIFIED**; verify on a tenant first |
| `EMAIL`/`CUSTOM_EMAIL` | Workflow email task; recipients are a parameter placeholder (not written into the repo) |
| `HTTP_REQUEST` | Workflow HTTP task; URL/auth → DT credential vault reference, never inline |
| `SMS` | via existing integration (PagerDuty etc.), manual |
| `CREATE_UPDATE_JIRA` | Jira connector task, manual |
| `CUSTOM`/`RUN_SCRIPT_ON_NODES` | manual review (runs on the Controller/nodes) |
| `THREAD_DUMP`, `DIAGNOSTIC_BUSINESS_TRANSACTIONS` | **drop**: DT captures traces continuously |
| `otherEvents` (APP_SERVER_RESTART, DEADLOCK, crash) | built-in DT events; route by event category |
| `SLOW`/`VERY_SLOW`/`STALL`/`ERROR` | drop (per-request events; Davis problems instead) |
| `anomalyEvents` | built-in Davis problems; route by category |
| `enabled:false` | skip |

Rationale: a wrong notification route causes an operational incident, so phase 1 should be human-applied.
Monaco can deploy workflows (`automation` config type). The skeletons make phase 2 a flip of `skip`.

## 6. Custom dashboards

### 6.1 Export format

`GET /controller/CustomDashboardImportExportServlet?dashboardId=<id>` returns JSON. Top-level keys, from the
[Config import/export](https://help.splunk.com/en/appdynamics-on-premises/extend-appdynamics/26.9.0/extend-splunk-appdynamics/splunk-appdynamics-apis/configuration-import-and-export-api)
docs: `schemaVersion`, `dashboardFormatVersion`, `name`, `description`, `properties`, `templateEntityType`,
`associatedEntityTemplates`, `minutesBeforeAnchorTime`, `startDate`, `endDate`, `refreshInterval`,
`backgroundColor`, `color`, `height`, `width`, `canvasType` (`CANVAS_TYPE_GRID` in the sample, or
`CANVAS_TYPE_ABSOLUTE`), `layoutType`, `widgetTemplates[]`, `warRoom`, `template`.

Widgets have about 50 keys, including `widgetType`, `title`, `x`, `y`, `width`, `height`,
`dataSeriesTemplates`, `adqlQueries`, `analyticsWidgetType` and `unit`. The series subtree is
**UNVERIFIED** in official docs; it's taken from practitioner exports:
`dataSeriesTemplates[].metricMatchCriteriaTemplate{entityMatchCriteria{matchCriteriaType AllEntities|SpecificEntities, entityType, entityNames[{applicationName, entityType, entityName, scopingEntityType, scopingEntityName}]}, metricExpressionTemplate{metricExpressionType Absolute|Logical|Boolean, functionType, metricPath | relativeMetricPath, expression1/expression2/operator}, applicationName, rollupMetricData, maxResults}`.

Fixtures: `dashboard-checkout-bt-absolute.json` and `dashboard-jvm-tier-grid.json`.

### 6.2 Widget → Gen3 tile

Match tolerantly: lowercase and strip a `widget` suffix (`Gauge` == `GaugeWidget`).

| AppD widgetType | Gen3 tile | Notes |
|---|---|---|
| TimeSeriesGraph / GraphWidget | `data` + `lineChart` (`areaChart` if stacked) | AppD baseline overlay not reproduced |
| MetricLabel / MetricValue | `singleValue` | |
| GaugeWidget | `gauge` (or `meterBar`, **UNVERIFIED** name) | |
| PieWidget | `pieChart`/`donutChart` (**UNVERIFIED** names) | needs a categorical query: `timeseries … by:{dt.entity.service} \| fieldsAdd v = arrayAvg(x)` then `fields` |
| ListWidget / TableWidget | `table` | |
| HealthListWidget | `table` over `fetch dt.davis.problems \| filter event.status == "ACTIVE"` (field names **UNVERIFIED**) | |
| EventListWidget | `table` over `fetch events` | |
| TextWidget | `markdown` (text) | |
| IFrameWidget / ImageWidget | `markdown` with a link/image | |
| AnalyticsWidget (ADQL) | `markdown` + Requires_Manual_Review (rewrite as DQL over bizevents/logs) | |
| FlowMapWidget | `markdown` link to Smartscape/service flow | |
| anything else | `markdown` placeholder naming type + metric paths | |

Series handling:

- `metricPath` (Absolute): match against `docs/appd-metric-map.csv`, extract `{tier}/{bt}/{node}/…` from the
  path, then resolve the placeholders through the entity map.
- `relativeMetricPath` + `entityMatchCriteria`: SpecificEntities → `in(...)` filter over the mapped IDs;
  AllEntities → `by:` split at the entity level.
- `Boolean` expression → arithmetic DQL (same builder as METRIC_EXPRESSION).
- `templateEntityType` `APPLICATION_COMPONENT_NODE`/`APPLICATION_COMPONENT` (template dashboards) → a Gen3
  variable (`fetch dt.entity.process_group_instance` / `dt.entity.service`) that replaces the concrete
  node/tier in every query.
- Response-time tiles: AppD shows ms and Grail returns µs. Divide in DQL (`fieldsAdd value = value[] / 1000`)
  or set a tile unit.

### 6.3 Grid mapping

- **`CANVAS_TYPE_ABSOLUTE`:** pixels on `width` (e.g. 1440).
  - `x = round(px_x / width · 24)` and `w = max(1, round(px_w / width · 24))`, clamped so x + w ≤ 24.
  - Rows keep the aspect ratio: `row_px = width / 24 · ROW_ASPECT`, then `y = round(px_y / row_px)` and
    `h = max(2, round(px_h / row_px))`. Use `ROW_ASPECT` = 1.0 as a config default until a `monaco download`
    of a UI-built Gen3 dashboard calibrates it. **UNVERIFIED**: the Gen3 row-height-to-column-width ratio is
    undocumented.
  - The current `y/38` assumes the classic grid. Replace it.
- **`CANVAS_TYPE_GRID`:** x/y/width/height are grid cells. My assumption is a 12-column grid
  (**UNVERIFIED**). Detect it: if max(x + width) ≤ 12, treat as 12 columns; otherwise use
  max(x + width) as the column count. Then `x·24/cols`, `w·24/cols`, and `y`/`h` × (24/cols) × 0.5 to keep
  cells about square (calibrate).
- **After rounding:** resolve overlaps with a top-down gravity pass. Sort by (y, x); if a tile overlaps an
  earlier one, push it down. Then add the existing 2-row ownership header offset. `validate.py` already checks
  overlap and the 24-column bound.

## 7. Metric map

`docs/appd-metric-map.csv`: 57 rows. Confidence counts: 1 exact, 3 high, 24 approximate, 13 low, 16 none
(none = documented "do not migrate" or manual guidance).

**Pattern grammar:** `|`-separated segments. `{name}` = exactly one segment (`[^|]+`), captured as a
placeholder. A leading `*|` = any prefix *or none*. Hardware/JVM metrics appear as full paths in dashboards
and as relative paths in health rules. For BT/tier/service-endpoint health rules, the engine **prepends the
scope root** before matching: a relative `Average Response Time (ms)` on a BT rule becomes
`Business Transaction Performance|Business Transactions|{tier}|{bt}|Average Response Time (ms)`, with
`{tier}`/`{bt}` bound from `affects`. That's the fix for G1.

**DQL placeholders:** `{service}`, `{endpoint}`, `{host}`, `{pgi}`, `{db_service}`, `{db_namespace}`,
`{app_services}` (array literal of IDs), `{endpoints}`, `{volume}`. Each is resolved from the entity map; an
unresolved placeholder ⇒ `skip:true` + review. `conversion` uses the existing rosetta grammar (`x*1000`,
`x*1048576`, `x*1024`). Rates use `rate:1m` (**UNVERIFIED** for these metrics; the fallback is
`interval:1m` + sum).

## 8. Implementation plan (ordered; each task ships with tests)

Constraint: change only the files named. Run `pytest -q` and `python -m dtmigrate validate` after each task.

1. **Metric map loader.** Copy `docs/appd-metric-map.csv` to `rosetta/appd_metric_map.csv`. New
   `dtmigrate/appd/paths.py`:
   - `compile_pattern(p) -> (regex, placeholder_names)`
   - `match(path) -> (row, bindings)`, most specific first (fewest wildcards, longest literal prefix)
   - `scope_root(affects, relative_path) -> absolute_path`

   Tests (`tests/test_appd_paths.py`): all 57 rows compile; a full BT path binds tier/bt; a relative
   `Hardware Resources|CPU|%Busy` matches `*|…`; a relative `Average Response Time (ms)` on a BT rule
   resolves via scope_root; an unknown path → None.
2. **Model.** `dtmigrate/model.py`: add `AppdScope` (`entity_type`, `level`, `tiers`, `nodes`, `bts`,
   `pattern`, `backends`, `errors`, `match_type`, `match_value`) and `Condition` (`short`, `kind`
   static/baseline/expression, `path`, `agg`, `op`, `value`, `baseline_name`, `baseline_unit`,
   `baseline_cond`, `vars`). Give `Alert` `scope`, `conditions`, `aggregation`
   (ALL/ANY/CUSTOM + expression), `schedule` and `disposition` fields, all defaulted so Grafana/Opsview are
   unaffected. Test: existing tests still pass.
3. **Extractor.** `dtmigrate/extract/appd.py`: rewrite `normalise_rule` to produce **one Alert per
   (rule, severity)** with all conditions, instead of one per metric. Parse every scope sub-object from §1.2.
   Add `load_inventory`, `load_schedules`, `load_policies` and `load_actions` for files (keys
   `schedules`/`policies`/`actions`, or a bare array in `inventory/*.json`) and for the API:
   - `/controller/rest/applications/{app}/tiers|nodes|business-transactions|backends?output=JSON`
   - `/controller/alerting/rest/v1/applications/{id}/schedules|policies`
   - `/controller/actions/{id}`

   Teach `load_files` to also read `appd-extended`-style folders (a `--appd-dir` flag, or glob `appd*/`).
   Tests (`tests/test_appd_extract.py`) over `fixtures/appd-extended/health-rules.json`: 15 rules → expected
   condition counts; rule 214 has aggregation CUSTOM `A AND (B OR C)`; rule 208 has 2 expression vars; rule
   204's pattern is STARTS_WITH `/api/cart`.
4. **Decision engine.** New `dtmigrate/transform/appd_rules.py`: `decide(alert, metric_map) -> Disposition`
   (decision ID, analyzer, inputs, split, review notes), implementing §3 as a data table, not if-chains. Add
   the built-in thresholds to `config/ownership.json`'s sibling `config/appd.json`. Tests: parametrise over
   every rule in the fixture and assert `_expected.rule`, `disposition` and `analyzer`.
5. **Analyzers.** `dtmigrate/transform/alerts.py`: add `ANALYZERS = {static, adaptive, seasonal}` and emit
   `numberOfSignalFluctuations`/`tolerance` from §3.3. Fix `samples()` for AppD only (ceil(0.6·window)). Take
   `event.type` from the disposition. `covered_by_builtin` emits **no object**, only a report item.
   `dtmigrate/validate.py`: accept the three analyzer names and require their model input. Tests: rule 205 →
   seasonal BELOW; rule 214 → adaptive with 2 objects or OUTSIDE behind a flag; validate rejects an adaptive
   detector without `numberOfSignalFluctuations`.
6. **DQL templates and units.** `dtmigrate/transform/queries.py`: `render_template(row, bindings,
   entity_map) -> (dql | None, missing)`. It handles multi-ID `in(...)` and the expression builder
   (`{a}/{b}*100` → `100 * a[] / b[]`; only `+ - * / ( )` and numbers allowed). Combined ALL conditions use
   the `if(...)` series. Tests: 2000 ms → 2000000; MB → bytes; rule 208 DQL text; rule 201 → covered (no DQL);
   unresolved `{service}` → skip with a review note.
7. **Entity map and matcher.** New `dtmigrate/appd/entities.py` (load/merge CSV, resolve by kind+level) and
   `dtmigrate/appd/match.py` (§4.3). New CLI subcommand `python -m dtmigrate appd-entities --inventory
   <dir> --dt-entities <json> --out rosetta/appd_entity_map.csv [--auto-approve-high]` in
   `dtmigrate/cli.py`. Tests (`tests/test_appd_entities.py`): every `_expected_matches` row in
   `dynatrace-entities.json` lands in the stated band and target; re-running preserves approved rows;
   `_APPDYNAMICS_DEFAULT_TX_` → skip.
8. **Scoping.** Wire the entity map into alerts and dashboards. Only `approved` rows make a detector
   deployable; `suggested` → `skip:true` + `[Requires_Manual_Review]`. Test: rule 203 with the example map
   yields `in(endpoint.name, …)` and remains skip because Checkout is `suggested`.
9. **Schedules and policies.** New `dtmigrate/transform/appd_routing.py`: schedule notes (§3.4), and a routing
   plan section in `dtmigrate/report.py`. Optional `--appd-workflows` emits disabled `automation/workflow`
   configs via `dtmigrate/load.py` (new config type). Tests: policy 33 → both actions in "dropped
   (diagnostic)"; policy 31 → 2 tasks, trigger includes closed; email addresses are not written into
   templates.
10. **Dashboards.** `extract/appd.py::normalise_dashboard` plus `transform/dashboards.py`: tolerant widget
    types, the §6.3 grid maths, `relativeMetricPath` + `entityMatchCriteria`, Boolean expressions, template
    variables, the HealthList DQL tile, and a µs→ms display. Tests over both new dashboards: layouts match
    `_expected.layout`, there are no overlaps (validate), and ADQL/FlowMap → markdown with review.
11. **Report.** `dtmigrate/report.py`: an AppD disposition table (covered / static / adaptive / seasonal /
    review / manual / dropped) with % of rules, which is the headline coverage metric. Test: the fixture
    totals match `_expected`.
12. **Tenant verification (before enabling anything):** with `monaco download`, confirm:
    - the Grail units for `response_time`, GC and network
    - the `percentile()` and `rate:` params
    - a detector over a `fieldsAdd` series and the `if()` combinator
    - `OUTSIDE`
    - the `numberOfSignalFluctuations` direction
    - the Gen3 row aspect and viz names
    - problem-trigger filtering on custom event properties

    Then update the UNVERIFIED cells in the CSV.

## 9. Coverage projection

Assumptions: I have no real estate to measure. This mix is my estimate for a typical enterprise AppD
application that kept AppD defaults and added some custom rules. Validate it with an inventory-only API run
on 2–3 real apps (task 3 makes that cheap).

| Health-rule class | Share (est.) | Outcome | Automated? |
|---|---|---|---|
| Default/baseline BT, OAP and host CPU/mem/disk rules | ~30% | covered_by_builtin (no object) | yes, no scope needed |
| JVM/CLR static (heap, GC, threads) | ~15% | static per PGI | yes, if node→PGI maps (host/IP match is reliable: ~85%) |
| Custom static on BT/tier/SE metrics | ~25% | static, endpoint/service scope | yes, if BT→endpoint maps (~50–60% without request-naming work) |
| Custom baseline rules | ~10% | seasonal/adaptive | yes, but sensitivity is approximate (review) |
| Expressions, JMX, custom metrics, EUM, info points, specific errors, %-of-nodes | ~20% | manual (expressions partly automatic in phase 2) | no |

- **Health rules.** About 80% receive an automatic disposition. Discounting for entity-map misses
  (~0.65 × 50%), about **55–65% end fully handled** (covered or deployable after light review). About 15–20%
  are generated but need scope or sensitivity edits, and about 20% are manual. Phase 2 (expressions,
  %-of-nodes, JMX extension rows) raises this to about 70%.
- **Dashboards.** About 55–65% of widgets become working DQL tiles: BT/tier/hardware/JVM series map, while
  HealthList/ADQL/FlowMap/EUM become markdown. Only about 20% of dashboards will need no edits at all, because
  one ADQL or flow-map widget forces review.
- **Policies/actions.** 0% auto-deployed in phase 1 by design. About 85% are captured in the routing plan,
  and diagnostic actions (often 20–30% of actions) are correctly dropped.
- **Blended phase-1 figure** across AppD config objects: about **55–60%**, against about 11% exact metric
  mapping today. The ceiling is set by how well AppD BT naming matches DT endpoint naming, not by the
  converter. Estates that rely on custom BT detection rules (POJO, header or payload splitting) will fall to
  about 40% until request-naming rules are built in Dynatrace.

## 10. Risks

| Risk | Impact | Mitigation |
|---|---|---|
| BT ≠ endpoint for custom-detected BTs | detectors scoped to nothing | the matcher's `unmapped` band; a prerequisite checklist for request naming/endpoint rules; report shows unmapped BTs |
| Grail units/params UNVERIFIED (µs, GC ms, `rate:`, `percentile`) | silent wrong thresholds | tenant verification (task 12) before `skip:false`; unit asserted in the validate step |
| Sensitivity mapping SD→IQR is heuristic | noise or missed alerts | `low` confidence on baseline conversions; parallel-run comparison |
| Combined-condition `if()` series not accepted by detectors | ALL rules regress to manual | tested on a tenant; fallback is manual |
| Duplicate alerting with built-in Davis | alert fatigue | `covered_by_builtin` rules; thresholds in `config/appd.json` |
| Schedules dropped | alerts fire outside the AppD window | report and description; no auto maintenance windows (avoids over-suppression) |
| OneAgent not on every AppD host (e.g. Legacy-Batch) | unmapped entities | inventory report lists hosts lacking OneAgent; onboarding by host |
| Prior-art licence | legal exposure if code is copied | clean-room implementation from this doc only |
| AppD export schema drift (dashboard keys UNVERIFIED) | parse failures | tolerant lookups and subtree walk; fixtures per controller version |
| Routing errors | missed pages | phase-1 workflows ship disabled; human approval |
| An undisclosed DT services accelerator exists | wasted build | ask the account team now (the single biggest redundancy risk) |
| Personal data in actions (email addresses) | data leakage into the repo | emit placeholders; addresses only in the local report |

## 11. Sources

- Splunk AppDynamics:
  - [Health Rule API](https://help.splunk.com/en/appdynamics-on-premises/extend-appdynamics/26.9.0/extend-splunk-appdynamics/splunk-appdynamics-apis/alert-and-respond-api/health-rule-api)
  - [Schedule API](https://help.splunk.com/en/appdynamics-on-premises/extend-appdynamics/26.9.0/extend-splunk-appdynamics/splunk-appdynamics-apis/alert-and-respond-api/schedule-api)
  - [Policy API](https://help.splunk.com/en/appdynamics-on-premises/extend-appdynamics/25.10.0/extend-splunk-appdynamics/splunk-appdynamics-apis/alert-and-respond-api/policy-api)
  - [Config import/export](https://help.splunk.com/en/appdynamics-on-premises/extend-appdynamics/26.9.0/extend-splunk-appdynamics/splunk-appdynamics-apis/configuration-import-and-export-api)
  - [Application Model API](https://help-preview.splunk.com/en/appdynamics-saas/extend-splunk-appdynamics/25.7.0/extend-splunk-appdynamics/splunk-appdynamics-apis/application-model-api)
  - [Dynamic Baselines](https://help.splunk.com/en/appdynamics-saas/application-performance-monitoring/25.8.0/business-transactions/monitor-the-business-transaction-performance/dynamic-baselines)
- Dynatrace:
  - [Service metric migration](https://docs.dynatrace.com/docs/observe-and-explore/metrics/service-metric-migration)
  - [Runtime metric migration](https://docs.dynatrace.com/docs/observe-and-explore/metrics/runtime-metric-migration)
  - [Built-in metrics on Grail](https://docs.dynatrace.com/docs/shortlink/built-in-metrics-on-grail)
  - [Auto-adaptive thresholds](https://docs.dynatrace.com/docs/shortlink/anomaly-detection-adaptive-threshold)
  - [Notification upgrade guide](https://docs.dynatrace.com/docs/platform/upgrade/keep-problems-and-alerting-working/upgrade-guide-alert-notification)
  - [Services concepts](https://docs.dynatrace.com/docs/observe/application-observability/services-classic/services-concepts-classic)
  - [dynatrace-for-ai anomaly-detectors reference](https://github.com/Dynatrace/dynatrace-for-ai/blob/main/skills/dt-alerting/references/anomaly-detectors.md)
- Dynatrace offerings:
  - [AppD alternative](https://www.dynatrace.com/platform/comparison/appdynamics-alternative/)
  - [Switch-from-AppD whitepaper](https://cdn.dm.dynatrace.com/assets/documents/whitepapers/bae19472-wp-switch-from-appd.pdf)
  - [ACE services](https://www.dynatrace.com/services-support/ace-services/)
- Prior art: [JD-DT94/migration-assistant](https://github.com/JD-DT94/migration-assistant) (source read
  2026-11-02, not run).
