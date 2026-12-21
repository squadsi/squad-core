"""Observability: agentic reasoning runs (analysis + planning) must log
to llm_decisions (2026-06-11).

Before this, the unified engine's per-round reasoning calls wrote only
to the `costs` table + pipeline_log — NOT llm_decisions. So a prod query
for `task_type='planning'` returned ZERO rows (planning was invisible),
and `task_type='analysis'` rows were actually `kind='quick_llm'` helper
calls, NOT the analyzer's reasoning. `_log_unified_decision` writes one
summary row per run with kind='agentic_run' so both stages are queryable
by task_type (model, tokens, ok, latency).

These pin the helper's contract directly — running the full agentic loop
in a unit test would need litellm + a repo clone + tools.
"""
from __future__ import annotations

from unittest.mock import patch


def test_log_unified_decision_writes_agentic_run_row():
    from v2.agents.unified import _log_unified_decision
    with patch("db.log_llm_decision") as _mock:
        _log_unified_decision(
            task_type="planning", model="openai/glm-5.1",
            ok=True, in_tok=1200, out_tok=800, rounds=4,
            latency_ms=9000, session_id="sess_x", tenant_id="ten_y",
        )
    assert _mock.called, "must write an llm_decisions row"
    kw = _mock.call_args.kwargs
    # The row distinguishes agentic reasoning from quick_llm/tool_call/gate.
    assert kw["kind"] == "agentic_run"
    # task_type carries the STAGE — this is what makes planning queryable.
    assert kw["task_type"] == "planning"
    assert kw["model"] == "openai/glm-5.1"
    assert kw["input_tokens"] == 1200
    assert kw["output_tokens"] == 800
    assert kw["latency_ms"] == 9000
    assert kw["session_id"] == "sess_x"
    assert kw["tenant_id"] == "ten_y"
    assert kw["decision"]["ok"] is True
    assert kw["decision"]["rounds"] == 4


def test_log_unified_decision_derives_provider_from_model():
    from v2.agents.unified import _log_unified_decision
    cases = {
        "openai/deepseek-v4-pro": "deepseek_direct",
        "openai/glm-5.1": "zhipu_direct",
        "openai/kimi-k2-5": "moonshot_direct",
        "bedrock/us.anthropic.claude-sonnet-4-6": "bedrock",
        "bedrock_mantle/deepseek.v3.2": "bedrock_mantle",
    }
    for model, expected_provider in cases.items():
        with patch("db.log_llm_decision") as _mock:
            _log_unified_decision(
                task_type="analysis", model=model, ok=True,
            )
        assert _mock.call_args.kwargs["provider"] == expected_provider, (
            f"{model} → {_mock.call_args.kwargs['provider']!r}, "
            f"expected {expected_provider!r}"
        )


def test_log_unified_decision_records_failure():
    """Gate-blocked / no-output runs must log ok=False + the error so
    the failure rate per stage is queryable (the spec_dd9f1107 class:
    'no_output' on planning)."""
    from v2.agents.unified import _log_unified_decision
    with patch("db.log_llm_decision") as _mock:
        _log_unified_decision(
            task_type="planning", model="openai/glm-5.1",
            ok=False, error="no_output", rounds=8,
        )
    kw = _mock.call_args.kwargs
    assert kw["error"] == "no_output"
    assert kw["decision"]["ok"] is False
    assert kw["task_type"] == "planning"


def test_log_unified_decision_never_raises():
    """Telemetry must never break a real LLM run — even if the DB write
    blows up, the helper swallows it."""
    from v2.agents.unified import _log_unified_decision
    with patch("db.log_llm_decision", side_effect=RuntimeError("db down")):
        # Must NOT raise.
        _log_unified_decision(
            task_type="analysis", model="x", ok=True,
        )


def test_run_unified_analysis_calls_logger_on_all_three_paths():
    """Source-level pin: the three return paths that matter for stage
    observability (success, gate-blocked, no-output) each call
    _log_unified_decision. Source check because running the full engine
    needs litellm + a clone."""
    import inspect

    from v2.agents import unified
    src = inspect.getsource(unified.run_unified_analysis)
    # success path
    assert src.count("_log_unified_decision(") >= 3, (
        "all three of {success, gate-blocked, no-output} returns must "
        f"log; found {src.count('_log_unified_decision(')} call(s)"
    )
    assert 'error="no_output"' in src, "no-output path must log"
    assert 'error=f"gate_blocked:' in src, "gate-blocked path must log"
