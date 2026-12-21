"""Kimi/thinking-model reasoning_content round-trip in the agentic loop (2026-06-13).

Root cause of the Kimi-at-pri1 spec failures (planner_emitted_empty_plan /
"code could not be located"): Kimi K2.7 ran the agentic search loop on
round 1 but produced empty findings on continuation, because its
reasoning_content wasn't surviving the litellm round-trip to Moonshot.
Per Moonshot's docs, a thinking model REQUIRES its prior-turn
reasoning_content echoed back in the assistant message across a
multi-round tool loop, or it degrades/stalls.

litellm forwards reasoning_content for some providers via the top-level
field and for others only via provider_specific_fields. The fix sets
BOTH on the rebuilt assistant message. Verified live: Kimi K2.7 then
drove a full 6-round search to a real conclusion. This pins it so a
refactor can't drop the provider_specific_fields path.
"""
from __future__ import annotations

import inspect


def test_agent_loop_threads_reasoning_both_places():
    """The agentic loop must echo reasoning_content back on the rebuilt
    assistant message in BOTH the top-level field AND
    provider_specific_fields, so it survives litellm's round-trip to
    every provider (GLM reads top-level; Moonshot/Kimi needs the
    provider_specific_fields path)."""
    from v2.agents import unified
    src = inspect.getsource(unified)
    # the rebuilt assistant message carries reasoning_content top-level
    assert '_asst_msg["reasoning_content"] = _stream_reasoning' in src
    # AND mirrors it into provider_specific_fields (the Kimi/Moonshot path)
    assert '_asst_msg["provider_specific_fields"] = {' in src
    assert '"reasoning_content": _stream_reasoning' in src


def test_reasoning_threading_is_guarded_by_presence():
    """Only thread reasoning when present (non-thinking models send none)
    — the provider_specific_fields block must sit inside the
    `if _stream_reasoning:` guard, not unconditionally."""
    from v2.agents import unified
    src = inspect.getsource(unified)
    guard = src.index("if _stream_reasoning:")
    psf = src.index('_asst_msg["provider_specific_fields"]')
    # the next `if _tool_calls:` after the guard bounds the block
    nxt = src.index("if _tool_calls:", guard)
    assert guard < psf < nxt, (
        "provider_specific_fields threading must be inside the "
        "`if _stream_reasoning:` guard"
    )
