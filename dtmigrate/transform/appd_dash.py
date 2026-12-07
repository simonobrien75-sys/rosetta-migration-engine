"""AppD custom dashboards: series -> DQL through the AppD metric map and entity map (§6).

Each widget series spec (from extract/appd.normalise_dashboard) is resolved into a `Resolved`
translation with its own DQL, so dashboards.transform can place it in a Gen3 tile:

  metricPath (Absolute)          bind {tier}/{bt}/{node}/{backend} from the path, scope via the entity map
  relativeMetricPath + criteria  SpecificEntities -> filter on the mapped entities; AllEntities -> by: split
  Boolean (expression1/2)        one timeseries with two terms and `fieldsAdd value = l[] <op> r[]`
  template dashboards            the concrete node is replaced by a Gen3 variable ($pgi / $host)

Honesty rules (same as the rest of dtmigrate): `exact` only when the metric-map row is exact and the
scope is an approved mapping with nothing approximated; `approximate` with reasons otherwise; an
unmapped entity or metric is `unconvertible` (markdown placeholder, never an unscoped query).
Values are converted back to AppD's display units (Grail µs -> ms, bytes -> MB) in the DQL.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from ..appd.paths import MetricMap
from ..appd.scope import SIMPLE_TS, Resolver, Subject, add_by, render
from ..model import Dashboard
from .queries import APPROX, EXACT, UNCONV, Translation

CRITERIA_AFFECTS = {"BUSINESS_TRANSACTION": "BUSINESS_TRANSACTION_PERFORMANCE",
                    "APPLICATION_COMPONENT": "TIER_NODE_TRANSACTION_PERFORMANCE",
                    "BACKEND": "BACKENDS", "SERVICE_ENDPOINT": "SERVICE_ENDPOINTS"}
SPLIT = {"BUSINESS_TRANSACTION": ["dt.entity.service", "endpoint.name"], "SERVICE_ENDPOINT": ["dt.entity.service", "endpoint.name"],
         "APPLICATION_COMPONENT": ["dt.entity.service"], "BACKEND": ["dt.entity.service"],
         "APPLICATION_COMPONENT_NODE": ["dt.entity.process_group_instance"]}
OPS = {"DIVIDE": "/", "MULTIPLY": "*", "PLUS": "+", "ADD": "+", "MINUS": "-", "SUBTRACT": "-"}
CONF = {"exact": "high", "high": "high", "approximate": "medium", "medium": "medium", "low": "low", "none": "none"}
HEALTH_DQL = ('fetch dt.davis.problems | filter event.status == "ACTIVE" '
              '| fields display_id, event.name, event.category')
EVENTS_DQL = "fetch events | sort timestamp desc | fields timestamp, event.name, event.type | limit 100"


@dataclass
class Resolved(Translation):
    dql: str = ""
    metric: str = ""


def _unconv(reason: str) -> Resolved:
    return Resolved(UNCONV, [reason])


def _display_units(dql: str, row) -> tuple[str, str | None]:
    m = re.match(r"^\s*x\s*\*\s*([\d.]+)\s*$", row.conversion or "")
    if not m or not dql.startswith("timeseries"):
        return dql, None
    return dql + f" | fieldsAdd value = value[] / {m.group(1)}", f"Grail {row.unit_dt} converted back to {row.unit_source}"


def _subject(app: str, bindings: dict, variables: dict[str, str], concrete: str) -> Subject:
    s = Subject(app=app)
    if bindings.get("node"):
        if concrete and bindings["node"] == concrete:
            s.variables = dict(variables)
        else:
            s.nodes = [bindings["node"]]
    elif bindings.get("bt"):
        s.bts, s.tiers = [bindings["bt"]], [bindings["tier"]] if bindings.get("tier") else []
    elif bindings.get("backend"):
        s.backends = [bindings["backend"]]
    elif bindings.get("tier"):
        s.tiers = [bindings["tier"]]
    else:
        s.all = True
    return s


class DashboardResolver:
    def __init__(self, metric_map: MetricMap, resolver: Resolver):
        self.mm, self.res = metric_map, resolver

    def resolve(self, spec: dict, app: str, variables: dict[str, str], concrete: str) -> Resolved:
        if spec["type"] == "expression":
            return self._expression(spec, app, variables, concrete)
        rendered = self._render(spec, app, variables, concrete)
        if isinstance(rendered, Resolved):
            return rendered
        dql, row, target, reasons = rendered
        dql, unit = _display_units(dql, row)
        reasons += [unit] if unit else []
        return self._classify(dql, row, target, reasons)

    def _render(self, spec, app, variables, concrete):
        crit = spec.get("criteria") or {}
        etype = crit.get("entityType", "")
        hit = self.mm.resolve(spec["path"], CRITERIA_AFFECTS.get(etype, "")) if spec["type"] == "relative" \
            else self.mm.match(spec["path"])
        if not hit:
            return _unconv(f"metric path {spec['path']!r} is not in rosetta/appd_metric_map.csv")
        row, bindings = hit[0], hit[1]
        if not row.dql:
            return _unconv(f"{row.pattern}: no Dynatrace query ({row.notes or 'no Grail metric'})")
        reasons = []
        if spec["type"] == "relative":
            s = Subject(app=spec.get("application") or app)
            names = [e.get("entityName", "") for e in crit.get("entityNames") or []]
            specific = crit.get("matchCriteriaType") == "SpecificEntities" and names
            if etype == "BUSINESS_TRANSACTION" and specific:
                s.bts = names
            elif etype == "APPLICATION_COMPONENT" and specific:
                s.tiers = names
            elif etype == "APPLICATION_COMPONENT_NODE" and specific:
                s.nodes = names
            elif etype == "BACKEND" and specific:
                s.backends = names
            else:
                s.all = True
                reasons.append(f"AllEntities -> split by {', '.join(SPLIT.get(etype, ['entity']))}")
        else:
            s = _subject(spec.get("application") or app, bindings, variables, concrete)
            if s.variables:
                reasons.append("template dashboard: the concrete node is replaced by a Gen3 variable "
                               f"({', '.join('$' + v for v in sorted(set(s.variables.values())))})")
        r = render(row.dql, s, self.res, bindings)
        if r.dql is None:
            return _unconv(f"unresolved placeholder(s) {r.missing} in {row.pattern}")
        if r.target.status == "unmapped":
            return _unconv("; ".join(r.target.notes) or "entity not mapped")
        dql = r.dql
        if spec["type"] == "relative":
            dql = add_by(dql, SPLIT.get(etype, []))
        return dql, row, r.target, reasons + r.target.notes

    def _classify(self, dql, row, target, reasons) -> Resolved:
        if row.notes and row.confidence != "exact":
            reasons = [f"{row.grail or row.classic}: {row.notes}"] + reasons
        elif row.confidence != "exact":
            reasons = [f"{row.grail}: {row.confidence} mapping"] + reasons
        exact = row.confidence == "exact" and target.status == "approved" and not reasons
        conf = CONF.get(row.confidence, "low")
        if target.status != "approved":
            conf = "low"
        return Resolved(EXACT if exact else APPROX, reasons, conf, dql=dql, metric=row.grail)

    def _expression(self, spec, app, variables, concrete) -> Resolved:
        op = OPS.get(spec.get("op", ""))
        if not op:
            return _unconv(f"Boolean expression operator {spec.get('op')!r} not supported")
        parts = []
        for side in ("left", "right"):
            if spec[side]["type"] == "expression":
                return _unconv("nested Boolean expressions are not supported")
            r = self._render(spec[side], app, variables, concrete)
            if isinstance(r, Resolved):
                return r
            m = SIMPLE_TS.match(r[0])
            if not m:
                return _unconv(f"{r[1].pattern}: template is not a single timeseries term, cannot combine")
            parts.append((m.group("term"), m.group("filter").strip(), r[1], r[2], r[3]))
        if parts[0][1] != parts[1][1]:
            return _unconv("expression sides resolve to different entity scopes")
        (lt, flt, lrow, target, lr), (rt, _, rrow, _, rr) = parts
        dql = f"timeseries {{l = {lt}, r = {rt}}}, filter: {flt} | fieldsAdd value = l[] {op} r[] | fieldsRemove l, r"
        reasons = [f"AppD Boolean expression ({spec['op']}) -> DQL array arithmetic"] + lr + rr
        if op in "+-" and lrow.conversion != rrow.conversion:
            reasons.append("operands have different units")
        res = self._classify(dql, lrow if lrow.confidence != "exact" else rrow, target, reasons)
        res.status = APPROX if res.ok else res.status
        return res


def resolve_dashboard(d: Dashboard, metric_map: MetricMap, resolver: Resolver) -> None:
    """Fill q.resolved for every AppD series (in place)."""
    variables, concrete = {}, ""
    for v in d.variables:
        if v.label == "appd:APPLICATION_COMPONENT_NODE":
            variables, concrete = {"pgi": "pgi", "host": "host"}, v.title
    dr = DashboardResolver(metric_map, resolver)
    for p in d.panels:
        for q in p.queries:
            if q.spec:
                q.resolved = dr.resolve(q.spec, d.folder, variables, concrete)


def tile_query(kind: str, dqls: list[str]) -> str | None:
    """Gen3 query for an AppD panel; several series are appended into one result."""
    if kind == "healthlist":
        return HEALTH_DQL
    if kind == "events":
        return EVENTS_DQL
    if not dqls:
        return None
    if kind == "pie":    # categorical: one value per entity
        dqls = [q + " | fieldsAdd value = arrayAvg(value) | fieldsAdd entity = entityName(dt.entity.service)"
                       " | fields entity, value" if "by:{dt.entity.service" in q else q for q in dqls]
    out = dqls[0]
    for extra in dqls[1:]:
        out += f"\n| append [{extra}]"
    return out


def gen3_variables(d: Dashboard, used: str) -> list[dict]:
    out = []
    for name, etype in (("pgi", "process_group_instance"), ("host", "host")):
        if f"${name}" in used:
            out.append({"version": 2, "key": name, "type": "query", "visible": True, "editable": True,
                        "multiple": True, "input": f"fetch dt.entity.{etype} | fields id | sort id asc"})
    return out


PANEL_REVIEW = {
    "analytics": "ADQL must be rewritten as DQL over business events or logs",
    "flowmap": "flow map has no tile; use Smartscape / the service flow instead",
    "healthlist": "health rule status -> active Davis problems (fetch dt.davis.problems; field names UNVERIFIED)",
    "other": "unsupported AppD widget type",
}


def panel_markdown(kind: str, title: str, text: str, source_type: str) -> str | None:
    if kind == "link":
        return f"### {title or 'Link'}\n[{text}]({text})" if text else f"### {title or 'Link'}"
    if kind == "analytics":
        return (f"### {title or 'Analytics'}\n**Requires_Manual_Review**: {PANEL_REVIEW['analytics']}.\n\n```sql\n"
                f"{text}\n```")
    if kind == "flowmap":
        return f"### {title or 'Flow map'}\n**Requires_Manual_Review**: {PANEL_REVIEW['flowmap']}."
    return None
