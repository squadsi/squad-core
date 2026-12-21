"""2026-11-01 (Alex, ini_677e5dfb8a es94 «Wire every Magic Block capability…»,
Main App): the planner parked 3× on «the exact field name / value of capability
type in the V1 generate request — I can't see V1 code from here».
(A) a step now reads the project's other repos (v2/tools/sibling_tools) and Squad
    looks the question up there before a person is asked (initiatives/cross_repo);
(B) one card per step question: a re-ask of an answered milestone gets the answer
    back, never a new card; duplicates close in place «🔁 مكرر»; 'skip' is no answer.
"""
from __future__ import annotations

import asyncio

import pytest

from initiatives import cross_repo as xr
from initiatives import step_watch as sw

T = "tenant_x"
INI = {"id": "ini_1", "name": "P"}
ES = {"id": 94, "epic_id": 29, "title": "Wire every Magic Block capability", "status": "dispatched",
      "spec_id": "spec_1", "initiative_id": "ini_1"}
Q = ("ما اسم الحقل بالضبط وما قيمته المعتمدة لنوع القدرة في طلب التوليد الجديد في V1؟ "
     "لا أستطيع الاطلاع على كود V1 من هنا")
PROJECTS = [
    {"id": "p_app", "name": "Acme Main App", "repos": {"acmeapp": "A/acmeapp"}},
    {"id": "p_ai", "name": "Acme AI Project", "repos": {"acmeAI": "A/acmeAI"}},
    {"id": "p_land", "name": "Acme Landing Page", "repos": {"landing": "A/landing"}},
    {"id": "p_v1", "name": "Acme Backend V1", "repos": {"acmev1": "A/acmev1"}},
    {"id": "p_v2", "name": "Acme Python Backend V2", "repos": {"v2": "A/v2"}},
]
FOUND = {"found": True, "project": "Acme Backend V1", "answer": "capabilityId",
         "evidence": [{"project": "Acme Backend V1", "repo": "acmev1",
                       "branch": "newversion", "file": "Dtos/Gen.cs", "line": 8,
                       "quote": "public string capabilityId { get; set; }"}],
         "searched": [{"project": "Acme Backend V1", "repo": "acmev1",
                       "branch": "newversion"}]}
NOTFOUND = {"found": False, "answer": "", "evidence": [],
            "searched": [{"project": "Acme Backend V1", "repo": "acmev1",
                          "branch": "newversion"},
                         {"project": "Acme AI Project", "repo": "acmeAI", "branch": "main"}]}


def _run(c):
    return asyncio.run(c)


def _sess(asked_at="2026-11-01T12:53:20+00:00", ms="ms_9b"):
    return {"id": "sess-94", "phone": "epic:29:94", "chat_id": "epic:29:94",
            "state": "spec_awaiting_planner_answer", "tenant_id": T,
            "data": {"pending_planner_question": {
                "question": Q, "todo_idx": 0, "milestone_id": ms, "asked_at": asked_at,
                "project_id": "p_app", "project_name": "Acme Main App", "spec_id": "spec_1"},
                "todo_pipeline_v2": {"todo_idx": 0, "completed_todos": []}}}


@pytest.fixture
def ev(monkeypatch):
    rows: list = []
    monkeypatch.setattr(sw, "_rows", lambda epic_id: [dict(r) for r in rows])
    monkeypatch.setattr(sw, "_record", lambda epic_id, key, **d: rows.append(
        {"key": key, "at": "2026-11-01T13:00:00+00:00", **d}))
    ops: list = []
    monkeypatch.setattr(sw, "ops_attention", lambda t, **k: ops.append(k))
    sent: list = []

    async def _notice(t, ini, en, ar):
        sent.append(ar)
        return 1
    monkeypatch.setattr(sw, "notice", _notice)
    resumed: list = []

    async def _resume(sess, text, orch):
        resumed.append(text)
        return "ok"
    monkeypatch.setattr(sw, "_resume_with", _resume)
    asked: list = []

    async def _ask(**k):
        asked.append(k)
        return 900 + len(asked)
    import initiatives.approvals as ap
    monkeypatch.setattr(ap, "ask_open_question", _ask)
    look = {"res": NOTFOUND, "calls": 0}

    async def _lookup(tenant_id, **k):
        look["calls"] += 1
        return look["res"]
    monkeypatch.setattr(xr, "lookup", _lookup)
    closed: list = []

    async def _close(tenant_id, ids, en, ar):
        closed.append((list(ids), en, ar))
        return len(ids)
    monkeypatch.setattr(sw, "close_cards", _close)
    monkeypatch.setattr(sw, "step_questions", lambda t, iid, es_id: [
        {"id": 408, "status": "proposed", "milestone_id": "ms_9b"}])
    return {"rows": rows, "ops": ops, "sent": sent, "resumed": resumed, "asked": asked,
            "look": look, "closed": closed}


# ── (A) which repos, parse, verify ──────────────────────────────────────

def test_rank_puts_the_repo_the_question_names_first():
    out = xr.rank(PROJECTS, "p_app", Q)
    assert out[0]["id"] == "p_v1" and "p_app" not in [p["id"] for p in out]
    assert xr.rank(PROJECTS, "p_app", "what does the ai catalog say")[0]["id"] == "p_ai"
    # a word every project shares ('Acme') names nobody
    assert [p["id"] for p in xr.rank(PROJECTS, "p_app", "acme?")] == \
        ["p_ai", "p_v1", "p_land", "p_v2"]


def test_parse_reads_the_last_trailer_only():
    txt = ('blah XREPO_JSON: {"found": false}\nmore\nXREPO_JSON: {"found": true, "answer": "x", '
           '"evidence": [{"file": "a.cs", "line": 3, "quote": "int x;"}]} trailing')
    assert xr.parse(txt)["found"] is True and xr.parse(txt)["answer"] == "x"
    assert xr.parse("no trailer") == {} and xr.parse("XREPO_JSON: {broken") == {}


def test_verify_keeps_only_quotes_really_in_the_file():
    files = {"a.cs": "class A {\n    public string capabilityId { get; set; }\n}"}

    def read(alias, path):
        return files[path]
    ev = [{"repo": "r", "file": "a.cs", "line": "2", "quote": "public string  capabilityId { get; set; }"},
          {"repo": "r", "file": "a.cs", "line": 9, "quote": "public string capabilityType"},
          {"repo": "r", "file": "missing.cs", "line": 1, "quote": "whatever here"},
          {"repo": "r", "file": "a.cs", "quote": "x"}]
    out = xr.verify(ev, read)
    assert [e["line"] for e in out] == [2] and out[0]["quote"].startswith("public string capabilityId")


def test_lookup_stops_at_the_first_verified_answer_and_lists_what_it_searched(monkeypatch):
    sibs = [{"id": "p_v1", "name": "V1", "workspace_id": "w", "repos": {"v1": {"url": "A/v1", "branch": "newversion"}}},
            {"id": "p_ai", "name": "AI", "workspace_id": "w", "repos": {"ai": {"url": "A/ai", "branch": "main"}}},
            {"id": "p_l", "name": "L", "workspace_id": "w", "repos": {"l": {"url": "A/l", "branch": "master"}}}]
    seen = []

    async def _one(tenant_id, sib, question, **k):
        seen.append(sib["id"])
        f = sib["id"] == "p_ai"
        return {"project": sib["name"], "found": f, "answer": "capabilityId" if f else "",
                "evidence": [{"file": "x"}] if f else [], "claimed": f, "ok": True, "error": ""}
    monkeypatch.setattr(xr, "_one", _one)
    res = _run(xr.lookup(T, project_id="p_app", question=Q, sibs=sibs))
    assert res["found"] and res["project"] == "AI" and seen == ["p_v1", "p_ai"]
    assert [s["branch"] for s in res["searched"]] == ["newversion", "main"]
    assert "AI (ai @ main)" in xr.searched_line(res) and "V1 (v1 @ newversion)" in xr.searched_line(res, "ar")


def test_lookup_off_switch_and_never_raises(monkeypatch):
    assert _run(xr.lookup(T, project_id="p", question=Q, sibs=[]))["found"] is False

    def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(xr, "siblings", boom)
    assert _run(xr.lookup(T, project_id="p", question=Q))["found"] is False


def test_note_carries_answer_and_verified_evidence():
    n = xr.note(FOUND)
    assert "not from the customer" in n and "capabilityId" in n
    assert "acmev1 @ newversion" in n and "Dtos/Gen.cs:8" in n and "do not ask" in n


def test_note_also_carries_what_other_repos_verifiably_showed():
    neg = {"project": "V1", "found": False, "answer": "GenerateMagicBlocksRequest has no capability field",
           "evidence": [{"project": "V1", "repo": "v1", "branch": "newversion", "file": "Ai/Dtos.cs",
                         "line": 179, "quote": "public class GenerateMagicBlocksRequest"}]}
    n = xr.note({**FOUND, "project": "AI", "findings": [neg, {**FOUND, "project": "AI"}]})
    assert "Also checked V1: GenerateMagicBlocksRequest has no capability field" in n
    assert "Ai/Dtos.cs:179" in n and n.count("Also checked") == 1


def test_lookup_keeps_negative_findings_and_passes_earlier_steps(monkeypatch):
    sibs = [{"id": "p_v1", "name": "V1", "workspace_id": "w", "repos": {"v1": {"url": "A/v1", "branch": "nv"}}},
            {"id": "p_ai", "name": "AI", "workspace_id": "w", "repos": {"ai": {"url": "A/ai", "branch": "main"}}}]
    monkeypatch.setattr(xr, "earlier_steps", lambda t, i: {"V1": ["«Expose capability-typed generation» (pr/63)"]})
    got = {}

    async def _one(tenant_id, sib, question, earlier=None, **k):
        got[sib["id"]] = earlier
        f = sib["id"] == "p_ai"
        return {"project": sib["name"], "found": f, "answer": "a-" + sib["id"],
                "evidence": [{"file": "x"}], "claimed": f, "ok": True, "error": ""}
    monkeypatch.setattr(xr, "_one", _one)
    res = _run(xr.lookup(T, project_id="p_app", question=Q, sibs=sibs, initiative_id="ini_1"))
    assert got == {"p_v1": ["«Expose capability-typed generation» (pr/63)"], "p_ai": None}
    assert [f["project"] for f in res["findings"]] == ["V1", "AI"] and res["answer"] == "a-p_ai"
    t = xr.task_text(Q, sib=sibs[0], asking_project="App", step_title="s", earlier=got["p_v1"])
    assert "pr/63" in t and "XREPO_JSON:" in t and "nv" in t


# ── (A) the park: look before asking ────────────────────────────────────

def test_code_question_answered_from_a_sibling_repo_no_card(ev):
    ev["look"]["res"] = FOUND
    out = _run(sw.on_planner_park(T, INI, ES, _sess(), orch=None))
    assert out["action"] == "planner_self_answered" and out["via"] == "cross_repo"
    assert ev["asked"] == [] and len(ev["resumed"]) == 1 and "capabilityId" in ev["resumed"][0]
    assert ev["closed"] == []          # asked BEFORE any card: nothing to close
    keys = [r["key"] for r in ev["rows"]]
    assert any(k.startswith("xrepo:") for k in keys) and any(k.startswith("xself:") for k in keys)
    # the next tick sees the same park: nothing more, no second lookup
    assert _run(sw.on_planner_park(T, INI, ES, _sess(), orch=None))["action"] == "planner_wait"
    assert ev["look"]["calls"] == 1


def test_not_in_any_code_asks_once_and_says_what_was_searched(ev):
    out = _run(sw.on_planner_park(T, INI, ES, _sess(), orch=None))
    assert out["action"] == "planner_asked" and len(ev["asked"]) == 1
    a = ev["asked"][0]
    assert "acmev1 @ newversion" in a["question"] and "acmeAI @ main" in a["question_ar"]
    assert "دوّرت" in a["question_ar"]
    assert _run(sw.on_planner_park(T, INI, ES, _sess(), orch=None))["action"] == "planner_wait"
    assert len(ev["asked"]) == 1 and ev["look"]["calls"] == 1


def test_a_lookup_in_flight_is_not_started_twice(ev):
    pk = sw.park_key(94, _sess()["data"]["pending_planner_question"])
    from datetime import datetime, timezone
    ev["rows"].append({"key": f"xrepo_started:{pk}", "at": datetime.now(timezone.utc).isoformat()})
    assert _run(sw.on_planner_park(T, INI, ES, _sess(), orch=None))["action"] == "planner_wait"
    assert ev["look"]["calls"] == 0 and ev["asked"] == []


# ── (B) one card per question ───────────────────────────────────────────

def _answer(ev, sess, answer):
    pk = sw.park_key(94, sess["data"]["pending_planner_question"])
    ev["rows"].append({"key": f"answer:{pk}", "answer": answer, "question_id": 406})
    return _run(sw.on_planner_park(T, INI, ES, sess, orch=None))


def test_reask_of_an_answered_milestone_never_posts_a_new_card(ev):
    s1 = _sess()
    assert _run(sw.on_planner_park(T, INI, ES, s1, orch=None))["action"] == "planner_asked"
    assert _answer(ev, s1, "skip")["action"] == "planner_answered"
    assert "skipped this question" in ev["resumed"][-1]          # 'skip' is not an answer
    # the planner re-plans the same milestone and asks again (new asked_at)
    s2 = _sess(asked_at="2026-11-01T13:04:57+00:00")
    out = _run(sw.on_planner_park(T, INI, ES, s2, orch=None))
    assert out["action"] == "planner_reask_answered" and len(ev["asked"]) == 1
    assert "#406" in ev["resumed"][-1] and "Do not ask it again" in ev["resumed"][-1]
    # third time on the same milestone: stop, alert ops, tell the A once — still no card
    s3 = _sess(asked_at="2026-11-01T13:17:49+00:00")
    out = _run(sw.on_planner_park(T, INI, ES, s3, orch=None))
    assert out["action"] == "planner_reask_stopped" and len(ev["asked"]) == 1
    assert ev["ops"][-1]["level"] == "error" and len(ev["sent"]) == 1
    assert _run(sw.on_planner_park(T, INI, ES, s3, orch=None))["action"] == "planner_wait"
    assert len(ev["sent"]) == 1


def test_a_new_milestone_question_still_gets_its_own_card(ev):
    s1 = _sess()
    _run(sw.on_planner_park(T, INI, ES, s1, orch=None))
    _answer(ev, s1, "use capabilityId")
    assert ev["resumed"][-1] == "use capabilityId"
    out = _run(sw.on_planner_park(T, INI, ES, _sess(asked_at="2026-11-01T14:00:00+00:00", ms="ms_other"),
                                  orch=None))
    assert out["action"] == "planner_asked" and len(ev["asked"]) == 2


@pytest.mark.parametrize("a,skip", [("skip", True), ("تخطّى", True), ("Skip.", True),
                                    ("بعدين", True), ("capabilityId", False), ("skip the hero", False)])
def test_answer_text_skip_is_not_an_answer(a, skip):
    assert (sw.answer_text(a) != a) is skip


def test_prior_answer_needs_the_same_milestone_and_a_delivery():
    pend = {"milestone_id": "ms_9b"}
    rows = [{"key": "answer:94:ms_9b:t1", "answer": "skip", "question_id": 406}]
    assert sw.prior_answer(rows, 94, pend) == {}
    rows.append({"key": "delivered:94:ms_9b:t1"})
    assert sw.prior_answer(rows, 94, pend)["question_id"] == 406
    assert sw.prior_answer(rows, 94, {"milestone_id": "ms_x"}) == {}
    assert sw.prior_answer(rows, 95, pend) == {}


def test_close_cards_edits_cards_but_never_the_owner_decision(monkeypatch):
    import db
    from chat import actions, repo
    sql = []
    monkeypatch.setattr(db, "execute", lambda s, p=None: sql.append(s) or 1)
    monkeypatch.setattr(repo, "for_decision", lambda t, did: [{"id": "a1", "deliveries_json": []}])
    sup = []
    monkeypatch.setattr(repo, "supersede", lambda aid, state="superseded": sup.append(aid) or True)
    monkeypatch.setattr(repo, "get_action", lambda aid: {"id": aid, "subject_json": {"lang": "ar"}})
    lines = []

    async def _upd(t, acts, outcome=None, **k):
        lines.extend(outcome(a) for a in acts)
        return len(acts)
    monkeypatch.setattr(actions, "update_copies", _upd)
    assert _run(sw.close_cards(T, [408], "dup", "مكرر")) == 1
    assert sup == ["a1"] and lines == ["مكرر"] and sql == []


def test_step_questions_only_this_steps_planner_questions(monkeypatch):
    from initiatives import store
    monkeypatch.setattr(store, "decision_log_rows", lambda t, iid: [
        {"id": 408, "status": "proposed", "subject_kind": "epic_spec", "subject_key": "94",
         "decision_type": "open_question", "raci_snapshot": {"planner_park": {"milestone_id": "m"}}},
        {"id": 401, "status": "active", "subject_kind": "epic_spec", "subject_key": "91",
         "decision_type": "open_question", "raci_snapshot": {"planner_park": {"milestone_id": "m"}}},
        {"id": 404, "status": "active", "subject_kind": "epic_spec", "subject_key": "94",
         "decision_type": "open_question", "raci_snapshot": {}},
        {"id": 406, "status": "active", "subject_kind": "epic_spec", "subject_key": "94",
         "decision_type": "open_question", "raci_snapshot": {"planner_park": {"milestone_id": "m"}}}])
    assert [q["id"] for q in sw.step_questions(T, "ini_1", 94)] == [406, 408]


def test_close_duplicates_keeps_the_first_card_of_each_milestone(monkeypatch):
    monkeypatch.setattr(sw, "step_questions", lambda t, iid, es: [
        {"id": 406, "status": "active", "milestone_id": "m1"},
        {"id": 407, "status": "active", "milestone_id": "m1"},
        {"id": 408, "status": "proposed", "milestone_id": "m1"},
        {"id": 410, "status": "proposed", "milestone_id": "m2"}])
    closed = []

    async def _close(t, ids, en, ar):
        closed.append((ids, ar))
        return 1
    monkeypatch.setattr(sw, "close_cards", _close)
    out = _run(sw.close_duplicates(T, "ini_1", 94))
    assert out["closed"] == [407, 408] and out["first"] == {"m1": 406, "m2": 410}
    assert all("🔁 مكرر" in ar and "#406" in ar for _, ar in closed)


# ── deploy guard: a parked step runs nothing ────────────────────────────

def test_deploy_guard_ignores_a_step_parked_on_a_person(monkeypatch):
    from reliability import deploy_guard as dg

    class _DB:
        def fetch_all(self, sql, params=None):
            if "epic_specs" in sql:
                return [{"id": 94, "status": "dispatched", "spec_id": "s94", "title": "t",
                         "tenant_id": T, "initiative_id": "ini_1", "created_by": "u", "project": "P",
                         "session_state": "spec_awaiting_planner_answer"},
                        {"id": 96, "status": "dispatched", "spec_id": "s96", "title": "t2",
                         "tenant_id": T, "initiative_id": "ini_1", "created_by": "u", "project": "P",
                         "session_state": "spec_executing_parallel"}]
            return []
    monkeypatch.setattr(dg, "_db", lambda: _DB())
    assert [r["id"] for r in dg.busy_runs()] == ["96"]
