"""AppD decision table, ALL/ANY semantics, analyzers, scoping and the "never fire more often" rule."""
import copy
import json

import pytest

from conftest import ROOT
from dtmigrate.appd.entities import EntityMap
from dtmigrate.appd.paths import MetricMap
from dtmigrate.appd.scope import Resolver
from dtmigrate.extract import appd
from dtmigrate.transform import Ownership, appd_rules as R
from dtmigrate.validate import check_davis_detector

EXT = ROOT / "fixtures" / "appd-extended"
RULES = json.loads((EXT / "health-rules.json").read_text(encoding="utf-8"))["healthRules"]
ANALYZER = {"StaticThreshold": "static", "AutoAdaptive": "adaptive", "SeasonalBaseline": "seasonal", None: None}
MM = MetricMap()
CFG = R.load_config()


@pytest.fixture(scope="module")
def ctx():
    _, _, ex = appd.extract_bundle(EXT)
    emap = EntityMap.load(EXT / "appd_entity_map.example.csv")
    names = {"ecommerce": [r["name"] for r in RULES]}
    from dtmigrate.transform import appd_routing
    return R.Context(MM, Resolver(emap, ex.inventory), CFG, appd_routing.rule_policies(ex, names),
                     appd_routing.schedules(ex))


def _alerts(rule):
    return appd.normalise_rule({**rule, "_application": "ecommerce"})


def _run(ctx, rules):
    alerts = [a for r in rules for a in _alerts(r)]
    return R.transform_rules(alerts, ctx, Ownership(None))


@pytest.mark.parametrize("rule", RULES, ids=[str(r["id"]) for r in RULES])
def test_decision_table_matches_fixture_expectations(rule):
    exp = rule["_expected"]
    for a in _alerts(rule):
        d = R.decide(a, MM, CFG)
        assert d.decision == exp["rule"], a.uid
        assert d.disposition == exp["disposition"], a.uid
        assert d.analyzer == ANALYZER[exp["analyzer"]], a.uid


def _by_id(items):
    return {i["id"]: i for i in items}


def test_covered_rules_emit_no_object_and_are_positive(ctx):
    outs, items = _run(ctx, [r for r in RULES if r["id"] in (201, 202, 213)])
    assert outs == []
    for i in items:
        assert i["do_not_migrate"] and i["appd"]["bucket"] == "do_not_migrate"
        assert i["reason"] and i["review"] == [] and i["total"] == 0     # not a failure, not counted as a query


def test_thresholds_converted_to_dynatrace_units(ctx):
    outs, _ = _run(ctx, [r for r in RULES if r["id"] in (203, 204, 206, 207, 208, 210)])
    thr = {o.config_id: o.parameters.get("threshold") for o in outs}
    assert thr["appd-checkout-and-payment-bts-slow-critical"] == 2000000      # ms -> us
    assert thr["appd-checkout-and-payment-bts-slow-warning"] == 1200000
    assert thr["appd-cart-api-p95-latency-critical"] == 800000
    assert thr["appd-jvm-heap-utilization-is-too-high-critical"] == 90
    assert thr["appd-jvm-heap-utilization-is-too-high-warning"] == 80
    assert thr["appd-jvm-garbage-collection-time-is-too-high-critical"] == 30000
    assert thr["appd-application-error-percentage-above-5-critical"] == 5
    assert thr["appd-orders-db-backend-slow-critical"] == 500000


def test_rule_203_scoped_to_endpoint_but_skipped_because_suggested(ctx):
    outs, items = _run(ctx, [r for r in RULES if r["id"] == 203])
    q = {i["key"]: i["value"] for i in outs[0].template["analyzer"]["input"]}["query"]
    assert 'in(endpoint.name, array("POST /shop/checkout"))' in q and "SERVICE-00000000000000C2" in q
    assert "by:{dt.entity.service, endpoint.name}" in q
    assert all(o.skip and o.template["enabled"] is False for o in outs)
    item = items[0]
    assert item["appd"]["bucket"] == "needs_edit"
    assert any("suggested" in r for r in item["review"]) and any("Payment Authorize" in r for r in item["review"])


def test_rule_204_pattern_becomes_dql_startswith_and_deploys(ctx):
    outs, items = _run(ctx, [r for r in RULES if r["id"] == 204])
    q = {i["key"]: i["value"] for i in outs[0].template["analyzer"]["input"]}["query"]
    assert 'startsWith(endpoint.name, "/api/cart")' in q and "percentile(dt.service.request.response_time, 95)" in q
    assert 'tag(\\"appd.application:ecommerce\\")' in q        # approved application tag row
    assert not outs[0].skip and items[0]["appd"]["bucket"] == "fully_handled"


def test_rule_205_seasonal_below(ctx):
    outs, items = _run(ctx, [r for r in RULES if r["id"] == 205])
    assert len(outs) == 1
    a = outs[0].template["analyzer"]
    inputs = {i["key"]: i["value"] for i in a["input"]}
    assert a["name"].endswith("SeasonalBaselineAnomalyDetectionAnalyzer")
    assert inputs["alertCondition"] == "BELOW" and inputs["tolerance"] == "4" and "threshold" not in inputs
    assert inputs["alertOnMissingData"] == "true"
    assert outs[0].skip                                       # heuristic sensitivity -> review first
    assert any("PERCENTAGE" in r for r in items[0]["review"])
    desc = {p["key"]: p["value"] for p in outs[0].template["eventTemplate"]["properties"]}
    assert "Business Hours" in desc["event.description"] and desc["migration.policy"] == "Payments critical to on-call; All warnings to ops mailbox"


def test_rule_214_adaptive_two_directions_and_dropped_guard(ctx):
    outs, items = _run(ctx, [r for r in RULES if r["id"] == 214])
    assert [o.config_id[-6:] for o in outs] == ["-above", "-below"]
    for o in outs:
        inputs = {i["key"]: i["value"] for i in o.template["analyzer"]["input"]}
        assert o.template["analyzer"]["name"].endswith("AutoAdaptiveAnomalyDetectionAnalyzer")
        assert inputs["numberOfSignalFluctuations"] == "1" and o.skip
    review = " ".join(items[0]["review"])
    assert "dropped condition(s) A" in review and "disabled in AppDynamics" in review and "OUTSIDE" in review


def test_rule_208_expression_dql(ctx):
    outs, _ = _run(ctx, [r for r in RULES if r["id"] == 208])
    q = {i["key"]: i["value"] for i in outs[0].template["analyzer"]["input"]}["query"]
    assert q.startswith("timeseries {errors = sum(dt.service.request.failure_count, rate:1m), "
                        "calls = sum(dt.service.request.count, rate:1m)}, filter: ")
    assert "| fieldsAdd value = (errors[] / calls[]) * 100 | fieldsRemove errors, calls" in q


def test_rule_207_percentage_nodes_never_deployable(ctx):
    outs, items = _run(ctx, [r for r in RULES if r["id"] == 207])
    assert outs and all(o.skip for o in outs)
    assert any("more often" in r for r in items[0]["review"])


def test_manual_rules_emit_nothing(ctx):
    outs, items = _run(ctx, [r for r in RULES if r["id"] in (209, 211, 212, 215)])
    assert outs == []
    assert all(i["appd"]["bucket"] == "manual" and i["unconvertible"] == i["total"] > 0 for i in items)


# ---- the correctness bug: ALL must never become OR -----------------------------------
def _two_static(agg, expression=""):
    r = copy.deepcopy(next(x for x in RULES if x["id"] == 203))
    r["id"], r["name"] = 900, "ALL two statics"
    crit = r["evalCriterias"]["criticalCriteria"]
    crit["conditionAggregationType"] = agg
    if expression:
        crit["conditionExpression"] = expression
    second = copy.deepcopy(crit["conditions"][0])
    second.update(shortName="B", name="CPM above 50")
    second["evalDetail"]["metricPath"] = "Calls per Minute"
    second["evalDetail"]["metricEvalDetail"]["compareValue"] = 50
    crit["conditions"].append(second)
    r["evalCriterias"]["warningCriteria"] = None
    return r


def test_all_conditions_become_one_combined_detector(ctx):
    outs, items = _run(ctx, [_two_static("ALL")])
    assert len(outs) == 1                                         # NOT one alert per condition
    q = {i["key"]: i["value"] for i in outs[0].template["analyzer"]["input"]}["query"]
    assert "if(A[] > 2000000 and B[] > 50, 1, else: 0)" in q and "fieldsRemove A, B" in q
    assert outs[0].parameters["threshold"] == 0.5
    assert check_davis_detector(json.loads(outs[0].template_text().replace("{{ .threshold }}", "0.5")
                                           .replace("{{ .name }}", "n").replace("{{ .owner }}", "o"))) == []


def test_custom_expression_is_translated_not_split(ctx):
    outs, _ = _run(ctx, [_two_static("CUSTOM", "A AND NOT (B)")])
    q = {i["key"]: i["value"] for i in outs[0].template["analyzer"]["input"]}["query"]
    assert len(outs) == 1 and "if(A[] > 2000000 and not (B[] > 50), 1, else: 0)" in q


def test_any_conditions_become_one_detector_each(ctx):
    outs, items = _run(ctx, [_two_static("ANY")])
    assert [o.config_id for o in outs] == ["appd-all-two-statics-critical-a", "appd-all-two-statics-critical-b"]
    assert any("ANY of 2" in r for r in items[0]["review"])


def test_all_that_cannot_be_combined_goes_to_review_not_split(ctx):
    r = _two_static("ALL")
    r["evalCriterias"]["criticalCriteria"]["conditions"][1]["evalDetail"]["metricPath"] = "Stall Count"   # no DQL
    outs, items = _run(ctx, [r])
    assert outs == [] and items[0]["appd"]["bucket"] == "manual"
    assert any("combined condition not expressible" in x for x in items[0]["review"])


def test_dropped_guard_is_never_deployable(ctx):
    r = copy.deepcopy(next(x for x in RULES if x["id"] == 201))
    r["affects"]["affectedBusinessTransactions"] = {"businessTransactionScope": "SPECIFIC_BUSINESS_TRANSACTIONS",
                                                    "businessTransactions": ["/api/cart/add"]}
    outs, items = _run(ctx, [r])
    assert outs and all(o.skip for o in outs)                    # guard dropped -> could fire more often
    assert {i["appd"]["decision"] for i in items} == {"D-BT-BASELINE-SPECIFIC"}


def test_no_deployable_detector_is_unscoped(ctx):
    outs, _ = _run(ctx, RULES)
    for o in outs:
        q = {i["key"]: i["value"] for i in o.template["analyzer"]["input"]}["query"]
        assert "filter:" in q, o.config_id
        if "UNMAPPED:" in q:
            assert o.skip


def test_unmapped_entity_flags_review_with_sentinel():
    ctx = R.Context(MM, Resolver(EntityMap(), {}), CFG)
    outs, items = _run(ctx, [r for r in RULES if r["id"] == 203])
    q = {i["key"]: i["value"] for i in outs[0].template["analyzer"]["input"]}["query"]
    assert 'UNMAPPED:bt:Checkout' in q and all(o.skip for o in outs)
    assert items[0]["unconvertible"] == items[0]["total"] == 2


@pytest.mark.parametrize("minutes,expected", [(30, (18, 30, 30)), (10, (6, 10, 10)), (5, (3, 5, 5)), (1, (2, 3, 3)),
                                              (120, (36, 60, 60))])
def test_window_is_sixty_percent_of_appd_window(minutes, expected):
    assert R.window(minutes, CFG) == expected


def test_sensitivity_mapping():
    from dtmigrate.model import Condition
    sd = lambda n: Condition("A", kind="baseline", value=n, baseline_unit="STANDARD_DEVIATIONS")  # noqa: E731
    assert R.sensitivity("adaptive", sd(3))[0] == "2" and R.sensitivity("adaptive", sd(2))[0] == "1"
    assert R.sensitivity("seasonal", sd(3))[0] == "4" and R.sensitivity("seasonal", sd(9))[0] == "6"
    pct = Condition("A", kind="baseline", value=30, baseline_unit="PERCENTAGE")
    assert R.sensitivity("seasonal", pct)[0] == "3"
    assert R.trend_analyzer("Daily Trend - Last 30 days") == "seasonal"
    assert R.trend_analyzer("Default Baseline") == "seasonal" and R.trend_analyzer("All data - Last 15 days") == "adaptive"


def test_builtin_host_threshold_only_migrated_when_stricter():
    rules = json.loads((ROOT / "fixtures/appd/health-rules.json").read_text())["healthRules"]
    cpu = appd.normalise_rule({**rules[0], "_application": "ecommerce"})
    assert [R.decide(a, MM, CFG).disposition for a in cpu] == ["covered_by_builtin", "static"]  # 90 vs 75 (< 85)


def test_event_types():
    rows = {r.grail: r for r in MM.rows if r.grail}
    assert R.event_type(rows["dt.service.request.response_time"], "critical") == "PERFORMANCE_EVENT"
    assert R.event_type(rows["dt.service.request.failure_count"], "critical") == "ERROR_EVENT"
    assert R.event_type(rows["dt.host.cpu.usage"], "critical") == "RESOURCE_CONTENTION_EVENT"
    assert R.event_type(rows["dt.host.cpu.usage"], "warning") == "CUSTOM_ALERT"


def test_validator_requires_model_input_per_analyzer(ctx):
    outs, _ = _run(ctx, [r for r in RULES if r["id"] == 214])
    doc = json.loads(outs[0].template_text().replace("{{ .name }}", "n").replace("{{ .owner }}", "o"))
    assert check_davis_detector(doc) == []
    doc["analyzer"]["input"] = [i for i in doc["analyzer"]["input"] if i["key"] != "numberOfSignalFluctuations"]
    assert any("numberOfSignalFluctuations" in e for e in check_davis_detector(doc))
    doc["analyzer"]["name"] = "bogus"
    assert any("analyzer.name" in e for e in check_davis_detector(doc))
