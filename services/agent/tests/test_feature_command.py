"""/feature Phase 1 — pure foundations: flag (dark by default), explicit
build-trigger detection, round cap, and the state wiring that makes refine
replies route (in SPEC_FLOW_STATES) without being 'busy'-rejected (NOT in
_WORK_STATES)."""
from v2 import feature_design as fd


def test_flag_on(monkeypatch):
    assert fd.feature_cmd_enabled() is True


def test_build_trigger_explicit_true():
    for t in ("build", "Build", "  build it ", "build now", "/feature build",
              "ابنيه", "ابنيها", "ship it"):
        assert fd.is_build_trigger(t) is True, t


def test_build_trigger_false_on_refine_and_ambiguous():
    # Must NOT fire on refine text or ambiguous words — no accidental builds.
    for t in ("", "go", "ok", "yes", "اضف زر", "change the title",
              "build a search bar", "rebuild the layout"):
        assert fd.is_build_trigger(t) is False, t


def test_max_rounds_default(monkeypatch):
    monkeypatch.delenv("SQ_FEATURE_MAX_ROUNDS", raising=False)
    assert fd.max_rounds() == 8


def test_max_rounds_override(monkeypatch):
    monkeypatch.setenv("SQ_FEATURE_MAX_ROUNDS", "3")
    assert fd.max_rounds() == 3


def test_feature_state_routes_but_is_not_a_work_state():
    from v2.orchestration.spec_orchestrator import (
        SPEC_FLOW_STATES,
        SpecOrchestrator,
    )
    # In SPEC_FLOW_STATES → _is_spec_session routes a refine reply to it.
    assert fd.FEATURE_DESIGNING in SPEC_FLOW_STATES
    # NOT a work state → refine replies are processed, not auto-rejected.
    assert fd.FEATURE_DESIGNING not in SpecOrchestrator._WORK_STATES


# ── Phase 2/4 pure helpers ────────────────────────────────────────────
class _FakeStep:
    def __init__(self, title, why=""):
        self.title, self.why = title, why


class _FakeQ:
    def __init__(self, text):
        self.text = text


class _FakeReport:
    def __init__(self, summary="", plan=None, questions=None):
        self.summary = summary
        self.plan = plan or []
        self.questions = questions or []


def test_render_proposal_includes_idea_summary_plan_questions():
    r = _FakeReport(
        summary="Adds national ID to the signup payload.",
        plan=[_FakeStep("Add nationalId to the form", "the API requires it")],
        questions=[_FakeQ("Optional or required?")],
    )
    out = fd.render_proposal("national id on signup", r)
    assert "national id on signup" in out
    assert "Adds national ID" in out
    assert "Add nationalId to the form" in out
    assert "Optional or required?" in out
    assert "build" in out.lower()


def test_build_spec_request_composes_idea_design_refinements():
    req = fd.build_spec_request(
        "dark mode",
        ["use the system theme", "persist the choice"],
        "Proposed: a toggle in settings",
    )
    assert "Build this feature: dark mode" in req
    assert "Approved design:" in req
    assert "toggle in settings" in req
    assert "use the system theme" in req


def test_is_cancel_true_and_false():
    for t in ("cancel", "Cancel", "  إلغاء ", "❌", "stop", "خلص"):
        assert fd.is_cancel(t) is True, t
    for t in ("", "build a thing", "change the title", "ابنيه", "ok"):
        assert fd.is_cancel(t) is False, t


def test_design_summary_is_clean_no_ui_chrome():
    r = _FakeReport(
        summary="Adds nationalId to the signup payload.",
        plan=[_FakeStep("Add nationalId to the form", "the API needs it")],
        questions=[_FakeQ("Optional or required?")],
    )
    s = fd.design_summary(r)
    assert "Adds nationalId" in s
    assert "Add nationalId to the form" in s
    # Build summary must be CLEAN: no UI footer, no idea label, no questions.
    assert "build" not in s.lower()
    assert "Idea:" not in s
    assert "Optional or required?" not in s
