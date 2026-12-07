"""PromQL idioms -> DQL: one test per idiom, plus the honesty rules (exact / approximate / unconvertible)."""
import pytest

from dtmigrate import promql, report
from dtmigrate.model import Dashboard, Panel, Variable
from dtmigrate.transform import Ownership, dashboards
from dtmigrate.transform.queries import APPROX, EXACT, UNCONV, render_dql, translate

HOST = {"node": "dt.entity.host"}


def tr(rosetta, expr, variables=HOST):
    t = translate(promql.parse(expr), rosetta, variables)
    return t, (render_dql([("A", t.ts)]) if t.ok else None)


# ---------- parser -------------------------------------------------------------------------
def test_parser_precedence_unary_and_power():
    ast = promql.parse("-2^2 + a * b").ast
    assert isinstance(ast, promql.Bin) and ast.op == "+"
    assert isinstance(ast.lhs, promql.Neg) and ast.lhs.expr.op == "^"   # -(2^2)
    assert ast.rhs.op == "*"


def test_parser_offset_subquery_and_matching():
    q = promql.parse('rate(x{a="b"}[5m] offset 1h) / on(instance) group_left(node) max_over_time(y[1h:5m])')
    assert q.ast.lhs.args[0].offset == "1h" and q.ast.on == ["instance"] and q.ast.group == "left"
    assert isinstance(q.ast.rhs.args[0], promql.Subquery)


def test_parser_grafana_variables_and_suffix_grouping():
    q = promql.parse('sum(rate(m{i=~"^$Node$"}[$__rate_interval])) by (pod) > $thr')
    assert q.ast.lhs.grouping == ["pod"] and q.ast.lhs.expr.args[0].range == "$__rate_interval"
    assert isinstance(q.ast.rhs, promql.Var) and not q.parse_error


def test_unparsable_falls_back_and_is_unconvertible(rosetta):
    q = promql.parse("sum(rate(node_load1[5m]")
    assert q.parse_error and q.metrics[0].name == "node_load1"
    assert translate(q, rosetta).status == UNCONV


# ---------- idioms -------------------------------------------------------------------------
def test_plain_gauge_with_documented_identical_mapping_is_exact(rosetta):
    t, q = tr(rosetta, 'node_memory_MemAvailable_bytes{instance="$node",job="$job"}')
    assert t.status == EXACT and not t.reasons
    assert q.splitlines()[0] == "timeseries avg(dt.host.memory.avail.bytes), by:{dt.entity.host}"
    assert "| filter in(dt.entity.host.name, array($node))" in q


def test_rate_of_counter_maps_to_per_second_gauge(rosetta):
    t, q = tr(rosetta, 'rate(node_disk_read_bytes_total{instance="$node"}[5m])')
    assert t.status == APPROX and any("rate() window" in r for r in t.reasons)
    assert q.startswith("timeseries avg(dt.host.disk.bytes_read), by:{dt.entity.host, dt.entity.disk}")


def test_rate_of_count_metric_uses_dql_rate(rosetta):
    t, q = tr(rosetta, 'sum(rate(http_server_requests_seconds_count[1m]))')
    assert t.ok and q == "timeseries sum(dt.service.request.count, rate:1s)"


def test_counter_without_rate_is_unconvertible(rosetta):
    t, _ = tr(rosetta, "node_network_receive_bytes_total")
    assert t.status == UNCONV and "without rate()" in t.reasons[0]


def test_aggregation_by_and_without(rosetta):
    _, by = tr(rosetta, 'max(rate(node_disk_written_bytes_total{instance="$node"}[5m])) by (instance)')
    assert by.startswith("timeseries max(dt.host.disk.bytes_written), by:{dt.entity.host}")
    _, without = tr(rosetta, 'avg without (device) (rate(node_disk_written_bytes_total{instance="$node"}[5m]))')
    assert "by:{dt.entity.host}" in without and "dt.entity.disk" not in without


def test_sum_of_gauge_is_flagged(rosetta):
    t, q = tr(rosetta, "sum(container_memory_working_set_bytes) by (namespace)")
    assert t.status == APPROX and any("DQL sum also adds samples" in r for r in t.reasons)
    assert q == "timeseries sum(dt.kubernetes.container.memory_working_set), by:{k8s.namespace.name}"


def test_unmappable_grouping_label_is_unconvertible(rosetta):
    t, _ = tr(rosetta, "sum(container_memory_working_set_bytes) by (image)")
    assert t.status == UNCONV and "grouping label `image`" in t.reasons[0]


def test_scalar_arithmetic_is_folded_with_unit_conversion(rosetta):
    # rate(idle) is a 0..1 ratio, dt.host.cpu.idle is %: /100 and *100 cancel exactly
    _, q = tr(rosetta, 'avg(rate(node_cpu_seconds_total{mode="idle",instance="$node"}[5m])) * 100')
    assert q.splitlines()[0] == "timeseries avg(dt.host.cpu.idle), by:{dt.entity.host}" and "fieldsAdd A" not in q
    _, kib = tr(rosetta, 'node_memory_MemAvailable_bytes{instance="$node"} / 1024')
    assert "| fieldsAdd A = A_1[] / 1024" in kib


def test_busy_cpu_idiom(rosetta):
    t, q = tr(rosetta, '100 * (1 - avg(rate(node_cpu_seconds_total{mode="idle",instance="$node"}[5m])))')
    assert t.ok and "| fieldsAdd A = 100 - A_1[]" in q and "avg(dt.host.cpu.idle)" in q


def test_binary_arithmetic_between_two_selectors(rosetta):
    t, q = tr(rosetta, 'node_memory_SwapTotal_bytes{instance="$node"} - node_memory_SwapFree_bytes{instance="$node"}')
    assert t.ok and t.confidence == "low"           # swap.total is a guessed Grail key
    assert q.startswith("timeseries {A_1 = avg(dt.host.memory.swap.total), A_2 = avg(dt.host.memory.swap.avail)}")
    assert "| fieldsAdd A = A_1[] - A_2[]" in q and "| fieldsRemove A_1, A_2" in q


def test_binary_with_different_dimensions_is_unconvertible(rosetta):
    t, _ = tr(rosetta, "rate(node_disk_read_bytes_total[5m]) / node_load1")
    assert t.status == UNCONV and "different Dynatrace dimensions" in t.reasons[0]


@pytest.mark.parametrize("expr", [
    '100 * (1 - node_memory_MemAvailable_bytes{instance="$node"} / node_memory_MemTotal_bytes{instance="$node"})',
    '(node_memory_MemTotal_bytes{instance="$node"} - node_memory_MemAvailable_bytes{instance="$node"})'
    ' / node_memory_MemTotal_bytes{instance="$node"} * 100',
    '100 - node_memory_MemAvailable_bytes{instance="$node"} * 100 / node_memory_MemTotal_bytes{instance="$node"}',
])
def test_used_equals_total_minus_free_ratio_maps_to_used_percent(rosetta, expr):
    t, q = tr(rosetta, expr)
    assert t.ok and any("recognised idiom" in r for r in t.reasons)
    assert q.splitlines()[0] == "timeseries avg(dt.host.memory.usage), by:{dt.entity.host}"


def test_filesystem_ratio_idioms_keep_the_scale(rosetta):
    _, used = tr(rosetta, '100 - ((node_filesystem_avail_bytes{mountpoint="/"} * 100) / node_filesystem_size_bytes{mountpoint="/"})')
    assert used.startswith("timeseries avg(dt.host.disk.used.percent)") and '| filter dt.entity.disk.name == "/"' in used
    _, free = tr(rosetta, 'node_filesystem_avail_bytes{mountpoint="/"} / node_filesystem_size_bytes{mountpoint="/"}')
    assert "avg(dt.host.disk.free)" in free and "| fieldsAdd A = A_1[] / 100" in free   # fraction, not %


def test_ratio_of_sums_becomes_average_of_percent(rosetta):
    t, q = tr(rosetta, '(sum(node_memory_MemTotal_bytes{instance=~"$node"} - node_memory_MemAvailable_bytes{instance=~"$node"})'
                       ' / sum(node_memory_MemTotal_bytes{instance=~"$node"}))*100')
    assert t.ok and "avg(dt.host.memory.usage)" in q and any("sum() of a ratio" in r for r in t.reasons)


def test_sum_over_cpus_divided_by_cpu_count_is_an_average(rosetta):
    t, q = tr(rosetta, 'sum(rate(node_cpu_seconds_total{mode="user",instance="$node"}[5m]))'
                       ' / scalar(count(count(node_cpu_seconds_total{instance="$node"}) by (cpu)))')
    assert t.ok and "avg(dt.host.cpu.user)" in q and "A_1[] / 100" in q


def test_cpu_count_alone_is_unconvertible(rosetta):
    t, _ = tr(rosetta, 'count(count(node_cpu_seconds_total{instance="$node"}) by (cpu))')
    assert t.status == UNCONV and "count()" in t.reasons[0]


def test_histogram_quantile_maps_to_percentile(rosetta):
    t, q = tr(rosetta, "histogram_quantile(0.95, sum(rate(http_server_requests_seconds_bucket[5m])) by (le))")
    assert t.ok and t.confidence == "low"
    assert q.startswith("timeseries A_1 = percentile(dt.service.request.response_time, 95)")
    assert "A_1[] / 1000000" in q                    # microseconds back to seconds


def test_histogram_quantile_without_le_is_unconvertible(rosetta):
    t, _ = tr(rosetta, "histogram_quantile(0.9, sum(rate(http_server_requests_seconds_bucket[5m])) by (uri))")
    assert t.status == UNCONV


def test_summary_sum_over_count_is_an_average(rosetta):
    t, q = tr(rosetta, "sum(rate(http_server_requests_seconds_sum[1m])) / sum(rate(http_server_requests_seconds_count[1m]))")
    assert t.ok and "avg(dt.service.request.response_time)" in q


def test_offset_becomes_shift(rosetta):
    t, q = tr(rosetta, 'node_load1{instance="$node"} offset 1d')
    assert t.ok and ", shift:-1d" in q.splitlines()[0]


def test_increase_with_fixed_window_scales_the_rate(rosetta):
    _, q = tr(rosetta, 'increase(node_network_receive_bytes_total{instance="$node"}[1h])')
    assert "A_1[] * 3600" in q


def test_comparison_filter_is_approximate_and_bool_is_not(rosetta):
    t, _ = tr(rosetta, 'node_load1{instance="$node"} > 4')
    assert t.status == APPROX and any("comparison filter" in r for r in t.reasons)
    assert tr(rosetta, "node_load1 > bool 4")[0].status == UNCONV


def test_label_policies(rosetta):
    assert tr(rosetta, 'node_load1{weird="x"}')[0].status == UNCONV                   # unknown literal selection
    t, _ = tr(rosetta, 'node_load1{weird="$v"}')
    assert t.status == APPROX and any("weird" in r for r in t.reasons)                # unknown variable: dropped
    t, q = tr(rosetta, 'sum(container_memory_working_set_bytes{container!="",container!="POD",node=~"^$Node$"})',
              {"Node": "k8s.node.name"})
    assert ", filter:{in(k8s.node.name, array($Node))}" in q                          # string dim filter
    assert not any("container" in r for r in t.reasons)                               # cAdvisor dedupe is silent


def test_guessed_grail_key_is_low_confidence(rosetta):
    t, _ = tr(rosetta, 'avg(rate(node_cpu_seconds_total{mode="steal",instance="$node"}[5m]))')
    assert t.ok and t.confidence == "low" and any("UNVERIFIED" in r for r in t.reasons)


def test_mode_without_dynatrace_metric_is_unconvertible(rosetta):
    t, _ = tr(rosetta, 'avg(rate(node_cpu_seconds_total{mode="softirq"}[5m]))')
    assert t.status == UNCONV and "no Dynatrace metric" in t.reasons[0]


# ---------- dashboards and report ----------------------------------------------------------
def test_panel_with_mixed_queries_and_report_split(rosetta):
    p = Panel("1", "Mixed", "timeseries", 0, 0, 12, 8, [
        promql.parse('node_memory_MemAvailable_bytes{instance="$node"}', "A"),
        promql.parse('rate(node_disk_read_bytes_total{instance="$node"}[5m])', "B"),
        promql.parse('rate(node_netstat_Tcp_InSegs{instance="$node"}[5m])', "C")])
    d = Dashboard("grafana", "u", "Mixed", panels=[p], variables=[Variable("node", "instance")])
    outs, item = dashboards.transform(d, rosetta, Ownership(None), ["gen3"])
    q = outs[0].template["tiles"]["1"]["query"]
    assert "A = avg(dt.host.memory.avail.bytes)" in q and "| append [timeseries B = avg(dt.host.disk.bytes_read)" in q
    assert (item["exact"], item["approximate"], item["unconvertible"]) == (1, 1, 1) and item["mapped"] == 2
    assert any("unconvertible" in r and "node_netstat_Tcp_InSegs" in r for r in item["review"])
    rep = report.build([{**item, "targets": []}], {})
    s = rep["summary"]
    assert (s["exact_pct"], s["approximate_pct"], s["unconvertible_pct"]) == (33.3, 33.3, 33.3)
    md = report.markdown(rep)
    assert "- Exact: 1 (33.3%)" in md and "## Top unconvertible patterns" in md and "`node_netstat_*`" in md
