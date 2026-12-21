"""2026-09-28 — the parked-awaiting invariant.

Founder rule after the Acme mess: a task/spec must NOT be cancelled or failed
EXCEPT by the customer (explicit ❌) or the zombie sweep. A milestone PARKED
awaiting the customer's answer (data.awaiting_user_input) killed the spec +
orphaned the price-ids answer, so the reply spawned a fresh spec that re-discovered
onto the WRONG project (Acme/v2). These pin the four sites that enforce it.

Source-pins (the behavior is DB/async-coupled; dag_mark_todo_failed's row-skip is
tested behaviorally in test_contract_residual_holes.py)."""
from __future__ import annotations

import pathlib

_AGENT = pathlib.Path(__file__).resolve().parent.parent


def _read(rel: str) -> str:
    return (_AGENT / rel).read_text(encoding="utf-8")


def test_cascade_cancel_protects_parked_by_default():
    s = _read("v2/cancellation.py")
    assert "protect_parked: bool = True" in s
    # the SQL guard excludes an awaiting milestone when protecting
    assert "awaiting_user_input" in s and "<> 'true'" in s


def test_only_customer_and_admin_cancel_parked():
    # the customer's explicit ❌ and an operator remove pass protect_parked=False
    orch = _read("v2/orchestration/spec_orchestrator.py")
    assert 'reason="user_cancelled",' in orch and "protect_parked=False" in orch
    admin = _read("admin/commands.py")
    assert "user_removed_by_admin" in admin and "protect_parked=False" in admin


def test_dag_parallel_does_not_fail_a_parked_todo():
    s = _read("v2/orchestration/spec_pipeline_v2.py")
    # the dag_mark_todo_failed call is guarded by a parked check
    assert "if not _pp.parked_kind(todo_result):" in s


def test_finalize_skips_a_parked_spec():
    s = _read("v2/orchestration/spec_pipeline_v2.py")
    assert "finalize_skipped_parked_awaiting_customer" in s
    # it must return BEFORE writing a terminal state / the final summary
    i_guard = s.index("finalize_skipped_parked_awaiting_customer")
    i_failed = s.index('_spec_final_state = "failed"')
    assert i_guard < i_failed
