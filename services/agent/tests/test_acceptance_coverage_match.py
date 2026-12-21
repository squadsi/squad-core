"""Red→green for the 2026-09-15 acceptance-coverage binding drift fix.

DEFECT (root, live prod: spec_bee4f091 / spec_d489ceb / spec_202ad2de): the
spec-generator bound each customer acceptance criterion to the todo(s) that
deliver it via `acceptance_criteria[].covered_by_todo_titles`, then FILTERED that
list down to titles matching a real todo using STRICT exact set-membership
(`c.strip().lower() in {title.strip().lower(), …}`). But every consumer of the
result matches tolerantly — `feature_acceptance.criteria_for_todo` with
normalized containment, `coverage_honesty.build_report` with an exact-lowercased
dict lookup against the executed todo title. The upstream filter was therefore
STRICTER than its consumers, so any whitespace / case / punctuation drift (or the
`title = … or desc[:80]` fallback when the LLM omits a todo title) silently
zeroed a criterion's coverage. A criterion the LLM DID bind was reported as
orphaned → `coverage_honesty` stamped it NOT_PLANNED → the spec shipped
`completed_unverified` / `partial_success` even though the todo delivered it.

`_resolve_covered_titles` is the fix: it resolves each asserted entry to the REAL
todo title(s) it refers to using the SAME normalize+containment predicate the
grader uses, canonicalizing so both the containment grader AND the exact
`coverage_honesty` lookup succeed. These tests pin that behavior + its
consistency with the downstream grader.
"""
from __future__ import annotations

from v2.agents.spec_generator import _resolve_covered_titles
from v2.feature_acceptance import criteria_for_todo


def test_exact_match_is_retained_and_canonicalized():
    real = ["Fix Leads rate filter for values >100"]
    # Same title, exact — always kept, canonicalized to the real title.
    assert _resolve_covered_titles(
        ["Fix Leads rate filter for values >100"], real
    ) == ["Fix Leads rate filter for values >100"]


def test_case_and_whitespace_drift_is_recovered():
    # The old strict `.strip().lower() in {…}` filter DROPPED these (extra
    # internal whitespace / different case) → covered_by went empty →
    # false NOT_PLANNED. They must now resolve to the real title.
    real = ["Fix certificate download button endpoint"]
    assert _resolve_covered_titles(
        ["fix  certificate   download BUTTON endpoint"], real
    ) == ["Fix certificate download button endpoint"]


def test_desc_fallback_containment_is_recovered():
    # When the LLM omits a todo `title`, the final title becomes desc[:80];
    # the LLM's covered_by names the fuller intent, so it CONTAINS / is
    # contained-by the real (truncated) title. Recover it.
    real = ["Update the Admin Panel certificate issuance list so batch"]
    covered = ["Update the Admin Panel certificate issuance list so batch 21 trainees appear"]
    assert _resolve_covered_titles(covered, real) == [real[0]]


def test_short_generic_entry_does_not_bleed():
    # A short, generic covered_by entry must NOT bind to unrelated todos by
    # containment (the acceptance_wiring bleed risk). Only length-gated
    # containment or exact equality binds.
    real = [
        "Add API test harness for the funnels endpoint",
        "Add the national-day report export button",
    ]
    assert _resolve_covered_titles(["API"], real) == []
    assert _resolve_covered_titles(["test"], real) == []


def test_unrelated_entry_is_dropped_like_before():
    real = ["Fix the certificate issuance list"]
    # A genuinely orphaned criterion stays orphaned → _uncovered_criteria
    # still surfaces the real decomposition gap.
    assert _resolve_covered_titles(["Completely unrelated marketing task"], real) == []


def test_dedup_and_order_preserved():
    real = ["Backend fix", "Frontend polish and cleanup work"]
    covered = [
        "Frontend polish and cleanup work",
        "Frontend polish and cleanup work",  # dup
        "Backend fix",
    ]
    assert _resolve_covered_titles(covered, real) == [
        "Frontend polish and cleanup work",
        "Backend fix",
    ]


def test_non_list_and_blank_inputs_are_safe():
    assert _resolve_covered_titles(None, ["Real todo title here"]) == []
    assert _resolve_covered_titles("not a list", ["Real todo title here"]) == []
    assert _resolve_covered_titles(["", "   "], ["Real todo title here"]) == []
    assert _resolve_covered_titles(["Real todo title here"], []) == []


def _old_strict_filter(covered, real_titles):
    """The exact pre-fix logic (strict set-membership), inlined so the
    regression is documented: it DROPS the drift cases the new resolver keeps."""
    todo_titles = {t.strip().lower() for t in real_titles}
    covered = covered if isinstance(covered, list) else []
    return [c for c in covered if isinstance(c, str) and c.strip().lower() in todo_titles]


def test_new_resolver_recovers_what_old_strict_filter_dropped():
    # This is the behavioral heart of the fix: on whitespace/case drift the OLD
    # strict filter returned [] (→ false NOT_PLANNED → partial/unverified spec);
    # the new resolver recovers the LLM's binding and canonicalizes it.
    real = ["Fix certificate download button endpoint"]
    drift = ["fix  certificate   download BUTTON endpoint"]
    assert _old_strict_filter(drift, real) == []                      # was broken
    assert _resolve_covered_titles(drift, real) == real               # now recovered


def test_resolution_agrees_with_downstream_grader():
    # The whole point: the resolved (canonical) covered_by must be matchable by
    # the SAME grader that reads it. Feed a drift case and confirm the grader
    # now binds the criterion to the todo.
    real_title = "Fix certificate download button endpoint"
    resolved = _resolve_covered_titles(
        ["fix  certificate   download BUTTON endpoint"], [real_title]
    )
    structured = [{"criterion": "Download works", "covered_by_todo_titles": resolved}]
    assert criteria_for_todo(structured, real_title) == ["Download works"]
