"""OpenTelemetry ingest mode (`--ingest-mode otel|hybrid`, dtmigrate/otel.py).

Expected values follow docs/otel-assumptions.md. Nothing is verified against a tenant, so tests that encode an
unverified assumption also assert that the query carries the matching low-confidence flag (O-number).
"""
import json

import pytest

from conftest import ROOT
from dtmigrate import otel, promql as P
from dtmigrate.cli import main
from dtmigrate.extract import grafana
from dtmigrate.model import Query
from dtmigrate.rosetta import Rosetta
from dtmigrate.transform import Ownership, dashboards
from dtmigrate.transform.translate import render_dql, translate

REAL = ROOT / "fixtures" / "real" / "grafana"


@pytest.fixture(scope="module")
def otel_r():
    return Rosetta(ROOT / "rosetta", "otel")


@pytest.fixture(scope="module")
def hybrid_r():
    return Rosetta(ROOT / "rosetta", "hybrid")


def tr(expr, r):
    t = translate(Query("grafana", expr, ast=P.parse_ast(expr)), r)
    return t, (render_dql([("A", t.ts)]) if t.ok else None)


# ---------- naming function ------------------------------------------------------------------
@pytest.mark.parametrize("name,mtype,kwargs,expected", [
    ("node_cpu_seconds_total", "counter", {}, "node_cpu_seconds_total"),
    ("node_cpu_seconds_total", "counter", {"trim_suffixes": True}, "node_cpu"),
    ("node_memory_MemAvailable_bytes", "gauge", {}, "node_memory_MemAvailable_bytes"),
    ("node_memory_MemAvailable_bytes", "gauge", {"lowercase": True}, "node_memory_memavailable_bytes"),
    ("node_memory_MemAvailable_bytes", "gauge", {"trim_suffixes": True}, "node_memory_MemAvailable"),
    ("http_request_duration_seconds_bucket", "histogram", {}, "http_request_duration_seconds"),
    ("http_request_duration_seconds", "histogram", {"histogram_suffix": ".histogram"},
     "http_request_duration_seconds.histogram"),
    ("job:node_cpu:rate5m", "gauge", {}, "job_node_cpu_rate5m"),
    ("9lives", "gauge", {}, "m9lives"),
])
def test_prom_name_to_grail(name, mtype, kwargs, expected):
    assert otel.prom_name_to_grail(name, mtype, **kwargs) == expected


def test_summary_has_no_grail_name():
    with pytest.raises(ValueError):
        otel.prom_name_to_grail("go_gc_duration_seconds", "summary")


def test_dimension_names():
    assert otel.dimension("job") == "service.name"
    assert otel.dimension("instance") == "service.instance.id"
    assert otel.dimension("Mount-Point") == "mount-point" and otel.dimension("a b") == "a_b"


@pytest.mark.parametrize("name,fn,labels,kind", [
    ("x_total", None, {}, "counter"), ("x", "rate", {}, "counter"), ("x", None, {}, "gauge"),
    ("x_bucket", "rate", {}, "bucket"), ("x_count", "rate", {}, "histsum"), ("x_count", None, {}, "gauge"),
    ("x", None, {"quantile": ("=", "0.5")}, "summary"), ("go_gc_duration_seconds", None, {}, "summary"),
    ("x_created", None, {}, "created"), ("process_start_time_seconds", None, {}, "gauge"),
])
def test_type_detection(name, fn, labels, kind):
    assert otel.detect_type(name, fn, labels, otel.load_overrides(ROOT / "rosetta")) == kind


# ---------- translation ----------------------------------------------------------------------
def test_rate_counter(otel_r):
    t, q = tr("sum by (mode) (rate(node_cpu_seconds_total[5m]))", otel_r)
    assert q == "timeseries sum(node_cpu_seconds_total, rate:1s), by:{mode}"
    assert t.status == "approximate" and t.reasons and not t.assumptions


def test_increase_counter(otel_r):
    t, q = tr("sum(increase(http_requests_total[1h]))", otel_r)
    assert q == "timeseries sum(http_requests_total), interval:1h"
    assert t.status == "approximate"


def test_short_window_clamped(otel_r):
    t, q = tr("increase(http_requests_total[30s])", otel_r)
    assert q.endswith("interval:1m") and any("O13" in r for r in t.reasons)


def test_irate_uses_one_minute(otel_r):
    t, q = tr("irate(a_total[5m])", otel_r)
    assert "rate:1s" in q and q.endswith("interval:1m") and t.status == "approximate"


def test_gauge_can_be_exact(otel_r):
    t, q = tr("node_load1", otel_r)
    # exact translation, but with no legend labels the per-series lines merge -> low confidence (review)
    assert (t.status, t.confidence, q) == ("exact", "low", "timeseries avg(node_load1)")
    assert any(a.startswith("SPLIT") for a in t.assumptions)
    t, q = tr('node_filesystem_avail_bytes{mountpoint="/"}', otel_r)
    assert t.status == "exact" and 'mountpoint == "/"' in q


def test_gauge_over_time(otel_r):
    t, q = tr("max_over_time(node_load1[5m])", otel_r)
    assert q == "timeseries max(node_load1)" and t.status == "approximate"


def test_counter_without_rate_is_unconvertible(otel_r):
    assert not tr("node_cpu_seconds_total", otel_r)[0].ok


def test_histogram_quantile(otel_r):
    t, q = tr("histogram_quantile(0.95, sum by (le, handler) (rate(http_request_duration_seconds_bucket[5m])))",
              otel_r)
    # trial tenant 2026-11-03: percentile() over the OTel-ingested histogram returned no data -> review
    assert q is None and not t.ok and any("Q3" in r for r in t.reasons)


def test_histogram_sum_count_and_buckets_unconvertible(otel_r):
    t, _ = tr("rate(x_sum[5m]) / rate(x_count[5m])", otel_r)
    assert not t.ok and "Q4" in t.reasons[0]
    t, _ = tr("sum by (le) (rate(x_bucket[5m]))", otel_r)
    assert not t.ok and "O16" in t.reasons[0]


def test_summary_unconvertible(otel_r):
    for e in ('go_gc_duration_seconds{quantile="0.99"}', "go_gc_duration_seconds"):
        t, _ = tr(e, otel_r)
        assert not t.ok and "O17" in t.reasons[0]


def test_job_and_instance_are_resource_attributes(otel_r):
    t, q = tr('sum by (instance) (node_load1{job="node"})', otel_r)
    assert 'service.name == "node"' in q and "service.instance.id" in q
    # O19/O20 verified on the trial tenant (2026-11-03): recorded, but no longer lowers confidence
    assert t.confidence == "high" and any("O19" in a and "verified" in a for a in t.assumptions)


def test_label_keys_lowercased(otel_r):
    _, q = tr("sum by (Pod_Name) (node_load1)", otel_r)
    assert "by:{pod_name}" in q


def test_mixed_case_name_kept(otel_r):
    # O7 verified on the trial tenant (2026-11-03): mixed-case keys are kept, so no per-tile flag
    t, q = tr("node_memory_MemAvailable_bytes", otel_r)
    assert t.status == "exact" and "node_memory_MemAvailable_bytes" in q and not any("O7" in a for a in t.assumptions)
    t, _ = tr("node_memory_MemAvailable_bytes", Rosetta(ROOT / "rosetta", "otel", "lowercase"))
    assert not any("O7" in a for a in t.assumptions)


def test_naming_options_change_the_key():
    expr = "rate(node_cpu_seconds_total[5m])"
    assert "sum(node_cpu, rate:1s)" in tr(expr, Rosetta(ROOT / "rosetta", "otel", "trim-suffixes"))[1]
    assert tr("node_Load1", Rosetta(ROOT / "rosetta", "otel", "lowercase"))[1] == "timeseries avg(node_load1)"


def test_unsupported_constructs_stay_unconvertible(otel_r):
    for e in ("topk(5, node_load1)", "node_load1 * on(instance) group_left(x) node_uname_info",
              "count(node_cpu_seconds_total)", "time() - node_boot_time_seconds"):
        assert not tr(e, otel_r)[0].ok, e


# ---------- hybrid -----------------------------------------------------------------------------
def test_hybrid_prefers_oneagent_then_falls_back(hybrid_r):
    assert tr("node_load1", hybrid_r)[1] == tr("node_load1", Rosetta(ROOT / "rosetta"))[1]
    t, q = tr("rate(myapp_requests_total[5m])", hybrid_r)
    assert q == "timeseries sum(myapp_requests_total, rate:1s)"


def test_oneagent_is_unchanged_by_default():
    r = Rosetta(ROOT / "rosetta")
    assert r.otel is None and not tr("rate(myapp_requests_total[5m])", r)[0].ok


# ---------- CLI + coverage ----------------------------------------------------------------------
def test_cli_otel_run_is_valid(tmp_path):
    out = tmp_path / "o"
    assert main(["run", "--output", "monaco", "--source", str(ROOT / "fixtures"), "--out", str(out), "--sources", "grafana,appd,opsview",
                 "--ingest-mode", "otel", "--otel-naming", "lowercase"]) == 0
    assert main(["validate", str(out)]) == 0


# converted-query floors per dashboard; measured: otel 9/50/94/33/71/277, hybrid 9/45/95/21/73/285
FLOORS = {
    "otel": {"blackbox-exporter-7587.json": 8, "jvm-micrometer-4701.json": 50, "k8s-dashboard-15661.json": 94,
             "kubernetes-cluster-315.json": 33, "node-exporter-en-11074.json": 49,
             "node-exporter-full-1860.json": 277},
    "hybrid": {"blackbox-exporter-7587.json": 8, "jvm-micrometer-4701.json": 45, "k8s-dashboard-15661.json": 76,
               "kubernetes-cluster-315.json": 21, "node-exporter-en-11074.json": 51,
               "node-exporter-full-1860.json": 285},
}
CORPUS_FLOOR = {"otel": 0.83, "hybrid": 0.79}   # lowered 2026-11-03: trial-tenant fixes (histograms, 10-key limit)


@pytest.mark.parametrize("mode", sorted(FLOORS))
def test_coverage_floors_per_mode(mode):
    r = Rosetta(ROOT / "rosetta", mode)
    total = converted = 0
    for name, floor in FLOORS[mode].items():
        if not (REAL / name).exists():
            pytest.skip(f"{name} not downloaded")
        raw = json.loads((REAL / name).read_text(encoding="utf-8"))
        d = grafana.normalise_dashboard(raw.get("dashboard", raw))
        _, item = dashboards.transform(d, r, Ownership(None), ["gen3"])
        assert item["exact"] + item["approximate"] + item["unconvertible"] == item["total"]
        assert item["mapped"] >= floor, name
        for q in item["queries"]:
            if q["status"] != "exact":
                assert q["reasons"], q
        total += item["total"]
        converted += item["mapped"]
    assert converted / total >= CORPUS_FLOOR[mode]


def test_oneagent_corpus_unchanged():
    r = Rosetta(ROOT / "rosetta", "oneagent")
    total = converted = 0
    for f in sorted(REAL.glob("*.json")):
        raw = json.loads(f.read_text(encoding="utf-8"))
        _, item = dashboards.transform(grafana.normalise_dashboard(raw.get("dashboard", raw)), r,
                                       Ownership(None), ["gen3"])
        total += item["total"]
        converted += item["mapped"]
    assert (total, converted) == (613, 181)
