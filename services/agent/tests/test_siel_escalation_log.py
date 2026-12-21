"""test_siel_escalation_log — SIEL Week-1 passive contrastive logging.

Unit-level: pins the contract of siel_hooks.record_escalation, the
observation-only hook that captures a cross-model escalation (cheap Model A
attempt failed -> stronger Model B attempt succeeded) into the P0 substrate.

  * observation-only + flag-gated — no record unless siel-contrastive-log is
    on AND this was a genuine escalation (attempt > 1);
  * A/B model ids derived from the execution stage chain by retry rung
    (attempt N ran at rung N-1);
  * never-raises — a telemetry failure must not surface to the pipeline.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

from v2.orchestration import siel_hooks as sh  # noqa: E402

_SESSION = {"id": "se1", "tenant_id": "t1"}
_SPEC = {"id": "sp1"}
_TODO = {"id": "td1", "description": "do the thing"}


class _Rec:
    def __init__(self):
        self.calls: list[dict] = []

    def record_case(self, **kw):
        self.calls.append(kw)


def _patch(monkeypatch, *, enabled=True, chain=None, boom=False) -> _Rec:
    from observability import contrastive_oracle as co
    from v2 import stage_models as sm

    rec = _Rec()
    monkeypatch.setattr(co, "enabled", lambda: enabled)
    if boom:
        def _boom(**kw):
            raise RuntimeError("db down")
        monkeypatch.setattr(co, "record_case", _boom)
    else:
        monkeypatch.setattr(co, "record_case", rec.record_case)
    monkeypatch.setattr(
        sm, "get_stage_models",
        lambda stage: chain if chain is not None else [],
    )
    return rec


_CHAIN = [("kimi", "moonshot_direct"), ("deepseek-v4-pro", "deepseek_direct"),
          ("qwen", "bedrock")]


# ── gating ───────────────────────────────────────────────────────────────

def test_attempt_1_is_not_an_escalation(monkeypatch):
    rec = _patch(monkeypatch, enabled=True, chain=_CHAIN)
    sh.record_escalation(
        session=_SESSION, spec=_SPEC, todo=_TODO, idx=0, attempt=1,
        prev_result={}, success_result={"summary": "ok"},
    )
    assert rec.calls == []


def test_disabled_records_nothing(monkeypatch):
    rec = _patch(monkeypatch, enabled=False, chain=_CHAIN)
    sh.record_escalation(
        session=_SESSION, spec=_SPEC, todo=_TODO, idx=0, attempt=2,
        prev_result={"error": "boom"}, success_result={"summary": "ok"},
    )
    assert rec.calls == []


# ── the contrastive capture ──────────────────────────────────────────────

def test_attempt_2_captures_A_kimi_B_deepseek(monkeypatch):
    rec = _patch(monkeypatch, enabled=True, chain=_CHAIN)
    sh.record_escalation(
        session=_SESSION, spec=_SPEC, todo=_TODO, idx=3, attempt=2,
        prev_result={"error": "EXECUTOR_ZERO_FILE_CHANGE"},
        success_result={"summary": "edited 3 files"},
    )
    assert len(rec.calls) == 1
    kw = rec.calls[0]
    assert kw["step"] == "execution"
    assert kw["a_model"] == "kimi"            # rung 0
    assert kw["b_model"] == "deepseek-v4-pro"  # rung 1
    assert kw["a_fail_reason"] == "EXECUTOR_ZERO_FILE_CHANGE"
    assert kw["b_output"] == "edited 3 files"
    assert kw["tier_delta"] == 1
    assert kw["spec_id"] == "sp1"
    assert kw["session_id"] == "se1"
    assert kw["tenant_id"] == "t1"
    assert kw["provenance"]["a_attempt"] == 1
    assert kw["provenance"]["b_attempt"] == 2
    assert kw["provenance"]["escalation"] == "cross_model_retry"
    assert kw["provenance"]["failed_models"] == ["kimi"]  # full ladder
    assert kw["provenance"]["chain_len"] == 3


def test_attempt_3_walks_the_chain(monkeypatch):
    rec = _patch(monkeypatch, enabled=True, chain=_CHAIN)
    sh.record_escalation(
        session=_SESSION, spec=_SPEC, todo=_TODO, idx=0, attempt=3,
        prev_result={"error": "x"}, success_result={"summary": "y"},
    )
    kw = rec.calls[0]
    assert kw["a_model"] == "deepseek-v4-pro"  # rung 1 (immediate predecessor)
    assert kw["b_model"] == "qwen"             # rung 2
    # the full ladder: BOTH cheaper models failed this shape first
    assert kw["provenance"]["failed_models"] == ["kimi", "deepseek-v4-pro"]
    assert kw["provenance"]["passed_rung"] == 2


def test_four_model_chain_captures_all_three_failures(monkeypatch):
    """With 4 models per stage (the real config), a spec can walk 3 failures
    before a pass — all three must be captured, not just the last."""
    chain4 = [("m0", "p"), ("m1", "p"), ("m2", "p"), ("m3", "p")]
    rec = _patch(monkeypatch, enabled=True, chain=chain4)
    sh.record_escalation(
        session=_SESSION, spec=_SPEC, todo=_TODO, idx=0, attempt=4,
        prev_result={"error": "x"}, success_result={"summary": "y"},
    )
    kw = rec.calls[0]
    assert kw["a_model"] == "m2"   # immediate predecessor (rung 2)
    assert kw["b_model"] == "m3"   # passed (rung 3)
    assert kw["provenance"]["failed_models"] == ["m0", "m1", "m2"]
    assert kw["provenance"]["failed_rungs"] == [0, 1, 2]
    assert kw["provenance"]["passed_rung"] == 3
    assert kw["provenance"]["chain_len"] == 4


def test_chain_shorter_than_rung_clamps_to_last(monkeypatch):
    rec = _patch(monkeypatch, enabled=True, chain=[("only-model", "p")])
    sh.record_escalation(
        session=_SESSION, spec=_SPEC, todo=_TODO, idx=0, attempt=3,
        prev_result={"error": "x"}, success_result={"summary": "y"},
    )
    kw = rec.calls[0]
    assert kw["a_model"] == "only-model"
    assert kw["b_model"] == "only-model"


# ── never-raises ─────────────────────────────────────────────────────────

def test_recorder_failure_is_swallowed(monkeypatch):
    _patch(monkeypatch, enabled=True, chain=_CHAIN, boom=True)
    # Must not raise even though record_case blows up.
    sh.record_escalation(
        session=_SESSION, spec=_SPEC, todo=_TODO, idx=0, attempt=2,
        prev_result={"error": "boom"}, success_result={"summary": "ok"},
    )
