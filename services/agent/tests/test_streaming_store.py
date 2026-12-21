"""Customer streaming store (P1 step 2) — pure helpers + atomicity/tenant pins.

The DB round-trip is exercised in integration/CI (needs Postgres). Here we
pin: the row→event mapping (dict + tuple cursors), the ATOMIC seq pattern in
the migration + store (an in-memory/`MAX()+1` counter would race parallel
todos), and that reads are tenant-scoped (no cross-tenant leak).
"""
from __future__ import annotations

import inspect
import pathlib

from v2.streaming import store
from v2.streaming.curate import CustomerEvent


# ── pure helpers (no DB) ───────────────────────────────────────────────
def test_cell_reads_dict_and_tuple():
    assert store._cell({"seq": 7}, "seq", 0) == 7
    assert store._cell((7, "building"), "seq", 0) == 7
    assert store._cell({"pct": None}, "pct", 4) is None


def test_row_to_event_tuple():
    # (seq, phase, label, level, pct, step_i, step_n, at)
    row = (3, "building", "Building the gate", "milestone", 50, 2, 5, "2026-06-28T12:00:00Z")
    ev = store._row_to_event("S-X", row)
    assert isinstance(ev, CustomerEvent)
    assert ev.seq == 3 and ev.phase == "building" and ev.step == {"i": 2, "n": 5}
    assert ev.pct == 50 and ev.spec_ref == "S-X"


def test_row_to_event_no_step():
    row = {"seq": 1, "phase": "done", "label": "Done", "level": "milestone",
           "pct": None, "step_i": None, "step_n": None, "at": "t"}
    ev = store._row_to_event("S-X", row)
    assert ev.step is None and ev.phase == "done"


# ── atomicity pin (the seq must not race parallel todos) ───────────────
def test_seq_allocation_is_atomic_upsert():
    src = inspect.getsource(store._alloc_seq)
    assert "ON CONFLICT" in src and "next_seq = spec_stream_state.next_seq + 1" in src
    assert "RETURNING next_seq" in src
    # NOT a race-prone MAX()+1
    assert "MAX(" not in src.upper()


def test_migration_064_creates_tables_with_unique_seq():
    mig = pathlib.Path(__file__).resolve().parents[1] / "alembic/versions/064_customer_events.py"
    txt = mig.read_text()
    assert 'revision = "064"' in txt and 'down_revision = "063"' in txt
    assert "customer_events" in txt and "spec_stream_state" in txt
    assert "UNIQUE (spec_ref, seq)" in txt          # dedup + atomic insert safety
    assert "next_seq" in txt and "tenant_id" in txt


# ── tenant-scoping pin (no cross-tenant read) ──────────────────────────
def test_reads_are_tenant_scoped():
    for fn in (store.events_since, store.latest):
        src = inspect.getsource(fn)
        assert "tenant_id = %s" in src, f"{fn.__name__} must filter by tenant_id"


def test_persistence_never_raises_into_caller():
    # bad inputs return None, never raise (no DB touched on the guard path)
    assert store.persist_event("", "S-X", None) is None
    assert store.persist_event("t", "", None) is None
    assert store.events_since("", "") == []
    assert store.latest("", "") is None
