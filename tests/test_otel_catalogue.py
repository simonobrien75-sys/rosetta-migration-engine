"""Tests for the offline OTel catalogue generator and checker (scripts/).

The first block is independent of the dtmigrate otel mode; the last test is an
integration test that skips cleanly until `--ingest-mode` exists.
"""
import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import make_otel_catalogue as gen  # noqa: E402
import otel_catalogue_check as chk  # noqa: E402

CAT = {
    "node_cpu_seconds_total": {"cpu", "mode", "service.name", "service.instance.id"},
    "node_memory_MemAvailable_bytes": {"service.name", "service.instance.id"},
    "http_request_duration_seconds": {"handler", "service.name"},
}


# ---------- checker ----------

def test_ok_rate_query():
    q = "timeseries sum(node_cpu_seconds_total, rate:1s), by:{mode}"
    assert chk.check_query(q, CAT) == ("OK", [])


def test_missing_key_and_case_sensitivity():
    st, det = chk.check_query("timeseries avg(node_memory_memavailable_bytes)", CAT)
    assert st == "MISSING" and det == ["node_memory_memavailable_bytes"]


def test_dimension_missing_by_and_filter():
    st, det = chk.check_query(
        "timeseries sum(node_cpu_seconds_total, rate:1s), by:{instance}", CAT)
    assert st == "DIMENSION-MISSING" and "instance" in det[0]
    st, det = chk.check_query(
        'timeseries avg(node_memory_MemAvailable_bytes), filter:{job == "node"}', CAT)
    assert st == "DIMENSION-MISSING" and "job" in det[0]


def test_filter_with_functions_and_variables_ok():
    q = ('timeseries sum(node_cpu_seconds_total, rate:1s), '
         'by:{service.instance.id}, filter:{in(service.name, array($job)) and mode != "idle"}')
    assert chk.check_query(q, CAT)[0] == "OK"


def test_multiple_metrics_and_append():
    q = ("timeseries A = sum(node_cpu_seconds_total, rate:1s), by:{mode}\n"
         "| append [timeseries B = percentile(http_request_duration_seconds, 95), by:{handler}]")
    assert [r["key"] for r in chk.extract_refs(q)] == [
        "node_cpu_seconds_total", "http_request_duration_seconds"]
    assert chk.check_query(q, CAT)[0] == "OK"
    bad = q.replace("by:{handler}", "by:{le}")
    assert chk.check_query(bad, CAT)[0] == "DIMENSION-MISSING"


def test_post_pipeline_functions_are_not_metrics():
    q = ("timeseries A_1 = avg(node_memory_MemAvailable_bytes)\n"
         "| fieldsAdd A = max(A_1[])")
    assert [r["key"] for r in chk.extract_refs(q)] == ["node_memory_MemAvailable_bytes"]


def test_fetch_metric_series_and_no_metric():
    q = 'fetch metric.series | filter metric.key == "nope"'
    assert chk.check_query(q, CAT)[0] == "MISSING"
    assert chk.check_query("fetch logs | limit 5", CAT)[0] == "NO-METRIC"


def _write_out(tmp_path, queries):
    d = tmp_path / "out" / "grafana" / "documents"
    d.mkdir(parents=True)
    tiles = {str(i): {"type": "data", "title": "t%d" % i, "query": q}
             for i, q in enumerate(queries)}
    tiles["md"] = {"type": "markdown", "content": "x"}
    (d / "dash.json").write_text(json.dumps({"tiles": tiles}), encoding="utf-8")
    return str(tmp_path / "out")


def test_folder_report_summary_and_exit_codes(tmp_path, capsys):
    out = _write_out(tmp_path, ["timeseries sum(node_cpu_seconds_total, rate:1s)",
                                "timeseries avg(absent_metric)"])
    cat = tmp_path / "cat.json"
    cat.write_text(json.dumps([{"metric.key": k, "type": "gauge", "dimensions": sorted(v)}
                               for k, v in CAT.items()]))
    assert chk.main([out, str(cat), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["summary"]["OK"] == 1 and data["summary"]["MISSING"] == 1
    assert data["summary"]["resolved_pct"] == 50.0
    assert chk.main([out, str(cat), "--fail-on-missing"]) == 1


# ---------- generator ----------

def test_extract_names_labels_and_ignores_functions():
    expr = ('sum by (mode) (rate(node_cpu_seconds_total{job="$job",instance=~"$node",cpu="0"}[5m]))'
            ' / on(instance) group_left count(up)')
    names, labels, rated = gen.extract_from_expr(expr)
    assert "node_cpu_seconds_total" in names and "up" in names
    assert not {"sum", "rate", "by", "mode", "on", "count"} & set(names)
    assert {"cpu", "job", "instance"} <= labels["node_cpu_seconds_total"]
    assert "node_cpu_seconds_total" in rated


def test_histogram_merge_and_types():
    found = {
        "req_seconds_bucket": {"labels": {"le", "handler"}, "rated": True},
        "req_seconds_sum": {"labels": set(), "rated": True},
        "req_seconds_count": {"labels": set(), "rated": True},
        "foo_total": {"labels": set(), "rated": False},
        "bar": {"labels": {"job"}, "rated": False},
    }
    fam = gen.classify(found)
    assert fam["req_seconds"][0] == "histogram" and fam["req_seconds"][1] == {"handler"}
    assert fam["foo_total"][0] == "counter" and fam["bar"][0] == "gauge"
    assert "req_seconds_bucket" not in fam


FAM = {
    "node_cpu_seconds_total": ("counter", {"cpu", "job"}),
    "node_memory_MemAvailable_bytes": ("gauge", {"instance"}),
    "req_seconds": ("histogram", {"handler"}),
    "kube_pod_info": ("gauge", {"pod"}),
}


def _keys(sc):
    return {m["metric.key"]: m for m in gen.build_catalogue(FAM, sc)}


def test_scenarios():
    d = _keys("default")
    assert set(d) == {"node_cpu_seconds_total", "node_memory_MemAvailable_bytes",
                      "req_seconds", "kube_pod_info"}
    assert "job" not in d["node_cpu_seconds_total"]["dimensions"]
    assert "service.name" in d["node_cpu_seconds_total"]["dimensions"]
    assert set(_keys("trim-suffixes")) >= {"node_cpu", "node_memory_MemAvailable", "req"}
    assert "node_memory_memavailable_bytes" in _keys("lowercase")
    nd = _keys("no-delta")
    assert set(nd) == {"node_memory_MemAvailable_bytes", "kube_pod_info"}
    assert set(_keys("partial-scrape")) == {"node_cpu_seconds_total",
                                            "node_memory_MemAvailable_bytes"}
    with pytest.raises(ValueError):
        gen.build_catalogue(FAM, "bogus")


def test_committed_catalogues_exist_and_are_well_formed():
    for sc in gen.SCENARIOS:
        path = os.path.join(ROOT, "fixtures", "otel", "catalogue-%s.json" % sc)
        data = json.load(open(path, encoding="utf-8"))
        assert data and all({"metric.key", "type", "dimensions"} <= set(m) for m in data)


# ---------- integration with the colleague's otel mode ----------

def _run(*args):
    return subprocess.run([sys.executable, "-m", "dtmigrate", *args], cwd=ROOT,
                          capture_output=True, text=True)


@pytest.mark.parametrize("naming", ["default", "trim-suffixes", "lowercase"])
def test_otel_mode_against_matching_catalogue(tmp_path, naming):
    helptext = _run("run", "--help").stdout
    if "--ingest-mode" not in helptext or "--otel-naming" not in helptext:
        pytest.skip("--ingest-mode / --otel-naming not available yet")
    out = tmp_path / "out"
    r = _run("run", "--output", "monaco", "--source", os.path.join("fixtures", "real"), "--out", str(out),
             "--ingest-mode", "otel", "--otel-naming", naming)
    assert r.returncode == 0, r.stderr
    own = chk.summarise(chk.check_folder(str(out), chk.load_catalogue(
        os.path.join(ROOT, "fixtures", "otel", "catalogue-%s.json" % naming))))
    assert own["tiles_with_metrics"] > 0
    assert own["OK"] > 0
    if naming != "default":
        other = chk.summarise(chk.check_folder(str(out), chk.load_catalogue(
            os.path.join(ROOT, "fixtures", "otel", "catalogue-default.json"))))
        assert own["resolved_pct"] >= other["resolved_pct"]
