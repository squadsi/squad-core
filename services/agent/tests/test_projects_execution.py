"""test_projects_execution — Projects Phase 3 (milestone execution).

Plan (3a), check-in / done gates (3b/3c), the durable tick + dispatch rules
(3c), attach seam (3d), decision memory / contradiction / staleness (3e),
plan-time touch warnings (3f). DB access is faked at the SQL boundary.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import pathlib
import sys
import types

import pytest

from initiatives import attach, execution, gates, memory, plan_store, touch_alerts
from initiatives import plan as pl

T = "tenant_aca"


class FakeDB:
    def __init__(self, handler=None):
        self.sql: list = []
        self.handler = handler or (lambda sql, params: [])

    class _Cur:
        def __init__(self, db):
            self.db, self._rows, self.rowcount = db, [], 0

        def execute(self, sql, params=None):
            self.db.sql.append((" ".join(sql.split()), params))
            self._rows = list(self.db.handler(sql, params) or [])
            self.rowcount = len(self._rows) if self._rows else 1

        def fetchone(self):
            return self._rows[0] if self._rows else None

        def fetchall(self):
            return self._rows

    @contextlib.contextmanager
    def get_cursor(self):
        yield FakeDB._Cur(self)

    def fetch_all(self, sql, params=None):
        self.sql.append((" ".join(sql.split()), params))
        return list(self.handler(sql, params) or [])

    def fetch_one(self, sql, params=None):
        r = self.fetch_all(sql, params)
        return r[0] if r else None

    def execute(self, sql, params=None):
        self.sql.append((" ".join(sql.split()), params))
        return 1


def _spec(i, title=None, repo="r1", deps=(), status="planned"):
    return {"id": i, "title": title or f"s{i}", "repo": repo, "depends_on": list(deps),
            "status": status, "brief": "b", "epic_id": 1}


def _raw_plan(n_specs=6, outline=2):
    specs = [{"title": f"Spec {i}", "brief": "do it", "repo": "api",
              "depends_on": [f"Spec {i - 1}"] if i > 1 else []} for i in range(1, n_specs + 1)]
    ms = [{"title": "Tamara checkout", "outcome": "You can pay with Tamara at checkout",
           "acceptance": ["Pay 100 SAR with Tamara and see the receipt"], "specs": specs}]
    for k in range(outline):
        ms.append({"title": f"Later {k}", "outcome": f"Outcome {k}", "acceptance": ["check"],
                   "spec_estimate": 8, "specs": [{"title": "should be dropped"}]})
    return {"summary": "s", "features": [{"title": "Payments", "goal": "g", "milestones": ms}],
            "assumptions": [{"text": "Tamara sandbox keys exist", "impacts": [1, 9]}]}


# ── 3a plan: normalise / validate / render ───────────────────────────────

def test_rolling_wave_only_first_milestone_detailed():
    plan = pl.normalize_plan(_raw_plan())
    ms = pl.milestones(plan)
    assert len(ms) == 3 and len(ms[0]["specs"]) == 6
    assert all(not m["specs"] and m["detail_level"] == "outline" for m in ms[1:])
    v = pl.validate_plan(plan)
    assert v["ok"], v["errors"]
    assert any("unknown milestone" in w for w in v["warnings"])  # impacts 9


def test_validation_rules():
    raw = _raw_plan(n_specs=2)
    raw["features"][0]["milestones"][1]["outcome"] = ""
    raw["features"][0]["milestones"][1]["title"] = "x"
    raw["features"][0]["milestones"][2]["acceptance"] = []
    v = pl.validate_plan(pl.normalize_plan(raw))
    assert not v["ok"]
    assert any("between 3 and 20" in e for e in v["errors"])
    assert any("customer-testable outcome" in e for e in v["errors"])
    assert any("acceptance check" in e for e in v["errors"])
    v4 = pl.validate_plan(pl.normalize_plan(_raw_plan(n_specs=4)))
    assert v4["ok"] and any("aim for 5" in w for w in v4["warnings"])


def test_dependency_law():
    specs = [{"title": "A", "depends_on": ["B"]}, {"title": "B", "depends_on": []},
             {"title": "C", "depends_on": ["nope"]}, {"title": "D", "depends_on": ["D"]}]
    v = pl.validate_specs(specs)
    errs = " | ".join(v["errors"])
    assert "depends forward" in errs and "unknown 'nope'" in errs and "itself" in errs
    ok = pl.validate_specs([{"title": "A"}, {"title": "B", "depends_on": ["A"]},
                            {"title": "C", "depends_on": ["Old merged"]}],
                           earlier_titles={"Old merged"})
    assert not ok["errors"]


def test_render_hides_milestone_word_for_plain_roles():
    plan = pl.normalize_plan(_raw_plan())
    plain = pl.render(plan, "en", technical=False)
    tech = pl.render(plan, "en", technical=True)
    assert "Milestone" not in plain and "Goal 1" in plain
    assert "Milestone 1" in tech and "[api]" in tech
    assert pl.next_goal_text({"outcome": "Pay with Tamara"}, 2, 6) == \
        "Next goal: Pay with Tamara (2/6)"
    assert "milestone" not in pl.next_goal_text({"outcome": "x"}, 0, 0, "ar")


# ── 3c dispatch rules (pure) ─────────────────────────────────────────────

def test_dispatch_cap_repo_and_deps():
    specs = [_spec(1, repo="api"), _spec(2, repo="api"), _spec(3, repo="web"),
             _spec(4, repo="sso", deps=["s1"])]
    picked, reason = execution.select_for_dispatch(specs, merged=set(), cap=2)
    assert [p["id"] for p in picked] == [1, 3] and reason == "ok"
    specs[0]["status"] = "executing"
    picked, _ = execution.select_for_dispatch(specs, merged=set(), cap=2)
    assert [p["id"] for p in picked] == [3]          # api busy, s4 waits for s1
    specs[0]["status"], specs[2]["status"] = "pr_open", "executing"
    picked, reason = execution.select_for_dispatch(specs, merged=set(), cap=2)
    assert picked == []                               # api has an open PR; s4 deps unmerged
    picked, _ = execution.select_for_dispatch(specs, merged={"s1"}, cap=2)
    assert [p["id"] for p in picked] == [4]


def test_dispatch_stops_when_prs_pile_up_and_holds_questions():
    specs = [_spec(i, repo=f"r{i}", status="pr_open") for i in range(3)] + [_spec(9, repo="z")]
    assert execution.select_for_dispatch(specs, merged=set(), open_pr_cap=3) == \
        ([], "prs_piling_up")
    picked, reason = execution.select_for_dispatch([_spec(1)], merged=set(), held={1})
    assert picked == [] and reason == "waiting_on_answers"


def test_cap_never_above_eight(monkeypatch):
    # 2026-11-10 same-repo parallel: ceiling 2 → 8 (memory valve decides the live cap)
    monkeypatch.setenv("SQ_PROJECTS_MAX_PARALLEL", "9")
    assert execution.max_parallel() == 8
    monkeypatch.delenv("SQ_PROJECTS_MAX_PARALLEL")
    assert execution.max_parallel() == 4


def test_simulate_waves():
    specs = [_spec(1, "a", "api"), _spec(2, "b", "api"), _spec(3, "c", "web", deps=["a"]),
             _spec(4, "d", "sso", deps=["zzz"])]
    waves = execution.simulate_waves(specs)
    assert waves[0] == ["a"] and waves[1] == ["b", "c"]
    assert waves[-1] == ["(stuck) d"]


def test_dispatch_mode(monkeypatch):
    import initiatives.flag as fl
    monkeypatch.delenv("SQ_PROJECTS_DISPATCH", raising=False)
    monkeypatch.setattr(fl, "is_on", lambda t: True)
    assert execution.dispatch_mode(T) == "dry_run"        # default: never real
    monkeypatch.setenv("SQ_PROJECTS_DISPATCH", "on")
    assert execution.dispatch_mode(T) == "on"
    monkeypatch.setattr(fl, "is_on", lambda t: False)      # shadow tenant → dry run
    assert execution.dispatch_mode(T) == "dry_run"
    monkeypatch.setenv("SQ_PROJECTS_DISPATCH", "off")
    assert execution.dispatch_mode(T) == "off"


# ── 3a persistence: plan approval writes epics / phases / specs ──────────

def test_approve_plan_persists_rolling_wave(monkeypatch):
    plan = pl.normalize_plan(_raw_plan())
    import json
    counter = {"n": 100}

    def h(sql, p):
        if sql.startswith("SELECT * FROM initiatives"):
            return [{"id": "ini_1", "status": "planning", "charter_json": {}}]
        if sql.startswith("SELECT * FROM decision_log"):
            return [{"id": 7, "decision_type": "plan_approval", "status": "proposed",
                     "raci_snapshot": {"A": "u_a"}, "body": json.dumps({"plan": plan})}]
        if "RETURNING id" in sql:
            counter["n"] += 1
            return [{"id": counter["n"]}]
        return []
    db = FakeDB(h)
    monkeypatch.setattr(plan_store, "_db", lambda: db)
    import initiatives.store as st
    monkeypatch.setattr(st, "_db", lambda: db)
    with pytest.raises(st.StoreError):
        plan_store.approve_plan(tenant_id=T, initiative_id="ini_1", decision_id=7,
                                user_id="u_other")
    db.sql.clear()
    res = plan_store.approve_plan(tenant_id=T, initiative_id="ini_1", decision_id=7,
                                  user_id="u_a")
    assert res["milestones"] == 3 and res["specs"] == 6
    sqls = [s for s, _ in db.sql]
    epics = [p for s, p in db.sql if s.startswith("INSERT INTO epics")]
    assert len(epics) == 1 and "'initiative'" in [s for s in sqls if "INTO epics" in s][0]
    assert epics[0][-1] == "u_a" and epics[0][-2] == "ini_1"     # initiator = the A
    phases = [p for s, p in db.sql if s.startswith("INSERT INTO epic_phases")]
    assert [p[7] for p in phases] == ["confirmed", "pending", "pending"]
    assert sum(1 for s in sqls if s.startswith("INSERT INTO epic_specs")) == 6
    assert any("status = 'executing'" in s and "UPDATE initiatives" in s for s in sqls)
    assert any("plan_assumption" in str(p) for s, p in db.sql if "INSERT INTO decision_log" in s)
    assert not any("INTO milestones" in s or "UPDATE milestones" in s for s in sqls)  # R2.5


# ── 3c tick ──────────────────────────────────────────────────────────────

def _tick_env(monkeypatch, ms, *, mode="dry_run"):
    import initiatives.flag as fl
    import initiatives.store as st
    monkeypatch.setattr(fl, "is_active", lambda t: True)
    monkeypatch.setattr(st, "get", lambda t, i: {"id": i, "status": "executing", "name": "P"})
    monkeypatch.setattr(execution, "initiator", lambda t, i: "u_a")
    monkeypatch.setattr(execution, "dispatch_mode", lambda t: mode)
    ev = []
    monkeypatch.setattr(plan_store, "set_initiator", lambda *a: 0)
    monkeypatch.setattr(plan_store, "tree", lambda t, i: ms)
    monkeypatch.setattr(plan_store, "epics_of", lambda t, i: [])
    monkeypatch.setattr(plan_store, "spent_cents", lambda t, i: 0)
    monkeypatch.setattr(plan_store, "open_spec_questions", lambda t, i: set())
    monkeypatch.setattr(plan_store, "events_for", lambda ids, kind: [])
    monkeypatch.setattr(plan_store, "event", lambda eid, kind, data: ev.append((kind, data)))

    async def prep(t, ini, m, es, ask=True):
        return {"brief": "b", "held": False, "injected": [3], "tokens": 12}
    monkeypatch.setattr(execution, "prepare", prep)
    return ev


def _ms(state="confirmed", statuses=("planned", "planned", "planned")):
    specs = [_spec(i + 1, repo=f"r{i}", status=s) for i, s in enumerate(statuses)]
    return [{"id": 11, "epic_id": 1, "n": 1, "status": "active", "checkin_state": state,
             "outcome": "o", "acceptance": ["a"], "specs": specs}]


def test_tick_dispatches_a_dependent_in_the_same_tick_its_dependency_merges(monkeypatch):
    """merged_titles must see the merges the merge watch found THIS tick."""
    from v2.epics import orchestrator as eo
    before = _ms(statuses=("pr_open", "planned", "planned"))
    for s in before[0]["specs"]:
        s["repo"] = "same"
    before[0]["specs"][1]["depends_on"] = [before[0]["specs"][0]["title"]]
    before[0]["specs"][2]["depends_on"] = [before[0]["specs"][1]["title"]]
    after = [dict(before[0], specs=[dict(s) for s in before[0]["specs"]])]
    after[0]["specs"][0]["status"] = "merged"
    calls = {"n": 0}

    def tree(t, i):
        calls["n"] += 1
        return before if calls["n"] == 1 else after
    _tick_env(monkeypatch, before, mode="on")
    monkeypatch.setattr(plan_store, "tree", tree)
    monkeypatch.setattr(execution, "recapture_prs", lambda specs: [])
    monkeypatch.setattr(eo, "refresh_pr_merges", lambda specs, tenant_id="": 1)
    monkeypatch.setattr(execution, "_repo_lookup", lambda t: {})
    sent = []

    async def adv(es, **k):
        sent.append(es["id"])
        return {"action": "dispatched"}
    monkeypatch.setattr(eo, "advance_epic_spec", adv)
    out = asyncio.run(execution.tick(T, "ini_1", orch=object()))
    assert out["picked"] == [after[0]["specs"][1]["id"]] and sent[:1] == out["picked"]


def test_tick_starts_checkin_and_done_gates(monkeypatch):
    _tick_env(monkeypatch, _ms(state="pending"))
    seen = []

    async def ck(t, ini, m, ms, **k):
        seen.append("checkin")
        return {"action": "checkin_asked"}

    async def dn(t, ini, m, ms, **k):
        seen.append("done")
        return {"action": "done_asked"}
    monkeypatch.setattr(gates, "ensure_checkin", ck)
    monkeypatch.setattr(gates, "ensure_done", dn)
    assert asyncio.run(execution.tick(T, "ini_1"))["action"] == "checkin_asked"
    _tick_env(monkeypatch, _ms(statuses=("merged", "merged", "merged")))
    monkeypatch.setattr(gates, "ensure_done", dn)
    assert asyncio.run(execution.tick(T, "ini_1"))["action"] == "done_asked"
    assert seen == ["checkin", "done"]


def test_tick_flag_off_and_not_executing(monkeypatch):
    import initiatives.flag as fl
    monkeypatch.setattr(fl, "is_active", lambda t: False)
    assert asyncio.run(execution.tick(T, "ini_1"))["action"] == "flag_off"


def test_tick_budget_blocks(monkeypatch):
    _tick_env(monkeypatch, _ms())
    monkeypatch.setattr(plan_store, "spent_cents", lambda t, i: 999)
    monkeypatch.setattr(plan_store, "budget_cents", lambda: 100)

    async def bb(t, ini, m, budget):
        return {"action": "budget_blocked"}
    monkeypatch.setattr(gates, "budget_blocked", bb)
    assert asyncio.run(execution.tick(T, "ini_1"))["action"] == "budget_blocked"


def test_initiative_epics_not_in_asyncio_epic_loop():
    src = pathlib.Path(execution.__file__).resolve().parents[1].joinpath(
        "v2", "epics", "orchestrator.py").read_text()
    assert "AND initiative_id IS NULL" in src


def test_on_answer_resumes_held_spec(monkeypatch):
    monkeypatch.setattr(plan_store, "epic_spec", lambda t, i: {"id": i, "brief": "orig",
                                                               "status": "blocked",
                                                               "initiative_id": "ini_1"})
    upd, kicks = [], []
    monkeypatch.setattr(plan_store, "update_epic_spec", lambda t, i, **f: upd.append((i, f)))
    monkeypatch.setattr(execution, "schedule_tick", lambda t, i, **k: kicks.append(k))
    out = execution.on_answer(tenant_id=T, initiative_id="ini_1",
                              question={"id": 55, "subject_kind": "epic_spec", "subject_key": "9"},
                              answer="use the v2 endpoint", user_id="u_a")
    assert out == {"resumed_epic_spec": 9}
    assert upd[0][1]["status"] == "planned" and "use the v2 endpoint" in upd[0][1]["brief"]
    assert kicks and kicks[0]["key"] == "answer:55"


def test_on_answer_stale_retire_or_keep(monkeypatch):
    db = FakeDB()
    monkeypatch.setattr(plan_store, "_db", lambda: db)
    import initiatives.store as st
    monkeypatch.setattr(st, "update_snapshot", lambda *a, **k: None)
    q = {"id": 5, "subject_kind": "decision_stale", "subject_key": "42"}
    assert execution.on_answer(tenant_id=T, initiative_id="i", question=q, answer="keep it",
                               user_id="u")["decision_retired"] is False
    assert not any("status = 'stale'" in s for s, _ in db.sql)
    assert execution.on_answer(tenant_id=T, initiative_id="i", question=q,
                               answer="retire, we moved to Stripe", user_id="u")[
        "decision_retired"] is True
    assert any("status = 'stale'" in s and p[-2] == 42 for s, p in db.sql)


# ── 3e memory ────────────────────────────────────────────────────────────

def test_rank_prefers_code_overlap_and_caps():
    decs = [{"id": 1, "decision_type": "charter_item", "title": "Keep the old reports"},
            {"id": 2, "decision_type": "inventory_correction", "title": "PayPal not ours",
             "subject_key": "ak1_x"},
            {"id": 3, "decision_type": "inventory_correction", "title": "unrelated thing",
             "subject_key": "ak1_y"}]
    r = memory.rank(decs, text="change checkout", files=["src/Pay/PayPalController.cs"],
                    key_files={"ak1_x": "src/Pay/PayPalController.cs", "ak1_y": "a/b.cs"})
    assert [d["id"] for _s, d in r][:2] == [2, 1] and 3 not in [d["id"] for _s, d in r]
    long = [{"id": i, "decision_type": "charter_item", "title": "x" * 280} for i in range(50)]
    chosen = memory.cap(memory.rank(long), 400)
    assert 0 < len(chosen) < 10
    assert memory.est_tokens(memory.render_block(chosen)) <= 400


def test_select_flag_off_is_empty(monkeypatch):
    import initiatives.flag as fl
    monkeypatch.setattr(fl, "is_active", lambda t: False)
    assert memory.select(T, "i", text="x")["block"] == ""


class FakeJev:
    def __init__(self, verdict, conf=0.9, outcome="confident"):
        self.calls, self.v, self.c, self.o = [], verdict, conf, outcome

    def decide(self, dtype, state, evidence, **kw):
        self.calls.append((dtype, kw.get("seam"), evidence))
        return {"verdict": self.v, "confidence": self.c, "outcome": self.o, "mode": "shadow",
                "evidence": evidence}


def test_contradiction_asks_never_guesses(monkeypatch):
    import initiatives.flag as fl
    monkeypatch.setattr(fl, "is_active", lambda t: True)
    sel = [{"id": 4, "title": "Never touch the legacy v1 checkout"}]
    j = FakeJev("yes")
    out = memory.check_contradiction(T, "i", title="Rewrite v1 checkout", brief="...",
                                     selected=sel, jev=j)
    assert out["ask"] and out["decision_ids"] == [4]
    assert j.calls[0][0] == "decision_contradiction" and j.calls[0][1] == "execution.contradiction"
    assert not memory.check_contradiction(T, "i", title="t", brief="b", selected=sel,
                                          jev=FakeJev("no"))["ask"]
    j2 = FakeJev("yes")
    assert not memory.check_contradiction(T, "i", title="t", brief="b", selected=[], jev=j2)["ask"]
    assert not j2.calls
    monkeypatch.setattr(fl, "is_active", lambda t: False)
    j3 = FakeJev("yes")
    assert not memory.check_contradiction(T, "i", title="t", brief="b", selected=sel,
                                          jev=j3)["ask"] and not j3.calls


def test_answer_retires():
    assert memory.answer_retires("retire")
    assert memory.answer_retires("no longer used, drop it")
    assert memory.answer_retires("لا، احذفه")
    assert not memory.answer_retires("keep")
    assert not memory.answer_retires("لازم نخليه")
    assert not memory.answer_retires("")


def test_flag_stale_asks_once(monkeypatch):
    import initiatives.approvals as ap
    import initiatives.flag as fl
    import initiatives.store as st
    monkeypatch.setattr(fl, "is_active", lambda t: True)
    rows = [{"id": 9, "initiative_id": "i", "title": "PayPal not ours", "subject_key": "k",
             "raci_snapshot": {}},
            {"id": 10, "initiative_id": "i", "title": "x", "subject_key": "k2",
             "raci_snapshot": {"stale_check": {"question_id": 1}}}]
    monkeypatch.setattr(memory, "stale_candidates", lambda t, k, i=None: rows)
    monkeypatch.setattr(st, "get", lambda t, i: {"id": i, "name": "P"})
    snaps, asks = [], []
    monkeypatch.setattr(st, "update_snapshot", lambda t, d, p: snaps.append((d, p)))

    async def ask(**kw):
        asks.append(kw)
        return 77
    monkeypatch.setattr(ap, "ask_open_question", ask)
    out = asyncio.run(memory.flag_stale(T, ["k", "k2"], reason="is gone"))
    assert out == [77] and len(asks) == 1
    assert asks[0]["subject_kind"] == "decision_stale" and asks[0]["subject_key"] == "9"
    assert snaps[0][0] == 9 and snaps[0][1]["stale_check"]["question_id"] == 77


# ── 3d attach seam ───────────────────────────────────────────────────────

def test_attach_schedule_gated(monkeypatch):
    import initiatives.flag as fl
    import job_queue.durable as dq
    calls = []
    monkeypatch.setattr(dq, "enqueue", lambda *a, **k: calls.append((a, k)) or {"id": "j"})
    monkeypatch.setattr(fl, "is_active", lambda t: False)
    row = {"id": "spec_1", "tenant_id": T, "phone": "u1", "channel": "slack"}
    assert attach.schedule_for_spec(row) is None and not calls
    monkeypatch.setattr(fl, "is_active", lambda t: True)
    assert attach.schedule_for_spec(dict(row, phone="epic:1:2")) is None
    assert attach.schedule_for_spec(dict(row, initiative_id="ini")) is None
    assert attach.schedule_for_spec(row)["id"] == "j"
    assert calls[0][0][0] == "initiative.attach_check"


def test_attach_suggests_never_attaches(monkeypatch):
    import initiatives.flag as fl
    import initiatives.notify as nt
    import initiatives.store as st
    monkeypatch.setattr(fl, "is_active", lambda t: True)

    def h(sql, p):
        if sql.startswith("SELECT id, tenant_id, user_message"):
            return [{"id": "spec_1", "user_message": "add Tamara refunds in Checkout.cs",
                     "initiative_id": None, "ref_code": "SQ-12"}]
        if sql.startswith("SELECT id, name, goal, status FROM initiatives"):
            return [{"id": "ini_1", "name": "Payments", "goal": "pay", "status": "executing"}]
        if "FROM epic_phases p" in sql:
            return [{"id": 11, "epic_id": 1, "title": "t", "outcome": "Pay with Tamara",
                     "status": "active", "initiative_id": "ini_1"}]
        if "count(*) AS n FROM initiative_code_links" in sql:
            return [{"initiative_id": "ini_1", "n": 2}]
        if "RETURNING id" in sql:
            return [{"id": 31}]
        return []
    db = FakeDB(h)
    monkeypatch.setattr(attach, "_db", lambda: db)
    monkeypatch.setattr(plan_store, "_db", lambda: db)
    monkeypatch.setattr(st, "resolve_cell", lambda *a: {"A": "u_a", "C": [], "I": [], "R": []})
    monkeypatch.setattr(st, "get", lambda t, i: {"id": i, "name": "Payments"})
    monkeypatch.setattr(st, "get_user", lambda u, t: {"id": u})
    monkeypatch.setattr(st, "update_snapshot", lambda *a: None)
    sent = []

    async def send(t, u, en, ar, **k):
        sent.append(en)
        return {"sent": False, "suppressed": True}
    monkeypatch.setattr(nt, "send", send)
    j = FakeJev("m11", 0.8)
    out = asyncio.run(attach.check(T, "spec_1", jev=j))
    assert out["outcome"] == "suggested" and out["decision_id"] == 31
    assert j.calls[0][0] == "spec_assignment" and j.calls[0][1] == "attach.spec"
    assert any("2 file(s)" in str(e) for e in j.calls[0][2])
    assert "/project attach ini_1 SQ-12 11" in sent[0]
    assert not any(s.startswith("UPDATE specs") for s, _ in db.sql)       # never auto-attach
    db.sql.clear()
    out = asyncio.run(attach.check(T, "spec_1", jev=FakeJev("none", 0.95)))
    assert out["outcome"] == "none" and not any("INSERT" in s for s, _ in db.sql)


# ── 3f plan-time touch warnings ──────────────────────────────────────────

def test_plan_paths_and_gate(monkeypatch):
    mp = {"files_to_modify": ["acmev1/ACA.API/Pay.cs", {"path": "./web/x.ts"}],
          "files_to_create": ["new.py"]}
    assert touch_alerts.plan_paths(mp, "acmev1") == ["new.py", "ACA.API/Pay.cs", "web/x.ts"]
    import initiatives.flag as fl
    import job_queue.durable as dq
    calls = []
    monkeypatch.setattr(dq, "enqueue", lambda *a, **k: calls.append((a, k)) or {"id": "j"})
    monkeypatch.setattr(fl, "is_active", lambda t: False)
    kw = dict(spec={"id": "spec_1", "tenant_id": T}, project={"id": "p1", "name": "acmev1"},
              milestone={}, session={}, machine_plan=mp)
    assert touch_alerts.schedule_for_plan(**kw) is None and not calls
    monkeypatch.setattr(fl, "is_active", lambda t: True)
    assert touch_alerts.schedule_for_plan(**kw)["id"] == "j"
    payload = calls[0][0][1]
    assert payload["source"] == "plan" and payload["files"][1] == "ACA.API/Pay.cs"


def test_pr_alert_dedupes_plan_alias(monkeypatch):
    def h(sql, p):
        if sql.startswith("SELECT 1 FROM initiative_touch_alerts"):
            return [{"x": 1}] if p[2] == "k_seen" else []
        if "RETURNING id" in sql:
            return [{"id": 1}]
        return []
    db = FakeDB(h)
    monkeypatch.setattr(touch_alerts, "_db", lambda: db)
    rows = [{"initiative_id": "i", "atlas_key": "k_seen", "project_id": "p", "file_path": "a"},
            {"initiative_id": "i", "atlas_key": "k_new", "project_id": "p", "file_path": "b"}]
    new = touch_alerts.record_new(T, "spec_1", rows, source="pr", ref="", batch_id="b",
                                  alias="es_5")
    assert [r["atlas_key"] for r in new] == ["k_new"]


# ── wiring ───────────────────────────────────────────────────────────────

def test_jobs_registered():
    from job_queue import durable_handlers  # noqa: F401
    from job_queue.durable_runner import handlers
    for jt in ("initiative.plan", "initiative.tick", "initiative.attach_check",
               "initiative.stale_check"):
        assert jt in handlers()


def test_schedule_plan_gated(monkeypatch):
    import initiatives.flag as fl
    import job_queue.durable as dq
    calls = []
    monkeypatch.setattr(dq, "enqueue", lambda *a, **k: calls.append((a, k)) or {"id": "j"})
    monkeypatch.setattr(fl, "is_active", lambda t: False)
    assert gates.schedule_plan(T, "i") is None and not calls
    monkeypatch.setattr(fl, "is_active", lambda t: True)
    assert gates.schedule_plan(T, "i")["id"] == "j"
    assert calls[0][1]["idempotency_key"] == "initiative.plan:i:auto"


def test_command_subs_and_jev_types():
    from commands.handlers import project
    for sub in ("plan", "go", "status", "attach"):
        assert project.parse(f"{sub} ini_1")[0] == sub and sub in project._HANDLERS
    assert project.parse("خطة ini_1")[0] == "plan"
    from v2 import jev_decisions as jd
    for t in ("spec_assignment", "decision_contradiction", "milestone_done"):
        assert not jd.type_config(t).get("unknown") and not jd.type_config(t)["irreversible"]


_MIG = (pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions"
        / "093_projects_execution.py")


def test_migration_093_additive():
    stub = types.ModuleType("alembic")
    stub.op = types.SimpleNamespace()
    saved = sys.modules.get("alembic")
    sys.modules["alembic"] = stub
    try:
        spec = importlib.util.spec_from_file_location("mig093", _MIG)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
    finally:
        if saved is not None:
            sys.modules["alembic"] = saved
        else:
            sys.modules.pop("alembic", None)
    assert m.revision == "093" and m.down_revision == "092"
    assert set(m.OLD_SOURCE_KINDS) < set(m.SOURCE_KINDS) and "initiative" in m.SOURCE_KINDS
    for _t, ddl in m.ALTERS:
        assert "ADD COLUMN IF NOT EXISTS" in ddl and "NOT NULL" not in ddl.upper()
        assert "DEFAULT" not in ddl.upper()


# ── 3b / 3c gates ────────────────────────────────────────────────────────

def _gate_env(monkeypatch, handler=None):
    import initiatives.approvals as ap
    import initiatives.flag as fl
    monkeypatch.setattr(fl, "is_active", lambda t: True)
    db = FakeDB(handler or (lambda s, p: [{"id": 501}] if "RETURNING id" in s else []))
    monkeypatch.setattr(plan_store, "_db", lambda: db)
    monkeypatch.setattr(gates, "_a_user", lambda t, i, d: ({"A": "u_a", "C": [], "I": []},
                                                           {"id": "u_a", "role": "owner"}))
    asked = []

    async def req(**kw):
        asked.append(kw)
        return {}
    monkeypatch.setattr(ap, "request_decision", req)
    return db, asked


def test_checkin_proposes_once_and_confirm_adds_specs(monkeypatch):
    import json
    db, asked = _gate_env(monkeypatch)
    specs = [{"title": f"Step {i}", "brief": "b", "repo": "api", "depends_on": [], "files": []}
             for i in range(5)]

    async def detail(t, ini, m, ms, note=""):
        return {"specs": specs, "changes": "added refunds" if note else "", "injected": [1],
                "validation": pl.validate_specs(specs)}
    monkeypatch.setattr(gates, "detail_milestone", detail)
    monkeypatch.setattr(gates, "_pending_for", lambda *a: None)
    m = {"id": 12, "epic_id": 1, "n": 2, "outcome": "Refunds work", "title": "Refunds"}
    out = asyncio.run(gates.ensure_checkin(T, {"id": "ini_1", "name": "P"}, m, []))
    assert out["action"] == "checkin_asked" and out["specs"] == 5
    ins = [p for s, p in db.sql if s.startswith("INSERT INTO decision_log")][0]
    assert ins[1] == "milestone_checkin" and ins[2] == "milestone" and ins[5] == 12
    assert any("checkin_state = %s" in s and p[0] == "asked" for s, p in db.sql)
    assert "/project go ini_1" in asked[0]["en"] and "Next goal: Refunds work" in asked[0]["en"]
    monkeypatch.setattr(gates, "_pending_for", lambda *a: {"id": 1})
    assert asyncio.run(gates.ensure_checkin(T, {"id": "ini_1"}, m, []))["action"] == \
        "checkin_waiting"

    def h(sql, p):
        if sql.startswith("SELECT * FROM decision_log"):
            return [{"id": 501, "decision_type": "milestone_checkin", "status": "proposed",
                     "raci_snapshot": {"A": "u_a"}, "milestone_id": 12, "feature_id": 1,
                     "body": json.dumps({"specs": specs})}]
        if sql.startswith("SELECT 1 FROM epics"):
            return [{"x": 1}]
        return []
    db2 = FakeDB(h)
    monkeypatch.setattr(plan_store, "_db", lambda: db2)
    specs[1]["depends_on"] = ["Merged in goal 1"]          # a dep on an EARLIER goal's spec
    monkeypatch.setattr(plan_store, "tree", lambda t, i: [
        {"id": 11, "specs": [{"title": "Merged in goal 1"}]}, {"id": 12, "specs": []}])
    res = gates.confirm_checkin(T, "ini_1", 501, "u_a")
    assert res == {"milestone_id": 12, "epic_id": 1, "specs": 5}
    sqls = [s for s, _ in db2.sql]
    assert sum(1 for s in sqls if s.startswith("INSERT INTO epic_specs")) == 5
    assert any(s.startswith("DELETE FROM epic_specs") and "status = 'planned'" in s for s in sqls)
    assert any("checkin_at = now()" in s for s in sqls)
    import initiatives.store as st
    with pytest.raises(st.StoreError):
        gates.confirm_checkin(T, "ini_1", 501, "u_intruder")


def test_milestone_done_uses_jev_shadow_and_asks_a(monkeypatch):
    db, asked = _gate_env(monkeypatch)
    monkeypatch.setattr(gates, "_pending_for", lambda *a: None)
    m = {"id": 12, "epic_id": 1, "n": 1, "outcome": "Pay with Tamara",
         "acceptance": ["Pay 100 SAR"], "specs": [{"title": "Tamara API", "status": "merged",
                                                    "pr_urls": ["https://github.com/o/r/pull/1"]}]}
    j = FakeJev("yes", 0.8)
    out = asyncio.run(gates.ensure_done(T, {"id": "ini_1", "name": "P"}, m, [], jev=j))
    # 2026-10-29 (phase 1 E): Jev judges on the REAL RUN evidence — with no real run
    # of the goal it can never say "yes" (capped to "unverified").
    assert out["action"] == "done_asked" and out["jev"]["verdict"] == "unverified"
    assert out["jev"]["capped_by"] == "no real run of the goal"
    assert j.calls[0][0] == "milestone_done" and j.calls[0][1] == "execution.milestone_done"
    assert "acceptance: Pay 100 SAR" in j.calls[0][2]
    assert any("real run: NONE" in e for e in j.calls[0][2])
    ins = [p for s, p in db.sql if s.startswith("INSERT INTO decision_log")][0]
    assert ins[1] == "milestone_done" and ins[10] == "proposed" and ins[14] == "unverified"
    assert "/project approve ini_1" in asked[0]["en"] and "Pay 100 SAR" in asked[0]["en"]


def test_change_at_done_gate_adds_followup(monkeypatch):
    import initiatives.store as st
    db, _asked = _gate_env(monkeypatch, lambda s, p: (
        [{"id": 9}] if "RETURNING id" in s else
        [{"n": 4}] if "MAX(order_idx)" in s else
        [{"id": 77, "decision_type": "milestone_done", "status": "proposed",
          "raci_snapshot": {"A": "u_a"}, "milestone_id": 12, "feature_id": 1, "body": "{}"}]
        if s.startswith("SELECT * FROM decision_log") else []))
    gate = {"id": 77, "decision_type": "milestone_done", "milestone_id": 12, "feature_id": 1,
            "raci_snapshot": {"A": "u_a"}}
    monkeypatch.setattr(gates, "pending_gate", lambda t, i: gate)
    kicks = []
    monkeypatch.setattr(execution, "schedule_tick", lambda *a, **k: kicks.append(k))
    msg = asyncio.run(gates.change(T, {"id": "ini_1"}, {"id": "u_a"}, "refund button missing"))
    assert "follow-up" in msg
    sqls = [s for s, _ in db.sql]
    assert any(s.startswith("INSERT INTO epic_specs") for s in sqls)
    assert any("status = 'rejected'" in s for s in sqls)
    notes = [p for s, p in db.sql if s.startswith("INSERT INTO decision_log")]
    assert notes and notes[0][10] == "active" and notes[0][6] == "refund button missing"
    with pytest.raises(st.StoreError):
        asyncio.run(gates.change(T, {"id": "ini_1"}, {"id": "u_x"}, "nope"))


def test_code_block_uses_customer_repo_names():
    rows = [{"project_id": "p1", "repo_name": "sso", "file_path": "a.cs", "status": "confirmed"},
            {"project_id": "p1", "repo_name": "sso", "file_path": "b.cs", "status": "rejected"}]
    out = pl.code_block(rows, {"p1": "Auth Server"})
    # 2026-10-27: an EXISTING ENTITIES block per repo (customer repo names)
    assert out.startswith("EXISTING ENTITIES") and "- Auth Server: 1 linked files" in out
    assert "sso" not in out and "b.cs" not in out


def test_stale_candidates_skip_bulk_review_decision(monkeypatch):
    db = FakeDB()
    monkeypatch.setattr(memory, "_db", lambda: db)
    memory.stale_candidates(T, ["k1"])
    sql = db.sql[0][0]
    assert "IS DISTINCT FROM 'review:done'" in sql and "<= 25" in sql
    assert memory.stale_candidates(T, []) == []


# ── a spec that ended without a PR → the A decides (skip / retry) ─────────

def test_failed_spec_asks_the_a_once_and_is_held(monkeypatch):
    from initiatives import approvals
    from v2.epics import orchestrator as eo
    ms = _ms(statuses=("merged", "merged", "failed"))
    _tick_env(monkeypatch, ms, mode="on")
    monkeypatch.setattr(execution, "recapture_prs", lambda specs: [])
    monkeypatch.setattr(eo, "refresh_pr_merges", lambda specs, tenant_id="": 0)
    monkeypatch.setattr(plan_store, "events_for", lambda ids, kind: [
        {"data_json": {"phone": "epic:1:3", "message": "*❌ Couldn't finish* — nothing to change"}},
        {"data_json": {"phone": "epic:1:9", "message": "other spec"}}])
    asked = []

    async def ask(**k):
        asked.append(k)
        return 55
    monkeypatch.setattr(approvals, "ask_open_question", ask)
    out = asyncio.run(execution.tick(T, "ini_1", orch=object()))
    assert out["asked"] == [3] and len(asked) == 1
    q = asked[0]
    assert q["subject_kind"] == "epic_spec" and q["subject_key"] == "3"
    assert "nothing to change" in q["question"] and "skip" in q["question"]
    assert "other spec" not in q["question"] and "*" not in q["question"]
    # an open question already exists → not asked again
    monkeypatch.setattr(plan_store, "open_spec_questions", lambda t, i: {3})
    asked.clear()
    out = asyncio.run(execution.tick(T, "ini_1", orch=object()))
    assert not asked and "asked" not in out


def test_answer_skip_drops_the_step_retry_redispatches_a_new_spec(monkeypatch):
    upd, ev, sched = [], [], []
    monkeypatch.setattr(plan_store, "epic_spec", lambda t, i: {
        "id": i, "brief": "b", "status": "failed", "initiative_id": "ini_1", "epic_id": 1})
    monkeypatch.setattr(plan_store, "update_epic_spec", lambda t, i, **f: upd.append((i, f)))
    monkeypatch.setattr(plan_store, "event", lambda eid, kind, data: ev.append(kind))
    monkeypatch.setattr(execution, "schedule_tick", lambda *a, **k: sched.append(k))
    q = {"id": 9, "subject_kind": "epic_spec", "subject_key": "3"}
    res = execution.on_answer(tenant_id=T, initiative_id="ini_1", question=q,
                              answer="skip — PR #2 already did it", user_id="u_a")
    assert res == {"skipped_epic_spec": 3} and upd[-1][1]["status"] == "skipped"
    assert ev == ["skipped_by_a"] and sched
    res = execution.on_answer(tenant_id=T, initiative_id="ini_1", question=q,
                              answer="use the store helper instead", user_id="u_a")
    assert res == {"resumed_epic_spec": 3}
    assert upd[-1][1]["status"] == "planned" and upd[-1][1]["spec_id"] is None
    assert execution.skip_answer("تخطى هالخطوة") and not execution.skip_answer("retry it")


def test_spent_cents_counts_stamped_specs_too(monkeypatch):
    seen = []

    class DB:
        def fetch_one(self, sql, args):
            seen.append((sql, args))
            return {"c": 28}
    monkeypatch.setattr(plan_store, "_db", lambda: DB())
    assert plan_store.spec_spent_cents(T, "ini_1") == 28
    sql, args = seen[0]
    assert "s.initiative_id = %s" in sql and "es.spec_id" in sql
    assert args == ("ini_1", T, T, "ini_1")
