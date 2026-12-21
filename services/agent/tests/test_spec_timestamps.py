"""test_spec_timestamps — R5.5 lifecycle stamps + the history backfill script.

Stamps are telemetry riding on real writes: one idempotent UPDATE each, in
their own cursor, never raising. Wired at the chokepoints: update_spec
(started/finished), update_milestone_status (pr_opened), the GitHub
pull_request merged webhook + epics merge_watch (merged).
"""
from __future__ import annotations

import ast
import contextlib
import importlib.util
import pathlib

import pytest

from initiatives import timestamps as ts

_AGENT = pathlib.Path(__file__).resolve().parents[1]


class _Cur:
    def __init__(self, rows=None, rowcount=1):
        self.calls, self.rows, self.rowcount = [], list(rows or []), rowcount

    def execute(self, sql, params=None):
        self.calls.append((" ".join(str(sql).split()), params))

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def fetchall(self):
        return list(self.rows)


@pytest.fixture
def fake_db(monkeypatch):
    import db as _db
    cur = _Cur()

    @contextlib.contextmanager
    def cm():
        yield cur

    monkeypatch.setattr(_db, "get_cursor", cm)
    return cur


def test_executing_stamps_started_once(fake_db):
    assert ts.stamp_spec_state("spec_1", "executing") == 1
    sql, params = fake_db.calls[0]
    assert "SET started_at = NOW()" in sql and "started_at IS NULL" in sql
    assert params == ("spec_1",)


@pytest.mark.parametrize("state", ["completed", "failed", "partial_success", "cancelled",
                                   "no_changes_needed", "completed_unverified"])
def test_terminal_stamps_finished(fake_db, state):
    ts.stamp_spec_state("spec_1", state)
    assert "SET finished_at = NOW()" in fake_db.calls[0][0]


@pytest.mark.parametrize("state", ["generating", "pending_approval", "approved", "revising", "", None])
def test_other_states_stamp_nothing(fake_db, state):
    assert ts.stamp_spec_state("spec_1", state) == 0
    assert fake_db.calls == []


def test_pr_opened_resolves_spec_via_milestone_and_never_writes_milestones(fake_db):
    ts.stamp_pr_opened_for_milestone("ms_1")
    sql, params = fake_db.calls[0]
    assert sql.startswith("UPDATE specs SET pr_opened_at = NOW()")
    assert "pr_opened_at IS NULL" in sql and "FROM milestones m JOIN todos t" in sql
    assert "UPDATE milestones" not in sql and params == ("ms_1",)


def test_merged_by_pr_url_and_by_spec(fake_db):
    ts.stamp_merged_for_pr_url(" https://github.com/o/r/pull/7 ")
    sql, params = fake_db.calls[0]
    assert "SET merged_at = COALESCE(merged_at, NOW())" in sql and "m.pr_url = %s" in sql
    assert params == ("https://github.com/o/r/pull/7",)
    ts.stamp_merged_for_spec("spec_9")
    assert "merged_at IS NULL" in fake_db.calls[1][0]


def test_db_error_is_swallowed(monkeypatch):
    import db as _db

    def boom():
        raise RuntimeError("column started_at does not exist")

    monkeypatch.setattr(_db, "get_cursor", boom)
    assert ts.stamp_spec_state("spec_1", "executing") == 0
    assert ts.stamp_merged_for_pr_url("u") == 0


# ── wiring at the real chokepoints ─────────────────────────────────────────

def test_update_spec_calls_stamp_after_state_write(monkeypatch):
    from v2 import spec as S
    row = {c: None for c in S._SPEC_COLUMNS}
    row.update(id="spec_1", state="executing")
    cur = _Cur(rows=[dict(row, state="approved"), row])

    @contextlib.contextmanager
    def cm():
        yield cur

    monkeypatch.setattr(S.db, "get_cursor", cm)
    monkeypatch.setattr(S._tr, "audit_update_state", lambda *a, **k: None)
    seen = []
    monkeypatch.setattr(ts, "stamp_spec_state", lambda sid, st: seen.append((sid, st)))
    out = S.update_spec("spec_1", state="executing")
    assert out["state"] == "executing"
    assert seen == [("spec_1", "executing")]


def test_update_spec_without_state_does_not_stamp(monkeypatch):
    from v2 import spec as S
    row = {c: None for c in S._SPEC_COLUMNS}
    row.update(id="spec_1", state="executing")
    cur = _Cur(rows=[row])

    @contextlib.contextmanager
    def cm():
        yield cur

    monkeypatch.setattr(S.db, "get_cursor", cm)
    seen = []
    monkeypatch.setattr(ts, "stamp_spec_state", lambda *a: seen.append(a))
    S.update_spec("spec_1", user_message="x")
    assert seen == []


def _fn_src(path, name):
    src = (_AGENT / path).read_text()
    for n in ast.walk(ast.parse(src)):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name:
            return ast.get_source_segment(src, n)
    raise AssertionError(f"{name} not in {path}")


def test_milestone_pr_url_write_stamps_pr_opened():
    body = _fn_src("v2/spec.py", "update_milestone_status")
    assert "stamp_pr_opened_for_milestone(milestone_id)" in body
    assert body.index("UPDATE milestones SET") < body.index("stamp_pr_opened_for_milestone")


def test_merge_webhook_and_merge_watch_stamp_merged():
    hook = _fn_src("webhooks/github.py", "handle_pull_request")
    merged_branch = hook[hook.index('elif action == "closed" and pr.get("merged")'):]
    # both webhooks share on_pr_merged (repo webhook + GitHub App webhook)
    assert "await on_pr_merged(repo, url" in merged_branch
    shared = _fn_src("webhooks/github.py", "on_pr_merged")
    assert "asyncio.to_thread(_spec_ts.stamp_merged_for_pr_url, url)" in shared
    orch = _fn_src("v2/epics/orchestrator.py", "refresh_pr_merges")
    assert 'stamp_merged_for_spec(s["spec_id"])' in orch


# ── backfill script ────────────────────────────────────────────────────────

def _load_backfill():
    p = _AGENT / "scripts" / "backfill_spec_timestamps.py"
    spec = importlib.util.spec_from_file_location("backfill_spec_ts", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Conn:
    def __init__(self, ids):
        self.ids, self.cur = ids, _BCur(ids)
        self.commits = self.rollbacks = 0

    def cursor(self):
        return self.cur

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class _BCur(_Cur):
    def __init__(self, ids):
        super().__init__(rows=[(i,) for i in ids], rowcount=2)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def fetchall(self):
        return list(self.rows)


def test_backfill_batches_and_dry_run_rolls_back():
    B = _load_backfill()
    conn = _Conn([f"spec_{i}" for i in range(5)])
    totals = B.run(conn, apply=False, batch=2)
    assert totals["specs_scanned"] == 5
    assert conn.rollbacks == 3 and conn.commits == 1  # 1 = the id read
    upd = [c for c in conn.cur.calls if c[0].startswith("UPDATE")]
    assert len(upd) == 3 * 3  # 3 columns × 3 batches
    for sql, params in upd:
        assert "IS NULL" in sql  # never overwrites a live stamp
        assert "updated_at" not in sql
        assert len(params["ids"]) <= 2
    assert any("SET LOCAL lock_timeout" in c[0] for c in conn.cur.calls)
    assert totals["started_at"] == 3 * 2


def test_backfill_apply_commits_each_batch():
    B = _load_backfill()
    conn = _Conn(["a", "b", "c"])
    B.run(conn, apply=True, batch=2)
    assert conn.commits == 1 + 2 and conn.rollbacks == 0


def test_backfill_terminal_list_matches_states():
    B = _load_backfill()
    from v2.states import SPEC_TERMINAL
    assert set(B.TERMINAL) == set(SPEC_TERMINAL)
