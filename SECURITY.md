# Security policy

## Reporting a vulnerability

**Please do not open a public issue, discussion or pull request for a security problem.**

Report it privately, in this order of preference:

1. **GitHub private vulnerability reporting** — on this repository: *Security → Report a vulnerability*.
2. **E-mail** — nour@squadcode.ai (PGP on request).

Please include:

- what is affected (component and version / commit),
- the impact (what an attacker can do) and the preconditions,
- steps to reproduce or a proof of concept,
- any fix or mitigation you suggest.

### What happens next

| Step | Target |
|---|---|
| Acknowledgement | within 2 business days |
| First assessment (severity, affected versions) | within 5 business days |
| Fix or mitigation for critical / high issues | as fast as possible, normally within 30 days |
| Public advisory (GitHub Security Advisory, CVE when applicable) | when a fixed release is available, coordinated with you |

We credit reporters in the advisory unless you prefer to stay anonymous. We will not take
legal action against good-faith research that respects this policy: test only against your
own installation, do not access other people's data, do not degrade services, and give us
reasonable time to fix before disclosure (90 days by default).

## Supported versions

squad-core is pre-1.0: only the latest `main` / latest release receives security fixes.

## Scope

In scope: everything in this repository — the agent API and worker (`services/agent`), the
builder sandbox (`services/builder`), the admin UI (`apps/admin`), the CLI (`cli/`), the
compose files and the migrations.

Out of scope: vulnerabilities in third-party model providers or in your own infrastructure,
denial of service by volume, findings that need a compromised host or a malicious operator.

## How squad-core is secured (summary)

- **Admin access**: `ADMIN_WEB_TOKEN` (static, from `.env`) or scoped, revocable service tokens
  (`python -m tools.first_run admin-token`; only the SHA-256 is stored). Admin JWTs are signed with
  `ADMIN_JWT_SECRET`. There are no default super-admin e-mails.
- **Ports**: compose binds every port to `127.0.0.1`; put a TLS reverse proxy in front for remote access.
- **Secrets**: model keys stay in environment variables; Squad stores only their **names**.
  gitleaks runs on every push (history + tree, `.gitleaks.toml`).
- **Builder sandbox**: untrusted build/test commands run in the separate `builder` container as a
  demoted uid with no supplementary groups, no access to the builder token, cwd clamped to the
  workspaces volume, process-group timeouts, and **no Docker socket** unless you opt in
  (see [docs/builder-sandbox.md](docs/builder-sandbox.md)).
- **No hidden model fallback**: a stage without a usable model fails with a clear error.
- **Telemetry**: off by default; when enabled, counts only ([docs/telemetry.md](docs/telemetry.md)).
- **Customer data**: CI blocks known customer names / domains / account ids (`scripts/ci/check_denylist.sh`).
- **Data deletion**: `python -m tools.data delete --project ID | --request ID | --all` removes a project's,
  one request's or all stored work data (database rows, clones, indexes, caches); a dry run unless `--yes`,
  one audit line without content ([guide](https://squadsi.github.io/squad-core/guides/data-deletion/)).

## Hardening checklist for operators

- [ ] Generate `ADMIN_WEB_TOKEN`, `ADMIN_JWT_SECRET`, `POSTGRES_PASSWORD` and `SQ_BUILDER_TOKEN` with `openssl rand -hex 32`.
- [ ] Keep the compose ports on 127.0.0.1; expose only a TLS proxy.
- [ ] Give the GitHub App the minimum permissions in `github-app-manifest.json`; install it only on the repos Squad works on.
- [ ] Do not mount the host Docker socket into the builder unless you need Docker builds (prefer the rootless dind profile).
- [ ] Back up the `pgdata` volume; rotate tokens when an operator leaves.
