"""End-to-end coverage floors on real community dashboards (fixtures/real/grafana, see docs/coverage-findings.md).

The floors are the levels achieved when they were written; raise them as the Rosetta grows, never
lower them silently. `converted` = exact + approximate, under the honesty rules in report.py.
"""
import json

import pytest

from conftest import ROOT
from dtmigrate.extract import grafana
from dtmigrate.transform import Ownership, dashboards

REAL = ROOT / "fixtures" / "real" / "grafana"
# file: (queries, converted floor, exact floor)
FLOORS = {
    "node-exporter-full-1860.json": (301, 44, 0),
    "node-exporter-en-11074.json": (83, 43, 1),
    "k8s-dashboard-15661.json": (129, 71, 0),
    "kubernetes-cluster-315.json": (33, 4, 0),
    "jvm-micrometer-4701.json": (57, 19, 0),
    "blackbox-exporter-7587.json": (10, 0, 0),
}


def _item(name, rosetta):
    raw = json.loads((REAL / name).read_text(encoding="utf-8"))
    d = grafana.normalise_dashboard(raw.get("dashboard", raw))
    return dashboards.transform(d, rosetta, Ownership(None), ["gen3"])


@pytest.mark.parametrize("name", sorted(FLOORS))
def test_coverage_floor(name, rosetta):
    if not (REAL / name).exists():
        pytest.skip(f"{name} not downloaded")
    total, converted, exact = FLOORS[name]
    outs, item = _item(name, rosetta)
    assert item["total"] == total                                       # nothing silently dropped
    assert item["exact"] + item["approximate"] + item["unconvertible"] == total
    assert item["mapped"] >= converted and item["exact"] >= exact
    for q in item["queries"]:                                           # honesty invariants
        if q["status"] != "exact":
            assert q["reasons"], q
    unconv = [q for q in item["queries"] if q["status"] == "unconvertible"]
    assert sum(1 for r in item["review"] if "unconvertible" in r) == len(unconv)
    tiles = outs[0].template["tiles"].values()
    assert all(t["query"].startswith("timeseries") for t in tiles if t["type"] == "data")
