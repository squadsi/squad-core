"""Regression test for H4 — planner submit_plan gate.

Forensics §H4: same milestone (ms_9e5a21eddf8d419f) retried 4 times
because the planner LLM ignored the `submit_plan` tool and emitted
prose+JSON, the JSON was truncated mid-string by the output cap, and
the parser couldn't recover. The legacy retry strategy reran the
SAME model with the SAME prompt — same prose, same truncation.

Fix in v2/orchestration/spec_pipeline.py: new gate (via
`_make_planner_gate_submit_plan_used` factory) fails the attempt
with `recoverable_with_chain=True` when:
  - submit_plan tool was OFFERED to the LLM, AND
  - the capture dict is still empty (model didn't call the tool), AND
  - the content doesn't look JSON-ish (no `{` or ``` prefix).

The chain walker then advances to the next model in the planning
chain on the first prose-instead-of-tool-call. Same retry budget
(planning chain depth), but spread across models — one of which is
much more likely to respect the tool.
"""
from __future__ import annotations

from types import SimpleNamespace


def _attempt(content):
    """Build a CallAttempt-shaped stub. Real CallAttempt has more
    fields but the gate only reads `.content`."""
    return SimpleNamespace(content=content)


def test_tool_not_offered_gate_returns_none():
    """Legacy path: submit_plan tool wasn't offered. The gate has
    nothing to enforce — return None and let other gates decide."""
    from v2.orchestration.spec_pipeline import (
        _make_planner_gate_submit_plan_used,
    )
    gate = _make_planner_gate_submit_plan_used(
        tool_offered=False, capture_ref={},
    )
    assert gate(_attempt("hello prose with no JSON anywhere")) is None


def test_tool_called_gate_returns_none():
    """The capture dict was populated by the StructuredTool — the LLM
    called the tool. Gate passes, walker stops."""
    from v2.orchestration.spec_pipeline import (
        _make_planner_gate_submit_plan_used,
    )
    capture = {"machine_plan": {"files_to_modify": []}}
    gate = _make_planner_gate_submit_plan_used(
        tool_offered=True, capture_ref=capture,
    )
    assert gate(_attempt("anything in content here doesn't matter")) is None


def test_content_starts_with_brace_gate_returns_none():
    """The LLM emitted prose-shaped output, but the content IS a JSON
    object (starts with `{`). The downstream parser will recover. No
    need to walk the chain."""
    from v2.orchestration.spec_pipeline import (
        _make_planner_gate_submit_plan_used,
    )
    gate = _make_planner_gate_submit_plan_used(
        tool_offered=True, capture_ref={},
    )
    assert gate(_attempt('{"machine_plan": {"files_to_modify": []}}')) is None


def test_content_starts_with_fence_gate_returns_none():
    """JSON-in-fence (` ```json ... ``` `) is also recoverable by the
    parser. Gate passes."""
    from v2.orchestration.spec_pipeline import (
        _make_planner_gate_submit_plan_used,
    )
    gate = _make_planner_gate_submit_plan_used(
        tool_offered=True, capture_ref={},
    )
    txt = "```json\n{\"machine_plan\": {}}\n```"
    assert gate(_attempt(txt)) is None


def test_prose_without_json_returns_recoverable_failure():
    """The model emitted prose with no JSON shape — exactly the
    truncated-mid-string case. Gate fails the attempt with
    recoverable_with_chain=True so the walker advances."""
    from v2.orchestration.spec_pipeline import (
        _make_planner_gate_submit_plan_used,
    )
    gate = _make_planner_gate_submit_plan_used(
        tool_offered=True, capture_ref={},
    )
    txt = (
        "I'll modify FallbackJsonSync — the new case is picked up "
        "automatically."
    )
    verdict = gate(_attempt(txt))
    assert verdict is not None, (
        "Gate didn't fail on prose-without-JSON — the walker would "
        "stay on the same model. Pre-fix this caused 4 retries on "
        "the same milestone (forensics §H4)."
    )
    assert verdict.passed is False
    assert verdict.recoverable_with_chain is True
    assert "submit_plan" in verdict.reason


def test_empty_content_with_tool_offered_returns_failure():
    """Empty content + tool not called + tool was offered → fail.
    (The `gate_empty` gate would normally catch this earlier in the
    composed pipeline, but this gate must also handle it defensively
    in case composition order changes.)"""
    from v2.orchestration.spec_pipeline import (
        _make_planner_gate_submit_plan_used,
    )
    gate = _make_planner_gate_submit_plan_used(
        tool_offered=True, capture_ref={},
    )
    verdict = gate(_attempt(""))
    assert verdict is not None
    assert verdict.recoverable_with_chain is True


def test_attempt_without_content_attr_does_not_crash():
    """Defensive: an attempt object without a `.content` attribute
    (only possible from a future refactor) must not crash the gate.
    Returns a recoverable failure (treating missing content as
    no-content)."""
    from v2.orchestration.spec_pipeline import (
        _make_planner_gate_submit_plan_used,
    )
    gate = _make_planner_gate_submit_plan_used(
        tool_offered=True, capture_ref={},
    )
    # Stub with no .content attribute at all.
    class _Bare: ...  # noqa: E701
    verdict = gate(_Bare())
    assert verdict is not None  # Empty content path → recoverable failure


def test_late_capture_update_is_observed():
    """The capture dict is mutated by the StructuredTool synchronously
    during the LLM call. Verify the gate sees an EXISTING dict that
    was populated mid-attempt — not a copy frozen at construction."""
    from v2.orchestration.spec_pipeline import (
        _make_planner_gate_submit_plan_used,
    )
    capture: dict = {}
    gate = _make_planner_gate_submit_plan_used(
        tool_offered=True, capture_ref=capture,
    )
    # Pre-call: capture empty + prose content → fail.
    verdict_before = gate(_attempt("just prose"))
    assert verdict_before is not None
    # Now simulate the tool firing mid-attempt.
    capture["machine_plan"] = {"files_to_modify": [{"path": "x.py"}]}
    # Same attempt object — gate must observe the mutation.
    verdict_after = gate(_attempt("just prose"))
    assert verdict_after is None
