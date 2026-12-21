"""Discovery force-emit round must not crash Bedrock (prod 2026-07-13 16:34).

The force-emit round sent tool_choice="none" to make a further tool call
impossible. Bedrock Converse supports only auto/any/tool — litellm raises
UnsupportedParamsError, classified PERMANENT → discovery dies with an empty
report → spec-gen runs ungrounded → the whole model chain exhausts on low
confidence → the customer sees "Could not generate the spec". Only visible
after the stage primary moved to bedrock Sonnet 5 (Grok, the previous
primary, accepted "none").

Both naive fixes are wrong, verified LIVE against Bedrock on 2026-07-13:
  * omit the tools list → "Bedrock doesn't support tool calling without
    tools=" (the history carries toolUse blocks);
  * keep "none" → the original crash.
The working shape: keep tools + tool_choice="auto" on Bedrock (the force
prose alone stops tool calls; loop re-force + MAX_ROUNDS + deadline bound
the rare defiant round), keep the strong "none" everywhere else.
"""
from __future__ import annotations

import inspect

from v2.agents.discovery.agent import _force_emit_tool_choice


def test_bedrock_gets_auto_never_none():
    assert _force_emit_tool_choice("bedrock/us.anthropic.claude-sonnet-5") == "auto"
    assert _force_emit_tool_choice("bedrock/us.anthropic.claude-sonnet-4-6") == "auto"
    assert _force_emit_tool_choice("bedrock_mantle/us.amazon.nova-2") == "auto"
    assert _force_emit_tool_choice("BEDROCK/US.ANTHROPIC.CLAUDE-SONNET-5") == "auto"


def test_no_none_flag_default_on_sends_auto_everywhere(monkeypatch):
    assert _force_emit_tool_choice("openai/deepseek-v4-pro") == "auto"
    assert _force_emit_tool_choice("") == "auto"


def test_force_emit_round_routes_through_the_helper():
    """Source pin: the discovery loop must derive the force-emit tool_choice
    from the provider-aware helper — a hardcoded "none" regresses the Bedrock
    crash."""
    from v2.agents.discovery import agent
    src = inspect.getsource(agent)
    assert "_force_emit_tool_choice(_attempt_model)" in src
    assert '_tc = "none" if force_emit_next' not in src, (
        "hardcoded tool_choice='none' on the force-emit round crashes every "
        "Bedrock-routed discovery (UnsupportedParamsError → empty report → "
        "ungrounded spec-gen → 'Could not generate the spec')."
    )
