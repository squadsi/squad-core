"""test_gate_block_readfirst_fallback.py — gate-blocked planning refusals must
reach the read-first recovery.

Defect (SISA 2026-09-17, spec_bee4f091fb194865, Example — "some trainees are
missing from the Certificate Issuance list"): the request decomposed into a
FRONTEND milestone (old-panel page) and a BACKEND milestone (the trainee-list
endpoint — the actual data fix). Same failure class in both (the planner burned
its budget without reading source), yet:

  • FRONTEND ms_d9719844804d4908 → COMPLETED, shipped a PR
    (data.readfirst_recovery_trigger="exhaustion", planning_rounds_total=27).
  • BACKEND  ms_12947958c0fb4265 → HARD-FAILED, no_diff=true,
    failure_cause="analyzer_gate_blocked",
    last_error="Analysis blocked: Explicit refusal — no investigation
    performed, only guessed unverified file paths, no concrete fix."
    — and NO readfirst_recovery_trigger key at all: recovery never fired.

Root: a planning run rejected by the analysis quality GATE
(unified.run_unified_analysis GATE 1) returns ok=False with the reason on
`result.error` ("Analysis blocked: …") and a refusal FREE-TEXT analysis that is
neither a `BLOCKED:` marker nor submit_plan JSON. In `_plan_milestone` the
recovery reason is built ONLY from those two seams (`readfirst_block_reason`), so
it is "" — and `readfirst_recovery_trigger` short-circuits on an empty reason
BEFORE it ever checks `code_exposure`. So the structural zero_exposure /
exhaustion nets — which exist precisely for blind, zero-read give-ups — never
run, and the milestone hard-fails with the real backend fix undelivered.

Fix: `gate_block_fallback_reason` surfaces the gate error as the effective block
reason when the marker/anchored seams found none, so the EXISTING structural
nets judge it. The customer-facing gate/verdict code is untouched.

RED→GREEN: at the parent commit `gate_block_fallback_reason` does not exist, so
this module fails at import (RED). At HEAD it imports and every case passes
(GREEN).
"""
from __future__ import annotations

from v2.agents.planner_exhaustion_trigger import readfirst_recovery_trigger
from v2.agents.planner_readfirst_trigger import (
    gate_block_fallback_reason,
    needs_read_first_recovery,
)

# The verbatim gate error from the failing backend milestone (result.error).
_GATE_ERR = (
    "Analysis blocked: Explicit refusal — no investigation performed, only "
    "guessed unverified file paths, no concrete fix."
)


def _trigger(rf_reason: str, *, rounds_used: int, is_external: bool = False,
             code_exposure: int = 0) -> str:
    """Mirror the pipeline's `_plan_milestone` composition around the trigger,
    so the test proves the END-TO-END effect (reason → which net fires), not
    just the helper in isolation. `planning_cap` pinned to the historical 14 so
    the exhaustion threshold (cap-2=12) is deterministic."""
    return readfirst_recovery_trigger(
        rf_reason,
        rounds_used=rounds_used,
        text_match=needs_read_first_recovery(rf_reason),
        is_external_block=is_external,
        planning_cap=14,
        code_exposure=code_exposure,
    )


# ── The bug: with only the marker/anchored seams, a gate-blocked run yields an
# empty reason and recovery NEVER fires — regardless of zero code exposure. ──
def test_pre_fix_empty_reason_never_recovers():
    assert _trigger("", rounds_used=3, code_exposure=0) == ""
    assert _trigger("", rounds_used=13, code_exposure=0) == ""


# ── The fix: the gate error becomes the effective reason, so the structural
# nets judge it. Which net fires depends on rounds (both are valid recoveries):
#   • high rounds (budget exhausted, the realistic prod path for this spec)
#     → "exhaustion"
#   • low rounds + zero exposure (an EARLY blind give-up) → "zero_exposure"
def test_gate_block_reason_recovers_via_exhaustion_at_high_rounds():
    reason = gate_block_fallback_reason("", result_ok=False, result_error=_GATE_ERR)
    assert reason == _GATE_ERR
    # The gate error text does NOT match the phrase allowlist → structural net.
    assert needs_read_first_recovery(reason) is False
    assert _trigger(reason, rounds_used=13, code_exposure=0) == "exhaustion"


def test_gate_block_reason_recovers_via_zero_exposure_at_low_rounds():
    reason = gate_block_fallback_reason("", result_ok=False, result_error=_GATE_ERR)
    assert _trigger(reason, rounds_used=2, code_exposure=0) == "zero_exposure"


# ── Precision: the fallback must NOT broaden beyond the analysis gate. ──
def test_provider_and_infra_errors_are_not_treated_as_gate_blocks():
    # Chain-exhaustion / no-output are different classes handled elsewhere.
    assert gate_block_fallback_reason(
        "", result_ok=False, result_error="planner chain exhausted") == ""
    assert gate_block_fallback_reason(
        "", result_ok=False, result_error="Analysis produced no output") == ""


def test_healthy_result_is_untouched():
    # ok=True (a normal plan) never gets a synthesized recovery reason.
    assert gate_block_fallback_reason(
        "", result_ok=True, result_error="") == ""
    assert gate_block_fallback_reason(
        "", result_ok=True, result_error=_GATE_ERR) == ""


def test_existing_marker_reason_passes_through_unchanged():
    # A real BLOCKED-marker reason already resolved by readfirst_block_reason is
    # never overridden by the gate fallback.
    existing = "could not read the order update implementation during this pass"
    assert gate_block_fallback_reason(
        existing, result_ok=False, result_error=_GATE_ERR) == existing


def test_external_blocker_phrased_in_gate_error_still_excluded_downstream():
    # If the gate rejection names an EXTERNAL cause, the fallback still surfaces
    # it — but the pipeline's is_external_block re-test excludes it, so no
    # (futile) recovery pass runs on a block re-reading can't clear.
    ext = "Analysis blocked: requires access to the Stripe dashboard"
    reason = gate_block_fallback_reason("", result_ok=False, result_error=ext)
    assert reason == ext
    assert _trigger(reason, rounds_used=13, is_external=True, code_exposure=0) == ""
