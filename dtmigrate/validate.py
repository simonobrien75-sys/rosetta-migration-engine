"""`validate`: minimal schema rules for a generated Monaco project (offline, no tenant needed)."""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import yamlio
from .layout import GRID, overlaps

TRANSFORMS = {"filter", "splitBy", "avg", "sum", "min", "max", "count", "value", "auto", "limit", "sort",
              "names", "fold", "merge", "parents", "percentile", "median", "rate", "timeshift", "default",
              "delta", "last", "lastReal", "rollup", "setUnit", "toUnit", "partition", "smooth", "filterBy"}
EVENT_TYPES = {"AVAILABILITY", "CUSTOM_ALERT", "CUSTOM_ANNOTATION", "CUSTOM_CONFIGURATION", "CUSTOM_DEPLOYMENT",
               "ERROR", "INFO", "MARKED_FOR_TERMINATION", "PERFORMANCE", "RESOURCE"}
DQL_COMMANDS = ("timeseries", "fetch", "data", "metrics")


def selector_errors(sel: str) -> list[str]:
    """Sanity check a metric selector: balanced quotes/parens, a metric key, known transformations."""
    if not sel or sel.count('"') % 2:
        return [f"unbalanced quotes in selector '{sel}'"]
    flat, depth = "", 0
    for ch in re.sub(r'"[^"]*"', '""', sel):
        depth += (ch == "(") - (ch == ")")
        if depth < 0:
            return [f"unbalanced parentheses in '{sel}'"]
        if depth == 0 and ch not in "()":
            flat += ch
    if depth:
        return [f"unbalanced parentheses in '{sel}'"]
    parts = flat.split(":")
    key_len = 2 if parts[0] in ("builtin", "ext", "calc", "func", "dsfm") else 1
    if not all(re.fullmatch(r"[A-Za-z0-9_.\-]+", p) for p in parts[:key_len]):
        return [f"bad metric key in '{sel}'"]
    bad = [p for p in parts[key_len:] if p not in TRANSFORMS]
    return [f"unknown transformation(s) {bad} in '{sel}'"] if bad else []


def render(template: str, name: str, params: dict) -> str:
    """Approximate Monaco's Go-template rendering for {{ .param }} references."""
    values = {**params, "name": name}

    def sub(m):
        v = values.get(m.group(1), "")
        return json.dumps(v) if isinstance(v, (int, float, bool)) else json.dumps(str(v))[1:-1]
    return re.sub(r"\{\{\s*\.(\w+)\s*\}\}", sub, template)


def check_classic(doc: dict) -> list[str]:
    errs = []
    meta = doc.get("dashboardMetadata") or {}
    if not meta.get("name") or not meta.get("owner"):
        errs.append("dashboardMetadata.name and .owner are required")
    rects = []
    for i, t in enumerate(doc.get("tiles", [])):
        b = t.get("bounds") or {}
        if not t.get("tileType") or set(b) != {"top", "left", "width", "height"}:
            errs.append(f"tile {i}: tileType and bounds(top,left,width,height) required")
            continue
        errs += [f"tile {i}: bounds.{k}={v} not a multiple of {GRID}" for k, v in b.items() if v % GRID]
        rects.append((i, (b["left"], b["top"], b["width"], b["height"])))
        for q in t.get("queries", []):
            errs += [f"tile {i}: {e}" for e in selector_errors(q.get("metricSelector", ""))]
    return errs + _overlap_errors(rects)


def check_gen3(doc: dict) -> list[str]:
    errs = [f"missing '{k}'" for k in ("version", "variables", "tiles", "layouts") if k not in doc]
    tiles, layouts = doc.get("tiles") or {}, doc.get("layouts") or {}
    if set(tiles) != set(layouts):
        errs.append("tile ids and layout ids differ")
    for k, t in tiles.items():
        if t.get("type") not in ("data", "markdown"):
            errs.append(f"tile {k}: type must be data or markdown")
        if t.get("type") == "data" and not str(t.get("query", "")).lstrip().startswith(DQL_COMMANDS):
            errs.append(f"tile {k}: DQL query must start with one of {DQL_COMMANDS}")
    rects = []
    for k, l in layouts.items():
        if l.get("x", -1) < 0 or l.get("w", 0) < 1 or l.get("h", 0) < 1 or l["x"] + l["w"] > 24:
            errs.append(f"layout {k}: outside the 24-column grid")
        rects.append((k, (l.get("x", 0), l.get("y", 0), l.get("w", 0), l.get("h", 0))))
    return errs + _overlap_errors(rects)


def check_metric_event(doc: dict) -> list[str]:
    errs = []
    qd, mp, et = doc.get("queryDefinition") or {}, doc.get("modelProperties") or {}, doc.get("eventTemplate") or {}
    if not doc.get("summary") or not isinstance(doc.get("enabled"), bool):
        errs.append("summary and enabled(bool) required")
    if qd.get("type") != "METRIC_SELECTOR":
        errs.append("queryDefinition.type must be METRIC_SELECTOR")
    errs += selector_errors(qd.get("metricSelector", ""))
    if mp.get("type") != "STATIC_THRESHOLD" or not isinstance(mp.get("threshold"), (int, float)):
        errs.append("modelProperties: STATIC_THRESHOLD with numeric threshold required")
    if mp.get("alertCondition") not in ("ABOVE", "BELOW"):
        errs.append("alertCondition must be ABOVE or BELOW")
    v, s, d = mp.get("violatingSamples", 0), mp.get("samples", 0), mp.get("dealertingSamples", 0)
    if not (1 <= v <= s <= 60 and 3 <= s and 1 <= d <= s):
        errs.append(f"sample settings invalid (violating={v}, samples={s}, dealerting={d})")
    if not et.get("title") or et.get("eventType") not in EVENT_TYPES:
        errs.append("eventTemplate.title and a valid eventType are required")
    return errs


DAVIS_EVENT_TYPES = {"AVAILABILITY_EVENT", "CUSTOM_ALERT", "CUSTOM_INFO", "ERROR_EVENT", "PERFORMANCE_EVENT",
                     "RESOURCE_CONTENTION_EVENT", "CUSTOM_ANNOTATION", "CUSTOM_CONFIGURATION", "CUSTOM_DEPLOYMENT"}


ANALYZER_MODEL = {
    "dt.statistics.ui.anomaly_detection.StaticThresholdAnomalyDetectionAnalyzer": "threshold",
    "dt.statistics.ui.anomaly_detection.AutoAdaptiveAnomalyDetectionAnalyzer": "numberOfSignalFluctuations",
    "dt.statistics.ui.anomaly_detection.SeasonalBaselineAnomalyDetectionAnalyzer": "tolerance",
}


def check_davis_detector(doc: dict) -> list[str]:
    errs = []
    if not doc.get("title") or not isinstance(doc.get("enabled"), bool):
        errs.append("title and enabled(bool) required")
    analyzer = doc.get("analyzer") or {}
    model = ANALYZER_MODEL.get(analyzer.get("name"))
    if not model:
        return errs + [f"analyzer.name must be one of {sorted(ANALYZER_MODEL)}"]
    inputs = {i.get("key"): i.get("value") for i in analyzer.get("input", [])}
    if any(not isinstance(v, str) for v in inputs.values()):
        errs.append("all analyzer input values must be strings")
    missing = {"query", model, "alertCondition", "violatingSamples", "slidingWindow", "dealertingSamples"} - set(inputs)
    if missing:
        return errs + [f"analyzer input missing {sorted(missing)}"]
    if not inputs["query"].lstrip().startswith("timeseries"):
        errs.append("detector query must be a DQL timeseries")
    if inputs["query"].count("(") != inputs["query"].count(")") or inputs["query"].count('"') % 2:
        errs.append("detector query has unbalanced parentheses or quotes")
    try:
        float(inputs[model])
        v, s, d = (int(inputs[k]) for k in ("violatingSamples", "slidingWindow", "dealertingSamples"))
        if not (1 <= v <= s <= 60 and 1 <= d <= s):
            errs.append(f"sample settings invalid (violating={v}, window={s}, dealerting={d})")
    except ValueError as e:
        errs.append(f"non-numeric analyzer input: {e}")
    if model != "threshold" and not 1 <= float(inputs[model] or 0) <= 10:
        errs.append(f"{model} out of range")
    if inputs["alertCondition"] not in ("ABOVE", "BELOW"):
        errs.append("alertCondition must be ABOVE or BELOW")
    props = {p.get("key"): p.get("value") for p in (doc.get("eventTemplate") or {}).get("properties", [])}
    if props.get("event.type") not in DAVIS_EVENT_TYPES or not props.get("event.name"):
        errs.append("eventTemplate needs event.name and a valid event.type")
    return errs


def check_workflow(doc: dict) -> list[str]:
    """Automation workflow (Monaco type automation/workflow). dtmigrate only writes disabled skeletons."""
    errs = [f"workflow needs '{k}'" for k in ("title", "tasks", "trigger") if not doc.get(k)]
    for name, task in (doc.get("tasks") or {}).items():
        if not task.get("action") or task.get("name") != name:
            errs.append(f"task {name}: action and a matching name required")
    et = (doc.get("trigger") or {}).get("eventTrigger") or {}
    if et.get("isActive") is not False:
        errs.append("generated workflow triggers must be inactive (phase 1)")
    if "@" in json.dumps(doc):
        errs.append("workflow contains an '@' (email address?); recipients must be parameters")
    return errs


def check_team(doc: dict) -> list[str]:
    return [f"team needs '{k}'" for k in ("name", "identifier", "responsibilities") if not doc.get(k)]


CHECKS = {"dashboards": check_classic, "documents": check_gen3, "metric-events": check_metric_event,
          "anomaly-detectors": check_davis_detector, "teams": check_team, "workflow": check_workflow}


def _overlap_errors(rects) -> list[str]:
    return [f"tiles {a} and {b} overlap" for n, (a, ra) in enumerate(rects)
            for b, rb in rects[n + 1:] if overlaps(ra, rb)]


def _load_meta(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    return json.loads(text) if path.suffix == ".json" else yamlio.load(text)


def _detector_from_meta(doc: dict) -> dict:
    """Turn Terraform alert metadata back into the settings shape check_davis_detector expects."""
    analyzer = doc.get("analyzer") or {}
    return {"title": doc.get("title"), "enabled": doc.get("enabled"),
            "analyzer": {"name": analyzer.get("name"),
                         "input": [{"key": k, "value": v} for k, v in (analyzer.get("input") or {}).items()]},
            "eventTemplate": {"properties": [{"key": k, "value": v} for k, v in (doc.get("event") or {}).items()]}}


def validate_terraform(tf_dir: Path) -> dict[str, list[str]]:
    """Check a <out>/terraform tree: the root files, every metadata file, and every dashboard content file."""
    tf_dir = Path(tf_dir)
    results: dict[str, list[str]] = {}
    for f in ("main.tf", "versions.tf", "modules/dynatrace-monitoring/main.tf"):
        results[f"terraform/{f}"] = [] if (tf_dir / f).is_file() else ["missing"]
    meta = tf_dir / "metadata"
    for path in sorted(meta.glob("*/*")):
        if path.suffix not in (".yaml", ".yml", ".json") or path.name.endswith(".dashboard.json"):
            continue
        key = "terraform/" + str(path.relative_to(tf_dir)).replace("\\", "/")
        try:
            doc = _load_meta(path)
        except (OSError, ValueError) as e:
            results[key] = [f"cannot parse: {e}"]
            continue
        errs = [f"missing '{k}'" for k in ("deploy", "key") if k not in doc]
        kind = path.parent.name
        if kind == "alerts":
            errs += check_davis_detector(_detector_from_meta(doc))
        elif kind == "teams":
            errs += check_team(doc)
        elif kind in ("dashboards", "classic-dashboards"):
            content = meta / str(doc.get("content_file", ""))
            if not doc.get("content_file") or not content.is_file():
                errs.append(f"content_file not found: {doc.get('content_file')}")
            else:
                try:
                    body = json.loads(content.read_text(encoding="utf-8"))
                    errs += (check_gen3 if kind == "dashboards" else check_classic)(body)
                except (OSError, json.JSONDecodeError) as e:
                    errs.append(f"content_file cannot parse: {e}")
        results[key] = errs
    return results


def validate(out_dir: Path) -> dict[str, list[str]]:
    """Validate a run's output: the Monaco project, the Terraform tree, or both, whichever are present."""
    out_dir = Path(out_dir)
    m, tf = out_dir / "manifest.yaml", out_dir / "terraform"
    if not m.exists() and not tf.is_dir():
        return {"manifest.yaml or terraform/": ["missing: no Monaco project or Terraform output found"]}
    results: dict[str, list[str]] = validate_terraform(tf) if tf.is_dir() else {}
    if not m.exists():
        return results
    man = yamlio.load(m.read_text(encoding="utf-8"))
    results["manifest.yaml"] = [f"missing '{k}'" for k in ("manifestVersion", "projects", "environmentGroups")
                                if k not in man]
    for cfg_path in sorted(out_dir.glob("*/*/config.yaml")):
        check = CHECKS.get(cfg_path.parent.name)
        for c in yamlio.load(cfg_path.read_text(encoding="utf-8"))["configs"]:
            tpl = cfg_path.parent / c["config"]["template"]
            key = str(tpl.relative_to(out_dir)).replace("\\", "/")
            try:
                doc = json.loads(render(tpl.read_text(encoding="utf-8"), c["config"]["name"],
                                        c["config"].get("parameters") or {}))
                results[key] = check(doc) if check else []
            except (OSError, json.JSONDecodeError) as e:
                results[key] = [f"cannot render/parse: {e}"]
    return results
