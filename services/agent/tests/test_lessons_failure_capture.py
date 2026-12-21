"""2026-10-14 — revive learning memory capture.

The audit proved the lessons table was effectively DEAD (2 rows ever, both
`positive` + `retired`, 0 recallable) despite 285 failed specs — because capture
fired only on customer_revise + feature_correct AND `customer_revise` wasn't even
marked negative (so it distilled positive → never recalled). These pin: (1) the
dominant negative kinds now distil as `negative` (recallable); (2) the auto-review
`is_squad_failure` selector (recurrence always; genuine failure yes; user-cancel /
unverified-only no); (3) review_one_spec is wired to capture.
"""
from __future__ import annotations


# ── (1) negative kinds distil as negative (→ retrievable) ──────────────────
def test_dominant_negative_kinds_are_negative():
    from v2.lessons import NEGATIVE_KINDS, distill_event
    for k in ("customer_revise", "spec_failure", "spec_recurrence",
              "acceptance_fail", "feature_correct"):
        assert k in NEGATIVE_KINDS, k
        d = distill_event({"kind": k, "situation": "X broke", "correction": "do Y"})
        assert d["polarity"] == "negative", k
    # a positive/neutral kind stays positive
    assert distill_event({"kind": "note", "situation": "s"})["polarity"] == "positive"


# ── (2) the capture selector ───────────────────────────────────────────────
def test_is_squad_failure_selector():
    from v2.spec_auto_review import is_squad_failure as f
    # recurrence ALWAYS qualifies (the repeat-bug churn)
    assert f(state="completed", rate=5, signals=[], recurrence=True) is True
    # a genuine terminal failure with a real signal
    assert f(state="failed", rate=1, signals=["terminal_failed"], recurrence=False) is True
    assert f(state="completed", rate=2, signals=["false_complete_no_pr"], recurrence=False) is True
    # NOT a squad failure: user cancel / reject / expire
    assert f(state="cancelled", rate=2, signals=["x"], recurrence=False) is False
    assert f(state="rejected", rate=2, signals=["x"], recurrence=False) is False
    # NOT: unverified-only (a verification gap, not a wrong approach)
    assert f(state="completed", rate=3, signals=["no_behavioural_proof"], recurrence=False) is False
    assert f(state="completed_unverified", rate=3, signals=[], recurrence=False) is False
    # NOT: low rate but no real signal
    assert f(state="completed", rate=2, signals=["no_changes"], recurrence=False) is False


# ── (3) review_one_spec is wired to capture (source assertion — py3.9 can't
#        import v2/__init__) ───────────────────────────────────────────────
def test_review_one_spec_wires_capture():
    import os
    p = os.path.join(os.path.dirname(__file__), "..", "v2", "spec_auto_review.py")
    src = open(p, encoding="utf-8").read()
    body = src.split("def review_one_spec")[1]
    assert "is_squad_failure(" in body
    assert "_lessons.record_event(" in body
    assert "spec_recurrence" in body and "spec_failure" in body


# ── (4) token-less situation is skipped, never a UNIQUE('') mega-row ──
def test_arabic_situation_skipped_in_capture():
    from v2.lessons import trigger_key
    # Phase 8: the tokenizer is Arabic-aware now — an Arabic request keys on its
    # own words (it used to yield '' and was never learned at all) …
    assert trigger_key("عند تصدير شهادة تظهر رسالة خطأ مضللة") != ""
    # … and a situation with NO significant tokens is still skipped: record_event
    # guards on exactly that (so it can't collide onto one support-pumped row).
    assert trigger_key("هذا في من على") == ""
    import os
    p = os.path.join(os.path.dirname(__file__), "..", "v2", "lessons.py")
    body = open(p, encoding="utf-8").read().split("def record_event")[1]
    assert 'if not cand.get("trigger_key")' in body
