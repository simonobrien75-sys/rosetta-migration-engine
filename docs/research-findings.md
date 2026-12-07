# Research findings: Grafana / Opsview / AppDynamics → Dynatrace SaaS migration (phase 1)

Research Analyst, 2026-11-02. I checked these against current vendor docs. Where a claim rests only on community posts or my own inference, it is labelled that way. **UNVERIFIED** means I couldn't confirm it in an official source.

---

## 0. Decisions that shape the design

| # | Finding | Impact on the design |
|---|---|---|
| D1 | Classic apps (incl. Dashboards Classic) are deprecated as of Jan 2026, with removal from SaaS expected around **end of 2027**. New tenants are **Gen3-only, without Classic apps**. Sources: community post by a Dynatrace community expert, 13 May 2026 ([link](https://community.dynatrace.com/t5/Open-Q-A/Classic-Apps-No-Availability-in-New-Dynatrace-Tenants/m-p/299374)). I found no official retirement date for Dashboards Classic itself (**UNVERIFIED**). Dynatrace's own guidance is to upgrade classic dashboards to the new Dashboards app ([upgrade guide](https://docs.dynatrace.com/docs/analyze-explore-automate/dashboards-classic/dashboards-upgrade-classic-to-latest)). | **Do not generate classic dashboard JSON** (`dashboardMetadata`, `tiles[].tileType: DATA_EXPLORER`, `configurationVersions`, `bounds`) the way the Gemini sample does. Generate **Gen3 dashboard documents** (version 21, DQL `data` tiles) through Monaco `type: document, kind: dashboard`. |
| D2 | Gen3 dashboards use a **24‑column grid**, the same as Grafana ([doc structure](https://docs.dynatrace.com/docs/analyze-explore-automate/dashboards-and-notebooks/document-api/document-structure-dashboards)). | Grafana `gridPos.x/y/w` copy across roughly 1:1. The Gemini `* 38` pixel scaling is a classic-dashboard concept and should go. Height scaling is **UNVERIFIED** (the Grafana h unit is 30 px, and DT doesn't publish its row height). |
| D3 | The legacy metric-events schema `builtin:anomaly-detection.metric-events` still exists, but Dynatrace's own AI-skill reference calls it **"legacy … superseded by `builtin:davis.anomaly-detectors`"** ([dynatrace-for-ai](https://github.com/Dynatrace/dynatrace-for-ai/blob/main/skills/dt-alerting/references/anomaly-detectors.md)). The Gen3 "custom alerts" (Davis anomaly detectors) take a **DQL `timeseries` query** ([API how-to](https://docs.dynatrace.com/docs/dynatrace-intelligence/anomaly-detection/set-up-anomaly-detectors-via-api)). | Phase 1 should emit **`builtin:davis.anomaly-detectors`** with the static-threshold analyzer and Grail metric names. Keep metric events only as a fallback for classic-only tenants. |
| D4 | Management zones are being replaced by **segments** (filtering) plus **IAM policies/boundaries on `dt.security_context`** (access), with ownership via **`dt.owner` + Ownership teams** ([MZ→segments guide](https://docs.dynatrace.com/docs/platform/upgrade/best-practices/stage-03-iam-segments/upgrade-management-zones-to-segments), [ownership](https://docs.dynatrace.com/docs/deliver/ownership)). | **Don't generate new management zones.** Emit **segments** (Monaco `type: segment`) and Ownership teams (`builtin:ownership.teams`), and put `dt.owner` tagging on the onboarding checklist. |
| D5 | Monaco auth splits by API family. A classic **API token** (`token`) covers Settings and config APIs. **Documents, segments, buckets and workflows need a platform token or OAuth client** ([Monaco resources](https://docs.dynatrace.com/docs/deliver/configuration-as-code/monaco/configuration/monaco-manage-resources)). | The manifest needs `token` **plus** either `platformToken` (CLI ≥ 2.24.0) or `oAuth`. Latest Monaco is **v2.31.0 (23 Oct 2026)** ([releases](https://github.com/dynatrace/dynatrace-configuration-as-code/releases)). |
| D6 | No official Dynatrace converter exists for Grafana dashboards. A community moderator said in July 2025 that it "doesn't exist and is not planned" ([community](https://community.dynatrace.com/t5/Dashboarding/How-to-convert-Grafana-Dashboard-to-Dynatrace/m-p/280523)). There is also **no official AppD converter** (the only one found is an unofficial 0‑star repo). | A custom build is justified. See §6 for partial overlaps (DT's own classic→Gen3 upgrade, the Grafana Dynatrace datasource, and the unofficial `migration-assistant`). |
| D7 | Grafana 13 deprecates the `/api/...` endpoints in favour of `/apis/...` (k8s-style) routes. That covers alert-rule provisioning ([alerting provisioning](https://grafana.com/docs/grafana/latest/developers/http_api/alerting_provisioning/)) and dashboards, which also have a **v2 schema** with different layouts ([JSON model](https://grafana.com/docs/grafana/latest/dashboards/build-dashboards/view-dashboard-json-model/)). | The extractor must handle the legacy `/api/dashboards/uid` path **and** `/apis/dashboard.grafana.app/v1/...`, and must detect v2-schema dashboards. Pin the source Grafana version. |
| D8 | PromQL can't be mapped by "metric name lookup". Most node_exporter/cAdvisor panels are *expressions* (`rate()`, ratios, `histogram_quantile`). | The Rosetta Stone has to match **expression patterns**, not names. Expect the "80% coverage" figure to be optimistic for Grafana. See §7. |

---

## 1. Dashboards: classic vs Gen3, and Monaco

### 1.1 Status
- The classic dashboard config API (`/api/config/v1/dashboards`) is still supported by Monaco as API type `dashboard` (plus `dashboard-share-settings`), with no `DeprecatedBy` set in the Monaco source ([endpoints.go](https://raw.githubusercontent.com/Dynatrace/dynatrace-configuration-as-code/main/pkg/api/endpoints.go)).
- Classic apps were deprecated in Jan 2026. Removal from SaaS is targeted for end of 2027, and new tenants are Gen3-only. These points come from a **community post, not an official notice** ([link](https://community.dynatrace.com/t5/Open-Q-A/Classic-Apps-No-Availability-in-New-Dynatrace-Tenants/m-p/299374)). An official date for the Dashboards Classic API specifically is **UNVERIFIED**. Confirm with the Dynatrace account team.
- Dynatrace offers a built-in classic→Gen3 upgrade with limitations. Only Data Explorer, custom chart, markdown, header, health, logs/events and some monitor tiles convert. Charts with three or more axes aren't supported, dynamic filters must be rebuilt as variables, and sharing/permissions must be recreated ([upgrade guide](https://docs.dynatrace.com/docs/analyze-explore-automate/dashboards-classic/dashboards-upgrade-classic-to-latest)).
- **What to target in 2026:** Gen3 Dashboards (documents). Going classic first and upgrading later adds a lossy second hop.

### 1.2 Gen3 dashboard JSON (document content)
From the [document structure docs](https://docs.dynatrace.com/docs/analyze-explore-automate/dashboards-and-notebooks/document-api/document-structure-dashboards):
- Required top-level fields: `version` (use **21**), `variables`, `tiles`, `layouts`. `settings` and `annotations` are optional.
- Tile types: `markdown`, `data` (DQL + visualization), `code`, `slo`.
- Required fields on a `data` tile: `type`, `title`, `query`, `visualization`, `visualizationSettings`, `querySettings`. Optional: `timeframe` (an object, not a string), `segments`.
- `layouts[id] = {x, y, w, h}` on a 24-column grid. Tiles with x + w > 24 wrap.
- Since **DT 1.344, dashboards that fail validation won't load**. A common cause is uploading classic JSON into Dashboards.
- Variables use `version: 2` and are referenced as `$key` in DQL (dynatrace-for-ai skill, **community-hosted copy**: [supercode.sh](https://supercode.sh/en/skills/dynatrace/dynatrace-for-ai/dt-app-dashboards)).
- The threshold format inside `visualizationSettings` isn't documented on that page (**UNVERIFIED**). Build one in the UI and download it with `monaco download --only-documents` to get the shape.

```json
{
  "version": 21,
  "variables": [],
  "tiles": {
    "1": {"type": "markdown", "content": "# CPU overview"},
    "2": {"type": "data", "title": "Host CPU",
          "query": "timeseries avg(dt.host.cpu.usage), by:{host.name}",
          "visualization": "lineChart", "visualizationSettings": {}, "querySettings": {}}
  },
  "layouts": {"1": {"x":0,"y":0,"w":24,"h":1}, "2": {"x":0,"y":1,"w":24,"h":8}}
}
```

### 1.3 Monaco v2 representation
Type fields are listed in the [YAML type-fields reference](https://docs.dynatrace.com/docs/deliver/configuration-as-code/monaco/configuration/yaml-configuration-saas-type-fields).

| Target | Monaco `type` | Notes |
|---|---|---|
| Gen3 dashboard | `type: { document: { kind: dashboard, private: false } }` | CLI ≥ 2.15.0. `kind` is `dashboard`, `notebook` or `launchpad` (≥ 2.18). Custom doc `id` needs ≥ 2.28. `labels`/`description` need ≥ 2.29. Public by default. |
| Classic dashboard | `type: dashboard` (shorthand for `type: { api: dashboard }`) | Uses the Dashboards Classic API with an API token (read/write config). Not recommended. |
| Segment | `type: segment` | CLI ≥ 2.19.0. Dashboards can reference the segment `id`. |
| Settings object | `type: { settings: { schema: <id>, schemaVersion: <opt>, scope: environment } }` | Used for anomaly detectors, metric events, ownership teams, MZs. `permissions` (allUsers) needs ≥ 2.23. |

**manifest.yaml** (structure from [Monaco resources](https://docs.dynatrace.com/docs/deliver/configuration-as-code/monaco/configuration/monaco-manage-resources)). Values under `name:` are environment-variable *names*, never the secrets themselves:
```yaml
manifestVersion: 1.0
projects:
  - name: migrated-grafana
    path: projects/migrated-grafana
  - name: migrated
    path: projects/migrated
    type: grouping          # each subfolder becomes project "migrated.<sub>"
environmentGroups:
  - name: nonprod
    environments:
      - name: dt-dev
        url:
          type: environment
          value: DT_ENV_URL           # https://<env-id>.apps.dynatrace.com
        auth:
          token:
            name: DT_API_TOKEN         # classic API token: settings/config APIs
          platformToken:               # CLI >= 2.24.0; OR use oAuth (not both)
            name: DT_PLATFORM_TOKEN
          # oAuth:
          #   clientId:     { name: DT_OAUTH_CLIENT_ID }
          #   clientSecret: { name: DT_OAUTH_CLIENT_SECRET }
```
Use the `apps.dynatrace.com` form of the environment URL. Monaco 2.28.12 gives an explicit error when a classic URL is used with platform credentials ([releases](https://github.com/dynatrace/dynatrace-configuration-as-code/releases)). The community also reports `apps` URL fixes for manifest auth errors (anecdotal).

**Config YAML** (`projects/migrated-grafana/dashboards/config.yaml`):
```yaml
configs:
  - id: grafana-node-exporter-full
    type:
      document:
        kind: dashboard
        private: false
    config:
      name: "[Migrated] Node Exporter Full"
      template: node-exporter-full.json
      parameters:
        segmentId:
          type: reference
          project: migrated-grafana
          configType: segment
          configId: team-payments
          property: id
```
(The reference-parameter syntax follows standard Monaco v2. I did **not** check this exact snippet against a live tenant.)

**Auth/scopes** ([API support & access](https://docs.dynatrace.com/docs/deliver/configuration-as-code/monaco/monaco-api-support-and-access-handling)):
- Documents: `document:documents:read`, `document:documents:write`, `document:documents:delete`, `document:trash.documents:delete`
- Segments: `storage:filter-segments:read|write|delete|admin`
- Settings (Gen3 OAuth/platform): `settings:objects:read`, `settings:objects:write`, `settings:schemas:read`. Classic token: `settings.read`, `settings.write`
- Always include `app-engine:apps:run` (platform metadata). API token for config APIs: `ReadConfig`, `WriteConfig`, `DataExport`

**CLI** ([commands](https://docs.dynatrace.com/docs/deliver/configuration-as-code/monaco/reference/commands-saas)):
```bash
monaco deploy manifest.yaml --dry-run            # validates YAML/JSON offline; no tenant contact
monaco deploy manifest.yaml -e dt-dev            # or -g nonprod (-e and -g are mutually exclusive)
monaco deploy manifest.yaml -p migrated-grafana --continue-on-error
monaco download -m manifest.yaml -e dt-dev --only-documents --only-settings --only-segments -o ./downloaded
monaco download --url https://<env>.apps.dynatrace.com --platform-token DT_PLATFORM_TOKEN --only-documents
monaco delete ...                                # uses delete.yaml
```
⚠ `--dry-run` **doesn't validate payload content**. A dry-run pass can still return HTTP 400 at deploy ([get started](https://docs.dynatrace.com/docs/deliver/configuration-as-code/monaco/get-started/get-started-with-dynatrace-configuration-for-monaco)). The POC needs its own schema validation step: either a JSON schema for documents, or a deploy to a sandbox tenant.

---

## 2. Alerting: metric events and Davis anomaly detectors

### 2.1 `builtin:anomaly-detection.metric-events` (classic / legacy)
Source: [schema table](https://docs.dynatrace.com/docs/dynatrace-api/environment-api/settings/schemas/builtin-anomaly-detection-metric-events). Scope: `environment`. The old `/api/config/v1/anomalyDetection/metricEvents` API was deprecated in 1.266 ([migration](https://docs.dynatrace.com/docs/dynatrace-api/basics/deprecation-migration-guides/metric-events-to-settings)).

| Field | Values / notes |
|---|---|
| `enabled`, `summary` | bool, text |
| `queryDefinition.type` | `METRIC_KEY` \| `METRIC_SELECTOR` |
| `queryDefinition.metricKey` / `.metricSelector` | Key or selector expression |
| `queryDefinition.aggregation` | `MIN, MAX, SUM, COUNT, AVG, VALUE, MEDIAN, PERCENTILE90` |
| `queryDefinition.entityFilter` | `{dimensionKey, conditions[{type: NAME/ENTITY_ID/MANAGEMENT_ZONE/TAG/HOST_NAME/HOST_GROUP_NAME/PROCESS_GROUP_NAME/..., operator, value}]}` |
| `queryDefinition.dimensionFilter[]`, `.managementZone`, `.queryOffset` | Optional filters and offset |
| `modelProperties.type` | `STATIC_THRESHOLD` \| `AUTO_ADAPTIVE_THRESHOLD` \| `SEASONAL_BASELINE` (METRIC_KEY supports static only) |
| `modelProperties.threshold` | float |
| `modelProperties.alertCondition` | `ABOVE` \| `BELOW` \| `OUTSIDE` |
| `modelProperties.alertOnNoData` | bool (disable for sparse series) |
| `modelProperties.violatingSamples` / `samples` / `dealertingSamples` | 1-minute samples. Default is 3 of 5. Window up to 60 min ([static thresholds](https://docs.dynatrace.com/docs/dynatrace-intelligence/anomaly-detection/static-thresholds)) |
| `modelProperties.tolerance`, `signalFluctuation` | For baseline models |
| `eventTemplate.title` / `description` | Support `{placeholders}` |
| `eventTemplate.eventType` | `INFO, ERROR, AVAILABILITY, SLOWDOWN, RESOURCE, CUSTOM_ALERT, CUSTOM_ANNOTATION, CUSTOM_CONFIGURATION, CUSTOM_DEPLOYMENT, MARKED_FOR_TERMINATION, WARNING` |
| `eventTemplate.davisMerge`, `metadata[{metadataKey, metadataValue}]` | |
| `eventEntityDimensionKey`, `legacyId` | Optional |

Monaco:
```yaml
configs:
  - id: opsview-linux-cpu-crit
    type:
      settings:
        schema: builtin:anomaly-detection.metric-events
        scope: environment
    config:
      name: "[Migrated] Linux CPU critical"
      template: metric-event.json     # the "value" object above, with {{.threshold}} etc.
      parameters:
        threshold: 95
```

### 2.2 Gen3 alternative: `builtin:davis.anomaly-detectors` (custom alerts, DQL), **recommended**
Schema ([table](https://docs.dynatrace.com/docs/dynatrace-api/environment-api/settings/schemas/builtin-davis-anomaly-detectors)): `enabled, title, description, source, executionSettings{actor, queryOffset, delay}, analyzer{name, input[{key,value}]}, eventTemplate{properties[{key,value}]}`. Static-threshold example from the [API how-to](https://docs.dynatrace.com/docs/dynatrace-intelligence/anomaly-detection/set-up-anomaly-detectors-via-api):

```json
{ "enabled": true, "title": "High CPU usage alert", "description": "...", "source": "migration-tool",
  "executionSettings": {"actor": null, "queryOffset": null},
  "analyzer": { "name": "dt.statistics.ui.anomaly_detection.StaticThresholdAnomalyDetectionAnalyzer",
    "input": [ {"key":"query","value":"timeseries avg(dt.host.cpu.usage), by:{dt.entity.host}"},
               {"key":"threshold","value":"90"}, {"key":"alertCondition","value":"ABOVE"},
               {"key":"alertOnMissingData","value":"false"}, {"key":"violatingSamples","value":"3"},
               {"key":"slidingWindow","value":"5"}, {"key":"dealertingSamples","value":"5"} ] },
  "eventTemplate": { "properties": [
      {"key":"dt.source_entity","value":"{dims:dt.entity.host}"},
      {"key":"event.type","value":"CUSTOM_ALERT"},
      {"key":"event.name","value":"High CPU usage on host {dims:dt.entity.host.name}"} ] } }
```
- All input values are **strings**.
- Permissions: `settings:objects:read/write`, `settings:schemas:read`, Grail read (e.g. `storage:metrics:read`), and `iam:service-users:use` if a service user is the actor (recommended), otherwise `davis:analyzers:execute`.
- Since DT 1.344 custom alerts live in Settings, and the Anomaly Detection *app* is deprecated in favour of Settings ([app doc](https://docs.dynatrace.com/docs/shortlink/davis-ai-anomaly-detection-app)).
- Monaco: the same `type: settings` with `schema: builtin:davis.anomaly-detectors, scope: environment`. The YAML type reference uses this schema as its own example ([type fields](https://docs.dynatrace.com/docs/deliver/configuration-as-code/monaco/configuration/yaml-configuration-saas-type-fields)).
- Grail entity dimension: examples use `dt.entity.host`, and some newer ones use `dt.smartscape.host`. Check which one the tenant uses (**UNVERIFIED** which is canonical in Nov 2026).

### 2.3 Mapping notes
- Opsview warn/crit pairs and AppD warning/critical criteria each produce **two detectors**: warn → `event.type` WARNING (or INFO), crit → `CUSTOM_ALERT`/`ERROR`. The Davis model has no native two-tier severity in one object (my inference from the schema).
- AppD `useDataFromLastNMinutes` → `slidingWindow`, capped at 60. `waitTimeAfterViolation` has no direct equivalent (**approximate**).
- Grafana `for: 5m` → `violatingSamples=5, slidingWindow=5` (approximate). Grafana `noDataState` → `alertOnMissingData`.
- Many host thresholds (CPU, memory, low disk) duplicate DT's **built-in** infrastructure anomaly detection (`builtin:anomaly-detection.infrastructure-hosts` / `-disks`, schema IDs **UNVERIFIED** in this pass). Migrating them 1:1 makes alerts noisier. Recommend a policy of "drop if covered by built-in detection".
- Notification routing (Grafana contact points, AppD policies/actions, Opsview notification methods) is **out of scope of both schemas**. It needs alerting profiles plus problem notifications, or Gen3 Workflows. The Gemini proposal doesn't mention this.

---

## 3. Management zones vs segments, security context and ownership

- Dynatrace says management zones were "replaced by three new concepts" in latest Dynatrace. **Segments** handle data filtering, and **IAM policies/boundaries on `dt.security_context`** handle access. Segments **do not** replace the access-control side of MZs, and boundaries must not reference classic MZs ([best practice](https://docs.dynatrace.com/docs/shortlink/upgrade-guide-segments), [stage guide](https://docs.dynatrace.com/docs/platform/upgrade/best-practices/stage-03-iam-segments/upgrade-management-zones-to-segments)).
- Design rule: **one segment per dimension, not one per MZ**. Segments rely on enrichment (`primary_tags.*`). Without enrichment they "appear to work but return incomplete data". Measure coverage (≥ 95%) before you retire MZs.
- MZs still work: Monaco supports `management-zone`, deprecated by `builtin:management-zones` ([endpoints.go](https://raw.githubusercontent.com/Dynatrace/dynatrace-configuration-as-code/main/pkg/api/endpoints.go)). No removal date found (**UNVERIFIED**).
- Team ownership: `dt.owner` metadata/tag/k8s label on entities, plus team objects in `builtin:ownership.teams` ([ownership](https://docs.dynatrace.com/docs/deliver/ownership), [assign](https://docs.dynatrace.com/docs/shortlink/assign-ownership)).

**Phase-1 recommendation:**
1. Generate **segments** (`type: segment`) per team/app dimension from the source folder (Grafana folder, AppD application, Opsview host group).
2. Generate **Ownership teams** (`builtin:ownership.teams`). Emit `dt.owner` labelling as a *checklist for the agent-rollout team*, since it can't be done by config migration alone.
3. Attach the segment to migrated dashboards and filter detector DQL with the same dimension.
4. Leave IAM/security context to the platform team, out of scope for the tool.
5. Create MZs only if the target tenant is classic-hybrid and a customer explicitly needs them.

---

## 4. Metric Rosetta Stone (starter)

The machine-readable copy is in `docs/rosetta-research.csv`. Host classic→Grail keys come from [DT host metrics](https://docs.dynatrace.com/docs/observe/infrastructure-observability/hosts/reference/metrics), K8s keys from the [K8s migration guide](https://docs.dynatrace.com/docs/analyze-explore-automate/metrics/upgrade/kubernetes-metric-migration), JVM GC keys from the [runtime migration guide](https://docs.dynatrace.com/docs/analyze-explore-automate/metrics/upgrade/runtime-metric-migration), and service keys from the [service migration guide](https://docs.dynatrace.com/docs/observe-and-explore/metrics/service-metric-migration). Source-side paths are standard node_exporter/kube-state/micrometer/AppD/Nagios conventions.

**Gemini key check:** `builtin:host.cpu.usage` ✔ and `builtin:host.mem.avail.bytes` ✔ are valid *classic* keys. Their Grail names are `dt.host.cpu.usage` and **`dt.host.memory.avail.bytes`** (namespace `memory`, not `mem`).

| Source | Source metric / check | DT classic key | DT Grail metric | Unit src → DT | Conversion | Conf. |
|---|---|---|---|---|---|---|
| node_exporter | `100-rate(node_cpu_seconds_total{mode="idle"})*100` | builtin:host.cpu.usage | dt.host.cpu.usage | s counter → % | rate, 100·(1−idle) | approx |
| node_exporter | `rate(node_cpu_seconds_total{mode="iowait"})` | builtin:host.cpu.iowait | dt.host.cpu.iowait | s counter → % | rate·100 | approx |
| node_exporter | `…{mode="system"}` | builtin:host.cpu.system | dt.host.cpu.system | s → % | rate·100 | approx |
| node_exporter | `…{mode="user"}` | builtin:host.cpu.user | dt.host.cpu.user | s → % | rate·100 | approx |
| node_exporter | node_load1 / 5 / 15 | builtin:host.cpu.load / load5m / load15m | dt.host.cpu.load / load5m / load15m | load → load | none (per-core normalisation **UNVERIFIED**) | approx |
| node_exporter | node_memory_MemAvailable_bytes | builtin:host.mem.avail.bytes | dt.host.memory.avail.bytes | B → B | none | **exact** |
| node_exporter | `1-MemAvailable/MemTotal` | builtin:host.mem.usage | dt.host.memory.usage | ratio → % | ·100 | approx |
| node_exporter | node_memory_MemTotal_bytes | builtin:host.mem.total | *unsupported on Grail* | B → B | none | exact (classic only) |
| node_exporter | node_memory_SwapFree_bytes | builtin:host.mem.swap.avail | dt.host.memory.swap.avail | B → B | none | approx |
| node_exporter | node_filesystem_avail_bytes | builtin:host.disk.avail | dt.host.disk.avail | B → B | none | approx |
| node_exporter | `1-avail/size` (filesystem) | builtin:host.disk.usedPct | dt.host.disk.used.percent | ratio → % | ·100 | approx |
| node_exporter | rate(node_disk_read_bytes_total) | builtin:host.disk.bytesRead | dt.host.disk.bytes_read | B counter → B/s | rate in source | approx |
| node_exporter | rate(node_disk_written_bytes_total) | builtin:host.disk.bytesWritten | dt.host.disk.bytes_written | B counter → B/s | rate | approx |
| node_exporter | rate(node_network_receive_bytes_total) | builtin:host.net.nic.bytesRx | dt.host.net.nic.bytes_rx | B counter → B/s | rate | approx |
| node_exporter | rate(node_network_transmit_bytes_total) | builtin:host.net.nic.bytesTx | dt.host.net.nic.bytes_tx | B counter → B/s | rate | approx |
| node_exporter | rate(node_network_receive_errs_total) | builtin:host.net.nic.packets.errorsRx | dt.host.net.nic.packets.errors_rx | count → /s | rate | approx |
| prometheus | up | builtin:host.availability.state | dt.host.availability | 0/1 → state | semantic shift | approx |
| cAdvisor | rate(container_cpu_usage_seconds_total) | builtin:kubernetes.workload.cpu_usage | dt.kubernetes.container.cpu_usage | cores → millicores (**UNVERIFIED**) | ×1000; sum by k8s.workload.name | approx |
| cAdvisor | container_memory_working_set_bytes | builtin:kubernetes.workload.memory_working_set | dt.kubernetes.container.memory_working_set | B → B | none | **exact** |
| cAdvisor | rate(container_cpu_cfs_throttled_seconds_total) | builtin:kubernetes.workload.cpu_throttled (**UNVERIFIED**) | dt.kubernetes.container.cpu_throttled | s → ? | **UNVERIFIED** | approx |
| kube-state | kube_pod_container_status_restarts_total | builtin:kubernetes.container.restarts | dt.kubernetes.container.restarts | cumulative → per-interval | use increase() semantics | **exact** |
| kube-state | kube_pod_container_resource_limits{cpu} | builtin:kubernetes.workload.limits_cpu | dt.kubernetes.container.limits_cpu | cores → millicores? | ×1000 | approx |
| kube-state | kube_pod_container_resource_requests{memory} | builtin:kubernetes.workload.requests_memory | dt.kubernetes.container.requests_memory | B → B | none | approx |
| kube-state | count(kube_pod_status_phase) | builtin:kubernetes.pods | dt.kubernetes.pods | count | none | approx |
| micrometer | jvm_memory_used_bytes{area="heap"} | builtin:tech.jvm.memory.pool.used | **UNVERIFIED** | B → B | sum heap pools | approx |
| micrometer | jvm_memory_max_bytes | builtin:tech.jvm.memory.pool.max | **UNVERIFIED** | B → B | none | approx |
| micrometer | rate(jvm_gc_pause_seconds_sum) | builtin:tech.jvm.memory.gc.suspensionTime | dt.runtime.jvm.gc.suspension_time | s → **UNVERIFIED** | **UNVERIFIED** | approx |
| micrometer | jvm_gc collection time | builtin:tech.jvm.memory.gc.collectionTime | dt.runtime.jvm.gc.total_collection_time | s → ? | **UNVERIFIED** | approx |
| micrometer | jvm_threads_live_threads | builtin:tech.jvm.threads.count | **UNVERIFIED** | count | none | approx |
| micrometer | jvm_classes_loaded_classes | builtin:tech.jvm.classes.loaded | **UNVERIFIED** | count | none | approx |
| micrometer | histogram_quantile(0.95, http_server_requests_seconds_bucket) | builtin:service.response.time:percentile(95) | dt.service.request.response_time (percentile 95) | s → µs | ×1,000,000 | approx |
| micrometer | rate(http_server_requests_seconds_count) | builtin:service.requestCount.total | dt.service.request.count | req/s → count/interval | ×60 per min | approx |
| AppD | Hardware Resources\|CPU\|%Busy | builtin:host.cpu.usage | dt.host.cpu.usage | % → % | none | **exact** |
| AppD | Hardware Resources\|Memory\|Used % | builtin:host.mem.usage | dt.host.memory.usage | % → % | none | approx |
| AppD | Hardware Resources\|Volumes\|*\|Used (%) | builtin:host.disk.usedPct | dt.host.disk.used.percent | % → % | none | approx |
| AppD | Overall Application Performance\|Average Response Time (ms) | builtin:service.response.time | dt.service.request.response_time | ms → µs | **threshold ×1000** | approx |
| AppD | Overall Application Performance\|Calls per Minute | builtin:service.requestCount.total | dt.service.request.count | calls/min → count/interval | 1m interval | approx |
| AppD | Overall Application Performance\|Errors per Minute | builtin:service.errors.total.count | dt.service.request.count `filter failed==true` | errors/min → count | 1m interval | approx |
| AppD | BT\|…\|Average Response Time (ms) | builtin:service.keyRequest.response.time | dt.service.request.response_time `filter endpoint.name` | ms → µs | ×1000 | approx |
| AppD | JVM\|Garbage Collection\|GC Time Spent Per Min (ms) | builtin:tech.jvm.memory.gc.suspensionTime | dt.runtime.jvm.gc.suspension_time | ms/min → ? | **UNVERIFIED** | approx |
| AppD | Overall Application Performance\|Stall Count | — | — | — | Requires_Manual_Review | — |
| Opsview | check_load -w a,b,c -c x,y,z | builtin:host.cpu.load / 5m / 15m | dt.host.cpu.load / 5m / 15m | load | 1 check → up to 6 detectors; `-r` = per-CPU | approx |
| Opsview | check_disk -w 20% -c 10% | builtin:host.disk.free | dt.host.disk.free | % free | alertCondition **BELOW**; MB → ×1048576 B via disk.avail | approx |
| Opsview | check_mem / Memory | builtin:host.mem.usage | dt.host.memory.usage | % (plugin-dependent; some use free %) | used = 100 − free | approx |
| Opsview | check_cpu | builtin:host.cpu.usage | dt.host.cpu.usage | % | none | approx |
| Opsview | check_swap | builtin:host.mem.swap.avail | dt.host.memory.swap.avail | % or B | needs total for % | approx |
| Opsview | check_ping -w rta,pl% | builtin:host.availability.state | dt.host.availability | ms/% → state | RTT/loss needs Synthetic ICMP monitor | approx / manual |
| Opsview | check_http -w s -c s | builtin:synthetic.http.availability.location.total / builtin:synthetic.http.duration.geo (**UNVERIFIED**) | **UNVERIFIED** | s → ms | ×1000; needs HTTP monitor to exist first | approx / manual |
| Opsview | check_procs | — (process availability rules) | — | — | Requires_Manual_Review | — |

Response-time unit: classic `builtin:service.response.time` is in microseconds (my own knowledge). The Grail service migration page does **not** state units, so confirm in a notebook (**UNVERIFIED** for Grail).

**Big caveat:** these mappings only hold if the hosts and workloads are monitored by **OneAgent / the DT Operator**. If the plan is instead to keep the Prometheus exporters and ingest via the OTel Collector ([DT Prometheus via OTel](https://docs.dynatrace.com/docs/ingest-from/opentelemetry/collector-use-cases/prometheus/simplified)), then the target metrics are the *ingested Prometheus names*. Those need a different mapping, likely close to identity (**UNVERIFIED** naming/temporality, because cumulative→delta conversion applies). The Rosetta Stone needs a `target_ingest_mode` axis.

---

## 5. Source API detail

### 5.1 Grafana
- **Discovery:** `GET /api/search?type=dash-db` (legacy). `/api/*` routes are being deprecated from Grafana 13 in favour of `/apis/*`. They still work for now ([alerting provisioning](https://grafana.com/docs/grafana/latest/developers/http_api/alerting_provisioning/)). The current status of `/api/search` specifically is **UNVERIFIED**.
- **Dashboard fetch:** legacy `GET /api/dashboards/uid/{uid}` returns `{dashboard, meta}`. The new route is `GET /apis/dashboard.grafana.app/v1/namespaces/{ns}/dashboards/{uid}` (Grafana 12+). Swagger also lists `dashboard.grafana.app/v2` ([dashboard API](https://grafana.com/docs/grafana/latest/developers/http_api/dashboard/)).
- **JSON model** ([doc](https://grafana.com/docs/grafana/latest/dashboards/build-dashboards/view-dashboard-json-model/)):
  - Top level: `uid` (8–40 chars), `title`, `panels[]`, `templating.list[]`, `schemaVersion`, `time`.
  - Panel: `type` (`timeseries`, `stat`, `gauge`, `bargauge`, `table`, `text`, `row`, legacy `graph`/`singlestat`), `gridPos{x,y,w,h}` with **w 1–24** and h = 30 px units, `datasource{type,uid}`, `targets[]` (Prometheus: `expr`, `legendFormat`, `refId`), and `fieldConfig.defaults{unit, thresholds{mode: absolute|percentage, steps[{color, value}]}}`.
  - Rows: `type: "row"` panels. When `collapsed: true`, the children sit in that row's own `panels[]`; when expanded, they follow it in the top-level array. The extractor must flatten both. (Standard JSON model behaviour; the doc page covers gridPos but not rows in detail, so treat the row semantics as from knowledge.)
  - **Schema v2** (the "V2 Resource model", default formats changed in 12.2–13.0) uses k8s-kind elements and layouts instead of `panels[]/gridPos`. Detect and handle it, or force v1 export.
- **Alert rules:** `GET /api/v1/provisioning/alert-rules`, `/alert-rules/{uid}`, `/alert-rules/export?format=yaml|json|hcl`, and `/folder/{folderUid}/rule-groups/{group}/export`. These are **deprecated** in favour of `/apis/rules.alerting.grafana.app/v1beta1/namespaces/{ns}/alertrules`.
  - Rule shape: `uid, title, folderUID, ruleGroup, condition` (the refId that fires), `data[]{refId, relativeTimeRange{from,to}, datasourceUid, model}`, `for, keepFiringFor, noDataState, execErrState, labels, annotations, isPaused`.
  - The query model holds `expr`. Expressions use datasource `__expr__` (uid `-100`): `reduce`, `threshold` (`conditions[].evaluator{type: gt|lt|within_range…, params[]}`), `math`, and legacy `classic_conditions`.
  - Export output can't be posted back to the API. It's meant for file/Terraform provisioning.
  - Auth: a service-account bearer token.

### 5.2 AppDynamics (Splunk AppDynamics)
- **Health rules** ([Health Rule API 26.9](https://help.splunk.com/en/appdynamics-on-premises/extend-appdynamics/26.9.0/extend-splunk-appdynamics/splunk-appdynamics-apis/alert-and-respond-api/health-rule-api)): base `/controller/alerting/rest/v1/applications/{appId}/health-rules`. `GET` lists `{id,name}` and `GET /{id}` returns the full rule. Keep update calls to ≤ 100 req/min.
```json
{"name":"…","enabled":true,"useDataFromLastNMinutes":30,"waitTimeAfterViolation":5,"scheduleName":"Always",
 "affects":{"affectedEntityType":"BUSINESS_TRANSACTION_PERFORMANCE","affectedBusinessTransactions":{"businessTransactionScope":"ALL_BUSINESS_TRANSACTIONS"}},
 "evalCriterias":{
   "criticalCriteria":{"conditionAggregationType":"ALL","conditions":[{"name":"…","shortName":"A","evaluateToTrueOnNoData":false,
      "evalDetail":{"evalDetailType":"SINGLE_METRIC","metricAggregateFunction":"VALUE","metricPath":"…",
        "metricEvalDetail":{"metricEvalDetailType":"SPECIFIC_TYPE","compareCondition":"GREATER_THAN_SPECIFIC_VALUE","compareValue":10}}}]},
   "warningCriteria":{"conditionAggregationType":"ALL","conditions":[{"shortName":"B",
      "evalDetail":{"evalDetailType":"METRIC_EXPRESSION","metricExpression":"({metric1} + ({metric2} * 3))",
        "metricExpressionVariables":[{"variableName":"metric1","metricAggregateFunction":"VALUE","metricPath":"…"}],
        "metricEvalDetail":{"metricEvalDetailType":"BASELINE_TYPE","baselineCondition":"WITHIN_BASELINE","baselineName":"…","baselineUnit":"PERCENTAGE","compareValue":30.5}}}]}}}
```
  - `conditionAggregationType` is `ALL`/`ANY`/`CUSTOM` (custom uses a `conditionExpression`). There are at most 8 conditions per criteria.
  - `BASELINE_TYPE` and `METRIC_EXPRESSION` rules map poorly to static thresholds. Flag `Requires_Manual_Review`, or map baseline → auto-adaptive/seasonal analyzer.
  - Auth: an API client OAuth token (`/controller/api/oauth/access_token`) or basic `user@account` (**UNVERIFIED** in this pass; standard AppD practice).
- **Custom dashboards** are *not* under the Configuration/Alerting REST API. Export via `GET /controller/CustomDashboardImportExportServlet?dashboardId={id}`, which returns JSON with `schemaVersion`, `dashboardFormatVersion`, `name` and `widgetTemplates` ([Config import/export API](https://help.splunk.com/en/appdynamics-on-premises/extend-appdynamics/26.9.0/extend-splunk-appdynamics/splunk-appdynamics-apis/configuration-import-and-export-api)). I found no documented list-all-dashboards endpoint (**UNVERIFIED**). IDs come from the UI URL. The Gemini wording "Configuration API for custom dashboards" is inaccurate.

### 5.3 Opsview (ITRS)
- **Auth:** `POST /rest/login` with username/password returns a 32-hex token. Send `X-Opsview-Username` + `X-Opsview-Token` on each call. The token expires after 1 h, sliding ([auth 6.11](https://docs.itrsgroup.com/docs/opsview/6.11.0/rest-api/rest-api-overview/api-authentication/)).
- **Config endpoints:** `/rest/config/servicecheck`, `/rest/config/hosttemplate`, `/rest/config/host`, `/rest/config/hostgroup`, `/rest/config/keyword` ([service checks 6.11](https://devdocs.itrsgroup.com/docs/opsview/6.11.0/rest-api/config/api-config-service-checks/)).
- Servicecheck fields: `name, plugin, args, checktype` (1 = active plugin, 4 = SNMP trap, 5 = SNMP polling; fixed at create), `check_interval, check_attempts, retry_check_interval, warning_value, warning_comparison, critical_value, critical_comparison` (used for SNMP polling), `hosttemplates[], hosts[], servicegroup, keywords, attribute, calculate_rate, cascaded_from`.
- **Thresholds:** for plugin checks they sit inside the `args` string (`-w 80 -c 90`, `-w 5,4,3 -c 10,8,6`, `-w 20% -c 10%`). They often use **variable macros** (`%DISK_WARN%`, `$ARG1$`-style) that resolve from host or host-template *variables/attributes*. So thresholds can only be resolved per host after variable expansion. The macro mechanics are from general Opsview knowledge (**UNVERIFIED** detail).
- Nagios threshold range syntax (`10:`, `~:10`, `@10:20`) must be parsed to get ABOVE/BELOW/OUTSIDE ([Nagios plugin guidelines](https://nagios-plugins.org/doc/guidelines.html#THRESHOLDFORMAT); not fetched this pass).
- Version: Opsview 6.9.x reached end of support at the end of Jan 2026. Current docs are 6.11/6.12.

---

## 6. Prior art and existing tools

| Tool | What it does | Official? | Overlap with our build |
|---|---|---|---|
| DT **Dashboards Classic → Dashboards upgrade** | One-click classic→Gen3 conversion in the UI | Yes | Only relevant if we generated classic JSON first. It's an argument *against* targeting classic. |
| DT **metric selector → DQL conversion** | Converts classic selectors to DQL ([doc](https://docs.dynatrace.com/docs/analyze-explore-automate/metrics/upgrade/metric-selector-conversion)) | Yes | Useful reference for the classic→Grail column. Doesn't handle PromQL. |
| **Monaco** (`monaco download`/`deploy`) | GitOps deploy, export of existing DT config | Yes | The load stage. Using it is right (no direct API push). |
| **Grafana Dynatrace data source** (`grafana-dynatrace-datasource`) | Grafana queries DT (DQL via platform token) ([plugin](https://grafana.com/docs/plugins/grafana-dynatrace-datasource/latest)) | Grafana Labs, **Enterprise/Cloud only** | An *alternative strategy*: keep Grafana dashboards and repoint them to DT. It doesn't migrate anything, but it can shrink the dashboard scope. |
| Grafana→DT converter | — | — | **None exists.** Dynatrace said "not planned" (Jul 2025, [community](https://community.dynatrace.com/t5/Dashboarding/How-to-convert-Grafana-Dashboard-to-Dynatrace/m-p/280523)). |
| **JD-DT94/migration-assistant** | Elastic/Kibana **and AppDynamics** → DT: health rules → Davis anomaly detectors, AppD dashboards → DQL dashboard JSON, policies → Workflows (Terraform) ([repo](https://github.com/JD-DT94/migration-assistant)) | **No** (personal account, 0 stars, no releases; licence unread) | **Partly redundant for AppD.** Worth reviewing its conversion logic and gaps: it skips baseline rules and can't auto-scope entities. Don't depend on it. |
| sonibh2686/appdynamics-migration-assessment | AppD inventory/assessment ([repo](https://github.com/sonibh2686/appdynamics-migration-assessment)) | No | Assessment only. Contents not reviewed (**UNVERIFIED**). |
| Dynatrace for AI skills (dt-alerting, dt-app-dashboards) | Reference docs and patterns for detectors and dashboards ([repo](https://github.com/Dynatrace/dynatrace-for-ai)) | Dynatrace org | A good spec source for generators, not a migrator. |
| Dynatrace Services / partner migration offerings | Professional services for AppD→DT | Yes (commercial) | No public tooling found (**UNVERIFIED** whether services use internal converters). Ask the account team. |

**Business case:** a custom build is **not made unnecessary** by any official tool. For Grafana and Opsview nothing exists. For AppD there is one unofficial converter that overlaps in scope. Before committing to the AppD workstream, ask Dynatrace (account team/services) whether they have internal AppD→DT accelerators. This is the single biggest redundancy risk.

---

## 7. Key risks and gaps in the Gemini proposal

1. **Wrong dashboard target (high).** Its sample emits classic dashboard JSON on a platform where Classic apps are deprecated and new tenants are Gen3-only. Classic JSON uploaded to Dashboards fails validation (1.344+). → Target `document`/`kind: dashboard`, version 21, DQL tiles, Grail metric names.
2. **Wrong alert target (medium-high).** Metric events are legacy. → Use `builtin:davis.anomaly-detectors` with DQL, plus a service-user actor.
3. **Management zones are the wrong ownership primitive (medium).** → Segments + Ownership teams + `dt.owner`. Access is IAM, outside the tool.
4. **Auth model is missing (medium).** Gen3 documents and segments need a platform token or OAuth. A single API token won't deploy them.
5. **"Metric name dictionary" underestimates PromQL (high).** Grafana panels are expressions with `rate`, ratios, `by()`, `histogram_quantile`, recording rules and template variables (`$instance`, `$job`). You need a PromQL parser (e.g. a PromQL AST library) plus pattern rules, or the coverage claim will be far below 80%. A useful metric is "% of panels auto-converted", not "% of metric names mapped".
6. **Entity/dimension mapping is missing (high).** Labels (`instance`, `pod`, AppD tier/node/BT, Opsview host) must map to DT entities and dimensions (`dt.entity.host`/`host.name`, `k8s.workload.name`, `endpoint.name`). Without this, thresholds can't be scoped. The unofficial AppD tool explicitly can't do it.
7. **Unit and threshold conversion (medium).** ms→µs for response time, cores→millicores, free%→used%, counters→rates, and Nagios range syntax. A wrong unit gives silent false alerts.
8. **Data-source assumption (high).** The mapping assumes OneAgent coverage of the same hosts. If exporters stay (OTel ingest), the target metric names differ. Decide ingest mode per estate first.
9. **Alert semantics don't round-trip (medium).** Grafana multi-query/math conditions, AppD baseline/expression/CUSTOM aggregation, Opsview per-host variable overrides, and warn+crit tiers. Notification routing and maintenance windows aren't covered at all. Maintenance windows are also reported as still missing on Gen3 (community, [link](https://community.dynatrace.com/t5/Open-Q-A/Classic-Apps-No-Availability-in-New-Dynatrace-Tenants/m-p/299374)).
10. **Duplicate alerting (medium).** Migrating CPU/mem/disk thresholds 1:1 duplicates DT built-in anomaly detection. Add a "covered by built-in" drop rule.
11. **Source API drift (medium).** Grafana `/api` → `/apis` and dashboard schema v2. AppD dashboards come only through an export servlet. Opsview 6.9 is EOS.
12. **Dry-run gives false confidence (low-medium).** `monaco deploy --dry-run` doesn't validate payloads. Add a schema check and a sandbox-tenant deploy to CI.
13. **Secrets.** Source API tokens and DT tokens must come from env/secret store. Monaco manifests already reference env-var names only.

---

## Appendix: UNVERIFIED items to close before phase-1 sign-off
- Official retirement date for Dashboards Classic / the classic config dashboards API.
- Gen3 `visualizationSettings` threshold JSON shape. Get it from a UI-built dashboard plus `monaco download`.
- Grafana-h → DT-h row-height ratio.
- Grail keys for JVM memory pools, threads and classes. Units for `dt.service.request.response_time`, `dt.kubernetes.container.cpu_usage`, and the GC metrics.
- Synthetic HTTP/ICMP metric keys (classic and Grail).
- Schema IDs for built-in infrastructure anomaly detection (`builtin:anomaly-detection.infrastructure-hosts`/`-disks`).
- Canonical entity dimension in DQL (`dt.entity.host` vs `dt.smartscape.host`).
- Whether `/api/search` is deprecated in Grafana 13. Whether AppD has a list-all custom dashboards endpoint.
- Whether Dynatrace Services has a non-public AppD→DT accelerator.
