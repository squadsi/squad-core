"""Regression for the 2026-06-03 planner chain-walk fix.

Customer-visible failure: spec_f1288ce0fb274ea2 (Acme Smart
Qualification Funnel). Primary planning model deepseek-v4-pro burned
its tool-call budget without producing usable output, the planner's
internal `force_answer` failed, returned a ~184-char stub, gate1
rejected it ("analysis too short"), spec ended with no PR — even
though glm-5 / kimi-k2.6 / qwen.qwen3-coder-next were unused in the
`planning` chain.

The fix wraps `_plan_milestone`'s `run_unified_analysis` call with
`v2.chain_walker.walk_chain`. These tests lock the contract:

  1. When the primary's output is too short (< 500 chars), the walker
     walks to secondary.
  2. When the primary's output is empty, the walker walks.
  3. When the primary raises (provider error), the walker walks.
  4. When a model in the chain returns >= 500 chars, the walk stops
     there and that model's payload becomes the planner's `result`.
  5. The contract "100% sure primary will fail" — the walker doesn't
     walk on a primary that PASSES the gate even when downstream
     post-processing (BLOCKED detection, re-analysis injection) would
     have fired retries. The walker's job is "walk on bad LLM output";
     the planner's job is "decide what to do with good LLM output."
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from v2.chain_walker import (
    CallAttempt,
    compose_gates,
    gate_empty,
    gate_provider_error,
    gate_too_short,
    walk_chain,
)


def _stub_chain(chain: list[tuple[str, str]]):
    """Patch the chain resolver to walk through `chain` in order."""

    def _primary(_stage):
        return chain[0] if chain else ("", "")

    def _fallback(current, _stage):
        for i, (m, _) in enumerate(chain):
            if m == current and i + 1 < len(chain):
                return chain[i + 1]
        return ("", "")

    return patch.multiple(
        "claude_runner",
        _get_litellm_model=_primary,
        _get_litellm_fallback=_fallback,
    )


@pytest.mark.asyncio
async def test_planner_walks_chain_when_primary_returns_too_short():
    """Symptom from spec_f1288ce0fb274ea2: primary returns 184 chars,
    secondary returns proper plan. Walker must hand the secondary's
    payload to the caller."""
    payloads = {}

    async def call(model, provider):
        # Mimic UnifiedResult shape minimally — caller checks .analysis,
        # .ok, .error and treats payload as the native result.
        result = MagicMock()
        result.analysis = "stub from primary" if model == "primary" else "x" * 700
        result.ok = True
        result.error = ""
        payloads[model] = result
        return CallAttempt(
            model=model, provider=provider,
            content=result.analysis, payload=result,
        )

    gate = compose_gates(gate_provider_error, gate_empty, gate_too_short(min_chars=500))

    with _stub_chain([
        ("primary", "p1"), ("secondary", "p2"), ("tertiary", "p3"),
    ]):
        walk = await walk_chain("planning", call_fn=call, gate_fn=gate)

    assert walk.ok is True
    assert walk.tried == ["primary", "secondary"]
    # Caller unwraps payload — it must be the SECONDARY's result,
    # not the primary's stub.
    assert walk.last_attempt.payload is payloads["secondary"]
    assert len(walk.last_attempt.content) == 700


@pytest.mark.asyncio
async def test_planner_walks_chain_on_provider_exception():
    """If the primary raises mid-call (Bedrock 503, rate limit), the
    walker treats it as a recoverable provider error and walks."""
    async def call(model, provider):
        if model == "primary":
            raise RuntimeError("HTTP 503 ServiceUnavailable")
        result = MagicMock()
        result.analysis = "x" * 700
        result.ok = True
        return CallAttempt(
            model=model, provider=provider,
            content=result.analysis, payload=result,
        )

    gate = compose_gates(gate_provider_error, gate_empty, gate_too_short(min_chars=500))

    with _stub_chain([("primary", "p1"), ("secondary", "p2")]):
        walk = await walk_chain("planning", call_fn=call, gate_fn=gate)

    assert walk.ok is True
    assert walk.tried == ["primary", "secondary"]


@pytest.mark.asyncio
async def test_planner_chain_exhausted_returns_clear_failure():
    """Every model returns garbage. The result's `error` must include
    `planning chain` so the customer-facing message points at the right
    stage instead of being indistinguishable from analysis failure."""
    async def call(model, provider):
        result = MagicMock()
        result.analysis = ""
        return CallAttempt(
            model=model, provider=provider,
            content="", payload=result,
        )

    gate = compose_gates(gate_empty)

    with _stub_chain([("p", "x"), ("s", "y"), ("t", "z")]):
        walk = await walk_chain("planning", call_fn=call, gate_fn=gate)

    assert walk.ok is False
    assert "planning chain" in walk.error.lower()
    assert walk.tried == ["p", "s", "t"]


@pytest.mark.asyncio
async def test_planner_first_attempt_passes_does_not_walk():
    """The 100%-sure-primary-failed contract: when the primary produces
    output that passes the gate (>= 500 chars, no exception, non-empty),
    the walker MUST NOT consult the chain. Walking unnecessarily would
    burn LLM budget on a healthy primary."""
    async def call(model, provider):
        result = MagicMock()
        result.analysis = "x" * 5000
        return CallAttempt(
            model=model, provider=provider,
            content=result.analysis, payload=result,
        )

    gate = compose_gates(gate_provider_error, gate_empty, gate_too_short(min_chars=500))

    with _stub_chain([("primary", "p1"), ("secondary", "p2")]):
        walk = await walk_chain("planning", call_fn=call, gate_fn=gate)

    assert walk.ok is True
    assert walk.tried == ["primary"], (
        "Walker walked on a HEALTHY primary — violates the "
        "100%-sure-primary-failed contract."
    )


@pytest.mark.asyncio
async def test_planner_cancel_check_halts_walk_immediately():
    """Customer pressed ❌ between attempts. Walker must NOT burn the
    rest of the chain even though gate would have allowed it to."""
    seen = []

    async def call(model, provider):
        seen.append(model)
        result = MagicMock()
        result.analysis = ""
        return CallAttempt(model=model, provider=provider, content="", payload=result)

    gate = compose_gates(gate_empty)

    # Cancel fires after the first attempt.
    n = {"calls": 0}

    def cancel_check():
        n["calls"] += 1
        return n["calls"] > 1

    with _stub_chain([("primary", "p1"), ("secondary", "p2"), ("tertiary", "p3")]):
        walk = await walk_chain(
            "planning", call_fn=call, gate_fn=gate, cancel_check=cancel_check,
        )

    assert seen == ["primary"]
    assert walk.ok is False


# ─────────────────────────────────────────────────────────────────────
# 2026-06-04 BLOCKED-refusal gate
# ─────────────────────────────────────────────────────────────────────
# Customer-visible failure spec_5cc8cbda543e4d2e: the planner returned
# a 3254-token output that PASSED the length floor but was actually a
# BLOCKED refusal. Without this gate the walker stopped on the BLOCKED
# refusal; siblings never got a chance to produce a real plan. The
# `_planner_gate_not_blocked` gate detects the BLOCKED marker on the
# first line and treats it as a recoverable failure.

@pytest.mark.asyncio
async def test_planner_walks_chain_on_blocked_refusal():
    """A long BLOCKED refusal must walk the chain. The next model in
    the chain may produce a real plan instead of refusing."""
    from v2.chain_walker import GateVerdict
    from v2.orchestration.spec_pipeline import _detect_planner_marker

    def _gate_not_blocked(attempt):
        txt = attempt.content or ""
        if not txt:
            return None
        marker = _detect_planner_marker(txt)
        if marker.get("blocked"):
            return GateVerdict(
                passed=False,
                reason=f"planner BLOCKED: {marker.get('blocked_reason', '')[:160]}",
                recoverable_with_chain=True,
            )
        return None

    async def call(model, provider):
        if model == "primary":
            # Long BLOCKED refusal — passes the length floor but is a
            # refusal, not a plan. Without the BLOCKED gate the walker
            # would stop here.
            text = (
                "BLOCKED: I need to verify your local file. Share the "
                "exact lines and I will produce a plan.\n"
                + ("filler content to pass the length floor " * 30)
            )
        else:
            # Secondary produces a real plan.
            text = (
                "## Plan\n\n"
                "**File: src/auth.ts** — add new endpoint\n\n"
                + ("plan body " * 100)
            )
        result = MagicMock()
        result.analysis = text
        return CallAttempt(
            model=model, provider=provider,
            content=text, payload=result,
        )

    gate = compose_gates(
        gate_provider_error,
        gate_empty,
        gate_too_short(min_chars=500),
        _gate_not_blocked,
    )

    with _stub_chain([
        ("primary", "p1"), ("secondary", "p2"), ("tertiary", "p3"),
    ]):
        walk = await walk_chain("planning", call_fn=call, gate_fn=gate)

    assert walk.ok is True
    assert walk.tried == ["primary", "secondary"], (
        "BLOCKED gate did not walk past the refusing primary — "
        "this is the exact bug spec_5cc8cbda543e4d2e hit."
    )


@pytest.mark.asyncio
async def test_planner_no_changes_needed_does_not_walk():
    """NO_CHANGES_NEEDED is a LEGITIMATE planner outcome — the gate
    must NOT walk away from it. Walking would burn LLM budget on a
    correct answer."""
    from v2.chain_walker import GateVerdict
    from v2.orchestration.spec_pipeline import _detect_planner_marker

    def _gate_not_blocked(attempt):
        marker = _detect_planner_marker(attempt.content or "")
        if marker.get("blocked"):
            return GateVerdict(
                passed=False,
                reason="planner BLOCKED",
                recoverable_with_chain=True,
            )
        return None

    seen = []

    async def call(model, provider):
        seen.append(model)
        text = (
            "NO_CHANGES_NEEDED: This project does not require any "
            "changes for the current todo — the requested feature is "
            "scoped to a different project in this workspace."
            + (" filler to pass length floor" * 20)
        )
        result = MagicMock()
        result.analysis = text
        return CallAttempt(
            model=model, provider=provider,
            content=text, payload=result,
        )

    gate = compose_gates(
        gate_provider_error,
        gate_empty,
        gate_too_short(min_chars=500),
        _gate_not_blocked,
    )

    with _stub_chain([("primary", "p1"), ("secondary", "p2")]):
        walk = await walk_chain("planning", call_fn=call, gate_fn=gate)

    assert walk.ok is True
    assert seen == ["primary"], (
        "Gate walked on a legitimate NO_CHANGES_NEEDED outcome — "
        "wastes LLM budget on a correct answer."
    )


@pytest.mark.asyncio
async def test_planner_ask_user_does_not_walk():
    """ASK_USER is a LEGITIMATE planner outcome — the gate must NOT
    walk. The customer needs to clarify, not a different model."""
    from v2.chain_walker import GateVerdict
    from v2.orchestration.spec_pipeline import _detect_planner_marker

    def _gate_not_blocked(attempt):
        marker = _detect_planner_marker(attempt.content or "")
        if marker.get("blocked"):
            return GateVerdict(
                passed=False, reason="planner BLOCKED",
                recoverable_with_chain=True,
            )
        return None

    seen = []

    async def call(model, provider):
        seen.append(model)
        text = (
            "ASK_USER: Should the new endpoint return JSON or "
            "XML? The spec is ambiguous on this point and the "
            "answer changes the entire response handler signature."
            + (" filler to pass length floor" * 20)
        )
        result = MagicMock()
        result.analysis = text
        return CallAttempt(
            model=model, provider=provider,
            content=text, payload=result,
        )

    gate = compose_gates(
        gate_provider_error,
        gate_empty,
        gate_too_short(min_chars=500),
        _gate_not_blocked,
    )

    with _stub_chain([("primary", "p1"), ("secondary", "p2")]):
        walk = await walk_chain("planning", call_fn=call, gate_fn=gate)

    assert walk.ok is True
    assert seen == ["primary"], (
        "Gate walked on a legitimate ASK_USER outcome — clarification "
        "requests are valid signal, not failure."
    )
