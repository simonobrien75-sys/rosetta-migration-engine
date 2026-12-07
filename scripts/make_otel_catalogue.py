#!/usr/bin/env python3
"""Build simulated Grail metric catalogues from the Prometheus names used in
Grafana dashboards (stdlib only; deliberately independent of dtmigrate).

Each scenario models one assumption from docs/otel-assumptions.md:

  default        O5, O16, O19  names preserved, histograms merged, job/instance
                               become service.name / service.instance.id
  trim-suffixes  O5, O6        receiver trim_metric_suffixes: true
  lowercase      O7            Dynatrace lowercases metric keys
  no-delta       O3, O8, O10   cumulativetodelta missing: cumulative counters and
                               histograms are rejected, so absent
  partial-scrape O24           only node_exporter (plus scrape meta) is forwarded

Usage: python scripts/make_otel_catalogue.py [--grafana DIR] [--out DIR]
"""
import argparse
import glob
import json
import os
import re

SCENARIOS = ("default", "trim-suffixes", "lowercase", "no-delta", "partial-scrape")

_KEYWORDS = {
    "by", "without", "on", "ignoring", "group_left", "group_right", "bool", "and",
    "or", "unless", "offset", "inf", "nan", "sum", "avg", "min", "max", "count",
    "stddev", "stdvar", "topk", "bottomk", "quantile", "group", "count_values",
    "le", "start", "end",
}
_STRING = re.compile(r'"(?:\x5c.|[^"\x5c])*"|' + "'(?:\\x5c.|[^'\\x5c])*'" + r'|`[^`]*`')
_BRACES = re.compile(r"\{([^{}]*)\}")
_GROUPING = re.compile(r"\b(?:by|without|on|ignoring|group_left|group_right)\s*\(([^()]*)\)")
_RANGE = re.compile(r"\[[^\]]*\]")
_IDENT = re.compile(r"[A-Za-z_:][A-Za-z0-9_:]*")
_LABEL = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:=~|!~|!=|=)")
_RATE_USE = re.compile(r"\b(?:rate|irate|increase|delta|idelta)\(\s*([A-Za-z_:][A-Za-z0-9_:]*)")
SKIP_LABELS = {"job", "instance"}  # re-expressed as resource attributes (O19)


def extract_from_expr(expr):
    """Return (metric names, {name: labels seen}, names used inside rate-like fns)."""
    expr = re.sub(r"\$\{?[A-Za-z_][A-Za-z0-9_]*\}?(?::\w+)?", "VAR", expr)
    rate_used = set(_RATE_USE.findall(expr))
    labels_by = {}
    # matcher labels, attached to the selector's metric name
    for m in re.finditer(r"([A-Za-z_:][A-Za-z0-9_:]*)?\s*\{([^{}]*)\}", expr):
        name, body = m.group(1), _STRING.sub('""', m.group(2))
        if name and name not in _KEYWORDS:
            labels_by.setdefault(name, set()).update(_LABEL.findall(body))
    plain = _STRING.sub('""', expr)
    grouping = set()
    for g in _GROUPING.findall(plain):
        grouping.update(x.strip() for x in g.split(",") if x.strip())
    plain = _GROUPING.sub(" ", plain)
    plain = _RANGE.sub(" ", plain)
    plain = _BRACES.sub(" ", plain)
    names = []
    for m in _IDENT.finditer(plain):
        tok, end = m.group(0), m.end()
        if tok in _KEYWORDS or tok == "VAR" or tok[0].isdigit():
            continue
        if plain[end:].lstrip().startswith("("):
            continue  # function call
        names.append(tok)
    for n in names:  # grouping labels apply when the expression has one metric
        if len(set(names)) == 1:
            labels_by.setdefault(n, set()).update(grouping)
        else:
            labels_by.setdefault(n, set())
    return names, labels_by, rate_used


def _walk_exprs(node):
    if isinstance(node, dict):
        e = node.get("expr")
        if isinstance(e, str):
            yield e
        for v in node.values():
            yield from _walk_exprs(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk_exprs(v)


def collect(dashboard_dir):
    """-> {prom_name: {"labels": set, "rated": bool}} across all dashboards."""
    found = {}
    for path in sorted(glob.glob(os.path.join(dashboard_dir, "*.json"))):
        with open(path, encoding="utf-8-sig") as fh:
            doc = json.load(fh)
        for expr in _walk_exprs(doc):
            names, labels, rated = extract_from_expr(expr)
            for n in names:
                e = found.setdefault(n, {"labels": set(), "rated": False})
                e["labels"].update(labels.get(n, ()))
                e["rated"] = e["rated"] or n in rated
    return found


def classify(found):
    """Return {family_name: (type, labels)}. Histogram parts are merged."""
    hist_bases = {n[:-7] for n in found if n.endswith("_bucket")}
    fam = {}
    for n, info in found.items():
        labels = set(info["labels"])
        base = next((b for b in hist_bases
                     if n in (b + "_bucket", b + "_sum", b + "_count")), None)
        if base:
            t, key = "histogram", base
            labels.discard("le")
        elif n.endswith("_total") or info["rated"]:
            t, key = "counter", n
        else:
            t, key = "gauge", n
        cur = fam.setdefault(key, [t, set()])
        cur[1].update(labels)
    return {k: (v[0], v[1]) for k, v in fam.items()}


def grail_key(name, mtype, trimmed=False):
    """Naming function from docs/otel-assumptions.md (re-implemented, not imported)."""
    base = name
    if trimmed:
        base = re.sub(r"_total$", "", base)
        base = re.sub(r"_(seconds|bytes|ratio|percent)$", "", base)
    base = re.sub(r"[^A-Za-z0-9_.\-]", "_", base)
    if not base[:1].isalpha():
        base = "m" + base
    return base


def dim_name(label):
    return re.sub(r"[^a-z0-9._\-]", "_", label.lower())


def build_catalogue(families, scenario):
    if scenario not in SCENARIOS:
        raise ValueError("unknown scenario %r" % scenario)
    out = {}
    for name, (mtype, labels) in sorted(families.items()):
        if scenario == "no-delta" and mtype in ("counter", "histogram"):
            continue  # O8: cumulative data rejected
        if scenario == "partial-scrape" and not (
                name.startswith("node_") or name == "up" or name.startswith("scrape_")):
            continue
        key = grail_key(name, mtype, trimmed=(scenario == "trim-suffixes"))
        if scenario == "lowercase":
            key = key.lower()
        dims = {dim_name(l) for l in labels if l not in SKIP_LABELS}
        dims.update(("service.name", "service.instance.id"))
        out[key] = {"metric.key": key, "type": mtype, "dimensions": sorted(dims)}
    return list(out.values())


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap.add_argument("--grafana", default=os.path.join(root, "fixtures", "real", "grafana"))
    ap.add_argument("--out", default=os.path.join(root, "fixtures", "otel"))
    a = ap.parse_args(argv)
    fam = classify(collect(a.grafana))
    os.makedirs(a.out, exist_ok=True)
    for sc in SCENARIOS:
        cat = build_catalogue(fam, sc)
        path = os.path.join(a.out, "catalogue-%s.json" % sc)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(cat, fh, indent=1, sort_keys=True)
            fh.write("\n")
        print("%-15s %4d metrics -> %s" % (sc, len(cat), path))


if __name__ == "__main__":
    main()
