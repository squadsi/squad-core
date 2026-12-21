"""Project steps move on when their spec does (initiatives/step_kick.py)."""
import asyncio

from initiatives import execution, merge_sync, step_kick

T, I = "tenant_x", "ini_x"


class _DB:
    def __init__(self, rows):
        self.rows, self.q = rows, []

    def fetch_one(self, sql, params=()):
        self.q.append((sql, params))
        for key, row in self.rows.items():
            if key in sql:
                return row
        return None


def _env(monkeypatch, rows, on="on"):
    kicks = []
    db = _DB(rows)
    monkeypatch.setattr(step_kick, "_db", lambda: db)
    monkeypatch.setattr(merge_sync, "kick", lambda t, i, why: kicks.append((t, i, why)))
    return kicks, db


def test_project_epic_session_at_approve_gate_kicks_the_tick(monkeypatch):
    kicks, _ = _env(monkeypatch, {"v2_sessions": {"phone": "epic:29:93"},
                                  "FROM epics": {"tenant_id": T, "initiative_id": I}})
    assert step_kick.on_session_state("sess1", "spec_pending_approval")
    assert kicks == [(T, I, "approve:sess1")]


def test_planner_park_kicks_once_per_park(monkeypatch):
    kicks, _ = _env(monkeypatch, {"v2_sessions": {"phone": "epic:29:94"},
                                  "FROM epics": {"tenant_id": T, "initiative_id": I}})
    monkeypatch.setattr(step_kick.time, "time", lambda: 1000.0)
    assert step_kick.on_session_state("sess9", "spec_awaiting_planner_answer")
    assert kicks == [(T, I, "planner:sess9:1000")]


def test_other_states_and_non_epic_sessions_do_not_touch_the_db(monkeypatch):
    kicks, db = _env(monkeypatch, {"v2_sessions": {"phone": "+15550001"}})
    assert not step_kick.on_session_state("sess1", "executing")
    assert db.q == []                                    # no query for ordinary states
    assert not step_kick.on_session_state("sess1", "spec_pending_approval")
    assert kicks == []


def test_classic_epic_without_project_is_not_kicked(monkeypatch):
    kicks, _ = _env(monkeypatch, {"v2_sessions": {"phone": "epic:5:9"},
                                  "FROM epics": {"tenant_id": T, "initiative_id": None}})
    assert not step_kick.on_session_state("s", "spec_pending_approval")
    assert kicks == []


def test_terminal_spec_of_a_project_step_kicks(monkeypatch):
    kicks, _ = _env(monkeypatch, {"FROM epics": {"tenant_id": T, "initiative_id": I}})
    assert step_kick.on_spec_terminal({"id": "spec_1", "phone": "epic:29:93"})
    assert kicks == [(T, I, "done:spec_1")]
    assert not step_kick.on_spec_terminal({"id": "spec_2", "phone": "+1555"})


def test_db_error_never_raises(monkeypatch):
    class Boom:
        def fetch_one(self, *a, **k):
            raise RuntimeError("db down")
    monkeypatch.setattr(step_kick, "_db", lambda: Boom())
    assert step_kick.on_session_state("s", "spec_pending_approval") is False
    assert step_kick.on_spec_terminal({"id": "x", "phone": "epic:1:2"}) is False


def test_follow_up_only_after_a_capture():
    assert step_kick.follow_up({"steps": [{"epic_spec": 5, "action": "captured"}]})
    assert not step_kick.follow_up({"steps": [{"epic_spec": 5, "action": "wait"}]})
    assert not step_kick.follow_up({})


class _Ctx:
    def __init__(self, payload):
        self.payload = payload


def _run_env(monkeypatch, res):
    calls = []
    monkeypatch.setattr(execution, "_still_executing", lambda t, i: True)
    monkeypatch.setattr(execution, "_tick_lock", lambda i, h, release=False: True)
    monkeypatch.setattr(execution, "schedule_tick", lambda t, i, **k: calls.append(k))
    monkeypatch.setattr(execution, "dispatch_mode", lambda t: "on")
    monkeypatch.setattr(execution, "_orchestrator", lambda: object())

    async def tick(t, i, orch=None):
        return res

    async def observe(t, i, tick_out=None):
        return {}
    monkeypatch.setattr(execution, "tick", tick)
    from initiatives import progress
    monkeypatch.setattr(progress, "observe", observe)
    return calls


def test_a_tick_that_captured_a_step_runs_the_next_tick_now(monkeypatch):
    calls = _run_env(monkeypatch, {"action": "advanced",
                                   "steps": [{"epic_spec": 93, "action": "captured"}]})
    asyncio.run(execution.run({"id": "j"}, _Ctx({"tenant_id": T, "initiative_id": I,
                                                 "kick": "done:spec_1"})))
    assert calls == [{"delay_s": 0, "key": "kick:captured:93", "kick": "captured:93"}]


def test_no_follow_up_without_a_capture(monkeypatch):
    calls = _run_env(monkeypatch, {"action": "advanced", "steps": [{"action": "wait"}]})
    asyncio.run(execution.run({"id": "j"}, _Ctx({"tenant_id": T, "initiative_id": I,
                                                 "kick": "approve:s"})))
    assert calls == []
