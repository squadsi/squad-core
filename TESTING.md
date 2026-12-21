# Testing squad-core

Everything below runs without paid model calls. CI runs the same commands
(`.github/workflows/ci.yml`, `e2e-mock.yml`, `secret-scan.yml`).

## Unit tests and lint (`services/agent`)

```bash
cd services/agent
python -m venv .venv && . .venv/bin/activate
pip install --no-deps --require-hashes -r requirements-test.lock
pytest -q -m "not integration and not e2e"      # ~13.7k tests
ruff check .
```

House rules are tests too: `tests/test_code_ratchets.py` (god-modules, silent
excepts, the `SQ_*` flag registry), `tests/test_core_addon_boundary.py` (core
never imports add-ons), `tests/test_core_no_platform_names.py` (no chat-platform
names in core), the log-privacy and API→core boundary tests.

## Secrets and customer data

```bash
gitleaks detect --config .gitleaks.toml          # full history
scripts/ci/check_denylist.sh                     # customer names / domains / ids
```

## End to end, offline

```bash
scripts/ci/e2e_mock.sh        # mock model + local git host + builder -> VERIFIED pull request
scripts/ci/builder_smoke.sh   # the builder sandbox properties (7 checks)
```

See [docs/e2e-mock.md](docs/e2e-mock.md). `KEEP=1` leaves the stack up.

## Admin UI (`apps/admin`)

```bash
cd apps/admin && npm ci && npx tsc --noEmit && npm test
```

## Documentation (`docs-site`)

```bash
cd docs-site && npm ci
npm run check          # config reference up to date + docs-check (env vars, CLI commands, EN/AR parity)
npm run build          # Astro build; starlight-links-validator fails on broken links / anchors
npm run check:links    # crawl dist/ and verify every internal link + #anchor
```
