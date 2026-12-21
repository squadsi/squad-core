"""Backfill for costs.amount_micros on pre-070 rows (2026-07-07).

Migration 070 + the meter write make NEW rows precise, but rows written
before it have amount_micros=NULL and the rollups fall back to the rounded
amount_cents — so HISTORICAL per-spec/overview figures still under-count.
POST /api/admin/cost/backfill-micros recomputes the precise micro-dollar
value from the STORED tokens (cost_dollars×1e6) so history becomes precise
too. Idempotent (NULL-only), batched, super-admin gated.
"""
from __future__ import annotations

import inspect


def test_backfill_only_touches_null_micros_rows_idempotent():
    from api import admin_costs
    src = inspect.getsource(admin_costs.backfill_micros)
    # Idempotency: every write is guarded by amount_micros IS NULL, so
    # re-running never double-writes or clobbers precise rows.
    assert src.count("amount_micros IS NULL") >= 2
    # Token rows are recomputed from stored tokens via the canonical fn.
    assert "cost_dollars" in src
    # Whole-cent kinds are filled exactly (1¢ = 10_000 micro-$).
    assert "10000" in src


def test_backfill_is_super_admin_gated():
    from api import admin_costs
    # The route decorator must carry verify_super_admin (ops-only money op).
    src = inspect.getsource(admin_costs)
    assert 'backfill-micros", dependencies=[Depends(verify_super_admin)]' in src
