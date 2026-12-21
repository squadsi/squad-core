"""2026-10-31 es84: a redone project step's old branch must not be re-opened as a PR
every recovery tick (held by step bounds forever)."""
import asyncio

from v2.orchestration import finalize_recovery as fr


def _fetch(spec_state, phone, es_spec_id, es_exists=True):
    def fetch_one(sql, params):
        if "FROM specs" in sql:
            return {"state": spec_state, "phone": phone}
        if "FROM epic_specs" in sql:
            assert params == (84,)
            return {"spec_id": es_spec_id, "status": "dispatched"} if es_exists else None
        raise AssertionError(sql)
    return fetch_one


def test_superseded_when_step_moved_to_new_spec():
    assert fr.epic_step_superseded("spec_old", fetch_one=_fetch("failed", "epic:29:84", "spec_new"))
    assert fr.epic_step_superseded("spec_old", fetch_one=_fetch("cancelled", "epic:29:84", None))


def test_not_superseded_when_step_still_points_at_spec():
    assert not fr.epic_step_superseded("spec_old", fetch_one=_fetch("failed", "epic:29:84", "spec_old"))


def test_not_superseded_for_non_epic_or_live_or_completed_specs():
    assert not fr.epic_step_superseded("s", fetch_one=_fetch("failed", "+96170000000", None))
    assert not fr.epic_step_superseded("s", fetch_one=_fetch("completed", "epic:29:84", None))
    assert not fr.epic_step_superseded("s", fetch_one=_fetch("executing", "epic:29:84", None))
    assert not fr.epic_step_superseded("s", fetch_one=_fetch("failed", "epic:29:84", None, es_exists=False))
    assert not fr.epic_step_superseded("", fetch_one=_fetch("failed", "epic:29:84", None))


def test_superseded_check_fails_closed():
    def boom(sql, params):
        raise RuntimeError("db down")
    assert not fr.epic_step_superseded("s", fetch_one=boom)


class _Cur:
    def __init__(self, store):
        self.store = store
        self._one = None

    def execute(self, sql, params=()):
        self.store["sql"].append(sql)
        if "FROM milestones m" in sql:
            self._one = {"id": "ms1", "status": "complete", "pr_url": "", "pr_branch": "sq/v1",
                         "commit_sha": "abc", "project_id": "p", "title": "t",
                         "spec_id": "spec_old", "order_idx": 0, "session_id": "sess"}
        elif "FROM projects" in sql:
            self._one = {"id": "p", "repos": {}, "tenant_id": "t"}
        elif "FROM v2_sessions" in sql:
            self._one = {"id": "sess", "state": "failed", "data": {}}
        elif "FROM specs" in sql:
            self._one = {"analysis": {}, "user_message": "x"}
        else:
            self._one = {"ref_code": "S-X.M4"}

    def fetchone(self):
        return self._one

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _db(monkeypatch):
    import db
    store = {"sql": []}
    monkeypatch.setattr(db, "get_cursor", lambda *a, **k: _Cur(store))
    return store


def test_zombie_for_superseded_step_is_retired_without_pr_open(monkeypatch):
    store = _db(monkeypatch)
    monkeypatch.setattr(fr, "epic_step_superseded", lambda sid, **k: sid == "spec_old")
    retired = {}
    monkeypatch.setattr(fr, "_retire_zombie", lambda ms, **k: retired.update(ms=ms, **k))

    async def _no_branch_check(*a, **k):
        raise AssertionError("must not touch GitHub for a superseded step")
    monkeypatch.setattr(fr, "_branch_exists_on_remote", _no_branch_check)
    out = asyncio.run(fr.open_pr_for_zombie_milestone("ms1"))
    assert out["retired"] and out["error"] == "epic_step_superseded"
    assert retired["ms"] == "ms1" and retired["reason"] == "epic_step_superseded"
    assert store["sql"]


def test_held_pr_open_stamps_backoff(monkeypatch):
    _db(monkeypatch)
    monkeypatch.setattr(fr, "epic_step_superseded", lambda sid, **k: False)

    async def _yes(*a, **k):
        return True
    monkeypatch.setattr(fr, "_branch_exists_on_remote", _yes)
    monkeypatch.setattr(fr, "_branch_has_commits_vs_base", _yes)
    import initiatives.gate_guard as gg

    async def _held(fn, **kw):
        return "", "held_for_decision: step bounds"
    monkeypatch.setattr(gg, "open_pr_gated", _held)
    monkeypatch.setattr(gg, "is_held", lambda err: str(err).startswith("held_for_decision"))
    stamped = []
    monkeypatch.setattr(fr, "_stamp_held", lambda ms: stamped.append(ms))
    out = asyncio.run(fr.open_pr_for_zombie_milestone("ms1"))
    assert out.get("held") is True
    assert stamped == ["ms1"]
