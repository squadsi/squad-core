"""2026-07-22: a revision that can't produce an actionable spec must surface
the REAL reason, not a flat "Revision failed".

Live incident (session beb6d44b): a SCORM revise walked all 4 spec-gen models;
each picked a different target repo → every attempt below the confidence floor
→ needs_clarification. The revise path showed "Revision failed. Reply with
clearer feedback", hiding the one actionable thing (say which repo / what to
change). _revise_failure_message gives new-message parity.
"""
from v2.orchestration.spec_orchestrator import _revise_failure_message


def test_needs_clarification_asks_what_and_where():
    msg = _revise_failure_message(
        {"needs_clarification": True, "exhausted": True, "attempts": 4},
        {"error": "spec_request_no_todos"}, "low confidence (0.62 < 0.72)", "en")
    low = msg.lower()
    assert "revision failed" not in low  # not the flat dead-end
    # points the user at the missing decision
    assert "where" in low or "repo" in low or "app" in low


def test_spec_request_no_todos_code_is_not_leaked():
    msg = _revise_failure_message(
        {}, {"error": "spec_request_no_todos"}, "", "en")
    assert "spec_request_no_todos" not in msg  # internal code never shown


def test_customer_safe_reason_is_shown_verbatim():
    reason = "I couldn't tell which page you meant — the dashboard or the report view?"
    msg = _revise_failure_message({}, {"error": reason}, "parse", "en")
    assert reason in msg


def test_generic_fallback_still_localizes():
    msg = _revise_failure_message({}, {}, "timeout", "en")
    assert msg  # never blank
    assert isinstance(msg, str)
