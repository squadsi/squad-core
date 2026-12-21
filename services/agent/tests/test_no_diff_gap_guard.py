"""no_diff_gap_guard — refuse a FUZZY "no changes needed" when discovery already
localized a real gap.

Live root (2026-09-16): the customer's "Tamara payment fails for the National-Day
offer" bug was RE-SENT 4× — discovery root-caused it correctly every time, yet the
planner emitted an EMPTY machine_plan whose prose said the handling was "already
present"; the fuzzy `_plan_declares_no_changes` match completed the spec clean
("already in place"); zero code changed. This pins the discriminator: on a spec
where discovery localized a gap, that fuzzy no-op is REFUSED (→ forced re-plan /
honest fail); on a spec where discovery found nothing, a genuine no-op still
completes exactly as before.
"""
import os

from v2.agents.no_diff_gap_guard import discovery_is_bug_intent, discovery_localized_a_gap


# ── the discriminator ────────────────────────────────────────────────────────
def test_root_cause_with_file_is_a_gap():
    # discovery localized the Tamara currency-mismatch to a concrete backend file
    sd = {"discovery_root_cause": {
        "file": "ExampleAcademy/Services/TamaraCheckout.cs", "line": 214,
        "symbol": "BuildCheckout", "minimal_fix_target": "convert line-item to local currency"}}
    assert discovery_localized_a_gap(sd) is True


def test_root_cause_with_symbol_only_is_a_gap():
    assert discovery_localized_a_gap({"discovery_root_cause": {"symbol": "payrequestoffers"}}) is True


def test_root_cause_present_but_empty_is_not_a_gap():
    # a root_cause object that pins nothing concrete → not a gap on this signal
    assert discovery_localized_a_gap({"discovery_root_cause": {"file": "", "symbol": "  "}}) is False


def test_partial_broken_missing_incomplete_components_are_gaps():
    for status in ("partial", "broken", "missing", "incomplete", "absent"):
        sd = {"discovery_component_inventory": [{"component": "x", "status": status}]}
        assert discovery_localized_a_gap(sd) is True, status


def test_all_complete_components_is_NOT_a_gap():
    # genuinely already-built → the fuzzy "already present" no-op stays legitimate
    sd = {"discovery_component_inventory": [
        {"component": "cert download", "status": "complete"},
        {"component": "offers checkout", "status": "complete"},
    ]}
    assert discovery_localized_a_gap(sd) is False


def test_defensive_on_bad_shapes():
    assert discovery_localized_a_gap(None) is False
    assert discovery_localized_a_gap({}) is False
    assert discovery_localized_a_gap("nope") is False
    assert discovery_localized_a_gap({"discovery_root_cause": "not-a-dict"}) is False
    assert discovery_localized_a_gap({"discovery_component_inventory": "not-a-list"}) is False
    assert discovery_localized_a_gap({"discovery_component_inventory": [None, 7, {}]}) is False


# ── combined decision: this is the actual behavior the wiring keys on ─────────
os.environ.setdefault("DATABASE_URL", "postgresql://probe:probe@127.0.0.1:1/probe")  # pragma: allowlist secret
os.environ.setdefault("INTERNAL_WA_SECRET", "probe")
os.environ.setdefault("ADMIN_WEB_TOKEN", "probe")
os.environ.setdefault("CORS_ORIGINS", "http://localhost")

from v2.orchestration.spec_pipeline import _plan_declares_no_changes  # noqa: E402


def _fuzzy_no_diff_accepted(plan_obj, session_data) -> bool:
    """Mirror the classifier decision: the fuzzy no-op is ACCEPTED only when the plan
    narrates no-change AND discovery neither localized a gap NOR classified a bug
    (spec_pipeline.py `_refuse_fuzzy_no_diff = _discovery_has_gap or _discovery_bug_intent`)."""
    refuse = discovery_localized_a_gap(session_data) or discovery_is_bug_intent(session_data)
    return _plan_declares_no_changes(plan_obj) and not refuse


def test_customer_scenario_fuzzy_no_op_is_refused_when_discovery_found_the_gap():
    # the planner's EMPTY plan rationalizes a no-op in prose …
    plan = {"customer_summary": "التعامل مع عرض اليوم الوطني موجود بالفعل، لا حاجة لتعديل.",
            "executor_brief": "The National Day offer handling is already present."}
    # … but discovery localized the real fix → the fuzzy no-op MUST be refused
    sd = {"discovery_root_cause": {"file": "Services/TamaraCheckout.cs", "symbol": "BuildCheckout"}}
    assert _plan_declares_no_changes(plan) is True          # the fuzzy phrase matches
    assert _fuzzy_no_diff_accepted(plan, sd) is False       # …yet it is NOT accepted (RED→GREEN)


def test_genuine_no_op_still_completes_when_discovery_found_nothing():
    # no gap localized, NOT a bug → a real "already present" no-op completes as before
    plan = {"customer_summary": "Already implemented — no changes needed."}
    sd = {"discovery_scope_class": "feature", "discovery_component_inventory": [{"component": "x", "status": "complete"}]}
    assert _fuzzy_no_diff_accepted(plan, sd) is True


# ── 2026-09-17 generalization: bug-intent (unlocalized) also refuses the fuzzy arm ──
def test_bug_intent_at_or_above_floor_is_detected():
    for conf in (0.4, 0.6, 0.9, 1):
        assert discovery_is_bug_intent({"discovery_scope_class": "bug", "discovery_scope_confidence": conf}) is True, conf


def test_low_confidence_or_non_bug_is_not_bug_intent():
    assert discovery_is_bug_intent({"discovery_scope_class": "bug", "discovery_scope_confidence": 0.2}) is False
    assert discovery_is_bug_intent({"discovery_scope_class": "feature", "discovery_scope_confidence": 0.9}) is False
    assert discovery_is_bug_intent({"discovery_scope_class": "bug"}) is False  # no confidence → 0.0
    assert discovery_is_bug_intent({"discovery_scope_class": "bug", "discovery_scope_confidence": "oops"}) is False  # non-numeric → 0.0
    assert discovery_is_bug_intent(None) is False


def test_unlocalized_bug_report_fuzzy_no_op_is_refused():
    # THE generalization: discovery classified it a bug but could NOT localize a gap
    # (no root_cause, no broken inventory) — the fuzzy "already present" MUST still be
    # refused (this is the class that false-completed + got re-sent, e.g. Tamara).
    plan = {"customer_summary": "This is already handled in the payment flow.",
            "executor_brief": "The behavior already exists; no change needed."}
    sd = {"discovery_scope_class": "bug", "discovery_scope_confidence": 0.5}  # bug, unlocalized
    assert discovery_localized_a_gap(sd) is False            # discovery did NOT localize
    assert _plan_declares_no_changes(plan) is True           # the fuzzy phrase matches
    assert _fuzzy_no_diff_accepted(plan, sd) is False        # …yet REFUSED via bug-intent (RED→GREEN)
