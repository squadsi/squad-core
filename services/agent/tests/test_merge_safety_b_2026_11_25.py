"""sq-merge-safety lane B (owner 2026-11-25, spec_79a55c5f7c6e454f → acmeapp#153 / acmev1#156): no
«✅ … جاهز للدمج» while the fix still fails its reproduction / the journeys could not run / a migration is missing; the
merge-guard warning stays in the request's thread in plain words, once; one merged line per PR per thread; one
«continued on the same request» post; a held card still leaves ONE honest line. Synthetic data modelled on the live
records (an.json / all.json of the review), no DB, no network."""
from __future__ import annotations

import asyncio
import copy
import sys
import time
import types

import pytest

from v2.orchestration import final_no_wait as fnw
from v2.orchestration import final_ready as fr
from v2.orchestration import pr_ready_gate as prg
from v2.orchestration import success_gate as sg

APP = "https://github.com/Acme/acmeapp/pull/153"
V1 = "https://github.com/Acme/acmev1/pull/156"
P_APP, P_V1 = "proj_9bc6d575eefd", "proj_60bcd6ca3d9f"

# the live analysis at 04:03:32 (spec_79a55c5f7c6e454f), trimmed to what the ready decision reads
LIVE_AN = {
    "success_gate": {
        "prs": [{"ci": "none", "url": APP, "head": "20981e8a0aa9", "passed": [], "sandbox": "tests_unavailable",
                 "verdict": "green", "project_id": P_APP,
                 "ci_presence": {"base": "review", "state": "not_on_base", "branches": ["main", "master", "develop"],
                                 "workflows": 1}},
                {"ci": "none", "url": V1, "head": "1e2a21e66166", "passed": [], "sandbox": "green", "verdict": "green",
                 "project_id": P_V1,
                 "ci_presence": {"base": "newversion", "state": "not_on_base",
                                 "branches": ["main", "master", "develop"], "workflows": 1}}],
        "lang": "ar", "mode": "on", "phone": "user_5a446d973911b80c", "status": "verified_done", "channel": "slack",
        "chat_id": "D0B2XF1HEKC", "failing": [], "reasons": [], "positive": True},
    "journey": {"at": "2026-11-25T03:54:48.470182+00:00", "rows": [], "status": "not_run",
                "reason": "the local copy could not be started (back_build): dotnet build failed (ACA.API/acme.csproj)",
                "spec": {"source": "llm", "journeys": [{"id": "owner-coupons-setup", "actor": "owner", "steps": [
                    {"id": "BR-6-coupon-list-after-create", "kind": "api", "path": "/v1/funnel-coupons",
                     "method": "GET", "expect": {"status": [200]}}]}]}},
    "reproduce_verify": {"action": "repair",
                         "detail": "red->red: symptom STILL reproduces after the change — fix did not work",
                         "verdict": "inconclusive",
                         "test_path": "src/app/views/public/funnel-runner/checkout-pane/checkout-pane.component.spec.ts",
                         "new_passed": False, "old_passed": False},
    "sg_blocker:journey_failed:spec": None,
    "sg_blocker:visual_regression:spec": None,
    "sg_build:proj_60bcd6ca3d9f": {"tests": "green", "verdict": "green"},
    "sg_build:proj_9bc6d575eefd": {"tests": "unavailable", "verdict": "tests_unavailable"},
    "final_nowait": {"prs": [APP, V1], "lang": "ar", "final_at": 1795578399.76, "held_at_send": True,
                     "finalize_done_at": 1795578876.05,
                     "builds": {P_V1: {"state": "done", "tries": 1, "verdict": "green"},
                                P_APP: {"state": "done", "tries": 1, "verdict": "tests_unavailable"}},
                     "ready_wait": {"at": 1795578399.57, "prs": [APP, V1], "lang": "ar", "dialect": "levantine"}},
}


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    monkeypatch.delitem(sys.modules, "v2.migration_deploy", raising=False)


def _an(**over):
    an = copy.deepcopy(LIVE_AN)
    an.update(over)
    return an


def _kinds(an, url, pid):
    return [r["kind"] for r in prg.reasons(an, pr_url=url, project_id=pid)]


def _fetch_open():
    async def f(_u):
        return {"state": "none", "pr_state": "open", "merged": False}
    return f


def _followup(an, monkeypatch, *, pending=False):
    sent: list = []
    saved: dict = {}

    async def fake_send(rec, msg, send_fn, **_k):
        sent.append(msg)
    monkeypatch.setattr(sg, "_send", fake_send)
    spec = {"analysis": an}
    st = dict(an["final_nowait"])
    st[fr.KEY] = {**st[fr.KEY], "at": time.time() - 60}     # the wait started a minute ago (replayed now)
    res = asyncio.run(fr.followup("spec_79a55c5f7c6e454f", spec, st, time.time(), pending=pending, send=None,
                                  session={}, get_spec=lambda _s: spec,
                                  update_spec=lambda sid, analysis: saved.update(analysis), fetch=_fetch_open()))
    return res, sent, saved


# ── defect 3: the live replay — no ready line, the honest held line instead ─────────────────────────────
def test_live_case_both_prs_hold_on_fix_red_and_journey_not_run():
    an = _an()
    for url, pid in ((APP, P_APP), (V1, P_V1)):
        d = prg.decide(an, pr_url=url, project_id=pid)
        assert d["ready"] is False
        ks = [r["kind"] for r in d["reasons"]]
        assert prg.FIX_RED in ks and prg.JOURNEY_NOT_RUN in ks


def test_live_replay_sends_no_ready_line_but_one_honest_held_line(monkeypatch):
    res, sent, saved = _followup(_an(), monkeypatch)
    assert res == "sent" and len(sent) == 1
    assert "جاهز للدمج" not in sent[0] and "✅" not in sent[0]
    assert sent[0] == "⚠️ تحديث: المشكلة لسّا بتصير بعد التعديل (acmeapp#153، acmev1#156)"
    assert saved["final_nowait"][fr.KEY]["done"] == "held"


def test_needs_migration_blocker_holds_its_own_pr_even_on_a_positive_gate():
    an = _an(reproduce_verify=None, journey={"status": "passed", "rows": []})
    an["sg_blocker:needs_migration:" + P_V1] = {"kind": "needs_migration", "ref": P_V1,
                                                "detail": "ACA_FUN_CheckoutSession: vatMinor, vatRatePercent, vatInclusive"}
    assert "needs_migration" in _kinds(an, V1, P_V1)
    assert prg.decide(an, pr_url=APP, project_id=P_APP)["ready"] is True      # another repo's blocker


def test_journey_failed_record_holds_without_a_blocker_row():
    an = _an(reproduce_verify=None, journey={"status": "failed", "reason": "the checkout row failed", "rows": []})
    assert "journey_failed" in _kinds(an, APP, P_APP)


def test_journey_not_run_without_planned_journeys_is_no_hold():
    an = _an(reproduce_verify=None, journey={"status": "not_run", "reason": "journey check off", "rows": []})
    assert prg.decide(an, pr_url=APP, project_id=P_APP)["ready"] is True


def test_fix_unproven_green_green_stays_info_only_for_the_draft():
    an = _an(journey={"status": "passed", "rows": []},
             reproduce_verify={"action": "repair", "detail": "green->green: repro never reproduced the bug — fix "
                                                              "unproven against the symptom",
                               "old_passed": True, "new_passed": True})
    assert prg.decide(an, pr_url=V1, project_id=P_V1)["ready"] is True
    assert "fix_unproven" in prg.info_kinds(an, pr_url=V1, project_id=P_V1)


def test_infra_red_red_is_not_fix_red():
    assert not prg.fix_red({"action": "skip", "detail": "red->red infra: harness could not run this stack"})
    assert not prg.fix_red({"action": "repair", "detail": "red->red infra: harness …", "new_passed": False})
    assert prg.fix_red({"action": "repair", "detail": "green->red: fix broke/regressed", "new_passed": False})


def test_running_journey_holds_the_ready_claim_but_not_the_draft(monkeypatch):
    from datetime import datetime, timezone
    an = _an(reproduce_verify=None, journey={"status": "running", "at": datetime.now(timezone.utc).isoformat()})
    assert prg.decide(an, pr_url=V1, project_id=P_V1)["ready"] is True             # hold-info-only kept
    r = asyncio.run(fr.readiness(an, [APP, V1], fetch=_fetch_open()))
    assert r["held"] == [APP, V1] and r["kinds"] == ["journey_running"]
    res, sent, _ = _followup(an, monkeypatch, pending=False)
    assert res == "pending" and sent == []


def test_new_kind_templates_in_every_dialect():
    for lang, d, want in (("en", "", "the reported problem still happens after the change"),
                          ("ar", "levantine", "المشكلة لسّا بتصير بعد التعديل"),
                          ("ar", "msa", "ما زالت المشكلة تحدث بعد التعديل")):
        assert want in fnw.verdict_line(["journey_not_run", "fix_red"], "x#1", lang, d, tried=True)
        assert fnw.status_line(["fix_red"], lang, d)
        assert fnw.status_line(["journey_not_run"], lang, d) != fnw.table(lang, d)["status"]["other"]
    assert "تشغيل" in fnw.verdict_line(["journey_not_run"], "x#1", "ar", "msa")
    for k in (prg.FIX_RED, prg.JOURNEY_NOT_RUN):
        assert k in prg._WHAT and k in prg._WHAT_MSA and k in prg._WHAT_LEV and k in prg._NEXT_LEV
        assert prg.owner_line_lev(V1, [{"kind": k}])


# ── the database line (lane A interface) is appended once ───────────────────────────────────────────────
def _fake_lane_a(monkeypatch, line="🗄️ لازم ينضاف تغيير على قاعدة البيانات بالسيرفر قبل ما تدمج acmev1#156"):
    mod = types.ModuleType("v2.migration_deploy")
    calls = []

    def owner_db_line(an, prs, lang="en", dialect=""):
        calls.append((tuple(prs), lang, dialect))
        return line if V1 in prs else ""
    mod.owner_db_line = owner_db_line
    monkeypatch.setitem(sys.modules, "v2.migration_deploy", mod)
    import v2
    monkeypatch.setattr(v2, "migration_deploy", mod, raising=False)
    return line, calls


def test_db_line_appended_to_the_held_line_once(monkeypatch):
    line, calls = _fake_lane_a(monkeypatch)
    res, sent, saved = _followup(_an(), monkeypatch)
    assert sent[0].endswith("\n" + line) and sent[0].count(line) == 1
    assert calls and calls[0][1:] == ("ar", "levantine")
    from v2 import owner_db_note as odn
    an = _an(**{odn.KEY: saved[odn.KEY]})
    assert odn.append("x", spec_id="s", an=an, prs=[V1], lang="ar", update_spec=lambda *a, **k: None) == "x"


def test_db_line_absent_module_or_error_never_breaks(monkeypatch):
    from v2 import owner_db_note as odn
    assert odn.append("x", spec_id="", an={}, prs=[V1], lang="ar") == "x"
    mod = types.ModuleType("v2.migration_deploy")

    def boom(*a, **k):
        raise RuntimeError("x")
    mod.owner_db_line = boom
    monkeypatch.setitem(sys.modules, "v2.migration_deploy", mod)
    import v2
    monkeypatch.setattr(v2, "migration_deploy", mod, raising=False)
    assert odn.append("x", spec_id="", an={}, prs=[V1], lang="ar") == "x"


# ── defect 4: the merge-guard warning — the request's thread, plain words, once ─────────────────────────
ORDER = {"verdict": "", "spec_id": "spec_79a55c5f7c6e454f", "red": [],
         "order": [{"prod": "acmev1#156", "cons": "acmeapp#153", "endpoint": "GET /v1/funnel-coupons"}]}


def test_merge_guard_arabic_has_no_jargon_and_no_raw_call():
    from v2.contracts import merge_guard as mg
    for d in ("levantine", "msa"):
        t = mg.render(ORDER, "acmeapp#153", "ar", technical=True, dialect=d)
        assert "merge" not in t and "endpoint" not in t and "GET " not in t and "/v1/" not in t
        assert "acmev1#156" in t and t.startswith("⚠️")
    assert "دمج" in mg.render(ORDER, "acmeapp#153", "ar", technical=True, dialect="levantine")
    pr = mg.render(ORDER, "acmeapp#153", "ar", technical=True, on_pr=True)
    assert "`GET /v1/funnel-coupons`" in pr and "merge" not in pr
    line = mg.owner_line(ORDER, "ar", "levantine")
    assert line == "⚠️ acmeapp#153 اندمج قبل acmev1#156 يلّي بيعتمد عليه — الجزء الجديد ممكن ما يشتغل لحتى يندمج acmev1#156 كمان"


# ── defects 4 + 5: two sessions (same-PR follow-up + its parent) in ONE thread → ONE line, warning folded in ──
def _two_sessions_env(monkeypatch):
    from v2 import merged_final_state as mfs
    from v2.contracts import merge_guard as mg
    root = "1795546987.410539"
    sess = {sid: {"id": sid, "phone": "user_5a446d973911b80c", "channel": "slack", "chat_id": "D0B2XF1HEKC",
                  "tenant_id": "t1", "thread_ts": root, "data": {"anchor": {"channel": "slack", "chat_id": "D0B2XF1HEKC",
                                                                             "root": root, "msg_id": root}}}
            for sid in ("sess_parent_1902", "sess_followup_1903")}
    posts, dms = [], []
    monkeypatch.setattr(mfs, "sessions_for_pr", lambda u, b: sorted(sess))
    monkeypatch.setattr(mfs, "session_pr_urls", lambda sid: [APP, V1])
    monkeypatch.setattr(mfs, "claim", lambda sid, key, url, rec, prs: ("wait", sess[sid]))
    monkeypatch.setattr(mfs, "minimal_on", lambda s: True)

    async def _stacked(payload, url):
        return {"url": url}
    monkeypatch.setattr(mfs, "_stacked", _stacked)
    monkeypatch.setattr(mg, "note_revert", lambda p: False)

    async def post(session, text):
        posts.append((session["id"], text))

    async def react(session, status):
        return True
    monkeypatch.setattr(mfs, "_post", post)
    monkeypatch.setattr(mfs, "_react", react)
    from v2 import owner_minimal as om
    monkeypatch.setattr(om, "lang_dialect", lambda s, lang="": ("ar", "levantine"))

    async def divert_session(s, text, where):
        return True
    monkeypatch.setattr(om, "divert_session", divert_session)
    # both sessions carry the merge order (each would alert by itself)
    monkeypatch.setattr(mg, "plan", lambda s, url, pid: copy.deepcopy(ORDER))
    monkeypatch.setattr(mg, "_pr_project", lambda url: P_APP)
    monkeypatch.setattr(mg, "claim_alert", lambda sid, key: True)
    from v2.contracts import contract_receipts as rc
    monkeypatch.setattr(rc, "record_merge", lambda **k: None)

    async def notify(session, p, pr):
        dms.append(session["id"])
        return 0
    monkeypatch.setattr(mg, "notify_approvers", notify)
    payload = {"action": "closed", "number": 153, "repository": {"full_name": "Acme/acmeapp"},
               "pull_request": {"id": 153153, "number": 153, "html_url": APP, "merged": True,
                                "merged_by": {"login": "alex"}, "head": {"ref": "squadcode/x"}}}
    return mfs, payload, posts, dms


def test_one_merged_line_per_pr_per_thread_with_the_warning_folded_in(monkeypatch):
    mfs, payload, posts, dms = _two_sessions_env(monkeypatch)
    asyncio.run(mfs.handle_pull_request(payload))
    assert len(posts) == 1 and len(dms) == 1
    text = posts[0][1]
    assert text.startswith("✅ اندمج acmeapp#153\n⚠️ acmeapp#153 اندمج قبل acmev1#156")
    assert "merge" not in text and "endpoint" not in text


# ── defect 5: «🔁 كمّلت على نفس الطلب» — one post for both PRs ───────────────────────────────────────────
def _fu_session():
    return {"id": "sess_followup_1903", "phone": "user_5a446d973911b80c", "channel": "slack", "chat_id": "D0B2XF1HEKC",
            "tenant_id": "t1", "data": {"anchor": {"root": "1795546987.410539", "lang": "ar"}}}


def _same_pr_run(monkeypatch):
    from v2 import thread_followup as tf
    from v2.orchestration import session_manager
    monkeypatch.setattr(session_manager, "update", lambda *a, **k: None)
    monkeypatch.setenv("SQ_FOLLOWUP_NOTICE_WINDOW_S", "0.05")
    sent = []

    async def send(phone, text, channel, chat_id):
        sent.append(text)

    async def comment(repo, n, body):
        return True

    async def go():
        s = _fu_session()
        await tf.on_same_pr_updated(s, repo_full="Acme/acmeapp", number=153, pr_url=APP,
                                    files_changed=["a.ts"], send=send, comment=comment)
        await tf.on_same_pr_updated(s, repo_full="Acme/acmev1", number=156, pr_url=V1,
                                    files_changed=["b.cs"], send=send, comment=comment)
        await tf.flush_notices()
    asyncio.run(go())
    return tf, sent


def test_same_pr_notice_is_one_post_listing_both_prs(monkeypatch):
    import utils.once as once
    monkeypatch.setattr(once, "claim_once", lambda key, ttl=120: True)
    _tf, sent = _same_pr_run(monkeypatch)
    assert sent == ["🔁 كمّلت على نفس الطلب — نفس طلبات الدمج: acmeapp#153، acmev1#156"]


# ── defect 8: a held / diverted unverified card still leaves ONE honest line ───────────────────────────
class _Store:
    def __init__(self, an):
        self.spec = {"id": "spec_79a55c5f7c6e454f", "tenant_id": "t1", "analysis": an}

    def get(self, _sid):
        return self.spec

    def update(self, _sid, analysis=None, **_k):
        self.spec["analysis"].update(analysis or {})


def test_held_card_line_once_in_the_owner_dialect_with_the_db_line(monkeypatch):
    from v2 import owner_minimal as om
    from v2.orchestration import result_settle as rs
    line, _ = _fake_lane_a(monkeypatch)
    monkeypatch.setattr(om, "lang_dialect", lambda s, lang="": ("ar", "levantine"))
    claims: set = set()
    st = _Store(_an(result_card_held={"msg": "*⚠️ Applied — but not yet verified.* …", "unverified": True,
                                      "lang": "ar", "prs": [APP, V1]}))
    sent = []

    async def send(text):
        sent.append((text, om._kind.get()))
    rec = st.spec["analysis"]["result_card_held"]
    kw = dict(send_text=send, get_spec=st.get, update_spec=st.update,
              claim=lambda k, ttl: (k not in claims) and not claims.add(k))
    assert asyncio.run(rs.send_held_line(st.spec["id"], rec, {}, **kw)) is True
    assert sent == [("⚠️ التعديل جاهز بطلبات الدمج بس لسّا ما انتأكّد إنه بينبني ويشتغل — Squad رح يكمّل الفحص ويخبرك\n"
                     + line, om.FINAL)]
    assert st.spec["analysis"]["result_card_held"]["owner_line_at"]
    assert asyncio.run(rs.send_held_line(st.spec["id"], rec, {}, **kw)) is False and len(sent) == 1
    assert rs.held_line("ar", "msa").startswith("⚠️ التعديل جاهز في طلبات الدمج") and "Applied" not in rs.held_line("ar")
