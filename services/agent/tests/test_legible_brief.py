"""The non-technical opener gets a plain-language WHAT-brief, not the
technical card (LEGIBLE_APPROVAL_TIERED_AUTONOMY_PLAN 2026-08-17).

Philosophy: the opener is the only authority on WHAT was asked, so they
must approve — but a non-technical user clicking a dense technical card is
consent theater. The brief is outcome-framed, jargon-free, and still ends
in the ✅/📝/❌ tail so the Slack/WhatsApp approve buttons render.
"""
from addons.slack import blocks as slack_formatter
from v2.orchestration.spec_approval_ui import format_spec_approval_message


def _spec(risk_level="LOW"):
    return {
        "id": "spec_x",
        "user_message": "the assignment window has no search",
        "analysis": {
            "intent": "Add a search box to the course-assignment window",
            "confidence": 0.85,
            "risk_level": risk_level,
        },
        "acceptance_criteria": [
            "You can type to filter the course list while assigning",
            "The existing assignment still works",
        ],
    }


def _todos(risk="medium"):
    return [{
        "id": "todo_1",
        "description": "Add a client-side search filter to the assignment list",
        "project_ids": ["proj_ce367410ff14"],
        "data": {"title": "Add a search box to filter courses",
                 "risk": risk, "edit_project_ids": ["proj_ce367410ff14"]},
    }]


def test_brief_is_legible_and_jargon_free():
    out = format_spec_approval_message(_spec(), _todos(), nontechnical=True)
    # The WHAT is present, in plain language.
    assert "Add a search box" in out
    assert "Here's what I'll do for you" in out
    assert "You'll get:" in out
    assert "type to filter the course list" in out
    # NO jargon leaks: project ids, confidence %, risk dots, internal vocab.
    for banned in ("proj_", "Confidence", "85%", "risk_level", "Scope:",
                   "Todos", "done_when", "🟡", "🔴", "🟢"):
        assert banned not in out, f"jargon {banned!r} leaked into the brief"


def test_brief_keeps_the_button_tail():
    """The ✅/📝/❌ tail must still parse as a 3-button action block so the
    opener can actually approve."""
    out = format_spec_approval_message(_spec(), _todos(), nontechnical=True)
    assert "✅ Yes, go ahead" in out
    assert "📝 Change something" in out
    assert "❌ Cancel" in out
    found = slack_formatter._extract_multiline_actions(out)
    assert found is not None, "brief tail did not parse into Slack buttons"
    actions, _ = found
    assert len(actions) == 3, f"expected 3 action buttons, got {len(actions)}"


def test_brief_sensitivity_note_gated_on_risk():
    hi = format_spec_approval_message(_spec("HIGH"), _todos("high"),
                                      nontechnical=True)
    assert "sensitive" in hi.lower(), "high-risk brief missing the care note"
    lo = format_spec_approval_message(_spec("LOW"), _todos("medium"),
                                      nontechnical=True)
    assert "sensitive" not in lo.lower(), "low-risk brief should stay quiet"


def test_brief_sensitivity_note_fires_on_critical_todo():
    """spec_gen's _VALID_RISKS includes "critical"; _todo_meta's icon clamp
    folds it to "medium", which silently suppressed the note for the MOST
    sensitive tier (fable review 2026-08-17). The raw risk must gate it."""
    out = format_spec_approval_message(_spec("LOW"), _todos("critical"),
                                       nontechnical=True)
    assert "sensitive" in out.lower(), "critical-risk brief missing the note"


def test_brief_names_the_affected_app_but_never_raw_ids():
    """WHERE the change lands is information, not jargon: a non-technical
    opener must see "this is in the Student Portal" when a human name
    exists — and never a raw proj_ id when it doesn't."""
    named = format_spec_approval_message(
        _spec(), _todos(), nontechnical=True,
        projects={"proj_ce367410ff14": {"name": "Student Portal"}},
    )
    assert "This is in: Student Portal." in named
    assert "proj_" not in named
    unnamed = format_spec_approval_message(
        _spec(), _todos(), nontechnical=True,
        projects={"proj_ce367410ff14": {}},
    )
    assert "This is in" not in unnamed
    assert "proj_" not in unnamed


def test_technical_opener_unchanged():
    """nontechnical=False (default) must NOT render the brief — the
    technical card path is untouched."""
    out = format_spec_approval_message(_spec(), _todos(), nontechnical=False)
    assert "Here's what I'll do for you" not in out
