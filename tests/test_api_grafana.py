"""Grafana API adapter against the local mock (Grafana 11 /api and Grafana 12/13 /apis)."""
import copy
import json
import logging

import pytest

from mock_servers import FIXTURES, GrafanaMock, env_for, fast_http, set_env  # noqa: F401
from dtmigrate.extract import grafana, http

SAMPLE = json.loads((FIXTURES / "grafana" / "node-exporter-sample.json").read_text(encoding="utf-8"))


def _clone(n: int) -> dict:
    d = copy.deepcopy(SAMPLE)
    d["uid"], d["title"] = f"clone{n:03d}", f"Clone {n}"
    return d


def _file_mode():
    return grafana.load_files(FIXTURES)


@pytest.mark.parametrize("generation,version", [("api", "v1"), ("apis", "v1"), ("apis", "v1beta1")])
def test_grafana_api_matches_file_mode(fast_http, monkeypatch, generation, version):
    with GrafanaMock(generation, version) as g:
        set_env(monkeypatch, env_for(grafana=g))
        dashboards, rules = grafana.load_api()
    file_dash, file_rules = _file_mode()
    assert [grafana.normalise_dashboard(d) for d in dashboards] == [grafana.normalise_dashboard(d) for d in file_dash]
    assert [grafana.normalise_alert(r) for r in rules] == [grafana.normalise_alert(r) for r in file_rules]
    assert {r["folderTitle"] for r in rules} == {"Infrastructure", "Payments"}
    used = {p for _, p in g.methods}
    if generation == "apis":
        assert f"/apis/dashboard.grafana.app/{version}/namespaces/default/dashboards" in used
        assert not any(p.startswith("/api/dashboards/uid/") for p in used)
    else:
        assert "/apis" in used and any(p.startswith("/api/dashboards/uid/") for p in used)


def test_generation_detection_prefers_v1_over_v2(fast_http):
    with GrafanaMock("apis", "v1") as g:
        api = http.ApiClient("Grafana", g.url, http.bearer(g.token))
        gen, versions = grafana.detect_generation(api)
    assert gen == "apis" and versions["dashboard.grafana.app"] == "v1"
    assert versions["folder.grafana.app"] == "v1beta1"


def test_forced_legacy_skips_discovery(fast_http, monkeypatch):
    with GrafanaMock("apis") as g:
        set_env(monkeypatch, {**env_for(grafana=g), "GRAFANA_API": "api"})
        grafana.load_api()
    assert "/apis" not in {p for _, p in g.methods}


def test_falls_back_to_legacy_when_apis_list_404s(fast_http, monkeypatch, caplog):
    with GrafanaMock("apis", apis_list_404=True) as g:
        set_env(monkeypatch, env_for(grafana=g))
        with caplog.at_level(logging.WARNING, "dtmigrate.extract"):
            dashboards, _ = grafana.load_api()
    assert [d["uid"] for d in dashboards] == [SAMPLE["uid"]]
    assert "falling back to /api" in caplog.text


def test_forced_apis_errors_on_old_grafana(fast_http, monkeypatch):
    with GrafanaMock("api") as g:
        set_env(monkeypatch, {**env_for(grafana=g), "GRAFANA_API": "apis"})
        with pytest.raises(http.ApiError, match="not served at /apis"):
            grafana.load_api()


@pytest.mark.parametrize("generation", ["api", "apis"])
def test_pagination_and_folders(fast_http, monkeypatch, generation):
    extra = [(_clone(i), "Payments" if i % 2 else "") for i in range(7)]
    with http.configured(page_size=3), GrafanaMock(generation, extra_dashboards=extra) as g:
        set_env(monkeypatch, env_for(grafana=g))
        dashboards, _ = grafana.load_api()
    assert [d["uid"] for d in dashboards] == [SAMPLE["uid"]] + [f"clone{i:03d}" for i in range(7)]
    assert [d["_folder"] for d in dashboards[1:]] == ["", "Payments"] * 3 + [""]
    if generation == "apis":
        pages = [r for r in g.requests if r["path"].endswith("/dashboards")]
        assert len(pages) == 3 and [r["query"].get("continue") for r in pages] == [None, "3", "6"]
    else:
        pages = [r["query"]["page"] for r in g.requests if r["path"] == "/api/search"
                 and r["query"]["type"] == "dash-db"]
        assert pages == ["1", "2", "3"]


def test_v2_schema_dashboards_are_skipped_with_warning(fast_http, monkeypatch, caplog):
    with GrafanaMock("apis", v2_dashboards=[{"uid": "v2dash", "title": "New layout"}]) as g:
        set_env(monkeypatch, env_for(grafana=g))
        with caplog.at_level(logging.WARNING, "dtmigrate.extract"):
            dashboards, _ = grafana.load_api()
    assert "v2dash" not in [d["uid"] for d in dashboards] and "schema v2" in caplog.text


def test_bad_token_gives_clear_401(fast_http, monkeypatch):
    with GrafanaMock("apis") as g:
        set_env(monkeypatch, {**env_for(grafana=g), "GRAFANA_TOKEN": "glsa_wrong_token_value"})
        with pytest.raises(http.ApiError) as e:
            grafana.load_api()
    assert e.value.status == 401 and "service-account token" in str(e.value)
    assert "glsa_wrong_token_value" not in str(e.value)


def test_missing_alert_permission_gives_clear_403(fast_http, monkeypatch):
    with GrafanaMock("apis") as g:
        g.forbid("/api/v1/provisioning")
        set_env(monkeypatch, env_for(grafana=g))
        with pytest.raises(http.ApiError) as e:
            grafana.load_api()
    assert e.value.status == 403 and "alert.provisioning:read" in str(e.value)


def test_missing_env_var_is_clear(fast_http):
    with pytest.raises(http.ApiError, match="GRAFANA_URL|GRAFANA_TOKEN"):
        grafana.load_api()
