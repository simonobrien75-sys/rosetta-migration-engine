"""Differential test: does each converted Dynatrace tile give the same numbers as the original PromQL?

A real Prometheus and the OTel Collector scrape the same deterministic stand-in exporter
(scripts/fake_exporter.py: fixed gauge values, counters at fixed rates), so for every tile the
reference answer is whatever Prometheus says. No expectations are written by hand.

For each Grafana tile the tool converted (migration-report status exact/approximate):
  * PromQL targets are evaluated in Prometheus (instant query, 2 minutes ago);
  * the tile's DQL is executed in Grail; each series' last complete value is taken;
  * the multisets of values are compared (relative tolerance 2%).
Because gauges are constant and counters linear, the exact sample time does not matter.

Outcomes: MATCH, VALUE (same series count, different numbers), SHAPE (different number of series:
e.g. per-series lines collapsed into one average), DT_EMPTY, PROM_EMPTY, BOTH_EMPTY, ERROR, SKIPPED
(dashboard variables, or Grafana-only macros that Prometheus cannot evaluate).

    python scripts/differential_check.py out/stress/otel [out/otel-default ...]
Env: DT_APPS_URL, DT_QUERY_TOKEN (grail_query.py); PROM_URL (default http://127.0.0.1:9090).
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import grail_query as g  # noqa: E402
from dtmigrate.transform import slug  # noqa: E402

PROM = os.environ.get("PROM_URL", "http://127.0.0.1:9090")
TOL = 0.02


def prom(expr: str, at: float) -> list[float] | str:
    if not PROM.startswith(("http://127.0.0.1", "http://localhost", "https://")):
        return "prometheus error: PROM_URL must be local or https"   # bandit B310
    url = f"{PROM}/api/v1/query?" + urllib.parse.urlencode({"query": expr, "time": f"{at:.3f}"})
    try:
        with urllib.request.urlopen(url, timeout=30) as r:  # nosec B310 - scheme checked above
            data = json.loads(r.read())["data"]
    except Exception as e:  # noqa: BLE001
        return f"prometheus error: {e}"
    if data["resultType"] == "scalar":
        return [float(data["result"][1])]
    return [float(s["value"][1]) for s in data["result"] if s["value"][1] not in ("NaN", "+Inf", "-Inf")]


def grail(dql: str) -> list[float] | str:
    r = g.query(dql, "now()-10m")
    if "result" not in r:
        return "grail error: " + json.dumps(r)[:300]
    vals = []
    for rec in r["result"]["records"]:
        for k, v in rec.items():
            if k in ("timeframe", "interval") or not isinstance(v, list):
                continue
            nums = [x for x in v if x is not None]
            if nums:
                vals.append(float(nums[-2] if len(nums) > 1 else nums[-1]))   # last complete bucket
    return vals


def all_values(expr: str) -> str:
    """Grafana variables -> 'All': interval macros become fixed windows, label filters on a variable match anything."""
    expr = re.sub(r"\$\{?__rate_interval\}?|\$\{?__range\}?", "5m", expr)
    expr = re.sub(r"\$\{?__interval\}?|\$\{?interval\}?", "1m", expr)
    expr = re.sub(r'(\w+)\s*(=~|=|!=|!~)\s*"[^"]*\$[^"]*"', lambda m: f'{m.group(1)}=~".*"' if m.group(2) in ("=", "=~")
                  else f'{m.group(1)}!~"^$"', expr)
    return expr


TIME_DEPENDENT = re.compile(r"\boffset\b|time\(\)|predict_linear|deriv|changes\(|\[(?:\d+[hd]|[3-9]\dm|\d{3,}m)\]")


def same(a: list[float], b: list[float]) -> bool:
    a, b = sorted(a), sorted(b)
    return len(a) == len(b) and all(abs(x - y) <= TOL * max(abs(x), abs(y), 1e-9) for x, y in zip(a, b))


def tiles(folder: Path):
    """(dashboard title, tile title, DQL, [PromQL]) for every converted Grafana tile."""
    report = json.loads((folder / "migration-report.json").read_text(encoding="utf-8"))
    for item in report["items"]:
        if item["source"] != "grafana" or item["kind"] != "dashboard":
            continue
        doc_path = folder / "grafana" / "documents" / f"grafana-{slug(item['title'])}.json"
        if not doc_path.exists():
            continue
        doc = json.loads(doc_path.read_text(encoding="utf-8-sig"))
        by_panel: dict[str, list[dict]] = {}
        for q in item.get("queries", []):
            by_panel.setdefault(q.get("panel", ""), []).append(q)
        for t in doc["tiles"].values():
            if t.get("type") != "data" or not t.get("query"):
                continue
            qs = [q for q in by_panel.get(t.get("title", ""), []) if q.get("status") in ("exact", "approximate")]
            dup = sum(1 for x in doc["tiles"].values() if x.get("title") == t.get("title")) > 1
            conf = min((q.get("confidence", "high") for q in qs), key=["low", "medium", "high"].index, default="high")
            yield item["title"], t["title"], t["query"], ([] if dup else [q["expr"] for q in qs]), conf


def main(folders: list[str]) -> None:
    at = time.time() - 120
    rows = []
    for folder in folders:
        for dash, title, dql, exprs, conf in tiles(Path(folder)):
            if any(re.search(r"\[\$", e) for e in exprs):
                rows.append({"dash": dash, "tile": title, "outcome": "SKIPPED", "why": "variable window (follows chart zoom)"})
                continue
            exprs = [all_values(e) for e in exprs]
            if not exprs or "$" in dql or any("$" in e for e in exprs):
                rows.append({"dash": dash, "tile": title, "outcome": "SKIPPED", "why": "dashboard variable"})
                continue
            if any(TIME_DEPENDENT.search(e) for e in exprs):
                rows.append({"dash": dash, "tile": title, "outcome": "SKIPPED", "why": "needs more history than the run"})
                continue
            p_vals: list[float] = []
            err = None
            for e in exprs:
                v = prom(e, at)
                if isinstance(v, str):
                    err = v
                    break
                p_vals += v
            d_vals = grail(dql)
            if err or isinstance(d_vals, str):
                outcome, why = "ERROR", err or d_vals
            elif not p_vals and not d_vals:
                outcome, why = "BOTH_EMPTY", ""
            elif not d_vals:
                outcome, why = "DT_EMPTY", ""
            elif not p_vals:
                outcome, why = "PROM_EMPTY", ""
            elif same(p_vals, d_vals):
                outcome, why = "MATCH", ""
            elif len(p_vals) != len(d_vals):
                outcome, why = "SHAPE", f"prometheus {len(p_vals)} series, dynatrace {len(d_vals)}"
            else:
                outcome, why = "VALUE", ""
            rows.append({"dash": dash, "tile": title, "outcome": outcome, "why": why, "promql": exprs, "dql": dql, "conf": conf,
                         "prom": sorted(p_vals)[:8], "dt": sorted(d_vals)[:8] if isinstance(d_vals, list) else d_vals})
    for label, keep in (("CLAIMED CORRECT (high/medium confidence)", ("high", "medium")), ("FLAGGED FOR REVIEW (low)", ("low",))):
        cc = Counter(r["outcome"] for r in rows if r.get("conf") in keep)
        n = sum(cc[k] for k in ("MATCH", "VALUE", "SHAPE", "DT_EMPTY", "PROM_EMPTY"))
        print(f"{label}: {dict(cc)} | match {cc['MATCH']}/{n} = {100 * cc['MATCH'] / max(n, 1):.1f}%")
    c = Counter(r["outcome"] for r in rows)
    compared = sum(c[k] for k in ("MATCH", "VALUE", "SHAPE", "DT_EMPTY", "PROM_EMPTY"))
    print(dict(c), f"| verified correct: {c['MATCH']}/{compared} = {100 * c['MATCH'] / max(compared, 1):.1f}%")
    for r in rows:
        if r["outcome"] in ("VALUE", "SHAPE", "DT_EMPTY", "PROM_EMPTY", "ERROR") and r.get("conf") != "low":
            print(f"{r['outcome']:10} {r['dash'][:22]:22} | {r['tile'][:30]:30} | {r['why'][:60]}")
            print(f"           promql {r['promql'][0][:110] if r['promql'] else ''}")
            print(f"           prom {r['prom']}  dt {r['dt']}")
    out = Path("out/diff/differential.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rows, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main(sys.argv[1:])
