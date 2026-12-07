"""Day 2 trial: execute every generated dashboard tile query against Grail.

Each tile is classed DATA (runs and returns at least one value), EMPTY (runs, no values),
ERROR (Grail rejects the DQL) or VARIABLE (references a dashboard variable, so it cannot run
standalone). Writes out/otel-trial/execute.json.

    python scripts/otel_trial_execute.py out/otel-default
Env: DT_APPS_URL, DT_QUERY_TOKEN (see grail_query.py).
"""
from __future__ import annotations

import json
import os
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import grail_query as g  # noqa: E402
from otel_catalogue_check import _tiles  # noqa: E402


def has_values(records: list) -> bool:
    for rec in records:
        for v in rec.values():
            if isinstance(v, list) and any(x is not None for x in v):
                return True
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return True
    return False


def main(folder: str) -> None:
    rows = []
    for root, _d, files in os.walk(folder):
        for fn in sorted(files):
            if not fn.endswith(".json") or "documents" not in root:
                continue
            doc = json.loads(Path(root, fn).read_text(encoding="utf-8-sig"))
            for trail, title, q in _tiles(doc):
                if "$" in q:
                    rows.append({"file": fn, "title": title, "status": "VARIABLE"})
                    continue
                r = g.query(q, "now()-30m")
                if "result" not in r:
                    msg = r.get("detail") or r.get("error") or json.dumps(r)[:300]
                    rows.append({"file": fn, "title": title, "status": "ERROR", "query": q, "detail": str(msg)[:400]})
                else:
                    rows.append({"file": fn, "title": title,
                                 "status": "DATA" if has_values(r["result"]["records"]) else "EMPTY", "query": q})
    c = Counter(r["status"] for r in rows)
    runnable = c["DATA"] + c["EMPTY"] + c["ERROR"]
    print(dict(c), f"| runnable {runnable}, DATA {100 * c['DATA'] / max(runnable, 1):.1f}%")
    for r in [r for r in rows if r["status"] == "ERROR"][:8]:
        print("ERROR", r["file"], "|", r["title"], "|", r["detail"][:250])
    for r in [r for r in rows if r["status"] == "EMPTY"][:8]:
        print("EMPTY", r["file"], "|", r["title"], "|", r["query"][:160])
    out = Path("out/otel-trial/execute.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rows, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main(sys.argv[1])
