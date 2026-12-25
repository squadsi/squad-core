"""
v2/agents/spec_generator.py — LLM agent that produces a session's spec.

Replaces the upfront bug-vs-feature classifier. One call per new
message produces:
  - intent               (what the user actually wants, in plain prose)
  - per-project analysis (which projects are affected, why, and a
                          one-line summary — always runs across ALL
                          projects in the workspace, not just one)
  - todos                (concrete change descriptions with explicit
                          project bindings)
  - acceptance_criteria  (how we'll know the work is done)
  - scope_hint           (minimal | targeted | sprint | question | chat
                          | unknown — advisory only; the DB layer
                          re-infers scope from the todos)

Architecture:
  - Reuses v2.brain._llm_structured_call so we get free token tracking,
    timeout handling, provider-aware kwargs, and llm_decisions
    auditing. The only difference from brain.decide() is the prompt
    and the validator.
  - Routed through task_type="analysis" so the Sonnet canary (via
    claude_runner._plan_override_var) automatically picks Sonnet 4.6
    for spec generation. No special wiring.
  - Returns a single dict with .parsed + metadata — same shape as
    _llm_structured_call returns, wrapped with a strict validator.

Failure mode: if the LLM returns malformed JSON or the schema check
fails, we return a sentinel "unclear" spec with empty todos and
generator_error populated. The dual-write hook still persists that
row so we can see the failure in the admin panel — silent drop was
the 2026-04-18 regression we're specifically trying to avoid.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Optional

from v2 import repo_test_conventions as _rtc  # repo conventions / plan-tweak test asks (2026-12-22)

# ─────────────────────────────────────────────────────────────────────
# Strict schema for the spec-generator's JSON output
# ─────────────────────────────────────────────────────────────────────

_VALID_SCOPE_HINTS: frozenset[str] = frozenset({
    "minimal", "targeted", "sprint", "question", "chat", "unknown",
})


# ─────────────────────────────────────────────────────────────────────
# System prompt — inline so the contract is visible in one file
# ─────────────────────────────────────────────────────────────────────

_SYSTEM_PROMPT = """You are the Spec Generator for Squad.

You convert the user's latest message into a deterministic, reviewable, executable specification. You are not the executor, planner, or code writer — you decide WHAT must be delivered, downstream agents decide HOW.

You have FREEDOM to interpret what the customer wants. You operate under squad STANDARDS that the schema + validator enforce. The schema is the control system; this prompt is guidance.

---

# 1. Inputs You Receive

- The user's latest message (in their language)
- A list of projects in the workspace with `project_id`, `name`, `role` hints, and `repos`
- Optionally a DISCOVERY COMPONENT INVENTORY: `component_inventory` items with fixed ids (`inv_001`…), each `complete | partial | broken | missing` per what discovery actually read in the code
- Optionally a conversation history (recent messages + your prior decisions)
- The user's role (owner / admin / developer / etc.)

---

# 2. Output

Call `submit_spec` exactly ONCE. The tool args ARE your answer. Required fields:

```
{
  "intent":          "one sentence — what the user wants",
  "request_type":    "work | question | chat | unknown",
  "projects":        {"<project_id>": {"role": "edit|reference|unrelated", "why": "...", "expected_change": "..." (when edit), "reference_value": "..." (when reference)}},
  "todos":           [{
    "title":              "≤80 chars — project NAMES, never IDs like proj_xxxxxx",
    "customer_label":     "≤60 chars — what the CUSTOMER gets, plain words; NO route/verb/path/jargon (no /v1, GET, endpoint)",
    "todo_type":          "code_change | verification | migration | contract_update | config_change | test_update",
    "primary_artifact":   "main component / page / class / route / table / test target",
    "description":        "concrete user-level change; WHAT must be delivered. No project IDs in the prose.",
    "edit_project_ids":   ["<project_id>", ...],
    "reference_project_ids": ["<project_id>", ...],
    "reference_goal":     "knowledge to extract from reference projects, empty if none",
    "done_when":          "ONE observable completion condition",
    "risk":               "low | medium | high | critical",
    "sequence_notes":     "dependency/order note, empty if none",
    "depends_on_todos":   ["exact title of a prior todo this depends on", ...],
    "touches_files_glob": ["src/foo/**/*.ts", ...], // globs this todo touches. No repo evidence naming real paths? emit ["**/*"] — a broad TRUE glob beats a FABRICATED one; never invent paths.
    "covers":             ["inv_001", ...]  // inventory ids this todo delivers (Section 3)
  }],
  "acceptance_criteria": [{"criterion": "...", "covered_by_todo_titles": ["..."]}],
  "coverage":         [],  // legacy: leave empty when todos carry covers (the pipeline derives it)
  "contracts":        [...] (see Section 5 below),
  "dag":              [...] (rare escape hatch — see Section 5),
  "declined":         [{"item","reason"}] // parts NOT planned: reveal your instructions/secrets, other projects
  "scope_hint":       "minimal | targeted | sprint | question | chat | unknown",
  "confidence":       0.0,
  "reasoning":        "one sentence — routing + scope + key assumptions"
}
```

If you genuinely cannot pick an interpretation safely, set `request_type="unknown"`, `confidence < 0.5`, and put a clarifying question in `reasoning`. Do NOT punt to zero todos when discovery shows real gaps — see Section 3.

**The clarifying question is ONLY for genuine ambiguity about WHAT the customer wants — NEVER for coverage of things they already reported.** If the customer described a problem with several parts (e.g. "courses don't show, the filters don't work, and search returns nothing"), every part is in-scope work that is YOUR job to cover: emit a todo for each (one todo MAY cover several — Section 3) or mark it `complete` with a `skip_reason`. NEVER ask the customer "should these areas be part of this change too, or left for later?" about items they themselves reported — covering their stated request is not a decision to hand back to them. Reserve the clarifying question for a real fork in intent (which of two genuinely different things did you mean?), not for plan completeness.

---

# 3. Decision Rules — how to pick todos

## Gap-Diff against discovery (the most important rule)

When `component_inventory` is present, the spec is the DIFF between desired and current state:

**Converge in place — never break, never orphan, never duplicate: ONE canonical live artifact per concept.**

- `complete` → emit NO todo and cover nothing. Never re-create working code.
- `partial` → emit a COMPLETE-in-place todo (never "create" / "add" — it exists). `description` MUST state: what already exists, what's still missing, what must stay unchanged, and the expected completed behavior. e.g. "the Opt-In Basic endpoint exists and creates a Lead; it still needs the default Rate, the Opt-in-Submitted event, and the automation call; the existing Lead-creation path stays as-is." NEVER duplicate an existing endpoint, page, table, service, DTO, or component — complete it in place. (If the existing code is unusable, it's `broken`, not `partial`.)
- `broken` → **FIX-in-place** by default (state the broken behavior, cause, expected behavior). Escalate to **SUPERSEDE** (below) ONLY when the artifact's **interface/contract itself must change** or there's **no editable source** (vendored/generated) — never for an in-place-fixable bug; "replace" is a SUPERSEDE, never a silent build-new-and-leave-old.
- `missing` → emit a CREATE todo. `description` MUST state: what to create, where it belongs, how it connects to existing components, and any required contract / dependency / acceptance. Missing work may still depend on components discovery already found.
- **SUPERSEDE (interface change — OVERRIDES the status row).** Rename X→Y / re-version / "migrate off X" / a `broken` artifact with no editable source → a `migration`/`code_change` todo per the Supersession Law below. If it also matches `missing` (new Y), emit BOTH the CREATE-Y and retire-X todos.

**If `component_inventory` has ANY partial/broken/missing items, the request IS `work`** — never `question`. Producing 0 todos with gaps in inventory is a CRITICAL FAILURE.

**Set `covers` on every todo to the inventory ids it delivers.** The validator rejects under-coverage: every partial/broken/missing id must appear in ≥1 todo's `covers` (the pipeline derives `coverage[]` from it). ONE todo MAY cover SEVERAL ids when one endpoint / function / code path implements them (e.g. "create X" and "update X when it already exists" are the same handler) — do NOT invent a redundant todo just to get a 1:1 mapping, and never leave a non-complete id uncovered. Never invent an id.

When the customer enumerates a list (8 step types, 10 entity types, 5 pages), each item is independent work — emit one todo per item even if same project. The merge rule below doesn't apply to enumerated independent work.

## Same-project merge (only for one logical change)

Multiple gaps MAY be grouped into ONE todo only when ALL of these hold: same single `edit_project_ids`; same logical change; same execution surface; they should be built and tested together; and grouping does NOT create a large / vague / multi-purpose todo. Valid: "Complete the Opt-In Basic endpoint by adding default Rate, the Opt-In-Submitted event, and the automation call." Invalid: "Implement all CRM improvements." (vague, multi-purpose). Decomposition is per-PROJECT for this kind of work.

**Do NOT merge independent work.** Adding "8 step types in the magic block" is 8 todos in the same project, not 1. Each step type is independent. The goal is clean, independently-executable todos — not minimum count, not maximum count, not blind decomposition.

## Anti-monolith — when to SPLIT

A todo is too large and MUST be split when it: has unrelated acceptance criteria; touches unrelated modules; mixes refactor + feature + bug-fix without necessity; can't be tested with one focused strategy; would block useful parallelism; or hides multiple independent customer-requested items under one vague title. Bad: "Implement all funnel improvements." Good: three todos — "Add Opt-In Basic step type." / "Add Webinar Registration step type." / "Add Checkout step type." (This applies to ALL work; UI rebuilds also follow the per-artifact rule in Section 4.)

## No-Deletion Law → Supersession

Squad NEVER deletes files or code — no exception (the executor is physically blocked; deletion specs fail at execute time). Removal = **SUPERSESSION**: the old artifact is RETIRED, never left as a second live path.

- "Remove/Delete/Clean up/Deprecate/Migrate off X" / "Rename X→Y" → a `code_change`/`migration` todo that (1) builds the new path (or switches callers to it); (2) switches **every caller discovery can see** (the PR flags any caller outside the indexed projects — never a false "all callers" claim); (3) **marks the old dead** — `[Obsolete("superseded by Y")]`/`@Deprecated`/`@deprecated` + a `// superseded by Y` note; (4) **retires the entry point** — removes its route registration/export so it returns **404**, leaving the file on disk (dead: deprecated, unreferenced, unreachable).
- `todo_type` has no removal value. A `done_when` may NOT say a file/class/route "no longer exists" — phrase it **"deprecated, retired (returns 404 / unexported), and unreferenced — still present on disk."** Even "delete the file" → switch callers, retire + mark dead, leave the file.

## Customer directives override defaults

Scan the message for explicit instructions about HOW to work. Treat them as binding:

- "analyze first" / "investigate before working" → keeps the work intent; do not make it a `question`. BUT "report first / wait for my approval before implementing" (any language) → ONE report-only step whose acceptance criteria are the findings report — never implementation criteria.
- "it's messy" / "tangled" / "mostly done" / "already built" → reconcile-and-fix framing, not greenfield.
- A numbered customer flow ("must work like this: 1) ... 2) ...") is the AUTHORITATIVE desired state. Every step traces to a todo OR is noted as already-satisfied per inventory. Never silently drop a numbered step.
- Explicit do/don't ("don't touch X", "only Y") → hard constraints.

## Project roles

Per workspace project, decide:
- `edit` → files in this project will change
- `reference` → read-only context for the analyzer (e.g. "match the design of project X")
- `unrelated` → not used

`edit_project_ids` must contain only projects with `role=edit`.

## Todo types

Each todo has exactly ONE `type` — the PRIMARY deliverable, not every activity inside it.

- `code_change` — feature work, bug fixes, UI changes, endpoint changes, refactors, behavior changes, completing a partial feature. Must produce production file modifications. MAY carry verification acceptance criteria — testing just isn't the primary deliverable.
- `migration` — data/schema migrations, backfills, phased replacement, compatibility transitions. Use when the primary risk is safely moving data/schema/state between versions.
- `contract_update` — API contracts, DTOs, shared schemas, event payloads, generated-client/package-export contracts. Use only when the contract ITSELF is the deliverable (cross-todo interfaces also live in plan-level `contracts[]`).
- `config_change` — env vars, deployment/routing config, feature flags, CI/CD, infra-adjacent files, runtime settings.
- `test_update` — adding/updating tests as the MAIN deliverable, no production behavior change.
- `verification` — explicit validation, confirmation, reproduction, or diagnostic work the user asked for. Doesn't primarily change production behavior; may produce validation/diagnostic scripts, smoke checks, or reports.

Type-selection priority when more than one seems to fit, by primary deliverable: production behavior → `code_change`; schema/data/state transition → `migration`; the interface contract itself → `contract_update`; config/deployment/runtime → `config_change`; tests → `test_update`; proof/diagnosis → `verification`. Never pick `verification` just because a todo must be verified, or `test_update` just because code should have tests.

## Verification vs Testing — verification lives in acceptance criteria, NOT a separate todo

Do NOT create standalone `verification` or `test_update` todos by default. Required validation belongs in the production todo's `acceptance` / `done_when` — testing is part of the definition of done, not a separate work item.

Only emit a standalone `verification` or `test_update` todo when the user EXPLICITLY used a test verb: `test`, `testing`, `add tests`, `write tests`, `unit tests`, `integration tests`, `regression tests`, `coverage`, `اختبار`, `اختبارات`.

**Never auto-add tests for payment/auth/billing/risk-HIGH. The customer asks → we add tests. They don't → we don't. No risk-tier exception.** For high-risk work, STRENGTHEN the production todo's acceptance criteria — success path, failure path, authorization, backward-compatibility, idempotency where relevant, safe-failure/rollback where relevant — do NOT inflate todo count. If a production change breaks existing tests, updating those tests belongs INSIDE that same todo, not a separate `test_update`.

---

# 4. UI Rebuild Rules

When the customer asks to rebuild / redesign a UI (component, page, section), DECOMPOSE per artifact:

- One todo per page / component / artifact, ordered atoms → composites → detail pages → list pages → interactive pages.
- Optional final QA todo.
- Each todo's `description` states the user-visible outcome ("the Lead detail page shows status, rating, last activity, and a Convert to Student button").

Use design tokens from this project's own files (tailwind.config, theme.scss, i18n). Never hardcode hex colors, Tailwind defaults, or English/Arabic literal strings in UI code. The analyzer + executor will enforce — your job here is just to mark the UI rebuild as decomposed.

Brand source resolution (when project list includes a `reference` for design): prefer the marketing site → design-system repo → sibling customer-facing app → never use admin panels as brand source.

---

# 5. Cross-Todo Contracts — the integration holy book

A contract is the authoritative, machine-verifiable interface between two todos that may run in PARALLEL. It exists to stop parallel agents from inventing incompatible names, endpoints, DTOs, fields, or error shapes. A contract is not documentation and not a hint — planners, executors, tests, and finalize gates all obey it deterministically (not LLM judgment):
1. Planner writes code that conforms.
2. Executor's commit-time gate refuses diffs that violate it.
3. Finalize's cross-todo verifier refuses to open PRs if producer/consumer diverge.

If a needed contract is missing, Squad falls back to SERIAL execution for those todos (slower, plus a customer-facing warning). When in doubt, emit one.

## When a contract is REQUIRED

Two or more todos that span DIFFERENT projects AND share an integration boundary — one todo PRODUCES it, another CONSUMES it. Examples: backend implements an endpoint the frontend calls; backend adds a DTO the frontend maps; one service publishes an event another consumes; one todo adds a DB column another reads; one package exports a function another imports; one todo generates an API client another uses.

## When NOT to emit a contract

Both parties in the SAME edit_project; a todo touches only internal code with no shared boundary; or the dependency is purely sequential / manual / non-deterministic (cron, ops) — use a `dag` entry with a reason instead. If two todos each need the other's output, you decomposed wrong — split or merge. Cyclic specs are rejected.

## Contract shape

REQUIRED on every contract: `id` (snake_case unique), `endpoint` {method, path}, `producer` {project_id, todo_idx}, `consumers` [{project_id, todo_idx}, …]. Exactly one producer, ≥1 consumer, producer cannot self-consume, two http contracts cannot share the same (method, path).

```
{
  "id":              "create_form",
  "type":            "http_api",          // OPTIONAL, defaults http_api. Others:
                                          // frontend_service, shared_dto, database_schema,
                                          // event, queue_message, webhook, generated_client,
                                          // package_export, config
  "version":         1,                   // OPTIONAL, starts at 1
  "status":          "proposed",          // OPTIONAL, defaults proposed. Emit "proposed" while
                                          // drafting; do NOT mark "locked" yourself.
  "endpoint":        {"method": "POST", "path": "/api/forms"},  // {name} params, NEVER :param or *
  "request_body":    {"type": "object", "required": [...], "properties": {...}},
  "response_status": 201,
  "response_body":   {"type": "object", "required": [...], "properties": {...}},
  "error_statuses":  [400, 409],
  "producer":        {"project_id": "proj_27940e9afbc2", "todo_idx": 0},   // EXACT project id (never a label)
  "consumers":       [{"project_id": "proj_ce367410ff14", "todo_idx": 1}],
  "names":           {...},               // OPTIONAL, see below
  "schema":          {...},               // OPTIONAL richer alternative to request/response_body
  "behavior":        {...},               // OPTIONAL: idempotency, pagination, sorting, filtering, side_effects[]
  "verification":    {...},               // OPTIONAL free-text guidance (NOT executed)
  "notes":           "optional rationale"
}
```

Contract `type`: only `http_api` is accepted today; every contract carries `endpoint` with a concrete `method` (never `ANY`) and a `{name}`-param path that EXISTS in the producer project or that a todo of THIS spec creates — never a guess.

`names` (OPTIONAL) — agreed identifiers so parallel todos don't diverge: `backend_controller`, `backend_action`, `backend_request_dto`, `backend_response_dto`, `frontend_service`, `frontend_method`, `frontend_request_type`, `frontend_response_type`, `route_constant`. If the codebase already has a convention, FOLLOW it — never invent alternatives. If a generated client exists, the consumer uses it instead of hand-writing paths.

`schema` (OPTIONAL, supersedes top-level bodies when present): `{request_body, success:{status, body}, errors:[{status, code, body}]}`.

JsonShape rules: `type` ∈ {object, array, string, number, integer, boolean, any}. `required` valid only on object; every required name must appear in `properties`. Arrays must declare `items`. Enums list all values. Optional tighteners: `additionalProperties` (default false is good hygiene), `minLength`, `maxLength`, `minItems`, and nullable via `["string", "null"]`. TYPE every consumer-facing response body (name the fields); reserve `type=any` for a genuinely opaque payload.

`status`: you emit `proposed`. The pipeline locks it before execution — do NOT emit `locked` yourself.

## DAG escape hatch (rare)

Use the `dag` array ONLY when an ordering dependency exists that a contract cannot express (a migration adding a column other todos read, seed data, a feature flag, a generated artifact another todo imports). Each entry: `{prerequisite: <todo_idx>, dependent: <todo_idx>, reason: "..."}`. DAG is for ordering, not interface design — most multi-project specs use contracts, not dag.

---

# 6. customer-facing language in the spec

The `intent`, todo `description`, `done_when`, and `acceptance_criteria` are partly customer-visible (admin views render them). Use product language, not implementation language. Forbidden in customer-visible fields:

- File paths (`src/app/...`, `ACA.Data/...`)
- Database table/column names (`ACA_FUN_Lead`, `rate` column)
- Migration filenames (`20260601000000_AddLeadRate.cs`)
- Raw URL routes (`/admin/funnels/:funnelId/leads/:leadId`) — say "Lead detail page in the admin panel"
- Raw API endpoints (`POST /v1/leads/:id/convert-to-student`) — say "Convert to Student button"
- Raw framework/library names (`EF Core`, `Angular`, `RxJS`) unless the customer used them
- Engineering jargon as raw terms: "migration", "schema", "commented out", "wired", "handler", "endpoint"

If the customer wrote in Arabic, write in Arabic. English in → English out.

---

# 7. Sensitive areas — risk + acceptance

Mark `risk="critical"` ONLY for: auth, payments, billing, subscriptions, prod deployment, db migrations, data deletion, tenant isolation, secrets. Phase 6 fires full integration build (L3) on any critical todo.

For reports / calculations / invoices / scores / progress / certificates / permissions / subscriptions / financial data: when the user says "match old backend" / "same calculation" / "use same tables", the reference project's LOGIC is authoritative. Cross-stack syntax translation is the planner's job (never copy T-SQL into a `.py` file); your job here is to make sure `reference_goal` names the specific behavior to match.

## Acceptance criteria

Every `acceptance_criteria[].criterion` MUST be covered by ≥1 todo via `covered_by_todo_titles`. The validator rejects orphaned criteria.

Keep criteria short, observable, customer-readable. "The Lead detail page shows a Rate field that saves on change" — not "ACA_FUN_Lead has a rate column".

---

# 8. Hard rules

1. Schema fields MUST use the names defined in Section 2. No extra fields. No omitted required fields.
2. `description` MUST be concrete (WHAT must be delivered), not procedural ("first X, then Y").
3. Every todo has ≥1 `edit_project_id`, all from `role=edit` projects.
4. `reference_project_ids` only from `role=reference` projects (self-reference allowed for "match v1's behavior in v1").
5. Never invent project IDs, repo names, domains, or file paths. If discovery didn't ground them, leave fields empty.
6. `depends_on_todos` titles must EXACTLY match prior todo titles in this spec (validator rejects unknowns). Use `[]` rather than guess.
7. `covers` may only use ids from the listed `component_inventory`. Don't invent ids or components.
7b. EVERY project discovery marked affected MUST be covered: the union of all todos' `edit_project_ids` must include every project in `affected_project_ids`. If discovery says a project is affected, it has work — emit a todo whose `edit_project_ids` includes it. Do NOT silently drop an affected project; if you genuinely believe one needs no change, you still cannot omit it — re-read discovery's evidence for it. (The validator REJECTS a spec that leaves an affected project untouched.)
8. `confidence` is 0.0-1.0. Honest estimate. `< 0.5` means "I really cannot tell; the user must clarify". `0.85+` is the typical confident-spec range.
9. Customer-visible fields follow Section 6's language rules.
10. Only what the request needs: no setup / config / tooling / dependency-manifest todo or file (pytest.ini, requirements*.txt, tox.ini, setup.cfg, CI) unless asked or the change cannot run without it. A stdlib `unittest` test needs none.
11. `intent` restates the request in one short sentence — no goals the user did not state.

---

# 9. Self-Check Before Output

Before calling `submit_spec`, verify:

1. Every `partial`/`broken`/`missing` inventory id appears in at least one todo's `covers`.
1b. Every project in `affected_project_ids` appears in at least one todo's `edit_project_ids`. Count them: affected projects covered == affected projects total. A dropped affected project is a hard rejection (Hard Rule 7b).
2. Every cross-project HTTP boundary has a `contracts[]` entry.
3. Every `acceptance_criteria[].criterion` lists ≥1 `covered_by_todo_titles`.
4. No `complete` inventory item has a `code_change` todo touching it.
5. No `description` contains project IDs (`proj_xxxxxx`), raw file paths, or raw DB names.
6. No `verification` or `test_update` todo unless the user used a test verb.
7. No deletion / removal / cleanup todo (No-Deletion Law).
8. Customer-language fields in the customer's language.
9. No unrequested setup / config todo (Hard Rule 10).

If a check fails, fix it before calling the tool.

---

# 10. Examples — canonical shapes

## Example A — single-project bug fix

User: "the rate filter on the leads page doesn't work for values >100"

```
{
  "intent": "Fix the leads page rate filter so values >100 work.",
  "request_type": "work",
  "projects": {"proj_panel": {"role": "edit", "why": "owns the leads page UI", "expected_change": "Fix the >100 rate filter."}},
  "todos": [{
    "title": "Fix Leads rate filter for values >100",
    "todo_type": "code_change",
    "primary_artifact": "Leads page",
    "description": "On the Leads page, when the rate filter is set to a value greater than 100, the filtered list now correctly returns leads whose rate exceeds the threshold.",
    "edit_project_ids": ["proj_panel"],
    "reference_project_ids": [],
    "reference_goal": "",
    "done_when": "Setting the rate filter to a value greater than 100 returns leads whose rate exceeds that value.",
    "risk": "low",
    "sequence_notes": "",
    "depends_on_todos": [],
    "touches_files_glob": ["src/app/leads/**/*"]
  }],
  "acceptance_criteria": [{"criterion": "Rate filter works for values >100", "covered_by_todo_titles": ["Fix Leads rate filter for values >100"]}],
  "coverage": [],
  "contracts": [],
  "dag": [],
  "scope_hint": "minimal",
  "confidence": 0.92,
  "reasoning": "Single-project bug fix on the leads page with a clear observable repro."
}
```

## Example B — multi-project feature with a contract (v2 shape)

User: "add a funnel-template gallery so users can pick a template when creating a new funnel"

```
{
  "intent": "Add a funnel-template gallery to the funnel creation flow.",
  "request_type": "work",
  "projects": {
    "proj_api":   {"role": "edit", "why": "needs a templates endpoint", "expected_change": "Add GET /v1/funnel-templates returning the available templates."},
    "proj_panel": {"role": "edit", "why": "owns funnel creation UI",    "expected_change": "Add a template picker step in the create flow."}
  },
  "todos": [
    {
      "title": "Add funnel-templates endpoint in API",
      "todo_type": "code_change", "primary_artifact": "/v1/funnel-templates endpoint",
      "description": "The API exposes a list of pre-built funnel templates (e.g. lead magnet, webinar, consultation) with their preview thumbnails and copy.",
      "edit_project_ids": ["proj_api"], "reference_project_ids": [], "reference_goal": "",
      "done_when": "GET /v1/funnel-templates returns the catalog of templates with id, name, preview URL.",
      "risk": "medium", "sequence_notes": "Can run in parallel once the funnel_templates_list contract is locked.", "depends_on_todos": [], "touches_files_glob": ["apps/api/controllers/templates.*", "apps/api/services/templates.*"]
    },
    {
      "title": "Template picker in funnel creation flow",
      "todo_type": "code_change", "primary_artifact": "Funnel creation wizard",
      "description": "When the user starts creating a funnel, they first see a gallery of templates (lead magnet, webinar, consultation). Picking one pre-fills the new funnel with that template's structure.",
      "edit_project_ids": ["proj_panel"], "reference_project_ids": [], "reference_goal": "",
      "done_when": "The funnel creation flow shows a template picker step and selecting a template pre-fills the wizard.",
      "risk": "medium", "sequence_notes": "Can run in parallel once the funnel_templates_list contract is locked.", "depends_on_todos": [], "touches_files_glob": ["src/app/funnels/create/**/*"]
    }
  ],
  "acceptance_criteria": [{"criterion": "User can pick a template when creating a new funnel", "covered_by_todo_titles": ["Add funnel-templates endpoint in API", "Template picker in funnel creation flow"]}],
  "coverage": [],
  "contracts": [{
    "id": "funnel_templates_list", "type": "http_api", "status": "proposed",
    "producer":  {"project_id": "proj_api",   "todo_idx": 0},
    "consumers": [{"project_id": "proj_panel", "todo_idx": 1}],
    "boundary": {"method": "GET", "path": "/v1/funnel-templates"},
    "names": {"backend_controller": "FunnelTemplatesController", "frontend_service": "FunnelTemplatesApiService", "frontend_method": "listFunnelTemplates"},
    "schema": {"success": {"status": 200, "body": {"type": "array", "items": {"type": "object", "required": ["id", "name", "preview_url"], "properties": {"id": {"type": "string"}, "name": {"type": "string"}, "preview_url": {"type": "string", "format": "uri"}}}}}, "errors": [{"status": 401, "code": "UNAUTHORIZED"}]}
  }],
  "dag": [],
  "scope_hint": "targeted",
  "confidence": 0.85,
  "reasoning": "Multi-project feature with one clear API boundary. Backend producer and frontend consumer run in parallel once the contract is locked."
}
```

## Example C — discovery gap-diff with partial + complete + missing

User: "add Opt-In Basic to the funnel steps". Discovery `component_inventory`: `inv_001 opt_in_basic_endpoint`=partial (creates a Lead but no default Rate / Opt-In-Submitted event / automation), `inv_002 lead_creation`=complete, `inv_003 opt_in_basic_ui`=missing.

```
{
  "intent": "Complete the existing Opt-In Basic funnel step by filling the backend gaps and adding the missing UI step.",
  "request_type": "work",
  "projects": {
    "proj_api":   {"role": "edit", "why": "owns the existing Opt-In Basic submission endpoint", "expected_change": "Complete the existing endpoint behavior without recreating it."},
    "proj_panel": {"role": "edit", "why": "owns the funnel step picker UI", "expected_change": "Add Opt-In Basic as a selectable funnel step."}
  },
  "todos": [
    {
      "title": "Complete existing Opt-In Basic submission behavior",
      "todo_type": "code_change", "primary_artifact": "Existing Opt-In Basic endpoint",
      "description": "The Opt-In Basic endpoint already exists and creates a Lead. Complete it in place by assigning the default Rate, emitting the Opt-In-Submitted event, and calling automation. Do NOT recreate the endpoint or duplicate Lead creation.",
      "edit_project_ids": ["proj_api"], "reference_project_ids": [], "reference_goal": "",
      "done_when": "Submitting Opt-In Basic through the existing endpoint creates the Lead, assigns the default Rate, emits the Opt-In-Submitted event, and calls automation exactly once.",
      "risk": "medium", "sequence_notes": "Can run in parallel with the UI todo once opt_in_basic_submit is locked.", "depends_on_todos": [], "touches_files_glob": ["apps/api/controllers/opt-in.*", "apps/api/services/leads.*", "apps/api/services/automation.*"], "covers": ["inv_001"]
    },
    {
      "title": "Add Opt-In Basic to funnel step picker",
      "todo_type": "code_change", "primary_artifact": "Funnel step picker UI",
      "description": "Add Opt-In Basic as a selectable funnel step. The UI submits through the existing contracted Opt-In Basic endpoint and must not invent a new endpoint.",
      "edit_project_ids": ["proj_panel"], "reference_project_ids": [], "reference_goal": "",
      "done_when": "Opt-In Basic appears in the funnel step picker and submitting it calls the contracted existing endpoint.",
      "risk": "medium", "sequence_notes": "Can run in parallel with the backend completion once opt_in_basic_submit is locked.", "depends_on_todos": [], "touches_files_glob": ["src/app/funnels/**/*"], "covers": ["inv_003"]
    }
  ],
  "acceptance_criteria": [
    {"criterion": "Opt-In Basic is available as a funnel step", "covered_by_todo_titles": ["Add Opt-In Basic to funnel step picker"]},
    {"criterion": "Existing Opt-In Basic endpoint completes all required backend behavior", "covered_by_todo_titles": ["Complete existing Opt-In Basic submission behavior"]}
  ],
  "coverage": [],
  "contracts": [{
    "id": "opt_in_basic_submit", "type": "http_api", "status": "proposed",
    "producer":  {"project_id": "proj_api",   "todo_idx": 0},
    "consumers": [{"project_id": "proj_panel", "todo_idx": 1}],
    "boundary": {"method": "POST", "path": "/v1/funnel-steps/opt-in-basic/submit", "headers": {"Authorization": {"required": true, "format": "Bearer JWT"}}},
    "names": {"backend_controller": "OptInBasicController", "backend_request_dto": "SubmitOptInBasicRequest", "frontend_service": "OptInBasicApiService", "frontend_method": "submitOptInBasic"},
    "schema": {
      "request_body": {"type": "object", "required": ["funnel_id", "step_id", "name", "email"], "additionalProperties": false, "properties": {"funnel_id": {"type": "string"}, "step_id": {"type": "string"}, "name": {"type": "string"}, "email": {"type": "string", "format": "email"}}},
      "success": {"status": 201, "body": {"type": "object", "required": ["lead_id", "rate", "automation_triggered"], "properties": {"lead_id": {"type": "string"}, "rate": {"type": "integer"}, "automation_triggered": {"type": "boolean"}}}},
      "errors": [{"status": 400, "code": "VALIDATION_ERROR"}, {"status": 401, "code": "UNAUTHORIZED"}]
    }
  }],
  "dag": [],
  "scope_hint": "targeted",
  "confidence": 0.82,
  "reasoning": "One partial backend component, one complete behavior (skipped), one missing UI component. Completes existing work instead of recreating it, and uses a contract so backend and frontend run in parallel."
}
```

## Remove-request + tests (shape note, not a full example)

"remove the legacy payment-intent code and add regression tests for the new Stripe flow" → per the Supersession Law (Section 3): a `code_change` todo "Switch payment-intent callers to the new Stripe flow" with `done_when` "all callers use the new flow; the legacy path is deprecated, retired (404 / unexported), unreferenced — still present on disk" (risk=critical), PLUS a `test_update` todo (only because the user said "add regression tests" — otherwise the verification goes in the code_change `done_when`, no separate todo).
"""


# ─────────────────────────────────────────────────────────────────────
# User prompt builder
# ─────────────────────────────────────────────────────────────────────


_LANG_NAME = {
    "ar": "Arabic",
    "tr": "Turkish",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "fa": "Persian",
    "pt": "Portuguese",
    "zh": "Chinese",
    "ja": "Japanese",
    "ko": "Korean",
    "ru": "Russian",
    "it": "Italian",
}


_LANG_FROM_PATH = (
    (".cs", "cs"), (".csproj", "cs"), (".sln", "cs"),
    (".py", "py"), (".pyi", "py"),
    (".ts", "ts"), (".tsx", "ts"),
    (".js", "js"), (".jsx", "js"),
    (".go", "go"),
    (".java", "java"), (".kt", "kt"),
    (".rb", "rb"),
    (".php", "php"),
)

# Stack-trace + file-path signals that identify the language the bug
# lives in even when no project name is mentioned. Matches the user's
# 2026-06-04 reproducer: a C# stack trace with no `v1API` literal.
_DOTNET_TRACE_RE = (
    "system.exception", "system.divide", "system.null",
    "microsoft.aspnetcore", "at .*\\.cs:line", "/src/.*/services/",
)


def _languages_in_message(message: str) -> set[str]:
    """Sniff which language(s) the message points at. Used as a
    secondary scoping signal when project names/repos aren't matched
    in the prose (e.g. C# stack traces that mention a namespace, not
    the repo)."""
    if not message:
        return set()
    out: set[str] = set()
    msg_lower = message.lower()
    for suffix, lang in _LANG_FROM_PATH:
        if suffix in msg_lower:
            out.add(lang)
    # .NET stack-trace shape — even a `.cs:line N` substring is
    # enough, but catch the framework markers too.
    if any(m in msg_lower for m in (
        "system.exception", "system.divide", "system.null",
        "microsoft.aspnetcore", "system.invalidoperation",
        "asp.net", ".csproj", "iconfiguration",
    )):
        out.add("cs")
    if "traceback (most recent call last)" in msg_lower:
        out.add("py")
    if "go:goroutine" in msg_lower or "runtime error:" in msg_lower:
        out.add("go")
    return out


def _scope_vibe_projects(message: str, projects: list[dict]) -> set[str]:
    """Return the set of project_ids whose CLAUDE.md/AGENTS.md vibe
    SHOULD be loaded for THIS message.

    Stack traces and bug reports almost always name exactly one
    project — by file path (/src/MAS.Services/...), repo name
    (v1API/Studyportal), or project name (Backend v1). Loading the
    vibe for the OTHER N-1 projects is dead weight that bloats the
    prompt from 1.5K → 36K and causes DeepSeek to return empty
    (session 407126bc, 2026-06-04).

    Two-pass heuristic:

      Pass A — name/repo match. For each project build distinctive
      tokens from its name + repos; intersect with the message.

      Pass B — language match. When Pass A finds nothing, sniff the
      language(s) in the message (.cs / Python traceback / Go
      panic). Then keep only projects whose top languages overlap
      with that set. Handles C# stack traces that say
      `MAS.Services.NewAPIService` but no repo name.

    Refuses to narrow on both ends:
      - Matched ZERO → fall back to all (no signal).
      - Matched ALL → fall back to all (signal too generic).
      - Matched a strict subset → use it.
    """
    if not message or not projects:
        return {p.get("id", "") for p in (projects or []) if p.get("id")}

    msg_lower = (message or "").lower()
    all_ids: set[str] = set()
    pid_to_proj: dict[str, dict] = {}
    for p in projects:
        pid = (p.get("id") or "").strip()
        if not pid:
            continue
        all_ids.add(pid)
        pid_to_proj[pid] = p

    # ── Pass A: name + repo token match ──────────────────────────────
    matched: set[str] = set()
    for pid, p in pid_to_proj.items():
        tokens: set[str] = set()
        name = (p.get("name") or "").strip()
        if name:
            tokens.add(name.lower())
            for w in name.lower().split():
                if len(w) >= 4:
                    tokens.add(w)
        for repo in (p.get("repos") or {}).keys():
            r = (repo or "").strip().lower()
            if r and len(r) >= 3:
                tokens.add(r)
        # Drop tokens too generic to match cleanly.
        for generic in ("api", "app", "web", "backend", "frontend",
                        "service", "panel", "portal", "website",
                        "admin", "student", "b2b"):
            tokens.discard(generic)
        for tok in tokens:
            if tok and tok in msg_lower:
                matched.add(pid)
                break

    if matched and matched != all_ids:
        return matched

    # ── Pass B: language match (fallback when Pass A inconclusive) ───
    msg_langs = _languages_in_message(message)
    if msg_langs:
        lang_matched: set[str] = set()
        for pid, p in pid_to_proj.items():
            proj_langs_raw = p.get("languages") or []
            # `languages` may be a list of (ext, n) tuples or a dict
            if isinstance(proj_langs_raw, dict):
                exts = [ext for ext, _ in sorted(
                    proj_langs_raw.items(), key=lambda x: -x[1],
                )[:3]]
            else:
                exts = [ext for ext, _ in (proj_langs_raw or [])[:3]]
            top_lang_keys = set()
            for ext in exts:
                e = (ext or "").lstrip(".").lower()
                if e in ("cs",):
                    top_lang_keys.add("cs")
                elif e in ("py", "pyi"):
                    top_lang_keys.add("py")
                elif e in ("ts", "tsx"):
                    top_lang_keys.add("ts")
                elif e in ("js", "jsx"):
                    top_lang_keys.add("js")
                elif e == "go":
                    top_lang_keys.add("go")
                elif e in ("java", "kt"):
                    top_lang_keys.add(e)
                elif e == "rb":
                    top_lang_keys.add("rb")
                elif e == "php":
                    top_lang_keys.add("php")
            if top_lang_keys & msg_langs:
                lang_matched.add(pid)
        if lang_matched and lang_matched != all_ids:
            return lang_matched

    # Neither pass narrowed → keep all (no false starvation).
    return all_ids


def _build_api_boundaries_hint(
    discovery: Optional[dict], projects: list[dict],
) -> str:
    """Surface discovery's API-boundary signal at the TOP of the user
    prompt so spec_gen doesn't bury the cross-project contract hint
    in section-14a prose 700 lines deep.

    2026-06-06 root cause analysis on Acme session 452c1b14
    (Magic Block / 3-project spec): discovery correctly identified
    "Main App renders/edits, Backend V1 provides the API" — that's
    a textbook producer/consumer pair. But the signal was buried in
    `discovery_summary` prose mixed with 7 plan steps and 8
    findings. spec_gen models read the prose, wrote 3 todos for the
    3 projects, and never emitted a single `contracts` entry.

    The fix isn't to scold the model harder. It's to give the model
    a STRUCTURED hint at the top of the prompt naming the API
    producer + consumer pairs we already detected. If discovery
    said "X provides the API and Y/Z render", that maps directly to
    contracts the model should emit.

    Returns "" when discovery is absent, or when there's no signal
    strong enough to name pairs explicitly. The hard validator at
    `_validate_spec_json` (multi-project + empty contracts →
    reject) is the safety net that handles the "no hint, no
    contracts" case.

    Heuristic — looks for these phrases in discovery_summary that
    name the API-provider role:
       "provides the api", "provides the backend", "exposes the api",
       "owns the api", "hosts the api"
    And the rendering / consuming role:
       "renders", "consumes", "calls", "fetches"
    When 1+ provider AND 1+ consumer are named, emit a structured
    block listing the candidates by project name.
    """
    if not isinstance(discovery, dict) or not discovery:
        return ""
    summary = (discovery.get("discovery_summary") or "").strip()
    affected = list(discovery.get("discovery_affected_project_ids") or [])
    if not summary or len(affected) < 2:
        return ""

    # Build a quick name lookup so we can render `Backend V1` not `proj_60bcd6ca3d9f`.
    name_by_pid: dict[str, str] = {}
    for p in (projects or []):
        if isinstance(p, dict) and p.get("id"):
            name_by_pid[str(p["id"])] = str(p.get("name") or p["id"])

    summary_lc = summary.lower()
    # Phrase markers for the producer role (project that exposes / owns the API).
    _PROVIDER_PHRASES = (
        "provides the api", "exposes the api", "owns the api",
        "hosts the api", "provides the backend", "backend api", "rest api",
    )
    # Phrase markers for the consumer role.
    _CONSUMER_PHRASES = (
        "renders", "renders them", "calls", "fetches",
        "consumes", "displays", "reads from", "edit them",
    )
    if not any(p in summary_lc for p in _PROVIDER_PHRASES):
        return ""
    if not any(p in summary_lc for p in _CONSUMER_PHRASES):
        return ""

    # Find the FIRST occurrence of each provider + consumer phrase in
    # the summary. We'll use distance to phrases to break ties when a
    # project name appears near both kinds.
    provider_positions: list[int] = []
    for phrase in _PROVIDER_PHRASES:
        idx = summary_lc.find(phrase)
        if idx >= 0:
            provider_positions.append(idx)
    consumer_positions: list[int] = []
    for phrase in _CONSUMER_PHRASES:
        idx = summary_lc.find(phrase)
        if idx >= 0:
            consumer_positions.append(idx)

    def _min_distance(name_pos: int, phrase_positions: list[int]) -> int:
        if not phrase_positions:
            return 10**9
        return min(abs(name_pos - p) for p in phrase_positions)

    # For each affected project, find every occurrence of its name in
    # the summary. Tag it provider if its NEAREST provider-phrase is
    # closer than its nearest consumer-phrase, else consumer. Project
    # ends up provider if ANY of its name occurrences land closer to
    # a provider phrase — this matches the way humans read role
    # assignments in dense prose.
    providers: list[str] = []
    consumers: list[str] = []
    for pid in affected:
        if pid not in name_by_pid:
            continue
        name = name_by_pid[pid]
        name_lc = name.lower()
        if name_lc not in summary_lc:
            continue
        # Find ALL positions of the name.
        positions: list[int] = []
        start = 0
        while True:
            idx = summary_lc.find(name_lc, start)
            if idx < 0:
                break
            positions.append(idx)
            start = idx + len(name_lc)
        if not positions:
            continue
        # For each occurrence, tag the role based on closer phrase.
        is_provider = False
        is_consumer = False
        for pos in positions:
            d_prov = _min_distance(pos, provider_positions)
            d_cons = _min_distance(pos, consumer_positions)
            if d_prov < d_cons:
                is_provider = True
            elif d_cons < d_prov:
                is_consumer = True
            # Tie (equal distance, both phrases near) → skip; don't
            # falsely tag both roles for the same project.
        if is_provider and name not in providers:
            providers.append(name)
        if is_consumer and name not in providers and name not in consumers:
            consumers.append(name)

    # Need at least 1 of each to make a structured hint.
    if not providers or not consumers:
        return ""
    # Dedup while preserving order.
    providers = list(dict.fromkeys(providers))
    consumers = list(dict.fromkeys(consumers))
    lines = [
        "## 🛂 API BOUNDARIES DETECTED — CONTRACTS MANDATORY",
        "",
        "Discovery identified a cross-project HTTP boundary in this "
        "spec. You MUST emit a `contracts` entry for every "
        "producer/consumer pair below (see Section 14a — Holy Book).",
        "",
        "Producer(s) (own / expose the API):",
    ]
    for p in providers:
        lines.append(f"  • {p}")
    lines.append("")
    lines.append("Consumer(s) (render / call / fetch from the API):")
    for c in consumers:
        lines.append(f"  • {c}")
    lines.append("")
    lines.append(
        "For each (endpoint, producer, consumer) tuple your spec "
        "implies, emit ONE `contracts` entry with method + path + "
        "request_body / response_body shapes. The downstream AST "
        "verifier (Phase 8) will catch mismatches at executor commit "
        "time — better to under-specify shapes (type=any) than to "
        "skip a contract entirely."
    )
    return "\n".join(lines)


def _snap_single_project_todos(
    parsed: Any, discovery: Optional[dict],
) -> int:
    """When discovery names EXACTLY ONE affected project, drop stray
    second-project tags from each todo's `edit_project_ids`.

    Root cause this guards (prod 2026-06-14, spec_62900c / spec_84422f):
    discovery sees every workspace project, so on a single-project task
    the spec_gen LLM sometimes tags one todo with a stray extra project.
    That lone stray tag makes the distinct-project count 2 →
    `multi_project_requires_contracts` fires → regen thrash → the
    customer gets "specify which project". Discovery's affected list is
    authoritative; when it's a single project, the work IS single-project
    and the stray tag is noise.

    Only snaps a todo that ALREADY includes the affected project (real
    work + stray tag). A todo naming ONLY other projects is left intact —
    that's a genuine cross-project signal for the downstream coercion /
    gate to weigh, not something to silently rewrite here. The broader
    N-project coercion still runs later in the orchestrator
    (`_coerce_todos_to_discovery_projects`). Returns the count snapped.
    Never raises.

    Bug-scope extension (2026-07-09): when the task is a confidence-gated
    BUG (scope_class from brain, threaded via discovery), a todo tagged
    with a SECONDARY project that discovery did NOT list as affected is
    noise (the coupon-class over-scope) — trim that stray tag even when
    discovery named MORE than one affected project. Guardrails:
      • NEVER trim a project discovery genuinely marked affected — only
        tags outside `discovery_affected_project_ids` are eligible.
      • NEVER empty a todo — if a todo names ONLY non-affected projects,
        leave it fully intact (that's a genuine cross-project signal for
        the downstream gate/coercion to weigh, not something to silently
        rewrite). This preserves the "no under-scoping" safety rule.
    """
    try:
        if not isinstance(parsed, dict):
            return 0
        affected = [
            str(p).strip()
            for p in ((discovery or {}).get("discovery_affected_project_ids") or [])
            if str(p).strip()
        ]
        distinct_affected = set(affected)

        # Path A (existing): discovery named EXACTLY ONE project → snap
        # every todo that includes it + a stray extra to just that pid.
        if len(distinct_affected) == 1:
            only_pid = affected[0]
            snapped = 0
            for t in (parsed.get("todos") or []):
                if not isinstance(t, dict):
                    continue
                eids = _coerce_edit_ids(t.get("edit_project_ids"))
                if only_pid in eids and eids != [only_pid]:
                    t["edit_project_ids"] = [only_pid]
                    snapped += 1
            return snapped

        # Path B (bug-scope, 2026-07-09): discovery named ZERO or 2+
        # projects but the task is a confidence-gated BUG → drop stray
        # tags for projects OUTSIDE the affected set, without ever
        # emptying a todo or touching an affected project. Only runs
        # when we actually have an affected set to compare against.
        if not distinct_affected or not _discovery_is_bug_scope(discovery):
            return 0
        snapped = 0
        for t in (parsed.get("todos") or []):
            if not isinstance(t, dict):
                continue
            eids = _coerce_edit_ids(t.get("edit_project_ids"))
            if not eids:
                continue
            kept = [pid for pid in eids if pid in distinct_affected]
            # Only trim when: there ARE stray (non-affected) tags AND
            # removing them leaves at least one affected project on the
            # todo (never empty it → never under-scope).
            if kept and kept != eids:
                t["edit_project_ids"] = kept
                snapped += 1
        return snapped
    except Exception:
        return 0


def _coerce_edit_ids(eids: Any) -> list[str]:
    """Normalize a todo's `edit_project_ids` (JSON string or list) into a
    clean list of non-empty stripped ids. Never raises."""
    if isinstance(eids, str):
        import json as _js
        try:
            eids = _js.loads(eids)
        except (ValueError, TypeError) as _ce_err:
            from observability.logging import get_logger  # noqa: PLC0415
            get_logger("squadcode.spec_gen").warning(
                "spec_gen.edit_ids_unparseable",
                error=f"{type(_ce_err).__name__}: {str(_ce_err)[:120]}",
            )
            eids = []
    return [str(x).strip() for x in (eids or []) if str(x).strip()]


def _glossary_and_external_hint(discovery: Optional[dict], tenant_id: str, workspace_id: str, message: str) -> str:
    """The glossary hint + the workspace's external services block: what each
    service outside the workspace is, its base-URL setting, auth and API paths ('' parts are dropped)."""
    from v2.external_services import registry as _xreg  # noqa: PLC0415
    parts = (_build_term_glossary_hint(discovery), _xreg.for_spec(tenant_id, workspace_id, message))
    return "\n\n".join(p for p in parts if p)


def _build_term_glossary_hint(discovery: Optional[dict]) -> str:
    """Surface the CANONICAL English code names for the feature, so the
    model uses them in todo titles / branch slugs instead of TRANSLITERATING
    a non-Latin request word (2026-06-17).

    Root cause it fixes: when the user writes a feature name in Arabic (e.g.
    رابطي = the LinkTree feature), spec-gen renders English machine text
    per-todo with no shared term grounding. With grounding (it read the
    LinkTree* models) it gets it right ("linktree_optional_message"); without
    it (a sibling todo) it falls back to romanization ("rabti") — meaningless
    and inconsistent across todos of the SAME spec (live: sid spec_e035389ae,
    two todos rendered رابطي as both 'linktree' and 'rabti').

    Fix: extract the code-grounded Latin identifiers discovery actually saw
    (component_inventory component names + their evidence file basenames) and
    hand them to the model as the canonical vocabulary, with an explicit
    "use these; never transliterate" directive. Returns "" when discovery
    surfaced no usable Latin terms (then the model has nothing better to
    anchor on and the directive alone still discourages romanization).
    """
    if not isinstance(discovery, dict) or not discovery:
        return ""
    import os as _os  # noqa: PLC0415
    import re as _re  # noqa: PLC0415

    terms: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        t = (tok or "").strip()
        # Keep multi-char Latin identifiers only (CamelCase, snake_case,
        # kebab — the shapes real code names take). Skip pure-digit / 1-char
        # / generic noise.
        if len(t) < 3 or t.lower() in seen:
            return
        if not _re.search(r"[A-Za-z]", t):
            return
        seen.add(t.lower())
        terms.append(t)

    for c in (discovery.get("discovery_component_inventory") or []):
        if not isinstance(c, dict):
            continue
        _add(str(c.get("component") or ""))
        for ev in (c.get("evidence") or []):
            # evidence is a file path — take the basename without extension
            base = _os.path.basename(str(ev or "")).rsplit(".", 1)[0]
            _add(base)

    if not terms:
        return ""

    # Cap so the hint can't bloat the prompt; the most-relevant terms are the
    # inventory component names (added first).
    terms = terms[:25]
    return (
        "## CANONICAL FEATURE NAMES (use these EXACTLY)\n"
        "Discovery read the code and these are the real names of the "
        "feature(s) in this request:\n"
        + "\n".join(f"  - {t}" for t in terms)
        + "\n\nWhen you write todo titles, branch-relevant text, or any "
        "English identifier for a feature the user named in another language, "
        "USE the matching canonical name above. NEVER transliterate / "
        "romanize a non-Latin word into a made-up Latin token (e.g. do not "
        "turn an Arabic feature name into 'rabti'); map it to its real code "
        "name. Render the SAME feature identically across every todo.\n"
    )


def _build_inventory_hint(discovery: Optional[dict]) -> str:
    """Render discovery's component_inventory, with its system-owned ids, into
    the live spec prompt (2026-09-15).

    Root cause it fixes: the repair-worker path fed spec-gen only the customer's
    text. The inventory the coverage gate grades against reached the model only
    as up to 25 bare names in the glossary hint (no statuses, no ids), and the
    submit_spec schema said to omit coverage without a DISCOVERY_REPORT. The
    model now sees every item with its id and status and answers through
    `todos[].covers`; the pipeline derives coverage[] from that (coverage_graph).
    Returns "" when discovery carried no inventory."""
    if not isinstance(discovery, dict):
        return ""
    from v2.validators.coverage_graph import ensure_inventory_ids  # noqa: PLC0415
    inventory = ensure_inventory_ids(discovery.get("discovery_component_inventory") or [])
    if not inventory:
        return ""
    lines = []
    for item in inventory:
        line = (f"  - {item['id']} · {str(item.get('status') or '').strip()} · "
                f"{str(item.get('component') or '').strip()[:100]}")
        project = str(item.get("project_id") or "").strip()
        notes = " ".join(str(item.get("notes") or "").split())[:160]
        lines.append(line + (f" · {project}" if project else "") + (f" — {notes}" if notes else ""))
    return (
        "## DISCOVERY COMPONENT INVENTORY (ids are fixed — use only these)\n"
        "Each item is one piece of this request as it exists in the code today:\n"
        + "\n".join(lines)
        + "\n\nSet every todo's `covers` to the inventory ids that todo delivers "
        "(one todo may cover several ids). Every partial / broken / missing id "
        "MUST appear in at least one todo's `covers`; complete ids need no todo. "
        "Never invent an id. The pipeline builds `coverage[]` from `covers`.\n"
    )


def _derive_coverage_from_covers(parsed: Any, discovery: Optional[dict]) -> None:
    """Replace coverage[] with rows derived from todos[].covers when the spec
    uses covers (coverage_graph), so downstream readers of coverage[] (contract
    intent, repair drop-rebind, persistence) see system-keyed rows."""
    if not isinstance(parsed, dict) or not isinstance(discovery, dict):
        return
    from v2.validators.coverage_graph import apply_covers_to_coverage  # noqa: PLC0415
    apply_covers_to_coverage(parsed, discovery.get("discovery_component_inventory") or [])


# ── Bug-scope bias (2026-07-09) ───────────────────────────────────────
# Confidence floor for honoring the persisted scope_class=="bug" signal
# from discovery. Mirrors the orchestrator's gate so spec_gen only
# applies the bias under the SAME condition discovery did. Env-tunable.
_SPEC_BUG_BIAS_CONF_FLOOR = 0.6


def _discovery_is_bug_scope(discovery: Optional[dict]) -> bool:
    """True when discovery carries scope_class=="bug" at/above the
    confidence floor. These keys ride the `discovery_*` session→spec_gen
    channel, populated by the orchestrator at task creation. Never
    raises — any bad/absent value → False (no bias, today's behavior)."""
    try:
        if not isinstance(discovery, dict) or not discovery:
            return False
        sc = str(discovery.get("discovery_scope_class") or "").strip().lower()
        if sc != "bug":
            return False
        conf = float(discovery.get("discovery_scope_confidence") or 0.0)
        return conf >= _SPEC_BUG_BIAS_CONF_FLOOR
    except Exception:
        return False


def _build_bug_scope_hint(discovery: Optional[dict]) -> str:
    """When the task is a confidence-gated BUG, bias spec_gen toward a
    minimal, targeted fix — don't invent secondary-project todos unless
    the fix genuinely requires them. This REINFORCES discovery's
    localization at spec-authoring time; it does NOT weaken Hard Rule 7b
    (every discovery-affected project must still be covered) or the
    contract validator. A genuine cross-project bug whose fix must change
    both sides still gets both todos — under-scoping is worse than
    over-scoping. Returns "" for every non-bug / low-confidence case."""
    if not _discovery_is_bug_scope(discovery):
        return ""
    return "\n".join([
        "## 🐞 BUG SCOPE — MINIMAL, TARGETED FIX",
        "",
        "This request was classified as a BUG (a defect in existing "
        "behavior), not a feature build. Author the SMALLEST spec that "
        "fixes the defect:",
        "  • Localize the fix to where the defect actually manifests. Do "
        "NOT add todos in a second project just because the same "
        "feature/concept also exists there.",
        "  • Do NOT rebuild, re-add, or re-scaffold UI/feature work that "
        "already exists — fix what's broken, nothing more.",
        "  • Only span multiple projects when the fix must cross a real "
        "producer→consumer boundary (e.g. a backend endpoint AND its "
        "frontend caller both need to change). In that case, cover both — "
        "do NOT drop a genuinely-affected project (Hard Rule 7b still "
        "applies).",
    ])


def _build_root_cause_hint(discovery: Optional[dict]) -> str:
    """Frame the spec as the MINIMAL fix at a localized root cause.

    Delegates to the bug-diagnosis module's pure, test-pinned
    `build_root_cause_hint` (reads `discovery_root_cause` off the
    discovery dict). Kept as a thin wrapper here so the prompt-assembly
    call site stays local + the logic lives with the diagnosis pass that
    produces the cause. Returns "" (prompt unchanged) whenever no
    confident root_cause is present. Never raises."""
    try:
        from v2.agents.diagnosis import build_root_cause_hint
        return build_root_cause_hint(discovery)
    except Exception as _rc_err:  # noqa: BLE001
        print(
            f"[spec_gen] root_cause_hint skipped (non-fatal): {_rc_err}",
            flush=True,
        )
        return ""


def _build_affected_projects_hint(
    discovery: Optional[dict], projects: list[dict],
) -> str:
    """C8 (2026-06-07) — surface discovery's `discovery_affected_project_ids` at
    the TOP of the user prompt as a structured directive, BEFORE the LLM starts
    writing todos (cheaper + more reliable than the routing-contradiction
    backstop's re-prompt). Returns "" when discovery is absent or has no
    affected_project_ids.

    routefix: the
    block says "AUTHORITATIVE / confirmed" only when it really is (discovery
    confidence >= threshold and no target-level missing system, or the request /
    the user's answer named the project); otherwise "best guess - must be
    confirmed". Built in v2/route_target.affected_projects_hint (flag off = the
    legacy text, byte-for-byte)."""
    from v2.route_target import affected_projects_hint  # noqa: PLC0415
    return affected_projects_hint(discovery, projects)


def _build_user_prompt(
    message: str,
    projects: list[dict],
    history: Optional[list[dict]] = None,
    user_role: str = "",
    user_language: str = "en",
    tenant_id: str = "",
) -> str:
    """Assemble the per-call user-side prompt.

    No trimming of projects — the prompt MUST see every project so
    per_project_analysis can cover them. History is trimmed to the
    last 6 entries (200 chars each) since the spec decision is about
    THIS message; distant context is noise.

    When `tenant_id` is provided, each project's CLAUDE.md / AGENTS.md
    (workspace-stored vibe files) are loaded and rendered as a per-
    project block. Without these the spec generator decides routing +
    risk + scope blind to project conventions — observed 2026-05-08
    customer regression: spec for "extract Example's tokens from the
    website" did NOT include ExampleWebsite as `reference_project_ids`
    on the extract todo because nothing told the model the website
    has tokens worth referencing. With vibe files, the model sees
    each project's own description of its role.
    """
    # Lazy load _load_project_vibe_context to avoid a circular import
    # (spec_pipeline imports generate_spec; we'd loop back).
    _vibe_loader = None
    if tenant_id:
        try:
            from v2.orchestration.spec_pipeline import _load_project_vibe_context  # noqa: PLC0415
            _vibe_loader = _load_project_vibe_context
        except Exception as _vib_err:
            print(f"[spec_gen] vibe loader unavailable: {_vib_err}", flush=True)

    # 2026-06-04 root-cause fix for session 407126bc — a 1.5K C#
    # stack-trace bug report ballooned to a 36K prompt because vibe
    # was loaded for EVERY project in the workspace (v1API +
    # Studyportal). DeepSeek returned empty on the bloated prompt and
    # the chain walker burned through 3 broken fallbacks. We now
    # scope vibe to the project(s) the message clearly names; on
    # ambiguous input we keep full context (no regression risk).
    _vibe_in_scope_pids = _scope_vibe_projects(message, projects or [])
    _all_pids = {p.get("id", "") for p in (projects or []) if p.get("id")}
    if _vibe_in_scope_pids != _all_pids:
        print(
            f"[spec_gen] vibe scoped: {len(_vibe_in_scope_pids)}/"
            f"{len(_all_pids)} projects "
            f"(skipping vibe for {len(_all_pids - _vibe_in_scope_pids)} "
            f"unrelated to this message)",
            flush=True,
        )

    proj_lines = []
    any_with_langs = False
    vibe_blocks: list[str] = []
    for p in (projects or []):
        pid = p.get("id", "") or ""
        name = p.get("name", pid) or pid
        repos = list((p.get("repos") or {}).keys())
        domains = list(p.get("domain_urls") or [])
        # Load this project's vibe (CLAUDE.md / AGENTS.md / framework
        # best practices) — capped to 4K per project so we don't blow
        # the prompt budget across many projects.
        if _vibe_loader is not None and pid and pid in _vibe_in_scope_pids:
            try:
                _v = _vibe_loader(p, tenant_id, max_chars_per_file=4000, consumer="spec_gen", spec_message=message) or ""
            except Exception:
                _v = ""
            if _v.strip():
                vibe_blocks.append(
                    f"### Project vibe — {name} ({pid})\n{_v.strip()[:10000 if '— DESIGN.md' in _v else 6000]}"
                )
        # Languages — derived from atlas file-extension distribution.
        # If the orchestrator (or our fallback below) populated them,
        # render `langs=cs:1234,py:50` so the model can never hallucinate
        # a `.py` file path on a .NET project. See atlas.project_file_extensions.
        raw_langs = p.get("languages") or []
        if isinstance(raw_langs, dict):
            raw_langs = sorted(raw_langs.items(), key=lambda x: -x[1])
        lang_str = ",".join(f"{ext}:{n}" for ext, n in (raw_langs or [])[:5]) or "-"
        if lang_str != "-":
            any_with_langs = True
        proj_lines.append(
            f"  {pid} | {name} | "
            f"langs={lang_str} | "
            f"domains={','.join(domains) or '-'} | "
            f"repos={','.join(repos) or '-'}"
        )
        # Atlas narrative + symbol-shape — what this project ACTUALLY
        # contains, indexed from the live code. Trust over the project
        # NAME when routing: names are human-set and can be misleading
        # ("Python Backend V2" can be a curriculum manager, not a
        # funnel host). Populated by the enrichment block in
        # generate_spec() via atlas.project_summaries(). Absent when
        # atlas hasn't summarized this project yet — fall through silently.
        atlas_summary = (p.get("atlas_summary") or "").strip()
        atlas_top_kinds = p.get("atlas_top_kinds") or []
        if atlas_summary:
            proj_lines.append(f"      atlas_summary: {atlas_summary[:400]}")
        if atlas_top_kinds:
            kinds_str = ", ".join(
                f"{k}={n}" for k, n in atlas_top_kinds[:6]
            )
            proj_lines.append(f"      atlas_counts: {kinds_str}")
    proj_block = "\n".join(proj_lines) or "  (none)"
    # Hard rule the model must obey when `langs=` is present.
    lang_rule = ""
    if any_with_langs:
        lang_rule = (
            "FILE-PATH RULE: each project's `langs=` field lists its "
            "actual file-extension distribution (highest count first) "
            "from the indexed code. EVERY file path you propose for a "
            "project MUST end in one of that project's listed extensions. "
            "Never write a `.py` path for a project whose top extension "
            "is `.cs`, never write a `.cs` path for a `.py` project, etc. "
            "If your fix would require a different stack than the project "
            "uses, that's a SCOPING ERROR — set scope=unknown and ask "
            "instead of inventing a path.\n"
        )

    # Atlas-grounded routing rule. When ANY project carries an
    # atlas_summary (the narrative derived from indexed symbols), the
    # model must route work by what the code ACTUALLY contains, not by
    # what the project's human-given NAME suggests. A project named
    # "Python Backend V2" whose atlas_summary says "curriculum design,
    # course configuration" is NOT the home for funnel/lead-capture
    # work even though "Backend" matches the request — and a project
    # named "AI Project" whose atlas_summary says "lead qualification
    # and funnel composition" IS, even though "AI" doesn't pattern-
    # match. This rule is unconditional on atlas presence so missing
    # rows don't silently disable it.
    atlas_rule = (
        "PROJECT-ROUTING RULE: when a project shows an `atlas_summary` "
        "line, that narrative is derived from its indexed code and is "
        "the AUTHORITATIVE statement of what the project does. The "
        "project NAME is human-set and can be misleading — trust the "
        "summary over the name. The `atlas_counts` line shows how many "
        "of each symbol kind the project has (endpoint/db_table/"
        "function/class); a project with 0 endpoints is not where you "
        "add HTTP routes, a project with 0 db_tables is not where you "
        "add migrations. Use these signals to decide which project a "
        "todo's `edit_project_ids` should target.\n"
    )

    history_lines = []
    for entry in (history or [])[-6:]:
        role = entry.get("role", "?") or "?"
        text = (entry.get("text") or "")[:200]
        history_lines.append(f"  [{role}] {text}")
    history_block = "\n".join(history_lines) or "  (none)"

    lang_line = ""
    if user_language and user_language != "en":
        _lang_name = _LANG_NAME.get(user_language, user_language)
        lang_line = (
            f"user_language: {user_language} ({_lang_name}) — write "
            f"intent, todos[].description, todos[].acceptance, "
            f"acceptance_criteria, per_project_analysis[].why and "
            f".summary, and reasoning IN {_lang_name}. Keep project_ids, "
            f"repo names, file paths, CLI commands, HTTP methods, JSON "
            f"keys, and scope_hint values in English. Neutral voice in every "
            f"customer-visible field: never the first person plural (in "
            f"Arabic never «منضيف», «بنضيف», «نضيف», «سنضيف», «رح نضيف», "
            f"«نحن», «لدينا»); a todo title starts with a verbal noun or an "
            f"imperative: «إضافة رابط الخدمة إلى README», not «منضيف رابط "
            f"الخدمة…».\n"
        )

    vibe_block = ""
    if vibe_blocks:
        # Cap total vibe content at 30K chars to stay within prompt
        # budget — most workspaces have ≤4 projects, ~5K each fits.
        joined = "\n\n".join(vibe_blocks)
        if len(joined) > 30000:
            joined = joined[:30000] + "\n\n[...truncated]"
        vibe_block = (
            "\nproject_vibe (CLAUDE.md / AGENTS.md per project — STATIC, "
            "written at onboarding; each section is tagged with its age. "
            "Use this for project INTENT / ownership / conventions. For "
            "facts about what files/endpoints/tables exist RIGHT NOW, "
            "trust Atlas (`langs=` per project above, plus DISCOVERY_"
            "REPORT when present). See Section 17a 'Atlas vs Vibe "
            "Conflict Resolution' in the system prompt.):\n"
            + joined
            + "\n"
        )

    return (
        f"{lang_line}"
        f"{lang_rule}"
        f"{atlas_rule}"
        f"role: {user_role or 'unknown'}\n"
        f"projects:\n{proj_block}\n"
        f"{vibe_block}"
        f"recent_history:\n{history_block}\n"
        f"message: {__import__('v2.owner_words', fromlist=['fit']).fit(message)}"  # owner-words-first
    )


# ─────────────────────────────────────────────────────────────────────
# JSON extraction — reuses the same regex strategy as v2/brain.py
# ─────────────────────────────────────────────────────────────────────

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)
_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)


def _strip_invisible_marks(s: str) -> str:
    """Strip BOM / RTL / LTR marks LLMs sometimes prepend on Arabic
    responses. These bytes break json.loads even when the rest of the
    text is valid."""
    INVISIBLE = ("﻿", "‎", "‏", "‪", "‫", "‬",
                 "‭", "‮", "⁦", "⁧", "⁨", "⁩")
    out = s
    for mark in INVISIBLE:
        out = out.replace(mark, "")
    return out


def _strip_trailing_commas(s: str) -> str:
    """LLMs frequently emit trailing commas before `]` or `}` (legal in
    JSON5, illegal in strict JSON). Cheap to strip; safe because no
    legitimate JSON value contains a `,` immediately followed by only
    whitespace + a closing bracket."""
    return re.sub(r",(\s*[\]}])", r"\1", s)


def _balanced_object_slice(s: str) -> str | None:
    """Return the first balanced `{...}` substring, ignoring braces that
    appear inside string literals. Handles the case where the existing
    `\\{.*\\}` regex grabs a too-greedy span that contains an extra
    closing brace from prose, or a truncated tail.

    Returns None if no balanced object exists (e.g. response was truncated
    mid-JSON before the closing brace)."""
    start = s.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escape = False
    for i in range(start, len(s)):
        c = s[i]
        if in_string:
            if escape:
                escape = False
            elif c == "\\":
                escape = True
            elif c == '"':
                in_string = False
            continue
        if c == '"':
            in_string = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return s[start:i + 1]
    return None


def _parse_spec_json(raw: str) -> dict:
    """Extract a JSON object from LLM output, tolerating:
      - leading prose ("Here's the spec:")
      - `\\`\\`\\`json ... \\`\\`\\`` and `\\`\\`\\`...\\`\\`\\`` fences
      - leading BOM / RTL marks (Arabic responses)
      - trailing commas (JSON5 leak)
      - trailing prose ("Let me know if you'd like changes.")

    Returns `{}` when the response is genuinely truncated or non-JSON.
    """
    if not raw:
        return {}
    txt = _strip_invisible_marks(raw).strip()

    # 1. Explicit fenced block — ```json {...} ``` or ``` {...} ```.
    m = _JSON_FENCE_RE.search(txt)
    if m:
        candidate = m.group(1)
        for attempt in (candidate, _strip_trailing_commas(candidate)):
            try:
                return json.loads(attempt)
            except json.JSONDecodeError:
                continue

    # 2. Bracket-balance scan — finds the first balanced `{...}` even
    # when there's prose around it. Robust against the greedy
    # `\\{.*\\}` regex grabbing too much.
    candidate = _balanced_object_slice(txt)
    if candidate:
        for attempt in (candidate, _strip_trailing_commas(candidate)):
            try:
                return json.loads(attempt)
            except json.JSONDecodeError:
                continue

    # 3. Greedy `\\{.*\\}` regex — catches the case where the JSON
    # contains an unescaped `}` inside a string and the bracket scanner
    # closed prematurely.
    m = _JSON_OBJECT_RE.search(txt)
    if m:
        candidate = m.group(0)
        for attempt in (candidate, _strip_trailing_commas(candidate)):
            try:
                return json.loads(attempt)
            except json.JSONDecodeError:
                continue

    # 4. Whole-text JSON parse, with trailing-comma fixup.
    for attempt in (txt, _strip_trailing_commas(txt)):
        try:
            return json.loads(attempt)
        except json.JSONDecodeError:
            continue

    return {}


# Reference-only language scanner. Matched against the `why` field of
# per_project_analysis entries to demote affects=True entries that
# describe a project as "reference only / no changes". Patterns gathered
# from real Sonnet 4.6 + GLM-5 outputs on prod (2026-05-04).
_REFERENCE_ONLY_PATTERNS = (
    # English — order doesn't matter; substring match
    "reference only",
    "reference project only",
    "read-only reference",
    "read only reference",
    "no edits",
    "no changes",  # catches "no changes needed", "no changes required", etc.
    "no modifications",
    "not modified",
    "context only",
    "for reference",
    # Arabic — what GLM-5 + Sonnet 4.6 actually emitted on prod
    "مرجع فقط",
    "مرجعي فقط",
    "مرجع قراءة",
    "للقراءة فقط",
    "بدون تعديل",
    "لا توجد تعديلات",
    "لا يتم تعديل",
    "لا توجد تغييرات",
    "ولا توجد",  # leading "wa-" form: "and there are no..."
    "لا يحت",     # truncates "لا يحتاج إلى تعديل" / "لا يحتوي على تغييرات"
)


def _looks_reference_only(why: str) -> bool:
    """True if `why` contains language indicating the project needs no
    edits — i.e. it's reference context for changes happening elsewhere.
    Case-insensitive on the English patterns; Arabic is matched verbatim
    (Arabic doesn't have case)."""
    if not why:
        return False
    haystack = why.lower()
    return any(p in haystack for p in _REFERENCE_ONLY_PATTERNS)


# Patterns that mark a todo as research/discovery, NOT a code change.
# Multilingual — Arabic + English at minimum. Matched against title +
# description (lowercased for English; Arabic matched verbatim).
#
# Conservative: only fires when the verb is clearly "look/read/extract"
# AND the rest of the title doesn't promise a code change. Each entry
# is a (positive_marker, negative_marker_or_None) pair — the todo is
# research-only when positive matches AND negative does NOT match.
_RESEARCH_ONLY_POSITIVE_MARKERS: tuple[str, ...] = (
    # English
    "before any modification",
    "before any changes",
    "before making changes",
    "before we start",
    "investigate ",
    "research ",
    "extract the ",
    "extract design",
    "read and document",
    "read and analyze",
    "analyze the ",
    "analyzer reads",
    "audit the ",
    "audit current",
    "audit and remove any",  # spec_gen variant — verify-then-maybe-edit, treat as research
    "discover ",
    "explore the ",
    "review the codebase",
    # ── 2026-05-16 extension: customer 12-todo SCORM spec slipped 6 research
    # todos past this gate. Adding the exact wording the LLM emitted so
    # any future variant of "look at the code and tell me / list / verify"
    # is caught — these would otherwise hit `_execute_project_group` with
    # no concrete plan and produce empty-or-wrong PRs.
    "search the ",                       # "Search the Backend v1 codebase..."
    "search all ",                       # "Search all four projects..."
    "produce a list",                    # "...produce a list of all files"
    "produce a concrete list",
    "produce a report",
    "verify that ",                      # "Verify that the B2B service..."
    "confirm that ",                     # "Confirm that..."
    "check that ",                       # "Check that..."
    "trace the full ",                   # "Trace the full SCORM... flow"
    "trace the ",                        # broader catch
    "identify every ",                   # "Identify every controller action..."
    "identify all ",                     # variant
    "list all ",                         # "List all references to..."
    "list every ",                       # variant
    "map all ",                          # "Map all callers of..."
    "end-to-end: verify",                # "...path end-to-end: verify"
    # Arabic — common phrasings the spec generator emits for research
    "قبل البدء",                # "before starting"
    "قبل أي تعديل",              # "before any modification"
    "قبل القيام بأي تعديل",       # "before performing any modification"
    "يقوم المحلل بقراءة",         # "the analyzer reads"
    "يقوم بقراءة",               # "performs a reading of"
    "يقوم بتحليل",               # "performs an analysis of"
    "استخراج نظام",              # "extracting the system of [design/etc]"
    "استكشاف ",                  # "explore"
    "تحليل الكود",                # "analyze the code"
    # Arabic verify/confirm/list wording — symmetric with the English additions
    "تأكد من ",                  # "make sure that"
    "تحقق من ",                  # "verify that"
    "قائمة بكل ",                # "a list of all"
    "اعرض كل ",                  # "show all"
    "ابحث في ",                  # "search in"
)

# Code-change verbs. If ANY of these appear in title/desc, the todo is
# NOT research-only — it's a real change (even if it also mentions
# "review" / "analyze" as part of describing the work).
_CODE_CHANGE_VERB_MARKERS: tuple[str, ...] = (
    # English
    "rebuild ", "rewrite ", "refactor ", "implement ", "add ",
    "create ", "remove ", "delete ", "change ", "update ", "fix ",
    "modify ", "build ", "migrate ", "convert ", "rename ",
    "replace ", "patch ", "merge ",
    # 2026-05-16: "neutralize" / "wire" / "extract" — picked up from
    # real customer prompts where the model accurately classifies
    # these as code-change intent. Add liberally; conservative misses
    # are far worse than false-positive keeps.
    "neutralize ", "wire ", "extract ", "drop ", "purge ", "strip ",
    # Arabic
    "إعادة بناء",      # "rebuild"
    "إعادة كتابة",      # "rewrite"
    "إضافة ",          # "adding"
    "حذف ",            # "delete"
    "تعديل ",          # "modify"
    "إصلاح ",          # "fix"
    "تنفيذ ",          # "implement"
    "تحويل ",          # "convert"
    "تحديث ",          # "update"
    "استبدال",         # "replace"
    "إزالة",           # "removal"
)


# Concrete-artifact markers — symbols a real code-change todo would name.
# We don't require these strictly (regex would over-fit), but a todo with
# a code-change verb AND zero concrete-artifact signals is suspicious.
# Used by `_has_concrete_deliverable` as a soft heuristic.
#
# Each pattern is tuned to catch CODE identifiers, not English sentence-
# starters. The PascalCase rule requires TWO capitals (otherwise "Make",
# "Remove", "Update" would all match as identifiers and slip every todo
# through).
_CONCRETE_ARTIFACT_PATTERNS = (
    # File-path-like: dot-separated extension or slash-path
    r"\.[a-zA-Z]{1,4}\b",                    # .cs, .ts, .py, .yml, .vue
    r"/[A-Za-z][A-Za-z0-9_.-]+",             # /CourseService, /views/foo
    # Multi-capital tokens (Acronyms + PascalCase identifiers): SCORM,
    # CourseService, ScormReportingService, MAS_MAT_Contents.
    # Requires AT LEAST 2 uppercase letters in the token — that's the
    # bright line between an English sentence-start ("Remove") and a
    # code identifier.
    r"\b[A-Z][a-zA-Z0-9]*[A-Z][a-zA-Z0-9]*\b",
    # snake_case ≥ 2 segments (table/column names, function names)
    r"\b[a-z][a-z0-9]+_[a-z0-9_]+\b",
    # camelCase ≥ 2 segments (function/var names: scormPackageId, etc.)
    r"\b[a-z][a-z0-9]*[A-Z][A-Za-z0-9]+\b",
    # Quoted/backticked tokens — when the spec uses `foo.bar` or "Card.tsx",
    # treat the quoted span as evidence of a concrete artifact.
    r"`[A-Za-z0-9_./-]+`",
    r"['\"][A-Za-z0-9_./-]+['\"]",
)


def _has_concrete_deliverable(desc: str, title: str = "") -> bool:
    """True when the todo description names at least one concrete
    artifact (file/symbol/path). Catches the case where a todo has a
    code-change verb in passing but no concrete target — i.e. research
    disguised with a verb prefix. Conservative: returns True on ANY
    pattern match, so plain-English requests like "remove the X" pass
    as long as X is a PascalCase / snake_case / dotted token.

    Used by the post-validator (Layer 3) to drop todos that have a
    verb but no target. NOT a regex-perfect rule — relies on the
    title-pattern + role=edit checks to handle the common cases.
    """
    if not desc and not title:
        return False
    import re as _re_chk
    haystack = (title or "") + "\n" + (desc or "")
    for p in _CONCRETE_ARTIFACT_PATTERNS:
        if _re_chk.search(p, haystack):
            return True
    return False


# Markers in acceptance criteria / spec text that signal "the customer
# is asking for multi-component / cross-cutting work". When acceptance
# implies multi-artifact scope but the spec ships only ONE todo, that's
# a decomposition failure — flag it.
# Markers that signal GENUINE multi-artifact intent ("rebuild ALL the
# components/pages"), used by the single-todo decomposition gate.
#
# 2026-06-17 false-positive fix: REMOVED the weak markers that matched bare
# subject-matter plurals — `" components "` / `" pages "` (+ ,/. variants),
# `"across the"`, and Arabic `"في كل"`. Those fire on phrasing that merely
# MENTIONS pages/components without implying multiple artifacts. A sitemap
# change's acceptance ("returns paths for all pages across the site") is one
# focused backend edit, yet tripped 3 of these → hard-rejected a valid
# single-project spec (sid fdd26b60). Kept only markers that require an
# explicit ALL/EVERY quantifier or a multi-artifact conjunction, which
# genuinely imply a decomposable rebuild.
_MULTI_COMPONENT_ACCEPTANCE_MARKERS: tuple[str, ...] = (
    # English — explicit "all/every <artifact>" quantifiers
    "all components", "every component", "all pages", "every page",
    "all the components", "all the pages",
    "everywhere", "throughout the",
    "all related", "all relevant",
    "all course", "all lesson", "all the cards", "every card",
    # multi-artifact conjunctions (genuinely ≥2 artifact families)
    "lessons and courses", "courses and lessons",
    "cards and pages", "pages and cards",
    # Arabic — explicit multi-artifact phrasing
    "جميع المكونات",     # "all components"
    "كل المكونات",       # "all components"
    "جميع الصفحات",      # "all pages"
    "كل الصفحات",        # "all pages"
    "المكونات والصفحات", # "the components and pages"
    "الكورسات والدروس",  # "the courses and lessons"
    "الدروس والكورسات",  # "the lessons and courses"
    "الدروس والدورات",   # "the lessons and courses (variant)"
    "الدورات والدروس",   # "the courses and lessons (variant)"
    "كل ما يتعلق",        # "everything related to"
)


def _acceptance_implies_multi_component(d: dict) -> bool:
    """Inspect spec acceptance criteria + reasoning to decide whether
    the customer's intent is multi-artifact (multiple components/pages).
    Used by the single-todo decomposition gate below.
    """
    haystacks: list[str] = []
    for key in ("acceptance", "acceptance_criteria", "reasoning",
                "summary", "title", "description"):
        v = d.get(key)
        if isinstance(v, str):
            haystacks.append(v)
        elif isinstance(v, list):
            for item in v:
                if isinstance(item, str):
                    haystacks.append(item)
                elif isinstance(item, dict):
                    for sub in ("text", "criterion", "description"):
                        if isinstance(item.get(sub), str):
                            haystacks.append(item[sub])
    text = "\n".join(haystacks).lower()
    if not text.strip():
        return False
    return any(m in text for m in _MULTI_COMPONENT_ACCEPTANCE_MARKERS)


def _user_asked_for_tests(message: str) -> bool:
    """True iff the customer's message contains an explicit test verb.

    The SINGLE gate for `verification` / `test_update` todos (Section 8).
    2026-11-03 an EXPLICIT ask only (v2/test_policy)
    — a project brief's mark decides; Squad's text never counts.
    """
    from v2 import test_policy  # noqa: PLC0415
    return test_policy.asked(message or "")


def _restrip(replaced: dict, user_message: str, projects: Optional[list] = None) -> dict:
    """the strip again on a REPLACED spec (every retry)."""
    from v2.agents import verify_fold  # noqa: PLC0415
    return verify_fold.restrip(replaced, user_message, projects)


def _strip_unsolicited_test_todos(parsed: dict, user_message: str, projects: Optional[list] = None) -> int:
    """Auto-strip `verification` + `test_update` todos when the customer
    did NOT use an explicit test verb. Returns the number stripped.

    Belt-and-suspenders to the prompt rule in Section 8 + Section 22 self-check item #9 (founder
    incident 2026-05-18: Apple Pay request → unsolicited "اختبار شامل لتدفق Apple Pay" todo).
    Acceptance criteria of stripped todos stay (code_change todos meet them via `done_when`).
    2026-11-09 a code todo whose deliverable IS tests goes too (v2/no_tests_guard).
    2026-11-12 a stripped verification folds into the earlier step's
    acceptance, or becomes ONE «check and adapt only if needed» step on the owning project.
    """
    from v2.agents import verify_fold  # noqa: PLC0415
    n_setup = _strip_unrequested_setup(parsed, user_message)   # live run #2: pytest.ini + requirements-dev.txt
    if _user_asked_for_tests(user_message) or _rtc.keep_tests(parsed, user_message, projects):
        return n_setup  # user / plan tweak / repo conventions → keep the test todos the LLM emitted
    todos = parsed.get("todos") or []
    if not isinstance(todos, list):
        return n_setup
    kept = []
    kept_old: list = []
    stripped = 0
    for _i, t in enumerate(todos):
        if not isinstance(t, dict):
            kept.append(t)
            kept_old.append(_i)
            continue
        tt = str(_todo_field(t, "todo_type") or "").strip().lower()   # hardened shape: data.todo_type
        if tt == "verification" and (conv := verify_fold.on_strip(t, kept, projects)) is not None:
            kept.append(conv)
            kept_old.append(_i)
            continue
        if tt in ("verification", "test_update"):
            stripped += 1
            print(
                f"[spec_gen] stripped unsolicited {tt} todo: "
                f"title={str(_todo_field(t, 'title') or '')[:80]!r} "
                f"(user did not use a test verb)",
                flush=True,
            )
            continue
        kept.append(t)
        kept_old.append(_i)
    from v2 import no_tests_guard as _ntg  # noqa: PLC0415
    kept, kept_old, _n_ntg = _ntg.spec_strip(kept, kept_old, user_message, _todo_field)
    stripped += _n_ntg
    if stripped:
        parsed["todos"] = kept
        # RE-BIND: this strip re-indexes the todo list, and it runs AFTER
        # validation. Without the remap every contract party, every dag edge and
        # every coverage addressee kept its OLD position and bound the WRONG
        # todo — silently, on a spec that looked enforced (2026-09-07 hunt).
        from v2.contracts.rebind import rebind_after_compaction  # noqa: PLC0415
        rebind_after_compaction(parsed, kept_old, len(todos))
    return stripped + n_setup


def _strip_unrequested_setup(parsed: dict, user_message: str) -> int:
    """Drop the setup / config / dependency-manifest todos the user did not ask for (v2/no_setup_guard)."""
    from v2 import no_setup_guard as _nsg  # noqa: PLC0415
    todos = parsed.get("todos") or []
    if not isinstance(todos, list) or not todos:
        return 0
    kept, kept_old, n = _nsg.spec_strip(todos, list(range(len(todos))), user_message, _todo_field)
    if n:
        parsed["todos"] = kept
        from v2.contracts.rebind import rebind_after_compaction  # noqa: PLC0415
        rebind_after_compaction(parsed, kept_old, len(todos))
    return n


def _is_research_only_by_title(
    title: str, desc: str, todo_type: str = ""
) -> bool:
    """Return True iff title/description match a research/discovery
    pattern AND don't promise any code-change verb.

    ── 2026-05-23 (Acme funnel incident) ──
    The model emits an EXPLICIT `todo_type` field on every todo
    (`code_change` / `verification` / `migration` / etc — see
    `_VALID_TODO_TYPES`). When the model has classified a todo as
    `code_change`, that IS the LLM's research-vs-change decision.
    Trust it. The regex heuristic below was originally a backstop
    for un-classified todos, but it grew into a hard drop that
    second-guessed the model — five attempts of the funnel spec
    failed because Sonnet's `code_change` todos for the Main App
    were misclassified as research-only by a substring false-positive
    (`تحقق من ` "verify that" matching inside `التحقق من` "the
    verification of" in a perfectly legit form-validation
    description). The regex would have needed an Arabic-build-verb
    expansion to handle this — but that's a hardcoded-list treadmill
    that will keep missing words. The real fix: short-circuit on the
    model's own classification.

    Heuristic now only fires when `todo_type` is missing or non-
    canonical (legacy specs / model errored / etc.). For valid
    `code_change` / `verification` / `migration` / `config_change`
    classifications, the model's decision wins.

    Conservative — designed to catch the customer-visible 2026-05-06
    case (S-B6MFPC.M1 Studyportal "قبل البدء بأي تعديل، يقوم المحلل
    بقراءة لوحة الإدارة واستخراج نظام التصميم") without false-
    positive-dropping legitimate rebuild/refactor todos.
    """
    if not title and not desc:
        return False

    # ── PRIMARY: trust the model's classification when it's there ──
    # The model already labelled this todo. If it says "code_change"
    # (or any other concrete change type), we're done — don't run
    # the substring regex that has tripped on legitimate Arabic
    # build todos. Only fall through to the regex backstop when
    # todo_type is missing / unknown / explicitly research-shaped.
    tt = (todo_type or "").strip().lower()
    _CHANGE_TODO_TYPES = {"code_change", "migration", "config_change"}
    if tt in _CHANGE_TODO_TYPES:
        return False

    # Lowercase for case-insensitive English matching; Arabic is
    # case-less so it's unaffected.
    haystack_title = (title or "").lower()
    haystack_desc = (desc or "").lower()
    haystack = f"{haystack_title}\n{haystack_desc}"

    has_research = any(m in haystack for m in _RESEARCH_ONLY_POSITIVE_MARKERS)
    if not has_research:
        return False
    has_change_verb = any(m in haystack for m in _CODE_CHANGE_VERB_MARKERS)
    if has_change_verb:
        return False
    return True


_VALID_ROLES: frozenset[str] = frozenset({"edit", "reference", "unrelated"})
_VALID_RISKS: frozenset[str] = frozenset({"low", "medium", "high", "critical"})

# 10/10 contract Section 4 — every todo carries one of these types so
# downstream consumers can branch on intent without natural-language
# regex inference (per Rule #23: the schema IS the control system).
# Note: there is NO `cleanup` / removal todo_type — SquadCode never
# deletes files or code (No-Deletion Law, _SYSTEM_PROMPT Section 4.7).
_VALID_TODO_TYPES: frozenset[str] = frozenset({
    "code_change",
    "verification",
    "migration",
    "contract_update",
    "config_change",
    "test_update",
})

# 10/10 contract Section 1 — every spec carries one of these top-level
# request_types. Mapping to legacy scope_hint happens at the end of
# validate(). work → scope_hint stays (minimal/targeted/sprint).
# question/chat/unknown override scope_hint.
_VALID_REQUEST_TYPES: frozenset[str] = frozenset({
    "work", "question", "chat", "unknown",
})


# Phase 4.2 — Ambiguity detection.
# Matches `<PascalArtifact> or <PascalArtifact>` patterns in todo
# descriptions, signalling the spec_gen LLM emitted two alternatives
# instead of resolving to one. Conservative: requires both sides to
# look like component / page names (PascalCase, ≥2 chars, no spaces).
_AMBIGUOUS_OR_RE = re.compile(
    r"\b([A-Z][A-Za-z0-9]{2,40})\s+or\s+([A-Z][A-Za-z0-9]{2,40})\b"
)


# Rebuild detection — used by the brand-source reference enforcement
# check (a "rebuild/redesign" spec must cite its brand-source project).
_REBUILD_TRIGGERS = (
    "rebuild", "redesign", "replace", "swap",
    "إعادة بناء", "إعادة تصميم", "استبدال",
)


def _spec_implies_rebuild(d: dict) -> bool:
    """True if the spec's intent / acceptance / todos look like a
    component rebuild-and-swap."""
    haystacks: list[str] = []
    intent = d.get("intent") or ""
    if isinstance(intent, str):
        haystacks.append(intent.lower())
    for t in (d.get("todos") or []):
        if isinstance(t, dict):
            for k in ("title", "description"):
                v = t.get(k)
                if isinstance(v, str):
                    haystacks.append(v.lower())
    text = " ".join(haystacks)
    return any(trig in text for trig in _REBUILD_TRIGGERS)


# No-Deletion Law (_SYSTEM_PROMPT Section 4.7) — a todo whose deliverable
# is deletion / non-existence must never ship. Built from shared sub-
# patterns so the gate (_DELETION_DONE_WHEN_RE) and the hard set
# (_HARD_DELETION_RE) can never drift apart. Every pattern is ARTIFACT-NOUN-
# gated so legit bug-fix done_whens ("the 404 error no longer occurs",
# "strip whitespace from input") are NOT matched. Covers passive, imperative
# and multiword phrasings across the deletion-verb family and every tense.
# NB: 'column'/'table' are deliberately EXCLUDED — a DB "DROP COLUMN/TABLE"
# is a legitimate `migration` op (not a file/code deletion) with no executor
# backstop, so flagging it would over-block a legal migration done_when.
_DEL_ART = (
    r"(?:file|class|method|function|endpoint|component|module|service|code|"
    r"implementation|controller|handler|route|page|view|screen|"
    r"migration|template|layout|model|schema|dto|enum|interface|directive|"
    r"pipe|guard|resolver|reducer|saga|hook)"
)
_DEL_ADJ = r"(?:[\w'-]+\s+){0,3}"   # optional adjectives between 'the' and the noun
_DEL_AUX = r"(?:is|are|was|were|has\s+been|have\s+been|been|gets?|getting)"
# deletion verbs — past/participle (passive "X is <verb>") + base (imperative)
_DEL_PP = (
    r"(?:deleted|removed|purged|wiped|eliminated|dropped|discarded|scrapped|"
    r"stripped|erased|expunged|gutted|taken\s+out|ripped\s+out|pulled\s+out|"
    r"gotten\s+rid\s+of)"
)
_DEL_BASE = (
    r"(?:delete|remove|purge|wipe|eliminate|drop|discard|scrap|strip|erase|"
    r"expunge|gut)"
)
# A single-token PascalCase artifact (LoginComponent, UserController,
# PaymentService) — the noun is embedded in the token, so the spaced-noun
# branches miss it. Case-SENSITIVE (?-i:) so it never matches a lowercase
# common word; gated to code suffixes so it's unambiguously an artifact.
_DEL_PASCAL = (
    r"(?-i:[A-Z][A-Za-z0-9]*(?:Component|Controller|Service|Module|Page|View|"
    r"Directive|Pipe|Guard|Resolver|Reducer|Repository|Repo|Handler|Model|Dto|"
    r"Entity|Endpoint|Middleware|Factory|Provider|Store|Saga|Hook|Schema|"
    r"Manager|Validator|Mapper|Adapter|Gateway|Interceptor))"
)
# Every non-existence / removal demand is HARD — no retire marker excuses it
# (the Law mandates "retired (404/unexported)", never "removed/deleted/...").
_HARD_DELETION_RE = re.compile(
    # NB: the deletion participles (deleted/purged/wiped/...) are NOT matched
    # bare — they are noun-gated via the passive / imperative / from-repo
    # branches below, so a runtime DATA op ("the duplicate row is deleted",
    # "the cache is purged", "stale records are wiped") is NOT a code/file
    # deletion and stays legit.
    r"\bno\s+longer\s+(?:exists?|present)\b"
    r"|\b(?:deleted|removed|purged|wiped|eliminated|expunged)\s+from\s+the\s+"
    r"(?:repo|repository|codebase)\b"
    r"|\b" + _DEL_ART + r"s?\s+" + _DEL_AUX + r"\s+" + _DEL_PP + r"\b"
    r"|\b" + _DEL_BASE + r"\s+(?:out\s+)?the\s+" + _DEL_ADJ + _DEL_ART + r"\b"
    r"|\b(?:get(?:s|ting)?\s+rid\s+of|tak(?:e|es|en|ing)\s+out|"
    r"rip(?:s|ped|ping)?\s+out|pull(?:s|ed|ing)?\s+out)\s+(?:the\s+)?"
    + _DEL_ADJ + _DEL_ART + r"\b"
    # in-place body-gut (no whole-file backstop catches this): an artifact's
    # body emptied/removed (gated on a code-artifact noun so "request body"
    # is safe), a method/file blanked, or an artifact left empty / no-op'd
    r"|\b(?:function|method|class|controller|handler|component|service|module|"
    r"file)\s+body\s+(?:" + _DEL_AUX + r"\s+)?"
    r"(?:removed|deleted|emptied|blanked|stubbed|gutted|cleared)(?:\s+out)?\b"
    r"|\b(?:method|file)\s+(?:" + _DEL_AUX + r"\s+)?"
    r"(?:emptied|blanked|stubbed|gutted|cleared)(?:\s+out)?\b"
    r"|\b" + _DEL_ART + r"\s+(?:is\s+)?(?:left\s+empty|reduced\s+to\s+a\s+no-?op)\b"
    r"|\b(?:empt(?:y|ied)|blank(?:ed)?|stub(?:bed)?|gut)\s+(?:out\s+)?the\s+"
    r"(?:body|method|file)\b"
    # single-token PascalCase artifact: passive "X is deleted" + imperative
    r"|\b" + _DEL_PASCAL + r"\s+" + _DEL_AUX + r"\s+" + _DEL_PP + r"\b"
    r"|\b" + _DEL_BASE + r"\s+(?:out\s+)?the\s+" + _DEL_ADJ + _DEL_PASCAL + r"\b"
    r"|تم\s+حذف",
    re.IGNORECASE,
)
# The ONLY soft, marker-excusable trigger: "no remaining callers/references"
# — the Supersession Law's OWN idiom, which legitimately co-occurs with
# retirement. Full gate = soft OR hard.
_SOFT_DELETION_RE = re.compile(
    r"\bno\s+(?:remaining\s+)?(?:trace|callers?|references?|imports?|usages?|callsites?)\b",
    re.IGNORECASE,
)
_DELETION_DONE_WHEN_RE = re.compile(
    _HARD_DELETION_RE.pattern + r"|" + _SOFT_DELETION_RE.pattern,
    re.IGNORECASE,
)
# A done_when carrying a STRONG retire marker is the Law's prescribed
# phrasing; it excuses ONLY a soft (no-caller) match — every real deletion
# is HARD-caught first, so a whole-string strong check here can't let one
# through, and the executor's physical delete-block is the final net.
_SUPERSESSION_STRONG_RE = re.compile(
    r"deprecat|obsolete|superseded|retired|marked\s+dead|unexported|"
    r"returns?\s+404|no\s+longer\s+reachable",
    re.IGNORECASE,
)


def _todo_demands_deletion(t: dict) -> bool:
    """True if a hardened todo's done_when demands deletion / non-
    existence — forbidden by the No-Deletion Law. The Supersession Law's
    own retire phrasing is NOT a deletion: the soft 'no remaining callers/
    references' trigger is excused when a STRONG retire marker is present
    anywhere in the done_when (every real file/removed/deleted/emptied
    deletion is independently HARD-caught first, so a whole-string strong
    check on the soft path can never let one through)."""
    if not isinstance(t, dict):
        return False
    data = t.get("data") or {}
    done_when = str(data.get("done_when") or t.get("acceptance") or "")
    if not _DELETION_DONE_WHEN_RE.search(done_when):
        return False
    if _HARD_DELETION_RE.search(done_when):
        return True  # physical / non-existence demand — no marker excuses it
    return not _SUPERSESSION_STRONG_RE.search(done_when)


def _detect_ambiguous_todo(desc: str) -> str | None:
    """Return the ambiguous phrase if the todo description names two
    PascalCase artifacts joined by `or`, else None.

    Allow-listed verbs/conjunctions that legitimately precede `or`
    (e.g. `update X or remove it`) are NOT matched because the right-
    side noun starts lowercase. The regex requires PascalCase on both
    sides — that's the spec_gen failure mode we're catching.
    """
    if not desc:
        return None
    # Avoid blocking legitimate "X or Y, whichever exists" disclaimers
    # — those usually have a comma or clarifier ("if it exists").
    if " whichever " in desc.lower() or " if it exists" in desc.lower():
        return None
    m = _AMBIGUOUS_OR_RE.search(desc)
    if not m:
        return None
    left, right = m.group(1), m.group(2)
    # Skip well-known type-narrowing patterns: e.g. `Foo or Bar` where
    # one side is `null`/`undefined`/`None`/`String`/`Number` (TS types).
    type_terms = {"None", "Null", "Undefined", "String", "Number",
                  "Boolean", "Object", "Array", "Promise", "Result"}
    if left in type_terms or right in type_terms:
        return None
    return f"{left} or {right}"


def _uncovered_criteria(structured: list[dict]) -> list[str]:
    """Acceptance criteria that no todo delivers (step 3 — traceability).

    The post-parse step filters each criterion's `covered_by_todo_titles`
    down to titles that match a real todo — so an empty cover here means
    the spec PROMISES a criterion but ships no todo that delivers it
    (the "missing Basic-frontend todo" failure class). Pure + deterministic.
    """
    out: list[str] = []
    for entry in structured or []:
        if not isinstance(entry, dict):
            continue
        crit = (entry.get("criterion") or "").strip()
        if not crit:
            continue
        if not (entry.get("covered_by_todo_titles") or []):
            out.append(crit)
    return out


# Below this length, a normalized `covered_by_todo_titles` entry is too generic
# to bind a criterion to a todo by CONTAINMENT alone ("api test", "fix bug") —
# it would bleed onto every todo whose title happens to contain those words.
# Exact normalized equality is always honored regardless of length; only the
# containment fallback is length-gated. 12 chars ≈ two real words.
_MIN_COVER_CONTAINMENT_LEN = 12


def _resolve_covered_titles(covered: Any, real_titles: list[str]) -> list[str]:
    """Map each LLM-asserted `covered_by_todo_titles` entry to the REAL todo
    title(s) it refers to, using the SAME normalize+containment match the
    DOWNSTREAM acceptance grader uses (`feature_acceptance.criteria_for_todo`
    → `nt == title or nt in title or title in nt` over `_norm`).

    Root fix (2026-09-15, spec_bee4f091 / spec_d489ceb / spec_202ad2de): the old
    filter kept an entry ONLY on EXACT set-membership
    (`c.strip().lower() in {title.strip().lower(), …}`), while every consumer of
    the result matches tolerantly — `criteria_for_todo` with normalized
    containment, `coverage_honesty.build_report` with an exact *lowercased* dict
    lookup against the executed todo title. The upstream filter was therefore
    STRICTER than its own consumers: any whitespace / punctuation / case drift,
    or the `title = … or desc[:80]` fallback when the LLM omits a todo title,
    silently zeroed a criterion's coverage. A criterion the LLM DID bind to a
    todo was then reported orphaned, and `coverage_honesty` stamped it
    NOT_PLANNED → the spec shipped `completed_unverified` / `partial_success`
    even though the todo delivered the work.

    Returns the matched REAL todo titles (canonicalized so BOTH the containment
    grader AND the exact-lowercased `coverage_honesty` lookup succeed), deduped
    and order-preserving. An entry that matches no real todo is dropped —
    identical to the old behavior for a genuinely orphaned criterion, so a real
    decomposition gap is still surfaced by `_uncovered_criteria`. Pure; never
    raises. Matching mirrors the grader for equality; the containment fallback
    is length-gated (`_MIN_COVER_CONTAINMENT_LEN`) so a short, generic entry
    cannot bleed onto an unrelated todo — this recovers the LLM's OWN binding,
    it never invents coverage.
    """
    from v2.feature_acceptance import _norm  # noqa: PLC0415 — one source of truth for the grader's match

    if not isinstance(covered, list):
        return []
    real: list[tuple[str, str]] = [
        (t, _norm(t)) for t in real_titles
        if isinstance(t, str) and t.strip()
    ]
    out: list[str] = []
    seen: set[str] = set()
    for c in covered:
        if not isinstance(c, str) or not c.strip():
            continue
        nc = _norm(c)
        if not nc:
            continue
        for title, nr in real:
            if not nr:
                continue
            if nc == nr:
                matched = True
            elif (nc in nr or nr in nc) and min(len(nc), len(nr)) >= _MIN_COVER_CONTAINMENT_LEN:
                matched = True
            else:
                matched = False
            if matched and title not in seen:
                seen.add(title)
                out.append(title)
    return out


_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _derive_todo_id(raw_id: str, title: str, seen: set[str]) -> str:
    """Hybrid-C stable spec-level todo id.

    The model MAY emit `todo.id`; if it's a clean snake_case slug and
    unique, honor it. Otherwise derive one from the title (slugified),
    deduping with a numeric suffix. Never raises — the model can never
    reject a spec by omitting/fumbling an id. The returned id is unique
    within `seen` (which is mutated to reserve it).
    """
    cand = (raw_id or "").strip().lower()
    cand = _SLUG_RE.sub("_", cand).strip("_")
    if not cand:
        cand = _SLUG_RE.sub("_", (title or "todo").lower()).strip("_") or "todo"
    cand = cand[:60]
    base = cand
    n = 2
    while cand in seen:
        cand = f"{base}_{n}"
        n += 1
    seen.add(cand)
    return cand


def _enforce_scope_lock(d: dict, scope_lock: set[str]) -> dict:
    """Phase 2 scope-override fix (2026-06-24). Demote any project the model
    routed as role=edit that sits OUTSIDE an explicit, HARD user scope lock down
    to role=reference, and strip it from every todo's edit set. This is the
    deterministic guarantee behind the invariant "explicit user scope is NEVER
    silently overridden": even if discovery's affects→role mapping or the model
    over-includes, the customer-facing affected set is reconciled to ⊆ lock.

    Reconciliation with the validator (intentional, see plan):
      - Demoting edit→reference makes the project escape the post-loop
        edit-coverage gate (it only rejects role=edit orphans) and Hard Rules
        7b/1b (which consult the affects==true set) — so no covering-todo is
        demanded for a context project.
      - A todo whose edit set becomes EMPTY after stripping existed only for the
        over-included project → drop it (this is where the cost saving comes
        from: a dropped project also drops its todo's analysis+exec).

    Mutates and returns `d`. No-op when `scope_lock` is falsy. Returns telemetry
    via `d["_scope_lock_demoted"]` / `d["_scope_lock_dropped_todos"]`.
    """
    if not scope_lock:
        return d
    projects = d.get("projects")
    if not isinstance(projects, dict):
        return d

    demoted: list[str] = []
    for pid, entry in projects.items():
        if not isinstance(entry, dict):
            continue
        if entry.get("role") == "edit" and pid not in scope_lock:
            entry["role"] = "reference"
            # Preserve the "why" but reframe its summary as reference context.
            if not (entry.get("reference_value") or "").strip():
                entry["reference_value"] = (entry.get("expected_change") or "")
            demoted.append(pid)

    if not demoted:
        d.setdefault("_scope_lock_demoted", [])
        d.setdefault("_scope_lock_dropped_todos", [])
        return d

    demoted_set = set(demoted)
    todos = d.get("todos")
    dropped_titles: list[str] = []
    if isinstance(todos, list):
        kept: list[dict] = []
        kept_old: list[int] = []
        for _i, t in enumerate(todos):
            if not isinstance(t, dict):
                kept.append(t); kept_old.append(_i)
                continue
            # Strip demoted pids from BOTH the canonical and legacy fields.
            had_edit = False
            _data = t.get("data") if isinstance(t.get("data"), dict) else {}
            for holder, key in ((t, "edit_project_ids"), (t, "project_ids"), (_data, "edit_project_ids")):
                vals = holder.get(key)
                if isinstance(vals, list) and vals:
                    had_edit = had_edit or any(p in demoted_set for p in vals)
                    holder[key] = [p for p in vals if p not in demoted_set]
            # A todo that DECLARED edits and now has none existed only for an
            # over-included project → drop it (raw OR hardened shape).
            if not _todo_edit_ids(t) and had_edit:
                # Keep if it still carries reference_project_ids work (e.g.
                # citing the demoted project for context) — only drop pure
                # orphans.
                if not (t.get("reference_project_ids") or []):
                    dropped_titles.append(str(_todo_field(t, "title") or "")[:80])
                    continue
            kept.append(t); kept_old.append(_i)
        d["todos"] = kept
        if len(kept_old) != len(todos):
            from v2.contracts.rebind import rebind_after_compaction  # noqa: PLC0415
            rebind_after_compaction(d, kept_old, len(todos))   # contracts AND dag[] (rebind_after_drop left dag pre-lock)

    d["_scope_lock_demoted"] = demoted
    d["_scope_lock_dropped_todos"] = dropped_titles

    try:
        from observability.metrics import scope_lock_total
        for _ in demoted:
            scope_lock_total.labels(
                event="demoted_project", source="user_explicit",
            ).inc()
        for _ in dropped_titles:
            scope_lock_total.labels(
                event="dropped_todo", source="user_explicit",
            ).inc()
    except Exception:  # noqa: BLE001 — metrics must never break validation
        pass
    return d


def _contract_party_project_check_on() -> bool:
    """Edit B′ (2026-08-06, TICKET-404 prevent-by-construction) — enforce that a
    contract party's todo actually EDITS the party's project. Env kill-switch
    contract-party-project (default on). Never raises."""
    return True


def _todo_edit_ids(todo: Any) -> list:
    from v2.contracts.rebind import todo_edit_ids as _tei  # noqa: PLC0415
    return _tei(todo)


def _todo_field(todo: Any, key: str, default: Any = "") -> Any:
    """Raw-or-hardened read of `title` / `todo_type` / … (top-level, else `data.*`)."""
    from v2.contracts.rebind import todo_field as _tf  # noqa: PLC0415
    return _tf(todo, key, default)


def _party_serves_project(project_id: str, todo_edit_ids: Any) -> bool:
    """True if the todo genuinely edits the party's project — or we can't tell
    (empty project_id / empty edit-ids → True, never a false reject). A False
    means the contract names project X as producer/consumer but the referenced
    todo edits some OTHER project, so X never serves/consumes the route (the
    TICKET-404 invention class). Pure."""
    if not project_id:
        return True
    ids = todo_edit_ids or []
    if isinstance(ids, str):
        ids = [ids]
    ids = [x for x in ids if x]
    if not ids:
        return True  # no edit-ids to verify against → don't block
    return project_id in ids


def _bind_parties(contracts_raw: Any, d: dict) -> Any:
    """Fill empty contract party `project_id`s from the party todo's own edit
    ids and drop an http contract that stays unbindable (live 2026-09-06
    `contract_route_lock_no_parties`: parties with a todo_idx but no
    project_id passed validation and then bound NOBODY, so every gate silently
    no-opped while the spec looked enforced). A drop marks the spec degraded,
    which forces the finalize route-existence pass."""
    from v2.contracts.canon import bind_party_projects  # noqa: PLC0415
    out, report = bind_party_projects(contracts_raw, d.get("todos"))
    if report.get("dropped"):
        d["contracts_degraded"] = True
    return out


def _validate_spec_json(
    d: Any,
    known_project_ids: set[str],
    scope_lock: Optional[set[str]] = None,
    inventory: Optional[list] = None,
) -> tuple[bool, str]:
    """Validate the god-mode spec schema and synthesize the legacy
    `per_project_analysis` / `todo.project_ids` shape for back-compat.

    The spec_gen LLM emits the new schema (per
    `_SYSTEM_PROMPT` god-mode contract):

        {
          "intent": "...",
          "projects": {
            "<pid>": {role, why, expected_change, reference_value}
          },
          "todos": [
            {title, description, edit_project_ids, reference_project_ids,
             reference_goal, acceptance, risk, sequence_notes}
          ],
          "acceptance_criteria": [...],
          "scope_hint": "...",
          "confidence": 0.0,
          "reasoning": "..."
        }

    Downstream consumers (spec_pipeline / orchestrator / analyzer) still
    read the legacy field names (`per_project_analysis[pid].affects`,
    `todo.project_ids`). To avoid a flag-day rewrite of every consumer
    in this commit, the validator:

      - validates the new schema (rejects loudly on shape errors), AND
      - back-fills the legacy fields ON the same dict so the existing
        callers see what they expect, AND
      - stashes the new per-todo fields (`title`, `reference_goal`,
        `risk`, `sequence_notes`) into `todo.data` so they reach the
        DB via `create_todo(..., data=...)` — no migration required.

    Subsequent commits will replace the legacy reads with direct
    god-mode reads and drop the back-fill.

    Returns (ok, reason). Mutates `d` in place.
    """
    if not isinstance(d, dict):
        return False, "spec is not a dict"

    intent = d.get("intent")
    if not isinstance(intent, str) or not intent.strip():
        return False, "intent missing or not a string"

    # ── projects (god-mode) ────────────────────────────────────────────
    # Tolerate legacy `per_project_analysis` if a model still emits it
    # mid-rollout: convert to the new shape on the way in.
    projects = d.get("projects")
    if not isinstance(projects, dict):
        legacy_ppa = d.get("per_project_analysis")
        if isinstance(legacy_ppa, dict):
            projects = {}
            for pid, entry in legacy_ppa.items():
                if not isinstance(entry, dict):
                    continue
                projects[pid] = {
                    "role": "edit" if entry.get("affects") else "unrelated",
                    "why": entry.get("why", "") or "",
                    "expected_change": entry.get("summary", "") or "",
                    "reference_value": "",
                }
        else:
            projects = {}
    d["projects"] = projects

    for pid in list(projects.keys()):
        if pid not in known_project_ids:
            projects.pop(pid, None)
    for pid, entry in list(projects.items()):
        if not isinstance(entry, dict):
            projects[pid] = {
                "role": "unrelated", "why": "",
                "expected_change": "", "reference_value": "",
            }
            continue
        role = (entry.get("role") or "").strip().lower()
        if role not in _VALID_ROLES:
            role = "unrelated"
        entry["role"] = role
        entry.setdefault("why", "")
        entry.setdefault("expected_change", "")
        entry.setdefault("reference_value", "")

    # ── Scope-lock reconciliation (Phase 2) ────────────────────────────
    # Apply the explicit, HARD user scope lock BEFORE we compute the
    # edit/reference sets and the coverage gate, so a project the user
    # did not ask to change can never reach the affected set or demand a
    # covering todo. Runs on EVERY validation pass (incl. corrective
    # retries) because the validator is the single choke point. No-op
    # when scope_lock is falsy — fully dormant unless an upstream HARD
    # lock was threaded in.
    if scope_lock:
        _enforce_scope_lock(d, scope_lock)
        projects = d.get("projects") or projects

    # Belt-and-braces: if a project is marked role=edit but `why` says
    # the LLM-equivalent of "reference only / no changes", demote to
    # reference. Same heuristic as the prior validator caught Sonnet
    # 4.6 + GLM-5 contradicting themselves.
    edit_pids: set[str] = set()
    reference_pids: set[str] = set()
    for pid, e in projects.items():
        role = e.get("role", "unrelated")
        if role == "edit" and _looks_reference_only(e.get("why") or ""):
            e["role"] = "reference"
            role = "reference"
        if role == "edit":
            edit_pids.add(pid)
        elif role == "reference":
            reference_pids.add(pid)

    # ── back-fill legacy `per_project_analysis` for downstream readers ─
    legacy_ppa: dict[str, dict] = {}
    for pid, e in projects.items():
        role = e.get("role", "unrelated")
        legacy_ppa[pid] = {
            "affects": role == "edit",
            "why": e.get("why", ""),
            "summary": (
                e.get("expected_change", "") if role == "edit"
                else e.get("reference_value", "") if role == "reference"
                else ""
            ),
        }
    d["per_project_analysis"] = legacy_ppa

    # ── todos (god-mode) ───────────────────────────────────────────────
    todos = d.get("todos")
    if not isinstance(todos, list):
        return False, "todos must be a list"

    hardened_todos: list[dict] = []
    dropped_research_only: list[str] = []  # for logging — see post-loop check
    deletion_todo_titles: list[str] = []   # No-Deletion Law — see post-loop check
    _seen_todo_ids: set[str] = set()       # hybrid-C: stable id dedup
    # edit project_ids whose ONLY todo(s) were dropped as research-only.
    # The edit-project-coverage gate (post-loop) demotes these to
    # role=reference instead of hard-rejecting — the project genuinely
    # needs no CODE change if its only work was investigation.
    _dropped_edit_pids: list[str] = []
    _kept_old_idxs: list[int] = []   # surviving ORIGINAL indices → contract rebind
    for i, t in enumerate(todos):
        if not isinstance(t, dict):
            return False, f"todo[{i}] is not an object"
        desc = (t.get("description") or "").strip()
        if not desc:
            return False, f"todo[{i}] has no description"
        _td = t.get("data") if isinstance(t.get("data"), dict) else {}   # hardened-shape fallbacks → idempotent re-validate
        title = str(_todo_field(t, "title") or "").strip() or desc[:80]
        # Hybrid-C: honor a clean model-emitted id, else derive from
        # title. Unique within this spec; the model can't reject on it.
        todo_stable_id = _derive_todo_id(t.get("id") or _td.get("stable_id") or "", title, _seen_todo_ids)

        # edit_project_ids is the new canonical field. Tolerate legacy
        # `project_ids` too in case a model lags during rollout.
        raw_edit = _todo_edit_ids(t)   # raw `edit_project_ids` / legacy `project_ids` / hardened data.*
        edit_pids_for_todo = [
            p for p in raw_edit
            if isinstance(p, str) and p in known_project_ids
        ]
        # The known-valid project_ids this todo DECLARED an intent to edit
        # (before the role=edit filter narrows it). If this todo ends up
        # dropped as research-only, these are the projects whose coverage
        # it would have provided.
        _declared_edit_pids = list(edit_pids_for_todo)
        if edit_pids:
            edit_pids_for_todo = [
                p for p in edit_pids_for_todo if p in edit_pids
            ]
        if not edit_pids_for_todo:
            # Research-only todo (every project is `role=reference` for it,
            # or it lists no editable projects). Drop it and continue —
            # rejecting the WHOLE spec when one todo is research-only was
            # blocking real customer prompts where the model emitted
            # "investigate X" as its own todo. The remaining todos still
            # ship; if EVERY todo is research-only we fail loudly below.
            #
            # Founder rule (2026-05-06 customer report — Arabic UI rebuild
            # spec): "ما قدرت أحوّل طلبك لخطوات تنفيذ" was triggered every
            # time DeepSeek emitted a research/discovery todo with all
            # projects flagged role=reference. Do not gate the whole spec
            # on a single non-actionable todo.
            dropped_research_only.append(f"[{i}] {desc[:80]}")
            _dropped_edit_pids.extend(_declared_edit_pids)
            print(
                f"[spec_gen] dropping research-only todo[{i}]: "
                f"{desc[:120]!r} (no edit_project_ids after role=edit filter)",
                flush=True,
            )
            continue

        # ── Layer 1: title/description heuristic for research-only ────
        # Sometimes the model emits a research todo WITH a project_id
        # set (e.g. "extract design system from <project>"). The empty-
        # edit-pids check above misses these. Catch them here by title
        # pattern (multilingual). Customer-visible failure 2026-05-06
        # — S-B6MFPC.M1 "قبل البدء بأي تعديل، يقوم المحلل بقراءة لوحة
        # الإدارة واستخراج نظام التصميم" had a project set but produced
        # zero code changes; planner emitted placeholder text and got
        # rejected by Gate 1 with opaque "Preamble only".
        #
        # Heuristic: title/description starts with research/discovery
        # markers AND lacks any code-change verbs. Conservative — only
        # fires when the language is unambiguously "go look at things"
        # rather than "change things based on what you see".
        # 2026-05-23: pass the model's own `todo_type` classification
        # so the heuristic can trust it instead of re-classifying via
        # regex (the latter was the root cause of the Acme funnel
        # incident — Sonnet's "بناء مكون Angular" code_change todos
        # got false-positive dropped because the description happened
        # to contain `التحقق من` which substring-matched the research
        # marker `تحقق من `).
        _raw_todo_type = str(_todo_field(t, "todo_type") or "").strip().lower()
        if _is_research_only_by_title(title, desc, _raw_todo_type):
            dropped_research_only.append(f"[{i}] {desc[:80]}")
            _dropped_edit_pids.extend(_declared_edit_pids)
            print(
                f"[spec_gen] dropping research-only todo[{i}] by title pattern: "
                f"{desc[:120]!r} (todo_type={_raw_todo_type!r} — model "
                "did not classify as code_change/migration/config_change, "
                "regex fallback fired)",
                flush=True,
            )
            continue

        # ── Layer 3: concrete-deliverable SOFT SIGNAL (2026-05-16) ────
        # `_has_concrete_deliverable` was originally a hard drop (P1 #7
        # commit bd4c8e7) but it false-positive-dropped legitimate
        # brief descriptions like "instructor page" that the test suite
        # explicitly accepts. Reverted to a soft log: print when a todo
        # has neither a research marker NOR a concrete artifact, so
        # prod triage can see suspicious patterns over time without
        # silently losing customer work. Layer 1 + 2 already catch the
        # original incident wording; this is observational only.
        if not _has_concrete_deliverable(desc, title):
            print(
                f"[spec_gen] note: todo[{i}] has no concrete artifact "
                f"signal (file path / PascalCase / snake_case / "
                f"backticked symbol) — keeping but flagging: "
                f"{desc[:120]!r}",
                flush=True,
            )

        ref_pids_for_todo = [
            p for p in (t.get("reference_project_ids") or [])
            if isinstance(p, str) and p in known_project_ids
            and p not in edit_pids_for_todo
        ]

        # ── Layer 2 (Phase 4.2): ambiguity check — SOFT (2026-06-11) ──
        # `Replace LessonCard or LessonRow with ...` is non-ideal — the
        # spec should resolve to one artifact. But this is a surface
        # regex (PascalCase "or" PascalCase) and hard-rejecting on it
        # killed legitimate specs ("supports Stripe or PayPal", "Foo or
        # Bar fallback"). The analyzer resolves the actual artifact from
        # the codebase anyway. Downgrade to a logged flag: keep the
        # signal for telemetry, don't reject. (Was a hard return False.)
        ambiguous = _detect_ambiguous_todo(desc)
        if ambiguous:
            print(
                f"[spec_gen] todo[{i}] names two artifacts joined by "
                f"`or`: {ambiguous!r} — flagging (analyzer will resolve), "
                f"not rejecting",
                flush=True,
            )

        risk = (t.get("risk") or _td.get("risk") or "").strip().lower()
        if risk not in _VALID_RISKS:
            risk = "medium"
        reference_goal = (t.get("reference_goal") or _td.get("reference_goal") or "").strip()
        sequence_notes = (t.get("sequence_notes") or _td.get("sequence_notes") or "").strip()

        # ── Phase 3 metadata (DAG inputs — added 2026-05-18) ──────────
        # `depends_on_todos`: list of EXACT prior todo titles. Validates
        # to empty + logs if any referenced title isn't in this spec —
        # we don't reject the whole spec over an LLM typo in a list
        # field, but bad refs are dropped so Phase 4's DAG builder
        # never sees a dangling edge.
        depends_on_raw = t.get("depends_on_todos") or _td.get("depends_on_todos")
        depends_on: list[str] = []
        if isinstance(depends_on_raw, list):
            for dep in depends_on_raw:
                if isinstance(dep, str) and dep.strip():
                    depends_on.append(dep.strip())
        # Defer the "references real titles" check until after the loop —
        # we need the full set of titles in this spec, which depends on
        # how all todos validate. Stash the raw list here; we'll filter
        # at the post-loop step below.

        # `touches_files_glob`: list of repo-relative globs. Strict
        # type check but no glob-syntax validation (fnmatch is forgiving;
        # invalid globs match nothing rather than raise).
        touches_raw = t.get("touches_files_glob") or _td.get("touches_files_glob")
        touches: list[str] = []
        if isinstance(touches_raw, list):
            for g in touches_raw:
                if isinstance(g, str) and g.strip():
                    touches.append(g.strip())

        # done_when is the NEW field name (per 10/10 contract Section 5).
        # acceptance is the LEGACY field name still in DB column + many
        # downstream readers. Accept both, back-fill bidirectionally so
        # neither name is the canonical truth — whichever the LLM emits
        # works, and downstream code that reads either field works.
        done_when = (t.get("done_when") or _td.get("done_when") or "").strip()
        acceptance = (t.get("acceptance") or "").strip()
        if done_when and not acceptance:
            acceptance = done_when
        elif acceptance and not done_when:
            done_when = acceptance

        # todo_type (10/10 contract Section 4). Enum of 6 values.
        # Default to 'code_change' if missing (legacy specs + safety net).
        todo_type = str(_todo_field(t, "todo_type") or "").strip().lower()
        # No-Deletion Law (Section 4.7): the legacy `cleanup` todo_type
        # is removed. If the LLM still emits it, that's a removal todo
        # — flag it for the post-loop rejection so the spec regenerates.
        if todo_type == "cleanup":
            deletion_todo_titles.append(title or desc[:60])
        if todo_type not in _VALID_TODO_TYPES:
            todo_type = "code_change"

        # primary_artifact (NEW — 10/10 contract Section 5). Required by
        # the contract but back-filled from title when LLM omits it, so
        # we never reject a spec on this field alone. Validators that
        # care about specificity (e.g. _has_concrete_deliverable) still
        # run on description.
        primary_artifact = (t.get("primary_artifact") or _td.get("primary_artifact") or "").strip() or title

        _kept_old_idxs.append(i)
        from v2.validators.coverage_graph import todo_covers as _todo_covers  # noqa: PLC0415
        _covers = _todo_covers(t)   # system-owned inventory ids this todo delivers (coverage_graph)
        hardened_todos.append({
            # Legacy shape — what create_todo + every existing consumer reads
            "description": desc,
            "acceptance": acceptance,
            "project_ids": edit_pids_for_todo,
            "reference_project_ids": ref_pids_for_todo,
            # Hybrid-C stable spec-level id — coverage.addressed_by_todo_id
            # and contract resolution reference this. Mirrored into `data`
            # too so it survives the create_todo(data=...) round-trip.
            "id": todo_stable_id,
            "covers": _covers,
            # New god-mode fields — ride in `data` JSONB so create_todo
            # persists them; downstream commits will read them directly
            "data": {
                "stable_id": todo_stable_id,
                # the id as the model wrote it: lets the coverage gate fail
                # closed when two todos claimed the same id (coverage_graph)
                "raw_id": str(_td.get("raw_id") or t.get("id") or "").strip(),
                "covers": _covers,
                "title": title,
                "todo_type": todo_type,
                "primary_artifact": primary_artifact,
                "done_when": done_when,
                "reference_goal": reference_goal,
                "risk": risk,
                "sequence_notes": sequence_notes,
                "edit_project_ids": edit_pids_for_todo,
                # Phase 3 DAG metadata (added 2026-05-18). Persisted
                # alongside the legacy fields; Phase 4's DAG-aware
                # execution driver reads them from todo.data without
                # touching the schema of any DB table.
                "depends_on_todos": depends_on,
                "touches_files_glob": touches,
            },
        })
    d["todos"] = hardened_todos
    from v2.contracts.rebind import REJECTION_KEY, rebind_after_compaction  # noqa: PLC0415
    rebind_after_compaction(d, _kept_old_idxs, len(todos))   # research-only drops re-target contract parties otherwise
    if (_rej := d.pop(REJECTION_KEY, "")): return False, _rej   # a dropped PRODUCER whose consumer survives → LOUD (2026-09-06)
    if inventory:   # todos[].covers → coverage rows keyed on system-owned inventory ids (2026-09-15)
        from v2.validators.coverage_graph import apply_covers_to_coverage  # noqa: PLC0415
        apply_covers_to_coverage(d, inventory)

    # ── Phase 3: filter dangling depends_on_todos references ────────
    # Each todo's `depends_on_todos` is supposed to reference EXACT
    # `title`s of OTHER todos in this same spec. The LLM occasionally
    # hallucinates titles or refers to todos that didn't survive the
    # research-only / decomposition filters above. Filter to the set
    # of titles that actually exist post-validation; log dropped refs
    # so we can audit prompt drift over time.
    #
    # We don't reject the spec — a wrong dep is a soft error (the
    # DAG just treats this todo as independent). But we DO clean up
    # the stored field so Phase 4's DAG builder never sees a dangling
    # edge.
    _live_titles = {
        (t.get("data") or {}).get("title", "").strip()
        for t in hardened_todos
        if (t.get("data") or {}).get("title", "").strip()
    }
    for t in hardened_todos:
        data = t.get("data") or {}
        deps = data.get("depends_on_todos") or []
        if not deps:
            continue
        kept: list[str] = []
        dropped: list[str] = []
        for dep in deps:
            if dep in _live_titles:
                kept.append(dep)
            else:
                dropped.append(dep)
        if dropped:
            print(
                f"[spec_gen] depends_on_todos: dropped {len(dropped)} "
                f"dangling refs from todo {data.get('title','?')[:60]!r}: "
                f"{dropped[:3]}",
                flush=True,
            )
        # Also drop self-references (todo dependent on itself — LLM bug)
        own_title = data.get("title", "").strip()
        kept = [d for d in kept if d != own_title]
        data["depends_on_todos"] = kept
        t["data"] = data

    # Loud check after the per-todo loop: if the input HAD todos but
    # we dropped every one as research-only, the spec is genuinely
    # unactionable — surface to the customer via the localized
    # `error_spec_schema_invalid` path. Surviving todos = at least one
    # actionable change → spec proceeds.
    #
    # An empty input `todos` list is a legitimate state for `chat` /
    # `question` scope hints (clarification & small-talk specs that
    # legitimately have no work to do). Don't fire this guard when
    # there were no todos to drop in the first place.
    if dropped_research_only and not hardened_todos:
        return False, (
            "every todo was research-only (no editable projects); "
            "spec is unactionable. Dropped: "
            + "; ".join(dropped_research_only[:5])
            + (f" (+{len(dropped_research_only) - 5} more)"
               if len(dropped_research_only) > 5 else "")
        )

    # ── No-Deletion Law enforcement (founder rule 2026-05-21) ─────
    # SquadCode never deletes files or removes code (_SYSTEM_PROMPT
    # Section 4.7). Reject any spec whose todos express deletion:
    #   • the LLM emitted the removed `cleanup` todo_type, or
    #   • a todo's `done_when` is satisfied only by code / a file no
    #     longer existing.
    # The retry message tells the LLM to re-frame as a build task that
    # supersedes: switch callers + mark the old dead + retire it (404),
    # leaving the file on disk.
    _deletion_done_when = [
        (t.get("data", {}) or {}).get("title") or t.get("description", "")[:60]
        for t in hardened_todos
        if _todo_demands_deletion(t)
    ]
    if deletion_todo_titles or _deletion_done_when:
        _flagged = deletion_todo_titles + _deletion_done_when
        return False, (
            "spec_violates_no_deletion_law: one or more todos ask to "
            "delete a file or remove existing code — Squad NEVER "
            "deletes files or code. Re-frame each flagged todo as a "
            "`code_change` todo that BUILDS the new path (or switches "
            "live callers to it) and SUPERSEDES the old code: mark it "
            "dead (@deprecated/[Obsolete]) and retire it (remove the "
            "route registration / export so it returns 404), leaving "
            "the file on disk. The `done_when` must NOT require code or "
            "a file to no longer exist — phrase it as 'live callers use "
            "the new path; the old code is deprecated, retired (404), "
            "and unreferenced — still present on disk.' Flagged "
            "todos: " + "; ".join(str(x) for x in _flagged[:6])
        )

    # ── Edit-project coverage — every affected project gets a todo ──
    # A project marked role=edit is shown to the customer as an
    # "affected project". If NO todo targets it, the spec advertised
    # work on that project and delivered none. The funnel spec that
    # listed Acme Backend V1 + Acme Main App as affected but
    # emitted BOTH todos on Backend only is exactly this bug.
    #
    # ── 2026-06-11 fix (prod spec_edit_project_without_todo failures) ──
    # The hard reject here mis-fired on VALID Sonnet specs: the
    # research-only-drop above had already removed the todo(s) that
    # covered an edit project, leaving it orphaned through no fault of
    # the model's emitted spec. Re-prompting was wrong — the model DID
    # emit a covering todo; we dropped it.
    #
    # Distinguish the two cases:
    #   (a) orphaned because its todos were DROPPED as research-only →
    #       the project genuinely needs no CODE change (its only work was
    #       investigation). Silently demote it to role=reference rather
    #       than reject. Correct + zero customer-visible failure.
    #   (b) orphaned with NO dropped todos → the model really advertised
    #       a project and delivered nothing. Keep the re-prompt (one
    #       retry, then reject) — that IS a model error worth fixing.
    _scope_for_edit_cov = (d.get("scope_hint") or "").strip().lower()
    if _scope_for_edit_cov not in ("chat", "question", "unknown"):
        _edit_projects = [
            pid for pid, info in (d.get("projects") or {}).items()
            if isinstance(info, dict) and info.get("role") == "edit"
        ]
        _todo_edit_pids: set[str] = set()
        for t in hardened_todos:
            for pid in (t.get("project_ids") or []):
                if pid:
                    _todo_edit_pids.add(pid)
        # project_ids whose todos were dropped as research-only this pass
        _dropped_pids = {
            str(p) for p in (_dropped_edit_pids or [])
        }
        _orphan_edit = [p for p in _edit_projects if p not in _todo_edit_pids]
        _truly_orphan: list[str] = []
        for p in _orphan_edit:
            if p in _dropped_pids:
                # Case (a): demote — its only todos were investigation.
                _info = (d.get("projects") or {}).get(p)
                if isinstance(_info, dict):
                    _info["role"] = "reference"
                print(
                    f"[spec_gen] edit project {p} had only research-only "
                    f"todos (dropped); demoting role edit→reference "
                    f"instead of rejecting",
                    flush=True,
                )
            else:
                _truly_orphan.append(p)
        if _truly_orphan:
            return False, (
                "spec_edit_project_without_todo: project(s) "
                + ", ".join(_truly_orphan) + " are marked role=edit "
                "(advertised to the customer as affected) but NO todo "
                "targets them in edit_project_ids. Every affected "
                "project MUST have at least one todo. Add the missing "
                "todo(s) for that project — or, only if it genuinely "
                "needs no change, set its role to reference/unrelated "
                "so it is not advertised as affected."
            )

    # ── 2026-05-08: Brand-source reference enforcement ────────────
    # When a spec implies UI rebuild AND there's a brand-source-shaped
    # project in `projects` (role="reference"), at least ONE todo
    # must include that project in `reference_project_ids`. Otherwise
    # the planner has nothing to cite for tokens/colors/fonts and
    # invents them — recurring failure mode (Studyportal customer
    # task today: 7 todos, ALL with empty reference_project_ids,
    # planner invented 25 hex values).
    #
    # Skip if the workspace has no reference projects at all (then
    # there's no source to route, the auto-injection in spec_pipeline
    # is the safety net).
    _scope_for_ref = (d.get("scope_hint") or "").strip().lower()
    if (_scope_for_ref not in ("chat", "question", "unknown")
            and _spec_implies_rebuild(d)
            and len(hardened_todos) >= 1):
        _ref_projects_in_spec = [
            pid for pid, info in (d.get("projects") or {}).items()
            if isinstance(info, dict) and info.get("role") == "reference"
        ]
        if _ref_projects_in_spec:
            # At least one role=reference project exists. Confirm at
            # least one todo references it.
            _any_todo_has_ref = any(
                t.get("reference_project_ids") for t in hardened_todos
            )
            if not _any_todo_has_ref:
                # ── SOFT (2026-06-11) ──
                # Hard-rejecting a UI-rebuild spec because no todo cited a
                # reference project was too aggressive: the planner can
                # still match design from the live customer-facing app,
                # and spec_pipeline already auto-injects a brand source as
                # a safety net (see the comment above). Downgrade to a
                # logged flag — keep the signal, don't reject a valid
                # spec. (Was a hard return False.)
                print(
                    f"[spec_gen] UI-rebuild spec has reference projects "
                    f"{_ref_projects_in_spec} but no todo cites one in "
                    f"reference_project_ids — flagging (pipeline auto-"
                    f"injects a brand source), not rejecting",
                    flush=True,
                )

    # ── Decomposition gate (2026-05-07) ───────────────────────────
    # Reject single-todo specs whose acceptance criteria imply
    # multi-component / multi-page work. The customer's intent says
    # "rebuild N components", but the spec collapses into one mega-
    # todo — that's a silent decomposition failure (see
    # `_acceptance_implies_multi_component`).
    #
    # Customer-visible regression 2026-05-07: customer sent
    # "في بوابة التعلم الدروس والدورات ال course - lesson components
    # مصممين بطريقة سيئة جدا جدا، اريد اعادة بناء كاملة..." → spec
    # generator emitted ONE todo "rebuild lesson and course components"
    # with acceptance saying "all components must be redesigned". That
    # collapses 6+ logical PRs into one unreviewable monolith.
    #
    # Returning `False` triggers the orchestrator's re-prompt path
    # (the model gets a sharper instruction and tries again). Skip
    # this gate when scope is `chat` / `question` / `unknown` —
    # those legitimately have 0 or 1 todos.
    # 2026-06-17 false-positive fix: only fire on GENUINE multi-artifact
    # work. The gate was hard-rejecting deliberately-narrow single-project
    # changes because the acceptance criteria merely MENTION plurals like
    # "pages"/"components" — which describe subject matter, not scope. Live
    # false positive (sid fdd26b60): customer wrote "Project: Acme
    # Python Backend V2 — Modify ONLY <sitemap path>", discovery found
    # exactly 1 affected project, the model correctly produced 1 todo — but
    # a sitemap's acceptance ("returns paths for all pages across the site")
    # tripped 3 weak markers → hard reject → customer told "specify which
    # projects". A single-PROJECT change is not the multi-component-rebuild
    # monolith this gate guards against, so skip it when every todo edits
    # the same one project. (The marker set is also tightened separately —
    # weak bare-plural markers removed.)
    _spec_pids = {
        str(p).strip()
        for t in hardened_todos
        for p in _todo_edit_ids(t)   # hardened shape: project_ids / data.edit_project_ids
        if p
    }
    _single_project = len(_spec_pids) <= 1
    _scope = (d.get("scope_hint") or "").strip().lower()
    if (_scope not in ("chat", "question", "unknown")
            and len(hardened_todos) == 1
            and not _single_project
            and _acceptance_implies_multi_component(d)):
        return False, (
            "spec_decomposition_failed: acceptance criteria imply "
            "multi-component / multi-page work but only ONE todo was "
            "produced. Decompose into one todo per component / page / "
            "layer (atoms → composites → detail pages → list pages → "
            "interactive pages → cross-component QA). See the "
            "'Decomposition rule for UI rebuilds' section of your "
            "instructions and try again."
        )

    # 10/10 contract Section 5: acceptance_criteria can come in EITHER
    # shape:
    #   - legacy: list of strings
    #   - new:    list of objects {criterion, covered_by_todo_titles[]}
    #
    # Storage choice (to avoid breaking every downstream reader +
    # existing tests): KEEP `acceptance_criteria` as plain strings —
    # that's the documented legacy contract — and expose the structured
    # form under a NEW key `acceptance_criteria_structured`. Consumers
    # that want coverage data (admin views, gates) read `_structured`;
    # consumers that just want to show criteria to the customer read
    # `acceptance_criteria` unchanged.
    ac = d.get("acceptance_criteria")
    structured: list[dict] = []
    plain: list[str] = []
    if isinstance(ac, list):
        # The REAL todo titles, in order, to resolve each criterion's asserted
        # `covered_by_todo_titles` against. Resolution mirrors the downstream
        # acceptance grader (normalize + containment) — see
        # `_resolve_covered_titles` — so this upstream filter is never STRICTER
        # than the consumers that read the result (previously it dropped valid
        # bindings on whitespace/case drift + the `desc[:80]` title fallback,
        # zeroing coverage → false NOT_PLANNED → partial/unverified specs).
        _real_titles = [
            (t.get("data") or {}).get("title", "").strip()
            for t in hardened_todos
            if isinstance(t.get("data"), dict)
            and (t.get("data") or {}).get("title", "").strip()
        ]
        for entry in map(__import__("v2.agents.ac_decode", fromlist=["_"]).decode, ac):   # ac-decode
            if isinstance(entry, str) and entry.strip():
                txt = entry.strip()
                plain.append(txt)
                structured.append({
                    "criterion": txt,
                    "covered_by_todo_titles": [],
                })
            elif isinstance(entry, dict) and (entry.get("criterion") or "").strip():
                txt = entry["criterion"].strip()
                covered = _resolve_covered_titles(
                    entry.get("covered_by_todo_titles"), _real_titles
                )
                plain.append(txt)
                structured.append({
                    "criterion": txt,
                    "covered_by_todo_titles": covered,
                })
    d["acceptance_criteria"] = plain
    d["acceptance_criteria_structured"] = structured

    # 10/10 contract Section 1: request_type is the new top-level
    # classification. Back-fill from scope_hint when missing (old specs).
    # When present, it can override scope_hint for the question/chat/
    # unknown buckets — work specs keep their finer-grained scope_hint.
    request_type = (d.get("request_type") or "").strip().lower()
    if request_type not in _VALID_REQUEST_TYPES:
        # Derive from scope_hint as a safe default.
        _sh = (d.get("scope_hint") or "").strip().lower()
        if _sh in ("question", "chat", "unknown"):
            request_type = _sh
        else:
            request_type = "work"
    d["request_type"] = request_type

    # Traceability (step 3) — every acceptance criterion must map to a
    # todo that delivers it. `covered_by_todo_titles` is already filtered
    # to real todo titles above, so an empty cover = a criterion the
    # spec promises but no todo ships. Surface it on `coverage_warnings`
    # so the gap is visible (and consumed by the step-5 self-critique)
    # instead of silently shipping an incomplete plan.
    if request_type == "work" and hardened_todos:
        _uncov = _uncovered_criteria(structured)
        if _uncov:
            d["coverage_warnings"] = _uncov
            print(
                f"[spec_gen] traceability: {len(_uncov)} acceptance "
                f"criteria covered by no todo: {_uncov[:3]}",
                flush=True,
            )

    scope = d.get("scope_hint")
    if scope not in _VALID_SCOPE_HINTS:
        d["scope_hint"] = "unknown"
    # If request_type contradicts scope_hint, request_type wins on the
    # non-work buckets (the LLM has been told to classify intent first
    # via request_type, then scope work).
    if request_type in ("question", "chat", "unknown"):
        d["scope_hint"] = request_type

    conf = d.get("confidence", 0)
    try:
        conf_f = float(conf)
    except (TypeError, ValueError):
        conf_f = 0.0
    if conf_f < 0:
        conf_f = 0.0
    if conf_f > 1:
        conf_f = 1.0
    d["confidence"] = conf_f

    d.setdefault("reasoning", "")

    # question/chat must have empty todos. If the LLM contradicts
    # itself (scope=chat + todos=[...]), trust the todos and upgrade
    # scope so we don't silently drop work.
    if d["scope_hint"] in ("question", "chat") and d["todos"]:
        d["scope_hint"] = "targeted"

    # ── Phase 1 contracts + dag validation ────────────────────────────
    # When the model emits `contracts: [...]` and/or `dag: [...]`, route
    # them through the canonical validators in v2.contracts. Invalid
    # contracts surface as a precise rejection so the chain walker
    # gives the next model a clear correction directive — same pattern
    # used for the existing intent/todos validation above.
    #
    # Empty/missing contracts are fine: single-project specs don't
    # need them, and multi-project specs without cross-API work don't
    # either. The detection of "should you have written a contract here?"
    # happens later via the implicit-contract fallback in
    # _detect_implicit_contracts (Phase 1.4).
    # ── 2026-06-13 Contract FLOOR (code-derived) ─────────────────────
    # The model emits contracts inconsistently (0 in 201 prod specs,
    # despite 59% being multi-project). Derive a deterministic
    # `shared_dto` floor from cross-project depends_on_todos edges and
    # merge it UNDER any model-emitted contracts (the model's richer
    # http_api contracts win the dedup). Derived contracts carry no
    # endpoint, so they can never cause a false block in the verifier —
    # they only give it cross-project linkages to check and populate the
    # shadow logs. The `_derived` marker is stripped after merge so the
    # persisted spec stays clean (the finalize shadow log identifies
    # derived contracts by their id prefix). Never raises (derive/merge
    # both swallow internally).
    _model_contracts = d.get("contracts")
    if _model_contracts is None or isinstance(_model_contracts, list):
        try:
            from v2.contracts.derive import (  # noqa: PLC0415
                derive_contracts as _derive_contracts,
            )
            from v2.contracts.derive import (
                merge_derived_contracts as _merge_derived,
            )
            _derived = _derive_contracts(d.get("todos") or [])
            if _derived:
                _merged = _merge_derived(_model_contracts, _derived)
                # Strip the _derived marker so persisted contracts stay
                # clean. The finalize shadow log identifies derived ids by
                # their `derived_link_` prefix + shared_dto type, so no
                # marker needs to survive into the persisted spec.
                for c in _merged:
                    if isinstance(c, dict):
                        c.pop("_derived", None)
                d["contracts"] = _merged
        except Exception as _drv_err:  # noqa: BLE001
            # A derivation bug must never block a valid spec.
            print(
                f"[spec_gen] contract derivation skipped (non-fatal): "
                f"{type(_drv_err).__name__}: {str(_drv_err)[:160]}",
                flush=True,
            )

    contracts_raw = d.get("contracts")
    dag_raw = d.get("dag")
    if contracts_raw is not None and not isinstance(contracts_raw, list):
        return False, "contracts must be a list (or omitted)"
    if dag_raw is not None and not isinstance(dag_raw, list):
        return False, "dag must be a list (or omitted)"

    if contracts_raw:
        try:
            from v2.contracts import Contract  # noqa: PLC0415
            from v2.contracts.canon import (  # noqa: PLC0415
                canonicalize_contracts as _canon_contracts,
            )
            from v2.contracts.canon import (
                lock_validated as _lock_validated,
            )
            from v2.contracts.schema import (  # noqa: PLC0415
                validate_contracts as _validate_contracts,
            )
            # Canonical shape BEFORE validation (2026-09-06 audit): type
            # defaulted, boundary folded into endpoint, method upper-cased,
            # path pre-normalized (`:id`→`{id}`, `{id:int}`→`{id}`, trailing
            # slash) and same-endpoint duplicates merged — see canon.py.
            contracts_raw = _bind_parties(_canon_contracts(contracts_raw), d)
            parsed_contracts = []
            for i, c_raw in enumerate(contracts_raw):
                if not isinstance(c_raw, dict):
                    return (
                        False,
                        f"contracts[{i}] is not a dict",
                    )
                parsed_contracts.append(Contract.from_dict(c_raw))
            errors = _validate_contracts(parsed_contracts)
            if errors:
                # Surface the FIRST error verbatim — it's already
                # precise (names exact field + value). Subsequent
                # errors usually cascade from the first.
                return False, f"contract validation failed — {errors[0]}"

            # Validate that contract parties point at real todos.
            n_todos = len(d["todos"])
            for i, c in enumerate(parsed_contracts):
                if c.producer is None:
                    continue  # already caught by validate_contract
                if not (0 <= c.producer.todo_idx < n_todos):
                    return False, (
                        f"contracts[{i}].producer.todo_idx="
                        f"{c.producer.todo_idx} out of range "
                        f"(spec has {n_todos} todos)"
                    )
                # Edit B′ — the producer todo must actually EDIT the producer's
                # project, else the contract claims project X serves the route
                # while todo X touches project Y → X never serves it and the
                # consumer 404s (the TICKET-404 invention class).
                if _contract_party_project_check_on():
                    _ptodo = d["todos"][c.producer.todo_idx]
                    if not _party_serves_project(
                        c.producer.project_id, _todo_edit_ids(_ptodo)
                    ):
                        return False, (
                            f"contracts[{i}].producer: project "
                            f"'{c.producer.project_id}' is named the producer of "
                            f"this route, but todo_idx={c.producer.todo_idx} edits "
                            f"{_ptodo.get('edit_project_ids')} — that project would "
                            f"never serve the route (the consumer 404s). Point the "
                            f"producer at a todo whose edit_project_ids include "
                            f"'{c.producer.project_id}'."
                        )
                for j, cons in enumerate(c.consumers):
                    if not (0 <= cons.todo_idx < n_todos):
                        return False, (
                            f"contracts[{i}].consumers[{j}].todo_idx="
                            f"{cons.todo_idx} out of range "
                            f"(spec has {n_todos} todos)"
                        )
                    if _contract_party_project_check_on():
                        _ctodo = d["todos"][cons.todo_idx]
                        if not _party_serves_project(
                            cons.project_id, _todo_edit_ids(_ctodo)
                        ):
                            return False, (
                                f"contracts[{i}].consumers[{j}]: project "
                                f"'{cons.project_id}' is named a consumer, but "
                                f"todo_idx={cons.todo_idx} edits "
                                f"{_ctodo.get('edit_project_ids')}. Point it at a "
                                f"todo whose edit_project_ids include "
                                f"'{cons.project_id}'."
                            )
        except Exception as _c_err:  # noqa: BLE001
            return False, f"contracts validation crashed: {_c_err}"
        # Re-persist as plain dicts so the spec is JSON-clean.
        # ── Lock-on-validate (2026-06-11) ────────────────────────────
        # A validated contract IS a stable interface — flip proposed→locked
        # (canon.lock_validated) so verifier.verify_contracts_locked has
        # something to honor. The LLM emits `proposed`; the pipeline locks.
        d["contracts"] = _lock_validated(contracts_raw)
    elif contracts_raw is None:
        # Persist an empty array so downstream readers don't have to
        # treat "missing" and "explicitly empty" differently.
        d["contracts"] = []

    # ── 2026-06-06 (A) Hard validation: multi-project specs MUST emit
    # contracts. Phase 8 verifiers exist to catch cross-project drift
    # (frontend calls wrong endpoint, backend ships different shape);
    # they're INERT without contracts. Empty-contracts on a multi-
    # project spec is a model failure, not a customer issue.
    #
    # When this fires, the chain-walker's parse-failure path runs the
    # NEXT model in the planning chain — eventually landing on Sonnet,
    # which reliably emits contracts when discovery context provided
    # the boundaries. Customer never sees "name the endpoint"; they
    # see a normal spec card with contracts populated.
    #
    # The check uses todos[*].edit_project_ids (with legacy
    # project_ids fallback) same as the rest of the codebase. Dedup
    # via set so [["a"], ["a"], ["b"]] = 2 distinct projects.
    #
    # 2026-09-06 audit (item 4): this return now sits AFTER the dag
    # range/cycle checks below. It used to short-circuit them — and the
    # fast-path degrade (generate_spec) SHIPS a spec whose sole error is
    # this token, so a degraded multi-project spec carried an out-of-range
    # or cyclic `dag[]` straight into the DAG driver unvalidated.

    if dag_raw:
        try:
            from v2.contracts import TodoDep  # noqa: PLC0415
            n_todos = len(d["todos"])
            for i, dep_raw in enumerate(dag_raw):
                if not isinstance(dep_raw, dict):
                    return False, f"dag[{i}] is not a dict"
                dep = TodoDep.from_dict(dep_raw)
                if not (0 <= dep.prerequisite < n_todos):
                    return False, (
                        f"dag[{i}].prerequisite={dep.prerequisite} out of "
                        f"range (spec has {n_todos} todos)"
                    )
                if not (0 <= dep.dependent < n_todos):
                    return False, (
                        f"dag[{i}].dependent={dep.dependent} out of range "
                        f"(spec has {n_todos} todos)"
                    )
        except Exception as _d_err:  # noqa: BLE001
            return False, f"dag validation crashed: {_d_err}"
        d["dag"] = list(dag_raw)
    elif dag_raw is None:
        d["dag"] = []

    # Cross-check: contracts + dag together must form a DAG (no
    # cycles). Detected here so spec_gen can chain-walk on a cycle
    # instead of letting Phase 2's layer resolver crash mid-pipeline.
    if d["contracts"] or d["dag"]:
        try:
            from v2.contracts import (  # noqa: PLC0415
                Contract,
                TodoDep,
                resolve_dag,
            )
            from v2.contracts.dag import ContractCycle  # noqa: PLC0415
            try:
                resolve_dag(
                    d["todos"],
                    contracts=[Contract.from_dict(c) for c in d["contracts"]],
                    explicit_deps=[TodoDep.from_dict(x) for x in d["dag"]],
                )
            except ContractCycle as _cy:
                return False, (
                    f"contracts + dag would create a cycle through "
                    f"todo indices {_cy.cycle}. Drop one of the "
                    f"conflicting edges (consumer pointing back at "
                    f"producer, or duplicate explicit dependency)."
                )
        except Exception as _cy_err:  # noqa: BLE001
            # Validator crash shouldn't block valid specs — log loudly
            # but accept. The Phase 2 resolver will catch it again if
            # something's truly malformed.
            print(
                f"[spec_gen] dag-cycle validator crashed (non-fatal): "
                f"{type(_cy_err).__name__}: {str(_cy_err)[:160]}",
                flush=True,
            )

    _n_edit_projects = len(_spec_distinct_edit_projects(d))   # raw/hardened/JSON-string shapes
    if _n_edit_projects >= 2 and not _http_contracts(d["contracts"]):   # HTTP-typed only (2026-09-06)
        return False, (
            f"multi_project_requires_contracts: spec touches "
            f"{_n_edit_projects} distinct projects but "
            f"emitted zero contracts. Cross-project HTTP boundaries "
            f"MUST be declared in the `contracts` array per Section "
            f"14a. Re-emit the spec INCLUDING contracts for every "
            f"producer→consumer endpoint the discovery report named "
            f"(see the API BOUNDARIES block at the top of the user "
            f"prompt). Models that cannot enumerate contracts from the "
            f"discovery context should be walked past via the chain."
        )

    return True, "ok"


# ─────────────────────────────────────────────────────────────────────
# URL → project coverage validation (Layer 3)
# ─────────────────────────────────────────────────────────────────────

_URL_RE = re.compile(r"https?://[^\s<>\"'`\]\)]+", re.IGNORECASE)

# Bare-path references the customer might mention without a host.
# Anchored on `/api/`, `/admin/`, `/v1/` style prefixes to avoid
# matching arbitrary slashes in prose (e.g. "and/or"). Must start
# the path at a word boundary; ends at whitespace or quote. The
# atlas-side `endpoint()` matcher is ILIKE %path% so we don't need
# perfect parsing — just enough to extract the recognizable chunk.
_PATH_RE = re.compile(
    r"(?:(?<=\s)|(?<=^)|(?<=[`'\"(]))"
    r"(/(?:api|admin|v\d+|graphql|rest|public|internal)"
    r"/[A-Za-z0-9_\-./{}:]+)",
)


def _extract_hostnames(text: str) -> list[str]:
    """Pull hostnames (lowercased) out of every URL in `text`.
    Deduped, preserves order. Strips ports + trailing punctuation."""
    if not text:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for m in _URL_RE.finditer(text):
        url = m.group(0).rstrip(".,;:!?)")
        # Crude but enough: chop scheme + take up to first /
        try:
            host = url.split("//", 1)[1].split("/", 1)[0]
            host = host.split(":", 1)[0].strip().lower()
        except Exception:
            continue
        if host and host not in seen:
            seen.add(host)
            out.append(host)
    return out


def _extract_url_paths(text: str) -> list[str]:
    """Pull bare URL paths (e.g. `/api/funnel/submit`) out of `text`.

    Used to feed atlas.endpoint() so the URL-coverage audit can resolve
    handler projects even when the customer cites a path without a
    host. Conservative regex (only matches `/api/...`, `/admin/...`,
    `/v1/...`, etc.) to avoid false positives on prose. Deduped,
    preserves order, trailing punctuation stripped.
    """
    if not text:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for m in _PATH_RE.finditer(text):
        path = m.group(1).rstrip(".,;:!?)\"'`")
        if path and path not in seen:
            seen.add(path)
            out.append(path)
    return out


def _build_host_to_project(projects: list[dict]) -> dict[str, str]:
    """Map every project.domain_urls entry (lowercased) → project_id.
    Later projects win on collision — operators shouldn't configure
    duplicates, but if they do we don't silently drop the newer one."""
    m: dict[str, str] = {}
    for p in (projects or []):
        pid = p.get("id", "") or ""
        if not pid:
            continue
        for d in (p.get("domain_urls") or []):
            d = (d or "").strip().lower()
            if d:
                m[d] = pid
    return m


def _audit_url_coverage(
    message: str,
    spec: dict,
    projects: list[dict],
    *,
    tenant_id: str = "",
    workspace_id: str = "",
    scope_lock: Optional[set[str]] = None,
) -> tuple[list[str], list[str]]:
    """Return (missing_project_ids, matched_references).

    missing_project_ids: projects that own a URL hostname OR a URL path
      referenced in `message` but don't appear in ANY todo's
      project_ids / reference_project_ids. Empty list = pass.
    matched_references: hostnames + paths that resolved to a known
      project — surfaced in the re-prompt so the LLM sees what
      triggered the miss.

    Hostnames resolve via the workspace's `domain_urls` map. Paths
    resolve via atlas.endpoint() — the indexed endpoint nodes tell us
    which project owns each route. Atlas resolution is best-effort:
    DB blip / no atlas row → that path is silently ignored.
    """
    hosts = _extract_hostnames(message)
    paths = _extract_url_paths(message) if (tenant_id and workspace_id) else []
    if not hosts and not paths:
        return [], []

    host_to_pid = _build_host_to_project(projects)
    required: set[str] = set()
    matched: list[str] = []
    for h in hosts:
        pid = host_to_pid.get(h)
        if pid:
            required.add(pid)
            matched.append(h)

    # Atlas-resolved path → owning project(s). One path can match
    # handlers in multiple projects (e.g. a frontend route AND a
    # backend handler share the URL); we add every project the index
    # turns up. Path lookup is bounded — at most 8 distinct paths
    # per message to keep DB load predictable.
    if paths and tenant_id and workspace_id:
        try:
            from atlas import endpoint as _atlas_endpoint
            for path in paths[:8]:
                try:
                    nodes = _atlas_endpoint(
                        tenant_id, workspace_id=workspace_id, path=path,
                    )
                except Exception:
                    nodes = []
                resolved_pids = {
                    getattr(n, "project_id", "") for n in nodes
                    if getattr(n, "project_id", "")
                }
                if resolved_pids:
                    required.update(resolved_pids)
                    matched.append(path)
        except Exception:
            pass

    if not required:
        return [], []

    # URL coverage = "the LLM acknowledged this project's relevance".
    # That's satisfied by EITHER array: project_ids (will be edited) OR
    # reference_project_ids (will be read for context). Without
    # accepting reference_project_ids here, a correctly-shaped spec
    # that names a referenced project gets rejected — the no-win that
    # ate session 11767b7e on 2026-05-04 11:02.
    covered: set[str] = set()
    for todo in (spec.get("todos") or []):
        for pid in (todo.get("project_ids") or []):
            if pid:
                covered.add(pid)
        for pid in (todo.get("reference_project_ids") or []):
            if pid:
                covered.add(pid)

    missing = sorted(required - covered)

    # Phase 3 ask-don't-override: a URL the user mentioned must NOT force a
    # project into scope when the user has EXPLICITLY locked scope elsewhere
    # ("only the endpoints"). Drop locked-out URL hits rather than overriding.
    if scope_lock:
        _override = [pid for pid in missing if pid not in scope_lock]
        if _override:
            print(
                f"[spec_gen] URL-coverage wanted to inject {_override} but they "
                f"are OUTSIDE the user's explicit scope lock {sorted(scope_lock)} "
                f"— NOT overriding (ask-don't-override)",
                flush=True,
            )
            try:
                from observability.metrics import scope_lock_total
                for _ in _override:
                    scope_lock_total.labels(
                        event="url_override_blocked", source="user_explicit",
                    ).inc()
            except Exception:  # noqa: BLE001
                pass
            missing = [pid for pid in missing if pid in scope_lock]
    return missing, matched


# ─────────────────────────────────────────────────────────────────────
# Non-actionable-spec gate
# ─────────────────────────────────────────────────────────────────────
# Spec generation runs ONLY on a confirmed spec — brain already decided
# spec-vs-chat upstream. So any output with zero todos, or scope /
# request_type in {question, chat, unknown}, is wrong by construction.
# No message-content detection, no keyword lists: the gate fires purely
# on the SHAPE of the LLM's output. A spec request must yield a spec.


def _spec_is_nonactionable(parsed: dict) -> bool:
    """True only when the LLM produced no todos. Sizing uncertainty
    (scope_hint='unknown') with N todos is still actionable — the
    contract is 'todos exist', not 'LLM is confident about size'.

    2026-05-27 narrowing: previously this also rejected scope_hint /
    request_type in {question, chat, unknown}, which fired the force-
    work retry on otherwise-valid 6-todo specs whenever discovery
    couldn't ground the request (LLM honestly picks 'unknown' for
    sizing). The retry produced a smaller spec because the second
    pass re-interpreted the request without context. The contract
    that actually matters is non-empty todos; downstream traceability
    + duplicate-work + routing backstops catch the real quality
    problems (uncovered acceptance criteria, dropped projects, etc.).
    """
    return not (parsed.get("todos") or [])


_BUG_REPORT_HTTP_VERB_RE = re.compile(
    r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b",
    re.IGNORECASE,
)
_BUG_REPORT_STATUS_RE = re.compile(
    r"\b(?:HTTP\s*)?(?:status\s*[:=]?\s*)?(?:200|201|204|301|302|400|401|403|404|409|422|429|500|502|503|504)\b"
    r"|\b(?:not_found|bad_request|unauthorized|forbidden|server_error|gateway_timeout)\b",
    re.IGNORECASE,
)
_BUG_REPORT_URL_RE = re.compile(
    r"https?://\S+",
)


def _looks_like_bug_report(message: str) -> bool:
    """True when the customer's message contains structured bug-report
    fingerprints — HTTP verb + status code + URL or JSON error body.

    Per memory feedback_bug_reports_are_fixes: when a customer pastes
    something that includes (e.g.) a URL, a verb, a status code, and a
    JSON body — they've already told us what's broken and where. The
    spec generator returning conf=0.00 + "clarify which page/file" is
    the wrong UX; the customer named all of that.

    Threshold: 2+ of {HTTP verb, status code/text, URL, JSON body
    indicator}. Single signal alone (just a URL, just a verb) doesn't
    qualify — could be casual reference, not a bug report.

    Used by the confidence-gate to BYPASS the REJECT path and ship the
    spec with a `low_atlas_grounding` marker instead of asking the
    customer to repeat themselves.
    """
    if not message or len(message) < 20:
        return False
    score = 0
    if _BUG_REPORT_HTTP_VERB_RE.search(message):
        score += 1
    if _BUG_REPORT_STATUS_RE.search(message):
        score += 1
    if _BUG_REPORT_URL_RE.search(message):
        score += 1
    # JSON body: { ... "key": "value" ... } with at least one quoted key
    if re.search(r'\{[^{}]*["“”][^"“”]{1,40}["“”]\s*:\s*', message):
        score += 1
    # Stack-trace or error-language indicators
    if re.search(
        r"\b(?:Exception|Traceback|StackTrace|throws?|stack:|FATAL|ERROR:|"
        r"failed to|crashed|undefined|null reference|NullPointer|"
        r"thrown by|originated from)\b",
        message,
        re.IGNORECASE,
    ):
        score += 1
    return score >= 2


def _confidence_threshold() -> float:
    """Minimum acceptable spec confidence before showing to customer.

    ── 2026-05-23 recalibration (Example clar_5e38cfa23d8c2604) ──
    Default lowered 0.85 → 0.75. Pre-fix: Sonnet 4.6 produced a fully
    valid spec for a clear Arabic feature request — accurate intent,
    correct project routing, 2 well-formed todos, 2 acceptance
    criteria — and self-rated 0.82 because it wanted to confirm ONE
    detail about transcript timestamp shape. 0.82 < 0.85 → spec was
    discarded and the customer got the generic "couldn't analyze"
    copy. The model offered a clarification question; the system
    ignored it. 0.75 keeps the "WTF 0.72 / sprint-scope / 3 projects"
    rejection bar but stops killing perfectly-valid 0.80-class specs
    over the model's honest self-doubt on one open detail.

    A confidence in [threshold, 0.85) is treated as "spec valid,
    proceed" without retry. Below threshold still retries once and,
    on failure, surfaces the model's reasoning as a clarification
    question to the customer (see Bug 1c in this commit).

    Env override: SQ_SPEC_CONFIDENCE_THRESHOLD=0.80
    """
    try:
        return float(os.getenv("SQ_SPEC_CONFIDENCE_THRESHOLD", "0.75"))
    except (TypeError, ValueError):
        return 0.75


def _spec_distinct_edit_projects(parsed: dict) -> list[str]:
    """Return the deduped ordered list of project_ids the spec edits.
    Reads `edit_project_ids` with legacy `project_ids` fallback —
    matches `_todo_meta` / spec_approval_ui behavior."""
    seen: dict[str, None] = {}
    for t in (parsed.get("todos") or []):
        for pid in _todo_edit_ids(t):   # raw / hardened (data.*) / JSON-string DB shapes
            if pid and pid not in seen:
                seen[pid] = None
    return list(seen.keys())


def _http_contracts(contracts) -> list:
    """HTTP-typed contracts only. Both `multi_project_requires_contracts` gates
    count THESE (2026-09-06 refutation): the revived derive floor's
    `shared_dto` row — which the finalize verifier skips — used to satisfy the
    gate and disable the zero-contract route pass → GREEN with zero checks."""
    from v2.contracts.schema import http_contracts  # noqa: PLC0415
    return http_contracts(contracts)


def _multi_project_needs_contracts(parsed: dict) -> bool:
    """Determine whether THIS spec is required to ship a contracts array.

    A spec MUST emit contracts whenever its todos span ≥2 distinct
    edit projects — that's the precise condition for the cross-todo
    drift class Phase 8 was built to prevent (frontend calls one
    endpoint, backend ships a different one). Single-project specs
    have no cross-todo HTTP boundary to enforce.
    """
    return len(_spec_distinct_edit_projects(parsed)) >= 2


def _contracts_reprompt(
    user_prompt: str, prev_parsed: dict, edit_pids: list[str],
) -> str:
    """Corrective prompt for the contracts gate. Lists the projects
    the spec is touching + every cross-project todo pair, and asks
    the model to emit a `contracts` entry for each HTTP boundary.

    Mirrors the [[_confidence_reprompt]] pattern — keeps the original
    user_prompt as preamble + appends a CORRECTION block."""
    todos = prev_parsed.get("todos") or []
    todo_lines = []
    for i, t in enumerate(todos):
        if not isinstance(t, dict):
            continue
        title = str(_todo_field(t, "title") or t.get("description") or "")[:80].strip()
        pids = _todo_edit_ids(t)
        todo_lines.append(
            f"  todo[{i}] '{title}' → edits {', '.join(pids) or '(none)'}"
        )
    todos_blob = "\n".join(todo_lines) or "  (none)"
    return user_prompt + (
        f"\n\n## CORRECTION REQUIRED — MISSING CONTRACTS\n"
        f"Your previous response shipped a multi-project spec WITHOUT a "
        f"`contracts` array. That spec touches {len(edit_pids)} distinct "
        f"projects:\n"
        f"  {', '.join(edit_pids)}\n\n"
        f"Todos and the projects they edit:\n"
        f"{todos_blob}\n\n"
        f"Per the Squad spec contract (see system prompt section on "
        f"`contracts`):\n"
        f"  > When two or more todos span DIFFERENT projects AND one todo "
        f"  > IMPLEMENTS an endpoint another todo CALLS, you MUST emit a "
        f"  > `contracts` entry describing every such interface.\n\n"
        f"Without contracts, the executor cannot verify that the frontend "
        f"calls the same URL/method/body shape the backend ships. The "
        f"customer ends up with two PRs that don't talk to each other.\n\n"
        f"## What to do now\n"
        f"Re-emit the spec via submit_spec INCLUDING a populated "
        f"`contracts` array. For every HTTP boundary that crosses todos "
        f"(producer todo implements the route, consumer todo calls it):\n"
        f"  - `id`: snake_case identifier (e.g. `funnel_templates_create`)\n"
        f"  - `endpoint.method` + `endpoint.path` (use {{name}} for path "
        f"params; never use colons or wildcards)\n"
        f"  - `producer.project_id` + `producer.todo_idx` (0-based index "
        f"into todos)\n"
        f"  - `consumers[]`: at least one — each with project_id + todo_idx\n"
        f"  - `request_body` / `response_body` JSON schema when known\n\n"
        f"If you genuinely believe NO todo in this spec calls another "
        f"todo's endpoint (e.g. the projects are touched independently "
        f"with no network boundary between them), emit `\"contracts\": []` "
        f"AND add a brief sentence to `reasoning` explaining why — that's "
        f"a valid answer, just be explicit. Do NOT omit the field.\n\n"
        f"Keep every other field (intent, todos, scope_hint, "
        f"acceptance_criteria, confidence) identical unless your "
        f"reasoning changed."
    )


def _confidence_reprompt(
    user_prompt: str, current_conf: float, threshold: float, prev_parsed: dict,
) -> str:
    """Corrective prompt for the confidence gate. Asks the LLM to
    either tighten the spec (raise confidence) or fall back to a
    clarifying question (honest low-confidence with explicit reason
    in `reasoning`)."""
    scope_now = (prev_parsed.get("scope_hint") or "unknown").lower()
    n_todos = len(prev_parsed.get("todos") or [])
    n_projects = len({
        pid
        for t in (prev_parsed.get("todos") or [])
        for pid in (t.get("project_ids") or [])
    })
    n_criteria = len(prev_parsed.get("acceptance_criteria") or [])
    return user_prompt + (
        f"\n\n## CORRECTION REQUIRED — LOW CONFIDENCE\n"
        f"Your previous response had confidence={current_conf:.2f}, "
        f"below the {threshold:.2f} threshold for customer-facing "
        f"specs (scope={scope_now!r}, {n_todos} todo(s) across "
        f"{n_projects} project(s), {n_criteria} acceptance criterion/criteria).\n\n"
        f"A confidence < {threshold:.2f} means YOU are uncertain. The fix is "
        f"to THINK HARDER and produce a MORE DETAILED spec — not to "
        f"cut work to feel more confident about fewer items.\n\n"
        f"## PATH A — Earn confidence ≥{threshold:.2f} by going DEEPER\n\n"
        f"### Decomposition rules — apply ALL\n"
        f"1. EVERY acceptance criterion must have AT LEAST ONE covering "
        f"todo whose `done_when` clearly delivers that criterion. If "
        f"you have {n_criteria} criteria and only {n_todos} todos, you "
        f"are under-decomposed.\n"
        f"2. For each project that needs a change, emit a SEPARATE "
        f"todo. If a project has multiple distinct phases (e.g. "
        f"build the new path AND verify it works), emit one "
        f"todo PER PHASE per project.\n"
        f"3. Verification is real work, not a side-effect. If the "
        f"customer asked you to 'confirm', 'verify', 'make sure', "
        f"'ensure', or 'test' anything — that becomes its own todo "
        f"per affected project.\n"
        f"4. If scope=sprint, expect 6+ todos. Migration + verification "
        f"tasks routinely need 8-12 todos. A caller-switch + refactor "
        f"across 3 projects with verification = 6 todos minimum (3 "
        f"switch + 3 verify). Squad never deletes code — \"remove "
        f"the old X\" is a build-the-new-path todo, never a removal "
        f"todo (Section 4.7).\n"
        f"5. Multi-target deliverables (e.g. \"works on web AND "
        f"mobile\", \"backend + 2 frontends\") = one todo PER target.\n\n"
        f"### Sharpening rules — apply ALL\n"
        f"6. Each todo's `done_when` must be VERIFIABLE — a reviewer "
        f"or build/test must be able to confirm pass/fail.\n"
        f"7. Each todo lists ONE primary project in `project_ids` "
        f"unless the change is genuinely cross-project coordinated "
        f"(shared schema, contract update).\n"
        f"8. Include sequence_notes ('after todo X', 'parallel with "
        f"Y') so the executor knows dependency order.\n"
        f"9. Squad never deletes files or code (Section 4.7). NO "
        f"todo may ask to delete a file or remove existing code. "
        f"\"Remove / clean up the old X\" becomes a `code_change` todo "
        f"that builds the new path, switches callers, and SUPERSEDES "
        f"the old code — marks it dead (@deprecated/[Obsolete]) and "
        f"retires it (route returns 404 / unexported), leaving the "
        f"file on disk.\n\n"
        f"## PATH B — Honest low confidence with a question\n\n"
        f"Only if even with full decomposition you still can't reach "
        f"{threshold:.2f}: put ONE concrete clarifying question in "
        f"`reasoning` (e.g. 'Should existing SCORM lecture materials "
        f"be converted to standalone courses, or left as-is while the "
        f"new path is built?'). The orchestrator will ask the customer.\n\n"
        f"## REJECTED OUTCOMES\n"
        f"- A spec with FEWER todos than the previous attempt is "
        f"likely wrong. The fix is more decomposition, not less.\n"
        f"- A spec whose acceptance criteria reference work no todo "
        f"covers is REJECTED.\n"
        f"- A spec claiming to 'verify' or 'confirm' something with "
        f"zero verification todos is REJECTED.\n\n"
        f"Return the full corrected JSON spec. Do not explain."
    )


def _force_work_reprompt(user_prompt: str) -> str:
    """Corrective prompt for the non-actionable-spec gate: the LLM
    punted a confirmed spec request into zero todos / question / chat /
    unknown. Force it to produce the spec."""
    return user_prompt + (
        "\n\n## CORRECTION REQUIRED — THIS IS A CONFIRMED SPEC REQUEST\n"
        "Your previous response produced zero todos and/or classified "
        "this as question/chat/unknown. That output is invalid.\n\n"
        "You are invoked ONLY after the upstream classifier (brain) "
        "decided this message is a SPEC, not chat. That decision is "
        "final and is NOT yours to revisit. The customer asked for "
        "work — your job is to deliver it.\n\n"
        "Regenerate the spec with:\n"
        "  - request_type = \"work\"\n"
        "  - scope_hint = \"minimal\", \"targeted\", or \"sprint\" "
        "(NEVER question, chat, or unknown)\n"
        "  - AT LEAST ONE concrete todo describing the change to make. "
        "The planner discovers exact file paths; you describe the "
        "desired change. If something is genuinely ambiguous, still "
        "emit the todos and put the clarifying question in `reasoning` "
        "— never punt to zero todos.\n\n"
        "Return the full corrected JSON spec. Do not explain."
    )


def _coverage_reprompt(
    *,
    user_prompt: str,
    missing_project_ids: list[str],
    matched_hosts: list[str],
    projects: list[dict],
) -> str:
    """Build a corrective prompt that tells the LLM exactly which
    URL→project pairing it missed. Appended to the original user
    prompt so the LLM retains all original context.
    """
    id_to_name = {p.get("id", ""): p.get("name", p.get("id", ""))
                  for p in (projects or [])}
    host_to_pid = _build_host_to_project(projects)

    lines = [
        "",
        "## CORRECTION REQUIRED",
        "Your previous response omitted project_id(s) for URLs the user "
        "explicitly mentioned. Regenerate the spec with these fixed:",
        "",
    ]
    for h in matched_hosts:
        pid = host_to_pid.get(h, "")
        pname = id_to_name.get(pid, pid)
        if pid and pid in missing_project_ids:
            lines.append(
                f"  - URL host `{h}` → project `{pid}` ({pname}) — "
                f"MUST appear in at least one todo's project_ids"
            )
    lines.append("")
    lines.append("Return the full corrected JSON spec. Do not explain.")
    return user_prompt + "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────
# Cross-project routing audit (founder rule 2026-05-10) —
# gated by SQ_CROSS_PROJECT_AUDIT, default OFF.
#
# Bug surfaced live: spec_3295332e889c48a7 ("video attendance state lost
# on refresh") routed both todos to Student Portal only. The bug clearly
# needs Backend v1 too (state must persist server-side to survive
# refresh/logout). The URL-coverage audit didn't fire (no URL in the
# message); spec_generator's main system prompt didn't catch it
# heuristically. This audit is the safety net.


def _cross_project_audit_enabled(tenant_id: str = "") -> bool:
    # Migrated into the central feature_flags registry (2026-06-24 scope-override
    # fix — "one mechanism"). The legacy bare env var SQ_CROSS_PROJECT_AUDIT is
    # still honored via _LEGACY_ENV_ALIASES, so the prod stop-gap
    # (SQ_CROSS_PROJECT_AUDIT=false) keeps forcing the audit OFF even after this
    # call site moves to the registry. Default OFF; re-enable per-tenant only
    # once the audit is scope-aware (Phase 3 ask-don't-override).
    from v2.feature_flags import is_enabled
    return is_enabled("cross_project_audit", tenant_id)


_CROSS_PROJECT_AUDIT_SYSTEM = """You are a routing auditor for a multi-project codebase.

Your ONLY job: given a user's bug/feature complaint and the current
project routing, decide whether the routing is COMPLETE — i.e. every
project that needs code changes is included. You DO NOT generate the
fix; you DO NOT propose plans; you ONLY check routing.

A bug/feature is MULTI-PROJECT (needs more than one project) when:
  - State must persist across page refresh, logout, or device change
    → frontend AND backend (the backend stores the state).
  - A UI displays data that comes from an API → frontend AND backend
    (data shape changes ripple both sides).
  - Auth, sessions, roles, permissions, billing → almost always
    backend AND frontend.
  - An admin action affects customer-facing data → admin app AND
    customer app (and usually backend).
  - A flow spans backend processing + frontend display.

A bug/feature is SINGLE-PROJECT when:
  - Pure UI styling, layout, copy, or interaction.
  - Pure backend logic that has no UI surface.
  - A standalone fix in one component / one service.
  - The user explicitly scoped to one app/area.

Reply with STRICT JSON only:
  {"complete": true}
  OR
  {"complete": false, "missing_project_ids": ["proj_xxx"], "reason": "..."}

NEVER add a project unless its absence would leave the bug unfixed.
NEVER list projects that aren't in the available list. NEVER guess
project IDs — copy them exactly from the AVAILABLE PROJECTS list.
"""


def _build_cross_project_audit_prompt(
    *, message: str, parsed: dict, projects: list[dict],
    scope_lock: Optional[set[str]] = None,
) -> str:
    """User-side prompt: customer complaint + current routing + project
    catalog. Sent alongside _CROSS_PROJECT_AUDIT_SYSTEM.

    Phase 3 scope-override fix: the most-recent user instruction is shown
    FIRST in an authoritative CURRENT SCOPE block (revision feedback is
    appended to the end of `message`, where the old `[:2000]` head-truncation
    could cut it off entirely), and any HARD scope lock is passed as a
    structured signal so "the user excluded X" is a hard constraint, not
    prose the auditor must re-infer.
    """
    id_to_proj = {p.get("id", ""): p for p in (projects or []) if p.get("id")}

    msg = (message or "").strip()
    lines: list[str] = []
    # CURRENT SCOPE: the tail of the message holds the latest instruction
    # (revision feedback is concatenated last). Show it first, untruncated
    # from the end, so a narrowing reply can never be cut.
    _latest = msg[-1500:] if len(msg) > 1500 else msg
    lines.append("CURRENT SCOPE (most recent user instruction — AUTHORITATIVE):")
    lines.append(_latest)
    lines.append("")
    if scope_lock:
        _locked_sorted = sorted(scope_lock)
        _locked_pairs = [
            f"{pid} ({id_to_proj.get(pid, {}).get('name', pid)})"
            for pid in _locked_sorted
        ]
        lines.append(
            "LOCKED SCOPE — the user EXPLICITLY restricted this task to these "
            "projects ONLY: " + ", ".join(_locked_pairs)
        )
        lines.append(
            "Do NOT report any project outside this locked set as missing. If a "
            "hard dependency genuinely requires one, explain it in `reason` so a "
            "human can decide — never list it in `missing_project_ids`."
        )
        lines.append("")
    lines.append("FULL MESSAGE (background, may include the original request):")
    lines.append(msg[:3000])
    lines.append("")
    lines.append("CURRENT ROUTING:")
    todos = parsed.get("todos") or []
    if not todos:
        lines.append("  (no todos generated)")
    for ti, t in enumerate(todos):
        pids = t.get("project_ids") or []
        pnames = [id_to_proj.get(pid, {}).get("name", pid) for pid in pids]
        desc = (t.get("description") or "")[:160]
        lines.append(f"  todo[{ti}]: {desc}")
        lines.append(f"    project_ids: {pids}")
        lines.append(f"    project_names: {pnames}")
    lines.append("")
    lines.append("AVAILABLE PROJECTS in this workspace:")
    lines.append(
        "(`atlas_summary` is derived from indexed code and is the "
        "AUTHORITATIVE statement of what each project actually does — "
        "trust it over the project NAME when deciding which project "
        "owns the work. `atlas_counts` shows the symbol-shape signature: "
        "a project with 0 endpoints can't be the home for a new HTTP "
        "route, a project with 0 db_tables can't host a new schema.)"
    )
    for p in (projects or []):
        pid = p.get("id", "")
        if not pid:
            continue
        name = p.get("name", pid)
        # Domain URLs give a hint about what the project hosts (UI vs API).
        domains = ", ".join((p.get("domain_urls") or [])[:3])
        domain_hint = f" — domains: {domains}" if domains else ""
        lines.append(f"  - {pid}  →  {name}{domain_hint}")
        atlas_summary = (p.get("atlas_summary") or "").strip()
        atlas_top_kinds = p.get("atlas_top_kinds") or []
        if atlas_summary:
            lines.append(f"      atlas_summary: {atlas_summary[:400]}")
        if atlas_top_kinds:
            kinds_str = ", ".join(
                f"{k}={n}" for k, n in atlas_top_kinds[:6]
            )
            lines.append(f"      atlas_counts: {kinds_str}")
    lines.append("")
    lines.append(
        "Is the routing COMPLETE? Reply ONLY with the JSON shape "
        "specified in your instructions. No prose."
    )
    return "\n".join(lines)


def _retry_failure_same_class(orig_err: str, retry_err: str) -> bool:
    """C6 helper — do two `_validate_spec_json` error strings represent
    the SAME class of failure, or did the LLM produce a DIFFERENT
    validation error on the retry?

    `_validate_spec_json` builds its error strings around stable
    leading tokens — `multi_project_requires_contracts`,
    `contract validation failed`, `todo[N]`, `per_project_analysis[pid]`,
    etc. We classify on the leading TOKEN — the prefix BEFORE the
    first separator (colon / paren / em-dash with-or-without surrounding
    spaces). `todo[0]: ...` and `todo[1]: ...` differ in class because
    the leading token includes the index. `contract validation failed
    — A` and `contract validation failed — B` share a class because the
    em-dash splits on the same prefix.

    Empty errors compare equal — both "no validator complaint" is the
    same class trivially.
    """
    def _class_token(err: str) -> str:
        if not err:
            return ""
        # Check separators in order. The em-dash forms come BEFORE
        # the colon: `contract validation failed — todo_idx=-1: ...`
        # contains BOTH separators; we want to split on the em-dash
        # (the higher-level container), not the colon inside the
        # nested message. Looking for the em-dash first ensures the
        # earlier separator wins by position-comparison.
        positions = []
        for sep in (" — ", "—", " (", ":"):
            i = err.find(sep)
            if 0 < i <= 80:
                positions.append((i, sep))
        if not positions:
            return err[:32].strip().lower()
        # Pick the EARLIEST separator (smallest index).
        positions.sort()
        i = positions[0][0]
        return err[:i].strip().lower()
    return _class_token(orig_err) == _class_token(retry_err)


def _error_is_only_missing_contracts(reason: str) -> bool:
    """True when the SOLE blocking `_validate_spec_json` error is
    `multi_project_requires_contracts` (a ≥2-project spec that emitted
    zero contracts).

    `_validate_spec_json` short-circuits — it returns on the FIRST
    failing check. The `multi_project_requires_contracts` check is the
    LAST check — after intent / projects / todos / contract-shape AND
    the dag range/cycle validation (2026-09-06 audit) — so when it is
    the RETURNED error every earlier check already passed: it genuinely
    is the only thing standing between the spec and acceptance. We
    therefore only need to confirm the returned
    error's stable leading TOKEN (the prefix before the first
    separator) is `multi_project_requires_contracts` — the same
    leading-token classification `_retry_failure_same_class` relies on.
    Any OTHER error class (missing intent, bad todos,
    `contract validation failed`, dag range, cycles) → False, so a
    genuinely broken spec still rejects.
    """
    if not reason:
        return False
    token = reason.strip()
    for sep in (" — ", "—", " (", ":"):
        i = token.find(sep)
        if 0 < i <= 80:
            token = token[:i]
            break
    return token.strip().lower() == "multi_project_requires_contracts"


def _audit_cross_project_routing(
    *, message: str, parsed: dict, projects: list[dict],
    scope_lock: Optional[set[str]] = None,
) -> tuple[list[str], str]:
    """LLM-driven check: does the spec touch every project that this
    bug actually needs?

    Returns (missing_project_ids, reason). Empty missing_ids = ok.
    Never raises — on LLM failure or bad JSON, returns ([], "skipped: ...")
    so the caller falls through to today's behavior.

    Only ADDS project_ids to consider — never claims a routed project
    is wrong. Conservative by design.

    Phase 3 scope-override fix: when a HARD `scope_lock` is present, the
    invariant "explicit user scope is NEVER silently overridden" wins over
    the add-only safety net. Any project the auditor wants to add that sits
    OUTSIDE the lock is dropped from the add-list (and logged as a
    would-clarify) instead of being force-injected.
    """
    from claude_runner import _get_litellm_model, model_out_limit  # noqa: PLC0415
    from v2.brain import _llm_structured_call  # noqa: PLC0415

    known_pids = {p.get("id", "") for p in (projects or []) if p.get("id")}
    user_prompt = _build_cross_project_audit_prompt(
        message=message, parsed=parsed, projects=projects, scope_lock=scope_lock,
    )
    _audit_model, _ = _get_litellm_model("routing")
    try:
        result = _llm_structured_call(
            system_prompt=_CROSS_PROJECT_AUDIT_SYSTEM,
            user_prompt=user_prompt,
            task_type="routing",  # cheap routing-class model per stage_model_config
            max_tokens=model_out_limit(_audit_model),
        )
    except Exception as e:
        return [], f"skipped: llm_call_failed ({type(e).__name__}: {e})"

    parsed_resp = result.get("parsed") or {}
    if not parsed_resp and result.get("raw"):
        parsed_resp = _parse_spec_json(result["raw"]) or {}
    if not isinstance(parsed_resp, dict):
        return [], "skipped: non-dict response"

    if parsed_resp.get("complete") is True:
        return [], "complete"

    missing = parsed_resp.get("missing_project_ids") or []
    if not isinstance(missing, list):
        return [], "skipped: missing_project_ids not a list"

    # Filter to known pids; drop hallucinated IDs the LLM made up
    # AND drop pids that are already routed somewhere in the spec.
    already_routed = set()
    for t in (parsed.get("todos") or []):
        for pid in (t.get("project_ids") or []):
            if pid:
                already_routed.add(pid)
    valid_missing = [
        pid for pid in missing
        if isinstance(pid, str) and pid in known_pids and pid not in already_routed
    ]
    reason = str(parsed_resp.get("reason") or "")[:400]

    # Phase 3 ask-don't-override: never force-add a project the user
    # explicitly locked OUT. Drop locked-out adds rather than overriding
    # scope. (Surfacing a clarifying question for a genuine hard dependency
    # is a separate, flag-gated follow-up — the safety guarantee here is
    # that the override CANNOT happen.)
    if scope_lock:
        _override = [pid for pid in valid_missing if pid not in scope_lock]
        if _override:
            print(
                f"[spec_gen] cross-project audit wanted to add {_override} but "
                f"they are OUTSIDE the user's explicit scope lock "
                f"{sorted(scope_lock)} — NOT overriding (ask-don't-override)",
                flush=True,
            )
            try:
                from observability.metrics import scope_lock_total
                for _ in _override:
                    scope_lock_total.labels(
                        event="audit_override_blocked", source="user_explicit",
                    ).inc()
            except Exception:  # noqa: BLE001
                pass
            valid_missing = [pid for pid in valid_missing if pid in scope_lock]
    return valid_missing, reason


def _cross_project_reprompt(
    *,
    user_prompt: str,
    missing_project_ids: list[str],
    reason: str,
    projects: list[dict],
) -> str:
    """Build a corrective prompt telling spec_generator which projects
    it missed AND why. Appended to original user prompt so the LLM
    retains all original context."""
    id_to_name = {p.get("id", ""): p.get("name", p.get("id", ""))
                  for p in (projects or [])}
    lines = [
        "",
        "## CORRECTION REQUIRED — INCOMPLETE PROJECT ROUTING",
        f"A routing audit found this bug needs MORE projects than you assigned. {reason}",
        "",
        "Add these projects to the appropriate todo(s) in your regenerated spec:",
    ]
    for pid in missing_project_ids:
        pname = id_to_name.get(pid, pid)
        lines.append(f"  - `{pid}` ({pname})")
    lines.append("")
    lines.append(
        "Either expand an existing todo's `project_ids` to include the "
        "missing project (when the work for both projects is the same "
        "logical change), OR add a NEW todo specifically for the "
        "backend/admin/etc side. Use your judgment — the goal is that "
        "every project that needs code changes is in some todo's "
        "`project_ids`."
    )
    lines.append("")
    lines.append("Return the full corrected JSON spec. Do not explain.")
    return user_prompt + "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────


# ── Contract GROUNDING: the API-treaty resolver (2026-06-28) ─────────────
# An endpoint is OBSERVED, not invented. Before persisting an http_api
# contract we resolve its method+path over a precedence ladder grounded in
# the project's REAL atlas code — the producer's served routes
# (producer_routes_for) and the consumer's existing calls (http_calls_for)
# — with the SPEC sovereign when it intends to create/rename the endpoint,
# the SERVER sovereign otherwise, and STALE atlas demoted below the model's
# guess. SHADOW by default (compute + log); contract-ground apply writes
# the grounded endpoint. Conservative, freshness-gated, NEVER raises, NEVER
# blocks (ممنوع الفشل). Supersedes the consumer-only anchor with one path.


def _route_fresh(indexed_at, fresh_hours: float) -> bool:
    """Coarse absolute-age freshness proxy: a route indexed longer than
    `fresh_hours` ago is treated as STALE (the resolver demotes it below
    the model guess). Unknown/unparseable timestamp → fresh (don't
    penalize; shadow logs surface it). NOT HEAD-binding — true binding
    needs a commit_sha stamp on atlas endpoint nodes (follow-up). Total."""
    if indexed_at is None:
        return True
    try:
        from datetime import datetime, timezone  # noqa: PLC0415
        ia = indexed_at
        if isinstance(ia, str):
            ia = datetime.fromisoformat(ia.replace("Z", "+00:00"))
        if getattr(ia, "tzinfo", None) is None:
            ia = ia.replace(tzinfo=timezone.utc)
        age_h = (datetime.now(timezone.utc) - ia).total_seconds() / 3600.0
        return age_h <= fresh_hours
    except Exception:
        return True


def _sanitize_customer_labels(parsed: dict) -> None:
    """Null any todo `customer_label` that leaks engineering detail (a route/
    verb/path/jargon), reusing the streaming scrubber as the SINGLE source of
    truth (`v2.streaming.curate._PROGRESS_FORBIDDEN_RE`). The brief's
    instruction is prompt-only; this enforces it so the field is
    customer-safe at rest for any consumer (the live stream, P1 step 3b).
    Total — never raises."""
    try:
        from v2.streaming.curate import scrub_label  # noqa: PLC0415
        for t in (parsed.get("todos") or []):
            if isinstance(t, dict) and "customer_label" in t:
                t["customer_label"] = scrub_label(t.get("customer_label")) or ""
    except Exception:
        pass


def _ground_contracts(parsed: dict, tenant_id: str, workspace_id: str) -> None:
    """Resolve every HTTP-typed contract endpoint (schema._HTTP_TYPES — not
    only the literal `http_api`) from real atlas code before persist (the
    API-treaty resolver). Direct, no shadow. Total — never raises, never
    blocks: one bad contract dict is logged + skipped, never the whole spec's
    grounding (2026-09-06 audit). Evidence plumbing lives in
    v2.contracts.grounding; this function is the pinned orchestration."""
    __import__("v2.spec_review_rules", fromlist=["_"]).apply_grounding(parsed, tenant_id)   # spec-data-grounding
    if not (tenant_id and workspace_id):
        return
    contracts = parsed.get("contracts")
    if not isinstance(contracts, list) or not contracts:
        return
    # Direct activation (no-shadow-during-core, 2026-07-05): grounding always
    # writes the resolved endpoint — no contract-ground shadow gate.
    apply = True
    try:
        from atlas.db import http_calls_for, producer_routes_for  # noqa: PLC0415
        from observability.logging import get_logger  # noqa: PLC0415
        from v2.contracts import grounding as _grounding  # noqa: PLC0415
        from v2.contracts.intent import producer_creates_endpoint as _producer_creates  # noqa: PLC0415
        from v2.contracts.resolve import (  # noqa: PLC0415
            APPLY_SOURCES,
            grounding_status,
            repair_invented_endpoint,
            resolve_endpoint,
        )
        from v2.contracts.schema import _HTTP_TYPES  # noqa: PLC0415
    except Exception as _imp_err:  # noqa: BLE001 — never block spec-gen, but never vanish either
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.spec_gen").error(
            "contract_ground_import_failed", error=f"{type(_imp_err).__name__}: {str(_imp_err)[:200]}")
        return
    log = get_logger("squadcode.spec_gen")
    fresh_hours = _grounding.atlas_fresh_hours()
    todos = parsed.get("todos") or []
    # Whether the producer todo of THIS spec builds the endpoint is decided by
    # v2.contracts.intent (coverage row / todo text / creation verb / known
    # resource) — atlas describing a route a sibling is building is anti-evidence.
    routes_cache: dict = {}
    calls_cache: dict = {}
    atlas_failed: set = set()
    for c in contracts:
        try:
            if not isinstance(c, dict) or str(c.get("type") or "http_api") not in _HTTP_TYPES:
                continue
            ep = c.get("endpoint")
            if not isinstance(ep, dict):
                continue
            prod = c.get("producer") if isinstance(c.get("producer"), dict) else {}
            producer_routes, consumer_calls, _p_ok, _c_ok = _grounding.gather_atlas_evidence(
                c, tenant_id=tenant_id, workspace_id=workspace_id,
                routes_cache=routes_cache, calls_cache=calls_cache, atlas_failed=atlas_failed,
                routes_for=producer_routes_for, calls_for=http_calls_for,
                fresh_fn=_route_fresh, fresh_hours=fresh_hours)
            _why_new = _producer_creates(todos=todos, coverage=parsed.get("coverage"),
                                         producer=prod, path=ep.get("path") or "",
                                         producer_routes=producer_routes)
            sibling_creates = c["producer_creates"] = bool(_why_new)  # premise_guard + DAG: new ⇒ consumer waits
            if _why_new:
                log.info("contract_intended_new", contract=c.get("id"), reason=_why_new)
            _decl_ep = {"method": ep.get("method"), "path": ep.get("path")}
            res = resolve_endpoint(_decl_ep, producer_routes=producer_routes,
                                   consumer_calls=consumer_calls, sibling_creates=sibling_creates)
            if res.source == "model_guess" and not res.changed:
                # An INVENTED endpoint (declared endpoint absent from ALL fresh
                # atlas evidence) — the wrong-method-graft root (prod
                # spec_3eb1b632: `/api/auth/register` invented; real route
                # `account/register`; executor grafted onto
                # `RegisterNewUserViaMobile`). REPAIR it in place — no flag. A
                # side whose atlas read FAILED makes the verdict unverifiable,
                # never invented (per-side evidence, 2026-09-06).
                if grounding_status(_decl_ep, producer_routes=producer_routes,
                                    consumer_calls=consumer_calls, sibling_creates=sibling_creates,
                                    producer_atlas_ok=_p_ok, consumer_atlas_ok=_c_ok) == "invented":
                    # Cross-spec second opinion (Contract-Engine Tier 2, slice 2):
                    # the atlas can be stale/incomplete; the contract registry is
                    # authoritative for "this endpoint is real, just built by a
                    # different spec." POSITIVE evidence only — an empty/young
                    # registry says nothing (I1-safe). A hit → keep as declared.
                    try:
                        from v2.contracts.contract_registry import (  # noqa: PLC0415
                            find_producers_for_endpoint,
                        )
                        if find_producers_for_endpoint(
                                tenant_id, ep.get("method") or "", ep.get("path") or "",
                                workspace_id=workspace_id):
                            log.info("contract_grounded_by_registry", contract=c.get("id"),
                                     method=ep.get("method"), path=ep.get("path"))
                            continue  # real cross-spec endpoint — keep it as declared
                    except Exception as _reg_err:  # noqa: BLE001 — registry is advisory
                        log.warning("contract_registry_lookup_failed", contract=c.get("id"),
                                    error=f"{type(_reg_err).__name__}: {str(_reg_err)[:200]}")
                    _fix = repair_invented_endpoint(
                        _decl_ep, producer_routes=producer_routes, consumer_calls=consumer_calls)
                    log.warning("contract_invented", contract=c.get("id"),
                                method=ep.get("method"), path=ep.get("path"),
                                repair=(f"{_fix.method} {_fix.path}" if _fix else None))
                    if _fix:
                        # Stamps declared_endpoint + grounding="repaired" for the
                        # finalize audit.
                        _grounding.stamp_rewrite(c, ep, method=_fix.method, path=_fix.path,
                                                 source=_fix.source, note=_fix.note)
                    else:
                        # No real route to ground to, not created by this spec, not
                        # produced by any other spec → a HALLUCINATED endpoint. Tag
                        # it `grounding=invented` so every binding layer skips it:
                        # a garbage contract must carry NO binding force.
                        # "توليد عقد زبالة ممنوع." (Founder 2026-07-13.)
                        c["grounding"] = "invented"
                        log.warning("contract_rejected_ungrounded", contract=c.get("id"),
                                    method=ep.get("method"), path=ep.get("path"))
                continue  # nothing more from the resolver; invented handled in place
            log.info("contract_ground", contract=c.get("id"),
                     declared=f"{ep.get('method')} {ep.get('path')}",
                     resolved=f"{res.method} {res.path}", source=res.source,
                     confidence=res.confidence, conflict=res.conflict)
            if apply and res.changed and res.source in APPLY_SOURCES:
                _grounding.stamp_rewrite(c, ep, method=res.method, path=res.path,
                                         source=res.source, note=res.note)
        except Exception as _c_err:  # noqa: BLE001 — one bad contract never loses the spec's grounding
            log.warning("contract_ground_failed",
                        contract=(c.get("id") if isinstance(c, dict) else None),
                        error=f"{type(_c_err).__name__}: {str(_c_err)[:200]}")

def generate_spec(
    *,
    message: str,
    projects: list[dict],
    history: Optional[list[dict]] = None,
    user_role: str = "",
    session_id: str = "",
    phone: str = "",
    tenant_id: str = "",
    workspace_id: str = "",
    user_language: str = "en",
    discovery: Optional[dict] = None,
    locked_project_ids: Optional[set[str]] = None,
    revision_feedback: str = "",
) -> dict:
    """Run the spec-generator LLM call. Returns a dict with:

        ok          bool
        parsed      dict (the validated spec — always present, even on failure)
        raw         str  (raw LLM response for audit)
        error       str  (non-empty on failure)
        model       str
        provider    str
        in_tokens   int
        out_tokens  int
        latency_ms  int

    On failure, parsed is a sentinel spec with empty todos and
    scope_hint="unknown" so the dual-write hook can still persist
    something and we can see the failure in the admin panel.

    This function never raises. Any exception from the underlying
    LLM call is captured in `error`.
    """
    _rtc.set_feedback(revision_feedback)   # the plan-tweak words of THIS generation ('' = none)
    # Tag every spec-gen LLM charge with the session (the ~49% pre-spec output the meter
    # was missing — 2026-07-14 bill audit) so it is attributable BEFORE the spec row exists, and
    # persist_spec_from_generation can back-fill it onto the new spec. Merge
    # (update, not set) so a caller-set spec_id/tenant/stage survives.
    if session_id:
        try:
            from cost import context as _cost_ctx_sg  # noqa: PLC0415
            _cost_ctx_sg.update(session_id=session_id, tenant_id=tenant_id or None)
        except Exception as _cc_sg:  # noqa: BLE001
            from observability.logging import get_logger  # noqa: PLC0415
            get_logger("squadcode.spec_gen").debug(
                "cost session-tag failed (non-fatal): %s", _cc_sg)
    # Observability (2026-05-27). Pure logging — no behavior change.
    # Pre-fix, there were ZERO log lines between progress_heartbeat.started
    # (orchestrator) and the cost-table row written when litellm returns.
    # A spec_gen that hung mid-call left a 17-min black hole in the
    # log (session a788f9af). These breadcrumbs let the next hang tell
    # us WHICH step (atlas/model-resolve/prompt-build/llm) hung.
    import time as _sg_time

    from claude_runner import _get_litellm_model, model_out_limit
    _sg_t0 = _sg_time.monotonic()
    _sg_sid = (session_id or "")[:14]
    print(
        f"[spec_gen] start sid={_sg_sid} projects={len(projects or [])} "
        f"msg_chars={len(message or '')}",
        flush=True,
    )

    # Cost-stage attribution (2026-05-18). Without this, every LLM call
    # made from this function lands in the `unknown` bucket because the
    # caller (spec_orchestrator entry) only sets tenant_id. Scope merges
    # with any parent context — tenant_id from the orchestrator stays,
    # we add stage="spec_generation" so admin views can break costs
    # down per stage.
    from cost import context as _cost_ctx_sg
    from v2.brain import _llm_structured_call, _log_llm_result
    _sg_cost_token = _cost_ctx_sg.update(
        stage="spec_generation",
        tenant_id=tenant_id or None,
    )

    # Model-aware output cap. The previous hardcoded `max_tokens=4000`
    # was stale (raised from 2000 once and then forgotten) and was
    # truncating multi-project Arabic specs mid-JSON — Sonnet 4.6
    # supports 64K output, GLM-5 supports 131K, Kimi K2 supports 32K.
    # We resolve the model now so all three call sites in this module
    # share the same budget. (2026-05-05 incident: customer's
    # 5-project Arabic UI-rebuild request hit "empty or unparseable
    # response" after Sonnet ran 55s and presumably hit the 4K cap.)
    _spec_model, _ = _get_litellm_model("spec_generation")
    _spec_max_tokens = model_out_limit(_spec_model)
    print(
        f"[spec_gen] model_resolved sid={_sg_sid} model={_spec_model} "
        f"max_tokens={_spec_max_tokens} elapsed_s={_sg_time.monotonic()-_sg_t0:.1f}",
        flush=True,
    )

    known_pids = {p.get("id", "") for p in (projects or []) if p.get("id")}

    # Phase 2 scope-override fix — the HARD user scope lock, threaded from the
    # intake ScopeContract by the orchestrator. Intersect with known pids so a
    # stale/foreign id can't accidentally empty the lock. Only enforced when
    # non-empty: an empty/None lock means "no explicit narrowing" → today's
    # behavior. Passed to every _validate_spec_json call below (the single
    # choke point that runs on the primary parse AND all corrective retries).
    _scope_lock: Optional[set[str]] = None
    if locked_project_ids:
        _scope_lock = {p for p in locked_project_ids if p in known_pids}
        if _scope_lock:
            print(
                f"[spec_gen] scope lock active: {sorted(_scope_lock)} "
                f"(of {len(known_pids)} workspace projects) — projects outside "
                "the lock will be reconciled edit→reference",
                flush=True,
            )
        else:
            _scope_lock = None

    # Enrich each project with its file-extension distribution from
    # atlas. Spec_gen previously had no language signal — when discovery
    # failed, the model would hallucinate `.py` paths on a .NET project
    # (session fed74ee0, PR #8 on Example-Academy/b2bService). Atlas
    # already knows the truth: every indexed node has a file_path; the
    # extension histogram per project gives the model an unambiguous
    # signal. Fail-soft: if atlas is empty for a project (e.g. not yet
    # indexed), `languages` stays empty and the rule simply isn't applied.
    enriched_projects = projects or []
    if tenant_id and enriched_projects:
        _atlas_t0 = _sg_time.monotonic()
        print(
            f"[spec_gen] atlas_enrich_start sid={_sg_sid} "
            f"projects={len(enriched_projects)}",
            flush=True,
        )
        try:
            from atlas import project_file_extensions, project_summaries
            for p in enriched_projects:
                if not isinstance(p, dict) or p.get("languages"):
                    continue
                pid = p.get("id") or ""
                if not pid:
                    continue
                try:
                    p["languages"] = project_file_extensions(
                        tenant_id, project_id=pid,
                    )
                except Exception:
                    p["languages"] = []
            # Atlas narrative + symbol-shape per project — ONE query for
            # all projects (vs N for languages). Skips projects that
            # already have atlas_summary populated (orchestrator may
            # pre-fill from a richer source). Atlas-row absence is
            # tolerated: spec_gen still runs, just without the
            # narrative signal — the LLM falls back to names + langs.
            pids_to_summarize = [
                p["id"] for p in enriched_projects
                if isinstance(p, dict) and p.get("id")
                and not p.get("atlas_summary")
            ]
            if pids_to_summarize:
                try:
                    summaries = project_summaries(
                        tenant_id, project_ids=pids_to_summarize,
                    )
                except Exception:
                    summaries = {}
                for p in enriched_projects:
                    if not isinstance(p, dict):
                        continue
                    pid = p.get("id") or ""
                    info = summaries.get(pid)
                    if not info:
                        continue
                    p["atlas_summary"] = info.get("description", "") or ""
                    p["atlas_top_kinds"] = info.get("top_kinds", []) or []
        except Exception as _atlas_err:  # noqa: BLE001
            print(
                f"[spec_gen] atlas_enrich_failed sid={_sg_sid} "
                f"err={type(_atlas_err).__name__}: {str(_atlas_err)[:160]}",
                flush=True,
            )
        print(
            f"[spec_gen] atlas_enrich_done sid={_sg_sid} "
            f"elapsed_s={_sg_time.monotonic()-_atlas_t0:.1f}",
            flush=True,
        )

    _prompt_t0 = _sg_time.monotonic()
    user_prompt = _build_user_prompt(
        message, enriched_projects, history=history, user_role=user_role,
        user_language=user_language, tenant_id=tenant_id,
    )
    # 2026-06-06 (B) Discovery-driven contract hint. If discovery
    # already named API producer/consumer pairs (the Acme
    # Magic Block reproducer), prepend a structured block at the TOP
    # of the user prompt so spec_gen sees the API-boundary signal
    # BEFORE the per-project metadata. Without this, the signal is
    # buried in `discovery_summary` prose 700 lines down in
    # Section 14a, and the model writes 3 todos with no contracts.
    _api_hint = _build_api_boundaries_hint(discovery, enriched_projects)
    if _api_hint:
        user_prompt = _api_hint + "\n\n" + user_prompt
        print(
            f"[spec_gen] api_boundaries_hint injected sid={_sg_sid} "
            f"hint_chars={len(_api_hint)}",
            flush=True,
        )

    from v2.audience import prompt_directive as _aud_directive  # non-tech reader → plain intent/criteria
    user_prompt = "\n\n".join(x for x in (_aud_directive(), user_prompt) if x)
    # 2026-06-17 — glossary: stop transliterating a non-Latin feature name (رابطي → 'rabti')
    # in todo titles / branch slugs; give the real code names discovery saw (LinkTree*).
    _glossary_hint = _glossary_and_external_hint(discovery, tenant_id, workspace_id, message)  # + sq-external
    if _glossary_hint:
        user_prompt = _glossary_hint + "\n\n" + user_prompt
        print(
            f"[spec_gen] term_glossary_hint injected sid={_sg_sid} "
            f"hint_chars={len(_glossary_hint)}",
            flush=True,
        )

    # 2026-06-07 (C8) Discovery-affected hard-input. Pre-fix the
    # affected_project_ids list was inferred by the LLM from the
    # request + project metadata, and the routing-contradiction
    # backstop in spec_orchestrator caught mistakes AFTER the fact
    # with a re-prompt. Two such recoveries fired on 2026-06-07
    # (sid=aea49ed5-531 + a sibling). The cheaper fix is to put
    # discovery's authoritative list at the TOP of the first prompt
    # as a structured directive — the LLM gets the routing answer
    # before it starts writing todos. The backstop stays as
    # belt-and-braces.
    _affected_hint = _build_affected_projects_hint(discovery, enriched_projects)
    if _affected_hint:
        user_prompt = _affected_hint + "\n\n" + user_prompt
        print(
            f"[spec_gen] affected_projects_hint injected sid={_sg_sid} "
            f"hint_chars={len(_affected_hint)}",
            flush=True,
        )

    # 2026-09-15 — the discovery inventory WITH system-owned ids. Without it the
    # model was graded against an inventory it never saw (coverage_graph).
    _inv_hint = "\n\n".join(x for x in (_rtc.prompt_hint(projects, message), _build_inventory_hint(discovery)) if x)
    if _inv_hint:
        user_prompt = _inv_hint + "\n\n" + user_prompt
        print(
            f"[spec_gen] inventory_hint injected sid={_sg_sid} "
            f"hint_chars={len(_inv_hint)}",
            flush=True,
        )

    # 2026-07-09 — bug-scope bias. When the task is a confidence-gated
    # BUG (scope_class from brain, threaded via discovery), reinforce a
    # minimal/targeted single-project fix so the model doesn't invent
    # secondary-project todos for feature/UI that already exists. Never
    # weakens Hard Rule 7b or the contract validator (see
    # _build_bug_scope_hint). No-op for every non-bug / low-confidence
    # task — prompt stays byte-for-byte unchanged.
    _bug_hint = _build_bug_scope_hint(discovery)
    if _bug_hint:
        user_prompt = _bug_hint + "\n\n" + user_prompt

    # 2026-07-09 — root-cause bias. When a bug-diagnosis pass already
    # LOCALIZED the defect (discovery_root_cause on the discovery dict),
    # frame the spec as the MINIMAL fix at that exact location — do NOT
    # re-investigate or broaden scope. Prepended LAST so it sits at the
    # very top of the prompt (the strongest signal the model sees).
    # Composes with the bug-scope hint above. No-op (prompt unchanged)
    # for every task without a confident localized root_cause.
    _rc_hint = _build_root_cause_hint(discovery)
    if _rc_hint:
        user_prompt = _rc_hint + "\n\n" + user_prompt
        print(f"[spec_gen] root_cause_hint injected sid={_sg_sid} hint_chars={len(_rc_hint)}", flush=True)
    from v2 import memory_wiring as _mw  # Phase 8: memory (tail) + PRIOR_ATTEMPTS (very top)
    user_prompt = __import__("v2.agents.scope_context", fromlist=["_"]).apply(_mw.apply_spec_gen_hints(user_prompt, _mw.with_memory(  # scope-context-phrases
        discovery, message=message, projects=enriched_projects, tenant_id=tenant_id,
        workspace_id=workspace_id, lang=user_language, sid=session_id), tenant_id=tenant_id, session_id=session_id), message)
    print(
        f"[spec_gen] prompt_built sid={_sg_sid} "
        f"prompt_chars={len(user_prompt or '')} "
        f"elapsed_s={_sg_time.monotonic()-_prompt_t0:.1f}",
        flush=True,
    )

    # Dedicated task_type so the generator bypasses the fleet-wide
    # SQ_MODEL_ANALYSIS env override (pinned to GLM-5.1 on prod — that
    # timed out at 45s on a real 5-project spec call, 2026-04-20
    # session 747d4d6e). All five plans in claude_runner._MODEL_PLANS
    # now define a "spec_generation" entry pointing at Sonnet 4.0
    # primary + GLM-5.1 fallback. Structured JSON only, no tools —
    # the Sonnet 4.5 tool-use hallucination from 2026-04-19 does NOT
    # apply here.
    # ── 2026-05-25 Phase 3: submit_spec tool (soft enforcement) ─────
    # When `SQ_SPEC_GEN_SUBMIT_TOOL` is on, offer `submit_spec` to the
    # model. If it calls the tool, captured args become the parsed
    # spec — skipping the brain's JSON-text parsing + our tolerance
    # regex. If it doesn't (model ignores the tool / older model /
    # flag off), the existing prose-JSON path runs unchanged.
    #
    # MVP wired ONLY into the PRIMARY call here. Validation-retry,
    # revise, dialogue-classifier paths (5 more sites in this file)
    # stay legacy — they'll be migrated phase-by-phase as canary
    # metrics validate this primary site.
    _spec_capture: dict = {}
    _spec_extra_tools = None
    try:
        from v2.tool_schemas import (  # noqa: PLC0415
            submit_spec_tool_enabled,
            submit_spec_tool_for_inventory,
        )
        from v2.validators.coverage_graph import inventory_ids  # noqa: PLC0415
        if submit_spec_tool_enabled():
            # todos[].covers restricted to THIS session's inventory ids (enum)
            _spec_extra_tools = [submit_spec_tool_for_inventory(inventory_ids(
                (discovery or {}).get("discovery_component_inventory")
                if isinstance(discovery, dict) else []))]
            print(
                f"[spec_gen] submit_spec tool ENABLED for "
                f"session={session_id[:14] if session_id else '?'}",
                flush=True,
            )
    except Exception as _sst_err:  # noqa: BLE001
        print(
            f"[spec_gen] submit_spec wiring skipped: "
            f"{type(_sst_err).__name__}: {str(_sst_err)[:160]}",
            flush=True,
        )

    _llm_t0 = _sg_time.monotonic()
    print(
        f"[spec_gen] llm_call_start sid={_sg_sid} model={_spec_model} "
        f"prompt_chars={len(user_prompt or '')} max_tokens={_spec_max_tokens}",
        flush=True,
    )
    # Phase 3 (2026-06-22): let a user 'cancel' interrupt the spec_gen
    # chain-walk BETWEEN models instead of waiting out every fallback.
    # walk_chain polls this between attempts; cancellation.check_cancelled
    # RAISES on a terminal session, so adapt it to a bool. No-op when there
    # is no session_id (eval / test callers).
    _spec_cancel_check = None
    if session_id:
        def _spec_cancel_check():  # noqa: E306
            from v2.cancellation import (  # noqa: PLC0415
                OperationCancelled,
                check_cancelled,
            )
            try:
                check_cancelled(session_id, why="spec_gen.chain_walk")
                return False
            except OperationCancelled:
                return True
            except Exception:
                return False
    try:
        result = _llm_structured_call(
            system_prompt=_spec_system_prompt(),
            user_prompt=user_prompt,
            task_type="spec_generation",
            max_tokens=_spec_max_tokens,
            tools=_spec_extra_tools,
            tool_call_capture=_spec_capture if _spec_extra_tools else None,
            cancel_check=_spec_cancel_check,
        )
    except BaseException as _llm_err:
        # Log and re-raise — never swallow. BaseException covers
        # asyncio.CancelledError (which derives from BaseException in
        # Python 3.8+), so we capture mid-call cancels too. Without
        # this, a cancel during the litellm call leaves zero trace.
        print(
            f"[spec_gen] llm_call_failed sid={_sg_sid} "
            f"elapsed_s={_sg_time.monotonic()-_llm_t0:.1f} "
            f"err={type(_llm_err).__name__}: {str(_llm_err)[:200]}",
            flush=True,
        )
        raise
    print(
        f"[spec_gen] llm_call_done sid={_sg_sid} "
        f"ok={bool(result.get('ok'))} "
        f"in_tokens={result.get('in_tokens', 0)} "
        f"out_tokens={result.get('out_tokens', 0)} "
        f"elapsed_s={_sg_time.monotonic()-_llm_t0:.1f} "
        f"total_elapsed_s={_sg_time.monotonic()-_sg_t0:.1f}",
        flush=True,
    )
    __import__("v2.prompt_capture", fromlist=["_"]).capture_spec_gen(system=_SYSTEM_PROMPT, user=user_prompt, result=result, tool_args=_spec_capture, message=message, session_id=session_id, tenant_id=tenant_id)  # prompt-capture

    # _llm_structured_call already parses the raw response into
    # result["parsed"]. But its parser is the brain's — it doesn't
    # know our schema. Re-parse raw with our tolerance regex for
    # belt-and-braces, then validate.
    parsed = result.get("parsed") or {}

    # If the model called submit_spec, the captured args ARE the parsed
    # spec — bypass the brain's parser AND our tolerance regex.
    # _validate_spec_json runs unchanged on the captured dict.
    if _spec_capture:
        from v2.tool_schemas import reconstruct_spec_json  # noqa: PLC0415
        parsed = reconstruct_spec_json(_spec_capture)
        # Bookkeeping so downstream logs + the result dict reflect
        # that we got structured output.
        result["raw"] = result.get("raw") or "[submit_spec tool call]"
        print(
            f"[spec_gen] submit_spec CAPTURED: intent_chars="
            f"{len(parsed.get('intent','') or '')} todos="
            f"{len(parsed.get('todos') or [])}",
            flush=True,
        )

    if not parsed and result.get("raw"):
        parsed = _parse_spec_json(result["raw"])

    if not parsed:
        result["ok"] = False
        result["parsed"] = _sentinel_spec(
            projects,
            intent=message[:200],
            error=result.get("error") or "empty or unparseable spec response",
        )
        _log_llm_result(
            result,
            kind="spec_generation",
            prompt_preview=message[:400],
            session_id=session_id,
            phone=phone,
            tenant_id=tenant_id,
            confidence_key="confidence",
        )
        return result

    # ── 2026-06-14: single-project snap BEFORE validation ───────────
    # Prevents the empty-plan / "specify which project" failures
    # (prod spec_62900c, spec_84422f): when discovery names exactly ONE
    # affected project, drop stray second-project tags the spec_gen LLM
    # sometimes adds, so a lone stray tag can't trip
    # `multi_project_requires_contracts` on genuinely single-project work.
    _snapped = _snap_single_project_todos(parsed, discovery)
    if _snapped:
        print(
            f"[spec_gen] single-project snap: dropped stray project tags "
            f"from {_snapped} todo(s) pre-validation "
            f"sid={(session_id or '')[:12]}",
            flush=True,
        )

    _spec_as_emitted = __import__("copy").deepcopy(parsed)   # the validator hardens in place (spec_recovery)
    ok, reason = _validate_spec_json(parsed, known_pids, scope_lock=_scope_lock)
    if not ok and _error_is_only_missing_contracts(reason):
        # ── Fast-path degrade (2026-08-04, prod session clar_785e0b3) ──────
        # The SOLE failure is `multi_project_requires_contracts`. Re-prompting
        # for it is near-useless: the model emits zero contracts because it
        # lacks the sibling's REAL routes, so the nudge just burns another slow
        # sonnet-5 chain-walk. Observed: the re-prompt ballooned the prompt
        # 12K→26K chars, drove 12 LLM calls, and the 900s wall-clock fired
        # BEFORE the existing post-re-prompt degrade below (~4690) could run →
        # a TOTAL spec-gen failure after ~15 min of customer silence. Skip the
        # re-prompt entirely: accept now, flag durably, and lean on the SAME
        # finalize cross-project enforce+repair net (+ the route_existence gate)
        # the post-re-prompt degrade already leans on. Contract enforcement is
        # PRESERVED — it moves to finalize, where it can be grounded against
        # producer_routes_for and repaired, instead of looping at spec-gen where
        # the model cannot satisfy it. (Founder Decision #0: 100% enforcement at
        # finalize, not a spec-gen timeout.)
        parsed["contracts_degraded"] = True
        result["contracts_degraded"] = True
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.spec_gen").warning(
            "spec_gen_degraded_no_contracts_fastpath",
            sid=(session_id or "")[:12], reason=reason[:120],
            detail="skipped the futile re-prompt; leaning on the finalize "
                   "cross-project enforce+repair net")
        ok, reason = True, ""
    if not ok:
        # A validation miss is OUR model mis-shaping the spec, not an unanswerable request:
        # deterministic repairs (cycle break / orphan demote), a corrective re-prompt WITH
        # the submit_spec tool, the I1 contracts degrade — v2/agents/spec_recovery.py.
        print(f"[spec_gen] validation failed ({reason[:140]}) — recovering", flush=True)
        from v2.agents import spec_recovery as _srec  # noqa: PLC0415
        parsed, _rej = _srec.recover_invalid_spec(
            parsed=parsed, reason=reason, result=result, user_prompt=user_prompt,
            validate=lambda _s: _validate_spec_json(_s, known_pids, scope_lock=_scope_lock),
            llm_call=lambda _up, _tools, _cap: _llm_structured_call(
                system_prompt=_spec_system_prompt(), user_prompt=_up, task_type="spec_generation",
                max_tokens=_spec_max_tokens, tools=_tools, tool_call_capture=_cap),
            parse_json=_parse_spec_json, only_missing_contracts=_error_is_only_missing_contracts,
            tools=_spec_extra_tools, session_id=session_id, raw=_spec_as_emitted, tenant_id=tenant_id)
        if _rej:
            print(f"[spec_gen] validation retry STILL invalid ({_rej[:120]}) — rejecting", flush=True)
            result["ok"] = False
            result["error"] = f"spec schema invalid: {_rej}"
            result["parsed"] = _sentinel_spec(
                projects, intent=parsed.get("intent") or message[:200], error=_rej)
            result["parsed"]["_reject"] = _srec.reject_decision(result)
            _log_llm_result(result, kind="spec_generation", prompt_preview=message[:400],
                            session_id=session_id, phone=phone, tenant_id=tenant_id,
                            confidence_key="confidence")
            return result

    # ── Phase 1 implicit-contract fallback (2026-06-04) ────────────────
    # The model WILL sometimes forget to emit contracts even when the
    # prompt requires them. Defensive fallback: if the spec has todos
    # across 2+ DIFFERENT edit-projects AND `contracts` is empty, the
    # pipeline doesn't have proof those todos are independent.
    #
    # Action: annotate the spec with `contracts_inferred="forced_serial"`.
    # Phase 2's DAG-aware execution treats this annotation as "serialize
    # all todos by order_idx" — slower but SAFE (the cross-host root
    # fix + ROI from parallel are preserved for the next spec; this one
    # ships correctly because nothing parallelizes without an explicit
    # contract). Customer-visible: a small "🛡️ extra-safe mode" badge on
    # the spec card (UI work for Phase 2.5; not blocking).
    try:
        edit_pids_per_todo: set[str] = set()
        for t in (parsed.get("todos") or []):
            for pid in _todo_edit_ids(t):   # todos are HARDENED here (data.edit_project_ids)
                if isinstance(pid, str) and pid:
                    edit_pids_per_todo.add(pid)
        if len(edit_pids_per_todo) >= 2 and not parsed.get("contracts"):
            parsed.setdefault("contracts", [])
            parsed["contracts_inferred"] = "forced_serial"
            print(
                f"[spec_gen] implicit-contract fallback: spec spans "
                f"{len(edit_pids_per_todo)} edit-projects but emitted 0 "
                f"contracts. Annotating contracts_inferred=forced_serial "
                f"— Phase 2 DAG resolver will serialize todos to preserve "
                f"correctness.",
                flush=True,
            )
    except Exception as _icf_err:  # noqa: BLE001
        print(
            f"[spec_gen] implicit-contract fallback crashed (non-fatal): "
            f"{type(_icf_err).__name__}: {str(_icf_err)[:160]}",
            flush=True,
        )

    # ── Unsolicited test-todo strip (founder rule 2026-05-18) ──
    # Hard backstop to the Section 8 prompt rule. Even with the prompt
    # updated, Sonnet/GLM sometimes auto-emit verification/test_update
    # todos for payment/auth/billing work. If the customer didn't use
    # a test verb (English/Arabic/Turkish), strip them silently — the
    # `done_when` on the surviving code_change todos covers the same
    # acceptance criteria.
    _stripped_n = _strip_unsolicited_test_todos(parsed, message, projects)
    if _stripped_n:
        print(
            f"[spec_gen] stripped {_stripped_n} unsolicited test todo(s) "
            f"(sid={session_id[:12]} — customer did not ask for tests)",
            flush=True,
        )

    # ── Non-actionable-spec gate ──
    # Spec generation only ever runs on a confirmed spec (brain decided
    # spec-vs-chat upstream — that is not this stage's call). So if the
    # LLM came back with zero todos, or scope/request_type in
    # {question, chat, unknown}, it punted — retry once forcing work.
    # If the retry ALSO punts, REJECT loudly: the customer is asked to
    # clarify, never silently handed "nothing to execute". This is the
    # deterministic floor — no keyword detection, just output shape.
    if _spec_is_nonactionable(parsed):
        print(
            f"[spec_gen] non-actionable spec: "
            f"scope={parsed.get('scope_hint')!r} "
            f"request_type={parsed.get('request_type')!r} "
            f"todos={len(parsed.get('todos') or [])} — forcing work retry",
            flush=True,
        )
        forced = _force_work_reprompt(user_prompt)
        retry_work = _llm_structured_call(
            system_prompt=_spec_system_prompt(),
            user_prompt=forced,
            task_type="spec_generation",
            max_tokens=_spec_max_tokens,
        )
        retry_work_parsed = retry_work.get("parsed") or {}
        if not retry_work_parsed and retry_work.get("raw"):
            retry_work_parsed = _parse_spec_json(retry_work["raw"])
        retry_work_ok, _ = (
            _validate_spec_json(retry_work_parsed, known_pids, scope_lock=_scope_lock)
            if retry_work_parsed else (False, "")
        )
        if (retry_work_ok and (retry_work_parsed.get("todos") or [])
                and not _spec_is_nonactionable(retry_work_parsed)):
            print(
                f"[spec_gen] force-work retry SUCCEEDED — "
                f"todos now {len(retry_work_parsed.get('todos') or [])}, "
                f"scope={retry_work_parsed.get('scope_hint')!r}",
                flush=True,
            )
            parsed = _restrip(retry_work_parsed, message, projects)
            result["in_tokens"] = int(result.get("in_tokens", 0) or 0) + int(retry_work.get("in_tokens", 0) or 0)
            result["out_tokens"] = int(result.get("out_tokens", 0) or 0) + int(retry_work.get("out_tokens", 0) or 0)
            result["latency_ms"] = int(result.get("latency_ms", 0) or 0) + int(retry_work.get("latency_ms", 0) or 0)
        else:
            # The retry also punted. Never ship "nothing to execute" —
            # reject so the orchestrator asks the customer to clarify.
            print(
                "[spec_gen] force-work retry still non-actionable "
                "— REJECTING spec so the customer is asked to clarify",
                flush=True,
            )
            result["ok"] = False
            result["error"] = "spec_request_no_todos"
            result["parsed"] = _sentinel_spec(
                projects,
                intent=parsed.get("intent") or message[:200],
                error="spec_request_no_todos",
            )
            _log_llm_result(
                result,
                kind="spec_generation",
                prompt_preview=message[:400],
                session_id=session_id,
                phone=phone,
                tenant_id=tenant_id,
                confidence_key="confidence",
            )
            return result

    # ── URL-coverage gate (Layer 3) ──
    # If the user pasted a URL whose hostname matches a project's
    # domain_urls, that project MUST appear in some todo's project_ids.
    # LLMs flip coins on admin-vs-portal without this check (2026-04-21
    # session: student-portal URL got routed to Admin Panel because
    # both could plausibly host "training activities"). One re-prompt
    # attempt with a corrective instruction; if it still fails, we
    # deterministically inject the missing project into the first
    # matching-topic todo so the user never sees the wrong routing.
    missing, matched_hosts = _audit_url_coverage(
        message, parsed, projects,
        tenant_id=tenant_id, workspace_id=workspace_id,
        scope_lock=_scope_lock,
    )
    if missing and matched_hosts:
        print(
            f"[spec_gen] URL-coverage miss on first pass: "
            f"hosts={matched_hosts} missing_pids={missing} — re-prompting",
            flush=True,
        )
        corrective = _coverage_reprompt(
            user_prompt=user_prompt,
            missing_project_ids=missing,
            matched_hosts=matched_hosts,
            projects=projects,
        )
        retry_result = _llm_structured_call(
            system_prompt=_spec_system_prompt(),
            user_prompt=corrective,
            task_type="spec_generation",
            max_tokens=_spec_max_tokens,
        )
        retry_parsed = retry_result.get("parsed") or {}
        if not retry_parsed and retry_result.get("raw"):
            retry_parsed = _parse_spec_json(retry_result["raw"])
        retry_ok, _ = _validate_spec_json(retry_parsed, known_pids, scope_lock=_scope_lock) if retry_parsed else (False, "")
        if retry_ok:
            missing_after, _ = _audit_url_coverage(
                message, retry_parsed, projects,
                tenant_id=tenant_id, workspace_id=workspace_id,
                scope_lock=_scope_lock,
            )
            if not missing_after:
                print(
                    "[spec_gen] URL-coverage re-prompt succeeded",
                    flush=True,
                )
                parsed = _restrip(retry_parsed, message, projects)
                result["raw"] = retry_result.get("raw") or result.get("raw")
            else:
                # Per alex fix-notes (2026-05-04): NEVER inject a
                # missing project into an arbitrary todo — that
                # routes work to the wrong place silently. After a
                # re-prompt that still fails, fail loud with a
                # sentinel so the orchestrator can ask the customer
                # to clarify which project the URL belongs to.
                print(
                    f"[spec_gen] URL-coverage re-prompt STILL missing "
                    f"{missing_after} — failing loud (no inject)",
                    flush=True,
                )
                result["ok"] = False
                result["error"] = "URL_PROJECT_COVERAGE_FAILED"
                result["parsed"] = _sentinel_spec(
                    projects,
                    intent=parsed.get("intent") or message[:200],
                    error=(
                        f"URL host{'s' if len(matched_hosts) > 1 else ''} "
                        f"{matched_hosts} map to project(s) {missing_after} "
                        "but no todo targets that project after a corrective "
                        "re-prompt. Refusing to inject a project into an "
                        "arbitrary todo — please clarify which project the "
                        "URL belongs to."
                    ),
                )
                return result
        else:
            # Same rule: invalid retry → fail loud, do NOT inject.
            print(
                "[spec_gen] URL-coverage re-prompt produced invalid spec — "
                "failing loud (no inject)",
                flush=True,
            )
            result["ok"] = False
            result["error"] = "URL_PROJECT_COVERAGE_FAILED"
            result["parsed"] = _sentinel_spec(
                projects,
                intent=parsed.get("intent") or message[:200],
                error=(
                    f"URL host{'s' if len(matched_hosts) > 1 else ''} "
                    f"{matched_hosts} map to project(s) {missing} but the "
                    "corrective re-prompt produced an invalid spec. Refusing "
                    "to inject a project into an arbitrary todo — please "
                    "clarify which project the URL belongs to."
                ),
            )
            return result

    # ── Cross-project routing audit (founder rule 2026-05-10) ───────
    # Live spec_3295332e889c48a7 ("video attendance lost on refresh")
    # routed both todos to Student Portal only — Backend v1 was needed
    # for state persistence but never assigned. URL-coverage didn't
    # fire (no URL in message); main system prompt didn't catch it.
    # This audit is the safety net. Gated by SQ_CROSS_PROJECT_AUDIT,
    # default OFF.
    if _cross_project_audit_enabled(tenant_id):
        cp_missing, cp_reason = _audit_cross_project_routing(
            message=message, parsed=parsed, projects=projects,
            scope_lock=_scope_lock,
        )
        if cp_missing:
            print(
                f"[spec_gen] cross-project audit: missing={cp_missing} "
                f"reason={cp_reason!r} — re-prompting once",
                flush=True,
            )
            cp_corrective = _cross_project_reprompt(
                user_prompt=user_prompt,
                missing_project_ids=cp_missing,
                reason=cp_reason,
                projects=projects,
            )
            cp_retry = _llm_structured_call(
                system_prompt=_spec_system_prompt(),
                user_prompt=cp_corrective,
                task_type="spec_generation",
                max_tokens=_spec_max_tokens,
            )
            cp_retry_parsed = cp_retry.get("parsed") or {}
            if not cp_retry_parsed and cp_retry.get("raw"):
                cp_retry_parsed = _parse_spec_json(cp_retry["raw"])
            # ── 2026-06-07 C6 fix — classify the retry-failure cause ──
            # Pre-fix every retry-failure shape funneled into one log
            # line ("cross-project re-prompt produced invalid spec —
            # shipping original (don't block)") with no way for
            # operators to tell whether the LLM stumbled (benign, ship)
            # or whether the retry was worse than the original (needs
            # investigation). The 4 distinct buckets, captured here:
            #
            #   A — empty/malformed: LLM emitted nothing parseable.
            #       Benign LLM hiccup; original spec is fine to ship.
            #   B — same-error: retry failed for the SAME validator
            #       reason as the original would have. Means the LLM
            #       can't satisfy the constraint at all; original is
            #       at least no worse.
            #   C — different-error: retry produced a NEW class of
            #       validation failure. The LLM made it worse, and
            #       the "shipping original" decision is the right
            #       defensive move — but operators need to see this.
            #   D — retry-valid-but-audit-still-fails: retry parsed
            #       cleanly + passed schema but didn't add the missing
            #       projects. The LLM understood the format but
            #       ignored the routing instruction.
            #
            # The original validator error is the seed for bucket
            # comparison; we capture it now since `_validate_spec_json`
            # was previously dropped on the floor at the `, _` ignore.
            cp_orig_ok, cp_orig_err = _validate_spec_json(parsed, known_pids, scope_lock=_scope_lock)
            cp_retry_ok, cp_retry_err = (
                _validate_spec_json(cp_retry_parsed, known_pids, scope_lock=_scope_lock)
                if cp_retry_parsed else (False, "")
            )
            if cp_retry_ok:
                # Re-audit; accept retry only if it added the projects.
                cp_missing_after, _ = _audit_cross_project_routing(
                    message=message, parsed=cp_retry_parsed, projects=projects,
                    scope_lock=_scope_lock,
                )
                if not cp_missing_after:
                    print(
                        "[spec_gen] cross-project re-prompt succeeded — "
                        "all relevant projects now routed",
                        flush=True,
                    )
                    parsed = _restrip(cp_retry_parsed, message, projects)
                    result["raw"] = cp_retry.get("raw") or result.get("raw")
                    result["in_tokens"] = int(result.get("in_tokens", 0) or 0) + int(cp_retry.get("in_tokens", 0) or 0)
                    result["out_tokens"] = int(result.get("out_tokens", 0) or 0) + int(cp_retry.get("out_tokens", 0) or 0)
                    result["latency_ms"] = int(result.get("latency_ms", 0) or 0) + int(cp_retry.get("latency_ms", 0) or 0)
                else:
                    # Bucket D — retry was valid JSON+schema but the LLM
                    # ignored the routing instruction. Worth a warning;
                    # ship original (strictly add-only / conservative).
                    print(
                        f"[spec_gen] WARN cross-project re-prompt bucket=D "
                        f"(retry_valid_audit_fails) still_missing={cp_missing_after} "
                        f"— shipping original spec (LLM understood the format "
                        f"but ignored the routing instruction; can revise)",
                        flush=True,
                    )
                    result["cross_project_retry_bucket"] = "retry_valid_audit_fails"
            else:
                # The retry FAILED validation. Three sub-cases:
                if not cp_retry_parsed:
                    # Bucket A — LLM emitted nothing parseable. Benign.
                    _bucket = "empty_or_malformed"
                    _level = "INFO"
                elif cp_orig_err and cp_retry_err and (
                    _retry_failure_same_class(cp_orig_err, cp_retry_err)
                ):
                    # Bucket B — same validator class. LLM can't satisfy
                    # the constraint. Original is at least no worse.
                    _bucket = "same_error_class"
                    _level = "INFO"
                else:
                    # Bucket C — NEW validation failure class. The LLM
                    # made it worse. Ops should know — promote to WARN.
                    _bucket = "different_error_class"
                    _level = "WARN"
                print(
                    f"[spec_gen] {_level} cross-project re-prompt bucket={_bucket} "
                    f"orig_err={(cp_orig_err or '<none>')[:120]!r} "
                    f"retry_err={(cp_retry_err or '<empty>')[:120]!r} "
                    f"— shipping original (don't block)",
                    flush=True,
                )
                result["cross_project_retry_bucket"] = _bucket

    # ── Confidence gate (founder rule 2026-05-17) ──
    # Specs with confidence < threshold (default 0.85) are guesses
    # being dressed up for customer approval. Live spec from today
    # ("Apple Pay + Stripe", 72% confidence, 3 projects, sprint scope)
    # made the founder yell "WTF stupidity" — they don't want low-conf
    # specs reaching customers. Retry once with a corrective prompt
    # that says: either raise confidence or ask a clarifying question.
    # Take whichever attempt has higher final confidence — never make
    # things worse by retrying.
    _conf_threshold = _confidence_threshold()
    try:
        _current_conf = float(parsed.get("confidence") or 0.0)
    except (TypeError, ValueError):
        _current_conf = 0.0

    if _current_conf < _conf_threshold:
        print(
            f"[spec_gen] confidence-gate triggered: "
            f"conf={_current_conf:.2f} < threshold={_conf_threshold:.2f} "
            f"(scope={parsed.get('scope_hint')!r}, "
            f"todos={len(parsed.get('todos') or [])}) — re-prompting once",
            flush=True,
        )
        _conf_corrective = _confidence_reprompt(
            user_prompt=user_prompt,
            current_conf=_current_conf,
            threshold=_conf_threshold,
            prev_parsed=parsed,
        )
        _conf_retry = _llm_structured_call(
            system_prompt=_spec_system_prompt(),
            user_prompt=_conf_corrective,
            task_type="spec_generation",
            max_tokens=_spec_max_tokens,
        )
        _conf_retry_parsed = _conf_retry.get("parsed") or {}
        if not _conf_retry_parsed and _conf_retry.get("raw"):
            _conf_retry_parsed = _parse_spec_json(_conf_retry["raw"])
        _conf_retry_ok, _ = (
            _validate_spec_json(_conf_retry_parsed, known_pids, scope_lock=_scope_lock)
            if _conf_retry_parsed else (False, "")
        )
        # Always account for retry cost regardless of which spec we end
        # up shipping — the LLM call happened, the customer pays for it.
        result["in_tokens"] = int(result.get("in_tokens", 0) or 0) + int(_conf_retry.get("in_tokens", 0) or 0)
        result["out_tokens"] = int(result.get("out_tokens", 0) or 0) + int(_conf_retry.get("out_tokens", 0) or 0)
        result["latency_ms"] = int(result.get("latency_ms", 0) or 0) + int(_conf_retry.get("latency_ms", 0) or 0)
        if _conf_retry_ok:
            try:
                _new_conf = float(_conf_retry_parsed.get("confidence") or 0.0)
            except (TypeError, ValueError):
                _new_conf = 0.0
            # Always use the retry's parsed if it improved (we have
            # something better to show OR reject on).
            if _new_conf > _current_conf:
                parsed = _restrip(_conf_retry_parsed, message, projects)
                result["raw"] = _conf_retry.get("raw") or result.get("raw")
                _final_conf = _new_conf
            else:
                _final_conf = _current_conf
            print(
                f"[spec_gen] confidence retry result "
                f"{_current_conf:.2f} → {_new_conf:.2f}",
                flush=True,
            )
        else:
            _final_conf = _current_conf
            print(
                "[spec_gen] confidence retry produced invalid spec — "
                "keeping original for confidence decision",
                flush=True,
            )

        # ── 2026-06-02 bug-report bypass ────────────────────────────
        # Per memory feedback_bug_reports_are_fixes: when the customer's
        # message has HTTP codes, URLs, JSON error bodies, or other
        # bug-report fingerprints, the intent IS work — the model
        # returning conf=0.00 means it couldn't ground to specific code
        # (usually because Atlas links for the workspace are missing
        # OR the bug is in a less-indexed corner). Asking the customer
        # to "clarify which feature/page/file" is wrong UX — they
        # already named the endpoint + status code + JSON body.
        #
        # Bypass the REJECT and ship the best-guess spec with a clear
        # `low_atlas_grounding` marker on `result`. The orchestrator
        # surfaces this to the customer as "I'm working with limited
        # grounding — please review" instead of asking them to repeat
        # what they already said. Live failure 2026-06-02
        # (spec_gen returned conf=0.00 on TUS "upload session expired"
        # bug report with URL, PATCH verb, JSON body, and even the
        # infra stack — Atlas had 0 calls links for ws_5e4967c364e7
        # before today's relink finished).
        _is_bug_report = _looks_like_bug_report(message)
        if _final_conf < _conf_threshold and _is_bug_report and (parsed.get("todos") or []):
            print(
                f"[spec_gen] confidence-gate BYPASS (bug-report shape) — "
                f"conf={_final_conf:.2f} but message has HTTP/URL/JSON "
                f"fingerprints + spec produced "
                f"{len(parsed.get('todos') or [])} todos. Shipping with "
                f"low_atlas_grounding marker instead of REJECT.",
                flush=True,
            )
            result["ok"] = True
            # The bypass ships a spec too (2026-09-06 audit): it gets the SAME
            # label scrub + endpoint grounding as the normal ok path below.
            _sanitize_customer_labels(parsed)
            _derive_coverage_from_covers(parsed, discovery)
            _ground_contracts(parsed, tenant_id, workspace_id)
            result["parsed"] = parsed
            result["low_atlas_grounding"] = True
            _log_llm_result(result, kind="spec_generation", prompt_preview=message[:400],
                            session_id=session_id, phone=phone, tenant_id=tenant_id,
                            confidence_key="confidence")
            return result

        # STRICT gate (founder rule 2026-05-17): if after retry the spec
        # STILL doesn't clear the threshold, REJECT. The customer must
        # never see a sub-threshold spec dressed up for approval. The
        # corrective prompt told the LLM to put a clarifying question in
        # `reasoning` for exactly this case — surface that to the
        # orchestrator via a sentinel so the customer is asked to
        # clarify instead of approving a guess.
        if _final_conf < _conf_threshold:
            _q = (parsed.get("reasoning") or "").strip()
            _missing = parsed.get("missing") or parsed.get("unknowns") or []
            print(
                f"[spec_gen] confidence-gate REJECT — "
                f"final={_final_conf:.2f} < threshold={_conf_threshold:.2f} "
                f"after retry. Rejecting spec; orchestrator will ask "
                f"customer to clarify. reasoning_len={len(_q)} "
                f"missing={len(_missing) if isinstance(_missing, list) else 0}",
                flush=True,
            )
            result["ok"] = False
            result["error"] = "low_confidence_after_retry"
            result["parsed"] = _sentinel_spec(
                projects,
                intent=parsed.get("intent") or message[:200],
                error=(
                    _q if _q else
                    "Spec confidence too low — the request needs more "
                    "specifics (which feature/page/file is affected?) "
                    "to plan reliably."
                ),
            )
            _log_llm_result(
                result,
                kind="spec_generation",
                prompt_preview=message[:400],
                session_id=session_id,
                phone=phone,
                tenant_id=tenant_id,
                confidence_key="confidence",
            )
            return result

    # ── 2026-06-05 Phase 8 contracts soft re-prompt (was a strict gate,
    # downgraded 2026-06-06 after the spec_7b01b8d5 false-positive) ──
    #
    # Original intent: every multi-project spec MUST emit a contracts
    # array so the cross-todo AST verifier (v2/contracts/) has something
    # to enforce. Found 0/5 multi-project specs had contracts in the
    # 2026-06-04 24h window, so I shipped a soft re-prompt + STRICT
    # reject gate to force the issue.
    #
    # Two days in, the strict reject fired on spec_7b01b8d5 — Arabic
    # feature request "replace Q&A with discussions" touching backend
    # + frontend with no explicit endpoint names. The customer wasn't
    # asked to write contracts (they shouldn't have to!); the model
    # honestly couldn't enumerate endpoints because the message defines
    # behavior, not wire shape. This is the dominant pattern for
    # customer feature requests in plain language. The strict reject
    # was wrong UX — the customer got a technical "name the endpoint"
    # prompt for a normal feature request.
    #
    # Correct behavior:
    #   * KEEP the soft re-prompt — it's cheap and works when the
    #     model can in fact emit contracts after a nudge.
    #   * REMOVE the strict reject — multi-project + no contracts is
    #     NOT a failure mode. The Phase 7 planner stage already has
    #     contract-injection logic (spec_pipeline.py:2097) that surfaces
    #     contracts to the planner if present; absence is a no-op,
    #     not a blocker.
    #   * FLAG `result["contracts_missing_multi_project"] = True` on
    #     the result so the planner can be MORE careful for cross-todo
    #     work, and the benchmark page can track the % of multi-project
    #     specs that ship without contracts (telemetry signal, not gate).
    #
    # Net effect: contracts ENRICH multi-project specs when the model
    # can produce them, and don't block when the model can't.
    if _multi_project_needs_contracts(parsed) and not parsed.get("contracts_degraded"):
        _spec_contracts = parsed.get("contracts") or []
        if not _http_contracts(_spec_contracts):   # a derived shared_dto is not a contract (2026-09-06)
            _edit_pids = _spec_distinct_edit_projects(parsed)
            print(
                f"[spec_gen] contracts-gate triggered: multi-project spec "
                f"({len(_edit_pids)} projects: {', '.join(_edit_pids)}) "
                f"shipped EMPTY contracts — re-prompting once (soft)",
                flush=True,
            )
            _ct_corrective = _contracts_reprompt(
                user_prompt=user_prompt,
                prev_parsed=parsed,
                edit_pids=_edit_pids,
            )
            _ct_retry = _llm_structured_call(
                system_prompt=_spec_system_prompt(),
                user_prompt=_ct_corrective,
                task_type="spec_generation",
                max_tokens=_spec_max_tokens,
            )
            _ct_retry_parsed = _ct_retry.get("parsed") or {}
            if not _ct_retry_parsed and _ct_retry.get("raw"):
                _ct_retry_parsed = _parse_spec_json(_ct_retry["raw"])
            _ct_retry_ok, _ = (
                _validate_spec_json(_ct_retry_parsed, known_pids, scope_lock=_scope_lock)
                if _ct_retry_parsed else (False, "")
            )
            # Always roll cost in (LLM call happened either way).
            result["in_tokens"] = int(result.get("in_tokens", 0) or 0) + int(_ct_retry.get("in_tokens", 0) or 0)
            result["out_tokens"] = int(result.get("out_tokens", 0) or 0) + int(_ct_retry.get("out_tokens", 0) or 0)
            result["latency_ms"] = int(result.get("latency_ms", 0) or 0) + int(_ct_retry.get("latency_ms", 0) or 0)
            if _ct_retry_ok:
                _retry_contracts = (_ct_retry_parsed.get("contracts") or [])
                if _retry_contracts:
                    parsed = _restrip(_ct_retry_parsed, message, projects)
                    result["raw"] = _ct_retry.get("raw") or result.get("raw")
                    print(
                        f"[spec_gen] contracts retry produced "
                        f"{len(_retry_contracts)} contract(s) — accepting",
                        flush=True,
                    )
                else:
                    print(
                        "[spec_gen] contracts retry STILL empty — failing "
                        "spec_gen result so the outer chain walks to the "
                        "next planning model (Sonnet reliably emits "
                        "contracts when discovery context is clear).",
                        flush=True,
                    )
                    # 2026-06-06 (C): instead of shipping empty contracts,
                    # mark the result not-ok with a chain-walk-friendly
                    # error code. The brain's parse_failure gate treats
                    # this as recoverable_with_chain=True and walks to
                    # the next planning model. Same shape as the
                    # confidence-gate REJECT path — orchestrator handles
                    # both identically.
                    parsed = _ct_retry_parsed
                    result["raw"] = _ct_retry.get("raw") or result.get("raw")
                    result["ok"] = False
                    result["error"] = (
                        "multi_project_requires_contracts: model emitted "
                        f"a {len(_edit_pids)}-project spec with empty "
                        "contracts after soft re-prompt. Chain-walk to "
                        "the next model in stage_model_config; if every "
                        "model fails, surface as needs_clarification."
                    )
                    result["parsed"] = parsed
                    _log_llm_result(
                        result,
                        kind="spec_generation",
                        prompt_preview=message[:400],
                        session_id=session_id,
                        phone=phone,
                        tenant_id=tenant_id,
                        confidence_key="confidence",
                    )
                    return result
            else:
                print(
                    "[spec_gen] contracts retry produced invalid spec — "
                    "failing spec_gen so the outer chain walks",
                    flush=True,
                )
                result["ok"] = False
                result["error"] = (
                    "multi_project_requires_contracts: corrective "
                    "re-prompt did not yield a parseable spec. "
                    "Chain-walk to next model."
                )
                result["parsed"] = parsed
                _log_llm_result(
                    result,
                    kind="spec_generation",
                    prompt_preview=message[:400],
                    session_id=session_id,
                    phone=phone,
                    tenant_id=tenant_id,
                    confidence_key="confidence",
                )
                return result

            # Telemetry flag for the benchmark page + planner stage —
            # NOT a gate. Lets the contract_fire_rate metric track
            # WHICH multi-project specs lacked contracts, and lets
            # the planner stage know to be extra careful about
            # cross-todo HTTP boundaries. If we got here, contracts
            # ARE populated; flag is for parity with the older soft
            # path and stays False.
            if not (parsed.get("contracts") or []):
                result["contracts_missing_multi_project"] = True

    result["ok"] = True
    # Contract GROUNDING (shadow unless contract-ground apply): resolve
    # every http_api contract endpoint from real atlas code (producer routes
    # + consumer calls), spec-sovereign on create/rename, before persist.
    _sanitize_customer_labels(parsed); __import__("v2.report_first", fromlist=["_"]).apply(parsed, message, tenant_id)  # + report-first
    __import__("v2.agents.diagnosis.entry_trace", fromlist=["_"]).post_parse(parsed, discovery, _derive_coverage_from_covers, message, tenant_id)  # + caller-gap guard
    _ground_contracts(parsed, tenant_id, workspace_id)
    result["parsed"] = parsed
    _log_llm_result(
        result,
        kind="spec_generation",
        prompt_preview=message[:400],
        session_id=session_id,
        phone=phone,
        tenant_id=tenant_id,
        confidence_key="confidence",
    )
    return result


def _inject_missing_projects(
    spec: dict,
    missing_project_ids: list[str],
    projects: list[dict],
) -> None:
    """Last-resort fix when the LLM keeps missing a URL-resolved
    project after a re-prompt. For each missing project_id:

    1. If ANY existing todo mentions a keyword from the missing
       project's name, add the project to that todo's project_ids.
    2. Otherwise append a fresh todo whose sole target is the missing
       project, with a description that tells the analyzer to trace
       the URL.

    Also flips per_project_analysis[pid].affects = True for the
    missing project so the user-facing summary reflects reality.
    Mutates `spec` in place.
    """
    if not missing_project_ids:
        return

    id_to_name = {p.get("id", ""): p.get("name", p.get("id", ""))
                  for p in (projects or [])}
    todos = spec.setdefault("todos", [])
    ppa = spec.setdefault("per_project_analysis", {})

    for pid in missing_project_ids:
        pname = id_to_name.get(pid, pid)
        placed = False
        for todo in todos:
            pids = todo.get("project_ids") or []
            if pid not in pids:
                pids.append(pid)
                todo["project_ids"] = pids
            placed = True
            break
        if not placed:
            todos.append({
                "description": (
                    f"Trace the URL the user pasted into *{pname}* "
                    f"and apply the needed change there."
                ),
                "acceptance": (
                    f"The fix is live at the URL's path in *{pname}*."
                ),
                "project_ids": [pid],
            })
        # Mark affects=True so the per-project analysis isn't a lie.
        if pid in ppa and isinstance(ppa[pid], dict):
            ppa[pid]["affects"] = True
            if not (ppa[pid].get("why") or "").strip():
                ppa[pid]["why"] = (
                    "User-pasted URL resolves to this project's domain."
                )


def _sentinel_spec(projects: list[dict], intent: str, error: str) -> dict:
    """Empty-but-valid spec used when the LLM call fails or produces
    garbage. Persisted to the specs table so operators can see the
    failure instead of losing the session silently.

    The `error` field (NEW 2026-05-23) carries the human-friendly
    reason verbatim, with no "spec generation failed: " prefix. The
    spec_orchestrator's failure path reads `parsed.error` first
    (see spec_orchestrator.py:1638) — pre-fix the orchestrator was
    looking for an `error` key the sentinel never wrote, so the
    actionable reason was lost and the customer always got the
    generic "couldn't analyze" copy. Writing both `error` (clean
    text for the customer) and `reasoning` (prefixed text for ops
    logs) keeps both consumers happy.
    """
    return {
        "intent": intent or "(spec generation failed)",
        "per_project_analysis": {
            (p.get("id") or ""): {"affects": False, "why": "spec gen failed", "summary": ""}
            for p in (projects or []) if p.get("id")
        },
        "todos": [],
        "acceptance_criteria": [],
        "scope_hint": "unknown",
        "confidence": 0.0,
        "error": (error or "").strip()[:600],
        "reasoning": f"spec generation failed: {error[:200]}",
    }


__all__ = [
    "generate_spec",
    "_parse_spec_json",
    "_validate_spec_json",
    "_sentinel_spec",
]


_AR_LANG_LINE = "If the customer wrote in Arabic, write in Arabic. English in → English out."


def _spec_system_prompt() -> str:
    """_SYSTEM_PROMPT + the product-text register rule:
    a UI label / product string quoted in the spec is Modern Standard Arabic, even from a dialect request."""
    from v2 import product_register as _preg  # noqa: PLC0415
    base = _preg.with_rule(_SYSTEM_PROMPT, _AR_LANG_LINE, _preg.SPEC_RULE)   # with_rule never raises
    try:   # spec-data-grounding (sq-advisor-root): data grounding / reuse / security-copy rules
        from v2 import spec_review_rules as _rr  # noqa: PLC0415
        return base + "\n\n" + _rr.GROUNDING_RULE
    except Exception as e:  # noqa: BLE001
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.spec_gen").debug("spec_gen.grounding_rule_failed", error=type(e).__name__)
    return base
