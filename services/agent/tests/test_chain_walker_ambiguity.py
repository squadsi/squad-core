"""test_chain_walker_ambiguity — 2026-06-22 (Phase 2).

The ambiguity tier: a CATASTROPHICALLY low confidence means the INPUT is
unspeccable (no sibling model will help), distinct from the 0.72 "weak
model → walk" tier. `gate_input_ambiguous` halts the walk
(recoverable_with_chain=False) and flags needs_clarification, which
`walk_chain` propagates onto WalkResult.

Default floor is 0.0 = DISABLED (opt-in), so the gate is inert unless a
caller passes a floor or sets SQ_CHAIN_AMBIGUITY_FLOOR. Verifies both the
gate primitive (pure) and the WalkResult propagation (via asyncio.run, so
no pytest-asyncio dependency).
"""
from __future__ import annotations

import asyncio
from unittest.mock import patch

from v2.chain_walker import (
    CallAttempt,
    GateVerdict,
    compose_gates,
    gate_empty,
    gate_input_ambiguous,
    gate_low_confidence,
    walk_chain,
)


def _att(conf):
    return CallAttempt(model="m", provider="p", content="x" * 50, confidence=conf)


# ── gate primitive (pure) ─────────────────────────────────────────────
def test_disabled_by_default_floor_zero():
    assert gate_input_ambiguous(0.0)(_att(0.01)) is None


def test_abstains_when_no_confidence():
    assert gate_input_ambiguous(0.25)(CallAttempt(model="m", provider="p")) is None


def test_above_floor_abstains():
    assert gate_input_ambiguous(0.25)(_att(0.30)) is None


def test_below_floor_halts_and_flags_clarification():
    v = gate_input_ambiguous(0.25)(_att(0.15))
    assert v is not None
    assert v.passed is False
    assert v.recoverable_with_chain is False
    assert v.needs_clarification is True


# ── composition order: ambiguity BEFORE low-confidence ─────────────────
def test_catastrophic_halts_rather_than_walks():
    """0.15 must trip the ambiguity gate (halt), not the 0.72 walk gate."""
    gate = compose_gates(gate_input_ambiguous(0.25), gate_low_confidence(0.72))
    v = gate(_att(0.15))
    assert v.recoverable_with_chain is False and v.needs_clarification is True


def test_midrange_still_walks():
    """0.50 is above ambiguity (0.25) but below the 0.72 floor → WALK."""
    gate = compose_gates(gate_input_ambiguous(0.25), gate_low_confidence(0.72))
    v = gate(_att(0.50))
    assert v.passed is False
    assert v.recoverable_with_chain is True
    assert v.needs_clarification is False


# ── walk_chain propagates needs_clarification onto WalkResult ──────────
def _stub_chain(chain):
    def _primary(_stage):
        return chain[0] if chain else ("", "")

    def _fallback(current, _stage):
        for i, (m, _) in enumerate(chain):
            if m == current and i + 1 < len(chain):
                return chain[i + 1]
        return ("", "")

    return patch.multiple(
        "claude_runner", _get_litellm_model=_primary, _get_litellm_fallback=_fallback,
    )


def test_walk_result_carries_needs_clarification_and_stops_early():
    calls = {"n": 0}

    async def call(model, provider):
        calls["n"] += 1
        return CallAttempt(model=model, provider=provider, content="y" * 50, confidence=0.10)

    gate = compose_gates(gate_input_ambiguous(0.25), gate_low_confidence(0.72))

    with _stub_chain([("a", "p1"), ("b", "p2"), ("c", "p3")]):
        result = asyncio.run(walk_chain("spec_generation", call_fn=call, gate_fn=gate))

    assert result.ok is False
    assert result.needs_clarification is True
    # Halted on the FIRST attempt — did not walk the rest of the chain.
    assert calls["n"] == 1
    assert result.tried == ["a"]
    # An ambiguity halt is NOT a chain exhaustion.
    assert result.exhausted is False


def test_genuine_exhaustion_sets_exhausted_flag():
    """Every model fails a RECOVERABLE gate → walk tries them all, then
    returns ok=False with exhausted=True (Phase 3b escalation signal)."""
    async def call(model, provider):
        return CallAttempt(model=model, provider=provider, content="")  # empty → recoverable fail

    gate = compose_gates(gate_empty, gate_input_ambiguous(0.25), gate_low_confidence(0.72))

    with _stub_chain([("a", "p1"), ("b", "p2")]):
        result = asyncio.run(walk_chain("spec_generation", call_fn=call, gate_fn=gate))

    assert result.ok is False
    assert result.exhausted is True
    assert result.needs_clarification is False
    assert result.tried == ["a", "b"]
