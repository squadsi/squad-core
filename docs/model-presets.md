# Model presets — which model runs which stage

squad-core ships **no default model**. Every pipeline stage (planning,
spec_generation, execution, classification, …) needs a model before setup is
complete; a stage without one raises `ModelNotConfigured` with a hint instead
of silently calling something you did not choose.

A **preset** maps the three stage *tiers* to one model each:

| Tier | Required | Needs | Stages (examples) |
|---|---|---|---|
| reasoning | yes | tool calls | planning, analysis, spec_generation, discovery, validation, escalation |
| coding | yes | tool calls | execution, bug_fix, refactor, ci_setup, exploration |
| light | yes | — | classification, dialogue/intent classification, summaries |
| vision | no | images | screenshot review (only when a preset sets it) |

## The presets (`services/agent/model_presets/presets.json`)

| Preset | reasoning | coding | light | Key(s) to set in `.env` |
|---|---|---|---|---|
| `cheapest` | DeepSeek V4 Flash | DeepSeek V4 Flash | DeepSeek V4 Flash | `DEEPSEEK_API_KEY` |
| `best-quality` | Claude Opus 5.5 | Claude Sonnet 5.5 | Claude Haiku 5.5 | `ANTHROPIC_API_KEY` |
| `all-chinese` | DeepSeek V4 Pro | Kimi K2.7 Code | GLM-4.5-Air | `DEEPSEEK_API_KEY`, `MOONSHOT_API_KEY`, `ZHIPU_API_KEY` |
| `fully-local` | Qwen3-Coder 30B | Qwen3-Coder 30B | Qwen3 8B | none (Ollama / vLLM / LM Studio at `local_openai`) |
| `deepseek-pro` | DeepSeek V4 Pro | DeepSeek V4 Pro | DeepSeek V4 Flash | `DEEPSEEK_API_KEY` |
| `claude` | Claude Sonnet 5.6 | Claude Sonnet 5.6 | Claude Haiku 5.5 | `ANTHROPIC_API_KEY` |
| `claude-plan-deepseek-code` | Claude Sonnet 5.6 | DeepSeek V4 Pro (static repair: Claude Sonnet 5.6) | DeepSeek V4 Flash | `ANTHROPIC_API_KEY`, `DEEPSEEK_API_KEY` |
| `claude-opus-plan` | Claude Sonnet 5.6 (planning, spec, repair: Claude Opus 5.6) | Claude Sonnet 5.6 | Claude Haiku 5.5 | `ANTHROPIC_API_KEY` |

A preset may also carry `"stages": {stage: provider_id/model}` — per-stage overrides applied after the tier
mapping (`claude-plan-deepseek-code`: the `static_repair` stage on Claude Sonnet 5.6; `claude-opus-plan`:
`planning`, `spec_generation`, `static_repair` on Claude Opus 5.6). `requirements_check` (reasoning tier) checks the
request's items against the plan and the diff; `static_repair` (coding tier) repairs new static-check errors, failing
tests, missing requested items and a broken clean-environment import.

Prices are public list prices with a date and source (`prices.json`);
`models.json` records per-model capabilities (tools, JSON mode, vision, context,
max output). The data files are the single source — edit them, not code.

## Apply a preset

Admin UI: **Setup → Pick a preset → Apply** (shows missing providers / key
variable names before you apply). Terminal:

```bash
docker compose exec agent python -m tools.first_run preset list
docker compose exec agent python -m tools.first_run preset apply cheapest
docker compose exec agent python -m tools.first_run check     # exit 0 = every required stage usable
```

API (admin token): `GET /api/setup/presets`, `POST /api/setup/presets/{name}/apply`
(audited as `models.preset_apply`).

`preset apply` then makes **one tiny live call per preset model**, sent the way
the stages send it (temperature 0 through the per-model parameter policy), and
exits 1 naming the model and its stages when a call fails; `--no-smoke` skips
it. Models that accept only their default temperature are marked in
`models.json` (`"temperature": "omit"` or `"fixed_1"`); the LiteLLM wrapper
then drops or pins the parameter on every call (Claude Opus 5.6 rejects
`temperature=0`, which used to break `claude-opus-plan` at the first spec call).

Applying writes `stage_model_config` — one row per stage, **no hidden
fallback chain**. Add fallbacks yourself in **Models → per stage** if you want
them (the chain walker then tries rung 2 when rung 1 fails), or set
`SQ_MODEL_FALLBACK=on`.

## One model for everything (quick test)

```bash
docker compose exec agent python -m tools.first_run use-model --provider <provider_id> --model <model>
```

## Your own provider

Admin → **Models → Providers → Add**: kind `openai_compatible` (any
OpenAI-style endpoint), `anthropic_direct`, or `bedrock` / `bedrock_mantle`;
the **name** of the env var that holds the key (or `NONE` for keyless local
servers). **Test** sends one tiny prompt and reports latency and tokens.

## Capabilities — checked from the list, not the model name

The resolver reads what a model can do from `services/agent/model_presets/models.json`
(`"<provider_id>/<model>"` → `tools`, `json_mode`, `vision`, `context_tokens`,
`max_output_tokens`, `source`). Each tier in `presets.json` says what its stages **need**
(`reasoning` / `coding`: `tools`; `vision`: `vision`; optional `min_context_tokens`).

- A stage pointed at a model that is **listed without** a needed capability fails with a clear error
  (`ModelCapabilityMissing`), e.g. *stage 'visual_review' (vision tier) needs vision, which model
  deepseek_direct/deepseek-v4-flash does not support … Pick a model that has it for this stage*.
- With `SQ_MODEL_FALLBACK=on` the chain walks past incapable models instead.
- Output caps come from `max_output_tokens` (no more `"deepseek" in name` rules); a model not in
  the list gets the conservative default.
- **Your own models** (Ollama, vLLM, a proxy): describe them in a JSON file with the same shape and
  point `SQ_MODELS_FILE` at it — it is merged over the shipped list:
  ```json
  {"models": {"ollama_local/qwen3-coder": {"provider_id": "ollama_local", "model": "qwen3-coder",
     "tools": true, "json_mode": true, "vision": false, "context_tokens": 131072, "max_output_tokens": 8192,
     "source": "my notes"}}}
  ```
- A model in neither list is **unknown**: allowed with a one-time warning (default), or refused on
  stages that need a capability with `SQ_MODEL_CAPS_UNKNOWN=refuse`.

## Benchmark (same tasks on every model)

`scripts/bench/run_bench.sh` runs the task set in `scripts/bench/tasks.json` on the models you
list and records success, time, tokens and list-price cost — see `scripts/bench/README.md`.

## Embeddings (optional)

Atlas works without embeddings (text search). To enable semantic search set
`SQ_EMBEDDINGS_PROVIDER` (`openai_compatible` / `local` / `bedrock`),
`SQ_EMBEDDINGS_MODEL`, and `SQ_EMBEDDINGS_DIM` to the model's vector size
(1024 default; e.g. 768 for nomic-embed-text, 1536 for text-embedding-3-small).
After changing the size: `python -m tools.embeddings reindex` (resizes the
pgvector columns, re-embeds Atlas nodes) — `python -m tools.embeddings status`
shows the configured size, the column sizes, the model's real size and how many
rows are embedded.
