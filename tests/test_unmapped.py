from dtmigrate import promql
from dtmigrate.model import Alert, Dashboard, MetricRef, Panel, Query, Threshold
from dtmigrate.transform import REVIEW_TAG, Ownership, alerts, dashboards
from dtmigrate.validate import render


def test_unmapped_panel_becomes_review_placeholder(rosetta):
    d = Dashboard("grafana", "u1", "Custom", panels=[
        Panel("1", "Queue", "stat", 0, 0, 6, 4, [promql.parse("sum(acme_queue_depth)")])])
    outs, item = dashboards.transform(d, rosetta, Ownership(None), ["gen3", "classic"])
    gen3 = next(o for o in outs if o.folder == "documents").template
    classic = next(o for o in outs if o.folder == "dashboards").template
    assert gen3["tiles"]["1"]["type"] == "markdown" and REVIEW_TAG in gen3["tiles"]["1"]["content"]
    assert classic["tiles"][0]["tileType"] == "MARKDOWN" and REVIEW_TAG in classic["dashboardMetadata"]["tags"]
    assert item["mapped"] == 0 and item["review"]


def test_unmapped_alert_is_written_but_skipped(rosetta):
    a = Alert("grafana", "x", "Queue backlog", promql.parse("acme_queue_depth"), [Threshold("critical", 100, "ABOVE")])
    for fmt in ("davis", "legacy"):
        outs, item = alerts.transform(a, rosetta, Ownership(None), fmt)
        assert len(outs) == 1 and outs[0].skip and outs[0].template["enabled"] is False
        assert outs[0].name.startswith(f"[{REVIEW_TAG}]")
        assert not item["deployable"] and any("unmapped" in r for r in item["review"])


def _appd_alert(levels):
    q = Query("appd", "art", metrics=[MetricRef("Overall Application Performance|Average Response Time (ms)")])
    return Alert("appd", "1", "ART", q, [Threshold(lvl, v, "ABOVE") for lvl, v in levels])


def test_davis_detector_shape_and_severity_split(rosetta):
    outs, _ = alerts.transform(_appd_alert([("warning", 800), ("critical", 1500)]), rosetta, Ownership(None))
    assert [o.parameters["threshold"] for o in outs] == [800000, 1500000]  # ms -> microseconds
    det = outs[0].template
    inputs = {i["key"]: i["value"] for i in det["analyzer"]["input"]}
    assert inputs["query"].startswith("timeseries avg(dt.service.request.response_time)")
    assert all(isinstance(v, str) for v in inputs.values())
    types = [{p["key"]: p["value"] for p in o.template["eventTemplate"]["properties"]}["event.type"] for o in outs]
    assert types == ["CUSTOM_ALERT", "ERROR_EVENT"]


def test_legacy_metric_event_format(rosetta):
    outs, _ = alerts.transform(_appd_alert([("critical", 1500)]), rosetta, Ownership(None), "legacy")
    t = outs[0].template
    assert t["queryDefinition"]["metricSelector"].startswith("builtin:service.response.time")
    assert t["eventTemplate"]["eventType"] == "ERROR" and outs[0].folder == "metric-events"
    assert '"threshold": {{ .threshold }}' in outs[0].template_text()


def test_metric_without_grail_name_is_skipped_for_davis(rosetta):
    a = Alert("grafana", "t", "Mem total", promql.parse("node_memory_MemTotal_bytes"), [Threshold("critical", 1, "ABOVE")])
    outs, item = alerts.transform(a, rosetta, Ownership(None), "davis")
    assert outs[0].skip and any("no Grail metric" in r for r in item["review"])


def test_management_zones_off_by_default(rosetta):
    a = _appd_alert([("critical", 1)])
    own = Ownership(None)
    own.cfg = {"management_zones": {"unassigned": "MZ-X"}}
    text = alerts.transform(a, rosetta, own)[0][0].template_text()
    assert "MZ-X" not in text and "dt.owner" in text
    own.use_mz = True
    assert "MZ-X" in alerts.transform(a, rosetta, own)[0][0].template_text()


def test_render_substitutes_monaco_parameters():
    assert render('{"a": "{{ .name }}", "t": {{ .threshold }}}', 'x"y', {"threshold": 4.5}) == '{"a": "x\\"y", "t": 4.5}'
