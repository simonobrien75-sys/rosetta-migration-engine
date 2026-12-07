import pytest

from dtmigrate import promql
from dtmigrate.model import MetricRef


def test_label_filter_selects_specific_entry(rosetta):
    idle = rosetta.lookup("grafana", MetricRef("node_cpu_seconds_total", {"mode": ("=", "idle")}))
    plain = rosetta.lookup("grafana", MetricRef("node_cpu_seconds_total"))
    assert idle.dt_metric_key == "builtin:host.cpu.idle"
    assert plain.dt_metric_key == "builtin:host.cpu.usage" and plain.confidence == "low"


def test_regex_entries_and_grail_names(rosetta):
    e = rosetta.lookup("appd", MetricRef("Overall Application Performance|Average Response Time (ms)"))
    assert e.dt_metric_key == "builtin:service.response.time" and e.conversion == "x*1000"
    mem = rosetta.lookup("grafana", MetricRef("node_memory_MemAvailable_bytes"))
    assert mem.dql_metric == "dt.host.memory.avail.bytes"  # Grail namespace is memory, not mem


@pytest.mark.parametrize("expr", [
    '100 * (1 - avg(rate(node_cpu_seconds_total{mode="idle",instance="$node"}[5m])))',
    '100 - (avg by(instance) (rate(node_cpu_seconds_total{mode="idle"}[5m])) * 100)',
])
def test_expression_patterns_map_cpu_busy(rosetta, expr):
    mq = rosetta.map_query(promql.parse(expr))
    assert mq.expr_match and mq.mapped[0].entry.dql_metric == "dt.host.cpu.usage"
    assert mq.confidence == "high"  # recognised idiom: no arithmetic downgrade


def test_variable_labels_split_and_literal_labels_filter(rosetta):
    mq = rosetta.map_query(promql.parse('node_filesystem_avail_bytes{instance="$node",job="$job",mountpoint="/data",weird="x"}'))
    m = mq.mapped[0]
    assert m.split_by == ["dt.entity.host", "dt.entity.disk"]
    assert m.filters == [("dt.entity.disk", "DISK", "/data")]
    assert m.dropped_labels == ["weird"]  # job is known-droppable, weird is reported


def test_label_scoped_by_metric(rosetta):
    disk = rosetta.map_query(promql.parse('rate(node_disk_read_bytes_total{device=~"sd.*"}[5m])')).mapped[0]
    nic = rosetta.map_query(promql.parse('rate(node_network_receive_bytes_total{device=~"eth.*"}[5m])')).mapped[0]
    assert disk.split_by == ["dt.entity.disk"] and nic.split_by == ["dt.entity.network_interface"]


def test_group_by_maps_to_split(rosetta):
    assert rosetta.map_query(promql.parse("avg by(instance) (node_load5)")).mapped[0].split_by == ["dt.entity.host"]


def test_unmapped_metric_does_not_crash(rosetta):
    mq = rosetta.map_query(promql.parse('sum(acme_checkout_queue_depth{env="prod"})'))
    assert mq.unmapped == ["acme_checkout_queue_depth"] and mq.mapped == []
    assert mq.confidence == "none" and mq.needs_review


def test_arithmetic_downgrades_confidence(rosetta):
    assert rosetta.map_query(promql.parse("node_memory_MemAvailable_bytes * 2")).confidence == "medium"


def test_unit_conversions(rosetta):
    art = rosetta.lookup("appd", MetricRef("Overall Application Performance|Average Response Time (ms)"))
    assert art.convert(800, "ABOVE") == (800000, "ABOVE")                       # ms -> microseconds
    free = rosetta.lookup("opsview", MetricRef("check_mem", {"mode": ("=", "free")}))
    assert free.convert(20, "BELOW") == (80, "ABOVE")                           # free % -> used %, flipped
    mb = rosetta.lookup("opsview", MetricRef("check_disk"))
    assert mb.convert(2, "BELOW") == (2 * 1048576, "BELOW")                     # MB -> bytes
