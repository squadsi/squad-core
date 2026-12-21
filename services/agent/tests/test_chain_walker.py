"""Regression tests for v2.chain_walker.

The walker is the single chokepoint for "primary failed → try next
model in the chain." It must:
  1. Stop on the first PASS verdict.
  2. Walk to the next model on a recoverable failure.
  3. Halt immediately on non-recoverable failure (user cancel etc.)
     even if attempts remain.
  4. Respect max_attempts (default 3, env-overridable).
  5. Compose built-in gates correctly (empty < too_short < confidence).
  6. Surface the LAST failure reason in WalkResult.error.

These tests stub out `_get_litellm_model` / `_get_litellm_fallback`
so they can run without a DB.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from v2.chain_walker import (
    CallAttempt,
    GateVerdict,
    compose_gates,
    gate_empty,
    gate_low_confidence,
    gate_provider_error,
    gate_too_short,
    walk_chain,
)


def _stub_chain(chain: list[tuple[str, str]]):
    """Patch _get_litellm_model / _get_litellm_fallback to return the
    given chain in order. Returns the patcher context (caller wraps
    with `with`)."""
    state = {"idx": 0}

    def _primary(_stage):
        return chain[0] if chain else ("", "")

    def _fallback(current, _stage):
        # Find current in the chain, return the NEXT entry.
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
async def test_first_attempt_passes_returns_immediately():
    async def call(model, provider):
        return CallAttempt(model=model, provider=provider, content="real answer here")

    def gate(attempt):
        return GateVerdict(passed=True)

    with _stub_chain([("primary", "p1"), ("secondary", "p2")]):
        result = await walk_chain("planning", call_fn=call, gate_fn=gate)

    assert result.ok is True
    assert result.tried == ["primary"]
    assert result.last_attempt.content == "real answer here"


@pytest.mark.asyncio
async def test_start_model_begins_walk_mid_chain():
    """start_model resumes the walk on a given model (cache-warm) instead
    of the chain top. The skipped earlier models are NOT tried."""
    calls = []

    async def call(model, provider):
        calls.append(model)
        return CallAttempt(model=model, provider=provider, content="good plan " * 50)

    def gate(attempt):
        return GateVerdict(passed=True)

    with _stub_chain([("m1", "p1"), ("m2", "p2"), ("m3", "p3")]):
        result = await walk_chain(
            "planning", call_fn=call, gate_fn=gate, start_model=("m2", "p2"),
        )

    assert result.ok is True
    assert result.tried == ["m2"]          # started at m2, passed immediately
    assert calls == ["m2"]                 # m1 was NOT cold-started


@pytest.mark.asyncio
async def test_start_model_still_walks_forward_on_failure():
    """If the resumed model fails its gate, the walk continues forward from
    there exactly as a normal walk would — no failover is suppressed."""
    calls = []

    async def call(model, provider):
        calls.append(model)
        # m2 too short → walk; m3 passes
        content = "x" * (700 if model == "m3" else 100)
        return CallAttempt(model=model, provider=provider, content=content)

    gate = compose_gates(gate_too_short(min_chars=500))

    with _stub_chain([("m1", "p1"), ("m2", "p2"), ("m3", "p3")]):
        result = await walk_chain(
            "planning", call_fn=call, gate_fn=gate, start_model=("m2", "p2"),
        )

    assert result.ok is True
    assert result.tried == ["m2", "m3"]    # resumed at m2, walked to m3
    assert calls == ["m2", "m3"]


@pytest.mark.asyncio
async def test_start_model_none_uses_chain_top():
    """No start_model (or empty) → behaves exactly as before: chain top."""
    calls = []

    async def call(model, provider):
        calls.append(model)
        return CallAttempt(model=model, provider=provider, content="good plan " * 50)

    def gate(attempt):
        return GateVerdict(passed=True)

    for start in (None, ("", "")):
        calls.clear()
        with _stub_chain([("m1", "p1"), ("m2", "p2")]):
            result = await walk_chain(
                "planning", call_fn=call, gate_fn=gate, start_model=start,
            )
        assert result.tried == ["m1"], f"start={start!r} should use chain top"
        assert calls == ["m1"]


@pytest.mark.asyncio
async def test_walks_chain_on_recoverable_failure():
    """Founder rule: walk on too_short, walk on low_confidence, walk
    on provider error. This test exercises too_short specifically."""
    calls = []

    async def call(model, provider):
        calls.append(model)
        # primary returns 100 chars (below floor); secondary returns
        # 700 chars (passes); tertiary never reached.
        content = "x" * (700 if model == "secondary" else 100)
        return CallAttempt(model=model, provider=provider, content=content)

    gate = compose_gates(gate_too_short(min_chars=500))

    with _stub_chain([("primary", "p1"), ("secondary", "p2"), ("tertiary", "p3")]):
        result = await walk_chain("planning", call_fn=call, gate_fn=gate)

    assert result.ok is True
    assert result.tried == ["primary", "secondary"]
    assert calls == ["primary", "secondary"]


@pytest.mark.asyncio
async def test_non_recoverable_halts_walk_even_with_attempts_left():
    """User-cancel signal returns recoverable_with_chain=False — the
    walk must STOP, not burn through siblings on a customer who
    already pressed ❌."""
    calls = []

    async def call(model, provider):
        calls.append(model)
        return CallAttempt(model=model, provider=provider)

    def gate(attempt):
        return GateVerdict(
            passed=False,
            reason="user cancelled",
            recoverable_with_chain=False,
        )

    with _stub_chain([("primary", "p1"), ("secondary", "p2")]):
        result = await walk_chain("planning", call_fn=call, gate_fn=gate)

    assert result.ok is False
    assert result.tried == ["primary"]
    assert calls == ["primary"]
    assert result.error == "user cancelled"


@pytest.mark.asyncio
async def test_chain_exhaustion_reports_all_tried_models():
    """Every model in the chain fails recoverably. The result must
    list every model attempted so the operator can see the walk
    pattern in the audit log."""
    async def call(model, provider):
        return CallAttempt(model=model, provider=provider, content="")

    gate = compose_gates(gate_empty)

    with _stub_chain([
        ("primary", "p1"), ("secondary", "p2"), ("tertiary", "p3"),
        ("quaternary", "p4"),
    ]):
        result = await walk_chain("planning", call_fn=call, gate_fn=gate)

    assert result.ok is False
    # Default cap is 3; quaternary should NOT be in tried.
    assert result.tried == ["primary", "secondary", "tertiary"]
    assert "every model in the planning chain" in result.error


@pytest.mark.asyncio
async def test_provider_exception_treated_as_recoverable():
    """The call_fn captures exceptions in CallAttempt.exception. The
    gate must walk on those (a sibling provider may be up)."""
    seen = []

    async def call(model, provider):
        seen.append(model)
        if model == "primary":
            return CallAttempt(
                model=model, provider=provider,
                exception=RuntimeError("HTTP 503"),
            )
        return CallAttempt(model=model, provider=provider, content="ok output passes 500 char floor " * 30)

    gate = compose_gates(gate_provider_error, gate_too_short(min_chars=500))

    with _stub_chain([("primary", "p1"), ("secondary", "p2")]):
        result = await walk_chain("planning", call_fn=call, gate_fn=gate)

    assert result.ok is True
    assert seen == ["primary", "secondary"]


@pytest.mark.asyncio
async def test_low_confidence_walks_with_default_floor():
    """Confidence < 0.72 must walk. This is the founder's explicit
    threshold."""
    async def call(model, provider):
        # primary: 0.65 (below) → walk. secondary: 0.85 → pass.
        c = 0.85 if model == "secondary" else 0.65
        return CallAttempt(
            model=model, provider=provider,
            content="answer", confidence=c,
        )

    gate = compose_gates(gate_low_confidence())

    with _stub_chain([("primary", "p1"), ("secondary", "p2")]):
        result = await walk_chain("classification", call_fn=call, gate_fn=gate)

    assert result.ok is True
    assert result.tried == ["primary", "secondary"]
    assert result.last_attempt.confidence == 0.85


@pytest.mark.asyncio
async def test_max_attempts_cap_respected():
    """Even with a long DB chain, the walker stops after `cap`
    attempts. Protects against pathological loops."""
    async def call(model, provider):
        return CallAttempt(model=model, provider=provider, content="")

    gate = compose_gates(gate_empty)

    long_chain = [(f"m{i}", f"p{i}") for i in range(10)]
    with _stub_chain(long_chain):
        result = await walk_chain(
            "planning", call_fn=call, gate_fn=gate, max_attempts=2,
        )

    assert result.ok is False
    assert len(result.tried) == 2


@pytest.mark.asyncio
async def test_cancel_check_stops_between_attempts():
    """If cancel_check returns True between attempts, the walker
    halts immediately. Used by the per-spec cancel path."""
    seen = []

    async def call(model, provider):
        seen.append(model)
        return CallAttempt(model=model, provider=provider, content="")

    gate = compose_gates(gate_empty)
    cancel_calls = {"n": 0}

    def cancel_check():
        cancel_calls["n"] += 1
        # Cancel BEFORE the second attempt — first iteration sees False.
        return cancel_calls["n"] > 1

    with _stub_chain([("primary", "p1"), ("secondary", "p2")]):
        result = await walk_chain(
            "planning", call_fn=call, gate_fn=gate, cancel_check=cancel_check,
        )

    assert seen == ["primary"]
    assert result.ok is False


@pytest.mark.asyncio
async def test_walker_does_not_crash_if_call_fn_raises():
    """The contract says call_fn must NOT raise, but defensively the
    walker treats a raise as a recoverable provider error and keeps
    walking. Without this a buggy adapter would crash the spec."""
    async def call(model, provider):
        if model == "primary":
            raise ValueError("adapter bug")
        return CallAttempt(model=model, provider=provider, content="x" * 600)

    gate = compose_gates(gate_provider_error, gate_too_short(min_chars=500))

    with _stub_chain([("primary", "p1"), ("secondary", "p2")]):
        result = await walk_chain("planning", call_fn=call, gate_fn=gate)

    assert result.ok is True
    assert result.tried == ["primary", "secondary"]


@pytest.mark.asyncio
async def test_no_models_in_chain_returns_clear_error():
    async def call(model, provider):
        return CallAttempt(model=model, provider=provider)

    gate = compose_gates(gate_empty)

    with _stub_chain([]):
        result = await walk_chain("planning", call_fn=call, gate_fn=gate)

    assert result.ok is False
    assert "no model available" in result.error


def test_env_override_max_attempts(monkeypatch):
    from v2.chain_walker import get_max_attempts

    monkeypatch.setenv("SQ_CHAIN_MAX_ATTEMPTS", "5")
    assert get_max_attempts() == 5
    monkeypatch.setenv("SQ_CHAIN_MAX_ATTEMPTS", "garbage")
    assert get_max_attempts() == 3  # falls back to default
    monkeypatch.setenv("SQ_CHAIN_MAX_ATTEMPTS", "0")
    assert get_max_attempts() == 1  # clamped to ≥ 1


def test_env_override_confidence_floor(monkeypatch):
    from v2.chain_walker import get_confidence_floor

    monkeypatch.setenv("SQ_CHAIN_CONFIDENCE_FLOOR", "0.50")
    assert get_confidence_floor() == 0.50
    monkeypatch.setenv("SQ_CHAIN_CONFIDENCE_FLOOR", "1.5")
    assert get_confidence_floor() == 1.0  # clamped
    monkeypatch.delenv("SQ_CHAIN_CONFIDENCE_FLOOR")
    assert get_confidence_floor() == 0.72  # default founder rule


# ── Provider balance circuit-breaker (#2) ────────────────────────────────

def test_balance_dead_detector_distinguishes_from_transient():
    from v2.chain_walker import _is_balance_dead_error

    bal = CallAttempt(model="glm-5.2", provider="zhipu_direct",
                      exception=Exception("OpenAIException - 余额不足或无可用资源包,请充值。"))
    ins = CallAttempt(model="x", provider="p",
                      exception=Exception("Error: insufficient balance"))
    overload = CallAttempt(model="kimi", provider="moonshot_direct",
                           exception=Exception("RateLimitError: engine is currently overloaded, please try again later"))
    assert _is_balance_dead_error(bal) is True
    assert _is_balance_dead_error(ins) is True
    assert _is_balance_dead_error(overload) is False           # transient → recoverable
    assert _is_balance_dead_error(CallAttempt(model="x", provider="p")) is False


def test_breaker_marks_dead_then_revives_after_cooldown(monkeypatch):
    from v2.chain_walker import (
        _mark_provider_dead,
        _provider_is_dead,
        _reset_dead_providers,
    )
    _reset_dead_providers()
    monkeypatch.setenv("SQ_PROVIDER_DEAD_COOLDOWN_S", "600")
    _mark_provider_dead("zhipu_direct", now=1000.0)
    assert _provider_is_dead("zhipu_direct", now=1100.0) is True   # within cooldown
    assert _provider_is_dead("other", now=1100.0) is False         # unrelated
    assert _provider_is_dead("zhipu_direct", now=1700.0) is False  # cooldown elapsed → revived
    _reset_dead_providers()


@pytest.mark.asyncio
async def test_balance_dead_provider_skipped_on_next_walk():
    from v2.chain_walker import _reset_dead_providers
    _reset_dead_providers()
    chain = [("kimi", "moonshot"), ("deepseek", "deepseek_direct"),
             ("glm-5.2", "zhipu_direct"), ("sonnet", "bedrock")]
    gate = compose_gates(gate_provider_error, gate_low_confidence())

    async def call1(model, provider):
        if model == "glm-5.2":
            return CallAttempt(model=model, provider=provider,
                               exception=Exception("OpenAIException - 余额不足,请充值"))
        if model == "sonnet":
            return CallAttempt(model=model, provider=provider, content="ok plan " * 40, confidence=0.9)
        return CallAttempt(model=model, provider=provider, content="weak", confidence=0.3)

    with _stub_chain(chain):
        r1 = await walk_chain("planning", call_fn=call1, gate_fn=gate, max_attempts=4)
    assert r1.ok is True and r1.last_attempt.model == "sonnet"

    called = []

    async def call2(model, provider):
        called.append(model)
        if model == "sonnet":
            return CallAttempt(model=model, provider=provider, content="ok plan " * 40, confidence=0.9)
        return CallAttempt(model=model, provider=provider, content="weak", confidence=0.3)

    with _stub_chain(chain):
        r2 = await walk_chain("planning", call_fn=call2, gate_fn=gate, max_attempts=4)
    assert "glm-5.2" not in called          # breaker skipped the dead provider — no wasted call
    assert r2.ok is True
    _reset_dead_providers()


# ── Confidence-exhaust → ask the user, don't re-run (#3) ──────────────────

@pytest.mark.asyncio
async def test_confidence_exhaustion_flags_needs_clarification():
    from v2.chain_walker import _reset_dead_providers
    _reset_dead_providers()

    async def call_lowconf(model, provider):
        return CallAttempt(model=model, provider=provider, content="weak", confidence=0.2)

    with _stub_chain([("kimi", "moonshot"), ("deepseek", "deepseek_direct")]):
        r = await walk_chain("spec_generation", call_fn=call_lowconf,
                             gate_fn=gate_low_confidence(), max_attempts=2)
    assert r.exhausted is True
    assert r.needs_clarification is True     # every model agreed → ask, don't re-run


@pytest.mark.asyncio
async def test_transient_exhaustion_does_not_ask_user():
    from v2.chain_walker import _reset_dead_providers
    _reset_dead_providers()

    async def call_err(model, provider):
        return CallAttempt(model=model, provider=provider, exception=Exception("503 overloaded"))

    with _stub_chain([("kimi", "moonshot"), ("deepseek", "deepseek_direct")]):
        r = await walk_chain("planning", call_fn=call_err,
                             gate_fn=gate_provider_error, max_attempts=2)
    assert r.exhausted is True
    assert r.needs_clarification is False    # transient — a retry could still succeed
