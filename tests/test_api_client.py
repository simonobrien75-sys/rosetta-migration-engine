"""HTTP client behaviour: read-only guard, retries/backoff, timeouts, auth errors, TLS options."""
import ast
import socket
import threading
from pathlib import Path

import pytest

from mock_servers import CERT, ROOT, GrafanaMock, OpsviewMock, fast_http  # noqa: F401
from dtmigrate.extract import http


def _client(m, **kw):
    return http.ApiClient("Grafana", m.url, http.bearer(m.token), **kw)


# ---------- read-only guarantee ------------------------------------------------
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
def test_non_get_methods_are_refused_before_sending(fast_http, method):
    with GrafanaMock() as m:
        with pytest.raises(http.ReadOnlyViolation, match="read-only"):
            _client(m).request(method, "/api/dashboards/uid/rYdddlPWk")
    assert m.requests == []        # nothing reached the server


def test_post_only_allowed_to_token_exchange_paths(fast_http):
    with OpsviewMock() as m:
        api = http.ApiClient("Opsview", m.url)
        with pytest.raises(http.ReadOnlyViolation):
            api.post_auth("/rest/config/servicecheck", b"{}", "application/json")
        with pytest.raises(http.ReadOnlyViolation):
            api.post_auth("/rest/login/../config/host", b"{}", "application/json")
        with pytest.raises(http.ApiError) as e:     # allowed through, rejected by the server (bad creds)
            api.post_auth("/rest/login", b'{"username":"x","password":"y"}', "application/json")
        assert e.value.status == 401
    assert [r["path"] for r in m.requests] == ["/rest/login"]


def test_auth_post_whitelist_is_exactly_the_two_token_endpoints():
    assert http.AUTH_POST_PATHS == {"/controller/api/oauth/access_token", "/rest/login"}


def test_urllib_handler_blocks_even_if_client_guard_is_bypassed(fast_http):
    with GrafanaMock() as m:
        api = _client(m)
        api._guard = lambda method, path: None           # simulate a bug in the first guard
        with pytest.raises(http.ReadOnlyViolation):
            api.request("DELETE", "/api/dashboards/uid/rYdddlPWk")
    assert m.requests == []


def test_redirects_are_not_followed(fast_http):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    seen = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            seen.append(self.path)
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:9/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with pytest.raises(http.ApiError) as e:
            http.ApiClient("X", f"http://127.0.0.1:{srv.server_address[1]}").get("/a")
    finally:
        srv.shutdown()
        srv.server_close()
    assert e.value.status == 302 and seen == ["/a"]


def test_only_http_module_opens_connections():
    """Static check: no extractor bypasses the guarded client with its own urlopen/http.client."""
    for path in Path(ROOT, "dtmigrate").rglob("*.py"):
        if path.name == "http.py" and path.parent.name == "extract":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | \
                {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        mods = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} | \
               {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        assert not names & {"urlopen", "HTTPConnection", "HTTPSConnection", "create_connection"}, path
        assert not mods & {"urllib.request", "http.client", "requests", "httpx", "socket"}, path


def test_full_api_run_sends_only_gets_and_auth_posts(fast_http, monkeypatch, tmp_path):
    from mock_servers import AppDMock, env_for, set_env
    from dtmigrate.cli import run
    with GrafanaMock() as g, AppDMock() as a, OpsviewMock() as o:
        set_env(monkeypatch, env_for(g, a, o))
        run(tmp_path, tmp_path / "out", ["grafana", "appd", "opsview"], mode="api")
    for m in (g, a, o):
        bad = {(meth, p) for meth, p in m.methods if meth != "GET" and p not in m.auth_posts}
        assert not bad and all(meth in ("GET", "POST") for meth, _ in m.methods)


# ---------- retries, backoff, timeouts --------------------------------------
@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_retries_transient_errors(fast_http, monkeypatch, status):
    delays = []
    with GrafanaMock() as m:
        m.fail("/api/search", status, times=2)
        hits = _client(m, sleep=delays.append).get("/api/search", type="dash-db")
    assert hits and len(delays) == 2 and delays[1] > delays[0]   # exponential backoff
    assert sum(r["path"] == "/api/search" for r in m.requests) == 3


def test_retry_after_header_is_honoured_and_capped(fast_http):
    delays = []
    with http.configured(max_backoff=7), GrafanaMock() as m:
        m.fail("/api/search", 429, times=1, retry_after="2")
        m.fail("/api/search", 503, times=1, retry_after="3600")
        _client(m, sleep=delays.append).get("/api/search")
    assert delays == [2.0, 7.0]


def test_gives_up_after_max_retries(fast_http):
    with http.configured(retries=2), GrafanaMock() as m:
        m.fail("/api/search", 503, times=10)
        with pytest.raises(http.ApiError) as e:
            _client(m).get("/api/search")
    assert e.value.status == 503 and sum(r["path"] == "/api/search" for r in m.requests) == 3


def test_client_errors_are_not_retried(fast_http):
    with GrafanaMock() as m:
        m.fail("/api/search", 400, times=5)
        with pytest.raises(http.ApiError):
            _client(m).get("/api/search")
    assert sum(r["path"] == "/api/search" for r in m.requests) == 1


def test_timeout_is_retried_then_reported(fast_http):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)                     # accepts TCP but never answers
    try:
        with http.configured(timeout=0.2, retries=1):
            with pytest.raises(http.ApiError, match="timed out|cannot reach"):
                http.ApiClient("X", f"http://127.0.0.1:{srv.getsockname()[1]}").get("/x")
    finally:
        srv.close()


def test_connection_refused_is_reported(fast_http):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    with http.configured(retries=1), pytest.raises(http.ApiError, match="cannot reach"):
        http.ApiClient("X", f"http://127.0.0.1:{port}").get("/x")


def test_non_json_response(fast_http):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = b"<html>Sign in with SSO</html>"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with pytest.raises(http.ApiError, match="did not return JSON"):
            http.ApiClient("X", f"http://127.0.0.1:{srv.server_address[1]}").get("/")
    finally:
        srv.shutdown()
        srv.server_close()


# ---------- auth errors and URL hygiene ------------------------------------------
def test_401_and_403_messages(fast_http):
    with GrafanaMock() as m:
        with pytest.raises(http.ApiError, match="401 Unauthorized"):
            http.ApiClient("Grafana", m.url, http.bearer("nope")).get("/api/search")
        m.forbid("/api/search")
        with pytest.raises(http.ApiError, match="403 Forbidden"):
            _client(m).get("/api/search")


def test_credentials_in_url_are_rejected():
    with pytest.raises(http.ApiError, match="credentials in the URL"):
        http.ApiClient("X", "https://admin:secret@grafana.example.com")


def test_bad_scheme_rejected():
    with pytest.raises(http.ApiError, match="base URL"):
        http.ApiClient("X", "ftp://grafana.example.com")


def test_base_url_prefix_is_kept(fast_http):
    with GrafanaMock() as m:
        with pytest.raises(http.ApiError):
            _client_url = http.ApiClient("Grafana", m.url + "/grafana/", http.bearer(m.token))
            _client_url.get("/api/search")
    assert m.requests[0]["path"] == "/grafana/api/search"


# ---------- TLS: self-signed enterprise certs ----------------------------------
def test_self_signed_cert_fails_by_default_with_hint(fast_http):
    with GrafanaMock(tls=True) as m:
        with pytest.raises(http.ApiError, match="--ca-bundle"):
            _client(m).get("/api/search")


def test_ca_bundle_trusts_self_signed_cert(fast_http):
    with http.configured(ca_bundle=str(CERT)), GrafanaMock(tls=True) as m:
        assert _client(m).get("/api/search", type="dash-db")


def test_insecure_skips_verification(fast_http, caplog):
    with http.configured(insecure=True), GrafanaMock(tls=True) as m:
        assert _client(m).get("/api/search", type="dash-db")
    assert "TLS verification is OFF" in caplog.text


def test_cli_flags_reach_settings(fast_http, tmp_path):
    from dtmigrate.cli import main
    with http.configured():
        assert main(["run", "--output", "monaco", "--out", str(tmp_path), "--sources", "opsview", "--no-teams", "--timeout", "12",
                     "--retries", "1", "--ca-bundle", str(CERT)]) == 0
        s = http.settings()
        assert (s.timeout, s.retries, s.ca_bundle, s.insecure) == (12.0, 1, str(CERT), False)
    with pytest.raises(SystemExit):
        main(["run", "--output", "monaco", "--out", str(tmp_path), "--save-raw", str(tmp_path / "raw")])   # file mode
