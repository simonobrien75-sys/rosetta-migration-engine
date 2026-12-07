"""Build Dynatrace queries (classic metric selectors and Grail DQL) from mapped queries."""
from __future__ import annotations

from ..rosetta import Mapping, MappedQuery
from .translate import APPROX, EXACT, UNCONV, Translation, render_dql, translate  # noqa: F401  (PromQL AST -> DQL)

AGGS = {"avg", "sum", "max", "min", "count"}
# Entity dimension a metric event should split by when the source query gave none.
ENTITY_BY_PREFIX = [("builtin:host.disk.", "dt.entity.disk"), ("builtin:host.net.nic", "dt.entity.network_interface"),
                    ("builtin:host.", "dt.entity.host"), ("builtin:service.", "dt.entity.service"),
                    ("builtin:synthetic.http", "dt.entity.http_check")]


def agg_of(mq: MappedQuery) -> str:
    return mq.query.aggregation if mq.query.aggregation in AGGS else "avg"


def _esc(value: str) -> str:
    """Escape entity-selector special characters with '~'."""
    return "".join("~" + c if c in '~(),"' else c for c in value)


def metric_selector(m: Mapping, agg: str = "avg", default_split: bool = False) -> str:
    sel = m.entry.dt_metric_key
    if m.filters:
        conds = [f'in("{dim}",entitySelector("type({etype}),entityName.equals({_esc(val)})"))'
                 for dim, etype, val in m.filters]
        sel += f":filter({conds[0] if len(conds) == 1 else 'and(' + ','.join(conds) + ')'})"
    split = list(m.split_by)
    if default_split and not split:
        split = [d for p, d in ENTITY_BY_PREFIX if sel.startswith(p)][:1]
    sel += ":splitBy(" + ",".join(f'"{d}"' for d in split) + ")"
    return f"{sel}:{agg}"


DQL_ENTITY_BY_PREFIX = [("dt.host.disk.", "dt.entity.disk"), ("dt.host.net.nic", "dt.entity.network_interface"),
                        ("dt.host.", "dt.entity.host"), ("dt.service.", "dt.entity.service"),
                        ("dt.kubernetes.", "k8s.workload.name")]


def dql(mqs: list[MappedQuery], variables: dict[str, str] | None = None, default_split: bool = False,
        first_only: bool = False) -> str | None:
    """One DQL timeseries for all mapped metrics of a panel, or None if nothing maps to Grail.

    variables: Grafana variable name -> Dynatrace dimension (for $var filters).
    """
    aggs, by, filters = [], [], []
    for mq in mqs:
        for i, (ref, m) in enumerate(mq.refs):
            if not m or not m.entry.dql_metric:
                continue
            alias = mq.query.ref_id + (str(i + 1) if len(mq.refs) > 1 else "")
            aggs.append(f"{alias} = {agg_of(mq)}({m.entry.dql_metric})")
            by += [d for d in m.split_by if d not in by]
            filters += [(dim, val) for dim, _, val in m.filters if (dim, val) not in filters]
            for _, value in ref.labels.values():
                var = value.lstrip("$").strip("{}") if value.startswith("$") else None
                if var and variables and var in variables and (variables[var], f"${var}") not in filters:
                    filters.append((variables[var], f"${var}"))
            if first_only:
                break
    if not aggs:
        return None
    if default_split and not by:
        metric = aggs[0].split("(", 1)[1].rstrip(")")
        by = [d for p, d in DQL_ENTITY_BY_PREFIX if metric.startswith(p)][:1]
    head = "timeseries " + (aggs[0].split(" = ", 1)[1] if len(aggs) == 1 else "{" + ", ".join(aggs) + "}")
    if by:
        head += ", by:{" + ", ".join(by) + "}"
    lines = [head]
    named = sorted({dim for dim, _ in filters} | {d for d in by if d.startswith("dt.entity.")})
    if named:
        lines.append("| fieldsAdd " + ", ".join(f"entityName({d})" for d in named))
    for dim, val in filters:
        lines.append(f"| filter in({dim}.name, array({val}))" if val.startswith("$")
                     else f'| filter {dim}.name == ' + '"' + str(val).replace("\\", "\\\\").replace('"', '\\"') + '"')
    return "\n".join(lines)
