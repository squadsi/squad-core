"""test_decision_change_entities — a mid-project decision change + inventory evidence.

Owner run 2026-10-27 (Acme Funnels, replayed with SYNTHETIC fixtures — no
customer data): the inventory confirmed a working funnels engine in the parent
repo "Backend V1" (a Funnels model, the AddFunnelsEngine migration,
FunnelsController …) while the plan — fed only "10 alphabetical paths" —
created a NEW Funnels table + DbContext migration in FunnelsBack and wrote
"existing funnels not verified" as a silent assumption. Then the owner chose to
reuse V1's engine through its API ("option b"), which needs approved decisions
changed mid-project.

Pinned here:
  * EXISTING ENTITIES per repo replace the 10 paths (plan + milestone split);
  * the regression: V1 has funnels, the plan creates a Funnels table → the
    ♻️ / ➕ / 🆕 card is raised (never a silent assumption) and the step is held
    at dispatch; doubting assumptions are rejected;
  * the owner's choice binds the plan (violations, reconciliation goal);
  * 🔁 change an approved decision: recorded as the owner, project paused,
    one card, the old decision superseded, the last answer → replan with
    «رح نشيل / رح نغيّر» (Squad's diff fills what the draft misses).
"""
from __future__ import annotations

import asyncio
import contextlib

import pytest

from chat import cards
from initiatives import architecture, control, gates, reuse, store
from initiatives import decision_change as dc
from initiatives import entities as ent
from initiatives import plan as pl

T, IID = "t_syn", "ini_syn"
V1, FB, FR = "Backend V1", "FunnelsBack", "Funnels Front"
NAMES = {"p_v1": V1, "p_fb": FB, "p_fr": FR}
ALEX = {"id": "u_alex", "tenant_id": T, "role": "owner", "name": "Alex"}


def _row(pid, path, role="integration", conf=0.85, health="working", status="confirmed"):
    return {"project_id": pid, "repo_name": {"p_v1": "backendv1", "p_fb": "funnelsback",
                                             "p_fr": "funnelsfront"}[pid],
            "file_path": path, "status": status, "health": health, "confidence": conf,
            "item_kind": "file", "evidence_json": {"role": role}}


ROWS = [
    _row("p_v1", "Data/Models/DEF_Funnels.cs", "data_model", 0.92),
    _row("p_v1", "Data/Models/DEF_Users.cs", "data_model", 0.9),
    _row("p_v1", "Data/Migrations/20260101000000_AddFunnelsEngine.cs", "migration", 0.81),
    _row("p_v1", "Data/Migrations/20260102000000_AddFunnelSteps.cs", "migration", 0.7),
    _row("p_v1", "API/Controllers/FunnelsController.cs", "integration", 0.88),
    _row("p_v1", "API/Controllers/PublicFunnelController.cs", "integration", 0.76),
    _row("p_v1", "API/Features/FunnelsFeatures/Dtos/FunnelTemplateDto.cs", "data_model", 0.88),
    _row("p_v1", "Services/FunnelRoutingService.cs", "integration", 0.8),
    _row("p_v1", "Docs/readme.md", "docs", 0.5),
    _row("p_v1", "Old/FunnelLegacy.cs", "data_model", 0.9, status="rejected"),
    _row("p_fb", "Program.cs", "other", 0.9),
]
DB_SPEC = {"title": "Own SQL Server database with EF Core", "repo": FB,
           "brief": "Add FunnelsDbContext and the initial migration creating the Funnels table."}
CREATE_SPEC = {"title": "Create and show a funnel", "repo": FB,
               "brief": "POST/GET /funnels storing a new Funnel entity in the Funnels table."}


def _plan():
    return {"features": [{"title": "Funnels", "milestones": [{
        "title": "M1", "outcome": "you can create a funnel", "acceptance": ["it shows"],
        "specs": [{"title": "Create the FunnelsBack project", "repo": FB,
                   "brief": "ASP.NET Core Web API skeleton with a README."},
                  dict(DB_SPEC), dict(CREATE_SPEC),
                  {"title": "Funnels Front skeleton", "repo": FR, "brief": "Angular app."},
                  {"title": "List funnels page", "repo": FR, "brief": "Shows the list."}]}]}],
        "assumptions": [
            {"text": "Existing funnels in Backend V1 were not verified; FunnelsBack builds its "
                     "own", "impacts": [1]},
            {"text": "academyId is sent with every request", "impacts": [1]}]}


def _ents():
    return ent.extract(ROWS, NAMES)


# ── EXISTING ENTITIES (Part 2) ───────────────────────────────────────────

def test_entities_from_inventory_rows():
    es = {(e["repo"], e["kind"], e["name"]) for e in _ents()}
    assert (V1, "model", "DEF_Funnels") in es
    assert (V1, "migration", "AddFunnelsEngine") in es
    assert (V1, "endpoint", "FunnelsController") in es
    assert (V1, "dto", "FunnelTemplateDto") in es
    assert (V1, "service", "FunnelRoutingService") in es
    assert not any(n == "FunnelLegacy" for _r, _k, n in es)          # rejected in review
    assert not any(n == "readme" for _r, _k, n in es)                 # a plain file
    assert next(e for e in _ents() if e["name"] == "DEF_Funnels")["words"] == ["funnel"]


def test_code_block_is_existing_entities_not_alphabetical_paths():
    out = pl.code_block(ROWS, NAMES, want=ent.nouns("Acme Funnels"), read_only=[V1],
                        summary={"components": [{"app": "backendv1", "count": 9, "health":
                                                 "working", "roles": {"migration": 2}}]})
    assert out.startswith("EXISTING ENTITIES")
    assert f"- {V1} (read-only for this project): 9 linked files" in out
    for name in ("DEF_Funnels", "AddFunnelsEngine", "FunnelsController"):
        assert name in out
    assert "migration 2" in out                                      # run summary
    assert "Docs/readme.md" not in out and "backendv1" not in out
    assert out.index(V1) < out.index(FB)                             # ranked, not alphabetical
    models = next(ln for ln in out.splitlines() if ln.strip().startswith("models:"))
    assert models.index("DEF_Funnels") < models.index("DEF_Users")   # name match first


def test_regression_new_funnels_table_raises_the_overlap_card():
    ovs = ent.overlaps(_plan(), _ents(), read_only=[V1])
    assert [o["noun"] for o in ovs] == ["funnel"]
    ov = ovs[0]
    assert ov["repos"] == [V1] and ov["read_only"] is True and ov["repo_new"] == FB
    assert DB_SPEC["title"] in ov["specs"] and CREATE_SPEC["title"] in ov["specs"]
    assert ov["existing"][0]["name"] == "DEF_Funnels"
    # the skeleton / the front never count (no storage created; repo names are no evidence)
    assert "Create the FunnelsBack project" not in ov["specs"]
    # already decided → not asked again
    assert ent.overlaps(_plan(), _ents(), decided=["funnel"]) == []


def test_doubting_assumption_is_rejected_and_asked_instead():
    plan = _plan()
    post = gates.evidence_pass(plan, _ents(), reuse={}, read_only=[V1], candidates=[])
    assert [r["nouns"] for r in post["rejected"]] == [["funnel"]]
    assert [a["text"] for a in plan["assumptions"]] == ["academyId is sent with every request"]
    assert post["overlaps"] and post["overlaps"][0]["noun"] == "funnel"
    assert not post["reconciliation"]


def test_reuse_card_is_short_arabic_with_three_choices():
    ov = ent.overlaps(_plan(), _ents(), read_only=[V1])[0]
    c = reuse.card(ov, "ar")
    assert len(c["ar"].splitlines()) <= 6 and "ini_" not in c["ar"] and "/project" not in c["ar"]
    assert "موجود وشغّال" in c["ar"] and "للقراءة بس" in c["ar"] and "💡 توصيتي" in c["ar"]
    assert c["recommended"] == "reuse"
    labels = [b.label for b in cards.build("reuse", c["ar"], lang="ar").actions]
    assert labels == ["♻️ نستعمل الموجود", "➕ نوسّعه", "🆕 نبني من جديد", "❓ سؤال",
                      "🔎 التفاصيل"]
    snap = reuse.snapshot(ov, c, stage="plan", plan_decision_id=501)
    dec = {"source": "question:squad", "subject_kind": "architecture", "raci_snapshot": snap}
    assert cards.decision_kind(dec) == "reuse"
    held = {"source": "question:squad", "subject_kind": "epic_spec",
            "raci_snapshot": {"reuse": {"noun": "funnel"}}}
    assert cards.decision_kind(held) == "reuse"


def test_reuse_buttons_answer_the_question():
    from chat import actions
    assert actions.command_for("reuse", "extend", "ini_1", 7) == ("answer", "ini_1 7 extend")
    assert actions.command_for("reuse", "reuse", "ini_1", 7) == ("answer", "ini_1 7 reuse")


@pytest.mark.parametrize("answer,choice", [("reuse", "reuse"), ("نستعمل الموجود", "reuse"),
                                           ("➕ نوسّعه", "extend"), ("extend", "extend"),
                                           ("new", "new"), ("نبني من جديد", "new"),
                                           ("hmm", "")])
def test_choice_of(answer, choice):
    assert ent.choice_of(answer) == choice


def test_owner_choice_binds_the_plan():
    reuse_dec = ent.reuse_decisions([{"cat": "reuse_funnel", "choice": "reuse", "text": "x",
                                      "repos": [V1]}])
    errs = ent.decision_violations(_plan(), reuse_dec)
    assert any("Own SQL Server database" in e for e in errs)
    plan = _plan()
    plan["features"][0]["milestones"][0]["specs"].append(
        {"title": "Add endpoints to V1", "repo": V1, "brief": "x"})
    assert any("read-only" in e for e in ent.decision_violations(plan, {}, [V1]))
    # kept separate → a data reconciliation goal (once)
    plan = _plan()
    assert ent.ensure_reconciliation(plan, {"funnel": [V1]}, "ar") is True
    last = plan["features"][-1]["milestones"][-1]
    assert last["title"].startswith("مطابقة البيانات") and not last["specs"]
    assert ent.ensure_reconciliation(plan, {"funnel": [V1]}, "ar") is False


def test_migration_precheck_holds_the_step():
    es = {"id": 50, **DB_SPEC}
    chk = ent.migration_check(es, _ents(), {})
    assert chk["hold"] and chk["nouns"] == ["funnel"] and chk["reason"] == "no_decision"
    assert ent.migration_check(es, _ents(), {"funnel": {"choice": "reuse"}})["reason"] == \
        "contradicts_decision"
    assert ent.migration_check(es, _ents(), {"funnel": {"choice": "new"}}) == {}
    assert ent.migration_check(es, _ents(), {}, answered=True) == {}
    removal = {"id": 60, "repo": FB, "title": "Remove FunnelsDbContext",
               "brief": "Delete FunnelsDbContext and drop the Funnels migration."}
    assert ent.migration_check(removal, _ents(), {}) == {}
    en, ar = ent.precheck_texts(es, chk)
    assert "وقّفت خطوة" in ar and V1 in ar and "ini_" not in ar + en


def test_prepare_holds_the_step_and_asks_in_arabic(monkeypatch):
    from initiatives import approvals, execution
    asked = []
    monkeypatch.setattr(ent, "load", lambda *a, **k: _ents())
    monkeypatch.setattr(ent, "reuse_for", lambda *a, **k: {})
    monkeypatch.setattr(ent, "spec_precheck_answered", lambda *a, **k: False)
    monkeypatch.setattr(architecture, "project_lang", lambda ini: "ar")

    async def _ask(**k):
        asked.append(k)
        return 900
    monkeypatch.setattr(approvals, "ask_open_question", _ask)
    es = {"id": 50, "epic_id": 1, **DB_SPEC}
    out = asyncio.run(execution.prepare(T, {"id": IID, "name": "Funnels"}, {"specs": [es]}, es))
    assert out["held"] is True and out["existing_entities"] == ["funnel"]
    q = asked[0]
    assert q["subject_kind"] == "epic_spec" and q["subject_key"] == "50"
    assert q["snapshot_extra"]["reuse"]["noun"] == "funnel" and "وقّفت" in q["question_ar"]


def test_held_step_answer_becomes_a_binding_brief_line():
    q = {"raci_snapshot": {"reuse": {"noun": "funnel", "repos": [V1]}}}
    line = reuse.answer_line(q, "reuse")
    assert "REUSE" in line and V1 in line
    assert reuse.answer_line({"raci_snapshot": {}}, "skip") is None


def test_brief_block_lists_matching_entities_and_the_reuse_rule():
    b = ent.brief_block(_ents(), CREATE_SPEC["title"] + " " + CREATE_SPEC["brief"], FB,
                        read_only=[V1])
    assert b.startswith("EXISTING ENTITIES (from inventory)")
    assert "DEF_Funnels" in b and "(read-only for this project)" in b and "REUSE RULE" in b
    assert "DEF_Users" not in b
    assert ent.brief_block(_ents(), "Angular login page with a token interceptor", FR) == ""


def test_reuse_answer_sets_the_binding_line(monkeypatch):
    patches = []
    monkeypatch.setattr(store, "update_snapshot", lambda t, d, p: patches.append(p))
    monkeypatch.setattr(architecture, "_spawn", lambda coro: coro.close())
    ov = ent.overlaps(_plan(), _ents(), read_only=[V1])[0]
    snap = reuse.snapshot(ov, reuse.card(ov, "ar"), stage="plan", plan_decision_id=501)
    q = {"id": 902, "subject_key": "plan:501:reuse_funnel", "raci_snapshot": snap}
    out = architecture.on_answer(tenant_id=T, initiative_id=IID, question=q, answer="reuse",
                                 user_id="u_alex")
    assert out["choice"] == "reuse"
    last = patches[-1]
    assert last["arch_accepted"] is True and "REUSE" in last["arch"]["recommended"]
    assert architecture.label("reuse_funnel", "ar") == "Funnel الموجود"


def test_draft_plan_regression_raises_the_card_and_withdraws(monkeypatch):
    from initiatives import code_map
    from tests import test_plan_draft_empty_retry as base
    sent, _saved = base._env(monkeypatch, raw=_plan())
    monkeypatch.setattr(code_map, "code_list", lambda *a, **k: list(ROWS))
    monkeypatch.setattr(store, "tenant_repos", lambda *a, **k: [
        {"project_id": p, "name": n} for p, n in NAMES.items()])
    monkeypatch.setattr(ent, "read_only_for", lambda *a, **k: [V1])
    monkeypatch.setattr(ent, "reuse_for", lambda *a, **k: {})
    monkeypatch.setattr(ent, "inventory_summary", lambda *a, **k: {})
    prompts, proposed, asked, withdrawn = [], [], [], []
    monkeypatch.setattr(pl, "llm_json", lambda s, p, **k: prompts.append(p) or _plan())
    monkeypatch.setattr(gates.plan_store if hasattr(gates, "plan_store") else
                        __import__("initiatives.plan_store", fromlist=["x"]),
                        "propose_plan", lambda **k: proposed.append(k) or 501)

    async def _no_arch(*a, **k):
        return []
    monkeypatch.setattr(architecture, "ask_for_plan", _no_arch)

    async def _ask(t, ini, did, ovs, lang="en"):
        asked.append((did, [o["noun"] for o in ovs], lang))
        return [77]
    monkeypatch.setattr(reuse, "ask_for_plan", _ask)

    async def _withdraw(t, i, did, **k):
        withdrawn.append(did)
        return True
    monkeypatch.setattr(gates, "withdraw_plan", _withdraw)
    out = asyncio.run(gates.draft_plan(T, IID))
    assert out["ok"] is False and out["reason"] == "architecture_open"
    assert asked == [(501, ["funnel"], "ar")] and withdrawn == [501]
    assert not [s for s in sent if "decision" in s]                  # no plan card
    assert "EXISTING ENTITIES" in prompts[0] and "DEF_Funnels" in prompts[0]
    kept = proposed[0]["plan"]["assumptions"]
    assert [a["text"] for a in kept] == ["academyId is sent with every request"]


# ── changing an approved decision (Part 1) ───────────────────────────────

ITEMS = [{"id": 159, "kind": "arch", "cat": "language_framework", "text": "C# ASP.NET Core"},
         {"id": 160, "kind": "arch", "cat": "database",
          "text": "SQL Server with EF Core and migrations in FunnelsBack, own database"},
         {"id": 162, "kind": "arch", "cat": "data_access",
          "text": "No direct access to V1; FunnelsBack keeps its own data"},
         {"id": 153, "kind": "charter", "cat": "scope_rule",
          "text": "المشاريع الأم (V1, AI Project, Main App) تبقى للقراءة فقط"}]


@pytest.mark.parametrize("q,ids", [("قاعدة البيانات", [160]), ("database", [160]),
                                   ("data access", [162]), ("الوصول للبيانات", [162]),
                                   ("للقراءة فقط", [153]), ("read-only", [153]),
                                   ("#162", [162]), ("", [])])
def test_typed_topic_matches_the_decision(q, ids):
    assert [i["id"] for i in dc.match(ITEMS, q)] == ids


def test_wants_decision():
    assert dc.wants_decision("قرار قاعدة البيانات") == (True, "قاعدة البيانات")
    assert dc.wants_decision("decision database") == (True, "database")
    assert dc.wants_decision("refund button missing") == (False, "refund button missing")


class _Cur:
    def __init__(self):
        self.sql = []

    def execute(self, sql, params=None):
        self.sql.append((sql, params))

    def fetchone(self):
        return None

    def fetchall(self):
        return []


class _DB:
    def __init__(self):
        self.cur = _Cur()

    def get_cursor(self):
        return contextlib.nullcontext(self.cur)

    def execute(self, sql, params=None):
        self.cur.sql.append((sql, params))
        return 1

    def fetch_one(self, sql, params=None):
        return None

    def fetch_all(self, sql, params=None):
        return []


def _world(monkeypatch, *, status="executing", state=None):
    db, saved, paused, asked, inserted = _DB(), [], [], [], []
    ini = {"id": IID, "tenant_id": T, "name": "Funnels", "status": status,
           "charter_json": {dc.STATE_KEY: state} if state else {}}
    monkeypatch.setattr(store, "_db", lambda: db)
    monkeypatch.setattr(store, "get", lambda *a, **k: dict(ini))
    monkeypatch.setattr(store, "save_charter_key", lambda t, i, k, v: saved.append((k, v)))
    monkeypatch.setattr(control, "may_control", lambda t, i, u: u.get("id") == "u_alex")
    monkeypatch.setattr(dc, "changeable", lambda t, i: [dict(x) for x in ITEMS])

    async def _pause(**k):
        paused.append(k)
        return {}
    monkeypatch.setattr(control, "pause", _pause)

    def _insert(cur, **k):
        inserted.append(k)
        return 950
    monkeypatch.setattr(store, "insert_decision", _insert)
    from initiatives import approvals

    async def _ask(**k):
        asked.append(k)
        return 951
    monkeypatch.setattr(approvals, "ask_open_question", _ask)
    return db, saved, paused, asked, inserted


def test_reopen_pauses_records_the_owner_and_asks_one_card(monkeypatch):
    db, saved, paused, asked, inserted = _world(monkeypatch)
    res = asyncio.run(dc.reopen(T, {"id": IID, "name": "Funnels", "status": "executing"}, 160,
                                ALEX, source="button", lang="ar"))
    assert res["question_id"] == 951 and res["paused"] is True
    assert paused[0]["actor"] is ALEX and paused[0]["source"] == "decision_change"
    rec = inserted[0]
    assert rec["decision_type"] == "decision_reopen" and rec["decided_by"] == "u_alex"
    assert rec["status"] == "active" and rec["snapshot"]["system"] is False
    q = asked[0]
    assert q["subject_kind"] == "architecture" and q["subject_key"] == "change:160:database"
    assert q["snapshot_extra"]["arch"]["recommended"].startswith("SQL Server")   # ✅ = keep
    assert "ini_" not in q["question_ar"] and "/project" not in q["question_ar"]
    assert "شو بدك يكون هلّق" in q["question_ar"]
    st = [v for k, v in saved if k == dc.STATE_KEY][-1]
    assert st["active"] and st["items"][0]["old"] == 160 and st["items"][0]["question"] == 951
    assert "فتحت" in dc.reopened_text({"name": "Funnels"}, res, "ar")


def test_reopen_refuses_someone_else(monkeypatch):
    _world(monkeypatch)
    with pytest.raises(store.StoreError, match="not_accountable"):
        asyncio.run(dc.reopen(T, {"id": IID, "status": "executing"}, 160,
                              {"id": "u_dev", "tenant_id": T, "role": "member"}))
    with pytest.raises(store.StoreError, match="not_changeable"):
        asyncio.run(dc.reopen(T, {"id": IID, "status": "cancelled"}, 160, ALEX))


def test_answer_supersedes_the_old_decision(monkeypatch):
    state = {"active": True, "items": [{"old": 160, "question": 951, "cat": "database",
                                        "label_en": "Database", "old_text": "own DB"}]}
    db, saved, *_ = _world(monkeypatch, status="paused", state=state)
    q = {"id": 951, "subject_key": "change:160:database",
         "raci_snapshot": {"arch": {"reopened": 160, "cat": "database"}}}
    out = dc.on_answered(tenant_id=T, initiative_id=IID, question=q, accepted=False,
                         answer="FunnelsBack uses V1's funnels engine through V1's API")
    assert out == {"superseded": 160, "changed": True}
    sqls = db.cur.sql
    assert any("supersedes_id" in s and p[:2] == (160, 951) for s, p in sqls)
    assert any("status = 'superseded'" in s and p[1] == 160 for s, p in sqls)
    st = [v for k, v in saved if k == dc.STATE_KEY][-1]
    assert st["items"][0]["changed"] is True and "V1's API" in st["items"][0]["new_text"]


MERGED = [{"title": "Create the FunnelsBack project", "repo": FB,
           "brief": "ASP.NET Core Web API skeleton with a README", "prs": ["3"]},
          {"title": DB_SPEC["title"], "repo": FB, "brief": DB_SPEC["brief"], "prs": ["4"]},
          {"title": CREATE_SPEC["title"], "repo": FB, "brief": CREATE_SPEC["brief"],
           "prs": ["6"]},
          {"title": "Funnels Front skeleton", "repo": FR, "brief": "Angular app", "prs": ["2"]}]
CHANGED = [{"old": 160, "cat": "database", "label_en": "Database", "changed": True,
            "answered": True, "old_text": "own DB", "new_text": "no own DB — V1's data"},
           {"old": 162, "cat": "data_access", "label_en": "Data access", "changed": True,
            "answered": True, "old_text": "no V1 access",
            "new_text": "FunnelsBack calls V1's funnels API"}]


def test_rework_candidates_are_the_merged_steps_the_change_touches():
    cand = dc.rework_candidates(CHANGED, MERGED)
    assert cand == [DB_SPEC["title"], CREATE_SPEC["title"]]


def test_last_answer_replans_with_the_change_context(monkeypatch):
    from initiatives import notify, question_queue
    state = {"active": True, "items": [dict(i) for i in CHANGED]}
    _db, saved, *_ = _world(monkeypatch, status="paused", state=state)
    monkeypatch.setattr(question_queue, "open_rows", lambda t, i: [])
    monkeypatch.setattr(store, "get_user", lambda u, t: dict(ALEX))
    monkeypatch.setattr(control, "last_pause", lambda t, i: {"status_before": "executing"})
    monkeypatch.setattr(dc, "merged_work", lambda t, i: [dict(m) for m in MERGED])
    resumed, sent = [], []

    async def _resume(**k):
        resumed.append(k)
        return {"resumed": True, "replan": True, "status_after": "planning"}
    monkeypatch.setattr(control, "resume", _resume)

    async def _send(t, u, en, ar, **k):
        sent.append(ar)
        return {"sent": True}
    monkeypatch.setattr(notify, "send", _send)
    out = asyncio.run(dc.after_answers(T, IID, "u_alex"))
    assert out["replan"] is True and out["changed"] == 2
    assert resumed[0]["replan"] is True and resumed[0]["actor"]["id"] == "u_alex"
    assert "V1's funnels API" in resumed[0]["note"]
    st = [v for k, v in saved if k == dc.STATE_KEY][-1]
    assert st["candidates"] == [DB_SPEC["title"], CREATE_SPEC["title"]]
    assert "شو رح ينشال وشو رح يتغيّر" in sent[0] and "ini_" not in sent[0]
    blk = dc.change_block(st)
    assert "CHANGED DECISIONS" in blk and "was «own DB» → now" in blk
    assert "WORK ALREADY MERGED" in blk and "REWORK RULE" in blk


def test_nothing_changed_resumes_as_it_was(monkeypatch):
    from initiatives import notify, question_queue
    state = {"active": True, "items": [{"old": 160, "answered": True, "changed": False}]}
    _world(monkeypatch, status="paused", state=state)
    monkeypatch.setattr(question_queue, "open_rows", lambda t, i: [])
    monkeypatch.setattr(store, "get_user", lambda u, t: dict(ALEX))
    resumed, sent = [], []

    async def _resume(**k):
        resumed.append(k)
        return {"resumed": True}
    monkeypatch.setattr(control, "resume", _resume)

    async def _send(t, u, en, ar, **k):
        sent.append(ar)
        return {}
    monkeypatch.setattr(notify, "send", _send)
    out = asyncio.run(dc.after_answers(T, IID, "u_alex"))
    assert out == {"resumed": True, "changed": 0} and "replan" not in resumed[0]
    assert "ما تغيّر ولا قرار" in sent[0]


def test_one_question_at_a_time_waits(monkeypatch):
    from initiatives import question_queue
    _world(monkeypatch, status="paused", state={"active": True, "items": []})
    monkeypatch.setattr(question_queue, "open_rows", lambda t, i: [{"id": 1}])
    assert asyncio.run(dc.after_answers(T, IID, "u_alex")) == {"waiting": True}


def test_rework_is_required_and_rendered():
    cand = [DB_SPEC["title"], CREATE_SPEC["title"]]
    plan = _plan()
    errs = dc.rework_problems(plan, cand)
    assert errs and DB_SPEC["title"] in errs[0]
    plan["rework"] = {"remove": [DB_SPEC["title"]], "change": [], "keep": []}
    errs = dc.rework_problems(plan, cand)
    assert any(CREATE_SPEC["title"] in e for e in errs)          # still missing
    assert any("milestone 1 must start" in e for e in errs)     # no removal spec yet
    assert dc.apply_rework(plan, cand) == [CREATE_SPEC["title"]]
    plan["features"][0]["milestones"][0]["specs"].insert(0, {
        "title": "Remove FunnelsDbContext and the Funnels migration", "repo": FB,
        "brief": "Delete them; data comes from V1's API."})
    assert dc.rework_problems(plan, cand) == []
    ar = pl.render(pl.normalize_plan(plan), "ar")
    assert f"رح ينشال: {DB_SPEC['title']}" in ar and f"رح يتغيّر: {CREATE_SPEC['title']}" in ar
    en = pl.render(pl.normalize_plan(plan), "en")
    assert "Will be removed:" in en and "Will change:" in en


def test_no_rework_block_without_a_change():
    assert dc.rework_problems(_plan(), []) == [] and dc.apply_rework(_plan(), []) == []
    assert "رح ينشال" not in pl.render(pl.normalize_plan(_plan()), "ar")
    assert dc.change_block({}) == "" and dc.change_block({"active": True, "items": []}) == ""


def test_pick_card_labels_arabic(monkeypatch):
    from chat import repo, ui
    monkeypatch.setattr(repo, "create_action", lambda **k: "act_1")
    origin = ui.Origin(T, "u_alex", "telegram", "u_alex", "c1", "ar")
    p = dc.pick_card(origin, {"id": IID, "name": "Funnels"}, [dict(x) for x in ITEMS])
    labels = [o["label"] for o in p["options"]]
    assert labels[1] == "🔁 قاعدة البيانات" and all(x.startswith("🔁 ") for x in labels)
    assert "أيّا قرار بدك تغيّر" in p["text"] and "ini_" not in p["text"]
    assert [o["key"] for o in p["options"]] == ["d159", "d160", "d162", "d153"]


def test_status_card_offers_change_a_decision(monkeypatch):
    from commands.handlers import project_control as PC
    monkeypatch.setattr(control, "may_control", lambda *a: True)
    monkeypatch.setattr(PC, "_has_decisions", lambda t, ini: True)
    from initiatives import kind_switch
    monkeypatch.setattr(kind_switch, "can_offer", lambda *a: False)
    btns = PC.buttons_for(T, {"id": IID, "status": "executing"}, ALEX)
    assert "change_decision" in [b.key for b in btns]
    assert cards.localize_label(PC.CHANGE_DECISION, "ar") == "🔁 غيّر قرار"
    assert cards.localize_label(cards.CHANGE_DECISION_BUTTON.label, "ar") == "🔁 غيّر قرار"
    done = PC.buttons_for(T, {"id": IID, "status": "cancelled"}, ALEX)
    assert "change_decision" not in [b.key for b in done]


def test_typed_change_reopens_the_named_decision(monkeypatch):
    from commands.context import CommandContext
    from commands.handlers import project as P
    ctx = CommandContext(tenant_id=T, user_id="u_alex", channel="telegram",
                         channel_user_id="u_alex", channel_chat_id="c1", message_id="m1",
                         meta={})
    monkeypatch.setattr(store, "pending_charter", lambda *a: None)
    monkeypatch.setattr(gates, "pending_gate", lambda *a: None)
    monkeypatch.setattr(dc, "changeable", lambda t, i: [dict(x) for x in ITEMS])
    monkeypatch.setattr(P, "_sweep_cards", lambda *a: None)
    calls = []

    async def _reopen(t, ini, did, user, **k):
        calls.append(did)
        return {"question_id": 951, "paused": True, "label": "قاعدة البيانات"}
    monkeypatch.setattr(dc, "reopen", _reopen)
    ini = {"id": IID, "name": "Funnels", "status": "executing"}
    res = asyncio.run(P._change_decision(ctx, ALEX, ini, "قاعدة البيانات", "ar"))
    assert calls == [160] and "فتحت «قاعدة البيانات»" in res.text
    # a waiting gate + no decision word → the gate's own change (unchanged behaviour)
    monkeypatch.setattr(gates, "pending_gate", lambda *a: {"id": 5})
    assert asyncio.run(P._change_decision(ctx, ALEX, ini, "refund button missing", "ar")) \
        is None
    # explicit + several matches → which one? (text list where cards are off)
    monkeypatch.setattr(P, "_ui_on", lambda c: False)
    monkeypatch.setattr(control, "may_control", lambda *a: True)
    res = asyncio.run(P._change_decision(ctx, ALEX, ini, "قرار", "ar"))
    assert res.text.startswith("أيّا قرار؟") and "قاعدة البيانات" in res.text


def test_read_only_follows_the_active_rule(monkeypatch):
    rule = "المشاريع الأم (V1, AI Project, Main App) تبقى للقراءة فقط"
    kept = [{"subject_kind": "architecture", "subject_key": "change:153:scope_rule",
             "outcome": "answer: ok", "title": "q",
             "raci_snapshot": {"arch": {"cat": "scope_rule", "recommended": rule},
                               "arch_accepted": True}}]
    changed = [{"subject_kind": "architecture", "subject_key": "change:153:scope_rule",
                "outcome": "answer: V1 may get the missing funnel API endpoints", "title": "q",
                "raci_snapshot": {"arch": {"cat": "scope_rule", "recommended": rule},
                                  "arch_accepted": False}}]
    names = [V1, FB, "Main App", "AI Project", "Python Backend V2"]

    class _Q:
        def __init__(self, rows):
            self.rows = rows

        def fetch_all(self, *a, **k):
            return self.rows
    monkeypatch.setattr(ent, "_db", lambda: _Q(kept))
    assert ent.read_only_repos(ent.active_decision_texts(T, IID), names) == \
        [V1, "Main App", "AI Project"]
    monkeypatch.setattr(ent, "_db", lambda: _Q(changed))
    assert ent.read_only_repos(ent.active_decision_texts(T, IID), names) == []


def test_dry_run_findings_on_real_shapes():
    """2026-10-27 dry run on the live project (read-only) found three false
    positives — pinned with synthetic text of the same shape."""
    # a foreign key REFERENCES a thing, it never creates one
    assert "academy" not in ent.nouns("Add academyId to every request; Funnels table")
    # only the clause that says read-only counts (not the repo built in the next one)
    rec = ("نمشي حسب كلامك — «المشاريع الأم (V1, AI Project, Main App) تبقى للقراءة فقط · "
           "البناء في FunnelsBack (API) وFunnels Front (واجهة)»")
    assert ent.read_only_repos([rec], [V1, FB, FR, "Main App", "AI Project"]) == \
        [V1, "Main App", "AI Project"]
    # "read-only" names the read-only rule, not every rule about the parent projects
    items = ITEMS + [{"id": 149, "kind": "charter", "cat": "scope_rule",
                      "text": "المشروع module مستقل يُختبر قبل الربط بالمشاريع الأم"}]
    assert [i["id"] for i in dc.match(items, "للقراءة فقط")] == [153]
    # an Angular HttpClient step is not data-access rework
    merged = MERGED + [{"title": "Login redirect", "repo": FR,
                        "brief": "Angular HttpClient interceptor stores the token"}]
    assert dc.rework_candidates(CHANGED, merged) == [DB_SPEC["title"], CREATE_SPEC["title"]]


def test_pick_card_shows_architecture_first_and_every_rule(monkeypatch):
    from chat import repo, ui
    monkeypatch.setattr(repo, "create_action", lambda **k: "act_2")
    rules = [{"id": 140 + n, "kind": "charter", "cat": "scope_rule", "text": f"rule {n}"}
             for n in range(7)]
    origin = ui.Origin(T, "u_alex", "slack", "u_alex", "D1", "ar")
    p = dc.pick_card(origin, {"id": IID, "name": "Funnels"}, rules + [dict(x) for x in ITEMS])
    keys = [o["key"] for o in p["options"]]
    assert keys[:3] == ["d159", "d160", "d162"] and "d153" in keys and len(keys) == 11
    assert len(p["text"].splitlines()) == 2
