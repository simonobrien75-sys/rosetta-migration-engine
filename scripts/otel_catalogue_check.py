#!/usr/bin/env python3
"""Check the DQL in a Monaco output folder against a simulated Grail catalogue.

For every dashboard tile with a `query` it reports:
  OK                 every metric key and every by:/filter dimension resolves
  MISSING            a metric key is not in the catalogue
  DIMENSION-MISSING  key found, but a by:{...} or filter dimension is not one of
                     that metric's dimensions
  NO-METRIC          the query references no metric (excluded from percentages)

Matching is exact and case-sensitive, because case handling is exactly what the
`lowercase` scenario tests. Exit status is 0 (it is a report) unless
--fail-on-missing is given. Stdlib only.

Usage: python scripts/otel_catalogue_check.py OUT_DIR CATALOGUE.json [--json]
"""
import argparse
import json
import os
import re
import sys

AGGS = {"avg", "sum", "min", "max", "count", "percentile", "median", "countDistinct",
        "stddev", "variance", "first", "last"}
_AGG_CALL = re.compile(r"(?<![\w.])(" + "|".join(sorted(AGGS)) +
                       r")\(\s*([A-Za-z_][\w.\-]*)")
_IDENT = re.compile(r"[A-Za-z_][\w.]*")
_STR = re.compile(r'"(?:\x5c.|[^"\x5c])*"')
_NOT_DIMS = {"and", "or", "not", "true", "false", "null", "rate", "rollup", "interval",
             "filter", "by", "default", "scalar", "nonempty", "from", "to", "bins", "union"}


def _segments(query):
    """Yield the text of each `timeseries` command (up to its closing pipe or bracket)."""
    for m in re.finditer(r"\btimeseries\b", query):
        depth = {"(": 0, "{": 0, "[": 0}
        i, in_str, start = m.end(), False, m.end()
        while i < len(query):
            ch = query[i]
            if in_str:
                if ch == "\\":
                    i += 1
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch in "({[":
                depth[ch] += 1
            elif ch in ")}]":
                key = {")": "(", "}": "{", "]": "["}[ch]
                if depth[key] == 0:
                    break  # closes an enclosing append [ ... ]
                depth[key] -= 1
            elif ch == "|" and not any(depth.values()):
                break
            i += 1
        yield query[start:i]


def _named_block(seg, name):
    """Return the text inside `name:{...}` at any depth, balanced; '' if absent."""
    out = []
    for m in re.finditer(r"\b" + name + r"\s*:\s*\{", seg):
        d, i = 1, m.end()
        while i < len(seg) and d:
            d += {"{": 1, "}": -1}.get(seg[i], 0)
            i += 1
        out.append(seg[m.end():i - 1])
    return out


def _filter_dims(text):
    text = _STR.sub('""', text)
    text = re.sub(r"\$\{?\w+\}?", "VAR", text)
    dims = []
    for m in _IDENT.finditer(text):
        tok = m.group(0)
        if tok in _NOT_DIMS or tok == "VAR":
            continue
        if text[m.end():].lstrip().startswith("("):
            continue
        dims.append(tok)
    return dims


def extract_refs(query):
    """-> list of {key, dims} for each metric referenced in the query."""
    refs = []
    for seg in _segments(query):
        keys = [m.group(2) for m in _AGG_CALL.finditer(seg)]
        dims = []
        for blk in _named_block(seg, "by"):
            dims += [d.strip() for d in blk.split(",") if d.strip()]
        for blk in _named_block(seg, "filter"):
            dims += _filter_dims(blk)
        # a field alias like `sum(x) as foo` or `A = ...` is not a dimension
        for k in keys:
            refs.append({"key": k, "dims": sorted(set(dims))})
    for m in re.finditer(r"metric\.key\s*==\s*\"([^\"]+)\"", query):
        refs.append({"key": m.group(1), "dims": []})
    for m in re.finditer(r"in\(\s*metric\.key\s*,([^)]*)\)", query):
        for s in re.findall(r'"([^"]+)"', m.group(1)):
            refs.append({"key": s, "dims": []})
    return refs


def check_query(query, catalogue):
    """catalogue: {key: set(dimensions)}. -> (status, details list)."""
    refs = extract_refs(query)
    if not refs:
        return "NO-METRIC", []
    missing, dimmiss = [], []
    for r in refs:
        if r["key"] not in catalogue:
            missing.append(r["key"])
            continue
        bad = [d for d in r["dims"] if d not in catalogue[r["key"]]]
        if bad:
            dimmiss.append("%s: %s" % (r["key"], ", ".join(bad)))
    if missing:
        return "MISSING", sorted(set(missing))
    if dimmiss:
        return "DIMENSION-MISSING", sorted(set(dimmiss))
    return "OK", []


def load_catalogue(path):
    with open(path, encoding="utf-8-sig") as fh:
        data = json.load(fh)
    return {m["metric.key"]: set(m.get("dimensions", [])) for m in data}


def _tiles(node, trail=""):
    if isinstance(node, dict):
        if isinstance(node.get("query"), str):
            yield trail, node.get("title") or "", node["query"]
        for k, v in node.items():
            yield from _tiles(v, "%s/%s" % (trail, k) if trail else str(k))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _tiles(v, "%s/%d" % (trail, i))


def check_folder(folder, catalogue):
    rows = []
    for root, _dirs, files in os.walk(folder):
        for fn in sorted(files):
            if not fn.endswith(".json") or fn.startswith("migration-report"):
                continue
            path = os.path.join(root, fn)
            try:
                with open(path, encoding="utf-8-sig") as fh:
                    doc = json.load(fh)
            except (ValueError, OSError):
                continue
            for trail, title, query in _tiles(doc):
                status, details = check_query(query, catalogue)
                rows.append({"file": os.path.relpath(path, folder).replace("\\", "/"),
                             "tile": trail, "title": title, "status": status,
                             "details": details})
    return rows


def summarise(rows):
    counts = {"OK": 0, "MISSING": 0, "DIMENSION-MISSING": 0, "NO-METRIC": 0}
    for r in rows:
        counts[r["status"]] += 1
    scored = counts["OK"] + counts["MISSING"] + counts["DIMENSION-MISSING"]
    counts["tiles_with_metrics"] = scored
    counts["resolved_pct"] = round(100.0 * counts["OK"] / scored, 1) if scored else 0.0
    return counts


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("out_dir")
    ap.add_argument("catalogue")
    ap.add_argument("--json", action="store_true", help="print machine-readable JSON")
    ap.add_argument("--fail-on-missing", action="store_true",
                    help="exit 1 if any tile is MISSING or DIMENSION-MISSING")
    a = ap.parse_args(argv)
    rows = check_folder(a.out_dir, load_catalogue(a.catalogue))
    summ = summarise(rows)
    if a.json:
        print(json.dumps({"summary": summ, "tiles": rows}, indent=1))
    else:
        for r in rows:
            if r["status"] != "OK" and r["status"] != "NO-METRIC":
                print("%-18s %s [%s] %s" % (r["status"], r["file"], r["title"][:40],
                                           "; ".join(r["details"])[:100]))
        print("\nSummary: OK %d | MISSING %d | DIMENSION-MISSING %d | NO-METRIC %d"
              % (summ["OK"], summ["MISSING"], summ["DIMENSION-MISSING"], summ["NO-METRIC"]))
        print("Resolved: %.1f%% of %d tiles with metrics" %
              (summ["resolved_pct"], summ["tiles_with_metrics"]))
    bad = summ["MISSING"] + summ["DIMENSION-MISSING"]
    return 1 if (a.fail_on_missing and bad) else 0


if __name__ == "__main__":
    sys.exit(main())
