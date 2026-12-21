"""2026-09-13 (spec_b1ea9dae / spec_afeb2015 runaway): a contract repair re-run
that comes back ok=False resets the workspace to the pre-repair commit and
returns {} — the party stayed in `drift` unchanged, so STEP C re-burned the SAME
full ~40-round executor pass every remaining attempt, producing nothing each
time (`xspec_repair_rerun_not_ok_workspace_reset` every ~14 min → the
customer-visible "🔄 Revising" churn + the LLM-spend runaway).

Fix: a party whose re-execution produces NO diff is given up after ONE attempt
(residual → RED / human escalation), never re-burned. A party that DID produce a
diff but still drifts keeps its escalating retries ("spend more to converge")."""
import importlib

import pytest

cr = importlib.import_module("v2.contracts.contract_registry")


def _drift_row(party="idx:1", cid="c1", ep=("POST", "/wrong")):
    return {"contract_id": cid, "side": "consumer", "party_key": party,
            "reason": "wrong_endpoint", "treaty_endpoint": ("POST", "/right"),
            "emitted_endpoint": ep, "directive": "conform to POST /right"}


@pytest.mark.asyncio()
async def test_unproductive_party_is_reexecuted_only_once():
    # re_execute returns {} (the ok=False → workspace-reset case) and the party
    # keeps drifting. Even with a generous budget it must be re-executed EXACTLY
    # ONCE — no reburn loop.
    calls = {"n": 0}

    def _verify(**kw):
        return {"checked": 1, "drift": [_drift_row()]}  # always drifting

    async def _re_execute(**kw):
        calls["n"] += 1
        return {}  # produced nothing (ok=False → reset → empty)

    out = await cr.run_finalize_enforce_repair(
        tenant_id="t", contracts=[{"id": "c1"}], todo_diffs={}, todo_projects={},
        re_execute=_re_execute, re_verify=_verify, max_attempts=5, spec_id="spec_1")

    assert calls["n"] == 1, f"unproductive party re-burned {calls['n']}x (expected 1)"
    assert out["resolved"] is False
    assert out["residual"]                    # stays residual → RED (fail-closed)
    assert "idx:1" not in out["repaired"]


@pytest.mark.asyncio()
async def test_none_return_is_also_given_up_once():
    # An exception inside re_execute surfaces as new_diffs=None → also unproductive.
    calls = {"n": 0}

    def _verify(**kw):
        return {"checked": 1, "drift": [_drift_row()]}

    async def _re_execute(**kw):
        calls["n"] += 1
        return None

    out = await cr.run_finalize_enforce_repair(
        tenant_id="t", contracts=[{"id": "c1"}], todo_diffs={}, todo_projects={},
        re_execute=_re_execute, re_verify=_verify, max_attempts=4, spec_id="spec_1")

    assert calls["n"] == 1
    assert out["resolved"] is False


@pytest.mark.asyncio()
async def test_productive_but_drifting_party_still_gets_escalating_retries():
    # A party that PRODUCES a diff but still drifts is genuinely making progress —
    # it must keep its escalating retries up to max_attempts (NOT be given up).
    calls = {"n": 0}

    def _verify(**kw):
        return {"checked": 1, "drift": [_drift_row()]}  # still drifting each pass

    async def _re_execute(**kw):
        calls["n"] += 1
        return {"idx:1": {"auth.ts": f"+ attempt {calls['n']}"}}  # real fresh diff

    out = await cr.run_finalize_enforce_repair(
        tenant_id="t", contracts=[{"id": "c1"}], todo_diffs={}, todo_projects={},
        re_execute=_re_execute, re_verify=_verify, max_attempts=2, spec_id="spec_1")

    assert calls["n"] == 2, f"productive party retried {calls['n']}x (expected max_attempts=2)"
    assert out["resolved"] is False


@pytest.mark.asyncio()
async def test_unproductive_party_does_not_starve_a_productive_sibling():
    # Two drifted parties: A is unproductive (given up after 1), B produces a diff
    # and gets repaired on pass 2. A being given up must not stop B's repair.
    state = {"pass": 0}

    def _verify(**kw):
        state["pass"] += 1
        if state["pass"] == 1:
            return {"checked": 2, "drift": [_drift_row("idx:1"), _drift_row("idx:2")]}
        # after pass-1 re-exec: B (idx:2) conformed, A (idx:1) still drifts
        return {"checked": 2, "drift": [_drift_row("idx:1")]}

    a_calls = {"n": 0}
    b_calls = {"n": 0}

    async def _re_execute(*, party_key, **kw):
        if party_key == "idx:1":
            a_calls["n"] += 1
            return {}                      # A never produces anything
        b_calls["n"] += 1
        return {"idx:2": {"routes.py": "+ built"}}  # B fixes it

    out = await cr.run_finalize_enforce_repair(
        tenant_id="t", contracts=[{"id": "c1"}], todo_diffs={}, todo_projects={},
        re_execute=_re_execute, re_verify=_verify, max_attempts=5, spec_id="spec_1")

    assert a_calls["n"] == 1                # A given up after one unproductive shot
    assert b_calls["n"] == 1               # B repaired on its first productive pass
    assert "idx:2" in out["repaired"]
    assert out["resolved"] is False        # A still residual → RED
    assert any(d.get("party_key") == "idx:1" for d in out["residual"])
