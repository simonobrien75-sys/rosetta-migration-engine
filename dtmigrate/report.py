"""Migration report (JSON for tooling, Markdown for humans).

Coverage is reported honestly: a query counts as converted only if its Dynatrace query is
`exact` (documented-identical mapping, nothing dropped) or `approximate` (convertible, with
the reasons listed). Everything else is `unconvertible` and appears under review.

AppD health rules that Davis built-in detection already covers are a positive outcome, not a failure:
they carry no queries (so they neither raise nor lower coverage), are counted under `do_not_migrate`
with the reason, and are listed in their own section. The AppD headline is the per-rule split
fully handled / generated-needs-edit / do-not-migrate / manual.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path


APPD_BUCKETS = ("fully_handled", "needs_edit", "do_not_migrate", "manual")


def appd_summary(items: list[dict]) -> dict | None:
    rules = [i for i in items if i.get("source") == "appd" and i["kind"] == "alert" and i.get("appd")]
    if not rules:
        return None
    buckets = {b: sum(i["appd"]["bucket"] == b for i in rules) for b in APPD_BUCKETS}
    disp = Counter(s["disposition"] for i in rules for s in i["appd"]["severities"])
    return {"rules": len(rules), "buckets": buckets,
            "buckets_pct": {b: _pct(n, len(rules)) for b, n in buckets.items()},
            "severity_dispositions": dict(sorted(disp.items())),
            "detectors": sum(len(s["detectors"]) for i in rules for s in i["appd"]["severities"]),
            "detectors_deployable": sum(d["deployable"] for i in rules for s in i["appd"]["severities"]
                                        for d in s["detectors"])}


def build(items: list[dict], args: dict, appd: dict | None = None) -> dict:
    total = sum(i["total"] for i in items)
    exact = sum(i.get("exact", 0) for i in items)
    approx = sum(i.get("approximate", 0) for i in items)
    mapped = exact + approx
    clean = sum(1 for i in items if not i["review"])
    out = {
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "options": args,
        "summary": {
            "objects": len(items),
            "dashboards": sum(1 for i in items if i["kind"] == "dashboard"),
            "alerts": sum(1 for i in items if i["kind"] == "alert"),
            "queries": total, "queries_mapped": mapped,
            "queries_exact": exact, "queries_approximate": approx, "queries_unconvertible": total - mapped,
            "queries_low_confidence": sum(i.get("low_confidence", 0) for i in items),
            "coverage_pct": _pct(mapped, total),
            "exact_pct": _pct(exact, total), "approximate_pct": _pct(approx, total),
            "unconvertible_pct": _pct(total - mapped, total),
            "panels_converted_pct": _pct(sum(i.get("panels_converted", 0) for i in items),
                                         sum(i.get("data_panels", 0) for i in items)),
            "alerts_deployable_pct": _pct(sum(1 for i in items if i.get("deployable")),
                                          sum(1 for i in items if i["kind"] == "alert" and not i.get("do_not_migrate"))),
            "do_not_migrate": sum(1 for i in items if i.get("do_not_migrate")),
            "objects_without_review": clean,
            "review_items": sum(len(i["review"]) for i in items),
        },
        "items": items,
    }
    summary = out["summary"]
    a = appd_summary(items)
    if a:
        summary["appd"] = a
    if appd:
        out["appd"] = appd
    return out


def _pct(n: int, d: int) -> float:
    return round(100 * n / d, 1) if d else 0.0


def write(report: dict, out_dir: Path) -> None:
    (out_dir / "migration-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    (out_dir / "migration-report.md").write_text(markdown(report), encoding="utf-8")


def _family(reason: str) -> str:
    """Group similar reasons: metric names inside backticks are reduced to their first two segments."""
    return re.sub(r"`([a-z]+_[a-zA-Z0-9]+)_[A-Za-z0-9_]+`", r"`\1_*`", reason)


def reason_counts(report: dict, status: str) -> Counter:
    c = Counter()
    for i in report["items"]:
        for q in i.get("queries", []):
            if q["status"] == status:
                for r in (q["reasons"][:1] if status == "unconvertible" else q["reasons"]):
                    c[_family(r)] += 1
    return c


def markdown(r: dict) -> str:
    s = r["summary"]
    lines = [
        "# Migration report", "",
        f"**Coverage: {s['coverage_pct']}% of source queries auto-converted** ({s['queries_mapped']} of "
        f"{s['queries']}) across {s['dashboards']} dashboards and {s['alerts']} alerts.", "",
        f"- Exact: {s['queries_exact']} ({s['exact_pct']}%) - documented-identical mapping, nothing dropped",
        f"- Approximate: {s['queries_approximate']} ({s['approximate_pct']}%) - convertible, reasons listed below"
        f" ({s['queries_low_confidence']} of the converted queries use a low-confidence/guessed Grail metric)",
        f"- Unconvertible: {s['queries_unconvertible']} ({s['unconvertible_pct']}%) - flagged `Requires_Manual_Review`",
        f"- Dashboard panels fully converted: {s['panels_converted_pct']}%",
        f"- Alerts deployable without review: {s['alerts_deployable_pct']}%",
        f"- Objects needing no manual review: {s['objects_without_review']} of {s['objects']}",
        f"- Not migrated on purpose (covered by built-in Davis detection): {s.get('do_not_migrate', 0)}", "",
        f"Generated {r['generated']} with options `{json.dumps(r['options'])}`.", "",
        "## Objects", "",
        "| Source | Kind | Title | Owner | Exact | Approx. | Unconv. | Confidence | Targets | Review items |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for i in r["items"]:
        targets = "<br>".join(f"`{t}`" for t in i["targets"]) or ("do not migrate" if i.get("do_not_migrate") else "-")
        lines.append(f"| {i['source']} | {i['kind']} | {i['title']} | {i['owner']} | {i.get('exact', 0)} "
                     f"| {i.get('approximate', 0)} | {i.get('unconvertible', 0)} | {i['confidence']} | {targets} "
                     f"| {len(i['review'])} |")
    lines += _appd_sections(r)
    lines += ["", "## Top unconvertible patterns", ""]
    lines += [f"- {n} × {reason}" for reason, n in reason_counts(r, "unconvertible").most_common(25)] or ["- none"]
    lines += ["", "## Approximation reasons", "",
              "Why converted queries are only approximately equal (a query may have several).", ""]
    lines += [f"- {n} × {reason}" for reason, n in reason_counts(r, "approximate").most_common(25)] or ["- none"]
    unmapped = sorted({m["metric"] for i in r["items"] for m in i["metrics"] if not m["dt_metric"]})
    lines += ["", f"## Unmapped metrics ({len(unmapped)})", "",
              "Add these to `rosetta/metric_map.csv` or rebuild the panel/alert by hand.", ""]
    lines += [f"- `{m}`" for m in unmapped] or ["- none"]
    lines += ["", "## Requires_Manual_Review", ""]
    for i in r["items"]:
        if i["review"]:
            lines.append(f"### {i['source']} {i['kind']}: {i['title']}")
            lines += [f"- {x}" for x in i["review"]] + [""]
    return "\n".join(lines) + "\n"


def _appd_sections(r: dict) -> list[str]:
    s = r["summary"].get("appd")
    if not s:
        return []
    b, pct = s["buckets"], s["buckets_pct"]
    rules = [i for i in r["items"] if i.get("appd")]
    lines = ["", "## AppDynamics health rules", "",
             f"**{s['rules']} health rules:** {b['fully_handled']} fully handled ({pct['fully_handled']}%), "
             f"{b['needs_edit']} generated but need edits ({pct['needs_edit']}%), "
             f"{b['do_not_migrate']} not migrated because Davis covers them ({pct['do_not_migrate']}%), "
             f"{b['manual']} manual ({pct['manual']}%). {s['detectors']} detectors written, "
             f"{s['detectors_deployable']} deployable (`skip: false`).", "",
             "- *fully handled*: every generated detector is deployable (approved entity scope, nothing dropped)",
             "- *needs edit*: generated with `skip: true` (unapproved/unmapped entity, heuristic baseline "
             "sensitivity, a dropped condition, or a review disposition)",
             "- *do not migrate*: Davis built-in detection covers it; positive outcome, reason below",
             "- *manual*: nothing generated; rebuild by hand (guidance in Requires_Manual_Review)", "",
             "| Rule | Decision | Disposition (per severity) | Outcome | Entity scope | Detectors |",
             "|---|---|---|---|---|---|"]
    for i in rules:
        a = i["appd"]
        sev = ", ".join(f"{x['level']}: {x['disposition']}" + (f" ({x['analyzer']})" if x["analyzer"] else "")
                        for x in a["severities"])
        ents = "; ".join(f"{m['appd']} -> {(m['dt'] or 'UNMAPPED').replace('|', ' / ')} ({m['status']}, {m['confidence']})"
                         for m in {m["appd"]: m for x in a["severities"] for m in x["entities"]}.values()) or "-"
        dets = sum(len(x["detectors"]) for x in a["severities"])
        lines.append(f"| {a['rule_id']} {i['title']} | {a['decision']} | {sev} | {a['bucket'].replace('_', ' ')} "
                     f"| {ents} | {dets} |")
    covered = [i for i in rules if i["appd"]["bucket"] == "do_not_migrate"]
    lines += ["", f"## Covered by built-in Davis detection - do not migrate ({len(covered)})", "",
              "Intentionally not converted. Davis already raises these problems; duplicating them would create alert "
              "noise. Tune the built-in anomaly detection settings instead.", ""]
    lines += [f"- **{i['title']}** ({i['appd']['decision']}): {i['reason']}" for i in covered] or ["- none"]
    meta = r.get("appd") or {}
    em = meta.get("entity_map")
    if em:
        lines += ["", "## AppD entity map", "",
                  f"Source: `{em['source']}`, {em['rows']} rows ("
                  + ", ".join(f"{n} {k}" for k, n in em["status"].items()) + "). Only `approved` rows make a detector "
                  "deployable; `suggested` rows scope a `skip: true` detector; unmapped entities are never generated "
                  "unscoped."]
    routing = meta.get("routing") or []
    if routing:
        lines += ["", "## AppD routing plan (phase 1, human-applied)", "",
                  "No alerting profiles are generated. Workflow skeletons are written disabled (`skip: true`, trigger "
                  "inactive): " + (", ".join(f"`{w}`" for w in meta.get("workflows", [])) or "none") + ".",
                  "Recipients and webhook URLs below are for this local report only; they are not written to the "
                  "Monaco project.", "",
                  "| Policy | Enabled | Trigger | Health rules | Tasks | Dropped / built-in | Workflow |",
                  "|---|---|---|---|---|---|---|"]
        for e in routing:
            tasks = "<br>".join(f"{t['route']}: {t['action']}" + (f" ({t['recipients_local_only']})"
                                                                   if t.get("recipients_local_only") else "")
                                for t in e["tasks"]) or "-"
            other = "<br>".join(e["dropped"] + e["builtin_events"] + e["notes"]) or "-"
            trig = " or ".join(e["trigger"]["states"]) + (
                f"; entities {', '.join(e['trigger']['entity_filters'])}" if e["trigger"]["entity_filters"] else "")
            lines.append(f"| {e['policy']} | {'yes' if e['enabled'] else 'no'} | {trig} | "
                         f"{', '.join(e['health_rules']) or '-'} | {tasks} | {other} | "
                         f"{', '.join(e['workflows']) or '-'} |")
    return lines
