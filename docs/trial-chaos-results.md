# Chaos tests on the trial tenant (3 November 2026)

Tenant `<trial-env-id>`, Monaco 2.31.0, otelcol-contrib 0.164.0, demo output and stand-in exporter as on Day 1 and Day 2. Each test had a prediction written down before it ran. Scripts: `scripts/chaos_tenant.py` and `scripts/chaos_metrics_readback.py`.

## Deployment chaos

| Test | Prediction | Result |
|---|---|---|
| **Drift:** in the tenant, disable 1 detector, delete 1 detector and delete 1 team, then redeploy | Redeploy restores all of them | **Passed.** Back to 22 detectors, 22 enabled and 3 teams, with 0 errors. |
| **Rollback:** `monaco generate deletefile` then `monaco delete` | Everything migrated is removed | **Passed.** 0 detectors, 0 teams and 0 migrated dashboards. |
| **Interrupted deploy:** kill Monaco 3 seconds in, then re-run | Partial state, and the re-run converges with no duplicates | **Settings passed:** 22 detectors and 3 teams, no duplicates. **Dashboards failed:** see finding 1. |
| **Poisoned batch:** one live detector with invalid DQL | Tenant rejects it clearly; the rest still apply; the good version is not overwritten | **Passed.** HTTP 400 "Input is invalid", 24 others applied, live rule unchanged, Monaco exit code 1, so a pipeline stops. The offline validator also flagged the file (30 of 31 valid). |

## Metrics chaos (OpenTelemetry path)

The test ran a steady counter rate of 36/s through the Collector, with 15-second scrapes. Per-minute read-back from Grail:

| Minute | Rate/s | `up` | Event |
|---|---|---|---|
| 11:28 | 36.0 | 1 | Exporter restarted, so its counters reset to 0 |
| 11:29 | 27.0 | 1 | Recovery: the first delta after a reset is dropped |
| 11:30 | 9.0 | 0 | Exporter stopped for 70 s |
| 11:31 | 18.0 | 0 | Exporter back |
| 11:32 | 9.0 | 1 | Collector killed for 60 s |
| 11:33 | 9.0 | 1 | Collector restarted |
| 11:34 | 27.0 | 1 | Recovering |

- **No negative rates and no false spikes**, even when counters reset. `cumulativetodelta` handles resets by dropping the first point, so the data under-counts briefly rather than spiking.
- **Exporter outage shows as `up = 0`.** An availability alert on `up` would work.
- **Collector outage is a permanent gap.** Prometheus-style pull has no backfill. If gaps matter, the organisation needs Collector redundancy or a persistent queue.

## Findings

1. **Rolled-back dashboards block redeploys.** `monaco delete` moves Gen3 dashboards to the Dynatrace trash. Their IDs stay reserved, so the next deploy fails with HTTP 409 "id already exists" until they are restored or the trash is emptied. Settings are not affected.
   - Runbook: after a rollback, restore from trash (Dashboards → Trash), or empty the trash before redeploying.
   - Automation needs the platform scopes `document:trash:read` and `document:trash:restore`.
2. **A UTF-8 byte-order mark breaks Monaco.** A JSON template saved with a BOM is rejected ("invalid character '﻿'"). Windows PowerShell 5 `Set-Content -Encoding utf8` and some editors add one. The tool writes files without a BOM. People editing by hand should use an editor that saves UTF-8 without a BOM. The offline validator could be extended to flag this.
3. **The offline validator and the tenant agree on broken DQL.** A syntax error is caught both before and at deploy time.

## Not tested

- A Dynatrace-side outage, with the Collector retry queue under network loss. It needs firewall changes on the PC, so it was left out.
- Token expiry partway through a deploy.
- Very high label cardinality.
