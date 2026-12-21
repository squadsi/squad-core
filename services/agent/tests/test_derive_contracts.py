"""Contract derivation FLOOR (2026-06-13).

The spec-generator model emitted 0 contracts in 201 prod specs despite
59% being multi-project. `v2/contracts/derive.py` synthesizes a
deterministic `shared_dto` floor from cross-project depends_on_todos
edges so the verifier always has cross-project linkages to check.

The load-bearing invariant: a derived contract can NEVER cause a false
block, because it is `shared_dto` (no endpoint) and the finalize
verifier skips non-HTTP types. These tests pin both the derivation
logic and that invariant end-to-end against the REAL verifier.
"""
from __future__ import annotations

import inspect

from v2.contracts.derive import derive_contracts, merge_derived_contracts
from v2.contracts.schema import (
    _HTTP_TYPES,
    Contract,
    validate_contract,
)
from v2.contracts.verifier import verify_spec_finalize


# ── derivation logic ───────────────────────────────────────────────────
def test_cross_project_depends_on_yields_shared_dto_link():
    """A consumer todo that depends_on a producer todo in a DIFFERENT
    project produces one derived shared_dto contract linking them."""
    todos = [
        {"title": "Add /api/forms endpoint", "edit_project_ids": ["proj_api"],
         "depends_on_todos": []},
        {"title": "Wire forms UI", "edit_project_ids": ["proj_ui"],
         "depends_on_todos": ["Add /api/forms endpoint"]},
    ]
    derived = derive_contracts(todos)
    assert len(derived) == 1
    c = derived[0]
    assert c["type"] == "shared_dto"
    assert c["producer"]["todo_idx"] == 0
    assert c["producer"]["project_id"] == "proj_api"
    assert c["consumers"][0]["todo_idx"] == 1
    assert c["consumers"][0]["project_id"] == "proj_ui"
    assert c["_derived"] is True


def test_same_project_dependency_derives_nothing():
    """Two todos in the SAME project need no contract — same-project
    serialization already orders them; the verifier only cares about
    cross-project drift."""
    todos = [
        {"title": "A", "edit_project_ids": ["proj_api"], "depends_on_todos": []},
        {"title": "B", "edit_project_ids": ["proj_api"], "depends_on_todos": ["A"]},
    ]
    assert derive_contracts(todos) == []


def test_no_dependency_derives_nothing():
    """No depends_on_todos edges at all → derive nothing (never guess)."""
    todos = [
        {"title": "A", "edit_project_ids": ["proj_api"], "depends_on_todos": []},
        {"title": "B", "edit_project_ids": ["proj_ui"], "depends_on_todos": []},
    ]
    assert derive_contracts(todos) == []


def test_single_todo_derives_nothing():
    assert derive_contracts([{"title": "A", "edit_project_ids": ["p"]}]) == []
    assert derive_contracts([]) == []


def test_unknown_dependency_title_is_ignored():
    """depends_on_todos referencing a title that doesn't exist must not
    crash and must derive nothing for that dangling edge."""
    todos = [
        {"title": "A", "edit_project_ids": ["proj_api"], "depends_on_todos": []},
        {"title": "B", "edit_project_ids": ["proj_ui"],
         "depends_on_todos": ["Does Not Exist"]},
    ]
    assert derive_contracts(todos) == []


def test_legacy_project_ids_fallback():
    """edit_project_ids missing → fall back to project_ids (the legacy
    field the multi-project hard-check also reads)."""
    todos = [
        {"title": "A", "project_ids": ["proj_api"], "depends_on_todos": []},
        {"title": "B", "project_ids": ["proj_ui"], "depends_on_todos": ["A"]},
    ]
    derived = derive_contracts(todos)
    assert len(derived) == 1
    assert derived[0]["producer"]["project_id"] == "proj_api"


def test_derived_contract_passes_validation():
    """Every derived dict must pass validate_contract (else spec-gen
    would reject the whole spec). shared_dto is endpoint-exempt."""
    todos = [
        {"title": "A", "edit_project_ids": ["proj_api"], "depends_on_todos": []},
        {"title": "B", "edit_project_ids": ["proj_ui"], "depends_on_todos": ["A"]},
    ]
    derived = derive_contracts(todos)
    assert derived
    for d in derived:
        d2 = {k: v for k, v in d.items() if k != "_derived"}
        errors = validate_contract(Contract.from_dict(d2))
        assert errors == [], f"derived contract failed validation: {errors}"


# ── merge / dedup ──────────────────────────────────────────────────────
def test_model_contract_wins_dedup():
    """If the model already emitted an http_api contract for the same
    (producer_idx, consumer_idx), the derived shared_dto is NOT added —
    the model's richer contract wins."""
    model = [{
        "id": "create_form", "type": "http_api", "status": "proposed",
        "endpoint": {"method": "POST", "path": "/api/forms"},
        "producer": {"project_id": "proj_api", "todo_idx": 0},
        "consumers": [{"project_id": "proj_ui", "todo_idx": 1}],
    }]
    derived = [{
        "id": "derived_link_0_1", "type": "shared_dto",
        "producer": {"project_id": "proj_api", "todo_idx": 0},
        "consumers": [{"project_id": "proj_ui", "todo_idx": 1}],
    }]
    merged = merge_derived_contracts(model, derived)
    assert len(merged) == 1
    assert merged[0]["id"] == "create_form"


def test_derived_added_for_uncovered_pair():
    """A derived link for a pair the model didn't cover IS added."""
    model = [{
        "id": "create_form", "type": "http_api",
        "endpoint": {"method": "POST", "path": "/api/forms"},
        "producer": {"project_id": "proj_api", "todo_idx": 0},
        "consumers": [{"project_id": "proj_ui", "todo_idx": 1}],
    }]
    derived = [{
        "id": "derived_link_2_3", "type": "shared_dto",
        "producer": {"project_id": "proj_x", "todo_idx": 2},
        "consumers": [{"project_id": "proj_y", "todo_idx": 3}],
    }]
    merged = merge_derived_contracts(model, derived)
    assert len(merged) == 2
    ids = {c["id"] for c in merged}
    assert ids == {"create_form", "derived_link_2_3"}


def test_merge_with_no_model_contracts():
    derived = [{
        "id": "derived_link_0_1", "type": "shared_dto",
        "producer": {"project_id": "proj_api", "todo_idx": 0},
        "consumers": [{"project_id": "proj_ui", "todo_idx": 1}],
    }]
    assert merge_derived_contracts(None, derived) == derived
    assert merge_derived_contracts([], derived) == derived


# ── THE anti-hallucination invariant (end-to-end, real verifier) ───────
def test_derived_shared_dto_never_flags_url_divergence(monkeypatch):
    """The load-bearing safety property: a derived shared_dto contract,
    fed to the REAL verifier with producer/consumer diffs that register
    DIFFERENT urls, must NOT produce a divergence verdict — because the
    verifier skips non-HTTP types. If this ever fails, the floor could
    block real specs on hallucinated boundaries."""
    derived = [{
        "id": "derived_link_0_1", "type": "shared_dto", "status": "locked",
        "producer": {"project_id": "proj_api", "todo_idx": 0},
        "consumers": [{"project_id": "proj_ui", "todo_idx": 1}],
    }]
    # Both diffs register GET endpoints at DIFFERENT paths — would be a
    # divergence IF the verifier treated this as http_api (it defaults
    # shared_dto's endpoint to GET /). It must skip it entirely.
    todo_diffs = {
        0: {"api.py": "+@app.get(\"/api/alpha\")\n+def a(): ...\n"},
        1: {"client.py": "+requests.get(\"/api/beta\")\n"},
    }
    todo_projects = {
        0: {"id": "proj_api", "settings": {"languages": ["python"]}},
        1: {"id": "proj_ui", "settings": {"languages": ["python"]}},
    }
    result = verify_spec_finalize(
        contracts=derived, todo_diffs=todo_diffs, todo_projects=todo_projects,
    )
    assert result.ok is True
    assert not [v for v in result.verdicts if not v.get("passed")], (
        "a shared_dto contract must NEVER produce a divergence verdict"
    )
    # And it must NOT even be in contract_ids_checked (skipped before the
    # endpoint comparison).
    assert "derived_link_0_1" not in result.contract_ids_checked


def test_http_contract_still_checked_after_skip_guard(monkeypatch):
    """Sanity: the skip guard for non-HTTP types must NOT suppress real
    http_api verification (the guard is type-scoped, not a kill switch)."""
    contracts = [{
        "id": "create_form", "type": "http_api", "status": "locked",
        "endpoint": {"method": "POST", "path": "/api/forms"},
        "producer": {"project_id": "proj_api", "todo_idx": 0},
        "consumers": [{"project_id": "proj_ui", "todo_idx": 1}],
    }]
    todo_diffs = {
        0: {"api.py": "+@app.post(\"/api/forms\")\n+def c(): ...\n"},
        1: {"client.py": "+requests.post(\"/api/form\")\n"},  # divergent
    }
    todo_projects = {
        0: {"id": "proj_api", "settings": {"languages": ["python"]}},
        1: {"id": "proj_ui", "settings": {"languages": ["python"]}},
    }
    result = verify_spec_finalize(
        contracts=contracts, todo_diffs=todo_diffs, todo_projects=todo_projects,
    )
    assert "create_form" in result.contract_ids_checked
    assert [v for v in result.verdicts if not v.get("passed")], (
        "a real http_api divergence must still be caught"
    )


# ── source-pins ────────────────────────────────────────────────────────
def test_verifier_skips_non_http_types_source_pin():
    """Pin the skip guard so a refactor can't silently let non-HTTP
    contracts reach the endpoint comparison (immune to import order)."""
    from v2.contracts import verifier
    src = inspect.getsource(verifier.verify_spec_finalize)
    assert "contract.type not in _HTTP_TYPES" in src


def test_shared_dto_is_not_an_http_type():
    """The whole design rests on shared_dto being endpoint-exempt."""
    assert "shared_dto" not in _HTTP_TYPES
    assert "http_api" in _HTTP_TYPES
