"""Spec lifecycle ops console — full monitor + control surface for the
admin app.

The "Sessions" admin page is session-level (chat lifecycle); this module
is spec-level (work lifecycle). The two views answer different
operational questions:

  Sessions  — "is this customer's WhatsApp/Slack thread alive?"
  Specs     — "is this work going to ship?"

Read-only views (powering the 4 sidebar tabs):
  GET /api/admin/specs/lifecycle?status={live|stuck|zombie|failed|all}
  GET /api/admin/specs/{spec_id}/detail

Control actions (every one is destructive — confirm dialog on the UI):
  POST /api/admin/specs/{spec_id}/force-cancel
  POST /api/admin/specs/{spec_id}/release-workspace
  POST /api/admin/milestones/{ms_id}/force-retry
  POST /api/admin/milestones/{ms_id}/mark-failed
  POST /api/admin/milestones/{ms_id}/open-pr

Every action writes an audit_log row keyed by the operator's token so
the trail of "who force-cancelled what at 02:14" is recoverable.
"""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Request

# Reuse the admin token guard from the main admin module to keep
# auth semantics identical across all admin endpoints.
from api.admin import verify_admin_token
from routers.auth import verify_super_admin

router = APIRouter()


# ─────────────────────────────────────────────────────────────────────
# Thresholds — all expressed in seconds.
#
# "Stuck"  — non-terminal spec whose session OR claimed milestone has
#            been silent past these limits. Tuned generously: a healthy
#            executor heartbeats every ~30s, so 10 min of silence is
#            clearly a stall, not a slow LLM round.
# "Zombie" — milestone is `complete` with branch+commit but pr_url
#            NULL. This pattern is independent of time — the moment
#            we observe it, the PR-open step has already failed. The
#            5-min grace is for the legitimate race window where
#            finalize is still mid-API-call.
# "Failed" — spec landed in a terminal failure state within the last
#            48h. Older entries are out of the operator's window of
#            interest; pull from /api/admin/specs/recent for archaeology.
# ─────────────────────────────────────────────────────────────────────
STUCK_SPEC_IDLE_SECONDS = 600       # 10 minutes
STUCK_MS_HEARTBEAT_SECONDS = 600    # 10 minutes
ZOMBIE_GRACE_SECONDS = 300          # 5 minutes
FAILED_WINDOW_SECONDS = 48 * 3600   # 48 hours

# Terminal spec/milestone states we never surface as "live" or "stuck".
from api.ops_audit import audited
from v2.states import SPEC_TERMINAL as _SPEC_TERMINAL  # was stale: missing generation_failed + no_changes_needed (P0.2)

_MS_TERMINAL = ("complete", "cancelled", "skipped", "failed")


# ─────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────

def _serialize(row: dict) -> dict:
    """Convert datetime/UUID values to JSON-safe scalars in place."""
    out = dict(row)
    for k, v in list(out.items()):
        if v is None:
            continue
        if hasattr(v, "isoformat"):
            out[k] = v.isoformat()
        elif hasattr(v, "hex") and not isinstance(v, (str, bytes)):
            # psycopg2 returns uuid.UUID for some columns; stringify.
            try:
                out[k] = str(v)
            except Exception:
                pass
    return out


def _audit(operator: str, action: str, target_kind: str, target_id: str, payload: dict | None = None) -> None:
    """Write an audit row for any control action. Best-effort — never
    raises out of the request.

    Schema reality (verified 2026-06-07 against prod):
      audit_log columns are: id, timestamp, project_id, actor,
      actor_name, action, target (single column — kind/id collapsed),
      details (jsonb), channel, status.
    Pre-fix this helper wrote to `target_kind` / `target_id` /
    `payload` / `created_at` — none of which exist. Every audit
    write since the heal endpoint shipped has silently failed
    (caught by the except below; the action itself succeeded but
    the audit trail was empty). Fixed by writing to the real
    column names.
    """
    try:
        import db as _db
        with _db.get_cursor() as cur:
            cur.execute(
                """
                INSERT INTO audit_log
                    (actor, action, target, details, timestamp)
                VALUES (%s, %s, %s, %s::jsonb, NOW())
                """,
                (
                    operator[:200],
                    action[:100],
                    f"{target_kind}/{target_id}"[:200],
                    __import__("json").dumps(payload or {}),
                ),
            )
    except Exception as e:
        # Audit failure must NEVER block the action — log loud, move on.
        print(f"[admin_specs_lifecycle] audit write failed: {e}", flush=True)


def _operator_handle(request) -> str:
    """Identify the operator behind the request. Falls back to the
    admin token hash when no session cookie is present (script
    callers, automated tooling)."""
    try:
        session_token = request.cookies.get("session") if request else None
        if session_token:
            from api.auth import get_session
            sess = get_session(session_token)
            if sess:
                return f"{sess.get('email') or sess.get('user_id') or 'admin'}"
    except Exception:
        pass
    try:
        from security.admin_credentials import service_actor
        svc = service_actor(request) if request else None
        if svc:
            return svc
    except Exception as e:
        import logging
        logging.getLogger(__name__).debug("service actor lookup failed: %s", type(e).__name__)
    return "admin_token"


# ─────────────────────────────────────────────────────────────────────
# Read views
# ─────────────────────────────────────────────────────────────────────

@router.get("/api/admin/specs/lifecycle", dependencies=[Depends(verify_super_admin)])
async def specs_lifecycle(
    status: str = "live",
    tenant_id: str | None = None,
    limit: int = 100,
):
    """Returns specs matching the requested lifecycle bucket.

    Buckets:
      - live    — spec.state NOT in terminal; spec.updated_at fresh.
      - stuck   — spec.state NOT in terminal; spec OR any claimed
                  milestone hasn't heartbeat'd in STUCK_*_SECONDS.
      - zombie  — milestone.status=complete with pr_branch AND
                  commit_sha SET but pr_url NULL, older than
                  ZOMBIE_GRACE_SECONDS. The defining "ms_9e89f30b3d4"
                  shape: work pushed, PR never opened.
      - failed  — spec.state in ('failed','partial_success') within
                  FAILED_WINDOW_SECONDS.
      - all     — every non-cancelled spec in the last 48h.

    Each row is enriched with milestone counts + the worst-case
    metric for the bucket (oldest stuck heartbeat, oldest zombie age,
    etc.) so the list view can sort by severity without a second
    round-trip.
    """
    import db as _db

    status = (status or "live").lower().strip()
    if status not in ("live", "stuck", "zombie", "failed", "all"):
        raise HTTPException(status_code=400, detail=f"unknown status: {status!r}")
    limit = max(1, min(int(limit or 100), 500))

    # Build the bucket-specific WHERE + ORDER. The base SELECT shape
    # is shared so the frontend gets uniform rows back regardless of
    # which tab it's on.
    base_select = """
        SELECT
            s.id, s.tenant_id, s.workspace_id, s.session_id,
            s.state, s.created_at, s.updated_at, s.user_message,
            s.scope_hint,
            EXTRACT(EPOCH FROM (NOW() - s.updated_at))::int AS idle_seconds,
            -- 2026-06-05: the tenants column is `name`, not the
            -- legacy alias-style column some other modules used.
            -- Pre-fix, every /api/admin/specs/lifecycle?status=* call
            -- 500'd with "column does not exist", the API returned
            -- ok=false + empty specs, and every Specs tab (live /
            -- stuck / zombie / failed / all) rendered the empty-
            -- state card. Alias preserved so the frontend
            -- SpecRow.tenant_name contract is unchanged.
            t.name AS tenant_name,
            (SELECT COUNT(*) FROM todos td WHERE td.spec_id = s.id) AS todo_count,
            (SELECT COUNT(*) FROM milestones m
                JOIN todos td ON td.id = m.todo_id
                WHERE td.spec_id = s.id) AS milestone_count,
            (SELECT COUNT(*) FROM milestones m
                JOIN todos td ON td.id = m.todo_id
                WHERE td.spec_id = s.id AND m.status = 'complete') AS milestone_complete_count,
            (SELECT COUNT(*) FROM milestones m
                JOIN todos td ON td.id = m.todo_id
                WHERE td.spec_id = s.id AND m.status = 'complete'
                  AND (m.pr_url IS NULL OR m.pr_url = '')
                  AND m.pr_branch IS NOT NULL AND m.pr_branch != ''
                  AND m.commit_sha IS NOT NULL AND m.commit_sha != ''
                  AND m.updated_at < NOW() - INTERVAL '%s seconds'
            ) AS zombie_milestone_count,
            (SELECT MAX(EXTRACT(EPOCH FROM (NOW() - m.heartbeat_at))::int)
                FROM milestones m
                JOIN todos td ON td.id = m.todo_id
                WHERE td.spec_id = s.id
                  AND m.claimed_at IS NOT NULL
                  AND m.status NOT IN ('complete','cancelled','skipped','failed')
            ) AS max_claimed_ms_stale_seconds
        FROM specs s
        LEFT JOIN tenants t ON t.id = s.tenant_id
    """

    where_parts = []
    params: list[Any] = [ZOMBIE_GRACE_SECONDS]  # zombie_milestone_count subquery

    if status == "live":
        where_parts.append(f"s.state NOT IN ({','.join(['%s'] * len(_SPEC_TERMINAL))})")
        params.extend(_SPEC_TERMINAL)
        where_parts.append("s.updated_at > NOW() - INTERVAL '%s seconds'")
        params.append(STUCK_SPEC_IDLE_SECONDS)
        order_clause = "ORDER BY s.updated_at DESC"
    elif status == "stuck":
        # Non-terminal spec where EITHER session-level idle is past
        # threshold OR a claimed milestone hasn't heartbeat'd recently.
        where_parts.append(f"s.state NOT IN ({','.join(['%s'] * len(_SPEC_TERMINAL))})")
        params.extend(_SPEC_TERMINAL)
        where_parts.append(
            "(s.updated_at < NOW() - INTERVAL '%s seconds'"
            " OR EXISTS (SELECT 1 FROM milestones m2"
            "    JOIN todos td2 ON td2.id = m2.todo_id"
            "    WHERE td2.spec_id = s.id"
            "      AND m2.claimed_at IS NOT NULL"
            "      AND m2.status NOT IN ('complete','cancelled','skipped','failed')"
            "      AND (m2.heartbeat_at IS NULL"
            "           OR m2.heartbeat_at < NOW() - INTERVAL '%s seconds')))"
        )
        params.append(STUCK_SPEC_IDLE_SECONDS)
        params.append(STUCK_MS_HEARTBEAT_SECONDS)
        # Sort worst-first so the most-stuck spec is at the top.
        order_clause = "ORDER BY idle_seconds DESC NULLS LAST"
    elif status == "zombie":
        # Spec has ≥1 zombie milestone (complete-no-PR past grace).
        where_parts.append(
            "EXISTS (SELECT 1 FROM milestones m2"
            "   JOIN todos td2 ON td2.id = m2.todo_id"
            "   WHERE td2.spec_id = s.id"
            "     AND m2.status = 'complete'"
            "     AND (m2.pr_url IS NULL OR m2.pr_url = '')"
            "     AND m2.pr_branch IS NOT NULL AND m2.pr_branch != ''"
            "     AND m2.commit_sha IS NOT NULL AND m2.commit_sha != ''"
            "     AND m2.updated_at < NOW() - INTERVAL '%s seconds')"
        )
        params.append(ZOMBIE_GRACE_SECONDS)
        order_clause = "ORDER BY zombie_milestone_count DESC, s.updated_at DESC"
    elif status == "failed":
        where_parts.append("s.state IN ('failed','partial_success')")
        where_parts.append("s.updated_at > NOW() - INTERVAL '%s seconds'")
        params.append(FAILED_WINDOW_SECONDS)
        order_clause = "ORDER BY s.updated_at DESC"
    else:  # all
        where_parts.append("s.state <> 'cancelled'")
        where_parts.append("s.created_at > NOW() - INTERVAL '48 hours'")
        order_clause = "ORDER BY s.created_at DESC"

    if tenant_id:
        where_parts.append("s.tenant_id = %s")
        params.append(tenant_id)

    sql = (
        base_select
        + " WHERE " + " AND ".join(where_parts)
        + " " + order_clause
        + " LIMIT %s"
    )
    params.append(limit)

    try:
        with _db.get_cursor() as cur:
            cur.execute(sql, params)
            rows = [_serialize(dict(r)) for r in (cur.fetchall() or [])]
    except Exception as e:
        return {"ok": False, "error": str(e)[:500], "specs": []}

    return {
        "ok": True,
        "status": status,
        "specs": rows,
        "total": len(rows),
        "thresholds": {
            "stuck_spec_idle_seconds": STUCK_SPEC_IDLE_SECONDS,
            "stuck_ms_heartbeat_seconds": STUCK_MS_HEARTBEAT_SECONDS,
            "zombie_grace_seconds": ZOMBIE_GRACE_SECONDS,
            "failed_window_seconds": FAILED_WINDOW_SECONDS,
        },
    }


@router.get("/api/admin/specs/{spec_id}/detail", dependencies=[Depends(verify_super_admin)])
async def spec_detail(spec_id: str):
    """Everything-you-need-to-decide for one spec.

    Includes:
      - spec row + linked session
      - all todos, in order
      - all milestones (per todo), with heartbeat age + claim
        fingerprint + the data JSONB (last_error, no_diff_reason,
        cancel_reason)
      - the spec's cost rows (LLM activity), up to a 500-row safety cap
        so the costs[] sum matches the true spec cost
      - the most recent 20 audit rows for this spec (operator
        actions + state transitions)
    """
    import db as _db

    try:
        with _db.get_cursor() as cur:
            cur.execute(
                """
                SELECT s.*, t.name AS tenant_name,
                       EXTRACT(EPOCH FROM (NOW() - s.updated_at))::int AS idle_seconds
                FROM specs s
                LEFT JOIN tenants t ON t.id = s.tenant_id
                WHERE s.id = %s
                """,
                (spec_id,),
            )
            spec_row = cur.fetchone()
            if not spec_row:
                raise HTTPException(status_code=404, detail=f"spec {spec_id} not found")
            spec = _serialize(dict(spec_row))

            cur.execute(
                """
                SELECT * FROM v2_sessions WHERE id = %s
                """,
                (spec.get("session_id") or "",),
            )
            session_row = cur.fetchone()
            session = _serialize(dict(session_row)) if session_row else None

            cur.execute(
                """
                SELECT id, spec_id, order_idx, state, created_at, updated_at
                FROM todos WHERE spec_id = %s ORDER BY order_idx
                """,
                (spec_id,),
            )
            todos = [_serialize(dict(r)) for r in (cur.fetchall() or [])]

            cur.execute(
                """
                SELECT m.id, m.todo_id, m.status, m.title, m.project_id,
                       m.claimed_at, m.heartbeat_at, m.claim_fingerprint,
                       m.pr_url, m.pr_branch, m.commit_sha, m.data,
                       m.added_at AS created_at, m.updated_at,
                       EXTRACT(EPOCH FROM (NOW() - m.heartbeat_at))::int AS heartbeat_age_seconds,
                       t.order_idx AS todo_order_idx
                FROM milestones m
                JOIN todos t ON t.id = m.todo_id
                WHERE t.spec_id = %s
                ORDER BY t.order_idx, m.id
                """,
                (spec_id,),
            )
            milestones = []
            for r in (cur.fetchall() or []):
                row = _serialize(dict(r))
                # Mark the zombie shape inline so the frontend can
                # render a badge without re-deriving the rule.
                row["is_zombie"] = bool(
                    row.get("status") == "complete"
                    and not (row.get("pr_url") or "")
                    and (row.get("pr_branch") or "")
                    and (row.get("commit_sha") or "")
                )
                milestones.append(row)

            # LIMIT was 50 — but a normal spec emits ~90 cost rows
            # (analysis + planning + execution), so `ORDER BY ts DESC
            # LIMIT 50` dropped the ~40 OLDEST rows and made the
            # summed-from-costs[] figure undercount the true spec cost by
            # ~36% vs session.cost_cents_running. Raise to 500 (a hard
            # safety cap, not a window) so the rollup is complete.
            cur.execute(
                """
                SELECT id, ts, model, stage, amount_cents,
                       input_tokens, output_tokens, latency_ms, kind
                FROM costs
                WHERE spec_id = %s
                ORDER BY ts DESC
                LIMIT 500
                """,
                (spec_id,),
            )
            costs = [_serialize(dict(r)) for r in (cur.fetchall() or [])]

            # Audit rows scoped to this spec OR any of its milestones.
            # NOTE: audit_log uses a single `target` TEXT column shaped as
            # `<kind>/<id>` (see admin_specs_lifecycle._audit), and the
            # timestamp column is `timestamp`, not `created_at`. We alias
            # back to the names the frontend already consumes so the
            # contract stays unchanged.
            ms_ids = [m["id"] for m in milestones]
            audit_rows: list[dict] = []
            if spec_id or ms_ids:
                spec_target = f"spec/{spec_id}"
                ms_targets = [f"milestone/{mid}" for mid in (ms_ids or [])] or [""]
                cur.execute(
                    """
                    SELECT id, actor, action,
                           SPLIT_PART(target, '/', 1) AS target_kind,
                           SUBSTRING(target FROM POSITION('/' IN target) + 1) AS target_id,
                           details AS payload,
                           timestamp AS created_at
                    FROM audit_log
                    WHERE target = %s
                       OR target = ANY(%s)
                    ORDER BY timestamp DESC LIMIT 30
                    """,
                    (spec_target, ms_targets),
                )
                audit_rows = [_serialize(dict(r)) for r in (cur.fetchall() or [])]

            # Contract-Engine receipt (2026-07-05): which contract mechanisms
            # acted on this spec (treaty catch / diff-vs-diff net / reconcile /
            # registry write / grounding / compile) — the queryable proof the
            # engine did something, keyed by spec_id in pipeline_events.
            contract_events: list[dict] = []
            try:
                cur.execute(
                    """
                    SELECT ts, stage, ok, detail
                    FROM pipeline_events
                    WHERE spec_id = %s AND kind = 'contract'
                    ORDER BY ts ASC
                    """,
                    (spec_id,),
                )
                contract_events = [_serialize(dict(r)) for r in (cur.fetchall() or [])]
            except Exception as _ce_err:
                print(
                    f"[admin] contract_events read failed for {spec_id[:14]} "
                    f"(non-fatal): {type(_ce_err).__name__}",
                    flush=True,
                )
                contract_events = []
    except HTTPException:
        raise
    except Exception as e:
        return {"ok": False, "error": str(e)[:500]}

    return {
        "ok": True,
        "spec": spec,
        "session": session,
        "todos": todos,
        "milestones": milestones,
        "costs": costs,
        "audit": audit_rows,
        "contract_events": contract_events,
    }


# ─────────────────────────────────────────────────────────────────────
# Control actions
#
# Every action follows the same shape:
#   1. Validate the target row exists + is in a state where the
#      action is meaningful (don't force-cancel an already-completed
#      spec; don't open-PR a milestone that already has one).
#   2. Mutate the DB.
#   3. Write an audit_log row keyed by operator + action + target.
#   4. Return {ok: True, ...} with the post-action shape.
# ─────────────────────────────────────────────────────────────────────

@router.post("/api/admin/specs/{spec_id}/force-cancel", dependencies=[Depends(verify_super_admin)])
async def force_cancel_spec(
    spec_id: str,
    request: Request,
    request_body: Optional[dict] = Body(default=None),
):
    """Force every non-terminal milestone under `spec_id` to cancelled
    + flip the spec itself to `cancelled`. Used when a spec is stuck
    in `executing` past any reasonable retry window.

    Body (optional): {"reason": "operator note"}

    The shared `cascade_cancel_to_milestones` primitive handles the
    milestone fan-out (same code-path used by the normal customer
    cancel flow, so behavior is identical)."""
    import db as _db
    from v2.cancellation import cascade_cancel_to_milestones

    reason = ((request_body or {}).get("reason") or "").strip() or "operator_force_cancel"

    try:
        with _db.get_cursor() as cur:
            cur.execute("SELECT id, state FROM specs WHERE id = %s", (spec_id,))
            spec_row = cur.fetchone()
            if not spec_row:
                raise HTTPException(status_code=404, detail=f"spec {spec_id} not found")
            if (spec_row.get("state") or "") in _SPEC_TERMINAL:
                # Idempotent — already terminal, nothing to do.
                return {"ok": True, "noop": True, "current_state": spec_row["state"]}

            # 1. Cascade-cancel every non-terminal milestone.
            ms_cancelled = cascade_cancel_to_milestones(spec_id, reason=reason)

            # 2. Flip the spec row itself.
            cur.execute(
                """
                UPDATE specs SET state = 'cancelled', updated_at = NOW()
                WHERE id = %s
                """,
                (spec_id,),
            )

            # 3. Also flip the v2_session so the customer flow exits
            # cleanly (the resumer otherwise resurrects the spec).
            cur.execute(
                """
                UPDATE v2_sessions SET state = 'cancelled', updated_at = NOW()
                WHERE id = (SELECT session_id FROM specs WHERE id = %s)
                  AND state NOT IN ('completed','failed','cancelled','expired')
                """,
                (spec_id,),
            )
    except HTTPException:
        raise
    except Exception as e:
        return {"ok": False, "error": str(e)[:500]}

    _audit(
        operator=_operator_handle(request),
        action="force_cancel_spec",
        target_kind="spec",
        target_id=spec_id,
        payload={"reason": reason, "milestones_cancelled": ms_cancelled},
    )
    return {"ok": True, "milestones_cancelled": ms_cancelled, "reason": reason}


@router.post("/api/admin/specs/{spec_id}/release-workspace", dependencies=[Depends(verify_super_admin)])
async def release_workspace(spec_id: str, request: Request):
    """Clear the workspace claim on a spec so the workspace pool can
    re-issue it on a healthy host. The L-heavy pool keeps a per-host
    local checkout; if the host that owned the checkout died with
    a spec in flight, the workspace stays "claimed" forever and the
    spec can never resume."""
    import db as _db
    try:
        with _db.get_cursor() as cur:
            cur.execute("SELECT id, workspace_id FROM specs WHERE id = %s", (spec_id,))
            spec_row = cur.fetchone()
            if not spec_row:
                raise HTTPException(status_code=404, detail=f"spec {spec_id} not found")
            ws_id = spec_row.get("workspace_id") or ""
            if not ws_id:
                return {"ok": True, "noop": True, "reason": "spec has no workspace_id"}

            # Releasing the host claim — null the last_used_host so the
            # pool's "is this checkout on the live host?" gate fails
            # and a fresh clone happens on the next claim.
            cur.execute(
                """
                UPDATE workspaces SET last_used_host = NULL, last_used_at = NULL
                WHERE id = %s
                """,
                (ws_id,),
            )
    except HTTPException:
        raise
    except Exception as e:
        return {"ok": False, "error": str(e)[:500]}

    _audit(
        operator=_operator_handle(request),
        action="release_workspace",
        target_kind="spec",
        target_id=spec_id,
        payload={"workspace_id": ws_id},
    )
    return {"ok": True, "workspace_id": ws_id}


@router.post("/api/admin/milestones/{ms_id}/force-retry", dependencies=[Depends(verify_super_admin)])
async def force_retry_milestone(ms_id: str, request: Request):
    """Clear the milestone's claim + flip back to planning so the
    recovery sweep / resumer picks it up. Used when a milestone is
    stuck in `executing`/`planning` with a stale heartbeat — the
    executor host is dead and the work needs to migrate."""
    import db as _db
    try:
        with _db.get_cursor() as cur:
            cur.execute(
                """
                SELECT id, status, claimed_at, heartbeat_at,
                       claim_fingerprint
                FROM milestones WHERE id = %s
                """,
                (ms_id,),
            )
            ms_row = cur.fetchone()
            if not ms_row:
                raise HTTPException(status_code=404, detail=f"milestone {ms_id} not found")
            if (ms_row.get("status") or "") in _MS_TERMINAL:
                return {"ok": True, "noop": True, "current_status": ms_row["status"]}

            cur.execute(
                """
                UPDATE milestones SET
                    status = 'planning',
                    claimed_at = NULL,
                    heartbeat_at = NULL,
                    claim_fingerprint = NULL,
                    updated_at = NOW()
                WHERE id = %s
                """,
                (ms_id,),
            )
    except HTTPException:
        raise
    except Exception as e:
        return {"ok": False, "error": str(e)[:500]}

    _audit(
        operator=_operator_handle(request),
        action="force_retry_milestone",
        target_kind="milestone",
        target_id=ms_id,
        payload={"prior_status": ms_row.get("status"), "prior_fingerprint": (ms_row.get("claim_fingerprint") or "")[:30]},
    )
    return {"ok": True, "prior_status": ms_row.get("status")}


@router.post("/api/admin/milestones/{ms_id}/mark-failed", dependencies=[Depends(verify_super_admin)])
async def mark_milestone_failed(
    ms_id: str,
    request: Request,
    request_body: Optional[dict] = Body(default=None),
):
    """Mark a milestone failed + clear its claim. Used when the
    operator has confirmed the work is unrecoverable (e.g. the branch
    was force-pushed away, the project was deleted, the customer
    abandoned the conversation).

    Body (optional): {"reason": "why"}
    """
    import db as _db
    reason = ((request_body or {}).get("reason") or "operator_mark_failed").strip()
    try:
        with _db.get_cursor() as cur:
            cur.execute("SELECT id, status FROM milestones WHERE id = %s", (ms_id,))
            ms_row = cur.fetchone()
            if not ms_row:
                raise HTTPException(status_code=404, detail=f"milestone {ms_id} not found")
            if (ms_row.get("status") or "") in _MS_TERMINAL:
                return {"ok": True, "noop": True, "current_status": ms_row["status"]}

            cur.execute(
                """
                UPDATE milestones SET
                    status = 'failed',
                    claimed_at = NULL,
                    heartbeat_at = NULL,
                    claim_fingerprint = NULL,
                    data = COALESCE(data, '{}'::jsonb)
                           || jsonb_build_object('last_error', %s, 'operator_marked_at', to_jsonb(NOW()::text)),
                    updated_at = NOW()
                WHERE id = %s
                """,
                (reason[:500], ms_id),
            )
    except HTTPException:
        raise
    except Exception as e:
        return {"ok": False, "error": str(e)[:500]}

    _audit(
        operator=_operator_handle(request),
        action="mark_milestone_failed",
        target_kind="milestone",
        target_id=ms_id,
        payload={"reason": reason},
    )
    return {"ok": True, "reason": reason}


@router.post("/api/admin/milestones/{ms_id}/open-pr", dependencies=[Depends(verify_super_admin)])
async def open_pr_for_zombie_milestone(ms_id: str, request: Request):
    """Open the PR for a complete-no-PR ("zombie") milestone. The
    branch + commit are already on the remote, so this is just the
    missing API call. Reuses `_open_pr_after_final_approval` so the
    PR title/body/labels match exactly what the normal pipeline
    would have produced — no operator-side divergence.

    2026-07-10: the load-context + open-PR + persist-URL body was
    lifted verbatim into `v2.orchestration.finalize_recovery` so the
    periodic sweep (recovery_agent._reconcile_finalize_zombies) can run
    the EXACT same recovery automatically — no human /heal needed. This
    endpoint is now a thin wrapper: delegate, then audit + map the
    result onto the HTTP contract this route has always returned."""
    from v2.orchestration.finalize_recovery import (
        open_pr_for_zombie_milestone as _open_zombie_pr,
    )

    res = await _open_zombie_pr(ms_id)

    # Map the shared result onto this endpoint's historical HTTP contract.
    if res.get("error") == f"milestone {ms_id} not found":
        raise HTTPException(status_code=404, detail=f"milestone {ms_id} not found")
    if res.get("skipped"):
        raise HTTPException(
            status_code=409,
            detail="milestone has no pushed branch/commit — nothing to open a PR against",
        )

    if not res.get("ok"):
        _audit(
            operator=_operator_handle(request),
            action="open_pr_for_zombie_milestone",
            target_kind="milestone",
            target_id=ms_id,
            payload={"ok": False, "error": str(res.get("error", ""))[:500]},
        )
        return {"ok": False, "error": res.get("error") or "PR open returned no URL"}

    _audit(
        operator=_operator_handle(request),
        action="open_pr_for_zombie_milestone",
        target_kind="milestone",
        target_id=ms_id,
        payload={
            "ok": True,
            "pr_url": res.get("pr_url", ""),
            "branch": res.get("branch", ""),
            "noop": bool(res.get("noop")),
        },
    )
    return res


@router.post("/api/admin/specs/{spec_id}/heal", dependencies=[Depends(verify_super_admin), Depends(audited("spec.heal"))])
async def heal_spec(spec_id: str, request: Request):
    """Diagnose-then-act recovery for one spec.

    Inspects the spec + its milestones + workspace state, picks the
    FIRST applicable idempotent recovery primitive, and runs it
    inline (no cron wait). The same primitives the hourly recovery
    cron uses — just on demand and scoped to one spec.

    Priority order (highest-impact first, all idempotent — never
    destructive; mark-failed and force-cancel stay on their own
    dedicated buttons):

      1. zombie milestone(s)        → open PR for each (force_open_pr)
      2. partial-success bug        → promote ok=False+has-evidence rows
      3. stale claimed milestone    → reset claim (force-retry)
      4. cross-host workspace lock  → null last_used_host (release-workspace)
      5. otherwise                  → noop + diagnosis

    Returns:
      {
        ok: bool,
        diagnosis: str,          # human-readable summary
        action_taken: str,       # primitive name, or "noop"
        result: {...},           # primitive-specific result
        candidates_skipped: [],  # other primitives that didn't apply
      }
    """
    import db as _db

    operator = _operator_handle(request)
    candidates_skipped: list[str] = []

    try:
        with _db.get_cursor() as cur:
            cur.execute(
                """
                SELECT id, state, workspace_id, session_id, updated_at,
                       EXTRACT(EPOCH FROM (NOW() - updated_at))::int AS idle_seconds
                FROM specs WHERE id = %s
                """,
                (spec_id,),
            )
            spec_row = cur.fetchone()
            if not spec_row:
                raise HTTPException(status_code=404, detail=f"spec {spec_id} not found")
            spec = dict(spec_row)

            cur.execute(
                """
                SELECT m.id, m.status, m.pr_url, m.pr_branch, m.commit_sha,
                       m.claimed_at, m.heartbeat_at, m.claim_fingerprint,
                       m.data,
                       EXTRACT(EPOCH FROM (NOW() - m.heartbeat_at))::int AS heartbeat_age_seconds
                FROM milestones m
                JOIN todos t ON t.id = m.todo_id
                WHERE t.spec_id = %s
                """,
                (spec_id,),
            )
            milestones = [dict(r) for r in (cur.fetchall() or [])]
    except HTTPException:
        raise
    except Exception as e:
        return {"ok": False, "error": str(e)[:500]}

    if spec.get("state") in _SPEC_TERMINAL:
        return {
            "ok": True,
            "action_taken": "noop",
            "diagnosis": f"spec already terminal (state={spec.get('state')})",
            "result": {},
            "candidates_skipped": [],
        }

    # ── 1. Zombie milestone(s): complete + branch + commit + no PR ───
    zombie_ms = [
        m for m in milestones
        if (m.get("status") or "") == "complete"
        and not (m.get("pr_url") or "")
        and (m.get("pr_branch") or "")
        and (m.get("commit_sha") or "")
    ]
    if zombie_ms:
        opened = []
        failed = []
        for m in zombie_ms:
            try:
                res = await open_pr_for_zombie_milestone(m["id"], request)
                if res.get("ok"):
                    opened.append({"ms_id": m["id"], "pr_url": res.get("pr_url")})
                else:
                    failed.append({"ms_id": m["id"], "error": res.get("error", "unknown")})
            except Exception as e:
                failed.append({"ms_id": m["id"], "error": f"{type(e).__name__}: {str(e)[:200]}"})
        _audit(
            operator=operator, action="heal_spec",
            target_kind="spec", target_id=spec_id,
            payload={"primitive": "open_pr_zombie", "opened": opened, "failed": failed},
        )
        return {
            "ok": bool(opened),
            "action_taken": "open_pr_zombie",
            "diagnosis": (
                f"{len(zombie_ms)} milestone(s) complete with branch+commit "
                f"but no PR — finalize PR-open silently failed"
            ),
            "result": {"opened": opened, "failed": failed},
            "candidates_skipped": [],
        }
    candidates_skipped.append("open_pr_zombie (no zombie milestones)")

    # ── 2. Partial-success bug: ok=False + commit_sha + branch ───────
    # Phase-3 fix promoted these in finalize but rows from BEFORE that
    # fix may still be stuck. data.ok=False + commit_sha+branch means
    # the work shipped; recovery should re-open the PR.
    partial = []
    for m in milestones:
        data = m.get("data") or {}
        if isinstance(data, str):
            try:
                data = __import__("json").loads(data)
            except Exception:
                data = {}
        if (
            (m.get("status") or "") != "complete"
            and (m.get("pr_branch") or "")
            and (m.get("commit_sha") or "")
            and isinstance(data, dict)
            and data.get("ok") is False
        ):
            partial.append(m)
    if partial:
        # Promote each to complete; finalize re-pickup will open the PR.
        promoted: list[str] = []
        try:
            with _db.get_cursor() as cur:
                for m in partial:
                    cur.execute(
                        """
                        UPDATE milestones SET
                            status = 'complete',
                            updated_at = NOW()
                        WHERE id = %s
                        """,
                        (m["id"],),
                    )
                    promoted.append(m["id"])
        except Exception as e:
            return {"ok": False, "error": f"partial-success promotion failed: {e}"}
        _audit(
            operator=operator, action="heal_spec",
            target_kind="spec", target_id=spec_id,
            payload={"primitive": "promote_partial_success", "promoted": promoted},
        )
        return {
            "ok": True,
            "action_taken": "promote_partial_success",
            "diagnosis": (
                f"{len(partial)} milestone(s) had commit+branch but ok=False — "
                f"work shipped, promoting to complete so finalize opens the PR"
            ),
            "result": {"promoted": promoted},
            "candidates_skipped": candidates_skipped,
        }
    candidates_skipped.append("promote_partial_success (no partial-success milestones)")

    # ── 3. Stale claimed milestone: claim held + heartbeat >10min ────
    STALE_HEARTBEAT_SECONDS = 600
    stale = [
        m for m in milestones
        if (m.get("status") or "") not in _MS_TERMINAL
        and (m.get("claimed_at") is not None)
        and (m.get("heartbeat_age_seconds") or 0) > STALE_HEARTBEAT_SECONDS
    ]
    if stale:
        reset_ids: list[str] = []
        try:
            with _db.get_cursor() as cur:
                for m in stale:
                    cur.execute(
                        """
                        UPDATE milestones SET
                            status = 'planning',
                            claimed_at = NULL,
                            heartbeat_at = NULL,
                            claim_fingerprint = NULL,
                            updated_at = NOW()
                        WHERE id = %s
                        """,
                        (m["id"],),
                    )
                    reset_ids.append(m["id"])
        except Exception as e:
            return {"ok": False, "error": f"force-retry failed: {e}"}
        _audit(
            operator=operator, action="heal_spec",
            target_kind="spec", target_id=spec_id,
            payload={"primitive": "force_retry_stale", "milestones": reset_ids},
        )
        return {
            "ok": True,
            "action_taken": "force_retry_stale",
            "diagnosis": (
                f"{len(stale)} milestone(s) claimed but heartbeat older than "
                f"{STALE_HEARTBEAT_SECONDS}s — executor host died; resetting "
                f"so a healthy host can pick them up"
            ),
            "result": {"milestones_reset": reset_ids},
            "candidates_skipped": candidates_skipped,
        }
    candidates_skipped.append(
        f"force_retry_stale (no milestones with heartbeat >{STALE_HEARTBEAT_SECONDS}s)"
    )

    # ── 4. Cross-host workspace lock: spec has workspace_id but no
    # active milestone heartbeat anywhere → workspace held by dead host
    ws_id = spec.get("workspace_id") or ""
    any_recent_heartbeat = any(
        (m.get("heartbeat_age_seconds") or 999999) < STALE_HEARTBEAT_SECONDS
        for m in milestones
    )
    if ws_id and not any_recent_heartbeat and (spec.get("idle_seconds") or 0) > STALE_HEARTBEAT_SECONDS:
        try:
            with _db.get_cursor() as cur:
                cur.execute(
                    """
                    UPDATE workspaces SET last_used_host = NULL, last_used_at = NULL
                    WHERE id = %s
                    """,
                    (ws_id,),
                )
        except Exception as e:
            return {"ok": False, "error": f"workspace release failed: {e}"}
        _audit(
            operator=operator, action="heal_spec",
            target_kind="spec", target_id=spec_id,
            payload={"primitive": "release_workspace", "workspace_id": ws_id},
        )
        return {
            "ok": True,
            "action_taken": "release_workspace",
            "diagnosis": (
                f"spec idle {spec.get('idle_seconds')}s with no live milestone "
                f"heartbeats — workspace held by dead host; releasing claim"
            ),
            "result": {"workspace_id": ws_id},
            "candidates_skipped": candidates_skipped,
        }
    candidates_skipped.append("release_workspace (no held cross-host claim)")

    # ── 5. Nothing applicable ─────────────────────────────────────────
    _audit(
        operator=operator, action="heal_spec",
        target_kind="spec", target_id=spec_id,
        payload={"primitive": "noop", "candidates_skipped": candidates_skipped},
    )
    return {
        "ok": True,
        "action_taken": "noop",
        "diagnosis": (
            f"spec is non-terminal (state={spec.get('state')}, "
            f"idle={spec.get('idle_seconds')}s) but no recoverable shape "
            f"matches — likely still actively running. No safe heal action."
        ),
        "result": {},
        "candidates_skipped": candidates_skipped,
    }


@router.post("/api/admin/zombie-sweep/run", dependencies=[Depends(verify_super_admin), Depends(audited("spec.zombie_sweep"))])
async def run_zombie_sweep_now(request: Request):
    """Manually run the hourly zombie sweep on demand.

    The hourly cron is the safety net; this endpoint lets an operator
    confirm cleanup after a known incident without waiting up to 60min.
    Counts returned mirror the cron's: specs, milestones, todos,
    locks, plus the orphan-lock categories.
    """
    from v2.recovery_agent import sweep_zombies_once  # noqa: PLC0415

    operator = _operator_handle(request)
    try:
        result = await sweep_zombies_once()
    except Exception as e:
        _audit(
            operator=operator,
            action="zombie_sweep_run",
            target_kind="cron",
            target_id="zombie_sweep",
            payload={"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"},
        )
        raise HTTPException(status_code=500, detail=f"sweep crashed: {e}") from e

    _audit(
        operator=operator,
        action="zombie_sweep_run",
        target_kind="cron",
        target_id="zombie_sweep",
        payload={"ok": True, "counts": result},
    )
    return {"ok": True, "counts": result}


_MIG_FOLLOWUP_TASKS: set = set()


@router.post("/api/admin/specs/{spec_id}/migration-followup",
             dependencies=[Depends(verify_super_admin), Depends(audited("spec.migration_followup"))])
async def migration_followup(spec_id: str, body: Optional[dict] = Body(default=None)) -> dict:
    """migration-followup (migfix2 2026-11-10): add the missing database change file to the
    finished request's open PR on the same branch — no new spec / card / PR comment; ONE completion
    message in the request's own thread. Runs in the background; the result is recorded on the
    spec (analysis 'mig_followup:<project>') and in audit_log. body: {project_id?, wait?}."""
    import asyncio  # noqa: PLC0415

    from v2 import migration_followup as mf  # noqa: PLC0415
    if not mf.enabled():
        raise HTTPException(status_code=409, detail="migration follow-up is off")
    b = body if isinstance(body, dict) else {}
    pid = str(b.get("project_id") or "")
    job = mf.run(spec_id, pid, actor="system", trigger="admin")
    if b.get("wait"):
        return await job
    task = asyncio.get_running_loop().create_task(job)
    _MIG_FOLLOWUP_TASKS.add(task)
    task.add_done_callback(_MIG_FOLLOWUP_TASKS.discard)
    return {"ok": True, "started": True, "spec_id": spec_id, "project_id": pid}


_CONTINUE_TASKS: set = set()


@router.post("/api/admin/specs/{spec_id}/continue",
             dependencies=[Depends(verify_super_admin), Depends(audited("spec.continue"))])
async def spec_continue(spec_id: str, body: Optional[dict] = Body(default=None)) -> dict:
    """spec-continue (Alex 2026-11-24): finish what a partial request left undone through the normal thread
    follow-up — a follow-up of the SAME request in its own thread, on its tracked PRs, planned from the missing parts +
    the owner's full original request; the plan card waits for the owner's approval. body: {text, force?, wait?}."""
    import asyncio  # noqa: PLC0415

    from v2 import spec_continue as sc  # noqa: PLC0415
    b = body if isinstance(body, dict) else {}
    text = str(b.get("text") or "")
    if len(text.strip()) < 20:
        raise HTTPException(status_code=400, detail="text (the missing parts) is required")
    job = sc.start(spec_id, text, force=bool(b.get("force")))
    if b.get("wait"):
        return await job
    task = asyncio.get_running_loop().create_task(job)
    _CONTINUE_TASKS.add(task)
    task.add_done_callback(_CONTINUE_TASKS.discard)
    return {"ok": True, "started": True, "spec_id": spec_id}


__all__ = ["router"]
