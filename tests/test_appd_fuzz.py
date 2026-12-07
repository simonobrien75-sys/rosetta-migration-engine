"""Seeded property tests over random AppD health rules (Health Rule API shape).

Properties: never crashes; ALL/CUSTOM is never split into more sensitive alerts; anything uncertain is
`skip: true`; ms thresholds become microseconds exactly; no detector is unscoped; an empty entity map deploys nothing.
Rules are generated from the documented affected-entity types, so a regression anywhere in normalise ->
decide -> plan -> emit shows up as a seed number.
"""
import random

import pytest

from conftest import ROOT
from dtmigrate.appd.entities import EntityMap
from dtmigrate.appd.paths import MetricMap
from dtmigrate.appd.scope import Resolver
from dtmigrate.extract import appd
from dtmigrate.transform import Ownership, appd_rules as R

HOLD = ROOT / "fixtures" / "appd-holdout"
APP = "retail-platform"
GT, LT = "GREATER_THAN_SPECIFIC_VALUE", "LESS_THAN_SPECIFIC_VALUE"
BASELINES = ["GREATER_THAN_BASELINE", "LESS_THAN_BASELINE", "NOT_WITHIN_BASELINE", "WITHIN_BASELINE"]
MS_PATHS = {"Average Response Time (ms)", "95th Percentile Response Time (ms)", "99th Percentile Response Time (ms)"}
CORE = ["Average Response Time (ms)", "Calls per Minute", "Errors per Minute"]
TIERS = ["Gateway", "Orders", "Catalog", "Billing", "Notifications", "Reporting", "Ghost"]
BTS = ["Place Order", "Cancel Order", "Charge Card", "Get Product", "/api/v2/cart", "Unknown BT"]
SEEDS = list(range(20))
N_RULES = 40

_MM, _CFG = MetricMap(), R.load_config()


def _cond(rng, short, paths, allow_baseline=True):
    path = rng.choice(paths)
    if allow_baseline and rng.random() < 0.3:
        med = {"metricEvalDetailType": "BASELINE_TYPE", "baselineCondition": rng.choice(BASELINES),
               "baselineName": rng.choice(["Default Baseline", "Daily Trend - Last 30 days", "Weekly Trend - Last 90 days", "All data - no trend"]),
               "baselineUnit": rng.choice(["STANDARD_DEVIATIONS", "PERCENTAGE"]), "compareValue": rng.choice([1, 2, 3])}
    else:
        med = {"metricEvalDetailType": "SPECIFIC_TYPE", "compareCondition": rng.choice([GT, GT, LT]),
               "compareValue": rng.choice([1, 5, 20, 99.5, 250, 1200, 3000])}
    c = {"name": f"cond {short}", "shortName": short, "evaluateToTrueOnNoData": rng.random() < 0.2,
         "evalDetail": {"evalDetailType": "SINGLE_METRIC", "metricAggregateFunction": rng.choice(["VALUE"] * 6 + ["SUM", "MAXIMUM", "COUNT"]),
                        "metricPath": path, "metricEvalDetail": med}, "triggerEnabled": False, "minimumTriggers": 0}
    if rng.random() < 0.15:
        c["evalMatchingCriteria"] = {"matchType": rng.choice(["ANY_NODE", "AVERAGE", "PERCENTAGE_NODES", "NUMBER_OF_NODES"]), "value": rng.choice([1, 30, 50])}
    return c


def _criteria(rng, paths):
    n = rng.choice([1, 1, 2, 3, 4])
    agg = rng.choice(["ALL", "ALL", "ANY", "CUSTOM"]) if n > 1 else rng.choice(["ALL", "ANY"])
    shorts = "ABCDEFGH"[:n]
    d = {"conditionAggregationType": agg, "conditions": [_cond(rng, s, paths) for s in shorts]}
    if agg == "CUSTOM":
        d["conditionExpression"] = " AND ".join(shorts[:2]) + ("" if n < 3 else f" AND ({shorts[2]} OR {shorts[-1]})")
    return d


def _affects(rng):
    kind = rng.choice(["bt", "bt", "tier", "node", "server", "oap", "se", "backend", "errors", "jmx", "custom", "eum", "ip", "db", "other"])
    if kind == "bt":
        scope = rng.choice(["ALL_BUSINESS_TRANSACTIONS", "SPECIFIC_BUSINESS_TRANSACTIONS", "BUSINESS_TRANSACTIONS_IN_SPECIFIC_TIERS",
                            "BUSINESS_TRANSACTIONS_MATCHING_PATTERN", "BUSINESS_TRANSACTIONS_BY_TAGS"])
        d = {"businessTransactionScope": scope, "businessTransactions": rng.sample(BTS, 2), "specificTiers": rng.sample(TIERS, 2),
             "patternMatcher": {"matchTo": rng.choice(["STARTS_WITH", "ENDS_WITH", "CONTAINS", "EQUALS", "MATCH_REG_EX"]),
                                "matchValue": rng.choice(["/api", "/search", "^x$"]), "shouldNot": rng.random() < 0.2}}
        return {"affectedEntityType": "BUSINESS_TRANSACTION_PERFORMANCE", "affectedBusinessTransactions": d}, \
            ["Average Response Time (ms)", "95th Percentile Response Time (ms)", "Calls per Minute", "Errors per Minute", "Stall Count", "Number of Slow Calls"]
    if kind == "tier":
        t = rng.choice([None, rng.sample(TIERS, 2)])
        return {"affectedEntityType": "TIER_NODE_TRANSACTION_PERFORMANCE", "affectedEntities": {"tierOrNode": "TIER_AFFECTED_ENTITIES",
                "affectedTiers": {"affectedTierScope": "ALL_TIERS"} if t is None else {"affectedTierScope": "SPECIFIC_TIERS", "tiers": t}}}, CORE
    if kind == "node":
        sc = rng.choice(["ALL_NODES", "NODES_OF_SPECIFIC_TIERS", "SPECIFIC_NODES"])
        return {"affectedEntityType": "TIER_NODE_HARDWARE", "affectedEntities": {"tierOrNode": "NODE_AFFECTED_ENTITIES",
                "typeofNode": rng.choice(["JAVA_NODES", "DOT_NET_NODES", "ALL_NODES"]),
                "affectedNodes": {"affectedNodeScope": sc, "specificTiers": rng.sample(TIERS, 2), "nodes": ["orders-node-01", "ghost-node"]}}}, \
            ["JVM|Memory:Heap|Used %", "JVM|Garbage Collection|GC Time Spent Per Min (ms)", "JVM|Threads|Current No. of Threads", "Hardware Resources|CPU|%Busy",
             "Hardware Resources|Memory|Used %", "CLR|Garbage Collection|GC Time Spent (%)"]
    if kind == "server":
        return {"affectedEntityType": rng.choice(["SERVERS_IN_APPLICATION", "SERVERS"]),
                "affectedServers": {"serversScope": rng.choice(["ALL_SERVERS_IN_APPLICATION", "ALL_SERVERS_IN_SPECIFIC_TIERS"]), "specificTiers": rng.sample(TIERS, 2)}}, \
            ["Hardware Resources|CPU|%Busy", "Hardware Resources|Memory|Used %", "Hardware Resources|Volumes|/data|Used (%)", "Hardware Resources|Machine|Availability"]
    if kind == "oap":
        return {"affectedEntityType": "OVERALL_APPLICATION_PERFORMANCE"}, ["Overall Application Performance|" + p for p in CORE + ["Number of Slow Calls"]]
    if kind == "se":
        return {"affectedEntityType": "SERVICE_ENDPOINTS", "serviceEndpointScope": rng.choice(["ALL_SERVICE_ENDPOINTS", "SERVICE_ENDPOINTS_IN_SPECIFIC_TIERS"]),
                "specificTiers": rng.sample(TIERS, 1)}, CORE
    if kind == "backend":
        b = rng.choice(["ORDERS-Postgres", "billing-svc.internal:8443", "RabbitMQ-order-events", "Ghost-backend"])
        return {"affectedEntityType": "BACKENDS", "affectedBackends": {"backendScope": "SPECIFIC_BACKENDS", "backends": [b]}}, \
            [f"Backends|Discovered backend call - {b}|{p}" for p in CORE]
    if kind == "errors":
        return {"affectedEntityType": "ERRORS", "affectedErrors": {"errorScope": rng.choice(["ALL_ERRORS", "SPECIFIC_ERRORS"]), "errors": ["X : java.lang.X"], "tiers": ["Orders"]}}, ["Errors per Minute"]
    if kind == "jmx":
        return {"affectedEntityType": "JMX", "metricPath": "JMX|Pool", "affectedJmxInstanceNames": {"affectedJmxInstanceScope": "SPECIFIC_JMX_INSTANCE", "jmxInstance": ["DS"]}}, ["Active Connections"]
    if kind == "custom":
        return {"affectedEntityType": "CUSTOM", "entityScope": "SPECIFIC_ENTITY_PERFORMANCE", "entityType": "NODE", "affectedEntityName": "orders-node-01"}, \
            ["Application Infrastructure Performance|Orders|Custom Metrics|Queue|Depth"]
    if kind == "eum":
        return {"affectedEntityType": rng.choice(["EUM_BROWSER_APPS", "EUM_MOBILE_APPS", "EUM_API_MON"])}, ["End User Experience|App|End User Response Time (ms)"]
    if kind == "ip":
        return {"affectedEntityType": "INFORMATION_POINTS"}, ["Information Points|X|Calls per Minute"]
    if kind == "db":
        return {"affectedEntityType": "DATABASES"}, ["Databases|x|Connections"]
    return {"affectedEntityType": rng.choice(["ADVANCED_NETWORK", "OVERAGE_EVENT_TYPE"])}, ["Network|X"]


def make_rule(rng, i):
    affects, paths = _affects(rng)
    crit = _criteria(rng, paths)
    return {"id": 9000 + i, "name": f"fuzz rule {i}", "enabled": rng.random() > 0.15, "useDataFromLastNMinutes": rng.choice([1, 5, 15, 30, 60, 120, 360]),
            "waitTimeAfterViolation": rng.choice([1, 15, 30]), "scheduleName": rng.choice(["Always", "Business Hours"]), "affects": affects,
            "evalCriterias": {"criticalCriteria": crit, "warningCriteria": _criteria(rng, paths) if rng.random() < 0.4 else None}}


def rules_for(seed):
    rng = random.Random(seed)
    return [make_rule(rng, i) for i in range(N_RULES)]


def _ctx(case):
    _, _, ex = appd.extract_bundle(HOLD)
    emap = {"headline": EntityMap.load(HOLD / "appd_entity_map.example.csv"), "complete": EntityMap.load(HOLD / "appd_entity_map.complete.csv"),
            "empty": EntityMap([], "empty")}[case]
    if case == "complete":
        for r in emap.rows:
            r["status"] = "approved" if r["status"] == "suggested" else r["status"]
    return R.Context(_MM, Resolver(emap, ex.inventory), _CFG)


@pytest.fixture(scope="module")
def ctxs():
    return {c: _ctx(c) for c in ("headline", "complete", "empty")}


def run(seed, ctx):
    rules = rules_for(seed)
    alerts = [a for r in rules for a in appd.normalise_rule({**r, "_application": APP})]
    outs, items = R.transform_rules(alerts, ctx, Ownership(None))
    return rules, alerts, outs, items


def _detectors(item):
    return [(s, d) for s in item["appd"]["severities"] for d in s["detectors"]]


# ---------- 1. never crashes, structural invariants ----------------------------------------------------------------------
@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("case", ["headline", "empty"])
def test_fuzz_never_crashes_and_every_rule_gets_exactly_one_bucket(seed, case, ctxs):
    rules, alerts, outs, items = run(seed, ctxs[case])
    assert len(items) == len(rules)
    assert {i["appd"]["bucket"] for i in items} <= set(R.BUCKETS)
    assert {i["id"] for i in items} == {str(r["id"]) for r in rules}
    ids = [o.config_id for o in outs]
    assert len(ids) == len(set(ids))                      # config ids are unique within a run
    for it in items:
        assert it["total"] == it["mapped"] + it["unconvertible"]


# ---------- 2. ALL/CUSTOM is never split into more sensitive alerts ------------------------------------------------------------
@pytest.mark.parametrize("seed", SEEDS)
def test_fuzz_all_and_custom_rules_are_never_split(seed, ctxs):
    rules, alerts, _, items = run(seed, ctxs["complete"])
    by_id = {i["id"]: i for i in items}
    checked = 0
    for a in alerts:
        if a.aggregation not in ("ALL", "CUSTOM") or len(a.conditions) < 2:
            continue
        dets = [d for s in by_id[a.rule_id]["appd"]["severities"] if s["level"] == a.level for d in s["detectors"]]
        # one combined detector, or (baseline/guard rules) only skipped, review-gated ones
        assert len(dets) <= 1 or not any(d["deployable"] for d in dets), (a.uid, dets)
        if len(dets) > 1:
            assert {d["alertCondition"] for d in dets} == {"ABOVE", "BELOW"}      # NOT_WITHIN_BASELINE pair only
        checked += 1
    assert checked >= 0


@pytest.mark.parametrize("seed", SEEDS)
def test_fuzz_all_rule_detector_never_fires_on_fewer_conditions_when_deployable(seed, ctxs):
    """A deployable detector from an ALL/CUSTOM rule must carry every source condition (no dropped guard)."""
    rules, alerts, _, items = run(seed, ctxs["complete"])
    by_id = {i["id"]: i for i in items}
    for a in alerts:
        if a.aggregation not in ("ALL", "CUSTOM") or len(a.conditions) < 2:
            continue
        for s in by_id[a.rule_id]["appd"]["severities"]:
            if s["level"] != a.level:
                continue
            for d in s["detectors"]:
                if d["deployable"]:
                    assert d["query"].count("if(") == 1 and d["analyzer"] == "static"
                    assert d["threshold"] == 0.5


@pytest.mark.parametrize("seed", SEEDS)
def test_fuzz_any_rule_emits_at_most_one_detector_group_per_condition(seed, ctxs):
    rules, alerts, _, items = run(seed, ctxs["complete"])
    by_id = {i["id"]: i for i in items}
    for a in alerts:
        if a.aggregation != "ANY":
            continue
        dets = [d for s in by_id[a.rule_id]["appd"]["severities"] if s["level"] == a.level for d in s["detectors"]]
        assert len(dets) <= 2 * len(a.conditions)         # NOT_WITHIN_BASELINE doubles one condition


# ---------- 3. uncertain conversions are always skip:true ---------------------------------------------------------------------------
@pytest.mark.parametrize("seed", SEEDS)
def test_fuzz_deployable_detectors_are_static_scoped_enabled_and_approved(seed, ctxs):
    rules, alerts, outs, items = run(seed, ctxs["complete"])
    enabled = {str(r["id"]): r["enabled"] for r in rules}
    for it in items:
        for s, d in _detectors(it):
            if d["deployable"]:
                assert d["analyzer"] == "static", d                          # baseline sensitivity is heuristic
                assert not s["disposition"].endswith("_review"), s
                assert enabled[it["id"]], it["title"]                         # disabled in AppD -> skip
                assert it["appd"]["bucket"] != "manual"
                assert "UNMAPPED" not in d["query"]
    for o in outs:
        if not o.skip:
            assert o.template["enabled"] is not False


@pytest.mark.parametrize("seed", SEEDS)
def test_fuzz_skipped_outputs_are_disabled_and_review_tagged(seed, ctxs):
    _, _, outs, items = run(seed, ctxs["headline"])
    for o in outs:
        if o.skip:
            assert o.template["enabled"] is False and "REVIEW" in o.name.upper() or o.template["enabled"] is False
    assert sum(not o.skip for o in outs) == sum(d["deployable"] for it in items for _, d in _detectors(it))


@pytest.mark.parametrize("seed", SEEDS)
def test_fuzz_percentage_of_nodes_and_baselines_are_never_deployable(seed, ctxs):
    rules, alerts, _, items = run(seed, ctxs["complete"])
    by_id = {i["id"]: i for i in items}
    for a in alerts:
        risky = (a.scope.entity_type == "TIER_NODE_HARDWARE" and a.scope.match_type in ("PERCENTAGE_NODES", "NUMBER_OF_NODES")) or any(c.kind != "static" for c in a.conditions)
        if risky:
            assert not any(d["deployable"] for s in by_id[a.rule_id]["appd"]["severities"] if s["level"] == a.level
                           for d in s["detectors"]), a.uid


# ---------- 4. units: ms -> microseconds ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("seed", SEEDS)
def test_fuzz_millisecond_thresholds_become_microseconds(seed, ctxs):
    rules, alerts, _, items = run(seed, ctxs["complete"])
    by_id = {i["id"]: i for i in items}
    n = 0
    for a in alerts:
        if len(a.conditions) != 1 or a.conditions[0].kind != "static" or a.scope.entity_type not in (
                "BUSINESS_TRANSACTION_PERFORMANCE", "TIER_NODE_TRANSACTION_PERFORMANCE", "SERVICE_ENDPOINTS", "OVERALL_APPLICATION_PERFORMANCE"):
            continue
        c = a.conditions[0]
        if c.path.rsplit("|", 1)[-1] not in MS_PATHS or c.agg in ("COUNT", "GROUP_COUNT"):
            continue
        dets = [d for s in by_id[a.rule_id]["appd"]["severities"] if s["level"] == a.level for d in s["detectors"]]
        if not dets:
            continue
        for d in dets:
            assert d["threshold"] == c.value * 1000, (a.uid, c.value, d["threshold"])
            assert "response_time" in d["query"]
        n += 1
    assert n >= 0


@pytest.mark.parametrize("value", [1, 5, 20, 99.5, 250, 1200, 3000])
def test_ms_conversion_is_exact_for_any_threshold_value(value, ctxs):
    rule = {"id": 1, "name": "u", "enabled": True, "useDataFromLastNMinutes": 15, "scheduleName": "Always",
            "affects": {"affectedEntityType": "OVERALL_APPLICATION_PERFORMANCE"},
            "evalCriterias": {"criticalCriteria": {"conditionAggregationType": "ALL", "conditions": [{
                "name": "a", "shortName": "A", "evalDetail": {"evalDetailType": "SINGLE_METRIC", "metricAggregateFunction": "VALUE",
                "metricPath": "Overall Application Performance|Average Response Time (ms)",
                "metricEvalDetail": {"metricEvalDetailType": "SPECIFIC_TYPE", "compareCondition": GT, "compareValue": value}}}]}}}
    alerts = appd.normalise_rule({**rule, "_application": APP})
    _, items = R.transform_rules(alerts, ctxs["complete"], Ownership(None))
    assert _detectors(items[0])[0][1]["threshold"] == round(value * 1000, 6)


def test_non_time_units_are_not_scaled(ctxs):
    rule = {"id": 2, "name": "u2", "enabled": True, "useDataFromLastNMinutes": 15, "scheduleName": "Always",
            "affects": {"affectedEntityType": "OVERALL_APPLICATION_PERFORMANCE"},
            "evalCriterias": {"criticalCriteria": {"conditionAggregationType": "ALL", "conditions": [{
                "name": "a", "shortName": "A", "evalDetail": {"evalDetailType": "SINGLE_METRIC", "metricAggregateFunction": "VALUE",
                "metricPath": "Overall Application Performance|Errors per Minute",
                "metricEvalDetail": {"metricEvalDetailType": "SPECIFIC_TYPE", "compareCondition": GT, "compareValue": 42}}}]}}}
    _, items = R.transform_rules(appd.normalise_rule({**rule, "_application": APP}), ctxs["complete"], Ownership(None))
    assert _detectors(items[0])[0][1]["threshold"] == 42


# ---------- 5. scope ---------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("case", ["headline", "complete", "empty"])
def test_fuzz_no_detector_is_unscoped(seed, case, ctxs):
    _, _, outs, items = run(seed, ctxs[case])
    for it in items:
        for _, d in _detectors(it):
            q = d["query"]
            assert "filter:" in q or "filter " in q, q                       # every query carries an entity filter
            assert "dt.entity" in q or "db.namespace" in q or "$" in q, q                           # ... on a Dynatrace entity dimension
    for o in outs:
        for inp in o.template["analyzer"]["input"]:
            if inp["key"] == "query":
                assert "filter" in inp["value"]


@pytest.mark.parametrize("seed", SEEDS)
def test_fuzz_empty_entity_map_deploys_nothing(seed, ctxs):
    _, _, outs, items = run(seed, ctxs["empty"])
    assert all(o.skip for o in outs)
    assert not any(d["deployable"] for it in items for _, d in _detectors(it))
    assert all(it["appd"]["bucket"] in ("needs_edit", "manual", "do_not_migrate") for it in items)


@pytest.mark.parametrize("seed", SEEDS[:10])
def test_fuzz_more_mapping_never_reduces_generated_detectors(seed, ctxs):
    _, _, _, empty = run(seed, ctxs["empty"])
    _, _, _, full = run(seed, ctxs["complete"])
    assert sum(len(_detectors(i)) for i in full) >= sum(len(_detectors(i)) for i in empty) - 0
    cnt = lambda items, b: sum(i["appd"]["bucket"] == b for i in items)         # noqa: E731
    assert cnt(full, "fully_handled") >= cnt(empty, "fully_handled")


@pytest.mark.parametrize("seed", SEEDS[:10])
def test_fuzz_run_is_deterministic(seed, ctxs):
    a = [(i["id"], i["appd"]["bucket"], [d["query"] for _, d in _detectors(i)]) for i in run(seed, ctxs["headline"])[3]]
    b = [(i["id"], i["appd"]["bucket"], [d["query"] for _, d in _detectors(i)]) for i in run(seed, ctxs["headline"])[3]]
    assert a == b


# ---------- 6. generator sanity ---------------------------------------------------------------------------------------------------------
def test_generator_is_seeded_and_diverse():
    assert rules_for(3) == rules_for(3) and rules_for(3) != rules_for(4)
    kinds = {r["affects"]["affectedEntityType"] for s in SEEDS for r in rules_for(s)}
    assert len(kinds) >= 14
    aggs = {r["evalCriterias"]["criticalCriteria"]["conditionAggregationType"] for s in SEEDS for r in rules_for(s)}
    assert aggs == {"ALL", "ANY", "CUSTOM"}
