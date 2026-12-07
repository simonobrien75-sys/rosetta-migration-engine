"""Stand-in Prometheus exporter for the trial-tenant OpenTelemetry check (Day 2).

Serves every metric name in fixtures/otel/catalogue-default.json (the names our Grafana
dashboards use) in Prometheus text format, with the labels the dashboards rely on and
synthetic values. Counters increase over time so `cumulativetodelta` has work to do.
No real host data is exposed. Listens on 127.0.0.1 only.

    python scripts/fake_exporter.py [--port 9100]
"""
from __future__ import annotations

import argparse
import json
import random
import zlib
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CATALOGUE = ROOT / "fixtures" / "otel" / "catalogue-default.json"
SKIP_DIMS = {"service", "service.name", "service.instance.id"}   # come from job/instance, not labels
VALUES = {"cpu": ["0", "1"], "mode": ["idle", "user", "system", "iowait"], "device": ["sda", "eth0"],
          "mountpoint": ["/", "/var"], "fstype": ["ext4"]}
START = time.time()
DETERMINISTIC = True   # --noisy restores random gauges


def _series(metric: dict) -> list[dict[str, str]]:
    dims = [d for d in metric.get("dimensions", []) if d not in SKIP_DIMS and d.replace("_", "").isalnum()]
    rows: list[dict[str, str]] = [{}]
    for d in dims:
        vals = VALUES.get(d, ["a"])
        rows = [dict(r, **{d: v}) for r in rows for v in vals][:8]   # cap cardinality
    return rows


def render(metrics: list[dict]) -> str:
    elapsed = time.time() - START
    out = []
    for m in metrics:
        name, kind = m["metric.key"], m.get("type", "gauge")
        kind = "counter" if kind == "counter" else "gauge"
        out.append(f"# HELP {name} synthetic stand-in for the Day 2 trial check")
        out.append(f"# TYPE {name} {kind}")
        for i, labels in enumerate(_series(m)):
            lbl = ",".join(f'{k}="{v}"' for k, v in labels.items())
            if kind == "counter":
                value = elapsed * (1 + i)
            elif DETERMINISTIC:   # fixed, distinct per metric and series, so a reference engine can be compared exactly
                value = 10 + zlib.crc32(name.encode()) % 90 + 7 * i
            else:
                value = round(50 + random.uniform(-5, 5), 3)
            out.append(f"{name}{{{lbl}}} {value}" if lbl else f"{name} {value}")
    out += _stress(elapsed)
    return "\n".join(out) + "\n"


BUCKETS = [0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10]


def _stress(elapsed: float) -> list[str]:
    """Histogram + summary series used by the stress corpus (fixtures/stress)."""
    h = "http_server_request_duration_seconds"
    out = [f"# HELP {h} synthetic latency histogram", f"# TYPE {h} histogram"]
    for method in ("GET", "POST"):
        for route in ("/api/orders", "/api/pay"):
            for status in ("200", "500"):
                rate = (10 if status == "200" else 1) * (2 if method == "GET" else 1)
                lbl = f'method="{method}",route="{route}",status="{status}"'
                total = elapsed * rate
                for b in BUCKETS:   # ~ half of requests under 0.25s, all under 10s
                    frac = min(1.0, b / 0.5) if b < 0.5 else min(1.0, 0.5 + 0.5 * (b - 0.5) / 2)
                    out.append(f'{h}_bucket{{{lbl},le="{b}"}} {total * frac}')
                out.append(f'{h}_bucket{{{lbl},le="+Inf"}} {total}')
                out.append(f"{h}_sum{{{lbl}}} {total * 0.3}")
                out.append(f"{h}_count{{{lbl}}} {total}")
    out += ["# HELP rpc_duration_seconds synthetic summary", "# TYPE rpc_duration_seconds summary"]
    for q in ("0.5", "0.9", "0.99"):
        out.append(f'rpc_duration_seconds{{quantile="{q}"}} {float(q) * 2}')
    out += [f"rpc_duration_seconds_sum {elapsed}", f"rpc_duration_seconds_count {elapsed * 5}"]
    return out


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=9100)
    p.add_argument("--noisy", action="store_true", help="random gauge values instead of fixed ones")
    args = p.parse_args()
    global DETERMINISTIC
    DETERMINISTIC = not args.noisy
    metrics = json.loads(CATALOGUE.read_text(encoding="utf-8"))

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = render(metrics).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):  # quiet
            pass

    print(f"serving {len(metrics)} metrics on http://127.0.0.1:{args.port}/metrics")
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
