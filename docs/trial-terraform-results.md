# Terraform output: trial-tenant results (3 November 2026)

**Why:** Terraform is widely used to automate Dynatrace configuration, typically with central state for shared configuration such as tagging, and mostly new-style (Gen3) dashboards with some classic ones. The engine therefore needs to produce Terraform as well as Monaco.

**Design:** an independent format, built from the public `dynatrace-oss/dynatrace` provider schema (v1.107.0). No organisation material was used.
- `--output terraform` writes one YAML file per alert, dashboard and team under `terraform/metadata/` (Terraform only); `--output both` also writes the Monaco project, and `monaco` remains the default.
- One reusable module (`deploy/terraform/modules/dynatrace-monitoring`) reads every YAML file with `fileset` and `yamldecode`, and creates:
  - `dynatrace_davis_anomaly_detectors`;
  - `dynatrace_document` (Gen3 dashboards);
  - `dynatrace_json_dashboard` (classic dashboards);
  - `dynatrace_ownership_teams`.
- Resource keys come from the source system's permanent ID (Grafana UID, AppDynamics rule ID plus severity, team identifier), not the title, so renaming an item in the source tool updates it in place rather than destroying and recreating it (red-team review 2026-11-03).
- Metadata can be YAML or JSON (`--metadata-format json`). The module reads `.yaml`, `.yml` and `.json` files, mixed if needed. On the trial, YAML only, JSON only and a 16/16 mix each planned the same **27 resources** (read-only `terraform plan`).
- The YAML files are the source of truth: new dashboards and alerts can be written by hand in the same format, with no Terraform changes.
- Items the tool holds back are written with `deploy: false`.
- `backend.tf.example` shows how to use central state (azurerm or S3), with values supplied at `terraform init`, so nothing organisation-specific is committed. Without it, state is local.

**Tools:**
- Terraform 1.17.1 (HashiCorp, SHA-256 checked against `SHA256SUMS`).
- The provider, installed by `terraform init` and signed by a HashiCorp partner (key `C8693F64E6CB1026`).

## Results (tenant `<trial-env-id>`, demo build)

| Test | Result |
|---|---|
| `terraform validate` | Valid. Also run offline in the test suite from a local provider copy. |
| `terraform apply` | **27 added, 0 errors**: 22 Davis detectors (all enabled), 3 teams and 2 Gen3 dashboards. These are the same 27 ready items Monaco deployed on Day 1; the 5 held back were not created. |
| Re-run (`plan`) | **"No changes. Your infrastructure matches the configuration."** |
| Drift: 1 detector disabled, 1 detector deleted and 1 team deleted in the tenant | `plan` found exactly **2 to add, 1 to change**; `apply` restored the tenant to 22, 22, 3 and 2. |
| `terraform destroy` | Everything removed from the tenant (0 detectors, 0 teams, 0 migrated dashboards). |
| Mixed estate (`--dashboard-format both`) | Gen3 dashboards, detectors and teams applied. Classic dashboards: first refused for a missing **Write configuration (`WriteConfig`)** scope; with a token that has it, the tenant answered **"REST endpoint is not available for this environment"**. This 2026 trial environment has no classic dashboard API at all. |

## Findings for the runbook

1. **Classic dashboards need the classic API token with `WriteConfig` (and `ReadConfig`), and an environment that still has the classic dashboard API.** New environments may not: this trial did not. Gen3 dashboards, detectors and teams work with the platform token alone. Recommendation: migrate to Gen3 wherever possible, and keep classic only where a team truly needs it, because classic may not be available in future or rebuilt environments.
2. **On destroy, the provider also permanently removes dashboards from the Dynatrace trash.** That needs the platform scope `document:trash:delete`. Without it, destroy reports errors, the dashboards sit in the trash, and their entries have to be removed from state by hand (`terraform state rm`). With it, Terraform avoids the "stuck in trash" problem found with Monaco rollbacks (`trial-chaos-results.md`). This is a deliberate permission choice for the organisation, because it allows permanent deletion.
3. **Use a separate state key per estate or team** in the central backend, so one team's apply cannot change another team's resources.

## Not covered

- An end-to-end apply of classic dashboards. It is impossible on this trial because the API is absent; it needs testing on an environment that still has the classic API.
- A remote backend. Local state was used on the trial, and the backend template is untested against a real store.
- CI/CD pipeline wiring.
- Alignment with an organisation's existing Terraform module input format. Each organisation will need to check this against its own modules.

Tests: **1,226 pass**, including 6 in `tests/test_terraform_output.py`, plus 5 expected failures.
