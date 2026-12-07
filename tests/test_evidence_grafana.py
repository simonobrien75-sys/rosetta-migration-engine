"""Holdout evidence for Grafana: coverage floors per dashboard per ingest mode, provenance, golden translations,
and the bootstrap script. See docs/evidence-grafana.md.

The holdout dashboards were chosen before the tool was run on them. Floors sit about 5% below the measured
(after generic fixes) figures, so a regression is caught but ordinary Rosetta growth is not blocked. Never lower
a floor silently.
"""
import json
import sys

import pytest

from conftest import ROOT
from dtmigrate import promql as P
from dtmigrate.extract import grafana
from dtmigrate.model import Query
from dtmigrate.rosetta import Rosetta
from dtmigrate.transform import Ownership, dashboards
from dtmigrate.transform.translate import render_dql, translate

sys.path.insert(0, str(ROOT / "scripts"))
import evidence_grafana as EV  # noqa: E402

HOLDOUT = ROOT / "fixtures" / "real" / "grafana-holdout"
# file: (queries, converted floor oneagent, otel, hybrid)
FLOORS = {
    "argocd-14584.json": (39, 0, 27, 27),
    "cadvisor-exporter.json": (6, 0, 4, 4),
    "docker-system-893.json": (51, 3, 43, 40),
    "kube-state-metrics-v2.json": (53, 8, 45, 38),
    "kubernetes-apiserver-12006.json": (14, 0, 2, 2),        # percentiles: unconvertible since trial 2026-11-03
    "kubernetes-cluster-6417.json": (36, 0, 33, 26),
    "mysql-overview-7362.json": (86, 0, 71, 71),
    "postgresql-9628.json": (40, 0, 38, 38),
    "prometheus-2-overview-3662.json": (72, 2, 18, 18),     # percentiles + >10-key panels
    "rabbitmq-overview-10991.json": (49, 0, 0, 0),
    "redis-ha-11835.json": (17, 0, 15, 15),
    "springboot-apm-12900.json": (51, 10, 42, 41),
}

MODES = ("oneagent", "otel", "hybrid")


@pytest.fixture(scope="module")
def rosettas():
    return {m: Rosetta(ROOT / "rosetta", m) for m in MODES}


@pytest.fixture(scope="module")
def results(rosettas):
    out = {}
    for name in FLOORS:
        raw = json.loads((HOLDOUT / name).read_text(encoding="utf-8"))
        d = grafana.normalise_dashboard(raw.get("dashboard", raw))
        out[name] = {m: dashboards.transform(d, rosettas[m], Ownership(None), ["gen3"]) for m in MODES}
    return out


def test_holdout_has_at_least_twelve_dashboards():
    assert len(list(HOLDOUT.glob("*.json"))) >= 12 and set(FLOORS) == {p.name for p in HOLDOUT.glob("*.json")}


@pytest.mark.parametrize("name", sorted(FLOORS))
def test_fixture_provenance(name):
    raw = json.loads((HOLDOUT / name).read_text(encoding="utf-8"))
    src = raw["_dtmigrate_fixture_source"]
    assert {"id", "title", "url", "downloaded"} <= set(src)
    assert src["url"] == f"https://grafana.com/api/dashboards/{src['id']}/revisions/latest/download"
    assert src["downloaded"] == "2026-11-02"


@pytest.mark.parametrize("name", sorted(FLOORS))
def test_fixture_is_prometheus_only(name):
    text = (HOLDOUT / name).read_text(encoding="utf-8").lower()
    assert "prometheus" in text
    for other in ("influxdb", "elasticsearch", "cloudwatch", "graphite"):
        assert f'"type": "{other}"' not in text


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", sorted(FLOORS))
def test_coverage_floor(name, mode, results):
    total, *floors = FLOORS[name]
    _, item = results[name][mode]
    assert item["total"] == total                                       # nothing silently dropped
    assert item["exact"] + item["approximate"] + item["unconvertible"] == total
    assert item["mapped"] >= floors[MODES.index(mode)]


@pytest.mark.parametrize("name", sorted(FLOORS))
def test_honesty_invariants_otel(name, results):
    outs, item = results[name]["otel"]
    for q in item["queries"]:
        if q["status"] != "exact":
            assert q["reasons"], q
    unconv = [q for q in item["queries"] if q["status"] == "unconvertible"]
    assert sum(1 for r in item["review"] if "unconvertible" in r) == len(unconv)
    tiles = outs[0].template["tiles"].values()
    assert all(t["query"].startswith("timeseries") for t in tiles if t["type"] == "data")


def test_otel_and_hybrid_beat_oneagent_on_the_holdout_in_aggregate(results):
    conv = {m: sum(results[n][m][1]["mapped"] for n in FLOORS) for m in MODES}
    assert conv["otel"] > conv["oneagent"] and conv["hybrid"] > conv["oneagent"]


def test_docker_dashboard_has_exact_otel_queries(results):
    assert results["docker-system-893.json"]["otel"][1]["exact"] >= 12


def test_rabbitmq_remains_unconvertible_because_of_info_joins(results):
    _, item = results["rabbitmq-overview-10991.json"]["otel"]
    joins = [q for q in item["queries"] if any("group_left" in r for r in q["reasons"])]
    assert len(joins) >= 30


# ---------- golden translations (hand-checked against docs/otel-assumptions.md) ------------------------
@pytest.fixture(scope="module")
def tr(rosettas):
    def _tr(expr, mode):
        t = translate(Query("grafana", expr, ast=P.parse_ast(expr)), rosettas[mode])
        return t, (render_dql([("A", t.ts)]) if t.ok else None)
    return _tr


@pytest.mark.parametrize("expr,first_line", [
    ("sum by (code) (rate(http_requests_total[5m]))", "timeseries sum(http_requests_total, rate:1s), by:{code}"),
    ("rate(mysql_global_status_queries[5m])", "timeseries sum(mysql_global_status_queries, rate:1s)"),
    ("redis_connected_clients", "timeseries avg(redis_connected_clients)"),
    ("max_over_time(redis_memory_used_bytes[5m])", "timeseries max(redis_memory_used_bytes)"),
    ('pg_stat_database_numbackends{datname="app"}',
     'timeseries avg(pg_stat_database_numbackends), by:{datname}, filter:{datname == "app"}'),
])
def test_golden_otel(tr, expr, first_line):
    t, q = tr(expr, "otel")
    assert t.ok and q.splitlines()[0] == first_line


def test_golden_otel_increase_uses_slot_sum(tr):
    t, q = tr("increase(rabbitmq_channel_messages_published_total[1h])", "otel")
    assert t.ok and q.startswith("timeseries sum(rabbitmq_channel_messages_published_total") and "1h" in q


def test_golden_otel_literal_label_becomes_filter(tr):
    _, q = tr('up{job="argocd"}', "otel")
    assert 'service.name == "argocd"' in q


def test_golden_otel_rate_or_irate_fallback(tr):
    expr = ('rate(mysql_global_status_queries{instance="h"}[5m]) or '
            'irate(mysql_global_status_queries{instance="h"}[5m])')
    t, q = tr(expr, "otel")
    assert t.ok and q.startswith("timeseries sum(mysql_global_status_queries, rate:1s)")
    assert any("`or` fallback" in r for r in t.reasons)


def test_golden_otel_histogram_quantile(tr):
    # trial tenant 2026-11-03: percentile() over an OTel-ingested Prometheus histogram returned no data
    t, q = tr("histogram_quantile(0.95, sum by (le) (rate(apiserver_request_duration_seconds_bucket[5m])))", "otel")
    assert not t.ok and q is None and any("Q3" in r for r in t.reasons)


def test_golden_info_join_is_unconvertible(tr):
    t, _ = tr("sum(rabbitmq_queue_messages_ready * on(instance, job) group_left(rabbitmq_cluster) "
              "rabbitmq_identity_info)", "otel")
    assert not t.ok and any("group_left" in r for r in t.reasons)


def test_golden_topk_is_unconvertible(tr):
    t, _ = tr("topk(5, rate(redis_commands_total[1m]))", "otel")
    assert not t.ok and any("topk" in r for r in t.reasons)


def test_golden_time_arithmetic_is_unconvertible(tr):
    t, _ = tr("time() - process_start_time_seconds", "otel")
    assert not t.ok


def test_golden_counter_without_rate_is_unconvertible(tr):
    t, _ = tr("sum(prometheus_target_scrape_pool_sync_total)", "otel")
    assert not t.ok and any("rate()" in r for r in t.reasons)


def test_golden_oneagent_unmapped_metric_is_unconvertible(tr):
    t, q = tr("rate(rabbitmq_channel_messages_published_total[5m])", "oneagent")
    assert not t.ok and q is None and any("no Dynatrace mapping" in r for r in t.reasons)


def test_golden_oneagent_load_is_approximate_and_scoped(tr):
    t, q = tr('node_load1{instance="a"}', "oneagent")
    assert t.status == "approximate" and 'dt.entity.host.name == "a"' in q


def test_golden_oneagent_cpu_idle_inversion(tr):
    t, q = tr('100 - avg(irate(node_cpu_seconds_total{mode="idle"}[5m]))*100', "oneagent")
    assert t.ok and "dt.host.cpu.idle" in q and "100 -" in q


# ---------- bootstrap script ------------------------------------------------------------------------------
ROWS = [{"total": 10, "exact": 0, "approximate": 5, "unconvertible": 5, "low": 0},
        {"total": 20, "exact": 2, "approximate": 14, "unconvertible": 4, "low": 1},
        {"total": 5, "exact": 0, "approximate": 0, "unconvertible": 5, "low": 0},
        {"total": 40, "exact": 0, "approximate": 36, "unconvertible": 4, "low": 3}]


def test_pooled_percentage():
    assert EV.pooled(ROWS) == pytest.approx(100 * 57 / 75)
    assert EV.pooled([]) == 0.0


def test_bootstrap_is_seeded_and_reproducible():
    assert EV.bootstrap(ROWS, 500, 1) == EV.bootstrap(ROWS, 500, 1)
    many = [{"total": 7 + i, "exact": 0, "approximate": (i * 5) % (8 + i), "unconvertible": 0, "low": 0} for i in range(12)]
    assert EV.bootstrap(many, 300, 1) != EV.bootstrap(many, 300, 2)


def test_bootstrap_interval_is_ordered_and_bounded():
    lo, hi = EV.bootstrap(ROWS, 2000, 5)
    assert 0 <= lo <= hi <= 100


def test_bootstrap_of_identical_dashboards_is_degenerate():
    lo, hi = EV.bootstrap([ROWS[0]] * 6, 500, 3)
    assert lo == hi == 50.0


def test_bootstrap_resamples_dashboards_not_queries():
    rows = [{"total": 10, "exact": 0, "approximate": 10, "unconvertible": 0, "low": 0},
            {"total": 10, "exact": 0, "approximate": 0, "unconvertible": 10, "low": 0}]
    assert EV.bootstrap(rows, 2000, 9) == (0.0, 100.0)


def test_summary_structure_and_split():
    s = EV.summarise(EV.measure_all(), 300, 4)
    assert set(s) == {"original", "holdout", "all"}
    assert s["original"]["dashboards"] == 6 and s["holdout"]["dashboards"] >= 12
    assert s["all"]["oneagent"]["queries"] == s["original"]["oneagent"]["queries"] + s["holdout"]["oneagent"]["queries"]
    for g in s.values():
        for m in MODES:
            lo, hi = g[m]["ci95"]
            assert 0 <= lo <= hi <= 100


def test_original_corpus_headline_figures_unchanged():
    s = EV.summarise(EV.measure_all(), 100, 1)["original"]
    assert (s["oneagent"]["converted_pct"], s["otel"]["converted_pct"], s["hybrid"]["converted_pct"]) == (29.5, 83.5, 79.4)


def test_cli_json_output(capsys):
    assert EV.main(["--json", "--draws", "50"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert {"per_dashboard", "summary", "draws", "seed"} <= set(out) and out["draws"] == 50


def test_cli_table_output(capsys):
    assert EV.main(["--draws", "50"]) == 0
    assert "95% bootstrap CI" in capsys.readouterr().out
