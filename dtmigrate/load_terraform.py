"""Terraform output: metadata-driven, for teams that manage Dynatrace with Terraform.

Writes, next to the Monaco project:
  terraform/metadata/alerts/<id>.yaml       Davis anomaly detectors
  terraform/metadata/dashboards/<id>.yaml   Gen3 dashboards (content in dashboards/<id>.json)
  terraform/metadata/classic-dashboards/<id>.yaml   classic dashboards, for teams that still need them
  terraform/metadata/teams/<id>.yaml        ownership teams
  terraform/modules/dynatrace-monitoring/   one reusable module that reads every YAML file
  terraform/main.tf, versions.tf            root configuration (provider dynatrace-oss/dynatrace)

The YAML files are the source of truth: new dashboards and alerts can be added by hand in the same
format without touching any Terraform. Items the tool holds back (Monaco `skip: true`) are written
with `deploy: false`, so they are visible for review but not created.

The format is our own, designed from the public provider schema (registry.terraform.io/providers/
dynatrace-oss/dynatrace). Outputs Terraform cannot express here (classic dashboards, legacy metric events,
workflows) are listed in terraform/NOT-CONVERTED.md and remain available through Monaco.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import yamlio
from .transform import Output

MODULE_SRC = Path(__file__).resolve().parent.parent / "deploy" / "terraform" / "modules" / "dynatrace-monitoring"
PROVIDER_VERSION = "~> 1.107"
_PARAM = re.compile(r"\{\{ \.([A-Za-z_]\w*) \}\}")


def _resolve(value, params: dict):
    """Substitute Monaco parameters: "@@x@@" -> raw value, "{{ .x }}" inside text -> str(value)."""
    if isinstance(value, dict):
        return {k: _resolve(v, params) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve(v, params) for v in value]
    if isinstance(value, str):
        m = re.fullmatch(r"@@(\w+)@@", value)
        if m:
            return params.get(m.group(1))
        return _PARAM.sub(lambda m: _text(params.get(m.group(1), m.group(0))), value)
    return value


def _text(v) -> str:
    """Plain numbers for people editing the YAML: 1500000.0 -> "1500000", 0.25 -> "0.25"."""
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() else format(v, ".15g")
    return str(v)


def _kind(o: Output) -> str | None:
    t = o.monaco_type
    if "settings" in t:
        return {"builtin:davis.anomaly-detectors": "alert", "builtin:ownership.teams": "team"}.get(t["settings"].get("schema"))
    if "document" in t and t["document"].get("kind") == "dashboard":
        return "dashboard"
    if t.get("api") == "dashboard":
        return "classic"
    return None


def _alert(o: Output, body: dict) -> dict:
    ex = body.get("executionSettings") or {}
    meta = {
        "deploy": not o.skip,
        "title": body.get("title") or o.name,
        "description": body.get("description", ""),
        "enabled": bool(body.get("enabled", True)) and not o.skip,
        "source": body.get("source", "dtmigrate"),
        "analyzer": {"name": body["analyzer"]["name"],
                     "input": {i["key"]: _text(i["value"]) for i in body["analyzer"].get("input", [])}},
        "event": {p["key"]: _text(p["value"]) for p in (body.get("eventTemplate") or {}).get("properties", [])},
        "execution": {k: v for k, v in (("actor", ex.get("actor")), ("query_offset", ex.get("queryOffset")),
                                        ("delay", ex.get("delay"))) if v is not None},
    }
    return meta


def _team(o: Output, body: dict) -> dict:
    r = body.get("responsibilities") or {}
    return {
        "deploy": not o.skip,
        "name": body.get("name") or o.name,
        "identifier": body["identifier"],
        "description": body.get("description", ""),
        "responsibilities": {"development": bool(r.get("development")), "infrastructure": bool(r.get("infrastructure")),
                             "line_of_business": bool(r.get("lineOfBusiness")), "operations": bool(r.get("operations")),
                             "security": bool(r.get("security"))},
        "contacts": [{"integration_type": c.get("integrationType", "EMAIL"), "email": c.get("email", "")}
                     for c in body.get("contactDetails", [])],
    }


LEVELS = ("critical", "warning", "info", "error")


def stable_key(o: Output, kind: str, body: dict) -> str:
    """Terraform resource key from the source system's permanent ID, not the title:
    renaming a dashboard or rule in Grafana must update the resource in place, not destroy and recreate it."""
    from .transform import slug
    if kind in ("dashboard", "classic") and o.parameters.get("source"):
        return slug(str(o.parameters["source"]).replace(":", "-")) + ("-classic" if kind == "classic" else "")
    if kind == "alert":
        props = {p.get("key"): p.get("value") for p in (body.get("eventTemplate") or {}).get("properties", [])}
        src = props.get("migration.source")
        if src:
            level = o.config_id.rsplit("-", 1)[-1]
            return slug(str(src).replace(":", "-")) + (f"-{level}" if level in LEVELS else "")
    if kind == "team" and body.get("identifier"):
        return slug(str(body["identifier"]))
    return o.config_id


def write(outputs: list[Output], out_dir: Path, metadata_format: str = "yaml") -> list[Path]:
    """Write the Terraform tree under out_dir/terraform. metadata_format: yaml (default) or json."""
    ext = "json" if metadata_format == "json" else "yaml"
    root = out_dir / "terraform"
    meta = root / "metadata"
    written, skipped, seen = [], [], set()
    for o in outputs:
        kind = _kind(o)
        if kind is None:
            skipped.append(o)
            continue
        params = {"name": o.name, **o.parameters}
        body = _resolve(o.template, params)
        base = stable_key(o, kind, body)
        key, n = f"{kind}:{base}", 2
        while key in seen:
            key, n = f"{kind}:{base}-{n}", n + 1
        seen.add(key)
        cid = key.split(":", 1)[1]
        if kind == "alert":
            doc = _alert(o, body)
            path = meta / "alerts" / f"{cid}.{ext}"
        elif kind == "team":
            doc = _team(o, body)
            path = meta / "teams" / f"{cid}.{ext}"
        elif kind == "classic":
            content = meta / "classic-dashboards" / f"{cid}.dashboard.json"
            content.parent.mkdir(parents=True, exist_ok=True)
            content.write_text(json.dumps(body, indent=2, ensure_ascii=False), encoding="utf-8")
            written.append(content)
            doc = {"deploy": not o.skip, "name": o.name, "content_file": f"classic-dashboards/{cid}.dashboard.json"}
            path = meta / "classic-dashboards" / f"{cid}.{ext}"
        else:
            content = meta / "dashboards" / f"{cid}.dashboard.json"
            content.parent.mkdir(parents=True, exist_ok=True)
            content.write_text(json.dumps(body, indent=2, ensure_ascii=False), encoding="utf-8")
            written.append(content)
            doc = {"deploy": not o.skip, "name": o.name, "content_file": f"dashboards/{cid}.dashboard.json"}
            path = meta / "dashboards" / f"{cid}.{ext}"
        doc["origin"] = o.parameters.get("source") or o.project
        doc["key"] = cid      # stable: from the source ID, so a rename in the source tool updates in place
        path.parent.mkdir(parents=True, exist_ok=True)
        note = f"Generated by dtmigrate from {o.project}. Edit freely; Terraform reads this file."
        if ext == "json":   # JSON has no comments, so the provenance note is a field
            text = json.dumps({"_note": note, **doc}, indent=2, ensure_ascii=False) + "\n"
        else:
            text = f"# {note}\n" + yamlio.dump(doc)
        path.write_text(text, encoding="utf-8")
        written.append(path)

    mod = root / "modules" / "dynatrace-monitoring"
    mod.mkdir(parents=True, exist_ok=True)
    for f in sorted(MODULE_SRC.glob("*.tf")):
        (mod / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
        written.append(mod / f.name)
    (root / "versions.tf").write_text(VERSIONS_TF, encoding="utf-8")
    (root / "main.tf").write_text(MAIN_TF, encoding="utf-8")
    (root / "backend.tf.example").write_text(BACKEND_EXAMPLE, encoding="utf-8")
    written += [root / "versions.tf", root / "main.tf", root / "backend.tf.example"]
    if skipped:
        lines = ["# Not converted to Terraform", "",
                 "These outputs have no Terraform equivalent in this module; deploy them with the Monaco project.", ""]
        lines += [f"- `{o.project}/{o.folder}/{o.config_id}` ({o.name})" for o in skipped]
        (root / "NOT-CONVERTED.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return written


VERSIONS_TF = f'''terraform {{
  required_version = ">= 1.5"
  required_providers {{
    dynatrace = {{
      source  = "dynatrace-oss/dynatrace"
      version = "{PROVIDER_VERSION}"
    }}
  }}
}}
'''

MAIN_TF = '''# Generated by dtmigrate. Credentials come from the environment, never from files:
#   DYNATRACE_ENV_URL         https://<env-id>.apps.dynatrace.com
#   DYNATRACE_PLATFORM_TOKEN  platform token (documents, settings and Davis analyser scopes; see the Monaco manifest)
provider "dynatrace" {}

module "monitoring" {
  source       = "./modules/dynatrace-monitoring"
  metadata_dir = "${path.root}/metadata"
}

output "dashboards" { value = module.monitoring.dashboard_ids }
output "alerts" { value = module.monitoring.alert_ids }
output "teams" { value = module.monitoring.team_ids }
output "classic_dashboards" { value = module.monitoring.classic_dashboard_ids }
'''

BACKEND_EXAMPLE = '''# Central Terraform state (recommended: dashboards and alerts are shared configuration, like tagging).
# Without a backend block Terraform keeps state locally, which suits one-off or per-host work only.
#
# To use central state: copy this file to backend.tf, keep ONE of the blocks below, and supply the
# real values at init time so nothing organisation-specific is committed:
#   terraform init -backend-config=backend.hcl
#
# terraform {
#   backend "azurerm" {}   # backend.hcl: resource_group_name, storage_account_name, container_name, key
# }
#
# terraform {
#   backend "s3" {}        # backend.hcl: bucket, key, region (and dynamodb_table or use_lockfile for locking)
# }
#
# Use a separate state key per estate or team (for example key = "dynatrace/<team>/monitoring.tfstate"),
# so one team's apply cannot change another team's resources.
'''
