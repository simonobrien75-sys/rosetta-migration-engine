# Security assessment (pre-check), 3 November 2026

A self-assessment run on the build machine. **It does not replace your own pipeline scan or a penetration test.** Its purpose is to find and fix issues before those reviews take place.

## Scope and tools

| Check | Tool | Scope |
|---|---|---|
| Static code analysis | Bandit 1.9.4 (PyPI) | `dtmigrate/` (the engine) and `scripts/`, 7,365 lines |
| Dependency vulnerabilities | pip-audit 2.10.1 (PyPI, OSV/PyPI advisory data) | `requirements.txt` |
| Secrets | Pattern scan: Dynatrace and GitHub tokens, AWS keys, private keys, bearer literals, password assignments, credentials in URLs | Every file in the project except generated output and downloaded tools |
| Threat review | Manual, plus probes with hostile input | Source content flowing into DQL and Monaco files; very large input; network calls |

## Findings

| # | Finding | Severity | Status |
|---|---|---|---|
| 1 | **DQL injection from source label values.** A Grafana label value containing `"` could rewrite the generated query. The probe turned `mode="idle\" or true or \""` into a filter that matches everything, so the tile silently shows wrong data. The same pattern existed in entity-name filters and in AppDynamics endpoint and policy names. | Medium (data integrity) | **Fixed.** All source-derived strings are escaped. Regression tests added. |
| 2 | **Monaco template injection from source text.** Monaco renders `{{ … }}` in JSON templates as Go templates. A dashboard or rule title containing `{{ end }}` or `{{ printf … }}` was copied in unescaped, so it could alter the configuration or break a deploy. It cannot run commands: Monaco templates only see declared parameters. | Medium (integrity, deploy failure) | **Fixed.** Every `{{` that is not one of the tool's own `{{ .param }}` references is written as a literal. Verified with Monaco's dry run on hostile input. |
| 3 | **Crash on deeply nested or very long PromQL** (Python recursion limit). One generated or hostile dashboard could stop a whole migration run. | Low to medium (availability) | **Fixed.** Caps on length (100,000 characters) and nesting (200 levels); anything over the limit goes to review. AppDynamics expressions and Opsview arguments were tested the same way and did not crash. |
| 4 | Bandit B310: `urlopen` with URLs from environment variables, in trial scripts only (`grail_query.py`, `chaos_tenant.py`, `differential_check.py`). | Low | **Fixed.** HTTPS (or local Prometheus) is enforced before the call; marked `# nosec` with the reason. |
| 5 | Bandit B105, B107 and B311 (8 findings). | — | **False positives:** an API path named `TOKEN_PATH`, an empty-string password default (credentials come from environment variables), and `random` used for statistics and synthetic test data. |
| 6 | A private key in `tests/mock_certs/localhost-key.pem`. | Informational | A self-signed `localhost` certificate used only by the TLS tests. Recommended: generate it at test time inside the internal repository, so no key is committed. |
| 7 | Mock credentials in `tests/mock_servers.py` and `tests/test_api_client.py`. | Informational | Test fixtures for the mock servers and the redaction tests. Not real credentials. |
| 8 | Dependencies: PyYAML 6.0.3 (optional) and pytest (tests only). | — | **No known vulnerabilities.** Recommended: pin exact versions with hashes for production use (they are currently `>=`). |

## Controls confirmed (unchanged, with tests)

- **Read-only on source tools.**
  - Only GET is allowed, plus POST to the two login endpoints.
  - Redirects are refused.
  - TLS verification is on by default.
  - See `dtmigrate/extract/http.py` and `tests/test_api_client.py`.
- **No stored secrets.** Credentials come only from environment variables and are redacted from errors, logs and output.
- **No code execution from source data.** There is no `eval`, `exec`, `pickle`, `subprocess` or unsafe YAML loading in the engine. Inputs are parsed as data only.
- **File names cannot escape the output folder.** Every generated name passes through `slug()` (`[a-z0-9-]`, at most 60 characters).
- **The tool deploys nothing itself.** Deployment is a separate Monaco step, and the platform token's nine scopes are listed in the generated manifest.

## Not covered

- A penetration test, and the organisation's own SAST, SCA and secret-scanning pipeline.
- A review of Monaco, the OpenTelemetry Collector and Prometheus themselves. These are third-party binaries, checksum-verified on download.
- Threats to the Dynatrace tenant beyond the tool's own output, such as token handling on the deploy machine.

Tests after the fixes: **1,215 pass** (1,221 after the Terraform output was added), plus 5 expected failures. The reports are in `out/security/bandit.json` (before) and `out/security/bandit-after.json` (after); these are generated output and are not in the handover bundle.
