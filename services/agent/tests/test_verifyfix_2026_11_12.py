"""verifyfix 2026-11-12 (owner 08:11 UTC): a step that CHECKED the code and found
nothing to change is a first-class outcome. Forensic:
~/projects/sq-tools/out/forensic-verify-step-2026-11-12.md (S-BXS7JH.M2 + 5 earlier steps).

Synthetic shapes of the 6 forensic cases (no customer text); the real stored records are
replayed offline by ~/projects/sq-tools/verifyfix/replay_verifyfix.py.
"""
from __future__ import annotations

import inspect
import json
from types import SimpleNamespace

import pytest

from v2.agents import no_diff_gap_guard as gg
from v2.orchestration import failure_copy as fc
from v2.orchestration import verified_step as vs

FLAGS = ()


@pytest.fixture(autouse=True)
def _flags_default(monkeypatch):
    for f in FLAGS:
        monkeypatch.delenv(f, raising=False)
    monkeypatch.setattr("flags.service.get", lambda *a, **k: None, raising=False)
    # no DB in unit tests: persistence helpers degrade silently
    monkeypatch.setattr(vs, "_load_prev_answer", lambda mid: None)
    monkeypatch.setattr(vs, "_store_answer", lambda mid, a: None)
    vs._LEDGER.set(None)
    yield
    vs._LEDGER.set(None)


def _plan(summary: str, brief: str = "", files=()) -> str:
    return json.dumps({"machine_plan": {"files_to_modify": [{"path": f} for f in files], "files_to_create": [],
                                        "files_to_delete": []},
                       "executor_brief": brief, "customer_summary": summary}, ensure_ascii=False)


def _tr(name, args, result):
    return SimpleNamespace(name=name, args=args, result=result)


BODY = "x" * 400


def _ledger(todo=None, reads=(), failed=(), owner=None, project_id="proj_backend"):
    led = vs.begin({"id": "ms_test", "tenant_id": "t1", "project_id": project_id}, todo or {},
                   {"id": project_id, "name": "Backend"}, owner or {})
    vs.record([_tr("read_file", {"file_path": p}, BODY) for p in reads]
              + [_tr("read_project_repo_file", {"project": pr, "file_path": p}, "Error: unknown project 'X'; use list_project_repos")
                 for pr, p in failed])
    return led


# ── 1. the anchored marker in customer_summary ──────────

VERIFY_TODO = {"id": "todo_2", "todo_type": "verification",
               "title": "Verify short courses show on the my-courses page",
               "primary_artifact": "the /dashboard/mycourses page in Student Portal"}
M2_BRIEF = ("No edits. Verified in Services/ApiService.cs (myCourses, ~lines 9200-9258, and BuildShortSlide ~9416): "
            "the merged list is paginated correctly. The student-portal frontend is not among the repos available "
            "to this project, so the UI side cannot be verified from here.")
M2_SUMMARY = "NO_CHANGES_NEEDED: لا حاجة لأي تعديل في الخادم. الترقيم يعمل على القائمة المدمجة."


def test_detect_marker_reads_customer_summary_with_evidence():
    from v2.orchestration.spec_pipeline import _detect_planner_marker
    _ledger(VERIFY_TODO, reads=["Services/ApiService.cs"])
    out = _detect_planner_marker(_plan(M2_SUMMARY, M2_BRIEF))
    assert out["no_diff"] is True
    assert out["no_diff_reason"].startswith("لا حاجة")
    assert vs.current()["accepted"]["kind"] == "partial"   # UI side admitted unchecked


def test_raw_first_line_marker_unchanged():
    from v2.orchestration.spec_pipeline import _detect_planner_marker
    out = _detect_planner_marker("NO_CHANGES_NEEDED: already there")
    assert out["no_diff"] is True and out["no_diff_reason"] == "already there"


@pytest.mark.parametrize("reads,why", [
    ((), "cited_files_not_read"),                       # cited but never opened
    (("Other.cs",), "cited_files_not_read"),
])
def test_marker_refused_without_read_evidence(reads, why):
    from v2.orchestration.spec_pipeline import _detect_planner_marker
    _ledger(VERIFY_TODO, reads=list(reads))
    assert _detect_planner_marker(_plan(M2_SUMMARY, M2_BRIEF))["no_diff"] is False
    assert vs.evaluate(json.loads(_plan(M2_SUMMARY, M2_BRIEF)), vs.current())["why_not"].startswith(why)


def test_marker_refused_without_ledger_or_lines():
    obj = json.loads(_plan("NO_CHANGES_NEEDED: fine", "Verified ApiService.cs is complete."))
    assert vs.evaluate(obj, None)["why_not"] == "no_read_ledger"
    led = _ledger(VERIFY_TODO, reads=["ApiService.cs"])
    assert vs.evaluate(obj, led)["why_not"] == "no_file_line_evidence"


def test_marker_never_overrides_a_plan_with_files():
    led = _ledger(VERIFY_TODO, reads=["Services/ApiService.cs"])
    obj = json.loads(_plan(M2_SUMMARY, M2_BRIEF, files=["Services/ApiService.cs"]))
    assert vs.evaluate(obj, led)["why_not"] == "plan_has_files"


def test_failed_read_is_not_a_read():
    led = _ledger(VERIFY_TODO, failed=[("Studyportal", "src/app/x.component.ts")])
    assert led["reads"] == [] and led["failed"][0]["project"] == "Studyportal"


def test_round_exposure_feeds_the_ledger():
    from v2.agents import planner_read_first as prf
    led = _ledger(VERIFY_TODO)
    prf.round_exposure([_tr("read_file", {"file_path": "a/B.cs", "start_line": 1}, BODY)])
    assert led["reads"][0]["path"] == "a/B.cs"
    vs._LEDGER.set(None)
    prf.round_exposure([_tr("read_file", {"file_path": "a/B.cs"}, BODY)])   # no ledger → no-op


def test_citations_shapes():
    c = vs.citations("Program.cs line 77; X.cs:12; Y.ts (lines 1-142); Z.cs L45-110; W.cs ~9416; "
                     "V.cs (السطر 12); U.cs without lines")
    got = {x["file"]: x["lines"] for x in c}
    assert got == {"Program.cs": "77", "X.cs": "12", "Y.ts": "1–142", "Z.cs": "45–110", "W.cs": "9416", "V.cs": "12"}


# ── the 6 forensic cases (synthetic shapes) ──────────────────────────────────────────

CASES = [
    # (name, todo, brief, reads, failed, owner, expect)
    ("VZ269Z.M1 client complete", {"todo_type": "code_change", "title": "Complete the AI client"},
     "No edits. Client.cs is complete. AddClient() is already called in Program.cs line 77.",
     ["src/Api/Program.cs", "src/Api/Client.cs"], [], None, "verified"),
    ("20GWZN.M3 tests exist", {"todo_type": "test_update", "title": "Tests for step counts"},
     "No edits required. Tests/GenerateTests.cs already defines the sequences (lines 12-19) and asserts (lines 91-98).",
     ["Tests/GenerateTests.cs"], [], None, "verified"),
    ("M0867C.M2 load path keeps links", {"todo_type": "code_change", "title": "Keep links in the load path"},
     "No edits. Verified: funnels.effects.ts and funnels.reducer.ts store the object as received.",
     ["src/funnels.effects.ts", "src/funnels.reducer.ts"], [], None, "refused:no_file_line_evidence"),
    ("FWF91C.M2 next step shows", {"todo_type": "code_change", "title": "Make sure the next step shows"},
     "No edits required. Handlers/GetHandler.cs (lines 72-87) walks the chain; Models/Funnel.cs (lines 524 and 528).",
     ["Api/Handlers/GetHandler.cs", "Data/Models/Funnel.cs"], [], None, "verified"),
    ("BYA5ST.M2 remove buttons (doubtful)", {"todo_type": "code_change", "title": "Remove NEXT and PAGE TWO buttons"},
     "No edits. I read canvas.component.html (lines 1-142) and step-view.component.html (lines 1-92). "
     "The only unread candidates are the card templates inside the flow chart.",
     ["app/canvas.component.html", "app/step-view.component.html"], [], None, "refused:change_step_admits_unchecked"),
    ("BXS7JH.M2 verify (partial)", VERIFY_TODO, M2_BRIEF, ["Services/ApiService.cs"],
     [("Studyportal", "src/app/views/dashboard/newmycourses/newmycourses.component.ts")],
     {"id": "proj_sp", "name": "Student Portal", "aliases": ["Studyportal"], "artifact": "the my-courses page"},
     "partial"),
]


@pytest.mark.parametrize("name,todo,brief,reads,failed,owner,expect", CASES, ids=[c[0] for c in CASES])
def test_forensic_cases(name, todo, brief, reads, failed, owner, expect):
    led = _ledger(todo, reads=reads, failed=failed, owner=owner)
    ev = vs.evaluate(json.loads(_plan("NO_CHANGES_NEEDED: summary", brief)), led)
    if expect.startswith("refused:"):
        assert not ev["accepted"] and ev["why_not"].startswith(expect.split(":", 1)[1])
    else:
        assert ev["accepted"] and ev["kind"] == expect, ev


def test_bxs7jh_studyportal_reachable_is_verified():
    owner = {"id": "proj_sp", "name": "Student Portal", "aliases": ["Studyportal"], "artifact": "the my-courses page"}
    led = vs.begin({"id": "ms_0f11", "tenant_id": "t", "project_id": "proj_backend"}, VERIFY_TODO, {}, owner)
    vs.record([_tr("read_file", {"file_path": "Services/ApiService.cs"}, BODY),
               _tr("read_project_repo_file", {"project": "Studyportal",
                                              "file_path": "src/app/dashboard/newmycourses.component.ts"}, BODY)])
    brief = ("No edits. Verified in Services/ApiService.cs (lines 9200-9258) and in Student Portal "
             "src/app/dashboard/newmycourses.component.ts (lines 10-80): the page renders both kinds.")
    ev = vs.evaluate(json.loads(_plan("NO_CHANGES_NEEDED: الصفحة تعرض الدورات القصيرة.", brief)), led)
    assert ev["accepted"] and ev["kind"] == "verified" and len(ev["checked"]) == 2


def test_check_step_owner_not_opened_is_partial():
    owner = {"id": "proj_sp", "name": "Student Portal", "artifact": "the my-courses page"}
    led = _ledger(VERIFY_TODO, reads=["Services/ApiService.cs"], owner=owner)
    ev = vs.evaluate(json.loads(_plan("NO_CHANGES_NEEDED: ok", "Verified Services/ApiService.cs (lines 1-9).")), led)
    assert ev["kind"] == "partial" and "Student Portal" in ev["unchecked"][0]["what"]


def test_is_check_step():
    assert vs.is_check_step({"todo_type": "verification"})
    assert vs.is_check_step({"title": "التحقق من ظهور الدورات"})
    assert vs.is_check_step({"data": {"conditional_check": True}})
    assert not vs.is_check_step({"todo_type": "code_change", "title": "Add an endpoint"})


def test_owner_of_prefers_named_project():
    cat = [{"id": "p1", "name": "Admin Panel", "repos": {"admin": "o/admin"}},
           {"id": "p2", "name": "Student Portal", "repos": {"Studyportal": "o/sp"}}]
    assert vs.owner_of(VERIFY_TODO, cat, "proj_backend")["id"] == "p2"
    assert vs.owner_of({"title": "Fix Backend"}, cat, "x") == {}


def test_start_planning_directive_and_ledger(monkeypatch):
    import initiatives.cross_repo as cr
    monkeypatch.setattr(cr, "catalog", lambda t, p, q="": [{"id": "proj_sp", "name": "Student Portal",
                                                            "repos": {"Studyportal": "o/sp"}}])
    parts = vs.start_planning({"id": "ms1", "tenant_id": "t", "project_id": "proj_b"}, VERIFY_TODO, {"name": "Backend"})
    assert parts and "Student Portal" in parts[0] and "read_project_repo_file" in parts[0]
    assert vs.current()["owner"]["name"] == "Student Portal"
    assert vs.start_planning({"id": "ms2"}, {"todo_type": "code_change", "title": "Add X"}, {}) == []
    assert vs.current()["milestone_id"] == "ms2"   # ledger restarted per planning run


def test_plan_fields_and_persist(monkeypatch):
    _ledger(VERIFY_TODO, reads=["Services/ApiService.cs"])
    vs.augment_marker({"no_diff": False, "ask_user": False, "blocked": False}, _plan(M2_SUMMARY, M2_BRIEF))
    pf = vs.plan_fields(True)
    assert pf["verification"]["kind"] == "partial" and pf["verification"]["checked"][0]["lines"] == "9200–9258"
    assert vs.plan_fields(False) == {}
    calls = []
    monkeypatch.setattr("db.execute", lambda sql, args: calls.append(args), raising=False)
    assert vs.persist("ms_1", pf) == pf and "verification" in calls[0][0]
    assert vs.persist("ms_1", {}) == {}


# ── 2. gap guard per step ────────────────────────────────────

SESS = {"discovery_component_inventory": [{"id": "inv_001", "status": "complete"}, {"id": "inv_002", "status": "partial"},
                                          {"id": "inv_003", "status": "partial"}, {"id": "inv_004", "status": "partial"}]}
STEP1 = {"id": "todo_1", "state": "completed", "covers": ["inv_002", "inv_003"]}


def test_gap_guard_ignores_gaps_closed_by_earlier_step():
    step2 = {"id": "todo_2", "data": {"covers": ["inv_002"]}}
    assert gg.discovery_localized_a_gap(SESS, todo=step2, spec_todos=[STEP1, {"id": "todo_2", "state": "failed"}]) is False


def test_gap_guard_keeps_this_steps_open_gap():
    step2 = {"id": "todo_2", "covers": ["inv_004"]}
    assert gg.discovery_localized_a_gap(SESS, todo=step2, spec_todos=[STEP1, step2]) is True


def test_gap_guard_ignores_other_steps_gaps():
    step2 = {"id": "todo_2", "covers": ["inv_001"]}
    assert gg.discovery_localized_a_gap(SESS, todo=step2, spec_todos=[step2]) is False


def test_gap_guard_root_cause_still_wins():
    sess = {**SESS, "discovery_root_cause": {"file": "a.cs"}}
    assert gg.discovery_localized_a_gap(sess, todo={"id": "t", "covers": ["inv_001"]}, spec_todos=[]) is True


# ── 3. verified outcome on the card + copy ───────────────────────────────────────────

V = {"kind": "partial", "finding": "لا حاجة لأي تعديل في الخادم.",
     "checked": [{"file": "Services/ApiService.cs", "lines": "9200–9258"}, {"file": "DTO/Slide.cs", "lines": "45–110"}],
     "unchecked": [{"what": "Studyportal — src/app/x.component.ts", "why": "the Studyportal repository couldn't be opened from this step",
                    "source": "read_failed"}]}


def test_card_line_verified_english():
    r = {"ok": True, "no_diff": True, "project_name": "Backend v1", "step_no": 2, "verification": V}
    out = vs.card_line(r, {"lang": "en"}, "LEGACY")
    assert out.startswith("✅ *Step 2 (Backend v1)* — checked, no change was needed.")
    assert "I checked \u0060Services/ApiService.cs\u0060 (lines 9200–9258) and \u0060DTO/Slide.cs\u0060 (lines 45–110)." in out
    assert "🔎 لا حاجة" in out
    assert "⚠️ I couldn't check Studyportal — src/app/x.component.ts because the Studyportal repository" in out
    assert "by hand" not in out and "LEGACY" not in out


def test_card_line_slots_for_arabic_reader():
    from v2 import card_sentences as cs
    out = vs.card_line({"no_diff": True, "project_name": "B", "step_no": 1, "verification": V}, {"lang": "ar"}, "L")
    assert cs.slot("x")[0] in out and "🔎 لا حاجة" in out


def test_format_final_summary_renders_verified_step():
    from v2.orchestration.spec_pipeline import _format_final_summary
    rows = [{"ok": True, "pr_url": "https://github.com/o/r/pull/9", "project_name": "Backend v1", "milestone_id": "m1"},
            {"ok": True, "no_diff": True, "project_name": "Backend v1", "milestone_id": "m2", "verification": V}]
    msg = _format_final_summary(rows)
    assert "checked, no change was needed" in msg and "behavior is already present" not in msg
    assert "✅ Done" in msg   # a verified step never blocks the header


def test_step_lines_per_step_message():
    out = vs.step_lines({"project_name": "Backend v1", "no_diff": True, "verification": V}, "LEGACY")
    assert out[0].startswith("   ✅ *Backend v1*") and any("⚠️" in x for x in out)
    assert vs.step_lines({"project_name": "B", "no_diff": True}, "LEGACY") == ["LEGACY"]


def test_failure_copy_carries_planner_reason_never_by_hand():
    e = ("planner_emitted_empty_plan: planner_reason: I did not find NEXT in canvas.html; the card templates were "
         "not read || machine_plan has no files")
    reason, nxt = fc.customer_failure(e)
    assert "I did not find NEXT in canvas.html" in reason and "by hand" not in nxt
    reason2, nxt2 = fc.customer_failure("planner_emitted_empty_plan: machine_plan has no files")
    assert "by hand" not in nxt2 and nxt2 == fc.NEXT_PLAIN


# ── 7. same answer twice → stop ───────────────────────

REFUSED = _plan("NO_CHANGES_NEEDED: nothing to remove", "I read canvas.html (lines 1-9). The card templates were not read.")
REFUSED2 = _plan("NO_CHANGES_NEEDED: still nothing to remove", "Re-read canvas.html (lines 1-9); card templates not read.")


def test_repair_loop_stops_on_same_answer():
    from v2.orchestration.spec_pipeline import _detect_planner_marker
    _ledger({"todo_type": "code_change", "title": "Remove buttons"}, reads=["canvas.html"])
    _detect_planner_marker(REFUSED)            # initial plan
    attempts = []
    for i in vs.repair_attempts(2):
        attempts.append(i)
        _detect_planner_marker(REFUSED2)       # the repair says the same thing
    assert attempts == [1]
    assert vs.current()["same"]["key"].startswith("no_change|")


def test_empty_plan_error_tokens_and_outer_stop(monkeypatch):
    from v2.orchestration.spec_pipeline import _detect_planner_marker
    _ledger({"title": "Remove buttons"}, reads=["canvas.html"])
    _detect_planner_marker(REFUSED)
    _detect_planner_marker(REFUSED2)
    list(vs.repair_attempts(2))
    default = "planner_emitted_empty_plan: machine_plan has no files_to_modify"
    err = vs.empty_plan_error("ms_x", default)
    assert err.startswith("planner_emitted_empty_plan: planner_same_answer; planner_reason: still nothing to remove")
    assert vs.planner_reason(err) == "still nothing to remove"
    from v2.orchestration.spec_pipeline_v2 import _classify_failure_cause
    assert _classify_failure_cause(err) == "planner_blocked"
    tr = {"ok": False, "milestones": [{"ok": False, "error": err}]}
    assert vs.same_answer_stop(tr) is True and vs.attempts_now(1, tr, 3) == 3
    assert vs.same_answer_stop({"ok": False, "error": default}) is False


def test_same_answer_across_attempts(monkeypatch):
    from v2.orchestration.spec_pipeline import _detect_planner_marker
    monkeypatch.setattr(vs, "_load_prev_answer", lambda mid: {"key": "no_change|canvas.html"})
    _ledger({"title": "Remove buttons"}, reads=["canvas.html"])
    _detect_planner_marker(REFUSED)
    assert vs.SAME_TOKEN in vs.empty_plan_error("ms_x", "planner_emitted_empty_plan: x")


# ── 5. every workspace project readable ──────────────────────

NAMES = ["Admin Panel", "B2B Customer Management Panel", "B2b Servicee", "Backend v1", "Landing", "Main App",
         "Mobile App", "Example Website", "Ops Panel", "Payments", "Student Portal", "Teacher App", "Zeta Tools"]


@pytest.fixture
def ws13(monkeypatch):
    import db
    rows = [{"id": f"proj_{i}", "name": n, "repos": {n.split()[0] if n != "Student Portal" else "Studyportal":
                                                       f"org/r{i}"}, "default_branch": "main", "workspace_id": "ws1"}
            for i, n in enumerate(NAMES)]
    monkeypatch.setattr(db, "fetch_one", lambda *a, **k: {"workspace_id": "ws1"}, raising=False)
    monkeypatch.setattr(db, "fetch_all", lambda *a, **k: rows, raising=False)
    from workspace import branch_resolver
    monkeypatch.setattr(branch_resolver, "resolve_clone_branch", lambda slug, br, **k: br or "main")
    return rows


def _tools(tenant="t1", pid="proj_3", q=""):
    from v2.tools import sibling_tools as st
    return {t.name: t for t in st.build(tenant, pid, q)}


def test_all_siblings_listed_and_studyportal_reachable(ws13, monkeypatch):
    t = _tools()
    listed = json.loads(t["list_project_repos"].invoke({}))
    assert len(listed) == 12 and "Student Portal" in {x["project"] for x in listed}
    from initiatives import cross_repo

    class M:
        def read_file_lines(self, alias, path, start, end):
            return f"read {alias}:{path}", 10

        def search_files(self, alias, pattern, glob):
            return [{"file": "a.ts", "line": 1, "content": alias}]
    monkeypatch.setattr(cross_repo, "mirror", lambda tenant, sib: M())
    out = t["read_project_repo_file"].invoke({"project": "Studyportal", "file_path": "src/app/x.ts"})
    assert out.startswith("[Student Portal src/app/x.ts") and "unknown project" not in out
    assert "Studyportal" in t["search_project_repo"].invoke({"project": "Student Portal", "pattern": "x"})


def test_ranking_orders_only(ws13):
    listed = json.loads(_tools(q="check the Student Portal page")["list_project_repos"].invoke({}))
    assert listed[0]["project"] == "Student Portal" and len(listed) == 12


# ── 6. spec-gen: unrequested verification never ships as its own step ───────────────

PROJECTS = [{"id": "proj_b", "name": "Backend v1"}, {"id": "proj_sp", "name": "Student Portal"}]


def _spec(*todos):
    return {"todos": [dict(t) for t in todos], "contracts": []}


CODE = {"title": "Merge contract short courses into mycourses", "todo_type": "code_change", "edit_project_ids": ["proj_b"],
        "done_when": "GET mycourses includes short courses"}
VERIFY_UI = {"title": "Verify short courses show on the my-courses page", "todo_type": "verification",
             "edit_project_ids": ["proj_b"], "primary_artifact": "the /dashboard/mycourses page in Student Portal",
             "done_when": "page lists short courses"}
VERIFY_API = {"title": "Verify pagination of the merged list in Backend v1", "todo_type": "verification",
              "edit_project_ids": ["proj_b"], "done_when": "pages count both lists"}


def test_restrip_after_retry_converts_to_owning_project():
    from v2.agents.spec_generator import _restrip
    p = _restrip(_spec(CODE, VERIFY_UI), "make mycourses include short courses", PROJECTS)
    assert len(p["todos"]) == 2
    t = p["todos"][1]
    assert t["todo_type"] == "code_change" and t["conditional_check"] is True and t["edit_project_ids"] == ["proj_sp"]
    assert t["title"].startswith("Check and adapt only if needed")
    assert vs.is_check_step(t)


def test_restrip_folds_same_project_check_into_previous_step():
    from v2.agents.spec_generator import _restrip
    p = _restrip(_spec(CODE, VERIFY_API), "make mycourses include short courses", PROJECTS)
    assert len(p["todos"]) == 1 and "Also check, as part of this step: Verify pagination" in p["todos"][0]["done_when"]


def test_user_asked_for_tests_keeps_verification():
    from v2.agents.spec_generator import _restrip
    p = _restrip(_spec(CODE, VERIFY_UI), "add it and write tests to verify it", PROJECTS)
    assert len(p["todos"]) == 2 and p["todos"][1]["todo_type"] == "verification"


def test_every_parsed_replacement_is_restripped():
    from v2.agents import spec_generator as sg
    src = inspect.getsource(sg.generate_spec)
    for v in ("retry_work_parsed", "retry_parsed", "cp_retry_parsed", "_conf_retry_parsed"):
        assert f"parsed = _restrip({v}, message, projects)" in src
    assert "parsed = _restrip(_ct_retry_parsed, message, projects)" in src
    assert "_strip_unsolicited_test_todos(parsed, message, projects)" in src


# ── wiring (line-neutral hooks in the god-modules) ───────────────────────────────────

def test_wiring():
    from v2.orchestration import spec_pipeline as sp
    from v2.orchestration import spec_pipeline_v2 as sp2
    assert "_vs.augment_marker(out, plan_text)" in inspect.getsource(sp._detect_planner_marker)
    pm = inspect.getsource(sp._plan_milestone)
    for s in ("_vs.start_planning(milestone, todo, project)", "discovery_localized_a_gap(_sess_data, todo=todo)",
              "_vs.repair_attempts(_repair_max)", "_vs.empty_plan_error(milestone[\"id\"]", "_vs.plan_fields(no_diff)"):
        assert s in pm, s
    assert "_vs.card_line(r, _st," in inspect.getsource(sp._format_final_summary)
    src2 = inspect.getsource(sp2)
    for s in ("_sp._vs.persist(milestone[\"id\"], plan_result)", "_sp._vs.same_answer_stop(todo_result)",
              "_sp._vs.attempts_now(", "_sp._vs.step_lines(ms,"):
        assert s in src2, s


def test_verified_step_is_delivered_not_an_empty_completion():
    from v2 import empty_completion_guard as ecg
    from v2.orchestration import coverage_honesty as ch
    rows = [{"ok": True, "project_id": "p_api", "project_name": "API", "files_changed": ["a.cs"], "pr_url": "u"},
            {"ok": True, "no_diff": True, "project_id": "p_ui", "project_name": "UI", "verification": V}]
    found = ecg.scan(rows)
    assert all(f["class"] == "suspect_no_change_verified" for f in found) and ecg.summary_block(found) == ""
    rep = ch.classify(["page lists short courses"], [{"criterion": "page lists short courses",
                                                      "covered_by_todo_titles": ["check the page"]}], [],
                      {"check the page": "completed"})
    assert rep[0]["verdict"] == ch.DELIVERED


def test_unchecked_failed_reads_grouped_per_project():
    led = _ledger(VERIFY_TODO, reads=["Services/ApiService.cs"],
                  failed=[("Studyportal", "src/a/newmycourses.component.ts"), ("Studyportal", "src/b/profile.ts")],
                  owner={"id": "proj_sp", "name": "Student Portal", "aliases": ["Studyportal"], "artifact": "the page"})
    ev = vs.evaluate(json.loads(_plan(M2_SUMMARY, M2_BRIEF)), led)
    assert len(ev["unchecked"]) == 1 and "newmycourses.component.ts" in ev["unchecked"][0]["what"]
    assert "couldn't be opened" in ev["unchecked"][0]["why"]


def test_arabic_nothing_changed_is_not_an_admission():
    assert vs.unchecked_sentences("لذلك لم يتم تغيير أي شيء.") == []
    assert vs.unchecked_sentences("لم أقرأ قوالب البطاقات.") != []


# ── owner evidence 2026-11-12 08:18: «ValueError: unknown project 'Studyportal'; use list_project_repos»
#    (sibling_tools.py:73 search_project_repo → pick → raise) ────────────────────────────────────────

class _M:
    def read_file_lines(self, alias, path, start, end):
        return f"read {alias}:{path}", 10

    def search_files(self, alias, pattern, glob):
        return [{"file": "a.ts", "line": 1, "content": alias}]


def test_owner_exact_input_studyportal_search_never_raises(ws13, monkeypatch):
    from initiatives import cross_repo
    monkeypatch.setattr(cross_repo, "mirror", lambda tenant, sib: _M())
    t = _tools()
    out = t["search_project_repo"].invoke({"project": "Studyportal", "pattern": "newmycourses"})
    assert "unknown project" not in out and json.loads(out)["project"] == "Student Portal"


@pytest.mark.parametrize("asked", ["Studyportal", "studyportal", "STUDENT PORTAL", "student-portal", "Student Portal",
                                   "r10", "proj_10"])
def test_pick_any_name_case_insensitive(ws13, monkeypatch, asked):
    from initiatives import cross_repo
    monkeypatch.setattr(cross_repo, "mirror", lambda tenant, sib: _M())
    out = _tools()["read_project_repo_file"].invoke({"project": asked, "file_path": "src/x.ts"})
    assert out.startswith("[Student Portal src/x.ts"), (asked, out)


def test_genuine_miss_is_a_tool_error_listing_valid_names(ws13):
    out = _tools()["search_project_repo"].invoke({"project": "Nonexistent Repo", "pattern": "x"})
    assert out.startswith("Error: no project 'Nonexistent Repo' in this workspace. Valid projects:")
    assert "Student Portal (repo: Studyportal)" in out and "Admin Panel" in out
