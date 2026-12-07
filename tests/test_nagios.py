import pytest

from dtmigrate import nagios
from dtmigrate.extract.opsview import normalise_check


def test_parse_args_short_and_long_flags():
    assert nagios.parse_args("-w 20% -c 10% -p /") == {"-w": "20%", "-c": "10%", "-p": "/"}
    assert nagios.parse_args("--warning=15% --critical=5% --path=/var") == {"-w": "15%", "-c": "5%", "-p": "/var"}
    assert nagios.parse_args('-H shop.example.com -u "/health check" -w 2')["-u"] == "/health check"
    assert nagios.parse_args("-f -w 20")["-f"] == ""


@pytest.mark.parametrize("spec,value,cond", [
    ("20%", 20.0, ""), ("10", 10.0, ""), ("10:", 10.0, "BELOW"), ("~:10", 10.0, "ABOVE"), ("5,4,3", 5.0, ""),
])
def test_parse_range(spec, value, cond):
    v, c, _ = nagios.parse_range(spec)
    assert (v, c) == (value, cond)


def test_inside_range_is_flagged():
    _, _, notes = nagios.parse_range("@10:20")
    assert notes and "inside-range" in notes[0]


def test_opsview_disk_check_to_alert():
    [a] = normalise_check({"id": 2, "name": "Disk: /", "plugin": {"name": "check_disk"}, "args": "-w 20% -c 10% -p /"}, {})
    assert a.query.metrics[0].labels == {"mountpoint": ("=", "/"), "threshold_unit": ("=", "%")}
    assert [(t.level, t.value) for t in a.thresholds] == [("warning", 20.0), ("critical", 10.0)]


def test_check_load_triplets_become_one_alert_per_period():
    alerts = normalise_check({"id": 1, "name": "Load", "plugin": {"name": "check_load"}, "args": "-w 5,4,3 -c 10,8,6"}, {})
    assert [a.query.metrics[0].labels["period"][1] for a in alerts] == ["1m", "5m", "15m"]
    assert [[t.value for t in a.thresholds] for a in alerts] == [[5, 10], [4, 8], [3, 6]]
