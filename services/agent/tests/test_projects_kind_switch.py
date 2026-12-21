"""test_projects_kind_switch — change a project's kind after creation
(owner request 2026-10-26): who may switch, until when, status moves + jobs,
decision_log row, sheet re-issue, card / UI buttons, linked-repo inventory."""
from __future__ import annotations

import asyncio
import contextlib

import pytest

from initiatives import kind_switch as ksw
from initiatives import store

T = "tenant_aca"


class FakeCur:
    def __init__(self, script):
        self.script, self.sql, self._rows, self.rowcount = script, [], [], 1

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


ALEX = {"id": "u_alex", "tenant_id": T, "role": "owner", "name": "Alex"}
DEV = {"id": "u_dev", "tenant_id": T, "role": "reviewer", "name": "Dev"}


def _ini(status="kickoff", kind="new", stage="review"):
    return {"id": "ini_1", "tenant_id": T, "name": "The funnels", "kind": kind,
            "status": status,
            "charter_json": {"kickoff": {"stage": stage, "kind": kind, "lang": "en",
                                         "risks": ["New work may clash with existing pages, "
                                                   "tables or settings — x"]}}}


@pytest.fixture
def jobs(monkeypatch):
    got = {"inv": [], "plan": []}
    from initiatives import gates, inventory
    monkeypatch.setattr(inventory, "schedule", lambda **kw: got["inv"].append(kw) or {"id": "j1"})
    monkeypatch.setattr(gates, "schedule_plan",
                        lambda t, i, **kw: got["plan"].append(kw) or {"id": "j2"})
    return got


def _db(monkeypatch, ini, superseded=(108,), repos=()):
    fdb = FakeDB([("FOR UPDATE", [ini]),
                  ("UPDATE decision_log", [{"id": d} for d in superseded]),
                  ("INSERT INTO decision_log", [{"id": 200}]),
                  ("FROM initiative_repos", [{"project_id": p, "repo_name": p} for p in repos])])
    monkeypatch.setattr(store, "_db", lambda: fdb)
    monkeypatch.setattr(store, "_json", lambda v: v)
    return fdb


def test_parse_target_words():
    assert ksw.parse_target("continuation", "new") == "continuation"
    assert ksw.parse_target("to existing code", "new") == "continuation"
    assert ksw.parse_target("funnels new", "continuation") == "new"
    assert ksw.parse_target("switch", "new") == "continuation"
    assert ksw.parse_target("استكمال", "new") == "continuation"
    assert ksw.parse_target("the funnels", "new") is None


def test_may_switch_owner_super_admin_or_the_A(monkeypatch):
    monkeypatch.setattr(store, "resolve_cell", lambda *a: {"A": "u_dev"})
    assert ksw.may_switch(T, _ini(), ALEX)
    assert ksw.may_switch(T, _ini(), {**DEV, "role": "super_admin"})
    assert ksw.may_switch(T, _ini(), {**DEV, "role": "senior_reviewer"})   # the A
    monkeypatch.setattr(store, "resolve_cell", lambda *a: {"A": "u_alex"})
    assert not ksw.may_switch(T, _ini(), {**DEV, "role": "senior_reviewer"})   # not the A
    assert not ksw.may_switch(T, _ini(), {**ALEX, "tenant_id": "other"})


def test_kickoff_switch_supersedes_sheet_and_reissues(monkeypatch, jobs):
    fdb = _db(monkeypatch, _ini())
    res = ksw.switch(tenant_id=T, initiative_id="ini_1", to="continuation", user=ALEX)
    assert res["reissue"] and res["superseded"] == [108]
    assert res["status_after"] == "kickoff" and not jobs["inv"] and not jobs["plan"]
    sup = [s for s, _ in fdb.cur.sql if s.startswith("UPDATE decision_log")][0]
    assert "charter_approval" in sup and "proposed" in sup
    ins = [p for s, p in fdb.cur.sql if s.startswith("INSERT INTO decision_log")][0]
    assert ins[0] == T and ins[1] == "kind_change" and ins[8] == "active" and ins[9] == "u_alex"
    upd = [p for s, p in fdb.cur.sql if s.startswith("UPDATE initiatives")][0]
    assert upd[0] == "continuation" and upd[1] == "kickoff"
    kick = upd[3]
    assert kick["kind"] == "continuation" and kick["kind_switched"]["to"] == "continuation"
    assert not any(r.startswith("New work may clash") for r in kick["risks"])
    assert any(r.startswith("Existing code may already") for r in kick["risks"])
    assert all(T in (p or ()) for s, p in fdb.cur.sql if "initiative" in s)


def test_planning_to_continuation_moves_to_inventory_over_linked_repos(monkeypatch, jobs):
    _db(monkeypatch, _ini(status="planning", stage="approved"), superseded=(301,),
        repos=("proj_back", "proj_front"))
    res = ksw.switch(tenant_id=T, initiative_id="ini_1", to="continuation", user=ALEX)
    assert res["status_after"] == "inventory" and res["superseded"] == [301]
    assert jobs["inv"][0]["project_ids"] == ["proj_back", "proj_front"]
    assert res["inventory_job"] == "j1" and not res["reissue"]


def test_inventory_to_new_moves_to_planning(monkeypatch, jobs):
    _db(monkeypatch, _ini(status="inventory_review", kind="continuation", stage="approved"))
    res = ksw.switch(tenant_id=T, initiative_id="ini_1", to="new", user=ALEX)
    assert res["status_after"] == "planning" and res["plan_job"] == "j2"
    assert jobs["plan"][0]["key"] == "kind_switch:200"


@pytest.mark.parametrize("status", ["executing", "paused", "done", "archived"])
def test_refused_once_execution_started(monkeypatch, jobs, status):
    _db(monkeypatch, _ini(status=status))
    with pytest.raises(store.StoreError, match="execution_started"):
        ksw.switch(tenant_id=T, initiative_id="ini_1", to="continuation", user=ALEX)


def test_refused_for_non_A_and_same_kind(monkeypatch, jobs):
    fdb = _db(monkeypatch, _ini())
    monkeypatch.setattr(store, "resolve_cell", lambda *a: {"A": "u_alex"})
    with pytest.raises(store.StoreError, match="not_accountable"):
        ksw.switch(tenant_id=T, initiative_id="ini_1", to="continuation", user=DEV)
    with pytest.raises(store.StoreError, match="kind_unchanged"):
        ksw.switch(tenant_id=T, initiative_id="ini_1", to="new", user=ALEX)
    assert not [s for s, _ in fdb.cur.sql if s.startswith(("UPDATE", "INSERT"))]


def test_inventory_scope_only_after_switch(monkeypatch):
    _db(monkeypatch, _ini(), repos=("proj_back",))
    ini = _ini(kind="continuation")
    assert ksw.inventory_scope(ini) is None
    ini["charter_json"]["kickoff"]["kind_switched"] = {"to": "continuation"}
    assert ksw.inventory_scope(ini) == ["proj_back"]


def test_inventory_schedule_carries_project_ids(monkeypatch):
    from initiatives import flag, inventory
    from job_queue import durable as dq
    seen = {}
    monkeypatch.setattr(flag, "is_active", lambda t: True)
    monkeypatch.setattr(dq, "generation_key", lambda k: k)
    monkeypatch.setattr(dq, "enqueue", lambda jt, payload, **kw: seen.update(payload) or {"id": 1})
    inventory.schedule(tenant_id=T, initiative_id="ini_1", project_ids=["b", "a", "a"])
    assert seen["project_ids"] == ["a", "b"]
    seen.clear()
    inventory.schedule(tenant_id=T, initiative_id="ini_1")
    assert "project_ids" not in seen


def test_charter_card_has_switch_button_and_routes_to_kind():
    from chat import actions, cards
    c = cards.build("charter", "sheet", iid="ini_1", did=5, project_kind="new")
    assert [b.key for b in c.actions] == ["approve", "change", "kind", "redraft"]
    assert c.actions[2].label == "🔁 Switch to existing code"
    c2 = cards.build("charter", "sheet", iid="ini_1", did=5, project_kind="continuation")
    assert c2.actions[2].label == "🧱 Switch to new build"
    assert [b.key for b in cards.build("plan", "p", project_kind="new").actions] == [
        "approve", "change", "ask"]
    assert actions.command_for("charter", "kind", "ini_1", 5) == ("kind", "ini_1 switch")
    assert "Project kind switched" in cards.outcome_line("charter", "kind", "Alex", "slack",
                                                         "", "en")


def test_command_registered_and_ref_resolved():
    from chat import ui
    from commands.handlers import project as P
    assert P.parse("kind ini_1 continuation") == ("kind", "ini_1 continuation")
    assert P.parse("نوع ini_1 جديد") == ("kind", "ini_1 جديد")
    assert "kind" in P._HANDLERS and "kind" in P._REF_TEXT
    assert "kind_switch" in ui.UI_KINDS
    assert "/project kind" in P.USAGE_EN and "/project kind" in P.USAGE_AR


class _Ctx:
    tenant_id, user_id, channel = T, "u_alex", "slack"
    channel_user_id, channel_chat_id, meta = "U1", "D1", {"via": "card"}


def test_kind_cmd_switches_and_schedules_reissue(monkeypatch):
    from commands.handlers import project as P
    from commands.handlers import project_kind as PK
    monkeypatch.setattr(store, "get", lambda t, i: _ini())
    called, swept, bg = {}, [], []
    monkeypatch.setattr(ksw, "switch", lambda **kw: called.update(kw) or {
        "from": "new", "to": "continuation", "status_before": "kickoff",
        "status_after": "kickoff", "reissue": True, "superseded": [108], "decision_id": 9})
    monkeypatch.setattr(P, "_sweep_cards", lambda t, i: swept.append(i))

    async def fake_reissue(ctx, user, iid, note, lang):
        bg.append(iid)
    monkeypatch.setattr(PK, "_reissue", fake_reissue)

    async def go():
        r = await PK.kind_cmd(_Ctx(), ALEX, "ini_1 continuation", "en")
        await asyncio.sleep(0.01)
        return r
    res = asyncio.run(go())
    assert called["to"] == "continuation" and called["source"] == "card"
    assert swept == ["ini_1"] and bg == ["ini_1"]
    assert "continues existing code" in res.text and "re-writing the project sheet" in res.text


def test_kind_cmd_without_target_shows_kind(monkeypatch):
    from commands.handlers import project_kind as PK
    monkeypatch.setattr(store, "get", lambda t, i: _ini())
    monkeypatch.setattr(ksw, "can_offer", lambda *a: False)
    res = asyncio.run(PK.kind_cmd(_Ctx(), ALEX, "ini_1", "en"))
    assert "a new build" in res.text and "/project kind ini_1 continuation" in res.text


def test_kind_cmd_refuses_after_execution(monkeypatch):
    from commands.handlers import project_kind as PK
    monkeypatch.setattr(store, "get", lambda t, i: _ini(status="executing"))
    with pytest.raises(store.StoreError):
        asyncio.run(PK.kind_cmd(_Ctx(), ALEX, "ini_1 continuation", "en"))


def test_status_offers_switch_card_only_when_allowed(monkeypatch):
    from commands.handlers import project_kind as PK
    monkeypatch.setattr(ksw, "can_offer", lambda *a: False)
    assert PK.with_switch(_Ctx(), ALEX, _ini(), "📁 x", "en").payload in (None, {})
    monkeypatch.setattr(ksw, "can_offer", lambda *a: True)
    monkeypatch.setattr(PK, "_ui_on", lambda t: False)
    r = PK.with_switch(_Ctx(), ALEX, _ini(), "📁 x", "en")
    assert "/project kind ini_1 continuation" in r.text
    monkeypatch.setattr(PK, "_ui_on", lambda t: True)
    from chat import repo
    monkeypatch.setattr(repo, "create_action", lambda **kw: "act_1")
    r = PK.with_switch(_Ctx(), ALEX, _ini(), "📁 x", "en")
    card = r.payload["ui"]
    assert card["kind"] == "kind_switch" and card["options"][0]["key"] == "switch"
    assert card["options"][0]["label"] == "🔁 Switch to existing code"


def test_reissue_sheet_redrafts_with_note(monkeypatch):
    from initiatives import kickoff
    monkeypatch.setattr(store, "get", lambda t, i: _ini(kind="continuation"))
    seen = {}

    async def fake_draft(state, ini, uid, say, shown):
        seen.update(kind=ini["kind"], uid=uid, shown=shown, where=say.where)
    monkeypatch.setattr(kickoff, "_draft_and_propose", fake_draft)

    async def wa_send(*a):
        return None
    asyncio.run(kickoff.reissue_sheet(tenant_id=T, initiative_id="ini_1", user=ALEX,
                                      note="🔁 kind", lang="en", phone="u_alex",
                                      channel="slack", chat_id="D1", wa_send=wa_send))
    assert seen == {"kind": "continuation", "uid": "u_alex", "shown": ["🔁 kind"],
                    "where": {"phone": "u_alex", "channel": "slack", "chat_id": "D1"}}


def test_inventory_job_passes_scope_to_sweep(monkeypatch):
    from initiatives import flag, inventory
    monkeypatch.setattr(flag, "is_active", lambda t: True)
    got = {}
    monkeypatch.setattr(inventory, "sweep", lambda **kw: got.update(kw) or {"summary": {}})

    async def no_notify(*a):
        return None
    monkeypatch.setattr(inventory, "notify_ready", no_notify)

    class Ctx:
        payload = {"tenant_id": T, "initiative_id": "ini_1", "trigger": "kind",
                   "project_ids": ["proj_back"]}
        stopping = None
    asyncio.run(inventory.run({"id": "j"}, Ctx()))
    assert got["project_ids"] == ["proj_back"]
