"""AppDynamics API adapter against the local mock controller."""
import logging

import pytest

from mock_servers import FIXTURES, AppDMock, env_for, fast_http, set_env  # noqa: F401
from dtmigrate.extract import appd, http

TOKEN = "/controller/api/oauth/access_token"


def _same_as_file_mode(rules, dashboards):
    f_rules, f_dash = appd.load_files(FIXTURES)
    assert [a for r in rules for a in appd.normalise_rule(r)] == [a for r in f_rules for a in appd.normalise_rule(r)]
    assert [appd.normalise_dashboard(d) for d in dashboards] == [appd.normalise_dashboard(d) for d in f_dash]


def test_oauth_client_credentials_flow(fast_http, monkeypatch):
    with AppDMock() as m:
        set_env(monkeypatch, env_for(appd=m))
        rules, dashboards = appd.load_api()
    _same_as_file_mode(rules, dashboards)
    posts = [r for r in m.requests if r["method"] == "POST"]
    assert [p["path"] for p in posts] == [TOKEN]            # one token, reused for every GET
    assert b"grant_type=client_credentials" in posts[0]["body"]
    assert posts[0]["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
    assert all(r["headers"]["Authorization"].startswith("Bearer appd-tok-") for r in m.requests if r["method"] == "GET")
    assert {"/controller/alerting/rest/v1/applications/7/health-rules",
            "/controller/alerting/rest/v1/applications/9/health-rules",
            "/controller/alerting/rest/v1/applications/7/health-rules/101"} <= {p for _, p in m.methods}


def test_client_id_built_from_account(fast_http, monkeypatch):
    with AppDMock() as m:
        env = env_for(appd=m)
        env["APPD_CLIENT_ID"], env["APPD_ACCOUNT"] = "dtmigrate", "customer1"
        set_env(monkeypatch, env)
        rules, _ = appd.load_api()
    assert rules


def test_basic_auth_and_application_filter_by_name(fast_http, monkeypatch):
    with AppDMock() as m:
        set_env(monkeypatch, {**env_for(appd=m, appd_auth="basic"), "APPD_APPLICATION_ID": "ecommerce"})
        rules, dashboards = appd.load_api()
    _same_as_file_mode(rules, dashboards)
    assert not any("/applications/9/" in p for _, p in m.methods)
    assert not any(r["method"] == "POST" for r in m.requests)


def test_explicit_dashboard_ids_bypass_ui_endpoint(fast_http, monkeypatch):
    with AppDMock(dashboard_list=False) as m:
        set_env(monkeypatch, {**env_for(appd=m), "APPD_DASHBOARD_IDS": "21"})
        _, dashboards = appd.load_api()
    assert len(dashboards) == 1
    assert not any("restui" in p for _, p in m.methods)


def test_ui_dashboard_list_failure_is_non_fatal(fast_http, monkeypatch, caplog):
    with AppDMock(dashboard_list=False) as m:
        set_env(monkeypatch, env_for(appd=m))
        with caplog.at_level(logging.WARNING, "dtmigrate.extract"):
            rules, dashboards = appd.load_api()
    assert rules and dashboards == [] and "APPD_DASHBOARD_IDS" in caplog.text


def test_expired_token_is_refreshed_once(fast_http, monkeypatch):
    with AppDMock(token_ttl_requests=3) as m:
        set_env(monkeypatch, env_for(appd=m))
        rules, dashboards = appd.load_api()
    _same_as_file_mode(rules, dashboards)
    assert sum(r["method"] == "POST" for r in m.requests) >= 2


def test_bad_client_secret(fast_http, monkeypatch):
    with AppDMock() as m:
        set_env(monkeypatch, {**env_for(appd=m), "APPD_CLIENT_SECRET": "wrong-secret-xyz"})
        with pytest.raises(http.ApiError) as e:
            appd.load_api()
    assert e.value.status == 401 and "apiClientName@accountName" in str(e.value)
    assert "wrong-secret-xyz" not in str(e.value)


def test_forbidden_health_rules(fast_http, monkeypatch):
    with AppDMock() as m:
        m.forbid("/controller/alerting")
        set_env(monkeypatch, env_for(appd=m))
        with pytest.raises(http.ApiError) as e:
            appd.load_api()
    assert e.value.status == 403 and "view access" in str(e.value)


def test_unknown_application(fast_http, monkeypatch):
    with AppDMock() as m:
        set_env(monkeypatch, {**env_for(appd=m), "APPD_APPLICATION_ID": "nope"})
        with pytest.raises(http.ApiError, match="'nope' not found"):
            appd.load_api()


def test_no_credentials(fast_http, monkeypatch):
    monkeypatch.setenv("APPD_URL", "http://127.0.0.1:9")
    with pytest.raises(http.ApiError, match="needs credentials"):
        appd.load_api()
