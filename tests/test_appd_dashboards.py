"""AppD custom dashboards (servlet export) -> Gen3: grid maths, series resolution, tiles, honesty."""
import json

import pytest

from conftest import ROOT
from dtmigrate.appd.entities import EntityMap
from dtmigrate.appd.paths import MetricMap
from dtmigrate.appd.scope import Resolver
from dtmigrate.extract import appd
from dtmigrate.layout import overlaps
from dtmigrate.rosetta import Rosetta
from dtmigrate.transform import Ownership, appd_dash, dashboards
from dtmigrate.validate import check_gen3

EXT = ROOT / "fixtures" / "appd-extended"
NAMES = ["dashboard-checkout-bt-absolute.json", "dashboard-jvm-tier-grid.json"]


def _raw(name):
    return json.loads((EXT / name).read_text(encoding="utf-8"))


def _convert(name, emap=None):
    d = appd.normalise_dashboard(_raw(name))
    emap = emap or EntityMap.load(EXT / "appd_entity_map.example.csv")
    appd_dash.resolve_dashboard(d, MetricMap(), Resolver(emap, appd.load_extras_files(EXT).inventory))
    outs, item = dashboards.transform(d, Rosetta(ROOT / "rosetta"), Ownership(None), ["gen3"])
    return d, outs[0].template, item


@pytest.mark.parametrize("name", NAMES)
def test_layout_matches_expected(name):
    raw = _raw(name)
    d, doc, _ = _convert(name)
    for n, w in enumerate(raw["widgetTemplates"], 1):
        exp = (w.get("_expected") or {}).get("layout") or {}
        lay = doc["layouts"][str(n)]
        for k, v in exp.items():
            assert lay[k] == v, (w.get("title"), k, lay)
    rects = list(doc["layouts"].values())
    assert not any(overlaps((a["x"], a["y"], a["w"], a["h"]), (b["x"], b["y"], b["w"], b["h"]))
                   for i, a in enumerate(rects) for b in rects[i + 1:])
    assert check_gen3(json.loads(json.dumps(doc).replace("{{ .name }}", "x"))) == []


@pytest.mark.parametrize("name", NAMES)
def test_tile_types_and_visualisations(name):
    raw = _raw(name)
    _, doc, _ = _convert(name)
    for n, w in enumerate(raw["widgetTemplates"], 1):
        exp, tile = w.get("_expected") or {}, doc["tiles"][str(n)]
        if exp.get("tile") == "markdown":
            assert tile["type"] == "markdown", w.get("title")
        elif exp.get("tile") == "data" and tile["type"] == "data":
            assert tile["visualization"] == exp["visualization"], w.get("title")


def test_checkout_dashboard_series():
    _, doc, item = _convert("dashboard-checkout-bt-absolute.json")
    t = doc["tiles"]
    assert 'endpoint.name, array("POST /shop/checkout")' in t["2"]["query"]          # bt:Checkout via entity map
    assert t["3"]["query"].endswith("| fieldsAdd value = value[] / 1000")            # us -> ms for display
    assert "l = sum(dt.service.request.failure_count, rate:1m), r = sum(dt.service.request.count, rate:1m)" in \
        t["4"]["query"] and "value = l[] / r[]" in t["4"]["query"]                    # Boolean expression
    assert t["5"]["query"].startswith("fetch dt.davis.problems")                      # health list
    assert t["6"]["type"] == "markdown"            # Payment Authorize is not in the example map -> no partial tile
    assert "by:{dt.entity.service}" in t["7"]["query"] and "arrayAvg" in t["7"]["query"]   # pie, AllEntities
    assert "SERVICE-00000000000000C6" in t["8"]["query"]                              # backend -> DB service
    assert "ADQL" in t["9"]["content"] and "SELECT" in t["9"]["content"]
    review = " ".join(item["review"])
    assert "ADQL" in review and "flow map" in review
    # honest counting: every series is exactly one of exact/approximate/unconvertible, reasons when not exact
    assert item["exact"] + item["approximate"] + item["unconvertible"] == item["total"] == 6
    assert all(q["reasons"] for q in item["queries"] if q["status"] != "exact")


def test_template_dashboard_uses_variables():
    _, doc, item = _convert("dashboard-jvm-tier-grid.json")
    assert {v["key"] for v in doc["variables"]} == {"pgi", "host"}
    q = {k: t.get("query", "") for k, t in doc["tiles"].items()}
    assert "in(dt.entity.process_group_instance, array($pgi))" in q["1"]
    assert "in(dt.entity.host, array($host))" in q["4"]
    assert "by:{dt.entity.disk}" in q["7"] and "filter disk" not in q["7"]           # Volumes|*| -> all disks
    assert doc["tiles"]["6"]["type"] == "markdown" and "wiki.example.com" in doc["tiles"]["6"]["content"]
    assert item["unconvertible"] == 0 and item["total"] == 6


def test_unmapped_entities_give_placeholders_not_unscoped_queries():
    _, doc, item = _convert("dashboard-checkout-bt-absolute.json", EntityMap())
    for t in doc["tiles"].values():
        assert "UNMAPPED" not in t.get("query", "")
    assert item["unconvertible"] >= 4
