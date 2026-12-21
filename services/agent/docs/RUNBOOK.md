# SquadCode Operator Runbook — Brain + Entities

Last verified: 2026-04-15.

This doc is for on-call operators. It covers the LLM-driven routing
("brain") layer shipped in PR-1..PR-6 and the 5-level work-tracking
entity hierarchy shipped in migrations 021/022. For architectural
background read `.claude/CLAUDE.md`; this
document is strictly operational.

---

## 1. Brain layer — what it is

The brain is a thin LLM-routed decision layer that sits in front of
the V1/V2 session orchestrators. Every inbound message passes through
one `brain.decide()` call which returns a structured JSON verdict:

- is this a follow-up to an existing session, or a new request
- which project(s) does the request touch
- which V1/V2 engine should handle it
- refusal detection (greetings, off-topic chat, abuse)

The brain replaces the hand-written regex-based classifier that lived
in [v2/orchestration/message_classifier.py](../v2/orchestration/message_classifier.py).
Regex fallbacks still exist, but are only used when brain routing is
OFF or the brain call fails completely.

Code:
- [v2/brain.py](../v2/brain.py) — `decide()`, `classify()`, logging
- [v2/brain_config.py](../v2/brain_config.py) — all tunables, env-var-backed
- [v2/orchestration/brain_routing.py](../v2/orchestration/brain_routing.py) — wires decide into the session orchestrators
- [v2/gates.py](../v2/gates.py) — GATE 1/2/3 validators that use `classify()`

---

## 2. Feature flag — on, off, allowlist

Brain routing is controlled by `BRAIN_ROUTING` (see
[v2/brain.py](../v2/brain.py#L689) `brain_routing_enabled_for`).

Precedence (first match wins):

| Setting                                                 | Behavior                              |
| ------------------------------------------------------- | ------------------------------------- |
| `BRAIN_ROUTING=true`                                    | ON for every phone                    |
| `BRAIN_ROUTING=false`                                   | OFF for every phone                   |
| unset + `BRAIN_ROUTING_PHONES=+1234,+5678` env          | ON only for the listed phones         |
| unset + `/app/.brain_routing_phones` file exists        | ON only for phones listed in the file |
| nothing set                                             | OFF (default)                         |

Production runs `BRAIN_ROUTING=true` (committed in
`.ebextensions/05-brain.config`,
applied on every EB deploy).

### Kill-switch (fastest first)

1. **Hot-patch one instance** (seconds, no deploy):
   ```
   ssh ec2-user@<instance>
   sudo -u webapp bash -c 'echo "BRAIN_ROUTING=false" >> /var/app/current/.env'
   sudo supervisorctl restart agent
   ```
2. **Flip all instances** (1-2 min via EB console):
   - Configuration → Updates, monitoring, and logging → Environment properties
   - Set `BRAIN_ROUTING=false`
   - Apply — EB does a rolling restart

3. **Permanent revert** (commit):
   - Edit `.ebextensions/05-brain.config`,
     change `BRAIN_ROUTING: "true"` to `"false"`, push, CI deploys.

Any of these three falls back to the legacy regex classifier. No
user-visible breakage — classifications will just be worse.

---

## 3. Model tiers — what runs where

All brain/gate calls route through `claude_runner._get_litellm_model(task_type)`
(see [claude_runner.py:293](../claude_runner.py#L293)). The active plan is
controlled by the `MODEL_PLAN` env var (`bedrock` is production default).

| task_type    | Primary             | Fallback 1   | Fallback 2             | Used by                      |
| ------------ | ------------------- | ------------ | ---------------------- | ---------------------------- |
| `routing`    | openai/glm-5-turbo  | glm-4.6      | glm-4.7-flashx         | `brain.decide()`             |
| `validation` | openai/glm-5-turbo  | glm-4.6      | glm-4.7-flashx         | `classify()`, gates 1/2/3    |
| `escalation` | openai/glm-5-turbo  | glm-5.1      | glm-4.6                | low-confidence retries       |
| `analysis`   | openai/glm-4.7      | glm-4.6      | bedrock sonnet         | unified analyzer             |
| `metadata`   | bedrock nova-lite   | glm-4.6      | —                      | compaction, short classifies |

FlashX is NOT the primary for routing/validation as of 2026-04-15.
See the block comment at [claude_runner.py:206-223](../claude_runner.py#L206-L223)
for why (per-account QPS throttling on Z.ai's cheap tier; 4/5 cold-cache
calls timed out in forensics). If you want to re-probe, swap the entries
in `_MODEL_PLANS["bedrock"]["routing"]`, deploy, and watch
`llm_decisions.latency_ms` for a day.

### Tuning knobs

All live in [v2/brain_config.py](../v2/brain_config.py) and are env-var
backed. Set them in EB → Environment properties or `/var/app/current/.env`.

| Env var                          | Default | Meaning                                                  |
| -------------------------------- | ------- | -------------------------------------------------------- |
| brain-timeout | 45s | Hard wall-clock cap on any single LLM call |
| brain-num-retries | 0 | litellm native retries — leave at 0 |
| brain-max-tokens | 400 | Output token cap for classifiers |
| brain-escalation-threshold | 0.6 | Below this confidence → escalate to `escalation` tier |
| brain-hint-accept-floor | 0.5 | Below this → ignore brain hint, use legacy classifier |
| `SQ_GATE_PICK_REPO_FLOOR`        | 0.6     | Below this → run on ALL repos instead of LLM pick        |
| `SQ_GATE_NO_CHANGES_FLOOR`       | 0.6     | Below this → assume project needs changes (fail open)    |
| `SQ_GATE_CROSS_PROJECT_FLOOR`    | 0.6     | Below this → fall back to input order, skip fail-stop    |
| brain-message-max-chars | 1500 | Truncate message before sending to brain |
| `SQ_BRAIN_HISTORY_WINDOW_MINUTES`| 60      | How far back to look for a follow-up match               |

---

## 4. Audit trail — llm_decisions

Every brain/gate call writes one row to the `llm_decisions` table
(schema in [db.py:805](../db.py#L805)), regardless of outcome —
success, failure, escalated.

Useful queries during an incident:

```sql
-- last 50 brain calls on a specific phone
SELECT created_at, kind, task_type, model, confidence, escalated,
       latency_ms, input_tokens, output_tokens, cost_usd,
       LEFT(prompt_preview, 120) AS prompt
  FROM llm_decisions
 WHERE phone = '+966...'
 ORDER BY created_at DESC
 LIMIT 50;

-- p50/p95 latency per model over the last hour
SELECT model,
       COUNT(*) AS n,
       percentile_cont(0.5)  WITHIN GROUP (ORDER BY latency_ms) AS p50,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95,
       SUM(cost_usd) AS total_cost
  FROM llm_decisions
 WHERE created_at > now() - interval '1 hour'
 GROUP BY model
 ORDER BY n DESC;

-- escalation rate over the last 24h (how often did the primary fail us)
SELECT task_type,
       COUNT(*) FILTER (WHERE escalated) AS escalated_count,
       COUNT(*)                          AS total,
       ROUND(100.0 * COUNT(*) FILTER (WHERE escalated) / COUNT(*), 2) AS pct
  FROM llm_decisions
 WHERE created_at > now() - interval '24 hours'
 GROUP BY task_type;

-- last failed decisions (cost/latency blow-ups or parse failures)
SELECT created_at, phone, kind, model, latency_ms,
       LEFT(response_raw, 300) AS response
  FROM llm_decisions
 WHERE decision = '{}'::jsonb
    OR latency_ms > 30000
 ORDER BY created_at DESC
 LIMIT 50;
```

Row-size is bounded by `SQ_BRAIN_LOG_PROMPT_MAX` (4000 chars) and
`SQ_BRAIN_LOG_RESPONSE_MAX` (8000 chars), so these queries stay cheap.

---

## 5. Entity hierarchy — the 5 tables

Shipped in migration
[021_entities_hierarchy.py](../alembic/versions/021_entities_hierarchy.py)
with orphan-cascade patch
[022_milestone_orphan_cascade.py](../alembic/versions/022_milestone_orphan_cascade.py).

```
feature
  └── user_story   (parent_id → features.id)
        ├── bug    (parent_id → user_stories.id)
        │     └── milestone  (parent_kind='bug', parent_id → bugs.id)
        └── task   (parent_id → user_stories.id)
              └── milestone  (parent_kind='task', parent_id → tasks.id)
```

Everything flows through [v2/entities.py](../v2/entities.py):

- `entities.create(kind, ...)` — insert, returns a dict
- `entities.get(kind, id)` — fetch single row
- `entities.list_children(parent_kind, parent_id)` — polymorphic
- `entities.transition(kind, id, new_status, changed_by=, reason=)` — writes through a row update so triggers cascade

The module never reimplements rollup — Postgres triggers own that.

### Rollup rule (enforced by `_rollup_status_progress` in migration 021)

Given a parent's children:

| Children state                      | Parent status | Parent progress |
| ----------------------------------- | ------------- | --------------- |
| all `complete`                      | `complete`    | 100             |
| any `failed`                        | `failed`      | (avg of done)   |
| any working (`in_progress`, etc.)   | `in_progress` | avg of children |
| all `intake` / no work started      | `intake`      | 0               |
| all `cancelled` / `skipped`         | `cancelled`   | 0               |

**Progress is the arithmetic mean of children's `progress_pct`**, not
a weighted rollup. A bug with 2 milestones, 1 complete → 50%. A feature
with 3 user stories, 1 at 50% and 2 at 0% → 16.67%.

### Approval gates

Every milestone goes through analysis → analysis approval → plan →
plan approval → execution independently. The state transitions a
milestone traverses (enum in [v2/entities.py:60](../v2/entities.py#L60)):

```
intake → analyzing → analysis_ready → analysis_approved
       → planning  → plan_ready     → plan_approved
       → executing → complete (or failed / cancelled / skipped)
```

Approval for a child milestone does NOT auto-approve siblings — one
milestone's review is one milestone's review.

### Cross-project milestones

When classification.`all_project_ids` has N>1 entries, V1/V2 create N
milestones, one per project, sharing the same parent bug/task.
Progress rolls up as the children advance. Verified by
[scripts/verify_v1_multi_milestone.py](../scripts/verify_v1_multi_milestone.py).

### Sprint (feature) flow

`/feature ...` on V2 creates:
1. a `feature` row
2. one `user_story` per sprint story (stashed in session.data.entity_ids.story_user_story_map)
3. for each story, a child V2 session is spawned with
   `session.data.parent_user_story_id` set — the child session
   reuses the existing user_story instead of creating a new one,
   and hangs the bug + milestones under it.

End-to-end cascade verified by
[scripts/verify_sprint_wiring.py](../scripts/verify_sprint_wiring.py).

---

## 6. Admin REST — entity inspection

All routes require the `X-Admin-Token` header (same auth as the rest
of `api/admin.py`). See [api/entities.py](../api/entities.py) for the
full list; the most useful in an incident:

```bash
# overall dashboard
curl -H "X-Admin-Token: $TOKEN" \
  https://.../api/admin/entities/dashboard

# list in-progress features for a tenant
curl -H "X-Admin-Token: $TOKEN" \
  "https://.../api/admin/entities/features?tenant_id=acme&status=in_progress"

# single entity + its children
curl -H "X-Admin-Token: $TOKEN" \
  https://.../api/admin/entities/bug/bug_abc123
curl -H "X-Admin-Token: $TOKEN" \
  https://.../api/admin/entities/bug/bug_abc123/children

# audit trail for a milestone
curl -H "X-Admin-Token: $TOKEN" \
  https://.../api/admin/entities/milestone/ms_xyz789/history
```

List filters: `owner_id`, `reviewer_id`, `status`, `project_id`,
`tenant_id`, `since` (ISO 8601), `limit` (default 50, max 500).

---

## 7. Incident playbooks

### "GLM is down / everything is slow"

1. Check `llm_decisions.latency_ms` p95 per model over the last 10 min
   (query in section 4).
2. If one model's p95 is > 30000, flip `MODEL_PLAN=hybrid` via
   `eb setenv MODEL_PLAN=hybrid` — this routes routing/validation
   through `glm-4.7-flashx` + bedrock fallback.
3. If all GLM models are degraded: flip `BRAIN_ROUTING=false` (section 2).
   The legacy regex classifier is worse but doesn't touch Z.ai.
4. As last resort: `eb setenv MODEL_PLAN=bedrock` with `BRAIN_ROUTING=false`
   — fully Z.ai-independent path, V1/V2 still functional.

### "Users report wrong project routing"

1. Grab the phone + approximate timestamp.
2. Query `llm_decisions` for that phone, `kind IN ('brain','project_route')`.
3. Look at `decision` JSONB — `project_id`, `confidence`, `reasoning`.
4. If confidence is below `SQ_GATE_PICK_REPO_FLOOR` (0.6), the fallback
   ran on ALL repos — expected behavior, not a bug.
5. If confidence was high and wrong, that's a prompt quality issue —
   file under [v2/prompts/](../v2/prompts/) for tuning.

### "Milestone/bug progress looks wrong"

1. Find the entity: `curl /api/admin/entities/bug/<id>`.
2. List its children: `/api/admin/entities/bug/<id>/children`.
3. Compute by hand: `avg(child.progress_pct)`. If the parent shows a
   different number, the rollup trigger didn't fire — check Postgres
   logs for trigger errors. Do NOT manually UPDATE the parent; fix the
   child row, the trigger will re-rollup.
4. Audit trail: `/api/admin/entities/bug/<id>/history` shows every
   status/progress transition with `changed_by` and `reason`.

### "Orphan milestones left behind after a delete"

Migration 022 fixes this for bugs and tasks. If you still see orphans:

```sql
-- count orphans
SELECT parent_kind, COUNT(*) FROM milestones
 WHERE NOT EXISTS (
   SELECT 1 FROM bugs WHERE bugs.id = milestones.parent_id
 ) AND parent_kind = 'bug'
 GROUP BY parent_kind;
```

Cleanup is safe because the orphan-cascade trigger makes a fresh
`DELETE FROM bugs WHERE id=...` cascade correctly. Don't delete
milestones directly unless you also want to clean up their
entity_history rows.

### "Brain call burned $X on a single request"

1. Query `llm_decisions` ordered by `cost_usd DESC` in the last hour.
2. Expected worst-case cost per brain call: ~$0.02 (glm-5-turbo, ~2k input).
3. If you see > $0.10 in a single row, it's almost certainly
   `input_tokens` inflation from unbounded history / project list.
   Check brain-message-max-chars, brain-history-max-messages,
   one of those is probably set too high.

---

## 8. Verification scripts

Two permanent scripts live in [scripts/](../scripts/). They are
idempotent (clean up their own rows) and safe to run on prod RDS:

- [scripts/verify_v1_multi_milestone.py](../scripts/verify_v1_multi_milestone.py)
  — creates 1 bug + 3 milestones (one per project), advances them one by
  one, asserts rollup is correct at each step, deletes the bug and
  confirms the orphan-cascade trigger cleaned up.
- [scripts/verify_sprint_wiring.py](../scripts/verify_sprint_wiring.py)
  — creates 1 feature + 3 user_stories + 1 bug + 2 milestones, walks
  the 4-level cascade, asserts feature progress = 16.67% with
  (50, 0, 0) children, then completes everything and asserts 33.33%.

Run them after any change to `v2/entities.py`, migration 021/022, or
the orchestrator entity-creation blocks:

```bash
ssh ec2-user@<instance>
docker exec -it agent python /app/scripts/verify_v1_multi_milestone.py
docker exec -it agent python /app/scripts/verify_sprint_wiring.py
```

Exit code 0 = green; anything else = the cascade is broken.

---

## 9. Related code references

- Brain dispatch: [v2/brain.py](../v2/brain.py) + [v2/orchestration/brain_routing.py](../v2/orchestration/brain_routing.py)
- Gates (fail-closed since PR-5): [v2/gates.py](../v2/gates.py)
- Entities CRUD: [v2/entities.py](../v2/entities.py)
- Entity migrations: [alembic/versions/021_entities_hierarchy.py](../alembic/versions/021_entities_hierarchy.py), [alembic/versions/022_milestone_orphan_cascade.py](../alembic/versions/022_milestone_orphan_cascade.py)
- V1 orchestrator entity wiring: `v2/orchestration/session_orchestrator.py` `_handle_new_message`
- V2 orchestrator entity wiring: `v2/orchestration/session_orchestrator_v2.py` `_handle_new_message` + `_handle_new_feature` + `_execute_sprint`
- Admin REST: [api/entities.py](../api/entities.py)
- Entity ↔ session state sync: [v2/orchestration/session_manager.py](../v2/orchestration/session_manager.py) `_sync_entity_state_from_session`
- Config: [v2/brain_config.py](../v2/brain_config.py)
- Feature flag: `.ebextensions/05-brain.config`
