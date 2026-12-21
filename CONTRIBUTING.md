# Contributing to squad-core

Thanks for your interest! squad-core is developed in the open at
[squadsi/squad-core](https://github.com/squadsi/squad-core): questions and ideas go to [Discussions](https://github.com/squadsi/squad-core/discussions),
bugs and feature requests to [Issues](https://github.com/squadsi/squad-core/issues). Please read the [Code of Conduct](CODE_OF_CONDUCT.md).

## Contributor License Agreement (CLA)

> **Required before your first merged PR.** squad-core is licensed under
> [FSL-1.1-ALv2](LICENSE) (licensed by **Nurettin Yasin** (squadsi); each release becomes Apache-2.0 after two years).
> To keep that possible, every contributor signs the [Contributor License Agreement](CLA.md) once.
> You keep the copyright on your work; the CLA gives the licensor the right to ship it under the
> project licence and the future Apache-2.0 licence.

How it works:

1. Open your pull request as usual.
2. The **CLA bot** ([`.github/workflows/cla.yml`](.github/workflows/cla.yml), CLA Assistant Lite)
   comments with a link to [CLA.md](CLA.md) and the CLA check stays pending.
3. Reply on the pull request with exactly:

   ```text
   I have read the CLA Document and I hereby sign the CLA
   ```

4. The bot records your signature (`signatures/version1/cla.json` on the `cla-signatures` branch)
   and the check turns green. Comment `recheck` if it does not update. You sign only once.

**Contributing for your employer?** If your company owns what you write at work, an authorized
person at the company also signs **Part B (Entity CLA)** of [CLA.md](CLA.md) — see "How to sign
Part B" there. Each employee still signs Part A through the bot.

Maintainers: the workflow needs no extra secrets (it uses the built-in `GITHUB_TOKEN`). While the
repository is private it is skipped unless the repository variable `CLA_ENFORCE` is `true`; put the
maintainers' own logins (comma-separated) in the variable `CLA_ALLOWLIST` so they never need to sign
(bots are allowlisted already). A `PERSONAL_ACCESS_TOKEN` secret is
only needed if signatures are moved to another repository.

## Ways to contribute

- **Bugs**: open an issue with the *Bug report* template (no secrets or customer data in logs).
- **Features**: open an issue with the *Feature request* template first, so we can agree on the shape.
- **Security issues**: never in public — see [SECURITY.md](SECURITY.md).
- **Docs**: fixes are always welcome; the index is [docs/README.md](docs/README.md).

## Development setup

```bash
cp .env.example .env                       # secrets (openssl rand -hex 32) + a model key, or use the mock model
docker compose --profile builder up -d --build
```

Unit tests and lint (from `services/agent`):

```bash
python -m venv .venv && . .venv/bin/activate
pip install --no-deps --require-hashes -r requirements-test.lock
pytest -q -m "not integration and not e2e"
ruff check .
```

End-to-end, offline (mock model, local git host, builder; ends with a **verified** PR):

```bash
scripts/ci/e2e_mock.sh            # KEEP=1 to leave the stack up; see docs/e2e-mock.md
```

Admin UI (`apps/admin`): `npm ci && npm test && npm run build`.

No paid model calls are needed for development: `scripts/dev/mock_openai.py` is an
OpenAI-compatible mock (scripted scenarios in `scripts/dev/scenarios/`).

## Rules for every PR

1. **No customer data.** `scripts/ci/check_denylist.sh` blocks customer names, domains and account ids. Use `acme` / `example` in fixtures.
2. **No secrets.** gitleaks runs on every PR (`.gitleaks.toml`). Use obvious fakes in tests.
3. **No hidden model fallbacks.** A missing model, key or capability fails with a clear error. Fallback chains are opt-in.
4. **Core stays self-hostable.** Core must not import add-ons or hosted-only services (`tests/test_core_addon_boundary.py`), must not name chat platforms (`tests/test_core_no_platform_names.py`), and talks to people only through `channels.ChannelAdapter`.
5. **Ratchets.** God-module size, silent excepts and the flag registry are ratcheted (`tests/test_code_ratchets.py`): new `SQ_*` flags go into `flags/registry.py`; swallowed errors get logged.
6. **Tests with behaviour changes.** Keep `ruff check` clean. Fill in the PR template checklist.

## Calling the admin API locally

```bash
curl -H "X-Admin-Token: $ADMIN_WEB_TOKEN" http://localhost:8000/api/setup/status
```
