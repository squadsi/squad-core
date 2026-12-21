"""test_projects_store — tenant isolation + lifecycle rules of the store
(R1.1, R1.2, R1.4, R6.2, R8.1/R8.6 fallback) on a scripted fake DB."""
from __future__ import annotations

import pytest

from initiatives import raci, store

T = "tenant_aca"


class FakeCur:
    def __init__(self, script):
        self.script = script   # list of (substring, rows)
        self.sql = []
        self._rows = []
        self.rowcount = 1

    def execute(self, sql, params=None):
        self.sql.append((sql, params))
        self._rows = []
        for sub, rows in self.script:
            if sub in sql:
                self._rows = rows
                break

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class FakeDB:
    def __init__(self, script=()):
        self.cur = FakeCur(list(script))

    def get_cursor(self):
        import contextlib
        return contextlib.nullcontext(self.cur)

    def fetch_one(self, sql, params=None):
        self.cur.execute(sql, params)
        r = self.cur.fetchone()
        return dict(r) if r else None

    def fetch_all(self, sql, params=None):
        self.cur.execute(sql, params)
        return [dict(r) for r in self.cur.fetchall()]

    def execute(self, sql, params=None):
        self.cur.execute(sql, params)
        return 1


REPOS = [{"id": "p1", "name": "v1API", "workspace_id": "w1"},
         {"id": "p2", "name": "Website", "workspace_id": "w2"}]


def _db(monkeypatch, script=()):
    fdb = FakeDB([("FROM projects WHERE tenant_id", REPOS)] + list(script))
    monkeypatch.setattr(store, "_db", lambda: fdb)
    monkeypatch.setattr(store, "_json", lambda v: v)
    return fdb


def test_repo_refs_resolve_within_tenant_across_workspaces(monkeypatch):
    fdb = _db(monkeypatch)
    got = store.resolve_repo_refs(T, ["p1", "website", "1"])
    assert [r["project_id"] for r in got] == ["p1", "p2"]        # dedup, 2 workspaces
    assert all(p == (T,) for s, p in fdb.cur.sql if "FROM projects" in s)


def test_foreign_repo_is_rejected(monkeypatch):
    _db(monkeypatch)
    with pytest.raises(store.StoreError, match="not repos of this workspace"):
        store.resolve_repo_refs(T, ["proj_of_other_tenant"])


def test_create_validates_kind_name_member_and_accountability(monkeypatch):
    _db(monkeypatch)
    owner = {"id": "u1", "tenant_id": T, "role": "owner"}
    with pytest.raises(store.StoreError):
        store.create(tenant_id=T, name="", kind="new", creator=owner)
    with pytest.raises(store.StoreError):
        store.create(tenant_id=T, name="P", kind="greenfield", creator=owner)
    with pytest.raises(store.StoreError):
        store.create(tenant_id=T, name="P", kind="new", creator={**owner, "tenant_id": "x"})
    with pytest.raises(store.StoreError, match="not_accountable"):
        store.create(tenant_id=T, name="P", kind="new",
                     creator={**owner, "role": "tech_support"})


def test_create_with_zero_repos_writes_project_and_raci(monkeypatch):
    fdb = _db(monkeypatch, [("INSERT INTO initiatives", [{"id": "ini_x", "tenant_id": T,
                                                          "name": "P", "kind": "continuation",
                                                          "status": "kickoff"}])])
    owner = {"id": "u1", "tenant_id": T, "role": "owner"}
    row = store.create(tenant_id=T, name="Payments", kind="continuation", creator=owner,
                       goal="pay")
    assert row["repos"] == [] and row["status"] == "kickoff"
    ins = [p for s, p in fdb.cur.sql if s.startswith("INSERT INTO raci_assignments")]
    assert len(ins) == 2 * len(raci.DECISION_TYPES)
    assert not [s for s, _ in fdb.cur.sql if "initiative_repos" in s]
    k = [p for s, p in fdb.cur.sql if s.startswith("INSERT INTO initiatives")][0]
    assert k[1] == T and k[5] == "continuation"


def test_every_read_is_tenant_filtered(monkeypatch):
    fdb = _db(monkeypatch)
    store.get(T, "ini_1")
    store.list_for_tenant(T)
    store.list_decisions(T, "ini_1")
    store.pending_charter(T, "ini_1")
    store.get_decision(T, 3)
    store.initiative_repos(T, "ini_1")
    for sql, params in fdb.cur.sql:
        assert "tenant_id = %s" in sql and T in params, sql


def test_resolve_cell_falls_back_to_workspace_owner(monkeypatch):
    monkeypatch.setattr(store, "raci_rows", lambda t, lv, sid: [])
    monkeypatch.setattr(store, "user_roles", lambda t, ids: {})
    monkeypatch.setattr(store, "tenant_owner", lambda t: {"id": "u_owner"})
    cell = store.resolve_cell(T, "initiative", "ini_1", "charter_approval")
    assert cell["A"] == "u_owner" and cell["a_source"] == "workspace_owner"


def test_resolve_cell_uses_scope_a_and_rechecks_role(monkeypatch):
    rows = raci.squad_rows("initiative", "ini_1") + [
        raci.Row("initiative", "ini_1", "charter_approval", "A", "u1", "human", "owner"),
        raci.Row("initiative", "ini_1", "charter_approval", "C", "u2", "human", "lead")]
    monkeypatch.setattr(store, "raci_rows", lambda t, lv, sid: rows)
    monkeypatch.setattr(store, "tenant_owner", lambda t: {"id": "u_owner"})
    monkeypatch.setattr(store, "user_roles", lambda t, ids: {"u1": "owner", "u2": "reviewer"})
    cell = store.resolve_cell(T, "initiative", "ini_1", "charter_approval")
    assert cell["A"] == "u1" and cell["C"] == ["u2"] and cell["R"] == ["squad"]
    monkeypatch.setattr(store, "user_roles", lambda t, ids: {"u1": "tech_support"})
    assert store.resolve_cell(T, "initiative", "ini_1", "charter_approval")["A"] == "u_owner"


def test_escalation_target_never_returns_the_person_already_asked(monkeypatch):
    monkeypatch.setattr(store, "tenant_owner", lambda t: {"id": "u1"})
    assert store.escalation_target(T, "initiative", "ini_1", "charter_approval", "u1") == (
        None, "none")
    monkeypatch.setattr(store, "tenant_owner", lambda t: {"id": "u_owner"})
    assert store.escalation_target(T, "initiative", "ini_1", "charter_approval", "u1") == (
        "u_owner", "workspace_owner")


def _pending(status="proposed", snap=None):
    import json
    return {"id": 9, "decision_type": "charter_approval", "status": status,
            "raci_snapshot": snap or {"A": "u1"},
            "body": json.dumps({"version": 1, "goal": "g", "decisions": ["use Tamara", "none"]})}


def test_decide_charter_refuses_non_a_and_non_pending(monkeypatch):
    _db(monkeypatch, [("FROM initiatives WHERE id", [{"id": "ini_1", "kind": "new"}]),
                      ("FROM decision_log WHERE id", [_pending()])])
    with pytest.raises(store.StoreError, match="not_accountable"):
        store.decide_charter(tenant_id=T, initiative_id="ini_1", decision_id=9, user_id="u2",
                             approve=True)
    _db(monkeypatch, [("FROM initiatives WHERE id", [{"id": "ini_1", "kind": "new"}]),
                      ("FROM decision_log WHERE id", [_pending(status="active")])])
    with pytest.raises(store.StoreError, match="already active"):
        store.decide_charter(tenant_id=T, initiative_id="ini_1", decision_id=9, user_id="u1",
                             approve=True)


def test_reject_keeps_nothing_active(monkeypatch):
    fdb = _db(monkeypatch, [("FROM initiatives WHERE id", [{"id": "ini_1", "kind": "new"}]),
                            ("FROM decision_log WHERE id", [_pending()])])
    res = store.decide_charter(tenant_id=T, initiative_id="ini_1", decision_id=9, user_id="u1",
                               approve=False, note="too big")
    assert res["status"] == "rejected"
    assert not [s for s, _ in fdb.cur.sql if s.startswith("INSERT INTO decision_log")]
    assert not [s for s, _ in fdb.cur.sql if "status = 'active'" in s]


def test_propose_charter_supersedes_older_proposals(monkeypatch):
    fdb = _db(monkeypatch, [("FROM initiatives WHERE id", [{"id": "ini_1", "charter_json":
                                                            {"versions": [{"version": 1}]}}]),
                            ("INSERT INTO decision_log", [{"id": 11}])])
    did = store.propose_charter(tenant_id=T, initiative_id="ini_1",
                                charter={"version": 2, "goal": "g"}, snapshot={"A": "u1"},
                                actor_id="u1")
    assert did == 11
    sqls = [s for s, _ in fdb.cur.sql]
    assert any("SET status = 'superseded'" in s and "'proposed'" in s for s in sqls)
    upd = [p for s, p in fdb.cur.sql if "'{versions}'" in s][0]
    assert [v["version"] for v in upd[0]] == [1, 2] and upd[1] == 2


def test_insert_decision_records_jev_fields(monkeypatch):
    fdb = _db(monkeypatch, [("INSERT INTO decision_log", [{"id": 3}])])
    store.insert_decision(fdb.cur, tenant_id=T, initiative_id="ini_1",
                          decision_type="charter_approval", title="t", snapshot={"A": "u1"},
                          jev={"verdict": "yes", "confidence": 0.9, "evidence": ["e"]})
    sql, p = fdb.cur.sql[-1]
    assert "jev_verdict, jev_confidence, jev_evidence" in sql
    assert p[-3:] == ("yes", 0.9, ["e"])


def test_answer_question_needs_the_a_and_a_pending_question(monkeypatch):
    q = {"id": 5, "status": "proposed", "source": "question:squad",
         "raci_snapshot": {"A": "u1"}}
    fdb = _db(monkeypatch, [("FROM decision_log WHERE id", [q])])
    with pytest.raises(store.StoreError, match="not_accountable"):
        store.answer_question(tenant_id=T, initiative_id="ini_1", decision_id=5, user_id="u2",
                              answer="x")
    assert store.answer_question(tenant_id=T, initiative_id="ini_1", decision_id=5,
                                 user_id="u1", answer="keep it")["status"] == "active"
    assert any("status = 'active'" in s for s, _ in fdb.cur.sql)
    _db(monkeypatch, [("FROM decision_log WHERE id", [{**q, "source": "kickoff:v1"}])])
    with pytest.raises(store.StoreError, match="no such question"):
        store.answer_question(tenant_id=T, initiative_id="ini_1", decision_id=5, user_id="u1",
                              answer="x")


def test_can_edit_owner_or_lead_only(monkeypatch):
    rows = [raci.Row("initiative", "ini_1", "charter_approval", "A", "u1", "human", "owner"),
            raci.Row("initiative", "ini_1", "charter_approval", "I", "u3", "human", "viewer")]
    monkeypatch.setattr(store, "raci_rows", lambda t, lv, sid: rows)
    assert store.can_edit(T, "ini_1", {"id": "u1"})
    assert not store.can_edit(T, "ini_1", {"id": "u3"})
