"""Entity matcher vs fixtures/appd-extended/inventory/dynatrace-entities.json `_expected_matches`, map merge, CLI."""
import json

import pytest

from conftest import ROOT
from dtmigrate.appd import match as M
from dtmigrate.appd.entities import EntityMap, merge
from dtmigrate.cli import main
from dtmigrate.extract import appd

EXT = ROOT / "fixtures" / "appd-extended"
DT = json.loads((EXT / "inventory" / "dynatrace-entities.json").read_text(encoding="utf-8"))
EXPECTED = DT["_expected_matches"]
BAND = {"auto": "high", "suggest": "medium", "review": "low", "unmapped": "none", "skip": "skip"}
PREFERRED = {"tier": "dt.entity.service", "node": "dt.entity.process_group_instance", "bt": "endpoint",
             "backend": "dt.entity.service"}


@pytest.fixture(scope="module")
def emap():
    return M.match(appd.load_extras_files(EXT).inventory, DT)


def lookup(emap, key):
    kind, name = key.split(":", 1)
    rows = emap.find(kind, name)
    typed = [r for r in rows if r["dt_entity_type"] == PREFERRED[kind]]
    return (typed or rows)[0]


def dt_of(r):
    if not r["dt_entity_id"]:
        return None
    return r["dt_entity_id"] + (f"|{r['dt_endpoint']}" if r["dt_endpoint"] else "")


@pytest.mark.parametrize("exp", EXPECTED, ids=[e["appd"] for e in EXPECTED])
def test_expected_match_target_and_band(emap, exp):
    r = lookup(emap, exp["appd"])
    assert dt_of(r) == exp["dt"], r
    assert r["confidence"] == BAND[exp["band"]], r


def test_accuracy_is_total(emap):
    hits = sum(dt_of(lookup(emap, e["appd"])) == e["dt"] and lookup(emap, e["appd"])["confidence"] == BAND[e["band"]]
               for e in EXPECTED)
    assert hits == len(EXPECTED) == 16


def test_nothing_approved_without_flag(emap):
    assert {r["status"] for r in emap.rows} <= {"suggested", "unmapped", "skip"}
    auto = M.match(appd.load_extras_files(EXT).inventory, DT, auto_approve_high=True)
    assert {r["status"] for r in auto.rows if r["confidence"] == "high"} == {"approved"}
    assert {r["status"] for r in auto.rows if r["confidence"] == "medium"} == {"suggested"}


def test_default_tx_is_skip_and_never_scoped(emap):
    r = emap.find("bt", "_APPDYNAMICS_DEFAULT_TX_")[0]
    assert r["status"] == "skip" and not r["dt_entity_id"] and emap.best("bt", "_APPDYNAMICS_DEFAULT_TX_") is None


def test_ambiguity_noted(emap):
    r = emap.find("tier", "Payment", dt_type="dt.entity.service")[0]
    assert "SERVICE-00000000000000C4" in r["notes"]


def test_name_normalisation():
    assert M.tokens("CheckoutService") == ["checkout"]
    assert M.tokens("IIS app pool Inventory") == ["inventory"]
    assert M.tokens("Legacy-Batch01", tier=True) == ["legacy", "batch"]
    assert M.short("app01.prod.example.internal") == "app01"


def test_merge_preserves_approved_and_manual_rows(emap):
    existing = EntityMap.load(EXT / "appd_entity_map.example.csv")
    merged = merge(existing, emap)
    approved = [r for r in existing.rows if r["status"] == "approved" or r["method"] == "manual"]
    for r in approved:
        assert r in merged.rows
    # Web tier is only `suggested` in the example map, so the fresh match replaces nothing it protects
    assert merge(merged, emap).rows == merged.rows                       # idempotent


def test_cli_appd_entities(tmp_path, capsys):
    out = tmp_path / "map.csv"
    args = ["appd-entities", "--inventory", str(EXT / "inventory"), "--dt-entities",
            str(EXT / "inventory" / "dynatrace-entities.json"), "--out", str(out)]
    assert main(args) == 0 and out.exists()
    rows = EntityMap.load(out).rows
    rows[0]["status"], rows[0]["method"] = "approved", "manual"
    hand = dict(rows[0], dt_entity_id="SERVICE-HAND-EDITED")
    EntityMap([hand] + rows[1:]).save(out)
    assert main(args) == 0                                               # re-run keeps the human edit
    assert any(r["dt_entity_id"] == "SERVICE-HAND-EDITED" for r in EntityMap.load(out).rows)
    assert "Wrote" in capsys.readouterr().out
