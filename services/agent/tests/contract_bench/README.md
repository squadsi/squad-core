# Contract-engine benchmark fixtures

Synthetic producer/consumer pairs (never customer code). One directory per case:

- `case.json` — the locked contract, the stack tag, and the label:
  `expected` ∈ MATCH / DRIFT / UNKNOWN; for DRIFT a `kind` ∈ wrong_path,
  wrong_method, missing_endpoint, envelope_mismatch, request_body_mismatch,
  wrong_service, stale_contract (both code sides agree, the contract differs).
  `partial` marks files whose diff is only a hunk (the rest of the file is
  outside the change, like a real edit).
- `producer/`, `consumer/` — the files each party's todo changed (fed as git diffs).
- `producer_ctx/`, `consumer_ctx/` — unchanged repo files the pipeline can read.

Run: `python scripts/contract_bench.py [--json out.json]` (from services/agent).
Outcome = the commit status the engine would post: failure → RED,
"Couldn't verify" → GREY, success → GREEN.

## Extended set (P2) — `fixtures_ext/`

29 more synthetic cases (generated, never customer code) for the P2 checks:
response envelopes (DRF `api_response` helper, C# `Ok(new { success, data })`,
Express, FastAPI `response_model`, Django `JsonResponse`), request bodies
(Pydantic, DRF serializers, C# `[FromBody]` + `[Required]`, zod), target-service
binding (settings defaults, Angular `environment.ts`, constructor-injected base
URLs), three-way stale contracts (route / envelope / request), the full-file
fallback, plus MATCH precision guards and one honest hard case
(`ext_ts_wrong_service_unknown_routes`: the bound service's routes are unknown,
so wrong_service is NOT provable and the engine stays GREEN).

Optional `case.json` keys: `projects` (name the parties / add other services
of the tenant) and `atlas` (`{project_id: [[method, path], ...]}` = what each
project already serves).

Run: `python scripts/contract_bench.py --fixtures tests/contract_bench/fixtures_ext`.

## GREY root-cause set (P2b) — `fixtures_grey/`

20 synthetic cases (generated, never customer code), one or more per root cause of
the 12 GREY verdicts in the 2026-10-22 prod replay, each with its truthful label:
dynamic-but-resolvable consumer paths (TS path-param helper around a route constant,
`const url = base + CONST.replace(..)`, endpoints-map URL builders, Python
`_svc_url(CONST)` helpers — MATCH and wrong-path DRIFT twins), producer routes that
pre-exist in an unchanged controller / router (atlas gap or empty atlas; plus the
DRIFT twin where the route exists nowhere), a contract naming the wrong producer
while another spec project built the route, consumer calls inside unchanged
service files reached from the changed code (one and two hops), endpoint URLs
configured in `.env` / settings bound to the producer by host, and two honest
UNKNOWNs (the consumer only advertises the path; an SDK client fetches a URL
resolved at runtime).

Optional keys: `producer_repo/` / `consumer_repo/` (unchanged checkout files the
pipeline is NOT given as a diff — the product's `read_party_full_files` decides
what it reads from the materialised checkout) and `parties`
(`[{dir, project_id, name, todo_id, todo_idx}]` — more todos of the spec).

Run: `python scripts/contract_bench.py --fixtures tests/contract_bench/fixtures_grey`.

### P5.5 additions (grey set)

`grey_cs_field_dropped_producer_failed` (the spec_984af46a pattern): the producer
todo that would add `englishName` to the request DTO failed and delivered no diff;
`POST /api/courses/course` already exists in the producer checkout, so the
consumer's new field is silently dropped by the server → DRIFT
`request_body_mismatch` (was: GREEN here, "never built" in prod). Its MATCH twin
`grey_cs_field_declared_producer_failed` (the DTO already declares the field)
guards precision.

## Jev shadow (P4)

With `TYPESAFE_API_KEY` set, the bench also runs the Jev grey-zone hook
: each row gets a `jev` field (Jev's
answer, the cited `file:line`, whether the evidence verified, tokens, latency).
Shadow never changes the outcome; contract-jev on` may only turn GREY into
GREEN. Without a key the hook is a no-op (CI).

## Owner gate (failing CI test)

`tests/contract_bench/test_contract_bench_gate.py` fails unless EVERY set (original, extended, grey) shows
RED recall >= 0.86, RED precision >= 0.95 and grey rate <= 0.10. The original 54
labels are frozen in `baseline.json` (`labels_original`).
