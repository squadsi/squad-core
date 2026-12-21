"""
observability/metrics.py — Prometheus metrics for Squad.

Usage:
    from observability.metrics import (
        tasks_total, task_duration_seconds, active_sessions,
        tokens_total, fixes_total, billing_blocked_total,
        webhook_events_total, http_request_duration_seconds,
    )
    tasks_total.labels(status="success", plan="starter").inc()
"""
from prometheus_client import Counter, Gauge, Histogram

# ── Task execution ─────────────────────────────────────────────────────────

tasks_total = Counter(
    "squadcode_tasks_total",
    "Total tasks executed",
    ["status", "plan"],  # status: success | failure | blocked | timeout
)

task_duration_seconds = Histogram(
    "squadcode_task_duration_seconds",
    "Task execution wall-clock duration in seconds",
    ["plan"],
    buckets=[30, 60, 120, 300, 600, 1200, 1800, 3600],
)

active_sessions = Gauge(
    "squadcode_active_sessions",
    "Number of agent sessions currently active",
)

# ── Token / cost ───────────────────────────────────────────────────────────

tokens_total = Counter(
    "squadcode_tokens_total",
    "LLM tokens consumed",
    ["direction"],  # direction: input | output
)

# ── Billing ────────────────────────────────────────────────────────────────

fixes_total = Counter(
    "squadcode_fixes_total",
    "PRs opened (billable fix events)",
    ["plan", "charged_from"],  # charged_from: included | overage | pay_per_fix | enterprise
)

billing_blocked_total = Counter(
    "squadcode_billing_blocked_total",
    "Tasks blocked by billing enforcement",
    ["reason"],  # reason: past_due | canceled
)

# ── Webhooks ───────────────────────────────────────────────────────────────

webhook_events_total = Counter(
    "squadcode_webhook_events_total",
    "Incoming webhook events processed",
    ["source", "event_type"],  # source: github | stripe | jira | linear | sentry
)

# ── HTTP request timing ────────────────────────────────────────────────────

http_request_duration_seconds = Histogram(
    "squadcode_http_request_duration_seconds",
    "HTTP request duration in seconds",
    ["method", "path", "status_code"],
    buckets=[0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0],
)

http_requests_total = Counter(
    "squadcode_http_requests_total",
    "Total HTTP requests",
    ["method", "path", "status_code"],
)

# ── Inbound acknowledgment ─────────────────────────────────────────────────
# Tracks delivery of the "📥 Received — processing..." ack the agent fires
# within ~500ms of every inbound message. Silent ack failures (the WhatsApp
# bridge being in a reconnect loop, e.g.) used to be invisible. Now the
# success rate is queryable on /metrics.

ack_sent_total = Counter(
    "squadcode_ack_sent_total",
    "Inbound message acknowledgments — fired before any LLM work",
    ["result", "channel"],  # result: ok | failed | timeout
)

# ── Spec orchestrator routing ──────────────────────────────────────────────
# Counts every routing decision in SpecOrchestrator.handle_message. Lets ops
# answer: "how many button clicks denied today?" or "what % of inbound is
# routed to an existing session vs starts fresh?".

routing_decision_total = Counter(
    "squadcode_routing_decision_total",
    "Spec orchestrator routing decisions per inbound message",
    # decision: empty_text | button_target | active_session | fresh_message
    # result:   routed | denied_cross_user | denied_tenant_mismatch
    #           | not_found | db_error | active_lookup_timeout
    ["decision", "result"],
)

# ── Intent classifier ──────────────────────────────────────────────────────
# Tracks every classification of an inbound user message — by intent label
# and by source (LLM vs rule-based fallback). Lets ops chart:
#   - distribution of intents (% approve / cancel / revise / question / ...)
#   - LLM-vs-fallback rate (high fallback% → tune the prompt or threshold)
#   - drift over time (intent mix on a given day vs baseline)

intent_classified_total = Counter(
    "squadcode_intent_classified_total",
    "Inbound message intents classified by the intent router",
    # intent: approve | approve_some | revise | cancel | question | status
    #         | scope_add | new_task | other
    # source: llm | rule_fallback | forced_button
    ["intent", "source"],
)

# ── Scope-override fix (2026-06-24) ─────────────────────────────────────────
# Tracks the explicit-scope ScopeContract lifecycle so we can prove the
# invariant "explicit user scope is NEVER silently overridden" on a dashboard
# instead of by reading logs. Phase 0 baseline + ongoing guardrail:
#   - hard_lock fired vs needs_clarification → how often users narrow scope
#   - demoted_project / dropped_todo → reconciliation activity (cost saved)
#   - audit_override_blocked / url_override_blocked → the override count, which
#     MUST stay at 0 for locked specs (the bar from the plan)
scope_lock_total = Counter(
    "squadcode_scope_lock_total",
    "Explicit-scope (ScopeContract) outcomes in the spec pipeline",
    # event: detected | hard_lock | needs_clarification | demoted_project
    #        | dropped_todo | audit_override_blocked | url_override_blocked
    # source: user_explicit | inferred | none
    ["event", "source"],
)

# Bug #122: expose quality alerts as a metric so dashboards can plot
# misclassification frequency without scraping logs.
quality_alerts_total = Counter(
    "squadcode_quality_alerts_total",
    "Quality alerts raised when a classification looks wrong",
    ["kind"],
)

# Bug #89: track heartbeat failures so a DB-down or deadlock spike is
# visible on dashboards instead of buried in logs.
heartbeat_failures_total = Counter(
    "squadcode_heartbeat_failures_total",
    "v2_session heartbeat write failures",
)

# ── Pipeline driver routing (A+++ Phase II — v1-deletion precursor) ─────────
# Which execution driver each approved spec takes. The legacy v1 batch driver
# can only be frozen/deleted when driver="v1" stays at zero for a sustained
# window — this measures instead of assuming.
pipeline_driver_total = Counter(
    "squadcode_pipeline_driver_total",
    "Approved-spec dispatches by execution driver",
    ["driver"],  # driver: v1 | v2
)

# ── Flag-state audit (A+++ Pillar 1, Step 0) ────────────────────────────────
# Cost-lever runtime flags whose live state differs from the code default are
# operational debt (a DB reset would silently revert fleet economics). Set as
# a gauge on every /api/admin/flags/state snapshot so dashboards can alert on
# "levers live but not yet locked in as code defaults".
flag_state_levers = Gauge(
    "squadcode_flag_state_levers",
    "Cost-lever runtime flags by effective state at last audit snapshot",
    ["state"],  # state: live | dark
)


# ── Builder sandbox (W1 security) ──────────────────────────────────────────

builder_unavailable_total = Counter(
    "squadcode_builder_unavailable_total",
    "Builder sandbox calls that failed at the sandbox level (not the command)",
    ["caller", "reason", "action"],  # action: failed | local_fallback
)


# ── CHAT-UX P6: chat dashboards ────────────────────────────────────────────

chat_decision_latency_seconds = Histogram(
    "squadcode_chat_decision_latency_seconds",
    "Decision card: seconds from the card being sent to the tap that decided it",
    ["channel", "kind"],
    buckets=[10, 30, 60, 300, 900, 3600, 4 * 3600, 12 * 3600, 24 * 3600, 72 * 3600],
)

chat_click_handle_seconds = Histogram(
    "squadcode_chat_click_handle_seconds",
    "Decision card: seconds from the tap to the decision being applied",
    ["channel", "state"],
    buckets=[0.1, 0.25, 0.5, 1, 2, 5, 10, 30],
)

