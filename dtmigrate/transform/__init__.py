"""Transform the internal model into Dynatrace configuration objects."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

REVIEW_TAG = "Requires_Manual_Review"


@dataclass
class Output:
    """One Monaco config: a template plus its config.yaml entry."""
    project: str            # grafana | appd | opsview
    folder: str             # dashboards | documents | metric-events
    config_id: str
    name: str
    template: dict
    monaco_type: dict
    parameters: dict = field(default_factory=dict)
    skip: bool = False
    report: dict = field(default_factory=dict)

    @property
    def template_file(self) -> str:
        return f"{self.config_id}.json"

    def template_text(self) -> str:
        """JSON with "@@param@@" placeholders turned into unquoted Monaco {{ .param }} references."""
        text = json.dumps(self.template, indent=2, ensure_ascii=False)
        # Source text (titles, descriptions) is data: "{{" in it must not reach Monaco's Go-template engine
        # (security assessment 2026-11-03). Only the tool's own plain parameter references `{{ .name }}` stay
        # live; any other "{{" (functions, `end`, pipelines) is written as {{`{{`}}, which renders a literal "{{".
        text = re.sub(r"\{\{(?! \.[A-Za-z_]\w* \}\})", "{{`{{`}}", text)
        return re.sub(r'"@@(\w+)@@"', r"{{ .\1 }}", text)


class Ownership:
    """Team ownership from config/ownership.json. Emitted as dt.owner tags/properties and,
    optionally, builtin:ownership.teams objects. Management zones are legacy and only
    emitted when explicitly requested (use_management_zones)."""

    def __init__(self, path: Path | str | None, use_management_zones: bool = False):
        self.cfg = json.loads(Path(path).read_text(encoding="utf-8")) if path and Path(path).exists() else {}
        self.use_mz = use_management_zones

    def owner(self, source: str, folder: str = "") -> str:
        return (self.cfg.get("folder_owners", {}).get(folder)
                or self.cfg.get("owners", {}).get(source)
                or self.cfg.get("default_owner", "unassigned"))

    def management_zone(self, owner: str) -> str:
        return self.cfg.get("management_zones", {}).get(owner, "") if self.use_mz else ""

    def team_outputs(self, owners: set[str]) -> list["Output"]:
        """builtin:ownership.teams settings objects, one per owning team (written to project 'ownership')."""
        teams = self.cfg.get("teams", {})
        outs = []
        for owner in sorted(owners):
            t = teams.get(owner, {})
            template = {"name": "{{ .name }}", "identifier": owner, "description": (t.get("description") or f"Team migrated by dtmigrate: {t.get('name', owner)}")[:500],  # tenant rejects empty (1-500 chars)
                        "responsibilities": {k: k in t.get("responsibilities", ["operations"]) for k in
                                             ("development", "security", "operations", "infrastructure", "lineOfBusiness")},
                        "contactDetails": [{"integrationType": "EMAIL", "email": t["email"]}] if t.get("email") else [],
                        "links": [], "additionalInformation": [], "supplementaryIdentifiers": []}
            outs.append(Output("ownership", "teams", slug(owner), t.get("name", owner), template,
                               {"settings": {"schema": "builtin:ownership.teams", "scope": "environment"}}))
        return outs


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "item"
