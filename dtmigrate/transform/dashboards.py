"""Dashboards -> classic Dynatrace dashboard JSON and/or Gen3 (platform document) dashboards."""
from __future__ import annotations

from ..layout import classic_bounds
from ..model import Dashboard, Panel
from ..rosetta import CONFIDENCE_RANK, MappedQuery, Rosetta
from . import REVIEW_TAG, Output, Ownership, appd_dash, slug
from .translate import MAX_METRIC_KEYS, metric_keys
from .queries import APPROX, EXACT, UNCONV, Translation, agg_of, dql, metric_selector, render_dql, translate

CLASSIC_VIZ = {"timeseries": "GRAPH_CHART", "stat": "SINGLE_VALUE", "gauge": "SINGLE_VALUE", "table": "TABLE"}
GEN3_VIZ = {"timeseries": "lineChart", "stat": "singleValue", "gauge": "gauge", "table": "table", "pie": "pieChart",
            "healthlist": "table", "events": "table"}
COLORS = ["#2ab06f", "#f5d30f", "#dc172a"]  # ok, warning, critical
GEN3_HEADER_ROWS = 2


def transform(d: Dashboard, rosetta: Rosetta, own: Ownership, flavours: list[str]) -> tuple[list[Output], dict]:
    owner = own.owner(d.source, d.folder)
    mz = own.management_zone(owner)
    mapped = {p.id: [rosetta.map_query(q) for q in p.queries] for p in d.panels}
    # Gen3 variables: entity dimensions, or string dimensions (k8s.*) whose entity type can list the values
    var_rows = {v.name: rosetta.label(d.source, v.label) or ("", "") for v in d.variables}
    var_rows = {k: (dim, et) for k, (dim, et) in var_rows.items() if dim and (dim.startswith("dt.entity.") or et)}
    if rosetta.otel and rosetta.otel.mode == "otel":
        var_rows = {}              # entity variables do not exist for ingested metrics; $var filters are reported
    variables = {k: dim for k, (dim, _) in var_rows.items()}
    translated = {p.id: [classify(q, mq, rosetta, variables) for q, mq in zip(p.queries, mapped[p.id])]
                  for p in d.panels}
    if d.source == "grafana":
        for trs in translated.values():
            if len(metric_keys(t.ts for t in trs if t.ok)) > MAX_METRIC_KEYS:
                for t in trs:   # Grail rejects the whole tile (TOO_MANY_METRIC_KEYS_IN_TIMESERIES): send it to review
                    if t.ok:
                        t.status = UNCONV
                        t.reasons.append(f"panel uses more than {MAX_METRIC_KEYS} metric keys; Grail rejects one "
                                         "timeseries command with more (split the panel)")
    item = _report_item(d, mapped, translated, owner)
    params = {"owner": owner, "managementZone": mz, "source": f"{d.source}:{d.uid}"}
    base_id = f"{d.source}-{slug(d.title)}"
    outputs = []
    if "classic" in flavours:
        outputs.append(Output(d.source, "dashboards", base_id, f"[Migrated] {d.title}",
                              _classic(d, mapped, owner, mz, bool(item["review"])),
                              {"api": "dashboard"}, params, report=item))
    if "gen3" in flavours:
        outputs.append(Output(d.source, "documents", base_id, f"[Migrated] {d.title}",
                              _gen3(d, mapped, translated, var_rows, variables, bool(item["review"])),
                              {"document": {"kind": "dashboard", "private": False}}, params, report=item))
    item["targets"] = [f"{o.project}/{o.folder}/{o.template_file}" for o in outputs]
    return outputs, item


# ---------- classic ----------------------------------------------------------
def _classic(d: Dashboard, mapped, owner: str, mz: str, review: bool) -> dict:
    tags = ["migrated", f"source:{d.source}", f"owner:{owner}"] + ([f"mz:{mz}"] if mz else [])
    tags += [REVIEW_TAG] if review else []
    tiles = []
    for p in d.panels:
        bounds = classic_bounds(p.x, p.y, 24 if p.kind == "row" else p.w, 1 if p.kind == "row" else p.h)
        mqs = mapped[p.id]
        if p.kind in ("row", "text") or not any(mq.mapped for mq in mqs):
            tiles.append({"name": "Markdown", "tileType": "MARKDOWN", "configured": True, "bounds": bounds,
                          "tileFilter": {}, "markdown": _markdown(p, mqs)})
            continue
        queries, expressions = [], []
        for mq in mqs:
            for i, m in enumerate(mq.mapped):
                sel = metric_selector(m, agg_of(mq))
                queries.append({"id": f"{mq.query.ref_id}{i or ''}", "metric": m.entry.dt_metric_key,
                                "spaceAggregation": agg_of(mq).upper(), "timeAggregation": "DEFAULT",
                                "splitBy": m.split_by, "metricSelector": sel, "enabled": True})
                expressions.append(f"resolution=null&({sel}):limit(100):names")
        viz = {"type": CLASSIC_VIZ.get(p.kind, "GRAPH_CHART"), "global": {}, "rules": []}
        if p.thresholds:
            viz["thresholds"] = [{"axisTarget": "LEFT", "visible": True, "rules": _rules(p, "value")}]
        tiles.append({"name": "", "tileType": "DATA_EXPLORER", "configured": True, "bounds": bounds,
                      "tileFilter": {}, "customName": p.title or "Untitled", "queries": queries,
                      "visualConfig": viz, "queriesSettings": {"resolution": ""},
                      "metricExpressions": expressions})
    return {"dashboardMetadata": {"name": "{{ .name }}", "shared": True, "owner": "{{ .owner }}",
                                  "tags": tags, "preset": False},
            "tiles": tiles}


# ---------- Gen3 -------------------------------------------------------------
def classify(q, mq: MappedQuery, rosetta: Rosetta, variables: dict[str, str] | None = None) -> Translation:
    """Exact / approximate / unconvertible for one source query.
    Grafana PromQL goes through the AST translator. AppD/Opsview queries are single metric paths, so the
    Rosetta entry's documented equivalence decides. AppD series arrive pre-resolved (transform/appd_dash)."""
    if getattr(q, "resolved", None) is not None:
        return q.resolved
    if q.source == "grafana":
        return translate(q, rosetta, variables)
    if not mq.refs or mq.unmapped:
        return Translation(UNCONV, [f"unmapped metric(s) {mq.unmapped}" if mq.unmapped else "no metric found"])
    if any(not m.entry.dql_metric for m in mq.mapped):
        return Translation(UNCONV, [f"{m.entry.dt_metric_key} has no Grail metric" for m in mq.mapped
                                    if not m.entry.dql_metric])
    reasons = [f"{m.entry.dql_metric}: {m.entry.notes or 'approximate mapping'}" for m in mq.mapped
               if m.entry.equivalence != "exact"]
    reasons += [f"label(s) {m.dropped_labels} not mapped" for m in mq.mapped if m.dropped_labels]
    return Translation(APPROX if reasons else EXACT, reasons, mq.confidence)


def _gen3(d: Dashboard, mapped, translated, var_rows: dict, variables: dict[str, str], review: bool) -> dict:
    header = (f"# {{{{ .name }}}}\nOwner: **{{{{ .owner }}}}** | Source: `{{{{ .source }}}}`"
              + (f" | ⚠ {REVIEW_TAG}: see migration report" if review else ""))
    tiles = {"0": {"type": "markdown", "content": header}}
    layouts = {"0": {"x": 0, "y": 0, "w": 24, "h": GEN3_HEADER_ROWS}}
    for n, p in enumerate(d.panels, 1):
        key = str(n)
        y = p.y + GEN3_HEADER_ROWS
        if p.kind == "row":
            tiles[key], layouts[key] = {"type": "markdown", "content": f"## {p.title}"}, {"x": 0, "y": y, "w": 24, "h": 1}
            continue
        layouts[key] = {"x": p.x, "y": y, "w": p.w, "h": p.h}
        trs = translated[p.id]
        if d.source == "appd" and appd_dash.panel_markdown(p.kind, p.title, p.text, p.source_type):
            tiles[key] = {"type": "markdown", "content": appd_dash.panel_markdown(p.kind, p.title, p.text, p.source_type)}
            continue
        if p.kind == "text":
            query = None
        elif d.source == "appd":
            query = appd_dash.tile_query(p.kind, [t.dql for t in trs if t.ok and getattr(t, "dql", "")])
        elif d.source == "grafana":
            query = render_dql([(q.ref_id, t.ts) for q, t in zip(p.queries, trs) if t.ok and t.ts])
        else:
            query = dql([mq for mq, t in zip(mapped[p.id], trs) if t.ok], variables)
        if query is None:
            tiles[key] = {"type": "markdown", "content": _markdown(p, mapped[p.id], trs)}
            continue
        settings = {}
        if p.thresholds:
            settings["thresholds"] = [{"id": 0, "field": "", "isEnabled": True, "rules": _rules(p, "gen3")}]
        tiles[key] = {"type": "data", "title": p.title or "Untitled", "query": query,
                      "visualization": GEN3_VIZ.get(p.kind, "lineChart"), "visualizationSettings": settings,
                      "querySettings": {}}
    gen3_vars = [{"version": 2, "key": name, "type": "query", "visible": True, "editable": True, "multiple": True,
                  "input": f"fetch {dim if dim.startswith('dt.entity.') else 'dt.entity.' + etype.lower()}"
                           " | fields entity.name | sort entity.name asc"}
                 for name, (dim, etype) in var_rows.items()]
    if d.source == "appd":
        gen3_vars += appd_dash.gen3_variables(d, " ".join(str(t.get("query", "")) for t in tiles.values()))
    return {"version": 21, "variables": gen3_vars, "tiles": tiles, "layouts": layouts}


# ---------- shared -----------------------------------------------------------
def _rules(p: Panel, style: str) -> list[dict]:
    values = [0.0] + [t.value for t in p.thresholds]
    colors = [COLORS[0]] + COLORS[-len(p.thresholds):]
    if style == "gen3":
        return [{"id": i, "color": c, "comparator": "≥", "value": v} for i, (v, c) in enumerate(zip(values, colors))]
    return [{"value": v, "color": c} for v, c in zip(values, colors)]


def _markdown(p: Panel, mqs: list[MappedQuery], trs: list[Translation] | None = None) -> str:
    if p.kind == "row":
        return f"## {p.title}"
    if p.kind == "text":
        return p.text or p.title
    lines = [f"### {p.title or 'Untitled'}", f"**{REVIEW_TAG}**: no Dynatrace mapping for this panel."]
    for n, mq in enumerate(mqs):
        why = "; ".join(trs[n].reasons) if trs and trs[n].reasons else ""
        rosetta_unmapped = mq.unmapped if getattr(mq.query, "resolved", None) is None else []
        lines.append(f"- `{mq.query.expr.strip()}`" + (f" (unmapped: {', '.join(rosetta_unmapped)})" if rosetta_unmapped else "")
                     + (f" - {why}" if why else ""))
    if not mqs:
        lines.append(f"- source panel type `{p.source_type}` has no queries to migrate")
    return "\n".join(lines)


def _report_item(d: Dashboard, mapped: dict[str, list[MappedQuery]], translated: dict[str, list[Translation]],
                 owner: str) -> dict:
    metrics, review, queries, panels_ok, low = [], [], [], 0, 0
    counts = {EXACT: 0, APPROX: 0, UNCONV: 0}
    for p in d.panels:
        mqs, trs = mapped[p.id], translated[p.id]
        panels_ok += bool(mqs) and all(t.ok for t in trs)
        if p.kind == "other" and not p.queries:
            review.append(f"panel '{p.title}': unsupported type '{p.source_type}'")
        elif d.source == "appd" and p.kind in appd_dash.PANEL_REVIEW:
            review.append(f"panel '{p.title}' ({p.source_type}): {appd_dash.PANEL_REVIEW[p.kind]}")
        for mq, t in zip(mqs, trs):
            counts[t.status] += 1
            expr = mq.query.expr.strip()
            low += t.ok and t.confidence == "low"
            queries.append({"panel": p.title, "ref": mq.query.ref_id, "expr": expr, "status": t.status,
                            "confidence": t.confidence if t.ok else "none", "reasons": t.reasons})
            if t.assumptions:
                queries[-1]["assumptions"] = t.assumptions
            otel_ts = t.ts if t.ok and t.ts is not None and t.ts.otel else None
            if getattr(mq.query, "resolved", None) is not None:      # AppD: from the AppD metric map
                metrics.append({"panel": p.title, "metric": expr, "pattern_match": False,
                                "dt_metric": t.metric or None if t.ok else None, "dql_metric": t.metric or None,
                                "confidence": t.confidence if t.ok else "none"})
                refs = []
            elif otel_ts:                                           # OTel mode: the ingested names
                metrics += [{"panel": p.title, "metric": src, "pattern_match": False, "dt_metric": key,
                             "dql_metric": key, "confidence": t.confidence} for src, key in otel_ts.sources]
                refs = []
            else:
                refs = mq.refs
            for ref, m in refs:
                metrics.append({"panel": p.title, "metric": ref.name, "pattern_match": mq.expr_match,
                                "dt_metric": m.entry.dt_metric_key if m else None,
                                "dql_metric": (m.entry.dql_metric or None) if m else None,
                                "confidence": m.entry.confidence if m else "none"})
            if not t.ok:
                review.append(f"panel '{p.title}': unconvertible `{expr[:80]}`: {'; '.join(t.reasons)}")
            elif t.confidence in ("low", "none"):
                review.append(f"panel '{p.title}': {t.confidence} confidence for `{expr[:80]}`"
                               + (f" ({'; '.join(t.assumptions)})" if t.assumptions else ""))
    confs = [q["confidence"] for q in queries if q["status"] != UNCONV] or ["none"]
    return {"source": d.source, "kind": "dashboard", "id": d.uid, "title": d.title, "owner": owner,
            "panels": len(d.panels), "data_panels": sum(1 for p in d.panels if p.queries),
            "panels_converted": panels_ok, "metrics": metrics, "queries": queries,
            "total": sum(counts.values()), "mapped": counts[EXACT] + counts[APPROX],
            "exact": counts[EXACT], "approximate": counts[APPROX], "unconvertible": counts[UNCONV],
            "low_confidence": low,
            "confidence": "none" if counts[UNCONV] else min(confs, key=CONFIDENCE_RANK.get),
            "review": review}
