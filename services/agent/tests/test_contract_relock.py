"""P4: relock_contract — the changed→locked re-lock transition. Pure."""
from __future__ import annotations

from v2.contracts import schema as S
from v2.contracts.verifier import verify_contracts_locked


def test_relock_bumps_version_and_locks():
    c = {"id": "x", "type": "http_api", "status": "changed", "version": 1,
         "endpoint": {"method": "POST", "path": "/v1/x"}}
    out = S.relock_contract(c)
    assert out["status"] == "locked"
    assert out["version"] == 2
    # input not mutated
    assert c["status"] == "changed" and c["version"] == 1


def test_relock_defaults_version_when_missing():
    out = S.relock_contract({"id": "y", "status": "changed"})
    assert out["status"] == "locked" and out["version"] == 2


def test_relock_garbage_safe():
    assert S.relock_contract({})["status"] == "locked"
    assert S.relock_contract(None)["status"] == "locked"  # type: ignore[arg-type]
    assert S.relock_contract({"version": "oops"})["version"] == 2


def test_relocked_contract_passes_the_lock_gate():
    # A 'changed' contract is rejected by the lock gate in strict mode;
    # after relock it must be accepted (status locked).
    changed = {"id": "z", "type": "http_api", "status": "changed",
               "endpoint": {"method": "GET", "path": "/v1/z"},
               "producer": {"project_id": "a", "todo_idx": 0},
               "consumers": [{"project_id": "b", "todo_idx": 1}]}
    relocked = S.relock_contract(changed)
    r = verify_contracts_locked([relocked])
    # relocked is status=locked → no lifecycle failure verdict
    assert all(v.get("check") != "contract_locked" or v.get("passed")
               for v in r.verdicts)
