import json

from conftest import ROOT
from dtmigrate.extract import grafana
from dtmigrate.layout import GRID, classic_bounds, flatten_grafana, overlaps


def test_classic_bounds_snap_to_38px():
    b = classic_bounds(3, 5, 7, 9)
    assert b == {"top": 190, "left": 228, "width": 532, "height": 342}
    assert all(v % GRID == 0 for v in b.values())


def test_flatten_collapsed_rows_pushes_following_panels_down():
    panels = [
        {"type": "row", "title": "A", "collapsed": True, "gridPos": {"x": 0, "y": 0, "w": 24, "h": 1},
         "panels": [{"title": "a1", "gridPos": {"x": 0, "y": 1, "w": 12, "h": 8}},
                    {"title": "a2", "gridPos": {"x": 12, "y": 1, "w": 12, "h": 8}}]},
        {"type": "row", "title": "B", "collapsed": True, "gridPos": {"x": 0, "y": 1, "w": 24, "h": 1}, "panels": []},
        {"title": "b1", "gridPos": {"x": 0, "y": 2, "w": 24, "h": 4}},
    ]
    assert {p["title"]: y for p, y in flatten_grafana(panels)} == {"A": 0, "a1": 1, "a2": 1, "B": 9, "b1": 10}


def test_sample_dashboard_flattens_without_overlap_and_gen3_is_1_to_1(rosetta):
    from dtmigrate.transform import Ownership, dashboards
    raw = json.loads((ROOT / "fixtures/grafana/node-exporter-sample.json").read_text())
    d = grafana.normalise_dashboard(raw)
    assert len(d.panels) == 20 and sum(p.kind == "row" for p in d.panels) == 4
    rects = [(p.x, p.y, 24 if p.kind == "row" else p.w, 1 if p.kind == "row" else p.h) for p in d.panels]
    assert not any(overlaps(a, b) for i, a in enumerate(rects) for b in rects[i + 1:])
    doc = dashboards.transform(d, rosetta, Ownership(None), ["gen3"])[0][0].template
    cpu = next(k for k, t in doc["tiles"].items() if t.get("title") == "CPU Basic")
    assert doc["layouts"][cpu] == {"x": 0, "y": 6 + dashboards.GEN3_HEADER_ROWS, "w": 12, "h": 7}


def test_legacy_rows_layout_upgraded_natively():
    from dtmigrate.extract import grafana
    from dtmigrate.layout import upgrade_rows
    raw = {"title": "legacy", "rows": [
        {"title": "A", "showTitle": True, "height": "250px",
         "panels": [{"id": 1, "type": "graph", "span": 6, "targets": [{"expr": "up"}]},
                    {"id": 2, "type": "singlestat", "span": 8, "targets": [{"expr": "up"}]}]},
        {"title": "B", "collapse": True, "height": 100,
         "panels": [{"id": 1, "type": "graph", "span": 12, "targets": [{"expr": "node_load1"}]}]},
        {"title": "C", "panels": [{"id": 3, "type": "text", "height": "500px"}]}]}
    before = json.dumps(raw)
    panels = upgrade_rows(raw["rows"])
    assert json.dumps(raw) == before                                    # input untouched
    assert [p["type"] for p in panels] == ["row", "graph", "singlestat", "row", "row", "text"]
    assert panels[1]["gridPos"] == {"x": 0, "y": 1, "w": 12, "h": 7}     # 250px -> ceil(250/38)
    assert panels[2]["gridPos"] == {"x": 0, "y": 8, "w": 16, "h": 7}     # wraps: 12 + 16 > 24
    assert panels[3]["collapsed"] and len(panels[3]["panels"]) == 1      # collapsed row keeps its children
    assert panels[5]["gridPos"]["h"] == 14                               # panel height override
    d = grafana.normalise_dashboard(raw)
    assert sum(len(p.queries) for p in d.panels) == 3                   # duplicate ids do not drop panels
    assert len({p.id for p in d.panels}) == len(d.panels)


def test_real_legacy_dashboards_are_original_downloads():
    for name in ("kubernetes-cluster-315.json", "jvm-micrometer-4701.json"):
        p = ROOT / "fixtures" / "real" / "grafana" / name
        if not p.exists():
            continue
        raw = json.loads(p.read_text(encoding="utf-8"))
        assert "rows" in raw and "panels" not in raw and "_dtmigrate_fixture_note" not in raw
