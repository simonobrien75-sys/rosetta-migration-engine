from dtmigrate import promql


def test_rate_with_label_filters():
    q = promql.parse('rate(node_network_receive_bytes_total{instance="$node",device=~"eth.*"}[$__rate_interval])')
    assert [m.name for m in q.metrics] == ["node_network_receive_bytes_total"]
    assert q.metrics[0].labels == {"instance": ("=", "$node"), "device": ("=~", "eth.*")}
    assert q.functions == ["rate"] and q.aggregation is None and not q.has_arithmetic


def test_sum_by_irate():
    q = promql.parse('sum by(instance) (irate(node_cpu_seconds_total{mode="system"}[5m]))')
    assert q.aggregation == "sum" and q.group_by == ["instance"]
    assert q.functions == ["sum", "irate"]
    assert q.metrics[0].labels["mode"] == ("=", "system")


def test_trailing_by_clause_and_nested_aggregation():
    q = promql.parse('count(count(node_cpu_seconds_total{instance="$node"}) by (cpu))')
    assert [m.name for m in q.metrics] == ["node_cpu_seconds_total"]
    assert q.group_by == ["cpu"] and q.aggregation == "count"


def test_arithmetic_and_multiple_metrics():
    q = promql.parse('100 * (1 - node_memory_MemAvailable_bytes{job="n"} / node_memory_MemTotal_bytes{job="n"})')
    assert [m.name for m in q.metrics] == ["node_memory_MemAvailable_bytes", "node_memory_MemTotal_bytes"]
    assert q.has_arithmetic


def test_label_only_selector_and_keywords():
    q = promql.parse('{__name__="node_load1", job="x"} > bool 4 and on(instance) up')
    assert [m.name for m in q.metrics] == ["node_load1", "up"]
    assert q.metrics[0].labels == {"job": ("=", "x")}


def test_bare_metric():
    q = promql.parse("node_load1")
    assert [m.name for m in q.metrics] == ["node_load1"] and not q.has_arithmetic
