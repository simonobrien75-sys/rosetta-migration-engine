"""The Rosetta Stone: data-driven metric mapping (rosetta/*.csv), no mappings in code.

Matching order for a query (legacy selector path, used by classic tiles and legacy alerts):
  1. `expr` entries: a regex over the whole (whitespace-free) expression, so common
     PromQL idioms such as 100*(1-rate(idle)) map to one Dynatrace metric;
  2. otherwise each metric selector is looked up by `exact` name or `regex`,
     most specific (label-filtered) entries first.

The Gen3/Davis DQL path (transform/queries.translate) walks the PromQL AST instead. It uses
the same `exact`/`regex` entries per selector plus `algebra` entries: a PromQL expression
(e.g. `(node_filesystem_size_bytes - node_filesystem_avail_bytes) / node_filesystem_size_bytes`)
whose canonical ratio form is compared with the query's, up to a constant factor.

Extra columns: source_type (gauge | counter | histogram | info), dql_kind (gauge: the Grail
metric is a gauge, already per-second for counter sources; count: a delta count, so rate()
becomes `rate:1s`), equivalence (exact | approximate).
"""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import otel
from .model import MetricRef, Query

CONFIDENCE_RANK = {"none": 0, "low": 1, "medium": 2, "high": 3}
DEFAULT_DIR = Path(__file__).resolve().parent.parent / "rosetta"
_CONVERSION = re.compile(r"^\s*(?:x\s*([*/])\s*([\d.e+]+)|([\d.]+)\s*-\s*x|x)\s*$")


@dataclass
class Entry:
    source_system: str
    match_type: str             # exact | regex | expr
    source_pattern: str
    label_filter: dict[str, str]
    dt_metric_key: str
    dql_metric: str
    unit_source: str
    unit_target: str
    conversion: str             # x | x*N | x/N | N-x  (applied to threshold values)
    direction: str              # default alert condition when the source does not say
    critical_event_type: str
    confidence: str
    notes: str
    source_type: str = "gauge"  # gauge | counter | histogram | info
    dql_kind: str = "gauge"     # gauge | count
    equivalence: str = "approximate"
    otel: bool = False          # synthesised for the OpenTelemetry ingest mode (dtmigrate/otel.py), not a CSV row
    assumptions: list[str] = field(default_factory=list)

    def inverse(self) -> tuple[float, float] | None:
        """(a, b) such that source_value = a * dynatrace_value + b, from the conversion column."""
        from fractions import Fraction
        m = _CONVERSION.match(self.conversion or "x")
        if not m:
            return None
        op, num, minuend = m.groups()
        if op:
            n = Fraction(num)
            return (1 / n, Fraction(0)) if op == "*" else (n, Fraction(0))
        if minuend:
            return Fraction(-1), Fraction(minuend)
        return Fraction(1), Fraction(0)

    def matches(self, ref: MetricRef) -> bool:
        if self.match_type == "regex":
            ok = re.fullmatch(self.source_pattern, ref.name) is not None
        else:
            ok = ref.name == self.source_pattern
        return ok and all(ref.labels.get(k, ("", None))[0] in ("=", "=~") and ref.labels[k][1] == v
                          for k, v in self.label_filter.items())

    def convert(self, value: float, condition: str) -> tuple[float, str]:
        """Apply the unit conversion to a threshold; 'N-x' (free% -> used%) also flips the condition."""
        m = _CONVERSION.match(self.conversion or "x")
        if not m:
            raise ValueError(f"unsupported conversion '{self.conversion}' for {self.source_pattern}")
        op, num, minuend = m.groups()
        if op:
            return (value * float(num) if op == "*" else value / float(num)), condition
        if minuend:
            return float(minuend) - value, {"ABOVE": "BELOW", "BELOW": "ABOVE"}.get(condition, condition)
        return value, condition


@dataclass
class Mapping:
    entry: Entry
    split_by: list[str] = field(default_factory=list)       # Dynatrace dimensions
    filters: list[tuple[str, str, str]] = field(default_factory=list)  # (dimension, entity type, entity name)
    dropped_labels: list[str] = field(default_factory=list)


@dataclass
class MappedQuery:
    query: Query
    refs: list[tuple[MetricRef, Mapping | None]]
    notes: list[str] = field(default_factory=list)
    expr_match: bool = False

    @property
    def mapped(self) -> list[Mapping]:
        return [m for _, m in self.refs if m]

    @property
    def unmapped(self) -> list[str]:
        return [r.name for r, m in self.refs if m is None]

    @property
    def confidence(self) -> str:
        if not self.refs or self.unmapped:
            return "none"
        worst = min((m.entry.confidence for m in self.mapped), key=CONFIDENCE_RANK.get)
        if self.query.has_arithmetic and not self.expr_match and worst != "low":
            worst = {"high": "medium", "medium": "low"}[worst]
        return worst

    @property
    def needs_review(self) -> bool:
        return self.confidence in ("none", "low")


class Rosetta:
    def __init__(self, directory: Path | str = DEFAULT_DIR, ingest_mode: str = "oneagent",
                 otel_naming: str = "default"):
        directory = Path(directory)
        # None for oneagent: behaviour is then exactly the CSV mapping. Otherwise the OTel ingest settings.
        self.otel = (otel.OtelConfig(ingest_mode, otel_naming, otel.load_overrides(directory))
                     if ingest_mode != "oneagent" else None)
        # metric_map.csv plus optional per-source extensions (metric_map_<source>.csv), same columns
        rows = _read(directory / "metric_map.csv")
        for extra in sorted(directory.glob("metric_map_*.csv")):
            rows += _read(extra)
        entries = [self._entry(r) for r in rows]
        self.expr_entries = [e for e in entries if e.match_type == "expr"]
        self.algebra_entries = [e for e in entries if e.match_type == "algebra"]
        # most specific first: label-filtered, then exact, then regex
        self.entries = sorted((e for e in entries if e.match_type in ("exact", "regex")),
                              key=lambda e: (-len(e.label_filter), e.match_type != "exact"))
        self.label_rows = _read(directory / "label_map.csv")

    @staticmethod
    def _entry(r: dict[str, str]) -> Entry:
        lf = dict(p.split("=", 1) for p in r["label_filter"].split(";") if "=" in p)
        return Entry(r["source_system"], r["match_type"] or "exact", r["source_pattern"], lf,
                     r["dt_metric_key"], r["dql_metric"], r["unit_source"], r["unit_target"],
                     r["conversion"] or "x", r["direction"] or "ABOVE",
                     r["critical_event_type"] or "ERROR", r["confidence"] or "low", r["notes"],
                     r.get("source_type") or "gauge", r.get("dql_kind") or "gauge",
                     r.get("equivalence") or "approximate")

    def lookup(self, source: str, ref: MetricRef) -> Entry | None:
        return next((e for e in self.entries if e.source_system == source and e.matches(ref)), None)

    def label(self, source: str, label: str, metric: str = "") -> tuple[str, str] | None:
        """Dynatrace (dimension, entity type) for a source label; rows with a metric_pattern win.
        Returns None for unknown labels and ("", "") for known labels that are safe to drop."""
        r = self.label_row(source, label, metric)
        return (r["dt_dimension"], r["entity_type"]) if r else None

    def label_row(self, source: str, label: str, metric: str = "") -> dict | None:
        """The label_map row for a source label (incl. `on_drop`: why dropping it is only approximate)."""
        rows = [r for r in self.label_rows if r["source_system"] == source and r["source_label"] == label]
        for r in sorted(rows, key=lambda r: not r.get("metric_pattern")):
            if not r.get("metric_pattern") or re.fullmatch(r["metric_pattern"], metric):
                return r
        return None

    def _mapping(self, entry: Entry, source: str, ref: MetricRef, group_by) -> Mapping:
        m = Mapping(entry)
        for label, (op, value) in ref.labels.items():
            if label in entry.label_filter:
                continue
            found = self.label(source, label, ref.name)
            if found is None:
                m.dropped_labels.append(label)  # unknown label: reported
                continue
            dim, etype = found
            if not dim:
                continue  # known source-only label (e.g. job): safe to drop
            if op == "=" and value and "$" not in value:
                m.filters.append((dim, etype, value))
            _add(m.split_by, dim)  # variables, regex and negative matches split instead of filter
        for label in group_by:
            dim = (self.label(source, label, ref.name) or ("", ""))[0]
            if dim:
                _add(m.split_by, dim)
        return m

    def map_query(self, query: Query) -> MappedQuery:
        compact = re.sub(r"\s+", "", query.expr)
        for e in self.expr_entries:
            if e.source_system == query.source and query.metrics and re.search(e.source_pattern, compact):
                labels: dict = {}
                for r in query.metrics:
                    labels.update(r.labels)
                ref = MetricRef(query.metrics[0].name, labels)
                return MappedQuery(query, [(ref, self._mapping(e, query.source, ref, query.group_by))],
                                   expr_match=True)
        refs = []
        for r in query.metrics:
            e = self.lookup(query.source, r)
            refs.append((r, self._mapping(e, query.source, r, query.group_by) if e else None))
        mq = MappedQuery(query, refs)
        if not query.metrics:
            mq.notes.append("no metric found in query")
        if query.has_arithmetic:
            mq.notes.append("expression uses arithmetic/functions; Dynatrace query shows base metric only")
        return mq


def _add(items: list[str], value: str) -> None:
    if value not in items:
        items.append(value)


def _read(path: Path) -> list[dict[str, str]]:
    with open(path, newline="", encoding="utf-8") as f:
        return [{k: (v or "").strip() for k, v in row.items()} for row in csv.DictReader(f)]
