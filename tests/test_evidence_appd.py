"""Holdout evidence for the AppD path: per-rule pre-registered expectations, entity-map sensitivity, statistics.

fixtures/appd-holdout/health-rules.json carries `_expected` written BEFORE the tool was first run on it
(sha256 pinned in PREREGISTRATION.sha256, so a silent edit fails a test). Two expectations were wrong and are
recorded in EXPECTATION_MISSES instead of being rewritten; see docs/evidence-appd.md.
"""
import hashlib
import json
import subprocess
import sys

import pytest

from conftest import ROOT

sys.path.insert(0, str(ROOT / "scripts"))
import evidence_appd as ev  # noqa: E402

HOLD = ev.HOLD
RULES = json.loads((HOLD / "health-rules.json").read_text(encoding="utf-8"))["healthRules"]
# rule id -> (pre-registered bucket, actual bucket, why the expectation, not the tool, was wrong)
EXPECTATION_MISSES = {
    305: ("manual", "needs_edit", "unmappable scope follows the established convention: sentinel scope + skip:true"),
    341: ("needs_edit", "manual", "backend Errors per Minute is a span query, not a timeseries, so no detector is possible"),
}


@pytest.fixture(scope="module")
def runs():
    ds = ev.dataset("holdout")
    return {c: ev.evaluate(ds["source"], ev.variant(ds["emap"], c, ds["complete"])) for c in ev.CASES}


# ---------- pre-registration integrity -------------------------------------------------------------------
def test_preregistration_hashes_still_match():
    lines = (HOLD / "PREREGISTRATION.sha256").read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 5
    for line in lines:
        digest, name = line.split(maxsplit=1)
        assert hashlib.sha256((HOLD / name.strip().lstrip("*")).read_bytes()).hexdigest() == digest, name


def test_holdout_size_and_every_rule_has_expectation():
    assert len(RULES) >= 30 and len({r["id"] for r in RULES}) == len(RULES)
    assert all({"rule", "disposition", "analyzer", "bucket"} <= set(r["_expected"]) for r in RULES)


def test_holdout_is_disjoint_from_extended_fixture():
    ext = {r["id"] for r in ev.dataset("extended")["rules"]}
    assert not ext & {r["id"] for r in RULES}


def test_holdout_covers_every_documented_affected_entity_type_family():
    kinds = {r["affects"]["affectedEntityType"] for r in RULES}
    assert {"BUSINESS_TRANSACTION_PERFORMANCE", "TIER_NODE_TRANSACTION_PERFORMANCE", "TIER_NODE_HARDWARE", "SERVERS_IN_APPLICATION",
            "OVERALL_APPLICATION_PERFORMANCE", "SERVICE_ENDPOINTS", "BACKENDS", "ERRORS", "JMX", "CUSTOM", "EUM_BROWSER_APPS",
            "EUM_MOBILE_APPS", "EUM_API_MON", "INFORMATION_POINTS", "DATABASES", "OVERAGE_EVENT_TYPE"} <= kinds


def test_holdout_has_all_any_custom_and_warning_and_baseline_and_disabled():
    aggs = {c["conditionAggregationType"] for r in RULES for k in ("criticalCriteria", "warningCriteria")
            for c in [r["evalCriterias"][k]] if c}
    assert aggs == {"ALL", "ANY", "CUSTOM"}
    assert any(r["evalCriterias"]["warningCriteria"] for r in RULES)
    assert any(not r["enabled"] for r in RULES)
    text = json.dumps(RULES)
    for needle in ("BASELINE_TYPE", "NOT_WITHIN_BASELINE", "WITHIN_BASELINE", "PERCENTAGE_NODES", "ANY_NODE", "METRIC_EXPRESSION"):
        assert needle in text


# ---------- per-rule expectations (headline entity map) -------------------------------------------------------
@pytest.mark.parametrize("rule", RULES, ids=[str(r["id"]) for r in RULES])
def test_holdout_bucket_matches_preregistered_expectation(rule, runs):
    got = runs["headline"]["rules"][str(rule["id"])]["bucket"]
    exp = rule["_expected"]["bucket"]
    if rule["id"] in EXPECTATION_MISSES:
        pre, actual, _ = EXPECTATION_MISSES[rule["id"]]
        assert exp == pre and got == actual
    else:
        assert got == exp


@pytest.mark.parametrize("rule", RULES, ids=[str(r["id"]) for r in RULES])
def test_holdout_decision_matches_preregistered_expectation(rule, runs):
    e, got = rule["_expected"], runs["headline"]["rules"][str(rule["id"])]
    assert got["decision"] == [e["rule"]]
    assert got["disposition"] == [e["disposition"]]
    assert got["analyzer"] == [str(ev.ANALYZER[e["analyzer"]])]


def test_agreement_summary_is_50_of_52_after_fixes(runs):
    a = ev.agreement(runs["headline"]["rules"], RULES)
    assert (a["n"], a["bucket_agree"], a["decision_agree"]) == (52, 50, 52)
    assert {r["id"] for r in a["rows"] if not r["bucket_ok"]} == set(EXPECTATION_MISSES)


def test_untuned_snapshot_is_preserved_and_distinct_from_after_fix():
    snap = json.loads((ROOT / "docs" / "evidence-appd-untuned.json").read_text(encoding="utf-8"))
    h = snap["datasets"]["holdout"]
    assert h["agreement"]["bucket_agree"] == 48 and h["agreement"]["decision_agree"] == 50
    assert h["cases"]["headline"]["counts"]["manual"] == 15 and h["intervals"]["automatic"]["k"] == 37


# ---------- fixes found by the holdout (regression guards) ------------------------------------------------------
def test_regex_bt_pattern_is_never_widened_to_the_whole_application(runs):
    dets = runs["headline"]["rules"]["305"]["detectors"]
    assert dets
    for d in dets:
        assert "UNMAPPED:bt-pattern" in d["query"] and not d["deployable"]


def test_host_cpu_baseline_on_tier_node_hardware_is_adaptive_not_covered(runs):
    r = runs["headline"]["rules"]["328"]
    assert r["disposition"] == ["adaptive"] and r["bucket"] == "needs_edit"


def test_machine_availability_below_one_is_covered_by_builtin(runs):
    assert runs["headline"]["rules"]["329"]["bucket"] == "do_not_migrate"


# ---------- headline numbers and floors ------------------------------------------------------------------------
def test_holdout_headline_counts(runs):
    c = ev.counts(runs["headline"]["rules"])
    assert (c["fully_handled"], c["needs_edit"], c["do_not_migrate"], c["manual"]) == (14, 16, 8, 14)
    assert round(c["automatic_pct"], 1) == 73.1 and round(c["no_human_work_pct"], 1) == 42.3


def test_do_not_migrate_rules_emit_no_detectors(runs):
    for r in runs["headline"]["rules"].values():
        if r["bucket"] == "do_not_migrate":
            assert r["detectors"] == []


def test_manual_rules_emit_no_deployable_detectors(runs):
    for r in runs["headline"]["rules"].values():
        if r["bucket"] == "manual":
            assert not any(d["deployable"] for d in r["detectors"])


# ---------- entity-map sensitivity -----------------------------------------------------------------------------------
def test_sensitivity_complete_map_can_only_improve_fully_handled(runs):
    h, c = (ev.counts(runs[k]["rules"]) for k in ("headline", "complete"))
    assert c["fully_handled"] >= h["fully_handled"] and c["fully_handled"] == 17


def test_sensitivity_suggestions_only_deploys_nothing(runs):
    assert ev.counts(runs["suggested_only"]["rules"])["fully_handled"] == 0
    assert not any(d["deployable"] for r in runs["suggested_only"]["rules"].values() for d in r["detectors"])


def test_sensitivity_empty_map_deploys_nothing_and_maps_no_dashboard_series(runs):
    assert ev.counts(runs["empty"]["rules"])["fully_handled"] == 0
    assert not any(d["deployable"] for r in runs["empty"]["rules"].values() for d in r["detectors"])
    assert runs["empty"]["dashboards"]["mapped"] == 0


def test_sensitivity_empty_map_never_generates_unscoped_detector(runs):
    for rid, r in runs["empty"]["rules"].items():
        for d in r["detectors"]:
            assert "UNMAPPED" in d["query"] or "$" in d["query"], (rid, d["query"])


def test_sensitivity_automatic_outcome_is_invariant_to_the_map(runs):
    # by construction: the map changes whether a detector may deploy, not whether one is generated
    assert len({ev.counts(runs[c]["rules"])["automatic"] for c in ev.CASES}) == 1


def test_sensitivity_no_human_work_is_ordered(runs):
    v = [ev.counts(runs[c]["rules"])["no_human_work"] for c in ("complete", "headline", "suggested_only", "empty")]
    assert v == sorted(v, reverse=True) and v == [25, 22, 8, 8]


def test_sensitivity_empty_equals_suggested_only_for_rule_buckets(runs):
    assert ev.counts(runs["empty"]["rules"]) == ev.counts(runs["suggested_only"]["rules"])


def test_sensitivity_extended_set_matches_documented_table():
    ds = ev.dataset("extended")
    got = {c: ev.counts(ev.evaluate(ds["source"], ev.variant(ds["emap"], c))["rules"]) for c in ev.CASES}
    assert got["headline"]["fully_handled"] == 2 and got["suggested_only"]["fully_handled"] == 0
    assert got["empty"]["needs_edit"] == 8


# ---------- dashboards ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("name", ["dashboard-orders-bt-absolute.json", "dashboard-gateway-jvm-grid.json", "dashboard-estate-overview.json"])
def test_holdout_dashboard_series_mapped_matches_preregistered(name, runs):
    d = json.loads((HOLD / name).read_text(encoding="utf-8"))
    exp = [m for w in d["widgetTemplates"] for m in w["_expected"]["series_mapped"]]
    item = next(i for i in runs["headline"]["dashboards"]["items"] if i["name"] == d["name"])
    assert (item["mapped"], item["total"]) == (sum(exp), len(exp))


def test_holdout_dashboard_totals(runs):
    assert (runs["headline"]["dashboards"]["mapped"], runs["headline"]["dashboards"]["total"]) == (18, 24)
    assert runs["complete"]["dashboards"]["mapped"] == 20


# ---------- statistics ------------------------------------------------------------------------------------------------------
def test_wilson_matches_textbook_values():
    lo, hi = ev.wilson(8, 10)
    assert (round(lo, 1), round(hi, 1)) == (49.0, 94.3)


@pytest.mark.parametrize("k,n", [(0, 10), (10, 10), (1, 52), (38, 52), (27, 67), (5, 15)])
def test_wilson_contains_point_estimate_and_stays_in_range(k, n):
    lo, hi = ev.wilson(k, n)
    assert -1e-9 <= lo <= 100 * k / n <= hi + 1e-9 and hi <= 100 + 1e-9


def test_wilson_zero_n_is_degenerate():
    assert ev.wilson(0, 0) == (0.0, 0.0)


def test_wilson_narrows_with_sample_size():
    a, b = ev.wilson(5, 10), ev.wilson(50, 100)
    assert (b[1] - b[0]) < (a[1] - a[0])


def test_bootstrap_is_deterministic_for_a_seed_and_differs_across_seeds():
    x = [1] * 30 + [0] * 22
    assert ev.bootstrap(x, 2000, 7) == ev.bootstrap(x, 2000, 7)
    assert ev.bootstrap(x, 150, 7) != ev.bootstrap(x, 150, 8)


def test_bootstrap_degenerate_samples_have_zero_width():
    assert ev.bootstrap([1] * 20, 500, 1) == (100.0, 100.0)
    assert ev.bootstrap([0] * 20, 500, 1) == (0.0, 0.0)


def test_bootstrap_brackets_the_point_estimate():
    x = [1] * 38 + [0] * 14
    lo, hi = ev.bootstrap(x, 10000, ev.SEED)
    assert lo < 100 * 38 / 52 < hi


def test_pooled_interval_uses_all_rules_and_the_documented_values():
    rep = ev.build(draws=2000)
    p = rep["pooled"]["headline"]
    assert p["n"] == 67 and p["automatic"]["k"] == 49 and p["no_human_work"]["k"] == 27
    assert rep["datasets"]["holdout"]["n_rules"] + rep["datasets"]["extended"]["n_rules"] == 67
    assert round(p["automatic"]["wilson"][0], 1) == 61.5 and round(p["no_human_work"]["wilson"][1], 1) == 52.3


def test_table_output_mentions_all_sections():
    text = ev.table(ev.build(draws=300))
    for s in ("== extended", "== holdout", "== pooled", "Wilson", "bootstrap", "suggested_only", "empty"):
        assert s in text


def test_cli_json_is_valid_and_has_intervals():
    out = subprocess.run([sys.executable, str(ROOT / "scripts" / "evidence_appd.py"), "--json", "--draws", "200"],
                         capture_output=True, text=True, check=True).stdout
    rep = json.loads(out)
    assert rep["draws"] == 200 and set(rep["datasets"]) == {"extended", "holdout"}
    assert "wilson" in rep["datasets"]["holdout"]["intervals"]["automatic"]
