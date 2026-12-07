# Trial tenant results: Day 1 (3 November 2026)

Tenant: Dynatrace public trial `<trial-env-id>` (personal account, no organisation data). Monaco 2.31.0. Input: the standard demo build (`python -m dtmigrate run --source fixtures --out out/demo --sources grafana,appd,opsview`), which uses synthetic and public fixtures only.

## Result

**Dynatrace accepted the tool's output.** Every config the tool marked as ready was created in the tenant, and the configs it held back stayed out.

| Item | Generated | Marked ready | Created in tenant |
|---|---|---|---|
| Davis anomaly detectors (AppDynamics, Grafana, Opsview) | 27 | 22 | 22, all enabled |
| Ownership teams | 3 | 3 | 3 |
| Gen3 dashboards (documents) | 2 | 2 | 2 |
| **Total** | **32** | **27** | **27** |

- The 5 detectors held back (`skip: true`; 1 Grafana, 4 Opsview) are the ones the report sends for human review. That is by design.
- **Repeatable:** a second deploy completed with 0 errors and created no duplicates (still 22 detectors and 3 teams).
- **Server-side checks:** Davis detectors are validated by the tenant when they are created, including the analyser and its inputs. All 22 passed.

## Defects and gaps found (all fixed)

1. **Empty team description was rejected.** `builtin:ownership.teams` requires 1–500 characters. The tool now writes a default description (`dtmigrate/transform/__init__.py`). The offline validator did not catch this, so it is a known gap in offline checking.
2. **Platform token scopes were under-documented.** When a platform token is present, Monaco 2.31 sends settings through it as well as dashboards. Davis detectors can only be created that way: a classic token gets "request was not done using oAuth". The scopes needed, now listed in the generated `manifest.yaml`, are:
   - `app-engine:apps:run`
   - `document:documents:read`, `document:documents:write`, `document:documents:delete`
   - `settings:schemas:read`, `settings:objects:read`, `settings:objects:write`
   - `davis:analyzers:read`, `davis:analyzers:execute`

   With these, the classic API token is not needed for this output.

Tests after the fix: 1,183 passed, 5 expected failures.

## What Day 1 does not prove

- That the queries return the right **data**: the trial has no monitored hosts or Prometheus metrics yet. That is the Day 2 OpenTelemetry check.
- How the tool performs on **real** estate content: that needs a read-only sample from a real estate.
- That detectors fire correctly: there is no data to fire on.

## Clean-up

The trial expires on its own. To remove the migrated items sooner, delete detectors whose description starts "Migrated by dtmigrate", the three teams, and the two `[Migrated]` dashboards. Delete the `rosetta-poc*` tokens at the end of the trial.
