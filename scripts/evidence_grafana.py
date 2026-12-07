"""Grafana conversion evidence: per-dashboard figures per ingest mode, with dashboard-level bootstrap intervals.

Usage: python scripts/evidence_grafana.py [--json] [--draws 10000] [--seed 20261102]
Stdlib only. Corpora: fixtures/real/grafana (original 6) and fixtures/real/grafana-holdout.
The bootstrap resamples dashboards (not queries) with replacement and recomputes the pooled converted %.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dtmigrate.extract import grafana  # noqa: E402
from dtmigrate.rosetta import Rosetta  # noqa: E402
from dtmigrate.transform import Ownership, dashboards  # noqa: E402

MODES = ("oneagent", "otel", "hybrid")
CORPORA = {"original": ROOT / "fixtures" / "real" / "grafana", "holdout": ROOT / "fixtures" / "real" / "grafana-holdout"}


def measure_file(path: Path, rosetta) -> dict:
    raw = json.loads(path.read_text(encoding="utf-8"))
    d = grafana.normalise_dashboard(raw.get("dashboard", raw))
    _, item = dashboards.transform(d, rosetta, Ownership(None), ["gen3"])
    return {"total": item["total"], "exact": item["exact"], "approximate": item["approximate"],
            "unconvertible": item["unconvertible"], "low": item.get("low_confidence", 0)}


def measure_all() -> dict:
    """{corpus: {file: {mode: counts}}}"""
    rosettas = {m: Rosetta(ROOT / "rosetta", m) for m in MODES}
    out = {}
    for corpus, folder in CORPORA.items():
        out[corpus] = {}
        for p in sorted(folder.glob("*.json")):
            src = json.loads(p.read_text(encoding="utf-8")).get("_dtmigrate_fixture_source")
            out[corpus][p.name] = {"id": src.get("id") if isinstance(src, dict) else None,
                                   **{m: measure_file(p, rosettas[m]) for m in MODES}}
    return out


def pct(c: dict) -> float:
    return 100.0 * (c["exact"] + c["approximate"]) / c["total"] if c["total"] else 0.0


def pooled(rows: list[dict]) -> float:
    t = sum(r["total"] for r in rows)
    return 100.0 * sum(r["exact"] + r["approximate"] for r in rows) / t if t else 0.0


def bootstrap(rows: list[dict], draws: int = 10000, seed: int = 20261102) -> tuple[float, float]:
    rng = random.Random(seed)
    n = len(rows)
    vals = sorted(pooled([rows[rng.randrange(n)] for _ in range(n)]) for _ in range(draws))
    return vals[int(0.025 * draws)], vals[int(0.975 * draws) - 1]


def summarise(data: dict, draws: int = 10000, seed: int = 20261102) -> dict:
    groups = {"original": list(data["original"].values()), "holdout": list(data["holdout"].values())}
    groups["all"] = groups["original"] + groups["holdout"]
    res = {}
    for g, files in groups.items():
        res[g] = {"dashboards": len(files)}
        for m in MODES:
            rows = [f[m] for f in files]
            lo, hi = bootstrap(rows, draws, seed)
            res[g][m] = {"queries": sum(r["total"] for r in rows), "exact": sum(r["exact"] for r in rows),
                         "approximate": sum(r["approximate"] for r in rows),
                         "unconvertible": sum(r["unconvertible"] for r in rows),
                         "low": sum(r["low"] for r in rows), "converted_pct": round(pooled(rows), 1),
                         "ci95": [round(lo, 1), round(hi, 1)]}
    return res


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--draws", type=int, default=10000)
    ap.add_argument("--seed", type=int, default=20261102)
    a = ap.parse_args(argv)
    data = measure_all()
    summ = summarise(data, a.draws, a.seed)
    if a.json:
        print(json.dumps({"per_dashboard": data, "summary": summ, "draws": a.draws, "seed": a.seed}, indent=2))
        return 0
    for corpus, files in data.items():
        print(f"\n== {corpus} ==")
        print(f"{'dashboard':38}{'q':>5}  " + "  ".join(f"{m:>26}" for m in MODES))
        for n, f in files.items():
            cells = [f"{f[m]['exact']}/{f[m]['approximate']}/{f[m]['unconvertible']} {pct(f[m]):5.1f}% L{f[m]['low']}"
                     for m in MODES]
            print(f"{n[:37]:38}{f['oneagent']['total']:>5}  " + "  ".join(f"{c:>26}" for c in cells))
    print(f"\n== pooled converted %, 95% bootstrap CI ({a.draws} draws, seed {a.seed}) ==")
    for g, r in summ.items():
        print(f"{g:9} n={r['dashboards']:<3} q={r['oneagent']['queries']:<5}" + "  ".join(
            f"{m}: {r[m]['converted_pct']:5.1f}% [{r[m]['ci95'][0]:.1f}, {r[m]['ci95'][1]:.1f}]" for m in MODES))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
