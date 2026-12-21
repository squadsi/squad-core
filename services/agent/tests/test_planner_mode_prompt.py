"""Regression for the 2026-06-09 planner-mode SYSTEM_PROMPT fix.

Background
==========
Before this fix the SYSTEM_PROMPT in v2/agents/unified.py:324 was
execution-focused — "Output goes directly to the customer on WhatsApp"
plus the `**Changes:** File: path/file.ext (line X) Current: / Change
to:` markdown format under Section 7.

When the planner stage ran through the unified engine (commit
e58c0c1, "unified chain-walk policy"), it inherited that same prompt
even though the caller wired a `submit_plan` tool. Sonnet handled the
contradiction by inferring it should call the tool. Reasoning-mode
models (DeepSeek v4-pro, Kimi K2.6, GLM-5) followed the prompt
literally — produced WhatsApp prose, never called submit_plan.

3-day cost ledger showed DeepSeek planning at 89% zero-output:
180/203 calls returned no usable content. The 80%-round pressure
nudge (commit 2ed9073) was a mitigation; this is the root fix.

Fix
===
Inject a PLANNER MODE override block into the system prompt when
task_type=="planning". The block explicitly:
  - Overrides Sections 6 + 7 (WhatsApp/markdown instructions)
  - Names submit_plan and says "tool-call args ARE the answer"
  - Tells the model to investigate 5-15 rounds, not 20+
  - Says do not emit the markdown changes format
  - Documents the NO_CHANGES_NEEDED / ASK_USER escape hatches

Placed after `get_analysis_instructions` so it lives inside the
cacheable prefix (stable across sibling planning milestones — only
the per-milestone `_ctx` at the very end varies).
"""
from __future__ import annotations

import inspect


def test_planner_mode_block_only_fires_for_planning():
    """The planner-mode strip+append must be gated on
    task_type=='planning'. Other stages (analysis, execution) must
    NOT see it — they have their own prompts.

    2026-06-10: anchor on the new '## Planner Output' header instead
    of the removed 'PLANNER MODE' marker."""
    from v2.agents import unified
    src = inspect.getsource(unified.run_unified_analysis)

    idx = src.find("## Planner Output")
    assert idx >= 0, (
        "SYSTEM_PROMPT no longer appends the Planner Output section — "
        "DeepSeek and Kimi will fall back to writing WhatsApp prose "
        "instead of calling submit_plan."
    )
    # Anchor on a task_type check appearing BEFORE this block
    window_before = src[max(0, idx - 1200): idx]
    assert 'task_type == "planning"' in window_before or "task_type==\"planning\"" in window_before.replace(' ',''), (
        "Planner-mode block must be gated on `task_type == \"planning\"`. "
        "Without the gate the block leaks into analysis + execution prompts."
    )


def test_planner_mode_block_names_submit_plan_tool():
    """The whole point of the block: name the tool the model must call.
    Reasoning models won't pattern-match a generic 'output a plan' hint
    the way Sonnet does.

    2026-06-10: anchor on the new '## Planner Output' header."""
    from v2.agents import unified
    src = inspect.getsource(unified.run_unified_analysis)
    idx = src.find("## Planner Output")
    assert idx >= 0
    block = src[idx: idx + 5200]
    assert "submit_plan" in block, (
        "Planner-mode block does not name `submit_plan` tool. "
        "Reasoning-mode models need the tool named explicitly."
    )
    # Must say tool-call args ARE the answer — kills the urge to also
    # write a WhatsApp-style summary alongside the tool call.
    assert (
        "args ARE your answer" in block
        or "args ARE the answer" in block
        or "args = output" in block
        or "tool call IS the answer" in block
    ), (
        "Planner-mode block must say tool-call args ARE the answer. "
        "Without this models call the tool AND write redundant prose."
    )


def test_planner_mode_block_overrides_sections_6_and_7():
    """2026-06-10: replaced the 'PLANNER MODE — overrides Sections 6+7'
    appended-block approach with an explicit STRIP of Sections 6+7
    from the base SYSTEM_PROMPT followed by appending a `## Planner
    Output` section. Test updated to match the new mechanism."""
    from v2.agents import unified
    src = inspect.getsource(unified.run_unified_analysis)
    # The strip references the literal section headers
    assert "## 6. Communication" in src, (
        "run_unified_analysis no longer references the Section 6 header "
        "needed for the planner-mode strip"
    )
    assert "## 8. Hard Rules" in src, (
        "run_unified_analysis no longer references the Section 8 header"
    )
    # The replacement block lives after the strip
    assert "## Planner Output" in src, (
        "Planner-mode output section header missing — without it the "
        "model has no output contract after the strip."
    )


def test_planner_mode_block_documents_escape_hatches():
    """If the model can't pick files (research-only / ambiguous task),
    it must still call submit_plan with NO_CHANGES_NEEDED or ASK_USER
    markers — never silently return empty. This was the failure mode
    that produced 'Analysis produced no output'."""
    from v2.agents import unified
    src = inspect.getsource(unified.run_unified_analysis)
    # Anchor on the new section header instead of the removed
    # 'PLANNER MODE' marker.
    idx = src.find("## Planner Output")
    block = src[idx: idx + 5200] if idx >= 0 else src
    assert "NO_CHANGES_NEEDED" in block, (
        "Planner-mode block must document NO_CHANGES_NEEDED escape "
        "hatch. Without it models return empty when stuck."
    )
    assert "ASK_USER" in block, (
        "Planner-mode block must document ASK_USER escape hatch."
    )


def test_planner_mode_research_todo_must_use_no_changes_marker():
    """2026-06-16 (prod S-8WX4VT wedge): a research/analysis todo ('analyze
    the permissions mechanism' / 'تحليل آلية الصلاحيات') legitimately
    produces NO file edits, but the planner returned an EMPTY machine_plan
    instead of NO_CHANGES_NEEDED → tripped the _empty_machine_plan guard →
    chain-walked every model (each correctly found nothing) → ~50+ wasted
    calls + a spec stuck 'executing' forever. The planner-output block must
    explicitly tell research/analysis todos to use NO_CHANGES_NEEDED (the
    model classifies Arabic 'analyze' phrasing far better than any regex)."""
    from v2.agents import unified
    src = inspect.getsource(unified.run_unified_analysis)
    idx = src.find("## Planner Output")
    block = src[idx: idx + 5200] if idx >= 0 else src
    low = block.lower()
    # the NO_CHANGES_NEEDED hatch must name investigation/analysis/research
    assert "investigation" in low or "analysis" in low or "research" in low, (
        "NO_CHANGES_NEEDED guidance must explicitly cover research/analysis "
        "todos — otherwise the model emits an empty plan and the pipeline "
        "loops (S-8WX4VT)."
    )
    # and must warn that an empty file list without the marker is an error
    assert "empty" in low and "files_to_modify" in low, (
        "block must warn that an empty files_to_modify WITHOUT a marker is a "
        "hard error (the looping failure mode)."
    )


def test_planner_mode_block_lives_inside_cacheable_prefix():
    """The block must be appended BEFORE `_ctx` (the per-milestone
    context block, added last). If the block were appended after
    `_ctx`, sibling planning milestones would see different system
    prompts and DeepSeek's prompt cache would never hit."""
    from v2.agents import unified
    src = inspect.getsource(unified.run_unified_analysis)
    # 2026-06-10: marker renamed from 'PLANNER MODE' to the new
    # '## Planner Output' header that follows the Sections 6+7 strip.
    planner_idx = src.find("## Planner Output")
    ctx_idx = src.find("system += _ctx")
    assert planner_idx >= 0 and ctx_idx >= 0
    assert planner_idx < ctx_idx, (
        "Planner-mode output block must be appended BEFORE `_ctx` "
        "(the per-milestone variable block). If appended after, "
        "DeepSeek prompt-cache hit rate for sibling planning calls "
        "drops to 0%."
    )


def test_quick_llm_tags_cost_with_task_type():
    """quick_llm() in claude_runner.py was writing cost rows with
    stage=NULL, accumulating as '(untagged)' in admin views. 1,451
    untagged calls = $2.56 invisible over 48h. Fix: wrap
    litellm.completion in cost.context.scope(stage=task_type).
    """
    from claude_runner import quick_llm
    src = inspect.getsource(quick_llm)
    assert "_cost_ctx_ql.scope(stage=task_type)" in src or (
        "scope(stage=" in src and "task_type" in src
    ), (
        "quick_llm() no longer tags cost rows with task_type — every "
        "memory / workspace / summary / CLAUDE.md-update call lands "
        "untagged in admin per-stage cost reports."
    )
