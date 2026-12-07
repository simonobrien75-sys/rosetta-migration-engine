# User guide: migrating to Dynatrace with Rosetta

**Purpose:** how to convert a read-only sample from Grafana and AppDynamics (Opsview optional), deploy the result to a **non-production** Dynatrace tenant with Terraform, and measure what it saves before going further.

**Ground rules**
- Source systems are only ever **read**. The tool refuses anything except reads and logins.
- Credentials go in **environment variables only**. They never go in files, tickets or chat.
- Nothing is applied to any tenant without a **reviewed `terraform plan`**.
- Decide your own success criteria (conversion floor, review-time ceiling, alerts firing) **before the first run**.

Commands below use PowerShell; on Linux or macOS use `export NAME=value` instead of `$env:NAME = "value"`.

---

## Step 0: set up the machine

1. **Get the code:** clone this repository, or download a tagged release.
2. **Install:**
   - Python 3.12 or later. The engine uses only the standard library; PyYAML is optional, and pytest is needed for the tests.
   - Terraform 1.17 or later, from HashiCorp with its checksum verified.
   - Optional: Monaco (if Monaco output is wanted) and Prometheus (for the value check in step 7).
3. **Run the tests,** after fetching the public Grafana dashboards the evidence tests use:
   ```powershell
   python scripts/fetch_real_dashboards.py
   python -m pytest -q
   ```
   Expect no failures; 5 known gaps show as `xfailed`. The Terraform validate test is skipped unless Terraform is in `tools/terraform`. Without the dashboards, the tests that need them are skipped with a message saying so.
4. **Try the demo,** which needs no access to anything:
   ```powershell
   python -m dtmigrate run --source fixtures --out out/demo --output terraform
   ```
   It should write `out/demo/terraform/` and `out/demo/migration-report.md`. Terraform is the default output; `--output terraform` is shown in the commands here only to make that explicit. Add `--output both` if a Monaco project is also wanted.
5. **Check the output offline:** `python -m dtmigrate validate out/demo` should end with `35/35 files valid`.

---

## Step 1: give the tool read-only access

Use a read-only identity for each source tool, set in the PowerShell session you will run from. It disappears when the window closes.

```powershell
$env:GRAFANA_URL = "https://grafana.<internal>"      ; $env:GRAFANA_TOKEN = "<service-account token, Viewer role>"
$env:APPD_URL = "https://<controller>"               ; $env:APPD_CLIENT_ID = "<api-client>@<account>" ; $env:APPD_CLIENT_SECRET = "<secret>"
$env:OPSVIEW_URL = "https://opsview.<internal>"      ; $env:OPSVIEW_USERNAME = "<read-only user>"      ; $env:OPSVIEW_PASSWORD = "<password>"
```

Optional settings:
- `APPD_DASHBOARD_IDS` limits which AppDynamics custom dashboards are exported.
- `--ca-bundle corp-ca.pem` trusts your organisation's certificate authority.
- `-v` logs each API call. Credentials are never logged.

---

## Step 2: extract a sample (read-only)

```powershell
python -m dtmigrate run --mode api --sources grafana,appd --out out/sample --save-raw raw/sample --output terraform --ingest-mode otel
```

- `--save-raw raw/sample` keeps exactly what was read. Every later run replays it with `--source raw/sample` (no `--mode api`), so live systems are read once.
- **`--ingest-mode`**, set by how your metrics reach Dynatrace:
  - `otel` if Prometheus metrics reach Dynatrace through an OpenTelemetry Collector;
  - `oneagent` if only Dynatrace agent metrics exist;
  - `hybrid` to prefer agent metrics where a mapping exists.
- **`--otel-naming`:** if the organisation's Collector uses `trim_metric_suffixes: true`, add `--otel-naming trim-suffixes`. Check this setting first: if it is wrong, many tiles go blank silently.
- Start small: a handful of dashboards and alert rules per team. Add Opsview with `--sources grafana,appd,opsview` only if it is in scope.

---

## Step 3: map AppDynamics services to Dynatrace (the main manual step)

AppDynamics rules must be scoped to the right Dynatrace service, or they are never deployed.

1. **Export the Dynatrace entities** from the non-production tenant (a Notebook works):
   - `fetch dt.entity.host`, `fetch dt.entity.process_group`, `fetch dt.entity.process_group_instance` and `fetch dt.entity.service`;
   - endpoints: `timeseries sum(dt.service.request.count), by:{dt.entity.service, endpoint.name}`.

   Save the results as `dynatrace-entities.json` in the same layout as `fixtures/appd-extended/inventory/dynatrace-entities.json`.
2. **Generate the mapping sheet:**
   ```powershell
   python -m dtmigrate appd-entities --inventory raw/sample/appd/inventory --dt-entities dynatrace-entities.json --out appd_entity_map.csv
   ```
3. **Review `appd_entity_map.csv`.** Each row pairs an AppDynamics tier, node or business transaction with a Dynatrace entity, with a confidence score and the reason. Change `status` from `suggested` to `approved` for correct rows, and fix any wrong entity IDs. Only `approved` rows make a rule deployable. Re-running the command keeps approved rows.
4. **Regenerate with the sheet:**
   ```powershell
   python -m dtmigrate run --source raw/sample --sources grafana,appd --out out/sample --output terraform --ingest-mode otel --appd-entity-map appd_entity_map.csv
   ```

Other options at this point:
- `--metadata-format json` if your Terraform modules expect JSON (the module reads YAML, JSON or a mix).
- `--dashboard-format both` if some teams still need classic dashboards.

---

## Step 4: review the output

- `out/sample/migration-report.md` is the starting point. Its summary gives the coverage per source; each item lists what converted, what did not, and why. `migration-report.json` has the same in machine-readable form.
- `out/sample/terraform/metadata/` holds one file per dashboard, alert and team. Dashboard content is in `<id>.dashboard.json`.
- Run `python -m dtmigrate validate out/sample` before any `terraform plan`. It checks every metadata and dashboard content file against Dynatrace's payload rules offline, so a bad file is caught here rather than at `apply`.

## Reviewing flagged items

- The migration report (`migration-report.md`) lists every dashboard, panel query and alert as converted, approximate, flagged for review, or manual, each with reasons.
- Flagged items are written to the Terraform metadata with `deploy: false`, so they are visible but not created.
- Common reasons:
  - a filter the tool could not translate;
  - a query that merges several lines into one;
  - histogram percentiles (not supported via OpenTelemetry on the trial);
  - more than 10 metrics in one panel;
  - AppDynamics scope not yet in the mapping sheet.
- To accept an item after checking it, fix the YAML if needed, then set `deploy: true`. To reject, leave `deploy: false` and rebuild by hand.
- Time each review with a stopwatch and record minutes per item in the run log; this measures the real saving.
- Every tile the tool marked as correct (high or medium confidence) was right in the trial-tenant value comparison, but spot-check at least five per source anyway.

---

## Step 5: deploy to the non-production tenant

1. **Tokens,** set in the session only:
   ```powershell
   $env:DYNATRACE_ENV_URL = "https://<env-id>.apps.dynatrace.com"
   $env:DYNATRACE_PLATFORM_TOKEN = "<platform token>"
   $env:DYNATRACE_API_TOKEN = "<classic token>"   # only for classic dashboards: needs Read and Write configuration
   ```
   The platform token needs nine scopes:
   - `app-engine:apps:run`
   - `document:documents:read`, `document:documents:write`, `document:documents:delete`
   - `settings:schemas:read`, `settings:objects:read`, `settings:objects:write`
   - `davis:analyzers:read`, `davis:analyzers:execute`

   Add `document:trash:delete` only if your policy allows Terraform to purge dashboards on destroy (see Troubleshooting).
2. **State:** copy `backend.tf.example` to `backend.tf`, keep your existing backend block, and use one state key per team (for example `dynatrace/<team>/monitoring.tfstate`). Supply the values at init with `-backend-config=backend.hcl`, so nothing organisation-specific is committed.
3. **Plan, review, apply:**
   ```powershell
   cd out/sample/terraform
   terraform init -backend-config=backend.hcl
   terraform plan -out=sample.tfplan      # review before applying
   terraform apply sample.tfplan
   terraform plan                        # must say "No changes" - the run is repeatable
   ```
4. **Rollback** is `terraform destroy`. It removes every resource the run created.

Resource keys come from each item's permanent source ID, so renaming a dashboard or rule in the source tool updates it in place on the next run.

---

## Step 6: measure the result

Record these in the run log for each source:

| Measure | How |
|---|---|
| Converted | `summary` in `migration-report.json`: queries mapped over total, and AppDynamics outcome buckets |
| Deployed cleanly | `terraform apply` with 0 errors; a second `plan` showing no changes |
| Review minutes per flagged item | Stopwatch during step 4; give the median and the total |
| Alerts that fire | Replay at least five known breaches per source (or past incidents) and check the detector opens a problem that routes correctly |
| Values match (Grafana) | Optional: `scripts/differential_check.py` compares each tile with Prometheus. It needs `PROM_URL`, `DT_APPS_URL` and `DT_QUERY_TOKEN`. It was built for steady test data, so on live data compare quiet periods and expect small timing differences. |
| Net saving | (manual-rebuild minutes per item × items) minus (review minutes + set-up time). Time 20–30 manual rebuilds first as the baseline. |

Then compare the results with the success criteria you set before the first run.

---

## Run log (copy per day)

| Date | Source | Items extracted | Converted | Flagged | Review minutes | Applied | Errors | Notes |
|---|---|---|---|---|---|---|---|---|
| | | | | | | | | |

---

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Monaco or a tool rejects a file with "invalid character '﻿'" | The file was saved with a byte-order mark, a common result of Windows PowerShell 5 `Set-Content -Encoding utf8` or Notepad. Save as UTF-8 **without** BOM. |
| `401` or `403` "missing required scope" on apply | The token lacks a scope from the list in step 5; the error names the missing one. Platform tokens cannot be edited, so create a new one. |
| Classic dashboards fail with "REST endpoint is not available for this environment" | Newer Dynatrace environments have no classic dashboard API. Use Gen3 dashboards (`--dashboard-format gen3`, the default). |
| Classic dashboards fail with "WriteConfig" | Set `DYNATRACE_API_TOKEN` to a classic token with Read and Write configuration. |
| Destroy reports `documents-trash` errors | The provider also tries to purge dashboards from the trash, which needs `document:trash:delete`. Either grant it (a policy decision: it allows permanent deletion), or run `terraform state rm` on the listed dashboards. They stay in the Dynatrace trash. |
| Many Grafana tiles are empty after deploy | Check the OpenTelemetry Collector: metric names (`--otel-naming`), `cumulativetodelta` for counters, and whether the exporter is forwarded at all (`docs/otel-assumptions.md`). |
| Re-deploy after a Monaco rollback fails with `409 id already exists` | Monaco rollbacks leave dashboards in the trash. Restore them (Dashboards → Trash), or use the Terraform route. |
| A run seems to ignore a setting | Check the setting file is valid UTF-8 without BOM and the option is spelt as in `python -m dtmigrate run --help`. |

Further detail:
- design and limits: `README.md`;
- the evidence behind each figure: `docs/evidence-summary.md`;
- trial-tenant behaviour: `docs/trial-*.md` and `docs/differential-results.md`;
- security: `docs/security-summary.md` and `docs/security-assessment.md`.
