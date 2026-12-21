"""Regression for the 2026-06-05 contracts-gate.

Live reproducer: 11 specs shipped to prod in the 24h after Phase 8
deployed. 5 were multi-project (Acme Magic Block, Smart
Qualification Funnel, etc.). ALL 5 shipped with `contracts=[]` —
leaving Phase 8's TS/C#/Python/Go/Java/Ruby/PHP adapters inert in
prod for the entire window. The submit_spec tool marks `contracts`
as optional, so the model silently omitted it on every multi-project
spec.

These tests lock the gate:
  1. Single-project specs SKIP the gate (no boundary to enforce).
  2. Multi-project specs with non-empty contracts SKIP (already
     compliant).
  3. Multi-project specs with empty contracts trigger the soft
     re-prompt. If the retry produces contracts → accept.
  4. If the retry STILL ships empty AND no justified reasoning →
     REJECT with `missing_contracts_multi_project`.
  5. If the retry ships empty BUT reasoning explicitly justifies
     emptiness ("no boundary", "independent", etc.) → accept.
"""

from __future__ import annotations

from v2.agents.spec_generator import (
    _multi_project_needs_contracts,
    _spec_distinct_edit_projects,
)


def _todo(pid: str, *, title: str = "do work") -> dict:
    return {"description": title, "title": title, "edit_project_ids": [pid]}


def test_distinct_edit_projects_dedupes_and_preserves_order():
    parsed = {"todos": [
        _todo("proj_a"),
        _todo("proj_b"),
        _todo("proj_a"),  # dupe
        _todo("proj_c"),
    ]}
    assert _spec_distinct_edit_projects(parsed) == ["proj_a", "proj_b", "proj_c"]


def test_distinct_edit_projects_falls_back_to_legacy_project_ids():
    """Older spec shape used `project_ids` instead of `edit_project_ids`.
    Both must be honored — same fallback rule as _todo_meta."""
    parsed = {"todos": [
        {"description": "x", "project_ids": ["proj_legacy"]},
        {"description": "y", "edit_project_ids": ["proj_new"]},
    ]}
    assert _spec_distinct_edit_projects(parsed) == ["proj_legacy", "proj_new"]


def test_distinct_edit_projects_handles_string_json():
    """edit_project_ids may arrive as a JSON string when round-tripped
    through DB or pickled. Tolerate that."""
    parsed = {"todos": [
        {"description": "x", "edit_project_ids": '["proj_a", "proj_b"]'},
    ]}
    assert _spec_distinct_edit_projects(parsed) == ["proj_a", "proj_b"]


def test_distinct_edit_projects_empty_when_no_todos():
    assert _spec_distinct_edit_projects({}) == []
    assert _spec_distinct_edit_projects({"todos": []}) == []
    assert _spec_distinct_edit_projects({"todos": [
        {"description": "research", "edit_project_ids": []},
    ]}) == []


def test_single_project_spec_does_not_need_contracts():
    """The gate is for CROSS-todo boundaries. A spec where every todo
    edits the same project has no inter-project boundary; contracts
    are not required."""
    parsed = {"todos": [
        _todo("proj_a"),
        _todo("proj_a", title="another in same project"),
    ]}
    assert _multi_project_needs_contracts(parsed) is False


def test_two_project_spec_needs_contracts():
    """The exact 2026-06-05 reproducer shape — 2+ distinct projects."""
    parsed = {"todos": [
        _todo("proj_acme_backend"),
        _todo("proj_acme_frontend"),
    ]}
    assert _multi_project_needs_contracts(parsed) is True


def test_three_project_spec_needs_contracts():
    """The Magic Block sprint shape (4 todos / 3 projects)."""
    parsed = {"todos": [
        _todo("proj_ai"),
        _todo("proj_ai"),
        _todo("proj_backend"),
        _todo("proj_main"),
    ]}
    assert _multi_project_needs_contracts(parsed) is True


def test_contracts_reprompt_lists_projects_and_todos():
    """The corrective prompt must give the model enough context to
    actually fix the omission — names the projects, lists each todo
    + its edits, and references the system-prompt rule."""
    from v2.agents.spec_generator import _contracts_reprompt
    parsed = {
        "todos": [
            {"title": "implement endpoint",
             "description": "add POST /v1/templates",
             "edit_project_ids": ["proj_backend"]},
            {"title": "wire frontend call",
             "description": "fetch /v1/templates",
             "edit_project_ids": ["proj_frontend"]},
        ],
    }
    msg = _contracts_reprompt(
        user_prompt="ORIGINAL PROMPT",
        prev_parsed=parsed,
        edit_pids=["proj_backend", "proj_frontend"],
    )
    # 1. Preserves the original prompt as preamble.
    assert msg.startswith("ORIGINAL PROMPT")
    # 2. Names BOTH affected projects.
    assert "proj_backend" in msg
    assert "proj_frontend" in msg
    # 3. Shows the todos so the model can map them to contracts.
    assert "implement endpoint" in msg
    assert "wire frontend call" in msg
    # 4. Tells the model EXACTLY which contract fields are required.
    assert "endpoint.method" in msg
    assert "endpoint.path" in msg
    assert "producer.project_id" in msg
    assert "consumers" in msg
    # 5. Provides an escape hatch with explicit reasoning requirement.
    assert '"contracts": []' in msg
    assert "reasoning" in msg


def test_contracts_gate_soft_only_no_strict_reject():
    """2026-06-06 (after spec_7b01b8d5 false-positive): the gate is
    SOFT-ONLY. Multi-project + no contracts triggers a re-prompt,
    but never a customer-facing rejection. Customers describe
    behavior; they shouldn't have to enumerate endpoints upfront."""
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1]
           / "v2/agents/spec_generator.py").read_text(encoding="utf-8")
    # SOFT re-prompt path must still exist.
    assert "_multi_project_needs_contracts(parsed)" in src
    assert "_contracts_reprompt(" in src
    assert "[spec_gen] contracts-gate triggered" in src
    # The strict reject MUST be gone — no error code, no sentinel.
    assert "missing_contracts_multi_project" not in src, (
        "strict reject path leaked back in — the spec_7b01b8d5 "
        "false-positive proved this UX is wrong. Customers must "
        "never see 'name the endpoint' for a plain feature request."
    )
    # Telemetry flag MUST be set when contracts stay missing — that's
    # how the benchmark page tracks Phase 8 uptake without blocking.
    assert 'result["contracts_missing_multi_project"] = True' in src, (
        "telemetry flag missing — contract_fire_rate metric depends "
        "on it to count multi-project specs that lacked contracts"
    )


def test_orchestrator_still_handles_legacy_error_code_for_back_compat():
    """The classifier kept the missing_contracts_multi_project mapping
    so any in-flight specs that hit the OLD strict gate (before this
    deploy lands) still get a clarification-style error message instead
    of the generic fallback. Defensive."""
    from v2.orchestration.spec_orchestrator import _classify_spec_gen_error
    assert _classify_spec_gen_error(
        "missing_contracts_multi_project"
    ) == "error_spec_needs_clarification"
