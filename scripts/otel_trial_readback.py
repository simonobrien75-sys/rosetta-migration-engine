"""Day 2 trial read-back: which metric keys and dimensions did Dynatrace store, and do counters arrive as deltas?

Compares Grail with fixtures/otel/catalogue-default.json and writes the observed catalogue to
fixtures/otel/catalogue-trial.json (same format), so scripts/otel_catalogue_check.py can score
the generated dashboards against what the tenant really holds.

Env: DT_APPS_URL, DT_QUERY_TOKEN (see grail_query.py).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import grail_query as g  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
expected = json.loads((ROOT / "fixtures/otel/catalogue-default.json").read_text(encoding="utf-8"))
exp_keys = {m["metric.key"]: m for m in expected}


def records(dql: str, tf: str = "now()-1h") -> list[dict]:
    r = g.query(dql, tf)
    if "result" not in r:
        print("QUERY FAILED:", dql, json.dumps(r)[:600])
        return []
    return r["result"]["records"]


stored = {r["metric.key"] for r in records(
    'fetch metric.series | filter not startsWith(metric.key, "dt.") | summarize n=count(), by:{metric.key}')}
print(f"stored non-dt keys: {len(stored)}; expected: {len(exp_keys)}")
missing = sorted(set(exp_keys) - stored)
extra = sorted(stored - set(exp_keys))
lower_hits = sorted(k for k in missing if k.lower() in stored)
trimmed_hits = sorted(k for k in missing if any(s for s in stored if k.startswith(s) and k != s))
print("missing:", len(missing), missing[:20])
print("extra:", len(extra), extra[:20])
print("missing but present lowercased:", lower_hits[:10])
print("missing but present with suffix trimmed:", trimmed_hits[:10])

# dimensions actually stored, for the metrics the dashboards use
dims: dict[str, set[str]] = {}
for r in records('fetch metric.series | filter not startsWith(metric.key, "dt.") | limit 5000'):
    k = r.get("metric.key")
    if k:
        dims.setdefault(k, set()).update(x for x in r if x not in ("metric.key", "timestamp", "metric.type"))
sample = "node_cpu_seconds_total"
print(f"dimensions on {sample}:", sorted(dims.get(sample, [])))

# counter behaviour (Q2): delta + rate
cpu = records('timeseries r=sum(node_cpu_seconds_total, rate:1s), by:{mode}', "now()-10m")
print("rate:1s by mode (last values):", [(x.get("mode"), [v for v in x["r"] if v is not None][-2:]) for x in cpu])
svc = records('timeseries s=sum(node_cpu_seconds_total), by:{service.name, service.instance.id}', "now()-10m")
print("job/instance as service.name/service.instance.id:", [(x.get("service.name"), x.get("service.instance.id")) for x in svc])

catalogue = [{"metric.key": k,
              "type": exp_keys.get(k, {}).get("type", "gauge"),
              "dimensions": sorted(dims.get(k, set()))} for k in sorted(stored)]
out = ROOT / "fixtures/otel/catalogue-trial.json"
out.write_text(json.dumps(catalogue, indent=1), encoding="utf-8")
print("wrote", out.relative_to(ROOT), len(catalogue), "metrics")
