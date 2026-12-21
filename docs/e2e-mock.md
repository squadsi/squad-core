# Scripted end-to-end run (mock model + local git host)

`scripts/ci/e2e_mock.sh` runs the whole product loop with no network, no
GitHub and no model key:

1. a bare git repo `demo/api` (a tiny Python HTTP app) on the **local git host**
   (`githost.local`, `SQ_GIT_HOST=local`);
2. the **mock model** (`scripts/dev/mock_openai.py --scenario`) as a keyless
   provider on every stage — scenario fixtures in
   `scripts/dev/scenarios/health_endpoint.json` return a valid discovery report,
   root cause, spec, coverage verdict, plan and executor edits;
3. operator + project, then `squad run "Add a GET /health endpoint…" --repos demo-api --yes`:
   analysis → plan message → the CLI answers **[Y]** (✅) → execution →
   push to the local bare repo → **pull request record**
   (`local://demo/api/pull/N`) → Squad's build/test gate in the **builder**
   service (`compileall` build + `pytest`, sandboxed, demoted uid) →
   Squad's verdict: **verified** (out of draft, "✅ Ready for review — build
   verified") or **unverified** (draft, why on the PR);
4. the spec has two todos — the code change and a **test todo** (the request
   says "and add a test for it"; only test todos may write tests), so the PR
   carries `tests/test_health.py`;
5. the driver asserts the PR exists, waits (`SQ_E2E_VERDICT_WAIT`, 300 s) for
   Squad's verdict, requires **VERIFIED** (`SQ_E2E_REQUIRE_VERIFIED=1`, default),
   prints the diff, and independently starts the PR head and calls `GET /health`.

```bash
scripts/ci/e2e_mock.sh                      # build if needed, run, assert, tear down
KEEP=1 scripts/ci/e2e_mock.sh               # leave the stack up (project sqe2e)
DOCKER_COMPOSE="sudo docker compose" …      # if docker needs sudo
SQ_E2E_COMPOSE=1 pytest -m e2e services/agent/tests/test_e2e_mock_compose.py
```

CI: `.github/workflows/e2e-mock.yml` (transcript uploaded as an artifact).
A recorded transcript: `docs/examples/e2e-mock-transcript.txt`.

## How it is wired

- `docker-compose.e2e.yml` — internal network, the `mock` service, the agent
  code mounted from the checkout (no rebuild per change), a volume for the bare
  repos and workspaces, `SQ_CHANNELS=web,log`, and the **builder** (same
  volume at the same path as the worker, `BUILDER_URL=http://builder:8500`,
  `SQ_BUILDER_TOKEN` generated per run by the script).
- `githost.rest_shim` — on a local host the GitHub-shaped calls of the PR
  gates (PR read, body PATCH, check-runs/statuses, ready-for-review mutation)
  are answered by the local git host; a local host has no CI, so the gate's
  evidence is the builder's build + tests.
- `githost.local` — clone / push URLs are `file://` bare repos; a pull request
  is a JSON record + `refs/pull/N/head`; `merge_pull_request` merges with git.
  GitHub token lookups return a placeholder on a local host (no credential exists).
- Scenario rules match on the tool a request offers, the system prompt, the
  prompt text, JSON mode and a `times` budget; templates fill in the project id
  the request talks about. `GET http://mock:18080/scenario` lists the rules that
  fired; `--dump-dir` keeps the last request per tool set for writing fixtures.

## Writing another scenario

Copy `health_endpoint.json`, change the spec / plan / `write_file` contents,
run with `SQ_E2E_SCENARIO=<name>`. Unmatched requests fall back to the mock's
schema-driven answers, so a missing fixture shows up as a validation failure
in the worker log (`docker compose -p sqe2e logs worker`).
