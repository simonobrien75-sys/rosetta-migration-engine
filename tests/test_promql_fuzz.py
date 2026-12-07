"""Seeded property/fuzz tests for the PromQL front end and translator (stdlib `random`, fixed seeds).

The generator covers the supported grammar: selectors with matchers, range/offset, rate-family and *_over_time
functions, aggregations with by/without, binary arithmetic and comparisons, scalar arithmetic and parentheses.
Invariants: the tokenizer/parser never raise anything but ParseError; translation always returns a classified result
(exact/approximate/unconvertible) with reasons unless exact; no ok otel translation drops a literal selector matcher
silently; oneagent translation is deterministic.
"""
import random

import pytest

from conftest import ROOT
from dtmigrate import promql as P
from dtmigrate.model import Query
from dtmigrate.rosetta import Rosetta
from dtmigrate.transform.translate import APPROX, EXACT, UNCONV, render_dql, translate

METRICS = ["node_load1", "node_cpu_seconds_total", "node_memory_MemTotal_bytes", "http_requests_total",
           "container_cpu_usage_seconds_total", "jvm_memory_used_bytes", "node_network_receive_bytes_total",
           "up", "foo_bar_total", "queue_depth", "x:recorded:rate5m", "mysql_global_status_threads_connected"]
LABELS = ["mode", "device", "handler", "code", "pod", "area", "env", "instance", "job"]
VALUES = ["a", "idle", "/api", "eth0", "heap", "prod", "200", "x y"]
RANGE_FUNCS = ["rate", "irate", "increase", "delta", "avg_over_time", "max_over_time", "min_over_time", "sum_over_time"]
AGGS = ["sum", "avg", "max", "min", "count", "topk", "stddev", "quantile"]
ARITH = ["+", "-", "*", "/", "%", "^"]
CMP = ["==", "!=", ">", "<", ">=", "<="]


def _matcher(rng):
    lab, op = rng.choice(LABELS), rng.choice(["=", "!=", "=~", "!~"])
    val = rng.choice(VALUES + ["$node", "$__all", "${var:regex}", "5..", ".*"])
    return f'{lab}{op}"{val}"'


def gen_selector(rng, with_range=False):
    s = rng.choice(METRICS)
    if rng.random() < 0.6:
        s += "{" + ",".join(_matcher(rng) for _ in range(rng.randint(1, 3))) + "}"
    if with_range:
        s += f"[{rng.choice(['1m', '5m', '1h', '$__interval', '$interval', '30s'])}]"
    if rng.random() < 0.1:
        s += f" offset {rng.choice(['5m', '1h', '1d'])}"
    return s


def gen_expr(rng, depth=0):
    r = rng.random()
    if depth >= 3 or r < 0.25:
        return gen_selector(rng) if rng.random() < 0.8 else str(rng.choice([1, 2.5, 100, 1024, 0]))
    if r < 0.5:
        return f"{rng.choice(RANGE_FUNCS)}({gen_selector(rng, True)})"
    if r < 0.75:
        op = rng.choice(AGGS)
        inner = gen_expr(rng, depth + 1)
        pre = {"topk": "5, ", "quantile": "0.9, "}.get(op, "")
        grp = ""
        if rng.random() < 0.6:
            grp = f" {rng.choice(['by', 'without'])} ({', '.join(rng.sample(LABELS, rng.randint(0, 3)))})"
        return f"{op}{grp}({pre}{inner})"
    if r < 0.93:
        op = rng.choice(ARITH + CMP)
        return f"({gen_expr(rng, depth + 1)}) {op} ({gen_expr(rng, depth + 1)})"
    return f"-{gen_selector(rng)}"


def corpus(seed, n):
    rng = random.Random(seed)
    return [gen_expr(rng) for _ in range(n)]


def _parses(e):
    try:
        P.parse_ast(e)
        return True
    except P.ParseError:
        return False


def tr(expr, rosetta):
    return translate(Query("grafana", expr, ast=P.parse_ast(expr)), rosetta)


@pytest.fixture(scope="module")
def rosettas():
    return {m: Rosetta(ROOT / "rosetta", m) for m in ("oneagent", "otel", "hybrid")}


SEEDS = [1, 7, 42, 2026, 31337]


@pytest.mark.parametrize("seed", SEEDS)
def test_parser_only_raises_parse_error(seed):
    for e in corpus(seed, 150):
        try:
            P.tokenize(e)
            P.parse_ast(e)
        except P.ParseError:
            pass


@pytest.mark.parametrize("seed", SEEDS)
def test_generated_expressions_mostly_parse(seed):
    """The generator stays inside the grammar: a high share must parse, or the other tests prove nothing."""
    assert sum(1 for e in corpus(seed, 150) if _parses(e)) >= 110


@pytest.mark.parametrize("mode", ["oneagent", "otel", "hybrid"])
@pytest.mark.parametrize("seed", SEEDS)
def test_translation_always_classified(seed, mode, rosettas):
    n_ok = 0
    for e in corpus(seed, 120):
        if not _parses(e):
            continue
        t = tr(e, rosettas[mode])
        assert t.status in (EXACT, APPROX, UNCONV), (e, t.status)
        assert t.ok == (t.status != UNCONV), e
        if t.status != EXACT:
            assert t.reasons, e                                     # honesty: every non-exact has a reason
        if t.ok:
            n_ok += 1
            assert render_dql([("A", t.ts)]).startswith("timeseries"), e
    assert n_ok > 0 or mode == "oneagent"


@pytest.mark.parametrize("seed", SEEDS)
def test_oneagent_is_deterministic(seed, rosettas):
    fresh = Rosetta(ROOT / "rosetta", "oneagent")
    for e in corpus(seed, 100):
        if not _parses(e):
            continue
        a, b = tr(e, rosettas["oneagent"]), tr(e, fresh)
        assert (a.status, a.reasons, a.confidence) == (b.status, b.reasons, b.confidence), e
        if a.ok:
            assert render_dql([("A", a.ts)]) == render_dql([("A", b.ts)]), e


@pytest.mark.parametrize("seed", SEEDS)
def test_otel_never_drops_literal_matcher_silently(seed, rosettas):
    """An ok otel translation of `m{l="v"}` either filters on v or states why it did not."""
    checked = 0
    for e in corpus(seed, 200):
        if not _parses(e):
            continue
        t = tr(e, rosettas["otel"])
        if not t.ok:
            continue
        dql = render_dql([("A", t.ts)])
        for node in P.walk(P.parse_ast(e)):
            if isinstance(node, P.Selector) and node.name:
                for lab, op, val in node.matchers:
                    if lab == "__name__" or op != "=" or val.startswith("$"):
                        continue
                    checked += 1
                    assert val in dql or any(lab in r or val in r for r in t.reasons), (e, lab, val, dql, t.reasons)
    assert checked > 5


@pytest.mark.parametrize("text", ["rate(x", "sum by (", "{", "a{b=}", "((", "a +", "[5m]",
                                  "1 +* 2", ""])
def test_malformed_input_is_a_parse_error(text):
    with pytest.raises(P.ParseError):
        P.parse_ast(text)


@pytest.mark.parametrize("seed", [3, 4])
def test_random_garbage_never_crashes_parser(seed):
    rng = random.Random(seed)
    alphabet = list('abc_:{}()[]",=~!<>+-*/%^$ \t\n.0123456789\\') + ["rate", "by", "offset", "bool", "on"]
    for _ in range(300):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40)))
        try:
            P.parse_ast(text)
        except P.ParseError:
            pass


def test_variable_grouping_label_parses_and_translates(rosettas):
    t = tr('sum(rate(http_requests_total{job="a"}[5m])) by ($grouping)', rosettas["otel"])
    assert t.ok and any("$grouping" in r for r in t.reasons)


def test_or_fallback_same_series_is_left_only(rosettas):
    t = tr("rate(a_total[5m]) or irate(a_total[5m])", rosettas["otel"])
    assert t.ok and any("`or` fallback" in r for r in t.reasons)


def test_or_between_different_series_stays_unconvertible(rosettas):
    t = tr("rate(a_total[5m]) or rate(b_total[5m])", rosettas["otel"])
    assert not t.ok and any("set operator" in r for r in t.reasons)


def test_or_with_different_matchers_stays_unconvertible(rosettas):
    assert not tr('up{job="a"} or up{job="b"}', rosettas["otel"]).ok


@pytest.mark.parametrize("text", ["a offset", "a[5m] offset", "sum by", "x{", "x{a", "x{a=", "x{a=\"b\"", "f(", "f(a,"])
def test_truncated_input_never_raises_index_error(text):
    try:
        P.parse_ast(text)
    except P.ParseError:
        pass
