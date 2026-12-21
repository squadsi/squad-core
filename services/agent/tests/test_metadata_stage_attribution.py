"""Regression for the 2026-06-03 stage-attribution bug.

`_generate_task_metadata` lives inside the executor and picks the
`metadata` chain via `_get_litellm_model("metadata")`. But the
billing context inherited from `run_claude_code` was stage="execution",
so every cost row produced by the metadata call landed in admin as
`stage=execution` even though the model came from the metadata chain.

Symptom in admin → Costs → Calls:
    deepseek-v4-flash | failed | execution | 0 | 0 | — | $0

Even though `deepseek-v4-flash` is nowhere in the execution chain.

The fix sets `cost.context.update(stage="metadata")` at the top of
`_generate_task_metadata` and resets on exit so attribution is honest.

These tests lock:
  1. The function pushes a child context with stage="metadata".
  2. The child context is restored to the parent on success.
  3. The child context is restored even when the LLM call raises.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch


def test_metadata_stage_is_set_during_call():
    """Inside _generate_task_metadata, the billing context stage must
    be 'metadata', not whatever the caller had (e.g. 'execution')."""
    import claude_runner
    from cost import context as cost_ctx

    # Caller enters with stage='execution' — same as run_claude_code.
    parent_token = cost_ctx.set_context(stage="execution", spec_id="spec_a", tenant_id="t1")

    observed_stage_during_call: list[str] = []

    def _fake_completion(*args, **kwargs):
        # Snapshot the stage IN-FLIGHT — this is what the litellm
        # hook would see when stamping the cost row.
        observed_stage_during_call.append(cost_ctx.get().stage or "")
        # Mimic a "no tool call" response so the function falls
        # through to the empty defaults without crashing on .choices.
        fake_msg = MagicMock()
        fake_msg.tool_calls = None
        fake_choice = MagicMock()
        fake_choice.message = fake_msg
        fake_resp = MagicMock()
        fake_resp.choices = [fake_choice]
        return fake_resp

    try:
        with patch.object(claude_runner, "_get_litellm_model", return_value=("deepseek-v4-flash", "deepseek_direct")):
            with patch("litellm.completion", side_effect=_fake_completion):
                with patch("cost.explicit_charge.mark_skip_hook_charge"):
                    with patch("cost.explicit_charge.charge_completion"):
                        claude_runner._generate_task_metadata("do a thing")
    finally:
        cost_ctx.reset(parent_token)

    assert observed_stage_during_call, "litellm.completion was never invoked"
    assert observed_stage_during_call[0] == "metadata", (
        f"Cost row would have been attributed to stage={observed_stage_during_call[0]!r} "
        f"instead of 'metadata'. The internal metadata LLM call inherited the "
        f"executor's stage — that is the bug this test prevents from reappearing."
    )


def test_parent_stage_restored_after_success():
    """After _generate_task_metadata returns, the caller's context
    must be exactly what it was before. Without this, every executor
    that calls metadata would leak stage='metadata' onto downstream
    cost rows."""
    import claude_runner
    from cost import context as cost_ctx

    parent_token = cost_ctx.set_context(stage="execution", spec_id="spec_a", tenant_id="t1")
    try:
        def _fake_completion(*args, **kwargs):
            fake_msg = MagicMock()
            fake_msg.tool_calls = None
            fake_choice = MagicMock()
            fake_choice.message = fake_msg
            fake_resp = MagicMock()
            fake_resp.choices = [fake_choice]
            return fake_resp

        with patch.object(claude_runner, "_get_litellm_model", return_value=("deepseek-v4-flash", "deepseek_direct")):
            with patch("litellm.completion", side_effect=_fake_completion):
                with patch("cost.explicit_charge.mark_skip_hook_charge"):
                    with patch("cost.explicit_charge.charge_completion"):
                        claude_runner._generate_task_metadata("do a thing")

        # Parent context must be intact.
        assert cost_ctx.get().stage == "execution"
        assert cost_ctx.get().spec_id == "spec_a"
        assert cost_ctx.get().tenant_id == "t1"
    finally:
        cost_ctx.reset(parent_token)


def test_parent_stage_restored_even_on_llm_failure():
    """The fix uses try/finally so a litellm exception cannot leave
    the caller's billing context polluted with stage='metadata'."""
    import claude_runner
    from cost import context as cost_ctx

    parent_token = cost_ctx.set_context(stage="execution", spec_id="spec_a", tenant_id="t1")
    try:
        with patch.object(claude_runner, "_get_litellm_model", return_value=("deepseek-v4-flash", "deepseek_direct")):
            with patch("litellm.completion", side_effect=RuntimeError("simulated 502")):
                with patch("cost.explicit_charge.mark_skip_hook_charge"):
                    # Function catches its own exception and returns defaults.
                    result = claude_runner._generate_task_metadata("do a thing")
        assert result == {"short_name": "", "title": "", "description": ""}

        # Parent context must STILL be intact despite the LLM raise.
        assert cost_ctx.get().stage == "execution"
        assert cost_ctx.get().spec_id == "spec_a"
        assert cost_ctx.get().tenant_id == "t1"
    finally:
        cost_ctx.reset(parent_token)
