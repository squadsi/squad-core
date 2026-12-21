"""Sliding-window tracker + monitor hook (cost/velocity_tracker.py).

Verifies the stateful bridge: window eviction, lifetime/retry counting,
alert-once de-dup, the auto-kill gate, and the dark-by-default no-op.
Uses injected alert/kill callbacks + an explicit now_ts so no async send,
DB, or real clock is involved.
"""
from __future__ import annotations

import importlib

import pytest

from cost import velocity as V
from cost import velocity_tracker as VT


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    importlib.reload(V)
    importlib.reload(VT)
    VT.reset()
    yield
    VT.reset()
    importlib.reload(V)
    importlib.reload(VT)


def test_counts_and_window_eviction():
    # 5 calls inside the window, then jump past the window → old ones evicted.
    for i in range(5):
        v = VT.observe("spec_w", now_ts=1000.0 + i)
    assert v.snapshot.calls_in_window == 5
    assert v.snapshot.total_calls == 5
    # Jump beyond window_seconds → window resets to just this call,
    # but lifetime total keeps climbing.
    later = 1000.0 + V.window_seconds() + 10
    v2 = VT.observe("spec_w", now_ts=later)
    assert v2.snapshot.calls_in_window == 1
    assert v2.snapshot.total_calls == 6


def test_retry_counting():
    VT.observe("spec_r", now_ts=1.0, is_retry=False)
    VT.observe("spec_r", now_ts=2.0, is_retry=True)
    v = VT.observe("spec_r", now_ts=3.0, is_retry=True)
    assert v.snapshot.total_calls == 3
    assert v.snapshot.retry_calls == 2


def test_alert_fires_once(monkeypatch):
    alerts = []
    VT.configure(alert_fn=lambda sid, verdict: alerts.append((sid, verdict.verdict)))
    # Drive past the soft rate ceiling within one window.
    n = V.soft_calls_per_window() + 5
    for i in range(n):
        VT.observe("spec_alert", now_ts=2000.0 + i * 0.1)
    # Armed at least once; alerted exactly ONCE despite many breaching calls.
    assert len(alerts) == 1
    assert alerts[0][0] == "spec_alert"


def test_runaway_kills_only_when_autokill_on(monkeypatch):
    kills = []
    VT.configure(
        alert_fn=lambda sid, v: None,
        kill_fn=lambda sid, reason: kills.append((sid, reason)),
    )
    # auto-kill OFF by default → runaway alerts but does NOT kill.
    n = V.hard_calls_per_window() + 5
    for i in range(n):
        VT.observe("spec_k", now_ts=3000.0 + i * 0.1)
    assert kills == []  # confirm-required: no kill without SQ_VELOCITY_AUTO_KILL

    # Flip auto-kill ON → a fresh runaway requests cancellation.
    monkeypatch.setenv("SQ_VELOCITY_AUTO_KILL", "true")
    importlib.reload(V)
    importlib.reload(VT)
    VT.configure(
        alert_fn=lambda sid, v: None,
        kill_fn=lambda sid, reason: kills.append((sid, reason)),
    )
    for i in range(V.hard_calls_per_window() + 5):
        VT.observe("spec_k2", now_ts=4000.0 + i * 0.1)
    assert any(sid == "spec_k2" for sid, _ in kills)
    assert any("velocity_exceeded" in reason for _, reason in kills)
    monkeypatch.delenv("SQ_VELOCITY_AUTO_KILL", raising=False)


def test_reset_clears_spec():
    VT.observe("spec_x", now_ts=1.0)
    VT.reset("spec_x")
    v = VT.observe("spec_x", now_ts=2.0)
    assert v.snapshot.total_calls == 1  # counter restarted


def test_observe_never_raises_on_bad_callback():
    # A throwing alert callback must be swallowed (monitor never breaks calls).
    VT.configure(alert_fn=lambda sid, v: (_ for _ in ()).throw(RuntimeError("boom")))
    for i in range(V.soft_calls_per_window() + 2):
        # Must not raise.
        VT.observe("spec_safe", now_ts=5000.0 + i * 0.1)
