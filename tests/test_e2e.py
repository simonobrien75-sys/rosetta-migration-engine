import json

import pytest

from conftest import ROOT
from dtmigrate import yamlio
from dtmigrate.cli import main, run
from dtmigrate.validate import check_classic, selector_errors, validate

REAL = ROOT / "fixtures/real/grafana/node-exporter-full-1860.json"


def _clean(out):
    results = validate(out)
    assert results and not {k: v for k, v in results.items() if v}
    return results


def test_end_to_end_defaults(tmp_path):
    rep = run(ROOT / "fixtures", tmp_path, ["grafana", "appd", "opsview"])
    _clean(tmp_path)
    s = rep["summary"]
    assert s["dashboards"] == 2 and s["alerts"] == 19 and 60 < s["coverage_pct"] < 100

    man = yamlio.load((tmp_path / "manifest.yaml").read_text())
    assert [p["name"] for p in man["projects"]] == ["appd", "grafana", "opsview", "ownership"]
    env = man["environmentGroups"][0]["environments"][0]
    assert env["url"] == {"type": "environment", "value": "DT_ENV_URL"}
    assert env["auth"] == {"token": {"name": "DT_API_TOKEN"}, "platformToken": {"name": "DT_PLATFORM_TOKEN"}}

    docs = yamlio.load((tmp_path / "grafana/documents/config.yaml").read_text())["configs"]
    assert docs[0]["type"] == {"document": {"kind": "dashboard", "private": False}}
    doc = json.loads((tmp_path / "grafana/documents" / docs[0]["config"]["template"]).read_text())
    assert doc["version"] == 21 and any(t["type"] == "data" for t in doc["tiles"].values())

    det = yamlio.load((tmp_path / "opsview/anomaly-detectors/config.yaml").read_text())["configs"]
    assert det[0]["type"]["settings"] == {"schema": "builtin:davis.anomaly-detectors", "scope": "environment"}
    teams = yamlio.load((tmp_path / "ownership/teams/config.yaml").read_text())["configs"]
    assert {c["type"]["settings"]["schema"] for c in teams} == {"builtin:ownership.teams"}
    assert not (tmp_path / "grafana/dashboards").exists() and not (tmp_path / "grafana/metric-events").exists()

    report = json.loads((tmp_path / "migration-report.json").read_text())
    assert any(i["owner"] == "team-payments" for i in report["items"])  # folder-based ownership
    assert "MZ-" not in (tmp_path / "grafana/anomaly-detectors/grafana-high-cpu-busy-critical.json").read_text()
    assert (tmp_path / "migration-report.md").read_text().startswith("# Migration report")


def test_legacy_formats(tmp_path):
    run(ROOT / "fixtures", tmp_path, ["grafana", "appd", "opsview"], "both", alert_format="legacy",
        management_zones=True)
    _clean(tmp_path)
    assert (tmp_path / "grafana/dashboards/config.yaml").exists()
    ev = (tmp_path / "opsview/metric-events/opsview-disk-critical.json").read_text()
    assert '"alertCondition": "BELOW"' in ev and "MZ-Infrastructure" in ev


def test_cli_run_and_validate(tmp_path, capsys):
    assert main(["run", "--output", "monaco", "--out", str(tmp_path), "--sources", "opsview", "--no-teams"]) == 0
    assert main(["validate", str(tmp_path)]) == 0
    assert "files valid" in capsys.readouterr().out
    cfg = (tmp_path / "opsview/anomaly-detectors/config.yaml").read_text()
    assert "threshold: 80.0" in cfg  # check_mem -f -w 20 (free %) became used % > 80


@pytest.mark.skipif(not REAL.exists(), reason="real Node Exporter Full dashboard not downloaded")
def test_real_node_exporter_full(tmp_path):
    rep = run(REAL.parent.parent, tmp_path, ["grafana"], "both")
    full = next(i for i in rep["items"] if i["title"] == "Node Exporter Full")  # fixtures/real holds several dashboards
    assert full["panels"] > 100
    _clean(tmp_path)


def test_validator_catches_problems():
    bad = {"dashboardMetadata": {"name": "x", "owner": "y"}, "tiles": [
        {"tileType": "MARKDOWN", "bounds": {"top": 0, "left": 0, "width": 100, "height": 38}},
        {"tileType": "DATA_EXPLORER", "bounds": {"top": 0, "left": 38, "width": 76, "height": 38},
         "queries": [{"metricSelector": 'builtin:host.cpu.usage:splitBy("dt.entity.host":avg'}]}]}
    errs = check_classic(bad)
    assert any("multiple of 38" in e for e in errs)
    assert any("overlap" in e for e in errs)
    assert any("unbalanced" in e for e in errs)
    assert selector_errors('builtin:host.cpu.usage:splitBy("dt.entity.host"):avg') == []
    assert selector_errors("builtin:host.cpu.usage:bogus") != []


def test_fallback_yaml_emitter_round_trips():
    from dtmigrate.load import manifest
    data = {"configs": [{"id": "a", "type": {"settings": {"schema": "s", "scope": "environment"}},
                         "config": {"name": 'Disk: "/"', "skip": False, "parameters": {"threshold": 4.5, "tags": []}}}],
            "m": manifest(["p1", "p2"])}
    assert yamlio.load(yamlio.mini_dump(data)) == data
