"""test_replan_on_answer_2026_11_03 — owner, card #442 «موجود في V1» / acmev1 PR #80.

  F1 a contradicting answer to a plan-assumption card re-plans the affected steps (LLM + the
     code index) and shows «غيّرت الخطة حسب جوابك:» — never "→ answer" glued to the old brief.
  F2 «🔁 أعد الخطوة مع ملاحظتي» / «⛔ وقّف الهدف» on step PR cards (owner only, confirm card).
  F3 one type defined twice in one PR → bounds violation (step not done).
  F4 a guessed external URL added to a config file → ⚠️ on the PR card.

Synthetic fixtures only (no customer content).
"""
from __future__ import annotations

import asyncio

from initiatives import assumption_check as ac
from initiatives import pr_hygiene as ph
from initiatives import replan_answer as ra
from initiatives import step_bounds as sb
from initiatives import step_redo as sr

T, IID = "tenant_r", "ini_r1"

STEPS = [
    {"id": 16, "epic_id": 3, "phase_id": 7, "title": "Add price-mode migration", "status": "merged",
     "repo": "Shop Backend V1", "brief": "done", "depends_on": [], "pr_urls": [], "spec_id": "s16"},
    {"id": 17, "epic_id": 3, "phase_id": 7, "status": "pr_open", "repo": "Shop Backend V1",
     "title": "Define the course catalog port and its HTTP adapter to Backend V2",
     "brief": "In Backend V1 add ICourseCatalog and an HTTP adapter that calls Backend V2.",
     "depends_on": [], "pr_urls": ["https://github.com/org/shopv1/pull/80"], "spec_id": "s17"},
    {"id": 18, "epic_id": 3, "phase_id": 7, "status": "planned", "repo": "Shop Backend V1",
     "title": "Implement the server-side price calculator",
     "brief": "Use ICourseCatalog to price the step.",
     "depends_on": ["Define the course catalog port and its HTTP adapter to Backend V2"],
     "pr_urls": [], "spec_id": None},
    {"id": 19, "epic_id": 3, "phase_id": 8, "status": "planned", "repo": "Shop Main App",
     "title": "Other goal step", "brief": "x", "depends_on": [], "pr_urls": [], "spec_id": None},
]
OLD_BRIEF = STEPS[1]["brief"]


def _run(c):
    return asyncio.run(c)


def _plain(s: str) -> str:
    from chat import card_layout as cl
    for ch in cl.BIDI:
        s = s.replace(ch, "")
    return s


# ── F1: what counts as a confirmation ─────────────────────────────────────

def test_plain_confirmations_only():
    for a in ("yes", "صح", "Correct", "✅", "تمام", "نعم.", "أيوه"):
        assert ra.plain_confirm(a), a
    for a in ("موجود في V1", "no, it's in V1", "صح بس من V1", "the courses are in V1", ""):
        assert not ra.plain_confirm(a), a


def test_the_repo_the_owner_names_is_searched_first():
    repos = ["Acme AI Project", "Acme Backend V1", "Acme Python Backend V2",
             "Acme Main App", "Auth Server"]
    assert ra.repo_named("موجود في V1", repos) == "Acme Backend V1"
    assert ra.repo_named("it's in V2", repos) == "Acme Python Backend V2"
    assert ra.repo_named("موجود", repos) == "" and ra.repo_named("V1 or V2", repos) == ""


def test_affected_steps_are_the_not_done_steps_of_the_impacted_goal():
    aff = ra.affected(STEPS, [7])
    assert [s["id"] for s in aff] == [17, 18]
    assert [s["id"] for s in ra.affected(STEPS, [])] == [17, 18, 19]


def test_validate_rejects_the_old_brief_with_the_answer_appended():
    aff = ra.affected(STEPS, [7])
    bad = {"found": True, "steps": [{"id": 17, "action": "rewrite", "title": "x",
                                     "brief": OLD_BRIEF + "\n\n→ موجود في V1"}]}
    errs = ra.validate(bad, aff, "موجود في V1")
    assert any("old one" in e for e in errs)
    nothing = {"found": True, "steps": [{"id": 17, "action": "keep"}]}
    assert any("nothing changed" in e for e in ra.validate(nothing, aff))
    unknown = {"found": True, "steps": [{"id": 19, "action": "drop", "why": "x"}]}
    assert any("not one of the affected" in e for e in ra.validate(unknown, aff))
    nofollow = {"found": False, "steps": []}
    assert ra.validate(nofollow, aff)
    good = {"found": True, "steps": [
        {"id": 17, "action": "drop", "why": "courses already exist in V1 — no V2 adapter"},
        {"id": 18, "action": "rewrite", "title": "Price from the V1 CourseService",
         "brief": "Read the course price through the existing CourseService.GetCourseById in "
                  "ACA.Services/Courses/CourseService.cs; no new catalog interface, no V2 call."}]}
    assert ra.validate(good, aff) == []


def test_plan_diff_card_before_after_per_step():
    aff = ra.affected(STEPS, [7])
    prop = {"found": True, "found_what": "CourseService in ACA.Services/Courses",
            "found_what_ar": "CourseService بـ ACA.Services/Courses",
            "steps": [{"id": 17, "action": "drop", "why": "no V2", "why_ar": "ما في V2"},
                      {"id": 18, "action": "rewrite", "title": "Price from the V1 CourseService",
                       "brief": "b" * 60, "why": "use V1", "why_ar": "من V1"}]}
    en, ar = ra.card_texts(prop, aff, "موجود في V1", project="Shop", goal=6)
    en, ar = _plain(en), _plain(ar)
    assert "غيّرت الخطة حسب جوابك:" in ar and "I changed the plan" in en
    assert "❌ انشالت" in ar and "قبل: «Implement the server-side price calculator»" in ar
    assert "بعد: «Price from the V1 CourseService»" in ar and "لقيت بالكود" in ar
    assert "جوابك: «موجود في V1»" in ar


def test_replan_card_kind_buttons_and_command():
    from chat import actions, cards
    dec = {"source": "question:squad", "subject_kind": "replan",
           "raci_snapshot": {"replan_diff": {"assumption": 5, "round": 1}}}
    assert cards.decision_kind(dec) == "replan"
    keys = [b.key for b in cards.BUTTONS["replan"]]
    assert keys == ["approve", "change"]
    assert cards.localize_label("✏️ Edit the plan", "ar") == "✏️ تعديل"
    assert cards.localize_label("✅ OK", "ar") == "✅ موافق"
    assert actions.command_for("replan", "approve", IID, 9) == ("answer", f"{IID} 9 ok")
    assert actions.command_for("replan", "change", IID, 9, "use the V1 table") == (
        "answer", f"{IID} 9 use the V1 table")
    # the follow-up question is a plain ✏️ answer card
    fol = {"source": "question:squad", "subject_kind": "replan",
           "raci_snapshot": {"replan_followup": {"assumption": 5, "round": 1}}}
    assert cards.decision_kind(fol) == "question"


def test_assumption_answer_never_appends_when_a_replan_starts(monkeypatch):
    sql: list = []

    class _DB:
        def execute(self, q, p=None):
            sql.append(q)
            return 1
    monkeypatch.setattr(ac, "_db", lambda: _DB())
    monkeypatch.setattr(ac, "_set", lambda *a, **k: None)
    from initiatives import execution, store
    monkeypatch.setattr(store, "get_decision", lambda t, d: {
        "id": d, "title": "Courses come from Backend V2",
        "raci_snapshot": {"acheck": {"milestone_ids": [7], "state": "asked"}}})
    monkeypatch.setattr(execution, "schedule_tick", lambda *a, **k: None)
    monkeypatch.setattr(ra, "start", lambda **kw: {"replan": "queued", "held": [17, 18]})
    out = ac.on_answer(tenant_id=T, initiative_id=IID, question={"id": 442, "subject_key": "371"},
                       answer="موجود في V1", user_id="u1")
    assert out["replan"] == "queued"
    assert not any("brief" in q for q in sql)
    # a plain confirmation keeps today's behaviour (start() returns {})
    monkeypatch.setattr(ra, "start", lambda **kw: {})
    ac.on_answer(tenant_id=T, initiative_id=IID, question={"id": 443, "subject_key": "371"},
                 answer="صح", user_id="u1")
    assert any("brief" in q for q in sql)


def test_start_holds_the_affected_steps(monkeypatch):
    events: list = []
    saved: dict = {}
    from initiatives import plan_store, store
    monkeypatch.setattr(ra, "enabled", lambda t="": True)
    monkeypatch.setattr(store, "get_decision", lambda t, d: {
        "id": d, "raci_snapshot": {"acheck": {"milestone_ids": [7]}}})
    monkeypatch.setattr(ra, "_steps", lambda t, i: [dict(s) for s in STEPS])
    monkeypatch.setattr(sb, "open_holds", lambda steps: [])
    monkeypatch.setattr(plan_store, "event", lambda e, k, d: events.append((k, d)))
    monkeypatch.setattr(ra, "_save", lambda t, d, st: saved.update(st))
    out = ra.start(tenant_id=T, initiative_id=IID, assumption_id=371, question={"id": 442},
                   answer="موجود في V1", user_id="u1")
    assert out == {"replan": "queued", "held": [17, 18]}
    k, d = events[0]
    assert k == sb.EV_HELD and d["held"] == [17, 18] and d["question"] == "replan:442"
    assert d["epic_spec"] == 17
    assert saved["state"] == "pending" and saved["answer"] == "موجود في V1"
    assert ra.start(tenant_id=T, initiative_id=IID, assumption_id=371, question={"id": 442},
                    answer="yes", user_id="u1") == {}


def _advance_env(monkeypatch, llm_answers, hits):
    from initiatives import approvals, plan_store, store
    from initiatives import step_bounds_recheck as sbr
    st = {"state": "pending", "question_id": 442, "answer": "موجود في V1", "milestone_ids": [7],
          "held": [17, 18], "rounds": 0, "notes": []}
    rows = [{"id": 371, "title": "Courses come from Backend V2 (no documented API)", "st": st,
             "raci_snapshot": {"replan": st}}]
    saved: list = []
    asked: list = []
    monkeypatch.setattr(ra, "enabled", lambda t="": True)
    monkeypatch.setattr(ra, "_pending_rows", lambda t, i: rows)
    monkeypatch.setattr(ra, "_steps", lambda t, i: [dict(s) for s in STEPS])
    monkeypatch.setattr(ra, "_save", lambda t, d, s: saved.append(dict(s)))
    monkeypatch.setattr(ra, "locate", lambda t, terms, repo="": hits)
    monkeypatch.setattr(store, "get_decision", lambda t, d: {"id": d, "title": "q",
                                                            "raci_snapshot": {}})
    monkeypatch.setattr(store, "tenant_repos", lambda t: [{"name": "Shop Backend V1"},
                                                          {"name": "Shop Backend V2"}])
    monkeypatch.setattr(sbr, "card_ctx", lambda t, es, ini=None: ("Shop", 6))
    monkeypatch.setattr(plan_store, "event", lambda *a: None)

    async def _ask(**kw):
        asked.append(kw)
        return 900 + len(asked)
    monkeypatch.setattr(approvals, "ask_open_question", _ask)
    from initiatives import architecture
    monkeypatch.setattr(architecture, "project_lang", lambda ini: "ar")
    seq = list(llm_answers)
    prompts: list = []

    def llm(system, prompt):
        prompts.append((system, prompt))
        return seq.pop(0) if seq else {}
    return st, saved, asked, llm, prompts


def test_advance_proposes_a_plan_diff_from_the_code_index(monkeypatch):
    hits = [{"repo": "Shop Backend V1", "kind": "class", "name": "CourseService",
             "file": "ACA.Services/Courses/CourseService.cs", "sig": ""}]
    interp = {"confirms": False, "meaning": "courses already exist in Backend V1",
              "repo": "Shop Backend V1", "search": ["Course", "CourseService"]}
    prop = {"found": True, "found_what": "CourseService (ACA.Services/Courses/CourseService.cs)",
            "steps": [{"id": 17, "action": "drop", "why": "no V2 adapter needed"},
                      {"id": 18, "action": "rewrite", "title": "Price from the V1 CourseService",
                       "brief": "Read the course price via the existing CourseService in "
                                "ACA.Services/Courses/CourseService.cs; no V2 call."}]}
    st, saved, asked, llm, prompts = _advance_env(monkeypatch, [interp, prop], hits)
    out = _run(ra.advance(T, {"id": IID, "name": "Shop"}, llm=llm))
    assert out["replan"] == "proposed"
    assert "CourseService" in prompts[1][1]           # the index hits reach the re-plan
    q = asked[0]
    assert q["subject_kind"] == "replan" and q["subject_key"] == "371:1"
    assert "replan_diff" in q["snapshot_extra"]
    assert "غيّرت الخطة حسب جوابك:" in _plain(q["question_ar"])
    assert saved[-1]["state"] == "proposed" and saved[-1]["proposal"]["steps"][0]["action"] == "drop"


def test_advance_confirmation_after_all_keeps_old_behaviour(monkeypatch):
    released: list = []
    monkeypatch.setattr(ra, "_old_append", lambda *a: released.append("append"))
    monkeypatch.setattr(ra, "_release", lambda *a, **k: released.append("release"))
    from initiatives import execution
    monkeypatch.setattr(execution, "schedule_tick", lambda *a, **k: None)
    st, saved, asked, llm, _p = _advance_env(monkeypatch, [{"confirms": True}], [])
    out = _run(ra.advance(T, {"id": IID}, llm=llm))
    assert out == {"replan": "confirmed"} and released == ["append", "release"] and not asked


def test_on_answer_edit_runs_another_round_and_stops_after_max(monkeypatch):
    from initiatives import execution, store
    st = {"state": "proposed", "rounds": 1, "notes": [], "question_id": 442}
    monkeypatch.setattr(store, "get_decision", lambda t, d: {"raci_snapshot": {"replan": st}})
    saved: list = []
    monkeypatch.setattr(ra, "_save", lambda t, d, s: saved.append(dict(s)))
    monkeypatch.setattr(execution, "schedule_tick", lambda *a, **k: None)
    q = {"id": 901, "subject_key": "371:1", "raci_snapshot": {"replan_diff": {"assumption": 371,
                                                                            "round": 1}}}
    out = ra.on_answer(tenant_id=T, initiative_id=IID, question=q, answer="use the V1 table",
                       user_id="u1")
    assert out == {"replan": "again"} and saved[-1]["state"] == "pending"
    assert saved[-1]["notes"] == ["use the V1 table"]
    stale = {**q, "raci_snapshot": {"replan_diff": {"assumption": 371, "round": 0}}}
    assert ra.on_answer(tenant_id=T, initiative_id=IID, question=stale, answer="ok",
                        user_id="u1") == {"replan": "stale"}
    st.update(rounds=ra.ROUNDS)
    q4 = {**q, "raci_snapshot": {"replan_diff": {"assumption": 371, "round": ra.ROUNDS}}}
    assert ra.on_answer(tenant_id=T, initiative_id=IID, question=q4, answer="no",
                        user_id="u1") == {"replan": "gave_up"}


def test_apply_rewrites_drops_supersedes_and_releases(monkeypatch):
    from initiatives import execution, plan_store, store
    prop = {"steps": [{"id": 17, "action": "drop", "why": "no V2 adapter"},
                      {"id": 18, "action": "rewrite", "title": "Price from the V1 CourseService",
                       "brief": "Use CourseService in ACA.Services/Courses/CourseService.cs."}]}
    st = {"state": "approved", "proposal": prop, "question_id": 442, "held": [17, 18],
          "answer": "موجود في V1", "approved_by": "u1"}
    monkeypatch.setattr(store, "get_decision", lambda t, d: {"raci_snapshot": {"replan": st}})
    steps = [dict(s) for s in STEPS]
    monkeypatch.setattr(ra, "_steps", lambda t, i: steps)
    sets: list = []
    monkeypatch.setattr(ra, "_set_spec", lambda sid, **f: sets.append((sid, f)))
    skipped: list = []
    monkeypatch.setattr(execution, "mark_skipped", lambda t, sid, b: skipped.append((sid, b)))
    monkeypatch.setattr(execution, "schedule_tick", lambda *a, **k: None)
    events: list = []
    monkeypatch.setattr(plan_store, "event", lambda e, k, d: events.append((k, d)))
    monkeypatch.setattr(plan_store, "epic_spec", lambda t, i: dict(STEPS[1]))
    monkeypatch.setattr(plan_store, "record_note", lambda **kw: 1)
    monkeypatch.setattr(ra, "_save", lambda t, d, s: st.update(s))
    out = ra.apply(T, IID, 371)
    assert out["replan"] == "applied"
    assert skipped and skipped[0][0] == 17 and "decision #442" in skipped[0][1]
    sup = [d for k, d in events if k == sb.EV_SUPERSEDED]
    assert sup and sup[0]["replan_dropped"] and sup[0]["prs"] == STEPS[1]["pr_urls"]
    s18 = [f for sid, f in sets if sid == 18 and "brief" in f][0]
    assert s18["title"] == "Price from the V1 CourseService" and s18["status"] == "planned"
    assert "CourseService" in s18["brief"] and "→ موجود" not in s18["brief"]
    deps = [f for sid, f in sets if sid == 18 and "depends_on" in f and "brief" not in f]
    assert deps and deps[0]["depends_on"] == []      # the dropped step is no dependency any more
    rel = [d for k, d in events if k == sb.EV_RELEASED]
    assert any(d["question"] == "replan:442" for d in rel)
    assert st["state"] == "applied"


def test_apply_waits_while_an_affected_step_runs(monkeypatch):
    from initiatives import store
    prop = {"steps": [{"id": 18, "action": "rewrite", "title": "t", "brief": "b" * 50}]}
    st = {"state": "approved", "proposal": prop, "question_id": 1, "held": [18]}
    monkeypatch.setattr(store, "get_decision", lambda t, d: {"raci_snapshot": {"replan": st}})
    steps = [dict(s) for s in STEPS]
    steps[2]["status"] = "executing"
    monkeypatch.setattr(ra, "_steps", lambda t, i: steps)
    assert ra.apply(T, IID, 1) == {"replan": "waiting_running"}


# ── janitor: a dropped step's PR is closed without a replacement ──────────

def test_janitor_closes_the_pr_of_a_step_the_replan_dropped():
    steps = [{"id": 17, "status": "skipped", "pr_urls": [],
              "_replan_dropped": {"https://github.com/org/shopv1/pull/80": "the plan changed"}}]
    prs = [{"html_url": "https://github.com/org/shopv1/pull/80", "repo": "org/shopv1",
            "number": 80, "head": "squadcode/x", "user": {"login": "squadcode-ai[bot]"}}]
    import initiatives.step_bounds as sbm
    orig = sbm.is_ours
    try:
        sbm.is_ours = lambda p: True
        plan = sb.supersede_plan(steps, prs, {})
    finally:
        sbm.is_ours = orig
    assert plan and plan[0]["replacement"] == "" and plan[0]["number"] == 80
    assert "the plan changed" in sb.close_comment(plan[0], "Define the catalog")
    steps[0]["status"] = "pr_open"
    sbm.is_ours = lambda p: True
    try:
        assert sb.supersede_plan(steps, prs, {}) == []
    finally:
        sbm.is_ours = orig


# ── F3 / F4 ───────────────────────────────────────────────────────────────

PR80 = [
    {"filename": "ACA.Services/FunnelCatalog/IFunnelCourseCatalog.cs", "status": "added",
     "patch": "+namespace ACA.Services.FunnelCatalog;\n+public interface IFunnelCourseCatalog\n+{\n+}"},
    {"filename": "ACA.Services/FunnelPricing/IFunnelCourseCatalog.cs", "status": "added",
     "patch": "+public interface IFunnelCourseCatalog { }"},
    {"filename": "ACA.Services/FunnelCatalog/V2FunnelCourseCatalog.cs", "status": "added",
     "patch": "+public sealed class V2FunnelCourseCatalog : IFunnelCourseCatalog\n+{\n+}"},
    {"filename": "ACA.Tests/Fakes/FakeCourseCatalog.cs", "status": "added",
     "patch": "+public class V2FunnelCourseCatalog { }"},
    {"filename": "ACA.Data/Migrations/2026_X.Designer.cs", "status": "added",
     "patch": "+partial class DataContextModelSnapshot { }"},
    {"filename": "ACA.Data/Migrations/Other.cs", "status": "added",
     "patch": "+public partial class DataContextModelSnapshot { }"},
    {"filename": "ACA.API/appsettings.json", "status": "modified",
     "patch": '+  "FunnelCourseCatalog": {\n+    "BaseUrl": "https://api-v2.shop-guess.com",\n'
              '+    "Local": "http://localhost:5000"\n+  }'},
]


def test_duplicate_type_in_one_pr_is_a_bounds_violation():
    d = ph.duplicate_types(PR80)
    assert [x["name"] for x in d] == ["IFunnelCourseCatalog"]
    v = ph.duplicate_violations(PR80, "https://github.com/org/shopv1/pull/80")
    assert v[0]["check"] == "duplicate_type" and "مرتين" in v[0]["ar"]


def test_partial_test_and_generated_types_are_never_duplicates():
    ch = [{"filename": "a/X.cs", "status": "added", "patch": "+public partial class X {}"},
          {"filename": "b/X.cs", "status": "added", "patch": "+partial class X {}"},
          {"filename": "src/Foo.ts", "status": "added", "patch": "+export interface Foo {}"},
          {"filename": "src/foo.spec.ts", "status": "added", "patch": "+export interface Foo {}"}]
    assert ph.duplicate_types(ch) == []
    ch.append({"filename": "src/other/foo.ts", "status": "modified",
               "patch": "+export type Foo = { a: 1 }"})
    assert [x["name"] for x in ph.duplicate_types(ch)] == ["Foo"]


def test_guessed_config_url_is_flagged():
    g = ph.guessed_urls(PR80)
    assert [x["url"] for x in g] == ["https://api-v2.shop-guess.com"]
    lines = [_plain(x) for x in ph.url_warn_lines(g, "ar")]
    assert lines and "عنوان خارجي" in lines[0]
    assert ph.guessed_urls([{"filename": ".github/workflows/ci.yml", "status": "added",
                             "patch": "+  url: https://example.net/x"}]) == []
    w = ph.pr_warnings(T, "https://github.com/org/shopv1/pull/80", "en", fetch=lambda u: PR80)
    assert any("external address" in x for x in w) and any("defined twice" in x for x in w)


# ── F2: owner actions on step PRs ─────────────────────────────────────────

def test_pr_cards_offer_redo_with_note_and_pause():
    from initiatives import no_merge
    b = no_merge.batch_buttons([{"number": 80, "es": 17, "url": "u"}], "ar")
    keys = {x.key: x for x in b}
    assert "rd1" in keys and keys["rd1"].needs_text and "pz" in keys
    assert "أعدها مع ملاحظتي" in keys["rd1"].label and keys["pz"].label == "⛔ وقّف الهدف"
    _txt, one = no_merge.one_card("Shop", 6, {"title": "t"}, {"number": 80}, "ar", env_run=False)
    k1 = {x.key: x for x in one}
    assert "rd1" in k1 and k1["rd1"].label == "🔁 أعد الخطوة مع ملاحظتي" and "pz" in k1


def test_owner_options_only_for_the_owner(monkeypatch):
    monkeypatch.setattr(sr, "may_decide", lambda t, i, u: u == "owner")
    assert [o["key"] for o in sr.owner_options(T, IID, "owner", "ar")] == ["rd", "pz"]
    assert sr.owner_options(T, IID, "someone", "ar") == []


def test_redo_refuses_non_owner_and_empty_note(monkeypatch):
    monkeypatch.setattr(sr, "may_decide", lambda t, i, u: u == "owner")
    assert sr.redo(T, IID, 17, {"id": "x"}, "do it in V1")["why"] == "not_owner"
    assert sr.redo(T, IID, 17, {"id": "owner"}, " ")["why"] == "no_note"


def test_redo_supersedes_and_makes_the_note_binding(monkeypatch):
    from initiatives import execution, plan_store
    monkeypatch.setattr(sr, "may_decide", lambda t, i, u: True)
    es = {**STEPS[1], "initiative_id": IID}
    monkeypatch.setattr(plan_store, "epic_spec", lambda t, i: dict(es))
    events: list = []
    monkeypatch.setattr(plan_store, "event", lambda e, k, d: events.append((k, d)))
    monkeypatch.setattr(plan_store, "record_note", lambda **kw: 1)
    sql: list = []

    class _DB:
        def execute(self, q, p=None):
            sql.append((q, p))
            return 1
    monkeypatch.setattr(plan_store, "_db", lambda: _DB())
    import db as _dbm
    monkeypatch.setattr(_dbm, "execute", lambda q, p=None: 1)
    monkeypatch.setattr(execution, "schedule_tick", lambda *a, **k: None)
    out = sr.redo(T, IID, 17, {"id": "owner", "name": "N"}, "the courses are in Backend V1")
    assert out["ok"] and out["prs"] == es["pr_urls"]
    assert [k for k, _d in events][:2] == [sb.EV_SUPERSEDED, sr.EV]
    q, p = sql[0]
    assert "status = 'planned'" in q and "pr_urls = '[]'" in q
    assert "BINDING" in p[0] and "the courses are in Backend V1" in p[0] and "#80" in p[0]


def test_confirm_card_texts():
    t = sr.confirm_text("redo", {"note": "use V1", "num": "80", "title": "Define"}, "ar")
    t = _plain(t)
    assert "أعيد الخطوة مع ملاحظتك؟" in t and "use V1" in t and "#80" in t
    assert [b.key for b in sr.confirm_buttons("pause", "ar")] == ["yes", "no"]
