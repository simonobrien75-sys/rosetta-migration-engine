"""Local mock Grafana / AppDynamics / Opsview REST APIs for offline API-mode tests.

Each mock runs a stdlib ThreadingHTTPServer on 127.0.0.1:<ephemeral> in a daemon thread and
serves the repo's fixture data with the auth scheme, paths, paging and response shapes of the
real API (see docs/api-mode-findings.md for what is verified vs assumed). Every request is
recorded in ``server.requests`` so tests can assert on methods, paths and headers.

Fault injection: ``server.fail(path_prefix, status, times=1, retry_after=None)`` makes the next
``times`` matching requests return ``status``; ``server.forbid(path_prefix)`` returns 403.
Any method other than GET (except the documented auth POSTs) returns 405 and is recorded.
"""
from __future__ import annotations

import base64
import copy
import json
import secrets
import ssl
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "fixtures"
CERT_DIR = Path(__file__).resolve().parent / "mock_certs"
CERT, KEY = CERT_DIR / "localhost-cert.pem", CERT_DIR / "localhost-key.pem"


def _json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


class Reply(Exception):
    def __init__(self, status: int, body=None, headers: dict | None = None):
        self.status, self.body, self.headers = status, body, headers or {}


class MockServer:
    name = "mock"
    auth_posts: frozenset[str] = frozenset()

    def __init__(self, tls: bool = False):
        self.requests: list[dict] = []
        self._faults: list[list] = []      # [prefix, status, remaining, retry_after]
        self._forbidden: list[str] = []
        self._lock = threading.Lock()
        mock = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):        # keep pytest output quiet
                pass

            def _handle(self):
                mock._dispatch(self)

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = _handle

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.scheme = "http"
        if tls:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(CERT, KEY)
            self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
            self.scheme = "https"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    # lifecycle
    @property
    def url(self) -> str:
        host = "localhost" if self.scheme == "https" else "127.0.0.1"
        return f"{self.scheme}://{host}:{self.httpd.server_address[1]}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()

    # fault injection
    def fail(self, prefix: str, status: int, times: int = 1, retry_after: str | None = None):
        self._faults.append([prefix, status, times, retry_after])

    def forbid(self, prefix: str):
        self._forbidden.append(prefix)

    @property
    def methods(self) -> set[tuple[str, str]]:
        return {(r["method"], r["path"]) for r in self.requests}

    # request plumbing
    def _dispatch(self, h: BaseHTTPRequestHandler):
        parts = urllib.parse.urlsplit(h.path)
        query = {k: v[-1] for k, v in urllib.parse.parse_qs(parts.query, keep_blank_values=True).items()}
        length = int(h.headers.get("Content-Length") or 0)
        body = h.rfile.read(length) if length else b""
        with self._lock:
            self.requests.append({"method": h.command, "path": parts.path, "query": query,
                                  "headers": dict(h.headers.items()), "body": body})
        try:
            if h.command != "GET" and not (h.command == "POST" and parts.path in self.auth_posts):
                raise Reply(405, {"message": f"{h.command} not allowed by mock (read-only client expected)"})
            for f in self._faults:
                if parts.path.startswith(f[0]) and f[2] > 0:
                    f[2] -= 1
                    raise Reply(f[1], {"message": f"injected {f[1]}"},
                                {"Retry-After": f[3]} if f[3] is not None else None)
            result = self.route(h.command, parts.path, query, h.headers, body)
            status, payload, headers = 200, result, {}
        except Reply as r:
            status, payload, headers = r.status, r.body, r.headers
        data = json.dumps(payload).encode() if payload is not None else b""
        h.send_response(status)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(data)))
        for k, v in headers.items():
            h.send_header(k, v)
        h.end_headers()
        h.wfile.write(data)

    def check_forbidden(self, path: str):
        if any(path.startswith(p) for p in self._forbidden):
            raise Reply(403, {"message": "You'll need additional permissions to perform this action."})

    def route(self, method, path, query, headers, body):  # pragma: no cover - overridden
        raise Reply(404, {"message": "not found"})


# ---------------------------------------------------------------- Grafana ------
class GrafanaMock(MockServer):
    """Grafana 11 (generation="api") or 12/13 (generation="apis") with a service-account bearer token.

    Legacy: /api/search?type=dash-db|dash-folder&limit&page, /api/dashboards/uid/{uid} -> {dashboard, meta},
    /api/v1/provisioning/alert-rules -> [rule]. New: GET /apis (k8s APIGroupList) and
    /apis/dashboard.grafana.app/<v>/namespaces/<ns>/dashboards?limit&continue (DashboardList),
    /apis/folder.grafana.app/<v>/namespaces/<ns>/folders.
    """
    name = "grafana"

    def __init__(self, generation: str = "apis", version: str = "v1", namespace: str = "default",
                 extra_dashboards: list[tuple[dict, str]] | None = None, apis_list_404: bool = False,
                 v2_dashboards: list[dict] | None = None, tls: bool = False):
        super().__init__(tls)
        self.token = "glsa_mock_" + secrets.token_hex(16)
        self.generation, self.version, self.namespace, self.apis_list_404 = generation, version, namespace, \
            apis_list_404
        # folders come from the provisioning export's folder titles
        export = _json(FIXTURES / "grafana" / "alert-rules.json")
        self.folders = {}   # uid -> title
        self.rules = []
        for g in export["groups"]:
            fuid = "f-" + g["folder"].lower()
            self.folders[fuid] = g["folder"]
            for r in g["rules"]:
                self.rules.append({"id": len(self.rules) + 1, "orgID": 1, "folderUID": fuid,
                                   "ruleGroup": g["name"], **copy.deepcopy(r),
                                   "updated": "2026-10-01T09:00:00Z", "provenance": "", "isPaused": False})
        self.dashboards = []   # (dashboard json incl. uid, folder uid)
        for p in sorted((FIXTURES / "grafana").glob("*.json")):
            d = _json(p)
            if isinstance(d, dict) and "panels" in d:
                self.dashboards.append((d, ""))          # root ("General") folder
        for d, folder_title in extra_dashboards or []:
            fuid = next((u for u, t in self.folders.items() if t == folder_title), "")
            if folder_title and not fuid:
                fuid = "f-" + folder_title.lower()
                self.folders[fuid] = folder_title
            self.dashboards.append((d, fuid))
        self.v2 = v2_dashboards or []

    def route(self, method, path, query, headers, body):
        if headers.get("Authorization") != f"Bearer {self.token}":
            raise Reply(401, {"message": "invalid API key", "traceID": ""})
        self.check_forbidden(path)
        if path == "/api/search":
            limit, page = min(int(query.get("limit", 1000)), 5000), int(query.get("page", 1))
            if query.get("type") == "dash-folder":
                hits = [{"id": i, "uid": u, "title": t, "type": "dash-folder", "url": f"/dashboards/f/{u}/"}
                        for i, (u, t) in enumerate(self.folders.items(), 100)]
            else:
                hits = [{"id": i, "uid": d["uid"], "title": d["title"], "type": "dash-db", "tags": d.get("tags", []),
                         "url": f"/d/{d['uid']}/x", **({"folderUid": f, "folderTitle": self.folders[f]} if f else {})}
                        for i, (d, f) in enumerate(self.dashboards, 1)]
            return hits[(page - 1) * limit: page * limit]
        if path.startswith("/api/dashboards/uid/"):
            uid = urllib.parse.unquote(path.rsplit("/", 1)[1])
            for i, (d, f) in enumerate(self.dashboards, 1):
                if d["uid"] == uid:
                    meta = {"type": "db", "slug": "x", "folderId": 0 if not f else 7, "folderUid": f,
                            "folderTitle": self.folders.get(f, "General"), "canEdit": True}
                    return {"dashboard": {"id": i, **copy.deepcopy(d), "version": 3}, "meta": meta}
            raise Reply(404, {"message": "Dashboard not found"})
        if path == "/api/v1/provisioning/alert-rules":
            return copy.deepcopy(self.rules)
        if path == "/apis" or path.startswith("/apis/"):
            if self.generation != "apis":
                raise Reply(404, {"message": "Not found"})
            return self._apis(path, query)
        raise Reply(404, {"message": "Not found"})

    def _apis(self, path, query):
        if path == "/apis":
            def group(name, versions):
                vs = [{"groupVersion": f"{name}/{v}", "version": v} for v in versions]
                return {"name": name, "versions": vs, "preferredVersion": vs[0]}
            dash_versions = [self.version, "v2beta1"] if self.version != "v2beta1" else ["v2beta1"]
            return {"kind": "APIGroupList", "apiVersion": "v1", "groups": [
                group("dashboard.grafana.app", dash_versions), group("folder.grafana.app", ["v1beta1"]),
                group("rules.alerting.grafana.app", ["v0alpha1"])]}
        dash = f"/apis/dashboard.grafana.app/{self.version}/namespaces/{self.namespace}/dashboards"
        folders = f"/apis/folder.grafana.app/v1beta1/namespaces/{self.namespace}/folders"
        if path == dash and not self.apis_list_404:
            items = [self._k8s_dashboard(d, f) for d, f in self.dashboards] + [self._k8s_v2(d) for d in self.v2]
            return self._k8s_page("DashboardList", f"dashboard.grafana.app/{self.version}", items, query)
        if path == folders:
            items = [{"kind": "Folder", "apiVersion": "folder.grafana.app/v1beta1",
                      "metadata": {"name": u, "namespace": self.namespace}, "spec": {"title": t}}
                     for u, t in self.folders.items()]
            return self._k8s_page("FolderList", "folder.grafana.app/v1beta1", items, query)
        raise Reply(404, {"kind": "Status", "apiVersion": "v1", "status": "Failure", "reason": "NotFound", "code": 404})

    def _k8s_dashboard(self, d, folder_uid):
        spec = {k: copy.deepcopy(v) for k, v in d.items() if k not in ("uid", "id", "version")}
        ann = {"grafana.app/createdBy": "user:admin", "grafana.app/updatedTimestamp": "2026-10-01T09:00:00Z"}
        if folder_uid:
            ann["grafana.app/folder"] = folder_uid
        return {"kind": "Dashboard", "apiVersion": f"dashboard.grafana.app/{self.version}",
                "metadata": {"name": d["uid"], "namespace": self.namespace, "uid": secrets.token_hex(8),
                             "resourceVersion": "1", "generation": 1, "annotations": ann}, "spec": spec}

    def _k8s_v2(self, d):
        return {"kind": "Dashboard", "metadata": {"name": d["uid"], "namespace": self.namespace},
                "spec": {"title": d["title"], "elements": {}, "layout": {"kind": "GridLayout", "spec": {}}}}

    @staticmethod
    def _k8s_page(kind, api_version, items, query):
        limit = int(query.get("limit") or 500)
        start = int(query.get("continue") or 0)
        page = items[start:start + limit]
        meta = {"resourceVersion": str(int(time.time()))}
        if start + limit < len(items):
            meta["continue"] = str(start + limit)   # opaque token in real Grafana
        return {"kind": kind, "apiVersion": api_version, "metadata": meta, "items": page}


# ----------------------------------------------------------- AppDynamics ------
class AppDMock(MockServer):
    """AppD controller: OAuth client credentials, applications, health rules, dashboard export servlet."""
    name = "appd"
    auth_posts = frozenset({"/controller/api/oauth/access_token"})

    def __init__(self, token_ttl_requests: int | None = None, dashboard_list: bool = True, tls: bool = False,
                 fixture: str = "appd"):
        super().__init__(tls)
        self.client_id, self.client_secret = "dtmigrate@customer1", "appd-secret-" + secrets.token_hex(12)
        self.user, self.password = "reader@customer1", "appd-pw-" + secrets.token_hex(8)
        self.tokens: dict[str, int] = {}               # token -> remaining uses
        self.token_ttl, self.dashboard_list = token_ttl_requests, dashboard_list
        base = FIXTURES / fixture
        hr = _json(base / "health-rules.json")
        self.apps = [{"name": hr["application"], "id": 7, "description": "", "accountGuid": "abc-123"},
                     {"name": "inventory", "id": 9, "description": "", "accountGuid": "abc-123"}]
        self.rules = {7: hr["healthRules"], 9: []}
        # appd-extended only: schedules / policies (Alerting API), action export, application-model inventory
        self.alerting = {"schedules": {7: _json(base / "schedules.json")["schedules"]} if (base / "schedules.json").exists() else {},
                         "policies": {7: _json(base / "policies.json")["policies"]} if (base / "policies.json").exists() else {}}
        self.actions = {7: _json(base / "actions.json")["actions"]} if (base / "actions.json").exists() else {}
        self.inventory = {}
        for p in sorted((base / "inventory").glob(f"{hr['application']}-*.json")):
            self.inventory[(hr["application"], p.stem[len(hr["application"]) + 1:])] = _json(p)
        self.dash = {}
        for i, p in enumerate(sorted(base.glob("dashboard-*.json")), 21):
            self.dash[i] = _json(p)

    def _authorised(self, headers) -> bool:
        a = headers.get("Authorization", "")
        if a.startswith("Bearer "):
            tok = a[7:]
            if tok in self.tokens:
                if self.token_ttl is None:
                    return True
                self.tokens[tok] -= 1
                return self.tokens[tok] >= 0
            return False
        if a.startswith("Basic "):
            return base64.b64decode(a[6:]).decode() == f"{self.user}:{self.password}"
        return False

    def route(self, method, path, query, headers, body):
        if path == "/controller/api/oauth/access_token":
            form = {k: v[-1] for k, v in urllib.parse.parse_qs(body.decode()).items()}
            if (form.get("grant_type") != "client_credentials" or form.get("client_id") != self.client_id
                    or form.get("client_secret") != self.client_secret):
                raise Reply(401, {"error": "invalid_client"})
            tok = "appd-tok-" + secrets.token_hex(16)
            self.tokens[tok] = self.token_ttl or 0
            return {"access_token": tok, "expires_in": 300}
        if not self._authorised(headers):
            raise Reply(401, None)
        self.check_forbidden(path)
        if path == "/controller/rest/applications":
            if query.get("output") != "JSON":
                raise Reply(400, {"message": "mock only speaks JSON"})
            return self.apps
        prefix = "/controller/alerting/rest/v1/applications/"
        if path.startswith(prefix):
            parts = path[len(prefix):].split("/")       # {id}/health-rules[/{ruleId}]
            app = int(parts[0]) if parts[0].isdigit() else None
            if app in self.rules and len(parts) >= 2 and parts[1] in self.alerting:
                items = self.alerting[parts[1]].get(app)
                if items is None:
                    raise Reply(404, None)
                if len(parts) == 2:
                    return [{"id": x["id"], "name": x["name"]} for x in items]
                hit = [x for x in items if str(x["id"]) == parts[2]]
                if not hit:
                    raise Reply(404, None)
                return copy.deepcopy(hit[0])
            if app not in self.rules or len(parts) < 2 or parts[1] != "health-rules":
                raise Reply(404, {"message": "Application not found"})
            if len(parts) == 2:
                return [{"id": r["id"], "name": r["name"], "enabled": r.get("enabled", True),
                         "affectedEntityType": (r.get("affects") or {}).get("affectedEntityType", "")}
                        for r in self.rules[app]]
            for r in self.rules[app]:
                if str(r["id"]) == parts[2]:
                    return copy.deepcopy(r)
            raise Reply(404, {"message": "Health rule not found"})
        if path.startswith("/controller/actions/"):
            app = path.rsplit("/", 1)[-1]
            if not app.isdigit() or int(app) not in self.actions:
                raise Reply(404, None)
            return copy.deepcopy(self.actions[int(app)])
        if path.startswith("/controller/rest/applications/"):
            parts = path[len("/controller/rest/applications/"):].split("/")
            if len(parts) == 2 and (urllib.parse.unquote(parts[0]), parts[1]) in self.inventory:
                if query.get("output") != "JSON":
                    raise Reply(400, {"message": "mock only speaks JSON"})
                return copy.deepcopy(self.inventory[(urllib.parse.unquote(parts[0]), parts[1])])
            raise Reply(404, None)
        if path == "/controller/CustomDashboardImportExportServlet":
            d = self.dash.get(int(query.get("dashboardId", "0") or 0))
            if d is None:
                raise Reply(404, None)
            return copy.deepcopy(d)
        if path == "/controller/restui/dashboards/getAllDashboardsByType/false":
            if not self.dashboard_list:
                raise Reply(401, None)                    # real controllers often need a UI session here
            return [{"id": i, "name": d.get("name", "")} for i, d in self.dash.items()]
        raise Reply(404, None)


# --------------------------------------------------------------- Opsview ------
class OpsviewMock(MockServer):
    """Opsview 6.x: POST /rest/login -> {token}; X-Opsview-Username/X-Opsview-Token; rows/page paging."""
    name = "opsview"
    auth_posts = frozenset({"/rest/login"})

    def __init__(self, max_rows: int | None = None, tls: bool = False):
        super().__init__(tls)
        self.username, self.password = "dtmigrate", "ops-pw-" + secrets.token_hex(8)
        self.tokens: set[str] = set()
        self.max_rows = max_rows
        self.data = {"servicecheck": _json(FIXTURES / "opsview" / "servicechecks.json")["list"],
                     "hosttemplate": _json(FIXTURES / "opsview" / "hosttemplates.json")["list"]}

    def expire_tokens(self):
        self.tokens.clear()

    def route(self, method, path, query, headers, body):
        if path == "/rest/login":
            creds = json.loads(body or b"{}")
            if creds.get("username") != self.username or creds.get("password") != self.password:
                raise Reply(401, {"message": "Invalid username or password"})
            tok = secrets.token_hex(20)
            self.tokens.add(tok)
            return {"token": tok}
        if headers.get("X-Opsview-Username") != self.username or headers.get("X-Opsview-Token") not in self.tokens:
            raise Reply(401, {"message": "Token has expired"})
        self.check_forbidden(path)
        kind = path.removeprefix("/rest/config/")
        if kind not in self.data:
            raise Reply(404, {"message": "Not found"})
        rows_all = self.data[kind]
        rows_q = query.get("rows", "50")
        rows = len(rows_all) or 1 if rows_q == "all" else int(rows_q)
        if self.max_rows:
            rows = min(rows, self.max_rows)
        page = int(query.get("page", 1))
        chunk = rows_all[(page - 1) * rows: page * rows] if rows else []
        total_pages = max(1, -(-len(rows_all) // rows)) if rows else 0
        return {"summary": {"rows": str(len(chunk)), "page": str(page), "totalrows": str(len(rows_all)),
                            "totalpages": str(total_pages), "allrows": str(len(rows_all))},
                "list": [{**copy.deepcopy(r), "ref": f"/rest/config/{kind}/{r.get('id', i)}"}
                         for i, r in enumerate(chunk, 1)]}


def env_for(grafana: GrafanaMock | None = None, appd: AppDMock | None = None,
            opsview: OpsviewMock | None = None, appd_auth: str = "oauth") -> dict[str, str]:
    """Environment variables pointing dtmigrate API mode at the given mocks."""
    env = {}
    if grafana:
        env.update(GRAFANA_URL=grafana.url, GRAFANA_TOKEN=grafana.token, GRAFANA_NAMESPACE=grafana.namespace)
    if appd:
        env["APPD_URL"] = appd.url
        if appd_auth == "oauth":
            env.update(APPD_CLIENT_ID=appd.client_id, APPD_CLIENT_SECRET=appd.client_secret)
        else:
            env.update(APPD_USERNAME=appd.user, APPD_PASSWORD=appd.password)
    if opsview:
        env.update(OPSVIEW_URL=opsview.url, OPSVIEW_USERNAME=opsview.username, OPSVIEW_PASSWORD=opsview.password)
    return env


# ------------------------------------------------------------ pytest glue ------
import pytest  # noqa: E402

from dtmigrate.extract import http as _http  # noqa: E402

API_ENV_VARS = ("GRAFANA_URL", "GRAFANA_TOKEN", "GRAFANA_NAMESPACE", "GRAFANA_API", "APPD_URL", "APPD_TOKEN",
                "APPD_CLIENT_ID", "APPD_CLIENT_SECRET", "APPD_ACCOUNT", "APPD_USERNAME", "APPD_PASSWORD",
                "APPD_APPLICATION_ID", "APPD_DASHBOARD_IDS", "OPSVIEW_URL", "OPSVIEW_USERNAME",
                "OPSVIEW_PASSWORD", "OPSVIEW_TOKEN")


@pytest.fixture
def fast_http(monkeypatch):
    """No real sleeping between retries, a clean env, and default settings restored afterwards."""
    for name in API_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(_http.time, "sleep", lambda s: None)
    with _http.configured(backoff=0.01, max_backoff=0.05, retries=3, timeout=5, save_raw=None) as cfg:
        yield cfg


def set_env(monkeypatch, env: dict[str, str]) -> None:
    for k, v in env.items():
        monkeypatch.setenv(k, v)
