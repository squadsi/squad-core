"""SIEL measure-p harness (A1, 2026-07-14).

The smallest defensible lesson-benefit experiment: per-spec deterministic
randomization, lesson injection ONLY on the retry-feedback suffix (never the
cacheable prefix, never the first attempt), one siel_measure spine event per
eligible retry for BOTH arms. default OFF — the flip is
an explicitly founder-reserved decision, not a shadow gate.
"""
from __future__ import annotations

import pytest

from v2.orchestration import siel_measure as sm


@pytest.fixture(autouse=True)
def _flag_cleanup_2026_11_09(monkeypatch):
    pass


def test_arm_off_when_flag_off(monkeypatch):
    assert sm.arm_for_spec("spec_aaaa") == "off"


# ── lesson block (pure) ────────────────────────────────────────────────
def test_lesson_block_renders_and_clips():
    block = sm.lesson_block([
        {"id": 1, "a_fail_reason": "EXECUTOR_ZERO_FILE_CHANGE",
         "b_output": "Edited PaymentService.cs applyDiscount to pass couponId"},
        {"id": 2, "a_fail_reason": "x" * 900, "b_output": "y" * 900},
    ])
    assert "LESSONS FROM PREVIOUS SIMILAR FAILURES" in block
    assert "applyDiscount" in block
    assert "x" * 401 not in block  # clipped
    assert block.startswith("\n")  # suffix-shaped


def test_lesson_block_empty_cases():
    assert sm.lesson_block([]) == ""
    assert sm.lesson_block([{"id": 1, "a_fail_reason": "f", "b_output": ""}]) == ""


# ── the pipeline entry point ───────────────────────────────────────────
def _events(monkeypatch):
    from observability import pipeline_events as pe
    seen = []
    monkeypatch.setattr(pe, "record", lambda kind, **kw: seen.append((kind, kw)))
    return seen


def test_on_arm_injects_and_records(monkeypatch):
    monkeypatch.setattr(sm, "arm_for_spec", lambda s: "on")
    monkeypatch.setattr(sm, "lessons_for_failure", lambda **kw: [
        {"id": 7, "a_fail_reason": "zero files", "b_output": "edit the service"}])
    seen = _events(monkeypatch)
    out = sm.augment_retry_feedback(
        "AUTO-RETRY base", spec_id="s1", tenant_id="t", step="execution",
        todo_idx=2, attempt=2, session_id="sid")
    assert out.startswith("AUTO-RETRY base")
    assert "edit the service" in out
    assert len(seen) == 1
    _, kw = seen[0]
    d = kw["detail"]
    assert d["arm"] == "on" and d["lessons"] == 1 and d["injected"] is True
    assert d["tuple_ids"] == [7]


def test_db_failure_degrades_to_control(monkeypatch):
    monkeypatch.setattr(sm, "arm_for_spec", lambda s: "on")
    monkeypatch.setattr(sm, "lessons_for_failure", lambda **kw: [])
    seen = _events(monkeypatch)
    out = sm.augment_retry_feedback(
        "fb", spec_id="s", tenant_id="t", step="execution",
        todo_idx=1, attempt=2)
    assert out == "fb"  # nothing to inject → unchanged, no raise
    assert seen[0][1]["detail"]["injected"] is False


def test_pipeline_wires_the_augment():
    import inspect

    from v2.orchestration import spec_pipeline_v2
    src = inspect.getsource(spec_pipeline_v2)
    assert "augment_retry_feedback(" in src, (
        "the retry-feedback call site must route through siel_measure — "
        "without it the experiment never runs and p stays unmeasured."
    )
