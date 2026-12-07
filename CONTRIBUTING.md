# Contributing to Rosetta

Thank you for helping. Bug reports, new metric mappings and test evidence are all welcome.

## Ground rules

- **Public and synthetic data only.** Never commit real dashboards, alert rules, entity names, credentials,
  tokens or tenant IDs from any organisation. Anonymise anything drawn from a real estate before sharing it.
- **Safety first.** Rosetta must never fire more often than the source tool, and it must never drop an item
  silently. Anything uncertain is written with `deploy: false` (Terraform) or `skip: true` (Monaco) and flagged
  `Requires_Manual_Review`.
- **Source systems are read-only.** The HTTP client refuses every method except GET and the two login calls.
  Do not weaken that.

## Getting started

```bash
pip install -r requirements.txt
python scripts/fetch_real_dashboards.py    # public Grafana dashboards used by the evidence tests
python -m pytest -q
```

## Making a change

1. Open an issue first for anything larger than a small fix, so the approach can be agreed.
2. Add or update tests. Most mapping changes need a row in `rosetta/*.csv` and a test showing the translation.
3. If your change moves a measured figure, re-run the evidence script (`scripts/evidence_*.py`) and update the
   matching `docs/evidence-*.md`.
4. Run `python -m pytest -q` and `python -m dtmigrate validate out/demo` before opening a pull request.
5. Keep documentation in plain UK English.

## Adding a metric mapping

Mappings live in `rosetta/metric_map.csv` (Grafana/Prometheus), `rosetta/label_map.csv` and
`rosetta/appd_metric_map.csv`. Each row records the target metric, units, threshold conversion and a confidence.
Mark a row `low` confidence unless you have confirmed it against a real Dynatrace tenant, and say how you
confirmed it in the pull request.

By contributing you agree that your contribution is licensed under the Apache License 2.0 (see `LICENSE`).
