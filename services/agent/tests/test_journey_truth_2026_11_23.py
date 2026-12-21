"""sq-journey-truth (owner 2026-11-23 10:41): «⚠️ تحديث: رحلة المستخدم فشلت — التفاصيل بالـPR (acmev1#154،
sso#61)» — "no task ever comes out complete". spec_a52cb12c: the only ❌ was Squad's own step (expected 401 «Invalid
token» while sso#61's one changed line deliberately returns 400 «email and code are required»); the code repair picked
the OTHER PR; Squad's sandbox build of sso is ALWAYS red (SSO.csproj needs ../AcmeAPI) although the journey's full
stack built and ran sso at the PR head. Measured 11-21…11-23: 1 of 15 requests ended ✅."""
from __future__ import annotations

import asyncio

import pytest

from v2 import build_proof as bp
from v2.journey import self_repair as sr
from v2.orchestration import final_no_wait as fnw

PR_V1 = "https://github.com/Acme/acmev1/pull/154"
PR_SSO = "https://github.com/Acme/sso/pull/61"
PRS = [{"url": PR_V1, "project_id": "proj_60bcd6ca3d9f"}, {"url": PR_SSO, "project_id": "proj_57fcfe040580"}]
SSO_ADDED = ('                return BadRequest(new { code = "VALIDATION_ERROR", '
             'message = "email and code are required" });')

SPEC = {"journeys": [
    {"id": "member-2fa-request-code", "actor": "member", "title": "t1", "steps": [
        {"id": "BR-1-issue-otp-on-login", "app": "sso", "kind": "api", "method": "POST", "auth": False,
         "path": "/Account/new-authenticate", "body": {"academyId": 7, "loginName": "member@squad.local"},
         "expect": {"status": [200]}}]},
    {"id": "member-2fa-refuse-invalid-session", "actor": "member", "title": "t2", "steps": [
        {"id": "BR-3-refuse-invalid-token-no-session", "app": "sso", "kind": "api", "method": "POST", "auth": False,
         "path": "/Account/twofactor", "body": {"refreshToken": "invalid-token-for-test"},
         "expect": {"status": [401], "$.message": ["Invalid token"]}}]},
    {"id": "member-2fa-malformed-request", "actor": "member", "title": "t3", "steps": [
        {"id": "malformed-login-empty-login-name", "app": "sso", "kind": "api", "method": "POST", "auth": False,
         "path": "/Account/new-authenticate", "body": {"academyId": 7, "loginName": ""},
         "expect": {"status": [400]}}]}]}


def _rec():
    return {"status": "failed", "spec": SPEC, "rows": [
        {"ok": True, "actor": "member", "journey": "member-2fa-request-code", "steps": [
            {"id": "BR-1-issue-otp-on-login", "ok": True, "detail": "sso POST /Account/new-authenticate → HTTP 200"}]},
        {"ok": False, "actor": "member", "journey": "member-2fa-refuse-invalid-session", "steps": [
            {"id": "BR-3-refuse-invalid-token-no-session", "ok": False,
             "detail": "sso POST /Account/twofactor → HTTP 400: VALIDATION_ERROR",
             "errors": [{"rule": "VALIDATION_ERROR", "field": "", "message": "email and code are required"}]}]},
        {"ok": True, "actor": "member", "journey": "member-2fa-malformed-request", "steps": [
            {"id": "malformed-login-empty-login-name", "ok": True,
             "detail": "sso POST /Account/new-authenticate → HTTP 400"}]}]}


def _run(c):
    return asyncio.run(c)


def test_a52cb12c_step_contradicting_the_change_is_stale_not_a_code_bug():
    tri = sr.triage(_rec(), pr_repos={"acmev1", "sso"}, back_repos={"acmev1"},
                    added={"sso": SSO_ADDED, "acmev1": "public int? userId { get; set; }"}, truth=True)
    assert len(tri) == 1 and tri[0]["category"] == sr.STALE
    assert tri[0]["answer"] in ("email and code are required", "VALIDATION_ERROR")
    new, dropped = sr.rewrite(SPEC["journeys"], tri)
    assert [j["id"] for j in new] == ["member-2fa-request-code", "member-2fa-malformed-request"]
    assert dropped[0]["action"] == "dropped"


def test_flag_off_is_the_previous_code_bug():
    tri = sr.triage(_rec(), pr_repos={"acmev1", "sso"}, back_repos={"acmev1"},
                    added={"sso": SSO_ADDED}, truth=False)
    assert tri[0]["category"] == sr.CODE


def test_literal_in_another_repo_does_not_count():
    """The answer's words must be written by the PR of the repo that SERVED the call."""
    tri = sr.triage(_rec(), pr_repos={"acmev1", "sso"}, back_repos={"acmev1"},
                    added={"acmev1": SSO_ADDED, "sso": "unrelated"}, truth=True)
    assert tri[0]["category"] == sr.CODE


def test_unquoted_or_short_text_is_not_enough():
    assert sr.written_by_change(["email and code are required"], "// email and code are required") == ""
    assert sr.written_by_change(["VALIDATION_ERROR"], 'code = "VALIDATION_ERROR"') == "VALIDATION_ERROR"
    assert sr.answer_literals({}, {"message": "Bad"}) == []


def test_guessed_field_is_walked_again_on_its_status():
    rec = {"status": "failed", "spec": {"journeys": [{"id": "j", "actor": "member", "steps": [
        {"id": "s", "app": "sso", "kind": "api", "method": "POST", "path": "/Account/refresh-token-by-token/7/7",
         "expect": {"status": [401], "$.error": ["not_authorized"]}}]}]},
        "rows": [{"ok": False, "actor": "member", "journey": "j", "steps": [{"id": "s", "ok": False, "detail":
                  'sso POST /Account/refresh-token-by-token/7/7 → HTTP 401 but {"$.error": null} '
                  '(expected {"$.error": ["not_authorized"]})'}]}]}
    tri = sr.triage(rec, pr_repos={"sso"}, back_repos=set(), added={"sso": ""}, truth=True)
    assert tri[0]["category"] == sr.GUESSED and tri[0]["fields"] == ["$.error"]
    new, dropped = sr.rewrite(rec["spec"]["journeys"], tri)
    assert new[0]["steps"][0]["expect"] == {"status": [401]} and dropped[0]["action"] == "re_expected"


def test_a_wrong_field_value_is_not_a_guess():
    p = sr.parse_step('GET /x → HTTP 200 but {"$.file_name": "a.xlsx"} (expected {"$.file_name": ["b"]})')
    assert sr.absent_fields(p) == []


def test_code_repair_targets_the_pr_that_served_the_call():
    fail = [{"kind": "api", "service": "sso"}]
    assert sr.target_pr(PRS, fail, {"acmev1"}) == PR_SSO


def test_loop_drops_the_stale_step_and_rewalks_green():
    calls = []

    async def run_for_spec(spec_id, verdict, gate_rec, runner=None, journeys=None):
        calls.append(journeys)
        if journeys is None:
            return _rec()
        return {"status": "passed", "rows": [{"ok": True}, {"ok": True}], "spec": journeys}

    async def repair(*a, **k):
        raise AssertionError("never 'fix' correct code to match Squad's stale step")
    rec = _run(sr.run_with_repair(run_for_spec, "spec_a52", {"prs": PRS}, {}, back_repos={"acmev1"},
                                  repair=repair, added_fn=lambda prs: {"sso": SSO_ADDED}))
    assert rec["status"] == "passed" and len(calls) == 2
    assert [j["id"] for j in calls[1]["journeys"]] == ["member-2fa-request-code", "member-2fa-malformed-request"]
    assert rec["self_repair"]["dropped"][0]["category"] == sr.STALE
    notes = "\n".join(sr.notes(rec, "ar"))
    assert "الرد القديم" in notes


def test_added_lines_reader():
    files = [{"patch": "@@ -1 +1 @@\n-old\n+" + SSO_ADDED}]
    out = sr.pr_added_lines([{"url": PR_SSO}], http_get=lambda u, h: files, token_for=lambda r: "t")
    assert "email and code are required" in out["sso"] and "old" not in out["sso"]
    assert sr.pr_added_lines([{"url": PR_SSO}], http_get=lambda u, h: files, token_for=lambda r: "") == {}


# ── build: the full stack built the sibling-dependent repo ────────────────
AN = {"journey": {"status": "failed", "layout": {"matched": [
    {"to": "acmev1", "path": "..\\AcmeAPI\\ACA.Data\\Data.csproj", "repo": "sso"}]},
    "built": [{"repo": "Acme/acmev1", "sha": "f5909c370ae0d9d94a631b5a0b5f2599b0d07fb4", "parts": ["back"]},
              {"repo": "Acme/sso", "sha": "511837cdb64f0fab70d6bd35666d2dccf3054ea7", "parts": ["service"]}]},
      "success_gate": {"prs": [{"url": PR_V1, "project_id": "proj_60bcd6ca3d9f", "head": "f5909c370ae0d9d94a"},
                               {"url": PR_SSO, "project_id": "proj_57fcfe040580", "head": "511837cdb64f0fab"}]},
      "sg_build:proj_57fcfe040580": {"verdict": "red"}, "sg_build:proj_60bcd6ca3d9f": {"verdict": "green"}}


def test_stack_built_only_for_sibling_repo_at_head():
    assert bp.stack_built(AN, PR_SSO, "511837cdb64f0fab")
    assert not bp.stack_built(AN, PR_SSO, "deadbeefdeadbeef")      # another head
    assert not bp.stack_built(AN, PR_V1, "f5909c370ae0d9d94a")      # acmev1 needs no sibling: its own build
    assert not bp.stack_built({**AN, "journey": {**AN["journey"], "status": "not_run"}}, PR_SSO, "511837cdb64f0fab")


def test_adopt_records_green_full_stack():
    store = {"spec_x": {"tenant_id": "t", "analysis": dict(AN)}}
    upd = []

    def update_spec(sid, analysis=None, **k):
        upd.append(analysis)
        store[sid]["analysis"].update(analysis)
    out = bp.adopt_stack_build("spec_x", get_spec=store.get, update_spec=update_spec)
    assert out == ["proj_57fcfe040580"]
    rec = store["spec_x"]["analysis"]["sg_build:proj_57fcfe040580"]
    assert rec["verdict"] == "green" and rec["src"] == "full_stack" and rec["was"] == "red"


# ── the follow-up: an honest verdict, never «details on the PR» ──────────
@pytest.mark.parametrize("lang,dialect", [("ar", ""), ("ar", "msa"), ("en", "")])
def test_followup_verdict_has_no_pr_chore(lang, dialect):
    line = fnw.followup_line(True, ["journey_failed"], [PR_V1, PR_SSO], lang, dialect, verdict=True, tried=True)
    assert "acmev1#154" in line and "sso#61" in line and "\n" not in line
    for bad in ("بالـPR", "في طلب الدمج", "details on the PR", "on the PR"):
        assert bad not in line


def test_followup_verdict_off_is_the_previous_line():
    line = fnw.followup_line(True, ["journey_failed"], [PR_SSO], "ar", "", verdict=False)
    assert line == "⚠️ تحديث: رحلة المستخدم فشلت — التفاصيل بالـPR (sso#61)"


def test_after_journey_regates_quietly_only_when_adopted(monkeypatch):
    calls = []

    async def regate(spec_id, **kw):
        calls.append(kw)
    monkeypatch.setattr("v2.orchestration.success_gate.regate_spec_by_id", regate)
    monkeypatch.setattr(bp, "adopt_stack_build", lambda sid: ["proj_57fcfe040580"])
    assert _run(bp.after_journey("spec_x")) == ["proj_57fcfe040580"] and calls == [{"quiet": True}]
    monkeypatch.setattr(bp, "adopt_stack_build", lambda sid: [])
    assert _run(bp.after_journey("spec_x")) == [] and len(calls) == 1


def test_unrepairable_code_row_keeps_the_drops_of_squads_own_steps():
    """spec_a52cb12c re-run 11:49: a 500 row (repair: PR merged) threw away the stale-step drops of the same round."""
    rec = _rec()
    rec["spec"] = {"journeys": SPEC["journeys"] + [{"id": "resend", "actor": "visitor", "title": "t4", "steps": [
        {"id": "r1", "app": "sso", "kind": "api", "method": "GET", "path": "/Account/resend-code/12",
         "expect": {"status": [200]}}]}]}
    rec["rows"].append({"ok": False, "actor": "visitor", "journey": "resend", "steps": [
        {"id": "r1", "ok": False, "detail": "sso GET /Account/resend-code/12 → HTTP 500"}]})
    calls, repairs = [], []

    async def run_for_spec(spec_id, verdict, gate_rec, runner=None, journeys=None):
        calls.append(journeys)
        if journeys is None:
            return rec
        return {"status": "failed", "spec": journeys, "rows": [
            {"ok": True, "journey": "member-2fa-request-code", "actor": "member", "steps": []},
            {"ok": True, "journey": "member-2fa-malformed-request", "actor": "member", "steps": []},
            {"ok": False, "actor": "visitor", "journey": "resend", "steps": [
                {"id": "r1", "ok": False, "detail": "sso GET /Account/resend-code/12 → HTTP 500"}]}]}

    async def repair(*a, **k):
        repairs.append(1)
        return {"ok": False, "why": "pr_not_repairable", "pr": PR_SSO}
    out = _run(sr.run_with_repair(run_for_spec, "spec_a52", {"prs": PRS}, {}, back_repos={"acmev1"},
                                  repair=repair, added_fn=lambda prs: {"sso": SSO_ADDED}))
    assert len(calls) == 2 and len(repairs) == 1
    assert "member-2fa-refuse-invalid-session" not in [j["id"] for j in calls[1]["journeys"]]
    assert out["self_repair"]["dropped"][0]["category"] == sr.STALE and out["status"] == "failed"
