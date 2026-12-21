"""test_cost_ledger.py — per-LLM-call Ops ledger.

Covers the 2026-05-20 founder mandate: EVERY LLM call lands in the
`costs` table and is queryable per-call via /api/admin/cost/calls.

Two behaviours under test:
  1. cost.meter.charge() persists token-call rows even when the
     computed cost rounds to 0 cents. Sub-cent calls (tiny Nova/Titan
     classification calls) and failure-telemetry rows were silently
     dropped at the `amount_cents <= 0` early-return before this fix.
  2. api.admin_costs.call_ledger() returns those rows newest-first
     with model / ts / tokens-in / tokens-out / cached flag, and
     honours the stage filter + limit/offset pagination.

DB-backed (real test Postgres). `costs.spec_id` / `tenant_id` carry
enforced FKs (migration 034), so test rows use spec_id=None and
isolate via a unique sentinel `stage` (no FK on that column).
"""
from __future__ import annotations

import os
import uuid

import pytest

pytestmark = pytest.mark.skipif(
    not os.getenv("DATABASE_URL"), reason="DATABASE_URL not set"
)

import db
from api.admin_costs import call_ledger
from cost.meter import charge

_STAGE_PREFIX = "test_cl_"


def _sentinel_stage() -> str:
    return _STAGE_PREFIX + uuid.uuid4().hex[:10]


# Schema-faithful `costs` definition (migration 031 + 046). The shared
# test DB is not always fully migrated, so we provision the table if
# absent. FK constraints (migration 034) are deliberately omitted —
# these tests leave spec_id / tenant_id NULL, and a faithful column
# set is what `charge()` + `call_ledger()` actually exercise.
_COSTS_DDL = """
    CREATE TABLE IF NOT EXISTS costs (
        id              BIGSERIAL PRIMARY KEY,
        spec_id         TEXT,
        session_id      TEXT,
        todo_id         TEXT,
        project_id      TEXT,
        tenant_id       TEXT,
        kind            TEXT NOT NULL
                          CHECK (kind IN ('tokens','preview_hours','build_minutes','smoke_runs','misc')),
        model           TEXT,
        amount_cents    INTEGER NOT NULL DEFAULT 0,
        input_tokens    INTEGER,
        output_tokens   INTEGER,
        cache_read_tokens   INTEGER,
        cache_write_tokens  INTEGER,
        ts              TIMESTAMPTZ NOT NULL DEFAULT now(),
        metadata        JSONB NOT NULL DEFAULT '{}'::jsonb,
        stage           TEXT,
        latency_ms      INTEGER
    )
"""


def _ensure_costs_table() -> None:
    """Create the `costs` table if this DB hasn't run migration 031."""
    with db.get_cursor() as cur:
        cur.execute(_COSTS_DDL)
        # A pre-existing costs table (from an earlier run) won't get new
        # columns from CREATE IF NOT EXISTS — add session_id (migration 075)
        # idempotently so the meter INSERT that now writes it doesn't fail.
        cur.execute("ALTER TABLE costs ADD COLUMN IF NOT EXISTS session_id TEXT")
        cur.execute(
            "CREATE INDEX IF NOT EXISTS ix_costs_kind ON costs(kind, ts)"
        )


def _cleanup() -> None:
    with db.get_cursor() as cur:
        cur.execute(
            "DELETE FROM costs WHERE stage LIKE %s OR metadata->>'stage' LIKE %s",
            (_STAGE_PREFIX + "%", _STAGE_PREFIX + "%"),
        )


@pytest.fixture(autouse=True)
def _cost_cleanup():
    _ensure_costs_table()
    _cleanup()
    yield
    _cleanup()


def _count_rows(stage: str) -> int:
    with db.get_cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) AS n FROM costs WHERE stage = %s", (stage,)
        )
        return int((cur.fetchone() or {}).get("n") or 0)


def _fetch_row(stage: str) -> dict:
    with db.get_cursor() as cur:
        cur.execute(
            "SELECT * FROM costs WHERE stage = %s ORDER BY ts DESC LIMIT 1",
            (stage,),
        )
        return dict(cur.fetchone() or {})


# ── meter.charge() — 0-cent persistence ─────────────────────────────


def test_sub_cent_token_call_is_persisted():
    """A tiny token call rounds to 0 cents but the row MUST persist —
    otherwise the call is invisible in the per-call ledger."""
    stage = _sentinel_stage()
    cents = charge(
        kind="tokens",
        model="amazon.nova-lite-v1:0",
        input_tokens=8,
        output_tokens=1,
        stage=stage,
    )
    assert cents == 0  # sub-cent → 0 cents charged
    assert _count_rows(stage) == 1  # ...but the row IS persisted
    row = _fetch_row(stage)
    assert row["kind"] == "tokens"
    assert row["input_tokens"] == 8
    assert row["output_tokens"] == 1


def test_failure_telemetry_row_is_persisted():
    """_log_failure writes amount_cents=0 token rows to count burned
    cycles — those must land too."""
    stage = _sentinel_stage()
    charge(
        kind="tokens",
        model="us.anthropic.claude-sonnet-4-6",
        amount_cents=0,
        stage=stage,
        metadata={"stage": stage, "outcome": "failed"},
    )
    assert _count_rows(stage) == 1


def test_zero_cent_non_token_charge_is_skipped():
    """A 0-cent misc charge has nothing to record — no row written."""
    stage = _sentinel_stage()
    cents = charge(kind="misc", amount_cents=0, stage=stage)
    assert cents == 0
    assert _count_rows(stage) == 0


def test_token_call_with_real_cost_is_persisted():
    """A large token call charges real cents and persists."""
    stage = _sentinel_stage()
    cents = charge(
        kind="tokens",
        model="us.anthropic.claude-sonnet-4-6",
        input_tokens=500_000,
        output_tokens=200_000,
        stage=stage,
    )
    assert cents > 0
    assert _count_rows(stage) == 1


# ── /api/admin/cost/calls — per-call ledger endpoint ────────────────


def test_call_ledger_returns_recent_calls():
    stage = _sentinel_stage()
    charge(
        kind="tokens", model="amazon.nova-lite-v1:0",
        input_tokens=12, output_tokens=3, stage=stage,
    )
    res = call_ledger(days=1, limit=50, stage=stage)
    assert res["count"] == 1
    call = res["calls"][0]
    assert call["model"] == "amazon.nova-lite-v1:0"
    assert call["input_tokens"] == 12
    assert call["output_tokens"] == 3
    assert call["stage"] == stage
    assert call["cached"] is False
    assert call["ts"] is not None


def test_call_ledger_marks_cached_calls():
    """cache_read_tokens > 0 ⇒ the row's `cached` flag is True."""
    stage = _sentinel_stage()
    charge(
        kind="tokens", model="us.anthropic.claude-sonnet-4-6",
        input_tokens=10_000, output_tokens=500,
        cache_read_tokens=8_000, stage=stage,
    )
    res = call_ledger(days=1, limit=50, stage=stage)
    assert res["count"] == 1
    call = res["calls"][0]
    assert call["cached"] is True
    assert call["cache_read_tokens"] == 8_000


def test_call_ledger_filters_by_stage():
    stage_a = _sentinel_stage()
    stage_b = _sentinel_stage()
    charge(kind="tokens", model="amazon.nova-lite-v1:0",
           input_tokens=5, output_tokens=1, stage=stage_a)
    charge(kind="tokens", model="amazon.nova-lite-v1:0",
           input_tokens=5, output_tokens=1, stage=stage_b)
    res = call_ledger(days=1, limit=50, stage=stage_a)
    assert res["count"] == 1
    assert res["calls"][0]["stage"] == stage_a


def test_call_ledger_pagination_has_more():
    stage = _sentinel_stage()
    for _ in range(5):
        charge(kind="tokens", model="amazon.nova-lite-v1:0",
               input_tokens=4, output_tokens=1, stage=stage)
    page1 = call_ledger(days=1, limit=2, offset=0, stage=stage)
    assert page1["count"] == 2
    assert page1["has_more"] is True
    last = call_ledger(days=1, limit=2, offset=4, stage=stage)
    assert last["count"] == 1
    assert last["has_more"] is False


def test_call_ledger_newest_first():
    """Rows come back ordered ts DESC."""
    stage = _sentinel_stage()
    for _ in range(3):
        charge(kind="tokens", model="amazon.nova-lite-v1:0",
               input_tokens=4, output_tokens=1, stage=stage)
    res = call_ledger(days=1, limit=50, stage=stage)
    ts = [c["ts"] for c in res["calls"]]
    assert ts == sorted(ts, reverse=True)
