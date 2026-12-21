"""Hybrid-C stable todo_id (2026-06-11).

Kills the two fragilities the reviewer named:
  • coverage keyed on the exact todo TITLE string — one reword = reject.
  • contract producer/consumer keyed on positional todo_idx — a reorder/
    insert/drop silently repoints a contract at the wrong todo's diff,
    compounded by a 0-based(authoring)/1-based(pr_meta) idx skew.

The fix (hybrid): the model MAY emit `todo.id`; if absent/blank/colliding
the pipeline derives a unique slug — so the model can NEVER reject a spec
on the id. Contracts resolve the authoring idx → stable id once
(resolve_contract_todo_ids); the verifiers then join on the stable id,
falling back to idx only when unresolved. Coverage accepts
`addressed_by_todo_id` (preferred) with the title as fallback.
"""
from __future__ import annotations


# ── id assignment (hybrid) ────────────────────────────────────────────
def test_validate_assigns_stable_ids_hybrid():
    from v2.agents.spec_generator import _validate_spec_json
    spec = {
        "intent": "x", "request_type": "work",
        "todos": [
            {"id": "my_custom_id", "title": "A",
             "description": "The API does a thing.",
             "todo_type": "code_change", "edit_project_ids": ["p1"]},
            {"title": "Fix the leads page",
             "description": "The UI shows leads.",
             "todo_type": "code_change", "edit_project_ids": ["p1"]},
            {"title": "Fix the leads page",
             "description": "Duplicate title forces dedup.",
             "todo_type": "code_change", "edit_project_ids": ["p1"]},
        ],
    }
    _validate_spec_json(spec, {"p1"})
    ids = [t.get("id") for t in spec["todos"]]
    # model id honored, derived from title, deduped
    assert ids[0] == "my_custom_id"
    assert ids[1] == "fix_the_leads_page"
    assert ids[2] == "fix_the_leads_page_2"
    # all unique, all non-empty
    assert len(set(ids)) == 3 and all(ids)


def test_derive_todo_id_never_raises_on_garbage():
    from v2.agents.spec_generator import _derive_todo_id
    seen: set[str] = set()
    # blank id + blank title → still produces a deterministic non-empty id
    out = _derive_todo_id("", "", seen)
    assert out and out in seen
    # punctuation-only id falls back to title slug
    out2 = _derive_todo_id("!!!", "Fix Checkout!", seen)
    assert out2 == "fix_checkout"


# ── resolver: idx → stable id ──────────────────────────────────────────
def test_resolve_contract_todo_ids_stamps_parties():
    from v2.contracts.schema import (
        Contract,
        resolve_contract_todo_ids,
        validate_contracts,
    )
    contracts = [{
        "id": "c1", "endpoint": {"method": "GET", "path": "/v1/x"},
        "producer": {"project_id": "api", "todo_idx": 0},
        "consumers": [{"project_id": "ui", "todo_idx": 1}],
    }]
    out = resolve_contract_todo_ids(contracts, {0: "todo_aaa", 1: "todo_bbb"})
    assert out[0]["producer"]["todo_id"] == "todo_aaa"
    assert out[0]["consumers"][0]["todo_id"] == "todo_bbb"
    # still valid + input not mutated
    assert validate_contracts([Contract.from_dict(c) for c in out]) == []
    assert "todo_id" not in contracts[0]["producer"]


# ── verifier reorder-safety (the payoff) ──────────────────────────────
def test_commit_verifier_matches_by_stable_id_not_idx():
    """The contract producer has todo_id=todo_aaa at authoring idx 0.
    We commit that todo passing a DELIBERATELY WRONG idx (5) but the
    correct stable id — the verifier must still match it as producer.
    This is the reorder-safety guarantee: position changed, id didn't."""
    from v2.contracts.verifier import verify_todo_against_contracts
    contracts = [{
        "id": "c1", "status": "locked",
        "endpoint": {"method": "GET", "path": "/v1/x"},
        "producer": {"project_id": "api", "todo_idx": 0, "todo_id": "todo_aaa"},
        "consumers": [{"project_id": "ui", "todo_idx": 1, "todo_id": "todo_bbb"}],
    }]
    proj = {"id": "api", "settings": {"languages": ["python"]}}
    r = verify_todo_against_contracts(
        contracts=contracts, todo_idx=5, todo_id="todo_aaa",
        project=proj, diff_files={},
    )
    assert "c1" in r.contract_ids_checked, (
        "producer must match by stable id even when idx is wrong"
    )


def test_commit_verifier_idx_fallback_when_no_id():
    """Legacy/unresolved contract (no todo_id on parties) must still
    match on idx exactly as before — no regression."""
    from v2.contracts.verifier import verify_todo_against_contracts
    contracts = [{
        "id": "c1", "status": "locked",
        "endpoint": {"method": "GET", "path": "/v1/x"},
        "producer": {"project_id": "api", "todo_idx": 0},
        "consumers": [{"project_id": "ui", "todo_idx": 1}],
    }]
    proj = {"id": "api", "settings": {"languages": ["python"]}}
    # correct idx 0, no id → matches
    r = verify_todo_against_contracts(
        contracts=contracts, todo_idx=0, project=proj, diff_files={},
    )
    assert "c1" in r.contract_ids_checked


# ── coverage by stable id (typo-proof) ────────────────────────────────
def test_coverage_resolves_by_todo_id_not_title():
    """A coverage entry naming addressed_by_todo_id must resolve even
    when the title would NOT match — proving titles are no longer the
    machine key."""
    from v2.validators.spec_contract import validate_spec_contract
    spec = {
        "intent": "x",
        "todos": [
            {"id": "complete_opt_in", "title": "Totally Different Title",
             "description": "Complete the opt-in endpoint.",
             "edit_project_ids": ["p1"],
             "data": {"title": "Totally Different Title"}},
        ],
        "coverage": [
            {"component": "opt_in_endpoint", "status": "partial",
             "addressed_by_todo_id": "complete_opt_in"},
        ],
    }
    inventory = [
        {"component": "opt_in_endpoint", "status": "partial",
         "notes": "exists but incomplete"},
    ]
    violations = validate_spec_contract(
        spec_parsed=spec, inventory=inventory, affected_project_ids=["p1"],
    )
    # No INVENTORY_GAPS_PARTIALLY_COVERED violation — the id resolved
    # even though the title ("Totally Different Title") would NOT match
    # the coverage entry.
    codes = [getattr(v, "code", "") for v in (violations or [])]
    assert "INVENTORY_GAPS_PARTIALLY_COVERED" not in codes, (
        f"stable-id coverage should resolve the gap, got: {codes}"
    )
