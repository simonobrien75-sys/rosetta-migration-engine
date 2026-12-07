"""AppD -> Dynatrace entity map (rosetta/appd_entity_map.csv; docs/appd-workstream.md §4.2).

One row per (AppD entity, Dynatrace entity type). Only `approved` rows scope deployable detectors;
`suggested` rows still scope the query but the detector is written with `skip: true`; `unmapped`/`skip`
rows (or no row) never scope anything, and the rule is flagged for review instead of being generated
unscoped.
"""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
from pathlib import Path

COLUMNS = ["appd_application", "appd_kind", "appd_tier", "appd_name", "dt_entity_type", "dt_entity_id",
           "dt_entity_name", "dt_endpoint", "dql_filter", "confidence", "score", "method", "status", "owner", "notes"]
USABLE = {"approved", "suggested"}


@dataclass
class EntityMap:
    rows: list[dict] = field(default_factory=list)
    source: str = ""            # file path, "auto-matched", or ""

    @classmethod
    def load(cls, path: Path | str) -> "EntityMap":
        with open(path, newline="", encoding="utf-8") as f:
            rows = [{c: (r.get(c) or "").strip() for c in COLUMNS} for r in csv.DictReader(f)]
        return cls(rows, str(path))

    def save(self, path: Path | str) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=COLUMNS)
            w.writeheader()
            for r in self.rows:
                w.writerow({c: r.get(c, "") for c in COLUMNS})

    def find(self, kind: str, name: str, app: str = "", tier: str = "", dt_type: str | None = None) -> list[dict]:
        """Rows for one AppD entity. Application and tier are matched when both sides give them."""
        out = []
        for r in self.rows:
            if r["appd_kind"] != kind or r["appd_name"].lower() != (name or "").lower():
                continue
            if app and r["appd_application"] and r["appd_application"] != app:
                continue
            if tier and r["appd_tier"] and r["appd_tier"].lower() != tier.lower():
                continue
            if dt_type is not None and r["dt_entity_type"] != dt_type:
                continue
            out.append(r)
        return out

    def best(self, kind: str, name: str, app: str = "", tier: str = "", dt_type: str | None = None) -> dict | None:
        """The usable row (approved before suggested), or None if unmapped/skip/absent."""
        rows = [r for r in self.find(kind, name, app, tier, dt_type) if r["status"] in USABLE
                and (r["dt_entity_id"] or (r["dt_entity_type"] == "tag" and r["dt_entity_name"]))]
        rows.sort(key=lambda r: r["status"] != "approved")
        return rows[0] if rows else None

    def tiers(self, app: str = "") -> list[str]:
        return sorted({r["appd_name"] for r in self.rows if r["appd_kind"] == "tier"
                       and (not app or not r["appd_application"] or r["appd_application"] == app)})


def merge(existing: EntityMap, fresh: EntityMap) -> EntityMap:
    """Idempotent merge (§4.3 step 9): rows a human approved, or wrote by hand, are never overwritten."""
    key = lambda r: (r["appd_application"], r["appd_kind"], r["appd_tier"].lower(), r["appd_name"].lower(),  # noqa: E731
                     r["dt_entity_type"])
    ident = lambda r: key(r)[:4]  # noqa: E731
    keep = [r for r in existing.rows if r["status"] == "approved" or r["method"] == "manual"]
    kept_keys, kept_ids = {key(r) for r in keep}, {ident(r) for r in keep}
    rows = list(keep) + [r for r in fresh.rows if key(r) not in kept_keys
                         and not (ident(r) in kept_ids and (r["status"] in ("unmapped", "skip") or not r["dt_entity_type"]))]
    return EntityMap(rows, existing.source or fresh.source)
