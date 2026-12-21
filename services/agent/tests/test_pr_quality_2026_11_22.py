"""sq-pr-quality (owner 2026-11-22): a Squad PR handed over must be GOOD — built and journeys green — and its
draft text never hands the owner chores. Fixture: Example Studyportal#259 (spec_a9efab75), a front-only template fix
whose 4 journeys all failed on Squad's own tests (admin route as member; owner NullReference already on main)."""
from __future__ import annotations

import asyncio

import pytest

from v2.journey import self_repair as sr
from v2.journey import verdict as vd

PR = "https://github.com/Example-Academy/Studyportal/pull/259"
PRS = [{"url": PR, "project_id": "proj_7a66add3f9f1"}]
BACKS = {"v1API"}

SPEC = {"journeys": [
    {"id": "member-short-course-lesson-no-quiz", "actor": "member", "title": "t1", "steps": [
        {"id": "BR-1-lesson-units-load-for-short-course", "kind": "api", "method": "GET",
         "path": "/courses/units?courseId={seed.member_active_product_id}", "expect": {"status": [200]}},
        {"id": "BR-1-quiz-list-empty-for-short-course-no-error", "kind": "api", "method": "GET",
         "path": "/api/b2blibrary/quizzofcourse/{seed.member_active_product_id}", "expect": {"status": [200]}}]},
    {"id": "member-expired-course-hides-test-silently", "actor": "member", "title": "t3", "steps": [
        {"id": "BR-3-expired-course-test-load-answers-without-error", "kind": "api", "method": "GET",
         "path": "/api/b2blibrary/quizzofcourse/{seed.member_expired_product_id}", "expect": {"status": [200]}},
        {"id": "BR-3-expired-course-units-still-readable", "kind": "api", "method": "GET",
         "path": "/courses/units?courseId={seed.member_expired_product_id}", "expect": {"status": [200]}}]},
    {"id": "owner-checks-course-quiz-catalogue-for-short-course", "actor": "owner", "title": "t4", "steps": [
        {"id": "BR-1-owner-reads-quiz-list-for-short-course", "kind": "api", "method": "GET",
         "path": "/api/b2blibrary/quizzofcourse/{seed.product_ids.0}", "expect": {"status": [200]}},
        {"id": "BR-1-owner-reads-course-units", "kind": "api", "method": "GET",
         "path": "/courses/units?courseId={seed.product_ids.0}", "expect": {"status": [200]}}]}]}

REQ = "Admin/Courses → CourseManagement"


def _rec():
    return {"status": "failed", "spec": SPEC, "rows": [
        {"ok": False, "actor": "member", "journey": "member-short-course-lesson-no-quiz", "steps": [
            {"id": "BR-1-lesson-units-load-for-short-course", "ok": True,
             "detail": "GET /courses/units?courseId=502 → HTTP 200"},
            {"id": "BR-1-quiz-list-empty-for-short-course-no-error", "ok": False, "requires": REQ,
             "detail": "GET /api/b2blibrary/quizzofcourse/502 → HTTP 400: No Permissions"}]},
        {"ok": False, "actor": "member", "journey": "member-expired-course-hides-test-silently", "steps": [
            {"id": "BR-3-expired-course-test-load-answers-without-error", "ok": False, "requires": REQ,
             "detail": "GET /api/b2blibrary/quizzofcourse/501 → HTTP 400: No Permissions"}]},
        {"ok": False, "actor": "owner", "journey": "owner-checks-course-quiz-catalogue-for-short-course", "steps": [
            {"id": "BR-1-owner-reads-quiz-list-for-short-course", "ok": False,
             "detail": "GET /api/b2blibrary/quizzofcourse/501 → HTTP 500: An exception was thrown while attempting "
                       "to evaluate a LINQ query parameter expression."}]}]}


CS = '''
        [HttpGet("quizzofcourse/{courseId}")]
        public async Task<IActionResult> getQuizzForCourse([FromRoute] int courseId)
        {
            var identity = (ClaimsIdentity)User.Identity;
            if (identity.Claims.ToArray().Length != 0)
            {
                var parentModules = new string[] {
                    "Admin",
                    "Courses",
                };
                var subModules = new string[] {
                     "CourseManagement",
                };
                var levelOfPermissions = new PermissionsLevel[] { PermissionsLevel.Preview, PermissionsLevel.Super };
                if (!await _user.isUserPermitted(1, parentModules, subModules, levelOfPermissions)) { return null; }
            }
        }
        [HttpGet("quizzbyid/{quizzId}")]
        public async Task<IActionResult> other() { var parentModules = new string[] { "Other" }; }
'''


def test_triage_studyportal_259_is_all_squads_own_tests():
    tri = sr.triage(_rec(), pr_repos=sr.pr_repo_names(PRS), back_repos=BACKS)
    cats = {t["journey"]: t["category"] for t in tri}
    assert cats == {"member-short-course-lesson-no-quiz": sr.INVALID,
                    "member-expired-course-hides-test-silently": sr.INVALID,
                    "owner-checks-course-quiz-catalogue-for-short-course": sr.PRE}
    assert REQ in tri[0]["why"]


def test_rewrite_drops_invalid_and_pre_existing_keeps_unrun_steps():
    tri = sr.triage(_rec(), pr_repos=sr.pr_repo_names(PRS), back_repos=BACKS)
    new, dropped = sr.rewrite(SPEC["journeys"], tri)
    ids = {j["id"]: [s["id"] for s in j["steps"]] for j in new}
    assert ids["member-short-course-lesson-no-quiz"] == ["BR-1-lesson-units-load-for-short-course"]
    assert ids["member-expired-course-hides-test-silently"] == ["BR-3-expired-course-units-still-readable"]
    assert ids["owner-checks-course-quiz-catalogue-for-short-course"] == ["BR-1-owner-reads-course-units"]
    assert len(dropped) == 3
    assert SPEC["journeys"][0]["steps"][1]["id"] == "BR-1-quiz-list-empty-for-short-course-no-error"   # not mutated


def test_member_denied_on_a_route_the_changed_front_calls_is_walked_as_owner():
    rec = _rec()
    rec["rows"][0]["steps"][1]["called_by"] = ["Studyportal:src/app/core/services/course.service.ts"]
    tri = sr.triage(rec, pr_repos=sr.pr_repo_names(PRS), back_repos=BACKS)
    assert tri[0]["category"] == sr.ENV
    new, dropped = sr.rewrite(SPEC["journeys"], tri[:1])
    owner = [j for j in new if j["actor"] == "owner" and j["id"].endswith("-as-owner")]
    assert owner and owner[0]["steps"][0]["id"] == "BR-1-quiz-list-empty-for-short-course-no-error"
    assert dropped[0]["action"] == "walked_as_owner"


def test_back_end_changed_by_the_request_is_a_code_bug():
    tri = sr.triage(_rec(), pr_repos={"studyportal", "v1api"}, back_repos=BACKS)
    assert tri[2]["category"] == sr.CODE          # owner 500 on a changed back end → Squad fixes the PR
    assert tri[0]["category"] == sr.INVALID       # a member on an admin route is still Squad's own test


def test_ui_step_failure_is_code():
    rec = {"status": "failed", "spec": {"journeys": [{"id": "j", "actor": "owner", "steps": [
        {"id": "s", "kind": "ui", "path": "/course/1"}]}]},
        "rows": [{"ok": False, "actor": "owner", "journey": "j",
                  "steps": [{"id": "s", "ok": False, "detail": "control not found"}]}]}
    assert sr.triage(rec, pr_repos={"studyportal"}, back_repos=BACKS)[0]["category"] == sr.CODE


def test_service_prefixed_step_uses_the_service_repo():
    rec = {"status": "failed", "spec": {"journeys": [{"id": "j", "actor": "owner", "steps": [
        {"id": "s", "kind": "api", "method": "POST", "path": "/Account/sso/exchange"}]}]},
        "rows": [{"ok": False, "actor": "owner", "journey": "j", "steps": [
            {"id": "s", "ok": False, "detail": 'sso POST /Account/sso/exchange → HTTP 400: {"error": "invalid_code"}'}]}]}
    assert sr.parse_step(rec["rows"][0]["steps"][0]["detail"])["service"] == "sso"
    assert sr.triage(rec, pr_repos={"sso", "acmeapp"}, back_repos={"acmev1"})[0]["category"] == sr.CODE
    assert sr.triage(rec, pr_repos={"acmeapp"}, back_repos={"acmev1"})[0]["category"] == sr.PRE


def test_permission_read_from_the_code():
    assert sr.requirement_in(CS, "quizzofcourse") == REQ
    assert sr.literal_segments("/api/b2blibrary/quizzofcourse/502?x=1") == ["api", "b2blibrary", "quizzofcourse"]


def test_annotate_reads_requirement_and_callers(tmp_path):
    (tmp_path / "v1API" / "Controllers").mkdir(parents=True)
    (tmp_path / "v1API" / "Controllers" / "B2BCourseController.cs").write_text(CS)
    (tmp_path / "Panel" / "src").mkdir(parents=True)
    (tmp_path / "Panel" / "src" / "quiz.service.ts").write_text("this.http.get(base + '/quizzofcourse/' + id)")
    rec = _rec()
    for r in rec["rows"]:
        for s in r["steps"]:
            s.pop("requires", None)
    sr.annotate(str(tmp_path), rec)
    st = rec["rows"][0]["steps"][1]
    assert st["requires"] == REQ and st["called_by"] == ["Panel:src/quiz.service.ts"]
    tri = sr.triage(rec, pr_repos=sr.pr_repo_names(PRS), back_repos=BACKS)
    assert tri[0]["category"] == sr.INVALID       # called by the admin Panel, not by the PR's Studyportal


def test_cleanup_removes_the_copies(tmp_path):
    d = tmp_path / "run"
    (d / "x").mkdir(parents=True)
    sr.cleanup(str(d), {"status": "failed", "rows": []})
    assert not d.exists()


def test_pr_repo_first_in_the_clone_cap():
    rows = [(f"Example-Academy/{n}", "main", f"p{i}") for i, n in enumerate(
        ["Panel", "b2bmanagementpanel", "b2bService", "v1API", "example_courses", "businessapp", "Studyportal"])]
    assert sr.pr_first(rows, PRS)[0][0] == "Example-Academy/Studyportal"
    assert "Example-Academy/Studyportal" in [r[0] for r in sr.pr_first(rows, PRS)[:6]]


def _passed(journeys):
    rows = [{"ok": True, "actor": j["actor"], "journey": j["id"],
             "steps": [{"id": s["id"], "ok": True, "detail": "GET /x → HTTP 200"} for s in j["steps"]]}
            for j in journeys["journeys"]]
    return {"status": "passed", "rows": rows, "spec": journeys, "items": len(rows), "passed": len(rows)}


def test_loop_rewalks_with_the_repaired_journeys_and_records_what_it_did():
    calls = []

    async def run_for_spec(spec_id, verdict, gate, *, runner=None, journeys=None):
        calls.append(journeys)
        return _rec() if journeys is None else _passed(journeys)

    rec = asyncio.run(sr.run_with_repair(run_for_spec, "spec_x", {"prs": PRS}, {}, back_repos=BACKS))
    assert len(calls) == 2 and rec["status"] == "passed"
    assert rec["self_repair"]["rounds"] == 1 and len(rec["self_repair"]["dropped"]) == 3
    assert vd.summarize(rec["rows"])["passed"] == 3


def test_loop_code_bug_is_fixed_by_squad_then_rewalked():
    calls, fixes = [], []

    async def run_for_spec(spec_id, verdict, gate, *, runner=None, journeys=None):
        calls.append(journeys)
        return _rec() if journeys is None else _passed(journeys)

    async def repair(spec_id, tenant_id, prs, code, rec, backs):
        fixes.append([t["journey"] for t in code])
        return {"ok": True, "why": "pushed", "pr": PR, "sha": "abc123"}

    rec = asyncio.run(sr.run_with_repair(run_for_spec, "spec_x", {"prs": PRS}, {}, back_repos={"Studyportal"},
                                         repair=repair))
    assert fixes and rec["status"] == "passed"
    assert rec["self_repair"]["actions"][0]["ok"] is True
    assert any("abc123" in x for x in sr.notes(rec, "en"))


def test_loop_is_bounded_and_stops_when_the_fix_does_not_land():
    calls = []

    async def run_for_spec(spec_id, verdict, gate, *, runner=None, journeys=None):
        calls.append(journeys)
        return _rec()

    async def repair(*a, **k):
        return {"ok": False, "why": "scope_violation", "pr": PR}

    rec = asyncio.run(sr.run_with_repair(run_for_spec, "spec_x", {"prs": PRS}, {}, back_repos={"Studyportal"},
                                         repair=repair))
    # sq-journey-truth: the failed fix still lets Squad drop its OWN wrong steps (bounded by the 2 rounds); no 2nd repair
    assert len(calls) == 3 and rec["status"] == "failed"
    assert rec["self_repair"]["actions"][0]["why"] == "scope_violation" and len(rec["self_repair"]["actions"]) == 1


def test_loop_rounds_are_capped(monkeypatch):
    monkeypatch.setenv("SQ_JOURNEY_SELF_REPAIR_MAX", "1")
    calls = []

    async def run_for_spec(spec_id, verdict, gate, *, runner=None, journeys=None):
        calls.append(journeys)
        return _rec()

    async def repair(*a, **k):
        return {"ok": True, "why": "pushed", "pr": PR, "sha": "s"}

    asyncio.run(sr.run_with_repair(run_for_spec, "spec_x", {"prs": PRS}, {}, back_repos={"Studyportal"},
                                   repair=repair))
    assert len(calls) == 2


def test_notes_en_and_msa():
    rec = _passed({"journeys": SPEC["journeys"]})
    tri = sr.triage(_rec(), pr_repos=sr.pr_repo_names(PRS), back_repos=BACKS)
    rec["self_repair"] = {"rounds": 1, "actions": [], "dropped": sr.rewrite(SPEC["journeys"], tri)[1]}
    en, ar = sr.notes(rec, "en"), sr.notes(rec, "ar")
    assert "What Squad fixed itself" in en[0] and "`GET /api/b2blibrary/quizzofcourse/502`" in en[1]
    assert "fails the same way without this change" in en[-1] and len(en) == 4     # 501 + 502 member + owner 500
    assert "ما أصلحه Squad بنفسه" in ar[0] and "لم تُحتسب" in ar[-1] and "(member)" not in " ".join(ar)
    assert "What Squad fixed itself" in vd.section(rec, "en")


def test_code_repair_scope_and_commit(monkeypatch):
    class R:
        def __init__(self, out="", rc=0):
            self.stdout, self.returncode = out, rc
    state = {"head": "h1", "status": " M src/a.ts\n"}
    log = []

    def git(ws, *args, timeout=120):
        log.append(args)
        if args[:2] == ("rev-parse", "HEAD"):
            return R(state["head"])
        if args[0] == "status":
            return R(state["status"])
        if args[0] == "-c":
            state["head"] = "h2"
        return R()

    async def ensure(**kw):
        return True

    async def fixer(**kw):
        assert "quizzofcourse" in kw["fix_task"] and "src/a.ts" in kw["fix_task"]

    async def push(**kw):
        return True, ""

    tri = sr.triage(_rec(), pr_repos={"studyportal", "v1api"}, back_repos=BACKS)
    out = asyncio.run(sr.code_repair(
        "spec_x", "t", PRS, [tri[2]], _rec(), BACKS, bump=lambda s, p: True,
        gather_fn=lambda u: {"head": "h1", "branch": "b", "pr_state": "open", "pr_files": ["src/a.ts"]},
        fixer=fixer, git=git, push=push, ensure_ws=ensure, ws_path=lambda s, p: "/ws", get_project=lambda p: {}))
    assert out["ok"] and out["why"] == "pushed" and out["changed"] == ["src/a.ts"]
    state.update(head="h1", status="?? new.ts\n")
    out = asyncio.run(sr.code_repair(
        "spec_x", "t", PRS, [tri[2]], _rec(), BACKS, bump=lambda s, p: True,
        gather_fn=lambda u: {"head": "h1", "branch": "b", "pr_state": "open", "pr_files": ["src/a.ts"]},
        fixer=fixer, git=git, push=push, ensure_ws=ensure, ws_path=lambda s, p: "/ws", get_project=lambda p: {}))
    assert not out["ok"] and out["why"] == "scope_violation"
    out = asyncio.run(sr.code_repair("spec_x", "t", PRS, [tri[2]], _rec(), BACKS, bump=lambda s, p: False))
    assert out["why"] == "cap_reached"


# ── the draft text: no chores ────────────────────────────────────────────
_CHORES = ("ask Squad", "ask us", "build and test it", "turn on the build check", "turn the build check on",
           "CI also run", "review the", "see the ❌", "اطلب من Squad", "ابنِه", "فعّل فحص البناء", "راجع الصفوف",
           "اجعل CI", "شغّل فحص البناء", "ابنيه", "اطلب منا", "شوف صفوف")


def _holds():
    return [{"kind": "journey_failed", "detail": "4 of 4 user journeys failed — first: x"},
            {"kind": "unverified", "build": "toggle_off",
             "ci_presence": {"base": "main", "state": "not_on_base", "branches": ["master"], "workflows": 1}}]


def test_hold_lines_have_no_chores_en_ar():
    from v2.orchestration import pr_ready_gate as prg
    for lang in ("en", "ar"):
        txt = " ".join(prg.hold_lines(PR, _holds(), None, lang))
        assert not [c for c in _CHORES if c in txt], (lang, txt)
        assert "Squad" in txt
        assert "`main`" not in txt and "CI" not in txt   # CI that only runs on master is not the owner's problem
    en = " ".join(prg.sentences(PR, _holds()))
    assert not [c for c in _CHORES if c in en]
    assert "Squad already fixed what it could itself" in en
    lev = prg.owner_line_lev(PR, _holds())
    assert lev and not [c for c in _CHORES if c in lev]
    msa = " ".join(prg.sentences_msa(PR, _holds()))
    assert not [c for c in _CHORES if c in msa]


def test_auto_holds_keep_the_wait_line():
    from v2.orchestration import pr_ready_gate as prg
    txt = " ".join(prg.hold_lines(PR, [{"kind": "journey_running"}], None, "en"))
    assert "wait" in txt.lower()


def test_journey_not_run_text_has_no_chore():
    for lang in ("en", "ar"):
        sec = vd.section({"status": "not_run", "reason": "x"}, lang)
        assert "try it yourself" not in sec and "جرّبه بنفسك" not in sec


def test_body_write_drops_the_other_chore_sentences():
    from v2.orchestration import pr_ready_gate as prg
    body = ("**الملفات المعدّلة:** لم تُسجَّل إحصاءات الفرق — راجع تبويب «Files changed» في طلب الدمج للاطلاع على الفرق "
            "الدقيق.\n_لم يراجع أحد الصفحات المعدّلة بعد — افتحها بنفسك (على الحاسوب والهاتف) قبل الدمج._\n"
            "(الحالة `UNVERIFIED` — الحكم الآلي على معايير القبول غير مفعّل بعد؛ مُدرجة ليتحقّق منها المراجع):")
    out = prg.body_for_write(body, "ar")
    assert "افتحها بنفسك" not in out and "راجع تبويب" not in out and "ليتحقّق منها المراجع" not in out
    en = prg.body_for_write("_Nobody has looked at the changed pages yet — open them yourself (desktop and phone) "
                            "before merging._", "en")
    assert "yourself" not in en and "Squad could not take screenshots" in en


# ── build proof ──────────────────────────────────────────────────────────
def test_build_proof_runs_the_build_when_the_toggle_is_off():
    from v2 import build_proof as bp
    seen = []

    async def pf(**kw):
        seen.append(kw)
        return False, "preflight red"

    assert asyncio.run(bp.prove_at_finalize("spec_x", "proj_1", {"tenant_id": "t"}, "br", pf)) is True
    assert seen and seen[0]["branch"] == "br"


def test_build_proof_crash_records_setup_failure(monkeypatch):
    from v2 import build_proof as bp
    rec = []
    monkeypatch.setattr(bp, "_record", lambda s, p, v: rec.append(v))

    async def pf(**kw):
        raise RuntimeError("boom")

    assert asyncio.run(bp.prove_at_finalize("spec_x", "proj_1", {}, "br", pf)) is True and rec == ["setup_failure"]


@pytest.mark.parametrize("kind", ["journey_failed", "visual_regression", "unverified", "build_oom", "ci_red",
                                  "contract_mismatch", "needs_migration", "fix_unproven", "repair_failed"])
def test_every_squad_line_is_free_of_chores(kind):
    from v2.orchestration import hold_no_chores as nc
    for lang in ("en", "ar", "lev"):
        s = nc.squad_next(kind, lang)
        assert s and not [c for c in _CHORES if c in s]


def test_zip_scope_keeps_plan_repos_and_their_build_siblings(tmp_path):
    from v2.journey import zip_scope as zs
    for d in ("v1API", "Shared", "Studyportal", "businessapp", "Panel"):
        (tmp_path / d).mkdir()
    (tmp_path / ".sqj").mkdir()
    (tmp_path / "v1API" / "Api.csproj").write_text('<ProjectReference Include="../Shared/Shared.csproj" />')
    plan = {"back": {"dir": "v1API/MAS.APII"}, "front": {"dir": "Studyportal"}}
    assert zs.unused_top_dirs(str(tmp_path), plan) == frozenset({"businessapp", "Panel"})
    assert zs.unused_top_dirs(str(tmp_path), {}) == frozenset()


def test_assertion_mismatch_on_an_unchanged_back_end_is_pre_existing():
    # mainapp#7 (spec_95d8cf44): a mobile-app PR; the step's expectation on the unchanged v1API failed
    d = 'POST /v1/request-update → HTTP 200 but {"!$.message": "success"} (expected {"!$.message": ["success"]})'
    p = sr.parse_step(d)
    assert p["status"] == 200 and p["message"].startswith("but ")
    rec = {"status": "failed", "spec": {"journeys": [{"id": "j", "actor": "member", "steps": [
        {"id": "s", "kind": "api", "method": "POST", "path": "/v1/request-update"}]}]},
        "rows": [{"ok": False, "actor": "member", "journey": "j", "steps": [{"id": "s", "ok": False, "detail": d}]}]}
    assert sr.triage(rec, pr_repos={"mainapp"}, back_repos={"v1API"})[0]["category"] == sr.PRE
