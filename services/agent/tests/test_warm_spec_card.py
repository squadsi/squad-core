"""Warm spec card — UX overhaul guard (2026-06-13).

The warm/lighter approval card replaces the dense god-mode table when the
flag is on. The central customer-facing approval surface MUST keep three
invariants no matter how the copy is reworded:

  1. Slack buttons still render — `slack_formatter._extract_multiline_actions`
     must find exactly the ✅/📝/❌ tail block (it keys on the leading emoji;
     the block must stay at the absolute tail, blank-line-separated, ≥2 lines).
  2. No internal IDs leak — the card body must contain no `proj_…` id
     (project_ids are resolved to human names; the scrubber is the backstop,
     but the renderer must not depend on it).
  3. Flag OFF reproduces the legacy table byte-for-byte (zero blast radius
     until the flag is flipped).

These pin the load-bearing contracts so a future copy tweak can't silently
break the approve flow or leak a DB key.
"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _legacy_warm_card(monkeypatch):
    """These tests pin the warm card; the owner card has its own tests
    (tests/test_plan_card_owner_2026_11_25.py)."""


def _spec_and_todos():
    """A 3-todo, 2-project spec with one high-risk todo + reference/seq notes
    — exercises every optional row of the warm renderer."""
    spec = {
        "analysis": {
            "intent": "add dark mode toggle",
            "confidence": 0.88,
            "projects": {
                "proj_aaaa1111bbbb": {"role": "edit"},
                "proj_cccc2222dddd": {"role": "edit"},
            },
        },
        "scope_hint": "targeted",
        "acceptance_criteria": [],
        "user_message": "add dark mode",
    }
    todos = [
        {
            "description": "Add the toggle in Settings",
            "data": {
                "title": "Add the toggle in Settings",
                "todo_type": "code_change",
                "risk": "low",
                "edit_project_ids": ["proj_aaaa1111bbbb"],
                "done_when": "toggle flips theme + persists",
            },
        },
        {
            "description": "Add dark palette tokens",
            "data": {
                "title": "Add dark palette tokens",
                "todo_type": "config_change",
                "risk": "high",
                "edit_project_ids": ["proj_cccc2222dddd"],
                "reference_goal": "match existing token format",
                "sequence_notes": "after the toggle lands",
            },
        },
        {
            "description": "Verify across both",
            "data": {
                "title": "Verify across both",
                "todo_type": "verification",
                "risk": "medium",
                "edit_project_ids": ["proj_aaaa1111bbbb", "proj_cccc2222dddd"],
            },
        },
    ]
    projects = {
        "proj_aaaa1111bbbb": {"name": "Web App"},
        "proj_cccc2222dddd": {"name": "Design System"},
    }
    return spec, todos, projects


def _render(monkeypatch, *, warm: bool) -> str:
    if warm:
        pass
    else:
        pass
    from v2.orchestration import spec_approval_ui
    spec, todos, projects = _spec_and_todos()
    return spec_approval_ui.format_spec_approval_message(
        spec, todos, session_id="s1", projects=projects,
    )


def test_warm_card_keeps_three_slack_buttons(monkeypatch):
    """The ✅/📝/❌ tail block must still be detected as 3 Slack buttons."""
    from addons.slack import blocks as slack_formatter
    card = _render(monkeypatch, warm=True)
    res = slack_formatter._extract_multiline_actions(card)
    assert res is not None, "warm card lost its action-button block"
    actions, _ = res
    emojis = [e for e, _, _ in actions]
    assert emojis == ["✅", "\U0001f4dd", "❌"], (
        f"expected ✅/📝/❌ buttons, got {emojis}"
    )


def test_warm_card_renders_to_real_slack_buttons(monkeypatch):
    """End-to-end through format_for_slack: an actions block with 3 buttons."""
    from addons.slack import blocks as slack_formatter
    card = _render(monkeypatch, warm=True)
    out = slack_formatter.format_for_slack(card, session_id="s1")
    btns = [
        el
        for b in out.get("blocks", [])
        if b.get("type") == "actions"
        for el in b.get("elements", [])
        if el.get("type") == "button"
    ]
    assert len(btns) == 3, f"expected 3 Slack buttons, got {len(btns)}"


def test_warm_card_buttons_carry_session_id_for_cross_session_approval(monkeypatch):
    """Each multi-line (sq_action) button's value must embed the RENDERING
    session_id, so a click targets the session that rendered the card — not the
    clicker's active session. Regression: the 3-button spec-approval card
    (✅/📝/❌) carried value=emoji ONLY, so a super-admin clicking Approve on a
    non-technical user's plan fired on the super-admin's own session and the
    spec sat in pending_approval forever (2026-08-17, spec_133e8622)."""
    from addons.slack import blocks as slack_formatter
    from addons.slack.blocks import SESSION_VALUE_SEP
    card = _render(monkeypatch, warm=True)
    out = slack_formatter.format_for_slack(card, session_id="sess_XYZ")
    btns = [
        el
        for b in out.get("blocks", [])
        if b.get("type") == "actions"
        for el in b.get("elements", [])
        if el.get("type") == "button"
    ]
    assert btns, "no buttons rendered"
    for el in btns:
        val = el.get("value", "")
        assert SESSION_VALUE_SEP in val, (
            f"button value {val!r} lacks the session_id sentinel — click would "
            "route to the clicker's session (cross-session approval bug)")
        # The handler splits on the sentinel: emoji stays the intent token,
        # tail is the session to target.
        emoji, _, sess = val.partition(SESSION_VALUE_SEP)
        assert sess == "sess_XYZ", f"embedded session_id wrong: {sess!r}"
        assert emoji and SESSION_VALUE_SEP not in emoji


def test_warm_card_no_project_id_leak(monkeypatch):
    """No raw proj_ database id may appear in the customer-facing body."""
    card = _render(monkeypatch, warm=True)
    assert "proj_" not in card, "internal project id leaked into the warm card"
    # The human names must be there instead.
    assert "Web App" in card and "Design System" in card


def test_warm_card_high_risk_surfaces_low_medium_silent(monkeypatch):
    """Only HIGH-risk todos show the ⚠️ heads-up; low/medium stay quiet."""
    card = _render(monkeypatch, warm=True)
    assert "Heads up" in card, "high-risk heads-up missing"
    # Exactly one heads-up line (only the single high-risk todo).
    assert card.count("Heads up") == 1
    # No per-row risk dots (the ticket-y 🟢🟡🔴 are gone).
    for dot in ("\U0001f7e2", "\U0001f7e1", "\U0001f534"):
        assert dot not in card, f"risk dot {dot!r} should not appear in warm card"


def test_confidence_sentence_bands():
    """The confidence→prose mapping honors the gate's bands."""
    from v2.orchestration.spec_approval_ui import _confidence_sentence
    assert _confidence_sentence(0.91) == "I'm confident about this."
    assert _confidence_sentence(0.80) == "I'm confident about this."
    assert _confidence_sentence(0.65) == "I'm fairly sure about this."
    assert "double-check" in _confidence_sentence(0.40)
    assert "double-check" in _confidence_sentence(0.0)


def test_warm_card_no_actionable_todos(monkeypatch):
    """A spec with no real todos says so plainly (no empty body)."""
    from v2.orchestration import spec_approval_ui
    spec = {"analysis": {"intent": "just saying hi", "confidence": 0.9},
            "user_message": "hi"}
    card = spec_approval_ui.format_spec_approval_message(spec, [], projects={})
    assert "didn't find anything to build" in card
    # Buttons still render even with no todos.
    from addons.slack import blocks as slack_formatter
    assert slack_formatter._extract_multiline_actions(card) is not None
