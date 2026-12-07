"""Command line: `python -m dtmigrate run ...` and `python -m dtmigrate validate ...`."""
from __future__ import annotations

import argparse
import logging
from pathlib import Path

import json

from . import load, otel, report
from .appd import match as appd_match
from .appd.entities import EntityMap, merge
from .appd.paths import MetricMap
from .appd.scope import Resolver
from .extract import appd, grafana, opsview
from .extract import http as api_http
from .rosetta import Rosetta
from .transform import Ownership, alerts, appd_dash, appd_routing, appd_rules, dashboards
from .validate import validate

EXTRACTORS = {"grafana": grafana.extract, "appd": appd.extract, "opsview": opsview.extract}
ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENTITY_MAP = ROOT / "rosetta" / "appd_entity_map.csv"


def run(source: Path, out: Path, sources: list[str], dashboard_format: str = "gen3", mode: str = "file",
        rosetta_dir: Path = ROOT / "rosetta", ownership: Path | None = ROOT / "config" / "ownership.json",
        alert_format: str = "davis", teams: bool = True, management_zones: bool = False,
        appd_dir: Path | None = None, appd_entity_map: Path | None = None, appd_dt_entities: Path | None = None,
        appd_workflows: bool = True, auto_approve_high: bool = False, ingest_mode: str = "oneagent",
        otel_naming: str = "default", output: str = "monaco", metadata_format: str = "yaml") -> dict:
    rosetta, own = Rosetta(rosetta_dir, ingest_mode, otel_naming), Ownership(ownership, management_zones)
    flavours = ["classic", "gen3"] if dashboard_format == "both" else [dashboard_format]
    outputs, items, appd_meta = [], [], None
    for name in sources:
        if name == "appd":
            outs, its, appd_meta = run_appd(source, mode, rosetta, rosetta_dir, own, flavours, alert_format, out,
                                            appd_dir, appd_entity_map, appd_dt_entities, appd_workflows,
                                            auto_approve_high)
            outputs += outs
            items += its
            continue
        dash, alert_list = EXTRACTORS[name](source, mode)                       # extract + normalise
        for d in dash:
            outs, item = dashboards.transform(d, rosetta, own, flavours)        # transform
            outputs += outs
            items.append(item)
        for a in alert_list:
            outs, item = alerts.transform(a, rosetta, own, alert_format)
            for o in outs:
                o.report = item
            outputs += outs
            items.append(item)
    if teams:
        outputs += own.team_outputs({i["owner"] for i in items})
    if output in ("monaco", "both"):
        load.write_project(outputs, out)                                         # load (Monaco)
    else:
        out.mkdir(parents=True, exist_ok=True)
    if output in ("terraform", "both"):
        from . import load_terraform
        load_terraform.write(outputs, out, metadata_format)                                       # load (Terraform)
    for item in items:  # config ids may have been de-duplicated on write
        item["targets"] = [f"{o.project}/{o.folder}/{o.template_file}" for o in outputs if o.report is item]
    rep = report.build(items, {"sources": sources, "dashboard_format": dashboard_format,
                               "alert_format": alert_format, "mode": mode}, appd=appd_meta)
    report.write(rep, out)
    return rep


def entity_map_for(extras, entity_map: Path | None, dt_entities: Path | None, auto_approve_high: bool):
    """The entity map in force: --appd-entity-map, else `<appd dir>/appd_entity_map.csv` (file mode), else
    rosetta/appd_entity_map.csv, else an in-memory auto-match (all rows
    `suggested` unless --auto-approve-high) when inventory + a Dynatrace entity export exist, else empty."""
    if entity_map:
        return EntityMap.load(entity_map)
    for cand in ([Path(extras.folder) / "appd_entity_map.csv"] if extras.folder else []) + [DEFAULT_ENTITY_MAP]:
        if cand.is_file():
            return EntityMap.load(cand)
    dt = json.loads(Path(dt_entities).read_text(encoding="utf-8")) if dt_entities else extras.dt_entities
    if dt and extras.inventory:
        return appd_match.match(extras.inventory, dt, auto_approve_high)
    return EntityMap()


def _rel(path: str) -> str:
    try:
        return Path(path).resolve().relative_to(ROOT).as_posix()
    except (ValueError, OSError):
        return Path(path).name if path not in ("", "auto-matched") else path


def run_appd(source, mode, rosetta, rosetta_dir, own, flavours, alert_format, out, appd_dir=None, entity_map=None,
             dt_entities=None, workflows=True, auto_approve_high=False):
    dash, alert_list, extras = appd.extract_bundle(source, mode, appd_dir)
    emap = entity_map_for(extras, entity_map, dt_entities, auto_approve_high)
    cfg = appd_rules.load_config()
    mm_path = Path(rosetta_dir) / "appd_metric_map.csv"
    mm = MetricMap(mm_path if mm_path.exists() else ROOT / "rosetta" / "appd_metric_map.csv")
    resolver = Resolver(emap, extras.inventory, cfg.get("app_tag", "appd.application"))
    names: dict[str, list[str]] = {}
    for a in alert_list:
        if a.name not in names.setdefault(a.folder, []):
            names[a.folder].append(a.name)
    ctx = appd_rules.Context(mm, resolver, cfg, appd_routing.rule_policies(extras, names),
                             appd_routing.schedules(extras))
    outputs, items = [], []
    for d in dash:
        appd_dash.resolve_dashboard(d, mm, resolver)
        outs, item = dashboards.transform(d, rosetta, own, flavours)
        outputs += outs
        items.append(item)
    outs, rule_items = appd_rules.transform_rules(alert_list, ctx, own, alert_format)
    outputs += outs
    items += rule_items
    routing, wf = appd_routing.plan(extras, own)
    if workflows:
        outputs += wf
    if emap.source == "auto-matched" and emap.rows:
        out.mkdir(parents=True, exist_ok=True)
        emap.save(out / "appd-entity-map.suggested.csv")
    meta = {"entity_map": {"source": _rel(emap.source) or "none",
                           "rows": len(emap.rows),
                           "status": {s: sum(r["status"] == s for r in emap.rows)
                                      for s in ("approved", "suggested", "unmapped", "skip")}},
            "routing": routing, "workflows": [o.config_id for o in wf] if workflows else []}
    return outputs, items, meta


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="dtmigrate", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="extract, transform and write a Monaco project")
    r.add_argument("--source", type=Path, default=ROOT / "fixtures", help="fixtures folder (file mode)")
    r.add_argument("--out", type=Path, default=ROOT / "out" / "demo")
    r.add_argument("--sources", default="grafana,appd,opsview")
    r.add_argument("--dashboard-format", choices=["gen3", "classic", "both"], default="gen3",
                   help="gen3 = platform document (default); classic is legacy")
    r.add_argument("--alert-format", choices=["davis", "legacy"], default="davis",
                   help="davis = builtin:davis.anomaly-detectors (default); legacy = metric events")
    r.add_argument("--ingest-mode", choices=otel.MODES, default="oneagent",
                   help="oneagent = OneAgent/Grail built-in metrics (default); otel = Prometheus metrics ingested via "
                        "an OTel Collector under their own names; hybrid = OneAgent mapping where one exists, else otel "
                        "(assumptions: docs/otel-assumptions.md)")
    r.add_argument("--otel-naming", choices=otel.NAMINGS, default="default",
                   help="otel/hybrid metric-key rule: default = Prometheus names unchanged; trim-suffixes = Collector "
                        "trim_metric_suffixes (drops _total and unit suffixes); lowercase = keys lowercased")
    r.add_argument("--output", choices=["terraform", "monaco", "both"], default="terraform",
                   help="terraform = <out>/terraform only (default): metadata "
                        "plus a reusable module for the dynatrace-oss/dynatrace provider; monaco = Monaco project only; "
                        "both = Terraform and Monaco")
    r.add_argument("--metadata-format", choices=["yaml", "json"], default="yaml",
                   help="Terraform metadata files as YAML (default) or JSON; the module reads either, and both can be mixed")
    r.add_argument("--no-teams", action="store_true", help="do not emit builtin:ownership.teams objects")
    r.add_argument("--management-zones", action="store_true", help="legacy: add management-zone tags/metadata")
    r.add_argument("--mode", choices=["file", "api"], default="file")
    r.add_argument("--rosetta", type=Path, default=ROOT / "rosetta")
    r.add_argument("--ownership", type=Path, default=ROOT / "config" / "ownership.json")
    a = r.add_argument_group("API mode (credentials come from env vars only; see README)")
    a.add_argument("--save-raw", type=Path, metavar="DIR",
                   help="store the raw extracted JSON in DIR (file-mode layout) for offline replay with --source DIR")
    a.add_argument("--ca-bundle", metavar="PEM", help="CA bundle for source servers with enterprise/self-signed certs")
    a.add_argument("--insecure", action="store_true", help="skip TLS verification (lab use only; prefer --ca-bundle)")
    a.add_argument("--timeout", type=float, default=30.0, help="per-request timeout in seconds (default 30)")
    a.add_argument("--retries", type=int, default=4, help="retries on 429/5xx/connection errors (default 4)")
    a.add_argument("-v", "--verbose", action="store_true", help="log each API call (never logs credentials)")
    ad = r.add_argument_group("AppDynamics")
    ad.add_argument("--appd-dir", type=Path, metavar="DIR",
                    help="AppD export folder (default <source>/appd, or <source> itself if it holds the exports)")
    ad.add_argument("--appd-entity-map", type=Path, metavar="CSV",
                    help="human-approved AppD->Dynatrace entity map (see rosetta/appd_entity_map.csv format); "
                         "default: auto-match from the inventory if a Dynatrace entity export is present")
    ad.add_argument("--appd-dt-entities", type=Path, metavar="JSON",
                    help="Dynatrace entity export for the auto-matcher (default <appd dir>/inventory/dynatrace-entities.json)")
    ad.add_argument("--auto-approve-high", action="store_true",
                    help="auto-matched rows in the high band count as approved (default: suggested only)")
    ad.add_argument("--no-appd-workflows", action="store_true",
                    help="do not write the disabled Workflow skeletons for AppD policies")
    e = sub.add_parser("appd-entities", help="score AppD inventory against a Dynatrace entity export -> entity map CSV")
    e.add_argument("--inventory", type=Path, required=True, help="folder with <app>-tiers|nodes|business-transactions|backends.json")
    e.add_argument("--dt-entities", type=Path, required=True, help="Dynatrace entity export JSON")
    e.add_argument("--out", type=Path, default=ROOT / "rosetta" / "appd_entity_map.csv")
    e.add_argument("--auto-approve-high", action="store_true", help="approve rows in the high band")
    v = sub.add_parser("validate", help="check a generated Monaco project against minimal schema rules")
    v.add_argument("out", type=Path)
    args = p.parse_args(argv)

    if args.cmd == "run":
        sources = [s.strip() for s in args.sources.split(",") if s.strip()]
        unknown = set(sources) - set(EXTRACTORS)
        if unknown:
            p.error(f"unknown source(s): {', '.join(sorted(unknown))}")
        if args.save_raw and args.mode != "api":
            p.error("--save-raw only applies to --mode api")
        if args.ca_bundle and not Path(args.ca_bundle).is_file():
            p.error(f"--ca-bundle file not found: {args.ca_bundle}")
        logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s %(message)s")
        api_http.configure(timeout=args.timeout, retries=max(0, args.retries), insecure=args.insecure,
                           ca_bundle=args.ca_bundle, save_raw=args.save_raw)
        if args.appd_dir and not args.appd_dir.is_dir():
            p.error(f"--appd-dir not found: {args.appd_dir}")
        if args.appd_entity_map and not args.appd_entity_map.is_file():
            p.error(f"--appd-entity-map file not found: {args.appd_entity_map}")
        rep = run(args.source, args.out, sources, args.dashboard_format, args.mode, args.rosetta, args.ownership,
                  args.alert_format, not args.no_teams, args.management_zones, args.appd_dir, args.appd_entity_map,
                  args.appd_dt_entities, not args.no_appd_workflows, args.auto_approve_high, args.ingest_mode,
                  args.otel_naming, args.output, args.metadata_format)
        s = rep["summary"]
        if args.output in ("monaco", "both"):
            print(f"Wrote Monaco project to {args.out}")
        if args.output in ("terraform", "both"):
            print(f"Wrote Terraform configuration to {args.out / 'terraform'}")
        print(f"Coverage {s['coverage_pct']}% of queries auto-converted ({s['queries_mapped']}/{s['queries']}); "
              f"{s['dashboards']} dashboards, {s['alerts']} alerts, {s['review_items']} review items")
        if "appd" in s:
            b = s["appd"]["buckets"]
            print(f"AppD health rules: {b['fully_handled']} fully handled, {b['needs_edit']} generated-needs-edit, "
                  f"{b['do_not_migrate']} do-not-migrate (covered by Davis), {b['manual']} manual "
                  f"(of {s['appd']['rules']})")
        print(f"Report: {args.out / 'migration-report.md'}")
        return 0

    if args.cmd == "appd-entities":
        base = args.inventory if (args.inventory / "inventory").is_dir() else args.inventory.parent
        inv = appd.load_extras_files(base, explicit=True)
        dt = json.loads(args.dt_entities.read_text(encoding="utf-8"))
        fresh = appd_match.match(inv.inventory, dt, args.auto_approve_high)
        result = merge(EntityMap.load(args.out), fresh) if args.out.exists() else fresh
        result.save(args.out)
        counts = {s: sum(r["status"] == s for r in result.rows) for s in ("approved", "suggested", "unmapped", "skip")}
        print(f"Wrote {len(result.rows)} rows to {args.out}: {counts}")
        return 0

    results = validate(args.out)
    failed = {k: v for k, v in results.items() if v}
    for k, errs in failed.items():
        for e in errs:
            print(f"FAIL {k}: {e}")
    print(f"{len(results) - len(failed)}/{len(results)} files valid")
    return 1 if failed else 0
