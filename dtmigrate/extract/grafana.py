"""Grafana extractor: dashboards (JSON model) and unified alert rules."""
from __future__ import annotations

import json
import logging
import re
import urllib.parse
from pathlib import Path

from .. import promql
from ..layout import flatten_grafana, upgrade_rows
from ..model import Alert, Dashboard, Panel, Threshold, Variable
from . import http
from .http import ApiClient, env, env_opt, settings

log = logging.getLogger("dtmigrate.extract")

PANEL_KINDS = {"timeseries": "timeseries", "graph": "timeseries", "stat": "stat", "singlestat": "stat",
               "gauge": "gauge", "bargauge": "gauge", "text": "text", "row": "row", "table": "table"}
OPERATORS = {"gt": "ABOVE", "lt": "BELOW"}


# ---------- raw loading -------------------------------------------------------
def load_files(folder: Path) -> tuple[list[dict], list[dict]]:
    dashboards, rules = [], []
    for path in sorted(Path(folder, "grafana").glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and "groups" in data:          # file-provisioning export
            for g in data["groups"]:
                rules += [{**r, "folderTitle": g.get("folder", ""), "ruleGroup": g.get("name", "")}
                          for r in g.get("rules", [])]
        elif isinstance(data, list):                              # /api/v1/provisioning/alert-rules
            rules += data
        else:
            dashboards.append(data.get("dashboard", data))
    return dashboards, rules


# ---------- API mode ------------------------------------------------------------
# Generations: "apis" = Grafana 12+ k8s-style /apis/dashboard.grafana.app/<v>/namespaces/<ns>/dashboards,
# "api" = legacy /api/search + /api/dashboards/uid/<uid>. GRAFANA_API=auto (default) detects via GET /apis
# and falls back to /api when the new routes are missing.
V1_PREFERENCE = ("v1", "v1beta1", "v0alpha1")   # v1-schema dashboards; v2 uses a different layout model
DASH_GROUP, FOLDER_GROUP = "dashboard.grafana.app", "folder.grafana.app"
MAX_PAGES = 10_000


def client() -> ApiClient:
    token = env("GRAFANA_TOKEN")
    return ApiClient("Grafana", env("GRAFANA_URL"), http.bearer(
        token, hint_401="GRAFANA_TOKEN must be a valid, unexpired service-account token (glsa_...)",
        hint_403="the service account needs the Viewer role on the dashboards' folders; reading alert "
                 "rules via /api/v1/provisioning needs the alert.provisioning:read permission"))


def _versions(api: ApiClient) -> dict[str, str]:
    """GET /apis (k8s discovery). Returns {group: chosen version}; {} if the server has no /apis."""
    try:
        body = api.get("/apis") or {}
    except http.ApiError as e:
        if e.status in (404, 405, 501):
            return {}
        raise
    chosen = {}
    for g in body.get("groups", []) if isinstance(body, dict) else []:
        offered = [v.get("version") for v in g.get("versions", [])]
        for v in V1_PREFERENCE:
            if v in offered:
                chosen[g.get("name")] = v
                break
    return chosen


def detect_generation(api: ApiClient) -> tuple[str, dict[str, str]]:
    mode = env_opt("GRAFANA_API", "auto").lower()
    if mode not in ("auto", "apis", "api"):
        raise http.ApiError(f"GRAFANA_API must be auto, apis or api (got {mode!r})")
    if mode == "api":
        return "api", {}
    versions = _versions(api)
    if DASH_GROUP in versions:
        return "apis", versions
    if mode == "apis":
        raise http.ApiError(f"Grafana: GRAFANA_API=apis but {DASH_GROUP} (v1 schema) is not served at /apis")
    log.info("Grafana: no %s in /apis discovery; using legacy /api routes", DASH_GROUP)
    return "api", versions


def _k8s_list(api: ApiClient, path: str) -> list[dict]:
    items, token = [], None
    for _ in range(MAX_PAGES):
        params = {"limit": settings().page_size, **({"continue": token} if token else {})}
        body = api.get(path, **params) or {}
        items += body.get("items", [])
        token = (body.get("metadata") or {}).get("continue")
        if not token:
            return items
    raise http.ApiError(f"Grafana: {path} paging did not terminate after {MAX_PAGES} pages")


def _legacy_search(api: ApiClient, kind: str) -> list[dict]:
    """/api/search pages with limit (max 5000) + page (1-based); a short page is the last one."""
    limit, hits = min(settings().page_size, 5000), []
    for page in range(1, MAX_PAGES + 1):
        batch = api.get("/api/search", type=kind, limit=limit, page=page) or []
        hits += batch
        if len(batch) < limit:
            return hits
    raise http.ApiError(f"Grafana: /api/search paging did not terminate after {MAX_PAGES} pages")


def _folder_titles(api: ApiClient, gen: str, versions: dict[str, str], ns: str) -> dict[str, str]:
    if gen == "apis" and FOLDER_GROUP in versions:
        try:
            items = _k8s_list(api, f"/apis/{FOLDER_GROUP}/{versions[FOLDER_GROUP]}/namespaces/{ns}/folders")
            return {i["metadata"]["name"]: (i.get("spec") or {}).get("title", i["metadata"]["name"]) for i in items}
        except http.ApiError as e:
            if e.status != 404:
                raise
    return {h["uid"]: h.get("title", h["uid"]) for h in _legacy_search(api, "dash-folder") if h.get("uid")}


def _is_v2(spec: dict) -> bool:
    return "elements" in spec or isinstance(spec.get("layout"), dict)


def _dashboards_apis(api: ApiClient, version: str, ns: str, folders: dict[str, str]) -> list[dict]:
    out = []
    for item in _k8s_list(api, f"/apis/{DASH_GROUP}/{version}/namespaces/{ns}/dashboards"):
        meta, spec = item.get("metadata") or {}, dict(item.get("spec") or {})
        if _is_v2(spec):
            log.warning("Grafana: dashboard %s is schema v2 (elements/layout); not supported yet, skipped",
                        meta.get("name"))
            continue
        folder_uid = (meta.get("annotations") or {}).get("grafana.app/folder", "")
        spec.pop("id", None)
        out.append({**spec, "uid": meta.get("name", spec.get("uid", "")),
                    "_folder": folders.get(folder_uid, folder_uid) if folder_uid else ""})
    return out


def _dashboards_legacy(api: ApiClient) -> list[dict]:
    out = []
    for hit in _legacy_search(api, "dash-db"):
        body = api.get(f"/api/dashboards/uid/{urllib.parse.quote(hit['uid'], safe='')}") or {}
        meta = body.get("meta") or {}
        dash = dict(body.get("dashboard") or {})
        if _is_v2(dash):
            log.warning("Grafana: dashboard %s is schema v2; not supported yet, skipped", hit["uid"])
            continue
        dash.pop("id", None)   # numeric ids are instance-specific; the uid identifies the dashboard
        # the root "General" folder has an empty folderUid; treat it as no folder
        out.append({**dash, "_folder": meta.get("folderTitle", "") if meta.get("folderUid") else ""})
    return out


def load_api() -> tuple[list[dict], list[dict]]:
    api = client()
    gen, versions = detect_generation(api)
    ns = env_opt("GRAFANA_NAMESPACE", "default")      # OSS org 1 = default, org-<id>, Cloud = stacks-<id>
    folders = _folder_titles(api, gen, versions, ns)
    dashboards = None
    if gen == "apis":
        try:
            dashboards = _dashboards_apis(api, versions[DASH_GROUP], ns, folders)
            log.info("Grafana: %d dashboards via /apis (%s/%s, namespace %s)", len(dashboards), DASH_GROUP,
                     versions[DASH_GROUP], ns)
        except http.ApiError as e:
            if e.status != 404 or env_opt("GRAFANA_API", "auto").lower() == "apis":
                raise
            log.warning("Grafana: /apis dashboard list returned 404 (namespace %s?); falling back to /api", ns)
    if dashboards is None:
        dashboards = _dashboards_legacy(api)
        log.info("Grafana: %d dashboards via legacy /api", len(dashboards))
    rules = api.get("/api/v1/provisioning/alert-rules") or []
    rules = [{**r, "folderTitle": folders.get(r.get("folderUID", ""), r.get("folderUID", ""))} for r in rules]
    files = {"alert-rules.json": rules}
    files.update({f"dashboard-{i:04d}-{http.safe_name(d.get('uid'))}.json": d for i, d in enumerate(dashboards, 1)})
    http.save_raw("grafana", files)
    return dashboards, rules


# ---------- normalisation -----------------------------------------------------
def normalise_dashboard(raw: dict) -> Dashboard:
    d = Dashboard("grafana", raw.get("uid") or str(raw.get("id", "")), raw.get("title", "Untitled"),
                  tags=list(raw.get("tags", [])), folder=raw.get("_folder", ""))
    for var in (raw.get("templating") or {}).get("list", []):
        q = var.get("query")
        q = q.get("query", "") if isinstance(q, dict) else (q or "")
        m = re.search(r"label_values\((?:.*,)?\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\)\s*$", q)
        if var.get("type") == "query" and m:
            d.variables.append(Variable(var["name"], m.group(1), var.get("label") or var["name"]))

    panels = raw.get("panels") or upgrade_rows(raw.get("rows") or [])   # legacy rows[] (schema < 16)
    for p, y in flatten_grafana(panels):
        g = p.get("gridPos") or {}
        defaults = (p.get("fieldConfig") or {}).get("defaults") or {}
        pid = str(p.get("id", f"auto{len(d.panels) + 1}"))
        if any(x.id == pid for x in d.panels):      # legacy rows[] dashboards reuse ids; keep every panel
            pid = f"{pid}-{len(d.panels) + 1}"
        panel = Panel(id=pid, title=p.get("title") or "",
                      kind=PANEL_KINDS.get(p.get("type", ""), "other"), x=g.get("x", 0), y=y,
                      w=g.get("w", 12), h=g.get("h", 8), unit=defaults.get("unit", ""),
                      text=(p.get("options") or {}).get("content", ""), source_type=p.get("type", ""))
        for t in p.get("targets") or []:
            if t.get("expr"):
                panel.queries.append(promql.parse(t["expr"], t.get("refId", "A"), t.get("legendFormat", "")))
        panel.thresholds = _panel_thresholds(defaults.get("thresholds") or {})
        d.panels.append(panel)
    return d


def _panel_thresholds(th: dict) -> list[Threshold]:
    values = [s["value"] for s in th.get("steps", []) if s.get("value") is not None]
    levels = ["warning", "critical"] if len(values) >= 2 else ["critical"]
    return [Threshold(lvl, float(v)) for lvl, v in zip(levels, values[-2:])]


def normalise_alert(rule: dict) -> Alert | None:
    data = rule.get("data", [])
    expr_node = next((n for n in data if (n.get("model") or {}).get("expr")), None)
    if expr_node is None:
        return None
    query = promql.parse(expr_node["model"]["expr"], expr_node.get("refId", "A"))
    labels = dict(rule.get("labels") or {})
    level = "warning" if labels.get("severity", "").lower() == "warning" else "critical"
    alert = Alert("grafana", rule.get("uid", ""), rule.get("title", "Untitled rule"), query,
                  window_minutes=_minutes(rule.get("for", "5m")),
                  alert_on_no_data=rule.get("noDataState") == "Alerting",
                  description=(rule.get("annotations") or {}).get("summary", ""),
                  labels=labels, folder=rule.get("folderTitle", rule.get("folderUID", "")))
    for n in data:
        model = n.get("model") or {}
        for cond in model.get("conditions", []):
            ev = cond.get("evaluator") or {}
            if model.get("type") in ("threshold", "classic_conditions") and ev.get("params"):
                if ev.get("type") in OPERATORS:
                    alert.thresholds.append(Threshold(level, float(ev["params"][0]), OPERATORS[ev["type"]]))
                else:
                    alert.notes.append(f"evaluator '{ev.get('type')}' (range) not supported")
    return alert


def _minutes(duration: str) -> int:
    m = re.fullmatch(r"(\d+)([smh])", str(duration or "").strip())
    if not m:
        return 5
    n, u = int(m.group(1)), m.group(2)
    return max(1, {"s": n // 60, "m": n, "h": n * 60}[u])


def extract(source_dir: Path, mode: str = "file") -> tuple[list[Dashboard], list[Alert]]:
    raw_dash, raw_rules = load_api() if mode == "api" else load_files(source_dir)
    alerts = [a for a in (normalise_alert(r) for r in raw_rules) if a]
    return [normalise_dashboard(d) for d in raw_dash], alerts
