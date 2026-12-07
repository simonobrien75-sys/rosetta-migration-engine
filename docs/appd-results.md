# AppDynamics workstream: measured results

AppDynamics Engineer, 2026-11-02. This implements `docs/appd-workstream.md` §8 tasks 1–11. Task 12, the tenant
verification, is still open. All figures were measured offline on `fixtures/appd-extended/`, which is synthetic, with
`python -m dtmigrate run --source fixtures/appd-extended --sources appd --out out/appd-extended --appd-entity-map
fixtures/appd-extended/appd_entity_map.example.csv`. `tests/test_appd_e2e.py` asserts the floors.

## 1. Health-rule coverage (15 rules, 19 rule × severity criteria)

| Outcome | Rules | % | Which |
|---|---|---|---|
| **Fully handled**: generated, deployable (`skip: false`), nothing dropped | 2 | 13.3 | 204 Cart p95 (BT pattern → `startsWith(endpoint.name)` + app tag), 208 error % (expression → one computed series) |
| **Generated, needs edit**: written with `skip: true` | 6 | 40.0 | 203, 205, 206 (entity rows `suggested` or missing), 207 (`PERCENTAGE_NODES`), 210 (backend, review), 214 (CUSTOM expression, guard dropped, disabled in source) |
| **Do not migrate**: covered by built-in Davis (positive outcome) | 3 | 20.0 | 201, 202 (default BT baselines), 213 (disk 90% ≥ built-in 80%) |
| **Manual**: nothing generated, guidance in the report | 4 | 26.7 | 209 specific errors, 211 JMX, 212 custom metric, 215 EUM |

Including the Davis-covered rules, **5 of 15 (33%) need no human work**. The design's "fully handled" figure, which
counts *covered* plus *deployable after light review*, would add the 6 needs-edit rules once their entity rows are
approved. That gives 11 of 15 (73%) with an automatic disposition, against the projected ~80%.

All 15 rules land on the decision ID, disposition and analyzer given in the fixture's `_expected`
(`tests/test_appd_rules.py`). There are 11 detectors in total: 8 StaticThreshold, 1 SeasonalBaseline (205,
BELOW) and 2 AutoAdaptive (214, ABOVE + BELOW, because `OUTSIDE` is unverified). No fixture rule is ALL over static
conditions only, so the combined `if()` detector path is tested on synthetic ALL/CUSTOM rules. Thresholds are
converted (2000 ms → 2,000,000 µs, and so on).

The entity map drives the split:

| Entity map | Fully handled | Needs edit | Do not migrate | Manual |
|---|---|---|---|---|
| Example map (approved app tag, some tiers/BTs only `suggested`) | 2 | 6 | 3 | 4 |
| Auto-match only (every row `suggested`, the safe default) | 0 | 8 | 3 | 4 |
| Auto-match with `--auto-approve-high` | 1 (206) | 7 | 3 | 4 |

**Honest query counting** follows the existing rules: a query is converted only if it ends up deployable, or as a
tile. AppD has 28 queries in total (16 rule criteria, excluding the 4 Davis-covered ones, plus 12 dashboard series),
of which 13 convert (**46.4%**): 0 exact, 13 approximate, 15 unconvertible. Every alert query is at best approximate,
because the evaluation window `violatingSamples = ceil(0.6 × window)` is itself an approximation.

**Dashboards:** 11 of 12 series convert (all approximate, with reasons), and 11 of 12 data widgets are fully
converted. The one miss is "ART by business transaction": Payment Authorize is not in the example map, so the tool
writes a placeholder rather than a partial or unscoped tile. Both fixture layouts match `_expected` and have no
overlaps. ADQL, flow-map and iframe widgets become markdown, and ADQL and flow-map widgets carry review notes.

**Policies:** 4 policies give 4 routing-plan rows and 2 disabled Workflow skeletons (`email × team-ecommerce`,
`http × team-ecommerce`). The diagnostic and thread-dump actions of policy 33 and the SLOW/STALL events are dropped
with the reason. Policy 34 is disabled in AppD and skipped. No addresses are written to the Monaco project.

Demo fixtures (`fixtures/appd`, with an application-tag-only entity map): 3 fully handled, 1 do not migrate, 1 manual
out of 5.

## 2. Entity match accuracy against `_expected_matches`

**16 of 16 (100%)** have the correct Dynatrace target and confidence band (auto = high, suggest = medium,
review = low, unmapped, skip). That covers 5 tiers, 2 nodes, 6 BTs and 3 backends (`tests/test_appd_entities.py`).

This is **in-sample**. The matcher was calibrated against these same 16 rows, with two calibrations beyond the
design text:

1. The tier → service process-group term is shared between the services running on that PG.
2. A BT that matches only by `internalName` scores 0.8 (medium) instead of 0.95.

There is no out-of-sample measurement yet. Expect real estates to score lower, especially where BTs come from custom
detection (POJO, header, payload) or where hosts lack OneAgent. The default is therefore "nothing approved until a
human approves it".

## 3. Correctness guarantees (tested)

- ALL/CUSTOM is never split. Static conditions become one `if(...)` series. A condition set that cannot be combined
  goes to manual.
- No deployable detector fires more often than its source. Anything that drops a condition, uses heuristic baseline
  sensitivity, or changes `%-of-nodes` semantics gets `skip: true`.
- No unscoped query is ever generated. Unmapped entities become an `UNMAPPED:` sentinel plus `skip: true` on rules,
  or a markdown placeholder on dashboards.
- File mode and API mode produce identical output on `appd-extended`, including the inventory, policies,
  schedules, actions and `--save-raw` replay.
- `validate` and `monaco deploy --dry-run` both pass.

## 4. Unverified until a real tenant test

1. Detectors over computed series: `fieldsAdd value = …` with `fieldsRemove`, the combined `if(A[] > x and …, 1,
   else: 0)` series, and heap % = (total − free)/max.
2. `classicEntitySelector(...)` inside detector `filter:`. This covers application tag scopes, PG →
   PGI (`fromRelationships.isInstanceOf`) and PG → host (`toRelationships.runsOn`).
3. `matchesValue`/`startsWith` on `endpoint.name`, and whether endpoint names carry `METHOD /path`.
4. Grail units and params:
   - `response_time` in µs
   - GC time in ms/min
   - `rate:1m`
   - `percentile()`
   - `dt.service.request.response_time` for DATABASE_SERVICE. This is the override row in
     `rosetta/appd_metric_map.csv`.
5. The direction and scale of `numberOfSignalFluctuations`, the SD → fluctuation/tolerance calibration, and the
   `OUTSIDE` alert condition.
6. Workflow skeletons:
   - action names (`dynatrace.email:send-email`, `dynatrace.automations:http-function`, `dynatrace.jira:jira-create-issue`)
   - the trigger schema
   - problem-trigger filtering on detector event properties (`migration.policy`)
   - Monaco accepts `type: automation: resource: workflow` in a dry run. The payload itself is unverified.
7. Gen3:
   - `pieChart`, `gauge` and `table` viz names
   - the variable shape for `$pgi`/`$host`
   - the `dt.davis.problems` field names
   - the grid-canvas cell size (12 columns, ×2 rows)
   - the absolute-canvas `ROW_ASPECT` = 1.0
8. AppD side:
   - the export schema for dashboards (widget subtree)
   - where `evalMatchingCriteria` sits in a condition
   - the trend of a baseline name (the default is daily, i.e. seasonal)
   - API paths for the action export and the inventory against a real controller
9. Davis covers the "do not migrate" rules at equivalent sensitivity. Load-drop detection being on by default is
   unconfirmed. Check this in a parallel run before decommissioning AppD alerts.
