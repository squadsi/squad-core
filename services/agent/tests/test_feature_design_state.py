"""P2: structured cumulative design state (v2/feature_design_state.py).

Each refine reply is classified and folded into a versioned design object that
the user sees re-rendered (decided vs open) — replacing the old flat history +
"Noted" ack.
"""
from __future__ import annotations

from v2.agents.discovery.models import (
    DiscoveryQuestion,
    DiscoveryReport,
    DiscoveryStep,
)
from v2.feature_design_state import (
    STATE_KEY,
    apply_reply,
    clarify_fallback,
    classify_reply,
    dump_state,
    extract_terms,
    is_converged,
    load_state,
    render_state,
    reply_language,
    seed_state,
    t,
)


def _report() -> DiscoveryReport:
    return DiscoveryReport(
        summary="Add Coach AI",
        plan=[
            DiscoveryStep(title="Add endpoint", acceptance_check="returns 200"),
            DiscoveryStep(title="Add UI"),
        ],
        questions=[DiscoveryQuestion(text="per course or per lesson?")],
    )


def test_classify_reply():
    assert classify_reply("no, we already use Bedrock") == "correct"
    assert classify_reply("مش هيك، احنا ع Claude") == "correct"
    assert classify_reply("also add a CSV export") == "add"
    assert classify_reply("كمان زيد تصدير") == "add"
    assert classify_reply("make the panel collapsible") == "refine"
    assert classify_reply("") == "refine"


def test_seed_state_from_report():
    s = seed_state(_report(), "coach ai")
    assert s["goal"] == "Add Coach AI"
    assert s["flows"] == ["Add endpoint", "Add UI"]
    assert s["acceptance_criteria"] == ["returns 200"]
    assert s["open_questions"] == ["per course or per lesson?"]
    assert s["version"] == 1 and s["round"] == 0


def test_apply_add_appends_flow_and_decision_without_mutating_input():
    s0 = seed_state(_report(), "coach ai")
    s1 = apply_reply(s0, "also add a CSV export", "add")
    # input untouched (pure)
    assert s0["version"] == 1 and s0["decisions"] == []
    # new state grew
    assert s1["version"] == 2 and s1["round"] == 1
    assert "also add a CSV export" in s1["flows"]
    assert s1["decisions"][-1]["kind"] == "add"


def test_apply_add_rulelike_also_becomes_acceptance_criterion():
    s = apply_reply(seed_state(_report(), "x"), "must log every request", "add")
    assert "must log every request" in s["acceptance_criteria"]


def test_apply_correct_resolves_oldest_open_question():
    s0 = seed_state(_report(), "x")
    assert s0["open_questions"]               # has one
    s1 = apply_reply(s0, "no, scope it per course", "correct")
    assert s1["open_questions"] == []         # oldest popped
    assert s1["decisions"][-1]["kind"] == "correct"


def test_is_converged():
    assert is_converged({"open_questions": [], "flows": ["x"]}) is True
    assert is_converged({"open_questions": ["q"], "flows": ["x"]}) is False
    assert is_converged({"open_questions": [], "flows": [],
                         "acceptance_criteria": []}) is False


def test_render_state_shows_design_and_build_hint_when_converged():
    s = {"goal": "Add Coach AI", "flows": ["Add endpoint"],
         "acceptance_criteria": ["returns 200"], "decisions": [],
         "open_questions": [], "round": 2}
    out = render_state(s, max_rounds=8)
    assert "Add Coach AI" in out and "Add endpoint" in out
    assert "build" in out.lower() or "ابنيه" in out


def test_state_json_roundtrip():
    s = seed_state(_report(), "x")
    restored = load_state({STATE_KEY: dump_state(s)})
    assert restored == s
    assert load_state({}) is None


# ── P2b: delta re-grounding ──────────────────────────────────────────
def test_extract_terms_prefers_identifiers_and_drops_stopwords():
    assert "Bedrock" in extract_terms("no, we already use Bedrock")
    terms = extract_terms("also add a CSV export")
    assert "CSV" in terms
    assert "add" not in [t.lower() for t in terms]      # stopword filtered
    assert len(extract_terms("make it nicer please")) <= 2


def test_apply_reply_carries_evidence_and_grounded():
    s = apply_reply(seed_state(_report(), "x"), "no, we use Bedrock", "correct",
                    evidence=["p1/app/llm.py"], grounded=True)
    d = s["decisions"][-1]
    assert d["grounded"] is True and d["evidence"] == ["p1/app/llm.py"]


def test_render_omits_internal_grounding_markers():
    # 2026-06-21: grounded/unverified is pipeline-internal — it must NOT surface
    # to the customer render. Users who answered the open questions saw
    # "⚠ غير مؤكَّد" on their (product-decision) answers and read it as "my
    # answer didn't take". The grounding state is still tracked on the decision
    # dict (test_apply_reply_carries_evidence_and_grounded) for the build gate.
    base = seed_state(_report(), "x")
    s = apply_reply(base, "use Bedrock", "correct",
                    evidence=["p1/llm.py"], grounded=True)
    s = apply_reply(s, "add holograms", "add", evidence=[], grounded=False)
    out_en = render_state(s, max_rounds=8)              # default en
    assert "unverified" not in out_en and "grounded" not in out_en
    assert "use Bedrock" in out_en and "add holograms" in out_en  # decisions shown
    out_ar = render_state(s, max_rounds=8, lang="ar")
    assert "غير مؤكَّد" not in out_ar and "مؤسَّس" not in out_ar
    # internal grounding state preserved for the gate:
    assert s["decisions"][-1]["grounded"] is False
    assert s["decisions"][-2]["grounded"] is True


def test_t_helper_picks_language():
    assert t("EN", "AR", "en") == "EN"
    assert t("EN", "AR", "ar") == "AR"
    assert t("EN", "AR", "") == "EN"


def test_render_state_localized_single_language():
    s = seed_state(_report(), "x")
    en = render_state(s, max_rounds=8, lang="en")
    assert "Updated design" in en and "التصميم المحدّث" not in en
    ar = render_state(s, max_rounds=8, lang="ar")
    assert "التصميم المحدّث" in ar and "Updated design" not in ar


def test_reground_delta_no_ids_is_safe():
    from v2.feature_design import _reground_delta
    assert _reground_delta("", "", "anything") == ([], False)


# ── clarify intent: "I don't understand this question" ───────────────
def test_classify_clarify_is_detected_first():
    assert classify_reply("I don't understand this question") == "clarify"
    assert classify_reply("what do you mean?") == "clarify"
    assert classify_reply("مش فاهم السؤال") == "clarify"
    assert classify_reply("شو يعني streamed؟") == "clarify"


def test_clarify_does_not_swallow_normal_intents():
    assert classify_reply("also add CSV export") == "add"
    assert classify_reply("make the panel collapsible") == "refine"
    assert classify_reply("add a clarify button") == "add"   # not misclassified


def test_reply_language_proportion_rule():
    assert reply_language("Add a Coach AI tab that answers questions") == "en"
    assert reply_language("بدي أضيف تبويب مدرب ذكي لصفحة الدرس للطالب") == "ar"
    # non-letters (digits / % / emoji / punctuation) are ignored
    assert reply_language("Stream responses? 100% yes 🎯") == "en"
    # arabic-dominant with one English term stays Arabic
    assert reply_language("بدي أعمل تبويب CoachAI بصفحة الدرس وللطالب") == "ar"
    assert reply_language("") == "en"


def test_clarify_fallback_lists_questions_by_lang():
    qs = ["Stream responses?", "Persist history per user/lesson?"]
    en = clarify_fallback(qs, "en")
    assert "open questions" in en and "Stream responses?" in en
    ar = clarify_fallback(qs, "ar")
    assert "الأسئلة المفتوحة" in ar and "Persist history per user/lesson?" in ar


def test_reground_delta_uses_atlas_evidence(monkeypatch):
    import sys
    import types

    class _N:
        def __init__(self, fp):
            self.file_path = fp
            self.name = fp

    fake = types.ModuleType("atlas")
    fake.lookup = (
        lambda tid, *, workspace_id, name, limit=10:
        [_N("p1/app/coach.py")] if name else []
    )
    monkeypatch.setitem(sys.modules, "atlas", fake)
    from v2.feature_design import _reground_delta
    ev, grounded = _reground_delta("t1", "w1", "also add CoachExport")
    assert grounded is True
    assert "p1/app/coach.py" in ev
