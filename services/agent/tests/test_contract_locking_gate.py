"""Contract status-locking gate (2026-06-11).

A contract must be `status: "locked"` before the executor builds against
it — a `proposed` contract is not a stable interface, so building against
it risks the producer/consumer diverging mid-flight.

Two halves, tested here:

  1. LOCK-ON-VALIDATE (spec_generator._validate_spec_json): the LLM is
     told to emit `proposed`; once a contract passes validate_contracts +
     todo_idx range checks, the validator flips proposed→locked so the
     lifecycle the gate honors is actually real. (Without this, strict
     mode would block EVERY contract — there is no other lock step.)

  2. THE GATE (verifier.verify_contracts_locked): shadow-gated by
     contract-lock-mode. Default shadow → log + allow (day-1 rollout
     blocks nothing). Strict → a non-locked contract sets ok=False so the
     commit gate refuses. Mirrors contract-enforce-mode's rollout.
"""
from __future__ import annotations

from v2.contracts.verifier import verify_contracts_locked


def _proposed_contract() -> dict:
    return {
        "id": "c1", "type": "http_api", "status": "proposed",
        "endpoint": {"method": "GET", "path": "/v1/x"},
        "producer": {"project_id": "b", "todo_idx": 0},
        "consumers": [{"project_id": "f", "todo_idx": 1}],
    }


def test_strict_blocks_proposed(monkeypatch):
    r = verify_contracts_locked([_proposed_contract()])
    assert r.ok is False
    assert "must be 'locked'" in r.error_message


def test_strict_allows_locked(monkeypatch):
    locked = {**_proposed_contract(), "status": "locked"}
    r = verify_contracts_locked([locked])
    assert r.ok is True
    assert r.contract_ids_checked == ["c1"]


def test_empty_contracts_clean(monkeypatch):
    r = verify_contracts_locked([])
    assert r.ok is True
    assert r.verdicts == []


def test_malformed_contract_does_not_crash_gate(monkeypatch):
    # A non-dict entry must be skipped, not raise.
    r = verify_contracts_locked(["not a dict", _proposed_contract()])
    assert r.ok is False  # the real proposed contract still blocks


# ── Lock-on-validate ──────────────────────────────────────────────────
def test_validate_flips_proposed_to_locked():
    """End-to-end: feed a spec with a `proposed` contract through
    _validate_spec_json; the persisted contract must come out `locked`
    so the gate has something to honor."""
    from v2.agents.spec_generator import _validate_spec_json

    spec = {
        "intent": "Add a funnel templates endpoint and a picker UI.",
        "request_type": "work",
        "todos": [
            {"title": "Add funnel-templates endpoint",
             "description": "The API exposes a list of funnel templates.",
             "todo_type": "code_change",
             "edit_project_ids": ["proj_api"]},
            {"title": "Template picker UI",
             "description": "The funnel creation flow shows a template picker.",
             "todo_type": "code_change",
             "edit_project_ids": ["proj_panel"]},
        ],
        "contracts": [{
            "id": "funnel_templates_list",
            "type": "http_api",
            "status": "proposed",
            "endpoint": {"method": "GET", "path": "/v1/funnel-templates"},
            "producer": {"project_id": "proj_api", "todo_idx": 0},
            "consumers": [{"project_id": "proj_panel", "todo_idx": 1}],
        }],
    }
    # _validate_spec_json takes a SET of known project-id strings and
    # returns (ok, error_str), mutating `spec` in place.
    known = {"proj_api", "proj_panel"}
    ok, err = _validate_spec_json(spec, known)
    assert ok, f"valid 2-project spec was rejected: {err}"
    contracts = spec.get("contracts") or []
    assert contracts, "contracts dropped on validate"
    assert contracts[0]["status"] == "locked", (
        f"validate must lock a proposed contract, got {contracts[0]['status']!r}"
    )


def test_validate_does_not_downgrade_deprecated():
    """A deliberately non-buildable status (deprecated) must NOT be
    flipped to locked — only `proposed` gets locked."""
    from v2.agents.spec_generator import _validate_spec_json

    spec = {
        "intent": "x",
        "request_type": "work",
        "todos": [
            {"title": "a", "description": "The API does a thing.",
             "todo_type": "code_change", "edit_project_ids": ["proj_api"]},
            {"title": "b", "description": "The UI shows the thing.",
             "todo_type": "code_change", "edit_project_ids": ["proj_panel"]},
        ],
        "contracts": [{
            "id": "old_one", "type": "http_api", "status": "deprecated",
            "endpoint": {"method": "GET", "path": "/v1/old"},
            "producer": {"project_id": "proj_api", "todo_idx": 0},
            "consumers": [{"project_id": "proj_panel", "todo_idx": 1}],
        }],
    }
    known = {"proj_api", "proj_panel"}
    ok, _err = _validate_spec_json(spec, known)
    if ok:
        assert spec["contracts"][0]["status"] == "deprecated"
