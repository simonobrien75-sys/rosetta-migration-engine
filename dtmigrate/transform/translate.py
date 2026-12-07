"""PromQL AST -> DQL translation (Gen3 data tiles and Davis detectors).

The translator evaluates the AST bottom-up into a `TS`: a set of Grail aggregation terms
that share one `timeseries` command (same by:/filter:/shift:), plus a DQL array expression
over those terms (A_1[] / A_2[] * 100, ...). Constants are exact fractions, and Rosetta unit
conversions are *inverted*, so the DQL yields the same values and units as the PromQL. That
keeps the copied Grafana thresholds valid.

Every result is classified honestly:
  exact          every mapping is documented as identical and nothing was dropped
  approximate    convertible, with at least one stated reason (window, scope, unit, guess...)
  unconvertible  no faithful DQL; the reason is reported and the panel is flagged for review

Idioms handled: rate/irate/increase of counters (Grail per-second gauge, or `rate:1s` on a
Grail count), *_over_time, sum/avg/max/min by/without, count(info metric), binary arithmetic
between selectors with matching dimensions, scalar arithmetic, comparison filters, offset ->
shift:, histogram_quantile -> percentile(), F_sum/F_count -> avg(), the node_exporter
"sum over CPUs / CPU count" average, and Rosetta `algebra` entries (canonical ratio forms such
as used = total - free) that map a whole expression to one Dynatrace metric.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from fractions import Fraction

from .. import otel
from .. import promql as P
from ..model import MetricRef
from ..rosetta import CONFIDENCE_RANK, Entry

EXACT, APPROX, UNCONV = "exact", "approximate", "unconvertible"
NATURAL_DIMS = [("dt.host.disk.", ["dt.entity.disk"]), ("dt.host.net.nic.", ["dt.entity.network_interface"]),
                ("dt.host.", ["dt.entity.host"]), ("dt.service.", ["dt.entity.service"]),
                ("dt.kubernetes.container.", ["k8s.namespace.name", "k8s.pod.name", "k8s.container.name"]),
                ("dt.kubernetes.node.", ["k8s.node.name"]),
                ("dt.kubernetes.pods", ["k8s.namespace.name", "k8s.workload.name"]),
                ("dt.runtime.", ["dt.entity.process_group_instance"]),
                ("dt.process.", ["dt.entity.process_group_instance"])]
DEDUPE_VALUES = {"", "POD"}       # cAdvisor `container!=""` / `!="POD"` only remove pod-level duplicate series
_DUR = {"ms": Fraction(1, 1000), "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800, "y": 31536000}


class Unconvertible(Exception):
    pass


def natural_dims(metric: str) -> list[str]:
    return next((list(d) for p, d in NATURAL_DIMS if metric.startswith(p)), [])


def var_of(value: str) -> str | None:
    """Grafana variable behind a label value: "$node", "${node}", "^$Node$", "[[node]]"."""
    m = re.fullmatch(r"\^?(?:\$\{(\w+)(?::\w+)?\}|\$(\w+)|\[\[(\w+)\]\])\$?", value or "")
    return next((g for g in m.groups() if g), None) if m else None


def seconds(duration: str | None) -> Fraction | None:
    text = (duration or "").strip()
    parts = re.findall(r"(\d+)(ms|[smhdwy])", text)
    if not parts or "".join(n + u for n, u in parts) != text:
        return None
    return sum((Fraction(int(n)) * _DUR[u] for n, u in parts), Fraction(0))


@dataclass
class Term:
    metric: str
    agg: str = "avg"
    rate: bool = False
    pct: Fraction | None = None
    reduced: bool = False       # an explicit space aggregation chose `agg`
    delta: bool = False         # delta counter (sum over time is meaningful)
    otel: bool = False          # metric ingested through the OTel Collector

    def render(self) -> str:
        args = [self.metric] + ([_num(self.pct)] if self.pct is not None else []) + (["rate:1s"] if self.rate else [])
        # Differential test vs Prometheus (2026-11-03): DQL's first argument aggregates over time AND series.
        # sum(gauge) added every sample in the bucket (4x at a 15 s scrape); avg(counter, rate:1s) averaged
        # samples, not series. `rollup:` fixes the time aggregation so only the space aggregation remains.
        if self.otel and self.pct is None:
            if self.rate and self.agg in ("avg", "min", "max"):
                args.append("rollup:sum")
            elif not self.delta and not self.rate and self.agg == "sum":
                args.append("rollup:avg")
        return f"{self.agg}({', '.join(args)})"


@dataclass
class TS:
    expr: tuple                  # ("t", i) | ("n", Fraction) | ("op", op, l, r) | ("neg", e)
    terms: list[Term]
    dims: list[str] = field(default_factory=list)
    filters: list[tuple[str, str]] = field(default_factory=list)   # (dimension, "$var" or literal)
    reasons: list[str] = field(default_factory=list)
    conf: str = "high"
    shift: str | None = None
    sources: list[tuple[str, str]] = field(default_factory=list)   # (PromQL metric, Grail metric)
    exact: bool = True
    interval: str | None = None                                    # OTel mode: `, interval:1h` (increase)
    otel: bool = False                                             # resolved through dtmigrate/otel.py
    assumptions: list[str] = field(default_factory=list)           # unverified OTel assumptions (O-numbers)


@dataclass
class C:
    value: Fraction


@dataclass
class Translation:
    status: str
    reasons: list[str]
    confidence: str = "none"
    ts: TS | None = None
    assumptions: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status != UNCONV


def _num(v) -> str:
    v = Fraction(v)
    return str(v.numerator) if v.denominator == 1 else format(float(v), ".10g")


def _add(items: list, value) -> None:
    if value not in items:
        items.append(value)


def _worst(a: str, b: str) -> str:
    return min(a, b, key=CONFIDENCE_RANK.get)


# ---------- expression algebra over terms ----------------------------------------------
def _affine(e: tuple):
    """(k, c, term index) if e == k*term + c (constants: (0, c, None)), else None."""
    kind = e[0]
    if kind == "t":
        return Fraction(1), Fraction(0), e[1]
    if kind == "n":
        return Fraction(0), e[1], None
    if kind == "neg":
        a = _affine(e[1])
        return (-a[0], -a[1], a[2]) if a else None
    op, l, r = e[1], _affine(e[2]), _affine(e[3])
    if not l or not r:
        return None
    (k1, c1, t1), (k2, c2, t2) = l, r
    if op in "+-":
        s = 1 if op == "+" else -1
        if t1 is not None and t2 is not None and t1 != t2:
            return None
        return k1 + s * k2, c1 + s * c2, t1 if t1 is not None else t2
    if op == "*":
        if t1 is None:
            return c1 * k2, c1 * c2, t2
        if t2 is None:
            return k1 * c2, c1 * c2, t1
        return None
    if op == "/" and t2 is None and c2 != 0:
        return k1 / c2, c1 / c2, t1
    return None


def simplify(e: tuple) -> tuple:
    a = _affine(e)
    if a:
        k, c, t = a
        if t is None or k == 0:
            return ("n", c)
        out = ("t", t) if k == 1 else ("op", "*", ("t", t), ("n", k))
        return out if c == 0 else ("op", "+", out, ("n", c))
    if e[0] == "op":
        return ("op", e[1], simplify(e[2]), simplify(e[3]))
    if e[0] == "neg":
        return ("neg", simplify(e[1]))
    return e


def _render_expr(e: tuple, names: list[str]) -> str:
    kind = e[0]
    if kind == "t":
        return f"{names[e[1]]}[]"
    if kind == "n":
        return _num(e[1])
    if kind == "neg":
        return f"-({_render_expr(e[1], names)})"
    op, l, r = e[1], e[2], e[3]
    if op == "*" and r[0] == "n" and r[1] == -1:
        return f"-{_wrap(l, names, tight=True)}"
    if op == "*" and r[0] == "n" and 0 < abs(r[1]) < 1 and (1 / r[1]).denominator == 1:
        return f"{_wrap(l, names, tight=True)} / {_num(1 / r[1])}"          # x * 0.01 -> x / 100
    if op == "+" and l[0] == "op" and l[1] == "*" and l[3][0] == "n" and l[3][1] == -1:
        return f"{_render_expr(r, names)} - {_wrap(l[2], names)}"           # -x + c -> c - x
    if op == "+" and r[0] == "n" and r[1] < 0:
        return f"{_render_expr(l, names)} - {_num(-r[1])}"
    tight = op in "*/"
    return f"{_wrap(l, names, tight)} {op} {_wrap(r, names, tight, right=op in '-/')}"


def _wrap(e: tuple, names: list[str], tight: bool = False, right: bool = False) -> str:
    s = _render_expr(e, names)
    if e[0] == "op" and (e[1] in "+-" and (tight or right) or (e[1] in "*/" and right and tight)):
        return f"({s})"
    return s


def _shift_terms(e: tuple, n: int) -> tuple:
    if e[0] == "t":
        return ("t", e[1] + n)
    if e[0] == "op":
        return ("op", e[1], _shift_terms(e[2], n), _shift_terms(e[3], n))
    if e[0] == "neg":
        return ("neg", _shift_terms(e[1], n))
    return e


def _term_ids(e: tuple):
    if e[0] == "t":
        yield e[1]
    elif e[0] == "op":
        yield from _term_ids(e[2])
        yield from _term_ids(e[3])
    elif e[0] == "neg":
        yield from _term_ids(e[1])


def _linear_terms(e: tuple) -> bool:
    """True if e is a sum/difference of constant multiples of terms (aggregation distributes over it)."""
    if e[0] == "t":
        return True
    if e[0] == "neg":
        return _linear_terms(e[1])
    if e[0] == "op" and e[1] in "+-":
        return _linear_terms(e[2]) and _linear_terms(e[3])
    if e[0] == "op" and e[1] in "*/" and e[3][0] == "n":
        return _linear_terms(e[2])
    return False


# ---------- canonical ratio forms for Rosetta `algebra` idioms ---------------------------
class _NotCanonical(Exception):
    pass


def _lin_mul(a: dict, b: dict) -> dict:
    if set(a) <= {""}:
        return {k: v * a.get("", 0) for k, v in b.items() if v * a.get("", 0) != 0}
    if set(b) <= {""}:
        return {k: v * b.get("", 0) for k, v in a.items() if v * b.get("", 0) != 0}
    raise _NotCanonical("product of two metric terms")


def _lin_add(a: dict, b: dict, s: int = 1) -> dict:
    out = dict(a)
    for k, v in b.items():
        out[k] = out.get(k, 0) + s * v
    return {k: v for k, v in out.items() if v != 0}


def canonical(node, info: dict, rated: bool = False) -> tuple[dict, dict]:
    """(numerator, denominator) linear forms over metric keys; `info` collects selectors and aggregations.
    rate/irate/increase are transparent (a ratio of rates equals a ratio of increases); a rated metric
    gets a distinct key (name + "'")."""
    if isinstance(node, P.Num):
        return ({"": Fraction(node.value)} if node.value else {}), {"": Fraction(1)}
    if isinstance(node, P.Selector):
        if not node.name:
            raise _NotCanonical("no metric name")
        info["selectors"].append(node)
        return {node.name + ("'" if rated else ""): Fraction(1)}, {"": Fraction(1)}
    if isinstance(node, P.Call) and node.func in ("rate", "irate", "increase") and len(node.args) == 1:
        return canonical(node.args[0], info, True)
    if isinstance(node, P.Agg) and node.op in ("sum", "avg", "max", "min") and node.param is None:
        info["aggs"].append(node)
        return canonical(node.expr, info, rated)
    if isinstance(node, P.Neg):
        n, d = canonical(node.expr, info, rated)
        return {k: -v for k, v in n.items()}, d
    if isinstance(node, P.Bin) and node.op in P.COMPARISONS and not node.bool_mod and isinstance(node.rhs, P.Num):
        info["dropped"].append(f"comparison filter `{node.op} {_num(Fraction(node.rhs.value))}` not applied")
        return canonical(node.lhs, info, rated)
    if isinstance(node, P.Bin) and node.op in ("+", "-", "*", "/") and not node.group and not node.bool_mod:
        (na, da), (nb, db) = canonical(node.lhs, info, rated), canonical(node.rhs, info, rated)
        if node.op in "+-":
            s = 1 if node.op == "+" else -1
            if da == db:
                return _lin_add(na, nb, s), da
            return _lin_add(_lin_mul(na, db), _lin_mul(nb, da), s), _lin_mul(da, db)
        if node.op == "*":
            if set(da) <= {""} and set(db) <= {""}:
                return _lin_mul(na, nb), _lin_mul(da, db)
            raise _NotCanonical("multiplying ratios")
        if set(da) <= {""} and set(db) <= {""}:
            return _lin_mul(na, db), _lin_mul(da, nb)
        if da == db:
            return na, nb
        raise _NotCanonical("nested ratio")
    raise _NotCanonical(type(node).__name__)


def normalise(n: dict, d: dict) -> tuple[dict, dict]:
    if not d:
        raise _NotCanonical("zero denominator")
    keys = sorted(k for k in d if k)
    lead = d[keys[0]] if keys else d[""]
    return {k: v / lead for k, v in n.items()}, {k: v / lead for k, v in d.items()}


def proportional(form: tuple[dict, dict], pattern: tuple[dict, dict]) -> Fraction | None:
    """k such that form == k * pattern (same denominator, proportional numerator), else None."""
    (n, d), (pn, pd) = form, pattern
    if d != pd or set(n) != set(pn) or not n:
        return None
    key = sorted(n)[0]
    k = n[key] / pn[key]
    return k if all(n[x] == k * pn[x] for x in n) else None


def _info() -> dict:
    return {"selectors": [], "aggs": [], "dropped": []}


def _is_cpu_count(n) -> bool:
    """count(count(node_cpu_seconds_total) by (cpu)) or count(node_cpu_seconds_total{mode="x"})."""
    if not (isinstance(n, P.Agg) and n.op == "count"):
        return False
    x = n.expr
    if isinstance(x, P.Agg) and x.op == "count" and "cpu" in x.grouping and not x.without:
        x = x.expr
    elif not (isinstance(x, P.Selector) and any(l == "mode" and op == "=" for l, op, _ in x.matchers)):
        return False
    return isinstance(x, P.Selector) and x.name == "node_cpu_seconds_total"


# ---------- the translator -----------------------------------------------------------------
class Translator:
    def __init__(self, rosetta, source: str = "grafana", variables: dict[str, str] | None = None):
        """variables: Grafana variable name -> Dynatrace dimension (dashboards); None for alerts."""
        self.r, self.source, self.variables = rosetta, source, variables
        self.otel = getattr(rosetta, "otel", None)
        self._patterns = []
        for e in ([] if self.otel and self.otel.mode == "otel" else rosetta.algebra_entries):
            if e.source_system == source:
                try:
                    self._patterns.append((e, normalise(*canonical(P.parse_ast(e.source_pattern), _info()))))
                except (P.ParseError, _NotCanonical):
                    continue

    def translate(self, query) -> Translation:
        if query.ast is None:
            return Translation(UNCONV, [f"PromQL could not be parsed: {query.parse_error or 'no expression'}"])
        try:
            v = self.ev(query.ast)
            if isinstance(v, C):
                raise Unconvertible("constant expression (no metric)")
        except Unconvertible as e:
            return Translation(UNCONV, [str(e)])
        except RecursionError:   # e.g. 20,000 terms joined by `+`: send to review instead of crashing the run
            return Translation(UNCONV, ["expression too large to translate safely"])
        v.expr = simplify(v.expr)
        self._legend_split(v, query)
        reasons = list(dict.fromkeys(v.reasons))
        status = EXACT if v.exact and not reasons else APPROX
        return Translation(status, reasons or ([] if status == EXACT else ["mapping documented as approximate"]),
                           v.conf, v, list(dict.fromkeys(v.assumptions)))

    def _legend_split(self, v: TS, query) -> None:
        """Without a space aggregation PromQL returns one line per series, but DQL `timeseries` merges them
        unless told to split (differential test 2026-11-03: 2 Prometheus series vs 1 Dynatrace line). The Grafana
        legend (`{{device}}`) names the labels that tell the lines apart, so split by those."""
        if not v.otel or any(t.reduced for t in v.terms):
            return
        labels = re.findall(r"{{\s*([A-Za-z_][A-Za-z0-9_]*)\s*}}", getattr(query, "legend", "") or "")
        metric = v.sources[0][0] if v.sources else ""
        for label in labels:   # faithful to the source, so no review note (it would demote `exact`)
            row = self._row(v, label, metric)
            dim = row["dt_dimension"] if row else None
            if dim and dim not in v.dims:
                v.dims.append(dim)
        # The legend does not prove which labels tell the series apart (`{{instance}}` on per-CPU series still
        # merges CPUs: differential test 2026-11-03), so an unaggregated query is always reviewed.
        v.conf = _worst(v.conf, "low")
        v.assumptions.append("SPLIT: PromQL shows one line per series here; Dynatrace splits only by "
                             + (", ".join(v.dims) if v.dims else "nothing") + "; add by:{...} for any other label "
                             "that differs between series")

    # ---- evaluation
    def ev(self, n):
        if isinstance(n, (P.Bin, P.Agg)):
            hit = self.algebra(n)
            if hit:
                return hit
        if isinstance(n, P.Num):
            if n.value != n.value or n.value in (float("inf"), float("-inf")):
                raise Unconvertible("Inf/NaN literal")
            return C(Fraction(n.value))
        if isinstance(n, P.Var):
            raise Unconvertible(f"template variable ${n.name} used as a value")
        if isinstance(n, P.Str):
            raise Unconvertible("string literal")
        if isinstance(n, P.Selector):
            return self.selector(n)
        if isinstance(n, P.Neg):
            v = self.ev(n.expr)
            if isinstance(v, C):
                return C(-v.value)
            v.expr = ("neg", v.expr)
            return v
        if isinstance(n, P.Subquery):
            raise Unconvertible("subquery [range:step]")
        if isinstance(n, P.Call):
            return self.call(n)
        if isinstance(n, P.Agg):
            return self.agg(n)
        if isinstance(n, P.Bin):
            return self.binary(n)
        raise Unconvertible(f"unsupported node {type(n).__name__}")

    def selector(self, n: P.Selector, fn: str | None = None) -> TS:
        if not n.name:
            raise Unconvertible("selector without a fixed metric name ({__name__=~...})")
        if n.at:
            raise Unconvertible("@ modifier")
        e = self.entry_for(n, fn)
        if not e:
            raise Unconvertible(f"no Dynatrace mapping for `{n.name}`")
        if e.source_type == "histogram":
            raise Unconvertible(f"histogram family `{n.name}` used outside histogram_quantile or sum/count")
        return self.from_entry(e, [n], n.name, fn)

    def entry_for(self, n: P.Selector, fn: str | None, family: bool = False) -> Entry | None:
        """The mapping for a selector: the Rosetta CSV (oneagent), the ingested OTel name (otel), or the CSV where
        it gives a Grail metric and the OTel name otherwise (hybrid). family: n.name is a histogram family."""
        mode = self.otel.mode if self.otel else "oneagent"
        e = self.r.lookup(self.source, MetricRef(n.name, n.labels())) if mode != "otel" else None
        if mode == "oneagent" or (e and e.dql_metric and e.equivalence != "legacy_only"):
            return e
        try:
            r = (otel.resolve_family(n.name, self.otel) if family
                 else otel.resolve(n.name, fn, n.labels(), self.otel))
        except otel.OtelUnsupported as ex:
            raise Unconvertible(str(ex)) from None
        return Entry(self.source, "exact", n.name, {}, "", r.key, "", "", "x", "ABOVE", "ERROR",
                     "low" if r.assumptions else "high", r.note, r.mtype,
                     "count" if r.mtype == "counter" else "gauge",
                     "exact" if r.mtype == "gauge" else "approximate", otel=True, assumptions=list(r.assumptions))

    @staticmethod
    def _assume(ts: TS, text: str) -> None:
        _add(ts.assumptions, text)
        if not text.startswith(otel.VERIFIED):
            ts.conf = _worst(ts.conf, "low")

    def _row(self, ts: TS, label: str, ctx: str) -> dict | None:
        """label_map row for a label; OTel series keep every label as a dimension (job/instance renamed)."""
        if ts.otel:
            if label in otel.RESOURCE_LABELS:
                self._assume(ts, otel.RESOURCE_LABELS[label])
            return {"dt_dimension": otel.dimension(label), "on_drop": ""}
        return self.r.label_row(self.source, label, ctx)

    def from_entry(self, e, selectors: list, name: str, fn: str | None) -> TS:
        if e.equivalence == "legacy_only":
            raise Unconvertible(f"no Dynatrace metric for `{name}` with this label filter ({e.notes})")
        if not e.dql_metric:
            raise Unconvertible(f"`{name}` has no Grail metric ({e.notes or 'classic only'})")
        term = Term(e.dql_metric)
        ts = TS(("t", 0), [term], conf=e.confidence, sources=[(name, e.dql_metric)],
                exact=e.equivalence == "exact", otel=e.otel, assumptions=list(e.assumptions))
        if e.equivalence != "exact":
            ts.reasons.append(f"`{name}` → `{e.dql_metric}`: {e.notes or 'approximate mapping'}")
        scale = Fraction(1)
        term.otel = bool(e.otel)
        if e.source_type == "counter":
            term.delta = bool(e.otel) or e.dql_kind == "count"
            if fn is None:
                raise Unconvertible(f"counter `{name}` used without rate()/increase()")
            if e.otel:
                self._otel_counter(ts, term, fn, selectors[0])
            elif fn == "rate":
                term.rate = e.dql_kind == "count"
                ts.reasons.append("rate() window approximated by Dynatrace per-interval values")
            elif fn == "increase":
                if e.dql_kind == "count":
                    term.agg = "sum"
                    ts.reasons.append("increase([window]) shown as the per-interval sum")
                else:
                    secs = seconds(selectors[0].range)
                    if secs is None:
                        raise Unconvertible(f"increase() over a variable window `{selectors[0].range}`")
                    scale = secs
                    ts.reasons.append(f"increase([{selectors[0].range}]) = per-second rate × {_num(secs)} s")
            elif fn == "hist":
                pass
            else:
                raise Unconvertible(f"{fn} of counter `{name}`")
        elif e.source_type == "info":
            if fn != "count":
                raise Unconvertible(f"info metric `{name}` is only convertible inside count()")
        elif e.source_type == "histogram":
            if fn != "hist":
                raise Unconvertible(f"histogram family `{name}` used directly")
        elif fn in ("rate", "increase"):
            raise Unconvertible(f"{fn}() of non-counter `{name}`")
        elif fn and fn.startswith("over_time:"):
            term.agg = fn.split(":")[1]
            ts.reasons.append(f"{term.agg}_over_time window replaced by the Dynatrace interval {term.agg}")
        inv = e.inverse()
        if inv is None:
            raise Unconvertible(f"unsupported conversion `{e.conversion}` for `{name}`")
        a, b = inv[0] * scale, inv[1] * scale
        ts.expr = ("op", "+", ("op", "*", ("t", 0), ("n", a)), ("n", b))
        for sel in selectors:
            self.labels(ts, sel, e)
            if sel.offset:
                if ts.shift not in (None, sel.offset):
                    raise Unconvertible("different offsets in one expression")
                ts.shift = sel.offset
                ts.reasons.append(f"offset {sel.offset} → timeseries shift:-{sel.offset.lstrip('-')}")
        for d in natural_dims(e.dql_metric):
            _add(ts.dims, d)
        return ts

    @staticmethod
    def _otel_counter(ts: TS, term: Term, fn: str, sel: P.Selector) -> None:
        """Delta counters (O8, O9): rate -> sum(x, rate:1s); increase -> sum(x) per interval (O11)."""
        if fn not in ("rate", "increase"):
            raise Unconvertible(f"{fn} of counter `{sel.name}`")
        term.agg = "sum"
        if fn == "rate":
            term.rate = True
            ts.reasons.append(f"rate([{sel.range}]) window replaced by the chart interval; delta counter via "
                              "sum(rate:1s) (O8, O11)")
            return
        secs = seconds(sel.range)
        if secs is None:
            ts.reasons.append(f"increase() over a variable window `{sel.range}`: the chart interval is used (O11)")
            return
        if secs < 60:
            secs = Fraction(60)
            ts.reasons.append("window shorter than one minute clamped to interval:1m (O13)")
        n = int(secs)
        ts.interval = f"{n // 86400}d" if n % 86400 == 0 else f"{n // 3600}h" if n % 3600 == 0 else f"{-(-n // 60)}m"
        ts.reasons.append(f"increase([{sel.range}]) = sum of delta counts per interval:{ts.interval} (O11)")

    def labels(self, ts: TS, sel: P.Selector, e) -> None:
        for label, op, value in sel.matchers:
            if label == "__name__" or (label in e.label_filter and op in ("=", "=~")):
                continue
            if op in ("!=", "!~") and value in DEDUPE_VALUES:
                continue
            var = var_of(value)
            row = self._row(ts, label, sel.name or "")
            if row is None:
                if var:
                    ts.reasons.append(f"label `{label}` (${var}) has no Dynatrace dimension; filter dropped")
                    continue
                raise Unconvertible(f"selection `{label}{op}\"{value}\"` has no Dynatrace dimension")
            dim = row["dt_dimension"]
            if not dim:
                if row.get("on_drop"):
                    ts.reasons.append(f"`{label}{op}\"{value}\"`: {row['on_drop']}")
                continue
            _add(ts.dims, dim)
            if var and op in ("=", "=~"):
                if self.variables is not None and self.variables.get(var) == dim:
                    _add(ts.filters, (dim, f"${var}"))
                else:
                    ts.reasons.append(f"`{label}` filter on ${var} not applied (no matching Dynatrace variable)")
            elif op == "=" and "$" not in value:
                _add(ts.filters, (dim, value))
            elif op == "!=" and not var:
                _add(ts.filters, (dim, RAW + f'{dim} != "{_dql_str(value)}"'))
            elif op in ("=~", "!~") and not var and (pred := regex_pred(dim, value)):
                _add(ts.filters, (dim, RAW + (pred if op == "=~" else f"not({pred})")))
            else:
                # dropping a filter changes the numbers, so it must reach a human (trial 2026-11-03)
                ts.conf = _worst(ts.conf, "low")
                kind = "regex" if "~" in op else "negative"
                ts.reasons.append(f"{kind} filter `{label}{op}\"{value}\"` not applied (values include series the "
                                  f"source excluded); review")

    def call(self, n: P.Call):
        f, args = n.func, n.args
        if f in ("rate", "irate", "increase", "avg_over_time", "max_over_time", "min_over_time"):
            if len(args) != 1 or not isinstance(args[0], P.Selector) or args[0].range is None:
                raise Unconvertible(f"{f}() over something other than a range selector")
            if f == "irate":
                ts = self.selector(args[0], "rate")
                ts.reasons.append("irate() (last two samples) approximated by an interval rate")
                if ts.otel:
                    ts.interval = "1m"
                    ts.reasons.append("no instant rate in Grail: interval:1m used (O13)")
                return ts
            return self.selector(args[0], f if f in ("rate", "increase") else "over_time:" + f.split("_")[0])
        if f == "histogram_quantile":
            return self.histogram(n)
        if f in ("scalar", "sort", "sort_desc", "vector") and len(args) == 1:
            v = self.ev(args[0])
            if f == "scalar" and isinstance(v, TS) and v.dims:
                raise Unconvertible("scalar() of a per-entity series")
            return v
        if f == "time":
            raise Unconvertible("time() arithmetic (uptime / expiry) has no Grail metric")
        raise Unconvertible(f"function {f}() has no DQL translation")

    def histogram(self, n: P.Call):
        if len(n.args) != 2:
            raise Unconvertible("histogram_quantile() needs 2 arguments")
        q, inner = self.ev(n.args[0]), n.args[1]
        if not isinstance(q, C) or not 0 <= q.value <= 1:
            raise Unconvertible("histogram_quantile() with a non-constant quantile")
        agg = inner if isinstance(inner, P.Agg) else None
        if agg:
            if agg.op != "sum" or agg.without or "le" not in agg.grouping:
                raise Unconvertible("histogram_quantile() over buckets not summed by (le)")
            inner = agg.expr
        if not (isinstance(inner, P.Call) and inner.func in ("rate", "irate", "increase") and inner.args
                and isinstance(inner.args[0], P.Selector) and (inner.args[0].name or "").endswith("_bucket")):
            raise Unconvertible("histogram_quantile() over something other than rate(<histogram>_bucket)")
        sel = inner.args[0]
        family = sel.name[:-len("_bucket")]
        if self.otel:
            e = self.entry_for(P.Selector(family, sel.matchers), "hist", family=True)
        else:
            e = self.r.lookup(self.source, MetricRef(family, sel.labels()))
        if not e or e.source_type != "histogram":
            raise Unconvertible(f"no Dynatrace mapping for histogram `{family}`")
        if e.otel:
            # Trial tenant 2026-11-03: a Prometheus histogram sent through the Collector (prometheus receiver
            # + cumulativetodelta + OTLP) was stored as `<family>` (sum/count only) plus `<family>_bucket` with
            # an `le` dimension; percentile(<family>, q) returned no data. Don't emit a tile that stays empty.
            raise Unconvertible(f"histogram_quantile() on `{family}`: percentile() over an OTel-ingested Prometheus "
                                "histogram returned no data on the trial tenant (Q3); compute from "
                                f"`{family}_bucket` by `le` by hand, or ingest native histograms")
        ts = self.from_entry(e, [sel], family, "hist")
        ts.terms[0].agg, ts.terms[0].pct = "percentile", q.value * 100
        ts.reasons.append("percentile computed by Dynatrace from the delta histogram buckets (O14, O15)" if e.otel else
                          "Dynatrace percentile comes from its own measurements, not Prometheus buckets")
        if agg:
            grouping = P.Agg("sum", None, grouping=[l for l in agg.grouping if l != "le"], has_grouping=True)
            ts.dims = list(dict.fromkeys(self._group_dims(grouping, ts) + self._filter_dims(ts)))
            ts.terms[0].reduced = True
        return ts

    def family_average(self, n: P.Bin) -> TS | None:
        """sum(rate(F_sum)) / sum(rate(F_count))  ->  avg(<Grail metric of histogram family F>)."""
        def strip(x):
            agg = None
            if isinstance(x, P.Agg) and x.op in ("sum", "avg") and x.param is None:
                agg, x = x, x.expr
            if isinstance(x, P.Call) and x.func in ("rate", "irate", "increase") and len(x.args) == 1:
                x = x.args[0]
            return (agg, x) if isinstance(x, P.Selector) and x.name else (None, None)
        (la, ls), (ra, rs) = strip(n.lhs), strip(n.rhs)
        if not ls or not rs or not ls.name.endswith("_sum") or rs.name != ls.name[:-4] + "_count":
            return None
        if (la is None) != (ra is None) or (la and (la.grouping, la.without) != (ra.grouping, ra.without)):
            return None
        family = ls.name[:-4]
        e = self.r.lookup(self.source, MetricRef(family, ls.labels()))
        if not e or e.source_type != "histogram" or (self.otel and self.otel.mode == "otel"):
            return None
        ts = self.from_entry(e, [ls, rs], family, "hist")
        ts.reasons.append("sum/count average → Dynatrace average (window differs)")
        if la:
            ts.dims = list(dict.fromkeys(self._group_dims(la, ts) + self._filter_dims(ts)))
            ts.terms[0].reduced = True
        return ts

    def agg(self, n: P.Agg):
        if n.op not in ("sum", "avg", "max", "min", "count"):
            raise Unconvertible(f"{n.op}() aggregation has no DQL timeseries equivalent")
        if n.op == "count":
            inner = n.expr
            e = (self.r.lookup(self.source, MetricRef(inner.name, inner.labels()))
                 if isinstance(inner, P.Selector) and inner.name else None)
            if not e or e.source_type != "info":
                raise Unconvertible("count() of series (e.g. CPU or object counts) has no Grail metric")
            ts = self.from_entry(e, [inner], inner.name, "count")
            ts.reasons.append(f"count({inner.name}) → sum of the Dynatrace object count")
            return self.reduce(ts, "sum", self._group_dims(n, ts), count_metric=True)
        v = self.ev(n.expr)
        if isinstance(v, C):
            return v
        return self.reduce(v, n.op, self._group_dims(n, v))

    def _group_dims(self, n: P.Agg, ts: TS) -> list[str]:
        ctx = ts.sources[0][0] if ts.sources else ""
        mapped = []
        for label in n.grouping:
            if label.startswith("$"):
                ts.reasons.append(f"grouping label is a dashboard variable ({label}); the split is not applied")
                continue
            row = self._row(ts, label, ctx)
            if row is None:
                if n.without:
                    continue          # removing a label Dynatrace never had is a no-op
                raise Unconvertible(f"grouping label `{label}` has no Dynatrace dimension")
            if not row["dt_dimension"]:
                if row.get("on_drop") and not n.without:
                    ts.reasons.append(f"grouping by `{label}` dropped: {row['on_drop']}")
                continue
            _add(mapped, row["dt_dimension"])
        if n.without:
            if ts.otel:   # differential test: the other labels are unknown, so every series was merged into one
                ts.conf = _worst(ts.conf, "low")
                ts.reasons.append(f"`{n.op} without ({', '.join(n.grouping)})` keeps every other label; Dynatrace "
                                  "cannot split by unknown labels, so lines are merged; review")
            return [d for d in ts.dims if d not in mapped]
        return mapped if n.has_grouping else []

    @staticmethod
    def _filter_dims(ts: TS) -> list[str]:
        """Entity filters run after timeseries (entityName()), so their dimension must stay in by:."""
        return [d for d, _ in ts.filters if d.startswith("dt.entity.")]

    def reduce(self, ts: TS, op: str, new_dims: list[str], count_metric: bool = False) -> TS:
        keep = [d for d in self._filter_dims(ts) if d not in new_dims]
        target = list(dict.fromkeys(new_dims + keep))
        if set(target) == set(ts.dims):
            ts.dims = target                  # grouping by the series' own dimensions: no reduction
            return ts
        if keep:
            ts.reasons.append(f"by: keeps {', '.join(keep)} so the dashboard filter can apply")
        aff = _affine(ts.expr)
        if aff and aff[2] is not None:
            k, c, i = aff
            if op == "sum" and c != 0:
                raise Unconvertible("sum() over an offset expression")
            self._set_agg(ts, ts.terms[i], {"max": "min", "min": "max"}.get(op, op) if k < 0 else op, count_metric)
        elif op in ("sum", "avg") and _linear_terms(ts.expr):
            for t in ts.terms:
                self._set_agg(ts, t, op, count_metric)
        else:
            raise Unconvertible(f"{op}() over an arithmetic expression of several metrics")
        ts.dims = target
        return ts

    def _set_agg(self, ts: TS, term: Term, op: str, count_metric: bool) -> None:
        if term.pct is not None:
            raise Unconvertible("aggregation over a percentile")
        if term.reduced and term.agg != op:
            raise Unconvertible(f"nested aggregations ({op} over {term.agg})")
        if op == "sum" and not term.rate and not count_metric:
            ts.reasons.append("sum() of a gauge: DQL sum also adds samples within each interval bucket")
        term.agg, term.reduced = op, True

    def binary(self, n: P.Bin):
        op = n.op
        if op == "or" and _selector_sig(n.lhs) == _selector_sig(n.rhs) and _selector_sig(n.lhs):
            # `rate(x[w]) or irate(x[w])`: both sides read the same series, so `or` only chooses a fallback.
            v = self.ev(n.lhs)
            if isinstance(v, TS):
                v.reasons.append("`or` fallback between two functions of the same series: left side only")
            return v
        if op in P.SET_OPS:
            raise Unconvertible(f"set operator `{op}`")
        if n.bool_mod:
            raise Unconvertible("comparison with `bool`")
        if op == "/":
            hit = self.cpu_average(n) or self.family_average(n)
            if hit:
                return hit
        lv, rv = self.ev(n.lhs), self.ev(n.rhs)
        if op in P.COMPARISONS:
            if isinstance(lv, TS) and isinstance(rv, C):
                lv.reasons.append(f"comparison filter `{op} {_num(rv.value)}` not applied (all values shown); review")
                lv.conf = _worst(lv.conf, "low")
                return lv
            if isinstance(lv, C) and isinstance(rv, TS):
                rv.reasons.append(f"comparison filter `{_num(lv.value)} {op}` not applied (all values shown); review")
                rv.conf = _worst(rv.conf, "low")
                return rv
            raise Unconvertible("comparison between two series")
        if op not in ("+", "-", "*", "/"):
            raise Unconvertible(f"operator `{op}` has no DQL array equivalent")
        if isinstance(lv, C) and isinstance(rv, C):
            if op == "/" and rv.value == 0:
                raise Unconvertible("division by zero")
            return C({"+": lambda a, b: a + b, "-": lambda a, b: a - b, "*": lambda a, b: a * b,
                      "/": lambda a, b: a / b}[op](lv.value, rv.value))
        if isinstance(rv, C):
            if op == "/" and rv.value == 0:
                raise Unconvertible("division by zero")
            lv.expr = ("op", op, lv.expr, ("n", rv.value))
            return lv
        if isinstance(lv, C):
            rv.expr = ("op", op, ("n", lv.value), rv.expr)
            return rv
        if n.group:
            raise Unconvertible("group_left/group_right join (usually with an info metric)")
        if set(lv.dims) != set(rv.dims):
            raise Unconvertible(f"operands split by different Dynatrace dimensions ({', '.join(lv.dims) or 'none'}"
                                f" vs {', '.join(rv.dims) or 'none'})")
        if lv.shift != rv.shift:
            raise Unconvertible("operands with different offsets")
        if lv.interval != rv.interval:
            raise Unconvertible("operands with different intervals")
        for dim, val in rv.filters:
            if any(d == dim and v != val for d, v in lv.filters):
                raise Unconvertible(f"operands filter {dim} differently")
            _add(lv.filters, (dim, val))
        if n.on is not None or n.ignoring is not None:
            lv.reasons.append("on()/ignoring() vector matching assumed equal to Dynatrace dimension matching")
        lv.expr = ("op", op, lv.expr, _shift_terms(rv.expr, len(lv.terms)))
        lv.terms += rv.terms
        lv.reasons += rv.reasons
        lv.sources += rv.sources
        lv.conf, lv.exact = _worst(lv.conf, rv.conf), lv.exact and rv.exact
        lv.otel = lv.otel or rv.otel
        lv.assumptions += [a for a in rv.assumptions if a not in lv.assumptions]
        return lv

    def cpu_average(self, n: P.Bin) -> TS | None:
        """sum(rate(node_cpu_seconds_total{mode=M})) / count(count(node_cpu_seconds_total) by (cpu)) -> avg."""
        if self.otel and self.otel.mode == "otel":
            return None
        rhs = n.rhs.args[0] if isinstance(n.rhs, P.Call) and n.rhs.func == "scalar" and n.rhs.args else n.rhs
        if not (isinstance(n.lhs, P.Agg) and n.lhs.op == "sum" and _is_cpu_count(rhs)):
            return None
        sels = [x for x in P.walk(n.lhs.expr) if isinstance(x, P.Selector)]
        if not sels or any(s.name != "node_cpu_seconds_total" for s in sels):
            return None
        ts = self.agg(P.Agg("avg", n.lhs.expr, grouping=n.lhs.grouping, without=n.lhs.without,
                            has_grouping=n.lhs.has_grouping))
        if isinstance(ts, TS):
            ts.reasons.append("sum over CPUs / CPU count = per-CPU average, which Dynatrace reports per host")
        return ts

    def algebra(self, n) -> TS | None:
        if not self._patterns:
            return None
        info = _info()
        try:
            form = normalise(*canonical(n, info))
        except _NotCanonical:
            return None
        if len({s.name for s in info["selectors"]}) < 2:
            return None
        for e, pattern in self._patterns:
            k = proportional(form, pattern)
            if k is None:
                continue
            if len({(tuple(a.grouping), a.without, a.has_grouping) for a in info["aggs"]}) > 1 \
                    or len({a.op for a in info["aggs"]}) > 1:
                return None
            name = " / ".join(dict.fromkeys(s.name for s in info["selectors"]))
            ts = self.from_entry(e, info["selectors"], name, None)
            ts.expr = ("op", "*", ts.expr, ("n", k))
            ts.reasons.append(f"recognised idiom `{e.source_pattern}`")
            ts.reasons += info["dropped"]
            if info["aggs"]:
                a = info["aggs"][0]
                intensive = e.unit_source in ("ratio", "s") or e.unit_target in ("percent", "ms")
                op = "avg" if intensive and a.op == "sum" else a.op
                if op != a.op:
                    ts.reasons.append(f"{a.op}() of a ratio approximated by {op}() of the Dynatrace metric")
                return self.reduce(ts, op, self._group_dims(a, ts))
            return ts
        return None


def translate(query, rosetta, variables: dict[str, str] | None = None) -> Translation:
    return Translator(rosetta, query.source, variables).translate(query)


def _selector_sig(node) -> tuple:
    """Sorted (metric, matchers) of every selector under node; equal signatures mean the same series are read."""
    return tuple(sorted((x.name or "", tuple(sorted(x.matchers))) for x in P.walk(node) if isinstance(x, P.Selector)))


# ---------- rendering -----------------------------------------------------------------------
RAW = "\x00dql:"          # filter value that is already a DQL predicate (negative / regex matchers)
MAX_METRIC_KEYS = 10      # Grail rejects a timeseries command with more (TOO_MANY_METRIC_KEYS_IN_TIMESERIES)
_REGEX_META = set(".^$*+?()[]{}|\\")


def _dql_str(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def _unescape(s: str) -> str | None:
    """Regex fragment -> literal, or None if it still contains regex syntax."""
    out, i = [], 0
    while i < len(s):
        if s[i] == "\\" and i + 1 < len(s) and s[i + 1] in _REGEX_META:
            out.append(s[i + 1])
            i += 2
            continue
        if s[i] in _REGEX_META:
            return None
        out.append(s[i])
        i += 1
    return "".join(out)


def regex_pred(dim: str, pattern: str) -> str | None:
    """PromQL label regex (fully anchored) -> DQL predicate, for the common shapes only:
    a|b|c (literals), abc.*, .*abc, .*abc.*. Anything else returns None (kept for review)."""
    if pattern.startswith("^"):
        pattern = pattern[1:]          # PromQL label regexes are always fully anchored
    if pattern.endswith("$") and not pattern.endswith(r"\$"):
        pattern = pattern[:-1]
    if not pattern or "(" in pattern or "[" in pattern:
        return None
    parts = []
    for alt in pattern.split("|"):
        if alt == ".*":
            return None                       # matches everything: no filter needed, but be explicit
        pre, suf = alt.startswith(".*"), alt.endswith(".*") and not alt.endswith("\\.*")
        core = _unescape(alt[2 if pre else 0: len(alt) - 2 if suf else len(alt)])
        if core is None or core == "":
            return None
        v = _dql_str(core)
        parts.append(f'contains({dim}, "{v}")' if pre and suf else f'startsWith({dim}, "{v}")' if suf
                     else f'endsWith({dim}, "{v}")' if pre else f'{dim} == "{v}"')
    lits = [p for p in parts if p.startswith(f"{dim} == ")]
    if len(lits) == len(parts) and len(parts) > 1:
        return f"in({dim}, array(" + ", ".join(p.split(" == ", 1)[1] for p in parts) + "))"
    return parts[0] if len(parts) == 1 else "(" + " or ".join(parts) + ")"


def metric_keys(tss) -> set[str]:
    return {g for ts in tss if ts for _, g in ts.sources if g}


def _filter_clause(filters: list[tuple[str, str]]) -> str:
    return " and ".join(v[len(RAW):] if v.startswith(RAW) else
                        f"in({d}, array({v}))" if v.startswith("$") else f'{d} == "{_dql_str(v)}"'
                        for d, v in filters if not d.startswith("dt.entity."))


def _ident(name: str) -> str:
    """DQL field name; legend-derived aliases such as `CPU some` or `I/O full` need backticks (trial 2026-11-03)."""
    return name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) else "`" + name.replace("`", "") + "`"


def _pipeline(group: list[tuple[str, TS]], bare: bool) -> str:
    """One timeseries command for queries sharing dims/filters/shift; group = [(alias, ts)]."""
    group = [(_ident(a.strip("`")), ts) for a, ts in group]
    ts0 = group[0][1]
    aggs, post, remove = [], [], []
    for alias, ts in group:
        expr = simplify(ts.expr)
        if expr[0] == "t":
            aggs.append((alias, ts.terms[expr[1]].render()))
            continue
        names = [_ident(f"{alias.strip('`')}_{i + 1}") for i in range(len(ts.terms))]
        used = sorted(set(_term_ids(expr)))
        aggs += [(names[i], ts.terms[i].render()) for i in used]
        post.append(f"{alias} = {_render_expr(expr, names)}")
        remove += [names[i] for i in used]
    if bare and len(aggs) == 1 and not post:
        head = f"timeseries {aggs[0][1]}"
    elif len(aggs) == 1:
        head = f"timeseries {aggs[0][0]} = {aggs[0][1]}"
    else:
        head = "timeseries {" + ", ".join(f"{a} = {x}" for a, x in aggs) + "}"
    if ts0.dims:
        head += ", by:{" + ", ".join(ts0.dims) + "}"
    clause = _filter_clause(ts0.filters)
    if clause:
        head += ", filter:{" + clause + "}"
    if ts0.shift:
        head += f", shift:-{ts0.shift.lstrip('-')}"
    if ts0.interval:
        head += f", interval:{ts0.interval}"
    lines = [head]
    named = sorted({d for d, _ in ts0.filters if d.startswith("dt.entity.")} |
                   {d for d in ts0.dims if d.startswith("dt.entity.")})
    if named:
        lines.append("| fieldsAdd " + ", ".join(f"entityName({d})" for d in named))
    for dim, val in ts0.filters:
        if dim.startswith("dt.entity."):
            lines.append(f"| filter in({dim}.name, array({val}))" if val.startswith("$")
                         else f'| filter {dim}.name == "{_dql_str(val)}"')
    if post:
        lines.append("| fieldsAdd " + ", ".join(post))
        lines.append("| fieldsRemove " + ", ".join(remove))
    return "\n".join(lines)


def render_dql(items: list[tuple[str, TS]]) -> str | None:
    """DQL for one tile/detector from translated queries [(alias, ts)]. Compatible queries share one
    timeseries command; the others are added with `| append [...]`."""
    if not items:
        return None
    # One timeseries command per source query, joined with `append`. Differential test 2026-11-03: in a
    # combined `timeseries {A = ..., B = ...}` one missing metric blanked every line of the tile; Grafana
    # still shows the other lines. Terms inside one query's arithmetic stay together (they need each other).
    groups: list[list[tuple[str, TS]]] = [[(alias, ts)] for alias, ts in items]
    out = _pipeline(groups[0], len(items) == 1)
    for g in groups[1:]:
        out += "\n| append [" + _pipeline(g, False).replace("\n", "\n    ") + "]"
    return out
