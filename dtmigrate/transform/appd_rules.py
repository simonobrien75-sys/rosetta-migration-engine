"""AppD health rules -> Dynatrace (docs/appd-workstream.md §3). Decision engine + detector emission.

`decide()` evaluates one (rule, severity) against DECISIONS, a data table read top to bottom (first
match wins); each row names the decision ID used in the fixtures' `_expected`. The disposition picks
what is emitted:

  covered_by_builtin  nothing: Davis built-in detection already covers it (reported as a positive outcome)
  dropped             nothing: no Dynatrace equivalent is needed (reported with the reason)
  manual              nothing: rebuild by hand (reported with guidance)
  static | adaptive | seasonal        builtin:davis.anomaly-detectors with that analyzer
  *_review                            as above but always `skip: true` + Requires_Manual_Review

Safety rule: the generated detector must never fire more often than the AppD rule. So
  - ALL/CUSTOM over several conditions becomes ONE detector over a combined `if(...)` series; when the
    conditions cannot be combined (baselines, non-simple templates) the severity goes to manual review
    instead of being split (splitting turns AND into OR);
  - anything that *drops* a condition (load guard, the static half of a CUSTOM expression), heuristic
    baseline sensitivity, or the per-node semantics of PERCENTAGE_/NUMBER_OF_NODES is emitted with
    `skip: true` for a human to check;
  - an unmatched entity is never generated unscoped: the clause becomes an UNMAPPED sentinel and the
    detector is skipped. Only `approved` entity-map rows make a detector deployable.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path

from ..appd.paths import MetricMap, Row
from ..appd.scope import SIMPLE_TS as SIMPLE, Resolver, Subject, Target, _combine, add_by, render
from ..model import Alert
from . import REVIEW_TAG, Output, Ownership, slug
from .queries import APPROX, UNCONV

DAVIS = {"settings": {"schema": "builtin:davis.anomaly-detectors", "scope": "environment"}}
LEGACY = {"settings": {"schema": "builtin:anomaly-detection.metric-events", "scope": "environment"}}
ANALYZERS = {
    "static": ("dt.statistics.ui.anomaly_detection.StaticThresholdAnomalyDetectionAnalyzer", "threshold"),
    "adaptive": ("dt.statistics.ui.anomaly_detection.AutoAdaptiveAnomalyDetectionAnalyzer", "numberOfSignalFluctuations"),
    "seasonal": ("dt.statistics.ui.anomaly_detection.SeasonalBaselineAnomalyDetectionAnalyzer", "tolerance"),
}
ROOT = Path(__file__).resolve().parent.parent.parent
GENERATED = {"static", "static_review", "adaptive", "adaptive_review", "seasonal", "seasonal_review"}
NO_OBJECT = {"covered_by_builtin", "dropped", "manual"}

BT, SE, TNTP = "BUSINESS_TRANSACTION_PERFORMANCE", "SERVICE_ENDPOINTS", "TIER_NODE_TRANSACTION_PERFORMANCE"
TNH, SIA, SRV, OAP = "TIER_NODE_HARDWARE", "SERVERS_IN_APPLICATION", "SERVERS", "OVERALL_APPLICATION_PERFORMANCE"
BASELINE = {"baseline", "baseline_guard"}
SERVICE_DEFAULT = {"Average Response Time (ms)", "Errors per Minute", "Calls per Minute"}

R_DAVIS_SERVICE = ("Davis built-in service anomaly detection (response-time degradation, failure-rate increase, "
                   "load changes) covers this baseline rule; tune sensitivity per service instead of migrating")
R_DAVIS_HOST = ("Davis built-in host/process detection (CPU saturation, memory saturation, low disk, host and "
                "process availability) covers this at its default threshold or stricter; tune it there")

# ---- §3.2 decision table: first matching row wins. `when` maps a feature to its allowed values.
DECISIONS = [
    {"id": "D-OTHER", "when": {"affects": {"ADVANCED_NETWORK", "OVERAGE_EVENT_TYPE"}}, "disposition": "dropped",
     "reason": "network/overage events have no Dynatrace detector equivalent; dropped with this note"},
    {"id": "D-EUM", "when": {"affects": {"EUM_BROWSER_APPS", "EUM_MOBILE_APPS", "EUM_API_MON"}}, "disposition": "manual",
     "reason": "EUM -> Dynatrace RUM/synthetic is a separate onboarding; built-in RUM anomaly detection covers "
               "baselines; RUM Grail metric names UNVERIFIED"},
    {"id": "D-IP", "when": {"affects": {"INFORMATION_POINTS"}}, "disposition": "manual",
     "reason": "information points -> request attribute or business event, rebuilt by hand"},
    {"id": "D-DB", "when": {"affects": {"DATABASES"}}, "disposition": "manual",
     "reason": "AppD DB visibility -> Dynatrace database extensions or database services, rebuilt by hand"},
    {"id": "D-CUSTOM-METRIC", "when": {"metric": {"custom"}, "mapped": {False}}, "disposition": "manual",
     "reason": "custom metric path has no Dynatrace equivalent until it is re-ingested (extension / metric API) "
               "and an override row is added to rosetta/appd_metric_map.csv; then StaticThreshold"},
    {"id": "D-CUSTOM-METRIC", "when": {"affects": {"CUSTOM"}, "mapped": {False}}, "disposition": "manual",
     "reason": "CUSTOM entity rule on an unmapped metric; add an override row once the metric exists in Grail"},
    {"id": "D-JMX", "when": {"affects": {"JMX"}, "mapped": {False}}, "disposition": "manual",
     "reason": "JMX metric needs a Dynatrace JMX extension; add an appd-metric-map override row, then StaticThreshold"},
    {"id": "D-ERRORS-SPECIFIC", "when": {"affects": {"ERRORS"}, "level": {"SPECIFIC", "PATTERN"}}, "disposition": "manual",
     "reason": "AppD error definitions (exception class / log error) differ from Dynatrace failure detection; "
               "rebuild from span exception events or a log query"},
    {"id": "D-AGG-COUNT", "when": {"agg": {"count"}}, "disposition": "manual",
     "reason": "COUNT/GROUP_COUNT metric aggregation has no detector equivalent"},
    {"id": "D-WITHIN-BASELINE", "when": {"baseline_cond": {"WITHIN_BASELINE"}}, "disposition": "manual",
     "reason": "WITHIN_BASELINE alerts when the metric is *normal*; no Dynatrace analyzer does that"},
    {"id": "D-ERRORS-ALL", "when": {"affects": {"ERRORS"}, "shape": {"static"}}, "disposition": "static_review",
     "reason": "failure_count per service approximates AppD 'all errors'"},
    {"id": "D-EXPR-BASELINE", "when": {"shape": {"expression_baseline"}}, "disposition": "manual",
     "reason": "metric expression with a baseline: manual in phase 1"},
    {"id": "D-EXPR-RATIO", "when": {"shape": {"expression"}, "affects": {OAP, BT, TNTP}}, "disposition": "static"},
    {"id": "D-BT-BASELINE-DEFAULT", "when": {"affects": {BT}, "level": {"ALL", "TIERS"}, "shape": BASELINE,
                                             "metric": {"service_default"}},
     "disposition": "covered_by_builtin", "reason": R_DAVIS_SERVICE},
    {"id": "D-BT-BASELINE-SPECIFIC", "when": {"affects": {BT}, "shape": BASELINE}, "disposition": "trend"},
    {"id": "D-BT-STATIC", "when": {"affects": {BT}, "shape": {"static"}}, "disposition": "static"},
    {"id": "D-SE-BASELINE-CUSTOM", "when": {"affects": {SE}, "aggregation": {"CUSTOM"},
                                            "shape": {"mixed", "baseline", "baseline_guard"}},
     "disposition": "adaptive_review", "analyzer": "adaptive",
     "reason": "a mixed baseline + static CUSTOM expression cannot be one analyzer: only the baseline condition is "
               "emitted, so it can fire when the static guard conditions would not"},
    {"id": "D-SE", "when": {"affects": {SE}, "shape": BASELINE}, "disposition": "trend"},
    {"id": "D-SE", "when": {"affects": {SE}, "shape": {"static"}}, "disposition": "static"},
    {"id": "D-TIER-BASELINE-TREND", "when": {"affects": {TNTP}, "level": {"ALL"}, "shape": BASELINE,
                                             "metric": {"service_default"}},
     "disposition": "covered_by_builtin", "reason": R_DAVIS_SERVICE},
    {"id": "D-TIER-BASELINE-TREND", "when": {"affects": {TNTP}, "shape": BASELINE}, "disposition": "trend"},
    {"id": "D-TIER-STATIC", "when": {"affects": {TNTP}, "shape": {"static"}}, "disposition": "static"},
    {"id": "D-NODE-HW-BUILTIN", "when": {"affects": {TNH}, "metric": {"host_builtin"}, "stricter": {False},
                                         "shape": {"static"}},
     "disposition": "covered_by_builtin", "reason": R_DAVIS_HOST},
    {"id": "D-SERVER-BUILTIN", "when": {"affects": {SIA, SRV}, "metric": {"host_builtin"}, "stricter": {False}},
     "disposition": "covered_by_builtin", "reason": R_DAVIS_HOST},
    {"id": "D-NODE-HW-BASELINE", "when": {"affects": {TNH, SIA, SRV}, "shape": BASELINE}, "disposition": "adaptive",
     "analyzer": "adaptive"},
    {"id": "D-NODE-HW-STATIC", "when": {"affects": {TNH}, "shape": {"static"},
                                        "match": {"PERCENTAGE_NODES", "NUMBER_OF_NODES"}},
     "disposition": "static_review",
     "reason": "PERCENTAGE_/NUMBER_OF_NODES cannot be expressed per detector: a per-instance detector fires on ONE "
               "node, i.e. more often than the AppD rule"},
    {"id": "D-NODE-HW-STATIC", "when": {"affects": {TNH}, "shape": {"static"}}, "disposition": "static"},
    {"id": "D-SERVER-BUILTIN", "when": {"affects": {SIA, SRV}, "shape": {"static"}}, "disposition": "static"},
    {"id": "D-OAP-BASELINE", "when": {"affects": {OAP}, "shape": BASELINE}, "disposition": "covered_by_builtin",
     "reason": R_DAVIS_SERVICE},
    {"id": "D-OAP-STATIC", "when": {"affects": {OAP}, "shape": {"static"}}, "disposition": "static"},
    {"id": "D-BACKEND-STATIC", "when": {"affects": {"BACKENDS"}, "shape": {"static"}}, "disposition": "static_review",
     "reason": "backend -> Dynatrace database service via the entity map; DB call time semantics differ"},
    {"id": "D-JMX", "when": {"affects": {"JMX"}, "shape": {"static"}}, "disposition": "static"},
    {"id": "D-CUSTOM-METRIC", "when": {"affects": {"CUSTOM"}, "shape": {"static"}}, "disposition": "static"},
    {"id": "D-UNSUPPORTED", "when": {}, "disposition": "manual",
     "reason": "no decision-table row for this affects type / condition shape"},
]


@dataclass
class Disposition:
    decision: str
    disposition: str
    analyzer: str | None = None
    reason: str = ""
    review: list[str] = field(default_factory=list)


@dataclass
class Context:
    metric_map: MetricMap
    resolver: Resolver
    cfg: dict = field(default_factory=dict)
    rule_policies: dict[tuple[str, str], list[str]] = field(default_factory=dict)  # (app, rule name) -> policies
    schedules: dict[tuple[str, str], str] = field(default_factory=dict)          # (app, name) -> description


def load_config(path: Path | str | None = None) -> dict:
    p = Path(path) if path else ROOT / "config" / "appd.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


# ---------- features + decision ----------------------------------------------------------
def _leaf(path: str) -> str:
    return (path or "").rsplit("|", 1)[-1]


def _host_builtin(path: str) -> str | None:
    p = path or ""
    if re.search(r"(^|\|)Hardware Resources\|CPU\|%Busy$", p):
        return "cpu_busy_pct"
    if re.search(r"(^|\|)Hardware Resources\|Memory\|Used %$", p):
        return "memory_used_pct"
    if re.search(r"(^|\|)Hardware Resources\|Volumes\|[^|]+\|Used \(%\)$", p):
        return "disk_used_pct"
    if re.search(r"(^|\|)(Hardware Resources\|Machine|Agent\|App)\|Availability$", p):
        return "availability"
    return None


def shape(a: Alert) -> str:
    kinds = [c.kind for c in a.conditions]
    if "expression_baseline" in kinds:
        return "expression_baseline"
    if "expression" in kinds:
        return "expression" if len(kinds) == 1 else "mixed"
    if all(k == "baseline" for k in kinds):
        return "baseline"
    if all(k == "static" for k in kinds):
        return "static"
    statics = [c for c in a.conditions if c.kind == "static"]
    if a.aggregation == "ALL" and all(c.op == "ABOVE" for c in statics):
        return "baseline_guard"      # static minimum-volume guards next to a baseline condition
    return "mixed"


def features(a: Alert, mm: MetricMap, cfg: dict) -> dict:
    s = a.scope
    paths = [c.path for c in a.conditions if c.path] + [v[1] for c in a.conditions for v in c.vars]
    base = [c for c in a.conditions if c.kind == "baseline"] or a.conditions
    hw = [_host_builtin(c.path) for c in a.conditions]
    th = cfg.get("builtin_thresholds", {})
    stricter = any(k and k != "availability" and c.kind == "static" and c.op == "ABOVE" and c.value is not None
                   and c.value < th.get(k, 0) for k, c in zip(hw, a.conditions)) or \
        any(k != "availability" and c.kind == "static" and c.op == "BELOW" for k, c in zip(hw, a.conditions))
    mapped = bool(paths) and all((r := mm.resolve(p, s.entity_type)) and r[0].dql for p in paths)
    if any("Custom Metrics|" in p for p in paths):
        metric = "custom"
    elif hw and all(hw):
        metric = "host_builtin"
    elif all(_leaf(c.path) in SERVICE_DEFAULT for c in base if c.path) and any(c.path for c in base):
        metric = "service_default"
    else:
        metric = "other"
    return {"affects": s.entity_type, "level": s.level, "shape": shape(a), "metric": metric, "mapped": mapped,
            "stricter": stricter, "match": s.match_type or "", "aggregation": a.aggregation,
            "agg": "count" if any(c.agg in ("COUNT", "GROUP_COUNT") for c in a.conditions) else "",
            "baseline_cond": next((c.baseline_cond for c in a.conditions if c.baseline_cond == "WITHIN_BASELINE"), "")}


def trend_analyzer(baseline_name: str) -> str:
    """AppD baselines are daily-trend by default, i.e. seasonal; only 'no trend' ('All data') ones are adaptive."""
    n = (baseline_name or "").lower()
    if "no trend" in n or n.startswith("all data"):
        return "adaptive"
    return "seasonal"


def decide(a: Alert, mm: MetricMap, cfg: dict | None = None) -> Disposition:
    f = features(a, mm, cfg if cfg is not None else load_config())
    for row in DECISIONS:
        if all(f.get(k) in allowed for k, allowed in row["when"].items()):
            disp, analyzer = row["disposition"], row.get("analyzer")
            if disp == "trend":
                analyzer = trend_analyzer(next((c.baseline_name for c in a.conditions if c.kind == "baseline"), ""))
                disp = analyzer
            elif disp in GENERATED and not analyzer:
                analyzer = disp.replace("_review", "")
            if disp in ("static", "static_review") and analyzer != "static":
                analyzer = "static"
            d = Disposition(row["id"], disp, analyzer if disp in GENERATED else None, row.get("reason", ""))
            a.disposition = d
            return d
    raise AssertionError("DECISIONS must end with a catch-all row")


# ---------- query building ---------------------------------------------------------------
MULTI = re.compile(r"^timeseries \{(?P<terms>[^}]*)\}")


def subject_for(a: Alert, bindings: dict[str, str]) -> Subject:
    s = a.scope
    sub = Subject(app=a.folder, node_type=s.node_type)
    et = s.entity_type
    if bindings.get("bt"):
        sub.bts, sub.tiers = [bindings["bt"]], [bindings["tier"]] if bindings.get("tier") else []
    elif bindings.get("node"):
        sub.nodes = [bindings["node"]]
    elif bindings.get("backend"):
        sub.backends = [bindings["backend"]]
    elif bindings.get("tier") and et not in (BT, SE):
        sub.tiers = [bindings["tier"]]
    elif et in (BT, SE):
        sub.bts = list(s.bts) if s.level == "SPECIFIC" else []
        sub.tiers = list(s.tiers) if s.level == "TIERS" else []
        sub.pattern = s.pattern if s.level == "PATTERN" else None
        sub.all = s.level == "ALL"
    elif et in (TNTP, "ERRORS"):
        sub.tiers = list(s.tiers)
        sub.all = not s.tiers
    elif et in (TNH, SIA, SRV, "JMX", "CUSTOM"):
        sub.nodes = list(s.nodes) if s.level in ("NODES", "SPECIFIC") else []
        if et == "CUSTOM" and s.entity_name and s.tier_or_node == "NODE":
            sub.nodes = [s.entity_name]
        sub.tiers = list(s.tiers) if s.level == "TIERS" else []
        sub.all = not (sub.nodes or sub.tiers)
    elif et == "BACKENDS":
        sub.backends = list(s.backends)
    else:
        sub.all = True
    return sub


def split_dims(a: Alert, dql: str) -> list[str]:
    et, mt = a.scope.entity_type, a.scope.match_type
    if et in (BT, SE):
        return ["dt.entity.service", "endpoint.name"]
    if et in (TNTP, "ERRORS", "BACKENDS"):
        return ["dt.entity.service"] if "dt.entity.service" in dql else []
    if et in (TNH, SIA, SRV, "JMX", "CUSTOM"):
        if mt == "AVERAGE":
            return []
        for d in ("dt.entity.process_group_instance", "dt.entity.host"):
            if d in dql:
                return [d]
    return []


def _agg_override(term: str, agg: str) -> str:
    new = {"MINIMUM": "min", "MAXIMUM": "max", "MIN": "min", "MAX": "max"}.get(agg)
    return re.sub(r"^(avg|sum)\(", new + "(", term) if new else term


@dataclass
class Built:
    dql: str | None
    target: Target
    row: Row | None = None
    reasons: list[str] = field(default_factory=list)
    convert: bool = True        # threshold must go through the row conversion


def _resolve(path: str, a: Alert, ctx: Context):
    hit = ctx.metric_map.resolve(path, a.scope.entity_type)
    if not hit:
        return None, {}, [f"metric path {path!r} is not in rosetta/appd_metric_map.csv"]
    row, bindings, _ = hit
    if not row.dql:
        return row, bindings, [f"{row.pattern}: no Grail metric ({row.notes or 'none'})"]
    return row, bindings, []


def single(cond, a: Alert, ctx: Context) -> Built:
    row, bindings, err = _resolve(cond.path, a, ctx)
    if err:
        return Built(None, Target("", "unmapped", "none"), row, err)
    r = render(row.dql, subject_for(a, bindings), ctx.resolver, bindings)
    if r.dql is None:
        return Built(None, r.target, row, [f"unresolved placeholder(s) {r.missing} in {row.pattern}"])
    if not r.dql.startswith("timeseries"):
        return Built(None, r.target, row, [f"{row.pattern}: template is not a timeseries (a detector needs one)"])
    dql = r.dql
    m = SIMPLE.match(dql)
    if m and cond.agg in ("MINIMUM", "MAXIMUM"):
        dql = f"timeseries value = {_agg_override(m.group('term'), cond.agg)}, filter: {m.group('filter')}"
    reasons = []
    mm = MULTI.match(dql)
    if mm:
        names = [t.split("=")[0].strip() for t in mm.group("terms").split(",") if "=" in t]
        dql += " | fieldsRemove " + ", ".join(names)
        reasons.append("derived series (fieldsAdd); a detector over a computed series is UNVERIFIED")
    return Built(add_by(dql, split_dims(a, dql)), r.target, row, reasons)


def _terms(parts: list[tuple[str, str]], a: Alert, ctx: Context, aggs: dict[str, str] | None = None):
    """[(name, path)] -> ({name: term}, shared filter, target, rows, errors) for simple templates only."""
    terms, filters, targets, rows, errs = {}, set(), [], [], []
    for name, path in parts:
        row, bindings, err = _resolve(path, a, ctx)
        if err:
            errs += err
            continue
        r = render(row.dql, subject_for(a, bindings), ctx.resolver, bindings)
        m = SIMPLE.match(r.dql or "")
        if not m:
            errs.append(f"{row.pattern}: template is not a single `timeseries value = ..., filter: ...` term, "
                        "so it cannot be combined")
            continue
        terms[name] = _agg_override(m.group("term"), (aggs or {}).get(name, ""))
        filters.add(m.group("filter").strip())
        targets.append(r.target)
        rows.append(row)
    if len(filters) > 1:
        errs.append("conditions resolve to different entity scopes; they cannot share one timeseries")
    return terms, next(iter(filters), ""), _combine(targets, " and ") if targets else Target("", "unmapped", "none"), \
        rows, errs


def _ident(name: str) -> str:
    n = re.sub(r"[^A-Za-z0-9_]", "_", name)
    return n if re.match(r"[A-Za-z_]", n) else "v_" + n


def expression(cond, a: Alert, ctx: Context) -> Built:
    """METRIC_EXPRESSION -> `timeseries {a = ..., b = ...} | fieldsAdd value = <expr>` (only + - * / ( ) numbers)."""
    names = {v[0]: _ident(v[0]) for v in cond.vars}
    terms, flt, target, rows, errs = _terms([(names[v[0]], v[1]) for v in cond.vars], a, ctx)
    text = cond.expression
    for raw, ident in names.items():
        text = text.replace("{" + raw + "}", f"{ident}[]")
    if re.sub(r"[A-Za-z_][A-Za-z0-9_]*\[\]|[\d.]+|[\s+\-*/()]", "", text):
        errs.append(f"expression {cond.expression!r} uses more than + - * / ( ) and numbers")
    if errs or len(terms) != len(names):
        return Built(None, target, None, errs or ["expression variables did not resolve"])
    dql = ("timeseries {" + ", ".join(f"{n} = {t}" for n, t in terms.items()) + "}, filter: " + flt
           + f" | fieldsAdd value = {text} | fieldsRemove " + ", ".join(terms))
    reasons = ["metric expression evaluated over Grail series; a detector over a computed (fieldsAdd) series is "
               "UNVERIFIED"]
    convert = all(r.conversion in ("", "x") for r in rows)
    if not convert:
        reasons.append("expression variables need unit conversion; threshold kept in Dynatrace units - check it")
    return Built(add_by(dql, split_dims(a, dql)), target, rows[0] if rows else None, reasons, convert=False)


def combined(conds, a: Alert, ctx: Context) -> Built:
    """ALL / CUSTOM over static conditions -> ONE detector: value = if(<A and B ...>, 1, else: 0) > 0.5."""
    names = {c.short: _ident(c.short) for c in conds}
    terms, flt, target, rows, errs = _terms([(names[c.short], c.path) for c in conds], a, ctx,
                                            {names[c.short]: c.agg for c in conds})
    if errs or len(terms) != len(conds):
        return Built(None, target, None, errs or ["conditions did not resolve"])
    by_row = {names[c.short]: r for c, r in zip(conds, rows)}
    tests = {}
    for c in conds:
        n = names[c.short]
        v = by_row[n].convert(c.value)
        tests[c.short] = f"{n}[] {'>' if c.op == 'ABOVE' else '<'} {_num(v)}"
    if a.aggregation == "CUSTOM" and a.expression:
        tokens = re.findall(r"\(|\)|[A-Za-z]+", a.expression)
        out = []
        for t in tokens:
            if t in tests:
                out.append(tests[t])
            elif t.upper() in ("AND", "OR"):
                out.append(t.lower())
            elif t.upper() == "NOT":
                out.append("not")
            elif t in "()":
                out.append(t)
            else:
                return Built(None, target, None, [f"condition expression token {t!r} not understood"])
        logic = " ".join(out).replace("( ", "(").replace(" )", ")")
    else:
        logic = " and ".join(tests[c.short] for c in conds)
    dql = ("timeseries {" + ", ".join(f"{n} = {t}" for n, t in terms.items()) + "}, filter: " + flt
           + f" | fieldsAdd value = if({logic}, 1, else: 0) | fieldsRemove " + ", ".join(terms))
    return Built(add_by(dql, split_dims(a, dql)), target, rows[0], [
        f"{a.aggregation} of {len(conds)} conditions combined into one if() series (threshold 0.5); detector support "
        "for if() over iterative expressions is UNVERIFIED (fallback: manual)"], convert=False)


def _num(v) -> str:
    v = float(v)
    return str(int(v)) if v.is_integer() else format(v, ".10g")


# ---------- sensitivity / window / event type ---------------------------------------------
def sensitivity(analyzer: str, cond) -> tuple[str, str]:
    """(value, note) for numberOfSignalFluctuations / tolerance (§3.3; heuristic, UNVERIFIED)."""
    n = cond.value if cond.value is not None else 3.0
    if cond.baseline_unit == "PERCENTAGE":
        val = 4 if n >= 50 else 3
        return (str(val) if analyzer == "seasonal" else "2",
                f"PERCENTAGE baseline ({_num(n)}%) has no exact {analyzer} equivalent; low confidence")
    if analyzer == "adaptive":
        return str(max(1, round(n - 1))), f"{_num(n)} SD -> {max(1, round(n - 1))} signal fluctuations (heuristic)"
    tol = min(6, max(1, round(n + 1)))
    return str(tol), f"{_num(n)} SD -> tolerance {tol} (heuristic)"


def window(minutes: int, cfg: dict) -> tuple[int, int, int]:
    w = cfg.get("window", {})
    s = min(w.get("max_window", 60), max(w.get("min_window", 3), int(minutes or 5)))
    v = min(s, max(1, math.ceil(w.get("violating_ratio", 0.6) * s)))
    return v, s, s


def event_type(row: Row | None, level: str) -> str:
    if level == "warning":
        return "CUSTOM_ALERT"
    g = (row.grail if row else "") or ""
    if "failure_count" in g:
        return "ERROR_EVENT"
    if g.startswith(("dt.host", "dt.runtime", "dt.process")):
        return "RESOURCE_CONTENTION_EVENT"
    return "PERFORMANCE_EVENT"


# ---------- emission ----------------------------------------------------------------------
@dataclass
class Plan:
    """One detector to write."""
    suffix: str
    built: Built
    analyzer: str
    condition: str
    threshold: float | None = None
    model_value: str = ""
    review: list[str] = field(default_factory=list)
    force_skip: bool = False


def plan(a: Alert, d: Disposition, ctx: Context) -> tuple[list[Plan], list[str], str | None]:
    """(detectors, notes, manual_reason). manual_reason set => nothing emitted for this severity."""
    notes, conds = [], list(a.conditions)
    sh = shape(a)
    if sh == "baseline_guard" or d.decision == "D-SE-BASELINE-CUSTOM":
        dropped = [c for c in conds if c.kind == "static"]
        conds = [c for c in conds if c.kind == "baseline"]
        notes.append("dropped condition(s) " + ", ".join(f"{c.short} ({c.name or c.path})" for c in dropped)
                     + (f" of {a.aggregation} '{a.expression}'" if a.expression else "")
                     + ": the detector can fire when they are false (more often than AppD)")
    if a.aggregation in ("ALL", "CUSTOM") and len(conds) > 1:
        if any(c.kind != "static" for c in conds):
            return [], notes, ("ALL/CUSTOM over several baseline/expression conditions cannot be one Davis analyzer; "
                               "splitting it would turn AND into OR")
        b = combined(conds, a, ctx)
        if b.dql is None:
            return [], notes, "combined condition not expressible: " + "; ".join(b.reasons)
        return [Plan("", b, "static", "ABOVE", 0.5)], notes, None
    plans = []
    for n, c in enumerate(conds):
        suffix = f"-{c.short.lower()}" if len(conds) > 1 else ""
        b = expression(c, a, ctx) if c.kind == "expression" else single(c, a, ctx)
        if b.dql is None:
            return [], notes, "; ".join(b.reasons)
        if c.kind == "baseline":
            analyzer = d.analyzer if d.analyzer in ("adaptive", "seasonal") else trend_analyzer(c.baseline_name)
            value, note = sensitivity(analyzer, c)
            dirs = {"ABOVE": ["ABOVE"], "BELOW": ["BELOW"]}.get(c.op) or (
                ["ABOVE", "BELOW"] if c.baseline_cond == "NOT_WITHIN_BASELINE" else [])
            if not dirs:
                return [], notes, f"baseline condition {c.baseline_cond} not supported"
            extra = ["NOT_WITHIN_BASELINE -> two detectors (ABOVE + BELOW); `alertCondition: OUTSIDE` is UNVERIFIED"] \
                if len(dirs) == 2 else []
            for direction in dirs:
                plans.append(Plan(suffix + (f"-{direction.lower()}" if len(dirs) == 2 else ""), b, analyzer, direction,
                                  None, value, [note, "baseline sensitivity mapping is heuristic: compare in a parallel "
                                                "run before enabling"] + extra, force_skip=True))
        else:
            thr = b.row.convert(c.value) if b.convert and b.row else c.value
            plans.append(Plan(suffix, b, "static", c.op or "ABOVE", thr))
    if a.aggregation == "ANY" and len(conds) > 1:
        notes.append(f"ANY of {len(conds)} conditions -> one detector per condition (same severity)")
    return plans, notes, None


def _template(a: Alert, p: Plan, query: str, etype: str, skip: bool, cfg: dict, extra_props: list) -> dict:
    v, s, dd = window(a.window_minutes, cfg)
    name, model_key = ANALYZERS[p.analyzer]
    inputs = [("query", query)]
    inputs.append((model_key, "{{ .threshold }}" if p.analyzer == "static" else p.model_value))
    inputs += [("alertCondition", p.condition), ("alertOnMissingData", str(a.alert_on_no_data).lower()),
               ("violatingSamples", str(v)), ("slidingWindow", str(s)), ("dealertingSamples", str(dd))]
    by = re.search(r"by:\{([^,}]+)", query)
    props = [("event.type", etype), ("event.name", "{{ .name }}"),
             ("event.description", _description(a, p, extra_props))]
    if by and by.group(1).strip().startswith("dt.entity."):
        props.append(("dt.source_entity", f"{{dims:{by.group(1).strip()}}}"))
    props += [("dt.owner", "{{ .owner }}"), ("migration.source", f"appd:{a.rule_id}")] + extra_props
    return {"enabled": not skip, "title": "{{ .name }}",
            "description": "Migrated by dtmigrate from AppDynamics. Owner: {{ .owner }}.",
            "source": "dtmigrate", "executionSettings": {"actor": None, "queryOffset": None},
            "analyzer": {"name": name, "input": [{"key": k, "value": val} for k, val in inputs]},
            "eventTemplate": {"properties": [{"key": k, "value": val} for k, val in props]}}


def _description(a: Alert, p: Plan, extra_props) -> str:
    text = f"Migrated from AppDynamics health rule '{a.name}' ({a.level}). {a.description}".strip()
    sched = dict(extra_props).get("appd.schedule")
    if sched:
        text += f" AppD only evaluated this rule during schedule '{sched}'; the detector runs always."
    return text


def transform_rules(alerts: list[Alert], ctx: Context, own: Ownership, fmt: str = "davis") -> tuple[list[Output], list[dict]]:
    """All AppD alerts -> (outputs, one report item per health rule)."""
    by_rule: dict[tuple[str, str], list[Alert]] = {}
    for a in alerts:
        by_rule.setdefault((a.folder, a.rule_id or a.uid), []).append(a)
    outputs, items = [], []
    for (_app, _rid), group in by_rule.items():
        outs, item = _rule(group, ctx, own, fmt)
        for o in outs:
            o.report = item
        outputs += outs
        items.append(item)
    return outputs, items


def _rule(group: list[Alert], ctx: Context, own: Ownership, fmt: str) -> tuple[list[Output], dict]:
    first = group[0]
    owner = own.owner("appd", first.folder)
    mz = own.management_zone(owner)
    outputs, queries, review, sev = [], [], [], []
    policies = ctx.rule_policies.get((first.folder, first.name), [])
    sched_desc = ctx.schedules.get((first.folder, first.schedule), "")
    schedule = "" if first.schedule in ("", "Always") else first.schedule
    extra = [("appd.application", first.folder), ("appd.rule", first.name)]
    if policies:
        extra.append(("migration.policy", "; ".join(policies)))
    if schedule:
        extra.append(("appd.schedule", schedule + (f" ({sched_desc})" if sched_desc else "")))
    review += first.notes
    for a in group:
        d = decide(a, ctx.metric_map, ctx.cfg)
        entry = {"level": a.level, "decision": d.decision, "disposition": d.disposition, "analyzer": d.analyzer,
                 "reason": d.reason, "detectors": [], "entities": [], "entity_status": None}
        sev.append(entry)
        if d.disposition in ("covered_by_builtin", "dropped"):
            continue
        if d.disposition == "manual":
            queries.append(_q(a, UNCONV, [d.reason], "none"))
            review.append(f"{a.level}: manual ({d.decision}): {d.reason}")
            continue
        plans, notes, manual = plan(a, d, ctx)
        if manual:
            entry.update(disposition="manual", reason=manual)
            queries.append(_q(a, UNCONV, [manual], "none"))
            review.append(f"{a.level}: manual ({d.decision}): {manual}")
            continue
        for p in plans:
            t = p.built.target
            sev_review = [f"{a.level}: {x}" for x in notes + p.built.reasons + p.review + t.notes]
            if d.reason and d.disposition.endswith("_review"):
                sev_review.insert(0, f"{a.level}: {d.reason}")
            skip_why = []
            if d.disposition.endswith("_review") or p.force_skip:
                skip_why.append("needs review before enabling")
            if notes and any("more often" in x for x in notes):
                skip_why.append("a source condition was dropped")
            if t.status != "approved":
                skip_why.append(f"entity scope is {t.status} (only approved entity-map rows deploy)")
            if not a.enabled:
                skip_why.append("disabled in AppDynamics")
            if schedule:
                sev_review.append(f"{a.level}: schedule '{schedule}' is not enforced by the detector (noted in "
                                  "event.description; no maintenance window generated)")
            if fmt != "davis":
                skip_why.append("legacy alert format cannot carry the AppD entity scope; use --alert-format davis")
            skip = bool(skip_why)
            review += sev_review + ([f"{a.level}: skip: true because " + "; ".join(skip_why)] if skip else [])
            name = f"{f'[{REVIEW_TAG}] ' if skip else ''}{a.name} ({a.level}){' ' + p.suffix.strip('-') if p.suffix else ''}"
            cid = f"appd-{slug(a.name)}-{a.level}{p.suffix}"
            etype = event_type(p.built.row, a.level)
            params = {"owner": owner}
            if p.analyzer == "static":
                params["threshold"] = round(p.threshold, 6)
            if fmt == "davis":
                tpl = _template(a, p, p.built.dql, etype, skip, ctx.cfg, extra + ([("dt.management_zone", mz)] if mz else []))
                outputs.append(Output("appd", "anomaly-detectors", cid, name, tpl, DAVIS, params, skip=skip))
            else:
                outputs.append(Output("appd", "metric-events", cid, name, _legacy(a, p, etype), LEGACY,
                                      {**params, "threshold": round(p.threshold or 0.0, 6)}, skip=True))
            entry["detectors"].append({"id": cid, "analyzer": p.analyzer, "alertCondition": p.condition,
                                       "threshold": params.get("threshold"), "model_input": p.model_value or None,
                                       "query": p.built.dql, "deployable": not skip})
            entry["entities"] = t.matched
            entry["entity_status"] = t.status
            reasons = [x for x in p.built.reasons + p.review + t.notes] + \
                [f"{p.built.row.pattern}: {p.built.row.notes or p.built.row.confidence}" if p.built.row else ""] + \
                ["evaluation window: violatingSamples = 60% of the AppD window (AppD averages over the window)"]
            reasons = [r for r in reasons if r]
            conf = min([p.built.row.confidence if p.built.row else "low", t.confidence or "none"],
                       key=lambda c: {"exact": 4, "high": 3, "approximate": 2, "medium": 2, "low": 1}.get(c, 0))
            conf = {"exact": "high", "approximate": "medium"}.get(conf, conf)
            queries.append(_q(a, UNCONV if skip else APPROX,
                              ([f"not deployable: {'; '.join(skip_why)}"] if skip else []) + reasons,
                              "none" if skip else conf, p.built.dql))
    return outputs, _item(group, owner, sev, queries, review, policies, schedule)


def _q(a: Alert, status: str, reasons: list[str], confidence: str, dql: str | None = None) -> dict:
    return {"panel": a.level, "ref": a.uid, "expr": " | ".join(filter(None, [c.path or c.expression for c in a.conditions])),
            "status": status, "confidence": confidence, "reasons": reasons, "dql": dql}


BUCKETS = ("fully_handled", "needs_edit", "do_not_migrate", "manual")


def bucket(sev: list[dict]) -> str:
    disp = [s["disposition"] for s in sev]
    dets = [d for s in sev for d in s["detectors"]]
    if all(x in ("covered_by_builtin", "dropped") for x in disp):
        return "do_not_migrate"
    if not dets:
        return "manual"
    if any(x == "manual" for x in disp) or not all(d["deployable"] for d in dets):
        return "needs_edit"
    return "fully_handled"


def _item(group: list[Alert], owner: str, sev: list[dict], queries: list[dict], review: list[str],
          policies: list[str], schedule: str) -> dict:
    a = group[0]
    b = bucket(sev)
    exact = sum(q["status"] == "exact" for q in queries)
    approx = sum(q["status"] == APPROX for q in queries)
    unconv = sum(q["status"] == UNCONV for q in queries)
    ok = [q["confidence"] for q in queries if q["status"] != UNCONV]
    reason = "; ".join(dict.fromkeys(s["reason"] for s in sev if s["disposition"] in ("covered_by_builtin", "dropped")))
    deployable = [d for s in sev for d in s["detectors"] if d["deployable"]]
    return {"source": "appd", "kind": "alert", "id": a.rule_id, "title": a.name, "owner": owner,
            "query": queries[0]["expr"] if queries else (a.conditions[0].path if a.conditions else ""),
            "pattern_match": False,
            "metrics": [],
            "total": len(queries), "mapped": exact + approx, "exact": exact, "approximate": approx,
            "unconvertible": unconv, "low_confidence": sum(1 for q in queries if q["status"] != UNCONV and q["confidence"] == "low"),
            "queries": queries,
            "confidence": min(ok, key=lambda c: {"high": 3, "medium": 2, "low": 1}.get(c, 0)) if ok and not unconv else "none",
            "thresholds": [f"{x.level} {c.op or c.baseline_cond} {c.value}" for x in group for c in x.conditions],
            "deployable": bool(deployable) and b == "fully_handled",
            "do_not_migrate": b == "do_not_migrate", "reason": reason if b == "do_not_migrate" else "",
            "review": list(dict.fromkeys(review)) if b != "do_not_migrate" else [],
            "appd": {"rule_id": a.rule_id, "application": a.folder, "bucket": b, "severities": sev,
                     "enabled": a.enabled, "schedule": schedule, "policies": policies,
                     "decision": "/".join(dict.fromkeys(s["decision"] for s in sev)),
                     "disposition": "/".join(dict.fromkeys(s["disposition"] for s in sev))}}


def _legacy(a: Alert, p: Plan, etype: str) -> dict:
    key = (p.built.row.classic if p.built.row else "") or "builtin:host.cpu.usage"
    from ..validate import selector_errors
    sel = f"{key}:splitBy():avg"
    if selector_errors(sel):
        sel = "builtin:host.cpu.usage:splitBy():avg"
    v, s, d = window(a.window_minutes, {})
    legacy_type = {"ERROR_EVENT": "ERROR", "PERFORMANCE_EVENT": "PERFORMANCE", "RESOURCE_CONTENTION_EVENT": "RESOURCE",
                   "AVAILABILITY_EVENT": "AVAILABILITY"}.get(etype, "CUSTOM_ALERT")
    return {"enabled": False, "summary": "{{ .name }}",
            "queryDefinition": {"type": "METRIC_SELECTOR", "metricSelector": sel},
            "modelProperties": {"type": "STATIC_THRESHOLD", "threshold": "@@threshold@@",
                                "alertOnNoData": a.alert_on_no_data, "alertCondition": p.condition,
                                "violatingSamples": v, "samples": s, "dealertingSamples": d},
            "eventTemplate": {"title": "{{ .name }}", "description": f"Migrated from AppDynamics '{a.name}'. "
                              "Entity scope not applied (legacy format).", "eventType": legacy_type,
                              "davisMerge": True, "metadata": [{"metadataKey": "source", "metadataValue": f"appd:{a.rule_id}"}]}}
