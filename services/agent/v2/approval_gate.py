"""v2/approval_gate.py — orchestration for the sensitive-scope
approval gate.

Sits between the planner and the executor. When the planner emits a
machine_plan whose file list trips the sensitive_scope deny-list, the
gate:

  1. Builds an `approval_request` payload (one per (session, milestone)).
  2. Stamps it onto `v2_sessions.approval_request` (JSONB).
  3. Transitions the session to `state='awaiting_approval'`.
  4. Sends a structured request to every eligible approver
     (tenant owner + super_admins) on whichever channel each has.
  5. Sends a customer-facing pause message (no action needed from them).
  6. Returns a "parked" milestone result so the executor doesn't run.

When the approver replies `approve <ref>` / `deny <ref>`:

  - `handle_approval_decision` records the decision in
    `approval_decisions`, updates the session's approval_request.status,
    and either kicks the executor back into the parked milestone OR
    fails the whole todo (per founder rule 2026-05-15).

Indefinite-pending safe: nothing here sets a timeout. The recovery
agent SKIPS `awaiting_approval` sessions entirely.
"""
from __future__ import annotations

import json
import logging
import secrets
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable, Optional

from identity.approvers import Approver, list_approvers
from v2.sensitive_scope import scan_machine_plan

_log = logging.getLogger(__name__)


# ─── Payload types ───────────────────────────────────────────────────


@dataclass
class ApprovalRequest:
    """The pending request, serialised onto v2_sessions.approval_request."""
    request_id: str
    spec_id: str
    todo_id: str
    milestone_id: str
    project_id: str
    ref_code: str             # e.g. "S-B421/T5"
    tenant_id: str
    requested_by_user_id: str
    requested_by_email: str   # snapshotted so the message can render later
    todo_description: str
    requested_at: str
    scope_hits: list[dict]    # [{category, category_label, path}, ...]
    approvers: list[dict]     # snapshot of who got notified
    status: str               # "pending" | "approved" | "denied"
    decided_by_user_id: Optional[str] = None
    decided_at: Optional[str] = None
    decision_reason: Optional[str] = None
    # ── 2026-06-26: pre-PR "build round" review gate ──
    # Discriminates the gate type so the resumer (spec_pipeline_resumer)
    # routes correctly. "sensitive_scope" = the original deny-list gate
    # (resume re-kicks the parked todo); "finalize_build" = the pre-PR
    # build-round review gate (resume re-enters FINALIZE, not a todo).
    # Rows persisted before this field deserialize with gate_kind=None,
    # which every caller MUST treat as "sensitive_scope" (back-compat).
    gate_kind: str = "sensitive_scope"
    # Reviewer-facing verdict snapshot for the finalize gate only:
    # {contracts, build, diff_stat, summary}. None for sensitive_scope.
    verdict: Optional[dict] = None
    # ── 2026-10-21: approver Slack DM ──
    # Where each approver was actually reached ([{user_id, name, channel,
    # target, dm_channel, ts, attempts, at}]) — drives the requester's
    # "sent to @X by Slack DM" line, closing stale DM cards after a decision
    # and the one-shot reminder. reminder_sent_at: set once by the sweep.
    deliveries: Optional[list] = None
    reminder_sent_at: Optional[str] = None

    def to_jsonb(self) -> dict:
        return asdict(self)

    @classmethod
    def from_jsonb(cls, raw: dict) -> "ApprovalRequest":
        return cls(**{k: raw.get(k) for k in cls.__dataclass_fields__})


# ─── Public API ──────────────────────────────────────────────────────


def build_request(
    *,
    session: dict,
    spec: dict,
    todo: dict,
    milestone: dict,
    project: dict,
    machine_plan: dict,
) -> Optional[ApprovalRequest]:
    """Scan the plan; if clean, return None. If sensitive, build the
    request payload (does NOT persist or send — see open_gate).

    Founder rule 2026-05-15 refinement: if the SPEC REQUESTER is
    themselves an owner or super_admin for this tenant, auto-approve
    at gate-build time and skip the notification cycle entirely. The
    requester already had the authority to make this decision; asking
    other admins for approval would be theater. An audit row is still
    written to `approval_decisions` so the trail records who approved.

    Returns:
        None — no gate fired (either no sensitive hits OR requester
              is themselves an approver). Pipeline proceeds to execute.
        ApprovalRequest — sensitive hits + requester is NOT an approver.
              Caller must persist + notify via open_gate().
    """
    hits = scan_machine_plan(machine_plan)
    # Projects Phase 3f: plan-time touch warning — the plan's files linked to an
    # active project → that project's A is warned (durable job; flag-gated;
    # deduped with the PR-time alert of the same spec). Never raises.
    from initiatives import touch_alerts as _touch  # noqa: PLC0415
    _touch.schedule_for_plan(spec=spec, project=project, milestone=milestone,
                             session=session, machine_plan=machine_plan)
    # Jev: AutoMode-style intent guard. In shadow it only LOGS whether Jev would
    # flag this plan as an out-of-scope deploy/CI/infra takeover next to the glob
    # scanner; under `jev_enforce` a CONFIDENT Jev "yes" ADDS a synthetic scope
    # hit so the approval gate FIRES on the intent misses the globs can't catch
    # (the Example class — a deploy pipeline the globs happen not to match). It
    # only calls Jev when the structural scan is clean, and never removes a hit.
    try:
        from v2 import jev as _jev_sc  # noqa: PLC0415
        if _jev_sc.enforce_enabled():
            if not hits:
                _jev_scv = _jev_sc.decide_scope_intent(
                    machine_plan,
                    task=str(todo.get("description") or "")[:1000],
                    spec_id=spec.get("id") or spec.get("spec_id"),
                )
                if _jev_scv is True:
                    from v2.sensitive_scope import ScopeHit as _ScopeHit  # noqa: PLC0415
                    hits = [_ScopeHit(
                        path="(jev: plan intent)",
                        category="jev_scope_intent",
                        category_label="Jev: out-of-scope deploy/CI/infra takeover",
                    )]
        else:
            from v2.jev import shadow_scope_intent as _jev_shadow_scope  # noqa: PLC0415
            _jev_shadow_scope(
                machine_plan,
                structural_hit=bool(hits),
                task=str(todo.get("description") or "")[:1000],
                spec_id=spec.get("id") or spec.get("spec_id"),
            )
    except Exception as _jev_err:  # noqa: BLE001
        _log.debug("jev_scope_intent_failed: %s", _jev_err)
    if not hits:
        return None
    tenant_id = (
        milestone.get("tenant_id")
        or session.get("tenant_id")
        or spec.get("tenant_id")
        or project.get("tenant_id")
        or ""
    )

    # Auto-approve when the requester is on the approver list.
    # Identity-first per feedback_approval_user_id.md: approvers are
    # keyed by users.id, not phone. Channel handlers stamp different
    # shapes into the session's identity slot (Slack: user_id, WA:
    # phone, web: sometimes email), so we try each candidate against
    # the approver list rather than assuming it is a phone number.
    # The previous phone-only check missed Slack sessions entirely
    # (their `phone` column carries a `user_*` id, not digits).
    try:
        from identity.approvers import resolve_requester_as_approver
        # Projects epic-spec sessions carry a synthetic sink key; the human
        # behind them is the initiative's RACI A (epics.initiator_user_id).
        # The A is tried first, but only counts when they are ALSO on this
        # tenant's approver list (permission intersection — never above the
        # A's global role).
        requester_as_approver = resolve_requester_as_approver(
            tenant_id=tenant_id,
            candidates=[
                _epic_initiator(session, spec, tenant_id),
                spec.get("phone") or "",
                session.get("phone") or "",
            ],
        )
    except Exception as _ar_err:
        _log.warning("approval_gate: requester-approver check failed: %s", _ar_err)
        requester_as_approver = None

    if requester_as_approver is not None:
        # Record audit row + skip the gate.
        _record_auto_approval_audit(
            session=session, spec=spec, todo=todo,
            milestone=milestone, project=project,
            scope_hits=hits, tenant_id=tenant_id,
            requester=requester_as_approver,
        )
        _log.info(
            "approval_gate: AUTO-APPROVED — requester %s (%s, role=%s) "
            "is themselves on the approver list for tenant %s; skipping "
            "peer-notification cycle. milestone=%s scope=%s",
            requester_as_approver.email, requester_as_approver.user_id,
            requester_as_approver.role, tenant_id,
            milestone.get("id", "?")[:14],
            sorted({h.category for h in hits}),
        )
        return None

    approvers = list_approvers(tenant_id)
    return ApprovalRequest(
        request_id=f"appr_{secrets.token_hex(8)}",
        spec_id=spec.get("id", ""),
        todo_id=todo.get("id", ""),
        milestone_id=milestone.get("id", ""),
        project_id=project.get("id", "") or milestone.get("project_id", ""),
        ref_code=_make_ref_code(spec, todo),
        tenant_id=tenant_id,
        requested_by_user_id=(_epic_initiator(session, spec, tenant_id)
                              or spec.get("phone") or session.get("phone") or ""),
        requested_by_email=_requester_email(session, spec),
        todo_description=(todo.get("description") or "")[:500],
        requested_at=_now_iso(),
        scope_hits=[{
            "category": h.category,
            "category_label": h.category_label,
            "path": h.path,
        } for h in hits],
        approvers=[{
            "user_id": a.user_id,
            "email": a.email,
            "name": a.name,
            "role": a.role,
            "channel": a.primary_channel,
        } for a in approvers],
        status="pending",
    )


def build_finalize_review_request(
    *,
    session: dict,
    spec: dict,
    todo: dict,
    milestone: dict,
    project: dict,
    verdict: Optional[dict] = None,
) -> ApprovalRequest:
    """Build a PRE-PR 'build round' review request for the tenant's
    super-admins (founder design 2026-06-26).

    Differs from build_request (the sensitive-scope gate) in three ways:
      1. ALWAYS fires when called — the trigger is a per-tenant flag at
         finalize, not a deny-list scan. No scan_machine_plan.
      2. NO auto-approve when the requester is themselves an approver —
         the whole point is a human review of the FINISHED work before
         the PR opens, so we never skip it.
      3. Carries a `verdict` snapshot (contract-verification + build
         state) so the reviewer can decide: run the build round, or skip
         straight to the PR. The verdict never blocks on its own — the
         human decides.

    Reviewers = list_approvers(tenant_id) (owner + super_admins), same
    set as the sensitive-scope gate. Returns the request; the caller
    persists + notifies via open_gate(). If no approver is configured,
    open_gate returns False and the caller should fall back to the
    normal (ungated) finalize path rather than block.
    """
    tenant_id = (
        milestone.get("tenant_id")
        or session.get("tenant_id")
        or spec.get("tenant_id")
        or project.get("tenant_id")
        or ""
    )
    approvers = list_approvers(tenant_id)
    return ApprovalRequest(
        request_id=f"appr_{secrets.token_hex(8)}",
        spec_id=spec.get("id", ""),
        todo_id=todo.get("id", ""),
        milestone_id=(milestone.get("id", "") or milestone.get("milestone_id", "")),
        project_id=(project.get("id", "") or milestone.get("project_id", "")),
        ref_code=_make_ref_code(spec, todo),
        tenant_id=tenant_id,
        requested_by_user_id=(_epic_initiator(session, spec, tenant_id)
                              or spec.get("phone") or session.get("phone") or ""),
        requested_by_email=_requester_email(session, spec),
        todo_description=(
            spec.get("user_message") or todo.get("description") or ""
        )[:500],
        requested_at=_now_iso(),
        scope_hits=[],
        approvers=[{
            "user_id": a.user_id,
            "email": a.email,
            "name": a.name,
            "role": a.role,
            "channel": a.primary_channel,
        } for a in approvers],
        status="pending",
        gate_kind="finalize_build",
        verdict=verdict,
    )


async def open_gate(
    *,
    request: ApprovalRequest,
    session: dict,
    send_to_approver: Callable[[Approver, str], Awaitable[None]],
    send_to_customer: Callable[[str], Awaitable[None]],
) -> bool:
    """Persist the pending request, transition the session, and notify
    everyone. Idempotent on `request.request_id` — calling twice with
    the same request only sends once.

    `send_to_approver(approver, message)` is the async channel adapter
    supplied by the caller (so this module stays free of WA/Slack
    imports). Same for `send_to_customer(message)`. Both are awaited
    in sequence; the gate itself doesn't fan out.

    ── 2026-05-18 (Phase E: E3 + E4) ──
    Return type was `None`; now returns `True` when at least one
    approver was notified AND the customer pause notice was sent,
    `False` otherwise. Callers (the v2 pipeline's sensitive-scope
    gate) use the return value to decide whether to park the session
    in `awaiting_approval` (True) or fail loud with
    `approval_gate_open_failed` (False — see Phase E:#4).
    """
    if not request.approvers:
        # No approver configured → cannot proceed. Surface to the
        # customer + log. Return False so the caller's sensitive-scope
        # gate fails the milestone loudly instead of parking it in
        # awaiting_approval forever with no reachable approver.
        _persist_request_and_state(session["id"], request)
        try:
            await send_to_customer(_customer_no_approver_message(request))
        except Exception as e:
            _log.warning("approval_gate: customer no-approver send failed: %s", e)
        return False

    _persist_request_and_state(session["id"], request)

    # Notify each approver on their preferred channel. We tolerate
    # individual failures — as long as one notification gets through
    # the gate is reachable. The owner is always first in the list.
    msg = _format_approver_message(request)
    notified = 0
    # Multi-channel adapter (v2.approval_channels.send_to_approver with
    # approver-slack-dm on): returns a Delivery (Slack DM w/ buttons ->
    # WhatsApp -> email, next channel on failure). Plain test adapters keep
    # the (approver, message) contract.
    rich = bool(getattr(send_to_approver, "returns_delivery", False))
    deliveries: list[dict] = []
    failures: list[str] = []
    for a_dict in request.approvers:
        a = Approver(
            user_id=a_dict.get("user_id", ""),
            role=a_dict.get("role", ""),
            email=a_dict.get("email", ""),
            name=a_dict.get("name", ""),
            phone="",  # not used at send time; channel was already picked
            primary_channel=a_dict.get("channel", ""),
            tenant_id=request.tenant_id,
        )
        try:
            if rich:
                d = await send_to_approver(a, msg, request=request)
                if d is not None and hasattr(d, "to_dict"):
                    deliveries.append(d.to_dict())
            else:
                await send_to_approver(a, msg)
            notified += 1
        except Exception as e:
            failures.append(f"{a.name or a.email or a.user_id}: {str(e)[:300]}")
            _log.warning(
                "approval_gate: approver-send failed (user_id=%s channel=%s): %s",
                a.user_id, a.primary_channel, e,
            )

    if rich:
        request.deliveries = deliveries
        try:
            _persist_request_only(session["id"], request)
        except Exception as e:  # noqa: BLE001
            _log.warning("approval_gate: persisting deliveries failed: %s", e)

    # ── 2026-05-18 (Phase E: E3) ──
    # Pre-fix: zero-approvers-notified just logged an error; session
    # stayed in `awaiting_approval` forever with no reachable channel.
    # Customer waited indefinitely, ops debugged a "stuck" approval
    # gate. Now: return False so caller can surface a hard blocker
    # (customer-facing message + state rollback) instead of parking
    # silently.
    if notified == 0:
        _log.error(
            "approval_gate: ALL approvers unreachable for tenant=%s request=%s",
            request.tenant_id, request.request_id,
        )
        try:
            await send_to_customer(
                _customer_unreachable_message(request, failures) if failures
                else _customer_no_approver_message(request)
            )
        except Exception as e:
            _log.warning("approval_gate: customer no-approver send failed: %s", e)
        return False

    # Customer-side pause notice.
    try:
        await send_to_customer(_format_customer_pause_message(request))
    except Exception as e:
        _log.warning("approval_gate: customer pause-send failed: %s", e)
    return True


def handle_approval_decision(
    *,
    decision: str,                # "approved" | "denied"
    request_id: str,
    decided_by_user_id: str,
    tenant_id: str,
    reason: str = "",
    channel: str = "",
) -> Optional[ApprovalRequest]:
    """Record the decision + return the updated request, or None if
    the request doesn't exist or is already decided.

    Caller is responsible for verifying `decided_by_user_id` is on the
    approver list (use `identity.approvers.is_approver`). This function
    does NOT verify — it just records what it was given.
    """
    if decision not in ("approved", "denied"):
        raise ValueError(f"unknown decision: {decision!r}")

    import db
    with db.get_cursor() as cur:
        # Find the session that holds this pending request.
        cur.execute(
            """
            SELECT id, state, approval_request
            FROM v2_sessions
            WHERE tenant_id = %s
              AND approval_request IS NOT NULL
              AND approval_request->>'request_id' = %s
            LIMIT 1
            """,
            (tenant_id, request_id),
        )
        row = cur.fetchone()
        if not row:
            return None

        raw = row.get("approval_request") or {}
        if isinstance(raw, str):
            raw = json.loads(raw)
        request = ApprovalRequest.from_jsonb(raw)
        if request.status != "pending":
            return None  # already decided — idempotent.

        request.status = decision
        request.decided_by_user_id = decided_by_user_id
        request.decided_at = _now_iso()
        request.decision_reason = reason or None

        # Compare-and-set on status: two concurrent decisions (double click,
        # two approvers, button + text command) — exactly one wins; the
        # loser gets None and records nothing (no second audit row, no
        # second resume / requester message).
        cur.execute(
            """
            UPDATE v2_sessions
               SET approval_request = %s::jsonb,
                   updated_at = NOW()
             WHERE id = %s
               AND approval_request->>'request_id' = %s
               AND approval_request->>'status' = 'pending'
            RETURNING id
            """,
            (json.dumps(request.to_jsonb()), row["id"], request_id),
        )
        if not cur.fetchone():
            return None  # lost the race — already decided.
        # Audit row — append-only, never updated.
        cur.execute(
            """
            INSERT INTO approval_decisions (
                id, request_id, session_id, spec_id, todo_id, milestone_id,
                tenant_id, project_id, decision, decided_by_user_id,
                reason, scope_hits_json, channel
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
            )
            """,
            (
                f"apdec_{secrets.token_hex(8)}",
                request.request_id,
                row["id"],
                request.spec_id,
                request.todo_id,
                request.milestone_id,
                tenant_id,
                request.project_id,
                decision,
                decided_by_user_id,
                reason or None,
                json.dumps(request.scope_hits),
                channel or None,
            ),
        )
    return request


def find_pending_by_ref_code(tenant_id: str, ref_code: str) -> Optional[dict]:
    """Look up a pending approval by the human-typeable ref code
    (`S-B421/T5`). Returns `{session_id, request}` or None.

    Used by the message router when an approver replies `approve S-B421/T5`.
    Tenant-scoped on purpose so an approver from tenant A can't
    decide a request from tenant B.
    """
    import db
    with db.get_cursor() as cur:
        cur.execute(
            """
            SELECT id, approval_request
            FROM v2_sessions
            WHERE tenant_id = %s
              AND state = 'awaiting_approval'
              AND approval_request IS NOT NULL
              AND approval_request->>'ref_code' = %s
              AND approval_request->>'status' = 'pending'
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (tenant_id, ref_code),
        )
        row = cur.fetchone()
        if not row:
            return None
        raw = row.get("approval_request") or {}
        if isinstance(raw, str):
            raw = json.loads(raw)
        return {"session_id": row["id"], "request": ApprovalRequest.from_jsonb(raw)}


# ─── Internal helpers ────────────────────────────────────────────────


def _record_auto_approval_audit(
    *, session: dict, spec: dict, todo: dict, milestone: dict,
    project: dict, scope_hits: list, tenant_id: str,
    requester: "Approver",
) -> None:
    """Write an approval_decisions row for an auto-approved request.

    Auto-approval is when the spec requester is themselves an owner
    or super_admin — the gate never pauses the session, but we still
    record the decision so the audit log is complete and reports can
    correctly attribute "who approved this migration".

    request_id is generated fresh (not stored anywhere else) so a
    join-by-request_id from another audit query still matches. The
    `channel='auto'` value distinguishes these rows from human-replied
    decisions ('slack', 'whatsapp', 'email', 'admin-api').
    """
    try:
        import db
        request_id = f"appr_auto_{secrets.token_hex(8)}"
        decision_id = f"apdec_{secrets.token_hex(8)}"
        scope_hits_payload = [{
            "category": h.category,
            "category_label": h.category_label,
            "path": h.path,
        } for h in scope_hits]
        with db.get_cursor() as cur:
            cur.execute(
                """
                INSERT INTO approval_decisions (
                    id, request_id, session_id, spec_id, todo_id,
                    milestone_id, tenant_id, project_id, decision,
                    decided_by_user_id, reason, scope_hits_json, channel
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, 'approved',
                    %s, %s, %s::jsonb, 'auto'
                )
                """,
                (
                    decision_id, request_id, session.get("id", "") or "",
                    spec.get("id", ""), todo.get("id", ""),
                    milestone.get("id", ""),
                    tenant_id,
                    project.get("id", "") or milestone.get("project_id", ""),
                    requester.user_id,
                    f"auto-approved: requester {requester.email} is {requester.role}",
                    json.dumps(scope_hits_payload),
                ),
            )
    except Exception as e:
        # Audit failure must NOT block execution — log and continue.
        _log.warning(
            "approval_gate: auto-approval audit write failed: %s", e,
        )


def _persist_request_and_state(session_id: str, request: ApprovalRequest) -> None:
    """Write the request payload + flip state in one atomic UPDATE."""
    import db
    with db.get_cursor() as cur:
        cur.execute(
            """
            UPDATE v2_sessions
               SET approval_request = %s::jsonb,
                   state = 'awaiting_approval',
                   paused_at = NOW(),
                   updated_at = NOW()
             WHERE id = %s
            """,
            (json.dumps(request.to_jsonb()), session_id),
        )


def _persist_request_only(session_id: str, request: ApprovalRequest) -> None:
    """Re-write the request payload (deliveries) without touching state."""
    import db
    with db.get_cursor() as cur:
        cur.execute(
            "UPDATE v2_sessions SET approval_request = %s::jsonb, updated_at = NOW() "
            "WHERE id = %s AND approval_request->>'request_id' = %s",
            (json.dumps(request.to_jsonb()), session_id, request.request_id),
        )


def _format_finalize_review_message(request: ApprovalRequest) -> str:
    """Approver message for the pre-PR build-round review gate."""
    v = request.verdict or {}
    summary = v.get("summary") or "ready to ship"
    no_ops = v.get("no_ops") or []
    noop_block = ""
    if no_ops:
        lines = [
            f"\n⚠️ *{len(no_ops)} todo(s) made NO code changes* — the agent "
            f"claimed the code was already correct. Double-check these "
            f"actually resolve the request before shipping:",
        ]
        for n in no_ops[:3]:
            reason = (n.get("reason") or "").strip() or "no reason given"
            pid = (n.get("project_id") or "?")[:14]
            lines.append(f"  • `{pid}` — {reason[:160]}")
        if len(no_ops) > 3:
            lines.append(f"  • …and {len(no_ops) - 3} more")
        noop_block = "\n".join(lines) + "\n"
    return (
        f"*Build review — Squad*\n\n"
        f"The work for this spec is ready:\n"
        f"> {request.todo_description}\n\n"
        f"📦 {summary}\n"
        f"{noop_block}\n"
        f"Run the build round (build + contract checks) before opening "
        f"the pull request?\n"
        f"Reply `approve {request.ref_code}` to RUN the build round, "
        f"or `deny {request.ref_code}` to SKIP it and open the PR directly.\n\n"
        f"_The pull request is held until you respond. No timeout._"
    )


def _format_approver_message(request: ApprovalRequest) -> str:
    """Render the approval-request message sent to each eligible
    approver. Single message — same content per channel, formatting
    is minimal (markdown that renders cleanly in Slack + WA + email)."""
    if (request.gate_kind or "sensitive_scope") == "finalize_build":
        return _format_finalize_review_message(request)
    grouped = _group_hits_by_category(request.scope_hits)
    scope_lines = []
    for cat_label, paths in grouped.items():
        scope_lines.append(f"  • *{cat_label}*")
        for p in paths[:5]:
            scope_lines.append(f"      - `{p}`")
        if len(paths) > 5:
            scope_lines.append(f"      - …and {len(paths) - 5} more")
    scope_block = "\n".join(scope_lines)

    return (
        f"*Approval needed — Squad*\n\n"
        f"*{request.requested_by_email or request.requested_by_user_id}* "
        f"is working on:\n"
        f"> {request.todo_description}\n\n"
        f"The agent's plan touches sensitive scope and needs your OK "
        f"before continuing:\n"
        f"{scope_block}\n\n"
        f"Reply `approve {request.ref_code}` to proceed, "
        f"or `deny {request.ref_code}` to cancel this todo.\n\n"
        f"_The customer's task is paused until you respond. There's "
        f"no timeout — take your time._"
    )


def _format_customer_pause_message(request: ApprovalRequest) -> str:
    """Customer-facing pause message — plain prose, no file paths. When the
    multi-channel sender recorded deliveries, say exactly who got it and on
    which channel, in the requester's language."""
    if request.deliveries:
        return _format_customer_pause_with_deliveries(request)
    if (request.gate_kind or "sensitive_scope") == "finalize_build":
        approver_name = (
            request.approvers[0].get("name") if request.approvers else "an admin"
        )
        return (
            f"⏸️ *Work ready — awaiting build review*\n\n"
            f"Your task is built and ready. I've asked *{approver_name}* "
            f"whether to run a final build check before opening the pull "
            f"request. I'll open it as soon as they decide.\n\n"
            f"_No action needed from you._"
        )
    grouped = _group_hits_by_category(request.scope_hits)
    cat_summary = ", ".join(grouped.keys())
    approver_name = (
        request.approvers[0].get("name") if request.approvers else "an admin"
    )
    return (
        f"⏸️ *Todo paused — awaiting admin approval*\n\n"
        f"The plan includes changes to {cat_summary}. I've sent the "
        f"request to *{approver_name}*. I'll resume as soon as they "
        f"approve, or let you know if they decline.\n\n"
        f"_No action needed from you._"
    )


def _format_customer_pause_with_deliveries(request: ApprovalRequest) -> str:
    from v2.approver_delivery import notified_summary, text_lang
    lang = text_lang(request.todo_description or "")
    line = notified_summary(request.deliveries or [], lang)
    finalize = (request.gate_kind or "sensitive_scope") == "finalize_build"
    if lang == "ar":
        head = ("⏸️ *الشغل جاهز — مستنيين مراجعة البناء*" if finalize
                else "⏸️ *المهمة موقّفة — مستنيين موافقة الأدمن*")
        tail = "رح كمّل أول ما يردّوا، وببلّغك هون إذا وافقوا أو رفضوا.\n\n_ما في شي مطلوب منك._"
    else:
        head = ("⏸️ *Work ready — awaiting build review*" if finalize
                else "⏸️ *Todo paused — awaiting admin approval*")
        tail = ("I'll resume as soon as they respond and tell you here whether "
                "they approved or declined.\n\n_No action needed from you._")
    return f"{head}\n\n{line}\n{tail}"


def _customer_unreachable_message(request: ApprovalRequest, failures: list[str]) -> str:
    """Approvers exist but every channel failed — say so (never silent)."""
    from v2.approver_delivery import text_lang
    names = ", ".join(f.split(":", 1)[0] for f in failures[:5])
    if text_lang(request.todo_description or "") == "ar":
        return (f"⚠️ *ما قدرت أوصل لحدا من الأدمنز للموافقة* ({names}) — جرّبت Slack "
                f"وواتساب والإيميل. خبّر الأدمن يرد على `approve {request.ref_code}`.")
    return (f"⚠️ *I couldn't reach any approver* ({names}) — tried Slack, WhatsApp "
            f"and email. Ask an admin to reply `approve {request.ref_code}`.")


def _customer_no_approver_message(request: ApprovalRequest) -> str:
    return (
        "⚠️ *Todo paused — admin approval needed but no approver is "
        "configured for your workspace.* Please ask your operator to "
        "add an owner or super_admin so I can request approval for "
        "sensitive changes."
    )


def _group_hits_by_category(scope_hits: list[dict]) -> dict[str, list[str]]:
    """Group scope_hits by their category_label for display."""
    out: dict[str, list[str]] = {}
    for h in scope_hits or []:
        label = h.get("category_label") or h.get("category") or "other"
        out.setdefault(label, []).append(h.get("path") or "")
    return out


def _make_ref_code(spec: dict, todo: dict) -> str:
    """Build a human-typeable ref like 'S-B421/T5'. Uses spec.ref_code
    if present (set by migration 035), else falls back to spec.id slug."""
    spec_ref = (spec.get("ref_code") or "").strip()
    if not spec_ref:
        # spec.id is like 'spec_b421126b5fd44584' — take the first 4 hex
        # chars of the body to mimic the ref_code format.
        sid = (spec.get("id") or "").strip()
        if sid.startswith("spec_") and len(sid) >= 9:
            spec_ref = f"S-{sid[5:9].upper()}"
        else:
            spec_ref = "S-?"
    todo_idx = todo.get("order_idx")
    if todo_idx is None:
        todo_idx = todo.get("idx", 0)
    try:
        return f"{spec_ref}/T{int(todo_idx) + 1}"
    except Exception:
        return spec_ref


def _epic_initiator(session: dict, spec: dict, tenant_id: str = "") -> str:
    """users.id of the RACI A behind an epic-spec session ('' otherwise)."""
    phone = (session.get("phone") or spec.get("phone") or "").strip()
    if not phone.startswith("epic:"):
        return ""
    tid = (tenant_id or session.get("tenant_id") or spec.get("tenant_id") or "").strip()
    try:
        from identity.approvers import resolve_epic_initiator  # noqa: PLC0415
        return resolve_epic_initiator(phone, tid)
    except Exception as e:  # noqa: BLE001
        _log.warning("approval_gate: epic initiator lookup failed: %s", type(e).__name__)
        return ""


def _requester_email(session: dict, spec: dict) -> str:
    """Best-effort lookup of the requester's email for display."""
    phone = (session.get("phone") or spec.get("phone") or "").strip()
    if not phone:
        return ""
    if phone.startswith("epic:"):
        # Projects epic-spec: display the RACI A, never the synthetic key.
        uid = _epic_initiator(session, spec)
        if uid:
            try:
                import db
                tid = (session.get("tenant_id") or spec.get("tenant_id") or "").strip()
                with db.get_cursor() as cur:
                    cur.execute("SELECT email FROM users WHERE id = %s AND tenant_id = %s",
                                (uid, tid))
                    row = cur.fetchone()
                    if row and (row.get("email") or "").strip():
                        return row["email"].strip()
            except Exception as e:  # noqa: BLE001
                _log.warning("approval_gate: epic A email lookup failed: %s", type(e).__name__)
            return uid
    try:
        import db
        # Tenant-scoped (P0.4): the email is rendered on the approval
        # card — a wrong-tenant match would display foreign PII.
        tid = (session.get("tenant_id") or spec.get("tenant_id") or "").strip()
        user = db.get_user_by_phone(phone, tenant_id=tid)
        if user:
            return (user.get("email") or "").strip()
    except Exception:
        pass
    return phone


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ─── Parse approval replies ──────────────────────────────────────────


_APPROVE_RE = None
_DENY_RE = None


def parse_approval_reply(text: str) -> Optional[tuple[str, str, str]]:
    """Recognise `approve <ref>` / `deny <ref> [reason...]` in a
    free-form message. Returns (decision, ref_code, reason) or None.

    Accepts case-insensitive keywords. Allows the ref code to contain
    `/T<idx>` (todo suffix). Reason is everything after the ref code.
    """
    global _APPROVE_RE, _DENY_RE
    if _APPROVE_RE is None:
        import re
        # ref_code like S-B421 or S-B421/T5; accept either.
        ref_pat = r"([sS]-[A-Za-z0-9]+(?:/[Tt]\d+)?)"
        _APPROVE_RE = re.compile(rf"\bapprove\s+{ref_pat}\b", re.IGNORECASE)
        _DENY_RE = re.compile(rf"\bdeny\s+{ref_pat}\b(.*)", re.IGNORECASE | re.DOTALL)

    if not text or not text.strip():
        return None
    s = text.strip()
    m = _DENY_RE.search(s)
    if m:
        return ("denied", m.group(1).upper().replace("T", "T"), (m.group(2) or "").strip())
    m = _APPROVE_RE.search(s)
    if m:
        return ("approved", m.group(1).upper().replace("T", "T"), "")
    return None
