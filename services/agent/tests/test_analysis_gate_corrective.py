"""Red→green proof for v2/agents/analysis_gate_corrective.py.

Root (live specs spec_3a0569af + spec_59fd7322, both 2026-09-30 partial_success):
the analysis chain-walk retried across 3 models with the IDENTICAL task+context and
NO feedback about WHY GATE-1 (validate_analysis, surfaced as "Analysis blocked:
<reason>") rejected the prior attempt — so every model re-emitted the same
findings-only map / refusal / empty analysis, the chain exhausted, and the todo
hard-failed while its siblings shipped. This pins the corrective helper the retry
now appends to its task:
  * it FIRES only on a GATE-1 block (not on empty-model / provider errors);
  * it surfaces the concrete rejection reason;
  * it forces a concrete diagnosis OR NO_CHANGES_NEEDED OR an HONEST can't-read
    exit — and forbids fabricating file/line refs (the anti-Goodhart guard fable
    required, so a genuinely-ungrounded attempt still fails honestly).

Pure — no DB, no LLM.
"""
from __future__ import annotations

from v2.agents.analysis_gate_corrective import (
    build_analysis_corrective_block,
    is_analysis_gate_block,
)

# The exact shapes unified.py emits for a validate_analysis rejection.
_EV_MAP = ("Analysis blocked: Findings only map the existing code and state that "
           "no plan can be given yet; there is no diagnosis")
_EV_REFUSAL = ("Analysis blocked: Refusal — claims insufficient evidence and avoids "
               "naming real files or a concrete plan.")
_EV_EMPTY = "Analysis blocked: analysis is empty"
# The chain-walk's terminal wrap around the same block.
_EV_WRAPPED = ("analysis could not be completed after 3 attempt(s) — Analysis "
               "blocked: analysis is empty")


def test_detects_gate_block_shapes():
    for err in (_EV_MAP, _EV_REFUSAL, _EV_EMPTY, _EV_WRAPPED):
        assert is_analysis_gate_block(err), err


def test_does_not_fire_on_non_gate_failures():
    # Empty-MODEL early return + provider/transport errors carry NO "Analysis
    # blocked:" prefix — walking to the next model is the right response, and a
    # "write a better analysis" nudge would not help them.
    for err in (
        "Analysis produced no output",
        "no analysis model available in stage_model_config",
        "litellm.APIConnectionError: read timeout",
        "",
        None,  # type: ignore[arg-type]
    ):
        assert not is_analysis_gate_block(err)  # type: ignore[arg-type]
        assert build_analysis_corrective_block(err) == ""  # type: ignore[arg-type]


def test_corrective_carries_reason_and_hard_directive():
    block = build_analysis_corrective_block(_EV_MAP)
    assert block  # non-empty on a gate block
    # The concrete rejection reason is surfaced to the retry.
    assert "there is no diagnosis" in block
    # All three sanctioned exits are offered.
    assert "NO_CHANGES_NEEDED" in block
    assert "concrete diagnosis" in block.lower()
    # Anti-Goodhart: the honest can't-read exit + the no-fabrication guard, so an
    # ungrounded attempt fails honestly instead of learning to hide the tell.
    assert "fabricate" in block.lower()
    assert "cannot read" in block.lower()


def test_wrapped_reason_is_extracted_not_dropped():
    block = build_analysis_corrective_block(_EV_WRAPPED)
    assert block
    assert "analysis is empty" in block


def test_never_raises_on_garbage():
    for bad in (None, 123, [], {"x": 1}):
        # Must be truly no-raise → "".
        assert build_analysis_corrective_block(bad) == ""  # type: ignore[arg-type]
