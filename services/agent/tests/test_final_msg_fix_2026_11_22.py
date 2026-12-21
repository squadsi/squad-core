"""sq-final-msg-fix (owner 2026-11-22 11:21 UTC, furious): the final message of a TWO-repo request (spec_6683ad14,
Student Portal + Backend v1) reached Slack as
    «⚠️ Done — needs your review / • PR Studyportal#260 / What you need to do: build and test it before merging — details»
— one repo missing (its work was committed onto v1API main and never got a PR), English for a Levantine owner, and a
build chore although Squad builds every PR itself. Built from that case's records.
"""
import asyncio
import subprocess

import pytest

from v2 import base_branch_guard as bbg
from v2 import owner_final as of
from v2 import owner_minimal as om

SP = "https://github.com/Example-Academy/Studyportal/pull/260"

# milestones of session a0e441c2 as stored (step 1 + 5 failed, 2 + 3 committed onto v1API main, 4 opened #260)
ROWS = [
    {"project_id": "proj_27940e9afbc2", "status": "failed", "pr_url": "", "pr_branch": "", "commit_sha": "", "spec_seq": 1},
    {"project_id": "proj_27940e9afbc2", "status": "complete", "pr_url": "", "pr_branch": "main",
     "commit_sha": "519aa4d5e9fa6d2bfe2f5bd506215f3c59957a8e", "spec_seq": 2},
    {"project_id": "proj_27940e9afbc2", "status": "complete", "pr_url": "", "pr_branch": "main",
     "commit_sha": "afbfe4685a3f038a91a12f9c6e9ba7ff95ecfc00", "spec_seq": 3},
    {"project_id": "proj_7a66add3f9f1", "status": "complete", "pr_url": SP,
     "pr_branch": "squadcode/20261122-100523-short_course_progress_routing_i7sf", "commit_sha": "c439c7d3", "spec_seq": 4},
    {"project_id": "proj_11846cbbe002", "status": "failed", "pr_url": "", "pr_branch": "", "commit_sha": "", "spec_seq": 5},
]
PROJECTS = {"proj_27940e9afbc2": {"name": "Backend v1", "default_branch": "main"},
            "proj_7a66add3f9f1": {"name": "Student Portal", "default_branch": "main"},
            "proj_11846cbbe002": {"name": "B2B Customer Management Panel", "default_branch": "main"}}
GATE = {"prs": [{"url": SP, "ci": "none", "sandbox": "toggle_off", "verdict": "none", "project_id": "proj_7a66add3f9f1"}],
        "status": "unverified_no_ci", "lang": "en", "reasons": ["no_build_evidence"]}

# the owner's recent requests (shape of Alex's: Levantine prose, pasted endpoints / code / logs, system follow-ups)
ALEX = ["Request URL\n<https://v1.example-academy.test/v1/completeContentRequest|v1.example-academy.test/v1/x>\n\nreturned"
        " false\nfix it for the short courses",
        "<https://if.example-academy.test/course/4355/lesson/97549|if.example-academy.test/course/4355> لما المتدرب يفتح"
        " الدرس ما بيطلع التقدم ولا بيتسجل انو خلص، صلحها للدورات القصيرة",
        "تواصلت مع المستشار اريد تطوير مهارات التواصل في الشركة الرد كان عام كتير وما في دورات من المكتبة",
        "[Follow-up of request #1853 — same thread] The customer replied: ok",
        "بدي اعمل ميزة جديدة في ماستري ال b2b للادمنز هي للadvisor شو بتقترح نعمل بالضبط",
        "public class MAS_B2B_ASI_Reminders     {         public int Id { get; set; }",
        "fail: Program[0] Unhandled exception on POST /account/signin"]
ENGLISH_OWNER = ["Please fix the checkout page, the coupon is applied twice", "Add a CSV export to the sales report",
                 "The login button does nothing on mobile Safari"]


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    of._lang_cache.clear()
    of._kicked.clear()


# ── 1. every repo of the request is in the final ────────────────────────────
def test_repos_without_pr_finds_the_backend_work_that_never_got_a_pr():
    items = of.repos_without_pr("a0e441c2", [SP], rows=ROWS, projects=PROJECTS)
    assert len(items) == 1
    it = items[0]
    assert it["name"] == "Backend v1" and it["branch"] == "main" and it["on_base"] is True
    assert [s[:8] for s in it["shas"]] == ["519aa4d5", "afbfe468"]


def test_multi_repo_final_lists_the_pr_and_the_repo_without_one():
    items = of.repos_without_pr("a0e441c2", [SP], rows=ROWS, projects=PROJECTS)
    msg = om.final_message([SP], held=False, reason_kinds=[], lang="ar", dialect="levantine", no_pr=items)
    assert msg.splitlines() == ["⚠️ خلص بس بدّه مراجعة", f"• {SP}",
                                "• Backend v1: ما انفتح إلو PR — التعديلات انحطّت مباشرة على `main` (519aa4d, afbfe46)"]


def test_a_two_pr_request_lists_both_prs():
    two = [SP, "https://github.com/Example-Academy/v1API/pull/462"]
    msg = om.final_message(two, held=True, reason_kinds=["journey_failed"], lang="ar", dialect="levantine")
    assert all(f"• {u}" in msg.splitlines() for u in two)


# ── 2. the owner's language, not the language of a pasted request ──────────
def test_owner_language_is_their_own_prose():
    assert of.preferred(ALEX, "en") == "ar"            # a pasted English request from a Levantine owner
    assert of.preferred(ENGLISH_OWNER, "en") == "en"
    assert of.preferred(ENGLISH_OWNER, "ar") == "ar"   # an Arabic request is never switched
    assert of.preferred(["<https://x.y/z|x>", "public int Id { get; set; }"], "en") == "en"   # nothing to judge


def test_prose_drops_urls_code_logs_and_followups():
    assert of.prose("<https://a.b/c|a.b> صلحها") == "صلحها"
    assert of.prose("[Follow-up of request #1 — same thread] The customer replied") == ""
    assert of.prose("fail: Program[0] Unhandled exception") == ""


def test_final_of_a_pasted_english_request_is_levantine(monkeypatch):
    monkeypatch.setattr(of, "_owner_texts", lambda phone, tid: ALEX)
    monkeypatch.setattr(om, "held_state", lambda an, prs, rec=None: (True, ["unverified"]))
    from v2.orchestration import result_settle as rs
    monkeypatch.setattr(rs, "_dialect", lambda s: "levantine")
    sess = {"id": "a0e441c2", "phone": "905348707240", "tenant_id": "tenant_b83fc28346c2f74d"}
    spec = {"id": "spec_6683ad14", "session_id": "a0e441c2",
            "analysis": {"success_gate": dict(GATE), "sg_build:proj_7a66add3f9f1": {"verdict": "green"}}}
    monkeypatch.setattr(of, "repos_without_pr", lambda sid, prs: of.__dict__["_rwp"](sid, prs))
    of._rwp = lambda sid, prs: [{"name": "Backend v1", "branch": "main", "on_base": True,
                                 "shas": ["519aa4d5e9fa", "afbfe4685a3f"]}]
    msg = om.compose_final(spec, {"lang": "en"}, sess, prs=[SP])
    assert msg.splitlines() == ["⚠️ خلص بس بدّه مراجعة", f"• {SP}",
                                "• Backend v1: ما انفتح إلو PR — التعديلات انحطّت مباشرة على `main` (519aa4d, afbfe46)"]
    for banned in ("Done", "What you need to do", "build and test", "جرّب البناء قبل الدمج"):
        assert banned not in msg


def test_owner_lang_never_raises(monkeypatch):
    monkeypatch.setattr(of, "_owner_texts", lambda phone, tid: 1 / 0)
    assert of.owner_lang({"phone": "p", "tenant_id": "t"}, "en") == "en"


# ── 3. building is Squad's job: no build / test chore ever ─────────────────
@pytest.mark.parametrize("kinds", [["unverified"], ["build_oom"], ["redgreen_not_built"], ["unverified", "awaiting_ci"]])
def test_no_build_chore_in_the_action_line(kinds):
    assert om.action_line(kinds, "ar", "levantine") == ""
    assert om.action_line(kinds, "en") == ""


def test_other_reasons_keep_their_line():
    assert om.action_line(["unverified", "journey_failed"], "ar", "levantine") == "رحلة المستخدم فشلت — التفاصيل بالـPR"


def _an(verdict="", sandbox="toggle_off"):
    an = {"success_gate": {**GATE, "prs": [{**GATE["prs"][0], "sandbox": sandbox}]}}
    if verdict:
        an["sg_build:proj_7a66add3f9f1"] = {"verdict": verdict}
    return an


def test_build_status_reads_squads_own_build():
    assert of.build_status(_an("green"), [SP]) == ("green", "")
    assert of.build_status(_an("", "green"), [SP]) == ("green", "")
    assert of.build_status(_an("toggle_off"), [SP])[0] == "missing"
    assert of.build_status(_an("setup_failure"), [SP]) == ("impossible", "setup_failure")


def _compose(monkeypatch, an, started=False):
    monkeypatch.setattr(om, "held_state", lambda a, prs, rec=None: (True, ["unverified"]))
    monkeypatch.setattr(of, "repos_without_pr", lambda sid, prs: [])
    spec = {"id": "spec_x", "session_id": "s", "analysis": an}
    return om.compose_final(spec, {}, {"tenant_id": "t"}, prs=[SP], lang="ar", build_started=started)


def test_build_proof_ran_green_no_build_line(monkeypatch):
    from v2.orchestration import result_settle as rs
    monkeypatch.setattr(rs, "_dialect", lambda s: "levantine")
    assert _compose(monkeypatch, _an("green")).splitlines() == ["⚠️ خلص بس بدّه مراجعة", f"• {SP}"]


def test_no_build_yet_squad_builds_and_says_so(monkeypatch):
    from v2.orchestration import result_settle as rs
    monkeypatch.setattr(rs, "_dialect", lambda s: "levantine")
    msg = _compose(monkeypatch, _an("toggle_off"), started=True)
    assert msg.splitlines()[-1] == "🔨 عم جرّب أبنيه هلّق — إذا انبنى منيح بيطلع الـPR من المسودة لحالو"
    assert "شو لازم تعمل" not in msg


def test_build_impossible_is_one_honest_line_without_a_task(monkeypatch):
    from v2.orchestration import result_settle as rs
    monkeypatch.setattr(rs, "_dialect", lambda s: "levantine")
    msg = _compose(monkeypatch, _an("oom"))
    assert msg.splitlines()[-1] == "⚠️ ما قدرت أبنيه عندي (ذاكرة سيرفر البناء ما كفّت) — ما في شي مطلوب منك، التفاصيل بالـPR"
    assert "شو لازم تعمل" not in msg


def test_send_final_starts_squads_build_when_none_ran(monkeypatch):
    started = []
    monkeypatch.setattr(of, "kick_build_proof", lambda sid, tid="": started.append(sid) or True)
    monkeypatch.setattr(om, "held_state", lambda a, prs, rec=None: (True, ["unverified"]))
    monkeypatch.setattr(of, "repos_without_pr", lambda sid, prs: [])
    monkeypatch.setattr(om, "divert", lambda *a, **k: True)
    from v2.orchestration import result_settle as rs
    monkeypatch.setattr(rs, "_dialect", lambda s: "levantine")
    spec = {"id": "spec_x", "session_id": "s", "analysis": _an("toggle_off")}
    sent = []

    async def send(m):
        sent.append(m)
    asyncio.run(om.send_final(spec_id="spec_x", rec={"lang": "ar"}, session={"tenant_id": "t"}, send=send,
                              prs=[SP], get_spec=lambda sid: spec, update_spec=lambda *a, **k: None))
    assert started == ["spec_x"] and sent[0].splitlines()[-1].startswith("🔨")


# ── 4. Squad never commits onto / pushes a base branch ──────────────────────
@pytest.mark.parametrize("branch,base", [("main", True), ("master", True), ("develop", True), ("newversion", False),
                                         ("squadcode/20261122-x", False), ("", False)])
def test_is_base(branch, base):
    assert bbg.is_base(branch) is base


def test_project_default_and_remote_head_are_bases():
    assert bbg.is_base("newversion", default_branch="newversion")
    assert bbg.is_base("live", remote_head="live")
    assert not bbg.is_base("squadcode/x", default_branch="squadcode/x")


def test_reused_checkout_on_main_gets_the_work_branch():
    assert bbg.work_branch("main", "squadcode/20261122-095004-short_course_x") == "squadcode/20261122-095004-short_course_x"
    assert bbg.work_branch("squadcode/a", "squadcode/b") == "squadcode/a"     # the spec's own branch is kept
    assert bbg.work_branch("HEAD", "squadcode/b") == "squadcode/b"


def test_push_to_main_is_refused_and_never_runs():
    from job_queue import push_lock
    ran = []

    def run(cmd, **k):
        ran.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=b"origin/main\n", stderr=b"")
    r = asyncio.run(push_lock.push_branch(run, ws_path="/tmp", branch="main", repo_full="Example-Academy/v1API",
                                          env={}))
    assert r.returncode == 1 and b"never pushes to the base branch" in r.stderr
    assert not any("push" in c for c in ran)


def test_push_of_a_work_branch_goes(monkeypatch):
    from job_queue import push_lock
    ran = []

    def run(cmd, **k):
        ran.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=b"origin/main\n", stderr=b"")
    r = asyncio.run(push_lock.push_branch(run, ws_path="/tmp", branch="squadcode/x", repo_full="o/r", env={}))
    assert r.returncode == 0 and ["git", "push", "origin", "squadcode/x"] in ran


def test_push_to_the_remote_default_is_refused_even_with_another_name():
    from job_queue import push_lock

    def run(cmd, **k):
        return subprocess.CompletedProcess(cmd, 0, stdout=b"origin/live\n", stderr=b"")
    assert asyncio.run(push_lock.push_branch(run, ws_path="/tmp", branch="live", repo_full="o/r",
                                             env={})).returncode == 1


def test_reuse_branch_checks_out_the_work_branch_at_head():
    calls = []

    def git(argv):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="origin/main\n", stderr="")
    proj = {"default_branch": "main", "tenant_id": "t"}
    assert bbg.reuse_branch("main", "squadcode/x", proj, git) == "squadcode/x"
    assert ["git", "checkout", "-B", "squadcode/x"] in calls
    calls.clear()
    assert bbg.reuse_branch("squadcode/a", "squadcode/x", proj, git) == "squadcode/a"
    assert not any("checkout" in c for c in calls)


def test_runner_push_to_main_is_a_failed_result():
    r = bbg.refused_result("main", {"default_branch": "main"}, "Example-Academy/v1API", "main")
    assert r is not None and r.ok is False and "never pushes to the base branch" in r.stderr
    assert bbg.refused_result("squadcode/x", {"default_branch": "main"}, "o/r", "main") is None

