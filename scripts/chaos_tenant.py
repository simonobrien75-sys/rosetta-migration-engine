"""Chaos helpers for the trial tenant: snapshot migrated objects and tamper with them.

    python scripts/chaos_tenant.py snapshot
    python scripts/chaos_tenant.py drift      # disable 1 detector, delete 1 detector, delete 1 team, edit 1 dashboard name
Env: DT_APPS_URL, DT_PLATFORM_TOKEN (settings + documents scopes).
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE = os.environ["DT_APPS_URL"].rstrip("/")
TOKEN = os.environ["DT_PLATFORM_TOKEN"]
SET = f"{BASE}/platform/classic/environment-api/v2/settings/objects"
DOC = f"{BASE}/platform/document/v1/documents"


def call(method: str, url: str, body=None, ctype="application/json"):
    if not url.startswith("https://"):
        raise ValueError("Dynatrace URL must be https")   # bandit B310
    data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": ctype})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:  # nosec B310 - https enforced above
            raw = r.read()
            return r.status, (json.loads(raw) if raw and raw[:1] in b"{[" else raw)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")[:500]


def objects(schema: str) -> list[dict]:
    q = urllib.parse.urlencode({"schemaIds": schema, "fields": "objectId,value,externalId", "pageSize": 500})
    return call("GET", f"{SET}?{q}")[1].get("items", [])


def migrated_docs() -> list[dict]:
    q = urllib.parse.urlencode({"filter": "type == 'dashboard'", "page-size": 500})
    return [d for d in call("GET", f"{DOC}?{q}")[1].get("documents", []) if d["id"].startswith("monaco-")]


def snapshot() -> dict:
    det = objects("builtin:davis.anomaly-detectors")
    return {"detectors": len(det), "enabled": sum(1 for d in det if d["value"].get("enabled")),
            "teams": len(objects("builtin:ownership.teams")),
            "dashboards": sorted(d["name"] for d in migrated_docs())}


def drift() -> None:
    det = objects("builtin:davis.anomaly-detectors")
    a, b = det[0], det[1]
    v = dict(a["value"], enabled=False)
    print("disable detector:", a["value"]["title"], call("PUT", f"{SET}/{a['objectId']}", {"value": v})[0])
    print("delete detector:", b["value"]["title"], call("DELETE", f"{SET}/{b['objectId']}")[0])
    t = objects("builtin:ownership.teams")[0]
    print("delete team:", t["value"]["name"], call("DELETE", f"{SET}/{t['objectId']}")[0])
    d = migrated_docs()[0]
    meta = call("GET", f"{DOC}/{d['id']}/metadata")[1]
    body = urllib.parse.urlencode({"name": d["name"] + " (TAMPERED)"}).encode()
    st = call("PATCH", f"{DOC}/{d['id']}/metadata?optimistic-locking-version={meta['version']}", body,
              "application/x-www-form-urlencoded")[0]
    print("rename dashboard:", d["name"], st)


if __name__ == "__main__":
    if sys.argv[1] == "drift":
        drift()
    print(json.dumps(snapshot()))
