"""AppD extractor over fixtures/appd-extended: one Alert per (rule, severity), scopes, extras."""
import pytest

from conftest import ROOT
from dtmigrate.extract import appd

EXT = ROOT / "fixtures" / "appd-extended"


@pytest.fixture(scope="module")
def bundle():
    return appd.extract_bundle(EXT)


def _alerts(bundle, rid):
    return [a for a in bundle[1] if a.rule_id == str(rid)]


def test_one_alert_per_rule_and_severity(bundle):
    _, alerts, _ = bundle
    assert len({a.rule_id for a in alerts}) == 15
    assert len(alerts) == 19      # 4 rules have a warning criteria too
    expected_conditions = {"201": 2, "202": 2, "214": 3}
    for a in alerts:
        assert len(a.conditions) == expected_conditions.get(a.rule_id, 1), a.uid


def test_all_conditions_stay_together(bundle):
    crit = _alerts(bundle, 201)[0]
    assert crit.aggregation == "ALL" and [c.kind for c in crit.conditions] == ["baseline", "static"]
    assert [c.path for c in crit.conditions] == ["Average Response Time (ms)", "Calls per Minute"]


def test_rule_214_custom_expression(bundle):
    a = _alerts(bundle, 214)[0]
    assert a.aggregation == "CUSTOM" and a.expression == "A AND (B OR C)"
    assert [c.short for c in a.conditions] == ["A", "B", "C"]
    assert a.conditions[1].baseline_cond == "NOT_WITHIN_BASELINE" and not a.enabled
    assert a.scope.entity_type == "SERVICE_ENDPOINTS" and a.scope.tiers == ["Inventory"]
    assert a.schedule == "Weeknights: 11pm-6am, Mon-Fri"


def test_rule_208_expression_vars(bundle):
    c = _alerts(bundle, 208)[0].conditions[0]
    assert c.kind == "expression" and c.expression == "({errors} / {calls}) * 100"
    assert [v[0] for v in c.vars] == ["errors", "calls"] and c.op == "ABOVE" and c.value == 5


def test_rule_204_pattern_scope(bundle):
    s = _alerts(bundle, 204)[0].scope
    assert s.level == "PATTERN" and s.pattern == ("STARTS_WITH", "/api/cart", False)


def test_scopes(bundle):
    s203 = _alerts(bundle, 203)[0].scope
    assert s203.level == "SPECIFIC" and s203.bts == ["Checkout", "Payment Authorize"]
    s206 = _alerts(bundle, 206)[0].scope
    assert (s206.level, s206.tiers, s206.node_type, s206.match_type) == ("TIERS", ["Checkout", "Inventory"],
                                                                         "JAVA_NODES", "ANY_NODE")
    s207 = _alerts(bundle, 207)[0].scope
    assert s207.match_type == "PERCENTAGE_NODES" and s207.match_value == 50
    assert _alerts(bundle, 210)[0].scope.backends == ["ORDERSDB-Oracle DB-oracle-db01.prod.example.internal"]
    s209 = _alerts(bundle, 209)[0].scope
    assert s209.level == "SPECIFIC" and s209.tiers == ["Checkout"]
    assert _alerts(bundle, 211)[0].conditions[0].path == "JMX|JDBC Connection Pools|Active Connections"
    assert _alerts(bundle, 213)[0].scope.tiers == ["Web"]


def test_baseline_fields_and_no_data(bundle):
    c = _alerts(bundle, 205)[0].conditions[0]
    assert (c.kind, c.baseline_unit, c.baseline_name, c.op, c.no_data) == (
        "baseline", "PERCENTAGE", "Weekly Trend - Last 90 days", "BELOW", True)
    assert _alerts(bundle, 205)[0].alert_on_no_data


def test_extras_loaded(bundle):
    _, _, ex = bundle
    assert [p["id"] for p in ex.policies["ecommerce"]] == [31, 32, 33, 34]
    assert {s["name"] for s in ex.schedules["ecommerce"]} >= {"Always", "Business Hours"}
    assert len(ex.actions["ecommerce"]) == 6
    assert set(ex.inventory["ecommerce"]) == {"tiers", "nodes", "bts", "backends"}
    assert ex.dt_entities and "_expected_matches" in ex.dt_entities


def test_legacy_layout_still_reads(tmp_path):
    rules, dashboards = appd.load_files(ROOT / "fixtures")
    assert len(rules) == 5 and len(dashboards) == 1


def test_widget_type_matching_is_tolerant():
    assert appd.widget_kind("GaugeWidget") == appd.widget_kind("Gauge") == "gauge"
    assert appd.widget_kind("HealthListWidget") == "healthlist" and appd.widget_kind("Bogus") == "other"
