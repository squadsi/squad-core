# Configuration

Everything is set in `.env` (copy `.env.example`). Keys are only ever read from
the environment (or `*_FILE` Docker secrets); the database stores the **name**
of a key variable, never its value.

| Area | Variables |
|---|---|
| Admin access | `ADMIN_WEB_TOKEN` (or `ADMIN_WEB_TOKEN_FILE`), `SQ_SUPER_ADMIN_EMAILS` (SSO admins) |
| First operator | `SQ_OPERATOR_EMAIL`, `SQ_OPERATOR_NAME` (or `bin/squad admin create`) |
| Model keys | `DEEPSEEK_API_KEY`, `ANTHROPIC_API_KEY`, `MOONSHOT_API_KEY`, `ZHIPU_API_KEY`, `OPENAI_API_KEY`, `OPENROUTER_API_KEY`, … (whichever your providers name) |
| Model behaviour | `SQ_MODEL_FALLBACK` (chain fallback, off), `SQ_DEFAULT_MODEL` / `SQ_DEFAULT_MODEL_PROVIDER` (explicit default, unset), `SQ_MODELS_FILE` (your own model capability list), `SQ_MODEL_CAPS_UNKNOWN` (`allow` / `refuse`) |
| Embeddings | `SQ_EMBEDDINGS_PROVIDER` (off), `SQ_EMBEDDINGS_BASE_URL`, `SQ_EMBEDDINGS_MODEL`, `SQ_EMBEDDINGS_API_KEY`, `SQ_EMBEDDINGS_DIM` (1024) |
| Git host | GitHub App: `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY_FILE`, `GITHUB_APP_WEBHOOK_SECRET`; offline: `SQ_GIT_HOST=local`, `SQ_LOCAL_GIT_ROOT` |
| Channels | `SQ_CHANNELS` (`web,log`), `SQ_CHANNEL_WEBHOOK_URL` / `SQ_CHANNEL_WEBHOOK_SECRET` |
| Builder | `SQ_BUILDER_TOKEN` (required unless `SQ_ALLOW_UNSAFE_BUILDER=true` for local tests) |
| Telemetry (opt-in) | `SQ_TELEMETRY` (off), `SQ_TELEMETRY_ENDPOINT` (unset = nothing sent), `SQUAD_CORE_VERSION` ([docs/telemetry.md](../telemetry.md)) |
| Infra | `POSTGRES_*`, `AGENT_PORT` (8000), `ADMIN_PORT` (3002), `AGENT_WORKERS` |

Every `SQ_*` flag the code reads is registered with its default in
`services/agent/flags/registry.py`; DB-runtime flags are listed in Admin → Flags.
