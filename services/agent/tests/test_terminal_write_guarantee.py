"""test_terminal_write_guarantee — 2026-07-10 (zero-zombie Phase-0 #4).

The v2 HOT path `_run_one_serial_todo` sets status='executing' but had
NO terminal-write finally — its `except Exception` around the executor
call doesn't catch asyncio.CancelledError, and ~600 lines of
post-executor code (preview probes, smoke gate, streaming curation)
could raise or be cancelled → the milestone stranded in
'executing'/'planning' forever with a live claim (zombie shape D1/D2).

Fix under test:
  * `_run_one_serial_todo` is now a thin wrapper: body moved to
    `_run_one_serial_todo_inner`; the wrapper's finally fires
    `_fire_terminal_write_guard` ONLY on an exceptional exit. Every
    NORMAL return is a legitimate handoff (the caller writes the
    terminal status from the result dict) — the guard must never
    stomp those.
  * The guard: fresh DB read; no-op unless status IN
    (planning, executing); no-op when the session is terminal (the
    cancel cascade owns the write); otherwise atomic
    status='failed' + claim release (claimed_at/heartbeat_at/
    claim_fingerprint NULL) + loud `terminal_write_guard_fired` log.
  * D3 no-status returns now write their statuses:
      - v2 planner ask_user → stays in the documented PARKED shape
        (status='planning' from _write_milestone_plan) + explicit
        data.awaiting_user_input stamp, guarded on status='planning'
      - "executor never ran" defensive return → status='failed'
      - v2 _OpCancelled early return → status='cancelled', guarded on
        current status so the cancel cascade is never fought

DB + session state are mocked (same style as
test_finalize_pr_open_zombie.py) — the reliability lives in the
decision logic, which is what these pin.
"""
from __future__ import annotations

import asyncio
import inspect

import pytest


def _run(coro):
    return asyncio.run(coro)


# ── shared fakes ─────────────────────────────────────────────────────


class _FakeCur:
    """Cursor stub recording UPDATEs."""

    def __init__(self):
        self.updates = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        if sql.strip().upper().startswith("UPDATE"):
            self.updates.append((sql, params))

    def fetchone(self):
        return None


class _LogRecorder:
    """Structured-logger stub capturing (event, kwargs) tuples."""

    def __init__(self):
        self.events = []

    def _rec(self, event, **kw):
        self.events.append((event, kw))

    error = warning = info = _rec

    def of(self, event):
        return [e for e in self.events if e[0] == event]


_SESSION = {
    "id": "sess-1",
    "phone": "+100",
    "channel": "whatsapp",
    "chat_id": "+100",
    "tenant_id": "t1",
    "data": {"spec_id": "spec-1"},
}


def _wire_guard_env(monkeypatch, *, ms_status="executing",
                    session_state="executing"):
    """Patch the guard's world: fresh milestone read, cursor recorder,
    session-state lookup, structured log. Returns (cur, log)."""
    import db as _db
    from v2 import cancellation as _cx
    from v2.orchestration import spec_pipeline as sp

    cur = _FakeCur()
    monkeypatch.setattr(_db, "fetch_one",
                        lambda sql, params=None: {"status": ms_status})
    monkeypatch.setattr(_db, "get_cursor", lambda: cur)
    monkeypatch.setattr(_cx, "get_session_state",
                        lambda sid, force_refresh=False: session_state)
    rec = _LogRecorder()
    monkeypatch.setattr(sp, "_log", rec)
    return cur, rec


async def _call_serial_todo(sp):
    return await sp._run_one_serial_todo(
        session=_SESSION, project_id="p1", mid="m1", ms={"id": "m1"},
        idx=0, total=1, prev_branch="", is_last=True, feedback="",
        wa_send=lambda *a, **k: None,
    )


# ════════════════════════════════════════════════════════════════════
# The guard fires on exceptional exits
# ════════════════════════════════════════════════════════════════════


def test_guard_fires_on_exception_mid_body(monkeypatch):
    """Exception anywhere in the body → milestone forced 'failed', claim
    released (claimed_at/heartbeat_at/claim_fingerprint NULL), loud
    structured log — and the exception still propagates to the caller."""
    from v2.orchestration import spec_pipeline as sp

    async def _boom(**kwargs):
        assert kwargs["_guard_phase"]["phase"] == "pre_execute"
        kwargs["_guard_phase"]["phase"] = "executing"
        raise RuntimeError("post-executor probe blew up")

    monkeypatch.setattr(sp, "_run_one_serial_todo_inner", _boom)
    cur, rec = _wire_guard_env(monkeypatch, ms_status="executing")

    with pytest.raises(RuntimeError):
        _run(_call_serial_todo(sp))

    assert cur.updates, "guard must write the terminal status"
    sql, params = cur.updates[-1]
    assert "status = 'failed'" in sql
    # Claim release — same shape as the admin mark-failed endpoint.
    assert "claimed_at = NULL" in sql
    assert "heartbeat_at = NULL" in sql
    assert "claim_fingerprint = NULL" in sql
    # Race-safe: a concurrent terminal write always wins.
    assert "status IN ('planning', 'executing')" in sql
    assert params[0] == "executing: pipeline exited without terminal write (guard)"
    assert params[1] == "m1"

    fired = rec.of("spec_pipeline.terminal_write_guard_fired")
    assert len(fired) == 1
    _, kw = fired[0]
    assert kw["milestone_id"] == "m1"
    assert kw["spec_id"] == "spec-1"
    assert kw["phase"] == "executing"
    assert kw["exc_type"] == "RuntimeError"


def test_guard_fires_on_cancelled_error_with_live_session(monkeypatch):
    """CancelledError while the session is NOT being torn down (worker
    shutdown / timeout) → 'failed' with the cancellation reason. The
    body's `except Exception` never catches CancelledError — pre-fix
    this was the eternal-'executing' zombie."""
    from v2.orchestration import spec_pipeline as sp

    async def _cancelled(**kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(sp, "_run_one_serial_todo_inner", _cancelled)
    cur, rec = _wire_guard_env(monkeypatch, ms_status="executing",
                               session_state="executing")

    with pytest.raises(asyncio.CancelledError):
        _run(_call_serial_todo(sp))

    assert cur.updates
    sql, params = cur.updates[-1]
    assert "status = 'failed'" in sql
    assert "cancelled mid-execution (guard)" in params[0]
    assert rec.of("spec_pipeline.terminal_write_guard_fired")


# ════════════════════════════════════════════════════════════════════
# The guard is a NO-OP on legitimate states — never fails healthy work
# ════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("terminal", ["complete", "failed", "cancelled",
                                      "skipped"])
def test_guard_noop_when_milestone_already_terminal(monkeypatch, terminal):
    """A terminal write already landed (fresh DB read) → guard must not
    touch the row, even though the body raised."""
    from v2.orchestration import spec_pipeline as sp

    async def _boom(**kwargs):
        raise RuntimeError("late crash after terminal write")

    monkeypatch.setattr(sp, "_run_one_serial_todo_inner", _boom)
    cur, rec = _wire_guard_env(monkeypatch, ms_status=terminal)

    with pytest.raises(RuntimeError):
        _run(_call_serial_todo(sp))

    assert cur.updates == []
    assert rec.of("spec_pipeline.terminal_write_guard_fired") == []


def test_guard_noop_on_legitimate_handoff_returns(monkeypatch):
    """Every NORMAL return is a legitimate handoff — the caller owns the
    terminal write (v1 `_after_todo_result` / v2
    `_after_todo_pipeline_result_v2`). A park-shaped or plain ok result
    must pass through untouched with zero guard writes."""
    from v2.orchestration import spec_pipeline as sp

    for shaped in (
        {"ok": True, "milestone_id": "m1", "pr_url": "https://x/pull/1"},
        {"ok": False, "milestone_id": "m1", "awaiting_approval": True,
         "error": ""},
        {"ok": False, "milestone_id": "m1",
         "error": "planner_needs_clarification: which currency?"},
    ):
        async def _returns(_r=shaped, **kwargs):
            return _r

        monkeypatch.setattr(sp, "_run_one_serial_todo_inner", _returns)
        cur, rec = _wire_guard_env(monkeypatch, ms_status="executing")

        out = _run(_call_serial_todo(sp))
        assert out is shaped
        assert cur.updates == [], "guard stomped a legitimate handoff"
        assert rec.of("spec_pipeline.terminal_write_guard_fired") == []


def test_guard_defers_to_cancel_cascade(monkeypatch):
    """Session terminal (customer cancelled the spec) → the cancel
    cascade owns the milestone write; the guard must NOT fight it even
    though the row still reads 'executing' at guard time."""
    from v2.orchestration import spec_pipeline as sp

    async def _cancelled(**kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(sp, "_run_one_serial_todo_inner", _cancelled)
    cur, rec = _wire_guard_env(monkeypatch, ms_status="executing",
                               session_state="cancelled")

    with pytest.raises(asyncio.CancelledError):
        _run(_call_serial_todo(sp))

    assert cur.updates == [], "guard must leave the cascade's write alone"
    assert rec.of("spec_pipeline.terminal_write_guard_fired") == []
    assert rec.of(
        "spec_pipeline.terminal_write_guard_deferred_to_cancel_cascade")


def test_guard_never_raises_even_when_db_is_down(monkeypatch):
    """The guard runs inside a finally during exception unwind — a DB
    blip must surface the ORIGINAL exception, not a new one."""
    import db as _db
    from v2 import cancellation as _cx
    from v2.orchestration import spec_pipeline as sp

    async def _boom(**kwargs):
        raise RuntimeError("original")

    monkeypatch.setattr(sp, "_run_one_serial_todo_inner", _boom)

    def _db_down(*a, **k):
        raise RuntimeError("db drop")

    monkeypatch.setattr(_db, "fetch_one", _db_down)
    monkeypatch.setattr(_db, "get_cursor", _db_down)
    monkeypatch.setattr(_cx, "get_session_state", _db_down)
    rec = _LogRecorder()
    monkeypatch.setattr(sp, "_log", rec)

    with pytest.raises(RuntimeError, match="original"):
        _run(_call_serial_todo(sp))
    assert rec.of("spec_pipeline.terminal_write_guard_status_read_failed")


# ════════════════════════════════════════════════════════════════════
# D3 — the no-status returns now write their statuses
# ════════════════════════════════════════════════════════════════════


def test_d3_executor_never_ran_writes_failed():
    """The defensive `result is None` return must land status='failed'
    with the existing error text (pre-fix: no write at all)."""
    from v2.orchestration import spec_pipeline as sp

    src = inspect.getsource(sp._run_one_serial_todo_inner)
    block = src.split("if result is None:")[1].split("return {")[0]
    assert 'update_milestone_status(mid, status="failed"' in block
    assert "executor never ran" in block


def test_d3_op_cancelled_early_return_writes_cancelled_guarded():
    """The v2 _OpCancelled early return must write status='cancelled' —
    but ONLY when the row is still planning/executing (never stomp the
    cancel cascade's own terminal write)."""
    from v2.orchestration import spec_pipeline_v2 as sp2

    src = inspect.getsource(sp2._run_one_todo_one_project_v2)
    block = src.split("except _OpCancelled:")[1].split("# ── Claim")[0]
    assert 'status="cancelled"' in block
    assert '("planning", "executing")' in block
    assert "spec cancelled before milestone ran" in block


def test_d3_ask_user_stays_parked_in_planning_not_failed():
    """The planner ask_user return keeps the documented PARKED shape —
    status='planning' from _write_milestone_plan (its docstring:
    "ask_user=True → status=planning, data.ask_user_question set") —
    plus the explicit data.awaiting_user_input stamp, guarded on
    status='planning'. It must NOT flip the milestone to failed.

    2026-09-05: the stamp moved from an inline block into
    v2/orchestration/planner_park.py (park_and_ask → _stamp_milestone_awaiting)
    when the ask_user path became a real park (session state
    spec_awaiting_planner_answer, answer routed back, same todo re-kicked).
    The v2 block must delegate there and still never write failed."""
    from v2.orchestration import planner_park as pp
    from v2.orchestration import spec_pipeline as sp
    from v2.orchestration import spec_pipeline_v2 as sp2

    # The parked shape is real: _write_milestone_plan documents +
    # implements planning-not-failed for ask_user.
    wp_src = inspect.getsource(sp._write_milestone_plan)
    assert '"failed" if (error or blocked) else "planning"' in wp_src

    src = inspect.getsource(sp2._run_one_todo_one_project_v2)
    block = src.split("if ask_user:")[1].split("# ── 2a-bis)")[0]
    assert "_pp.park_and_ask(" in block             # delegates to the park module
    assert '"awaiting_user_input": _parked_ok' in block  # result carries the park marker
    assert 'status="failed"' not in block          # parked, not failed
    assert "status = 'failed'" not in block

    stamp_src = inspect.getsource(pp._stamp_milestone_awaiting)
    assert "status = 'planning'" in stamp_src       # stamp is park-guarded
    assert "'failed'" not in stamp_src


def test_d3_ask_user_stamp_executes_guarded_update(monkeypatch):
    """Functional: the ask_user stamp issues a data-merge UPDATE guarded
    on status='planning' for the right milestone id, and releases the
    executor claim (nothing heartbeats while a human is being waited on)."""
    import json

    import db as _db
    from v2.orchestration import planner_park as pp

    cur = _FakeCur()
    monkeypatch.setattr(_db, "get_cursor", lambda: cur)

    pp._stamp_milestone_awaiting("ms_60f5334be", "Do the admin endpoints exist?")

    assert len(cur.updates) == 1
    sql, params = cur.updates[0]
    assert "WHERE id = %s AND status = 'planning'" in sql
    assert "claim_fingerprint = NULL" in sql
    assert params[1] == "ms_60f5334be"
    stamped = json.loads(params[0])
    assert stamped["awaiting_user_input"] is True
    assert stamped["ask_user_question"] == "Do the admin endpoints exist?"


# ════════════════════════════════════════════════════════════════════
# Wiring pins — the guard can't be silently unwired
# ════════════════════════════════════════════════════════════════════


def test_wrapper_finally_fires_guard_only_when_not_handled():
    """Pin the wrapper shape: finally + handled flag + guard call, so a
    refactor can't drop the guarantee without failing here."""
    from v2.orchestration import spec_pipeline as sp

    src = inspect.getsource(sp._run_one_serial_todo)
    assert "finally:" in src
    assert "if not handled:" in src
    assert "_fire_terminal_write_guard(" in src
    assert "_run_one_serial_todo_inner(" in src


def test_guard_release_matches_admin_mark_failed_shape():
    """The guard's claim release mirrors the admin mark-failed endpoint
    (claimed_at/heartbeat_at/claim_fingerprint NULL + last_error merge)."""
    from v2.orchestration import spec_pipeline as sp

    src = inspect.getsource(sp._fire_terminal_write_guard)
    for frag in (
        "claimed_at = NULL",
        "heartbeat_at = NULL",
        "claim_fingerprint = NULL",
        "'last_error'",
        "status IN ('planning', 'executing')",
    ):
        assert frag in src, f"guard release lost: {frag}"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
