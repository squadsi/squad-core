"""Phase 1 tests for spec_gen contract emission + validation.

These tests verify:
  1. SUBMIT_SPEC_TOOL schema declares `contracts` and `dag` fields.
  2. _validate_spec_json accepts valid contracts + dag.
  3. _validate_spec_json rejects invalid contracts with precise messages.
  4. Cross-check: contracts referencing out-of-range todo indices rejected.
  5. Cycle detection at spec validation time (not just resolver time).
  6. Implicit-contract fallback: when a spec spans multiple projects with
     no contracts, the spec is annotated for serial execution.
  7. Source-level pin: the system prompt contains the holy-book section.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from v2.agents.spec_generator import _SYSTEM_PROMPT, _validate_spec_json
from v2.tool_schemas import SUBMIT_SPEC_TOOL

# ─────────────────────────────────────────────────────────────────────
# 1. submit_spec tool schema declares contracts + dag
# ─────────────────────────────────────────────────────────────────────

def test_submit_spec_tool_has_contracts_field():
    props = SUBMIT_SPEC_TOOL["function"]["parameters"]["properties"]
    assert "contracts" in props, (
        "SUBMIT_SPEC_TOOL is missing the `contracts` field — model has no "
        "structured way to emit cross-todo contracts."
    )
    contracts_schema = props["contracts"]
    assert contracts_schema["type"] == "array"
    item = contracts_schema["items"]
    assert item["type"] == "object"
    # Required fields locked
    assert set(item["required"]) == {"id", "endpoint", "producer", "consumers"}
    # Endpoint shape: method enum, path string
    endpoint = item["properties"]["endpoint"]
    assert endpoint["required"] == ["method", "path"]
    assert "POST" in endpoint["properties"]["method"]["enum"]
    assert "GET" in endpoint["properties"]["method"]["enum"]


def test_submit_spec_tool_has_dag_field():
    props = SUBMIT_SPEC_TOOL["function"]["parameters"]["properties"]
    assert "dag" in props, "SUBMIT_SPEC_TOOL is missing the `dag` field."
    dag_schema = props["dag"]
    assert dag_schema["type"] == "array"
    assert dag_schema["items"]["required"] == ["prerequisite", "dependent"]


# ─────────────────────────────────────────────────────────────────────
# 2. _validate_spec_json accepts valid contracts + dag
# ─────────────────────────────────────────────────────────────────────

def _base_spec() -> dict:
    """Canonical 2-project spec with one cross-todo contract."""
    return {
        "intent": "Add Smart Qualification Funnel template",
        "scope_hint": "multi_project",
        "request_type": "work",
        "projects": {
            "proj_backend": {
                "role": "edit", "why": "add endpoint",
                "expected_change": "add MagicTemplate insert",
                "reference_value": "",
            },
            "proj_frontend": {
                "role": "edit", "why": "call endpoint",
                "expected_change": "consume new template",
                "reference_value": "",
            },
        },
        "todos": [
            {
                "title": "Backend: add template",
                "description": "Add new MagicTemplate row + endpoint.",
                "edit_project_ids": ["proj_backend"],
                "todo_type": "code_change",
            },
            {
                "title": "Frontend: call the new endpoint",
                "description": "Wire UI to POST the new template.",
                "edit_project_ids": ["proj_frontend"],
                "todo_type": "code_change",
            },
        ],
        "contracts": [{
            "id": "smart_qual_template_create",
            "transport": "http",
            "endpoint": {"method": "POST", "path": "/v1/magic-templates"},
            "request_body": {
                "type": "object",
                "required": ["name", "type"],
                "properties": {
                    "name": {"type": "string"},
                    "type": {"type": "string", "enum": ["funnel"]},
                },
            },
            "response_status": 201,
            "response_body": {
                "type": "object",
                "required": ["id"],
                "properties": {"id": {"type": "string", "format": "uuid"}},
            },
            "producer": {"project_id": "proj_backend", "todo_idx": 0},
            "consumers": [
                {"project_id": "proj_frontend", "todo_idx": 1},
            ],
        }],
        "dag": [],
    }


def test_validate_spec_accepts_valid_contract():
    spec = _base_spec()
    ok, reason = _validate_spec_json(spec, {"proj_backend", "proj_frontend"})
    assert ok, f"valid contract was rejected: {reason}"
    # Validator persists empty arrays — downstream readers don't have
    # to treat "missing" vs "empty" differently.
    assert spec["contracts"]  # preserved
    assert spec["dag"] == []  # persisted as empty list


def test_validate_spec_rejects_multi_project_empty_contracts():
    """2026-06-06: validator REJECTS empty contracts on multi-project
    specs. Phase 8's whole point is to catch cross-project drift —
    accepting empty contracts on multi-project work left Phase 8 inert
    in prod (0/5 multi-project specs had contracts in the 2026-06-04
    audit). The chain walker treats this rejection as recoverable
    and walks to the next planning model."""
    spec = _base_spec()
    spec["contracts"] = []
    ok, reason = _validate_spec_json(spec, {"proj_backend", "proj_frontend"})
    assert not ok, "multi-project + empty contracts MUST be rejected"
    assert "multi_project_requires_contracts" in reason


def test_validate_spec_accepts_single_project_empty_contracts():
    """Single-project spec with no contracts is the common case — no
    cross-todo HTTP boundary to enforce."""
    spec = _base_spec()
    # Collapse to single-project shape.
    spec["todos"] = [spec["todos"][0]]
    spec["contracts"] = []
    ok, reason = _validate_spec_json(spec, {"proj_backend"})
    assert ok, reason
    assert spec["contracts"] == []
    assert spec["dag"] == []


def test_validate_spec_rejects_multi_project_missing_contracts_field():
    """Same as the empty-contracts case — missing field is equivalent
    to empty after the validator's back-fill, and multi-project work
    requires contracts to be populated."""
    spec = _base_spec()
    del spec["contracts"]
    del spec["dag"]
    ok, reason = _validate_spec_json(spec, {"proj_backend", "proj_frontend"})
    assert not ok
    assert "multi_project_requires_contracts" in reason


# ─────────────────────────────────────────────────────────────────────
# 3. Rejection on invalid contracts (precise messages)
# ─────────────────────────────────────────────────────────────────────

def test_validate_spec_rejects_bad_contract_path():
    # Re-pinned 2026-09-06 (audit item: lock-on-validate canonicalization,
    # PR #461). A `:id` param is a shape every atlas extractor already folds;
    # rejecting it bounced whole specs to the next planning model. Spec-gen now
    # PRE-NORMALIZES `:id` → `{id}` (v2/contracts/canon.py) before
    # schema._PATH_RE runs, so this shape is accepted and persisted canonical.
    # A path that is genuinely malformed (wildcard) is still rejected.
    spec = _base_spec()
    spec["contracts"][0]["endpoint"]["path"] = "/v1/users/:id"  # colon syntax
    ok, reason = _validate_spec_json(spec, {"proj_backend", "proj_frontend"})
    assert ok, reason
    assert spec["contracts"][0]["endpoint"]["path"] == "/v1/users/{id}"
    spec = _base_spec()
    spec["contracts"][0]["endpoint"]["path"] = "/v1/users/*"  # wildcard stays invalid
    ok, reason = _validate_spec_json(spec, {"proj_backend", "proj_frontend"})
    assert not ok
    assert "path" in reason and "*" in reason


def test_validate_spec_rejects_missing_producer():
    spec = _base_spec()
    spec["contracts"][0]["producer"] = None
    ok, reason = _validate_spec_json(spec, {"proj_backend", "proj_frontend"})
    assert not ok
    assert "producer" in reason


def test_validate_spec_rejects_self_consume():
    spec = _base_spec()
    party = {"project_id": "proj_backend", "todo_idx": 0}
    spec["contracts"][0]["producer"] = party
    spec["contracts"][0]["consumers"] = [party]
    ok, reason = _validate_spec_json(spec, {"proj_backend", "proj_frontend"})
    assert not ok
    assert "self-consume" in reason


def test_validate_spec_rejects_contract_with_non_list():
    spec = _base_spec()
    spec["contracts"] = "not a list"
    ok, reason = _validate_spec_json(spec, {"proj_backend", "proj_frontend"})
    assert not ok
    assert "contracts must be a list" in reason


def test_validate_spec_rejects_dag_with_non_list():
    spec = _base_spec()
    spec["dag"] = {"oops": "dict"}
    ok, reason = _validate_spec_json(spec, {"proj_backend", "proj_frontend"})
    assert not ok
    assert "dag must be a list" in reason


# ─────────────────────────────────────────────────────────────────────
# 4. Cross-check: out-of-range todo_idx caught at spec layer
# ─────────────────────────────────────────────────────────────────────

def test_validate_spec_rejects_producer_idx_out_of_range():
    spec = _base_spec()
    spec["contracts"][0]["producer"]["todo_idx"] = 99
    ok, reason = _validate_spec_json(spec, {"proj_backend", "proj_frontend"})
    assert not ok
    assert "producer.todo_idx=99 out of range" in reason


def test_validate_spec_rejects_consumer_idx_out_of_range():
    spec = _base_spec()
    spec["contracts"][0]["consumers"][0]["todo_idx"] = 99
    ok, reason = _validate_spec_json(spec, {"proj_backend", "proj_frontend"})
    assert not ok
    assert "consumers[0].todo_idx=99 out of range" in reason


def test_validate_spec_rejects_dag_idx_out_of_range():
    spec = _base_spec()
    spec["dag"] = [{"prerequisite": 0, "dependent": 99, "reason": "oops"}]
    ok, reason = _validate_spec_json(spec, {"proj_backend", "proj_frontend"})
    assert not ok
    assert "out of range" in reason


# ─────────────────────────────────────────────────────────────────────
# 5. Cycle detection
# ─────────────────────────────────────────────────────────────────────

def test_validate_spec_rejects_cycle_through_contracts():
    spec = _base_spec()
    # Add a second contract going BACK from frontend to backend → cycle.
    spec["contracts"].append({
        "id": "frontend_pings_backend",
        "transport": "http",
        "endpoint": {"method": "GET", "path": "/v1/health"},
        "producer": {"project_id": "proj_frontend", "todo_idx": 1},
        "consumers": [{"project_id": "proj_backend", "todo_idx": 0}],
    })
    ok, reason = _validate_spec_json(spec, {"proj_backend", "proj_frontend"})
    assert not ok
    assert "cycle" in reason.lower()


# ─────────────────────────────────────────────────────────────────────
# 6. Implicit-contract fallback (runs in spec_gen.generate, not validator)
# ─────────────────────────────────────────────────────────────────────

def test_implicit_contract_fallback_replaced_by_hard_validate():
    """2026-06-06: the `contracts_inferred="forced_serial"` annotation
    was a stopgap before Phase 8 was wired. With the hard validate +
    chain walk + boundaries hint shipped together, multi-project specs
    are EXPECTED to ship with real contracts. Empty contracts on a
    multi-project spec now reject at the validator (chain walks to a
    stronger model). No more silent fallback annotation.

    This test pins the new contract: validator rejects empty
    contracts on multi-project, instead of accepting + annotating.
    """
    spec = _base_spec()
    spec["contracts"] = []
    spec["dag"] = []
    edit_pids: set[str] = set()
    for t in spec["todos"]:
        for pid in (t.get("edit_project_ids") or []):
            edit_pids.add(pid)
    assert len(edit_pids) >= 2, "fixture needs 2+ edit-projects for this test"

    ok, reason = _validate_spec_json(
        spec, {"proj_backend", "proj_frontend"},
    )
    assert not ok, "multi-project + empty contracts must REJECT now"
    assert "multi_project_requires_contracts" in reason


def test_implicit_contract_fallback_does_not_fire_for_single_project():
    """Single-project spec must NOT get the forced_serial annotation
    (it has nothing to serialize across)."""
    spec = _base_spec()
    # Drop the second todo so both edit_project_ids are proj_backend.
    spec["todos"] = [spec["todos"][0]]
    # Remove the now-orphaned frontend project + the no-longer-applicable
    # contract.
    del spec["projects"]["proj_frontend"]
    spec["contracts"] = []
    spec["dag"] = []

    # Capture edit_project_ids BEFORE the validator transforms them.
    edit_pids: set[str] = set()
    for t in spec["todos"]:
        for pid in (t.get("edit_project_ids") or []):
            edit_pids.add(pid)
    assert len(edit_pids) == 1

    ok, _ = _validate_spec_json(spec, {"proj_backend", "proj_frontend"})
    assert ok

    # The fallback in generate() guards on len >= 2 — would NOT fire.
    assert spec.get("contracts_inferred") is None, (
        "single-project spec should not be marked forced_serial"
    )


# ─────────────────────────────────────────────────────────────────────
# 7. Source-level pin: holy-book section present
# ─────────────────────────────────────────────────────────────────────

def test_system_prompt_contains_holy_book_section():
    """The model must see the contract holy book in its system prompt.

    2026-06-11 (contract v2): Section 5 was rewritten to the 16-section
    spec. The wording pins moved from "MUST emit" to explicit
    when-required / when-NOT headings, but the requirement that BOTH
    halves of the rule appear is unchanged."""
    assert "Cross-Todo Contracts" in _SYSTEM_PROMPT, (
        "system prompt is missing the cross-todo contracts section — "
        "the model has no rule telling it WHEN to emit a contract."
    )
    # When-to-emit half.
    assert "When a contract is REQUIRED" in _SYSTEM_PROMPT, (
        "the 'when a contract is required' rule is missing"
    )
    # When-NOT-to-emit half.
    assert "When NOT to emit" in _SYSTEM_PROMPT, (
        "the 'when not to emit a contract' rule is missing — both halves "
        "must be present so the model doesn't over- or under-emit"
    )


def test_system_prompt_lists_jsonshape_rules():
    """The JsonShape rules must be in the prompt so the model knows
    which types it can use. 2026-06-10: the prompt was rewritten — the
    type list is now `type ∈ {object, array, ...}` and `type=any` is
    still called out as the escape hatch."""
    text = _SYSTEM_PROMPT
    assert "JsonShape" in text, "JsonShape rules section dropped"
    # The type vocabulary must be enumerated (new compact form).
    assert "object" in text and "array" in text and "any" in text
    assert "type=any" in text, (
        "the `type=any` escape-hatch rule must remain — it's the only "
        "way to disable shape verification for unknown bodies"
    )


def test_system_prompt_lists_explicit_dag_section():
    """The escape-hatch DAG section must exist alongside the contracts
    section so the model knows when to use one vs the other.
    2026-06-10: renamed to 'DAG escape hatch'."""
    assert (
        "DAG escape hatch" in _SYSTEM_PROMPT
        or "Explicit DAG" in _SYSTEM_PROMPT
        or "explicit dag" in _SYSTEM_PROMPT.lower()
    )


# ─────────────────────────────────────────────────────────────────────
# 8. Wire-format round-trip stays clean
# ─────────────────────────────────────────────────────────────────────

def test_contracts_persist_as_plain_dicts():
    """After validation, contracts must still be JSON-serializable dicts
    (the spec ships to the DB as JSONB; no dataclass shenanigans)."""
    import json as _json
    spec = _base_spec()
    ok, _ = _validate_spec_json(spec, {"proj_backend", "proj_frontend"})
    assert ok
    # Should serialize without dataclass tricks
    s = _json.dumps(spec)
    assert "smart_qual_template_create" in s


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
