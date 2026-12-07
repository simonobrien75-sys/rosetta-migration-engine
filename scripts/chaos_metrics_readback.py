"""Read back the metrics chaos run (out/chaos/timeline.json): per-minute counter rate and `up`.

Expected steady state: sum(node_cpu_seconds_total, rate:1s) = 36/s (8 series with rates 1..8).
Env: DT_APPS_URL, DT_QUERY_TOKEN.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import grail_query as g  # noqa: E402

tl = json.loads(Path("out/chaos/timeline.json").read_text(encoding="utf-8-sig"))
ts = {k: datetime.fromisoformat(v[:26].rstrip("Z")) for k, v in tl.items()}
start, end = ts["start"] - timedelta(minutes=1), ts["end"] + timedelta(minutes=2)
frame = f'from:"{start:%Y-%m-%dT%H:%M:00Z}", to:"{end:%Y-%m-%dT%H:%M:00Z}"'


def series(dql: str) -> tuple[datetime, list]:
    r = g.query(dql, "now()-2h")
    rec = r["result"]["records"][0]
    t0 = datetime.fromisoformat(rec["timeframe"]["start"][:19])
    vals = next(v for k, v in rec.items() if isinstance(v, list))
    return t0, vals


t0, rate = series(f"timeseries r=sum(node_cpu_seconds_total, rate:1s), interval:1m, {frame}")
_, up = series(f"timeseries u=min(up), interval:1m, {frame}")
events = {v.replace(microsecond=0, second=0): k for k, v in ts.items()}
neg = [v for v in rate if v is not None and v < 0]
print("minute  rate/s  up   event")
for i, (r, u) in enumerate(zip(rate, up)):
    m = t0 + timedelta(minutes=i)
    print(f"{m:%H:%M}  {'' if r is None else round(r, 1):>6}  {'' if u is None else u:>3}  {events.get(m, '')}")
vals = [v for v in rate if v is not None]
print(f"negative rates: {len(neg)}; max {max(vals):.1f}/s vs steady 36/s; gaps (no value): {sum(1 for v in rate if v is None)}")
