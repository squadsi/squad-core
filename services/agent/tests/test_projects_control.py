"""test_projects_control — pause / resume / cancel a project + architecture
assumptions are never silent (owner run 2026-10-26: the funnels plan assumed
NestJS + PostgreSQL while every existing system is C# .NET / Python on SQL
Server; the owner had to ask ops to stop the project)."""
from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timezone

import pytest

from initiatives import architecture as arch
from initiatives import control, stacks, store

T = "tenant_aca"
ALEX = {"id": "u_alex", "tenant_id": T, "role": "owner", "name": "Alex"}
DEV = {"id": "u_dev", "tenant_id": T, "role": "reviewer", "name": "Dev"}

NEST_119 = ("Stack proposal: FunnelsBack is a NestJS (TypeScript) API with PostgreSQL. Funnels "
            "Front is an Angular standalone app in TypeScript, matching Main App's Angular base "
            "so later integration is a module move.")


class FakeCur:
    def __init__(self, script):
        self.script, self.sql, self._rows = script, [], []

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

    def sqls(self, sub):
        return [s for s, _p in self.cur.sql if sub in s]


def _ini(status="executing", kind="new"):
    return {"id": "ini_1", "tenant_id": T, "name": "The funnels", "kind": kind,
            "status": status, "charter_json": {}}


# ── architecture: classification + cards (PURE) ──────────────────────────

def test_classify_the_silent_stack_assumption():
    cats = arch.classify(NEST_119)
    assert "language_framework" in cats and "database" in cats


def test_classify_other_topics():
    assert "auth" in arch.classify("Owner identity comes from the existing Main App login "
                                   "token; no new login is built.")
    assert "data_access" in arch.classify("The existing AI project endpoints are called as they "
                                          "are from FunnelsBack.")
    assert "hosting" in arch.classify("FunnelsBack is deployed on AWS Lambda.")
    assert arch.classify("The MVP covers 3-5 step funnels built with a wizard.") == []


def test_accepted_answers():
    for a in ("ok", "OK!", "yes", "approve", "موافق", "تمام", "as proposed"):
        assert arch.accepted(a), a
    for a in ("C# .NET on SQL Server", "no, use python", "ok but use mssql"):
        assert not arch.accepted(a), a


def test_items_group_by_category_and_force_stack_for_new_builds():
    items = arch.items_for([{"text": NEST_119}, {"text": "Login uses the Main App token."}],
                           decided=set(), require=("language_framework", "database"))
    cats = [i["cat"] for i in items]
    assert cats == ["language_framework", "database", "auth", "integration"]
    assert items[0]["texts"] == [NEST_119] and not items[0]["forced"]
    # nothing about the stack in the plan → still asked for a new build
    forced = arch.items_for([], decided=set(), require=("language_framework", "database"))
    assert [i["cat"] for i in forced] == ["language_framework", "database"]
    assert all(i["forced"] for i in forced)
    # already decided → never asked again
    left = arch.items_for([{"text": NEST_119}], decided={"language_framework", "database"})
    assert [i["cat"] for i in left] == ["integration"]


def test_question_text_shows_existing_stacks():
    it = arch.items_for([{"text": NEST_119}], decided=set())[0]
    q = arch.question_text(it, stacks_line="Acme Backend V1: C# .NET on SQL Server",
                           target="FunnelsBack")
    assert "NestJS" in q
    # 2026-10-26 owner: buttons, never "Reply 'ok'"; 2026-10-27: no legend line either
    assert "'ok'" not in q and "✅ OK =" not in q and "My recommendation" in q
    f = arch.question_text({"cat": "database", "texts": [], "forced": True}, stacks_line="")
    assert "won't guess" in f


# ── stacks (PURE summarize) ──────────────────────────────────────────────

def test_stacks_summarize_acme_shapes():
    v1 = stacks.summarize("Acme Backend V1", exts={"cs": 2379, "md": 195},
                          paths=["ACA.API/acme.csproj", "ACA.API/appsettings.json"],
                          hits={"db:SQL Server": 30})
    assert v1["label"] == "Acme Backend V1: C# .NET (ASP.NET Core) on SQL Server"
    v2 = stacks.summarize("Acme Python Backend V2", exts={"py": 138, "html": 19},
                          hits={"db:SQL Server": 9, "fw:Django": 30}, orms=["django"])
    assert v2["label"] == "Acme Python Backend V2: Python (Django) on SQL Server"
    fe = stacks.summarize("Acme Main App", exts={"ts": 2247, "scss": 819},
                          paths=["angular.json", "package.json"])
    assert fe["label"] == "Acme Main App: TypeScript (Angular)"
    assert stacks.line([v1, fe]).count(";") == 1
    assert stacks.summarize("Empty", exts={"md": 1})["language"] == ""


# ── control: who, what, winding down (no PR ever touched) ────────────────

def test_actions_for_status():
    assert control.actions_for(_ini("executing")) == ["pause", "cancel"]
    # 2026-10-26 lifecycle: a project that is not running can also be archived
    assert control.actions_for(_ini("paused")) == ["resume", "cancel", "archive"]
    assert control.actions_for(_ini("done")) == ["archive"]
    assert control.actions_for(_ini("archived")) == ["archive"]     # legacy 'archived' = cancelled


def test_may_control(monkeypatch):
    monkeypatch.setattr(store, "resolve_cell", lambda *a: {"A": "u_dev"})
    assert control.may_control(T, _ini(), ALEX)
    assert control.may_control(T, _ini(), control.system_actor(T, on_behalf_of="u_alex"))
    assert control.may_control(T, _ini(), {**DEV, "role": "senior_reviewer"})  # the A
    monkeypatch.setattr(store, "resolve_cell", lambda *a: {"A": "u_alex"})
    assert not control.may_control(T, _ini(), {**DEV, "role": "senior_reviewer"})
    assert not control.may_control(T, _ini(), {**ALEX, "tenant_id": "other"})


def test_decide_wind_down():
    assert control.decide_wind_down(session_state="spec_pending_approval", prs=[]) == "cancel"
    assert control.decide_wind_down(session_state="executing", prs=[]) == "cancel"
    assert control.decide_wind_down(session_state="completed", prs=["u"]) == "capture"
    assert control.decide_wind_down(session_state="completed", prs=[]) == "replan"
    assert control.decide_wind_down(session_state="", prs=[]) == "replan"


@pytest.fixture
def wind(monkeypatch):
    from initiatives import plan_store
    from v2.epics import driver
    from v2.epics import orchestrator as eo
    got = {"updates": [], "cancelled": [], "events": []}
    tree = [{"id": 34, "specs": [
        {"id": 41, "epic_id": 18, "status": "merged", "spec_id": "s41"},
        {"id": 42, "epic_id": 18, "status": "dispatched", "spec_id": None},
        {"id": 43, "epic_id": 18, "status": "planned", "spec_id": None},
        {"id": 45, "epic_id": 18, "status": "dispatched", "spec_id": "spec_a64"}]}]
    sessions = {"epic:18:42": {"id": "sess42", "state": "spec_pending_approval",
                               "data": {"spec_id": "spec_1e6"}},
                "epic:18:45": {"id": "sess45", "state": "completed",
                               "data": {"spec_id": "spec_a64"}}}
    monkeypatch.setattr(plan_store, "tree", lambda t, i: tree)
    monkeypatch.setattr(plan_store, "event", lambda e, k, d: got["events"].append((k, d)))
    monkeypatch.setattr(control, "_latest_session", lambda phone, t: sessions.get(phone))
    monkeypatch.setattr(driver, "pr_urls_from_spec",
                        lambda s: ["https://github.com/Acme/funnelsfront/pull/1"]
                        if s == "spec_a64" else [])
    monkeypatch.setattr(eo, "_update_spec", lambda rid, **kw: got["updates"].append((rid, kw)))
    monkeypatch.setattr(control, "cancel_session",
                        lambda s, reason: got["cancelled"].append(s["id"]) or {"session": s["id"]})
    return got


def test_stop_in_flight_cancels_live_and_captures_finished(wind):
    rep = control.stop_in_flight(T, "ini_1", reason="owner paused project")
    by = {r["epic_spec"]: r for r in rep}
    assert set(by) == {42, 45}                       # merged / planned untouched
    assert by[42]["action"] == "cancel" and by[42]["after"] == "planned"
    assert by[45]["action"] == "capture" and by[45]["after"] == "pr_open"
    assert wind["cancelled"] == ["sess42"]           # the finished session is not touched
    assert (42, {"status": "planned", "spec_id": None}) in wind["updates"]
    assert (45, {"status": "pr_open", "pr_urls": ["https://github.com/Acme/funnelsfront/"
                                                   "pull/1"], "spec_id": "spec_a64"}) \
        in wind["updates"]


def test_cancel_session_never_closes_prs(monkeypatch):
    """The customer ❌ path closes the draft PR (pr_lifecycle); a pause must not."""
    import pr_lifecycle
    from v2 import cancellation
    from v2 import spec as v2spec
    from v2.orchestration import session_manager
    calls = []
    monkeypatch.setattr(pr_lifecycle, "close_pr_and_delete_branch",
                        lambda **kw: calls.append(("CLOSE_PR", kw)), raising=False)
    monkeypatch.setattr(session_manager, "update", lambda sid, **kw: calls.append(("sess", kw)))
    monkeypatch.setattr(v2spec, "get_spec", lambda s: {"state": "pending_approval"})
    monkeypatch.setattr(v2spec, "update_spec", lambda s, **kw: calls.append(("spec", kw)))
    monkeypatch.setattr(cancellation, "cascade_cancel_to_milestones",
                        lambda s, **kw: calls.append(("cascade", kw)) or 2)
    monkeypatch.setattr(cancellation, "invalidate_cache", lambda s="": None)
    from v2.orchestration import auto_approve
    monkeypatch.setattr(auto_approve, "disarm", lambda sid, reason="": calls.append(("disarm",)))
    out = control.cancel_session({"id": "sess42", "data": {"spec_id": "spec_1e6"}},
                                 reason="paused")
    kinds = [c[0] for c in calls]
    assert "CLOSE_PR" not in kinds
    assert ("sess", {"state": "cancelled"}) in calls and ("spec", {"state": "cancelled"}) in calls
    assert out["spec_cancelled"] and out["milestones"] == 2


def _pause_db(monkeypatch, ini):
    fdb = FakeDB([("FOR UPDATE", [ini]), ("INSERT INTO decision_log", [{"id": 300}]),
                  ("decision_type = 'project_pause'", [{"id": 300, "body": {
                      "status_before": "executing"}}])])
    monkeypatch.setattr(store, "_db", lambda: fdb)
    monkeypatch.setattr(store, "_json", lambda v: v)
    monkeypatch.setattr(store, "update_snapshot", lambda *a, **k: None)
    monkeypatch.setattr(store, "resolve_cell", lambda *a: {"A": "u_alex", "I": ["u_dev"]})
    return fdb


def test_pause_by_system_actor_records_decision_and_notifies(monkeypatch):
    fdb = _pause_db(monkeypatch, _ini("executing"))
    sent = []
    monkeypatch.setattr(control, "_notify",
                        lambda t, ini, actor, en, ar, kind: _coro(sent.append((kind, en)) or [1]))
    monkeypatch.setattr(control, "stop_in_flight", lambda t, i, reason: [{"action": "cancel"}])
    actor = control.system_actor(T, on_behalf_of="u_alex")
    res = asyncio.run(control.pause(tenant_id=T, initiative_id="ini_1", actor=actor,
                                    reason="owner requested stop", source="ops"))
    assert res["status_before"] == "executing" and res["decision_id"] == 300
    assert fdb.sqls("SET status = 'paused'")
    ins = [p for s, p in fdb.cur.sql if "INSERT INTO decision_log" in s][0]
    assert "project_pause" in ins and "system:ops" in ins     # never recorded as the owner
    assert sent and sent[0][0] == "project_paused"


def test_pause_refusals(monkeypatch):
    _pause_db(monkeypatch, _ini("paused"))
    with pytest.raises(store.StoreError, match="already_paused"):
        asyncio.run(control.pause(tenant_id=T, initiative_id="ini_1", actor=ALEX))
    _pause_db(monkeypatch, _ini("done"))
    with pytest.raises(store.StoreError, match="not_pausable"):
        asyncio.run(control.pause(tenant_id=T, initiative_id="ini_1", actor=ALEX))
    _pause_db(monkeypatch, _ini("executing"))
    monkeypatch.setattr(store, "resolve_cell", lambda *a: {"A": "u_alex"})
    with pytest.raises(store.StoreError, match="not_accountable"):
        asyncio.run(control.pause(tenant_id=T, initiative_id="ini_1",
                                  actor={**DEV, "role": "senior_reviewer"}))


def _coro(v):
    async def _c():
        return v
    return _c()


def test_resume_held_by_open_architecture_cards(monkeypatch):
    _pause_db(monkeypatch, _ini("paused"))
    monkeypatch.setattr(store, "get", lambda t, i: _ini("paused"))
    monkeypatch.setattr(arch, "resume_check", lambda t, ini: _coro({"open": [501, 502],
                                                                   "asked": [501, 502]}))
    res = asyncio.run(control.resume(tenant_id=T, initiative_id="ini_1", actor=ALEX))
    assert res == {"resumed": False, "status_after": "paused", "held": [501, 502],
                   "asked": [501, 502], "changed": []}


def test_resume_needs_replan_after_changed_answer(monkeypatch):
    _pause_db(monkeypatch, _ini("paused"))
    monkeypatch.setattr(store, "get", lambda t, i: _ini("paused"))
    monkeypatch.setattr(arch, "resume_check",
                        lambda t, ini: _coro({"open": [], "changed": ["Database: SQL Server"]}))
    res = asyncio.run(control.resume(tenant_id=T, initiative_id="ini_1", actor=ALEX))
    assert res["needs_replan"] and not res["resumed"]


def test_resume_runs_again_and_kicks_the_tick(monkeypatch):
    fdb = _pause_db(monkeypatch, _ini("paused"))
    fdb.cur.script.insert(0, ("status = 'paused' RETURNING id", [{"id": "ini_1"}]))
    monkeypatch.setattr(store, "get", lambda t, i: _ini("paused"))
    monkeypatch.setattr(arch, "resume_check", lambda t, ini: _coro({"open": [], "changed": []}))
    monkeypatch.setattr(control, "_notify", lambda *a: _coro([]))
    from initiatives import execution
    ticks = []
    monkeypatch.setattr(execution, "schedule_tick",
                        lambda t, i, **kw: ticks.append(kw) or {"id": "jt"})
    res = asyncio.run(control.resume(tenant_id=T, initiative_id="ini_1", actor=ALEX))
    assert res["resumed"] and res["status_after"] == "executing" and ticks


def test_tick_stops_for_a_paused_project(monkeypatch):
    from initiatives import execution, flag
    monkeypatch.setattr(flag, "is_active", lambda t: True)
    monkeypatch.setattr(store, "get", lambda t, i: _ini("paused"))
    out = asyncio.run(execution.tick(T, "ini_1"))
    assert out["action"] == "not_executing"
    assert not execution._still_executing(T, "ini_1")   # the tick chain ends too


# ── approve_plan refuses while architecture is open / paused ─────────────

def test_approve_plan_refuses_open_architecture(monkeypatch):
    from initiatives import plan_store
    fdb = FakeDB([("FOR UPDATE", [_ini("planning")])])
    monkeypatch.setattr(store, "_db", lambda: fdb)
    monkeypatch.setattr(plan_store, "_db", lambda: fdb)
    monkeypatch.setattr(plan_store, "_lock_decision", lambda *a: {"id": 118, "body_json": {}})
    monkeypatch.setattr(arch, "plan_blockers",
                        lambda t, i, d: [{"id": 501, "subject_key": "plan:118:database"}])
    with pytest.raises(store.StoreError, match="questions_open"):
        plan_store.approve_plan(tenant_id=T, initiative_id="ini_1", decision_id=118,
                                user_id="u_alex")


def test_approve_plan_refuses_paused(monkeypatch):
    from initiatives import plan_store
    fdb = FakeDB([("FOR UPDATE", [_ini("paused")])])
    monkeypatch.setattr(store, "_db", lambda: fdb)
    monkeypatch.setattr(plan_store, "_db", lambda: fdb)
    with pytest.raises(store.StoreError, match="project_paused"):
        plan_store.approve_plan(tenant_id=T, initiative_id="ini_1", decision_id=118,
                                user_id="u_alex")


def test_answered_reads_binding_text(monkeypatch):
    rows = [{"id": 501, "status": "active", "subject_key": "plan:118:database",
             "outcome": "answer: ok", "title": "q", "decided_at": datetime.now(timezone.utc),
             "raci_snapshot": {"arch": {"cat": "database", "texts": ["PostgreSQL"]},
                               "arch_accepted": True}},
            {"id": 502, "status": "active", "subject_key": "resume:language_framework",
             "outcome": "answer: C# .NET 8 Web API", "title": "q",
             "decided_at": datetime.now(timezone.utc), "raci_snapshot": {}}]
    monkeypatch.setattr(arch, "_rows", lambda t, i, s=None: rows)
    got = arch.answered(T, "ini_1")
    assert got[0]["accepted"] and got[0]["text"] == "Database: PostgreSQL"
    assert not got[1]["accepted"] and got[1]["text"] == "Language / framework: C# .NET 8 Web API"


# ── command parsing + kickoff stack question ─────────────────────────────

def test_parse_control_subcommands():
    from commands.handlers.project import parse
    assert parse("pause ini_1 wrong stack") == ("pause", "ini_1 wrong stack")
    assert parse("stop ini_1") == ("pause", "ini_1")
    assert parse("cancel ini_1") == ("cancel", "ini_1")
    assert parse("وقف ini_1") == ("pause", "ini_1")
    assert parse("unpause ini_1") == ("resume", "ini_1")


def test_kickoff_stack_question_is_grounded():
    from initiatives import kickoff_state as ks
    en, ar = ks.stack_question("Acme Backend V1: C# .NET on SQL Server")
    assert "database" in en and "C# .NET on SQL Server" in en and "SQL Server" in ar
    st = {"kind": "new", "slots": {"goal": "g", "users": "u", "scope_in": ["a"],
                                   "scope_out": ["b"], "constraints": ["c"]},
          "stacks": "Acme Backend V1: C# .NET on SQL Server"}
    slot, q_en, _q_ar = ks.next_question(st)
    assert slot == "stack" and "C# .NET on SQL Server" in q_en



# ── owner correction 10:15: vibe files + explicit recommendations + Jev filter ──

def test_vibe_pack_reasoning_first_and_budgeted():
    from initiatives import vibe
    files = [("workspace/CLAUDE.md", 3.0, "# Style\nUse tabs.\n# Database\nAll data in SQL Server."),
             ("workspace/REASONING.md", 5.0, "# Architecture\nNew services are C# .NET 8 "
                                             "Web APIs on SQL Server.\n# Misc\nx"),
             ("FunnelsBack/AGENTS.md", 2.5, "# Notes\n" + "y " * 5000)]
    res = vibe.pack(files, query="backend database", cap_tokens=200)
    assert res["cites"][0] == "workspace/REASONING.md § Architecture"
    assert "[vibe: workspace/REASONING.md § Architecture]" in res["block"]
    assert len(res["block"]) <= 200 * 4 + 50


def test_vibe_sections_split():
    from initiatives import vibe
    s = vibe.sections("intro text\n## A\nbody a\n### B\nbody b")
    assert [h for h, _b in s] == ["intro", "A", "B"]


def test_plan_keeps_explicit_architecture_recommendations():
    from initiatives import plan as pl
    p = pl.normalize_plan({"features": [], "architecture": [
        {"topic": "Database", "recommendation": "SQL Server, like Backend V1",
         "evidence": ["[vibe: workspace/REASONING.md § Architecture]"]}, "junk-only-string"]})
    assert p["architecture"][0]["topic"] == "database"
    assert p["architecture"][0]["evidence"] == ["[vibe: workspace/REASONING.md § Architecture]"]
    assert "ARCHITECTURE FIRST" in pl.PLAN_SYSTEM and "REASONING.md" in pl.PLAN_SYSTEM
    assert "REASONING.md" in pl.DETAIL_SYSTEM


def test_items_from_recommendations_with_evidence():
    items = arch.items_for([], decided=set(), recommendations=[
        {"topic": "db", "recommendation": "SQL Server", "evidence": ["Backend V1 uses it"]},
        {"topic": "", "recommendation": "Reuse the Main App login token"}])
    by = {i["cat"]: i for i in items}
    assert by["database"]["evidence"] == ["Backend V1 uses it"]
    assert by["auth"]["texts"] == ["Reuse the Main App login token"]


class _Jev:
    def __init__(self, verdict, act=True):
        self.verdict, self.act, self.calls = verdict, act, []

    def decide(self, dtype, state, evidence, **kw):
        self.calls.append((dtype, kw.get("seam"), evidence))
        return {"verdict": self.verdict, "act": self.act, "confidence": 0.9,
                "outcome": "confident", "mode": kw.get("mode")}


def test_jev_drops_immaterial_but_never_a_new_builds_stack(monkeypatch):
    monkeypatch.setattr(arch, "_jev_mode", lambda t: "enforce")
    j = _Jev("no")
    hosting = {"cat": "hosting", "texts": ["Same AWS account"], "evidence": []}
    assert not arch.surface_or_drop(T, "ini_1", hosting, seam=arch.SEAM_PLAN, kind="new",
                                    jev=j)["surface"]
    db = {"cat": "database", "texts": ["PostgreSQL"], "evidence": []}
    res = arch.surface_or_drop(T, "ini_1", db, seam=arch.SEAM_PLAN, kind="new", jev=j)
    assert res["surface"] and res["jev"]["floor"]
    assert j.calls[0][0] == "architecture_surface" and j.calls[0][1] == "plan.architecture_surface"
    # shadow (act False) or a 'yes' → surfaced
    assert arch.surface_or_drop(T, "i", hosting, seam="s", jev=_Jev("no", act=False))["surface"]
    assert arch.surface_or_drop(T, "i", hosting, seam="s", jev=_Jev("yes"))["surface"]


def test_filter_items_logs_dropped(monkeypatch):
    monkeypatch.setattr(arch, "_jev_mode", lambda t: "enforce")
    monkeypatch.setattr(arch, "stacks_line", lambda t, i: "Backend V1: C# .NET on SQL Server")
    from initiatives import vibe
    monkeypatch.setattr(vibe, "block", lambda *a, **k: {"block": "", "cites": []})
    dropped = []
    monkeypatch.setattr(arch, "_log_dropped", lambda t, i, it, v, s: dropped.append(it["cat"]))
    items = [{"cat": "hosting", "texts": ["x"], "evidence": []},
             {"cat": "language_framework", "texts": ["NestJS"], "evidence": []}]
    kept = arch.filter_items(T, _ini(kind="new"), items, seam=arch.SEAM_PLAN, source="plan:1",
                             jev=_Jev("no"))
    assert [k["cat"] for k in kept] == ["language_framework"] and dropped == ["hosting"]


def test_jev_type_registered_reversible():
    from v2 import jev_decisions as jd
    cfg = jd.type_config("architecture_surface")
    assert not cfg.get("unknown") and cfg["irreversible"] is False

