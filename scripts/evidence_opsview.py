#!/usr/bin/env python3
"""Measured Opsview coverage evidence (stdlib only).

Runs the real extractor + alert transform over the synthetic corpus in fixtures/opsview-corpus,
classifies every service check into one of four outcomes, and compares with the expectation that
was pre-registered in the fixture ("_expected").

Outcomes (per check; a check that yields several detectors takes the worst):
  converted               deployable detector(s), no review notes, medium/high confidence
  converted-needs-review  deployable but flagged (notes, low confidence)
  do-not-migrate          the tool decided OneAgent/Davis built-in detection covers it
  manual                  not deployable (skipped) -> a human must rebuild it
  dropped                 the tool silently produced nothing (a defect)
  crash                   the tool raised an exception (a defect)

Headline figures
  automatic outcome       tool says converted or do-not-migrate (no human decision needed)
  correct automatic       ... and that agrees with the pre-registered expectation
  agreement               tool outcome == pre-registered outcome, over all checks
Intervals: Wilson 95% (treats checks as independent) and a seeded template-level bootstrap
(10,000 draws, resampling host templates, which respects clustering). Each check is assigned to
the first host template that lists it.

Usage: python scripts/evidence_opsview.py [--corpus DIR] [--json] [--draws N] [--seed N]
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

from dtmigrate.extract import opsview                      # noqa: E402
from dtmigrate.rosetta import Rosetta                      # noqa: E402
from dtmigrate.transform import Ownership, alerts          # noqa: E402

OUTCOMES = ["converted", "converted-needs-review", "do-not-migrate", "manual", "dropped", "crash"]
SEVERITY = {"converted": 0, "do-not-migrate": 0, "converted-needs-review": 1, "manual": 2, "dropped": 3, "crash": 4}
BUILTIN_MARK = "OneAgent built-in"
DEFAULT_CORPUS = ROOT / "fixtures" / "opsview-corpus"


def wilson(k: int, n: int, z: float = 1.959964) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, centre - half), min(1.0, centre + half))


def classify_items(items: list[dict]) -> str:
    """Worst outcome across the detectors a check produced."""
    if not items:
        return "dropped"
    outs = []
    for it in items:
        review = " ".join(it.get("review", []))
        if not it["deployable"]:
            outs.append("do-not-migrate" if BUILTIN_MARK in review else "manual")
        elif it.get("review") or it.get("confidence") in ("low", "none"):
            outs.append("converted-needs-review")
        else:
            outs.append("converted")
    if "manual" in outs:
        return "manual"
    for o in ("converted-needs-review", "do-not-migrate", "converted"):
        if o in outs:
            return o
    return "manual"


def threshold_tuples(outputs) -> list[tuple]:
    res = []
    for o in outputs:
        level = "warning" if o.name.endswith("(warning)") else "critical"
        cond = next(i["value"] for i in o.template["analyzer"]["input"] if i["key"] == "alertCondition")
        res.append((level, cond, round(float(o.parameters["threshold"]), 4)))
    return sorted(res)


def evaluate(corpus: Path) -> dict:
    checks, templates = opsview.load_files(corpus)
    by_check: dict[str, str] = {}
    for t in templates:
        for sc in t.get("servicechecks", []):
            by_check.setdefault(sc["name"], t["name"])          # first template wins (for clustering)
    rosetta, own = Rosetta(), Ownership(None)
    rows = []
    for c in checks:
        err, items, outputs = "", [], []
        try:
            for a in opsview.normalise_check(c, by_check):
                outs, item = alerts.transform(a, rosetta, own, "davis")
                items.append(item)
                outputs += outs
            outcome = classify_items(items)
        except Exception as e:                                   # a crash is a finding, not a skip
            outcome, err = "crash", f"{type(e).__name__}: {e}"
        exp = c.get("_expected", "")
        ev = c.get("_expected_thresholds")
        value_ok = None
        if ev is not None and outcome != "crash":
            value_ok = sorted((l, cd, round(float(v), 4)) for l, cd, v in ev) == threshold_tuples(outputs)
        rows.append({"id": c["id"], "name": c["name"], "plugin": (c.get("plugin") or {}).get("name", ""),
                     "template": by_check.get(c["name"], ""), "expected": exp, "actual": outcome,
                     "agree": outcome == exp, "value_ok": value_ok, "error": err,
                     "notes": sorted({n for it in items for n in it.get("review", [])})[:4]})
    return {"rows": rows, "templates": sorted({r["template"] for r in rows})}


def ratio_ci(rows: list[dict], pred, draws: int, seed: int) -> tuple[float, float]:
    by_t: dict[str, list[dict]] = {}
    for r in rows:
        by_t.setdefault(r["template"], []).append(r)
    groups = [(sum(1 for r in g if pred(r)), len(g)) for g in by_t.values()]
    rng = random.Random(seed)
    vals = []
    for _ in range(draws):
        pick = [groups[rng.randrange(len(groups))] for _ in groups]
        n = sum(g[1] for g in pick)
        vals.append(sum(g[0] for g in pick) / n)
    vals.sort()
    return vals[int(0.025 * draws)], vals[int(0.975 * draws) - 1]


def summarise(result: dict, draws: int = 10_000, seed: int = 20260211) -> dict:
    rows, n = result["rows"], len(result["rows"])
    dist = {o: sum(1 for r in rows if r["actual"] == o) for o in OUTCOMES}
    exp_dist = {o: sum(1 for r in rows if r["expected"] == o) for o in OUTCOMES}
    confusion = {e: {a: sum(1 for r in rows if r["expected"] == e and r["actual"] == a) for a in OUTCOMES}
                 for e in OUTCOMES[:4]}
    auto = lambda r: r["actual"] in ("converted", "do-not-migrate")                 # noqa: E731
    correct = lambda r: auto(r) and r["agree"]                                       # noqa: E731
    agree = lambda r: r["agree"]                                                     # noqa: E731
    metrics = {}
    for key, pred in (("automatic_outcome", auto), ("correct_automatic", correct), ("agreement", agree)):
        k = sum(1 for r in rows if pred(r))
        metrics[key] = {"k": k, "n": n, "pct": round(100 * k / n, 1),
                        "wilson95": [round(100 * x, 1) for x in wilson(k, n)],
                        "bootstrap95": [round(100 * x, 1) for x in ratio_ci(rows, pred, draws, seed)]}
    with_values = [r for r in rows if r["value_ok"] is not None]
    wrong_auto = [r for r in rows if auto(r) and not r["agree"]]
    return {"checks": n, "templates": len(result["templates"]), "outcomes": dist, "expected": exp_dist,
            "confusion": confusion, "metrics": metrics,
            "threshold_values": {"checked": len(with_values), "correct": sum(1 for r in with_values if r["value_ok"])},
            "false_automatic": [r["name"] for r in wrong_auto],
            "defects": {"crash": dist["crash"], "dropped": dist["dropped"]},
            "bootstrap": {"draws": draws, "seed": seed, "unit": "host template"}}


def render(s: dict, rows: list[dict], verbose: bool) -> str:
    out = [f"Opsview evidence: {s['checks']} checks, {s['templates']} host templates",
           "", f"{'outcome':26}{'tool':>6}{'expected':>10}"]
    out += [f"{o:26}{s['outcomes'][o]:>6}{s['expected'].get(o, 0):>10}" for o in OUTCOMES]
    out += ["", "Metric                     k/n        %     Wilson 95%        Template bootstrap 95%"]
    for key, m in s["metrics"].items():
        out.append(f"{key:22}{m['k']:>5}/{m['n']:<5}{m['pct']:>6}   {m['wilson95'][0]:>5}-{m['wilson95'][1]:<8}   "
                   f"{m['bootstrap95'][0]:>5}-{m['bootstrap95'][1]}")
    tv = s["threshold_values"]
    out += ["", f"threshold values correct: {tv['correct']}/{tv['checked']}",
            f"false automatic outcomes (tool said converted/do-not-migrate, expectation differs): {len(s['false_automatic'])}",
            f"defects: crashes={s['defects']['crash']} silently-dropped={s['defects']['dropped']}",
            f"bootstrap: {s['bootstrap']['draws']} draws, seed {s['bootstrap']['seed']}, unit = {s['bootstrap']['unit']}"]
    if verbose:
        out += ["", "Disagreements:"]
        out += [f"  #{r['id']:<3} {r['name'][:38]:38} exp={r['expected']:<22} got={r['actual']:<22} {r['error'][:60]}"
                for r in rows if not r["agree"]]
        out += ["", "Threshold value mismatches:"]
        out += [f"  #{r['id']:<3} {r['name']}" for r in rows if r["value_ok"] is False]
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--verbose", "-v", action="store_true", help="list disagreements")
    ap.add_argument("--draws", type=int, default=10_000)
    ap.add_argument("--seed", type=int, default=20260211)
    a = ap.parse_args(argv)
    result = evaluate(a.corpus)
    summary = summarise(result, a.draws, a.seed)
    if a.json:
        print(json.dumps({"summary": summary, "rows": result["rows"]}, indent=1))
    else:
        print(render(summary, result["rows"], a.verbose))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
