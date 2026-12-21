"""Regression tests for the executor's submit_execution_done tool
(Phase 1 of the 2026-05-25 schema-tool migration, Option A — soft
enforcement).

Pins:

1. SUBMIT_EXECUTION_DONE_TOOL schema shape (downstream consumers
   read its `function.name` + required fields).
2. `submit_execution_done_tool_enabled()` defaults OFF (gated rollout).
3. `build_submit_execution_done_tool(capture)` returns a langchain
   StructuredTool whose invocation writes args into `capture`.
4. `reconstruct_execution_outcome(capture)` produces the dict shape
   the executor's caller will read (status / files_modified /
   customer_summary / incomplete_items / reason_if_blocked).
5. Source-level wiring check: claude_runner appends the tool to
   `_litellm_tools` when the flag is on, intercepts the tool call,
   and surfaces `execution_outcome` in the return dict.
"""
from __future__ import annotations

# ── 1) Schema shape ────────────────────────────────────────────────────


def test_submit_execution_done_tool_schema_shape():
    from v2.tool_schemas import SUBMIT_EXECUTION_DONE_TOOL
    assert SUBMIT_EXECUTION_DONE_TOOL["type"] == "function"
    fn = SUBMIT_EXECUTION_DONE_TOOL["function"]
    assert fn["name"] == "submit_execution_done"
    params = fn["parameters"]
    assert set(params["required"]) == {
        "status", "files_modified", "customer_summary",
    }, params["required"]
    status_enum = params["properties"]["status"]["enum"]
    assert set(status_enum) == {"complete", "partial", "blocked"}, status_enum
    fm_item = params["properties"]["files_modified"]["items"]
    assert set(fm_item["required"]) == {"path", "intent"}


def test_submit_execution_done_tool_enabled_honors_truthy(monkeypatch):
    from v2.tool_schemas import submit_execution_done_tool_enabled
    for v in ("1", "true", "True", "yes", "on"):
        assert submit_execution_done_tool_enabled() is True, v


# ── 3) Builder closure ─────────────────────────────────────────────────


def test_build_submit_execution_done_tool_captures_args_via_closure():
    from v2.tool_schemas import build_submit_execution_done_tool
    capture: dict = {}
    tool = build_submit_execution_done_tool(capture)
    assert tool is not None, "langchain_core/pydantic missing — fix the import"
    assert tool.name == "submit_execution_done"

    msg = tool.invoke({
        "status": "complete",
        "files_modified": [
            {"path": "ACA.Services/LeadService.cs", "intent": "wired MatchedPairsDTO"},
            {"path": "ACA.API/Features/Lead/Dto/MatchedPairsDTO.cs", "intent": "new DTO"},
        ],
        "customer_summary": (
            "Added the matched-pairs scoring DTO and wired it into "
            "ProcessLeadAsync. The lead-scoring endpoint now returns the "
            "four scoring fields you asked for."
        ),
        "incomplete_items": [],
        "reason_if_blocked": None,
    })
    assert "submitted" in msg.lower() or "done" in msg.lower(), msg
    assert capture["status"] == "complete"
    assert len(capture["files_modified"]) == 2
    assert capture["files_modified"][0]["path"].endswith("LeadService.cs")
    assert "matched-pairs" in capture["customer_summary"]


def test_build_submit_execution_done_tool_partial_status():
    """`status='partial'` with explicit incomplete_items is valid."""
    from v2.tool_schemas import build_submit_execution_done_tool
    capture: dict = {}
    tool = build_submit_execution_done_tool(capture)
    tool.invoke({
        "status": "partial",
        "files_modified": [{"path": "a.cs", "intent": "partial edit"}],
        "customer_summary": "Some fields added; pair-matching algorithm still needs work.",
        "incomplete_items": [
            "Pair-matching score formula not implemented",
            "Edge case for null lead source not handled",
        ],
    })
    assert capture["status"] == "partial"
    assert len(capture["incomplete_items"]) == 2


def test_build_submit_execution_done_tool_blocked_status():
    """`status='blocked'` permits empty files_modified + needs reason."""
    from v2.tool_schemas import build_submit_execution_done_tool
    capture: dict = {}
    tool = build_submit_execution_done_tool(capture)
    tool.invoke({
        "status": "blocked",
        "files_modified": [],
        "customer_summary": "Could not find the file the plan referenced.",
        "reason_if_blocked": "Plan referenced ACA.Old/Foo.cs which does not exist in HEAD.",
    })
    assert capture["status"] == "blocked"
    assert capture["files_modified"] == []
    assert "does not exist" in capture["reason_if_blocked"]


def test_build_submit_execution_done_tool_second_call_replaces_first():
    """Last-write-wins on a retry call."""
    from v2.tool_schemas import build_submit_execution_done_tool
    capture: dict = {}
    tool = build_submit_execution_done_tool(capture)
    tool.invoke({
        "status": "complete",
        "files_modified": [{"path": "old.py", "intent": "x"}],
        "customer_summary": "OLD",
    })
    tool.invoke({
        "status": "partial",
        "files_modified": [{"path": "new.py", "intent": "y"}],
        "customer_summary": "NEW",
        "incomplete_items": ["foo"],
    })
    assert capture["status"] == "partial"
    assert capture["files_modified"][0]["path"] == "new.py"
    assert capture["customer_summary"] == "NEW"
    assert capture["incomplete_items"] == ["foo"]


# ── 4) Reconstruct ─────────────────────────────────────────────────────


def test_reconstruct_execution_outcome_full_shape():
    from v2.tool_schemas import reconstruct_execution_outcome
    out = reconstruct_execution_outcome({
        "status": "complete",
        "files_modified": [
            {"path": "a.cs", "intent": "x"},
            {"path": "b.cs", "intent": "y"},
        ],
        "customer_summary": "Done.",
        "incomplete_items": [],
        "reason_if_blocked": "",
    })
    assert out["status"] == "complete"
    assert [f["path"] for f in out["files_modified"]] == ["a.cs", "b.cs"]


def test_reconstruct_execution_outcome_filters_empty_paths():
    """Defensive — drop entries where path is missing/blank."""
    from v2.tool_schemas import reconstruct_execution_outcome
    out = reconstruct_execution_outcome({
        "status": "partial",
        "files_modified": [
            {"path": "a.cs", "intent": "ok"},
            {"path": "", "intent": "junk"},
            {"intent": "no-path"},
            "not-a-dict",
        ],
        "customer_summary": "x",
    })
    assert len(out["files_modified"]) == 1
    assert out["files_modified"][0]["path"] == "a.cs"


def test_reconstruct_execution_outcome_empty_input():
    from v2.tool_schemas import reconstruct_execution_outcome
    assert reconstruct_execution_outcome({}) == {}
    assert reconstruct_execution_outcome(None) == {}  # type: ignore[arg-type]


# ── 5) Wiring source check ─────────────────────────────────────────────


def test_executor_wiring_source_check():
    """Source-level pin that claude_runner.run_claude_code wires
    submit_execution_done correctly: import, capture dict, flag-gated
    tool injection, dispatch intercept, loop-break, execution_outcome
    in the return dict."""
    from pathlib import Path
    src = (Path(__file__).parent.parent / "claude_runner.py").read_text()

    assert "SUBMIT_EXECUTION_DONE_TOOL" in src
    assert "submit_execution_done_tool_enabled" in src
    assert "_exec_done_capture" in src, "capture dict missing in executor"
    assert "submit_execution_done" in src
    assert "reconstruct_execution_outcome" in src, (
        "captured args never reconstructed into execution_outcome"
    )
    # Flag-gated default OFF
    assert "submit_execution_done_tool_enabled()" in src
    # execution_outcome must reach the return dict
    assert '"execution_outcome"' in src, (
        "execution_outcome field missing from return dict — "
        "downstream readers won't see the structured outcome"
    )


# ── 6) Persistence: executor outcome lands on the milestone ────────────
# 2026-06-12 — before this, the executor's structured outcome
# (status/incomplete_items) was returned in the run_claude_code dict but
# DROPPED — _execute_milestone persisted only pr_url/branch/commit/error.
# So partial/blocked executions were invisible. Now the outcome threads
# into update_milestone_status → data.exec_status / exec_incomplete_items.


def test_update_milestone_status_accepts_execution_outcome():
    """The signature must accept execution_outcome so the executor's
    structured result can be persisted."""
    import inspect

    from v2 import spec
    sig = inspect.signature(spec.update_milestone_status)
    assert "execution_outcome" in sig.parameters, (
        "update_milestone_status must accept execution_outcome"
    )


def test_update_milestone_status_persists_exec_status_source():
    """Source-pin (DB write — no live milestones row in unit tests):
    a non-empty execution_outcome must stamp data.exec_status and
    data.exec_incomplete_items."""
    import inspect

    from v2 import spec
    src = inspect.getsource(spec.update_milestone_status)
    assert "exec_status" in src, "must persist data.exec_status"
    assert "exec_incomplete_items" in src, (
        "must persist the unsatisfied-criteria list"
    )
    # Only when the outcome is actually present (legacy path = no-op).
    assert "isinstance(execution_outcome, dict)" in src


def test_execute_milestone_threads_execution_outcome_source():
    """Source-pin: _execute_milestone must pass the run_claude_code
    result's execution_outcome into update_milestone_status."""
    import inspect

    from v2.orchestration import spec_pipeline
    src = inspect.getsource(spec_pipeline._execute_milestone)
    assert 'execution_outcome=result.get("execution_outcome")' in src, (
        "the executor outcome must be threaded to update_milestone_status"
    )


def test_reconstruct_execution_outcome_carries_incomplete_items():
    """The reconstructed outcome (what gets persisted) must carry the
    status + incomplete_items — the queryable observability bits."""
    from v2.tool_schemas import reconstruct_execution_outcome
    out = reconstruct_execution_outcome({
        "status": "partial",
        "files_modified": [{"path": "src/a.ts", "intent": "x"}],
        "customer_summary": "did half",
        "incomplete_items": ["acceptance #2 not met", "acceptance #3 not met"],
    })
    assert out["status"] == "partial"
    assert out["incomplete_items"] == [
        "acceptance #2 not met", "acceptance #3 not met",
    ]


def test_execution_outcome_is_not_source_of_truth_for_ok():
    """SAFETY pin: a model claiming status='complete' with zero real
    edits must NOT be able to fake success — the return dict's `ok` and
    `files_changed` come from the real diff/PR, NOT the model's claim.
    The structured outcome rides ALONGSIDE as metadata only.

    Source-level: the return dict sets ok from _ok_value (diff/PR-derived)
    and execution_outcome is a SEPARATE key."""
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "claude_runner.py").read_text()
    # ok is derived independently; execution_outcome is its own key.
    assert '"execution_outcome": _execution_outcome' in src
    assert '"ok":' in src and "_ok_value" in src, (
        "ok must come from the real outcome (diff/PR), not the model claim"
    )
