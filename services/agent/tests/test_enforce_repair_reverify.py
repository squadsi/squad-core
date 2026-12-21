"""Risk #6 (2026-07-22): the repair is 'repaired' ONLY after AST re-verify —
the re-execute agent's success report is not proof. Evidence carries before→after."""
import importlib

import pytest

cr = importlib.import_module("v2.contracts.contract_registry")


def _drift_row(party="idx:1", cid="c1", ep=("POST", "/wrong")):
    return {"contract_id": cid, "side": "consumer", "party_key": party,
            "reason": "wrong_endpoint", "treaty_endpoint": ("POST", "/right"),
            "emitted_endpoint": ep, "directive": "conform to POST /right"}


@pytest.mark.asyncio()
async def test_repaired_only_after_verified_clean():
    # verify: drift first call, CLEAN second call (the repair actually worked).
    calls = {"n": 0}

    def _verify(**kw):
        calls["n"] += 1
        return {"checked": 1, "drift": [_drift_row()]} if calls["n"] == 1 else {"checked": 1, "drift": []}

    async def _re_execute(**kw):
        return {"idx:1": {"auth.ts": "+ fixed"}}  # agent returns a fresh diff

    out = await cr.run_finalize_enforce_repair(
        tenant_id="t", contracts=[{"id": "c1"}], todo_diffs={}, todo_projects={},
        re_execute=_re_execute, re_verify=_verify, spec_id="spec_1")
    assert out["resolved"] is True
    assert "idx:1" in out["repaired"]
    assert out["evidence"] and out["evidence"][0]["verified"] is True
    assert out["evidence"][0]["before"] == ("POST", "/wrong")


@pytest.mark.asyncio()
async def test_agent_success_but_still_drifting_is_NOT_repaired():
    # The agent returns a diff (claims success) but re-verify STILL shows drift →
    # must NOT be marked repaired; it's residual → resolved False (→ RED).
    def _verify(**kw):
        return {"checked": 1, "drift": [_drift_row()]}  # always drifting

    async def _re_execute(**kw):
        return {"idx:1": {"auth.ts": "+ agent thinks it fixed it"}}

    out = await cr.run_finalize_enforce_repair(
        tenant_id="t", contracts=[{"id": "c1"}], todo_diffs={}, todo_projects={},
        re_execute=_re_execute, re_verify=_verify, max_attempts=2, spec_id="spec_1")
    assert out["resolved"] is False
    assert out["residual"]
    assert "idx:1" not in out["repaired"]  # never verified → never "repaired"


@pytest.mark.asyncio()
async def test_no_drift_short_circuits():
    def _verify(**kw):
        return {"checked": 1, "drift": []}

    async def _re_execute(**kw):
        raise AssertionError("should not re-execute when there is no drift")

    out = await cr.run_finalize_enforce_repair(
        tenant_id="t", contracts=[{"id": "c1"}], todo_diffs={}, todo_projects={},
        re_execute=_re_execute, re_verify=_verify, spec_id="spec_1")
    assert out["resolved"] is True and out["repaired"] == []
