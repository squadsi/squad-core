"""Red→green for the analyzer_gate_blocked "analysis is empty" collapse.

SISA 2026-09-30 — spec_fd8aa38525004070 (founder's Acme cert-issuance
bug). gates.sanitize_analysis strips paired tags WITH their content, so an
analysis wholly wrapped in one paired semantic tag (no inner code fence)
collapses to "" → GATE 1 "analysis is empty" → milestone hard-fail
(analyzer_gate_blocked). preserve_over_stripped_analysis recovers the real
analysis by unwrapping the tags, without resurrecting genuine tool leaks and
without touching the normal (non-collapsed) path.
"""

from v2.agents.analysis_sanitize_guard import preserve_over_stripped_analysis
from v2.gates import sanitize_analysis

# A substantive, grounded analysis (well over the gate's 200-char floor) with
# NO inner code fence — exactly the shape that collapses under sanitize.
_REAL = (
    "The bug is in services/certificates/issue.py:212 where enroll_check() "
    "queries MAS_B2B_EnrollInCourse instead of MAS_TRA_Courses, so diploma "
    "enrollments read as 'User Not Enrolled'. Fix: switch the lookup table and "
    "join MAS_COU_Curriculum -> MAS_CUR_Courses. I read the trainee-list route "
    "and confirmed the enrolled ids are present in MAS_TRA_Courses."
)


def _empty(s: str) -> bool:
    return not (s or "").strip()


def test_red_sanitize_collapses_wrapped_analysis():
    """RED: the raw over-strip destroys a real analysis wrapped in one tag."""
    for wrapped in (
        f"<analysis>\n{_REAL}\n</analysis>",
        f'<investigation depth="deep">\n{_REAL}\n</investigation>',
        f"<findings>{_REAL}</findings>\n",
    ):
        assert _empty(sanitize_analysis(wrapped)), "expected sanitize to collapse"


def test_green_guard_recovers_wrapped_analysis():
    """GREEN: the guard keeps the analysis instead of shipping empty."""
    for wrapped in (
        f"<analysis>\n{_REAL}\n</analysis>",
        f'<investigation depth="deep">\n{_REAL}\n</investigation>',
        f"<findings>{_REAL}</findings>\n",
    ):
        out = preserve_over_stripped_analysis(wrapped)
        assert not _empty(out), "guard must recover the analysis"
        assert "MAS_TRA_Courses" in out
        assert len(out) >= 200  # clears the gate's deterministic floor


def test_normal_path_unchanged():
    """Non-collapsing input is returned exactly as sanitize produced it."""
    out = preserve_over_stripped_analysis(_REAL)
    assert out == sanitize_analysis(_REAL)
    assert "MAS_TRA_Courses" in out


def test_genuine_empty_stays_empty():
    """Whitespace-only / blank raw must not be resurrected into anything."""
    for blank in ("", "   \n\n  ", None):
        assert _empty(preserve_over_stripped_analysis(blank or ""))


def test_tool_leak_not_resurrected():
    """A pure tool/protocol leak collapses AND stays empty (honest reject)."""
    leak = "<function_calls><invoke name='read'><parameter name='p'>x</parameter></invoke></function_calls>"
    assert _empty(sanitize_analysis(leak))
    assert _empty(preserve_over_stripped_analysis(leak))


def test_unpaired_angle_in_prose_survives():
    """Unwrap must not eat unpaired '<' — e.g. List<string> in prose."""
    body = _REAL + " The handler returns List<string> from the query."
    out = preserve_over_stripped_analysis(f"<analysis>{body}</analysis>")
    assert "List<string>" in out


def test_multi_envelope_keeps_both_bodies():
    """<thinking>…</thinking><analysis>…</analysis> — both prose bodies kept."""
    reasoning = "First I read the enrollment tables to see which one the route uses."
    wrapped = f"<thinking>{reasoning}</thinking><analysis>{_REAL}</analysis>"
    assert _empty(sanitize_analysis(wrapped))
    out = preserve_over_stripped_analysis(wrapped)
    assert reasoning in out
    assert "MAS_TRA_Courses" in out
