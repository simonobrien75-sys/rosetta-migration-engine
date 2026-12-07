"""AppDynamics extractor: health rules (Alerting API v1) and custom dashboards (export JSON)."""
from __future__ import annotations

import json
import logging
import re
import os
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

from ..layout import overlaps
from ..model import Alert, AppdScope, Condition, Dashboard, MetricRef, Panel, Query, Threshold, Variable
from . import http
from .http import ApiClient, env, env_opt

log = logging.getLogger("dtmigrate.extract")



def appd_dir(folder: Path) -> Path:
    """`<source>/appd` when present, otherwise `<source>` itself (the appd-extended layout)."""
    folder = Path(folder)
    return folder / "appd" if (folder / "appd").is_dir() else folder


def _json_files(folder: Path):
    for path in sorted(Path(folder).glob("*.json")):
        yield path, json.loads(path.read_text(encoding="utf-8"))


def load_files(folder: Path, explicit: bool = False) -> tuple[list[dict], list[dict]]:
    """Health rules and dashboards from `<folder>/appd/*.json` (or `folder` itself, see appd_dir)."""
    rules, dashboards = [], []
    for _, data in _json_files(Path(folder) if explicit else appd_dir(folder)):
        if not isinstance(data, dict):
            continue
        if "healthRules" in data:
            rules += [{**r, "_application": data.get("application", "")} for r in data["healthRules"]]
        elif "widgetTemplates" in data:
            dashboards.append(data)
    return rules, dashboards


@dataclass
class Extras:
    """Everything beyond health rules and dashboards (design section 2), keyed by application: schedules,
    policies, actions and inventory, plus an optional Dynatrace entity export for the matcher."""
    schedules: dict[str, list[dict]] = field(default_factory=dict)
    policies: dict[str, list[dict]] = field(default_factory=dict)
    actions: dict[str, list[dict]] = field(default_factory=dict)
    http_templates: dict[str, list[dict]] = field(default_factory=dict)
    inventory: dict[str, dict[str, list[dict]]] = field(default_factory=dict)
    applications: list[dict] = field(default_factory=list)
    dt_entities: dict | None = None
    folder: str = ""            # file mode: the AppD export folder (entity-map auto-discovery)


INVENTORY_KINDS = {"tiers": "tiers", "nodes": "nodes", "business-transactions": "bts", "backends": "backends"}


def load_extras_files(folder: Path, explicit: bool = False) -> Extras:
    base = Path(folder) if explicit else appd_dir(folder)
    ex = Extras(folder=str(base))
    for _, data in _json_files(base):
        if not isinstance(data, dict):
            continue
        app = data.get("application", "")
        for key, target in (("schedules", ex.schedules), ("policies", ex.policies), ("actions", ex.actions),
                            ("httpRequestTemplates", ex.http_templates)):
            if isinstance(data.get(key), list):
                target.setdefault(app, []).extend(data[key])
    inv = base / "inventory"
    if inv.is_dir():
        for path, data in _json_files(inv):
            if path.stem == "applications" and isinstance(data, list):
                ex.applications = data
            elif isinstance(data, dict) and "hosts" in data and "services" in data:
                ex.dt_entities = data
            else:
                for suffix, kind in INVENTORY_KINDS.items():
                    if path.stem.endswith("-" + suffix) and isinstance(data, list):
                        ex.inventory.setdefault(path.stem[:-len(suffix) - 1], {})[kind] = data
    return ex


TOKEN_PATH = "/controller/api/oauth/access_token"
HEALTH_RULES = "/controller/alerting/rest/v1/applications/{app}/health-rules"
EXPORT = "/controller/CustomDashboardImportExportServlet"
DASHBOARD_LIST = "/controller/restui/dashboards/getAllDashboardsByType/false"   # UI-internal, undocumented
HINT_401 = ("set APPD_CLIENT_ID (apiClientName@account) + APPD_CLIENT_SECRET, or a valid APPD_TOKEN, or "
            "APPD_USERNAME (user@account) + APPD_PASSWORD")
HINT_403 = "the API client / user needs a role with view access to the applications, health rules and dashboards"


class OAuthClientCredentials(http.Auth):
    """AppD API client: POST client_credentials to /controller/api/oauth/access_token; refresh on expiry/401."""
    hint_401, hint_403 = HINT_401, HINT_403

    def __init__(self, client_id: str, secret: str):
        self.client_id, self.secret = client_id, secret
        self.token, self.expires = "", 0.0

    def _fetch(self, api: ApiClient) -> None:
        body = urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": self.client_id,
                                       "client_secret": self.secret}).encode()
        try:
            resp = api.post_auth(TOKEN_PATH, body, "application/x-www-form-urlencoded") or {}
        except http.ApiError as e:
            if e.status in (400, 401, 403):
                raise http.ApiError(f"AppDynamics: OAuth token request rejected (HTTP {e.status}); check "
                                    "APPD_CLIENT_ID is apiClientName@accountName and APPD_CLIENT_SECRET is "
                                    "current", e.status) from None
            raise
        if not resp.get("access_token"):
            raise http.ApiError("AppDynamics: OAuth response had no access_token")
        self.token = resp["access_token"]
        self.expires = time.monotonic() + max(30, int(resp.get("expires_in", 300))) - 20

    def headers(self, api):
        if not self.token or time.monotonic() >= self.expires:
            self._fetch(api)
        return {"Authorization": f"Bearer {self.token}"}

    def refresh(self, api):
        self.token = ""
        self._fetch(api)
        return True

    def secrets(self):
        return [s for s in (self.secret, self.token) if s]


def auth() -> http.Auth:
    if env_opt("APPD_CLIENT_ID") or env_opt("APPD_CLIENT_SECRET"):
        cid, account = env("APPD_CLIENT_ID"), env_opt("APPD_ACCOUNT")
        if "@" not in cid and account:
            cid = f"{cid}@{account}"
        return OAuthClientCredentials(cid, env("APPD_CLIENT_SECRET"))
    if env_opt("APPD_TOKEN"):
        return http.bearer(env("APPD_TOKEN"), hint_401=HINT_401, hint_403=HINT_403)
    if env_opt("APPD_USERNAME"):
        return http.basic(env("APPD_USERNAME"), env("APPD_PASSWORD"), hint_401=HINT_401, hint_403=HINT_403)
    raise http.ApiError(f"AppDynamics API mode needs credentials: {HINT_401}")


def _applications(api: ApiClient) -> list[tuple[str, str]]:
    """[(id, name)] for APPD_APPLICATION_ID (comma-separated ids or names), or every application."""
    apps = api.get("/controller/rest/applications", output="JSON") or []
    by_id = {str(a.get("id")): a.get("name", str(a.get("id"))) for a in apps}
    wanted = [w.strip() for w in env_opt("APPD_APPLICATION_ID").split(",") if w.strip()]
    if not wanted:
        return list(by_id.items())
    by_name = {v: k for k, v in by_id.items()}
    out = []
    for w in wanted:
        if w in by_id:
            out.append((w, by_id[w]))
        elif w in by_name:
            out.append((by_name[w], w))
        else:
            raise http.ApiError(f"AppDynamics: application {w!r} not found (APPD_APPLICATION_ID)")
    return out


def _dashboard_ids(api: ApiClient) -> list[str]:
    if "APPD_DASHBOARD_IDS" in os.environ:   # explicit list (possibly empty = skip dashboards)
        return [i.strip() for i in os.environ["APPD_DASHBOARD_IDS"].split(",") if i.strip()]
    try:  # undocumented UI endpoint; may need a browser session, so failure is expected and non-fatal
        return [str(d["id"]) for d in api.get(DASHBOARD_LIST) or [] if "id" in d]
    except http.ApiError as e:
        log.warning("AppDynamics: dashboard list endpoint unavailable (HTTP %s); set APPD_DASHBOARD_IDS to the "
                    "dashboard ids from the UI URLs to export dashboards", e.status)
        return []


POLICIES = "/controller/alerting/rest/v1/applications/{app}/policies"
SCHEDULES = "/controller/alerting/rest/v1/applications/{app}/schedules"
ACTIONS = "/controller/actions/{app}"
INVENTORY = "/controller/rest/applications/{app}/{kind}"


def _optional(api: ApiClient, path: str, what: str, **params):
    """GET that tolerates 400/404 (endpoint absent on this controller version): warns, returns None."""
    try:
        return api.get(path, **params)
    except http.ApiError as e:
        if e.status in (400, 404):
            log.warning("AppDynamics: %s not available (HTTP %s at %s); skipped", what, e.status, path)
            return None
        raise


def _list_detail(api: ApiClient, base: str, what: str) -> list[dict]:
    listing = _optional(api, base, what)
    if not isinstance(listing, list):
        return []
    return [api.get(f"{base}/{i['id']}") if "id" in i else i for i in listing]


def load_api(extras: "Extras | None" = None) -> tuple[list[dict], list[dict]]:
    """Health rules via the documented Alerting API; dashboards via the export servlet. When `extras` is
    given it is filled with schedules, policies, actions (config export) and inventory (application model)."""
    api = ApiClient("AppDynamics", env("APPD_URL"), auth())
    rules, files = [], {}
    for n, (app_id, app_name) in enumerate(_applications(api), 1):
        quoted = urllib.parse.quote(app_id, safe="")
        base = HEALTH_RULES.format(app=quoted)
        detail = [api.get(f"{base}/{r['id']}") for r in api.get(base) or []]
        rules += [{**r, "_application": app_name} for r in detail]
        files[f"health-rules-{n:03d}-{http.safe_name(app_name)}.json"] = {"application": app_name,
                                                                          "healthRules": detail}
        if extras is not None:
            files.update(_extras_api(api, extras, n, quoted, app_name))
    dashboards = []
    for d_id in _dashboard_ids(api):
        body = api.get(EXPORT, dashboardId=d_id)
        for d in body if isinstance(body, list) else [body]:
            if isinstance(d, dict) and "widgetTemplates" in d:
                dashboards.append(d)
                files[f"dashboard-{len(dashboards):04d}-{http.safe_name(d.get('name', d_id))}.json"] = d
            else:
                log.warning("AppDynamics: dashboard %s export has no widgetTemplates; skipped", d_id)
    log.info("AppDynamics: %d health rules, %d dashboards", len(rules), len(dashboards))
    http.save_raw("appd", files)
    return rules, dashboards


def _extras_api(api: ApiClient, ex: "Extras", n: int, app_id: str, app_name: str) -> dict[str, object]:
    files: dict[str, object] = {}
    tag = f"{n:03d}-{http.safe_name(app_name)}"
    for key, path, target in (("schedules", SCHEDULES, ex.schedules), ("policies", POLICIES, ex.policies)):
        items = _list_detail(api, path.format(app=app_id), key)
        if items:
            target.setdefault(app_name, []).extend(items)
            files[f"{key}-{tag}.json"] = {"application": app_name, key: items}
    actions = _optional(api, ACTIONS.format(app=app_id), "action export")
    if isinstance(actions, list) and actions:
        ex.actions.setdefault(app_name, []).extend(actions)
        files[f"actions-{tag}.json"] = {"application": app_name, "actions": actions}
    name = urllib.parse.quote(app_name, safe="")
    for suffix, kind in INVENTORY_KINDS.items():
        items = _optional(api, INVENTORY.format(app=name, kind=suffix), f"{suffix} inventory", output="JSON")
        if isinstance(items, list) and items:
            ex.inventory.setdefault(app_name, {})[kind] = items
            files[f"inventory/{app_name}-{suffix}.json"] = items
    return files


# ---------- normalisation: health rules ----------------------------------------------------
COMPARE = {"GREATER_THAN_SPECIFIC_VALUE": "ABOVE", "LESS_THAN_SPECIFIC_VALUE": "BELOW"}
AGG = {"VALUE": "avg", "SUM": "sum", "MINIMUM": "min", "MAXIMUM": "max", "MIN": "min", "MAX": "max",
       "COUNT": "count", "CURRENT": "avg", "GROUP_COUNT": "count"}


def _metric_query(path: str, agg: str = "VALUE") -> Query:
    return Query("appd", path, metrics=[MetricRef(path)] if path else [], aggregation=AGG.get(agg, "avg"))


def _pattern(pm: dict | None):
    return (pm.get("matchTo", ""), pm.get("matchValue", ""), bool(pm.get("shouldNot"))) if pm else None


def parse_scope(affects: dict) -> AppdScope:
    """Every scope sub-object of the Health Rule API `affects` block (docs/appd-workstream.md section 1.2)."""
    a = affects or {}
    s = AppdScope(entity_type=a.get("affectedEntityType", ""))
    bt = a.get("affectedBusinessTransactions") or {}
    if bt:
        scope = bt.get("businessTransactionScope", "")
        s.level = {"ALL_BUSINESS_TRANSACTIONS": "ALL", "SPECIFIC_BUSINESS_TRANSACTIONS": "SPECIFIC",
                   "BUSINESS_TRANSACTIONS_IN_SPECIFIC_TIERS": "TIERS",
                   "BUSINESS_TRANSACTIONS_MATCHING_PATTERN": "PATTERN",
                   "BUSINESS_TRANSACTIONS_BY_TAGS": "TAGS"}.get(scope, scope)
        s.bts = list(bt.get("businessTransactions") or [])
        s.tiers = list(bt.get("specificTiers") or [])
        s.pattern = _pattern(bt.get("patternMatcher"))
    ents = a.get("affectedEntities") or {}
    if ents:
        s.tier_or_node = ents.get("tierOrNode", "")
        s.node_type = ents.get("typeofNode", "")
        tiers, nodes = ents.get("affectedTiers") or {}, ents.get("affectedNodes") or {}
        if s.tier_or_node == "NODE_AFFECTED_ENTITIES":
            scope = nodes.get("affectedNodeScope", "ALL_NODES")
            s.level = {"ALL_NODES": "ALL", "SPECIFIC_NODES": "NODES", "NODES_OF_SPECIFIC_TIERS": "TIERS",
                       "NODES_MATCHING_PATTERN": "PATTERN", "NODE_PROPERTY_VARIABLE_MATCHER": "PROPERTY",
                       "NODES_BY_TAGS": "TAGS"}.get(scope, scope)
            s.nodes = list(nodes.get("nodes") or [])
            s.tiers = list(nodes.get("specificTiers") or [])
            s.pattern = _pattern(nodes.get("patternMatcher"))
        else:
            scope = tiers.get("affectedTierScope", "ALL_TIERS")
            s.level = {"ALL_TIERS": "ALL", "SPECIFIC_TIERS": "TIERS", "TIERS_BY_TAGS": "TAGS"}.get(scope, scope)
            s.tiers = list(tiers.get("tiers") or [])
    servers = a.get("affectedServers") or {}
    if servers:
        scope = servers.get("serversScope", "ALL_SERVERS_IN_APPLICATION")
        s.level = "TIERS" if "TIERS" in scope else "SPECIFIC" if "SPECIFIC" in scope else "ALL"
        s.tiers = list(servers.get("specificTiers") or [])
        s.nodes = list(servers.get("servers") or [])
    backends = a.get("affectedBackends") or {}
    if backends:
        s.level = "SPECIFIC" if "SPECIFIC" in backends.get("backendScope", "") else "ALL"
        s.backends = list(backends.get("backends") or [])
    errors = a.get("affectedErrors") or {}
    if errors:
        scope = errors.get("errorScope", "ALL_ERRORS")
        s.level = "SPECIFIC" if scope == "SPECIFIC_ERRORS" else "PATTERN" if "PATTERN" in scope else "ALL"
        s.errors = list(errors.get("errors") or [])
        s.tiers = list(errors.get("tiers") or [])
    if s.entity_type == "SERVICE_ENDPOINTS":
        scope = a.get("serviceEndpointScope", "ALL_SERVICE_ENDPOINTS")
        s.level = ("TIERS" if "TIERS" in scope else "SPECIFIC" if "SPECIFIC" in scope else
                   "PATTERN" if "PATTERN" in scope else "ALL")
        s.tiers = list(a.get("specificTiers") or [])
        s.bts = list(a.get("serviceEndpoints") or [])
    if s.entity_type == "JMX":
        jmx = a.get("affectedJmxInstanceNames") or {}
        s.level = "SPECIFIC" if "SPECIFIC" in jmx.get("affectedJmxInstanceScope", "") else "ALL"
        s.entity_name = ",".join(jmx.get("jmxInstance") or [])
        s.metric_root = a.get("metricPath", "")
    if s.entity_type == "CUSTOM":
        s.level = "SPECIFIC" if a.get("entityScope") == "SPECIFIC_ENTITY_PERFORMANCE" else "ALL"
        s.entity_name = a.get("affectedEntityName", "")
        s.tier_or_node = a.get("entityType", "")
    if s.entity_type == "OVERALL_APPLICATION_PERFORMANCE":
        s.level = "ALL"
    if not s.level:
        s.level = "ALL"
    return s


def parse_condition(cond: dict, metric_root: str = "") -> Condition:
    detail = cond.get("evalDetail") or {}
    ev = detail.get("metricEvalDetail") or {}
    c = Condition(cond.get("shortName", "A"), cond.get("name", ""), agg=detail.get("metricAggregateFunction", "VALUE"),
                  no_data=bool(cond.get("evaluateToTrueOnNoData")))
    path = detail.get("metricPath", "")
    c.path = f"{metric_root}|{path}" if metric_root and path and not path.startswith(metric_root) else path
    if detail.get("evalDetailType") == "METRIC_EXPRESSION":
        c.kind, c.expression = "expression", detail.get("metricExpression", "")
        variables = detail.get("metricExpressionVariables") or []
        c.vars = [(v.get("variableName", ""), v.get("metricPath", ""), v.get("metricAggregateFunction", "VALUE"))
                  for v in variables]
        c.agg = (variables or [{}])[0].get("metricAggregateFunction", "VALUE")
    if ev.get("metricEvalDetailType") == "BASELINE_TYPE":
        c.kind = "baseline" if c.kind == "static" else "expression_baseline"
        c.baseline_cond, c.baseline_name = ev.get("baselineCondition", ""), ev.get("baselineName", "")
        c.baseline_unit = ev.get("baselineUnit", "")
        c.op = {"GREATER_THAN_BASELINE": "ABOVE", "LESS_THAN_BASELINE": "BELOW"}.get(c.baseline_cond, "")
    else:
        c.op = COMPARE.get(ev.get("compareCondition", ""), "")
    if ev.get("compareValue") is not None:
        c.value = float(ev["compareValue"])
    return c


def normalise_rule(rule: dict) -> list[Alert]:
    """One Alert per (rule, severity) carrying ALL its conditions and the aggregation (ANY/ALL/CUSTOM).
    Splitting conditions into separate alerts would turn ALL (AND) into OR, so it is never done here."""
    out = []
    crit = rule.get("evalCriterias") or {}
    scope = parse_scope(rule.get("affects") or {})
    for level, key in (("critical", "criticalCriteria"), ("warning", "warningCriteria")):
        c = crit.get(key)
        if not c or not c.get("conditions"):
            continue
        raw_conds = c.get("conditions", [])
        conds = [parse_condition(x, scope.metric_root) for x in raw_conds]
        sc = AppdScope(**dict(scope.__dict__))
        emc = (next((x.get("evalMatchingCriteria") for x in raw_conds if x.get("evalMatchingCriteria")), None)
               or rule.get("evalMatchingCriteria"))
        if emc:
            sc.match_type, sc.match_value = emc.get("matchType", ""), emc.get("value")
        first = conds[0]
        alert = Alert(
            "appd", f"{rule.get('id', '')}-{level}", rule.get("name", "AppD health rule"),
            _metric_query(first.path or (first.vars[0][1] if first.vars else ""), first.agg),
            thresholds=[Threshold(level, x.value, x.op) for x in conds
                        if x.kind == "static" and x.op and x.value is not None],
            window_minutes=int(rule.get("useDataFromLastNMinutes") or 5),
            alert_on_no_data=any(x.no_data for x in conds),
            description=rule.get("description", "") or "", folder=rule.get("_application", ""),
            labels={"affects": sc.entity_type}, level=level, scope=sc, conditions=conds,
            aggregation=(c.get("conditionAggregationType") or "ALL").upper(),
            expression=c.get("conditionExpression", "") or "", schedule=rule.get("scheduleName", "") or "",
            enabled=rule.get("enabled", True) is not False, rule_id=str(rule.get("id", "")))
        if rule.get("waitTimeAfterViolation"):
            alert.notes.append(f"waitTimeAfterViolation {rule['waitTimeAfterViolation']} min has no Dynatrace "
                               "equivalent (Davis merges repeated events into one problem)")
        out.append(alert)
    return out


# ---------- normalisation: custom dashboards ----------------------------------------------
WIDGET_KINDS = {"timeseriesgraph": "timeseries", "graph": "timeseries", "metriclabel": "stat", "metricvalue": "stat",
                "gauge": "gauge", "pie": "pie", "list": "table", "table": "table", "healthlist": "healthlist",
                "eventlist": "events", "text": "text", "iframe": "link", "image": "link", "analytics": "analytics",
                "flowmap": "flowmap"}
ROW_ASPECT = 1.0      # Gen3 row height / column width; UNVERIFIED, calibrate from a `monaco download`
GRID_COLUMNS = 12     # AppD CANVAS_TYPE_GRID column count assumption (UNVERIFIED)


def widget_kind(widget_type: str) -> str:
    """Tolerant: lowercase and strip a 'widget' suffix, so Gauge == GaugeWidget."""
    return WIDGET_KINDS.get(re.sub(r"widget$", "", (widget_type or "").lower()), "other")


def _series_spec(expr, criteria):
    if not isinstance(expr, dict):
        return None
    if (expr.get("metricExpressionType") or "").lower() == "boolean" or expr.get("expression1"):
        left, right = _series_spec(expr.get("expression1"), criteria), _series_spec(expr.get("expression2"), criteria)
        op = ((expr.get("operator") or {}).get("type") or "").upper()
        return {"type": "expression", "op": op, "left": left, "right": right} if left and right else None
    if expr.get("metricPath"):
        return {"type": "path", "path": expr["metricPath"], "func": expr.get("functionType") or "VALUE"}
    if expr.get("relativeMetricPath"):
        return {"type": "relative", "path": expr["relativeMetricPath"], "criteria": criteria or {},
                "func": expr.get("functionType") or "VALUE"}
    return None


def _spec_text(spec: dict) -> str:
    if spec["type"] == "expression":
        return f"({_spec_text(spec['left'])}) {spec['op']} ({_spec_text(spec['right'])})"
    if spec["type"] == "relative":
        c = spec.get("criteria") or {}
        names = ", ".join(e.get("entityName", "") for e in c.get("entityNames") or [])
        return (f"{c.get('entityType', '?')}[{c.get('matchCriteriaType', 'AllEntities')}"
                f"{': ' + names if names else ''}]|{spec['path']}")
    return spec["path"]


def _spec_paths(spec: dict) -> list[str]:
    return _spec_paths(spec["left"]) + _spec_paths(spec["right"]) if spec["type"] == "expression" else [spec["path"]]


def grid_layout(raw: dict) -> list[tuple[int, int, int, int]]:
    """AppD widget geometry -> Gen3 24-column (x, y, w, h), before the ownership header (section 6.3)."""
    widgets = raw.get("widgetTemplates") or []
    rects = []
    if raw.get("canvasType") == "CANVAS_TYPE_GRID":
        cols = max([w.get("x", 0) + w.get("width", 1) for w in widgets] or [GRID_COLUMNS])
        f = 24 / (GRID_COLUMNS if cols <= GRID_COLUMNS else cols)
        # rows scale like columns: the fixture _expected layouts give y/h x2 on a 12-col grid, not the x1 of
        # the design's "x (24/cols) x 0.5" (which made tiles half as tall as AppD's square cells)
        for w in widgets:
            rects.append((round(w.get("x", 0) * f), round(w.get("y", 0) * f),
                          max(1, round(w.get("width", 1) * f)), max(2, round(w.get("height", 1) * f))))
    else:
        width = float(raw.get("width") or 1440)
        row_px = width / 24 * ROW_ASPECT
        for w in widgets:
            rects.append((round(w.get("x", 0) / width * 24), round(w.get("y", 0) / row_px),
                          max(1, round(w.get("width", 300) / width * 24)), max(2, round(w.get("height", 200) / row_px))))
    clamped = []
    for x, y, wd, h in rects:
        x = min(max(0, x), 23)
        clamped.append((x, y, min(wd, 24 - x), h))
    return gravity(clamped)


def gravity(rects: list[tuple[int, int, int, int]]) -> list[tuple[int, int, int, int]]:
    """Top-down overlap resolution: in (y, x) order, push a tile below anything it overlaps."""
    placed: dict[int, tuple[int, int, int, int]] = {}
    for i in sorted(range(len(rects)), key=lambda i: (rects[i][1], rects[i][0])):
        x, y, w, h = rects[i]
        while True:
            hit = [p for p in placed.values() if overlaps((x, y, w, h), p)]
            if not hit:
                break
            y = max(p[1] + p[3] for p in hit)
        placed[i] = (x, y, w, h)
    return [placed[i] for i in range(len(rects))]


def normalise_dashboard(raw: dict) -> Dashboard:
    series = [s for w in raw.get("widgetTemplates") or [] for s in w.get("dataSeriesTemplates") or []]
    app = next(((s.get("metricMatchCriteriaTemplate") or {}).get("applicationName") for s in series
                if (s.get("metricMatchCriteriaTemplate") or {}).get("applicationName")), "")
    d = Dashboard("appd", str(raw.get("id") or raw.get("name")), raw.get("name", "AppD dashboard"), folder=app or "")
    tmpl = raw.get("templateEntityType") or ""
    if raw.get("template") and tmpl:
        concrete = next((e.get("entityName", "") for e in raw.get("associatedEntityTemplates") or []), "")
        d.variables.append(Variable("pgi" if tmpl == "APPLICATION_COMPONENT_NODE" else "service", f"appd:{tmpl}",
                                    concrete))
    for i, (w, (x, y, wd, h)) in enumerate(zip(raw.get("widgetTemplates", []), grid_layout(raw)), 1):
        kind = widget_kind(w.get("widgetType", ""))
        queries = []
        for n, s in enumerate(w.get("dataSeriesTemplates") or []):
            mm = s.get("metricMatchCriteriaTemplate") or {}
            spec = _series_spec(mm.get("metricExpressionTemplate"), mm.get("entityMatchCriteria"))
            if spec is None:
                continue
            q = Query("appd", _spec_text(spec), ref_id=chr(65 + n % 26),
                      metrics=[MetricRef(p) for p in _spec_paths(spec)],
                      aggregation=AGG.get(spec.get("func") or "VALUE", "avg"),
                      has_arithmetic=spec["type"] == "expression", legend=s.get("name", "") or "")
            q.spec = {**spec, "application": mm.get("applicationName", "") or app}
            queries.append(q)
        text = w.get("text") or ""
        if kind == "link":
            text = w.get("url") or w.get("imageURL") or ""
        elif kind == "analytics":
            text = "\n".join(w.get("adqlQueries") or [])
        d.panels.append(Panel(id=str(i), title=w.get("title") or w.get("label") or "", kind=kind, x=x, y=y, w=wd, h=h,
                              queries=queries, text=text, unit=w.get("unit") or "", source_type=w.get("widgetType", "")))
    return d


def extract(source_dir: Path, mode: str = "file") -> tuple[list[Dashboard], list[Alert]]:
    rules, dashboards = load_api() if mode == "api" else load_files(source_dir)
    return [normalise_dashboard(d) for d in dashboards], [a for r in rules for a in normalise_rule(r)]


def extract_bundle(source_dir: Path, mode: str = "file", folder: Path | None = None):
    """(dashboards, alerts, extras) for the AppD pipeline. `folder` overrides <source>/appd (--appd-dir)."""
    if mode == "api":
        extras = Extras()
        rules, dashboards = load_api(extras)
    else:
        base, explicit = (Path(folder), True) if folder else (Path(source_dir), False)
        rules, dashboards = load_files(base, explicit)
        extras = load_extras_files(base, explicit)
    return [normalise_dashboard(d) for d in dashboards], [a for r in rules for a in normalise_rule(r)], extras
