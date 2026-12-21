"""Regression for 2026-05-25 incident: spec_8fed9931 / todo_4b793cd5b.

Failure mode reconstructed from CloudWatch + cost ledger:

    10:05:51.600  [atlas.telemetry] todo=4b793cd5b  rounds=16  ok=True  chars=4207
    10:05:51.600  [cancel] HALTING session state='failed'
                  (a sibling milestone failed and flipped session.state)
    10:05:52.852  [engine] CANCELLED — stopping at round 1
    10:05:52.852  [atlas.telemetry] todo=4b793cd5b  rounds=1   ok=False chars=0
                  → `_write_todo_analysis` merged empty failure over the 4207-char success
    10:05:53.854  same again — third attempt also cancel-cancels

Two bugs are pinned here:

1. `_run_one_todo_parallel_v2` snapshotted the `todo` dict BEFORE the
   retry loop. Each retry called `_run_one_todo_full_pipeline_v2` with
   the stale snapshot, so the analyzer's resume short-circuit
   (`_analyze_todo` lines 599-627) couldn't see attempt N-1's persisted
   `analysis_ok=True`. Fix: refresh `todo` from DB at the top of each
   attempt > 1.

2. `_write_todo_analysis` uses `data = COALESCE(data,'{}') || %s` —
   jsonb concat, right side wins. An empty failure record merged over
   a 4207-char success wiped the success. Fix: refuse to write
   `analysis_ok=False` + empty `analysis` when persisted state already
   has `analysis_ok=True` + >200 chars of analysis.
"""
from __future__ import annotations

import asyncio
import types

import pytest

from v2.orchestration import spec_pipeline as SP
from v2.orchestration import spec_pipeline_v2 as P


async def _async_noop(*_a, **_k):
    return None


# ──────────────────────────────────────────────────────────────────────
# Bug 1 — _run_one_todo_parallel_v2 refreshes the todo dict per attempt
# ──────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_retry_refreshes_todo_so_resume_short_circuit_works(monkeypatch):
    """Attempt 1 persists analysis_ok=True. Attempt 2 must see the
    refreshed todo (with the success cached) when it calls the pipeline
    — not the stale pre-attempt-1 snapshot."""

    todo_id = "todo_4b793cd5b"
    # `_get_todo` returns the "current DB state". Attempt 1 reads the
    # pre-analysis row; after attempt 1 fails (plan/execute), the
    # DB-side row has analysis_ok=True (set by _write_todo_analysis
    # inside `_run_one_todo_full_pipeline_v2`). Attempt 2 must pick up
    # this fresh row.
    db_rows = {
        todo_id: {
            "id": todo_id, "project_ids": ["X"], "description": "d",
            "data": {},
        },
    }

    todos_seen_by_pipeline: list[dict] = []

    def _get_todo_stub(tid):
        return dict(db_rows.get(tid) or {})

    monkeypatch.setattr(P, "_get_todo", _get_todo_stub)

    monkeypatch.setattr(P, "_safe_send", _async_noop)
    monkeypatch.setattr(P, "_short", lambda s, n=90: str(s)[:n])
    monkeypatch.setattr(P, "_resolve_spec_id_for_pool", lambda *a, **k: "spec-1")
    monkeypatch.setattr(P._ws_pool, "is_enabled", lambda: False)

    import v2.spec as VS
    monkeypatch.setattr(
        VS, "list_milestones_for_todo",
        lambda tid: [{"id": "m_" + tid, "status": "planning", "project_id": "X"}],
    )

    monkeypatch.setenv("SQ_MAX_ATTEMPTS_PER_TODO", "2")

    async def _fake_pipeline(*, todo, **_k):
        todos_seen_by_pipeline.append(dict(todo))
        # Simulate attempt 1 persisting analysis_ok=True to the DB row,
        # then returning ok=False (a sibling milestone failed in the
        # plan/execute phase).
        if len(todos_seen_by_pipeline) == 1:
            db_rows[todo_id]["data"] = {
                "analysis": "## Root cause\n" + "x" * 500,
                "analysis_ok": True,
                "analysis_model": "deepseek-v4-pro",
                "analysis_rounds": 16,
            }
        return {"todo_id": todo_id, "ok": False, "error": "plan failed",
                "milestones": []}
    monkeypatch.setattr(P, "_run_one_todo_full_pipeline_v2", _fake_pipeline)

    async def _no_reset(*a, **k):
        return None
    monkeypatch.setattr(P, "_parallel_prepare_retry", _no_reset)

    def _fake_persist(sid, v2d, session=None):
        if session is not None:
            session.setdefault("data", {})["todo_pipeline_v2"] = v2d
    monkeypatch.setattr(P, "_v2_persist", _fake_persist)

    session = {"id": "sid-1", "phone": "p", "data": {"todo_pipeline_v2": {
        "todo_ids": [todo_id], "total": 1,
        "branches_per_project": [], "last_touch_per_project": [],
        "completed_todos": [],
    }}}

    await P._run_one_todo_parallel_v2(
        session=session, spec={"id": "spec-1"}, idx=0, wa_send=_async_noop,
    )

    # Two attempts happened (max_attempts=2 + both failed).
    assert len(todos_seen_by_pipeline) == 2, (
        "expected 2 retry attempts, got "
        f"{len(todos_seen_by_pipeline)}"
    )

    # Attempt 1 — empty data (pre-analysis row).
    assert todos_seen_by_pipeline[0].get("data", {}) == {}

    # Attempt 2 — MUST see the analysis_ok=True that attempt 1 persisted.
    # Without the fix, this would still be {}.
    attempt2_data = todos_seen_by_pipeline[1].get("data", {})
    assert attempt2_data.get("analysis_ok") is True, (
        "retry used stale todo snapshot — analyzer will re-run from "
        "scratch and (under session.state='failed') overwrite cached "
        "success with empty failure. This is the 2026-05-25 bug."
    )
    assert len(attempt2_data.get("analysis", "")) > 200


# ──────────────────────────────────────────────────────────────────────
# Bug 2 — _write_todo_analysis refuses to overwrite success with empty
# ──────────────────────────────────────────────────────────────────────

class _FakeCursor:
    """Minimal cursor double — records every SQL it sees."""

    def __init__(self, select_row: dict | None = None):
        self.executed: list[tuple[str, tuple]] = []
        self._select_row = select_row

    def execute(self, sql, params=()):
        self.executed.append((sql, params))

    def fetchone(self):
        return self._select_row

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def test_write_blocks_empty_failure_over_cached_success(monkeypatch):
    """If the DB already has analysis_ok=True + a substantive analysis,
    refuse to merge an empty failure record over it.

    The exact 2026-05-25 shape: ok=False, error='Analysis produced no
    output', analysis='', model='', rounds=1."""

    cur = _FakeCursor(select_row={"ok": "true", "alen": 4207})
    monkeypatch.setattr(
        SP, "db",
        types.SimpleNamespace(get_cursor=lambda: cur),
    )

    SP._write_todo_analysis("todo_x", {
        "ok": False,
        "analysis": "",
        "error": "Analysis produced no output",
        "model": "",
        "rounds": 1,
    })

    # Only the SELECT guard query ran — no UPDATE.
    sql_kinds = [stmt.strip().split()[0].upper() for stmt, _ in cur.executed]
    assert "UPDATE" not in sql_kinds, (
        "guard failed — empty failure overwrote cached success "
        f"(SQL executed: {sql_kinds})"
    )
    assert "SELECT" in sql_kinds


def test_write_allows_empty_failure_when_no_cached_success(monkeypatch):
    """If no prior success is cached, the guard must NOT block — a
    genuine first-attempt failure has to be persisted so retry logic
    can see it."""

    cur = _FakeCursor(select_row={"ok": "false", "alen": 0})
    monkeypatch.setattr(
        SP, "db",
        types.SimpleNamespace(get_cursor=lambda: cur),
    )

    SP._write_todo_analysis("todo_x", {
        "ok": False, "analysis": "",
        "error": "Analysis produced no output",
        "model": "", "rounds": 1,
    })

    sql_kinds = [stmt.strip().split()[0].upper() for stmt, _ in cur.executed]
    assert "UPDATE" in sql_kinds, (
        "guard over-fired — a real first-attempt failure was dropped"
    )


def test_write_allows_success_to_overwrite_failure(monkeypatch):
    """The opposite direction: a fresh success replaces a stale empty
    failure. No SELECT guard query needed; the guard only kicks in for
    the empty-failure case."""

    cur = _FakeCursor(select_row=None)
    monkeypatch.setattr(
        SP, "db",
        types.SimpleNamespace(get_cursor=lambda: cur),
    )

    SP._write_todo_analysis("todo_x", {
        "ok": True,
        "analysis": "## Root cause\n" + "x" * 500,
        "error": "", "model": "claude-sonnet-4-6", "rounds": 5,
    })

    sql_kinds = [stmt.strip().split()[0].upper() for stmt, _ in cur.executed]
    assert "UPDATE" in sql_kinds


def test_write_allows_failure_with_substantive_text(monkeypatch):
    """Some failures DO carry analysis text (e.g. GATE-1 blocked has
    analysis preserved). The guard must only block when the new write
    is BOTH `ok=False` AND empty."""

    cur = _FakeCursor(select_row={"ok": "true", "alen": 4207})
    monkeypatch.setattr(
        SP, "db",
        types.SimpleNamespace(get_cursor=lambda: cur),
    )

    SP._write_todo_analysis("todo_x", {
        "ok": False,
        "analysis": "## Findings\n" + "y" * 800,
        "error": "Analysis blocked: too vague",
        "model": "claude-sonnet-4-6", "rounds": 8,
    })

    sql_kinds = [stmt.strip().split()[0].upper() for stmt, _ in cur.executed]
    assert "UPDATE" in sql_kinds, (
        "guard over-fired — a GATE-1-blocked failure has real analysis "
        "text that downstream debugging needs"
    )
