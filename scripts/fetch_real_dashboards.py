"""Download the 18 public Grafana community dashboards used as test evidence.

They are not stored in this repository because each belongs to its author on grafana.com.
This script fetches each one by its grafana.com ID into fixtures/real/, then compares it with the
SHA-256 recorded in fixtures/real/MANIFEST.json when the evidence was measured (2 November 2026).

A dashboard whose author has published a new revision since then will not match. It still works
as test data, but the figures in docs/evidence-*.md were measured on the recorded version.

Usage: python scripts/fetch_real_dashboards.py [--force]
"""
from __future__ import annotations

import hashlib
import json
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "fixtures" / "real" / "MANIFEST.json"
MEASURED_ON = "2026-11-02"   # the date the evidence was measured; tests check this value
URL = "https://grafana.com/api/dashboards/{id}/revisions/latest/download"


def fetch(entry: dict, opener=urllib.request.urlopen) -> bytes:
    req = urllib.request.Request(URL.format(id=int(entry["gnetId"])), headers={"User-Agent": "rosetta-migration-engine"})
    with opener(req, timeout=60) as resp:
        return resp.read()


def stamp_provenance(path: Path, entry: dict) -> None:
    """Record where a downloaded dashboard came from, as the evidence tests expect."""
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["_dtmigrate_fixture_source"] = {
        "id": int(entry["gnetId"]),
        "title": entry["title"],
        "url": URL.format(id=int(entry["gnetId"])),
        "downloaded": MEASURED_ON,
    }
    path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main(argv: list[str], opener=urllib.request.urlopen) -> int:
    force = "--force" in argv
    entries = json.loads(MANIFEST.read_text(encoding="utf-8"))
    matched, changed, failed = 0, [], []
    for e in entries:
        path = ROOT / e["file"]
        if path.exists() and not force:
            data = path.read_bytes()
        else:
            try:
                data = fetch(e, opener)
                json.loads(data)                       # must be a dashboard, not an error page
            except Exception as exc:                   # network, HTTP or JSON error: report and carry on
                failed.append(f"{e['file']} ({exc})")
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            stamp_provenance(path, e)
        if hashlib.sha256(data).hexdigest() == e["sha256"]:
            matched += 1
        else:
            changed.append(e["file"])
    print(f"{matched}/{len(entries)} dashboards match the measured versions.")
    for f in changed:
        print(f"CHANGED  {f}: a newer revision than the one measured; results may differ slightly.")
    for f in failed:
        print(f"FAILED   {f}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
