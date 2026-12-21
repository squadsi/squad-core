"""
v2/orchestration/action_dispatch.py — structured button-click dispatch.

Replaces the pre-2026-04-19 pattern where every Slack (and WhatsApp
interactive) button click was translated into an emoji string (✅
/ ❌ / 📝 / "cancel") before being POSTed to /message. That
emoji-bridge hack had two failures in five days:

  - The Revise button emitted ❌ identical to Cancel, so
    parse_approval mapped Revise to action=cancel and cascaded a
    sprint's dependent stories to "dependency failed"
    (session eaa1f1e2, 2026-04-19).
  - Any tenant localisation or Unicode variant of ✅ / ❌ risked
    silent misroute through parse_approval.

Now: button clicks POST a structured `action` field to /message.
This module classifies that action and maps it to the existing
approval path without ever touching parse_approval. parse_approval
is reserved for genuinely typed user text.

Contract:
  - Each known action_id maps to an ApprovalResult directly.
  - Unknown action_ids return None — caller falls through to the
    text path so nothing breaks on new button additions.
"""
from __future__ import annotations

from contextvars import ContextVar
from typing import Optional

from .spec_approval import ApprovalResult

# ─────────────────────────────────────────────────────────────────────
# Per-request action context. /message sets this when the POST body
# carries an `action` field; downstream approval handlers read it
# BEFORE parse_approval so a button click never hits the emoji-text
# heuristic. Contextvars propagate into asyncio.create_task spawns —
# the _safe_background re-analysis path inherits it without threading.
# ─────────────────────────────────────────────────────────────────────

current_action_var: ContextVar[str] = ContextVar(
    "sq_current_action", default="",
)


def current_button_action() -> str:
    """Return the action_id for the request in flight, or '' if the
    caller typed a text message instead of clicking a button."""
    return (current_action_var.get() or "").strip()


# Target session id for the request in flight. Populated by /message
# when an interactive dispatcher (Slack button) forwards it. When
# non-empty, orchestrator entry points MUST route to this specific
# session instead of looking up "active session for phone" — that's
# what closes the cross-session approval bug where clicker X's
# active session ate clicker X's approval on session Y.
current_target_session_id_var: ContextVar[str] = ContextVar(
    "sq_target_session_id", default="",
)


def current_target_session_id() -> str:
    return (current_target_session_id_var.get() or "").strip()


# Slack thread the user acted in (2026-10-20 approve-ack incident):
# None -> unknown (legacy callers), "" -> channel top level, "<ts>" -> that
# thread. Read by v2/orchestration/session_ux.py so the instant approve ack
# lands where the user clicked, not in the active session's thread.
current_reply_thread_var: ContextVar[Optional[str]] = ContextVar(
    "sq_reply_thread_ts", default=None,
)


def bind_click_context(action: str, session_id: str,
                       reply_thread_ts: Optional[str] = None) -> str:
    """Bind the request's button context on the contextvars above. Returns
    the action label bound ("" = typed message, nothing bound).

    Structured buttons (approve_*/revise_*/cancel_task/…) bind action +
    target session as before. NEW: a
    multi-line sq_action button is forwarded as plain text with NO action but
    WITH the session that rendered the card — pre-fix that session id was
    dropped, so a ✅ on plan A routed to whatever session was active (plan
    B), the 2026-10-20 d9c37f5f/d348e0a5 incident."""
    if reply_thread_ts is not None:
        current_reply_thread_var.set((reply_thread_ts or "").strip())
    action = (action or "").strip()
    session_id = (session_id or "").strip()
    if action and is_button_action(action):
        current_action_var.set(action)
        if session_id:
            current_target_session_id_var.set(session_id)
        return action
    if session_id and not action:
        from .session_ux import button_session_routing_enabled
        if button_session_routing_enabled():
            current_target_session_id_var.set(session_id)
            return "sq_action"
    return ""

# ─────────────────────────────────────────────────────────────────────
# Known action_ids. Keep in sync with:
#   api/slack_events.py::_handle_interactive
#   api/slack_socket.py::_handle_interactive
#   main.py::IncomingMessage.action docstring
# ─────────────────────────────────────────────────────────────────────

ACTION_IDS: frozenset[str] = frozenset({
    "approve_analysis", "approve_plan",
    "revise_analysis",  "revise_plan",
    "cancel_task",
    "sq_action",  # generic button — payload carries the actual intent
    # Per-todo buttons introduced by the spec flow (Phase A). Button
    # value = "<spec_id>:<todo_id>" so spec_orchestrator can correlate
    # the click back to a specific todo.
    "approve_todo",
    "revise_todo",
})


def is_button_action(action: Optional[str]) -> bool:
    """Cheap check for whether the /message payload carries a
    structured action. False on None / empty / unknown values so the
    caller can still fall through to the text path."""
    return bool(action) and action.strip() in ACTION_IDS


def classify_action(
    action: str,
    total_projects: int = 1,
) -> Optional[ApprovalResult]:
    """Map a button action_id to an ApprovalResult, bypassing
    parse_approval's emoji heuristics entirely.

    `total_projects` is only used for approve_all's approved_indices
    field (mirrors parse_approval's behaviour so downstream code
    doesn't need to special-case).

    Returns None if the action is not a recognised approval button —
    caller should treat that as a typed-text message and run
    parse_approval on the `text` field instead.
    """
    if not action:
        return None
    a = action.strip()
    if not a:
        return None

    if a in ("approve_analysis", "approve_plan"):
        return ApprovalResult(
            action="approve_all",
            approved_indices=list(range(1, max(total_projects, 1) + 1)),
        )

    if a in ("revise_analysis", "revise_plan"):
        # Two-step revise: the button click itself carries no user
        # feedback. The handler sees empty revision_text, asks the
        # user what should change, and waits for their next typed
        # message. That typed message goes through parse_approval
        # normally (no action field set) and returns revise with
        # populated revision_text — which IS then used to re-run.
        return ApprovalResult(action="revise", revision_text="")

    if a == "cancel_task":
        return ApprovalResult(action="cancel")

    # sq_action is a generic button whose payload dictates the intent.
    # By the time it reaches this function the caller has already
    # extracted the payload into `text`; the action field alone is not
    # enough to classify. Return None so the text path handles it.
    return None


__all__ = [
    "ACTION_IDS",
    "is_button_action",
    "classify_action",
    "current_action_var",
    "current_button_action",
    "current_target_session_id_var",
    "current_target_session_id",
]
