"""Entity scoping and DQL template rendering for the AppD path (docs/appd-workstream.md §4, §7, task 6).

A `Subject` says *what* an AppD rule or widget series is about (application, tiers, BTs, nodes,
backends, a BT name pattern, or a Gen3 dashboard variable). `Resolver` turns it into a DQL predicate
for each entity clause of a metric-map template, using the entity map. Every predicate carries the
weakest mapping status behind it: `approved` (deployable), `suggested` (generated, `skip: true`), or
`unmapped`. An unmapped entity never yields an unscoped query: the clause becomes a sentinel
(`dt.entity.service == "UNMAPPED:tier:Payment"`) that matches nothing until a human fixes the map.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .entities import EntityMap

STATUS_RANK = {"approved": 0, "suggested": 1, "unmapped": 2}
CONF_RANK = {"manual": 4, "high": 3, "medium": 2, "low": 1, "none": 0, "skip": 0, "": 0}
TECH = {"JAVA_NODES": {"APP_AGENT"}, "DOT_NET_NODES": {"DOT_NET_APP_AGENT"}, "PHP_NODES": {"PHP_APP_AGENT"}}
ENTITY_TYPE = {"dt.entity.service": "SERVICE", "dt.entity.host": "HOST",
               "dt.entity.process_group_instance": "PROCESS_GROUP_INSTANCE"}

# metric-map template entity clauses -> clause kind (order matters: longest first)
CLAUSES = [
    ("bt", re.compile(r'dt\.entity\.service == "\{service\}" and endpoint\.name == "\{endpoint\}"')),
    ("bt", re.compile(r'dt\.entity\.service == "\{service\}" and in\(endpoint\.name, array\(\{endpoints\}\)\)')),
    ("app", re.compile(r'in\(dt\.entity\.service, array\(\{app_services\}\)\)')),
    ("service", re.compile(r'dt\.entity\.service == "\{service\}"')),
    ("host", re.compile(r'dt\.entity\.host == "\{host\}"')),
    ("pgi", re.compile(r'dt\.entity\.process_group_instance == "\{pgi\}"')),
    ("db_service", re.compile(r'dt\.entity\.service == "\{db_service\}"')),
    ("db_namespace", re.compile(r'db\.namespace == "\{db_namespace\}"')),
]
SIMPLE_TS = re.compile(r"^timeseries value = (?P<term>.+?), filter: (?P<filter>[^|]+)$")
VOLUME_ALL = re.compile(r'\s*\|\s*fieldsAdd disk = entityName\(dt\.entity\.disk\)\s*\|\s*filter disk == "\{volume\}"')


def q(s: str) -> str:
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


def ids_pred(dim: str, ids: list[str]) -> str:
    ids = list(dict.fromkeys(ids))
    return f"{dim} == {q(ids[0])}" if len(ids) == 1 else f"in({dim}, array({', '.join(q(i) for i in ids)}))"


def selector_pred(dim: str, selector: str) -> str:
    return f"in({dim}, classicEntitySelector({q(selector)}))"


@dataclass
class Target:
    pred: str
    status: str = "approved"
    confidence: str = "high"
    notes: list[str] = field(default_factory=list)
    matched: list[dict] = field(default_factory=list)   # {appd, dt, status, confidence, score}


def _combine(parts: list[Target], joiner: str) -> Target:
    status = max((p.status for p in parts), key=STATUS_RANK.get, default="unmapped")
    conf = min((p.confidence for p in parts), key=lambda c: CONF_RANK.get(c, 0), default="none")
    preds = [p.pred for p in parts if p.pred]
    pred = preds[0] if len(preds) == 1 else joiner.join(f"({p})" for p in preds)
    return Target(pred, status, conf, [n for p in parts for n in p.notes], [m for p in parts for m in p.matched])


@dataclass
class Subject:
    app: str = ""
    all: bool = False
    tiers: list[str] = field(default_factory=list)
    bts: list[str] = field(default_factory=list)
    nodes: list[str] = field(default_factory=list)
    backends: list[str] = field(default_factory=list)
    pattern: tuple | None = None
    node_type: str = ""
    variables: dict[str, str] = field(default_factory=dict)   # clause kind -> Gen3 variable name


class Resolver:
    def __init__(self, emap: EntityMap | None, inventory: dict | None = None, app_tag: str = "appd.application"):
        self.emap = emap or EntityMap()
        self.inventory = inventory or {}
        self.app_tag = app_tag

    # ---- single entities
    def _row(self, kind, name, app, tier="", dt_type=None) -> Target:
        row = self.emap.best(kind, name, app, tier, dt_type)
        label = f"{kind}:{name}"
        if row is None:
            dim = dt_type if dt_type and dt_type.startswith("dt.entity.") else "dt.entity.service"
            return Target(f"{dim} == {q('UNMAPPED:' + label)}", "unmapped", "none",
                          [f"{label} has no approved/suggested row in the entity map"],
                          [{"appd": label, "dt": None, "status": "unmapped", "confidence": "none", "score": ""}])
        m = {"appd": label, "dt": (row["dt_entity_id"] or row["dt_entity_name"]) + (f"|{row['dt_endpoint']}" if row["dt_endpoint"] else ""),
             "status": row["status"], "confidence": row["confidence"], "score": row["score"]}
        notes = [] if row["status"] == "approved" else [f"{label} -> {m['dt']} is {row['status']} "
                                                         f"({row['confidence'] or '?'} confidence); approve it in the entity map"]
        return Target("", "approved" if row["status"] == "approved" else "suggested", row["confidence"] or "none",
                      notes, [m]), row

    def _ids(self, kind, names, app, dt_type, dim, tier="") -> Target:
        parts, ids = [], []
        for n in names:
            r = self._row(kind, n, app, tier, dt_type)
            if isinstance(r, Target):      # unmapped
                parts.append(r)
            else:
                t, row = r
                ids.append(row["dt_entity_id"])
                parts.append(t)
        found = [p for p in parts if p.status != "unmapped"]
        t = _combine(parts, " or ") if parts else Target("", "unmapped", "none", ["no entities in scope"])
        t.pred = ids_pred(dim, ids) if ids else next((p.pred for p in parts if p.status == "unmapped"),
                                                     f"{dim} == {q('UNMAPPED:' + kind)}")
        if ids and len(found) < len(parts):
            t.notes.append("scope narrowed to the mapped entities only")
        return t

    def _tag(self, app: str, dim: str) -> Target | None:
        r = self._row("application", app, app, "", "tag") if app else None
        if not r or isinstance(r, Target):
            return None
        t, row = r
        tag = row["dt_entity_name"] or f"{self.app_tag}:{app}"
        t.pred = selector_pred(dim, f'type({ENTITY_TYPE[dim]}),tag("{tag}")')
        return t

    # ---- clause kinds
    def services(self, s: Subject) -> Target:
        if s.tiers:
            return self._ids("tier", s.tiers, s.app, "dt.entity.service", "dt.entity.service")
        return self.app_services(s)

    def app_services(self, s: Subject) -> Target:
        t = self._tag(s.app, "dt.entity.service")
        if t:
            return t
        tiers = [x["name"] for x in self.inventory.get(s.app, {}).get("tiers", [])] or self.emap.tiers(s.app)
        if not tiers:
            return Target(f"dt.entity.service == {q('UNMAPPED:application:' + s.app)}", "unmapped", "none",
                          [f"application {s.app!r}: no application tag row and no tiers to build the service list"],
                          [{"appd": f"application:{s.app}", "dt": None, "status": "unmapped", "confidence": "none",
                            "score": ""}])
        return self._ids("tier", tiers, s.app, "dt.entity.service", "dt.entity.service")

    def bts(self, s: Subject) -> Target:
        if s.variables.get("service"):
            return Target(f"in(dt.entity.service, array(${s.variables['service']}))", "approved", "medium")
        if s.bts:
            groups: dict[str, list[str]] = {}
            parts = []
            for bt in s.bts:
                r = self._row("bt", bt, s.app, s.tiers[0] if len(s.tiers) == 1 else "", "endpoint")
                if isinstance(r, Target):
                    parts.append(r)
                    continue
                t, row = r
                parts.append(t)
                groups.setdefault(row["dt_entity_id"], []).append(row["dt_endpoint"])
            t = _combine(parts, " or ")
            preds = [f"dt.entity.service == {q(svc)} and in(endpoint.name, array({', '.join(q(e) for e in eps)}))"
                     for svc, eps in groups.items()]
            if not preds:
                t.pred = next(p.pred for p in parts if p.status == "unmapped")
            else:
                t.pred = preds[0] if len(preds) == 1 else " or ".join(f"({p})" for p in preds)
                if len(groups) and any(p.status == "unmapped" for p in parts):
                    t.notes.append("scope narrowed to the mapped BTs only")
            return t
        base = self.services(s)
        if s.pattern:
            pat = pattern_pred(*s.pattern)
            if pat is None:
                # never fall back to the broader tier/application scope: that would widen the rule silently
                return Target(f"dt.entity.service == {q('UNMAPPED:bt-pattern:' + s.pattern[0])}", "unmapped", "none",
                              base.notes + [f"BT pattern {s.pattern[0]} has no DQL form"], base.matched)
            base.pred = f"({base.pred}) and {pat}"
            base.notes.append("BT pattern applied to endpoint.name; AppD BT names and Dynatrace endpoint names "
                              "(often 'METHOD /path') may differ")
            base.confidence = min(base.confidence, "medium", key=lambda c: CONF_RANK.get(c, 0))
        return base

    def _tiers_of_type(self, s: Subject) -> list[str]:
        tiers = s.tiers
        wanted = TECH.get(s.node_type)
        inv = {t["name"]: t for t in self.inventory.get(s.app, {}).get("tiers", [])}
        if wanted and inv:
            tiers = [t for t in tiers if t not in inv or inv[t].get("agentType") in wanted]
        return tiers

    def nodes_of(self, s: Subject, tiers: list[str]) -> list[tuple[str, str]]:
        return [(n["name"], n.get("tierName", "")) for n in self.inventory.get(s.app, {}).get("nodes", [])
                if n.get("tierName") in tiers]

    def process(self, s: Subject, dim: str) -> Target:
        """pgi / host clauses: nodes -> node rows; tiers -> tier PG row (classic selector), else the tier's
        nodes from the inventory; application -> application tag."""
        var = s.variables.get("pgi" if dim.endswith("instance") else "host")
        if var:
            return Target(f"in({dim}, array(${var}))", "approved", "medium")
        if s.nodes:
            return self._ids("node", s.nodes, s.app, dim, dim)
        if s.tiers:
            tiers = self._tiers_of_type(s)
            if not tiers:
                return Target(f"{dim} == {q('UNMAPPED:no-tier-of-' + s.node_type)}", "unmapped", "none",
                              [f"no tier in scope runs {s.node_type}"])
            pgs = [self.emap.best("tier", t, s.app, t, "dt.entity.process_group") for t in tiers]
            if all(pgs):
                t = _combine([Target("", "approved" if r["status"] == "approved" else "suggested", r["confidence"],
                                     [] if r["status"] == "approved" else
                                     [f"tier:{r['appd_name']} -> {r['dt_entity_id']} is {r['status']}"],
                                     [{"appd": f"tier:{r['appd_name']}", "dt": r["dt_entity_id"], "status": r["status"],
                                       "confidence": r["confidence"], "score": r["score"]}]) for r in pgs], " or ")
                ids = ", ".join(f'"{r["dt_entity_id"]}"' for r in pgs)
                rel = "fromRelationships.isInstanceOf" if dim.endswith("instance") else "toRelationships.runsOn"
                t.pred = selector_pred(dim, f"type({ENTITY_TYPE[dim]}),{rel}(entityId({ids}))")
                t.notes.append("tier -> process group relationship selector (classicEntitySelector) UNVERIFIED in DQL "
                               "detectors")
                return t
            nodes = self.nodes_of(s, tiers)
            if nodes:
                return self._ids("node", [n for n, _ in nodes], s.app, dim, dim)
            missing = [t for t, r in zip(tiers, pgs) if not r]
            return Target(f"{dim} == {q('UNMAPPED:tier:' + ','.join(missing))}", "unmapped", "none",
                          [f"tier(s) {missing} have no process-group row and no node inventory"],
                          [{"appd": f"tier:{t}", "dt": None, "status": "unmapped", "confidence": "none", "score": ""}
                           for t in missing])
        t = self._tag(s.app, dim)
        if t:
            if s.node_type and s.node_type != "ALL_NODES":
                t.notes.append(f"{s.node_type} filter not applied: the application tag selects every process; "
                               "JVM/CLR metrics only exist on matching runtimes")
            return t
        return Target(f"{dim} == {q('UNMAPPED:application:' + s.app)}", "unmapped", "none",
                      [f"application {s.app!r} has no tag row in the entity map"])

    def backends(self, s: Subject, namespace: bool = False) -> Target:
        if not namespace:
            return self._ids("backend", s.backends, s.app, "dt.entity.service", "dt.entity.service")
        parts, names = [], []
        for b in s.backends:
            r = self._row("backend", b, s.app, "", "dt.entity.service")
            if isinstance(r, Target):
                parts.append(r)
            else:
                parts.append(r[0])
                names.append(r[1]["dt_entity_name"])
        t = _combine(parts, " or ")
        t.pred = ids_pred("db.namespace", names) if names else f'db.namespace == {q("UNMAPPED:backend")}'
        return t

    def clause(self, kind: str, s: Subject) -> Target:
        return {"bt": self.bts, "app": self.app_services, "service": self.services,
                "host": lambda x: self.process(x, "dt.entity.host"),
                "pgi": lambda x: self.process(x, "dt.entity.process_group_instance"),
                "db_service": self.backends, "db_namespace": lambda x: self.backends(x, True)}[kind](s)


def pattern_pred(match_to: str, value: str, negate: bool) -> str | None:
    v = value.replace("*", "\\*")
    p = {"STARTS_WITH": f'(startsWith(endpoint.name, {q(value)}) or matchesValue(endpoint.name, {q("* " + v + "*")}))',
         "ENDS_WITH": f"endsWith(endpoint.name, {q(value)})",
         "CONTAINS": f"contains(endpoint.name, {q(value)})",
         "EQUALS": f'(endpoint.name == {q(value)} or matchesValue(endpoint.name, {q("* " + v)}))'}.get(match_to)
    if p is None:
        return None   # MATCH_REG_EX: DQL has no regex match on strings
    return f"not({p})" if negate else p


@dataclass
class Rendered:
    dql: str | None
    target: Target
    missing: list[str] = field(default_factory=list)


def render(template: str, subject: Subject, resolver: Resolver, bindings: dict[str, str] | None = None) -> Rendered:
    """Fill a metric-map dql_template: entity clauses from the resolver, {volume} from the path bindings.
    Returns dql None (and `missing`) when the template has no DQL or an unknown placeholder remains."""
    if not template:
        return Rendered(None, Target("", "unmapped", "none"), ["no DQL template"])
    dql, parts = template, []
    for kind, rx in CLAUSES:
        if rx.search(dql):
            t = resolver.clause(kind, subject)
            parts.append(t)
            dql = rx.sub(lambda _m, p=t.pred: p, dql)
    b = bindings or {}
    if "{volume}" in dql:
        if b.get("volume") in (None, "*"):
            dql = VOLUME_ALL.sub("", dql)
        else:
            dql = dql.replace("{volume}", b["volume"].replace('"', '\\"'))
    missing = re.findall(r"\{(\w+)\}", re.sub(r'"[^"]*"', '""', dql))
    target = _combine(parts, " and ") if parts else Target("", "approved", "high")
    if missing:
        return Rendered(None, target, missing)
    return Rendered(dql, target)


def add_by(dql: str, dims: list[str]) -> str:
    """Add split dimensions to the first `timeseries` command (merging an existing by:{...})."""
    if not dims or not dql.startswith("timeseries"):
        return dql
    head, sep, rest = dql.partition("|")
    m = re.search(r"by:\{([^}]*)\}", head)
    if m:
        have = [d.strip() for d in m.group(1).split(",") if d.strip()]
        new = have + [d for d in dims if d not in have]
        head = head[:m.start()] + "by:{" + ", ".join(new) + "}" + head[m.end():]
    else:
        head = head.rstrip()
        head = re.sub(r",\s*filter:", ", by:{" + ", ".join(dims) + "}, filter:", head, count=1) \
            if ", filter:" in head else head + ", by:{" + ", ".join(dims) + "}"
        head += " " if sep else ""
    return head + sep + rest
