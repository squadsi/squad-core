"""test_explicit_charge_success_event — QUALITY_PLAN P0.4.

charge_completion emits one ok=True stage_outcome per REAL completion (F1's
success side), and nothing for zero-token stream chunks.
"""
from __future__ import annotations

import types

import pytest

pytestmark = pytest.mark.unit


def _patch(monkeypatch, usage):
    import cost.context as _cc
    import cost.litellm_hook as _hook
    import cost.meter as _meter
    from observability import pipeline_events as _pe
    ctx = types.SimpleNamespace(spec_id="sp1", session_id="se1", todo_id="t1",
                                project_id="p1", tenant_id="tn1",
                                stage="execution")
    monkeypatch.setattr(_cc, "get", lambda: ctx)
    monkeypatch.setattr(_hook, "_extract_usage", lambda k, r: usage)
    monkeypatch.setattr(_meter, "charge", lambda **kw: 1)
    captured: list = []
    monkeypatch.setattr(_pe, "record", lambda **kw: captured.append(kw))
    return captured


def test_charge_completion_emits_ok_true(monkeypatch):
    from cost.explicit_charge import charge_completion
    captured = _patch(monkeypatch, {
        "model": "kimi-k2.7", "input_tokens": 100, "output_tokens": 50,
        "cache_read_tokens": 0, "cache_write_tokens": 0})
    charge_completion(kwargs={"model": "kimi-k2.7"}, resp=object(), latency_ms=10)
    ok = [e for e in captured if e.get("kind") == "stage_outcome"]
    assert len(ok) == 1
    ev = ok[0]
    assert ev["ok"] is True and ev["model"] == "kimi-k2.7"
    assert ev["stage"] == "execution" and ev["spec_id"] == "sp1"


def test_zero_token_completion_emits_nothing(monkeypatch):
    from cost.explicit_charge import charge_completion
    captured = _patch(monkeypatch, {
        "model": "x", "input_tokens": 0, "output_tokens": 0,
        "cache_read_tokens": 0, "cache_write_tokens": 0})
    charge_completion(kwargs={}, resp=object())
    assert [e for e in captured if e.get("kind") == "stage_outcome"] == []
