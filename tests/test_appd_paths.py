"""AppD metric-path map (rosetta/appd_metric_map.csv): grammar, specificity, relative paths, units."""
import csv

import pytest

from conftest import ROOT
from dtmigrate.appd.paths import MetricMap, compile_pattern, scope_root

MM = MetricMap(ROOT / "rosetta" / "appd_metric_map.csv")


def test_all_rows_compile_and_copy_matches_docs():
    docs = list(csv.DictReader(open(ROOT / "docs" / "appd-metric-map.csv", encoding="utf-8")))
    assert len(MM.rows) == len(docs) == 57
    assert [r.pattern for r in MM.rows] == [d["source_path_pattern"] for d in docs]
    for r in MM.rows:
        assert r.regex.pattern.startswith("^")
    # the only deliberate deviation from the docs copy: backend ART uses the DB service's timeseries
    changed = [r.pattern for r, d in zip(MM.rows, docs) if r.dql != d["dql_template"]]
    assert changed == ["Backends|Discovered backend call - {backend}|Average Response Time (ms)"]


def test_full_bt_path_binds_tier_and_bt():
    row, b = MM.match("Business Transaction Performance|Business Transactions|Checkout|Checkout|Calls per Minute")
    assert row.grail == "dt.service.request.count" and b == {"tier": "Checkout", "bt": "Checkout"}


def test_relative_hardware_path_matches_star_row():
    row, b = MM.match("Hardware Resources|CPU|%Busy")
    assert row.pattern == "*|Hardware Resources|CPU|%Busy" and row.confidence == "exact" and b == {}


def test_star_prefix_binds_tier_and_node():
    row, b = MM.match("Application Infrastructure Performance|Checkout|Individual Nodes|checkout-node-01|JVM|Threads|"
                      "Current No. of Threads")
    assert row.grail == "dt.runtime.jvm.threads.count" and b == {"tier": "Checkout", "node": "checkout-node-01"}


def test_relative_bt_path_resolves_via_scope_root():
    assert MM.match("Average Response Time (ms)") is None          # the G1 bug: relative leaf alone never maps
    assert scope_root("BUSINESS_TRANSACTION_PERFORMANCE", "Average Response Time (ms)") == \
        "Business Transaction Performance|Business Transactions|{tier}|{bt}|Average Response Time (ms)"
    row, b, used = MM.resolve("Average Response Time (ms)", "BUSINESS_TRANSACTION_PERFORMANCE")
    assert row.level == "bt" and b == {} and used.startswith("Business Transaction Performance|")
    assert MM.resolve("Calls per Minute", "TIER_NODE_TRANSACTION_PERFORMANCE")[0].level == "tier"
    assert MM.resolve("Average Response Time (ms)", "BACKENDS")[0].level == "backend"


def test_specificity_most_specific_first():
    # the OAP|{tier}|Individual Nodes|{node}| row must not shadow the plain tier row, and vice versa
    assert MM.match("Overall Application Performance|Web|Calls per Minute")[0].level == "tier"
    assert MM.match("Overall Application Performance|Calls per Minute")[0].level == "app"
    assert MM.match("Overall Application Performance|Web|Individual Nodes|n1|Average Response Time (ms)")[0].level == "node"


def test_multi_segment_catch_all_and_unknown():
    row, b = MM.match("Application Infrastructure Performance|Checkout|Custom Metrics|Queue|Depth")
    assert row.pattern == "*|Custom Metrics|{path}" and b["path"] == "Queue|Depth" and not row.dql
    assert MM.match("Totally|Unknown|Path") is None
    assert MM.resolve("Nope", "BUSINESS_TRANSACTION_PERFORMANCE") is None


@pytest.mark.parametrize("pattern,value,expected", [
    ("Business Transaction Performance|Business Transactions|{tier}|{bt}|Average Response Time (ms)", 2000, 2000000),
    ("*|Hardware Resources|Memory|Free (MB)", 2, 2 * 1048576),
    ("*|Hardware Resources|Disks|{disk}|KB read/sec", 10, 10240),
    ("*|Hardware Resources|CPU|%Busy", 90, 90),
])
def test_unit_conversion(pattern, value, expected):
    row = next(r for r in MM.rows if r.pattern == pattern)
    assert row.convert(value) == expected


def test_compile_pattern_names():
    rx, names = compile_pattern("Backends|Discovered backend call - {backend}|Calls per Minute")
    assert names == ("backend",)
    assert rx.match("Backends|Discovered backend call - ORDERSDB-Oracle DB-x|Calls per Minute")["backend"] == \
        "ORDERSDB-Oracle DB-x"
