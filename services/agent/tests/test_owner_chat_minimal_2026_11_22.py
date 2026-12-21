"""sq-minicard (owner 2026-11-22 05:43 UTC): Squad stops sending long result cards to Slack / WhatsApp / Telegram.

Built from the card she got for sso#56 + acmeapp#141 (journeys line, visual line, two long hold bullets, «couldn't
verify the fix», recommendation, per-project plan paragraphs, how-to-use bullets, links). Her words: «سلاك ارسل رسالة
بيتلقى نتيجة نهائية تم و pr !!! وبعدها اشعار تم الدمج». The owner chat gets ONE short final message (✅ خلص / ⚠️ خلص بس
بدّه مراجعة + one line per PR + at most one action line), later ONE line per merged PR; questions still go; every
other request message goes to the PR. owner-chat-minimal (default on, off = the previous behaviour).
"""
import asyncio

import pytest

from v2 import owner_minimal as om

SSO = "https://github.com/Acme/sso/pull/56"
APP = "https://github.com/Acme/acmeapp/pull/141"

# the card Alex got (shape of the 2026-11-22 05:39 Slack post — long, every detail inline)
ALEX_CARD = "\n".join([
    "⚠️ انطبّق — راجعه قبل الدمج",
    "شو صار:",
    "• 🧭 رحلات المستخدم: 0/2 ✅ — أول ❌ owner-sso-login (التفاصيل بجدول الرحلات على طلب الدمج).",
    "• 🖼 الفحص البصري: ما في مشاكل جديدة.",
    "• طلب الدمج sso#56 بضلّ مسودة لأنّ رحلة مستخدم جرّبناها على نسخة محلية من المنتج فشلت؛ الخطوة الجاية: شوف صفوف الـ ❌.",
    "• طلب الدمج acmeapp#141 بضلّ مسودة لأنّ رحلة مستخدم فشلت. الخطوة الجاية: شوف صفوف الـ ❌ بجدول الرحلات.",
    "• ما قدرنا نتأكد إنّ التصليح بيحلّ المشكلة.",
    "💡 توصيتي:",
    "شوف صف الـ ❌ بجدول الرحلات على طلب الدمج وخبّرنا إذا هي مشكلة حقيقية.",
    "*SSO*", "*الخطة كانت:*", "1. تسجيل الدخول ...", f"🔗 مسودة طلب الدمج: {SSO}", "📝 3 ملفات تغيّرت",
    "*كيف بتستعمله:*", "• ...", "*Acme App*", "*الخطة كانت:*", "2. ...", f"🔗 مسودة طلب الدمج: {APP}",
    "*كيف بتستعمله:*", "• ...",
])


@pytest.fixture(autouse=True)
def _flag(monkeypatch):
    monkeypatch.setenv("SQ_OWNER_CHAT_MINIMAL_REPLY_S", "180")


def _run(c):
    return asyncio.run(c)


# ── 1. the final message: exactly the owner's shape ─────────────────────────
def test_final_message_held_levantine_is_the_owners_text():
    msg = om.final_message([SSO, APP], held=True, reason_kinds=["journey_failed", "unverified"], lang="ar",
                           dialect="levantine")
    assert msg.splitlines() == ["⚠️ خلص بس بدّه مراجعة", f"• {SSO}", f"• {APP}",
                                "رحلة المستخدم فشلت — التفاصيل بالـPR"]


def test_final_message_done_has_no_action_line_and_dedupes_prs():
    msg = om.final_message([SSO, SSO + "/", APP], held=False, reason_kinds=["journey_failed"], lang="ar",
                           dialect="levantine")
    assert msg.splitlines() == ["✅ خلص", f"• {SSO}", f"• {APP}"]


def test_final_message_never_carries_card_details():
    msg = om.final_message([SSO, APP], held=True, reason_kinds=["journey_failed"], lang="ar", dialect="levantine")
    for banned in ("الخطة", "كيف بتستعمله", "ملفات تغيّرت", "رحلات المستخدم:", "توصيتي", "الفحص البصري", "⏳",
                   "معايير القبول", "ترتيب الدمج"):
        assert banned not in msg
    assert len(msg.splitlines()) <= 1 + 2 + 1


@pytest.mark.parametrize("lang,dialect,head", [("ar", "msa", "⚠️ اكتمل لكنه يحتاج مراجعة"),
                                               ("en", "", "⚠️ Done — needs your review"),
                                               ("tr", "", "⚠️ Done — needs your review"),
                                               ("de", "", "⚠️ Done — needs your review")])
def test_final_message_other_languages(lang, dialect, head):
    # non-Arabic: the English source — shared.wa_send's language layer renders it once in the request's language
    assert om.final_message([SSO], held=True, reason_kinds=["ci_red"], lang=lang,
                            dialect=dialect).splitlines()[0] == head


def test_merged_line():
    assert om.merged_line(SSO, "ar", "levantine") == "✅ اندمج sso#56"
    assert om.merged_line(APP, "ar", "msa") == "✅ تم دمج acmeapp#141"
    assert om.merged_line(SSO, "en") == "✅ Merged sso#56"


# ── 2. questions still go, the rest does not ────────────────────────────────
@pytest.mark.parametrize("text", ["بدّك نكمّل على فرع newversion ولا main؟", "Which base branch should we use?",
                                  "عندي سؤال صغير:\nشو اسم الجدول؟\n",
                                  "Plan ready\n\n✅ Approve\n📝 Revise\n❌ Cancel",
                                  "Reply with the exact error you see."])
def test_questions_are_recognised(text):
    assert om.is_question(text)


@pytest.mark.parametrize("text", [ALEX_CARD, "⏳ الشغل خلص — عم نعمل الفحوصات الأخيرة\n• شغّالين هلق: الـ CI",
                                  "⚙️ الخطوة 1 من 2: تسجيل الدخول بحساب Google",
                                  "🧭 رحلات المستخدم: 0/1 ✅ — أول ❌ owner-sso-login",
                                  "📋 معايير القبول: اتأكدنا من 1/4"])
def test_noise_is_not_a_question(text):
    assert not om.is_question(text)


# ── 3. the chokepoint (shared.wa_send → gate) ───────────────────────────────
class Env:
    def __init__(self, monkeypatch, spec=None):
        from v2 import request_anchor as ra
        self.diverted = []
        # sq-chat-todos-restore: the minimal divert applies once the work is finished (finalize marked it)
        self.spec = spec if spec is not None else {"id": "spec_1", "state": "executing", "session_id": "s1",
                                                   "analysis": {"owner_minimal": {"finished_at": 1.0}}}
        monkeypatch.setattr(ra, "resolve_session_sync", lambda r, c, ch: {"id": "s1", "tenant_id": "t1"})
        monkeypatch.setattr(om, "live_spec", lambda s: self.spec or None)
        monkeypatch.setattr(om, "divert", lambda sp, text, where="chat", **k: self.diverted.append(text) or True)
        monkeypatch.setattr(om, "pr_urls_of", lambda sp: [])
        monkeypatch.setattr(om, "told_once", self._told)
        self.told = set()

    def _told(self, spec, line, update_spec=None):
        if line in self.told:
            return False
        self.told.add(line)
        return True


def test_gate_diverts_the_long_card_during_a_request(monkeypatch):
    env = Env(monkeypatch)
    assert _run(om.gate("u1", ALEX_CARD, "slack", "D1")) is None
    assert env.diverted == [ALEX_CARD]


@pytest.mark.parametrize("text", ["⏳ الشغل خلص — عم نعمل الفحوصات الأخيرة", "⚙️ الخطوة 2 من 3: ...",
                                  "🔗 فتحنا طلب الدمج sso#56", "⏳ CI passed, but sso#56 stays a draft",
                                  "🛠 ملف تغيير قاعدة البيانات ناقص"])
def test_gate_diverts_every_state_notice(monkeypatch, text):
    env = Env(monkeypatch)
    for ch in ("slack", "whatsapp", "telegram"):
        assert _run(om.gate("u1", text, ch, "C1")) is None
    assert len(env.diverted) == 3


def test_gate_lets_questions_and_allowed_kinds_through(monkeypatch):
    env = Env(monkeypatch)
    q = "بدّك نكمّل على فرع newversion ولا main؟"
    assert _run(om.gate("u1", q, "slack", "D1")) == q
    with om.allow(om.FINAL):
        assert _run(om.gate("u1", "✅ خلص", "slack", "D1")) == "✅ خلص"
    with om.allow(om.MERGED):
        assert _run(om.gate("u1", "✅ اندمج sso#56", "slack", "D1")) == "✅ اندمج sso#56"
    with om.allow(om.FAILURE):
        assert _run(om.gate("u1", "❌ وقفنا\nتفاصيل طويلة", "slack", "D1")) == "❌ وقفنا"
    assert env.diverted == []


def test_gate_leaves_pre_approval_talk_and_replies_alone(monkeypatch):
    env = Env(monkeypatch, spec={})
    assert _run(om.gate("u1", "📋 هيدي الخطة", "slack", "D1")) == "📋 هيدي الخطة"     # no running request
    env.spec = {"id": "spec_1", "state": "executing", "analysis": {}}

    async def reply():
        om.mark_inbound()          # main /message: the owner just wrote in the thread
        return await om.gate("u1", "شغّالين على الخطوة 2", "slack", "D1")
    assert _run(reply()) == "شغّالين على الخطوة 2"
    assert env.diverted == []


def test_gate_reply_window_does_not_cover_bound_background_jobs(monkeypatch):
    env = Env(monkeypatch)
    from v2 import request_anchor as ra

    async def job():
        om.mark_inbound()
        ra.bind_session("s1")      # a pipeline job bound to the request (job_queue.worker bind_job)
        return await om.gate("u1", "⚙️ الخطوة 1", "slack", "D1")
    assert _run(job()) is None
    assert env.diverted == ["⚙️ الخطوة 1"]


def test_gate_hard_failure_without_pr_is_one_short_line_once(monkeypatch):
    env = Env(monkeypatch, spec={"id": "spec_1", "state": "failed", "analysis": {}})
    card = "❌ ما قدرنا نكمّل الطلب — البناء فشل\n\nتفاصيل طويلة …\n• سطر\n• سطر"
    assert _run(om.gate("u1", card, "slack", "D1")) == "❌ ما قدرنا نكمّل الطلب — البناء فشل"
    assert _run(om.gate("u1", card, "slack", "D1")) is None          # told once
    assert env.diverted == []


def test_gate_fails_open(monkeypatch):
    from v2 import request_anchor as ra

    def boom(*a):
        raise RuntimeError("db down")
    monkeypatch.setattr(ra, "resolve_session_sync", boom)
    assert _run(om.gate("u1", "⚙️ الخطوة 1", "slack", "D1")) == "⚙️ الخطوة 1"


def test_wa_send_drops_a_diverted_message_before_any_channel_call(monkeypatch):
    import shared
    calls = []

    async def gate(*a):
        return None

    async def raw(*a, **k):
        calls.append(a)
    monkeypatch.setattr(om, "gate", gate)
    monkeypatch.setattr(shared, "_wa_send_raw", raw)
    assert _run(shared.wa_send("u1", ALEX_CARD, "slack", "D1")) is None
    assert calls == []


# ── 4. diverted text lands on the PR (one comment, edited in place) ─────────
class Http:
    def __init__(self):
        self.calls = []

    class R:
        def __init__(self, code, j=None):
            self.status_code, self._j = code, j or {}

        def json(self):
            return self._j

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append(("post", url, json["body"]))
        return self.R(201, {"id": 777})

    def patch(self, url, headers=None, json=None, timeout=None):
        self.calls.append(("patch", url, json["body"]))
        return self.R(200)


class Store:
    def __init__(self, an=None):
        self.spec = {"id": "spec_1", "session_id": "s1", "state": "executing", "analysis": an or {}}

    def get(self, _sid):
        return self.spec

    def update(self, _sid, analysis=None, **_kw):
        self.spec["analysis"] = {**self.spec["analysis"], **(analysis or {})}


def _gh(monkeypatch):
    from v2.orchestration import pr_ready_gate as prg
    monkeypatch.setattr(prg, "_gh", lambda repo: {"Authorization": "token x"})
    from v2 import merged_final_state as mfs
    monkeypatch.setattr(mfs, "session_pr_urls", lambda sid: [])


def test_divert_buffers_until_the_pr_exists_then_flushes_into_one_comment(monkeypatch):
    _gh(monkeypatch)
    st, http = Store(), Http()
    assert om.divert(st.spec, "⚙️ الخطوة 1 من 2: تسجيل الدخول", "step", http=http, get_spec=st.get,
                     update_spec=st.update)
    assert http.calls == [] and len(st.spec["analysis"][om.KEY]["pending"]) == 1
    st.spec["analysis"]["success_gate"] = {"prs": [{"url": SSO}, {"url": APP}]}
    assert om.divert(st.spec, "🧭 رحلات المستخدم: 0/2", "chat", http=http, get_spec=st.get, update_spec=st.update)
    kind, url, body = http.calls[-1]
    assert kind == "post" and url.endswith("/repos/Acme/sso/issues/56/comments")
    assert "الخطوة 1 من 2" in body and "رحلات المستخدم" in body and om._MARK in body
    assert st.spec["analysis"][om.KEY]["pending"] == []
    # the next one EDITS the same comment; the same text twice is posted once
    om.divert(st.spec, "🧭 رحلات المستخدم: 0/2", "chat", http=http, get_spec=st.get, update_spec=st.update)
    om.divert(st.spec, "CI على acmeapp#141 لسا شغّال", "chat", http=http, get_spec=st.get, update_spec=st.update)
    assert http.calls[-2][0] == "patch" and http.calls[-2][1].endswith("/issues/comments/777")
    assert http.calls[-2][2].count("رحلات المستخدم") == 1
    assert http.calls[-1][0] == "post" and "/acmeapp/issues/141/" in http.calls[-1][1]   # names the PR → that PR


# ── 5. result_settle: no ⏳ card, the short final, the card → PR ────────────
def _settle_env(monkeypatch, an):
    from v2.orchestration import result_settle as rs
    st = Store(an)
    st.spec["tenant_id"] = "t1"
    diverted = []
    monkeypatch.setattr(om, "divert", lambda sp, text, where="chat", **k: diverted.append((where, text)) or True)
    monkeypatch.setattr(om, "held_state", lambda an, prs, rec=None: (True, ["journey_failed", "unverified"]))
    monkeypatch.setattr(om, "lang_dialect", lambda s, lang="": ("ar", "levantine"))
    monkeypatch.setattr(rs, "details", lambda rec, gate: "FULL CARD " + rec["msg"])
    return rs, st, diverted


def test_dispatch_final_is_short_and_the_card_goes_to_the_pr(monkeypatch):
    rs, st, diverted = _settle_env(monkeypatch, {})
    monkeypatch.setattr(rs, "pending", lambda an, gate=None, now=None: [])
    sent = []

    async def send(m):
        sent.append((m, om._kind.get()))
    box = rs.open_box(ALEX_CARD, gate=None, unverified=True, critic=False, lang="ar",
                      results=[{"pr_url": SSO}, {"pr_url": APP}], n_pr=2, tenant_id="t1")
    assert _run(rs.dispatch(box, spec_id="spec_1", session={}, send=send, get_spec=st.get,
                            update_spec=st.update)) == "sent"
    assert sent == [("\n".join(["⚠️ خلص بس بدّه مراجعة", f"• {SSO}", f"• {APP}",
                                "رحلة المستخدم فشلت — التفاصيل بالـPR"]), om.FINAL)]
    assert diverted == [("result", "FULL CARD " + ALEX_CARD)]


def test_held_card_released_later_is_the_short_final(monkeypatch):
    rs, st, diverted = _settle_env(monkeypatch, {"result_card_held": {"msg": ALEX_CARD, "lang": "ar", "at": 1,
                                                                      "prs": [SSO, APP], "tail": []},
                                                 "success_gate": {"status": "unverified_no_ci", "phone": "u1",
                                                                  "prs": [{"url": SSO}, {"url": APP}]}})
    from v2.orchestration import success_gate as sg
    monkeypatch.setattr(rs, "pending", lambda an, gate=None, now=None: [])
    monkeypatch.setattr(rs, "settled_gate", lambda an: {})
    got = []

    async def fake_send(rec, msg, send, *, spec=None, where=""):
        got.append((msg, om._kind.get(), where))
    monkeypatch.setattr(sg, "_send", fake_send)
    ok = _run(rs.maybe_send("spec_1", get_spec=st.get, update_spec=st.update, claim=lambda k, t: True,
                            session={"id": "s1"}))
    assert ok and len(got) == 1
    msg, kind, where = got[0]
    assert kind == om.FINAL and where == "result_card" and msg.startswith("⚠️ خلص بس بدّه مراجعة")
    assert "الخطة" not in msg and diverted and diverted[0][0] == "result"


# ── 6. the merge notice: one line per merged PR, deduped ────────────────────
def _merge_env(monkeypatch, decisions):
    from initiatives import no_merge as nm
    from v2 import merged_final_state as mfs
    from v2.contracts import merge_guard as mg
    posted, reacted = [], []
    sess = {"id": "s1", "tenant_id": "t1", "phone": "u1", "channel": "slack", "chat_id": "D1"}
    monkeypatch.setattr(mfs, "sessions_for_pr", lambda url, branch: ["s1"])
    monkeypatch.setattr(mfs, "session_pr_urls", lambda sid: [SSO.lower(), APP.lower()])
    it = iter(decisions)
    monkeypatch.setattr(mfs, "claim", lambda sid, key, url, rec, prs: (next(it), sess))

    async def post(s, text):
        posted.append((text, om._kind.get()))

    async def react(s, status):
        reacted.append(status)
        return True

    async def on_merged(s, url, rec):
        return None

    async def stacked(payload, url):
        return {"url": url}

    async def closed(*a):
        return None
    monkeypatch.setattr(mfs, "_post", post)
    monkeypatch.setattr(mfs, "_react", react)
    monkeypatch.setattr(mfs, "_stacked", stacked)
    monkeypatch.setattr(mg, "on_merged", on_merged)
    monkeypatch.setattr(mg, "note_revert", lambda p: None)
    monkeypatch.setattr(nm, "on_pr_closed", closed)
    monkeypatch.setattr(om, "lang_dialect", lambda s, lang="": ("ar", "levantine"))
    return mfs, posted, reacted


def _payload(url, n):
    return {"action": "closed", "repository": {"full_name": "Acme/" + url.split("/")[-3]},
            "pull_request": {"html_url": url, "number": n, "merged": True, "id": n, "head": {"ref": "squadcode/x"},
                             "merged_by": {"login": "alex"}}}


def test_each_merged_pr_gets_one_short_line_and_replays_are_silent(monkeypatch):
    mfs, posted, reacted = _merge_env(monkeypatch, ["wait", "duplicate", "final_merged"])
    _run(mfs.handle_pull_request(_payload(SSO, 56)))
    _run(mfs.handle_pull_request(_payload(SSO, 56)))          # webhook redelivery
    _run(mfs.handle_pull_request(_payload(APP, 141)))
    assert posted == [("✅ اندمج sso#56", om.MERGED), ("✅ اندمج acmeapp#141", om.MERGED)]


# ── 7. senders that bypass wa_send ──────────────────────────────────────────
def test_step_posts_go_to_the_pr(monkeypatch):
    import shared
    from v2 import todo_messages as tm
    raw = []

    async def divert_session(session, text, where):
        return where == "step"

    async def wa_raw(*a, **k):
        raw.append(a)
    monkeypatch.setattr(om, "divert_session", divert_session)
    monkeypatch.setattr(shared, "_wa_send_raw", wa_raw)
    assert _run(tm._send_text({"id": "s1", "phone": "u1", "channel": "slack", "chat_id": "D1"},
                              "⚙️ الخطوة 1 من 2: ...")) is None
    assert raw == []



# ── 8. sq-external intake (a00afefe): ONE short question, one-line confirmations ─────────
def _orbit():
    return {"key": "orbit", "name": "Orbit", "status": "candidate", "aliases": [],
            "discovered": {"name": "Orbit", "maybe_aliases": ["Atlas"], "used_by": [{"repo": "v1API", "file": "a.cs"}],
                           "settings": [{"key": "OrbitBaseUrl"}, {"key": "ORBIT_BASE_URL"}],
                           "auth": {"header": "X-Api-Key"}, "paths": ["/a", "/b", "/c"]}}


def test_external_service_add_and_list_are_one_line(monkeypatch):
    from v2.external_services import intake as it
    monkeypatch.setattr(it._reg, "names_of", lambda rec: [rec.get("name")])
    assert it.added_reply(_orbit(), "ar", secret_cut=True) == "✅ سجّلت «Orbit» كخدمة خارجية. 🔒 ما خزّنت المفتاح."
    monkeypatch.setattr(it._reg, "live", lambda doc: [dict(_orbit(), status="confirmed"), {"name": "Atlas"}])
    out = it.list_reply({}, "ar")
    assert out == "الخدمات الخارجية: ✅ Orbit، 🔎 Atlas" and "\n" not in out

