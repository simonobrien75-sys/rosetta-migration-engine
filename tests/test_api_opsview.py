"""Opsview API adapter against the local mock."""
import pytest

from mock_servers import FIXTURES, OpsviewMock, env_for, fast_http, set_env  # noqa: F401
from dtmigrate.extract import http, opsview


def _alerts(checks, templates):
    by_check = {sc["name"]: t["name"] for t in templates for sc in t.get("servicechecks", [])}
    return [a for c in checks for a in opsview.normalise_check(c, by_check)]


def test_login_and_paging(fast_http, monkeypatch):
    with http.configured(page_size=4), OpsviewMock() as m:
        set_env(monkeypatch, env_for(opsview=m))
        checks, templates = opsview.load_api()
    assert _alerts(checks, templates) == _alerts(*opsview.load_files(FIXTURES))
    login = [r for r in m.requests if r["method"] == "POST"]
    assert [r["path"] for r in login] == ["/rest/login"] and login[0]["headers"]["Content-Type"] == "application/json"
    pages = [r["query"]["page"] for r in m.requests if r["path"] == "/rest/config/servicecheck"]
    assert pages == ["1", "2"]     # 6 checks, 4 per page
    gets = [r for r in m.requests if r["method"] == "GET"]
    assert all(r["headers"]["X-Opsview-Username"] == m.username and r["headers"]["X-Opsview-Token"] for r in gets)


def test_server_side_row_cap_still_pages_correctly(fast_http, monkeypatch):
    with OpsviewMock(max_rows=2) as m:      # client asks for 100, server returns 2 per page
        set_env(monkeypatch, env_for(opsview=m))
        checks, _ = opsview.load_api()
    assert len(checks) == 6
    assert [r["query"]["page"] for r in m.requests if r["path"] == "/rest/config/servicecheck"] == ["1", "2", "3"]


def test_expired_token_triggers_relogin(fast_http, monkeypatch):
    with OpsviewMock() as m:
        set_env(monkeypatch, env_for(opsview=m))
        api = http.ApiClient("Opsview", m.url, opsview.OpsviewAuth(m.username, m.password))
        api.get("/rest/config/servicecheck")
        m.expire_tokens()
        assert api.get("/rest/config/hosttemplate")["list"]
    assert sum(r["path"] == "/rest/login" for r in m.requests) == 2


def test_pre_issued_token_without_password(fast_http, monkeypatch):
    with OpsviewMock() as m:
        m.tokens.add("a" * 40)
        set_env(monkeypatch, {"OPSVIEW_URL": m.url, "OPSVIEW_USERNAME": m.username, "OPSVIEW_TOKEN": "a" * 40})
        checks, _ = opsview.load_api()
    assert checks and not any(r["method"] == "POST" for r in m.requests)


def test_expired_pre_issued_token_is_clear_401(fast_http, monkeypatch):
    with OpsviewMock() as m:
        set_env(monkeypatch, {"OPSVIEW_URL": m.url, "OPSVIEW_USERNAME": m.username, "OPSVIEW_TOKEN": "b" * 40})
        with pytest.raises(http.ApiError) as e:
            opsview.load_api()
    assert e.value.status == 401 and "expire" in str(e.value) and "b" * 40 not in str(e.value)


def test_wrong_password(fast_http, monkeypatch):
    with OpsviewMock() as m:
        set_env(monkeypatch, {**env_for(opsview=m), "OPSVIEW_PASSWORD": "not-the-password"})
        with pytest.raises(http.ApiError, match="login rejected") as e:
            opsview.load_api()
    assert "not-the-password" not in str(e.value)


def test_forbidden_config(fast_http, monkeypatch):
    with OpsviewMock() as m:
        m.forbid("/rest/config/hosttemplate")
        set_env(monkeypatch, env_for(opsview=m))
        with pytest.raises(http.ApiError) as e:
            opsview.load_api()
    assert e.value.status == 403 and "CONFIGUREVIEW" in str(e.value)
