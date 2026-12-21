"""Kimi temperature guard (2026-06-13).

Both Kimi K2 models (incl. the newly-added kimi-k2.7-code) reject any
temperature != 1: the Moonshot API returns
  400 "invalid temperature: only 1 is allowed for this model"
(verified live). `_safe_temperature` pins kimi-k2* (and gemini-3) to 1.0.

The openai_compatible shim path (v2/api_client.py) previously sent the
RAW temperature, bypassing the guard — so a stage calling Kimi via
moonshot_direct with temperature 0 would 400 on every call. Worse: the
fallback chain can hop from a temperature-0 model (glm-5 pri-2) onto
kimi-k2.7-code (pri-3) mid-loop, so the per-hop model change must
re-derive the safe temperature. These pin both fixes.
"""
from __future__ import annotations

import inspect


def test_safe_temperature_pins_kimi():
    from claude_runner import _safe_temperature
    # The newly-added model and the one it replaced both pin to 1.0.
    assert _safe_temperature("kimi-k2.7-code", 0.0) == 1.0
    assert _safe_temperature("kimi-k2.7-code", 0.3) == 1.0
    assert _safe_temperature("kimi-k2.6", 0.0) == 1.0
    # Substring match covers any Kimi K2 id (provider-prefixed or not).
    assert _safe_temperature("moonshot/kimi-k2.7-code", 0.0) == 1.0


def test_safe_temperature_pins_sonnet5():
    """Claude Sonnet 5 (bedrock/us.anthropic.claude-sonnet-5) rejects any
    temperature != 1 with UnsupportedParamsError. Observed live 2026-07-06:
    every spec_generation call on sonnet-5 hard-errored at temp=0 and the
    fallback chain silently walked to the next model, so sonnet-5 never
    actually ran. The guard pins it to 1.0 by `sonnet-5` substring — which
    must NOT match sonnet-4-6 (that one honours the requested temperature)."""
    from claude_runner import _safe_temperature
    assert _safe_temperature("us.anthropic.claude-sonnet-5", 0.0) == 1.0
    assert _safe_temperature("bedrock/us.anthropic.claude-sonnet-5", 0.3) == 1.0
    # The 4.6 sibling is untouched — it accepts arbitrary temperatures.
    assert _safe_temperature("us.anthropic.claude-sonnet-4-6", 0.0) == 0.0


def test_safe_temperature_leaves_others_untouched():
    from claude_runner import _safe_temperature
    assert _safe_temperature("glm-5", 0.0) == 0.0
    assert _safe_temperature("glm-5.1", 0.2) == 0.2
    assert _safe_temperature("us.anthropic.claude-sonnet-4-6", 0.2) == 0.2
    assert _safe_temperature("deepseek-v4-pro", 0.0) == 0.0


def test_api_client_applies_safe_temperature_initial_and_per_hop():
    """The shim must pin temperature via _safe_temperature both when it
    builds the initial kwargs AND on every fallback hop (the chain can
    fall back onto Kimi from a temperature-0 model)."""
    from v2 import api_client
    src = inspect.getsource(api_client)
    # imported
    assert "_safe_temperature" in src
    # applied at least twice: initial kwargs + per-hop re-pin
    assert src.count("_safe_temperature(") >= 2, (
        "temperature must be pinned on the initial build AND per fallback hop"
    )
    # the per-hop re-pin uses the CURRENT hop's model, not the original
    assert "_safe_temperature(cur_model, temperature)" in src


# ── 2026-06-14 sweep — every litellm call site that resolves a STAGE
# model (so an admin can assign Kimi to it) and previously hardcoded a
# temperature now routes it through _safe_temperature. These pin each
# fix at the source so a refactor can't silently re-introduce the 400.
# Anthropic-SDK / Bedrock-Converse / quick_llm-internal-guard paths are
# NOT pinned here (Kimi can't reach them). Source-pinned (not executed)
# so the assertions are immune to sys.modules pollution.

def test_discovery_pins_temperature():
    """v2/agents/discovery/agent.py builds _disc_kwargs + calls
    litellm.acompletion directly with a stage-resolved model."""
    from v2.agents.discovery import agent as _disc
    src = inspect.getsource(_disc)
    assert "_safe_temperature" in src
    assert '"temperature": 0.0,' not in src, (
        "discovery must wrap temperature in _safe_temperature, not hardcode 0.0"
    )


def test_metadata_and_summary_pin_temperature():
    """claude_runner.py conversation_summary + metadata helpers call
    litellm directly with _get_litellm_model('metadata')."""
    import claude_runner
    src = inspect.getsource(claude_runner)
    # both kwargs dicts now wrap temperature
    assert src.count('"temperature": _safe_temperature(_model, 0)') >= 2, (
        "conversation_summary AND metadata kwargs must both pin temperature"
    )


def test_ratchet_pins_temperature():
    """agent/ci/ratchet.py _inline_fix calls litellm.completion with
    _get_litellm_model('execution')."""
    from agent.ci import ratchet
    src = inspect.getsource(ratchet)
    assert "_safe_temperature" in src
    assert '"temperature": _safe_temperature(model, 0)' in src


def test_enhancements_synthesis_pins_temperature():
    """v2/enhancements.py synthesis calls litellm.completion with a
    stage-resolved model — the old inline gemini-3-only check missed Kimi."""
    from v2 import enhancements
    src = inspect.getsource(enhancements)
    assert '"temperature": _safe_temperature(model, 0)' in src
    # the old gemini-3-only ternary must be gone (superseded by the helper)
    assert '1.0 if "gemini-3" in model else 0' not in src


def test_dialogue_classifier_pins_temperature():
    """v2/agents/dialogue_classifier.py calls litellm.acompletion with
    _get_litellm_model('classification')."""
    from v2.agents import dialogue_classifier
    src = inspect.getsource(dialogue_classifier)
    assert "_safe_temperature" in src
    assert '"temperature": 0.0,' not in src


def test_langchain_builder_pins_temperature():
    """v2/api_client.build_langchain_llm wraps ChatLiteLLM, which passes
    temperature straight to litellm (NOT through the shim). It resolves
    analysis/execution/metadata stages — all Kimi-eligible."""
    from v2 import api_client
    src = inspect.getsource(api_client.build_langchain_llm)
    assert "_safe_temperature(lm_model, 0)" in src, (
        "ChatLiteLLM bypasses the shim — must pin temperature explicitly"
    )
