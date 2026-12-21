"""api/ops_v2/attention.py — ONE queue of everything that needs a human.

Sources (each read on its own; a failing source is reported, never hidden):
  stuck specs · failed specs (24 h) · specs waiting on approval (> 4 h) ·
  durable jobs dead-lettered (7 d) / leases expired · inbound WAL rows with no
  reply (unprocessed > 3 min, or auto-marked stale in 24 h) · durable inbox
  events failed (24 h) / backlog · open log incidents · unsettled Stripe events ·
  cost attribution (unattributed share of the last 24 h > 5% — costs.py) ·
  prompt cache (agent-loop hit rate < 50 % on real 24 h traffic — cache_health.py),
  unpriced models (token rows in 7 d for a model with no price entry — model_prices.py),
  memory / Jev health (a subsystem failed or went dead under traffic — memory_health.py).

Each item carries a stable `key` (source:id) so snooze/assign can persist in
Phase 2 (ops_attention_state). Severity semantics follow DESIGN-SYSTEM.md:
danger = a customer is affected now / money is at risk; warn = will become
danger; info = in progress; purple = waiting on someone else.
"""
from __future__ import annotations

import hashlib
from typing import Any

from api.ops_v2 import _common as c
from v2.states import SPEC_TERMINAL

STUCK_IDLE_S = 600
APPROVAL_WAIT_S = 4 * 3600
INBOUND_GRACE_S = 180
SEVERITY_ORDER = {"danger": 0, "warn": 1, "purple": 2, "info": 3}

_TERMINAL = tuple(sorted(SPEC_TERMINAL))


def person_key(phone: str) -> str:
    """Opaque, stable key for a phone (never put a phone number in a URL)."""
    return "ph_" + hashlib.sha256((phone or "").encode()).hexdigest()[:16]


def _src_stuck() -> list[dict]:
    ph = ",".join(["%s"] * len(_TERMINAL))
    return c.rows(
        "SELECT s.id, s.tenant_id, t.name AS tenant_name, s.state, left(s.user_message, 90) AS title, "
        "EXTRACT(EPOCH FROM (NOW() - s.updated_at))::int AS age_s FROM specs s "
        "LEFT JOIN tenants t ON t.id = s.tenant_id "
        f"WHERE s.state NOT IN ({ph}) AND s.state NOT LIKE '%%pending_approval' "
        "AND s.updated_at < NOW() - make_interval(secs => %s) "
        "AND s.updated_at > NOW() - INTERVAL '14 days' "
        "ORDER BY s.updated_at LIMIT 50", (*_TERMINAL, STUCK_IDLE_S))


def _src_failed() -> list[dict]:
    return c.rows(
        "SELECT s.id, s.tenant_id, t.name AS tenant_name, s.state, left(s.user_message, 90) AS title, "
        "EXTRACT(EPOCH FROM (NOW() - s.updated_at))::int AS age_s FROM specs s "
        "LEFT JOIN tenants t ON t.id = s.tenant_id "
        "WHERE s.state IN ('failed', 'generation_failed') AND s.updated_at > NOW() - INTERVAL '24 hours' "
        "ORDER BY s.updated_at DESC LIMIT 50")


def _src_approval() -> list[dict]:
    return c.rows(
        "SELECT s.id, s.tenant_id, t.name AS tenant_name, s.state, left(s.user_message, 90) AS title, "
        "EXTRACT(EPOCH FROM (NOW() - s.updated_at))::int AS age_s FROM specs s "
        "LEFT JOIN tenants t ON t.id = s.tenant_id "
        "WHERE s.state = 'pending_approval' AND s.updated_at < NOW() - make_interval(secs => %s) "
        "AND s.updated_at > NOW() - INTERVAL '14 days' ORDER BY s.updated_at LIMIT 50",
        (APPROVAL_WAIT_S,))


def _src_jobs() -> list[dict]:
    return c.rows(
        "SELECT j.id, j.tenant_id, t.name AS tenant_name, j.job_type, j.status, j.attempts, "
        "j.max_attempts, left(COALESCE(j.error, ''), 160) AS error, "
        "EXTRACT(EPOCH FROM (NOW() - COALESCE(j.completed_at, j.lease_expires_at, j.created_at)))::int AS age_s "
        "FROM jobs j LEFT JOIN tenants t ON t.id = j.tenant_id "
        "WHERE (j.status = 'dead' AND j.completed_at > NOW() - INTERVAL '7 days') "
        "OR (j.status = 'leased' AND j.lease_expires_at < NOW()) "
        "ORDER BY j.completed_at DESC NULLS LAST LIMIT 50")


def _src_inbound() -> list[dict]:
    """Per phone: WAL rows that never got processed (no reply) in the last 24 h."""
    return c.rows(
        "SELECT phone, channel, COUNT(*) AS n, MIN(id) AS first_id, MAX(id) AS last_id, "
        "MAX(attempts) AS attempts, "
        "BOOL_OR(processed_at IS NOT NULL) AS stale_marked, "
        "EXTRACT(EPOCH FROM (NOW() - MIN(received_at)))::int AS age_s, "
        "left(MAX(COALESCE(last_error, '')), 160) AS last_error "
        "FROM inbound_messages WHERE received_at > NOW() - INTERVAL '24 hours' AND ("
        "(processed_at IS NULL AND received_at < NOW() - make_interval(secs => %s)) "
        "OR (last_error LIKE '%%auto-marked stale%%')) "
        "GROUP BY phone, channel ORDER BY MIN(received_at) LIMIT 50", (INBOUND_GRACE_S,))


def _src_inbox() -> list[dict]:
    return c.rows(
        "SELECT provider, kind, status, COUNT(*) AS n, MAX(id) AS last_id, "
        "EXTRACT(EPOCH FROM (NOW() - MIN(received_at)))::int AS age_s, "
        "left(MAX(COALESCE(last_error, '')), 160) AS last_error FROM inbound_events "
        "WHERE (status = 'failed' AND received_at > NOW() - INTERVAL '24 hours') "
        "OR (status IN ('received', 'processing') AND received_at < NOW() - INTERVAL '5 minutes') "
        "GROUP BY provider, kind, status ORDER BY 4 DESC LIMIT 20")


def _src_incidents() -> list[dict]:
    return c.rows(
        "SELECT i.id, i.tenant_id, t.name AS tenant_name, left(i.title, 120) AS title, i.level, "
        "i.fingerprint, "
        "i.count, EXTRACT(EPOCH FROM (NOW() - i.first_seen))::int AS age_s FROM log_incidents i "
        "LEFT JOIN tenants t ON t.id = i.tenant_id "
        "WHERE i.status = 'new' AND i.last_seen > NOW() - INTERVAL '7 days' "
        "ORDER BY i.last_seen DESC LIMIT 30")


def _src_project_infra() -> list[dict]:
    """2026-10-29: a project step stopped by a TRANSIENT infra failure whose
    automatic retries are used up (initiatives/transient.py) — the owner sees
    a 🔁 card; Ops must look at the infrastructure (GitHub token, worker)."""
    return c.rows(
        "SELECT d.id, d.tenant_id, t.name AS tenant_name, d.initiative_id, d.subject_key, "
        "left(d.title, 120) AS title, d.raci_snapshot->'infra_retry'->>'kind' AS kind, "
        "d.raci_snapshot->'infra_retry'->>'attempts' AS attempts, "
        "EXTRACT(EPOCH FROM (NOW() - d.created_at))::int AS age_s FROM decision_log d "
        "LEFT JOIN tenants t ON t.id = d.tenant_id "
        "WHERE d.status = 'proposed' AND d.subject_kind = 'epic_spec' "
        "AND d.raci_snapshot ? 'infra_retry' AND d.created_at > NOW() - INTERVAL '14 days' "
        "ORDER BY d.created_at LIMIT 50")


def _src_project_gate_stuck() -> list[dict]:
    """2026-10-29 gate invariant (initiatives/gate_guard.py): an executing
    project's work waits while ANY decision is open. A decision open > 30 min
    that is neither queued behind another one nor on the owner's screen (no
    open card, never delivered) blocks the project invisibly — Ops must act."""
    return c.rows(
        "SELECT d.id, d.tenant_id, t.name AS tenant_name, d.initiative_id, d.decision_type, "
        "left(d.title, 120) AS title, EXTRACT(EPOCH FROM (NOW() - d.created_at))::int AS age_s "
        "FROM decision_log d JOIN initiatives i ON i.id = d.initiative_id "
        "LEFT JOIN tenants t ON t.id = d.tenant_id "
        "WHERE d.status = 'proposed' AND i.status = 'executing' "
        "AND NOT COALESCE(d.raci_snapshot ? 'self_closed', false) "
        "AND d.created_at < NOW() - INTERVAL '30 minutes' "
        "AND NOT (COALESCE(d.raci_snapshot, '{}'::jsonb) ? 'queued') "
        "AND COALESCE(d.raci_snapshot->'asked'->>'sent', '') <> 'true' "
        "AND NOT EXISTS (SELECT 1 FROM ui_actions a WHERE a.decision_id = d.id "
        "AND a.state = 'open' AND a.kind <> 'consult') "
        "ORDER BY d.created_at LIMIT 50")


def _src_stripe() -> list[dict]:
    return c.rows(
        "SELECT stripe_event_id AS id, event_type, tenant_id, status, attempts, "
        "EXTRACT(EPOCH FROM (NOW() - received_at))::int AS age_s FROM stripe_events "
        "WHERE status <> 'processed' AND received_at > NOW() - INTERVAL '14 days' "
        "ORDER BY received_at LIMIT 20")


def _src_cost_attribution() -> list[dict]:
    from api.ops_v2 import costs as _costs  # noqa: PLC0415
    h = _costs.attribution_health_cached()
    return [h] if isinstance(h, dict) and h.get("alert") else []


def _src_prompt_cache() -> list[dict]:
    from api.ops_v2 import cache_health as _ch  # noqa: PLC0415
    h = _ch.health_cached()
    return [h] if isinstance(h, dict) and h.get("alert") else []


def _src_brain() -> list[dict]:
    from api.ops_v2 import brain_health as _bh  # noqa: PLC0415
    return _bh.attention_items()


def _src_unpriced_models() -> list[dict]:
    from api.ops_v2 import model_prices as _mp  # noqa: PLC0415
    return _mp.unpriced_cached()


def _src_memory_health() -> list[dict]:
    """Phase 8: a memory / Jev subsystem that failed or went dead under traffic."""
    from api.ops_v2 import memory_health as _mh  # noqa: PLC0415
    return _mh.attention_items()


SOURCES = {
    "stuck_specs": _src_stuck, "failed_specs": _src_failed, "approvals": _src_approval,
    "jobs": _src_jobs, "inbound": _src_inbound, "inbox": _src_inbox,
    "incidents": _src_incidents, "stripe": _src_stripe, "project_infra": _src_project_infra,
    "cost_attribution": _src_cost_attribution, "prompt_cache": _src_prompt_cache,
    "unpriced_models": _src_unpriced_models, "project_gate_stuck": _src_project_gate_stuck,
    "memory_health": _src_memory_health,
    "brain": _src_brain,
}


def build_items(data: dict[str, Any]) -> list[dict]:
    """Pure: source rows → attention items (sorted danger-first, then oldest)."""
    out: list[dict] = []

    def add(**kw):
        kw.setdefault("tenant_id", None)
        kw.setdefault("tenant_name", None)
        kw.setdefault("count", 1)
        out.append(kw)

    for r in _ok(data.get("stuck_specs")):
        age = int(r.get("age_s") or 0)
        add(key=f"spec_stuck:{r['id']}", kind="stuck_spec",
            severity="danger" if age > 3600 else "warn",
            title=r.get("title") or r["id"], detail=f"{r.get('state')} · silent", age_s=age,
            href=f"/specs/{r['id']}", tenant_id=r.get("tenant_id"), tenant_name=r.get("tenant_name"),
            action="heal", ref=r["id"])
    for r in _ok(data.get("failed_specs")):
        add(key=f"spec_failed:{r['id']}", kind="failed_spec", severity="warn",
            title=r.get("title") or r["id"], detail=str(r.get("state")), age_s=int(r.get("age_s") or 0),
            href=f"/specs/{r['id']}", tenant_id=r.get("tenant_id"), tenant_name=r.get("tenant_name"),
            ref=r["id"])
    for r in _ok(data.get("approvals")):
        add(key=f"spec_approval:{r['id']}", kind="approval_wait", severity="purple",
            title=r.get("title") or r["id"], detail="waiting for the customer to approve",
            age_s=int(r.get("age_s") or 0), href=f"/specs/{r['id']}",
            tenant_id=r.get("tenant_id"), tenant_name=r.get("tenant_name"), ref=r["id"])
    for r in _ok(data.get("jobs")):
        dead = r.get("status") == "dead"
        add(key=f"job:{r['id']}", kind="dead_job" if dead else "lease_expired",
            severity="danger" if dead else "warn",
            title=f"{r.get('job_type')} {'dead-lettered' if dead else 'lease expired'}",
            detail=(r.get("error") or f"attempts {r.get('attempts')}/{r.get('max_attempts')}"),
            age_s=int(r.get("age_s") or 0), href="/jobs?status=" + ("dead" if dead else "leased"),
            tenant_id=r.get("tenant_id"), tenant_name=r.get("tenant_name"), ref=r["id"])
    for r in _ok(data.get("inbound")):
        n = int(r.get("n") or 0)
        pk = person_key(r.get("phone") or "")
        add(key=f"inbound:{pk}", kind="no_reply", severity="danger",
            title=f"{c.mask_phone(r.get('phone'))} — {n} message{'s' if n != 1 else ''} with no reply",
            detail=("dropped by the stale sweep" if r.get("stale_marked") else "never processed")
            + (f" · {r['last_error']}" if r.get("last_error") else ""),
            age_s=int(r.get("age_s") or 0), href=f"/outbox?key=msg:{r.get('last_id')}",
            count=n, ref=str(r.get("last_id")), channel=r.get("channel"))
    for r in _ok(data.get("inbox")):
        failed = r.get("status") == "failed"
        n = int(r.get("n") or 0)
        add(key=f"inbox:{r.get('provider')}:{r.get('kind')}:{r.get('status')}", kind="inbox",
            severity="danger" if failed else "warn",
            title=f"{n} {r.get('provider')} {r.get('kind')} event{'s' if n != 1 else ''} "
                  + ("failed" if failed else "waiting > 5 min"),
            detail=r.get("last_error") or "", age_s=int(r.get("age_s") or 0),
            href="/jobs#inbox", count=n, ref=str(r.get("last_id")))
    for r in _ok(data.get("incidents")):
        gate = str(r.get("fingerprint") or "").startswith("gate_invariant:")
        add(key=f"incident:{r['id']}", kind="gate_invariant" if gate else "incident",
            severity="danger" if gate else "warn",
            title=r.get("title") or f"incident {r['id']}", detail=f"{r.get('level')} · ×{r.get('count')}",
            age_s=int(r.get("age_s") or 0), href="/incidents",
            tenant_id=r.get("tenant_id") or None, tenant_name=r.get("tenant_name"),
            count=int(r.get("count") or 1), ref=str(r["id"]))
    for r in _ok(data.get("project_infra")):
        add(key=f"project_infra:{r['id']}", kind="project_infra", severity="danger",
            title=f"Project step stopped by infra after {r.get('attempts') or '?'} automatic "
                  f"retries — {r.get('title') or r['id']}",
            detail=f"{r.get('kind') or 'infra'} · step {r.get('subject_key')} · "
                   f"{r.get('initiative_id')} · the owner sees 🔁 Try again",
            age_s=int(r.get("age_s") or 0), href=f"/projects/{r.get('initiative_id')}",
            tenant_id=r.get("tenant_id"), tenant_name=r.get("tenant_name"), ref=str(r["id"]))
    for r in _ok(data.get("project_gate_stuck")):
        add(key=f"project_gate_stuck:{r['id']}", kind="project_gate_stuck", severity="danger",
            title=f"Project blocked by a decision the owner never saw — {r.get('title') or r['id']}",
            detail=f"{r.get('decision_type')} · {r.get('initiative_id')} · no card delivered, "
                   "not queued — work waits on it (gate invariant)",
            age_s=int(r.get("age_s") or 0), href=f"/projects/{r.get('initiative_id')}",
            tenant_id=r.get("tenant_id"), tenant_name=r.get("tenant_name"), ref=str(r["id"]))
    for r in _ok(data.get("stripe")):
        add(key=f"stripe:{r['id']}", kind="stripe", severity="danger",
            title=f"Stripe {r.get('event_type')} not settled", detail=f"{r.get('status')} · attempts {r.get('attempts')}",
            age_s=int(r.get("age_s") or 0), href="/costs", tenant_id=r.get("tenant_id"),
            ref=str(r["id"]))
    for r in _ok(data.get("cost_attribution")):
        top = (r.get("top_paths") or [{}])[0]
        add(key="cost_attribution:24h", kind="cost_attribution", severity="warn",
            title=f"{r.get('unattributed_pct')}% of the last 24 h cost has no tenant "
                  f"(> {r.get('threshold_pct')}%)",
            detail=f"${r.get('unattributed_usd')} · top path {top.get('src') or '?'}",
            age_s=0, href="/costs", count=int(r.get("unattributed_calls") or 0),
            ref="24h")
    for r in _ok(data.get("prompt_cache")):
        add(key="prompt_cache:24h", kind="prompt_cache", severity="warn",
            title=f"Prompt cache hit {r.get('hit_pct')}% on agent loops (24 h, target ≥ {r.get('threshold_pct'):g}%)",
            detail=(f"{int(r.get('input_tokens') or 0):,} input tokens · {int(r.get('cache_read_tokens') or 0):,} "
                    f"read from cache · {int(r.get('cache_write_tokens') or 0):,} written — a cached prefix "
                    "changes between rounds (timestamp/id/order) or breakpoints went missing"),
            age_s=0, href="/costs?group=stage", count=int(r.get("calls") or 0), ref="24h")
    for r in _ok(data.get("unpriced_models")):
        pending = r.get("pending")
        add(key=f"unpriced_model:{r.get('model')}", kind="unpriced_model", severity="warn",
            title=f"Model {r.get('model')} has no price entry — booked at the $3/$15 default",
            detail=(f"{int(r.get('calls') or 0):,} calls · ${r.get('usd')} in 7 d · "
                    + (f"pending: {pending}" if pending
                       else "add it to cost/pricing.py (+ model_pricing) and backfill")),
            age_s=0, href="/costs?group=model", count=int(r.get("calls") or 0),
            ref=str(r.get("model")))
    for r in _ok(data.get("memory_health")):
        add(key=f"memory_health:{r.get('subsystem')}", kind="memory_health", severity="danger",
            title=f"Squad memory: '{r.get('subsystem')}' is down — " + "; ".join(r.get("why") or [])[:160],
            detail=(f"{int(r.get('n24') or 0)} events in 24 h · {int(r.get('n14') or 0)} in 14 d · "
                    f"{int(r.get('err24') or 0)} errors"),
            age_s=int(r.get("last_age_s") or 0), href="/quality#memory",
            count=int(r.get("err24") or 0) or 1, ref=str(r.get("subsystem")))
    for r in _ok(data.get("brain")):
        add(key=f"brain:{r.get('subsystem')}", kind="brain", severity="danger",
            title=f"Code brain — {r.get('subsystem')} is RED (Squad plans on stale/missing code knowledge)",
            detail=" · ".join(r.get("reasons") or [])[:400], age_s=0, href="/infra/indexing",
            ref=str(r.get("subsystem")))
    out.sort(key=lambda i: (SEVERITY_ORDER.get(i["severity"], 9), -int(i.get("age_s") or 0)))
    return out


def _ok(v: Any) -> list:
    return v if isinstance(v, list) else []


def collect() -> dict:
    data = {name: c.section(name, fn) for name, fn in SOURCES.items()}
    items = build_items(data)
    errors = {k: v["error"] for k, v in data.items() if isinstance(v, dict) and "error" in v}
    counts: dict[str, int] = {}
    for i in items:
        counts[i["severity"]] = counts.get(i["severity"], 0) + 1
    return {"items": items, "counts": counts, "total": len(items),
            "source_errors": errors, "sources": list(SOURCES)}


def attention_cached() -> dict:
    return c.cached("attention", 10, collect)
