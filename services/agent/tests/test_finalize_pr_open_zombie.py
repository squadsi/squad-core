"""test_finalize_pr_open_zombie — 2026-07-10.

Regression tests for the #1 SquadCode reliability failure: the finalize
PR-open ZOMBIE (prod spec_1caca65b47b04367).

The bug: a milestone did all its work (branch + commit pushed to GitHub)
but finalize's PR-open API call failed SILENTLY, leaving the milestone
`status='complete'` with `pr_url=''`. The spec never finalized → it sat
dead as a zombie until a human ran `/heal`.

Two-layer fix:

  A. Prevent the silent failure at finalize (spec_pipeline_v2): bounded
     PR-open retry (idempotent via _find_open_pr), LOUD structured
     logging, and a recoverable `finalize_pr_pending` marker on the
     milestone if it still fails — never a silent dead-end.

  B. Auto-recover in the periodic sweep (recovery_agent): a shared
     `finalize_recovery.open_pr_for_zombie_milestone` (lifted from
     /heal) that the sweep calls for every "complete + branch + commit +
     no PR" milestone, opening the missing PR automatically.

DB + GitHub are mocked; these pin the decision + idempotency + no-raise
logic, which is where the reliability lives.
"""
from __future__ import annotations

import asyncio

import pytest


@pytest.fixture(autouse=True)
def _spec_not_running(monkeypatch):
    """Success gate (2026-10-29): the sweep re-checks the milestone's spec is not
    still running before opening; these fakes model a finished spec."""
    from v2.orchestration import success_gate as sg
    monkeypatch.setattr(sg, "spec_running_for_milestone", lambda *a, **k: False)
    # 2026-10-31: these fakes serve cursor rows in order — keep the
    # superseded-project-step check (own query) out of the sequence.
    from v2.orchestration import finalize_recovery as fr
    monkeypatch.setattr(fr, "epic_step_superseded", lambda *a, **k: False)


def _run(coro):
    return asyncio.run(coro)


# ════════════════════════════════════════════════════════════════════
# Layer A — bounded PR-open retry at finalize (spec_pipeline_v2)
# ════════════════════════════════════════════════════════════════════


def test_pr_open_retry_transient_then_success_opens_exactly_one_pr(monkeypatch):
    """A transient failure that succeeds on retry opens exactly ONE PR.

    The wrapper must call the underlying open again after a transient
    empty result, and stop the moment it gets a URL — the idempotency
    (never double-open) is guaranteed by _find_open_pr inside the
    underlying fn, so here we assert the retry loop itself doesn't fire
    extra opens once it succeeds."""
    from v2.orchestration import spec_pipeline_v2 as sp2

    calls = {"n": 0}

    async def _fake_open(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return "", "transient github 502"
        return "https://github.com/o/r/pull/7", ""

    monkeypatch.setattr(sp2._sp, "_open_pr_after_final_approval", _fake_open)

    pr_url, err = _run(sp2._open_pr_after_final_approval_with_retry(
        session={"id": "s"}, project_id="p", project={},
        mid="m1", branch="sq/x", final_result={},
        spec_title="t", milestone_ids=["m1"],
    ))
    assert pr_url == "https://github.com/o/r/pull/7"
    assert err == ""
    assert calls["n"] == 2  # one retry, then success — no extra opens


def test_pr_open_retry_exhausts_and_returns_error(monkeypatch):
    """Persistent failure → wrapper exhausts 1 + _PR_OPEN_MAX_RETRIES
    attempts and returns the last error (never a URL)."""
    from v2.orchestration import spec_pipeline_v2 as sp2

    calls = {"n": 0}

    async def _always_fail(**kwargs):
        calls["n"] += 1
        return "", "github down"

    monkeypatch.setattr(sp2._sp, "_open_pr_after_final_approval", _always_fail)

    pr_url, err = _run(sp2._open_pr_after_final_approval_with_retry(
        session={"id": "s"}, project_id="p", project={},
        mid="m1", branch="sq/x", final_result={},
        spec_title="t", milestone_ids=["m1"],
    ))
    assert pr_url == ""
    assert "github down" in err
    assert calls["n"] == 1 + sp2._PR_OPEN_MAX_RETRIES


def test_pr_open_retry_swallows_exceptions(monkeypatch):
    """An exception from the underlying open is caught per-attempt and
    surfaced as an error string — the wrapper never raises."""
    from v2.orchestration import spec_pipeline_v2 as sp2

    async def _boom(**kwargs):
        raise RuntimeError("network kaput")

    monkeypatch.setattr(sp2._sp, "_open_pr_after_final_approval", _boom)

    pr_url, err = _run(sp2._open_pr_after_final_approval_with_retry(
        session={"id": "s"}, project_id="p", project={},
        mid="m1", branch="sq/x", final_result={},
        spec_title="t", milestone_ids=["m1"],
    ))
    assert pr_url == ""
    assert "open_pr_crashed" in err


def test_mark_finalize_pr_pending_flags_recoverable_not_failed(monkeypatch):
    """When PR-open exhausts retries but branch+commit shipped, the
    milestone is flagged RECOVERABLE (finalize_pr_pending) and stays
    complete — it is NEVER marked failed. This is the anti-silent-
    dead-end guarantee."""
    from v2.orchestration import spec_pipeline_v2 as sp2

    executed = {"sql": "", "params": None}

    class _Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params=None):
            executed["sql"] = sql
            executed["params"] = params

    import db as _db
    monkeypatch.setattr(_db, "get_cursor", lambda: _Cur())

    last_ms = {"milestone_id": "m1", "ok": True, "status": "complete"}
    sp2._mark_finalize_pr_pending(
        last_ms=last_ms, reason="github 500", branch="sq/x", commit_sha="abc123",
    )

    # In-memory flag set, and NOT marked failed
    assert last_ms["finalize_pr_pending"] is True
    assert last_ms.get("status") == "complete"        # never flipped to failed
    # DB write is a JSONB data merge that sets finalize_pr_pending — and
    # crucially does NOT touch `status`.
    assert "finalize_pr_pending" in executed["sql"] or (
        "finalize_pr_pending" in str(executed["params"])
    )
    assert "status" not in executed["sql"].lower().split("where")[0]


# ════════════════════════════════════════════════════════════════════
# Shared primitive — finalize_recovery.open_pr_for_zombie_milestone
# ════════════════════════════════════════════════════════════════════


class _FakeCur:
    """Cursor stub returning canned rows per execute() in order."""
    def __init__(self, rows_by_call):
        self._rows = list(rows_by_call)
        self._i = -1
        self.updates = []

    def __enter__(self): return self
    def __exit__(self, *a): return False

    def execute(self, sql, params=None):
        self._i += 1
        self._last_sql = sql
        if sql.strip().upper().startswith("UPDATE"):
            self.updates.append((sql, params))

    def fetchone(self):
        return self._rows[self._i] if self._i < len(self._rows) else None


def _patch_cursor(monkeypatch, rows):
    import db as _db
    cur = _FakeCur(rows)
    monkeypatch.setattr(_db, "get_cursor", lambda: cur)
    return cur


def test_shared_zombie_noop_when_pr_already_exists(monkeypatch):
    """Idempotent short-circuit: a milestone that already has a pr_url
    returns noop and NEVER calls the PR-open path (no double-open)."""
    from v2.orchestration import finalize_recovery as fr

    _patch_cursor(monkeypatch, [
        {"id": "m1", "status": "complete", "pr_url": "https://x/pull/1",
         "pr_branch": "sq/x", "commit_sha": "abc", "project_id": "p",
         "spec_id": "sp", "session_id": "sess"},
    ])

    called = {"open": False}

    async def _should_not_run(**k):
        called["open"] = True
        return "", ""

    # Patch the facade import target so any accidental call is detected.
    import v2.orchestration.spec_pipeline as sp_facade
    monkeypatch.setattr(sp_facade, "_open_pr_after_final_approval", _should_not_run)

    res = _run(fr.open_pr_for_zombie_milestone("m1"))
    assert res["ok"] is True
    assert res.get("noop") is True
    assert res["pr_url"] == "https://x/pull/1"
    assert called["open"] is False


def test_shared_zombie_skips_without_branch_or_commit(monkeypatch):
    """No pushed evidence → not a PR-open zombie → skipped, never opens
    a PR. (Leaves it for the manifest / stranded reconcilers.)"""
    from v2.orchestration import finalize_recovery as fr

    _patch_cursor(monkeypatch, [
        {"id": "m1", "status": "complete", "pr_url": "",
         "pr_branch": "", "commit_sha": "", "project_id": "p",
         "spec_id": "sp", "session_id": "sess"},
    ])
    res = _run(fr.open_pr_for_zombie_milestone("m1"))
    assert res["ok"] is True
    assert "skipped" in res


def test_shared_zombie_opens_missing_pr_and_persists(monkeypatch):
    """The happy path: complete + branch + commit + no PR → opens the
    missing PR via _open_pr_after_final_approval and persists the URL
    (guarded on empty pr_url)."""
    from v2.orchestration import finalize_recovery as fr

    cur = _patch_cursor(monkeypatch, [
        # 1) milestone context
        {"id": "m1", "status": "complete", "pr_url": "",
         "pr_branch": "sq/x", "commit_sha": "abc123", "project_id": "p",
         "spec_id": "sp", "session_id": "sess"},
        # 2) project row
        {"id": "p", "name": "proj", "repos": {}, "settings": {},
         "workspace_id": "w", "tenant_id": "t"},
        # 3) session row
        {"id": "sess", "data": {}},
        # 4) spec title lookup
        {"analysis": {"intent": "Do the thing"}, "user_message": "hi"},
    ])

    seen = {}

    async def _fake_open(**k):
        seen.update(k)
        return "https://github.com/o/r/pull/9", ""

    import v2.orchestration.spec_pipeline as sp_facade
    monkeypatch.setattr(sp_facade, "_open_pr_after_final_approval", _fake_open)

    res = _run(fr.open_pr_for_zombie_milestone("m1"))
    assert res["ok"] is True
    assert res["pr_url"] == "https://github.com/o/r/pull/9"
    assert res["branch"] == "sq/x"
    # Persisted the URL back with the empty-pr_url guard (idempotent write)
    assert cur.updates, "expected a milestone UPDATE to persist pr_url"
    upd_sql = cur.updates[-1][0]
    assert "pr_url" in upd_sql
    assert "pr_url IS NULL OR pr_url = ''" in upd_sql
    # Title precedence: analysis.intent wins
    assert seen.get("spec_title") == "Do the thing"
    # 2026-07-10 retry-storm regression: the SUCCESS path must not
    # touch the attempt counter, and must never retire.
    assert not any("pr_open_attempts" in u[0] for u in cur.updates)
    assert not any("finalize_pr_retired" in u[0] for u in cur.updates)
    assert "retired" not in res


def test_shared_zombie_never_raises_on_context_load_error(monkeypatch):
    """A DB error while loading context returns a structured error, not
    a raise — the sweep must be able to call this in a loop safely."""
    import db as _db
    from v2.orchestration import finalize_recovery as fr

    class _Broken:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a, **k): raise RuntimeError("db drop")
        def fetchone(self): return None

    monkeypatch.setattr(_db, "get_cursor", lambda: _Broken())
    res = _run(fr.open_pr_for_zombie_milestone("m1"))
    assert res["ok"] is False
    assert "context load failed" in res["error"]


def test_shared_zombie_returns_error_when_open_returns_no_url(monkeypatch):
    """PR-open returning no URL → structured error (not raised, not a
    false success)."""
    from v2.orchestration import finalize_recovery as fr

    _patch_cursor(monkeypatch, [
        {"id": "m1", "status": "complete", "pr_url": "",
         "pr_branch": "sq/x", "commit_sha": "abc", "project_id": "p",
         "spec_id": "sp", "session_id": "sess"},
        {"id": "p", "name": "proj", "repos": {}, "settings": {},
         "workspace_id": "w", "tenant_id": "t"},
        {"id": "sess", "data": {}},
        {"analysis": {}, "user_message": "u"},
    ])

    async def _fail(**k):
        return "", "no github repo configured"

    import v2.orchestration.spec_pipeline as sp_facade
    monkeypatch.setattr(sp_facade, "_open_pr_after_final_approval", _fail)

    res = _run(fr.open_pr_for_zombie_milestone("m1"))
    assert res["ok"] is False
    assert "no github repo configured" in res["error"]


# ════════════════════════════════════════════════════════════════════
# Layer B — the periodic sweep (recovery_agent._reconcile_pr_open_zombies)
# ════════════════════════════════════════════════════════════════════


def test_sweep_importable_and_wired_into_monitor_loop():
    """The sweep exists and is CALLED from run_recovery_agent's monitor
    loop — an unwired sweep would leave zombies stuck forever (the exact
    pre-fix failure mode of _reconcile_finalize_zombies)."""
    import inspect

    from v2 import recovery_agent
    assert hasattr(recovery_agent, "_reconcile_pr_open_zombies")
    assert callable(recovery_agent._reconcile_pr_open_zombies)
    src = inspect.getsource(recovery_agent.run_recovery_agent)
    assert "_reconcile_pr_open_zombies" in src


def test_sweep_query_matches_complete_branch_commit_no_pr():
    """The scan must target exactly the zombie signature:
    status='complete' + branch + commit + no PR. Pin the SQL so a future
    edit can't silently widen/narrow it."""
    import inspect

    from v2 import recovery_agent
    src = inspect.getsource(recovery_agent._reconcile_pr_open_zombies)
    assert "m.status = 'complete'" in src
    assert "COALESCE(m.pr_url, '') = ''" in src
    assert "COALESCE(m.pr_branch, '') != ''" in src
    assert "COALESCE(m.commit_sha, '') != ''" in src


def test_sweep_never_marks_failed():
    """Per the standing recovery rule — the sweep COMPLETES the zombie by
    opening its PR; it must NEVER mark a milestone/spec failed.

    Inspect the EXECUTABLE body only (strip the docstring, which
    legitimately mentions the string while explaining the guarantee)."""
    import ast
    import inspect

    from v2 import recovery_agent
    src = inspect.getsource(recovery_agent._reconcile_pr_open_zombies)
    tree = ast.parse(src)
    fn = tree.body[0]
    # Drop the leading docstring node from the body before re-rendering.
    body = fn.body
    if (body and isinstance(body[0], ast.Expr)
            and isinstance(getattr(body[0], "value", None), ast.Constant)):
        body = body[1:]
    code = "\n".join(ast.unparse(n) for n in body)
    assert "status='failed'" not in code
    assert 'status="failed"' not in code
    # No UPDATE that writes status='failed' anywhere in the executable body
    assert "UPDATE specs" not in code or "failed" not in code


def test_sweep_empty_scan_is_inert(monkeypatch):
    """Zero candidates → returns zeroed counts, no crash."""
    from v2 import recovery_agent as ra

    class _Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a, **k): pass
        def fetchall(self): return []
    import db as _db
    monkeypatch.setattr(_db, "get_cursor", lambda: _Cur())

    out = _run(ra._reconcile_pr_open_zombies(lambda *a, **k: None))
    assert out == {"scanned": 0, "opened": 0, "noop": 0, "failed": 0}


def test_sweep_opens_pr_for_zombie(monkeypatch):
    """A "complete + branch + commit + no PR" candidate → the sweep calls
    the shared opener and counts it opened."""
    from v2 import recovery_agent as ra

    class _Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a, **k): pass
        def fetchall(self):
            return [{"ms_id": "m1", "ref_code": "MS-1"}]
    import db as _db
    monkeypatch.setattr(_db, "get_cursor", lambda: _Cur())

    async def _fake_open(ms_id):
        return {"ok": True, "pr_url": "https://x/pull/1", "branch": "sq/x"}

    import v2.orchestration.finalize_recovery as fr
    monkeypatch.setattr(fr, "open_pr_for_zombie_milestone", _fake_open)

    out = _run(ra._reconcile_pr_open_zombies(lambda *a, **k: None))
    assert out["scanned"] == 1
    assert out["opened"] == 1
    assert out["failed"] == 0


def test_sweep_counts_noop_for_already_pr(monkeypatch):
    """Idempotent: a candidate whose PR already exists (shared fn returns
    noop) is counted noop, NOT opened — no double-open."""
    from v2 import recovery_agent as ra

    class _Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a, **k): pass
        def fetchall(self):
            return [{"ms_id": "m1", "ref_code": "MS-1"}]
    import db as _db
    monkeypatch.setattr(_db, "get_cursor", lambda: _Cur())

    async def _noop(ms_id):
        return {"ok": True, "noop": True, "pr_url": "https://x/pull/1"}

    import v2.orchestration.finalize_recovery as fr
    monkeypatch.setattr(fr, "open_pr_for_zombie_milestone", _noop)

    out = _run(ra._reconcile_pr_open_zombies(lambda *a, **k: None))
    assert out["noop"] == 1
    assert out["opened"] == 0


def test_sweep_never_raises_when_opener_crashes(monkeypatch):
    """One milestone's opener crashing must not abort the pass — it's
    counted failed and the sweep returns cleanly."""
    from v2 import recovery_agent as ra

    class _Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a, **k): pass
        def fetchall(self):
            return [{"ms_id": "m1", "ref_code": "MS-1"},
                    {"ms_id": "m2", "ref_code": "MS-2"}]
    import db as _db
    monkeypatch.setattr(_db, "get_cursor", lambda: _Cur())

    async def _crash(ms_id):
        raise RuntimeError("boom")

    import v2.orchestration.finalize_recovery as fr
    monkeypatch.setattr(fr, "open_pr_for_zombie_milestone", _crash)

    out = _run(ra._reconcile_pr_open_zombies(lambda *a, **k: None))
    assert out["scanned"] == 2
    assert out["failed"] == 2  # both crashed, both counted, no raise


def test_sweep_swallows_scan_db_error(monkeypatch):
    """A DB error in the scan itself → returns zeroed counts, never
    crashes the recovery monitor loop."""
    from v2 import recovery_agent as ra

    class _Broken:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a, **k): raise RuntimeError("db drop")
    import db as _db
    monkeypatch.setattr(_db, "get_cursor", lambda: _Broken())

    out = _run(ra._reconcile_pr_open_zombies(lambda *a, **k: None))
    assert out == {"scanned": 0, "opened": 0, "noop": 0, "failed": 0}


# ════════════════════════════════════════════════════════════════════
# Layers 1–3 — retry accounting, backoff/cap, retirement (2026-07-10
# retry storm: 6 deleted-branch milestones (branches gone on GitHub →
# 422 head/invalid) retried every ~37s forever — 2,040+ failures in
# 3.5h, one v2_sessions deadlock, sweep-window starvation)
# ════════════════════════════════════════════════════════════════════


class _LogRecorder:
    """Structured-logger stub capturing (event, kwargs) tuples."""
    def __init__(self):
        self.events = []

    def _rec(self, event, **kw):
        self.events.append((event, kw))

    error = warning = info = _rec

    def of(self, event):
        return [e for e in self.events if e[0] == event]


_ZOMBIE_CTX_ROWS = [
    # 1) milestone context (complete + branch + commit + no PR)
    {"id": "m1", "status": "complete", "pr_url": "",
     "pr_branch": "sq/x", "commit_sha": "abc123", "project_id": "p",
     "spec_id": "sp", "session_id": "sess"},
    # 2) project row (empty repos → precheck stays inconclusive/None)
    {"id": "p", "name": "proj", "repos": {}, "settings": {},
     "workspace_id": "w", "tenant_id": "t"},
    # 3) session row
    {"id": "sess", "data": {}},
    # 4) spec title lookup
    {"analysis": {}, "user_message": "u"},
]


def test_failed_attempt_stamps_attempts_timestamp_and_error(monkeypatch):
    """Layer 1: a FAILED attempt (no pr_url) stamps pr_open_attempts,
    pr_open_last_attempt_at and a 300-char-truncated pr_open_last_error
    into milestones.data via a single jsonb-merge UPDATE."""
    from v2.orchestration import finalize_recovery as fr

    cur = _patch_cursor(monkeypatch, [
        *_ZOMBIE_CTX_ROWS,
        # 5) the stamp UPDATE's RETURNING row
        {"attempts": 1},
    ])

    long_err = "GitHub PR creation returned no URL for o/r#sq/x " + "x" * 400

    async def _fail(**k):
        return "", long_err

    import v2.orchestration.spec_pipeline as sp_facade
    monkeypatch.setattr(sp_facade, "_open_pr_after_final_approval", _fail)

    res = _run(fr.open_pr_for_zombie_milestone("m1"))
    assert res["ok"] is False
    assert "retired" not in res  # attempts=1 < cap → still retryable

    stamps = [u for u in cur.updates if "pr_open_attempts" in u[0]]
    assert stamps, "expected the failed attempt to stamp milestones.data"
    sql, params = stamps[-1]
    assert "pr_open_last_attempt_at" in sql
    assert "pr_open_last_error" in sql
    assert "COALESCE(data, '{}'::jsonb)" in sql       # jsonb merge, not overwrite
    assert "NOW()" in sql                              # timestamp stamped in-DB
    assert len(params[0]) == 300                       # error truncated
    assert params[1] == "m1"


def test_failed_attempt_at_cap_retires_failed_plus_marker_plus_loud_log(monkeypatch):
    """Layer 2: when the attempt counter reaches the cap, the zombie is
    RETIRED — data.finalize_pr_retired + retired_at stamped, status
    flipped complete→failed via update_milestone_status, and exactly ONE
    loud `pr_open_zombie_retired` structured log emitted."""
    from v2.orchestration import finalize_recovery as fr

    cur = _patch_cursor(monkeypatch, [
        *_ZOMBIE_CTX_ROWS,
        {"attempts": 8},          # 5) stamp RETURNING — cap reached
        {"ref_code": "MS-1"},     # 6) retire-guard RETURNING — first retire
    ])

    async def _fail(**k):
        return "", "GitHub PR creation returned no URL for o/r#sq/x"

    import v2.orchestration.spec_pipeline as sp_facade
    monkeypatch.setattr(sp_facade, "_open_pr_after_final_approval", _fail)

    ums_calls = []
    import v2.spec as _vspec
    monkeypatch.setattr(
        _vspec, "update_milestone_status",
        lambda mid, status, **kw: ums_calls.append((mid, status, kw)) or None,
    )

    rec = _LogRecorder()
    monkeypatch.setattr(fr, "log", rec)

    res = _run(fr.open_pr_for_zombie_milestone("m1"))
    assert res["ok"] is False
    assert res.get("retired") is True

    # data marker: finalize_pr_retired + retired_at, guarded (idempotent)
    retire_sqls = [u for u in cur.updates if "finalize_pr_retired" in u[0]]
    assert retire_sqls, "expected the retire marker UPDATE"
    r_sql, r_params = retire_sqls[-1]
    assert "retired_at" in r_sql
    assert "COALESCE(data->>'finalize_pr_retired', '') = ''" in r_sql
    assert r_params[0] == "attempt_cap_reached"

    # status complete→failed through the existing helper, honest error
    assert ums_calls == [("m1", "failed", {
        "error": "PR-open retired: PR-open failed repeatedly, "
                 "attempt cap reached (8 attempts)",
    })]

    # exactly ONE loud structured log with the full context
    retired_logs = rec.of("pr_open_zombie_retired")
    assert len(retired_logs) == 1
    _, kw = retired_logs[0]
    assert kw["milestone_id"] == "m1"
    assert kw["ref_code"] == "MS-1"
    assert kw["attempts"] == 8
    assert "no URL" in kw["last_error"]


def test_retire_is_idempotent_and_never_raises(monkeypatch):
    """A second retire is a guarded no-op (no second status flip, no
    second loud log); a broken DB never raises out of retirement."""
    import db as _db
    from v2.orchestration import finalize_recovery as fr

    class _GuardCur:
        """First retire UPDATE matches (returns ref_code); the second
        hits the finalize_pr_retired guard → no row."""
        calls = 0

        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params=None):
            _GuardCur.calls += 1
        def fetchone(self):
            return {"ref_code": "MS-1"} if _GuardCur.calls == 1 else None

    monkeypatch.setattr(_db, "get_cursor", lambda: _GuardCur())

    ums_calls = []
    import v2.spec as _vspec
    monkeypatch.setattr(
        _vspec, "update_milestone_status",
        lambda mid, status, **kw: ums_calls.append((mid, status)) or None,
    )
    rec = _LogRecorder()
    monkeypatch.setattr(fr, "log", rec)

    fr._retire_zombie("m1", reason="attempt_cap_reached", attempts=8,
                      last_error="e")
    fr._retire_zombie("m1", reason="attempt_cap_reached", attempts=9,
                      last_error="e")
    assert ums_calls == [("m1", "failed")]              # flipped exactly once
    assert len(rec.of("pr_open_zombie_retired")) == 1   # logged exactly once

    # Never raises, even when the DB is down mid-retire.
    class _Broken:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a, **k): raise RuntimeError("db drop")
        def fetchone(self): return None

    monkeypatch.setattr(_db, "get_cursor", lambda: _Broken())
    fr._retire_zombie("m1", reason="attempt_cap_reached", attempts=8,
                      last_error="e")                    # no raise
    assert rec.of("pr_open_zombie_retire_failed")


def test_precheck_branch_missing_retires_without_pr_create(monkeypatch):
    """Layer 3: when GitHub definitively answers 404 for the head branch,
    the zombie is retired IMMEDIATELY — no PR-create call is burned."""
    from v2.orchestration import finalize_recovery as fr

    _patch_cursor(monkeypatch, [
        *_ZOMBIE_CTX_ROWS,
        {"attempts": 1},          # stamp RETURNING
        {"ref_code": "MS-1"},     # retire-guard RETURNING
    ])

    async def _gone(project, branch):
        return False

    monkeypatch.setattr(fr, "_branch_exists_on_remote", _gone)

    called = {"open": False}

    async def _should_not_run(**k):
        called["open"] = True
        return "", ""

    import v2.orchestration.spec_pipeline as sp_facade
    monkeypatch.setattr(sp_facade, "_open_pr_after_final_approval",
                        _should_not_run)

    ums_calls = []
    import v2.spec as _vspec
    monkeypatch.setattr(
        _vspec, "update_milestone_status",
        lambda mid, status, **kw: ums_calls.append((mid, status, kw)) or None,
    )

    res = _run(fr.open_pr_for_zombie_milestone("m1"))
    assert res.get("retired") is True
    assert called["open"] is False                      # no PR-create burned
    assert ums_calls and ums_calls[0][1] == "failed"
    assert "branch no longer exists on remote" in ums_calls[0][2]["error"]


def test_precheck_inconclusive_falls_through_to_normal_attempt(monkeypatch):
    """Ambiguity (network error / no token / rate limit → None) must NOT
    retire — the normal attempt proceeds. We only retire on proof."""
    from v2.orchestration import finalize_recovery as fr

    _patch_cursor(monkeypatch, list(_ZOMBIE_CTX_ROWS))

    async def _unknown(project, branch):
        return None

    monkeypatch.setattr(fr, "_branch_exists_on_remote", _unknown)

    async def _ok(**k):
        return "https://github.com/o/r/pull/3", ""

    import v2.orchestration.spec_pipeline as sp_facade
    monkeypatch.setattr(sp_facade, "_open_pr_after_final_approval", _ok)

    res = _run(fr.open_pr_for_zombie_milestone("m1"))
    assert res["ok"] is True
    assert res["pr_url"] == "https://github.com/o/r/pull/3"


def test_sweep_where_excludes_recent_attempts_and_capped_rows(monkeypatch):
    """The sweep's WHERE must carry the backoff clause (skip rows whose
    pr_open_last_attempt_at is within SQ_PR_OPEN_RETRY_BACKOFF_S) and
    the cap clause (skip rows at SQ_PR_OPEN_ZOMBIE_MAX_ATTEMPTS), with
    both flags actually feeding the query params."""
    import db as _db
    from v2 import recovery_agent as ra

    captured = {}

    class _Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params=None):
            captured["sql"], captured["params"] = sql, params
        def fetchall(self): return []

    monkeypatch.setattr(_db, "get_cursor", lambda: _Cur())
    monkeypatch.setenv("SQ_PR_OPEN_RETRY_BACKOFF_S", "1234")
    monkeypatch.setenv("SQ_PR_OPEN_ZOMBIE_MAX_ATTEMPTS", "5")

    out = _run(ra._reconcile_pr_open_zombies(lambda *a, **k: None))
    assert out["scanned"] == 0

    sql = captured["sql"]
    assert "m.data->>'pr_open_last_attempt_at' IS NULL" in sql
    assert "(m.data->>'pr_open_last_attempt_at')::timestamptz" in sql
    assert "COALESCE((m.data->>'pr_open_attempts')::int, 0) < %s" in sql
    # params: (grace, backoff, cap) — flags reach the query
    assert captured["params"] == (180, 1234, 5)


def test_retired_rows_never_rescanned_query_shape():
    """Retirement flips status complete→failed; the sweep only scans
    status='complete'. Pin BOTH halves so retired rows can never
    re-enter the window (the storm's forever-retry shape)."""
    import inspect

    from v2 import recovery_agent
    from v2.orchestration import finalize_recovery as fr

    sweep_src = inspect.getsource(recovery_agent._reconcile_pr_open_zombies)
    assert "m.status = 'complete'" in sweep_src

    retire_src = inspect.getsource(fr._retire_zombie)
    assert '"failed"' in retire_src
    assert "update_milestone_status" in retire_src
    assert "finalize_pr_retired" in retire_src


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
