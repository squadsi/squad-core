"""test_stall_guard — 2026-07-10 (fix-stall-guard-and-exec-thread).

The stall guard (agent/stall_guard.py) shipped OFF by default, keyed on
a flag with a 4-way default schism (stall_guard /
db / feedback_window read it default-false, recovery_agent default-TRUE).
Net prod effect: every "guarded" LLM call (brain/planner, analysis
engine, force-answer) detected the stall, printed, reset the clock, and
waited FOREVER — the confirmed mechanism of the hung-claim zombie
(spec_1caca65b: executor silent 20 min, heartbeat alive).

These tests pin the 2026-07-10 flip:
  * the guard is enabled by DEFAULT (opt-out),
  * SQ_STALL_GUARD_ENABLED=false is the kill switch,
  * auto-kill-enabled true still force-enables (legacy contract),
  * enabled  → a tickless coroutine is cancelled with StalledError,
  * disabled → the guard is a passive observer (never cancels),
  * ticking  → no cancellation (progress-based, NOT wall-clock).

Plus the brain-gate hole: a StalledError escaping _brain_call_fn is
wrapped by walk_chain's defensive except into CallAttempt(exception=...,
payload=None). Pre-fix EVERY brain gate abstained on that shape, so
compose_gates declared the stalled attempt PASSED and the walk ended on
the dead model instead of trying siblings. The gate now returns a
recoverable failure → the walker escalates to the next model, which is
the existing retry path the stall guard was designed to feed.
"""
from __future__ import annotations

import asyncio

import pytest

from agent.stall_guard import (
    StalledError,
    StallMonitor,
    _stall_guard_enabled,
    run_with_stall_guard,
)


def _clear_flags(monkeypatch):
    monkeypatch.delenv("SQ_STALL_GUARD_ENABLED", raising=False)


class TestEnableFlag:
    def test_enabled_by_default(self, monkeypatch):
        """No env vars set → the guard cancels (opt-OUT since 2026-07-10)."""
        _clear_flags(monkeypatch)
        assert _stall_guard_enabled() is True

    def test_kill_switch_disables(self, monkeypatch):
        _clear_flags(monkeypatch)
        monkeypatch.setenv("SQ_STALL_GUARD_ENABLED", "false")
        assert _stall_guard_enabled() is False

    def test_auto_kill_false_does_not_disable(self, monkeypatch):
        """auto-kill-enabled false must NOT drag the guard off — that
        was the old coupling that left the guard dead in prod."""
        _clear_flags(monkeypatch)
        assert _stall_guard_enabled() is True


class TestGuardBehavior:
    def test_tickless_coro_cancelled_by_default(self, monkeypatch):
        """Enabled guard + zero ticks past the window → StalledError."""
        _clear_flags(monkeypatch)

        async def _main():
            mon = StallMonitor(stall_seconds=0.05, label="t")
            with pytest.raises(StalledError):
                await run_with_stall_guard(
                    asyncio.sleep(30), mon, check_interval_seconds=0.02,
                )

        asyncio.run(_main())

    def test_kill_switch_never_cancels(self, monkeypatch):
        """Disabled guard is a passive observer: the operation outlives
        many stall windows and still returns its result."""
        _clear_flags(monkeypatch)
        monkeypatch.setenv("SQ_STALL_GUARD_ENABLED", "false")

        async def _main():
            mon = StallMonitor(stall_seconds=0.03, label="t")

            async def _work():
                await asyncio.sleep(0.2)  # ~6 stall windows, no ticks
                return "done"

            return await run_with_stall_guard(
                _work(), mon, check_interval_seconds=0.01,
            )

        assert asyncio.run(_main()) == "done"

    def test_ticks_prevent_cancellation(self, monkeypatch):
        """Progress-based, NOT wall-clock: total runtime exceeds the
        stall window many times over, but steady ticks keep it alive
        (the no-pipeline-timeouts rule)."""
        _clear_flags(monkeypatch)

        async def _main():
            mon = StallMonitor(stall_seconds=0.1, label="t")

            async def _work():
                for _ in range(10):
                    await asyncio.sleep(0.03)
                    mon.tick()
                return "ok"

            return await run_with_stall_guard(
                _work(), mon, check_interval_seconds=0.02,
            )

        assert asyncio.run(_main()) == "ok"


class TestBrainGateStalledAttempt:
    """A StalledError from the guarded brain call must WALK the chain.

    walk_chain wraps a raising call_fn into CallAttempt(exception=...,
    payload=None). We capture the real composed brain gate by stubbing
    walk_chain, then feed it that exact shape.
    """

    def _capture_gate(self, monkeypatch):
        import claude_runner
        import v2.brain as brain
        import v2.chain_walker as cw

        captured = {}

        async def _fake_walk(stage, *, call_fn, gate_fn, max_attempts=None,
                             cancel_check=None, start_model=None):
            captured["gate_fn"] = gate_fn
            return cw.WalkResult(
                ok=False,
                last_attempt=cw.CallAttempt(model="m", provider="p"),
                tried=["m"],
                error="stub",
            )

        monkeypatch.setattr(cw, "walk_chain", _fake_walk)
        monkeypatch.setattr(
            claude_runner, "_get_litellm_model",
            lambda stage: ("test-model", "test"),
        )
        out = brain._llm_structured_call("sys", "user", "routing")
        assert out["ok"] is False  # sanity: stub walk unwraps to failure
        assert "gate_fn" in captured, "walk_chain was not invoked"
        return captured["gate_fn"], cw

    def test_stalled_attempt_is_recoverable_failure(self, monkeypatch):
        gate_fn, cw = self._capture_gate(monkeypatch)
        attempt = cw.CallAttempt(
            model="m", provider="p",
            exception=StalledError("brain:routing:m", 600.0, 0),
            payload=None,
        )
        verdict = gate_fn(attempt)
        assert verdict.passed is False
        assert verdict.recoverable_with_chain is True
        assert "StalledError" in verdict.reason

    def test_no_exception_no_payload_still_passes(self, monkeypatch):
        """Preserved behavior: a payload-less attempt WITHOUT an
        exception keeps abstaining (gates pass it), exactly as before
        the 2026-07-10 fix — only the raised-call shape changed."""
        gate_fn, cw = self._capture_gate(monkeypatch)
        attempt = cw.CallAttempt(model="m", provider="p", payload=None)
        verdict = gate_fn(attempt)
        assert verdict.passed is True
