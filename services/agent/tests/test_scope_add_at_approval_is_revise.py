"""2026-07-22: scope-add at the un-approved spec gate must REVISE, not queue.

Live incident (session 6870e162): the user's first revise regenerated the
spec fine (the confirming-window fix works). He then sent a second scope note
("Admin Panel and New Panel") while the regenerated spec sat at
spec_pending_approval. The intent router classified it INTENT_SCOPE_ADD and
_handle_scope_add replied "I'll queue this as a follow-up after the current
task ships" — but nothing was executing; the spec was not even approved. The
note was stranded as a phantom post-ship follow-up.

Contract: at spec_pending_approval / spec_pending_confirmation, a scope-add is
a revise — fold it in and regenerate. Only queue-for-later when work is
genuinely in flight (a work state).
"""
import pytest

import v2.orchestration.spec_orchestrator as so
from v2.intent_router import INTENT_SCOPE_ADD


class _Intent:
    intent = INTENT_SCOPE_ADD
    confidence = 0.85
    feedback = "Admin Panel and New Panel"
    scope = ""

    def is_actionable(self):
        return True


class _Win:
    phase = "confirming"
    action = "revise"
    scope = "all"
    points: list = []


class _FakeSM:
    def __init__(self):
        self.updates = []

    def update(self, sid, **kw):
        self.updates.append((sid, kw))

    def add_message(self, *a, **k):
        pass


@pytest.mark.asyncio()
async def test_scope_add_at_approval_opens_revise_not_followup(monkeypatch):
    sid = "6870e162-b4a6-0000-0000-000000000000"
    session = {"id": sid, "phone": "+900000707240",
               "state": "spec_pending_approval",
               "data": {"spec_id": "spec_2aca9f82"}}

    monkeypatch.setattr(so, "current_button_action", lambda: None, raising=False)
    monkeypatch.setattr(so, "session_manager", _FakeSM(), raising=False)

    # No open confirming window (fresh approval gate).
    import v2.orchestration.feedback_window as fw
    monkeypatch.setattr(fw, "get_window", lambda _s: None, raising=False)
    opened = {}
    monkeypatch.setattr(fw, "open_window",
                        lambda _s, **kw: opened.update(kw) or _Win(), raising=False)

    orch = so.SpecOrchestrator(lambda *a, **k: None)

    async def _classify(*a, **k):
        return _Intent()

    monkeypatch.setattr(orch, "_classify_session_intent", _classify)
    monkeypatch.setattr(orch, "_ack_reply_received", lambda *a, **k: None)

    queued = {"called": False}

    async def _no_queue(*a, **k):
        queued["called"] = True
        return "QUEUED"

    monkeypatch.setattr(orch, "_handle_scope_add", _no_queue)

    out = await orch._route_session(
        session, "Admin Panel and New Panel", tenant_id="t",
        workspace_id="w", channel="slack", chat_id="C1")

    assert queued["called"] is False, "scope-add at approval must NOT queue a follow-up"
    assert opened.get("action") == "revise", (
        f"scope-add at approval must open a REVISE window, got {opened!r}")
    assert "Admin Panel and New Panel" in (opened.get("initial_feedback") or ""), (
        "the scope note must seed the revise feedback so it regenerates")
    assert "queue" not in (out or "").lower()
