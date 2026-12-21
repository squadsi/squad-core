"""Regression: an auto-retry must DISCARD the failed attempt's local commit
(2026-09-05 spec_808273e3 "Couldn't finish — no pull request was opened";
2026-09-04 spec_89e4290 todo 2, three redos two minutes apart).

Live trace (serial path, first todo in the project):
  16:24:52  executor commits d28e1243 (1 file) on the spec-pool branch
  16:24:59  route_coherence (mode=apply) flips the todo to a re-do
  16:24:59  retry-reset: no last_good SHA, no pushed branch → cleanup_workspace
            → "SKIPPED — sibling milestone still alive (recent heartbeat)"
            (the "sibling" was the failed todo's OWN milestone)
  16:25:13  retry reuses the workspace at head=d28e1243 → executor sees the
            work done → "[GATE 3] BLOCKED: execution produced 0 file changes"
  16:27:41  attempt 3 same → finalize: "ok=False AND no commit_sha; nothing to
            push" → cleanup ok → the real fix from attempt 1 is gone.

The DAG-parallel path had the same hole via `reset_to_head` (keeps HEAD, i.e.
the rejected commit).

Pinned here:
  1. `_has_live_sibling(..., exclude_todo_id=X)` ignores X's own milestones and
     still sees genuine siblings; without the argument the query is unchanged.
  2. `cleanup_workspace(..., exclude_todo_id=X)` passes the exclusion through
     and deletes the dir when nothing else is live.
  3. Both retry paths pass the todo being retried as the exclusion; the DAG
     path no longer uses `reset_to_head` for a project without a pushed branch.
"""
from __future__ import annotations

import contextlib
import inspect
import os

from v2 import workspace_pool as wp


class _Cur:
    def __init__(self, rows_by_exclusion):
        self.calls = []
        self._rows = rows_by_exclusion

    def execute(self, sql, params=None):
        self.calls.append((" ".join(sql.split()), params))

    def fetchone(self):
        sql, params = self.calls[-1]
        excl = params[3] if len(params) > 3 else ""
        return self._rows(excl)


def _install_db(monkeypatch, cur):
    import db as _db

    @contextlib.contextmanager
    def _gc():
        yield cur

    monkeypatch.setattr(_db, "get_cursor", _gc, raising=False)


# ── 1. the guard ───────────────────────────────────────────────────────

def test_guard_excludes_the_retried_todo_but_keeps_real_siblings(monkeypatch):
    # The DB "has a live milestone" for todo t_failed only; a genuine sibling
    # would be a row that survives the exclusion.
    def rows(excl):
        return None if excl == "t_failed" else (1,)

    cur = _Cur(rows)
    _install_db(monkeypatch, cur)
    assert wp._has_live_sibling("spec_1", "proj_1") is True
    assert wp._has_live_sibling("spec_1", "proj_1", exclude_todo_id="t_failed") is False
    assert wp._has_live_sibling("spec_1", "proj_1", exclude_todo_id="t_other") is True

    sql, params = cur.calls[-1]
    assert "m.todo_id <> %s" in sql
    assert params[0] == "proj_1" and params[1] == "spec_1"
    assert params[3] == "t_other" and params[4] == "t_other"


def test_guard_without_exclusion_sends_empty_marker(monkeypatch):
    cur = _Cur(lambda excl: None)
    _install_db(monkeypatch, cur)
    wp._has_live_sibling("spec_1", "proj_1")
    _, params = cur.calls[-1]
    assert params[3] == "" and params[4] == ""


# ── 2. cleanup passes the exclusion through and deletes ────────────────

def test_cleanup_workspace_with_exclusion_deletes_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(wp, "_WORKSPACES_ROOT", str(tmp_path))
    ws = wp.workspace_path("spec_x", "proj_y")
    os.makedirs(ws, exist_ok=True)
    with open(os.path.join(ws, "rejected.txt"), "w") as fh:
        fh.write("failed attempt's commit lives here")

    seen = {}

    def _fake_guard(spec_id, project_id, exclude_todo_id=""):
        seen["args"] = (spec_id, project_id, exclude_todo_id)
        return exclude_todo_id != "t_failed"  # only the retried todo is "live"

    monkeypatch.setattr(wp, "_has_live_sibling", _fake_guard)

    wp.cleanup_workspace("spec_x", "proj_y")            # legacy call: guard blocks
    assert os.path.isdir(ws)
    wp.cleanup_workspace("spec_x", "proj_y", exclude_todo_id="t_failed")
    assert seen["args"] == ("spec_x", "proj_y", "t_failed")
    assert not os.path.exists(ws)


# ── 3. both retry paths use it ─────────────────────────────────────────

def test_serial_retry_reset_excludes_the_failed_todo():
    from v2.orchestration import spec_pipeline_v2 as sp2
    src = inspect.getsource(sp2._after_todo_pipeline_result_v2)
    # cleanup_workspace is now run off the event loop (asyncio.to_thread);
    # verify the exclusion kwarg is still passed through.
    assert "_ws_pool.cleanup_workspace" in src and "exclude_todo_id=todo_id_failed" in src


def test_dag_retry_prepare_discards_clone_instead_of_reset_to_head():
    from v2.orchestration import spec_pipeline_v2 as sp2
    src = inspect.getsource(sp2._parallel_prepare_retry)
    # cleanup_workspace is now run off the event loop (asyncio.to_thread);
    # verify the exclusion kwarg is still passed through.
    assert "_ws_pool.cleanup_workspace" in src and "exclude_todo_id=todo_id" in src
    assert "_ws_pool.reset_to_head(" not in src
    # the pushed-branch path (earlier todo in this project succeeded) is kept
    assert "_lheavy_ensure_workspace(" in src and "force=True" in src
