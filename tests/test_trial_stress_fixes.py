"""Regression tests for defects found by the trial-tenant stress test (2026-11-03, docs/trial-stress-results.md)."""
from pathlib import Path

import pytest

from dtmigrate import promql as P
from dtmigrate.model import Query
from dtmigrate.rosetta import Rosetta
from dtmigrate.transform.translate import MAX_METRIC_KEYS, regex_pred, render_dql, translate

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def otel():
    return Rosetta(ROOT / "rosetta", "otel")


def q(expr, r):
    t = translate(Query("grafana", expr, ast=P.parse_ast(expr)), r)
    return t, (render_dql([("A", t.ts)]) if t.ok else None)


@pytest.mark.parametrize("pattern,expected", [
    ("user|system", 'in(mode, array("user", "system"))'),
    ("veth.*", 'startsWith(mode, "veth")'),
    (".*docker.*", 'contains(mode, "docker")'),
    ("lo|veth.*", '(mode == "lo" or startsWith(mode, "veth"))'),
    (r"a\.b", 'mode == "a.b"'),
    ("5..", None), ("(x|y)", None), ("[0-9]+", None), (".*", None), ("", None),
])
def test_regex_pred(pattern, expected):
    assert regex_pred("mode", pattern) == expected


def test_negative_filter_is_applied(otel):
    # trial: `mode!="idle"` was dropped, so the tile silently included idle CPU
    t, dql = q('sum by (mode) (rate(node_cpu_seconds_total{mode!="idle"}[5m]))', otel)
    assert t.ok and 'mode != "idle"' in dql


def test_regex_filter_is_applied(otel):
    t, dql = q('sum(rate(node_cpu_seconds_total{mode=~"user|system"}[5m]))', otel)
    assert t.ok and 'in(mode, array("user", "system"))' in dql


def test_negative_regex_filter_is_applied(otel):
    t, dql = q('rate(node_network_receive_bytes_total{device!~"lo|veth.*"}[5m])', otel)
    assert t.ok and 'not((device == "lo" or startsWith(device, "veth")))' in dql


def test_untranslatable_filter_goes_to_review(otel):
    t, _ = q('sum(rate(node_cpu_seconds_total{mode=~"us.r"}[5m]))', otel)
    assert t.confidence == "low" and any("not applied" in r for r in t.reasons)


def test_histogram_quantile_otel_is_review(otel):
    t, dql = q("histogram_quantile(0.95, sum by (le) (rate(http_server_request_duration_seconds_bucket[5m])))", otel)
    assert not t.ok and dql is None


def test_more_than_ten_metric_keys_is_review(otel):
    from dtmigrate.extract import grafana
    from dtmigrate.transform import Ownership, dashboards
    names = ["node_load1", "node_load5", "node_load15", "node_boot_time_seconds", "node_memory_MemTotal_bytes",
             "node_memory_MemAvailable_bytes", "node_filesystem_size_bytes", "node_filesystem_avail_bytes",
             "node_memory_Buffers_bytes", "node_memory_Cached_bytes", "node_memory_SwapFree_bytes"]
    assert len(names) > MAX_METRIC_KEYS
    raw = {"uid": "k", "title": "keys", "panels": [{"id": 1, "type": "timeseries", "title": "many",
           "gridPos": {"h": 8, "w": 12, "x": 0, "y": 0},
           "targets": [{"refId": chr(65 + i), "expr": n} for i, n in enumerate(names)]}]}
    d = grafana.normalise_dashboard(raw)
    _, item = dashboards.transform(d, otel, Ownership(None), ["gen3"])
    assert item["mapped"] == 0 and any("more than 10 metric keys" in r for r in item["review"])


def test_aliases_with_spaces_are_backticked(otel):
    from dtmigrate.transform.translate import render_dql
    t1, _ = q("rate(node_pressure_cpu_waiting_seconds_total[5m])", otel)
    t2, _ = q("rate(node_pressure_io_stalled_seconds_total[5m])", otel)
    dql = render_dql([("CPU some", t1.ts), ("I/O full", t2.ts)])
    assert "`CPU some` = " in dql and "`I/O full` = " in dql


# ---- differential test vs a real Prometheus (2026-11-03, docs/differential-results.md) ----
def q_legend(expr, r, legend):
    t = translate(Query("grafana", expr, ast=P.parse_ast(expr), legend=legend), r)
    return t, (render_dql([("A", t.ts)]) if t.ok else None)


def test_gauge_sum_uses_rollup_avg(otel):
    # sum(gauge) in DQL also summed every sample in the bucket: 4x too high at a 15 s scrape
    _, dql = q("sum by (mountpoint) (node_filesystem_size_bytes)", otel)
    assert "sum(node_filesystem_size_bytes, rollup:avg)" in dql


def test_counter_avg_uses_rollup_sum(otel):
    # avg(counter, rate:1s) averaged samples (0.75) instead of series (3.0)
    _, dql = q('avg(rate(node_cpu_seconds_total{mode="idle"}[5m]))', otel)
    assert "avg(node_cpu_seconds_total, rate:1s, rollup:sum)" in dql


def test_counter_sum_has_no_rollup(otel):
    _, dql = q("sum(rate(node_network_receive_bytes_total[5m]))", otel)
    assert "rollup" not in dql


def test_comparison_filter_goes_to_review(otel):
    t, _ = q("node_load1 > 4", otel)
    assert t.confidence == "low"


def test_unaggregated_series_split_by_legend(otel):
    _, dql = q_legend("rate(node_disk_io_time_seconds_total[5m]) * 100", otel, "{{device}}")
    assert "by:{device}" in dql


def test_regex_anchors_are_redundant():
    assert regex_pred("name", "^k8s_.*") == 'startsWith(name, "k8s_")'


def test_sum_without_goes_to_review(otel):
    t, _ = q("sum without (cpu) (rate(node_cpu_seconds_total[5m]))", otel)
    assert t.confidence == "low"


def test_unaggregated_without_legend_goes_to_review(otel):
    t, _ = q('rate(node_cpu_seconds_total{mode="user"}[1m])', otel)
    assert t.confidence == "low"


def test_each_source_query_gets_its_own_command(otel):
    # one missing metric in a combined `timeseries {A, B}` blanked every line of the tile
    t1, _ = q("max(kubelet_volume_stats_used_bytes)", otel)
    t2, _ = q("max(kubelet_volume_stats_capacity_bytes)", otel)
    dql = render_dql([("A", t1.ts), ("B", t2.ts)])
    assert dql.count("timeseries") == 2 and "| append [" in dql


# ---- vulnerability assessment 2026-11-03 (docs/security-assessment.md) ----
def test_label_value_cannot_inject_dql(otel):
    t, dql = q('sum(rate(node_cpu_seconds_total{mode="idle\\" or true or \\""}[5m]))', otel)
    assert t.ok and 'mode == "idle\\" or true or \\""' in dql      # quote escaped: one literal value


def test_source_text_cannot_run_monaco_templates():
    from dtmigrate.transform import Output
    o = Output("p", "f", "id", "n", {"title": 'Evil {{ end }} {{ printf "x" }} {{.owner}}', "v": "@@threshold@@",
                                     "own": "{{ .owner }}"}, {})
    text = o.template_text()
    assert "{{ end }}" not in text and "{{ printf" not in text and "{{.owner}}" not in text
    assert "{{ .threshold }}" in text and '"own": "{{ .owner }}"' in text     # the tool's own references stay live


def test_appd_names_are_quoted():
    from dtmigrate.appd.match import q as mq
    from dtmigrate.transform.appd_routing import _q
    assert mq('a"b') == '"a\\"b"' and _q('x"y') == '"x\\"y"'


@pytest.mark.parametrize("expr", ["(" * 5000 + "node_load1" + ")" * 5000, " + ".join(["node_load1"] * 20000),
                                  "node_load1" + " " * 200_000])
def test_hostile_size_does_not_crash(otel, expr):
    from dtmigrate import promql
    query = promql.parse(expr)                       # must not raise
    t = translate(query, otel) if query.ast is not None else None
    assert query.parse_error or (t is not None and t.status in ("unconvertible", "exact", "approximate"))
