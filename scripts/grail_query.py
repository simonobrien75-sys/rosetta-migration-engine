"""Run a DQL query against a Dynatrace tenant (Grail query API) and print the records as JSON.

Credentials from the environment only: DT_APPS_URL (https://<env>.apps.dynatrace.com) and
DT_QUERY_TOKEN (platform token with storage:metrics:read and storage:buckets:read).

    python scripts/grail_query.py "fetch metric.series | limit 5"
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


def _call(url: str, token: str, body: dict | None = None) -> dict:
    if not url.startswith("https://"):
        raise ValueError("Dynatrace URL must be https")   # bandit B310: no file:// or custom schemes
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                                 method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:  # nosec B310 - https enforced above
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return {"error": e.code, "detail": e.read().decode(errors="replace")[:800]}


def query(dql: str, timeframe: str = "now()-2h") -> dict:
    base, token = os.environ["DT_APPS_URL"].rstrip("/"), os.environ["DT_QUERY_TOKEN"]
    q = f"{base}/platform/storage/query/v1"
    res = _call(f"{q}/query:execute", token, {"query": dql, "defaultTimeframeStart": timeframe,
                                               "requestTimeoutMilliseconds": 30000})
    while res.get("state") in ("RUNNING", "NOT_STARTED") and res.get("requestToken"):
        time.sleep(1)
        res = _call(f"{q}/query:poll?" + urllib.parse.urlencode({"request-token": res["requestToken"]}), token)
    return res


if __name__ == "__main__":
    out = query(sys.argv[1])
    print(json.dumps(out.get("result", {}).get("records", out), indent=1)[:int(sys.argv[2]) if len(sys.argv) > 2 else 4000])
