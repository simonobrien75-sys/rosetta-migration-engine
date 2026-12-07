"""Alerts / thresholds -> Dynatrace settings objects.

Two target formats (CLI --alert-format):
  davis  (default)  builtin:davis.anomaly-detectors, static-threshold analyzer over a DQL
                    timeseries on Grail metrics (the Gen3 "custom alert").
  legacy            builtin:anomaly-detection.metric-events with a classic metric selector.

Severity choice: both schemas carry ONE threshold per object, so each source severity
becomes its own object:
  warning  -> CUSTOM_ALERT
  critical -> Rosetta 'critical_event_type': ERROR (davis: ERROR_EVENT) by default,
              AVAILABILITY (davis: AVAILABILITY_EVENT) for up/down checks (check_http, `up`).
Unmappable alerts are still written, with Monaco `skip: true` and enabled=false, tagged
Requires_Manual_Review, so nothing broken is ever deployed.
"""
from __future__ import annotations

import re

from ..extract.opsview import BUILTIN_PREFIX, MANUAL_PREFIX
from ..model import Alert, Threshold
from ..rosetta import Rosetta
from . import REVIEW_TAG, Output, Ownership, slug
from .dashboards import classify
from .queries import APPROX, EXACT, ENTITY_BY_PREFIX, UNCONV, Translation, agg_of, dql, metric_selector, render_dql

LEGACY = {"settings": {"schema": "builtin:anomaly-detection.metric-events", "scope": "environment"}}
DAVIS = {"settings": {"schema": "builtin:davis.anomaly-detectors", "scope": "environment"}}
ANALYZER = "dt.statistics.ui.anomaly_detection.StaticThresholdAnomalyDetectionAnalyzer"
DAVIS_EVENT = {"ERROR": "ERROR_EVENT", "AVAILABILITY": "AVAILABILITY_EVENT"}
PLACEHOLDER_SELECTOR = "builtin:host.cpu.usage:splitBy():avg"     # valid syntax, never deployed (skip)
PLACEHOLDER_DQL = "timeseries avg(dt.host.cpu.usage)"


def samples(window_minutes: int) -> tuple[int, int, int]:
    """(violatingSamples, samples/slidingWindow, dealertingSamples) with 1-minute samples, range 3..60."""
    s = min(60, max(3, window_minutes))
    v = min(s, max(1, window_minutes))
    return v, s, s


def transform(a: Alert, rosetta: Rosetta, own: Ownership, fmt: str = "davis") -> tuple[list[Output], dict]:
    owner = own.owner(a.source, a.folder)
    mz = own.management_zone(owner)
    mq = rosetta.map_query(a.query)
    m = mq.mapped[0] if mq.mapped else None
    # Davis + PromQL: the AST translator builds the DQL, already in the source unit (no threshold conversion)
    promql_dql = fmt == "davis" and a.source == "grafana" and a.query.ast is not None
    if promql_dql:
        tr = classify(a.query, mq, rosetta)
        query = render_dql([("A", tr.ts)]) if tr.ok else None
        review = list(a.notes) + ([] if tr.ok else list(tr.reasons))
        if mq.unmapped and not (tr.ts is not None and tr.ts.otel):
            review.append(f"unmapped metric(s) {mq.unmapped}")
        if not a.thresholds:
            review.append("no static threshold found")
        if tr.ok and tr.confidence in ("low", "none"):
            review.append(f"{tr.confidence} confidence mapping"
                          + (f" ({'; '.join(tr.assumptions)})" if tr.assumptions else ""))
        skip = not tr.ok or not a.thresholds
        needs_review = skip or tr.confidence in ("low", "none")
        outputs = _outputs(a, m, query, None, fmt, skip, needs_review, mz, owner, convert=False)
        return outputs, _item(a, mq, m, tr, owner, skip, review)

    query = (dql([mq], default_split=True, first_only=True) if m else None) if fmt == "davis" else None
    review = list(a.notes) + list(mq.notes)
    if mq.unmapped:
        review.append(f"unmapped metric(s) {mq.unmapped}")
    if m and m.dropped_labels:
        review.append(f"labels {m.dropped_labels} not mapped")
    if len(mq.mapped) > 1:
        review.append("multi-metric expression: only the first metric is used")
    if not a.thresholds:
        review.append("no static threshold found")
    if a.source == "opsview" and (problem := ordering_problem(a, m)):
        review.append(problem)
    if m and fmt == "davis" and query is None:
        review.append(f"{m.entry.dt_metric_key} has no Grail metric; use --alert-format legacy or rebuild")
    if m and mq.needs_review:
        review.append(f"{mq.confidence} confidence mapping")
    skip = m is None or not a.thresholds or (fmt == "davis" and query is None)
    if a.source == "opsview" and any(n.startswith((BUILTIN_PREFIX, MANUAL_PREFIX)) for n in a.notes):
        skip = True      # covered by OneAgent/Davis (do-not-migrate) or needs a human (event handler, passive, ...)
    arithmetic_lost = a.query.has_arithmetic and not mq.expr_match
    if fmt == "davis" or a.source != "grafana":
        tr = classify(a.query, mq, rosetta) if a.source != "grafana" else None
    else:
        tr = None
    if tr is None:      # legacy metric selector for PromQL: only the base metric is used
        if m is None or mq.unmapped or skip:
            tr = Translation(UNCONV, [r for r in review if "unmapped" in r or "Grail" in r] or ["not mapped"])
        elif arithmetic_lost:
            tr = Translation(UNCONV, ["PromQL arithmetic/functions cannot be expressed in a legacy metric selector"])
        else:
            tr = Translation(EXACT if m.entry.equivalence == "exact" else APPROX,
                             [] if m.entry.equivalence == "exact" else [m.entry.notes or "approximate mapping"],
                             mq.confidence)
    elif skip and tr.ok:
        tr = Translation(UNCONV, review[-1:] or ["not deployable"])
    sel = metric_selector(m, agg_of(mq), default_split=True) if m and fmt != "davis" else None
    outputs = _outputs(a, m, query, sel, fmt, skip, skip or mq.needs_review, mz, owner,
                       convert=bool(m) and not arithmetic_lost)
    return outputs, _item(a, mq, m, tr, owner, skip, review)


def ordering_problem(a: Alert, m) -> str:
    """Flag warning/critical pairs that contradict each other (after resolving the default direction)."""
    th = {t.level: t for t in a.thresholds}
    w, c = th.get("warning"), th.get("critical")
    if not (w and c):
        return ""
    default = m.entry.direction if m else ""
    cw, cc = w.condition or default, c.condition or default
    if not (cw and cc):
        return ""
    if cw != cc:
        return f"warning ({cw}) and critical ({cc}) thresholds point in opposite directions"
    if (cw == "ABOVE" and w.value > c.value) or (cw == "BELOW" and w.value < c.value):
        return f"warning threshold {w.value:g} is more severe than critical {c.value:g} ({cw}): check the source"
    return ""


def _outputs(a: Alert, m, query, sel, fmt, skip, needs_review, mz, owner, convert: bool) -> list[Output]:
    outputs = []
    for t in a.thresholds or [Threshold("critical", 0.0)]:  # placeholder keeps the item reviewable
        condition = t.condition or (m.entry.direction if m else "ABOVE")
        value = t.value
        if m and convert:
            value, condition = m.entry.convert(t.value, condition)
        critical = m.entry.critical_event_type if m else "ERROR"
        prefix = f"[{REVIEW_TAG}] " if needs_review else ""
        name = f"{prefix}{a.name} ({t.level})"
        params = {"threshold": round(value, 4), "owner": owner}
        if fmt == "davis":
            event_type = "CUSTOM_ALERT" if t.level == "warning" else DAVIS_EVENT.get(critical, "ERROR_EVENT")
            template = _davis(a, query or PLACEHOLDER_DQL, condition, event_type, skip, mz)
            out = Output(a.source, "anomaly-detectors", f"{a.source}-{slug(a.name)}-{t.level}", name,
                         template, DAVIS, params, skip=skip)
        else:
            event_type = "CUSTOM_ALERT" if t.level == "warning" else critical
            template = _legacy(a, sel or PLACEHOLDER_SELECTOR, condition, event_type, skip, mz)
            out = Output(a.source, "metric-events", f"{a.source}-{slug(a.name)}-{t.level}", name,
                         template, LEGACY, params, skip=skip)
        outputs.append(out)
    return outputs


def _item(a: Alert, mq, m, tr: Translation, owner: str, skip: bool, review: list[str]) -> dict:
    return {"source": a.source, "kind": "alert", "id": a.uid, "title": a.name, "owner": owner,
            "query": a.query.expr, "pattern_match": mq.expr_match,
            "metrics": [{"metric": r.name, "dt_metric": mm.entry.dt_metric_key if mm else None,
                         "dql_metric": (mm.entry.dql_metric or None) if mm else None,
                         "conversion": mm.entry.conversion if mm else None,
                         "confidence": mm.entry.confidence if mm else "none"} for r, mm in mq.refs],
            "total": 1, "mapped": int(tr.ok), "exact": int(tr.status == EXACT),
            "approximate": int(tr.status == APPROX), "unconvertible": int(tr.status == UNCONV),
            "low_confidence": int(tr.ok and tr.confidence == "low"),
            "queries": [{"panel": "", "ref": a.query.ref_id, "expr": a.query.expr, "status": tr.status,
                         "confidence": tr.confidence if tr.ok else "none", "reasons": tr.reasons,
                         **({"assumptions": tr.assumptions} if tr.assumptions else {})}],
            "confidence": tr.confidence if tr.ok else "none",
            "thresholds": [f"{t.level} {t.condition or (m.entry.direction if m else '?')} {t.value}" for t in a.thresholds],
            "deployable": not skip, "review": review}


def _davis(a: Alert, query: str, condition: str, event_type: str, skip: bool, mz: str) -> dict:
    v, s, d = samples(a.window_minutes)
    m = re.search(r"by:\{([^,}]+)", query)
    by = m.group(1).strip() if m else "dt.entity.host"
    props = [("event.type", event_type), ("event.name", "{{ .name }}"),
             ("event.description", f"Migrated from {a.source} '{a.name}'. {a.description}".strip()),
             ("dt.source_entity", f"{{dims:{by}}}"), ("dt.owner", "{{ .owner }}"),
             ("migration.source", f"{a.source}:{a.uid}")] + ([("dt.management_zone", mz)] if mz else [])
    inputs = [("query", query), ("threshold", "{{ .threshold }}"), ("alertCondition", condition),
              ("alertOnMissingData", str(a.alert_on_no_data).lower()), ("violatingSamples", str(v)),
              ("slidingWindow", str(s)), ("dealertingSamples", str(d))]
    return {"enabled": not skip, "title": "{{ .name }}",
            "description": f"Migrated by dtmigrate from {a.source}. Owner: {{{{ .owner }}}}.",
            "source": "dtmigrate", "executionSettings": {"actor": None, "queryOffset": None},
            "analyzer": {"name": ANALYZER, "input": [{"key": k, "value": val} for k, val in inputs]},
            "eventTemplate": {"properties": [{"key": k, "value": val} for k, val in props]}}


def _legacy(a: Alert, sel: str, condition: str, event_type: str, skip: bool, mz: str) -> dict:
    v, s, d = samples(a.window_minutes)
    meta = [("owner", "{{ .owner }}"), ("source", f"{a.source}:{a.uid}")] + ([("managementZone", mz)] if mz else [])
    template = {
        "enabled": not skip, "summary": "{{ .name }}",
        "queryDefinition": {"type": "METRIC_SELECTOR", "metricSelector": sel},
        "modelProperties": {"type": "STATIC_THRESHOLD", "threshold": "@@threshold@@",
                            "alertOnNoData": a.alert_on_no_data, "alertCondition": condition,
                            "violatingSamples": v, "samples": s, "dealertingSamples": d},
        "eventTemplate": {"title": "{{ .name }}",
                          "description": "{metricname} is {alert_condition} the {threshold} threshold. "
                                         f"Migrated from {a.source} '{a.name}'. Owner: {{{{ .owner }}}}.",
                          "eventType": event_type, "davisMerge": True,
                          "metadata": [{"metadataKey": k, "metadataValue": val} for k, val in meta]},
    }
    dim = next((dd for p, dd in ENTITY_BY_PREFIX if sel.startswith(p)), None)
    if dim:
        template["eventEntityDimensionKey"] = dim
    return template
