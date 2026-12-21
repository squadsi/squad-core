"""Thread follow-up: a reply in the thread of a
finished request = follow-up of that request. Synthetic data only."""
from __future__ import annotations

import asyncio
import contextvars

import pytest

from v2 import request_anchor as ra
from v2 import thread_followup as tf

PARENT = {
    "id": "sess-parent-1", "task_number": "1604", "tenant_id": "tenant_x", "channel": "slack",
    "chat_id": "C1", "thread_ts": "111.222", "state": "completed",
    "pr_url": "https://github.com/acme/app/pull/2", "branch_name": "squadcode/x-app",
    "messages": [{"role": "user", "text": "Add the lesson coach to the mobile app"}],
    "data": {"spec_id": "spec_p1", "anchor": {"root": "111.222", "lang": "ar"}},
}
PRS = [{"project_id": "proj_app", "pr_url": "https://github.com/acme/app/pull/2",
        "branch": "squadcode/x-app"},
       {"project_id": "proj_api", "pr_url": "https://github.com/acme/api/pull/7",
        "branch": "squadcode/x-api"}]


def run(coro):
    return asyncio.run(coro)


# ── classification ────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,kind", [
    ("حصلت على هذه الرساله\nانتهت الجلسة يرجى تسجيل الدخول مره اخرى", "followup"),
    ("still getting a 500 on the login page", "followup"),
    ("الزر ما اشتغل", "followup"),
    ("it doesn't work on android", "followup"),
    ("شكراً", "ack"), ("شكرا", "ack"), ("تمام", "ack"), ("thanks!", "ack"), ("ok", "ack"),
    ("👍", "ack"), ("🙏🏻", "ack"), ("✅", "ack"), ("thank you", "ack"),
    ("يعطيك العافية", "ack"),
    ("مافي مشكله ح جرب انا من عندي وبخبرك بالنتيجه", "ack"),
    ("no problem, I'll test it and let you know", "ack"),
    ("طلب جديد: بدنا صفحة تقارير", "new"),
    ("new request: add dark mode to the admin", "new"),
    ("make the button blue as well", "ambiguous"),
])
def test_classify_reply(text, kind):
    assert tf.classify_reply(text)[0] == kind


def test_decide_ambiguous_uses_llm_with_parent_context():
    seen = {}

    def llm(text, parent_request):
        seen["parent"] = parent_request
        return {"label": "new", "confidence": 0.9}
    assert run(tf.decide("make a report page", PARENT, llm=llm))[0] == "new"
    assert "lesson coach" in seen["parent"]


def test_decide_unsure_prefers_followup():
    assert run(tf.decide("make it blue", PARENT, llm=lambda t, p: {"label": "ack", "confidence": 0.5}))[0] == "followup"

    def boom(t, p):
        raise RuntimeError("llm down")
    assert run(tf.decide("make it blue", PARENT, llm=boom)) == ("followup", "llm_error")


def test_decide_rules_skip_llm():
    def never(t, p):
        raise AssertionError("LLM must not be called")
    assert run(tf.decide("شكراً", PARENT, llm=never))[0] == "ack"


# ── PR modes ──────────────────────────────────────────────────────────────

def test_build_context_modes():
    open_ = tf.build_context(PARENT, PRS[:1], {PRS[0]["pr_url"]: {"state": "open"}})
    assert open_["mode"] == tf.SAME_PR and open_["parent_pr_number"] == 2
    assert open_["prs"]["proj_app"]["branch"] == "squadcode/x-app"
    merged = tf.build_context(PARENT, PRS[:1], {PRS[0]["pr_url"]: {"state": "merged"}})
    assert merged["mode"] == tf.AFTER_MERGE
    closed = tf.build_context(PARENT, PRS[:1], {PRS[0]["pr_url"]: {"state": "closed"}})
    assert closed["mode"] == tf.AFTER_CLOSE
    unknown = tf.build_context(PARENT, PRS[:1], {})
    assert unknown["mode"] == tf.SAME_PR      # a minutes-old PR: try the same PR
    mixed = tf.build_context(PARENT, PRS, {PRS[0]["pr_url"]: {"state": "merged"},
                                           PRS[1]["pr_url"]: {"state": "open"}})
    assert mixed["mode"] == tf.SAME_PR
    assert mixed["prs"]["proj_app"]["mode"] == tf.AFTER_MERGE
    assert mixed["prs"]["proj_api"]["mode"] == tf.SAME_PR


def test_pr_state_mapping():
    assert tf.pr_state("u", head=lambda u: {"state": "open", "merged": False, "branch": "b"})["state"] == "open"
    assert tf.pr_state("u", head=lambda u: {"state": "closed", "merged": True})["state"] == "merged"
    assert tf.pr_state("u", head=lambda u: {"state": "closed", "merged": False})["state"] == "closed"
    assert tf.pr_state("u", head=lambda u: {})["state"] == "unknown"


def _session_with(mode_app, mode_api=None):
    states = {PRS[0]["pr_url"]: {"state": mode_app}}
    prs = PRS[:1]
    if mode_api:
        states[PRS[1]["pr_url"]] = {"state": mode_api}
        prs = PRS
    fu = tf.build_context(PARENT, prs, states)
    return {"id": "sess-fu", "phone": "usr_1", "channel": "slack", "chat_id": "C1",
            "data": {"followup": fu, "anchor": {"lang": "ar"}},
            "messages": [{"role": "user", "text": "x"}]}


def test_same_pr_branch_and_target():
    s = _session_with("open")
    assert tf.same_pr_branch(s, "proj_app") == "squadcode/x-app"
    assert tf.same_pr_branch(s, "proj_other") == ""          # other codebase → new branch
    assert tf.same_pr_target(s, "proj_app", "squadcode/x-app")["number"] == 2
    assert tf.same_pr_target(s, "proj_app", "squadcode/other") == {}
    m = _session_with("merged")
    assert tf.same_pr_branch(m, "proj_app") == ""             # merged → from default branch
    assert tf.same_pr_branch({"data": {}}, "proj_app") == ""  # not a follow-up


def test_linked_title_and_body_for_new_pr():
    m = _session_with("merged")
    assert tf.linked_title(m, "proj_app", "Squad: fix login") == "Follow-up to #2: Squad: fix login"
    assert tf.linked_title(m, "proj_app", "Follow-up to #2: x") == "Follow-up to #2: x"
    assert "https://github.com/acme/app/pull/2" in tf.linked_body(m, "proj_app", "body")
    assert "#1604" in tf.linked_body(m, "proj_app", "body")
    assert tf.linked_title({"data": {}}, "proj_app", "t") == "t"


def test_augment_text_keeps_reply_as_instruction():
    fu = tf.build_context(PARENT, PRS[:1], {PRS[0]["pr_url"]: {"state": "open"}})
    t = tf.augment_text("login says session expired", PARENT, fu)
    assert "#1604" in t and "lesson coach" in t and "SAME branch" in t
    # intentfix 2026-11-04: the reply comes FIRST, whole, and stays the
    # customer's own words for every reader
    from v2 import prior_attempts as pa
    assert t.index("login says session expired") < t.index("lesson coach")
    assert pa.own_words(t) == "login says session expired"


# ── billing ───────────────────────────────────────────────────────────────

def test_is_same_pr_spec():
    s_open = _session_with("open")
    assert tf.is_same_pr_spec("spec_1", fetch_one=lambda sql, p: s_open) is True
    s_mixed = _session_with("merged", "open")
    assert tf.is_same_pr_spec("spec_1", fetch_one=lambda sql, p: s_mixed) is False
    assert tf.is_same_pr_spec("spec_1", fetch_one=lambda sql, p: {"data": {}}) is False
    assert tf.is_same_pr_spec("", fetch_one=lambda sql, p: s_open) is False






# ── same-PR notice + comment ─────────────────────────────────────────────

def test_on_same_pr_updated_comments_and_notifies_once(monkeypatch):
    from v2.orchestration import session_manager
    monkeypatch.setattr(session_manager, "update", lambda *a, **k: None)
    monkeypatch.setenv("SQ_FOLLOWUP_NOTICE_WINDOW_S", "0")
    s = _session_with("open")
    sent, comments = [], []

    async def send(phone, text, channel, chat_id):
        sent.append((phone, text, channel, chat_id))

    async def comment(repo, n, body):
        comments.append((repo, n, body))
        return True
    async def _go():
        ok = await tf.on_same_pr_updated(s, repo_full="acme/app", number=2,
                                         pr_url=PRS[0]["pr_url"], files_changed=["a.dart"],
                                         send=send, comment=comment)
        await tf.flush_notices()   # one post per follow-up run, after the gather window
        return ok
    assert run(_go())
    assert sent[0][1] == "🔁 كمّلت على نفس الطلب — نفس الـPR #2"
    assert comments[0][1] == 2 and "a.dart" in comments[0][2]
    s["data"]["followup_notified"] = [PRS[0]["pr_url"]]
    assert not run(tf.on_same_pr_updated(s, repo_full="acme/app", number=2,
                                         pr_url=PRS[0]["pr_url"], files_changed=[],
                                         send=send, comment=comment))
    assert len(sent) == 1


# ── routing ───────────────────────────────────────────────────────────────

class FakeOrch:
    def __init__(self):
        self.calls = []

    async def _handle_new_message(self, phone, text, channel, chat_id, tenant_id, workspace_id):
        self.calls.append({"text": text, "pending": tf.current()})
        return ""


def _route(text, *, channel="slack", thread="111.222", parent=PARENT, monkeypatch=None,
           cleared=None, llm=None, root_override=""):
    orch = FakeOrch()

    async def go():
        if channel == "slack":
            ra.bind_inbound("slack", "C1", "999.000", thread)
        return await tf.maybe_route(
            orch, phone="usr_1", text=text, channel=channel, chat_id="C1",
            tenant_id="tenant_x", workspace_id="ws", cleared_clarification=cleared,
            llm=llm or (lambda t, p: {"label": "followup", "confidence": 0.9}),
            parent_finder=lambda *a: parent, pr_finder=lambda p: PRS[:1],
            state_of=lambda u: {"state": "open", "branch": "squadcode/x-app"},
            root_override=root_override)
    out = contextvars.copy_context().run(lambda: asyncio.run(go()))
    return out, orch


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(tf, "_project_thread", lambda *a: False)
    import flags.service as fs
    monkeypatch.setattr(fs, "get", lambda *a, **k: "", raising=False)


def test_slack_thread_problem_reply_is_followup_on_same_pr():
    out, orch = _route("حصلت على هذه الرساله انتهت الجلسة")
    assert out == "" and len(orch.calls) == 1
    fu = orch.calls[0]["pending"]
    assert fu["parent_session_id"] == "sess-parent-1" and fu["mode"] == tf.SAME_PR
    assert fu["prs"]["proj_app"]["branch"] == "squadcode/x-app"
    assert "Follow-up of request #1604" in orch.calls[0]["text"]
    assert tf.current() is None   # reset after the call


def test_slack_thanks_in_thread_is_ack_no_run(monkeypatch):
    async def fake_ack(*a):
        return ""
    monkeypatch.setattr(tf, "_ack", fake_ack)
    out, orch = _route("شكراً")
    assert out == "" and orch.calls == []


def test_slack_new_request_in_thread_goes_to_normal_path():
    out, orch = _route("طلب جديد: صفحة تقارير")
    assert out is None and orch.calls == []


def test_top_level_message_untouched():
    out, orch = _route("حصلت على خطأ", thread=None)
    assert out is None and orch.calls == []


def test_thread_without_finished_parent_untouched():
    out, orch = _route("حصلت على خطأ", parent=None)
    assert out is None and orch.calls == []


def test_project_thread_keeps_its_behaviour(monkeypatch):
    monkeypatch.setattr(tf, "_project_thread", lambda *a: True)
    out, orch = _route("حصلت على خطأ")
    assert out is None and orch.calls == []


def test_ambiguous_reply_prefers_followup():
    out, orch = _route("make it blue too", llm=lambda t, p: {"label": "new", "confidence": 0.4})
    assert out == "" and len(orch.calls) == 1


def test_cleared_clarification_in_parent_thread_becomes_followup():
    clar = {"id": "clar_1", "thread_ts": "111.222", "data": {"anchor": {"root": "111.222"}}}
    out, orch = _route("the coach screen logs me out", thread=None, cleared=clar)
    assert out == "" and orch.calls[0]["pending"]["parent_task_number"] == "1604"


def test_telegram_reply_to_message():
    def go():
        tf.bind_reply_to("555", "✅ PR ready https://github.com/acme/app/pull/2")
        assert tf.thread_root("telegram") == "555"
        orch = FakeOrch()
        out = asyncio.run(tf.maybe_route(
            orch, phone="usr_1", text="still broken", channel="telegram", chat_id="42",
            tenant_id="tenant_x", workspace_id="ws",
            parent_finder=lambda *a: PARENT, pr_finder=lambda p: PRS[:1],
            state_of=lambda u: {"state": "merged"}))
        return out, orch
    out, orch = contextvars.copy_context().run(go)
    assert out == "" and orch.calls[0]["pending"]["mode"] == tf.AFTER_MERGE


# ── parent lookup ─────────────────────────────────────────────────────────

def test_find_parent_skips_project_steps_and_scopes_query():
    step = dict(PARENT, id="step", data={"initiative_id": "ini_1"})
    seen = {}

    def fetch(sql, params):
        seen["params"] = params
        return [step, PARENT]
    got = tf.find_parent("tenant_x", "usr_1", "slack", "C1", "111.222", fetch=fetch)
    assert got["id"] == "sess-parent-1"
    assert seen["params"][:3] == ("tenant_x", "slack", "C1")
    assert tf.find_parent("tenant_x", "usr_1", "slack", "C1", "", fetch=fetch) is None


def test_find_parent_telegram_by_pr_link():
    calls = []

    def fetch(sql, params):
        calls.append(params)
        return [] if len(calls) == 1 else [PARENT]

    def go():
        tf.bind_reply_to("777", "🎉 PR: https://github.com/acme/app/pull/2")
        return tf.find_parent("tenant_x", "usr_1", "telegram", "42", "777", fetch=fetch)
    got = contextvars.copy_context().run(go)
    assert got["id"] == "sess-parent-1"
    assert calls[1][3] == ["https://github.com/acme/app/pull/2"]


def test_parent_prs_from_milestones_plus_session_fallback():
    rows = [{"project_id": "proj_api", "pr_url": "https://github.com/acme/api/pull/7", "pr_branch": "b2"}]
    out = tf.parent_prs(PARENT, fetch=lambda sql, p: rows)
    assert [p["pr_url"] for p in out] == ["https://github.com/acme/api/pull/7",
                                          "https://github.com/acme/app/pull/2"]


def test_runner_branch_same_pr_and_unchanged(monkeypatch):
    monkeypatch.setattr(tf, "same_pr_branch_for_sid", lambda sid, pid: "squadcode/x-app" if pid == "proj_app" else "")
    assert tf.runner_branch("squadcode/new", "", "sess-fu", "proj_app") == (
        "squadcode/x-app", "squadcode/x-app", "squadcode/x-app")
    assert tf.runner_branch("squadcode/new", "squadcode/x-app", "sess-fu", "proj_app")[1] == "squadcode/x-app"
    assert tf.runner_branch("squadcode/new", "", "sess-fu", "proj_api") == ("squadcode/new", "", "")


def test_claude_runner_uses_followup_branch(monkeypatch):
    import claude_runner
    monkeypatch.setattr(tf, "same_pr_branch_for_sid", lambda sid, pid: "squadcode/x-app")
    assert claude_runner._tfu_runner_branch("squadcode/new", "", "sid", "proj_app")[0] == "squadcode/x-app"


class _PR:
    number = 2
    url = "https://github.com/acme/app/pull/2"


def test_before_pr_open_same_pr_keeps_pr_and_notifies():
    s = _session_with("open")
    seen = []

    async def find_open(repo, branch, token):
        return _PR()

    async def notify(session, **kw):
        seen.append(kw)
    refreshed = []

    async def refresh(session, **kw):     # the body is re-rendered for the whole PR
        refreshed.append(kw)
        return True
    url = run(tf.before_pr_open(s, "proj_app", "squadcode/x-app", "acme/app", "tok", ["a"],
                                find_open=find_open, notify=notify, refresh=refresh))
    assert url == _PR.url and seen[0]["number"] == 2
    assert refreshed == [{"project_id": "proj_app", "repo_full": "acme/app", "branch": "squadcode/x-app",
                          "token": "tok", "pr_url": _PR.url, "number": 2}]


def test_before_pr_open_parent_pr_gone_opens_linked_new_pr():
    s = _session_with("open")

    async def find_open(repo, branch, token):
        return None
    assert run(tf.before_pr_open(s, "proj_app", "squadcode/x-app", "acme/app", "tok", [],
                                 find_open=find_open)) == ""


def test_before_pr_open_not_followup_or_new_branch():
    async def never(*a):
        raise AssertionError("no lookup")
    assert run(tf.before_pr_open({"data": {}}, "proj_app", "b", "acme/app", "tok", [], find_open=never)) == ""
    m = _session_with("merged")
    assert run(tf.before_pr_open(m, "proj_app", "squadcode/new", "acme/app", "tok", [], find_open=never)) == ""


def test_cleared_clarification_via_contextvar():
    def go():
        tf.mark_cleared({"id": "clar_1", "thread_ts": "111.222", "data": {"anchor": {"root": "111.222"}}})
        orch = FakeOrch()
        out = asyncio.run(tf.maybe_route(
            orch, phone="usr_1", text="the coach screen logs me out", channel="slack", chat_id="C1",
            tenant_id="tenant_x", workspace_id="ws",
            parent_finder=lambda *a: PARENT, pr_finder=lambda p: PRS[:1],
            state_of=lambda u: {"state": "open"}))
        return out, orch
    out, orch = contextvars.copy_context().run(go)
    assert out == "" and orch.calls[0]["pending"]["mode"] == tf.SAME_PR
