"""Pillar B: tests for the LLM-call watchdog in _LitellmAnthropicShim.

The watchdog is a `timeout=<seconds>` arg passed to
`litellm.completion(...)` plus an outer try/except that retries the
fallback model on transient failures (timeout / 503 / throttling).

Tests mock `litellm.completion` so we exercise the wrapping logic
without burning real LLM credit.
"""
from __future__ import annotations

import os
from unittest.mock import MagicMock, patch

import pytest

from v2.api_client import _LitellmAnthropicShim


def _make_resp(text: str = "hi"):
    """Build the litellm-style response shape the shim expects."""
    msg = MagicMock()
    msg.content = text
    msg.tool_calls = []
    choice = MagicMock()
    choice.message = msg
    resp = MagicMock()
    resp.choices = [choice]
    resp.usage = MagicMock(prompt_tokens=10, completion_tokens=5)
    return resp


def test_watchdog_timeout_passed_to_litellm() -> None:
    """Every shim call must include a `timeout` kwarg so a network
    deadlock raises after N seconds instead of hanging forever."""
    shim = _LitellmAnthropicShim(task_type="analysis")
    fake_completion = MagicMock(return_value=_make_resp())
    with patch("litellm.completion", fake_completion), \
         patch("claude_runner._get_litellm_model", return_value=("bedrock/claude-sonnet", "bedrock")), \
         patch("claude_runner._glm_kwargs", return_value={}):
        shim.create(messages=[{"role": "user", "content": "hi"}])
    kwargs = fake_completion.call_args.kwargs
    assert "timeout" in kwargs
    assert isinstance(kwargs["timeout"], int)
    assert kwargs["timeout"] > 0


def test_watchdog_timeout_per_stage_env_override() -> None:
    """SQ_WATCHDOG_<TASK_TYPE>_S overrides the global default."""
    shim = _LitellmAnthropicShim(task_type="planning")
    fake_completion = MagicMock(return_value=_make_resp())
    with patch.dict(os.environ, {"SQ_WATCHDOG_PLANNING_S": "300"}), \
         patch("litellm.completion", fake_completion), \
         patch("claude_runner._get_litellm_model", return_value=("bedrock/claude-sonnet", "bedrock")), \
         patch("claude_runner._glm_kwargs", return_value={}):
        shim.create(messages=[{"role": "user", "content": "hi"}])
    assert fake_completion.call_args.kwargs["timeout"] == 300


def test_watchdog_falls_back_on_timeout() -> None:
    """When primary model times out, retry with the next model in
    stage_model_config priority order."""
    shim = _LitellmAnthropicShim(task_type="execution")

    class _SimulatedTimeout(Exception):
        pass
    _SimulatedTimeout.__name__ = "Timeout"  # mimic litellm.Timeout class

    fake_completion = MagicMock(side_effect=[_SimulatedTimeout("read timeout"), _make_resp()])
    with patch("litellm.completion", fake_completion), \
         patch("claude_runner._get_litellm_model", return_value=("bedrock/primary", "bedrock")), \
         patch("claude_runner._get_litellm_fallback", return_value=("bedrock/fallback", "bedrock")), \
         patch("claude_runner._glm_kwargs", return_value={}):
        resp = shim.create(messages=[{"role": "user", "content": "hi"}])
    assert fake_completion.call_count == 2
    # Second call used the fallback model.
    assert fake_completion.call_args_list[1].kwargs["model"] == "bedrock/fallback"
    assert resp is not None


def test_watchdog_falls_back_on_503() -> None:
    """ServiceUnavailable / 503 from Bedrock also triggers fallback,
    matching feedback_fallback_on_503.md."""
    shim = _LitellmAnthropicShim(task_type="execution")
    fake_completion = MagicMock(side_effect=[
        Exception("ServiceUnavailableException: Bedrock 503"),
        _make_resp(),
    ])
    with patch("litellm.completion", fake_completion), \
         patch("claude_runner._get_litellm_model", return_value=("bedrock/primary", "bedrock")), \
         patch("claude_runner._get_litellm_fallback", return_value=("bedrock/fallback", "bedrock")), \
         patch("claude_runner._glm_kwargs", return_value={}):
        resp = shim.create(messages=[{"role": "user", "content": "hi"}])
    assert fake_completion.call_count == 2
    assert resp is not None


def test_watchdog_does_not_fallback_on_validation_error() -> None:
    """Non-transient errors (schema mismatch, bad input) should NOT
    retry — wasted budget, won't help."""
    shim = _LitellmAnthropicShim(task_type="analysis")
    fake_completion = MagicMock(side_effect=ValueError("bad message shape"))
    with patch("litellm.completion", fake_completion), \
         patch("claude_runner._get_litellm_model", return_value=("bedrock/primary", "bedrock")), \
         patch("claude_runner._get_litellm_fallback", return_value=("bedrock/fallback", "bedrock")), \
         patch("claude_runner._glm_kwargs", return_value={}):
        with pytest.raises(ValueError, match="bad message shape"):
            shim.create(messages=[{"role": "user", "content": "hi"}])
    # Only ONE call — no retry on non-transient.
    assert fake_completion.call_count == 1


def test_watchdog_propagates_when_all_models_exhausted() -> None:
    """If primary fails AND no fallback exists in stage_model_config,
    the primary error propagates so customer sees a real failure."""
    shim = _LitellmAnthropicShim(task_type="execution")
    fake_completion = MagicMock(side_effect=Exception("Timeout: read timeout"))
    with patch("litellm.completion", fake_completion), \
         patch("claude_runner._get_litellm_model", return_value=("bedrock/primary", "bedrock")), \
         patch("claude_runner._get_litellm_fallback", return_value=("", "")), \
         patch("claude_runner._glm_kwargs", return_value={}):
        with pytest.raises(Exception, match="Timeout"):
            shim.create(messages=[{"role": "user", "content": "hi"}])
    # No fallback available → exactly one call.
    assert fake_completion.call_count == 1
