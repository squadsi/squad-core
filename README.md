<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.svg">
    <img alt="squad-core — an AI software team you run yourself" src="docs/assets/banner-light.svg" width="880">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/squadsi/squad-core/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/squadsi/squad-core/actions/workflows/ci.yml/badge.svg?branch=main"></a>
  <a href="https://github.com/squadsi/squad-core/actions/workflows/e2e-mock.yml"><img alt="e2e (offline, VERIFIED PR)" src="https://github.com/squadsi/squad-core/actions/workflows/e2e-mock.yml/badge.svg?branch=main"></a>
  <img alt="Self-hosted" src="https://img.shields.io/badge/self--hosted-docker%20compose-0b0d12?style=flat-square">
  <img alt="Any model" src="https://img.shields.io/badge/models-any%20provider%20·%20your%20key-F04E23?style=flat-square">
  <img alt="Telemetry" src="https://img.shields.io/badge/telemetry-off%20by%20default-475467?style=flat-square">
  <a href="https://squadsi.github.io/squad-core/"><img alt="Docs" src="https://img.shields.io/badge/docs-EN%20·%20Türkçe%20·%20العربية%20·%20简体中文%20·%20한국어%20·%20日本語-175cd3?style=flat-square"></a>
  <a href="https://github.com/squadsi/squad-core/blob/main/LICENSE"><img alt="Licence: FSL-1.1-ALv2" src="https://img.shields.io/badge/licence-FSL--1.1--ALv2-2563eb?style=flat-square"></a>
</p>

**Describe a change in plain language.** squad-core plans it against your real codebase, waits for
your approval, writes the code on a branch, builds and tests it in a sandbox, and opens a pull
request that says whether it was **verified**.

<p align="center">
  <img alt="squad run: request → plan → approval → 2 steps → pull request → VERIFIED (the real offline end-to-end run)" src="docs/assets/cli-run.svg" width="880">
</p>
<p align="center"><sub>The real offline end-to-end run CI executes on every change — mock model, local git host, sandboxed builder (<a href="docs/examples/e2e-mock-transcript.txt">transcript</a>).</sub></p>

> **Status:** pre-1.0 preview. APIs and configuration may still change between releases.

## Why squad-core

- 🏠 **Your code stays on your machines** — Docker Compose on your host; your repos, your Postgres, your keys; ports bind to 127.0.0.1.
- 🔑 **Any model, your key** — OpenAI, Anthropic, DeepSeek, GLM, Kimi, xAI, OpenRouter, or a local OpenAI-compatible server (Ollama, vLLM, LM Studio). One model per stage; presets for **cheapest**, **best-quality**, **all-chinese** and **fully-local**.
- 🚫 **No hidden fallback** — a missing model, key or capability is a clear error, never a silent swap.
- ✅ **Verified, not just generated** — every PR goes through a build + test gate in a sandboxed builder and leaves draft only when it passes.
- 🧭 **You stay in control** — plan approval before any code; PRs for review; nothing merged for you.
- 🗺️ **Knows your codebase** — the Atlas index (symbols, routes, tables, cross-repo links); semantic search optional, keyword mode needs nothing.
- 📊 **Measured** — tokens and list-price cost per stage, model and project; an opt-in benchmark across models.

## How it works

```mermaid
flowchart LR
  A([Request]) --> B[Analyze<br/>Atlas-grounded] --> C[Plan<br/>todos + Done when] --> D{Approve?}
  D -->|✅| E[Execute<br/>on a branch] --> F[Draft PR] --> G[Verify<br/>build + tests in builder]
  D -->|📝| C
  G -->|green| H([✅ Ready for review])
  G -->|red| I([Stays draft, says why])
```

## Quickstart (5 commands)

**Requirements:** a host with Docker Engine + Compose v2, ~15 GB free disk (the
builder image is ~6 GB), `python3` and `openssl` on the host, one model API key (or a local
OpenAI-compatible model server), and a git host: a GitHub App you create from
[`github-app-manifest.json`](github-app-manifest.json), or `SQ_GIT_HOST=local` for an offline trial.

```bash
git clone https://github.com/squadsi/squad-core.git && cd squad-core
cp .env.example .env && $EDITOR .env    # ADMIN_WEB_TOKEN, ADMIN_JWT_SECRET, POSTGRES_PASSWORD, SQ_BUILDER_TOKEN
                                         # (openssl rand -hex 32), DEEPSEEK_API_KEY, SQ_OPERATOR_EMAIL,
                                         # a git host (GITHUB_APP_* or SQ_GIT_HOST=local)
docker compose --profile builder up -d --build
docker compose exec agent python -m tools.first_run preset apply cheapest   # DeepSeek for every stage
SQUAD_TOKEN=<ADMIN_WEB_TOKEN> bin/squad run "Add a GET /health endpoint" --repos my-api
```

With a **GitHub App**, bind its installation once before the first run (the first command lists
your App's installations, the second binds one):

```bash
docker compose exec agent python -m tools.first_run github-install
docker compose exec agent python -m tools.first_run github-install --installation-id N
```

Register `my-api` as a project first (Admin UI → **Projects**, or `POST /api/projects`). The Admin UI
is at <http://localhost:3002/ops> (sign in with `ADMIN_WEB_TOKEN`; start at **Setup**);
`docker compose exec agent python -m tools.first_run check` exits 0 when setup is complete. Other
presets: `best-quality` (Anthropic), `all-chinese` (DeepSeek + Kimi + GLM), `fully-local` (Ollama).
Try the whole loop offline first, no key needed: `scripts/ci/e2e_mock.sh`.
Full walkthrough: [Quickstart](https://squadsi.github.io/squad-core/quickstart/) ·
[Self-hosting](https://squadsi.github.io/squad-core/guides/self-hosting/).

## Documentation

**<https://squadsi.github.io/squad-core/>** — English and **[Türkçe](https://squadsi.github.io/squad-core/tr/)** first, plus [العربية](https://squadsi.github.io/squad-core/ar/), [简体中文](https://squadsi.github.io/squad-core/zh-cn/), [한국어](https://squadsi.github.io/squad-core/ko/) and [日本語](https://squadsi.github.io/squad-core/ja/), with local search per language.
The source is in [`docs-site/`](docs-site/); build and serve it locally with
`npm --prefix docs-site ci && npm --prefix docs-site run build && npm --prefix docs-site run serve` (then open <http://127.0.0.1:4321/squad-core/>).

| | |
|---|---|
| [Introduction](https://squadsi.github.io/squad-core/introduction/) · [Quickstart](https://squadsi.github.io/squad-core/quickstart/) | what, why, how it works |
| [Concepts](https://squadsi.github.io/squad-core/concepts/pipeline/) | pipeline, projects & contracts, approvals, verification, Atlas, channels, single tenant |
| [Models](https://squadsi.github.io/squad-core/models/overview/) | providers, presets, capabilities, costs |
| [Guides](https://squadsi.github.io/squad-core/guides/atlas/) | Atlas deep dive, Admin UI, builder & security, telemetry, self-hosting, benchmark |
| [Results](https://squadsi.github.io/squad-core/results/real-issues/) | two real open-source issues, solved and verified |
| [Reference](https://squadsi.github.io/squad-core/reference/configuration/) | configuration (generated: every env var), CLI |

## What you get

- **The multi-stage engine** — intake, clarification, spec, plan, per-step execution, build/test gates, PR with evidence (API + worker).
- **Admin UI** — Setup wizard, chat with Squad + the outbox, projects, requests, models, costs, health.
- **`bin/squad`** — a stdlib-only terminal client: `squad run`, `squad chat`, `squad admin create`.
- **Sandboxed builder** — demoted uid, allow-listed env, no Docker socket by default.
- **Channels** — web outbox, log and webhook built in; chat platforms are add-ons behind one `ChannelAdapter` interface.

Not included: billing, a customer portal, hosted chat bridges, cloud build offload and hosted previews — those belong to the hosted Squad product.

## Development

```bash
cd services/agent && python -m venv .venv && . .venv/bin/activate
pip install --no-deps --require-hashes -r requirements-test.lock
pytest -q -m "not integration and not e2e" && ruff check .
scripts/ci/e2e_mock.sh                       # offline end to end → VERIFIED PR (from the repo root)
```

More: [TESTING.md](TESTING.md), [CONTRIBUTING.md](CONTRIBUTING.md) (CLA required), [ARCHITECTURE.md](ARCHITECTURE.md),
[SECURITY.md](SECURITY.md), [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Licence

squad-core is licensed under the **Functional Source License, Version 1.1, ALv2 Future License**
([FSL-1.1-ALv2](LICENSE), SPDX identifier `FSL-1.1-ALv2`; text from <https://fsl.software>). Licensed by **Nurettin Yasin** (squadsi).

- ✅ Use it, self-host it, modify it and redistribute it — at your company too — for any purpose
  **except a competing use** (offering squad-core, or a substantially similar product, to others as a
  commercial product or service).
- ✅ Internal use, non-commercial education and research, and professional services for a licensee are
  explicitly permitted.
- 🔓 Every release **becomes Apache-2.0** two years after it is published.

Contributions are accepted under the [Contributor License Agreement](CLA.md) — see
[CONTRIBUTING.md](CONTRIBUTING.md). Third-party components keep their own licences
([THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)).

---

<p align="center"><sub>Made with ❤️ in Istanbul · İstanbul’da ❤️ ile yapıldı</sub></p>
