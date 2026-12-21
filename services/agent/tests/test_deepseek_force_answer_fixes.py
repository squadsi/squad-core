"""Regression tests for the 2026-06-05 DeepSeek fall-through bugs.

Three independent bugs that together caused DeepSeek to look "broken"
in prod since 2026-06-03 even though the API itself was healthy:

  Bug 1 (claude_runner.py:1784) — metadata generation forced
  tool_choice on DeepSeek thinking-mode models, which 400 in 0.39s
  ("Thinking mode does not support this tool_choice"). Full input
  charged, zero output, chain walks.

  Bug 2 (unified.py:2039 + 2794) — when a model called a submit_*
  tool, content="" + tool_calls is OpenAI-correct behavior. The
  engine's len(text) < 2000 gate misread this as "no answer" and
  triggered force_answer, which (a) re-charged the full conversation
  and (b) crashed.

  Bug 3 (unified.py:_force_answer reduce) — the reduce-context retry
  kept `tool` messages but dropped the assistant `tool_calls`
  messages that produced them. DeepSeek strict spec rejects with:
    'Messages with role tool must be a response to a preceding
     message with tool_calls'
  Bedrock Anthropic was lenient and ate it — that's why this stayed
  latent until DeepSeek became chain primary.

Live verification: direct DeepSeek API test 2026-06-05 produced
content="" + tool_calls=1 in 8.46s for a planner-style prompt with
submit_plan tool offered (tool_choice="auto"). Test 4 with forced
tool_choice 400'd in 0.39s.
"""

from __future__ import annotations


def test_force_answer_reduce_preserves_tool_call_pairing():
    """Bug 3: the reduce helper must keep each `tool` message's
    preceding assistant `tool_calls` message so DeepSeek's strict
    OpenAI-spec validator doesn't reject the retry."""
    from v2.agents.unified import _force_answer_reduce_messages

    messages = [
        {"role": "system", "content": "you are a planner"},
        {"role": "user", "content": "plan the fix"},
        # Pair 1
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_1", "function": {"name": "read_file", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "call_1", "content": "file contents 1"},
        # Pair 2
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_2", "function": {"name": "search_codebase", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "call_2", "content": "search results 2"},
        # Pair 3
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_3", "function": {"name": "list_directory", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "call_3", "content": "dir listing 3"},
        # The stop notice
        {"role": "user", "content": "SYSTEM NOTICE: write final answer NOW"},
    ]

    # Reduce to last 2 pairs — must keep both assistant + tool of each.
    reduced = _force_answer_reduce_messages(messages, keep_tool_pairs=2)

    # 1. Every `tool` message must have its assistant before it.
    seen_tool_call_ids: set[str] = set()
    for m in reduced:
        if m.get("role") == "assistant":
            for tc in (m.get("tool_calls") or []):
                tc_id = tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", "")
                if tc_id:
                    seen_tool_call_ids.add(tc_id)
        elif m.get("role") == "tool":
            tc_id = m.get("tool_call_id") or ""
            assert tc_id in seen_tool_call_ids, (
                f"tool message references {tc_id!r} but no preceding "
                f"assistant message owns it — DeepSeek will 400"
            )

    # 2. Should NOT contain pair 1 (oldest) — only last 2 pairs.
    assert not any(
        m.get("tool_call_id") == "call_1" for m in reduced
    ), "oldest pair should have been dropped"

    # 3. Should contain pairs 2 and 3.
    assert any(m.get("tool_call_id") == "call_2" for m in reduced)
    assert any(m.get("tool_call_id") == "call_3" for m in reduced)

    # 4. System + user + stop notice all retained.
    assert reduced[0]["role"] == "system"
    assert reduced[1]["role"] == "user"
    assert "SYSTEM NOTICE" in (reduced[-1].get("content") or "")


def test_force_answer_reduce_zero_pairs_fallback():
    """When keep_tool_pairs=0, return only system + user + stop —
    no tool context, but still a valid conversation shape."""
    from v2.agents.unified import _force_answer_reduce_messages
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "user"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "x", "function": {"name": "t", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "x", "content": "result"},
        {"role": "user", "content": "stop"},
    ]
    reduced = _force_answer_reduce_messages(messages, keep_tool_pairs=0)
    # Should not contain any orphan tool message.
    tool_msgs = [m for m in reduced if m.get("role") == "tool"]
    assert tool_msgs == [], "no tool context expected at keep=0"


def test_engine_tracks_submit_tool_called_flag():
    """Bug 2: the engine must flip self.submit_tool_called=True when
    a submit_* tool is dispatched. The force_answer block then sees
    this and short-circuits — captured args ARE the answer."""
    import inspect

    from v2.agents.unified import QueryEngine
    # Source-level check (no need to actually run the agentic loop):
    # the init must declare the flag and _execute_tools must set it.
    init_src = inspect.getsource(QueryEngine.__init__)
    exec_src = inspect.getsource(QueryEngine._execute_tools)
    assert "self.submit_tool_called = False" in init_src, (
        "QueryEngine.__init__ must initialize submit_tool_called=False"
    )
    assert "submit_tool_called = True" in exec_src, (
        "_execute_tools must flip the flag when a submit_* tool fires"
    )
    assert 'startswith("submit_")' in exec_src, (
        "the flag should fire on ANY tool name prefixed `submit_` "
        "(submit_spec / submit_plan / submit_analysis / submit_discovery / "
        "submit_metadata) not a hardcoded list"
    )


def test_force_answer_blocks_skip_when_submit_called():
    """Bug 2: both force-answer trigger sites (inner agentic loop +
    outer unified.py block) must check submit_tool_called before
    burning another LLM call. Source check — no easy way to run the
    full pipeline in a unit test."""
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1]
           / "v2/agents/unified.py").read_text(encoding="utf-8")
    # Inner block (around the legacy "_skip_internal_force" gate).
    assert "if self.submit_tool_called:" in src, (
        "inner force-answer block must short-circuit on submit_tool_called"
    )
    # Outer unified.py block (around 'No output after N tools').
    assert "if engine.submit_tool_called:" in src, (
        "outer force-answer block must also short-circuit"
    )


def test_metadata_generation_drops_forced_tool_choice_for_thinking_models():
    """Bug 1: metadata generation must NOT send
    tool_choice={"type":"function",...} to any thinking-mode model
    (DeepSeek / Kimi / GLM reject it with `Thinking mode does not
    support this tool_choice`).

    2026-06-10 (zero-failed-calls): the original fix used a
    provider/model allowlist (`_thinking_rejects_forced`) that kept
    missing cases (GLM-5, future SKUs). The allowlist was REMOVED in
    favor of the strictly-stronger guarantee: metadata NEVER forces
    tool_choice — always 'auto' + a strong system message. This test
    now pins the stronger contract."""
    import inspect

    from claude_runner import _generate_task_metadata
    src = inspect.getsource(_generate_task_metadata)
    # tool_choice must resolve to "auto" unconditionally.
    assert '_md_tool_choice = "auto"' in src, (
        "metadata generation must set tool_choice='auto' unconditionally"
    )
    # The forced function-name shape must be GONE (normalize whitespace).
    _norm = " ".join(src.split())
    assert '{"name": "submit_metadata"}' not in _norm, (
        "metadata still builds a forced tool_choice — thinking models 400"
    )
    # The leaky allowlist must be gone (it kept missing GLM-5 etc.).
    assert "_thinking_rejects_forced" not in src, (
        "the leaky thinking-model allowlist is back — it missed cases "
        "and let the 'Thinking mode does not support this tool_choice' "
        "400 through. Metadata must NEVER force tool_choice."
    )
