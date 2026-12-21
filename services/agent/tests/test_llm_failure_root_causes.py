"""Regression tests for the 2026-06-10 LLM-failure root-cause batch.

Both failure classes were reproduced directly against the live models
before fixing:

  Cause #1 — Bedrock "A maximum of 4 blocks with cache_control may be
  provided. Found 5." The executor's persistent-conversation feature
  saved messages WITH cache_control baked in, reloaded them, and
  re-ran _apply_anthropic_cache_breakpoints — accumulating a 5th
  breakpoint. Verified: loaded 3 → re-apply 4 → +1 tools = 5 → 400.
  Fix: _strip_cache_control makes the breakpoint application idempotent.

  Cause #2 — DeepSeek "An assistant message with 'tool_calls' must be
  followed by tool messages responding to each 'tool_call_id'." A
  chain-walk model hand-off carried a history with a dangling
  tool_call (a round truncated by Cause #1's 400). Bedrock ate it;
  DeepSeek rejected the whole request. Fix:
  _sanitize_tool_call_invariant runs on engine entry so every model
  sees a spec-valid list.
"""
from __future__ import annotations

from v2.agents.unified import (
    _apply_anthropic_cache_breakpoints,
    _apply_anthropic_cache_to_tools,
    _count_cache_control_in_messages,
    _count_cache_control_in_tools,
    _sanitize_tool_call_invariant,
    _strip_cache_control,
)

_SONNET = "bedrock/us.anthropic.claude-sonnet-4-6"


# ── Cause #1 — cache_control idempotency ─────────────────────────────

def _loaded_with_breakpoints():
    """Simulate a persistent conversation reloaded from disk with
    breakpoints already baked in, then a fresh task appended."""
    return [
        {"role": "system", "content": [{"type": "text", "text": "sys", "cache_control": {"type": "ephemeral"}}]},
        {"role": "user", "content": [{"type": "text", "text": "task1", "cache_control": {"type": "ephemeral"}}]},
        {"role": "assistant", "content": "did stuff"},
        {"role": "tool", "tool_call_id": "x", "content": [{"type": "text", "text": "result", "cache_control": {"type": "ephemeral"}}]},
        {"role": "user", "content": "NEXT TASK: do todo 2"},
    ]


def test_reapply_does_not_accumulate_breakpoints():
    """The bug: re-applying breakpoints to an already-marked
    conversation produced 4 message blocks + 1 tools = 5 → Bedrock 400.
    After the idempotency fix, re-apply must produce <= 3 message
    breakpoints (system + first user + last tool), so +1 tools = 4 max."""
    loaded = _loaded_with_breakpoints()
    out = _apply_anthropic_cache_breakpoints(loaded, _SONNET)
    msg_bps = _count_cache_control_in_messages(out)
    assert msg_bps <= 3, (
        f"Re-apply produced {msg_bps} message breakpoints (expected <=3). "
        f"With the +1 tools breakpoint this is {msg_bps + 1} total — "
        f"Bedrock rejects anything over 4. The persistent-conversation "
        f"accumulation bug is back."
    )


def test_total_breakpoints_never_exceed_four():
    """End-to-end: messages + tools breakpoints together must be <= 4
    even when the input already carried breakpoints (reload path)."""
    loaded = _loaded_with_breakpoints()
    tools = [
        {"type": "function", "function": {"name": "read_file"}, "cache_control": {"type": "ephemeral"}},
        {"type": "function", "function": {"name": "search_codebase"}},
    ]
    out_msgs = _apply_anthropic_cache_breakpoints(loaded, _SONNET)
    out_tools = _apply_anthropic_cache_to_tools(tools, _SONNET)
    total = _count_cache_control_in_messages(out_msgs) + _count_cache_control_in_tools(out_tools)
    assert total <= 4, (
        f"Total cache_control breakpoints = {total}, exceeds Bedrock's "
        f"hard limit of 4. This is the exact 'Found 5' 400."
    )


def test_strip_cache_control_collapses_to_plain_string():
    """A single text block with cache_control stripped should collapse
    back to a plain string so downstream role/content shape checks
    behave like a fresh conversation."""
    msgs = [
        {"role": "system", "content": [{"type": "text", "text": "hi", "cache_control": {"type": "ephemeral"}}]},
    ]
    out = _strip_cache_control(msgs)
    assert out[0]["content"] == "hi", (
        "stripped single-text-block content should collapse to the plain string"
    )


def test_strip_then_apply_is_stable_across_many_reloads():
    """Simulate 5 todo cycles (save → reload → re-apply). Breakpoint
    count must stay constant, not grow each cycle."""
    msgs = _loaded_with_breakpoints()
    counts = []
    for _ in range(5):
        msgs = _apply_anthropic_cache_breakpoints(msgs, _SONNET)
        counts.append(_count_cache_control_in_messages(msgs))
    assert len(set(counts)) == 1, (
        f"Breakpoint count drifted across reloads: {counts}. Application "
        f"must be idempotent."
    )
    assert counts[0] <= 3


# ── Cause #2 — tool-call invariant sanitizer ─────────────────────────

def test_dangling_tool_call_is_repaired():
    """An assistant message with 2 tool_calls but only 1 tool reply →
    the dangling call (call_2) must be dropped so DeepSeek doesn't 400."""
    msgs = [
        {"role": "user", "content": "do it"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "calc", "arguments": "{}"}},
            {"id": "call_2", "type": "function", "function": {"name": "calc", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "call_1", "content": "4"},
        {"role": "user", "content": "continue"},
    ]
    out = _sanitize_tool_call_invariant(msgs)
    # The surviving assistant turn must only reference call_1
    asst = [m for m in out if m.get("role") == "assistant" and m.get("tool_calls")]
    assert len(asst) == 1
    ids = [tc["id"] for tc in asst[0]["tool_calls"]]
    assert ids == ["call_1"], (
        f"Dangling call_2 not dropped — tool_calls = {ids}. DeepSeek "
        f"will reject this with the 'insufficient tool messages' 400."
    )


def test_orphan_tool_message_is_dropped():
    """A tool message whose tool_call_id never appears in any assistant
    tool_calls must be dropped (the reverse-direction violation)."""
    msgs = [
        {"role": "user", "content": "hi"},
        {"role": "tool", "tool_call_id": "ghost", "content": "orphan result"},
        {"role": "assistant", "content": "answer"},
    ]
    out = _sanitize_tool_call_invariant(msgs)
    assert not any(m.get("role") == "tool" for m in out), (
        "Orphan tool message (no matching assistant tool_call) was kept"
    )


def test_assistant_with_all_calls_dangling_and_no_text_is_dropped():
    """If EVERY tool_call is dangling and the assistant turn has no
    text content, the whole message is dropped (a bare empty assistant
    turn is itself invalid for some providers)."""
    msgs = [
        {"role": "user", "content": "x"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "a", "type": "function", "function": {"name": "f", "arguments": "{}"}},
        ]},
        {"role": "user", "content": "y"},
    ]
    out = _sanitize_tool_call_invariant(msgs)
    assert not any(m.get("role") == "assistant" for m in out), (
        "Empty assistant turn with only-dangling tool_calls should be dropped"
    )


def test_valid_tool_pairs_pass_through_unchanged():
    """A well-formed conversation (every call has a reply) must survive
    sanitization intact — no false-positive drops."""
    msgs = [
        {"role": "user", "content": "do it"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}},
            {"id": "c2", "type": "function", "function": {"name": "g", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "c1", "content": "r1"},
        {"role": "tool", "tool_call_id": "c2", "content": "r2"},
        {"role": "assistant", "content": "done"},
    ]
    out = _sanitize_tool_call_invariant(msgs)
    assert out == msgs, "Well-formed conversation was altered by sanitizer"


# ── Gate-1 skip when submit_* captured (2026-06-10 live failure) ─────

def test_gate1_skipped_when_submit_tool_called():
    """spec_69fdd9a9 ms_2eef52ea: the planner called submit_plan
    (captured a full plan: 2 files, brief_chars=25173) but
    validate_analysis ran on the tool's 2-char "OK" acknowledgement
    and BLOCKED it with 'analysis too short (2 chars, min 200)'.

    The engine already skips force_answer on `submit_tool_called`; the
    Gate-1 validation must skip too. Source-level pin."""
    import inspect

    from v2.agents import unified
    src = inspect.getsource(unified.run_unified_analysis)
    # The Gate-1 block must be guarded by submit_tool_called.
    gate_idx = src.find("GATE 1: Analysis output validation")
    assert gate_idx >= 0, "Gate-1 block not found"
    window = src[gate_idx: gate_idx + 2200]
    assert "submit_tool_called" in window, (
        "Gate-1 validation is no longer guarded by submit_tool_called — "
        "a captured submit_plan/submit_analysis will be blocked on its "
        "2-char tool acknowledgement again (analysis too short)."
    )
    # And validate_analysis must be inside an else branch (only runs
    # when NO submit tool fired).
    assert "else:" in window and "validate_analysis(" in window, (
        "validate_analysis must run only in the no-submit-tool branch"
    )
    # Ordering: the submit_tool_called guard must come BEFORE the
    # validate_analysis call (guard wraps the validation).
    assert window.index("submit_tool_called") < window.index("validate_analysis("), (
        "submit_tool_called guard must precede validate_analysis"
    )
