"""v2/orchestration/approve_direct.py - an explicit approve starts the work
directly; the "approve the whole plan?" confirm step is kept only for typed
input that is ambiguous / low confidence.

Incident 2026-10-21 04:16 UTC (Slack, session 94ea0801): the user clicked the
plan card's ✅ button. The edge posted "✅ تمام، بلّشت" instantly, then the
gate handler answered with a 7s "approve the whole plan? ✅ Confirm / ❌ Back"
prompt (English labels inside an Arabic message) and the work only started
when that window auto-confirmed. "Started" followed by "confirm?" is a
contradiction, and the click already WAS the confirmation.

Contract; off restores the
pre-fix behaviour):
  * approve BUTTON click on a card (structured approve_* action, or a ✅
    sq_action button carrying the rendering session id) -> no confirm step;
    execution starts at once. One ack: the edge one (utils/once dedup key
    shared with the orchestrator).
  * TYPED approval ("✅", "ok", "تمام", ...) -> starts directly only when the
    intent router says approve with confidence >= 0.85, scope=all, no extra
    detail in the message, and this is the user's only plan awaiting
    approval. Otherwise the confirm prompt is shown and NO start ack is sent
    until the confirm resolves (the ack is sent when the intent fires).
"""
from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.approve_direct")
_OFF = {"0", "off", "false", "no", "disabled"}
HIGH_CONFIDENCE = 0.85

# (session_id, IntentResult) of the intent router's verdict for the request in
# flight - set by SpecOrchestrator._classify_session_intent, read by the gate.
_routed: ContextVar[tuple] = ContextVar("sq_routed_intent", default=("", None))

# Thanks-style replies are NOT approvals even though they are bare affirmations.
_NOT_APPROVAL = frozenset({"thanks", "thanx", "thx", "ty", "thank you", "شكرا",
                           "شكراً", "يسلمو", "\U0001f64f"})

_APPROVAL_STATES = ("spec_pending_approval", "spec_todos_pending_approval",
                    "spec_plans_pending_approval", "spec_pending_confirmation",
                    "spec_todos_pending_confirmation", "spec_plans_pending_confirmation")


def enabled() -> bool:
    return True


def remember_intent(session_id: str, intent: Any) -> Any:
    _routed.set((str(session_id or ""), intent))
    return intent


def routed_intent(session_id: str) -> Any:
    sid, intent = _routed.get()
    return intent if sid and sid == str(session_id or "") else None


def is_approve_click(text: str) -> bool:
    """True when the request in flight is an approve BUTTON click."""
    from .action_dispatch import current_button_action, current_target_session_id
    from .session_ux import is_strong_approval
    btn = current_button_action()
    if btn in ("approve_analysis", "approve_plan"):
        return True
    if btn and btn != "sq_action":
        return False  # revise / cancel / per-todo buttons
    if not (btn or current_target_session_id()):
        return False  # typed message
    return is_strong_approval(text)


def early_ack_allowed(text: str) -> bool:
    """May the orchestrator post the start ack before routing? Only for a
    click (the click IS the confirmation). Typed approvals are acked when the
    intent actually fires, so a confirm prompt is never preceded by 'started'."""
    return is_approve_click(text)


def _is_bare_approval(text: str) -> bool:
    from .session_ux import is_strong_approval
    from .user_intent import _BARE_AFFIRMATIONS
    t = (text or "").strip().strip(" .!?،؛…").strip().lower()
    if not t or t in _NOT_APPROVAL:
        return False
    return t in _BARE_AFFIRMATIONS or is_strong_approval(t)


def is_single_pending_plan(session: dict) -> bool:
    """No OTHER session of this user is waiting at an approval gate (so a
    bare 'ok' can't be meant for a different plan). Fails closed (False ->
    keep the confirm step) on any error."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT 1 FROM v2_sessions WHERE tenant_id IS NOT DISTINCT FROM %s "
                "AND phone = %s AND id <> %s AND state = ANY(%s) LIMIT 1",
                (session.get("tenant_id"), session.get("phone"), session["id"],
                 list(_APPROVAL_STATES)),
            )
            return cur.fetchone() is None
    except Exception as e:  # noqa: BLE001
        _log.warning("approve_direct.pending_lookup_failed", error=str(e)[:160])
        return False


def skip_confirm_reason(session: dict, text: str, parsed: Optional[Any]) -> str:
    """'' -> keep the confirm step; 'button' / 'typed_high_confidence' -> start
    the work now. parsed is the strict-grammar ParsedIntent (may be empty)."""
    if is_approve_click(text):
        return "button"
    intent = routed_intent(session.get("id", ""))
    if intent is None or getattr(intent, "intent", "") != "approve":
        return ""
    if float(getattr(intent, "confidence", 0) or 0) < HIGH_CONFIDENCE:
        return ""
    if (getattr(intent, "scope", "") or "all") != "all" or getattr(intent, "points", None):
        return ""
    if parsed is not None and getattr(parsed, "action", ""):
        if (parsed.action != "approve" or parsed.scope != "all"
                or (parsed.feedback or "").strip()):
            return ""  # points / extra detail -> the confirm window collects it
    elif not _is_bare_approval(text):
        return ""
    if not is_single_pending_plan(session):
        return ""
    return "typed_high_confidence"


def is_unsure_typed_approve(session: dict, text: str) -> bool:
    """A bare 'ok' / 'تمام' the router reads as approve (>= 0.5) but not
    confidently enough to start: show the confirm prompt, not a nudge."""
    intent = routed_intent(session.get("id", ""))
    return bool(intent is not None and getattr(intent, "intent", "") == "approve"
                and float(getattr(intent, "confidence", 0) or 0) >= 0.5
                and _is_bare_approval(text))


async def start_now(orch, session: dict, *, stage: str, reason: str, tenant_id: str,
                    workspace_id: str, channel: str, chat_id: str) -> str:
    """Approve-all and fire immediately through the normal (atomic, firing-
    locked) intent path - the same code the confirm / auto-confirm runs."""
    from . import session_manager
    from .feedback_window import open_window
    sid = session["id"]
    open_window(sid, action="approve", scope="all", points=[], initial_feedback="", explicit=True)
    _log.info("approve.direct_start", session_id=str(sid)[:16], stage=stage, reason=reason)
    if stage == "spec":
        session_manager.update(sid, state="spec_pending_confirmation")
        return await orch._fire_pending_intent(session, tenant_id, workspace_id, channel, chat_id)
    session_manager.update(sid, state=orch._STAGE_CONFIRM_STATES[stage])
    return await orch._fire_pipeline_intent(session, stage=stage, tenant_id=tenant_id,
                                            workspace_id=workspace_id, channel=channel,
                                            chat_id=chat_id)


def start_ack(orch, session: dict, channel: str, chat_id: str) -> bool:
    """The one start ack for an approval that is firing NOW. Deduped with the
    edge click ack and the pre-route click ack (same utils/once key)."""
    from .session_ux import post_approve_ack
    return post_approve_ack(orch, session, channel, chat_id)
