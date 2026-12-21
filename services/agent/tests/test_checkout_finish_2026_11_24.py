"""sq-checkout-finish (owner 2026-11-24, spec_6c22aa7fa587461c): a journey that publishes a funnel builds its steps
first; PR bodies / titles in the owner's words and never the cut-off request; Squad closes its own untracked duplicate
PR; a partial request is finished through the normal thread follow-up (system actor, full original request).
, pr-body-owner-vocab, pr-title-no-cut, pr-dup-close, spec-continue."""
import asyncio
import json

import pytest

from v2 import owner_vocab as ov
from v2 import pr_dup_close as pdc
from v2 import spec_continue as sc
from v2 import thread_followup as tfu
from v2.journey import publish as pub
from v2.journey import self_repair as sr
from v2.journey import spec as js
from v2.orchestration import pr_title_clean as ptc

VALIDATOR = '''
public class FunnelPublishValidator {
    public static List<FunnelPublishError> Validate(Funnel f) {
        if (f.Steps.Count == 0) errors.Add(new FunnelPublishError { rule = "steps_required",
            message = "Add at least one step before publishing" });
        return errors;
    }
}
'''
ROUTES = [
    {"method": "POST", "path": "/v1/funnels", "body": ["name"]},
    {"method": "POST", "path": "/v1/funnels/{funnelId}/steps", "body": ["type", "order", "title"],
     "body_types": {"type": "enum FunnelStepType: Checkout = 1, Upsell = 2", "order": "int"}},
    {"method": "PATCH", "path": "/v1/funnels/{funnelId}/status", "publishes": True, "publish_query": "publish=true",
     "publish_requires": ["steps_required — Add at least one step before publishing"]},
    {"method": "GET", "path": "/v1/funnels/{funnelId}/publish-check"},
]
OWNER_J = {"id": "owner-checkout-funnel", "actor": "owner", "steps": [
    {"kind": "api", "id": "create-funnel", "method": "POST", "path": "/v1/funnels", "body": {"name": "F"},
     "save": {"funnelId": "$.id"}},
    {"kind": "api", "id": "publish-funnel", "method": "PATCH", "path": "/v1/funnels/{funnelId}/status?publish=true"}]}
OWNER = ("*بدّي حسّن صفحة الدفع بالفانلز.*\n• على أيّا فانل أو منتج بيصلح.\n*٣. الكوبونات* هلّق ما في مكان بلوحة "
         "التحكّم أعمل فيه كوبون خصم.")


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    pass


# ── journey: a publish call needs the record's parts first ─────────────────────────────────────────────────────────
def test_validator_rules_carry_the_rule_code():
    rules = pub.validator_rules({"V.cs": VALIDATOR}, "FunnelPublishValidator", "Validate")
    assert rules == ["steps_required — Add at least one step before publishing"]


def test_prereq_problem_and_deterministic_fix():
    spec = {"journeys": [json.loads(json.dumps(OWNER_J))]}
    probs = pub.prereq_problems(spec, ROUTES)
    assert len(probs) == 1 and pub.PREREQ in probs[0] and "POST /v1/funnels/{funnelId}/steps" in probs[0]
    pub.repair(spec, ROUTES, [], js.route_record)
    ids = [s["id"] for s in spec["journeys"][0]["steps"]]
    assert ids == ["create-funnel", "add-step", "publish-funnel"]
    add = spec["journeys"][0]["steps"][1]
    assert add["path"] == "/v1/funnels/{funnelId}/steps" and add["body"]["type"] == 1 and add["body"]["order"] == 1
    assert pub.prereq_problems(spec, ROUTES) == []


def test_typed_rule_and_unrelated_part_are_ignored():
    parts = [{"method": "POST", "path": "/v1/funnels/{id}/coupons"}]
    assert pub.needed_parts(["steps_required — Add a step"], parts) == []
    steps = [{"method": "POST", "path": "/v1/funnels/{id}/steps"}]
    assert pub.needed_parts(["LeadMagnet: optin_step_required"], steps) == []
    assert pub.needed_parts(["steps_required"], steps)


def test_derive_repairs_a_publish_without_steps(monkeypatch):
    monkeypatch.setattr(js, "validate", lambda *a, **k: [])
    monkeypatch.setattr(js, "setup_problems", lambda *a, **k: [])
    monkeypatch.setattr(js, "unsaved_problems", lambda *a, **k: [])
    seen = []

    def llm(system, user):
        seen.append(user)
        return {"journeys": [json.loads(json.dumps(OWNER_J))]}
    out = js.derive(["publish a funnel"], "funnel checkout", {"front": {"routes": []}}, ROUTES, llm=llm,
                    failures=["PATCH /v1/funnels/1/status?publish=true → HTTP 422: steps_required"])
    steps = [s["id"] for s in out["journeys"][0]["steps"]]
    assert steps.index("add-step") < steps.index("publish-funnel")
    assert "Squad's OWN test setup" in seen[0] and "steps_required" in seen[0]
    assert len(seen) == 2 and "first add the part" in seen[1]


def _rec(detail):
    return {"status": "failed", "spec": {"journeys": [OWNER_J]},
            "rows": [{"journey": "owner-checkout-funnel", "actor": "owner", "ok": False,
                      "steps": [{"id": "create-funnel", "ok": True, "detail": "POST /v1/funnels → HTTP 200"},
                                {"id": "publish-funnel", "ok": False, "detail": detail}]}]}


def test_triage_setup_rule():
    d = "PATCH /v1/funnels/1/status?publish=true → HTTP 422: steps_required"
    t = sr.triage(_rec(d), pr_repos={"acmev1"}, back_repos={"acmev1"}, setup=True)
    assert t[0]["category"] == sr.SETUP and t[0]["answer"] == "steps_required"
    assert sr.triage(_rec(d), pr_repos={"acmev1"}, back_repos={"acmev1"})[0]["category"] == sr.CODE
    assert sr.setup_rule({"status": 422, "method": "GET", "message": "steps_required"}, "owner") == ""
    assert sr.setup_rule({"status": 422, "method": "POST", "message": "steps_required"}, "visitor") == ""


def test_run_with_repair_rederives_once(monkeypatch):
    monkeypatch.setattr(sr, "enabled", lambda tenant_id="": True)
    calls = []
    first = _rec("PATCH /v1/funnels/1/status?publish=true → HTTP 422: steps_required")

    async def run_for_spec(spec_id, verdict, gate_rec, *, runner=None, journeys=None):
        calls.append(journeys)
        return first if journeys is None else {"status": "passed", "rows": [], "spec": {"journeys": []}}

    async def no_repair(*a, **k):
        raise AssertionError("no code repair for Squad's own setup")
    rec = asyncio.run(sr.run_with_repair(run_for_spec, "spec_x", {"prs": [{"url": "https://github.com/A/acmev1/pull/156"}]},
                                         {}, repair=no_repair, back_repos={"acmev1"}, added_fn=lambda prs: {}))
    assert rec["status"] == "passed" and len(calls) == 2
    assert "steps_required" in calls[1]["rederive"][0]
    assert rec["self_repair"]["actions"][0]["kind"] == "setup_rederive"
    lines = sr.notes(rec, "ar")
    assert any("أُعيدت تجربتها" in ln for ln in lines)


def test_rederive_request_helpers():
    assert sr.split_rederive({"rederive": ["PATCH x → HTTP 422: steps_required"]}) == (
        None, ["PATCH x → HTTP 422: steps_required"])
    assert sr.fkw({"rederive": ["a"]}) == {"failures": ["a"]} and sr.fkw({"journeys": []}) == {}
    assert sr.split_rederive({"journeys": []}) == ({"journeys": []}, None)


# ── PR body / title in the owner's words, never the cut-off request ────────────────────────────────────────────────
def test_align_prose_keeps_code_and_links():
    body = ("- افتح أي صفحة قمع فيها خطوة دفع. بحالتي \x60قمع\x60 لازم تشوف [القمع](https://x.y/قمع)\n"
            "- تقرير إيرادات القمع ولأحد القمع\n<!-- sq:pr-v2 lang=ar -->")
    out = ov.align_prose(body, OWNER)
    assert "صفحة فانل فيها" in out and "\x60قمع\x60" in out and "[القمع](https://x.y/قمع)" in out
    assert "إيرادات الفانل" in out and "لأحد الفانل" in out and out.endswith("<!-- sq:pr-v2 lang=ar -->")
    assert ov.align_prose(body, "") == body


def test_owner_text_of_a_pr_spec_row(monkeypatch):
    import db
    import v2.spec as vs
    from v2 import pr_body_v2 as pb
    monkeypatch.setattr(vs, "get_spec", lambda sid: {"id": sid, "user_message": OWNER[:40], "session_id": "s1"})
    monkeypatch.setattr(db, "get_v2_session_by_id", lambda sid: {"data": {"original_text": OWNER}}, raising=False)
    assert pb.owner_text_of_spec({"id": "spec_6c", "tenant_id": "t", "analysis": {}, "project_id": "p"}) == OWNER


REQ = ("*بدّي حسّن صفحة الدفع بالفانلز. هيك المشتري بيشوف كل شي واضح قبل ما يدفع، ومنكسب طلبات أكتر.*\n\n"
       "*١. السعر يبيّن عطول*")


def test_cut_request_title_detected():
    assert ptc.is_cut_request("Squad · حسّن صفحة الدفع بالفانلز. هيك المشتري بي… (Acme Backend V1)", REQ)
    assert not ptc.is_cut_request("Squad · تحسين صفحة الدفع: السعر والرسائل والكوبون (Acme Main App)", REQ)


def test_no_cut_fallback_and_retry():
    asks = []

    async def bad(system, user):
        asks.append(user)
        return {"title": "حسّن صفحة الدفع بالفانلز هيك المشتري بيشوف كل شي واضح قبل ما يدفع ومنكسب طلبات أكتر كتير"}
    steps = [{"title": "Backend: إنشاء طلب الدفع عند الضغط على «ادفع»"}]
    core, src = asyncio.run(ptc.core_for(REQ, REQ, steps, "Acme Backend V1", call_llm=bad))
    assert src == "fallback" and core == "إنشاء طلب الدفع عند الضغط على «ادفع»" and "…" not in core
    assert len(asks) == 2 and "refused" in asks[1]
    core2, _ = asyncio.run(ptc.core_for(REQ, REQ, [], "Acme Backend V1", call_llm=bad))
    # pr-title-no-greeting (2026-11-25): the request's first clause when it fits whole — never the cut-off line
    assert core2 == "حسّن صفحة الدفع بالفانلز" and "…" not in core2


def test_retitle_open_pr(monkeypatch):
    async def ok(system, user):
        return {"title": "تحسين صفحة الدفع والكوبونات والضريبة"}
    nt = ptc.retitle("Squad · حسّن صفحة الدفع بالفانلز. هيك المشتري بي… (Acme Backend V1)", REQ, [],
                     "Acme Backend V1", call_llm=ok)
    assert nt.startswith("Squad · تحسين صفحة الدفع") and nt.endswith("(Acme Backend V1)")
    assert ptc.retitle("Squad · تحسين (X)", REQ, [], "X", call_llm=ok) == ""


# ── Squad closes its own untracked duplicate ───────────────────────────────────────────────────────────────────────
MARK = "<!-- sq:pr-v2 lang=ar pr=https://github.com/Acme/acmeapp/pull/154 spec=spec_6c -->\nbody"


def _pr(n, **k):
    d = {"html_url": f"https://github.com/Acme/acmeapp/pull/{n}", "state": "open", "merged": False,
         "user": {"login": "squadcode-ai[bot]", "type": "Bot"}, "head": {"ref": f"squadcode/x-{n}"}, "body": MARK}
    d.update(k)
    return d


TRACKED = [{"url": "https://github.com/Acme/acmeapp/pull/153", "state": "open", "merged": False,
            "base": "review", "files": ["a.html", "a.ts", "b.ts"]},
           {"url": "https://github.com/Acme/acmev1/pull/156", "state": "open", "files": ["a.ts"]}]


def test_dup_decide():
    assert pdc.decide(_pr(154), ["a.html", "a.ts"], TRACKED, human_touched=False).endswith("/acmeapp/pull/153")
    assert pdc.decide(_pr(154), ["z.ts"], TRACKED, human_touched=False) == ""
    assert pdc.decide(_pr(154), ["a.ts"], TRACKED, human_touched=True) == ""
    assert pdc.decide(_pr(154, user={"login": "alex", "type": "User"}), ["a.ts"], TRACKED, human_touched=False) == ""
    assert pdc.decide(_pr(154, merged=True), ["a.ts"], TRACKED, human_touched=False) == ""
    stacked = [dict(TRACKED[0], base="squadcode/x-154")]
    assert pdc.decide(_pr(154), ["a.ts"], stacked, human_touched=False) == ""
    assert "#153" in pdc.comment(TRACKED[0]["url"]) and "مكرَّر" in pdc.comment(TRACKED[0]["url"])


class _Resp:
    def __init__(self, data=None, code=200):
        self._d, self.status_code = data, code

    def json(self):
        return self._d


class _Http:
    def __init__(self):
        self.posts, self.patches = [], []

    def get(self, url, headers=None, timeout=None):
        if url.endswith("/pulls/154"):
            return _Resp(_pr(154))
        if url.endswith("/pulls/153"):
            return _Resp({"state": "open", "merged": False, "base": {"ref": "review"}})
        if url.endswith("/pulls/156"):
            return _Resp({"state": "open", "merged": False, "base": {"ref": "newversion"}})
        if "/pulls/154/files" in url:
            return _Resp([{"filename": "a.html"}, {"filename": "a.ts"}])
        if "/pulls/153/files" in url:
            return _Resp([{"filename": "a.html"}, {"filename": "a.ts"}, {"filename": "b.ts"}])
        if "/pulls/156/files" in url:
            return _Resp([{"filename": "X.cs"}])
        return _Resp([])

    def post(self, url, headers=None, json=None, timeout=None):
        self.posts.append((url, json))
        return _Resp({}, 201)

    def patch(self, url, headers=None, json=None, timeout=None):
        self.patches.append((url, json))
        return _Resp({}, 200)


def test_dup_sweep_spec_closes_once(monkeypatch):
    monkeypatch.setattr(pdc, "_gh", lambda repo: {"Authorization": "token x"})
    spec = {"id": "spec_6c", "state": "partial_success", "tenant_id": "t", "session_id": "s1", "analysis": {
        "success_gate": {"prs": [{"url": TRACKED[0]["url"]}, {"url": TRACKED[1]["url"]}]}}}
    saved = {}
    http = _Http()
    prs = ["https://github.com/Acme/acmeapp/pull/153", "https://github.com/Acme/acmeapp/pull/154",
           "https://github.com/Acme/acmev1/pull/156"]
    out = pdc.sweep_spec("spec_6c", http=http, get_spec=lambda s: spec, session_prs=lambda sid: prs,
                         update_spec=lambda s, analysis: saved.update(analysis))
    assert [o["url"] for o in out] == ["https://github.com/Acme/acmeapp/pull/154"] and out[0]["closed"]
    assert http.patches == [("https://api.github.com/repos/Acme/acmeapp/pulls/154", {"state": "closed"})]
    assert "#153" in http.posts[0][1]["body"]
    spec["analysis"][pdc.KEY] = saved[pdc.KEY]
    http2 = _Http()
    assert pdc.sweep_spec("spec_6c", http=http2, get_spec=lambda s: spec, session_prs=lambda sid: prs) == []
    assert http2.patches == []


def test_dup_sweep_flag_off_or_running(monkeypatch):
    spec = {"id": "s", "state": "executing", "analysis": {"success_gate": {"prs": [{"url": TRACKED[0]["url"]}]}}}
    assert pdc.sweep_spec("s", http=_Http(), get_spec=lambda s: spec, session_prs=lambda sid: []) == []
    monkeypatch.setattr("flags.service.env_or_flag", lambda n, d, tenant_id=None: d,
                        raising=False)
    spec["state"] = "completed"
    assert pdc.sweep_spec("s", http=_Http(), get_spec=lambda s: spec, session_prs=lambda sid: []) == []


# ── finish a partial request through the normal follow-up ──────────────────────────────────────────────────────────
FULL = "بدّي حسّن صفحة الدفع بالفانلز. " + " ".join(["تفاصيل"] * 300)
PARENT = {"id": "clar_1", "tenant_id": "t", "phone": "U1", "channel": "slack", "chat_id": "D1", "workspace_id": "w",
          "thread_ts": "17.1", "task_number": 1902, "messages": [{"role": "user", "text": FULL[:500]}],
          "data": {"original_text": FULL, "anchor": {"lang": "ar", "root": "17.1", "msg_id": "17.1"}}}


def test_parent_request_text_is_the_full_original():
    assert tfu.parent_request_text(PARENT) == FULL


def test_system_comment_never_quotes_the_owner():
    s = {"data": {"followup": {"actor": "system", "reply_text": "أكمل الكوبونات", "parent_task_number": "1902",
                                  "parent_session_id": "clar_1"}}}
    c = tfu.comment_text(s, ["a.ts"])
    assert "Squad continued the request" in c and "requester reported" not in c


class _Orch:
    def __init__(self):
        self.calls = []

    async def _handle_new_message(self, phone, text, channel, chat_id, tenant_id, workspace_id):
        self.calls.append({"phone": phone, "text": text, "channel": channel, "chat_id": chat_id,
                           "fu": tfu._pending.get()})
        return ""

    async def wa_send(self, *a, **k):
        raise AssertionError("nothing is sent besides the normal flow")


def test_spec_continue_starts_followup(monkeypatch):
    monkeypatch.setattr(tfu, "parent_prs", lambda parent: [
        {"project_id": "p_app", "pr_url": "https://github.com/A/app/pull/154", "branch": "b154"},
        {"project_id": "p_app", "pr_url": "https://github.com/A/app/pull/153", "branch": "b153"},
        {"project_id": "p_v1", "pr_url": "https://github.com/A/v1/pull/156", "branch": "b156"}])
    monkeypatch.setattr(sc, "_new_session", lambda pid: "clar_new")
    spec = {"id": "spec_6c", "state": "partial_success", "tenant_id": "t", "session_id": "clar_1", "analysis": {
        "success_gate": {"prs": [{"url": "https://github.com/A/app/pull/153"}, {"url": "https://github.com/A/v1/pull/156"}]}}}
    saved = {}
    orch = _Orch()
    text = "أكمل ما بقي من الطلب: شاشة الكوبونات بلوحة التحكم والضريبة بإعدادات الأكاديمية."
    out = asyncio.run(sc.start("spec_6c", text, orch=orch, get_spec=lambda s: spec, get_session=lambda s: PARENT,
                               update_spec=lambda s, analysis: saved.update(analysis),
                               pr_state=lambda u: {"state": "open"}))
    assert out["ok"] and out["session_id"] == "clar_new"
    call = orch.calls[0]
    assert call["phone"] == "U1" and call["channel"] == "slack" and call["chat_id"] == "D1"
    assert text in call["text"] and FULL.strip() in call["text"] and tfu.SYSTEM_MARK in call["text"]
    fu = call["fu"]
    assert fu["actor"] == "system" and fu["mode"] == tfu.SAME_PR
    assert sorted(p["pr_url"] for p in fu["prs"].values()) == ["https://github.com/A/app/pull/153",
                                                             "https://github.com/A/v1/pull/156"]
    spec["analysis"][sc.KEY] = saved[sc.KEY]
    again = asyncio.run(sc.start("spec_6c", text, orch=orch, get_spec=lambda s: spec, get_session=lambda s: PARENT,
                                 update_spec=lambda s, analysis: None))
    assert again["why"] == "already_started" and len(orch.calls) == 1


def test_spec_continue_refuses_running_request():
    spec = {"id": "s", "state": "executing", "tenant_id": "t"}
    out = asyncio.run(sc.start("s", "x" * 40, orch=_Orch(), get_spec=lambda s: spec, update_spec=lambda *a, **k: None))
    assert out["why"] == "state:executing"
