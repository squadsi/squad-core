"""test_clarification_budget_exhausted_build — after the per-todo clarification
budget is exhausted, the retry must FORBID asking again and redirect the planner
to DECIDE and BUILD, never fall through to the generic "change approach" tail.

RED→GREEN for spec_e4a920d5 (2026-10-14, Example "add a new 'trainer English
name' field to the trainer profile card"). Prod logs show the Backend-v1 todo
parked a clarification on the (non-technical) customer FIVE times in 20 minutes:
each re-drive the planner ran search_codebase(trainerName…), found the English-
name column does NOT exist on MAS_DEF_Trainers, then emitted an empty plan with
`executor_brief="No plan: blocked on a clarification"` and asked AGAIN. The
answerability_gate correctly returned answerable=false (nothing to extract — it
is an ADDITIVE build request), so no existing gate rescued it.

#609 added the per-conversation ask budget so the loop dies clean after N asks —
but the exhaust error (`clarification_budget_exhausted: …`) fell through to the
generic `_retry_feedback` tail ("change approach"), so the field still never got
BUILT: the customer was asked the max number of times and then it failed.

This fix completes #609: the exhaust arm (a) FORBIDS another ASK_USER and (b)
tells the planner that for an ADD-a-new-field/column/page request the thing's
absence IS the task — build it (column + migration + wire-up) with safe
nullable/optional defaults. Keyed on the error PREFIX, so it is language-
agnostic (the parked question was Arabic). The serial override chain is pinned so
an embedded English question containing "do not exist" can't clobber the
directive with the plan-verify ("cited files that DO NOT EXIST") guidance.
"""
from __future__ import annotations

import inspect

from v2.orchestration import spec_pipeline_v2 as sp
from v2.orchestration.spec_pipeline_v2 import _retry_feedback

# The verbatim shape the exhaust path emits (spec_pipeline_v2, per-todo planner
# path): "clarification_budget_exhausted: asked N question(s) in window (>= B); "
# followed by up to 150 chars of the (Arabic) parked question.
_EXHAUSTED_AR = (
    "clarification_budget_exhausted: asked 3 question(s) in window (>= 3); "
    "هل تريد أن يظهر حقل اسم المدرب بالانجليزية للطلاب أم داخل لوحة التحكم فقط؟"
)


def test_attempt_1_still_has_no_feedback():
    assert _retry_feedback(1, _EXHAUSTED_AR) == ""


def test_exhausted_budget_forbids_asking_and_forces_build():
    fb = _retry_feedback(2, _EXHAUSTED_AR)
    low = fb.lower()
    assert fb.startswith("AUTO-RETRY")
    # it surfaces the concrete reason
    assert "clarification_budget_exhausted" in fb
    # (a) asking again is forbidden
    assert "forbidden" in low and "ask_user" in low
    # (b) decide-and-build for an additive request (column + migration + wire-up)
    assert "build" in low
    assert "migration" in low
    assert "default" in low  # safe nullable/optional defaults
    # NOT the generic fall-through tail (the RED baseline before this fix)
    assert "change approach" not in low


def test_exhausted_budget_is_language_agnostic():
    # English question embedded — same build directive, keyed on the prefix.
    fb = _retry_feedback(
        2,
        "clarification_budget_exhausted: asked 3 question(s) in window (>= 3); "
        "should the new English-name field be shown to students?",
    )
    low = fb.lower()
    assert "forbidden" in low and "build" in low
    assert "change approach" not in low


def test_exhausted_arm_wins_over_embedded_zero_file_substring():
    # The embedded question text could substring-trip a later arm (here "0 file").
    # The exhaust arm is placed FIRST, so the build directive must still win.
    fb = _retry_feedback(
        2,
        "clarification_budget_exhausted: asked 3 question(s) in window (>= 3); "
        "should the 0 file upload widget appear on the new field?",
    )
    low = fb.lower()
    assert "forbidden" in low and "build" in low
    # not the zero-file-change directive
    assert "wrote 0 files" not in low and "edit files" not in low


def test_contract_redo_still_takes_precedence():
    # A contract redo must still return its WHOLE directive, never the build tail.
    directive = "CONTRACT_PRODUCER_MISSING — build it\n- BUILD: GET /x"
    fb = _retry_feedback(2, directive)
    assert fb.startswith("CONTRACT REDO") and directive in fb


def test_generic_error_unchanged():
    # Regression guard: an ordinary error still gets the generic "change approach".
    fb = _retry_feedback(3, "build failed: compile error in X.cs")
    assert "change approach" in fb.lower()


def test_serial_override_chain_pins_clar_exhausted_before_do_not_exist():
    # The serial retry override chain must handle clarification_budget_exhausted
    # (keep the _retry_feedback directive whole) BEFORE the plan_verify / "do not
    # exist" arm, or an embedded English question containing "do not exist" would
    # clobber the build directive.
    src = inspect.getsource(sp._after_todo_pipeline_result_v2)
    i_clar = src.find('"clarification_budget_exhausted" in _retry_err.lower()')
    i_dne = src.find('"do not exist" in _retry_err.lower()')
    assert i_clar != -1, "serial override chain missing the clar-exhausted pin"
    assert i_dne != -1, "serial override chain missing the plan_verify arm"
    assert i_clar < i_dne, "clar-exhausted pin must precede the 'do not exist' arm"
    assert "serial_retry_clar_exhausted" in src
