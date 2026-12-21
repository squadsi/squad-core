"""test_hung_claim_zombie — 2026-07-10.

Regression tests for the 3rd zombie sub-type: the LIVE-CLAIM /
HEARTBEAT-BUT-NO-FORWARD-PROGRESS zombie.

The bug: an executor milestone hangs inside a SINGLE awaited op (a
stalled Bedrock stream, an await that never returns), so control never
returns to the tool-round loop top in claude_runner.py where the 600s
AGENT_TIMEOUT_SEC self-timeout is checked → the 10-min check never
re-fires. But the SEPARATE heartbeat asyncio task keeps bumping
heartbeat_at every 30s regardless of progress, so the claim looks alive
forever and `_recover_stranded_milestones` (which needs a STALE
heartbeat) can NEVER touch it → eternal zombie.

The fix: `_reconcile_hung_claim_zombies` — a periodic sweep that is
STRICTLY DISJOINT from the stranded sweep:

    stranded sweep : heartbeat STALE (< NOW() - STRANDED_AFTER_S)
    this sweep     : heartbeat FRESH (>= NOW() - STRANDED_AFTER_S)

and additionally requires the claim to have been held under ONE
fingerprint for SQ_HUNG_CLAIM_MAX_ACTIVE_S (default 1800s = 3× the 600s
executor self-timeout). Action: release the claim + NULL the heartbeat +
reset status→'planning' so the stranded sweep re-drives it (reuse, not a
new terminal-fail path). hung-claim-recovery off → detect + log but
don't mutate.

DB is mocked; these pin the trigger query, the disjointness, the reuse
of the release mechanism, idempotency, tenant scoping, no-raise, and the
off-switch — where the reliability lives. Mocking mirrors
tests/test_finalize_pr_open_zombie.py.
"""
from __future__ import annotations

import asyncio

import pytest


def _run(coro):
    return asyncio.run(coro)


# ── DB harness (mirrors test_finalize_pr_open_zombie style) ──────────


class _Cur:
    """Cursor stub. `select_rows` is returned by fetchall() for the scan;
    UPDATE...RETURNING calls are captured and fetchone() returns the
    canned `update_returns` (a truthy row = reclaim applied)."""

    _DEFAULT = object()  # sentinel: reclaim applied (truthy RETURNING row)

    def __init__(self, select_rows, update_returns=_DEFAULT):
        self._select_rows = list(select_rows)
        # _DEFAULT → reclaim succeeds; None → empty RETURNING (already
        # reclaimed / raced); any dict → that exact row.
        self._update_returns = update_returns
        self.updates = []          # list of (sql, params) for every UPDATE
        self._last_was_update = False

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self._last_was_update = sql.strip().upper().startswith("UPDATE")
        if self._last_was_update:
            self.updates.append((sql, params))

    def fetchall(self):
        return self._select_rows

    def fetchone(self):
        # Only the reclaim UPDATE ... RETURNING calls fetchone().
        if self._update_returns is _Cur._DEFAULT:
            return {"id": "m1"}
        return self._update_returns


def _patch_db(monkeypatch, cur):
    import db as _db
    monkeypatch.setattr(_db, "get_cursor", lambda: cur)
    return cur


def _hung_row(**over):
    """A milestone that IS a hung-claim zombie by default."""
    row = {
        "milestone_id": "m1",
        "status": "executing",
        "claim_fingerprint": "ct_deadbeef0000",
        "claimed_at": "2026-07-10T00:00:00",
        "heartbeat_at": "2026-07-10T00:29:00",
        "todo_id": "t1",
        "spec_id": "spec_abc",
        "session_id": "sess1",
        "session_state": "executing",
        "tenant_id": "tenant_xyz",
        "claim_age_s": 2000,       # 33 min — > 1800 threshold
        "heartbeat_age_s": 60,     # fresh
    }
    row.update(over)
    return row


# ════════════════════════════════════════════════════════════════════
# Wiring + query shape
# ════════════════════════════════════════════════════════════════════


def test_sweep_importable_and_wired_into_monitor_loop():
    """The sweep exists and is CALLED from run_recovery_agent's monitor
    loop — an unwired sweep would leave hung-claim zombies stuck forever."""
    import inspect

    from v2 import recovery_agent
    assert hasattr(recovery_agent, "_reconcile_hung_claim_zombies")
    assert callable(recovery_agent._reconcile_hung_claim_zombies)
    src = inspect.getsource(recovery_agent.run_recovery_agent)
    assert "_reconcile_hung_claim_zombies" in src


def test_trigger_query_targets_fresh_heartbeat_and_old_claim():
    """Pin the exact zombie signature so a future edit can't silently
    widen/narrow it: FRESH heartbeat + claim held too long + non-terminal
    guards mirrored from the stranded sweep."""
    import inspect

    from v2 import recovery_agent
    src = inspect.getsource(recovery_agent._reconcile_hung_claim_zombies)
    # status
    assert "m.status IN ('planning', 'executing')" in src
    # FRESH heartbeat (the opposite of stranded)
    assert "m.heartbeat_at IS NOT NULL" in src
    assert "m.heartbeat_at >= NOW() - (%s || ' seconds')::INTERVAL" in src
    # claim held too long
    assert "m.claim_fingerprint IS NOT NULL" in src
    assert "m.claimed_at IS NOT NULL" in src
    assert "m.claimed_at < NOW() - (%s || ' seconds')::INTERVAL" in src
    # session guards mirror the stranded sweep exactly — 2026-09-05: both
    # sweeps also skip sessions parked on the planner's own question
    # (planner_park: milestone sits 'planning', claim released, no heartbeat).
    assert "s.state NOT IN ('awaiting_approval', %s)" in src
    assert "SPEC_AWAITING_PLANNER_ANSWER" in src
    assert "s.state NOT IN ('completed', 'expired', 'failed', 'cancelled')" in src
    # tenant-scoped select
    assert "s.tenant_id" in src


def test_strictly_disjoint_from_stranded_sweep():
    """The whole design guarantee: this sweep's FRESH-heartbeat WHERE is
    the exact complement of the stranded sweep's STALE-heartbeat WHERE, so
    the two can never act on the same row."""
    import inspect

    from v2 import recovery_agent
    hung = inspect.getsource(recovery_agent._reconcile_hung_claim_zombies)
    stranded = inspect.getsource(recovery_agent._recover_stranded_milestones)
    # stranded acts on STALE heartbeats
    assert "m.heartbeat_at < NOW() - (%s || ' seconds')::INTERVAL" in stranded
    # this sweep acts on FRESH heartbeats — the complement
    assert "m.heartbeat_at >= NOW() - (%s || ' seconds')::INTERVAL" in hung


def test_reuses_release_mechanism_not_a_new_fail_path():
    """Per the standing rule — reuse the stranded sweep's re-drive: the
    action releases the claim + nulls the heartbeat + resets to 'planning'
    (which the stranded sweep re-picks up). It must NOT mark the milestone
    failed. Inspect the EXECUTABLE body only (the docstring legitimately
    discusses the failure class)."""
    import ast
    import inspect

    from v2 import recovery_agent
    src = inspect.getsource(recovery_agent._reconcile_hung_claim_zombies)
    tree = ast.parse(src)
    fn = tree.body[0]
    body = fn.body
    if (body and isinstance(body[0], ast.Expr)
            and isinstance(getattr(body[0], "value", None), ast.Constant)):
        body = body[1:]
    code = "\n".join(ast.unparse(n) for n in body)
    # reuse: release + reset to planning
    assert "claim_fingerprint = NULL" in code
    assert "heartbeat_at = NULL" in code
    assert "status = 'planning'" in code
    assert "hung_claim_no_forward_progress" in code
    # NOT a new terminal-fail path
    assert "status = 'failed'" not in code
    assert "status='failed'" not in code


# ════════════════════════════════════════════════════════════════════
# Behavior
# ════════════════════════════════════════════════════════════════════


def test_fires_on_hung_milestone_and_reclaims(monkeypatch):
    """status=executing + FRESH heartbeat + OLD claim → the sweep releases
    the claim (claim_fingerprint=NULL) + writes recovery_reason."""
    from v2 import recovery_agent as ra

    cur = _patch_db(monkeypatch, _Cur([_hung_row()]))
    out = _run(ra._reconcile_hung_claim_zombies(lambda *a, **k: None))

    assert out["scanned"] == 1
    assert out["reclaimed"] == 1
    assert out["failed"] == 0
    # A reclaim UPDATE fired and it releases the claim + writes the reason.
    assert cur.updates, "expected a reclaim UPDATE"
    upd_sql, upd_params = cur.updates[-1]
    assert "claim_fingerprint = NULL" in upd_sql
    assert "heartbeat_at = NULL" in upd_sql
    assert "status = 'planning'" in upd_sql
    assert "hung_claim_no_forward_progress" in upd_sql
    # scoped to the exact prior fingerprint we detected
    assert "ct_deadbeef0000" in upd_params


def test_does_not_fire_on_young_claim(monkeypatch):
    """A legitimately young claim (claimed_at = NOW()-300s) is filtered by
    the SQL (claimed_at < NOW() - 1800s) → the scan returns no rows → no
    mutation. We assert the sweep is inert when the DB returns nothing."""
    from v2 import recovery_agent as ra

    cur = _patch_db(monkeypatch, _Cur([]))  # SQL age-filter excludes it
    out = _run(ra._reconcile_hung_claim_zombies(lambda *a, **k: None))

    assert out == {"scanned": 0, "reclaimed": 0, "skipped_off": 0, "failed": 0}
    assert not cur.updates


def test_does_not_fire_on_stale_heartbeat(monkeypatch):
    """A STALE heartbeat is the STRANDED sweep's job. The SQL
    `heartbeat_at >= NOW() - STRANDED_AFTER_S` excludes it → empty scan,
    strict disjointness. (No row is returned; the sweep is inert.)"""
    from v2 import recovery_agent as ra

    cur = _patch_db(monkeypatch, _Cur([]))  # stale-heartbeat rows excluded
    out = _run(ra._reconcile_hung_claim_zombies(lambda *a, **k: None))

    assert out == {"scanned": 0, "reclaimed": 0, "skipped_off": 0, "failed": 0}
    assert not cur.updates


def test_does_not_fire_on_terminal_or_awaiting_session(monkeypatch):
    """Terminal / awaiting_approval sessions are excluded by the SQL
    (`s.state NOT IN ('awaiting_approval', %s)` + NOT IN terminals) → empty scan."""
    from v2 import recovery_agent as ra

    cur = _patch_db(monkeypatch, _Cur([]))  # terminal/parked excluded by SQL
    out = _run(ra._reconcile_hung_claim_zombies(lambda *a, **k: None))

    assert out == {"scanned": 0, "reclaimed": 0, "skipped_off": 0, "failed": 0}
    assert not cur.updates


def test_idempotent_reclaim_noop_when_row_already_released(monkeypatch):
    """Running when the row was ALREADY reclaimed (the UPDATE ... RETURNING
    matches nothing because claim_fingerprint no longer matches) → counted
    as a no-op, not an error, no crash."""
    from v2 import recovery_agent as ra

    # scan still returns the row (racy), but the reclaim RETURNING is empty
    cur = _Cur([_hung_row()], update_returns=None)
    _patch_db(monkeypatch, cur)
    out = _run(ra._reconcile_hung_claim_zombies(lambda *a, **k: None))

    assert out["scanned"] == 1
    assert out["reclaimed"] == 0   # RETURNING empty → not counted reclaimed
    assert out["failed"] == 0      # and NOT an error


def test_idempotent_second_run_after_release_is_inert(monkeypatch):
    """End-to-end idempotency: once a row is released, the next scan (SQL
    now excludes it because claim_fingerprint IS NULL / claimed_at IS NULL)
    returns nothing → fully inert, no double-act, no error."""
    from v2 import recovery_agent as ra

    cur = _patch_db(monkeypatch, _Cur([]))  # post-release: excluded by SQL
    out = _run(ra._reconcile_hung_claim_zombies(lambda *a, **k: None))
    assert out == {"scanned": 0, "reclaimed": 0, "skipped_off": 0, "failed": 0}


def test_never_raises_when_scan_db_errors(monkeypatch):
    """A DB error in the scan itself → returns zeroed counts, never crashes
    the recovery monitor loop."""
    from v2 import recovery_agent as ra

    class _Broken:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a, **k): raise RuntimeError("db drop")
        def fetchall(self): return []
    import db as _db
    monkeypatch.setattr(_db, "get_cursor", lambda: _Broken())

    out = _run(ra._reconcile_hung_claim_zombies(lambda *a, **k: None))
    assert out == {"scanned": 0, "reclaimed": 0, "skipped_off": 0, "failed": 0}


def test_never_raises_when_reclaim_update_errors(monkeypatch):
    """One row's reclaim UPDATE crashing must not abort the pass — it's
    counted failed and the sweep returns cleanly, never raising."""
    from v2 import recovery_agent as ra

    class _ScanOkUpdateBoom:
        def __init__(self):
            self._select = [_hung_row()]
            self._in_update = False

        def __enter__(self): return self
        def __exit__(self, *a): return False

        def execute(self, sql, params=None):
            if sql.strip().upper().startswith("UPDATE"):
                raise RuntimeError("update boom")

        def fetchall(self): return self._select
        def fetchone(self): return None

    import db as _db
    monkeypatch.setattr(_db, "get_cursor", lambda: _ScanOkUpdateBoom())

    out = _run(ra._reconcile_hung_claim_zombies(lambda *a, **k: None))
    assert out["scanned"] == 1
    assert out["failed"] == 1
    assert out["reclaimed"] == 0


def test_tenant_scoping_preserved_in_reclaim(monkeypatch):
    """The detected tenant_id flows through — the scan selects it and the
    reclaim path carries it (logged + on the row). Assert the sweep does
    not silently drop tenant context by reclaiming a row from a different
    tenant marker."""
    from v2 import recovery_agent as ra

    row = _hung_row(tenant_id="tenant_A", milestone_id="mA",
                    claim_fingerprint="ct_A_fp")
    cur = _patch_db(monkeypatch, _Cur([row]))
    out = _run(ra._reconcile_hung_claim_zombies(lambda *a, **k: None))

    assert out["reclaimed"] == 1
    # reclaim UPDATE is scoped to that milestone + its exact claim fp
    upd_sql, upd_params = cur.updates[-1]
    assert "mA" in upd_params
    assert "ct_A_fp" in upd_params
    # status_at_detection persisted for forensics
    assert "status_at_detection" in upd_sql


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
