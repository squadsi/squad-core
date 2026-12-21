# squad-core Workflow Invariants

**Purpose:** Complete contract for the message → PR pipeline. For every stage, this doc states what must be true entering, what must be true exiting, how failures are detected, and whether recovery exists. This is the map we use to decide what's safe to ship and what isn't.

**Scope:** Only the request path — a request in (CLI, Admin UI chat, webhook or a chat add-on, all through `channels.inbound.submit()`) → merged PR out. Out of scope: onboarding, admin panel, indexer, reviewer assignment (each deserves its own doc). Written for the hosted product and kept for squad-core: where it names a chat platform, read "the requester's channel".

**Legend:**
- ✅ Closed — invariant is enforced and recoverable.
- ⚠️ Partial — invariant is enforced but recovery has gaps.
- ❌ Open — invariant is not enforced today. Severity P0/P1/P2 noted.

**Source-of-truth files are cited by path. Line numbers drift — do not trust them blindly. Paths are stable.**

---

## Pipeline at a glance

```
  Channel (CLI / UI)             Agent                             Worker
  ──────────────                 ─────                             ──────
  1  user message
     └── /message ───────────────► 2  classify
                                   3  entity wiring
                                   4  analysis (LLM)
                                      ▲
                                      │  ✅  user approves
                                   5  approval gate
                                   6  execution
                                      ├─► clone + edit (tmpdir)
                                      ├─► preflight (build + test)
                                      ├─► commit
                                      └─► push ──► GitHub ──► PR opened
                                                                │
                                   7  CI monitor + ratchet ◄────┘
                                                                │
                                                              merge
                                                                │
                                   8  merge webhook ◄───────────┘
                                   9  post-merge cleanup
                                  10  observability
```

Every stage is its own state in the session state machine. A session only leaves a stage by entering another — it cannot silently idle.

---

## Stage 1 — Ingress

**Entry:** `services/agent/main.py:handle_message` (POST `/message`).
**Exit:** session exists in DB OR message is persisted for replay.

### Preconditions (caller guarantees)
- **Inv-1.1:** Request is authenticated with `INTERNAL_WA_SECRET` (hmac compare). Unauth → silent drop. ✅
- **Inv-1.2:** Payload has `phone` and `text` (or an `image`). Empty body → 200 with `reply: null`. ✅

### Postconditions (must hold before the handler returns)
- **Inv-1.3:** Either (a) the message is persisted to `inbound_messages` with `processed_at` set, or (b) `processed_at` is NULL so the replay sweep can pick it up. ⚠️ Partial — WAL write is fail-silent (`wal_inbound` returns None on DB error). If WAL fails AND the live processing crashes before reply, the message is lost.
- **Inv-1.4:** User ack ("📥 Received — processing…") is sent or explicitly skipped for emoji-only inputs. ⚠️ Partial — ack is fire-and-forget (`asyncio.create_task(_fire_ack)`). If Slack is down, the user sees nothing before the real reply.
- **Inv-1.5:** Phone is canonical (LID → base phone). Cross-device sessions share one row. ✅
- **Inv-1.6:** If the sender is not a known user, we attempt LID resolution via 3 methods; unresolved → silent drop. ⚠️ Partial — Method 3 auto-maps to "first phone user" when only one tenant exists, which cross-tenant-wrong-routes in a multi-tenant install.

### Failure modes
| Failure                  | Detection                    | Recovery                                  | Status |
|--------------------------|------------------------------|-------------------------------------------|--------|
| DB down during WAL write | `wal_inbound` returns None   | None — message lives or dies on in-memory | ⚠️     |
| Rate-limited             | `_is_rate_limited`           | None intentional                          | ✅     |
| Dedup'd                  | `_is_dup` 10s window         | None intentional                          | ✅     |
| Container crash mid-handler | `inbound_messages.processed_at IS NULL` | Startup sweep `_replay_inbound_wal` re-POSTs to `/message` | ✅ |
| Unknown user             | `is_known_user = false`      | LID resolver; fallback: drop              | ⚠️     |

### Known gaps
- **Gap-1.1 (P1):** WAL write silent on DB failure. Fix: 2-retry wrapper then surface as 503.
- **Gap-1.2 (P2):** LID Method-3 auto-map is unsafe in multi-tenant. Fix: require admin to whitelist auto-mapping per tenant.

---

## Stage 2 — Classification

**Entry:** `v2/orchestration/message_classifier.classify` (fired from both orchestrators' `_handle_new_message`).
**Exit:** a `ClassificationResult` with `project_id`, `all_project_ids`, `is_cross_project`, `intent`, `confidence`, `reasoning`.

### Preconditions
- **Inv-2.1:** `projects` is the full set of projects the sender has access to, scoped to their tenant. ✅
- **Inv-2.2:** Message text is non-empty post-sanitization. ✅

### Postconditions
- **Inv-2.3:** `ClassificationResult.intent` is never empty — every layer normalizes via `_infer_intent`. ✅ (fix shipped 2026-04-16).
- **Inv-2.4:** `project_id` is either a real project in `projects` or empty; never a hallucinated id. ✅
- **Inv-2.5:** If `is_cross_project=True`, `all_project_ids` has ≥ 2 entries from `projects`. ✅
- **Inv-2.6:** Classification either succeeds or raises — no silent None return that downstream treats as success. ⚠️ Partial — Layer-5 LLM catches its own exception and falls through to heuristic; heuristic always returns *something*, even when nothing matched well.

### Failure modes
| Failure                         | Detection                 | Recovery                                  | Status |
|---------------------------------|---------------------------|-------------------------------------------|--------|
| All layers exhausted            | Heuristic returns low-conf | Classifier picks the first project        | ⚠️     |
| LLM call times out / hangs      | No watchdog               | Falls through to heuristic                | ⚠️     |
| Cross-project over-detects      | No signal                 | None — wrong sub-agents spawned           | ❌ P0  |
| brain_hint is stale from earlier session | No TTL on hint  | Fresh classification overwrites           | ⚠️     |

### Known gaps
- **Gap-2.1 (P0):** Cross-project over-detection. When user writes "fix the login button — the admin panel also has a similar issue" we mark BOTH projects as affected. Fix: classifier must distinguish primary-project from mention-only references.
- **Gap-2.2 (P1):** Layer-5 LLM has no confidence floor. A 0.4-confidence pick still short-circuits later heuristics.
- **Gap-2.3 (P2):** `brain_hint` has no expiration. A reopened session can pick up a week-old hint pointing at a deleted project.

---

## Stage 3 — Entity wiring

**Entry:** `v2/orchestration/session_orchestrator._handle_new_message` and `session_orchestrator_v2._handle_new_message` after classification.
**Exit:** a `bug`/`task`/`user_story`/`feature` row + its `milestones` exist, session.data.entity_ids populated, OR the session is marked `failed`.

### Preconditions
- **Inv-3.1:** Classification produced a resolvable `project_id`. ✅
- **Inv-3.2:** `session.id` is committed — `create_v2_session` is atomic per-phone. ✅

### Postconditions
- **Inv-3.3:** Every active session whose state ≠ `intake` has `entity_ids` populated on `session.data`. ✅ (A: fail-loud wiring shipped 2026-04-18 for bug/task + V2 user_story paths).
- **Inv-3.4:** A rollback path exists for any partial entity creation. ✅ (parent is transitioned to `failed`/`cancelled` before the session is closed).
- **Inv-3.5:** Session state transitions propagate to the parent entity via `_sync_entity_state_from_session`. ⚠️ Partial — sync failures are logged but not retried. Bug can stay `executing` forever while session is `completed`.

### Failure modes
| Failure                                    | Detection              | Recovery                              | Status |
|--------------------------------------------|------------------------|---------------------------------------|--------|
| `entities.create` returns None (constraint / connection) | explicit check | Session failed + user-visible message | ✅     |
| Milestone create fails after bug created   | explicit check         | Parent bug → `failed`, session `failed` | ✅   |
| Feature/user_story create fails in SPRINT path (`session_orchestrator_v2._handle_new_feature`) | `try/except: log` | None — sprint runs with no entity record | ❌ P1 |
| Entity sync hook fails on state transition | log                    | None                                  | ❌ P1  |

### Known gaps
- **Gap-3.1 (P1):** Sprint-feature wiring still best-effort. Fix: apply the same fail-loud pattern as bug/task.
- **Gap-3.2 (P1):** Entity sync hook is best-effort. Fix: if sync fails, write a `pending_entity_sync` row that a reconciler drains every minute.

---

## Stage 4 — Analysis

**Entry:** `_safe_background(_dispatch_analysis)` → `run_unified_analysis` (single project) or `_do_analysis` cross-project fan-out.
**Exit:** `context_summary` populated, session in `pending_analysis_approval`, `delivered_at=NULL` (arms recovery-replay).

### Preconditions
- **Inv-4.1:** Project CLAUDE.md + relevant repos are cloneable. ✅ (LocalRepoManager cache + fresh-token refresh).
- **Inv-4.2:** LLM API key is present. Verified at startup. ✅

### Postconditions
- **Inv-4.3:** `context_summary` has ≥ 50 chars OR the session is moved to `waiting_for_clarification`. ✅
- **Inv-4.4:** The analysis output is delivered to the user in full before `delivered_at` is set. ✅ (`_send_analysis_result` then `mark_delivered`).
- **Inv-4.5:** If delivery crashes between state-change and ack, recovery replays (migration 023). ✅
- **Inv-4.6:** Cross-project fan-out either completes all sub-agents or fails the whole session with a partial report. ⚠️ Partial — `asyncio.gather(..., return_exceptions=True)` collects exceptions but one hung sub-agent blocks the whole gather forever; no per-task watchdog.

### Failure modes
| Failure                              | Detection                       | Recovery                            | Status |
|--------------------------------------|---------------------------------|-------------------------------------|--------|
| LLM returns empty                    | `len(final_text) < 50`          | One retry with "provide full analysis" prompt, then clarification prompt | ✅ |
| LLM stalls indefinitely              | None (no watchdog)              | Only the 6-hour stale-session sweep | ❌ P0  |
| Sub-agent hangs in cross-project gather | None                         | Same 6h sweep                       | ❌ P0  |
| Dispatch crash before handler enters | `_safe_background` wrapper      | Session marked `failed` with traceback in `/tmp/sq_errors.log` | ✅ |
| Tenant has 0 projects                | `if not projects`               | Immediate user message              | ✅     |

### Known gaps
- **Gap-4.1 (P0):** LLM stall. Fix: per-round heartbeat timer. If no `tool_start` event for 3 min, cancel the round and fail the stage. This is stall detection, not a user-visible timeout.
- **Gap-4.2 (P0):** Cross-project gather has no per-task deadline. Same heartbeat fix per sub-agent.
- **Gap-4.3 (P2):** Empty-analysis retry only fires once. Fix: 3 attempts before clarification prompt.

---

## Stage 5 — Approval

**Entry:** user replies ✅ / ❌ / revision text while state is `pending_analysis_approval` or `pending_plan_approval`.
**Exit:** state transitions to `planning` / `executing` / `analysis_objection`, or back to `pending_analysis_approval` on revise.

### Preconditions
- **Inv-5.1:** Session is still active (not expired / cancelled / failed). ✅
- **Inv-5.2:** Approval-emoji shortcodes from Slack (`:white_check_mark:`, `:x:`) are normalized to Unicode before comparison. ✅ (fix shipped 2026-04-18).
- **Inv-5.3:** Slack renders the approval prompt as Block Kit buttons for every `✅/❌` and multi-line emoji prompt. ✅ (fix shipped 2026-04-18).

### Postconditions
- **Inv-5.4:** For `sprint_pending_approval`, only users with role `owner` or `super_admin` can approve. ✅ (fix shipped 2026-04-18).
- **Inv-5.5:** Approve actions are idempotent — repeated ✅ from the same user does not double-execute. ⚠️ Partial — state transitions via `session_manager.update` but no check "was this already approved by someone else in the last 5 s."
- **Inv-5.6:** Revise loop terminates — after N revisions the user is offered alternatives. ⚠️ Partial — `count_revisions` exists but is not enforced as a hard stop.

### Failure modes
| Failure                                           | Detection                | Recovery                          | Status |
|---------------------------------------------------|--------------------------|-----------------------------------|--------|
| User types ✅ but text is actually `:white_check_mark:` | Unicode normalize at ingress | Normalized path handles it   | ✅     |
| Two approvers click ✅ within seconds             | None                     | Second click executes again       | ❌ P2  |
| User never approves                               | Session ages out (no TTL) | None (interactive state not swept) | ⚠️   |
| Revise infinite loop                              | Revision counter         | Only informational today          | ❌ P1  |

### Known gaps
- **Gap-5.1 (P1):** Revise loop has no cap. Fix: after 5 revisions, close the session with "too many revisions — restart with clearer requirements."
- **Gap-5.2 (P2):** Concurrent-approval race. Fix: optimistic lock — update with `WHERE state = 'pending_analysis_approval'` and check rowcount.

---

## Stage 6 — Execution

**Entry:** `_run_execution_background` → `claude_runner` (cloned in isolated tmpdir).
**Exit:** either a PR URL emitted + session → `pending_review`, or session → `failed` with explicit user message, or `push_pending` row persisted for replay.

### Preconditions
- **Inv-6.1:** Session state is `executing`, session.data has `entity_ids` (Stage 3). ✅
- **Inv-6.2:** GitHub App token for the tenant is current (refreshed on-demand). ✅
- **Inv-6.3:** Target repo is cloneable at the correct default branch. ⚠️ Partial — no retry on clone failure.

### Postconditions
- **Inv-6.4:** If code edits happen, a commit is made on a fresh branch named `squadcode/<shortid>`. ✅
- **Inv-6.5:** Preflight (build + test) runs BEFORE push; failures self-heal up to 3 iterations and push anyway only if preflight never goes green (option A). ✅ (fix shipped 2026-04-18).
- **Inv-6.6:** Push is retried 3× with 5s/15s/45s backoff on transient errors; permanent errors bail immediately. ✅ (C shipped 2026-04-18).
- **Inv-6.7:** If push fails permanently, the full file payload is persisted to `workflow_payloads` with `state='push_pending'`. A background loop replays every 5 min. ✅ (C shipped 2026-04-18).
- **Inv-6.8:** PR creation either succeeds and emits the URL, or is retried. ❌ Open — PR creation fires once; failure logs only.

### Failure modes
| Failure                            | Detection                 | Recovery                                 | Status |
|------------------------------------|---------------------------|------------------------------------------|--------|
| Clone failed                       | `safe_run.ok=False`       | Session `failed` with clone error        | ⚠️     |
| Preflight crashes unexpectedly     | `try/except: pass` currently | Push happens anyway                   | ❌ P0  |
| Preflight red after max iterations | Explicit warning to user  | Push anyway (option A)                   | ✅     |
| Push transient (network, 503)      | `_is_retryable`           | Backoff retry in-process; then persist for replayer | ✅ |
| Push permanent (auth, rules)       | `_is_retryable`           | Immediate persist; admin triage          | ✅     |
| PR creation 502 / rate-limited     | None                      | None — branch pushed, no PR             | ❌ P1  |
| Billing charge fails after PR open | `try/except: log`         | None — PR stays, customer uncharged      | ⚠️     |

### Known gaps
- **Gap-6.1 (P0):** Preflight wrapped in `try/except: pass`. Fix: remove the blanket except; let crashes surface.
- **Gap-6.2 (P1):** PR creation has no retry. Fix: same 3-attempt backoff as push.
- **Gap-6.3 (P2):** Billing charges at PR-open not merge. Fix: move charge to merge webhook; abandoned PRs don't bill.

---

## Stage 7 — CI + ratchet

**Entry:** PR open triggers `wait_for_ci` (polling GitHub check runs).
**Exit:** CI passes → session → `pending_review`. CI fails → ratchet loop; if ratchet succeeds → re-push → wait_for_ci again. If ratchet fails → session `failed` with link to failed CI.

### Preconditions
- **Inv-7.1:** PR exists and has a commit SHA. ✅
- **Inv-7.2:** GitHub App token has `checks:read` + `actions:read`. Verified at token creation. ✅

### Postconditions
- **Inv-7.3:** CI status eventually reaches a terminal conclusion OR we exit on a user-actionable state (e.g. `action_required`). ❌ Open — `wait_for_ci` polls forever when GitHub holds the workflow in `waiting` / `action_required` state (new contributor gate).
- **Inv-7.4:** Ratchet LLM call has per-round stall detection. ❌ Open — same no-watchdog issue as Stage 4.
- **Inv-7.5:** Every ratchet iteration writes `history` to the RatchetResult for audit. ✅

### Failure modes
| Failure                              | Detection              | Recovery                              | Status |
|--------------------------------------|------------------------|---------------------------------------|--------|
| CI never starts (workflow disabled)  | 60s no check-runs      | Treat as `no_ci` → success-like path  | ✅     |
| CI stuck in `action_required`        | None                   | Polls forever                         | ❌ P0  |
| Ratchet LLM stalls                   | None                   | Same 6h sweep                         | ❌ P0  |
| Ratchet runs out of iterations       | Explicit counter       | Fall back to old-style blind fix      | ⚠️     |
| Push after ratchet fails             | Same as Stage 6        | Replay via `push_replayer`            | ✅     |

### Known gaps
- **Gap-7.1 (P0):** `wait_for_ci` infinite-wait on `action_required`. Fix: also query `/actions/runs?head_sha=X`; if any run is waiting for manual approval, emit a user-actionable message and exit with `conclusion=action_required`.
- **Gap-7.2 (P0):** Ratchet `_inline_fix` LLM stall. Fix: same heartbeat as Stage 4.

---

## Stage 8 — Merge → close

**Entry:** GitHub `pull_request.closed` webhook with `merged=true`.
**Exit:** session state → `completed`, parent entity → `complete`, user notified, billing settled.

### Preconditions
- **Inv-8.1:** Webhook is signature-verified against the App secret. ✅
- **Inv-8.2:** PR URL maps back to a SquadCode session. ⚠️ Partial — lookup is by `pr_url` string match; fragile if GitHub rewrites URLs on repo transfer.

### Postconditions
- **Inv-8.3:** Every `pull_request.closed merged=true` event results in exactly one session state change. ⚠️ Partial — duplicate webhook deliveries are not dedup'd.
- **Inv-8.4:** If the webhook never arrives, a reconciliation sweep notices the session is in `executing` with a pushed PR for ≥ N minutes and queries GitHub directly. ❌ Open — no reconciler exists.
- **Inv-8.5:** Billing is finalized (PR-opened-charge kept, no double-charge on merge). ⚠️ Depends on Gap-6.3 resolution.

### Failure modes
| Failure                           | Detection              | Recovery                                  | Status |
|-----------------------------------|------------------------|-------------------------------------------|--------|
| Webhook never delivered           | Session stays `executing` indefinitely | 6h stale sweep → session `failed`   | ⚠️     |
| Webhook delivered 2×              | Duplicate state transitions | None — idempotent-ish but not guaranteed | ⚠️  |
| Webhook for orphan PR (pushed directly by human) | No matching session | 404 logged                         | ✅     |
| PR closed without merge           | `merged=false`         | Session → `cancelled` with reason        | ✅     |

### Known gaps
- **Gap-8.1 (P0):** No merge reconciler. Fix: every 15 min, for every session in `executing` with `pr_url`, poll GitHub PR status. Close stuck sessions.
- **Gap-8.2 (P1):** Webhook dedup. Fix: record delivery-id in audit; skip repeat processing.

---

## Stage 9 — Post-merge cleanup

**Entry:** merge webhook handler succeeded.
**Exit:** user receives final confirmation; entity rollup completes; dashboard reflects completed task.

### Preconditions
- **Inv-9.1:** Session is `completed` in DB. ✅

### Postconditions
- **Inv-9.2:** Parent entity (bug/task/feature) status is `complete`. ⚠️ Depends on entity sync (Inv-3.5).
- **Inv-9.3:** Feature → user_story → bug rollup triggers fire in Postgres. ⚠️ Partial — triggers exist (`lifecycle_chains` migrations) but have NOT been audited end-to-end.
- **Inv-9.4:** User receives "✅ merged" message on the same thread as the original ask. ✅ (`thread_ts` tracked per session).

### Failure modes
| Failure                             | Detection         | Recovery                              | Status |
|-------------------------------------|-------------------|---------------------------------------|--------|
| Entity sync fails                   | Log only          | None — entity stays `executing`       | ❌ P1  |
| User notification fails             | `_safe_background` error | Log; session is already `completed` | ⚠️ |
| Rollup trigger misses a layer       | None              | None                                  | ⚠️     |

### Known gaps
- **Gap-9.1 (P1):** Same as Gap-3.2 (sync hook best-effort).
- **Gap-9.2 (P2):** No audit that Postgres rollup triggers actually fire on every transition. Fix: end-to-end test.

---

## Stage 10 — Observability

**Entry:** always-on. Every stage emits events.
**Exit:** N/A — this stage has no terminal state.

### Required observability invariants
- **Inv-10.1:** Every session transitions through a well-defined state sequence; no session ever idles in a non-interactive state for > 3 min without a heartbeat event. ❌ Open — no heartbeat framework.
- **Inv-10.2:** Every failure emits to at least two of {stdout, `/tmp/sq_errors.log`, `error_log` table, admin dashboard}. ⚠️ Partial — in-memory error buffer only; lost on restart.
- **Inv-10.3:** Dashboards surface: active sessions, stuck (>2 min no heartbeat), pending_push count, pending_inbound count, ratchet iterations in progress, CI waits. ❌ Open — none of these exist as a single view.

### Known gaps
- **Gap-10.1 (P1):** Heartbeat framework. Each stage emits a `heartbeat` event every 30 s; recovery watches for heartbeat age, not just `updated_at`.
- **Gap-10.2 (P1):** "What's stuck" dashboard card. Query: sessions where `NOW() - MAX(heartbeat_at) > interval '3 min'`.
- **Gap-10.3 (P2):** Persist error_buffer to `error_log` table. Fix: `_log_error_to_buffer` also inserts.

---

## Consolidated gap list — prioritized

### P0 (close ASAP — causes dropped / stuck work)
1. **Gap-2.1** — cross-project over-detection. Wrong sub-agents execute silently.
2. **Gap-4.1** — LLM stall watchdog in analysis. Sessions hang 6h.
3. **Gap-4.2** — per-sub-agent stall watchdog in cross-project gather.
4. **Gap-6.1** — preflight fail-loud (remove the `except: pass`).
5. **Gap-7.1** — `wait_for_ci` `action_required` handling.
6. **Gap-7.2** — ratchet LLM stall watchdog.
7. **Gap-8.1** — merge reconciliation sweep.

### P1 (material user-visible bugs)
8. **Gap-1.1** — WAL retry on DB failure.
9. **Gap-3.1** — sprint-feature entity fail-loud.
10. **Gap-3.2** — entity sync hook retry path.
11. **Gap-5.1** — revise loop cap.
12. **Gap-6.2** — PR creation retry.
13. **Gap-8.2** — webhook dedup.
14. **Gap-10.1** — heartbeat framework.
15. **Gap-10.2** — "stuck sessions" dashboard card.

### P2 (edge cases / cleanup)
16. **Gap-1.2** — LID Method-3 safety.
17. **Gap-2.2** — classifier confidence floor.
18. **Gap-2.3** — brain_hint TTL.
19. **Gap-4.3** — 3 retries on empty analysis.
20. **Gap-5.2** — concurrent-approval optimistic lock.
21. **Gap-6.3** — billing charge at merge not PR-open.
22. **Gap-9.2** — rollup trigger end-to-end audit.
23. **Gap-10.3** — persist error buffer to DB.

---

## How to use this doc

1. **Before shipping a change to any stage**, re-read its invariants. Your change must strengthen or at least not weaken them.
2. **When an incident happens**, find the stage, find the invariant that was violated, add the failure mode if it's new, create a gap, prioritize.
3. **P0s block the next ship.** P1s block quarter-level milestones. P2s are cleanup.
4. **This doc is living.** Every merged change that touches a stage must update the stage's invariant list. Stale invariants are worse than no invariants.

---

**Last full audit:** 2026-04-18.
**Closed since last audit:** A (fail-loud entity wiring), B (inbound WAL), C (push retry + replay), approval-emoji normalization, Slack buttons for multi-line emoji prompts, feature-sprint escalation (classification + post-analysis), minimum-delta diffs in analysis output.








now the task got categorized incorrectly
I am thinking of a permenant solution for this
instead of task,story,feature, etc
we will go
spec -> todos -> milestones
no matter bug or full sprint
a spec is stored in the db contains the logic analysis
todos are the tasks changes 
milestones are connected to a todo and a project 
therefore 
each conversation will and must go through the process of ( spec that will go through all projects every time) so whether doing this during the analysis or before this I need the 100% best practice of it from you along with the full roadmap to acheive this architecture