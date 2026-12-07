"""PromQL reader: a real tokenizer + Pratt parser producing a small AST.

The AST covers what dashboards actually use: vector selectors (with label matchers,
range, offset, @), function calls, aggregations with by/without (prefix or suffix form,
with a parameter for topk/quantile/...), binary operators with PromQL precedence,
`bool`, on()/ignoring() and group_left/right, unary minus, parentheses, subqueries,
and Grafana template variables ($var, ${var}, [[var]], $__rate_interval).

`parse()` still fills the flat legacy fields on Query (metrics, functions, aggregation,
group_by, has_arithmetic) so existing callers keep working, and attaches the AST as
`query.ast` for the translator in transform/queries.py. If an expression cannot be parsed
the old regex reader is used and `query.parse_error` says why; the translator then treats
the query as unconvertible rather than guessing.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .model import MetricRef, Query

AGGREGATIONS = {"sum", "avg", "max", "min", "count", "topk", "bottomk",
                "quantile", "stddev", "stdvar", "count_values", "group", "limitk", "limit_ratio"}
PARAM_AGGREGATIONS = {"topk", "bottomk", "quantile", "count_values", "limitk", "limit_ratio"}
KEYWORDS = {"by", "without", "on", "ignoring", "group_left", "group_right",
            "bool", "offset", "and", "or", "unless", "inf", "nan", "atan2"}

# binary operator -> (precedence, right associative)
BINARY = {"or": (1, False), "and": (2, False), "unless": (2, False),
          "==": (3, False), "!=": (3, False), "<=": (3, False), "<": (3, False), ">=": (3, False), ">": (3, False),
          "+": (4, False), "-": (4, False),
          "*": (5, False), "/": (5, False), "%": (5, False), "atan2": (5, False),
          "^": (7, True)}
UNARY_PREC = 6          # binds tighter than * but looser than ^ (-2^2 == -4)
COMPARISONS = {"==", "!=", "<=", "<", ">=", ">"}
SET_OPS = {"and", "or", "unless"}


# ---------- AST ---------------------------------------------------------------
@dataclass
class Num:
    value: float


@dataclass
class Str:
    value: str


@dataclass
class Var:
    """A Grafana template variable used as a scalar, e.g. `> $threshold`."""
    name: str


@dataclass
class Selector:
    name: str | None
    matchers: list[tuple[str, str, str]] = field(default_factory=list)   # (label, op, value)
    range: str | None = None
    offset: str | None = None
    at: str | None = None

    def labels(self) -> dict[str, tuple[str, str]]:
        return {l: (op, v) for l, op, v in self.matchers if l != "__name__"}


@dataclass
class Call:
    func: str
    args: list


@dataclass
class Agg:
    op: str
    expr: object
    param: object = None
    grouping: list[str] = field(default_factory=list)
    without: bool = False
    has_grouping: bool = False


@dataclass
class Bin:
    op: str
    lhs: object
    rhs: object
    bool_mod: bool = False
    on: list[str] | None = None
    ignoring: list[str] | None = None
    group: str | None = None            # left | right
    group_labels: list[str] = field(default_factory=list)


@dataclass
class Neg:
    expr: object


@dataclass
class Subquery:
    expr: object
    range: str
    offset: str | None = None


class ParseError(ValueError):
    pass


# ---------- tokenizer ---------------------------------------------------------
_TOKEN = re.compile(r"""
    (?P<ws>\s+|\#[^\n]*)
  | (?P<str>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|`[^`]*`)
  | (?P<var>\$\{[^}]*\}|\$[A-Za-z_][A-Za-z0-9_]*|\[\[[A-Za-z0-9_:]+\]\])
  | (?P<dur>\d+(?:ms|[smhdwy])(?:\d+(?:ms|[smhdwy]))*(?![A-Za-z0-9_]))
  | (?P<num>0[xX][0-9a-fA-F]+|(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?(?![A-Za-z_]))
  | (?P<ident>[A-Za-z_:][A-Za-z0-9_:.]*)
  | (?P<op>==|!=|<=|>=|=~|!~|[-+*/%^<>=(){}\[\],@:])
""", re.VERBOSE)


@dataclass
class Tok:
    kind: str      # str | var | dur | num | ident | op | range | eof
    text: str
    pos: int


def tokenize(text: str) -> list[Tok]:
    toks, i = [], 0
    while i < len(text):
        if text[i] == "[" and not text.startswith("[[", i):
            # range / subquery body: read verbatim to the matching ']' (may hold $__rate_interval)
            j = text.find("]", i)
            if j < 0:
                raise ParseError(f"unclosed '[' at {i}")
            toks.append(Tok("range", text[i + 1:j].strip(), i))
            i = j + 1
            continue
        m = _TOKEN.match(text, i)
        if not m:
            raise ParseError(f"unexpected character {text[i]!r} at {i}")
        kind = m.lastgroup
        if kind != "ws":
            toks.append(Tok(kind, m.group(), i))
        i = m.end()
    toks.append(Tok("eof", "", len(text)))
    return toks


def _unquote(s: str) -> str:
    if s[0] == "`":
        return s[1:-1]
    body = s[1:-1]
    return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m.group(1), m.group(1)), body)


# ---------- parser ------------------------------------------------------------
class _Parser:
    def __init__(self, text: str):
        self.toks = tokenize(text)
        self.i = 0

    @property
    def tok(self) -> Tok:
        return self.toks[min(self.i, len(self.toks) - 1)]      # past the end stays on the eof token

    def peek(self, n: int = 1) -> Tok:
        return self.toks[min(self.i + n, len(self.toks) - 1)]

    def next(self) -> Tok:
        t = self.tok
        self.i += 1
        return t

    def expect(self, text: str) -> Tok:
        if self.tok.text != text:
            raise ParseError(f"expected {text!r} at {self.tok.pos}, got {self.tok.text!r}")
        return self.next()

    def is_op(self, text: str) -> bool:
        return self.tok.kind in ("op", "ident") and self.tok.text == text

    # expression := unary (binop unary)*  with precedence climbing
    def expr(self, min_prec: int = 0):
        lhs = self.unary()
        while True:
            t = self.tok
            op = t.text.lower() if t.kind == "ident" else t.text
            if t.kind not in ("op", "ident") or op not in BINARY:
                return lhs
            prec, right = BINARY[op]
            if prec < min_prec:
                return lhs
            self.next()
            node = Bin(op, lhs, None)
            if self.tok.kind == "ident" and self.tok.text == "bool":
                self.next()
                node.bool_mod = True
            if self.tok.kind == "ident" and self.tok.text in ("on", "ignoring"):
                kind = self.next().text
                labels = self.label_list()
                if kind == "on":
                    node.on = labels
                else:
                    node.ignoring = labels
                if self.tok.kind == "ident" and self.tok.text in ("group_left", "group_right"):
                    node.group = self.next().text.split("_")[1]
                    if self.is_op("("):
                        node.group_labels = self.label_list()
            node.rhs = self.expr(prec if right else prec + 1)
            lhs = node

    def unary(self):
        if self.tok.kind == "op" and self.tok.text in "+-" and self.tok.text:
            sign = self.next().text
            operand = self.expr(UNARY_PREC)
            if sign == "+":
                return operand
            return Num(-operand.value) if isinstance(operand, Num) else Neg(operand)
        return self.postfix(self.primary())

    def postfix(self, node):
        while True:
            if self.tok.kind == "range":
                body = self.next().text
                if ":" in body and not body.startswith("$"):
                    node = Subquery(node, body)
                elif isinstance(node, Selector) and node.range is None:
                    node.range = body
                else:
                    node = Subquery(node, body)
            elif self.tok.kind == "ident" and self.tok.text == "offset":
                self.next()
                neg = self.tok.text == "-" and bool(self.next())
                dur = self.next().text
                dur = ("-" if neg else "") + dur
                if isinstance(node, (Selector, Subquery)):
                    node.offset = dur
                else:
                    raise ParseError("offset must follow a selector or subquery")
            elif self.is_op("@"):
                self.next()
                at = self.next().text
                if self.is_op("("):          # start() / end()
                    self.expect("(")
                    self.expect(")")
                    at += "()"
                if isinstance(node, Selector):
                    node.at = at
            else:
                return node

    def label_list(self) -> list[str]:
        self.expect("(")
        labels = []
        while not self.is_op(")"):
            t = self.next()
            if t.kind not in ("ident", "str", "var"):          # `by ($grouping)`: Grafana interpolates the label list
                raise ParseError(f"bad label name {t.text!r} at {t.pos}")
            labels.append(_unquote(t.text) if t.kind == "str" else t.text)
            if self.is_op(","):
                self.next()
        self.expect(")")
        return labels

    def matchers(self) -> list[tuple[str, str, str]]:
        self.expect("{")
        out = []
        while not self.is_op("}"):
            name = self.next()
            if name.kind == "str":             # {"metric_name"} (Prometheus 3 quoted names)
                out.append(("__name__", "=", _unquote(name.text)))
            else:
                if name.kind != "ident":
                    raise ParseError(f"bad label name {name.text!r} at {name.pos}")
                op = self.next()
                if op.text not in ("=", "!=", "=~", "!~"):
                    raise ParseError(f"bad matcher operator {op.text!r} at {op.pos}")
                val = self.next()
                if val.kind == "var":          # unquoted variable: {instance=$node}
                    value = val.text
                elif val.kind == "str":
                    value = _unquote(val.text)
                else:
                    raise ParseError(f"label value must be a string at {val.pos}")
                out.append((name.text, op.text, value))
            if self.is_op(","):
                self.next()
        self.expect("}")
        return out

    def primary(self):
        t = self.tok
        if t.kind == "num":
            self.next()
            return Num(float(int(t.text, 16)) if t.text.lower().startswith("0x") else float(t.text))
        if t.kind == "str":
            self.next()
            return Str(_unquote(t.text))
        if t.kind == "var":
            self.next()
            return Var(re.sub(r"[${}\[\]]", "", t.text).split(":")[0])
        if t.kind == "op" and t.text == "(":
            self.next()
            inner = self.expr()
            self.expect(")")
            return inner
        if t.kind == "op" and t.text == "{":
            m = self.matchers()
            names = [v for l, op, v in m if l == "__name__" and op == "="]
            return Selector(names[0] if names else None, m)
        if t.kind == "ident":
            name = t.text
            low = name.lower()
            if low in ("inf", "nan") and self.peek().text != "(":
                self.next()
                return Num(float(low))
            if low in AGGREGATIONS and (self.peek().text == "(" or self.peek().text in ("by", "without")):
                return self.aggregation()
            if self.peek().text == "(":
                self.next()
                self.expect("(")
                args = []
                while not self.is_op(")"):
                    args.append(self.expr())
                    if self.is_op(","):
                        self.next()
                self.expect(")")
                return Call(name, args)
            self.next()
            m = self.matchers() if self.is_op("{") else []
            return Selector(name, m)
        raise ParseError(f"unexpected token {t.text!r} at {t.pos}")

    def aggregation(self) -> Agg:
        node = Agg(self.next().text.lower(), None)
        if self.tok.text in ("by", "without"):
            node.without = self.next().text == "without"
            node.grouping, node.has_grouping = self.label_list(), True
        self.expect("(")
        first = self.expr()
        if self.is_op(","):
            self.next()
            node.param, node.expr = first, self.expr()
        else:
            node.expr = first
        self.expect(")")
        if self.tok.text in ("by", "without") and not node.has_grouping:
            node.without = self.next().text == "without"
            node.grouping, node.has_grouping = self.label_list(), True
        return node


MAX_EXPR_CHARS = 100_000     # security assessment 2026-11-03: hostile or generated input must not crash a run
MAX_NESTING = 200


def parse_ast(text: str):
    if len(text) > MAX_EXPR_CHARS:
        raise ParseError(f"expression longer than {MAX_EXPR_CHARS} characters")
    depth = peak = 0
    for ch in text:                 # cheap pre-check; the recursive parser would hit Python's recursion limit
        depth += ch in "([{"
        depth -= ch in ")]}"
        peak = max(peak, depth)
    if peak > MAX_NESTING:
        raise ParseError(f"nesting deeper than {MAX_NESTING} levels")
    try:
        return _parse_ast(text)
    except RecursionError:
        raise ParseError("expression too deeply nested or too long to parse") from None


def _parse_ast(text: str):
    p = _Parser(text)
    if p.tok.kind == "eof":
        raise ParseError("empty expression")
    node = p.expr()
    if p.tok.kind != "eof":
        raise ParseError(f"unexpected trailing {p.tok.text!r} at {p.tok.pos}")
    return node


def walk(node):
    """Pre-order traversal of the AST."""
    yield node
    for child in children(node):
        yield from walk(child)


def children(node) -> list:
    if isinstance(node, Call):
        return list(node.args)
    if isinstance(node, Agg):
        return ([node.param] if node.param is not None else []) + [node.expr]
    if isinstance(node, Bin):
        return [node.lhs, node.rhs]
    if isinstance(node, (Neg, Subquery)):
        return [node.expr]
    return []


# ---------- public entry point --------------------------------------------------
_MATCHER = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)\s*(=~|!~|!=|=)\s*"((?:[^"\\]|\\.)*)"')


def parse_matchers(text: str) -> dict[str, tuple[str, str]]:
    return {m.group(1): (m.group(2), m.group(3)) for m in _MATCHER.finditer(text or "")}


def parse(expr: str, ref_id: str = "A", legend: str = "") -> Query:
    q = Query(source="grafana", expr=expr, ref_id=ref_id, legend=legend)
    try:
        q.ast = parse_ast(expr.strip())
    except ParseError as e:
        q.parse_error = str(e)
        _legacy_fill(q)
        return q
    for node in walk(q.ast):
        if isinstance(node, Selector) and node.name:
            q.metrics.append(MetricRef(node.name, node.labels()))
        elif isinstance(node, Agg):
            q.functions.append(node.op)
            q.aggregation = q.aggregation or (node.op if node.op in AGGREGATIONS else None)
            if node.has_grouping and not node.without:
                q.group_by += [l for l in node.grouping if l not in q.group_by]
        elif isinstance(node, Call):
            q.functions.append(node.func)
        elif isinstance(node, (Bin, Neg, Num)):
            q.has_arithmetic = True
    return q


# ---------- legacy regex reader (fallback for unparsable expressions) ------------
_GROUPING = re.compile(r"\b(by|without)\s*\(([^)]*)\)")
_MATCHING = re.compile(r"\b(on|ignoring|group_left|group_right)\s*\([^)]*\)")
_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
_LEGACY_TOKEN = re.compile(
    r"(?P<ident>[a-zA-Z_:][a-zA-Z0-9_:]*)\s*(?P<labels>\{[^}]*\})?\s*(?P<range>\[[^\]]*\])?"
    r"|(?P<bare>\{[^}]*\})"
)


def _legacy_fill(q: Query) -> None:
    text = q.expr.strip()
    for kind, labels in _GROUPING.findall(text):
        if kind == "by":
            q.group_by += [l.strip() for l in labels.split(",") if l.strip()]
    text = _MATCHING.sub(" ", _GROUPING.sub(" ", text))
    for m in _LEGACY_TOKEN.finditer(text):
        if m.group("bare"):
            matchers = parse_matchers(m.group("bare"))
            name = matchers.pop("__name__", (None, None))[1]
            if name:
                q.metrics.append(MetricRef(name, matchers))
            continue
        ident = m.group("ident")
        rest = text[m.end():]
        if ident.lower() in KEYWORDS:
            continue
        if not m.group("labels") and not m.group("range") and rest.startswith("("):
            q.functions.append(ident)
            if ident in AGGREGATIONS and q.aggregation is None:
                q.aggregation = ident
            continue
        if re.fullmatch(r"\d+", ident):
            continue
        q.metrics.append(MetricRef(ident, parse_matchers(m.group("labels") or "")))
    skeleton = re.sub(r"\{[^}]*\}|\[[^\]]*\]", "", _STRING.sub('""', text))
    q.has_arithmetic = bool(re.search(r"[-+*/%^]|\b\d+(\.\d+)?\b", skeleton))
