"""2026-10-15 — the 1-hour "still on it" spec-gen hang (session 4f5e7a12).

Spec-gen's LLM finished in 22s, but the post-LLM repair/coverage funnel
(_llm_repass regen + _verify_drops + _judge_intent_coverage) ran threaded litellm
calls with NO request_timeout (founder rule). One wedged on a dead socket; a
heartbeat kept the milestone "alive" so the stuck-sweep never fired, and the ONLY
backstop was the 900s spec-gen wall-clock cap — which killed BOTH attempts and
left the session stuck in `spec_generating` ("still on it" for an hour).

Fix: wrap those three funnel model calls in the SAME progress-based stall guard
the planner/executor brain calls use (`_run_brain_attempt_guarded`, NOT a hard
wait_for — feedback_no_pipeline_timeouts), with a tighter 180s window (these are
short JSON verdicts / one regen). On stall each falls back gracefully so spec_gen
COMPLETES with the valid (un-repaired) spec instead of dying + retrying + wedging.
"""
from __future__ import annotations

import os

_AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_brain_guard_accepts_stall_seconds_override():
    p = os.path.join(_AGENT_DIR, "v2", "brain.py")
    src = open(p, encoding="utf-8").read()
    sig = src.split("async def _run_brain_attempt_guarded", 1)[1].split("):", 1)[0]
    assert "stall_seconds" in sig, "guard must accept a per-caller stall window"
    # the override is honoured, falling back to the env default
    assert "stall_seconds if stall_seconds is not None" in src
    assert "SQ_BRAIN_STALL_SECONDS" in src


def test_all_three_specgen_funnel_calls_are_stall_guarded():
    p = os.path.join(_AGENT_DIR, "v2", "orchestration", "spec_orchestrator.py")
    src = open(p, encoding="utf-8").read()
    for label in ("specgen_repair_repass", "specgen_drop_verify", "specgen_intent_judge"):
        assert f'label="{label}", stall_seconds=180)' in src, label
    # the three model calls now go through the guard, not a bare to_thread
    assert src.count("_run_brain_attempt_guarded(") >= 3


def test_funnel_calls_fall_back_on_stall():
    """Each guarded funnel call must degrade to a safe value on stall so spec_gen
    completes with the valid un-repaired spec (never hang/hard-fail the spec)."""
    p = os.path.join(_AGENT_DIR, "v2", "orchestration", "spec_orchestrator.py")
    src = open(p, encoding="utf-8").read()
    # _llm_repass → un-repaired spec; _verify_drops → keep heuristic; judge → []
    assert "specgen_repass_stalled" in src and "return spec_parsed" in src
    assert "specgen_drop_verify_stalled" in src and "return candidate_idxs" in src
