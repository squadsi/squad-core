"""Open feedback window beats the intent router (live 2026-07-20 11:58Z).

Incident: user clicked 📝, got "Type your feedback below", typed
"ايضا في الل landing page". The LLM intent router classified that text
INTENT_SCOPE_ADD and _handle_scope_add consumed it — the revise window's
feedback_buffer stayed empty, and 120s later the sweep dropped the
revise with "No feedback received" (sent TWICE — concurrent sweeps both
claimed the expired window; that path skipped the mark_firing guard).

Contract pinned here:
  1. While a window is open in `confirming` phase, _route_session must
     NOT run the intent-router interception — free text is the answer
     to our own prompt and flows to the gate handler / feedback buffer.
  2. The empty-revise drop path claims the window atomically via
     mark_firing before notifying — racers skip.
"""
import inspect


def test_router_skips_classifier_when_window_confirming():
    import v2.orchestration.spec_orchestrator as so
    src = inspect.getsource(so.SpecOrchestrator._route_session)
    # guard computed from the live window phase...
    assert "_win_confirming" in src
    assert '"confirming"' in src
    # ...and it gates the classifier call
    assert "not current_button_action() and not _win_confirming" in src


def test_confirming_window_also_gates_continue_or_cancel_fallback():
    """2026-07-22 recurrence: clicking 📝 opened the window (state
    spec_pending_confirmation) but the next free-text note
    ("new panel and admin panel") still hit the 1/2 menu. Root: the
    _win_confirming guard only skipped the LLM classifier — the RULE-BASED
    continue-or-cancel fallback below it never checked _win_confirming, so
    it fired the menu and stranded the note. Pin: the fallback that calls
    _fire_continue_or_cancel_prompt must also be gated by not _win_confirming
    so free text falls through to _handle_confirmation's feedback buffer."""
    import re

    import v2.orchestration.spec_orchestrator as so
    src = inspect.getsource(so.SpecOrchestrator._route_session)
    # Isolate the rule-based fallback block: the `if (...)` whose body is the
    # _fire_continue_or_cancel_prompt call. Its condition must include the
    # window guard.
    m = re.search(
        r"if \(state in PARKED_GATE_STATES(.*?)\):\s*\n\s*"
        r"return await self\._fire_continue_or_cancel_prompt",
        src, re.DOTALL,
    )
    assert m, "rule-based continue-or-cancel fallback block not found"
    assert "not _win_confirming" in m.group(1), (
        "the continue-or-cancel fallback must not fire while a feedback "
        "window is confirming — free text is the answer to our own prompt"
    )


def test_drop_path_claims_window_atomically():
    import v2.orchestration.feedback_window as fw
    src = inspect.getsource(fw)
    # the empty-revise drop must claim via mark_firing BEFORE it closes
    # the window and sends the customer notice (the message string
    # literal, distinct from mentions inside comments).
    guard = "if mark_firing(sid) is None:"
    notice = '"No changes received — nothing was changed.'
    assert guard in src
    assert notice in src
    assert src.index(guard) < src.index(notice)
