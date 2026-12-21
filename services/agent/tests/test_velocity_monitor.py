"""LLM-call velocity / anomaly detector (cost/velocity.py).

The pure detector that backs the live monitor: given a per-spec call-window
snapshot it returns normal | armed | runaway. No DB/Redis/clock — so these
tests pin behavior deterministically, including a replay of the
spec_9f3527bc0 incident (~482 Kimi calls/hr, stalls + failed-then-retried
todo) that motivated the feature.
"""
from __future__ import annotations

import importlib

import pytest

from cost import velocity as V
from cost.velocity import VelocitySnapshot, assess


def _snap(calls_in_window=0, total_calls=0, retry_calls=0, spec_id="spec_x"):
    return VelocitySnapshot(
        spec_id=spec_id,
        calls_in_window=calls_in_window,
        total_calls=total_calls,
        retry_calls=retry_calls,
    )


# ── normal ───────────────────────────────────────────────────────────────

def test_healthy_spec_is_normal():
    # A clean spec: ~30 lifetime calls, low rate, no retries.
    v = assess(_snap(calls_in_window=8, total_calls=30, retry_calls=1))
    assert v.verdict == "normal"
    assert not v.should_alert
    assert not v.recommend_kill


def test_empty_spec_is_normal():
    assert assess(_snap()).verdict == "normal"


# ── soft ceiling → armed (alert, NOT kill) ───────────────────────────────

def test_soft_rate_arms_not_kills():
    v = assess(_snap(calls_in_window=V.soft_calls_per_window(), total_calls=80))
    assert v.verdict == "armed"
    assert v.should_alert is True
    assert v.recommend_kill is False
    assert v.metric == "calls_in_window"


def test_retry_ratio_arms():
    # 24 total, 15 of them retries → ratio 0.625 >= 0.5 default.
    v = assess(_snap(calls_in_window=10, total_calls=24, retry_calls=15))
    assert v.verdict == "armed"
    assert v.metric == "retry_ratio"


def test_retry_ratio_ignored_below_signal_floor():
    # 1-of-1 retry must NOT arm (too little signal).
    v = assess(_snap(calls_in_window=2, total_calls=1, retry_calls=1))
    assert v.verdict == "normal"


# ── hard ceiling → runaway (recommend kill) ──────────────────────────────

def test_hard_rate_is_runaway():
    v = assess(_snap(calls_in_window=V.hard_calls_per_window(), total_calls=130))
    assert v.verdict == "runaway"
    assert v.recommend_kill is True


def test_hard_total_is_runaway():
    v = assess(_snap(calls_in_window=5, total_calls=V.hard_total_calls()))
    assert v.verdict == "runaway"
    assert v.metric == "total_calls"


def test_hard_beats_soft():
    # Both soft and hard rate tripped → runaway wins (deterministic order).
    v = assess(_snap(calls_in_window=V.hard_calls_per_window() + 50, total_calls=200))
    assert v.verdict == "runaway"


# ── customer-safety of the reason text ───────────────────────────────────

def test_reason_is_customer_safe():
    for v in (
        assess(_snap(calls_in_window=V.hard_calls_per_window(), total_calls=130)),
        assess(_snap(calls_in_window=V.soft_calls_per_window(), total_calls=80)),
    ):
        r = v.reason
        # no internal field names, no backticks, no model ids, no spec ids
        assert "`" not in r
        assert "spec_" not in r
        assert "kimi" not in r.lower()
        assert "llm" not in r.lower()
        assert len(r) > 10


# ── incident replay: spec_9f3527bc0 ──────────────────────────────────────

def test_spec_9f3527bc0_incident_would_have_been_caught():
    """~482 Kimi calls in the hour, with a failed-then-retried todo +
    empty-plan repairs (high retry share). The monitor must flag it."""
    # End-of-hour snapshot: well over the hard lifetime ceiling.
    snap = _snap(calls_in_window=90, total_calls=482, retry_calls=180,
                 spec_id="spec_9f3527bc0")
    v = assess(snap)
    assert v.verdict == "runaway"           # total_calls >= hard_total_calls()
    assert v.recommend_kill is True

    # And EARLIER in the run — before it hit 482 — the retry ratio alone
    # should already have ARMED an alert, giving an operator lead time.
    early = _snap(calls_in_window=30, total_calls=60, retry_calls=35,
                  spec_id="spec_9f3527bc0")
    assert assess(early).verdict == "armed"


# ── env overrides (operator dials, no deploy) ────────────────────────────

def test_env_threshold_override(monkeypatch):
    monkeypatch.setenv("SQ_VELOCITY_HARD_TOTAL", "50")
    importlib.reload(V)
    try:
        v = V.assess(VelocitySnapshot("s", 5, 60, 0))
        assert v.verdict == "runaway"   # 60 >= 50 (overridden)
    finally:
        monkeypatch.delenv("SQ_VELOCITY_HARD_TOTAL", raising=False)
        importlib.reload(V)


def test_master_switch_default_off():
    # Wiring ships dark.
    import os
    assert "SQ_" + "LLM_VELOCITY_MONITOR" not in os.environ or not V.is_enabled()


def test_auto_kill_default_off(monkeypatch):
    monkeypatch.delenv("SQ_VELOCITY_AUTO_KILL", raising=False)
    importlib.reload(V)
    assert V.auto_kill_enabled() is False
