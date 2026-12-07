# Rosetta: an open-source observability migration engine

**Move dashboards and alerts from Grafana, AppDynamics and Opsview to Dynatrace as reviewable configuration-as-code.**

Rosetta (`dtmigrate`) reads dashboards and alert rules from Grafana, AppDynamics and Opsview, translates them through a
data-driven "Rosetta Stone" of metric mappings, and writes **Terraform** (the default) or a **Monaco v2 project** for
Dynatrace SaaS. Anything it cannot translate safely is still written out, tagged `Requires_Manual_Review` and left
undeployed, and listed in a migration report. It never crashes on an unmapped metric and never drops one silently.

## Test evidence

Every figure below can be reproduced from this repository (see [docs/evidence-summary.md](docs/evidence-summary.md)).

| What was measured | Result |
|---|---|
| Automated tests | Over 1,200 pass offline (`pytest -q`); 5 known gaps are marked as expected failures |
| AppDynamics, held-back data | 73% automatic outcome over 67 health rules (95% range 62–82%) |
| Grafana, 18 public community dashboards | 77% of panels convert via OpenTelemetry ingest (61–88%); 19% with OneAgent metrics only |
| Opsview | 26% of 129 checks (20–35%) |
| Live Dynatrace trial tenant | Every ready config was accepted, and re-running made no changes |
| Value accuracy | Every Grafana tile Rosetta marks as correct matched the real Prometheus value (39 of 39 testable) |

All evidence uses public and synthetic data only. Rosetta has not yet been run against a production Dynatrace tenant
or a live production source system: see [Known limitations](#known-limitations).

```
extract (file | api)  →  normalise (dataclasses)  →  transform (Rosetta)  →  load (Terraform and/or Monaco + report)
```

## Quick start

```bash
pip install -r requirements.txt                 # PyYAML + pytest; the engine itself is stdlib only
python -m dtmigrate run --source fixtures --out out/demo --sources grafana,appd,opsview   # Terraform in out/demo/terraform
python -m dtmigrate validate out/demo           # offline checks of the Terraform metadata (and Monaco, if written); then read out/demo/migration-report.md
```

Useful flags for `run`:

| Flag | Default | Meaning |
|---|---|---|
| `--output terraform\|monaco\|both` | `terraform` | Terraform is the default; `monaco` or `both` for a Monaco project (see [Terraform output](#terraform-output)) |
| `--metadata-format yaml\|json` | `yaml` | Format of the Terraform metadata files |
| `--dashboard-format gen3\|classic\|both` | `gen3` | Gen3 = platform document (`version: 21`, DQL tiles). Classic is legacy. |
| `--alert-format davis\|legacy` | `davis` | `builtin:davis.anomaly-detectors` (DQL static threshold) or legacy `builtin:anomaly-detection.metric-events` |
| `--mode file\|api` | `file` | `api` pulls live configs (see env vars below). Proven offline against mock servers; not yet run against a real system. |
| `--ingest-mode oneagent\|otel\|hybrid` | `oneagent` | Target OneAgent metrics, or Prometheus metrics ingested via an OTel Collector (see [OpenTelemetry ingest mode](#opentelemetry-ingest-mode)) |
| `--otel-naming default\|trim-suffixes\|lowercase` | `default` | Metric-key rule for otel/hybrid |
| `--no-teams` | off | Skip the `builtin:ownership.teams` objects |
| `--management-zones` | off | Legacy only: add MZ tags/metadata from `config/ownership.json` |
| `--appd-entity-map CSV` | see [AppDynamics](#appdynamics) | Human-approved AppD→Dynatrace entity map that scopes AppD detectors and tiles |
| `--appd-dir DIR` | `<source>/appd` | AppD export folder (or `<source>` itself when it holds the exports, as in `fixtures/appd-extended`) |
| `--appd-dt-entities JSON` | `<appd dir>/inventory/dynatrace-entities.json` | Dynatrace entity export for the automatic matcher |
| `--auto-approve-high` | off | Auto-matched entity rows in the `high` band count as approved |
| `--no-appd-workflows` | off | Do not write the disabled Workflow skeletons for AppD policies |

Run `pytest -q` for the test suite.

### Public Grafana dashboards (evidence corpus)

The 18 Grafana community dashboards used as evidence belong to their authors on grafana.com, so they are not stored
here. Fetch them by ID; the script checks each against the version that was measured:

```bash
python scripts/fetch_real_dashboards.py
python -m dtmigrate run --source fixtures/real --sources grafana --out out/real
```

Until they are fetched, the tests that need them are skipped with a message saying so.

## Deploying to Dynatrace

**With Terraform (default):** see [Terraform output](#terraform-output) and the [user guide](docs/user-guide.md).

**With Monaco (optional, `--output monaco` or `both`):**

1. Install the [Monaco CLI](https://github.com/Dynatrace/dynatrace-configuration-as-code/releases). Use v2.24 or
   later, which supports `platformToken`.
2. Create the credentials and export them. `manifest.yaml` only references these variable *names*:
   ```bash
   export DT_ENV_URL=https://<env-id>.apps.dynatrace.com
   export DT_API_TOKEN=dt0c01....        # settings.read/write, ReadConfig/WriteConfig: detectors, metric events, teams
   export DT_PLATFORM_TOKEN=dt0s16....   # document:documents:read/write/delete, settings:objects:*, app-engine:apps:run
   ```
   To use an OAuth client instead of the platform token, swap `platformToken` for `oAuth` in the manifest (the
   manifest header comment shows how).
3. Deploy:
   ```bash
   cd out/demo
   monaco deploy manifest.yaml --dry-run
   monaco deploy manifest.yaml -e trial
   ```

> ⚠ `monaco deploy --dry-run` checks **structure only**: YAML, references and template rendering. It does not
> validate payload content, so a passing dry run can still get an HTTP 400 at deploy time. That gap is why
> `python -m dtmigrate validate` exists. It renders each template with its Monaco parameters and checks the payload
> rules: required fields, tile/layout overlap, the 24-column grid, 38 px bounds for classic, metric selector and DQL
> sanity, analyzer inputs as strings, and sample windows. Do the final check by deploying to a sandbox tenant.

Items with `skip: true` in `config.yaml` (unmapped alerts) are generated but not deployed. Fix the Rosetta mapping
or the template, then set `skip: false`.

## OpenTelemetry ingest mode

By default (`--ingest-mode oneagent`) Prometheus metrics are mapped to the metrics OneAgent already collects
(`dt.host.*`, `dt.kubernetes.*`). If the organisation instead forwards its Prometheus metrics to Dynatrace through an
OpenTelemetry Collector (with `cumulativetodelta`), the metrics arrive under their own names and the OneAgent
mapping is the wrong target. `--ingest-mode otel` translates against the ingested names; `hybrid` uses the OneAgent
mapping where Rosetta has one and the ingested name otherwise.

```
python -m dtmigrate run --source fixtures --out out/otel-demo --ingest-mode otel
python -m dtmigrate run --source fixtures --out out/hybrid --ingest-mode hybrid --otel-naming lowercase
```

| Flag | Default | Meaning |
|---|---|---|
| `--ingest-mode oneagent\|otel\|hybrid` | `oneagent` | `oneagent` output is unchanged. Applies to Grafana dashboards and Grafana alerts (AppD and Opsview are not Prometheus). |
| `--otel-naming default\|trim-suffixes\|lowercase` | `default` | How the Grail key is derived: names unchanged; Collector `trim_metric_suffixes: true` (drops `_total` and unit suffixes); or keys lowercased. Pick whichever scenario your trial tenant shows. |

Translation rules (all in `dtmigrate/otel.py` and the translator; counters are delta, so they always use `sum`):

| PromQL | DQL (otel) | Status |
|---|---|---|
| `rate(x_total[5m])` | `timeseries sum(x_total, rate:1s)` | approximate (the chart interval replaces the window) |
| `increase(x_total[1h])` | `timeseries sum(x_total), interval:1h` | approximate (windows under 1 minute clamp to `1m`) |
| gauge `x`, `max_over_time(x[5m])` | `timeseries avg(x)`, `timeseries max(x)` | exact for a plain gauge, approximate for `_over_time` |
| `histogram_quantile(0.95, sum by (le, h) (rate(x_bucket[5m])))` | `timeseries percentile(x, 95), by:{h}` | approximate, low confidence (histogram key unverified) |
| summaries, `x_sum`/`x_count` of histograms, `x_bucket` alone, `x_created` | none | unconvertible |
| `job`, `instance` | `service.name`, `service.instance.id` | low confidence (O19, O20) |

Counter, gauge and histogram types come from Prometheus naming conventions (`_total`, `_bucket`, `_count`, `_sum`)
and from usage (inside `rate()`/`increase()` means counter). Explicit overrides live in
`rosetta/otel_type_overrides.csv`. A mapping that rests on an unverified assumption is flagged `low` confidence and
the report names the assumption (for example `O7` for mixed-case names or `O19/O20` for `job`/`instance`). Other
label names become lowercase dimensions. In otel mode no Gen3 dashboard variables are generated (there are no entity
variables for ingested metrics), so `$variable` filters are reported as not applied.

Every figure rests on the assumptions in [docs/otel-assumptions.md](docs/otel-assumptions.md), none tested against a
tenant. Coverage per mode is in [docs/coverage-findings.md](docs/coverage-findings.md#by-ingest-mode).

## Design choices

- **Dashboards.** Gen3 is the default because Classic apps are deprecated and new tenants are Gen3-only. Grafana
  `gridPos` copies 1:1 onto the 24-column Gen3 layout, with a 2-row ownership header on top. Collapsed rows are
  flattened and rendered as markdown header tiles. Grafana `$var` filters become Gen3 query variables. The legacy
  classic flavour maps 1 Grafana column to 76 px and 1 height unit to 38 px, so all bounds land on the 38 px grid.
- **Alerts.** Each source severity becomes its own object, because both schemas allow one threshold per object.
  *Warning* → `CUSTOM_ALERT`. *Critical* → `ERROR_EVENT` (Davis) or `ERROR` (legacy). `AVAILABILITY(_EVENT)` is
  used for up/down checks, chosen by the Rosetta `critical_event_type` column. Grafana `for:`, AppD
  `useDataFromLastNMinutes` and Opsview `check_attempts` become `violatingSamples`/`slidingWindow`, capped at 3..60.
- **Rosetta Stone** (`rosetta/metric_map.csv`, `rosetta/label_map.csv`), seeded from `docs/rosetta-research.csv`.
  Entries match in this order: `expr` (regex over a whole PromQL idiom, e.g. `100*(1-rate(idle))` →
  `dt.host.cpu.usage`), then `exact`, then `regex`, with optional label filters (`mode=idle`, `period=5m`). Each entry
  has a classic key, a Grail metric, units, a **conversion** applied to thresholds (`x*1000` ms→µs, `x*1048576`
  MB→bytes, `100-x` free%→used%, which also flips ABOVE/BELOW), a default direction and a confidence. Labels map to
  Dynatrace dimensions. Variable or regex labels become `splitBy`/`by:`, and literal labels become entity-name
  filters.
- **Ownership.** `dt.owner` goes on every detector, ownership metadata goes on dashboards, and
  `builtin:ownership.teams` is generated from `config/ownership.json`. Owners resolve from source folder, then
  source system, then default. Management zones are not emitted unless you pass `--management-zones`.

## Project layout

```
dtmigrate/
  cli.py            run / validate commands; wires extract → transform → load
  model.py          Dashboard, Panel, Query, MetricRef, Threshold, Alert, Variable
  promql.py         small PromQL reader (selectors, labels, rate/irate, by(), arithmetic)
  nagios.py         -w/-c argument and Nagios range parsing
  rosetta.py        loads the CSV map, matches queries, converts thresholds
  appd/             paths.py (AppD metric-path map), entities.py (entity map CSV), match.py (scored matcher),
                    scope.py (entity scoping + DQL template rendering)
  layout.py         Grafana row flattening and the classic 38 px grid
  extract/          grafana.py, appd.py, opsview.py (file + api), http.py (urllib client)
  transform/        dashboards.py (gen3/classic), alerts.py (davis/legacy), queries.py (selector + DQL builders),
                    appd_rules.py (decision table + detectors), appd_dash.py, appd_routing.py (policies -> plan)
  load.py           Monaco manifest/config.yaml/template writer
  report.py         migration-report.md / .json
  validate.py       offline payload checks
  yamlio.py         PyYAML, or a tiny built-in emitter fallback
rosetta/            metric_map.csv, label_map.csv, appd_metric_map.csv
config/             ownership.json, appd.json (built-in thresholds, window)
fixtures/           grafana/ appd/ opsview/ samples; appd-extended/ (15 rules, policies, inventory, dashboards);
                    real/ = MANIFEST.json of 18 public Grafana dashboards (fetch with scripts/fetch_real_dashboards.py)
tests/              pytest suite
scripts/           fetch_real_dashboards.py, differential_check.py and other helpers
out/<run>/          generated Terraform and/or Monaco output + migration report (ignored by git)
```

## API mode

`--mode api` pulls configs live from the source REST APIs. It is **read-only by construction**: the HTTP client
refuses every method except GET, apart from the two token-exchange POSTs (AppD `/controller/api/oauth/access_token`,
Opsview `/rest/login`), and it never follows redirects. It is proven offline against local mock servers
(`tests/mock_servers.py`). Those tests show that API mode and file mode produce byte-identical Monaco output.
It has not yet been run against a real server. See `docs/api-mode-findings.md` for what was verified, what was
assumed, and what each team must provide.

```bash
export GRAFANA_URL=https://grafana.example.com GRAFANA_TOKEN=glsa_...        # service-account token, Viewer
export APPD_URL=https://acme.saas.appdynamics.com APPD_CLIENT_ID=dtmigrate@acme APPD_CLIENT_SECRET=...
export OPSVIEW_URL=https://opsview.example.com OPSVIEW_USERNAME=dtmigrate OPSVIEW_PASSWORD=...
python -m dtmigrate run --mode api --out out/live --save-raw raw/live --ca-bundle corp-ca.pem
python -m dtmigrate run --source raw/live --out out/replay     # replay the captured JSON offline (file mode)
```

Credentials are read **only** from environment variables. They are never logged, never written to output, and
redacted from error messages. URLs that contain `user:pass@` are rejected.

| Variable | Meaning |
|---|---|
| `GRAFANA_URL`, `GRAFANA_TOKEN` | Base URL (a sub-path such as `/grafana` is fine) and a service-account token |
| `GRAFANA_API` | `auto` (default: probe `GET /apis`, use `/apis/dashboard.grafana.app/v1…`, fall back to `/api`), `apis` or `api` |
| `GRAFANA_NAMESPACE` | `/apis` namespace: `default` (OSS org 1), `org-<id>`, or `stacks-<id>` on Cloud |
| `APPD_URL` + one of: `APPD_CLIENT_ID`/`APPD_CLIENT_SECRET` (OAuth API client; `APPD_ACCOUNT` is appended if the id has no `@`), `APPD_TOKEN` (pre-issued bearer token), `APPD_USERNAME`/`APPD_PASSWORD` (`user@account`, basic auth) | Controller and credentials |
| `APPD_APPLICATION_ID` | Comma-separated application ids or names (default: all applications) |
| `APPD_DASHBOARD_IDS` | Custom dashboard ids to export. If unset, the tool tries an undocumented UI list endpoint and skips dashboards if that fails. |
| `OPSVIEW_URL`, `OPSVIEW_USERNAME` + `OPSVIEW_PASSWORD` (logs in, and logs in again on expiry) or `OPSVIEW_TOKEN` | Opsview |

`run` flags for API mode:

| Flag | Meaning |
|---|---|
| `--save-raw DIR` | Write the raw JSON in the file-mode layout, for replay with `--source DIR` |
| `--ca-bundle PEM` | Trust an enterprise or self-signed CA (preferred) |
| `--insecure` | Skip TLS verification (lab only; logs a warning) |
| `--timeout S` / `--retries N` | Per-request timeout (default 30 s) and the number of retries on 429, 5xx or connection errors (default 4). Retries use exponential backoff and honour `Retry-After`. |
| `-v` | Log each API call (method and path only) |

Paging is automatic: Grafana `/api/search` uses `limit`/`page`, Grafana `/apis` uses `limit`/`continue`, and
Opsview uses `rows`/`page` with `summary.totalpages`. A 401 or 403 stops the run with a message that names the
credential or permission to check. Grafana schema-v2 dashboards are skipped with a warning.

## AppDynamics

AppD is the highest-value source, so it has its own pipeline (design: `docs/appd-workstream.md`; measured results:
`docs/appd-results.md`).

```bash
# AppD-only run over the extended fixtures, scoped with the example entity map
python -m dtmigrate run --source fixtures/appd-extended --sources appd --out out/appd-extended \
    --appd-entity-map fixtures/appd-extended/appd_entity_map.example.csv
python -m dtmigrate validate out/appd-extended

# Build / refresh an entity map from the AppD inventory and a Dynatrace entity export (keeps approved rows)
python -m dtmigrate appd-entities --inventory fixtures/appd-extended/inventory \
    --dt-entities fixtures/appd-extended/inventory/dynatrace-entities.json --out rosetta/appd_entity_map.csv
```

- **Inputs** (file mode, `<appd dir>/`): health rules (`healthRules`), custom dashboard exports (`widgetTemplates`,
  from `CustomDashboardImportExportServlet`), `schedules`, `policies`, `actions` and `inventory/<app>-tiers|nodes|
  business-transactions|backends.json`. API mode reads the same through the Alerting API, the action export and the
  application-model API; endpoints a controller lacks (404) are skipped with a warning. `--save-raw` writes them in
  the file-mode layout.
- **One detector per rule and severity, never AND→OR.** Each (rule, severity) keeps all its conditions. `ALL`/`CUSTOM`
  over static conditions becomes **one** Davis detector over a combined `if(A[] > x and B[] > y, 1, else: 0)` series.
  When the conditions cannot be combined (baselines, non-simple templates), the severity goes to manual review; it is
  never split. `ANY` gives one detector per condition.
- **Relative metric paths resolve.** `Average Response Time (ms)` on a BT rule is rooted at the affected entity
  (`Business Transaction Performance|Business Transactions|{tier}|{bt}|...`) and matched against
  `rosetta/appd_metric_map.csv` (a copy of `docs/appd-metric-map.csv`, with one documented override for backend
  response time). Each row gives the DQL template, the unit conversion (ms→µs, MB→bytes, KB→bytes) and the entity
  level.
- **Decision table** (`dtmigrate/transform/appd_rules.py::DECISIONS`, a data table). Each affects type × condition
  shape goes to a StaticThreshold, AutoAdaptive or SeasonalBaseline analyzer, to *manual*, or to
  **covered by built-in Davis — do not migrate**. AppD default baseline rules, OAP baselines and host CPU, memory or
  disk rules at or above the built-in thresholds (`config/appd.json`) are not migrated. The report lists them in their
  own section with the reason, as a positive outcome, and they do not count against coverage.
- **Entity scoping.** The DQL is filtered to the mapped service, endpoint (`endpoint.name`), process group instance,
  host or database service. Only `approved` rows in the entity map make a detector deployable. `suggested` rows still
  scope the query, but the detector is written with `skip: true`. An unmatched entity is **never generated unscoped**:
  the filter becomes an `UNMAPPED:` sentinel and the rule is flagged for review. Entity map lookup order:
  `--appd-entity-map`, then `<appd dir>/appd_entity_map.csv`, then `rosetta/appd_entity_map.csv`, then an in-memory
  auto-match (every row `suggested`; written to `out/<run>/appd-entity-map.suggested.csv` for review).
- **Safety: nothing deployable fires more often than the source.** A dropped load guard, the static half of a CUSTOM
  expression, heuristic baseline sensitivity (SD → signal fluctuations or tolerance) and `PERCENTAGE_/NUMBER_OF_NODES`
  all produce `skip: true` plus `Requires_Manual_Review`. Disabled AppD rules are generated with `skip: true`.
- **Policies and actions** produce a phase-1 routing plan in the report, plus disabled Workflow skeletons
  (`type: automation: resource: workflow`, trigger inactive, `skip: true`), one per destination × team. Diagnostic
  actions (thread dump, diagnostic session) and per-request events are dropped with the reason. Email recipients and
  webhook URLs are placeholders in the project and appear only in the local report. Schedules become text in
  `event.description`. No maintenance windows are generated.
- **Custom dashboards** (absolute and grid canvases) become Gen3 dashboards. The layouts use the §6.3 grid maths with an
  overlap-free gravity pass. Widget types match tolerantly (`Gauge` == `GaugeWidget`). `relativeMetricPath` with
  `entityMatchCriteria` gives a filter for SpecificEntities and a `by:` split for AllEntities. Boolean expressions
  become DQL arithmetic, and template dashboards get `$pgi`/`$host` variables. A health list becomes a
  `dt.davis.problems` table. ADQL, flow-map and iframe widgets become markdown, with review notes where needed. Values
  are shown in AppD units (µs→ms in DQL).

## Terraform output

Terraform is the default output.

Run: `python -m dtmigrate run --source <dir> --out <dir>` (`--output terraform` is the default; add `--dashboard-format both` for classic dashboards too).

It writes `<out>/terraform`: one YAML file per alert, dashboard and team under `metadata/`, plus one reusable module that reads them. New items can be added by writing YAML by hand.

`--output` choices: `terraform` (default, Terraform only), `monaco` (Monaco project only) or `both`. Both formats come from the same translation, so they contain the same items.

The `--metadata-format` option accepts `yaml` (default) or `json`; either value works with `--output terraform`. When `json` is selected, each metadata file is written as JSON; because JSON does not support comments, the generated note appears in a `_note` field. The Terraform module reads `.yaml`, `.yml` and `.json` metadata files, so they can be mixed within the same folder. Dashboard content files are named `<id>.dashboard.json` to avoid being mistaken for metadata. Testing on a trial tenant confirmed that YAML only, JSON only and a half-and-half mix all planned the same 27 resources.

Items the tool is unsure about are written with `deploy: false`, so they are visible but not created.

Credentials come only from environment variables `DYNATRACE_ENV_URL` and `DYNATRACE_PLATFORM_TOKEN`; classic dashboards also need `DYNATRACE_API_TOKEN` with the Write configuration scope.

Central state: copy `backend.tf.example` to `backend.tf` and pass values with `terraform init -backend-config=backend.hcl`.

Run `python -m dtmigrate validate <out>` first (it checks every metadata and dashboard content file offline), then `terraform init`, `plan`, `apply`. Tested on a trial tenant: see `docs/trial-terraform-results.md`.


## Known limitations

- **Not yet deployed to a production tenant.** The trial-tenant runs ([docs/trial-terraform-results.md](docs/trial-terraform-results.md)) accepted every ready config, but these shapes are still only partly verified: the Gen3 threshold
  `visualizationSettings`, Davis `event.type` values, `entityName()`/`array($var)` DQL filters, and some Grail
  metric names (marked in the CSV). Confirm them with `monaco download` from a UI-built example. For the AppD-specific
  unverified items (combined `if()` series, `fieldsAdd` series in detectors, `classicEntitySelector` scopes,
  sensitivity calibration, Workflow trigger filters), see `docs/appd-results.md`.
- API mode is proven offline only. Local mock servers show byte-identical output to file mode (Grafana `/api` and
  `/apis`, AppD including the extended inventory, policies and schedules, and Opsview), but it has not been run
  against a real Grafana, AppD controller or Opsview. Grafana schema-v2 dashboards are skipped. The AppD dashboard
  list uses an internal UI endpoint (set `APPD_DASHBOARD_IDS` instead).
- PromQL goes through a real AST translator (`promql.py` → `transform/translate.py`). On the 6-dashboard real corpus,
  29.5% of 613 queries convert (exact or approximate with reasons). That is limited mainly by metric families
  OneAgent does not collect, not by the parser (`docs/coverage-findings.md`). Legacy `rows[]` dashboards (pre schema
  16) are upgraded natively.
- Mappings assume OneAgent monitors the same hosts. Prometheus/OTel ingest would need a different map
  (identity-like names).
- Grafana range evaluators and Opsview per-host macro thresholds go to manual review. Thresholds that built-in
  detection already covers are only dropped for AppD (decision table). Grafana and Opsview host thresholds are still
  migrated 1:1.
- AppD entity matching quality on a real estate is unknown. The fixture accuracy (`docs/appd-results.md`) is in-sample,
  so treat every auto-matched row as a suggestion.

## Roadmap

Contributions towards any of these are welcome:

- **Source adapters.** Run API mode against more real Grafana, AppDynamics and Opsview instances (read-only). Add
  Grafana schema-v2 support and Opsview host-variable macro expansion. Measure AppDynamics entity matching out of
  sample.
- **Rosetta Stone.** Grow the `expr` patterns until panel coverage reaches 80% or more, and add JMX and custom-metric
  rows for AppDynamics plus `%-of-nodes` rules.
- **Pipeline.** A reference CI pipeline: `pytest`, `dtmigrate validate` and `terraform plan` on every pull request,
  `terraform apply` on merge, rollback by reverting the commit. Segments per team and `dt.owner` entity tagging.
- **Baselines.** Replace static thresholds with Davis auto-adaptive or seasonal baselines once teams trust the
  migrated alerts.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Never commit real dashboards, credentials or tenant data; the test suite runs
on public and synthetic data only. To report a security issue, see [SECURITY.md](SECURITY.md).

## Licence

Released under the licence in [LICENSE](LICENSE). The Grafana community dashboards fetched by
`scripts/fetch_real_dashboards.py` remain the property of their authors; see [NOTICE](NOTICE).

## Disclaimer

Rosetta is an independent project. It is not affiliated with, endorsed by or supported by Dynatrace, Grafana Labs,
Cisco (AppDynamics) or ITRS (Opsview). All product names and trademarks belong to their owners. Always review
generated configuration and test it in a non-production environment before deploying.
