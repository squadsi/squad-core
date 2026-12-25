"""v2/approval_reply_handler.py — handles `approve <ref>` / `deny <ref>`
replies from owners and super_admins.

Wired into spec_orchestrator.handle_message as a fast-path BEFORE the
normal spec flow. Three responsibilities:

  1. Parse the reply text via approval_gate.parse_approval_reply.
  2. Verify the sender is an approver for the same tenant
     (security — never trust an `approve` from a non-owner).
  3. Persist the decision via approval_gate.handle_approval_decision
     and either resume the parked executor (approve) or fail the
     whole todo (deny — founder rule 2026-05-15).
"""
from __future__ import annotations

import json
import logging
from typing import Callable, Optional

from identity.approvers import is_approver
from v2.approval_gate import (
    ApprovalRequest,
    find_pending_by_ref_code,
    handle_approval_decision,
    parse_approval_reply,
)

_log = logging.getLogger(__name__)


async def try_handle_approval_reply(
    *,
    phone: str,
    text: str,
    channel: str,
    chat_id: str,
    tenant_id: str,
    wa_send_func: Callable,
    orch=None,
) -> Optional[str]:
    """Returns:
        None — message is not an approval reply, caller should continue
        ""   — handled (confirmation already sent via wa_send_func)
        str  — handled, return this text as the reply
    """
    parsed = parse_approval_reply(text or "")
    if parsed is None:
        return None

    decision, ref_code, reason = parsed

    # ── Security: verify sender is an approver ──────────────────────
    user_id = _resolve_user_id_by_phone(phone, tenant_id)
    if not user_id:
        # Slack sessions carry the SquadCode user id (or an email) in the
        # phone slot when the approver has no phone (super-admins without a
        # phone could never approve by text before). Identity-first match.
        user_id = _resolve_user_id_any(phone, tenant_id)
    if not user_id:
        # Sender isn't a known user in this tenant. Could be an
        # approver typing from a different phone, OR a random user
        # mimicking the syntax. Either way, REJECT.
        _log.warning(
            "approval-reply: sender phone %s not a known user — "
            "rejecting reply for ref=%s", phone, ref_code,
        )
        return _SECURITY_REJECT
    if not is_approver(user_id, tenant_id):
        _log.warning(
            "approval-reply: user_id %s is not an approver for tenant %s — "
            "rejecting reply for ref=%s",
            user_id, tenant_id, ref_code,
        )
        return _SECURITY_REJECT

    # ── Find the pending request ────────────────────────────────────
    pending = find_pending_by_ref_code(tenant_id, ref_code)
    if pending is None and orch is not None:
        # A plan a request-only user asked for, waiting for an approver (v2/plan_handoff.py):
        # "approve S-XXXX" starts it, "deny S-XXXX [reason]" turns it down.
        from v2 import plan_handoff  # noqa: PLC0415
        waiting = plan_handoff.find_waiting(tenant_id, ref_code)
        if waiting is not None:
            return await plan_handoff.decide(orch, session=waiting, decision=decision, user_id=user_id,
                                             tenant_id=tenant_id, reason=reason)
    if pending is None:
        return (
            f"❓ I don't see a pending approval for `{ref_code}` in your "
            f"workspace. It may have already been decided, or the ref "
            f"code is wrong. Check the original approval request message."
        )

    return await apply_decision(
        pending=pending, ref_code=ref_code, decision=decision,
        user_id=user_id, tenant_id=tenant_id, reason=reason,
        channel=channel, wa_send_func=wa_send_func,
    )


async def apply_decision(
    *,
    pending: dict,
    ref_code: str,
    decision: str,
    user_id: str,
    tenant_id: str,
    reason: str,
    channel: str,
    wa_send_func: Callable,
    skip_card_ts: str = "",
    on_recorded: Optional[Callable] = None,
) -> str:
    """Record an AUTHORIZED decision and resume / fail the parked work.
    Shared by the text reply (`approve S-xxx/Tn`) and the Slack DM buttons.
    Caller MUST have verified `user_id` is an approver for `tenant_id`."""
    request: ApprovalRequest = pending["request"]
    ref_code = ref_code or request.ref_code

    # ── Record + dispatch ───────────────────────────────────────────
    updated = handle_approval_decision(
        decision=decision,
        request_id=request.request_id,
        decided_by_user_id=user_id,
        tenant_id=tenant_id,
        reason=reason,
        channel=channel,
    )
    if updated is None:
        return (
            f"⚠️ Couldn't apply the decision for `{ref_code}` — the "
            f"request may have already been decided. No change made."
        )

    # The clicked card is rewritten right here (buttons gone, outcome shown)
    # — before closing the other approvers' cards and resuming the work.
    if on_recorded is not None:
        try:
            await on_recorded(updated)
        except Exception as e:  # noqa: BLE001
            _log.warning("approval-reply: on_recorded failed: %s", e)

    session_id: str = pending["session_id"]
    decider = _decider_name(updated, user_id)
    await _close_cards(updated, decision, decider, skip_card_ts)

    # Self-test request (gate_kind="sq_selftest"): decision recorded, nothing
    # else — no resume, no todo failure, no requester message.
    if (getattr(request, "gate_kind", None) or "") == "sq_selftest":
        return f"🧪 Self-test `{ref_code}` {decision} — no side effect."

    # ── Finalize "build round" review gate (gate_kind="finalize_build") ──
    # This gate asks the super-admins "run the build round, or skip to the
    # PR?". It NEVER fails the todo: BOTH approve and deny resume into
    # finalize, which reads the recorded decision — approved → run the
    # build round, denied → skip it and open the PR directly. (The
    # original deny-list gate, gate_kind in {sensitive_scope, None}, keeps
    # its fail-on-deny semantics below.)
    if (getattr(request, "gate_kind", None) or "sensitive_scope") == "finalize_build":
        await _resume_parked_milestone(
            session_id=session_id, request=updated,
            wa_send_func=wa_send_func, decider=decider,
        )
        if decision == "approved":
            return (
                f"✅ Approved `{ref_code}` — running the build round, then "
                f"opening the pull request."
            )
        return (
            f"⏭️ Skipping the build round for `{ref_code}` — opening the "
            f"pull request directly."
        )

    if decision == "approved":
        await _resume_parked_milestone(
            session_id=session_id, request=updated,
            wa_send_func=wa_send_func, decider=decider,
        )
        return (
            f"✅ Approved `{ref_code}`. The agent will resume execution "
            f"and ping the customer when it's done."
        )

    # decision == "denied"
    await _fail_todo_after_denial(
        session_id=session_id, request=updated,
        wa_send_func=wa_send_func, decider=decider,
    )
    return (
        f"⛔ Denied `{ref_code}`. The todo has been marked failed; "
        f"the customer was notified."
    )


# Reject sentinel — distinct from None so the caller short-circuits
# instead of treating the reply as "regular task input."
_SECURITY_REJECT = (
    "⛔ You're not authorized to approve changes in this workspace. "
    "Only the tenant owner and super_admins can approve. If you think "
    "this is wrong, contact the workspace owner."
)


def _resolve_user_id_any(ident: str, tenant_id: str) -> str:
    """users.id for a non-phone identity (user id / email) — only when it is
    on this tenant's approver list. '' otherwise."""
    try:
        from identity.approvers import resolve_requester_as_approver
        a = resolve_requester_as_approver(tenant_id=tenant_id, candidates=[ident or ""])
        return a.user_id if a else ""
    except Exception as e:  # noqa: BLE001
        _log.warning("approval-reply: identity lookup failed: %s", e)
        return ""


def _decider_name(request: ApprovalRequest, user_id: str) -> str:
    for a in request.approvers or []:
        if a.get("user_id") == user_id:
            return a.get("name") or a.get("email") or "admin"
    return "admin"


def _req_lang(request: ApprovalRequest) -> str:
    try:
        from v2.approver_delivery import text_lang
        return text_lang(request.todo_description or "")
    except Exception:
        _log.debug("approval-reply: suppressed", exc_info=True)
        return "en"


async def _close_cards(request: ApprovalRequest, decision: str, decider: str, skip_ts: str) -> None:
    """Replace Approve/Reject on every approver's Slack DM card with the
    outcome (so a second approver can't click a decided card)."""
    try:
        from v2.approver_delivery import close_dm_cards
        from v2.approver_dm_actions import decided_text
        txt = decided_text(_req_lang(request), decision, request.ref_code, decider,
                           request.decided_at or "", mine=False)
        await close_dm_cards(request, txt, skip_ts=skip_ts)
    except Exception as e:  # noqa: BLE001
        _log.warning("approval-reply: closing DM cards failed: %s", e)


def _resolve_user_id_by_phone(phone: str, tenant_id: str = "") -> str:
    """Return the canonical users.id for the inbound phone, or empty
    string if unknown. Tenant-scoped: a phone re-used across tenants
    must resolve within THIS tenant, or the is_approver check that
    follows rejects a legitimate approver (P0.4)."""
    if not phone:
        return ""
    try:
        from identity.approvers import resolve_user_id_by_phone
        return resolve_user_id_by_phone(phone, tenant_id)
    except Exception as e:
        _log.warning("approval-reply: user lookup failed for %s: %s", phone, e)
    return ""


# ─── Resume / fail-todo orchestration ────────────────────────────────


async def _resume_parked_milestone(
    *, session_id: str, request: ApprovalRequest, wa_send_func: Callable,
    decider: str = "",
) -> None:
    """Approved — re-fire the executor for the parked milestone.

    We have the plan already (it's persisted on the milestone row).
    The executor `_run_one_serial_todo` reads the plan from DB, so we
    just need to:

      1. Flip session state back to 'executing'.
      2. Clear approval_request from the session.
      3. Look up session/spec/todo/milestone/project from DB.
      4. Call `_run_one_todo_one_project_v2` again with `_skip_plan=True`
         so it re-uses the existing plan instead of asking the planner.

    For now we use a simpler path: mark the session resumable and let
    the recovery agent's success-stall handler pick it up on its next
    tick (within seconds). That keeps the resume-on-approve logic in
    ONE place — the existing recovery path — instead of duplicating
    the entire pipeline plumbing here.
    """
    import db
    with db.get_cursor() as cur:
        cur.execute(
            """
            UPDATE v2_sessions
               SET state = 'executing',
                   updated_at = NOW(),
                   paused_at = NULL
             WHERE id = %s
            """,
            (session_id,),
        )
        # The approval_request payload is preserved (status='approved')
        # so audit + UI can show "was approved by X at Y". We don't
        # clear it — the next gate firing will overwrite if needed.

    # Notify the customer immediately so they see motion. The actual
    # executor kickoff fires on the recovery agent's next tick.
    try:
        sess = _load_session(session_id)
        if sess:
            phone = sess.get("phone", "")
            channel = sess.get("channel", "web")
            chat_id = sess.get("chat_id", phone) or phone
            if decider and _req_lang(request) == "ar":
                _txt = f"✅ وافق @{decider} على طلبك — كمّل الشغل…"
            elif decider:
                _txt = f"✅ @{decider} approved your task — resuming now…"
            else:
                _txt = "✅ Admin approved your task — resuming now…"
            await wa_send_func(phone, _txt, channel, chat_id)
    except Exception as e:
        _log.warning("approval-reply: customer-resume notify failed: %s", e)

    # Best-effort: kick the executor immediately rather than waiting
    # for the next recovery tick.
    try:
        await _kick_executor_for_resumed_session(session_id, request)
    except Exception as e:
        _log.warning(
            "approval-reply: immediate kick failed (recovery agent "
            "will retry within 30s): %s", e,
        )


async def _fail_todo_after_denial(
    *, session_id: str, request: ApprovalRequest, wa_send_func: Callable,
    decider: str = "",
) -> None:
    """Denied — fail the WHOLE todo (per founder rule). The session
    moves to 'executing' so the todo pipeline's after-todo handler
    can record the failure and advance to the next todo."""
    import db
    with db.get_cursor() as cur:
        # Mark the milestone failed with the denial reason on
        # milestones.data so downstream readers (PR-summary renderer,
        # audit reports) see the truth.
        denial_blob = {
            "denied_by_user_id": request.decided_by_user_id or "",
            "denied_at": request.decided_at or "",
            "reason": request.decision_reason or "denied by approver",
            "ref_code": request.ref_code,
        }
        cur.execute(
            """
            UPDATE milestones
               SET status = 'failed',
                   updated_at = NOW(),
                   data = COALESCE(data, '{}'::jsonb) ||
                          jsonb_build_object(
                              'approval_denied', %s::jsonb,
                              'error',
                              'Approval denied: ' ||
                              COALESCE(%s, 'no reason given')
                          )
             WHERE id = %s
            """,
            (
                json.dumps(denial_blob),
                request.decision_reason or "",
                request.milestone_id,
            ),
        )
        # Flip the session out of awaiting_approval. The todo pipeline
        # reads this state and routes through its failure handler,
        # which (a) marks the todo failed and (b) advances to next todo.
        cur.execute(
            """
            UPDATE v2_sessions
               SET state = 'executing',
                   updated_at = NOW(),
                   paused_at = NULL
             WHERE id = %s
            """,
            (session_id,),
        )

    # Customer-side notification — plain prose.
    try:
        sess = _load_session(session_id)
        if sess:
            phone = sess.get("phone", "")
            channel = sess.get("channel", "web")
            chat_id = sess.get("chat_id", phone) or phone
            reason_part = (
                f"\nReason: {request.decision_reason}"
                if request.decision_reason else ""
            )
            if decider and _req_lang(request) == "ar":
                _txt = (f"⛔ رفض @{decider} التغيير الحساس بهالمهمة — انلغت "
                        f"وكمّل باقي الطلب.{reason_part}")
            else:
                _who = f"@{decider}" if decider else "Admin"
                _txt = (
                    f"⛔ {_who} declined the sensitive change in this "
                    "todo. That todo has been cancelled — I'll continue "
                    "with the rest of the task."
                    f"{reason_part}"
                )
            await wa_send_func(phone, _txt, channel, chat_id)
    except Exception as e:
        _log.warning("approval-reply: customer-deny notify failed: %s", e)

    # Kick the pipeline to advance — it'll see the failed milestone
    # and move on to the next todo per its normal failure path.
    try:
        await _kick_executor_for_resumed_session(session_id, request)
    except Exception as e:
        _log.warning("approval-reply: post-denial kick failed: %s", e)


def _load_session(session_id: str) -> Optional[dict]:
    """Look up a v2_sessions row by id.

    ── 2026-05-18 (Phase G: G2) ──
    Pre-fix swallowed every exception as `return None`. A transient DB
    blip during the approval-reply flow indistinguishably looked like
    "session not found", and the reply handler's downstream code
    silently dropped the resume kickoff — the customer was told
    "resuming now" but nothing ran. Now: 3 retries before bailing,
    and the final exception is logged loudly.
    """
    import time as _t_ls
    last_err: Exception | None = None
    for _attempt in range(3):
        try:
            import db
            with db.get_cursor() as cur:
                cur.execute(
                    "SELECT * FROM v2_sessions WHERE id = %s LIMIT 1",
                    (session_id,),
                )
                return cur.fetchone()
        except Exception as e:
            last_err = e
            if _attempt < 2:
                _t_ls.sleep(0.2 * (_attempt + 1))
                continue
    print(
        f"[approval_reply] _load_session({session_id[:14]}) FAILED after "
        f"3 attempts: {last_err}",
        flush=True,
    )
    return None


async def _kick_executor_for_resumed_session(
    session_id: str, request: ApprovalRequest,
) -> None:
    """Best-effort: re-fire the milestone executor right now so the
    customer doesn't wait for the recovery agent's next tick.

    On approve: re-runs `_run_one_todo_one_project_v2` with a flag
    that re-uses the existing plan (no re-planning, no LLM cost).

    On deny: re-fires the after-todo handler so the failed milestone
    is wrapped up and the next todo starts.

    Both paths import the pipeline lazily — this file must not import
    spec_pipeline_v2 at module load (circular with the gate caller).
    """
    sess = _load_session(session_id)
    if not sess:
        return

    try:
        from v2.spec import get_spec
        from v2.spec_pipeline_resumer import (  # built next
            resume_after_approval_decision,
        )
    except Exception as e:
        _log.warning("approval-reply: resumer import failed: %s", e)
        return

    spec = get_spec(request.spec_id)
    if not spec:
        return
    try:
        await resume_after_approval_decision(
            session=sess, spec=spec, request=request,
        )
    except Exception as e:
        _log.warning(
            "approval-reply: resume_after_approval_decision raised: %s", e,
        )
