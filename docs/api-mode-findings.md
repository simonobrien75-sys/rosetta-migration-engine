# API mode: findings, prerequisites and the read-only guarantee

Status (2 Nov 2026): API mode is proven **offline** against local mock servers (`tests/mock_servers.py`). It has
**not** been run against a real Grafana, AppDynamics or Opsview server yet. The `tests/test_api_*.py` tests
(65 of them) cover:

- each adapter against its mock;
- API mode vs file mode, which produce byte-identical Monaco output;
- `--save-raw` replay, which also gives identical output;
- auth failures, paging and retries;
- TLS with a self-signed cert;
- secrets, which never appear in output, raw files or logs;
- the read-only guard.

## 1. What the mocks imitate, and how sure we are

"Verified" means checked against the vendor's official docs during this pass. "Assumed" means it rests on
standard practice, community posts or the k8s convention, and needs confirming on a real instance.

### Grafana
| Behaviour | Status |
|---|---|
| `/api/search?type=dash-db\|dash-folder`, `limit` (default 1000, max 5000) + `page` (1-based) | **Verified** ([search API](https://grafana.com/docs/grafana/latest/developers/http_api/folder_dashboard_search/)) |
| Grafana 13 deprecates `/api/*` in favour of `/apis/*`; legacy routes still work | **Verified** (same page, [APIs](https://grafana.com/docs/grafana/latest/developer-resources/api-reference/http-api/apis/)) |
| `GET /apis/dashboard.grafana.app/v1/namespaces/{ns}/dashboards[/{uid}]`, `DashboardList{metadata.continue, items[]}`, `limit` + `continue` paging, `metadata.name` = uid, `grafana.app/folder` annotation | **Verified** ([dashboard API](https://grafana.com/docs/grafana/latest/developers/http_api/dashboard/)) |
| Namespaces: `default`, `org-<id>`, `stacks-<id>` (Cloud) | **Verified** (APIs page) |
| `GET /apis` returns a k8s `APIGroupList` for version discovery; Grafana 12.0–12.x serves `v1beta1` and 13 serves `v1` | **Assumed** (standard k8s discovery; the version list was not confirmed in docs) |
| `/apis/folder.grafana.app/v1beta1/.../folders` with `spec.title` | **Assumed**. The adapter falls back to `/api/search?type=dash-folder`. |
| `/api/dashboards/uid/{uid}` → `{dashboard, meta{folderUid, folderTitle}}`; root folder = empty `folderUid`/"General" | Research doc plus common knowledge |
| `/api/v1/provisioning/alert-rules` returns a flat list with `folderUID` and `ruleGroup` | Research doc (official). The new `rules.alerting.grafana.app` API is **not** used yet. |
| Schema-v2 dashboards (`elements`/`layout`) are detected and skipped with a warning | Detection heuristic. Converting v2 dashboards is still to do. |

### AppDynamics
| Behaviour | Status |
|---|---|
| Health rules: `/controller/alerting/rest/v1/applications/{id}/health-rules` (list `{id,name,...}`) and `/{ruleId}` (detail) | **Verified** (research doc, Health Rule API 26.9) |
| Dashboard export: `GET /controller/CustomDashboardImportExportServlet?dashboardId=N` | **Verified** ([config import/export](https://help.splunk.com/en/appdynamics-on-premises/extend-appdynamics/26.9.0/extend-splunk-appdynamics/splunk-appdynamics-apis/configuration-import-and-export-api)). The docs show only **basic auth** (`user@account:password`) for this servlet. |
| OAuth: `POST /controller/api/oauth/access_token`, form `grant_type=client_credentials&client_id=<client>@<account>&client_secret=…` → `{access_token, expires_in}` | **Assumed** (community posts plus long-standing practice). Newer controllers need `application/x-www-form-urlencoded` (anecdotal). |
| `GET /controller/rest/applications?output=JSON` | **Assumed** (long-standing documented API; not re-fetched in this pass) |
| Listing dashboards: `/controller/restui/dashboards/getAllDashboardsByType/false` | **Assumed / undocumented** UI endpoint. Likely needs a browser session. Use `APPD_DASHBOARD_IDS` instead. |
| Whether an OAuth bearer token works on the export servlet | **Unknown**. If it doesn't, use `APPD_USERNAME`/`APPD_PASSWORD` for dashboards. |

### Opsview
| Behaviour | Status |
|---|---|
| `POST /rest/login` with JSON `{username,password}` → `{token}` | **Verified** ([auth 6.11](https://docs.itrsgroup.com/docs/opsview/6.11.0/rest-api/rest-api-overview/api-authentication/)) |
| Headers `X-Opsview-Username` + `X-Opsview-Token`; 1 h sliding expiry | Research doc. The 6.11 page fetched in this pass doesn't name the headers. The adapter logs in again after a 401 if a password is set. |
| Paging: `rows` (default 50, `all`) + `page` (default 1) | **Verified** ([parameters](https://docs.itrsgroup.com/docs/opsview/6.11.1/rest-api/rest-api-overview/request/api-overview-parameters/)) |
| `{summary{rows,page,totalrows,totalpages,allrows}, list[]}`, values sometimes strings | **Verified** ([response](https://docs.itrsgroup.com/docs/opsview/6.11.1/rest-api/rest-api-overview/response/api-overview-response/)) |
| The role access needed is `CONFIGUREVIEW` | **Assumed** |

### Client behaviour (tested)
- **Retries.** The client retries 429, 500, 502, 503, 504, timeouts and connection errors, with exponential
  backoff. It honours `Retry-After` (seconds or HTTP-date), capped at 30 s. It does not retry other 4xx errors.
- **Clear errors.** 401 and 403 errors name the env var or permission to check. TLS failures suggest
  `--ca-bundle`. A non-JSON reply (for example an SSO login page) is reported as such.
- **TLS options.** `--ca-bundle` relaxes Python's `VERIFY_X509_STRICT`, because enterprise CAs often lack the
  extensions it demands. `--insecure` turns verification off and logs a warning.
- **Proxies.** Standard `HTTPS_PROXY`/`NO_PROXY` are honoured (urllib default).

## 2. What each team needs to provide

| Team | Credential | Rights | Network |
|---|---|---|---|
| **Grafana** | A service-account token (`glsa_…`) | **Viewer** on every folder to migrate. Reading alert rules through `/api/v1/provisioning/alert-rules` needs `alert.provisioning:read` (Admin by default in OSS; `fixed:alerting.provisioning:reader` in Enterprise/Cloud). This is **unverified per version**, so test with the token. | HTTPS to Grafana. Tell us the version (12.x vs 13 decides `/apis`), and the namespace for multi-org setups or Cloud. |
| **AppDynamics** | An API client (`name@account` + secret), plus a read-only local user (`user@account`) if the export servlet rejects bearer tokens | A custom read-only role: view applications, health rules and custom dashboards. Do **not** grant "Configure Health Rules". | HTTPS to the controller. List the application names or ids and the **dashboard ids** (from the UI URL `dashboard=N`). |
| **Opsview** | A dedicated user + password (the tool logs in itself), or a session token | View configuration only (assumed `CONFIGUREVIEW`); no CONFIGURESAVE or admin | HTTPS to the Opsview master |
| **Platform** | The runner host needs outbound HTTPS to all three, the corporate CA bundle as a PEM, and a secret store that injects the env vars. Do not put credentials in CLI arguments or files. | | |

Rotate or revoke the credentials after the migration run. Capture once with `--save-raw` and iterate offline, so
the source systems are hit only once.

## 3. The read-only guarantee

1. **One choke point.** All network I/O goes through `dtmigrate/extract/http.py`. A test parses every other
   module and fails if one imports `urllib.request`, `http.client`, `socket`, `requests` or `httpx`, or calls
   `urlopen`.
2. **Method allow-list.** `ApiClient` only sends GET. POST is accepted for exactly two paths
   (`AUTH_POST_PATHS`): `/controller/api/oauth/access_token` and `/rest/login`. These exchange credentials for a
   token and change no configuration. Any other method or path raises `ReadOnlyViolation` before a connection
   opens.
3. **Defence in depth.** A urllib handler re-checks every outgoing request, so the call is still blocked if the
   first guard is bypassed (tested).
4. **No redirects.** Redirects are refused, so a request with credentials attached cannot be bounced to another
   host or path.
5. **End to end.** A full three-source API run against the mocks is asserted to send only GETs plus those two
   POSTs. The mocks also answer any other method with 405.

Residual risk: a GET with side effects on the server (none known for the endpoints used). An Opsview login creates
a session, which expires on its own.
