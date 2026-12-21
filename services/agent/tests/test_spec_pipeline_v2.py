"""
tests/test_spec_pipeline_v2.py — smoke tests for the per-todo serial pipeline.

Scenarios:
  0. External-symbol existence (prod ImportError regression guard)
  1. 1 todo / 1 project / success
  2. 1 todo / 2 projects / success           (parallel-within-todo)
  3. 3 todos / 1 project / all success       (serial-across-todos)
  4. 3 todos / 2 projects / all success      (matrix: serial × parallel)
  5. 3 todos / todo 2 partially fails → todo-atomic retry branch revert
  8. Mixed: todo 1 single-project, todo 2 multi-project
  9. Milestones don't pre-exist at approval time (lazy _ensure_milestone)
 10. Deferred-PR milestone not false-failed (2026-05-20 finalize regression)

Scenarios 6 (cancel mid-pipeline) and 7 (revise mid-pipeline) were
removed 2026-05-20 — they tested a per-todo customer-intervention gate
that the autoflow refactor deleted.

The tests mock every external touchpoint (db.session_manager,
v2.spec, v2.brain, and all `_sp.*` primitives) so the driver runs
end-to-end without touching real DBs, real LLMs, or real git.

Run with: python3 services/agent/tests/test_spec_pipeline_v2.py
"""
from __future__ import annotations

import asyncio
import os
import sys
from typing import Any

# Make `services/agent/` importable.
_HERE = os.path.dirname(os.path.abspath(__file__))
_AGENT = os.path.dirname(_HERE)
sys.path.insert(0, _AGENT)

# Import the real modules BEFORE mocking so the v2 driver's lazy
# imports of `from . import spec_pipeline as _sp` resolve against the
# real `spec_pipeline.py` (which itself imports many real names from
# v2.spec). Mocking happens via attribute injection on the LOADED
# modules below.
from v2.orchestration import spec_pipeline as _real_sp  # noqa: E402
from v2.orchestration import spec_pipeline_v2 as _v2_mod  # noqa: E402

# ═════════════════════════════════════════════════════════════════════
# Mock infrastructure
# ═════════════════════════════════════════════════════════════════════


class FakeDB:
    """In-memory state store + transcript collector."""

    def __init__(self) -> None:
        self.sessions: dict[str, dict] = {}
        self.todos: dict[str, dict] = {}
        self.milestones: dict[str, dict] = {}
        self.specs: dict[str, dict] = {}
        self.projects: dict[str, dict] = {}
        self.messages: list[tuple[str, str]] = []  # (phone, text)
        self.runs: list[dict] = []  # ordered _run_one_serial_todo invocations

    def deep_merge(self, base: dict, overlay: dict) -> dict:
        """Mirror db._deep_merge_dicts: dicts merge, lists replace."""
        if not isinstance(base, dict):
            return dict(overlay) if isinstance(overlay, dict) else overlay
        if not isinstance(overlay, dict):
            return overlay
        out = dict(base)
        for k, v in overlay.items():
            if isinstance(v, dict) and isinstance(out.get(k), dict):
                out[k] = self.deep_merge(out[k], v)
            else:
                out[k] = v
        return out

    def session_update(self, sid: str, **kwargs) -> None:
        """Mirror real `session_manager.update` semantics: writes to the
        DB-backed store ONLY. Does NOT mutate the caller's in-memory
        `session` dict. The v2 driver MUST mirror writes into its
        in-memory session dict explicitly (see `_v2_persist`)."""
        sess = self.sessions.setdefault(sid, {"id": sid, "data": {}})
        if "data" in kwargs and isinstance(kwargs["data"], dict):
            sess["data"] = self.deep_merge(sess.get("data") or {}, kwargs["data"])
        for k, v in kwargs.items():
            if k == "data":
                continue
            sess[k] = v


def make_mock_session_manager(fake_db: FakeDB):
    class _SM:
        @staticmethod
        def update(sid, **kwargs):
            fake_db.session_update(sid, **kwargs)
        @staticmethod
        def mark_delivered(sid):
            pass
        @staticmethod
        def close(sid, reason="completed"):
            fake_db.session_update(sid, state=reason)
    return _SM


def make_mock_db_module(fake_db: FakeDB):
    """Stand in for `db` module so `from db import get_cursor` (used by
    `_get_todo` for direct SQL AND the finalize lock) resolves to a stub
    that operates on our in-memory fake DB. Yields a context manager
    whose execute parses the SQL just enough to dispatch on the
    table+predicate.

    Supported queries:
      * SELECT ... FROM {todos,milestones,specs} WHERE id = %s
      * SELECT m.id, m.status FROM milestones m JOIN todos t ...
                                                 (finalize-GATE, fetchall)
      * UPDATE v2_sessions ... RETURNING ...     (finalize-lock ACQUIRE)
      * UPDATE v2_sessions SET data = (data - ...) (finalize-lock RELEASE)

    The finalize-lock pair + the JOIN finalize-gate were added to
    spec_pipeline_v2 on 2026-05-16/18; before this stub handled them,
    the ACQUIRE returned no row and the gate hit a missing `fetchall`
    → finalize always bailed and every scenario ended in
    `executing_parallel`.
    """
    import json as _json
    import types
    from contextlib import contextmanager

    class _StubCursor:
        def __init__(self):
            self._row = None
            self._rows: list = []
        def execute(self, sql: str, params=None):
            sql_l = (sql or "").lower()
            params = params or ()
            self._row = None
            self._rows = []
            if "from milestones m" in sql_l and "join todos" in sql_l and params:
                # Finalize-GATE: every milestone under this spec, via
                # the todo→spec join. Returns rows for fetchall().
                spec_id_ = params[0]
                todo_ids = {
                    tid for tid, t in fake_db.todos.items()
                    if t.get("spec_id") == spec_id_
                }
                self._rows = [
                    {"id": m["id"], "status": m.get("status")}
                    for m in fake_db.milestones.values()
                    if m.get("todo_id") in todo_ids
                ]
            elif "from todos where id" in sql_l and params:
                self._row = fake_db.todos.get(params[0])
            elif "from milestones where id" in sql_l and params:
                self._row = fake_db.milestones.get(params[0])
            elif "from specs where id" in sql_l and params:
                self._row = fake_db.specs.get(params[0])
            elif "update v2_sessions" in sql_l and "returning" in sql_l:
                # Finalize-lock ACQUIRE. params = (json_patch, sid).
                # The single-caller test never contends, so always
                # grant the lock: apply the patch to session data and
                # return the new holder.
                self._row = None
                if len(params) >= 2:
                    patch, sid_ = params[0], params[1]
                    try:
                        patch_d = _json.loads(patch) if isinstance(patch, str) else dict(patch)
                    except Exception:
                        patch_d = {}
                    sess = fake_db.sessions.setdefault(sid_, {"id": sid_, "data": {}})
                    sess["data"] = fake_db.deep_merge(sess.get("data") or {}, patch_d)
                    self._row = {"holder": patch_d.get("finalize_in_progress")}
            elif "update v2_sessions" in sql_l:
                # Finalize-lock RELEASE — clear the lock keys. params = (sid, fp).
                self._row = None
                if params:
                    sess = fake_db.sessions.get(params[0])
                    if sess and isinstance(sess.get("data"), dict):
                        sess["data"].pop("finalize_in_progress", None)
                        sess["data"].pop("finalize_started_at", None)
            else:
                self._row = None
        def fetchone(self):
            return self._row
        def fetchall(self):
            return self._rows

    @contextmanager
    def _get_cursor():
        yield _StubCursor()

    mod = types.ModuleType("db")
    mod.session_manager = make_mock_session_manager(fake_db)
    mod.get_cursor = _get_cursor
    return mod


def make_mock_v2_spec_module(fake_db: FakeDB):
    """Stand in for v2.spec so list_milestones_for_todo, get_todo, etc. work."""
    import types
    mod = types.ModuleType("v2.spec")
    mod.list_milestones_for_todo = lambda tid: [
        m for m in fake_db.milestones.values() if m.get("todo_id") == tid
    ]
    mod.list_milestones_for_spec = lambda sid: list(fake_db.milestones.values())
    mod.get_todo = lambda tid: fake_db.todos.get(tid)
    mod.get_spec = lambda sid: fake_db.specs.get(sid)
    # `get_milestone` is what the finalize DB-reconcile reads as ground
    # truth. Without it the reconcile's `from v2.spec import
    # get_milestone` raised ImportError and the reconcile silently
    # no-op'd — so the false-failure path it guards had ZERO coverage.
    mod.get_milestone = lambda mid: fake_db.milestones.get(mid)
    mod.update_milestone_status = lambda mid, status, **kw: fake_db.milestones.setdefault(
        mid, {}
    ).update({"status": status, **{k: v for k, v in kw.items() if v}})
    # `update_spec` records the spec's terminal state so tests can
    # distinguish `completed` from `partial_success` (session state is
    # COMPLETED for both — only the spec state diverges).
    mod.update_spec = lambda sid, **kw: fake_db.specs.setdefault(
        sid, {"id": sid}
    ).update(kw)
    return mod


def make_mock_brain_module(reply_intents: list[dict]):
    """Stand in for v2.brain. Each call to classify_preview_reply pops
    the next entry from reply_intents."""
    import types
    mod = types.ModuleType("v2.brain")
    queue = list(reply_intents)
    async def _classify(text):
        if queue:
            return queue.pop(0)
        return {"intent": "approved", "feedback": ""}
    mod.classify_preview_reply = _classify
    return mod


# ═════════════════════════════════════════════════════════════════════
# Test runner
# ═════════════════════════════════════════════════════════════════════


def _setup_test(
    *,
    todo_specs: list[dict],          # [{"id":..., "description":..., "milestones":[(pid, "miss")]}]
    project_names: dict[str, str],
    milestone_outcomes: dict[str, dict],  # mid -> {"ok":..., "branch":..., "files_changed":...}
    reply_intents: list[dict] | None = None,
):
    """Wire up a mock environment, return (session, spec, approved_todos,
    fake_db, captured_runs).

    `milestone_outcomes` lets each scenario override what
    _run_one_serial_todo returns per milestone.
    """
    # 2026-05-16: skip the new pre-flight infra check in tests. Test
    # scenarios use fake repos that can't actually be cloned via
    # `git ls-remote`. Prod stays gated by the check; this env var is
    # the documented opt-out for tests + emergency operator override.
    import os as _os_test
    _os_test.environ["SQ_PREFLIGHT_DISABLED"] = "true"

    fake_db = FakeDB()
    fake_db.specs["spec-1"] = {
        "id": "spec-1",
        "user_message": "Test customer message — rebuild things.",
    }
    for pid, name in project_names.items():
        fake_db.projects[pid] = {"id": pid, "name": name}
    for spec in todo_specs:
        tid = spec["id"]
        fake_db.todos[tid] = {
            "id":          tid,
            "spec_id":     "spec-1",   # finalize-gate joins milestones→todos→spec
            "description": spec["description"],
            "title":       spec.get("title", spec["description"][:40]),
            "project_ids": list({pid for pid, _ in spec["milestones"]}),
            "data":        {},
            "acceptance":  spec.get("acceptance", ""),
        }
        for pid, mid in spec["milestones"]:
            fake_db.milestones[mid] = {
                "id":            mid,
                "todo_id":       tid,
                "project_id":    pid,
                "status":        "planning",
                "plan":          "",
                "data":          {},
                "original_text": spec["description"],
                "title":         spec.get("title", spec["description"][:40]),
            }

    sid = "sess-1"
    fake_db.sessions[sid] = {
        "id":          sid,
        "phone":       "+1555-test",
        "channel":     "slack",
        "chat_id":     "+1555-test",
        "tenant_id":   "tenant-test",
        "spec_id":     "spec-1",
        "data":        {},
    }
    # Mirror prod: caller's in-memory session is a SEPARATE object from
    # the DB-side copy. Without this deepcopy, FakeDB.session_update
    # would silently mutate the caller's dict (because both references
    # point to the same dict), masking the exact bug we shipped to
    # prod 2026-05-06 ("missing v2 state — refusing to run").
    from copy import deepcopy as _dc
    caller_session = _dc(fake_db.sessions[sid])

    spec = fake_db.specs["spec-1"]
    approved_todos = [fake_db.todos[s["id"]] for s in todo_specs]

    # Patch external imports via attribute injection on the already-
    # loaded real modules. This avoids breaking the real spec_pipeline's
    # `from v2.spec import (...)` chain that ran at module load time.
    db_mod = make_mock_db_module(fake_db)
    spec_mod = make_mock_v2_spec_module(fake_db)
    brain_mod = make_mock_brain_module(reply_intents or [])
    sys.modules["db"] = db_mod

    # `from . import session_manager` resolves via the PARENT package's
    # attribute, not sys.modules. Patch both: build a stub module with
    # the SessionManager-like surface, install it under
    # `v2.orchestration.session_manager` AND attach it on the package
    # object so the in-function relative import picks it up.
    sm_stub = make_mock_session_manager(fake_db)
    import types
    _sm_module = types.ModuleType("v2.orchestration.session_manager")
    _sm_module.update = sm_stub.update
    _sm_module.mark_delivered = sm_stub.mark_delivered
    _sm_module.close = sm_stub.close
    sys.modules["v2.orchestration.session_manager"] = _sm_module
    import v2.orchestration as _v2_orch_pkg
    _v2_orch_pkg.session_manager = _sm_module

    # The v2 driver does `from v2.spec import list_milestones_for_todo, get_todo, ...`
    # at function-call time — replace sys.modules so those imports pick up our mocks.
    sys.modules["v2.spec"] = spec_mod
    sys.modules["v2.brain"] = brain_mod

    v2_mod = _v2_mod
    captured_runs: list[dict] = []

    async def fake_analyze_todo(*, session, todo, all_projects, tenant_id, wa_send, user_message=""):
        return {
            "ok":           True,
            "analysis":     f"Analysis for {todo['id']}: prior_context={'previous-todos' in user_message}",
            "model":        "fake-model",
            "rounds":       1,
        }

    def fake_write_todo_analysis(todo_id, result):
        if todo_id in fake_db.todos:
            fake_db.todos[todo_id].setdefault("data", {})["analysis"] = result.get("analysis", "")

    async def fake_plan_milestone(*, session, milestone, todo, project, wa_send, user_message=""):
        return {
            "ok":               True,
            "plan_text":        f"plan for {milestone['id']}",
            "error":            "",
            "no_diff":          False,
            "ask_user":         False,
            "blocked":          False,
            "no_diff_reason":   "",
            "ask_user_question": "",
            "blocked_reason":   "",
        }

    def fake_write_milestone_plan(mid, plan_text, error, **kw):
        if mid in fake_db.milestones:
            fake_db.milestones[mid]["plan"] = plan_text or ""

    async def fake_run_one_serial_todo(*, session, project_id, mid, ms, idx, total, prev_branch, is_last, feedback, wa_send):
        captured_runs.append({
            "milestone_id": mid,
            "project_id":   project_id,
            "todo_idx":     idx,
            "prev_branch":  prev_branch,
            "is_last":      is_last,
        })
        outcome = milestone_outcomes.get(mid, {"ok": True, "branch": f"feat/{mid}", "files_changed": ["a.py"]})
        # Mirror prod: the executor writes the milestone's terminal
        # status to its DB row. The finalize reconcile reads these rows
        # as ground truth — if we leave them at the seeded 'planning'
        # the reconcile would flip every milestone to ok=False.
        _row = fake_db.milestones.setdefault(mid, {})
        if outcome["ok"]:
            _row["status"] = "complete"
            # `deferred_pr=True` simulates the workspace_pool / gate
            # path: the executor marks the milestone complete but the
            # PR opens later, at spec finalize — so pr_url is EMPTY on
            # the DB row at reconcile time. This is the exact state
            # that the 2026-05-20 false-failure bug mis-read.
            if outcome.get("deferred_pr"):
                _row["pr_url"] = ""
            elif is_last:
                _row["pr_url"] = outcome.get("pr_url", f"https://pr/{mid}")
        else:
            _row["status"] = "failed"
            _row.setdefault("data", {})["last_error"] = outcome.get("error", "")
        return {
            "ok":             outcome["ok"],
            "milestone_id":   mid,
            "project_id":     project_id,
            "project_name":   fake_db.projects.get(project_id, {}).get("name", project_id),
            "branch":         outcome.get("branch", "") if outcome["ok"] else "",
            "preview_url":    outcome.get("preview_url", f"https://preview/{mid}") if outcome["ok"] else "",
            # deferred_pr=True → executor returns NO pr_url; the PR is
            # opened later by the finalize PR-open block.
            "pr_url":         (
                ""
                if outcome.get("deferred_pr")
                else (outcome.get("pr_url", f"https://pr/{mid}") if outcome["ok"] and is_last else "")
            ),
            "files_changed":  outcome.get("files_changed", []),
            "diff_stat":      outcome.get("diff_stat", "1 file changed, 1 +"),
            "error":          outcome.get("error", "") if not outcome["ok"] else "",
        }

    def fake_format_final_summary(results):
        ok = sum(1 for r in results if r.get("ok"))
        fail = len(results) - ok
        return f"Final: {ok} succeeded, {fail} failed across {len(results)} milestone(s)."

    def fake_get_milestone(mid):
        return fake_db.milestones.get(mid)

    def fake_update_milestone_status(mid, status=None, **kw):
        """Stand-in for `_sp.update_milestone_status`. The finalize
        PR-open + finalize-failure paths call this on the legacy
        spec_pipeline module; unmocked it falls through to real SQL."""
        if not mid:
            return
        row = fake_db.milestones.setdefault(mid, {"id": mid})
        if status:
            row["status"] = status
        for k, v in kw.items():
            if v:
                row[k] = v

    def fake_ensure_milestone(*, todo, project_id, tenant_id, workspace_id, session_id, phone):
        # Tests pre-populate milestones, so this should always find an
        # existing row. If not, return None (mirrors prod create-failure).
        for m in fake_db.milestones.values():
            if m.get("todo_id") == todo.get("id") and m.get("project_id") == project_id:
                return m
        return None

    def fake_load_projects_json(_):
        return dict(fake_db.projects)

    # Patch via attribute injection on the imported module.
    v2_mod._sp._analyze_todo = fake_analyze_todo
    v2_mod._sp._write_todo_analysis = fake_write_todo_analysis
    v2_mod._sp._plan_milestone = fake_plan_milestone
    v2_mod._sp._write_milestone_plan = fake_write_milestone_plan
    v2_mod._sp._run_one_serial_todo = fake_run_one_serial_todo
    v2_mod._sp._format_final_summary = fake_format_final_summary
    v2_mod._sp.get_milestone = fake_get_milestone
    v2_mod._sp.update_milestone_status = fake_update_milestone_status
    v2_mod._sp._ensure_milestone = fake_ensure_milestone
    v2_mod._sp._load_projects_json = fake_load_projects_json
    v2_mod._sp.STATE_FAILED = "failed"
    v2_mod._sp.STATE_COMPLETED = "completed"
    v2_mod._sp.STATE_EXECUTING_PARALLEL = "executing_parallel"
    v2_mod._sp.STATE_AWAITING_PREVIEW_APPROVAL = "awaiting_preview_approval"

    # Capture wa_send calls.
    async def wa_send(phone, text, channel, chat_id):
        fake_db.messages.append((phone, text))

    return {
        "v2": v2_mod,
        # Hand the caller a DIFFERENT object than fake_db.sessions[sid]
        # so DB writes don't accidentally mutate the in-memory copy.
        # Tests that need to re-fetch from "DB" must call fake_db.sessions[sid]
        # explicitly (mirroring prod where you'd call get_v2_session_by_id).
        "session": caller_session,
        "spec": spec,
        "approved_todos": approved_todos,
        "fake_db": fake_db,
        "captured_runs": captured_runs,
        "wa_send": wa_send,
    }


# ═════════════════════════════════════════════════════════════════════
# Assertion helpers
# ═════════════════════════════════════════════════════════════════════


def assert_eq(actual: Any, expected: Any, label: str) -> None:
    if actual != expected:
        print(f"  ❌ {label}: expected {expected!r}, got {actual!r}")
        raise AssertionError(label)
    print(f"  ✅ {label}")


def assert_true(cond: bool, label: str) -> None:
    if not cond:
        print(f"  ❌ {label}")
        raise AssertionError(label)
    print(f"  ✅ {label}")


def transcript(fake_db: FakeDB) -> str:
    return "\n".join(t for _, t in fake_db.messages)


# ═════════════════════════════════════════════════════════════════════
# Scenarios
# ═════════════════════════════════════════════════════════════════════


async def scenario_1_one_todo_one_project():
    print("\n=== scenario 1: 1 todo / 1 project / success ===")
    ctx = _setup_test(
        todo_specs=[
            {"id": "t1", "description": "do thing on A", "milestones": [("pA", "m-t1-A")]},
        ],
        project_names={"pA": "ProjectA"},
        milestone_outcomes={
            "m-t1-A": {"ok": True, "branch": "feat/A-t1", "preview_url": "https://A1"},
        },
        reply_intents=[{"intent": "approved", "feedback": ""}],
    )
    v2 = ctx["v2"]
    await v2.run_per_todo_pipeline_serial_v2(
        session=ctx["session"], spec=ctx["spec"],
        approved_todos=ctx["approved_todos"], wa_send=ctx["wa_send"],
    )
    # After todo 1 ran, we're parked. Simulate the customer's ✅ reply.
    fresh = ctx["fake_db"].sessions["sess-1"]
    await v2.on_preview_reply_v2(
        session=fresh, text="✅", wa_send=ctx["wa_send"],
        channel="slack", chat_id="+1555-test",
    )
    await asyncio.sleep(0.05)  # let asyncio.create_task drain

    runs = ctx["captured_runs"]
    assert_eq(len(runs), 1, "one milestone executed")
    assert_eq(runs[0]["is_last"], True, "is_last=True (only project, only todo)")
    assert_eq(ctx["fake_db"].sessions["sess-1"]["state"], "completed",
              "session ends in completed")
    assert_true("Final: 1 succeeded, 0 failed across 1 milestone(s)." in transcript(ctx["fake_db"]),
                "final rollup message sent")


async def scenario_2_one_todo_two_projects():
    print("\n=== scenario 2: 1 todo / 2 projects / success (parallel within) ===")
    ctx = _setup_test(
        todo_specs=[
            {"id": "t1", "description": "cross-stack",
             "milestones": [("pA", "m-t1-A"), ("pB", "m-t1-B")]},
        ],
        project_names={"pA": "Backend", "pB": "Frontend"},
        milestone_outcomes={
            "m-t1-A": {"ok": True, "branch": "feat/A-t1"},
            "m-t1-B": {"ok": True, "branch": "feat/B-t1"},
        },
        reply_intents=[{"intent": "approved", "feedback": ""}],
    )
    v2 = ctx["v2"]
    await v2.run_per_todo_pipeline_serial_v2(
        session=ctx["session"], spec=ctx["spec"],
        approved_todos=ctx["approved_todos"], wa_send=ctx["wa_send"],
    )
    await v2.on_preview_reply_v2(
        session=ctx["fake_db"].sessions["sess-1"], text="ok",
        wa_send=ctx["wa_send"], channel="slack", chat_id="+1555-test",
    )
    await asyncio.sleep(0.05)

    runs = ctx["captured_runs"]
    assert_eq(len(runs), 2, "both milestones executed")
    pids_run = {r["project_id"] for r in runs}
    assert_eq(pids_run, {"pA", "pB"}, "both projects covered")
    last_flags = [r["is_last"] for r in runs]
    assert_true(all(last_flags), "is_last=True for both (last todo for each project)")
    assert_eq(ctx["fake_db"].sessions["sess-1"]["state"], "completed",
              "session completed")


async def scenario_3_three_todos_one_project():
    print("\n=== scenario 3: 3 todos / 1 project / serial chain ===")
    ctx = _setup_test(
        todo_specs=[
            {"id": "t1", "description": "todo 1", "milestones": [("pA", "m1")]},
            {"id": "t2", "description": "todo 2", "milestones": [("pA", "m2")]},
            {"id": "t3", "description": "todo 3", "milestones": [("pA", "m3")]},
        ],
        project_names={"pA": "ProjectA"},
        milestone_outcomes={
            "m1": {"ok": True, "branch": "feat/A-t1"},
            "m2": {"ok": True, "branch": "feat/A-t2"},
            "m3": {"ok": True, "branch": "feat/A-t3"},
        },
        reply_intents=[
            {"intent": "approved", "feedback": ""},  # after todo 1
            {"intent": "approved", "feedback": ""},  # after todo 2
            {"intent": "approved", "feedback": ""},  # after todo 3
        ],
    )
    v2 = ctx["v2"]
    await v2.run_per_todo_pipeline_serial_v2(
        session=ctx["session"], spec=ctx["spec"],
        approved_todos=ctx["approved_todos"], wa_send=ctx["wa_send"],
    )
    # Drain three approvals.
    for _ in range(3):
        await v2.on_preview_reply_v2(
            session=ctx["fake_db"].sessions["sess-1"], text="ok",
            wa_send=ctx["wa_send"], channel="slack", chat_id="+1555-test",
        )
        await asyncio.sleep(0.05)

    runs = ctx["captured_runs"]
    assert_eq(len(runs), 3, "three milestones executed")
    assert_eq([r["todo_idx"] for r in runs], [0, 1, 2], "todos ran in order 0→1→2")
    assert_eq(runs[0]["prev_branch"], "", "todo 1 branches from main (empty prev)")
    assert_eq(runs[1]["prev_branch"], "feat/A-t1", "todo 2 branches from todo 1's branch")
    assert_eq(runs[2]["prev_branch"], "feat/A-t2", "todo 3 branches from todo 2's branch")
    assert_eq([r["is_last"] for r in runs], [False, False, True],
              "is_last only on the LAST todo for project A")
    assert_eq(ctx["fake_db"].sessions["sess-1"]["state"], "completed",
              "session completed")


async def scenario_4_three_todos_two_projects():
    print("\n=== scenario 4: 3 todos × 2 projects matrix ===")
    ctx = _setup_test(
        todo_specs=[
            {"id": "t1", "description": "todo 1",
             "milestones": [("pA", "m1A"), ("pB", "m1B")]},
            {"id": "t2", "description": "todo 2",
             "milestones": [("pA", "m2A"), ("pB", "m2B")]},
            {"id": "t3", "description": "todo 3",
             "milestones": [("pA", "m3A"), ("pB", "m3B")]},
        ],
        project_names={"pA": "Backend", "pB": "Frontend"},
        milestone_outcomes={
            "m1A": {"ok": True, "branch": "feat/A-t1"},
            "m1B": {"ok": True, "branch": "feat/B-t1"},
            "m2A": {"ok": True, "branch": "feat/A-t2"},
            "m2B": {"ok": True, "branch": "feat/B-t2"},
            "m3A": {"ok": True, "branch": "feat/A-t3"},
            "m3B": {"ok": True, "branch": "feat/B-t3"},
        },
        reply_intents=[{"intent": "approved", "feedback": ""}] * 3,
    )
    v2 = ctx["v2"]
    await v2.run_per_todo_pipeline_serial_v2(
        session=ctx["session"], spec=ctx["spec"],
        approved_todos=ctx["approved_todos"], wa_send=ctx["wa_send"],
    )
    for _ in range(3):
        await v2.on_preview_reply_v2(
            session=ctx["fake_db"].sessions["sess-1"], text="ok",
            wa_send=ctx["wa_send"], channel="slack", chat_id="+1555-test",
        )
        await asyncio.sleep(0.05)

    runs = ctx["captured_runs"]
    assert_eq(len(runs), 6, "six milestones executed (3 todos × 2 projects)")

    # Group runs by project to check chain ordering.
    by_proj: dict[str, list[dict]] = {}
    for r in runs:
        by_proj.setdefault(r["project_id"], []).append(r)
    for pid in ("pA", "pB"):
        proj_runs = by_proj[pid]
        assert_eq(len(proj_runs), 3, f"project {pid}: 3 runs")
        assert_eq([r["todo_idx"] for r in proj_runs], [0, 1, 2],
                  f"project {pid}: todos in order")
        # is_last only on the LAST run for this project (todo idx 2).
        assert_eq([r["is_last"] for r in proj_runs], [False, False, True],
                  f"project {pid}: is_last only on todo 2")
    assert_eq(ctx["fake_db"].sessions["sess-1"]["state"], "completed", "session completed")


async def scenario_5_partial_failure_atomic_retry():
    """Todo 2 partially fails — project B's milestone fails, project A's
    succeeds.

    The pipeline does TODO-ATOMIC retry: when ANY milestone in a todo
    fails, the whole todo is rolled back and EVERY project's branch
    tracker reverts to the end of the previous todo — including the
    project whose milestone succeeded (spec_pipeline_v2 ~L2743). So
    todo 3 branches from todo 1 for BOTH projects.

    (This scenario used to test a per-todo "customer skips the failed
    todo" gate. That gate was removed when the pipeline moved to
    autoflow — spec approval is now the only customer gate. What
    remains worth testing is the atomic-retry branch-revert.)
    """
    print("\n=== scenario 5: todo 2 partial fail / atomic-retry branch revert ===")
    ctx = _setup_test(
        todo_specs=[
            {"id": "t1", "description": "todo 1",
             "milestones": [("pA", "m1A"), ("pB", "m1B")]},
            {"id": "t2", "description": "todo 2",
             "milestones": [("pA", "m2A"), ("pB", "m2B")]},
            {"id": "t3", "description": "todo 3",
             "milestones": [("pA", "m3A"), ("pB", "m3B")]},
        ],
        project_names={"pA": "Backend", "pB": "Frontend"},
        milestone_outcomes={
            "m1A": {"ok": True, "branch": "feat/A-t1"},
            "m1B": {"ok": True, "branch": "feat/B-t1"},
            "m2A": {"ok": True, "branch": "feat/A-t2"},     # A succeeds
            "m2B": {"ok": False, "error": "build failed"},  # B fails → todo 2 fails
            "m3A": {"ok": True, "branch": "feat/A-t3"},
            "m3B": {"ok": True, "branch": "feat/B-t3"},
        },
        reply_intents=[{"intent": "approved", "feedback": ""}] * 3,
    )
    v2 = ctx["v2"]
    await v2.run_per_todo_pipeline_serial_v2(
        session=ctx["session"], spec=ctx["spec"],
        approved_todos=ctx["approved_todos"], wa_send=ctx["wa_send"],
    )
    # Autoflow runs every todo in one pass; drain any trailing tasks.
    for _ in range(3):
        await v2.on_preview_reply_v2(
            session=ctx["fake_db"].sessions["sess-1"], text="ok",
            wa_send=ctx["wa_send"], channel="slack", chat_id="+1555-test",
        )
        await asyncio.sleep(0.05)

    runs = ctx["captured_runs"]
    by_proj: dict[str, list[dict]] = {}
    for r in runs:
        by_proj.setdefault(r["project_id"], []).append(r)
    a_runs = by_proj["pA"]
    b_runs = by_proj["pB"]

    assert_eq(len(b_runs), 3, "project B: 3 runs (todo 2 failed but todo 3 still ran)")
    # Todo 2 failed (m2B) → atomic retry reverted BOTH projects' branch
    # trackers to end-of-todo-1. Todo 3 branches from todo 1 for both.
    assert_eq(b_runs[2]["prev_branch"], "feat/B-t1",
              "project B: todo 3 branches from todo 1 (todo 2 failed)")
    assert_eq(a_runs[2]["prev_branch"], "feat/A-t1",
              "project A: todo 3 ALSO branches from todo 1 — a failed todo "
              "reverts EVERY project's tracker, not just the failed one")
    assert_eq(ctx["fake_db"].sessions["sess-1"]["state"], "completed", "session completed")


async def scenario_9_milestones_not_preexisting():
    """Regression for 2026-05-06 prod incident:
    'Task complete — 0 PR(s) opened covering 0 milestone(s)'
    fired because milestones do NOT exist at spec-approval time —
    they're created lazily by the legacy plans arm. The v2 driver
    must call _ensure_milestone up front."""
    print("\n=== scenario 9: milestones don't pre-exist (prod regression) ===")
    ctx = _setup_test(
        todo_specs=[
            {"id": "t1", "description": "todo 1", "milestones": [("pA", "m1")]},
            {"id": "t2", "description": "todo 2", "milestones": [("pA", "m2")]},
        ],
        project_names={"pA": "ProjectA"},
        milestone_outcomes={
            "m1": {"ok": True, "branch": "feat/A-t1"},
            "m2": {"ok": True, "branch": "feat/A-t2"},
        },
        reply_intents=[{"intent": "approved"}, {"intent": "approved"}],
    )
    # Wipe the pre-populated milestones — simulate prod where milestones
    # don't exist at spec-approval time. The v2 driver MUST create them
    # via _ensure_milestone before iterating.
    saved_milestones = dict(ctx["fake_db"].milestones)
    ctx["fake_db"].milestones.clear()

    # Make _ensure_milestone restore them on demand (mirrors create_milestone_for_todo).
    def fake_ensure_milestone_create(*, todo, project_id, tenant_id, workspace_id, session_id, phone):
        for mid, m in saved_milestones.items():
            if m.get("todo_id") == todo.get("id") and m.get("project_id") == project_id:
                ctx["fake_db"].milestones[mid] = m
                return m
        return None
    ctx["v2"]._sp._ensure_milestone = fake_ensure_milestone_create

    await ctx["v2"].run_per_todo_pipeline_serial_v2(
        session=ctx["session"], spec=ctx["spec"],
        approved_todos=ctx["approved_todos"], wa_send=ctx["wa_send"],
    )
    for _ in range(2):
        await ctx["v2"].on_preview_reply_v2(
            session=ctx["fake_db"].sessions["sess-1"], text="ok",
            wa_send=ctx["wa_send"], channel="slack", chat_id="+1555-test",
        )
        await asyncio.sleep(0.05)

    runs = ctx["captured_runs"]
    assert_eq(len(runs), 2, "both milestones executed (created lazily by _ensure_milestone)")
    assert_eq(ctx["fake_db"].sessions["sess-1"]["state"], "completed", "session completed")


async def scenario_8_mixed_project_counts():
    print("\n=== scenario 8: todo 1 single-project + todo 2 multi-project ===")
    ctx = _setup_test(
        todo_specs=[
            {"id": "t1", "description": "single", "milestones": [("pA", "m1A")]},
            {"id": "t2", "description": "multi",
             "milestones": [("pA", "m2A"), ("pB", "m2B")]},
        ],
        project_names={"pA": "A", "pB": "B"},
        milestone_outcomes={
            "m1A": {"ok": True, "branch": "feat/A-t1"},
            "m2A": {"ok": True, "branch": "feat/A-t2"},
            "m2B": {"ok": True, "branch": "feat/B-t2"},
        },
        reply_intents=[{"intent": "approved", "feedback": ""}, {"intent": "approved", "feedback": ""}],
    )
    v2 = ctx["v2"]
    await v2.run_per_todo_pipeline_serial_v2(
        session=ctx["session"], spec=ctx["spec"],
        approved_todos=ctx["approved_todos"], wa_send=ctx["wa_send"],
    )
    for _ in range(2):
        await v2.on_preview_reply_v2(
            session=ctx["fake_db"].sessions["sess-1"], text="ok",
            wa_send=ctx["wa_send"], channel="slack", chat_id="+1555-test",
        )
        await asyncio.sleep(0.05)

    runs = ctx["captured_runs"]
    assert_eq(len(runs), 3, "3 milestones: 1 in t1 + 2 in t2")
    # Project A: appears in t1 AND t2. Project B: only in t2.
    by_proj: dict[str, list[dict]] = {}
    for r in runs:
        by_proj.setdefault(r["project_id"], []).append(r)
    a_runs = by_proj["pA"]
    b_runs = by_proj["pB"]
    assert_eq(len(a_runs), 2, "project A: 2 runs (t1 + t2)")
    assert_eq(len(b_runs), 1, "project B: 1 run (only t2)")
    # is_last for A: only on t2 (the last todo touching A).
    assert_eq([r["is_last"] for r in a_runs], [False, True],
              "project A: is_last only on t2")
    # is_last for B: True (its only run, last touch).
    assert_eq(b_runs[0]["is_last"], True, "project B: is_last on its only run")
    # t2's project A run branches from t1's project A branch.
    assert_eq(a_runs[1]["prev_branch"], "feat/A-t1",
              "project A: t2 branches from t1's branch")
    # t2's project B run starts fresh (no prev_branch — B wasn't in t1).
    assert_eq(b_runs[0]["prev_branch"], "",
              "project B: t2 branches from empty (B wasn't in t1)")


async def scenario_10_deferred_pr_not_false_failed():
    """Regression for the 2026-05-20 false-failure incident.

    spec_48c29e3588c343ec succeeded — PR Example-Academy/v1API#77
    opened — but the customer summary said "❌ Backend v1 — failed,
    0 PRs opened".

    Root cause: the finalize DB-reconcile runs BEFORE the PR-open
    step. On the deferred-PR path the milestone's DB row is
    status='complete' with pr_url EMPTY at reconcile time (the PR is
    opened later, at finalize). The old reconcile required a non-empty
    pr_url to call the milestone ok → flipped every healthy deferred
    milestone to ok=False → false failure in the summary.

    Setup: the milestone DB row ends 'complete' with an empty pr_url
    (deferred_pr=True); the in-memory result is ok=True with a pr_url.
    The fixed reconcile keys ok-ness on DB STATUS only.

    With the bug present this scenario fails: the reconcile flips
    ok→False, the spec finalizes 'partial_success', and the summary
    reports "1 failed".
    """
    print("\n=== scenario 10: deferred-PR milestone not false-failed ===")
    ctx = _setup_test(
        todo_specs=[
            {"id": "t1", "description": "fix quiz info endpoint",
             "milestones": [("pA", "m1")]},
        ],
        project_names={"pA": "Backend v1"},
        milestone_outcomes={
            # deferred_pr=True → executor returns NO pr_url and the DB
            # row ends 'complete' with pr_url empty. The PR is opened
            # later by the finalize PR-open block — exactly the state
            # the reconcile mis-read.
            "m1": {"ok": True, "branch": "feat/A-t1", "deferred_pr": True},
        },
        reply_intents=[{"intent": "approved", "feedback": ""}],
    )
    v2 = ctx["v2"]

    # Enable the finalize PR-open path so the reconcile→PR-open ordering
    # that the bug lives in actually executes. Mock the PR-open + billing
    # primitives — we only care that the PR opens and the milestone is
    # then NOT reported as a failure.
    _PR_URL = "https://github.com/Example-Academy/v1API/pull/77"
    v2._sp.preview_gate_before_pr_enabled = lambda: True

    async def fake_open_pr(*, session, project_id, project, mid, branch,
                           final_result, spec_title=""):
        ctx["fake_db"].milestones.setdefault(mid, {})["pr_url"] = _PR_URL
        return _PR_URL, ""
    v2._sp._open_pr_after_final_approval = fake_open_pr
    v2._sp._emit_billing_event_for_approved_pr = (
        lambda **kw: None
    )

    await v2.run_per_todo_pipeline_serial_v2(
        session=ctx["session"], spec=ctx["spec"],
        approved_todos=ctx["approved_todos"], wa_send=ctx["wa_send"],
    )
    await v2.on_preview_reply_v2(
        session=ctx["fake_db"].sessions["sess-1"], text="✅",
        wa_send=ctx["wa_send"], channel="slack", chat_id="+1555-test",
    )
    await asyncio.sleep(0.05)

    # The PR opened at finalize → the milestone IS a success.
    m1_row = ctx["fake_db"].milestones["m1"]
    assert_eq(m1_row.get("status"), "complete", "milestone DB row is 'complete'")
    assert_eq(m1_row.get("pr_url") or "", _PR_URL, "PR opened at finalize")

    # The fix: a complete milestone whose pr_url was empty at reconcile
    # time must NOT be reported as a failure.
    assert_eq(ctx["fake_db"].specs["spec-1"].get("state"), "completed",
              "spec finalizes 'completed' — not a false 'partial_success'")
    assert_true("0 failed" in transcript(ctx["fake_db"]),
                "summary reports 0 failures (milestone not false-failed)")


async def scenario_11_analysis_failure_hard_stops():
    """Regression for PR #80 (2026-05-20): analysis returned ok=False
    (empty / GATE-1-blocked / model chain exhausted), but the pipeline
    fell through to planning + execution anyway — the planner
    fabricated a root cause and a wrong PR shipped.

    The hard-stop: a failed analysis must fail the whole todo with the
    reason — the executor must NOT run.
    """
    print("\n=== scenario 11: analysis failure hard-stops the pipeline ===")
    ctx = _setup_test(
        todo_specs=[
            {"id": "t1", "description": "fix the scorm syntax error",
             "milestones": [("pA", "m1")]},
        ],
        project_names={"pA": "Backend v1"},
        milestone_outcomes={"m1": {"ok": True, "branch": "feat/A-t1"}},
        reply_intents=[{"intent": "approved", "feedback": ""}],
    )
    v2 = ctx["v2"]

    # Override analysis to FAIL — every model in the chain exhausted.
    async def fake_analyze_fail(*, session, todo, all_projects,
                                tenant_id, wa_send, user_message=""):
        return {
            "todo_id": todo["id"],
            "ok": False,
            "analysis": "",
            "error": "analysis could not be completed after 3 attempt(s) "
                     "— the model produced no usable diagnosis",
            "model": "",
            "rounds": 0,
        }
    v2._sp._analyze_todo = fake_analyze_fail

    await v2.run_per_todo_pipeline_serial_v2(
        session=ctx["session"], spec=ctx["spec"],
        approved_todos=ctx["approved_todos"], wa_send=ctx["wa_send"],
    )
    await asyncio.sleep(0.05)

    # THE regression guard for PR #80: analysis failed → the executor
    # must NEVER run. No execution = no fabricated plan = no wrong PR.
    # (Holds across the auto-retries too — each re-attempt re-hits the
    # failed analysis and hard-stops again; the executor stays at 0.)
    assert_eq(len(ctx["captured_runs"]), 0,
              "executor did NOT run — analysis failure hard-stopped the todo")


# ═════════════════════════════════════════════════════════════════════
# Runner
# ═════════════════════════════════════════════════════════════════════


async def scenario_0_external_symbol_existence():
    """Every external symbol the v2 module imports must exist on the
    REAL module — not just on our mocks. This is the regression for
    the prod ImportError class of bugs we shipped repeatedly:

      - 2026-05-06 #1: `from db import session_manager` (wrong path,
        the real `db.py` doesn't expose that name)
      - 2026-05-06 #2: `from v2.spec import get_todo` (function never
        existed in the real module)

    Both passed all 8 scenarios because the mocks invented the names.
    This check imports each external symbol from the REAL module, so
    a typo or made-up name fails before any scenario runs.
    """
    print("\n=== scenario 0: external symbol existence (prod regression) ===")
    # Drop our mocked sys.modules so we hit the REAL modules.
    for stale in (
        "db", "v2.spec", "v2.brain",
        "v2.orchestration.session_manager",
    ):
        sys.modules.pop(stale, None)

    # Re-import each real module's symbols the v2 driver names. If any
    # are missing, the import itself raises and the test fails.
    from db import get_cursor  # noqa: F401
    from v2.brain import classify_preview_reply  # noqa: F401
    from v2.orchestration import session_manager as _real_sm
    from v2.spec import (  # noqa: F401
        get_milestone,
        get_spec,
        list_milestones_for_todo,
        update_milestone_status,
        update_spec,
    )
    # `_sp.*` symbols the v2 driver composes — these are attributes on
    # the legacy spec_pipeline module, not separate imports, but the
    # driver's getattr access will fail at runtime if they're renamed.
    for attr in (
        "_analyze_todo",
        "_write_todo_analysis",
        "_plan_milestone",
        "_write_milestone_plan",
        "_run_one_serial_todo",
        "_format_final_summary",
        "get_milestone",
        "_ensure_milestone",
        "_load_projects_json",
        "STATE_FAILED",
        "STATE_COMPLETED",
        "STATE_EXECUTING_PARALLEL",
        "STATE_AWAITING_PREVIEW_APPROVAL",
    ):
        if not hasattr(_real_sp, attr):
            raise AssertionError(
                f"spec_pipeline.{attr} does not exist on the real module — "
                f"v2 driver calls _sp.{attr} and would crash at runtime"
            )
    # session_manager.update is what _v2_persist calls. Verify.
    if not callable(getattr(_real_sm, "update", None)):
        raise AssertionError(
            "v2.orchestration.session_manager.update is missing — "
            "_v2_persist would crash at runtime"
        )
    print("  ✅ all external symbols resolve on real modules")


SCENARIOS = [
    scenario_0_external_symbol_existence,
    scenario_1_one_todo_one_project,
    scenario_2_one_todo_two_projects,
    scenario_3_three_todos_one_project,
    scenario_4_three_todos_two_projects,
    scenario_5_partial_failure_atomic_retry,
    scenario_8_mixed_project_counts,
    scenario_9_milestones_not_preexisting,
    scenario_10_deferred_pr_not_false_failed,
    scenario_11_analysis_failure_hard_stops,
    # scenario 6 (cancel mid-pipeline) and 7 (revise mid-pipeline) were
    # removed 2026-05-20: both tested a per-todo customer-intervention
    # gate that the autoflow refactor deleted. `run_per_todo_pipeline_
    # serial_v2` runs every todo in one pass — there is no mid-pipeline
    # pause for a cancel/revise reply to land. Spec-level cancel/revise
    # lives behind a different entry point and needs its own harness.
]


async def main() -> int:
    failed: list[str] = []
    for scen in SCENARIOS:
        try:
            await scen()
        except AssertionError as e:
            failed.append(f"{scen.__name__}: {e}")
        except Exception as e:
            failed.append(f"{scen.__name__}: {type(e).__name__}: {e}")
            import traceback
            traceback.print_exc()
    print("\n" + "=" * 60)
    if failed:
        print(f"❌ {len(failed)} scenario(s) failed:")
        for f in failed:
            print(f"   - {f}")
        return 1
    print(f"✅ All {len(SCENARIOS)} scenarios passed.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
