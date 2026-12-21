"""Regression tests for the 2026-06-10 prompt-audit fix batch.

Six fixes shipped in one commit per the PROMPT_AUDIT_REPORT.md scorecard:

  #1 Planner user-prompt rewritten (3500→900 tokens, names submit_plan,
     no contradictions between JSON+markdown).
  #2 Analyzer vs planner system-prompt split — when task_type=="planning"
     the engine STRIPS Sections 6+7 (WhatsApp/markdown) from the base
     SYSTEM_PROMPT and APPENDS a planner-mode output contract.
  #3 spec_generator system prompt rewritten (13k→6.2k tokens, 3 worked
     examples, freedom-under-standards structure).
  #4 Executor task assembly no longer injects the analyzer's `## Analysis`
     section (the plan is derived from analysis; injecting both passes
     ~60k tokens of redundant context per execution call).
  #5 Analyzer system prompt now tells the model to prefer `atlas_lookup`
     over `search_codebase` for named entities (cuts analyzer rounds).
  #6 Brain routing + dialogue classifier + gate-1 each get worked
     examples in their system prompts. Gate-1 also gets a "future-tense
     closing line is not preamble" carve-out (live false-positive on
     spec_0232e5e16c244fe8 ms_5b8fe2c24b9e4d5).

These tests pin each contract change.
"""
from __future__ import annotations

import inspect

# ─────────────────────────────────────────────────────────────────────
# Fix #1 — Planner user-prompt rewrite
# ─────────────────────────────────────────────────────────────────────

def test_planner_user_prompt_is_short_and_names_submit_plan():
    """The planner user-prompt MUST name submit_plan explicitly and
    be substantially shorter than the pre-fix 3500-token original."""
    from v2.orchestration import spec_pipeline
    src = inspect.getsource(spec_pipeline._plan_milestone)

    # The `task_text = (` block should be substantially shorter now.
    # We pin both: the new structure markers AND the absence of the
    # old contradictory framing.
    assert "Call `submit_plan` exactly ONCE" in src, (
        "Planner user-prompt no longer names submit_plan as the call"
    )
    # The pre-fix prompt said "Output ONE JSON object. No prose before "
    # "or after. No code fences around the JSON." which contradicted
    # the executor_brief format that uses markdown blocks. Pin its
    # removal.
    assert "Output ONE JSON object. Start with `{`" not in src, (
        "Pre-fix JSON-only-no-prose framing is back — it contradicts "
        "the markdown executor_brief format and breaks reasoning models."
    )


def test_planner_user_prompt_keeps_escape_hatches():
    """NO_CHANGES_NEEDED / ASK_USER / BLOCKED escape hatches still
    documented — these are the safety valves when a plan can't be
    produced."""
    from v2.orchestration import spec_pipeline
    src = inspect.getsource(spec_pipeline._plan_milestone)
    for marker in ("NO_CHANGES_NEEDED:", "ASK_USER:", "BLOCKED:"):
        assert marker in src, f"escape hatch {marker} dropped from planner prompt"


def test_planner_user_prompt_keeps_customer_summary_examples():
    """The Arabic + English GOOD customer_summary examples are
    load-bearing — they teach the LLM how to write customer copy
    without the engineering-token forbidden-list violations."""
    from v2.orchestration import spec_pipeline
    src = inspect.getsource(spec_pipeline._plan_milestone)
    # Arabic example anchor (one distinctive word)
    assert "أصبح بإمكانك الآن تعيين تقييم" in src, (
        "Arabic GOOD customer_summary example dropped"
    )
    # English example anchor
    assert "You can now assign a rating to each lead" in src, (
        "English GOOD customer_summary example dropped"
    )


# ─────────────────────────────────────────────────────────────────────
# Fix #2 — Analyzer vs planner system-prompt split
# ─────────────────────────────────────────────────────────────────────

def test_planner_mode_strips_sections_6_and_7():
    """When task_type=='planning' the engine MUST strip Sections 6
    (Communication: WhatsApp output) + 7 (Output Structure: markdown
    Changes:) from the base SYSTEM_PROMPT. Without the strip, the
    planner mode is APPENDED on top of contradicting instructions
    (the regression that drove 89% DeepSeek zero-output rate)."""
    from v2.agents import unified
    src = inspect.getsource(unified.run_unified_analysis)
    # The strip must be done by finding the literal `## 6. Communication`
    # header and `## 8. Hard Rules` header in the base prompt.
    assert "## 6. Communication" in src, (
        "run_unified_analysis no longer references the Section 6 header — "
        "the planner-mode strip won't find it. See test_prompt_audit_fixes.py"
    )
    assert "## 8. Hard Rules" in src, (
        "run_unified_analysis no longer references the Section 8 header"
    )
    # The strip uses Python string slicing (sec6 = find(...), sec8 = find(...),
    # then `system[:_sec6] + system[_sec8:]`). Pin the pattern.
    assert "_sec6" in src and "_sec8" in src, (
        "Planner-mode strip pattern (_sec6/_sec8 markers) missing"
    )


def test_planner_mode_appends_short_output_contract():
    """After stripping Sections 6+7 the engine appends a short
    planner-mode output contract that names submit_plan and lists
    the required fields."""
    from v2.agents import unified
    src = inspect.getsource(unified.run_unified_analysis)
    assert "## Planner Output" in src, (
        "Planner-mode output section header missing"
    )
    assert "Call the `submit_plan` tool exactly ONCE" in src, (
        "Planner-mode block no longer names submit_plan"
    )
    # The escape hatches must still be documented in planner mode
    for marker in ("NO_CHANGES_NEEDED:", "ASK_USER:", "BLOCKED:"):
        assert marker in src, f"escape hatch {marker} missing from planner-mode block"


# ─────────────────────────────────────────────────────────────────────
# Fix #3 — spec_generator system prompt rewrite
# ─────────────────────────────────────────────────────────────────────

def test_spec_generator_prompt_is_substantially_shorter():
    """The 2026-06-10 rewrite cut the system prompt from ~13k tokens to
    ~6k (the original ~22k-char floor). The cap guards against over-
    forcing regrowth, which measurably lowers reasoning-model output
    quality.

    ── 2026-06-11: cap raised 28k → 32k ──
    Three DELIBERATE, founder-requested feature additions landed after
    the original cap was set, each legitimately enlarging the prompt:
      - Contract v2 (Section 5): the 16-section contract spec
        (type/version/status/boundary/names/schema/behavior/verification).
      - Decision-rule gaps (Section 3): broken/missing description
        requirements + the generic anti-monolith split rule.
      - Canonical examples (Section 10): Examples B + C upgraded to the
        v2 contract shape, and a new gap-diff example (C) teaching the
        partial/complete/missing inventory diff.
    These are approved scope, not bloat creep — the cap moved to fit
    them. 34k still rejects runaway regrowth (the pre-rewrite prompt was
    ~45k). If a future change pushes past 34k, trim an EXAMPLE first
    (Section 10 is ~38% of the prompt; the model learns each shape from
    ONE worked example, not several) before raising the cap again.

    ── 2026-06-18: cap raised 32k → 34k ──
    Two small, deliberate coverage additions landed: Hard-Rule 7b +
    Self-Check 1b (affected-project coverage) and the "one todo MAY cover
    several inventory items via coverage[]" instruction (the under-coverage
    fix). ~350 chars total — content, not bloat. 34k keeps the runaway guard.
    """
    from v2.agents.spec_generator import _SYSTEM_PROMPT
    assert len(_SYSTEM_PROMPT) < 34_000, (
        f"spec_generator system prompt is {len(_SYSTEM_PROMPT)} chars — "
        "past the 34k budget. Trim a Section 10 example before raising "
        "the cap (see this test's docstring)."
    )
    # Should be more than 10k chars (otherwise we accidentally cut
    # something load-bearing).
    assert len(_SYSTEM_PROMPT) > 10_000, (
        f"spec_generator system prompt is {len(_SYSTEM_PROMPT)} chars — "
        "rewrite might have cut load-bearing content"
    )


def test_spec_generator_prompt_keeps_load_bearing_rules():
    """The rewrite consolidates 24 sections but MUST preserve every
    load-bearing contract:
      - submit_spec call ("call submit_spec exactly ONCE")
      - Gap-Diff against discovery
      - No-Deletion Law
      - Cross-Todo Contracts schema
      - DAG escape hatch
      - Risk taxonomy (critical for auth/payments/...)
      - customer-visible language rules
    """
    from v2.agents.spec_generator import _SYSTEM_PROMPT

    # Hard contracts that MUST be in the prompt
    required_phrases = [
        "submit_spec",                       # tool name
        "component_inventory",               # discovery contract
        "complete",                          # gap-diff status
        "partial",                           # gap-diff status
        "broken",                            # gap-diff status
        "missing",                           # gap-diff status
        "coverage",                          # new in 06-09: under-coverage backstop
        "No-Deletion",                       # founder rule
        "contracts",                         # cross-todo holy book
        "producer",                          # contract schema
        "consumers",                         # contract schema
        "dag",                               # escape hatch
        "depends_on_todos",                  # DAG input
        "edit_project_ids",                  # required schema field
        "code_change",                       # todo_type enum
        "risk",                              # risk taxonomy
        "critical",                          # risk tier
        "acceptance_criteria",               # validator field
        "covered_by_todo_titles",            # coverage relationship
    ]
    for phrase in required_phrases:
        assert phrase in _SYSTEM_PROMPT, (
            f"Spec generator rewrite dropped {phrase!r} — this is "
            f"load-bearing for downstream validators."
        )


def test_spec_generator_has_three_worked_examples():
    """The audit found the pre-fix prompt had only ONE worked example
    (the 'Remove the Old Code' migration). The rewrite has 3 covering
    different shapes: single-project bug fix, multi-project feature
    with contract, no-deletion reframe."""
    from v2.agents.spec_generator import _SYSTEM_PROMPT
    assert "## Example A" in _SYSTEM_PROMPT or "Example A" in _SYSTEM_PROMPT, (
        "Example A (single-project bug fix) missing from spec_generator prompt"
    )
    assert "## Example B" in _SYSTEM_PROMPT or "Example B" in _SYSTEM_PROMPT, (
        "Example B (multi-project feature with contract) missing"
    )
    assert "## Example C" in _SYSTEM_PROMPT or "Example C" in _SYSTEM_PROMPT, (
        "Example C (no-deletion reframe) missing"
    )


# ─────────────────────────────────────────────────────────────────────
# Fix #4 — Executor analysis injection cut
# ─────────────────────────────────────────────────────────────────────

def test_execute_milestone_no_longer_injects_analysis():
    """The legacy `_execute_milestone` path used to inject up to 60k
    chars of todo_analysis prose into the executor's task prompt.
    Cut: the plan + executor_brief already carry the load-bearing
    context."""
    from v2.orchestration import spec_pipeline
    src = inspect.getsource(spec_pipeline._execute_milestone)
    # The pre-fix lines were:
    #     "## Analysis",
    #     todo_analysis[:60000],
    # Pin both their absence in the exec_task_parts builder.
    # We can't simply check `"## Analysis" not in src` because the
    # COMMENT explaining the cut intentionally mentions analysis.
    # Pin the actual code pattern instead.
    assert "todo_analysis[:60000]" not in src, (
        "Executor task assembly still injects todo_analysis[:60000] — "
        "the audit fix #4 cut wasn't applied or has regressed."
    )


def test_run_one_serial_todo_no_longer_injects_analysis():
    """Second executor path (the L-heavy / serial path) had the same
    redundant `## Analysis` injection at line ~5009. Pin its removal."""
    from v2.orchestration import spec_pipeline
    src = inspect.getsource(spec_pipeline)
    # Search the whole module — there's one other build site at
    # line ~5008-5012 that injected the analysis. The unique pattern
    # was: `if todo_analysis:` then `parts += ["## Analysis", ...]`.
    assert 'parts += ["## Analysis"' not in src, (
        "The L-heavy / serial executor path still injects "
        "todo_analysis. Audit fix #4 incomplete."
    )


# ─────────────────────────────────────────────────────────────────────
# Fix #5 — Atlas-first heuristic in analyzer prompt
# ─────────────────────────────────────────────────────────────────────

def test_analyzer_system_prompt_mentions_atlas_tools():
    """The audit found the analyzer never mentioned atlas tools by
    name — telling the model to use `search_codebase` for everything.
    Discovery uses atlas beautifully; analyzer should too."""
    from v2.agents.unified import SYSTEM_PROMPT
    for tool in ("atlas_lookup", "atlas_endpoint", "atlas_table"):
        assert tool in SYSTEM_PROMPT, (
            f"Analyzer prompt no longer mentions {tool} — atlas-first "
            f"heuristic was removed."
        )


def test_analyzer_prompt_atlas_first_heuristic_present():
    """The prompt must EXPLAIN when to prefer atlas over grep, not
    just list it as one of many tools."""
    from v2.agents.unified import SYSTEM_PROMPT
    # The actual phrase in the prompt: "Atlas-first heuristic"
    assert "Atlas-first heuristic" in SYSTEM_PROMPT, (
        "Atlas-first heuristic explanation removed from analyzer prompt"
    )


# ─────────────────────────────────────────────────────────────────────
# Fix #6 — Worked examples in brain + dialogue + gate-1
# ─────────────────────────────────────────────────────────────────────

def test_brain_routing_prompt_has_worked_examples():
    """Brain routing is high-volume (every customer message). Worked
    examples help reasoning models pattern-match the schema."""
    from v2.brain import _SYSTEM_PROMPT
    assert "## Examples" in _SYSTEM_PROMPT or "Examples" in _SYSTEM_PROMPT, (
        "Brain routing prompt has no Examples section"
    )
    # 3 example shapes: new_task, approve, chat
    assert '"routing_class":"new_task"' in _SYSTEM_PROMPT.replace(" ", ""), (
        "New-task routing example missing"
    )
    assert '"routing_class":"approve"' in _SYSTEM_PROMPT.replace(" ", ""), (
        "Approve routing example missing"
    )
    assert '"routing_class":"chat"' in _SYSTEM_PROMPT.replace(" ", ""), (
        "Chat routing example missing"
    )


def test_brain_routing_caps_reply_text_length():
    """reply_text under 20 words — short status acknowledgement, not
    a verbose essay. Pre-fix had no cap."""
    from v2.brain import _SYSTEM_PROMPT
    assert "20 words" in _SYSTEM_PROMPT, (
        "Brain routing prompt no longer caps reply_text to 20 words — "
        "verbose replies leak into customer messages."
    )


def test_dialogue_classifier_has_examples_for_all_intents():
    """7 intents (confirm/refine/redirect/abort/question/answer/
    ambiguous) — examples for each shape help reasoning models."""
    from v2.agents.dialogue_classifier import _PROMPT
    assert "Examples:" in _PROMPT, (
        "Dialogue classifier has no Examples section"
    )
    # Pin each intent shows up in an example
    for intent in ("confirm", "refine", "redirect", "question",
                   "answer", "abort", "ambiguous"):
        assert f"intent={intent}" in _PROMPT, (
            f"Dialogue classifier example for {intent} missing"
        )


def test_gate1_has_future_tense_carve_out():
    """The live false-positive on spec_0232e5e16c244fe8 ms_5b8fe2c24b9e4d5
    showed Gate-1 marking a real analysis as 'preamble' because it
    ENDED with 'Let me now read the exact recipe code to design the
    changes' — a forward-looking continuation cue, not preamble.
    Pin the carve-out."""
    from v2.gates import _GATE1_SYSTEM_PROMPT
    assert "Future-tense closing lines" in _GATE1_SYSTEM_PROMPT or (
        "future-tense" in _GATE1_SYSTEM_PROMPT.lower()
        and "continuation cue" in _GATE1_SYSTEM_PROMPT.lower()
    ), (
        "Gate-1 prompt no longer carves out the future-tense closing "
        "case — analyses that end with 'Let me now read X' will be "
        "falsely rejected as preamble."
    )


def test_gate1_has_three_worked_examples():
    """The audit recommended 1-2 examples; we shipped 3 (valid bug,
    preamble, valid-with-forward-looking-closer)."""
    from v2.gates import _GATE1_SYSTEM_PROMPT
    assert "Worked examples" in _GATE1_SYSTEM_PROMPT or (
        "worked example" in _GATE1_SYSTEM_PROMPT.lower()
    ), (
        "Gate-1 prompt has no Worked examples section"
    )
    # Three distinct example outputs (json shapes) must appear
    # Pin them by counting occurrences of the output key marker
    occurrences = _GATE1_SYSTEM_PROMPT.count('"valid":')
    assert occurrences >= 3, (
        f"Gate-1 prompt has only {occurrences} valid/invalid example "
        f"outputs — expected at least 3."
    )


def test_planner_prompt_has_no_markdown_diff_leak():
    """2026-06-10 re-audit finding: the Sections 6+7 strip removed the
    base prompt's markdown output format, but `output_mode.
    get_analysis_instructions` (appended separately) ALSO mandates the
    `File:/Current:/Change to:` diff format — and it survived the
    strip. Planning calls were still told to emit markdown alongside
    "call submit_plan". Fix: skip the output_mode append entirely for
    task_type=='planning' (planner mode defines its own complete
    output contract).

    This test builds the ACTUAL planning system prompt the way
    run_unified_analysis does and asserts no markdown-diff markers
    survive."""
    from v2.agents.unified import SYSTEM_PROMPT

    system = SYSTEM_PROMPT.replace("{context}", "")
    # No output_mode append for planning (that's the fix) — strip 6+7
    _sec6 = system.find("\n## 6. Communication")
    _sec8 = system.find("\n## 8. Hard Rules")
    assert 0 < _sec6 < _sec8, "Section headers moved — update the strip"
    system = system[:_sec6] + system[_sec8:]

    for marker in ("Change to:", "Current:", "WhatsApp",
                   "## Output Structure", "**Changes:**"):
        assert marker not in system, (
            f"Planning system prompt still contains {marker!r} — the "
            f"markdown-vs-tool-call contradiction is back. Check that "
            f"run_unified_analysis skips get_analysis_instructions for "
            f"task_type=='planning' AND that the base prompt's "
            f"Sections 6+7 strip is intact."
        )


def test_output_mode_append_gated_off_for_planning():
    """Source-level pin of the gating: get_analysis_instructions must
    only be appended when task_type != 'planning'."""
    import inspect

    from v2.agents import unified
    src = inspect.getsource(unified.run_unified_analysis)
    idx = src.find("get_analysis_instructions(_output_mode)")
    assert idx >= 0, "output_mode append site not found"
    window_before = src[max(0, idx - 400): idx]
    assert 'task_type != "planning"' in window_before, (
        "get_analysis_instructions append is no longer gated on "
        "task_type != 'planning' — the developer/manager output modes "
        "mandate File:/Current:/Change to: markdown which contradicts "
        "the planner's submit_plan tool contract."
    )
