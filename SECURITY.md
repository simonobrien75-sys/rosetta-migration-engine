# Security policy

## Reporting a vulnerability

Please report security issues privately through GitHub's **Report a vulnerability** button on the repository's
Security tab, not in a public issue. Include steps to reproduce and the version or commit affected.

Rosetta is maintained in spare time, so expect an acknowledgement within 5 working days. Fixes are released as
soon as practical.

## Design controls

- Credentials are read only from environment variables. They are never logged, written to output or included
  in error messages, and URLs containing `user:pass@` are rejected.
- API mode is read-only by construction: the HTTP client allows only GET plus the two login calls, and never
  follows redirects.
- Rosetta never deploys anything itself. Deployment is a separate, reviewed `terraform plan` / `apply` step.

See `docs/security-summary.md` and `docs/security-assessment.md` for the full self-assessment.
