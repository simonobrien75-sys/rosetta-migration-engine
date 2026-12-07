#!/usr/bin/env python
"""AppDynamics evidence: outcomes, pre-registered agreement, confidence intervals and entity-map sensitivity.

Stdlib only. Runs the AppD transform in-process (no Monaco output) over the two synthetic rule sets:

  extended  fixtures/appd-extended  (15 rules, calibrated against; in-sample)
  holdout   fixtures/appd-holdout   (52 rules, expectations written before the first run; see
                                     docs/evidence-appd.md and fixtures/appd-holdout/PREREGISTRATION.sha256)

Definitions (same as docs/appd-results.md):
  automatic outcome  bucket is fully_handled, needs_edit or do_not_migrate (anything but manual)
  no human work      bucket is fully_handled or do_not_migrate

Usage:  python scripts/evidence_appd.py [--json] [--draws 10000] [--seed 20261102]
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dtmigrate.appd.entities import EntityMap  # noqa: E402
from dtmigrate.appd.paths import MetricMap  # noqa: E402
from dtmigrate.appd.scope import Resolver  # noqa: E402
from dtmigrate.extract import appd  # noqa: E402
from dtmigrate.rosetta import Rosetta  # noqa: E402
from dtmigrate.transform import Ownership, appd_dash, appd_routing, appd_rules as R, dashboards  # noqa: E402

EXT = ROOT / "fixtures" / "appd-extended"
HOLD = ROOT / "fixtures" / "appd-holdout"
BUCKETS = R.BUCKETS
SEED, DRAWS = 20261102, 10000
ANALYZER = {"StaticThreshold": "static", "AutoAdaptive": "adaptive", "SeasonalBaseline": "seasonal", None: None}
CASES = ("headline", "complete", "suggested_only", "empty")


# ---------- entity-map variants ------------------------------------------------------------
def variant(emap: EntityMap, case: str, complete: EntityMap | None = None) -> EntityMap:
    """headline = as given; complete = every usable row approved (or the supplied complete map);
    suggested_only = every usable row downgraded to `suggested`; empty = no rows."""
    rows = [dict(r) for r in (complete or emap).rows] if case == "complete" else [dict(r) for r in emap.rows]
    if case == "empty":
        return EntityMap([], "empty")
    for r in rows:
        if case in ("complete",) and r["status"] == "suggested":
            r["status"] = "approved"
        if case == "suggested_only" and r["status"] == "approved":
            r["status"] = "suggested"
    return EntityMap(rows, case)


def dataset(name: str) -> dict:
    src = {"extended": EXT, "holdout": HOLD}[name]
    emap = EntityMap.load(src / "appd_entity_map.example.csv")
    complete = EntityMap.load(HOLD / "appd_entity_map.complete.csv") if name == "holdout" else None
    rules = json.loads((src / "health-rules.json").read_text(encoding="utf-8"))["healthRules"]
    return {"name": name, "source": src, "emap": emap, "complete": complete, "rules": rules}


# ---------- evaluation -----------------------------------------------------------------------
def evaluate(source: Path, emap: EntityMap) -> dict:
    """{rules: {id: {...}}, dashboards: {mapped, total, items}} for one source folder and entity map."""
    dash, alert_list, extras = appd.extract_bundle(source)
    cfg = R.load_config()
    mm = MetricMap(ROOT / "rosetta" / "appd_metric_map.csv")
    resolver = Resolver(emap, extras.inventory, cfg.get("app_tag", "appd.application"))
    names: dict[str, list[str]] = {}
    for a in alert_list:
        if a.name not in names.setdefault(a.folder, []):
            names[a.folder].append(a.name)
    ctx = R.Context(mm, resolver, cfg, appd_routing.rule_policies(extras, names), appd_routing.schedules(extras))
    decisions: dict[str, list] = {}
    for a in alert_list:
        decisions.setdefault(a.rule_id, []).append(R.decide(a, mm, cfg))
    outs, items = R.transform_rules(alert_list, ctx, Ownership(None))
    rules = {}
    for it in items:
        rid = str(it["id"])
        ds = decisions[rid]
        rules[rid] = {"name": it["title"], "bucket": it["appd"]["bucket"],
                      "decision": sorted({d.decision for d in ds}), "disposition": sorted({d.disposition for d in ds}),
                      "analyzer": sorted({str(d.analyzer) for d in ds}),
                      "detectors": [d for s in it["appd"]["severities"] for d in s["detectors"]],
                      "queries": it["total"], "mapped": it["mapped"]}
    ros = Rosetta(ROOT / "rosetta")
    d_items = []
    for d in dash:
        appd_dash.resolve_dashboard(d, mm, resolver)
        _, item = dashboards.transform(d, ros, Ownership(None), ["gen3"])
        d_items.append({"name": item["title"], "mapped": item["mapped"], "total": item["total"]})
    return {"rules": rules, "outputs": outs, "dashboards": {"items": d_items, "mapped": sum(i["mapped"] for i in d_items),
                                                             "total": sum(i["total"] for i in d_items)}}


def counts(rules: dict) -> dict:
    c = {b: 0 for b in BUCKETS}
    for r in rules.values():
        c[r["bucket"]] += 1
    n = sum(c.values())
    auto = n - c["manual"]
    nohuman = c["fully_handled"] + c["do_not_migrate"]
    return {**c, "n": n, "automatic": auto, "no_human_work": nohuman,
            "automatic_pct": 100 * auto / n if n else 0.0, "no_human_work_pct": 100 * nohuman / n if n else 0.0}


def agreement(rules: dict, expected: list[dict]) -> dict:
    """Compare against `_expected`: bucket, decision id, disposition and analyzer, per rule."""
    rows, b_ok, d_ok, all_ok = [], 0, 0, 0
    for r in expected:
        e, got = r["_expected"], rules[str(r["id"])]
        bucket = e.get("bucket")
        b = bucket is None or got["bucket"] == bucket
        d = got["decision"] == [e["rule"]] and got["disposition"] == [e["disposition"]] and \
            got["analyzer"] == [str(ANALYZER[e["analyzer"]])]
        b_ok, d_ok, all_ok = b_ok + b, d_ok + d, all_ok + (b and d)
        rows.append({"id": r["id"], "bucket_ok": b, "decision_ok": d, "expected": bucket or e["disposition"],
                     "got": got["bucket"], "got_decision": got["decision"][0], "got_disposition": got["disposition"][0]})
    return {"n": len(expected), "bucket_agree": b_ok, "decision_agree": d_ok, "both_agree": all_ok, "rows": rows}


# ---------- statistics ------------------------------------------------------------------------
def wilson(k: int, n: int, z: float = 1.959964) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    den = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return (100 * max(0.0, centre - half), 100 * min(1.0, centre + half))


def bootstrap(outcomes: list[int], draws: int = DRAWS, seed: int = SEED) -> tuple[float, float]:
    """Percentile 95% interval of the mean (as %) over rule-level resamples with replacement."""
    rng = random.Random(seed)
    n = len(outcomes)
    means = sorted(100 * sum(outcomes[rng.randrange(n)] for _ in range(n)) / n for _ in range(draws))
    return means[int(0.025 * draws)], means[int(0.975 * draws) - 1]


def intervals(rules: dict, draws: int = DRAWS, seed: int = SEED) -> dict:
    c = counts(rules)
    auto = [int(r["bucket"] != "manual") for r in rules.values()]
    nohum = [int(r["bucket"] in ("fully_handled", "do_not_migrate")) for r in rules.values()]
    return {"n": c["n"],
            "automatic": {"k": c["automatic"], "pct": c["automatic_pct"], "wilson": wilson(c["automatic"], c["n"]),
                          "bootstrap": bootstrap(auto, draws, seed)},
            "no_human_work": {"k": c["no_human_work"], "pct": c["no_human_work_pct"],
                              "wilson": wilson(c["no_human_work"], c["n"]), "bootstrap": bootstrap(nohum, draws, seed + 1)}}


# ---------- full report -------------------------------------------------------------------------
def build(draws: int = DRAWS, seed: int = SEED) -> dict:
    out: dict = {"seed": seed, "draws": draws, "datasets": {}}
    pooled: dict[str, dict] = {c: {} for c in CASES}
    for name in ("extended", "holdout"):
        ds = dataset(name)
        res = {c: evaluate(ds["source"], variant(ds["emap"], c, ds["complete"])) for c in CASES}
        out["datasets"][name] = {
            "n_rules": len(ds["rules"]),
            "cases": {c: {"counts": counts(res[c]["rules"]), "dashboards": res[c]["dashboards"]} for c in CASES},
            "agreement": agreement(res["headline"]["rules"], ds["rules"]),
            "intervals": intervals(res["headline"]["rules"], draws, seed)}
        for c in CASES:
            pooled[c].update({f"{name}:{k}": v for k, v in res[c]["rules"].items()})
    out["pooled"] = {"headline": intervals(pooled["headline"], draws, seed),
                     "cases": {c: counts(pooled[c]) for c in CASES}}
    return out


def _pct(x: float) -> str:
    return f"{x:5.1f}"


def table(rep: dict) -> str:
    L = [f"AppDynamics evidence (seed {rep['seed']}, {rep['draws']} bootstrap draws)", ""]
    for name, d in rep["datasets"].items():
        L.append(f"== {name}: {d['n_rules']} rules")
        L.append(f"{'entity map':<16}{'fully':>6}{'edit':>6}{'dnm':>5}{'manual':>7}{'auto %':>8}{'no-human %':>11}   dashboards")
        for c in CASES:
            k = d["cases"][c]["counts"]
            db = d["cases"][c]["dashboards"]
            L.append(f"{c:<16}{k['fully_handled']:>6}{k['needs_edit']:>6}{k['do_not_migrate']:>5}{k['manual']:>7}"
                     f"{_pct(k['automatic_pct']):>8}{_pct(k['no_human_work_pct']):>11}   {db['mapped']}/{db['total']} series")
        a = d["agreement"]
        L.append(f"agreement with _expected: bucket {a['bucket_agree']}/{a['n']}, decision {a['decision_agree']}/{a['n']}, "
                 f"both {a['both_agree']}/{a['n']}")
        for key, lab in (("automatic", "automatic outcome"), ("no_human_work", "no human work")):
            i = d["intervals"][key]
            L.append(f"  {lab:<18}{i['k']}/{d['intervals']['n']} = {i['pct']:.1f}%   Wilson {i['wilson'][0]:.1f}-{i['wilson'][1]:.1f}"
                     f"   bootstrap {i['bootstrap'][0]:.1f}-{i['bootstrap'][1]:.1f}")
        L.append("")
    p = rep["pooled"]["headline"]
    L.append(f"== pooled: {p['n']} rules (headline entity maps)")
    for key, lab in (("automatic", "automatic outcome"), ("no_human_work", "no human work")):
        i = p[key]
        L.append(f"  {lab:<18}{i['k']}/{p['n']} = {i['pct']:.1f}%   Wilson {i['wilson'][0]:.1f}-{i['wilson'][1]:.1f}"
                 f"   bootstrap {i['bootstrap'][0]:.1f}-{i['bootstrap'][1]:.1f}")
    L.append("  sensitivity, pooled: " + "; ".join(
        f"{c}: auto {rep['pooled']['cases'][c]['automatic_pct']:.1f}% / no-human {rep['pooled']['cases'][c]['no_human_work_pct']:.1f}%"
        for c in CASES))
    return "\n".join(L)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--draws", type=int, default=DRAWS)
    ap.add_argument("--seed", type=int, default=SEED)
    a = ap.parse_args(argv)
    rep = build(a.draws, a.seed)
    print(json.dumps(rep, indent=2) if a.json else table(rep))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
