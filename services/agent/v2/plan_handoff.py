"""v2/plan_handoff.py — a request-only user asks for work; an approver starts it.

Judges' finding (25 Dec 2026): a tech_support account (request_task only, see the role matrix in
identity/permissions.py) clicked ✅ on its own plan and Squad started the work. request_task never
implied approval in the matrix; the orchestrator simply never asked.

Now, at every point where a plan is about to start (spec gate and the analyses / plans gates):

  * the requester holds approve_plan (owner, super_admin, senior_reviewer, reviewer, feature_enabler)
    → unchanged: the ✅ starts the work.
  * the requester has a known role WITHOUT approve_plan (tech_support) → the plan keeps waiting, the
    approvers (identity.approvers: tenant owner + super_admins) get one message with the plan ref and
    "approve S-XXXX" / "deny S-XXXX", and the requester is told who it went to.
  * an approver replies "approve S-XXXX" (v2.approval_reply_handler) → the plan starts exactly as if
    the requester had approved it; "deny S-XXXX [reason]" cancels it and tells the requester.

Unknown users / no role keep today's behaviour (the codebase-wide "no role → technical" rule in
v2.audience and identity.permissions.get_language). Never raises into the caller.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.plan_handoff")

PENDING = "pending"
APPROVED = "approved"
DENIED = "denied"

SPEC_GATE_STATES = ("spec_pending_approval", "spec_pending_confirmation")
STAGE_GATE_STATES = {
    "spec_todos_pending_approval": "analyses", "spec_todos_pending_confirmation": "analyses",
    "spec_plans_pending_approval": "plans", "spec_plans_pending_confirmation": "plans",
}


def _data(session: Optional[dict]) -> dict:
    d = (session or {}).get("data") or {}
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError as e:
            _log.debug("plan_handoff.bad_session_data", error=str(e)[:80])
            d = {}
    return d if isinstance(d, dict) else {}


def requester_role(phone: str, tenant_id: str = "") -> Optional[str]:
    """users.role of the requester behind a session phone key ("web:<id>", phone, user id),
    normalized; None when no user row resolves (unknown → caller keeps today's behaviour)."""
    try:
        import db
        from identity.permissions import normalize_role
        user = (db.get_user_by_phone(phone, tenant_id=tenant_id) if tenant_id else None) \
            or db.get_user_by_phone(phone) or db.get_user(phone)
        if not user:
            return None
        return normalize_role(user.get("role")) or None
    except Exception as e:  # noqa: BLE001
        _log.warning("plan_handoff.role_lookup_failed", error=str(e)[:160])
        return None


def may_approve(phone: str, tenant_id: str = "", session: Optional[dict] = None) -> bool:
    """May the person behind phone start this plan with their own ✅?

    True for every role holding approve_plan, for unknown users / no role (unchanged behaviour), and
    for a plan an approver already approved through the hand-off. False only for a known role without
    approve_plan (tech_support)."""
    if (_data(session).get("plan_handoff") or {}).get("status") == APPROVED:
        return True
    role = requester_role(phone, tenant_id)
    if role is None:
        return True
    from identity.permissions import role_has
    return role_has(role, "approve_plan")


def _lang(session: Optional[dict], phone: str) -> str:
    try:
        from v2.orchestration import session_manager
        return session_manager.reply_lang(phone, session=session) or "en"
    except Exception as e:  # noqa: BLE001
        _log.debug("plan_handoff.lang_failed", error=str(e)[:120])
        return "en"


def requester_text(lang: str, names: list[str], ref: str, *, already: bool = False) -> str:
    shown = list(dict.fromkeys(n for n in names if n))   # one line per person, even with duplicate names
    who = ", ".join(shown[:3]) + (f" (+{len(shown) - 3})" if len(shown) > 3 else "")
    if lang == "ar":
        if not who:
            return ("📋 الخطة جاهزة، لكن صلاحيتك تسمح بطلب العمل فقط وليس بالموافقة على بدئه، "
                    "ولا يوجد حالياً من يستطيع الموافقة في هذه المساحة. تواصل مع مالك المساحة.")
        head = "⏳ ما زالت الخطة بانتظار الموافقة" if already else "📋 الخطة جاهزة"
        return (f"{head} ({ref}). صلاحيتك تسمح بطلب العمل فقط وليس بالموافقة على بدئه، "
                f"لذلك أُرسلت الخطة إلى {who} للموافقة. ستصلك رسالة هنا عند بدء العمل.")
    if not who:
        return ("📋 The plan is ready, but your role can ask for work, not approve it, and nobody in this "
                "workspace can approve it right now. Contact the workspace owner.")
    head = "⏳ The plan is still waiting for approval" if already else "📋 The plan is ready"
    return (f"{head} ({ref}). Your role can ask for work but not approve it, so the plan was sent to "
            f"{who} for approval. A message arrives here when the work starts.")


def approver_text(lang: str, *, requester: str, ref: str, request: str, steps: list[str]) -> str:
    body = "\n".join(f"  {i}. {s}" for i, s in enumerate(steps[:12], 1))
    if lang == "ar":
        return (f"📋 *طلب موافقة على خطة* — `{ref}`\n\nمن: {requester} (صلاحية طلب فقط)\n"
                f"الطلب: {request[:400]}\n\n{body}\n\nللبدء اكتب: approve {ref}\nللرفض اكتب: deny {ref} السبب")
    return (f"📋 *Plan approval request* — `{ref}`\n\nFrom: {requester} (request-only role)\n"
            f"Request: {request[:400]}\n\n{body}\n\nTo start it reply: approve {ref}\n"
            f"To turn it down reply: deny {ref} <reason>")


def _spec_for(session: dict) -> Optional[dict]:
    try:
        from v2.spec import get_spec
        sid = _data(session).get("spec_id") or ""
        return get_spec(sid) if sid else None
    except Exception as e:  # noqa: BLE001
        _log.warning("plan_handoff.spec_lookup_failed", error=str(e)[:120])
        return None


async def hand_off(session: dict, *, tenant_id: str, phone: str) -> str:
    """Park the plan for an approver and say so. Returns the requester-facing reply."""
    from v2.orchestration import session_manager
    sid = session["id"]
    fresh = session_manager.get_session_by_id(sid) or session
    data = dict(_data(fresh))
    spec = _spec_for(fresh) or {}
    ref = spec.get("ref_code") or ""
    lang = _lang(fresh, phone)
    prev = data.get("plan_handoff") or {}
    if prev.get("status") == PENDING:
        return requester_text(lang, prev.get("approver_names") or [], ref, already=True)

    try:
        from identity.approvers import list_approvers
        approvers = list_approvers(tenant_id)
    except Exception as e:  # noqa: BLE001
        _log.warning("plan_handoff.approvers_failed", error=str(e)[:160])
        approvers = []
    requester_name = phone
    try:
        import db
        u = db.get_user_by_phone(phone, tenant_id=tenant_id) or {}
        requester_name = u.get("name") or u.get("email") or phone
    except Exception as e:  # noqa: BLE001
        _log.debug("plan_handoff.requester_name_failed", error=str(e)[:120])
    steps: list[str] = []
    try:
        from v2.spec import list_todos_for_spec
        steps = [(t.get("description") or "").split("\n")[0][:200]
                 for t in (list_todos_for_spec(spec.get("id") or "") or [])
                 if (t.get("state") or "pending") not in ("cancelled", "skipped")]
    except Exception as e:  # noqa: BLE001
        _log.debug("plan_handoff.steps_failed", error=str(e)[:120])
    from v2 import approver_delivery
    names: list[str] = []
    for a in approvers:
        try:
            msg = approver_text(approver_delivery.approver_lang(a), requester=requester_name, ref=ref,
                                request=spec.get("user_message") or "", steps=steps)
            await approver_delivery.deliver(a, text=msg)
            names.append(a.name or a.email or "an approver")
        except Exception as e:  # noqa: BLE001 — ApproverUnreachable or anything else: try the next one
            _log.warning("plan_handoff.approver_not_reached", user_id=getattr(a, "user_id", "-"),
                         error=f"{type(e).__name__}: {str(e)[:160]}")
    data["plan_handoff"] = {"status": PENDING if names else "unreachable", "ref": ref,
                            "requested_by": phone, "approver_names": names,
                            "at": datetime.now(timezone.utc).isoformat()}
    try:
        session_manager.update(sid, data=data)
    except Exception as e:  # noqa: BLE001
        _log.warning("plan_handoff.persist_failed", error=str(e)[:160])
    _log.info("plan_handoff.parked", session_id=sid[:16], ref=ref, approvers=len(names))
    return requester_text(lang, names, ref)


def find_waiting(tenant_id: str, ref_code: str) -> Optional[dict]:
    """The session whose plan (spec ref S-XXXX) waits for an approver in this tenant, or None."""
    ref = (ref_code or "").strip().upper()
    if not ref or "/" in ref:
        return None
    try:
        import db
        row = db.fetch_one("SELECT id, session_id FROM specs WHERE UPPER(ref_code) = %s AND tenant_id = %s",
                           (ref, tenant_id))
        if not row or not row.get("session_id"):
            return None
        from v2.orchestration import session_manager
        s = session_manager.get_session_by_id(row["session_id"])
    except Exception as e:  # noqa: BLE001
        _log.warning("plan_handoff.lookup_failed", error=str(e)[:160])
        return None
    if not s or (s.get("tenant_id") or "") != (tenant_id or ""):
        return None
    if (_data(s).get("plan_handoff") or {}).get("status") != PENDING:
        return None
    if (s.get("state") or "") not in SPEC_GATE_STATES + tuple(STAGE_GATE_STATES):
        return None
    return s


def _mark(session: dict, status: str, user_id: str, reason: str = "") -> dict:
    from v2.orchestration import session_manager
    data = dict(_data(session))
    h = dict(data.get("plan_handoff") or {})
    h.update(status=status, decided_by=user_id, decided_at=datetime.now(timezone.utc).isoformat(),
             reason=reason or None)
    data["plan_handoff"] = h
    session_manager.update(session["id"], data=data)
    return session_manager.get_session_by_id(session["id"]) or dict(session, data=data)


async def decide(orch, *, session: dict, decision: str, user_id: str, tenant_id: str, reason: str = "") -> str:
    """Apply an approver's decision on a parked plan. Caller verified user_id is an approver."""
    from v2.orchestration import session_manager
    from v2.orchestration.feedback_window import close_window, open_window
    spec = _spec_for(session) or {}
    ref = spec.get("ref_code") or ""
    phone = session.get("phone") or ""
    channel = session.get("channel") or "web"
    chat_id = session.get("chat_id") or phone
    lang = _lang(session, phone)
    if decision != "approved":
        _mark(session, DENIED, user_id, reason)
        try:
            from v2.spec import update_spec
            if spec.get("id"):
                update_spec(spec["id"], state="cancelled")
        except Exception as e:  # noqa: BLE001
            _log.warning("plan_handoff.cancel_spec_failed", error=str(e)[:160])
        close_window(session["id"])
        session_manager.close(session["id"], "cancelled")
        if lang == "ar":
            note = f"❌ لم تتم الموافقة على الخطة ({ref})." + (f" السبب: {reason}" if reason else "")
        else:
            note = f"❌ The plan ({ref}) was not approved." + (f" Reason: {reason}" if reason else "")
        try:
            await orch.wa_send(phone, note, channel, chat_id)
        except Exception as e:  # noqa: BLE001
            _log.warning("plan_handoff.requester_note_failed", error=str(e)[:160])
        return f"⛔ Turned down `{ref}`; the requester was told."

    fresh = _mark(session, APPROVED, user_id)
    state = fresh.get("state") or ""
    open_window(fresh["id"], action="approve", scope="all", allow_overwrite_firing=True, explicit=True)
    ws = fresh.get("workspace_id") or ""
    if state in STAGE_GATE_STATES:
        out = await orch._fire_pipeline_intent(fresh, stage=STAGE_GATE_STATES[state], tenant_id=tenant_id,
                                               workspace_id=ws, channel=channel, chat_id=chat_id)
    else:
        out = await orch._fire_pending_intent(fresh, tenant_id, ws, channel, chat_id)
    try:   # the audit trail names who approved, not the requester whose session it is
        from v2.spec import update_spec
        if spec.get("id"):
            update_spec(spec["id"], approved_by=user_id)
    except Exception as e:  # noqa: BLE001
        _log.warning("plan_handoff.approved_by_failed", error=str(e)[:160])
    if out:
        try:
            await orch.wa_send(phone, out, channel, chat_id)
        except Exception as e:  # noqa: BLE001
            _log.warning("plan_handoff.requester_start_note_failed", error=str(e)[:160])
    return f"✅ Approved `{ref}` — the work starts now and the requester is told when it is done."


__all__ = ["may_approve", "hand_off", "find_waiting", "decide", "requester_role",
           "requester_text", "approver_text", "PENDING", "APPROVED", "DENIED"]
