"""P1.5 of the contract-100% program (2026-07-22): the STEP C repair loop must
NOT re-execute an UNVERIFIABLE drift row.

An unverifiable route is a genuinely dynamic/computed path the extractor can't
resolve (after P1.3's constant resolver, what's left is truly dynamic).
Re-running the agent can't turn it into a literal, so re-execution burns the
full ESCALATING repair budget every pass and its conform-directive would wrongly
push the code to hardcode a path. It must stay residual (fail-closed) but never
cost a re-execution.
"""
import pytest

from v2.contracts import contract_registry as cr

_UNVER = {
    "party_key": "proj_panel::1",
    "unverifiable": True,
    "reason": "unverifiable",
    "directive": "CONFORM: use POST /account/x",  # the wrong-for-constants hint
    "treaty_endpoint": "POST /account/x",
    "contract_id": "c1",
    "emitted_endpoint": "POST /${dynamic}",
}


@pytest.mark.asyncio()
async def test_unverifiable_row_never_re_executed_but_stays_residual():
    calls = {"n": 0}

    def fake_verify(**_k):
        return {"drift": [dict(_UNVER)]}

    async def fake_reexec(**_k):
        calls["n"] += 1
        return {"AuthController.cs": "+ changed"}

    out = await cr.run_finalize_enforce_repair(
        tenant_id="t", contracts=[{"id": "c1"}],
        todo_diffs={"f": "d"}, todo_projects={},
        re_execute=fake_reexec, re_verify=fake_verify, max_attempts=3,
    )
    assert calls["n"] == 0, "an unverifiable row must NOT be re-executed"
    assert out["resolved"] is False, "it stays unresolved (fail-closed)"
    assert out["residual"] and out["residual"][0]["unverifiable"] is True
    assert out["honest_note"]  # customer gets the honest double-check note


@pytest.mark.asyncio()
async def test_a_real_drift_row_is_still_re_executed():
    # A normal (verifiable) drift row must still drive a repair pass.
    real = {"party_key": "proj_panel::1", "reason": "wrong_endpoint",
            "directive": "CONFORM", "treaty_endpoint": "POST /account/x",
            "contract_id": "c1", "emitted_endpoint": "POST /account/y"}
    calls = {"n": 0}

    def fake_verify(**_k):
        # drift on pass 1, clean after the re-execute
        return {"drift": [dict(real)]} if calls["n"] == 0 else {"drift": []}

    async def fake_reexec(**_k):
        calls["n"] += 1
        return {"AuthController.cs": "+ fixed"}

    out = await cr.run_finalize_enforce_repair(
        tenant_id="t", contracts=[{"id": "c1"}],
        todo_diffs={"f": "d"}, todo_projects={},
        re_execute=fake_reexec, re_verify=fake_verify, max_attempts=3,
    )
    assert calls["n"] == 1, "a real drift row IS re-executed"
    assert out["resolved"] is True
