# squad-core — Architecture

squad-core is the self-hostable engine of Squad: a request in plain language
becomes a reviewed plan, code changes on a branch, and a draft pull request
that is only marked ready when a build/test gate proves it. One install = one
organisation (single tenant, `tenant_default`); every external service is
optional or pluggable.

## The pipeline (one request → one verified-or-honestly-unverified draft PR)

```
CLI (bin/squad) · Admin UI chat (/ops/outbox) · webhook / chat add-ons
      │   channels.inbound.submit()  — the only ingress
      ▼
v2/orchestration/spec_orchestrator.py      ← sessions + states (v2/states.py mirrors the DB CHECKs)
      │   intake → spec_generating → spec_pending_approval → executing → terminal
      ▼
v2/agents/discovery/ + diagnosis/          ← read-only grounded exploration (tools over the checkout + Atlas)
      ▼
v2/agents/spec_generator.py                ← the spec: todos, edit/reference projects, acceptance criteria
      ▼
v2/validators/*  + intent_coverage judge   ← checks reconciled to one ship / repair / ask-one-question verdict
      ▼
plan approval (text action lines / cards)  ← nothing is written before a human says ✅ (or the opt-in auto-approve)
      ▼
v2/orchestration/spec_pipeline_v2.py       ← per-todo driver: plan (submit_plan) → execute → verify
      ▼
claude_runner.run_claude_code()            ← litellm tool loop (read/write/bash, no git); framework owns git
      ▼
agent/ci/preflight.py + builder (/run)     ← build + tests in the sandboxed builder (docs/builder-sandbox.md)
      ▼
pr_lifecycle/ + githost/                   ← branch, commits, DRAFT PR; ready only when the gate passes
```

Every state change is a message to the requester through **channels** (below).
Recovery (`v2/recovery_agent.py`) resumes or honestly fails non-terminal
sessions after a restart.

## Channels — how core talks to people

`channels/` (`ChannelAdapter`, `OutboundMessage`, `deliver()`). Built in:
`web` (the outbox the Admin UI chat and the CLI read), `log`, `webhook`.
Chat platforms are **add-ons** (`services/agent/addons/` or a package exposing
the `squad_core.channels` entry point) enabled with `SQ_CHANNELS`.

Core never names a platform. What differs between chats is a capability of the
conversation's adapter: `threads`, `reply_quotes`, `person_chat`,
`phone_addressed`, `project_prefix`, `single_card_digits`,
`replies_via_send`, `markup` (a `MarkupDialect`), `max_message_chars`,
`status_reactions` / `step_reactions` / `stage_reactions`,
`display_name`, plus optional hooks `present_card`, `update_card`,
`send_to_person`, `resolve_actor`, `person_handles`, `format_links`.
Two tests enforce the boundary: `tests/test_core_addon_boundary.py` (core
never imports add-ons) and `tests/test_core_no_platform_names.py` (no platform
name in core strings, SQL, identifiers or module names). Details:
`docs/architecture/CHANNELS.md`.

## Git hosts

`githost/`: `GitHubHost` (GitHub App or token; the default) and
`LocalGitHost` (`SQ_GIT_HOST=local`, `SQ_LOCAL_GIT_ROOT`) — bare repositories
on disk, pull requests as JSON records (`local://owner/repo/pull/N`), merges
with plain git. Clone / push URLs, default branch, PR open/find go through it,
which is how the scripted end-to-end run works without network or GitHub
(`docs/e2e-mock.md`).

## Models

Single source of truth: `stage_model_config` (priority-ordered chain per
stage) resolved by `v2/stage_models.py`; everything runs through litellm. No
hosted default model: a stage without a usable model raises
`ModelNotConfigured`. Presets as data in `model_presets/` (`presets.json`,
`models.json` capabilities, `prices.json`) — see `docs/model-presets.md`.
Providers: any OpenAI-compatible endpoint (DeepSeek, Kimi, GLM, Qwen, xAI,
OpenRouter, Ollama / vLLM / LM Studio), Anthropic direct, optional Bedrock.
Keys stay in env vars; the DB stores only the variable name.

## Embeddings / Atlas

Atlas (`atlas/`) indexes code into `project_atlas` (+ `code_embeddings`,
`atlas_topics`) with pgvector. The vector size is configuration
(`SQ_EMBEDDINGS_DIM`, default 1024) applied by alembic 115 and
`python -m tools.embeddings reindex` (`atlas/vector_schema.py`). Embeddings
can be off (`SQ_EMBEDDINGS_PROVIDER=off`): Atlas then falls back to text search.

## Storage & processes

Postgres + pgvector (alembic migrations in `services/agent/alembic/versions/`),
Redis (cache, locks, web outbox shared by API + worker), ARQ worker
(`job_queue/worker.py`), FastAPI API (`main.py`, routers via
`router_registry.py`), Next.js Admin UI (`apps/admin`, served at `/ops`),
builder (`services/builder`, sandboxed `/run`). `docker-compose.yml` builds
everything locally; ports bind to 127.0.0.1.

## Feature flags

- `flags/registry.py` — `SQ_*` env flags; every read must be registered
  (`tests/test_code_ratchets.py`).
- `flags/service.py` — DB-runtime flags (`feature_flags`), Admin → Flags.

## House rules (enforced by tests)

`tests/test_code_ratchets.py`: frozen god-modules may not grow, no new silent
excepts, every `SQ_*` flag registered, print budget. Core → add-on import
boundary and the no-platform-names rule (above). `scripts/ci/check_denylist.sh`
and gitleaks run in CI (`.github/workflows/`).
