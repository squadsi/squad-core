# Benchmark harness (P0-12)

The same task set on every model: success, time, tokens and cost per (model, task),
to JSON + a markdown table.

```bash
scripts/bench/run_bench.sh                       # mock model: free, offline — proves the harness
scripts/bench/run_bench.sh --tasks health_endpoint
# real models (spends money — needs the provider keys in .env and network):
SQ_E2E_EXTRA_COMPOSE=docker-compose.bench-online.yml SQ_BENCH_ALLOW_PAID=1 \
  scripts/bench/run_bench.sh --models deepseek_direct/deepseek-v4-flash,anthropic_api/claude-sonnet-5-5
```

- **Stack**: the e2e stack (`docker-compose.e2e.yml`: local git host, builder, mock model) booted by
  `scripts/ci/e2e_mock.sh` with `SQ_E2E_DRIVER=bench/bench_driver.py …`.
- **Tasks**: `tasks.json` — a tiny repo per task, the request, and an **independent check**
  (commands run on the PR head by the harness, not by Squad). `mock_scenario` names the mock
  fixture; tasks without one are reported `skipped` on the mock model (never faked).
- **Per row**: `status` (pass = PR opened AND the independent check passed), Squad's `verdict`
  (verified = its build/test gate passed in the builder), `seconds` (request → PR),
  `verdict_seconds`, `input_tokens` / `output_tokens` (Squad's `costs` table for the project),
  `cost_usd` (tokens × public list price from `model_presets/prices.json`; `null` when unpriced).
- **Output**: `docs/status/bench/bench-<date>.json` + `.md` (override with `SQ_BENCH_OUT`).
- **Safety**: any provider other than the keyless mock is refused unless `SQ_BENCH_ALLOW_PAID=1`.
  Real-model runs also need network: the e2e network is internal unless
  `docker-compose.bench-online.yml` is added.
- **Adding a task**: append to `tasks.json` (files + request + check); for the mock add a
  scenario in `scripts/dev/scenarios/` (see `docs/e2e-mock.md`).
