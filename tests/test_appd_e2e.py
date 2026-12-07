"""End-to-end AppD run over fixtures/appd-extended: coverage floor, report sections, file == API mode.

Floors are the levels achieved when written (docs/appd-results.md); raise them, never lower them silently.
"""
import json

import pytest

from conftest import ROOT
from mock_servers import AppDMock, env_for, fast_http, set_env  # noqa: F401
from test_api_equivalence import _tree
from dtmigrate import yamlio
from dtmigrate.cli import main, run
from dtmigrate.extract import http
from dtmigrate.validate import validate

EXT = ROOT / "fixtures" / "appd-extended"
EMAP = EXT / "appd_entity_map.example.csv"
DT = EXT / "inventory" / "dynatrace-entities.json"


def _clean(out):
    results = validate(out)
    assert results and not {k: v for k, v in results.items() if v}


@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    out = tmp_path_factory.mktemp("appd-ext")
    return out, run(EXT, out, ["appd"], appd_entity_map=EMAP)


def test_coverage_floor_with_example_entity_map(demo):
    out, rep = demo
    _clean(out)
    s = rep["summary"]
    a = s["appd"]
    assert a["rules"] == 15 and sum(a["buckets"].values()) == 15
    assert a["buckets"]["fully_handled"] >= 2            # 204 (pattern + app tag), 208 (error % expression)
    assert a["buckets"]["do_not_migrate"] == 3           # 201, 202, 213: covered by built-in Davis
    assert a["buckets"]["manual"] <= 4                   # 209, 211, 212, 215
    assert a["buckets"]["fully_handled"] + a["buckets"]["needs_edit"] + a["buckets"]["do_not_migrate"] >= 11
    assert a["detectors"] == 11 and a["detectors_deployable"] >= 2
    assert s["do_not_migrate"] == 3
    assert s["queries"] == 28 and s["queries_mapped"] >= 13 and s["coverage_pct"] >= 46.4
    assert s["queries_exact"] + s["queries_approximate"] + s["queries_unconvertible"] == s["queries"]
    dash = [i for i in rep["items"] if i["kind"] == "dashboard"]
    assert sum(i["mapped"] for i in dash) >= 11 and sum(i["total"] for i in dash) == 12


def test_auto_match_without_map_never_deploys(tmp_path):
    rep = run(EXT, tmp_path, ["appd"])
    a = rep["summary"]["appd"]
    assert a["detectors_deployable"] == 0 and a["buckets"]["needs_edit"] == 8      # all rows only `suggested`
    assert (tmp_path / "appd-entity-map.suggested.csv").exists()
    assert rep["appd"]["entity_map"]["source"] == "auto-matched"
    _clean(tmp_path)


def test_report_shows_do_not_migrate_separately(demo):
    out, _ = demo
    md = (out / "migration-report.md").read_text(encoding="utf-8")
    assert "## AppDynamics health rules" in md and "## AppD routing plan (phase 1, human-applied)" in md
    section = md.split("## Covered by built-in Davis detection - do not migrate (3)")[1].split("##")[0]
    for title in ("Business Transaction response time is much higher than normal",
                  "Business Transaction error rate is much higher than normal", "Web servers disk almost full"):
        assert title in section
    review = md.split("## Requires_Manual_Review")[1]
    assert "Web servers disk almost full" not in review           # not a failure


def test_workflows_disabled_and_no_personal_data_in_project(demo):
    out, _ = demo
    cfg = yamlio.load((out / "appd" / "workflow" / "config.yaml").read_text(encoding="utf-8"))["configs"]
    assert {c["type"]["automation"]["resource"] for c in cfg} == {"workflow"} and all(c["config"]["skip"] for c in cfg)
    for p in out.rglob("*"):
        if p.is_file() and not p.name.startswith("migration-report"):
            text = p.read_text(encoding="utf-8")
            assert "payments-team@example.com" not in text and "ops@example.com" not in text, p
    assert "ops@example.com" in (out / "migration-report.md").read_text(encoding="utf-8")   # local report only


def test_detectors_and_skip_flags(demo):
    out, _ = demo
    cfg = yamlio.load((out / "appd" / "anomaly-detectors" / "config.yaml").read_text(encoding="utf-8"))["configs"]
    live = sorted(c["id"] for c in cfg if not c["config"]["skip"])
    assert live == ["appd-application-error-percentage-above-5-critical", "appd-cart-api-p95-latency-critical"]
    for c in cfg:
        doc = json.loads((out / "appd" / "anomaly-detectors" / c["config"]["template"]).read_text(encoding="utf-8"))
        assert doc["enabled"] is (not c["config"]["skip"])


def test_cli_appd_only_run(tmp_path, capsys):
    assert main(["run", "--output", "monaco", "--source", str(EXT), "--sources", "appd", "--out", str(tmp_path),
                 "--appd-entity-map", str(EMAP)]) == 0
    printed = capsys.readouterr().out
    assert "AppD health rules: 2 fully handled, 6 generated-needs-edit, 3 do-not-migrate (covered by Davis), 4 manual" \
        in printed
    assert main(["validate", str(tmp_path)]) == 0


def test_cli_appd_dir_flag(tmp_path):
    assert main(["run", "--output", "monaco", "--source", str(ROOT / "fixtures"), "--sources", "appd", "--out", str(tmp_path),
                 "--appd-dir", str(EXT), "--appd-entity-map", str(EMAP), "--no-appd-workflows"]) == 0
    assert not (tmp_path / "appd" / "workflow").exists()
    assert json.loads((tmp_path / "migration-report.json").read_text())["summary"]["appd"]["rules"] == 15


@pytest.mark.parametrize("kw", [{"appd_entity_map": EMAP}, {"appd_dt_entities": DT}], ids=["entity-map", "auto-match"])
def test_api_mode_identical_on_appd_extended(fast_http, monkeypatch, tmp_path, kw):
    file_out, api_out, raw = tmp_path / "file", tmp_path / "api", tmp_path / "raw"
    run(EXT, file_out, ["appd"], **kw)
    with AppDMock(fixture="appd-extended") as a, http.configured(save_raw=raw, page_size=2):
        set_env(monkeypatch, env_for(appd=a))
        run(tmp_path / "unused", api_out, ["appd"], mode="api", **kw)
    expected = _tree(file_out)
    assert _tree(api_out) == expected
    assert (raw / "appd" / "inventory" / "ecommerce-tiers.json").exists()
    assert (raw / "appd" / "policies-001-ecommerce.json").exists()
    replay = tmp_path / "replay"
    run(raw, replay, ["appd"], **kw)
    assert _tree(replay) == expected
