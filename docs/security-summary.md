# Security summary for reviewers: Rosetta observability migration engine

**What it is:** a command-line Python tool. It reads dashboard and alert configuration from Grafana, Opsview and AppDynamics, then writes Dynatrace configuration-as-code files (Terraform by default, or Monaco) to a local folder. It does not deploy anything itself. Deployment is a separate, human-approved Terraform (or Monaco) step, normally run by a CI pipeline after a pull request is approved.

## Provenance
- Built on a personal machine, with AI assistance (Claude), outside any organisation's environment.
- **No organisational systems, credentials or data were used.** The test data is either public Grafana community dashboards or synthetic examples written for this project.
- **Licence:** open source; see `LICENSE`. The design documents in `docs/` describe the approach fully, so the tool can be audited or re-implemented.

## Controls in the code
| Control | How it is enforced | Evidence |
|---|---|---|
| **Read-only on source tools** | The HTTP client refuses every method except GET, plus POST to the two login endpoints (AppDynamics OAuth, Opsview `/rest/login`). The refusal happens before any connection opens, and a second check catches it if the first is bypassed. Redirects are never followed. | `dtmigrate/extract/http.py` (`_guard`, `AUTH_POST_PATHS`); tests in `tests/test_api_client.py` |
| **No stored secrets** | Credentials are read only from environment variables. They are never logged and are redacted from error messages. No secret is written to output, raw-export or report files. | `http.py` (`redact`); secret-leak tests in `tests/test_api_*.py` |
| **TLS** | Certificates are verified by default. `--ca-bundle` supports enterprise CAs. `--insecure` exists for lab servers only and logs a warning. | `http.py` |
| **Minimal dependencies** | The engine runs on the Python standard library alone. PyYAML is optional and falls back to a built-in writer. pytest is needed only to run tests. | `requirements.txt`, `dtmigrate/yamlio.py` |
| **No code from source data** | Imported dashboards and alerts are parsed as JSON data only. Nothing in them is executed. | `dtmigrate/extract/`, `dtmigrate/promql.py` |
| **Reviewable output** | Output is plain YAML/JSON intended for Git. Changes go through pull-request review and pipeline deploy, with history and rollback. | `README.md` |
| **Safe by default on alerts** | Uncertain conversions are written disabled (`skip: true`) and listed for review. Rules are never split in a way that would make them fire more often than the original. | `docs/appd-results.md` |

## Access the tool needs (read-only)
- **Grafana:** a service-account token with Viewer role, for dashboards and alert rules.
- **AppDynamics:** an API client with read access to applications, health rules and dashboards.
- **Opsview:** a user with configuration-view permission.
- **Dynatrace (deploy step only, run by the pipeline):** an API token with settings read/write, and a platform token with document read/write.

Details: `docs/api-mode-findings.md`, and the token scopes in `docs/user-guide.md` (step 5).

## Known limits
- **Not yet tested against real servers.** Live API mode has only been tested against local mock servers that mimic each product's API.
- **Not yet deployed to a real tenant.** Some Dynatrace payload formats are unverified until then (listed in `docs/appd-results.md`).
- **Pre-check done, official scan still needed.** A self-assessment on 3 November 2026 (`docs/security-assessment.md`) covered Bandit static analysis, a pip-audit dependency scan, a secrets scan and a threat review with hostile-input probes. It found and fixed two medium-severity injection issues (DQL and Monaco templates) and a crash on oversized queries; no dependency vulnerabilities and no real secrets were found. There are 1,215 automated tests. No penetration test has been run, and the company pipeline scan is still required.
