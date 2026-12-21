# SquadCode Build Strategy

**Author:** Claude (Opus 4.7, 1M ctx) + Alex Example
**Date:** 2026-05-18
**Status:** Phase 0 shipped; Phases 1–7 pending design review

## TL;DR

> *"Build is not one thing. It should be: validate todo cheaply, validate integrated layer moderately, validate final result fully."*

SquadCode currently builds the wrong granularity at the wrong time:

- **Today:** L-heavy mode runs ONE full build per project at finalize. Risk: any failure poisons the whole spec; no early signal; one heavy Angular build can OOM the whole pipeline.
- **Earlier (deprecated):** per-todo full build. 10 todos × 10 min = 100 min per spec. Forbidden by founder rule [feedback_build_per_project_not_per_todo].

Neither extreme is right. The proper model is **dependency-aware execution + tiered validation + checkpoint integration + atomic per-todo units**.

This doc captures the consensus architecture from the 2026-05-18 design discussion (expert recommendation + Claude pushback synthesis).

---

## Core concepts (3)

### 1. Dependency-aware execution (DAG, not list)

A spec with 10 todos isn't a serial chain. It's a graph:

```
Todo 1: backend DTO
Todo 2: API endpoint (depends_on: 1)
Todo 3: Angular service  (depends_on: 2)
Todo 4: UI component     (depends_on: 3)
Todo 5: translations     (depends_on: nothing)
Todo 6: tests            (depends_on: 4)
Todo 7: navbar refactor  (depends_on: nothing)
Todo 8: footer bugfix    (depends_on: nothing)
Todo 9: docs             (depends_on: nothing)
Todo 10: cleanup         (depends_on: all)
```

Execution layers via topological sort:

| Layer | Runs in parallel | Why |
|---|---|---|
| L1 | Todo 1, 5, 7, 8, 9 | Independent — no deps |
| L2 | Todo 2 | Waits for Todo 1 |
| L3 | Todo 3 | Waits for Todo 2 |
| L4 | Todo 4 | Waits for Todo 3 |
| L5 | Todo 6 | Waits for Todo 4 |
| L6 | Todo 10 | Waits for everything |

Wall-time = max chain depth × per-todo time, not Σ all todos.

**Source of dependencies (Claude pushback on expert):**
- **Primary:** LLM-emitted `depends_on_todos: [todo_ids]` in spec_generator output. Today's spec_gen already emits structured schema reliably (verified by founder 2026-05-18).
- **Verification + fallback:** post-execution file-touch overlap. After todo N runs, we know exactly which files it changed. If todo M's `edit_project_ids` contains files todo N modified, treat M as depending on N regardless of what the LLM said.
- **Disagreement handling:** log it, trust file evidence, audit prompt drift later.

### 2. Atomic per-todo work units

Each todo produces **one branch + one commit** in the persistent workspace:

```
main (origin)
  └─ squadcode/<spec-ref>            integration branch (gets the final PR)
       └─ todo-1                     branched off integration, commits, merged back
       └─ todo-2 (branched off integration after todo-1 merged)
       └─ ...
```

**Why branches, not raw commits (Claude pushback on expert):**
- Expert's `git revert` model: works clean when later todos don't touch reverted files. Fails 50%+ of the time on multi-todo same-project specs.
- Per-todo branches: integration is `git merge --ff` or `git merge --no-ff`. Rollback is "don't merge that branch." No conflict explosion.

**Customer-facing view:**
- Only the integration branch (`squadcode/<spec-ref>`) gets pushed to GitHub.
- Customer sees ONE PR with N commits, not N branches.
- Per-todo branches are local-only (in `/workspaces/spec_pool/<spec>/<project>/`).

**Workspace-loss safety net:** after each successful todo merge, fast-forward push the integration branch to GitHub (head-only). If EBS dies, re-cloning the spec branch restores all merged-todo state.

### 3. Tiered validation (4 levels, conceptually; 2 execution channels)

| Tier | When | Where |
|---|---|---|
| **L0 — no build** | docs, comments, config-only changes | nowhere — skipped entirely |
| **L1 — file-level check** | every code-touching todo | builder service (in-container, no CodeBuild) — `tsc --noEmit` / `ruff` / `dotnet build --no-restore` |
| **L2 — affected module** | per layer, when an entire dep chain integrates | CodeBuild — only the projects whose files actually changed in this layer |
| **L3 — full integration** | per policy trigger + final stage | CodeBuild — every touched project |

**Expert had 4 logical tiers; Claude pushback: collapse L1+L2 into one execution channel.** They share the same `node_modules` / `~/.dotnet` setup; only the command differs. Cheap when same builder container, single setup cost.

**Policy table — when L3 (full build) fires:**

- ANY of these triggers L3:
  - auth code changed (`auth/**`, `**/Auth*.cs`, middleware)
  - routing changed (`router.go`, `routes/*`, `app-routing.module.ts`)
  - API contract changed (DTO/schema/`*.proto`/openapi.yaml)
  - shared model changed (`shared/`, `lib/`, cross-project imports)
  - package/dependency changed (`package.json`, `*.csproj`, `requirements.txt`, `go.mod`)
  - database migration changed (`migrations/`, `**/*Migration*.cs`)
  - build config changed (`Dockerfile`, `nx.json`, `angular.json`, `*.sln`)
  - more than 20 files changed in this layer
  - more than 5 todos integrated since last L3
  - final stage reached
- ELSE: L2 affected-module only

**Detection: file-path pattern match, NOT LLM call.** Latency-free, deterministic, easy to test.

---

## State machines (lean)

**Claude pushback on expert:** the expert's 14 todo states + 7 spec states are state explosion. Ship lean:

### Todo states (7)
```
PENDING       waiting for dependencies / layer activation
RUNNING       analyzer + planner + executor in flight
VALIDATED     L1 cheap check passed
INTEGRATED    merged into integration branch
FAILED        terminal — couldn't produce a valid patch
ROLLED_BACK   was integrated then layer build failed → branch un-merged
DONE          all todos in spec are integrated + final L3 green
```

Sub-state detail (e.g. "waiting for L1 result" vs "running executor") lives in a `phase` JSONB column, not as separate states. Promotes to a real state only if operations needs surface it.

### Spec states (5)
```
PLANNED              DAG built, awaiting customer approval
EXECUTING            at least one layer in flight
INTEGRATION_FAILED   L3 build failed AND failure isolation couldn't recover
DONE                 final L3 green + PR opened
FAILED               unrecoverable (cascade-abort, dependency unavailable, etc.)
```

`PARTIALLY_INTEGRATED` and `BUILD_FAILED` from the expert plan are observable via `spec.last_green_layer` + `spec.last_failed_layer` columns, not separate states.

---

## Failure isolation

When an L2 or L3 build fails:

1. Identify failing layer (the one whose merge produced the broken commit range).
2. Run failure-isolation bisect: re-merge each todo branch in the failing layer one at a time, run L1/L2 after each. The first todo whose addition turns the build red is the culprit.
3. Un-merge the culprit's branch (`git reset --hard <pre-merge-sha>`).
4. Mark culprit todo `ROLLED_BACK`.
5. Send culprit back to executor with the build error as feedback (auto-retry via existing retry mechanism).
6. Other todos in the failed layer stay integrated.

**Worst case:** bisect runs N builds where N = todos in the failing layer. For typical layers (1-3 todos), that's 1-3 builds. Bounded.

---

## Phase plan + estimates

| Phase | Deliverable | Code touch | Est | Status |
|---|---|---|---|---|
| **0** | LOCAL_CUSTOM_CACHE on CodeBuild projects + migration helper for existing projects | `integrations/codebuild.py`, new admin endpoint | 0.5 day | **SHIPPED 2026-05-18** |
| **1** | Atomic per-todo branches (named `todo-<idx>` off the integration branch, merged back on success) | `claude_runner.run_claude_code`, `_run_one_todo_full_pipeline_v2` | 2-3 days | not started |
| **2** | L1 cheap validation per todo via builder service. Failure feeds existing auto-retry. | `services/builder/runner.py` + new tier in `_run_one_todo_full_pipeline_v2` | 3-5 days | not started |
| **3** | `depends_on_todos` + `touches_files_glob` + `risk_class` emission in spec_generator. Pure metadata — no execution change. | `v2/agents/spec_generator.py` system prompt + validator | 3-5 days | not started |
| **4** | DAG-aware execution driver: topo-sort + per-layer `asyncio.gather`. Includes post-execution dep verification (Phase 3 + file-touch overlap). | new `v2/orchestration/spec_pipeline_v3.py` (parallel to v2) | 2 weeks | not started |
| **5** | L2 affected-module build at layer boundaries. Project routing from `touches_files_glob`. | `_lheavy_run_preflight` callsite + new `_layer_checkpoint_build` | 1 week | not started |
| **6** | Full-build policy table + detector. | new `v2/build_policy.py` module | 3 days | not started |
| **7** | Failure-isolation bisect + per-todo branch un-merge + ROLLED_BACK state. | new `v2/failure_isolation.py` + state machine migration | 2 weeks | not started |

**Total: 6-8 weeks for full architecture. Phases 0-3 (1-2 weeks) deliver ~80% of the value.**

---

## Key decisions captured

| Question | Expert position | Claude pushback | Synthesis |
|---|---|---|---|
| How are dependencies known? | LLM emits `depends_on_todos` | Derive from post-execution file-touch | LLM primary + file-touch verification & fallback |
| How is failure isolated? | `git revert` failing todo | Per-todo branches, un-merge | **Per-todo branches** (avoid revert conflicts) |
| How many todo states? | 14 | 7 | **7 + JSONB phase column** for sub-state |
| How many spec states? | 7 | 5 | **5 + last_green_layer/last_failed_layer columns** |
| L1 vs L2 separate? | Yes (4 tiers) | Collapse into one builder call | **2 execution channels** (cheap-in-builder, full-via-CodeBuild) — logical tiers preserved |
| What about caching? | (not addressed) | LOCAL_CUSTOM_CACHE | **Shipped in Phase 0** |
| Customer git visibility? | per-todo commits → maybe per-todo PRs? | Local branches, one final PR | **One PR on `squadcode/<spec-ref>` branch with N commits** |

---

## Open questions (decide before Phase 4)

1. **Worktree-per-todo or branch-per-todo?** Branches in one workspace are simpler. Worktrees enable true parallel execution within a project. Decision: start with branches; add worktrees in a later phase if parallel-within-project becomes a bottleneck.

2. **Failure-isolation bisect cost.** Worst case for a 5-todo layer where todos 1, 3, 5 break: 5 builds. For a 10-todo layer all breaking: 10 builds. Bound this with `max_isolation_builds = 5` env var; if budget exhausted, fail the whole layer.

3. **L0 detection.** Who decides a todo is doc-only? Post-execution `files_changed` regex match (`*.md`, `*.txt`, comment-only diffs). Need a deterministic classifier — can't trust LLM here.

4. **Cross-project layer**? If layer N has todos A (backend) + B (frontend), they're parallel. But the L2 affected-module build runs ONE build per project. Today's parallel-finalize (1620d02) handles this. No change needed.

5. **Resume semantics after recovery sweep.** If a spec is in EXECUTING and a layer is half-complete when the container dies, recovery resumes from the LAYER boundary, not the todo. Needs `spec.last_green_layer` to be persisted atomically with the layer's checkpoint build.

---

## Migration / backward compat

- Phases 1, 2, 3 are additive — they extend existing v2 pipeline without breaking it.
- Phase 4 forks a `spec_pipeline_v3.py` next to v2. Run v3 behind a per-tenant feature flag during canary.
- Phase 7 introduces new states. DB migration `048_todo_state_machine.py` adds columns; existing rows back-fill from current state.

---

## Non-goals

- **Test execution.** Per `feedback_preflight_build_only`: preflight runs ONLY the build, never tests. Tests are GitHub CI's job. This doc inherits that rule.
- **JS-rendered preview validation.** That's screenshot_tool's job, not the build pipeline's.
- **Build-output caching across SPECS.** Within-spec via LOCAL_CUSTOM_CACHE only. Cross-spec caching is Phase 4+ territory if/when needed.

---

## References

- `feedback_build_per_project_not_per_todo` — founder rule that motivated this whole doc
- `feedback_codebuild_compute_override` — per-project compute sizing
- `feedback_preflight_build_only` — no tests in preflight
- `project_build_strategy_expert.md` — original expert recommendation (Claude memory)
- `project_build_strategy_my_recommendation.md` — Claude's pre-synthesis recommendation (kept for comparison)
- `services/agent/v2/orchestration/spec_pipeline_v2.py` — current per-todo serial pipeline (will become v3 incrementally)
