"""Regression for the 2026-06-09 planner capture-vs-gate-empty bug.

Customer-visible failure: spec_dd9f1107721941d4 ms_e28d5f284cd4 ended
with `data.last_error = "Analysis produced no output"` even though
the cost ledger proved the chain escalated all the way to Sonnet AND
Sonnet ran 8 successful rounds producing thousands of output tokens.

Root cause: when a reasoning-mode model (DeepSeek v4-pro, GLM-5,
Sonnet in structured-output mode) correctly calls the `submit_plan`
tool, the response shape is `content=""` + `tool_calls=[submit_plan(
args)]` + `reasoning_content="..."`. The captured args ARE the plan,
but `_planner_call_fn` was building `_CW_Attempt(content="")`. The
composed gate ran `gate_empty` BEFORE `_planner_gate_submit_plan_used`
so the walker treated a successful tool-call as an empty response
and walked the chain. Every model behaved identically → the captured
plan from each was discarded → walker exhausted → spec failed.

Fix:
  1. `_planner_call_fn` reconstructs the captured plan JSON inline
     and assigns it to `_r.analysis` so `_CW_Attempt.content` is
     non-empty when the tool was called.
  2. New `_make_planner_gate_capture_ok` factory builds a gate that
     returns `GateVerdict(passed=True)` (explicit short-circuit PASS)
     when `_submit_plan_capture` is non-empty, placed FIRST in
     `compose_gates` so it pre-empts `gate_empty` / `gate_too_short`.

These tests pin both halves of the contract.
"""
from __future__ import annotations

import inspect


def test_capture_ok_factory_returns_pass_when_capture_populated():
    """A non-empty capture dict yields an explicit PASS verdict that
    short-circuits the rest of compose_gates."""
    from v2.chain_walker import CallAttempt, GateVerdict
    from v2.orchestration.spec_pipeline import _make_planner_gate_capture_ok

    capture = {"machine_plan": {"files_to_modify": [{"path": "a.py"}]}}
    gate = _make_planner_gate_capture_ok(capture_ref=capture)

    # Even with empty content (the bug shape), the gate must pass.
    attempt = CallAttempt(model="m", provider="p", content="")
    verdict = gate(attempt)

    assert isinstance(verdict, GateVerdict), (
        "capture-ok gate must return a non-None GateVerdict when capture "
        "is populated — that's how compose_gates short-circuits"
    )
    assert verdict.passed is True, (
        "capture-ok gate must return passed=True so the composed verdict "
        "is passed=True (walker stops walking)"
    )


def test_capture_ok_factory_returns_none_when_capture_empty():
    """An empty capture dict yields None — the gate is a happy-path
    short-circuit, not a failure path. Downstream gates decide."""
    from v2.chain_walker import CallAttempt
    from v2.orchestration.spec_pipeline import _make_planner_gate_capture_ok

    gate = _make_planner_gate_capture_ok(capture_ref={})
    attempt = CallAttempt(model="m", provider="p", content="some plan text")
    assert gate(attempt) is None


def test_composed_gate_passes_on_capture_even_with_empty_content():
    """Integration: with the capture-ok gate first, an empty-content
    attempt that has a populated capture must produce a PASS verdict
    from the composed gate. Pre-fix this would fail at gate_empty."""
    from v2.chain_walker import (
        CallAttempt,
        compose_gates,
        gate_empty,
        gate_provider_error,
        gate_too_short,
    )
    from v2.orchestration.spec_pipeline import _make_planner_gate_capture_ok

    capture = {"machine_plan": {"files_to_modify": [{"path": "a.py"}]}}
    capture_gate = _make_planner_gate_capture_ok(capture_ref=capture)

    composed = compose_gates(
        capture_gate,                # FIRST — must pre-empt gate_empty
        gate_provider_error,
        gate_empty,
        gate_too_short(min_chars=500),
    )

    # The bug shape: empty content + populated capture + no exception
    attempt = CallAttempt(model="m", provider="p", content="")
    verdict = composed(attempt)

    assert verdict.passed is True, (
        f"Composed gate must pass when capture is populated (model "
        f"called submit_plan correctly). Got verdict={verdict!r}. "
        f"If this fails, gate_empty is firing before capture_ok — the "
        f"compose_gates ORDER is wrong."
    )


def test_composed_gate_still_fails_empty_when_no_capture():
    """Sanity: without a capture, gate_empty still fires on empty
    content. The new gate is a happy-path short-circuit only — it
    must not block legitimate failures."""
    from v2.chain_walker import (
        CallAttempt,
        compose_gates,
        gate_empty,
        gate_provider_error,
        gate_too_short,
    )
    from v2.orchestration.spec_pipeline import _make_planner_gate_capture_ok

    capture: dict = {}
    capture_gate = _make_planner_gate_capture_ok(capture_ref=capture)

    composed = compose_gates(
        capture_gate,
        gate_provider_error,
        gate_empty,
        gate_too_short(min_chars=500),
    )

    attempt = CallAttempt(model="m", provider="p", content="")
    verdict = composed(attempt)

    assert verdict.passed is False
    assert verdict.recoverable_with_chain is True
    assert "no output" in verdict.reason.lower()


def test_compose_gates_call_lists_capture_ok_before_gate_empty():
    """Belt-and-braces: source-level pin on the ORDER of gates in
    `_plan_milestone`'s compose_gates call. If someone reorders them
    in a future commit (or removes the capture-ok gate), this catches
    it. Source-level read is immune to sys.modules pollution per
    feedback_ruff_and_pytest_before_push.
    """
    from v2.orchestration import spec_pipeline
    src = inspect.getsource(spec_pipeline._plan_milestone)

    # Find the compose_gates(...) call with the planner gates.
    cg_idx = src.find("compose_gates(")
    assert cg_idx >= 0, "could not find compose_gates(...) call in _plan_milestone"

    # Pull a window that contains the gate list (next ~400 chars cover it).
    window = src[cg_idx:cg_idx + 600]

    capture_idx = window.find("_planner_gate_capture_ok")
    empty_idx = window.find("gate_empty")
    too_short_idx = window.find("gate_too_short")

    assert capture_idx >= 0, (
        "compose_gates(...) in _plan_milestone no longer mentions "
        "_planner_gate_capture_ok — the 2026-06-09 fix has regressed. "
        "See test_planner_capture_priority.py for context."
    )
    assert empty_idx >= 0, "compose_gates lost gate_empty"
    assert too_short_idx >= 0, "compose_gates lost gate_too_short"

    assert capture_idx < empty_idx, (
        f"_planner_gate_capture_ok must appear BEFORE gate_empty in "
        f"compose_gates — otherwise gate_empty fires on the empty "
        f"content from a successful submit_plan call and walks the "
        f"chain. Got capture_idx={capture_idx}, empty_idx={empty_idx}."
    )
    assert capture_idx < too_short_idx, (
        "_planner_gate_capture_ok must appear BEFORE gate_too_short"
    )


def test_planner_call_fn_mirrors_captured_plan_into_analysis():
    """The other half of the fix: `_planner_call_fn` reconstructs the
    captured plan and assigns it to `_r.analysis` so the
    `_CW_Attempt.content` it builds is non-empty. Source-level pin —
    no need to stand up the live planner stack."""
    from v2.orchestration import spec_pipeline
    src = inspect.getsource(spec_pipeline._plan_milestone)

    # The function defines _planner_call_fn inline. Pull a window
    # starting at that definition.
    fn_idx = src.find("async def _planner_call_fn")
    assert fn_idx >= 0, "could not find _planner_call_fn definition"

    # Look in the next ~3000 chars for the reconstruct call.
    window = src[fn_idx:fn_idx + 3000]

    assert "reconstruct_plan_json" in window, (
        "_planner_call_fn no longer calls reconstruct_plan_json — the "
        "captured plan won't reach _CW_Attempt.content and the "
        "downstream gates will see empty content again."
    )
    assert "_submit_plan_capture" in window, (
        "_planner_call_fn no longer references _submit_plan_capture "
        "— the capture-mirroring fix has regressed"
    )
    assert "_r.analysis = _captured_plan" in window or (
        "_r.analysis" in window and "_captured_plan" in window
    ), (
        "_planner_call_fn must mirror the reconstructed plan into "
        "_r.analysis so _CW_Attempt(content=_r.analysis or '') is "
        "non-empty for downstream gates"
    )
