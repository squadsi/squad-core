"""fix/ux-thread-emoji-plain (2026-10-20) — threading under the customer's
original message, status-as-reaction, no truncated messages, plain language
for non-technical readers, first-message language."""
from __future__ import annotations

import asyncio

import pytest

from addons import chat_profiles  # noqa: E402
from v2 import audience as aud
from v2 import customer_outbound as co
from v2 import message_split as ms
from v2 import request_anchor as ra
from v2 import request_status as rs

FENCE = "```"


# ── 3. truncation / splitting ────────────────────────────────────────────

def test_split_never_cuts_mid_word():
    text = ("alpha beta gamma delta " * 600).strip()
    chunks = ms.split_message(text, 2800)
    assert len(chunks) > 1
    assert all(len(c) <= 2800 for c in chunks)
    assert " ".join(chunks).split() == text.split()   # nothing lost, no word split


def test_split_prefers_paragraphs():
    paras = [("para %d " % i) + ("x" * 90 + " ") * 9 for i in range(12)]
    text = "\n\n".join(paras)
    chunks = ms.split_message(text, 2800)
    for c in chunks:
        assert c.startswith("para ")      # every chunk starts at a paragraph


def test_split_closes_and_reopens_code_fence():
    text = "intro\n\n" + FENCE + "python\n" + ("x = 1\n" * 900) + FENCE + "\nend"
    chunks = ms.split_message(text, 2800)
    assert len(chunks) >= 2
    for c in chunks:
        assert c.count(FENCE) % 2 == 0, c[:40]
    assert chunks[1].startswith(FENCE + "python")


def test_split_arabic_at_sentence_or_word():
    text = "هذا نص عربي طويل جدا عن التغيير المطلوب. " * 200
    chunks = ms.split_message(text, 2800)
    joined = " ".join(c.strip() for c in chunks)
    assert joined.split() == text.split()


def test_split_never_leaves_dangling_bold():
    text = ("word " * 540) + "*bold phrase that straddles the limit for sure* " + ("tail " * 600)
    for c in ms.split_message(text, 2800):
        assert ms._inline_balanced(c)


def test_truncate_at_boundary():
    out = ms.truncate_at_boundary("Add the trainer card to the admin dashboard page", 30)
    assert out.endswith("…") and len(out) <= 30 and not out[:-1].endswith(" ")
    assert "dashbo" not in out
    assert ms.truncate_at_boundary("short", 30) == "short"


def test_slack_block_preview_is_word_boundary():
    from addons.slack.blocks import format_for_slack
    body = ("Here is a fairly long plan description " * 20).strip()
    msg = body + "\n\n✅ Looks good — go\n📝 Tweak something\n❌ Cancel"
    out = format_for_slack(msg, "sid1")
    assert out["text"].endswith("...")
    assert len(out["text"]) <= 200
    assert out["text"][:-3].split()[-1] in body.split()


# ── 2. status as emoji ──────────────────────────────────────────────────

@pytest.mark.parametrize("text,status,suppress", [
    ("📥 Got it — taking a look now...", rs.RECEIVED, True),
    ("📥 وصلتني — أبدأ بإلقاء نظرة الآن...", rs.RECEIVED, True),
    ("🔍 still working on it", rs.UNDERSTANDING, True),
    ("🔍 reasoning and validating", rs.UNDERSTANDING, True),
    ("🔎 Looking through your projects...", rs.UNDERSTANDING, True),
    ("⏳ Still on it — this one's a bit involved...", rs.UNDERSTANDING, True),
    ("✅ Got it — drafting your plan now. I'll send it here shortly.", rs.UNDERSTANDING, True),
    ("📝 Got it — one moment…", None, True),
    ("Already processing — please wait a moment.", None, True),
    ("📝 Updating the plan...", rs.UNDERSTANDING, True),
    ("✅ Spec approved. Working through 3 todos. I'll send you the PR(s) as each todo completes.", rs.WORKING, True),
    ("⚙️ Approved — making the changes now...", rs.WORKING, True),
    ("✅ تمام، بلّشت", rs.WORKING, True),
    ("✅ On it — started", rs.WORKING, True),
    ("✅ On it — started\nNote: the plan you clicked is closed", None, False),
    ("\n═════ Todo 1/3: *Add card* ═════\n🔍 Analyzing...", rs.WORKING, True),
    ("🔄 Revising *Backend* — todo 1/1: fix", rs.WORKING, True),
    ("🔧 Running *Backend* — todo 2/3: add field", rs.WORKING, True),
    ("✏️ [3] Editing `src/app.ts`", rs.WORKING, True),
    ("📦 Committing 3 file(s)...", rs.WORKING, True),
    ("✅ All code changes are done — running the final build check before opening your pull request…", rs.VERIFYING, True),
    ("✅ Build check passed for *Web* — opening your pull request…", rs.VERIFYING, True),
    ("This is taking longer than it should on my side — I've restarted the work automatically and I'm still on it. Nothing needed from you.", None, True),
    ("Here's my plan for: add a card\n\n✅ Looks good — go\n📝 Tweak something\n❌ Cancel", rs.PLAN_READY, False),
    ("*✅ Done — your pull request is ready for review.*\nWhat was fixed: …", rs.DONE, False),
    ("*⚠️ Applied — but not yet verified.* Your pull request is ready…", rs.ATTENTION, False),
    ("*❌ Couldn't finish — no pull request was opened.*", rs.FAILED, False),
    ("🤔 Quick question to get this right:\n1. Which page?", None, False),
])
def test_status_catalogue(text, status, suppress):
    st, sup, _force = rs.classify(text)
    assert st == status
    assert sup is suppress


def test_status_never_suppresses_a_decision():
    st, sup, _ = rs.classify("✅ *Step 1 of 2 done*\nReply *ok* to approve and continue")
    assert st == rs.WORKING and sup is False


def test_status_monotonic():
    assert rs.allowed(None, rs.RECEIVED)
    assert rs.allowed(rs.RECEIVED, rs.UNDERSTANDING)
    assert not rs.allowed(rs.WORKING, rs.UNDERSTANDING)          # late heartbeat
    assert rs.allowed(rs.PLAN_READY, rs.UNDERSTANDING, force=True)  # revise
    assert not rs.allowed(rs.DONE, rs.WORKING)
    assert rs.allowed(rs.DONE, rs.ATTENTION)                       # honest downgrade
    assert not rs.allowed(rs.DONE, rs.DONE)


def _run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)




def test_set_status_needs_customer_message(monkeypatch):
    legacy = {"channel": "slack", "chat_id": "D1", "root": "999.9", "msg_id": "", "legacy": True}
    assert _run(rs.set_status(legacy, rs.WORKING, recipient="u", channel="slack", chat_id="D1")) is False
    assert _run(rs.set_status(None, rs.WORKING, recipient="u", channel="slack", chat_id="D1")) is False


def test_set_status_failure_means_send_text(monkeypatch):
    async def fail(*a, **k):
        return False
    monkeypatch.setattr(rs, "_slack_reaction", fail, raising=False)
    a = {"channel": "slack", "chat_id": "D2", "msg_id": "5.5", "root": "5.5"}
    assert _run(rs.set_status(a, rs.WORKING, recipient="u", channel="slack", chat_id="D2")) is False


def test_telegram_uses_allowlisted_emoji(monkeypatch):
    seen = {}

    async def fake_bridge(recipient, channel, chat, msg_id, emoji):
        seen["emoji"] = emoji
        return True
    monkeypatch.setattr(rs, "_bridge_reaction", fake_bridge)
    a = {"channel": "telegram", "chat_id": "42", "msg_id": "7", "root": "7"}
    assert _run(rs.set_status(a, rs.DONE, recipient="p", channel="telegram", chat_id="42"))
    assert seen["emoji"] == chat_profiles.TELEGRAM["status_reactions"][rs.DONE]


def test_status_kill_switch(monkeypatch):
    a = {"channel": "slack", "chat_id": "D", "msg_id": "1.1", "root": "1.1"}
    assert _run(rs.set_status(a, rs.WORKING, recipient="u", channel="slack", chat_id="D")) is False


# ── 1. threading ─────────────────────────────────────────────────────────

def _fresh_ctx(fn):
    import contextvars
    return contextvars.copy_context().run(fn)


def test_inbound_thread_root_is_original_message():
    def body():
        ra.bind_inbound("slack", "D1", "200.2", thread_ts="100.1")
        a = ra.anchor_for_new_session("slack", "D1")
        assert a["root"] == "100.1" and a["msg_id"] == "100.1"
        ra.bind_inbound("slack", "D1", "300.3")
        assert ra.anchor_for_new_session("slack", "D1")["root"] == "300.3"
        assert ra.anchor_for_new_session("slack", "OTHER") is None
    _fresh_ctx(body)


def test_session_anchor_wins_over_new_top_level_message():
    def body():
        ra.bind_inbound("slack", "D1", "500.5")   # customer typed an answer top-level
        sess = {"id": "s1", "channel": "slack", "chat_id": "D1", "state": "spec_pending_approval",
                "data": {"anchor": {"channel": "slack", "chat_id": "D1", "msg_id": "100.1", "root": "100.1"}}}
        assert ra.resolve_for_send(sess, "slack", "D1")["root"] == "100.1"
        sess["state"] = "completed"               # closed request + new top-level msg → new request
        assert ra.resolve_for_send(sess, "slack", "D1")["root"] == "500.5"
    _fresh_ctx(body)


def test_late_notice_after_close_still_threads():
    def body():
        sess = {"id": "s1", "channel": "slack", "chat_id": "D1", "state": "completed",
                "data": {"anchor": {"channel": "slack", "chat_id": "D1", "msg_id": "100.1", "root": "100.1"}}}
        assert ra.resolve_for_send(sess, "slack", "D1")["root"] == "100.1"
    _fresh_ctx(body)


def test_stamp_session_write_once(monkeypatch):
    import db
    writes = []
    monkeypatch.setattr(db, "update_v2_session", lambda sid, **kw: writes.append((sid, kw)))

    def body():
        ra.bind_inbound("slack", "D1", "100.1")
        ra.set_inbound_lang("ar")
        s = {"id": "s1", "channel": "slack", "chat_id": "D1", "data": {}}
        a = ra.stamp_session(s)
        assert a["root"] == "100.1" and a["lang"] == "ar"
        assert writes[0][1]["thread_ts"] == "100.1"
        assert s["data"]["anchor"]["root"] == "100.1"
        ra.bind_inbound("slack", "D1", "999.9")
        assert ra.stamp_session(s)["root"] == "100.1"   # never moves
        assert len(writes) == 1
    _fresh_ctx(body)


def test_clarification_answer_inherits_original_anchor():
    def body():
        clar = {"id": "clar_x", "channel": "slack", "chat_id": "D1",
                "data": {"anchor": {"channel": "slack", "chat_id": "D1", "msg_id": "100.1",
                                    "root": "100.1", "lang": "ar"}}}
        ra.bind_inbound("slack", "D1", "777.7")    # answer sent top-level
        ra.inherit_from(clar)
        a = ra.anchor_for_new_session("slack", "D1")
        assert a["root"] == "100.1" and a["lang"] == "ar"
    _fresh_ctx(body)


def test_legacy_thread_ts_kept_for_inflight_sessions():
    s = {"id": "s", "channel": "slack", "chat_id": "D1", "thread_ts": "42.0", "data": {}}
    a = ra.anchor_of(s)
    assert a["root"] == "42.0" and a["msg_id"] == "" and a["legacy"]


# ── 4. audience ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("user,tenant,expected", [
    ({"role": "super_admin"}, None, aud.TECHNICAL),
    ({"role": "developer"}, None, aud.TECHNICAL),
    ({"role": "tech_support"}, None, aud.NON_TECHNICAL),
    ({"role": "technical-support"}, None, aud.NON_TECHNICAL),
    ({"role": "owner"}, None, aud.TECHNICAL),
    ({"role": "admin"}, None, aud.TECHNICAL),
    (None, None, aud.TECHNICAL),
    ({"role": ""}, None, aud.TECHNICAL),
    ({"role": "owner"}, None, aud.TECHNICAL),
    ({"role": "admin"}, None, aud.TECHNICAL),
    ({"role": "developer"}, None, aud.TECHNICAL),
    ({"role": "super-admin"}, None, aud.TECHNICAL),
    ({"role": "reviewer"}, None, aud.TECHNICAL),
    ({"role": "Technical Support"}, None, aud.NON_TECHNICAL),
    ({"role": "owner"}, {"settings": {"default_tech_level": "plain"}}, aud.TECHNICAL),
    ({"role": "tech_support"}, {"settings": {"default_tech_level": "technical"}}, aud.NON_TECHNICAL),
    ({"role": "super_admin", "preferences": {"tech_level": "non_technical"}}, None, aud.NON_TECHNICAL),
    ({"role": "owner", "preferences": '{"tech_level": "technical"}'}, None, aud.TECHNICAL),
    ({"role": "super_admin"}, {"settings": {"default_tech_level": "plain"}}, aud.TECHNICAL),
])
def test_resolve_level(user, tenant, expected):
    assert aud.resolve_level(user, tenant) == expected


def test_scrub_removes_technical_detail():
    src = ("✅ Done — PR #12 opened on branch `fix/sq-trainer-card` in example-api.\n"
           "Changed src/components/TrainerCard.tsx and api/Controllers/TrainerController.cs\n"
           "GATE_UNPROVEN: verified with claude-sonnet-4.5 (S-AB12CD.M3)\n"
           "Traceback (most recent call last):\n"
           "ValueError: boom\n"
           "Review: https://github.com/acme/web/pull/12")
    out = aud.scrub_technical(src, project_names=("example-api",))
    for bad in ("fix/sq-trainer-card", "TrainerCard.tsx", "Controllers/", "GATE_UNPROVEN",
                "sonnet", "S-AB12CD", "Traceback", "ValueError", "PR #12", "branch"):
        assert bad not in out, bad
    assert "https://github.com/acme/web/pull/12" in out   # the link survives
    assert "example-api" not in out


def test_scrub_keeps_prose_with_slashes_and_dates():
    src = "المشكلة/التغيير في صفحة الدورات and/or on 20/10/2026"
    assert aud.scrub_technical(src) == src


def test_render_nontech_rewrites_and_keeps_buttons(monkeypatch):
    async def fake_llm(system, text):
        assert "NON-TECHNICAL" in system and "Arabic" in system
        return "سنضيف بطاقة المدرّب في لوحة التحكم. الملف src/a/b.ts"
    monkeypatch.setattr(aud, "_llm", fake_llm)
    msg = ("Here's my plan for: add TrainerCard to admin dashboard (src/admin/Trainer.tsx)\n\n"
           "✅ Looks good — go\n📝 Tweak something\n❌ Cancel")
    out = _run(aud.render(msg, lang="ar", level=aud.NON_TECHNICAL))
    assert "src/a/b.ts" not in out                    # backstop scrub
    # the 📝 label is in the card's dialect («عدّل شي» Levantine, «عدّل شيئاً» MSA / flag off)
    assert out.endswith("✅ تمام، ابدأ\n📝 " + aud._tail_label_ar("Tweak something") + "\n❌ إلغاء")


def test_render_llm_failure_falls_back_to_scrub(monkeypatch):
    async def boom(system, text):
        raise RuntimeError("provider down")
    monkeypatch.setattr(aud, "_llm", boom)
    out = _run(aud.render("Opened PR on branch fix/x-y for todo 2 in src/a/b/c.py — all good",
                          lang="en", level=aud.NON_TECHNICAL))
    assert "fix/x-y" not in out and "src/a/b/c.py" not in out and "todo" not in out


def test_render_technical_english_untouched():
    msg = "Opened PR on branch fix/x for todo 2 in src/a/b.py"
    assert _run(aud.render(msg, lang="en", level=aud.TECHNICAL)) == msg


def test_render_technical_translates_to_request_language(monkeypatch):
    import v2.language_layer as ll

    async def fake_tr(text, lang):
        return "[ar]" + text
    monkeypatch.setattr(ll, "translate_from_english", fake_tr)
    out = _run(aud.render("Done.\n\n✅ Approve All\n❌ Cancel", lang="ar", level=aud.TECHNICAL))
    assert out.startswith("[ar]Done.") and out.endswith("✅ موافقة\n❌ إلغاء")


def test_render_never_touches_approver_commands(monkeypatch):
    async def fail(*a):
        raise AssertionError("must not rewrite")
    monkeypatch.setattr(aud, "_llm", fail)
    msg = "*Approval needed* Reply `approve S-AB12CD/T2` or `deny S-AB12CD/T2`"
    assert _run(aud.render(msg, lang="en", level=aud.NON_TECHNICAL)) == msg


def test_prompt_directive_only_for_nontech():
    def body():
        assert aud.prompt_directive() == ""
        aud.bind(aud.NON_TECHNICAL)
        assert "NON-TECHNICAL" in aud.prompt_directive()
        aud.bind(aud.TECHNICAL)
        assert aud.prompt_directive() == ""
    _fresh_ctx(body)


# ── outbound orchestration (shared.wa_send path) ─────────────────────────

def test_prepare_suppresses_status_and_renders_rest(monkeypatch):
    sess = {"id": "s1", "phone": "u1", "tenant_id": "t1", "channel": "slack", "chat_id": "D1",
            "state": "spec_generating",
            "data": {"anchor": {"channel": "slack", "chat_id": "D1", "msg_id": "100.1",
                                "root": "100.1", "lang": "ar", "status": rs.RECEIVED}}}
    monkeypatch.setattr(ra, "resolve_session_sync", lambda *a: sess)
    placed = []

    async def fake_set(anchor, status, **kw):
        placed.append((status, kw.get("session_id")))
        return True
    monkeypatch.setattr(rs, "set_status", fake_set)
    monkeypatch.setattr(aud, "level_for", lambda *a: aud.TECHNICAL)

    async def fake_render(text, **kw):
        return f"<{kw['lang']}>" + text
    monkeypatch.setattr(aud, "render", fake_render)
    p = _run(co.prepare("u1", "🔍 still working on it", "slack", "D1"))
    assert p.text is None and placed == [(rs.UNDERSTANDING, "s1")]
    p = _run(co.prepare("u1", "🤔 Quick question:\n1. Which page?", "slack", "D1"))
    assert p.text.startswith("<ar>") and p.reply_to == "100.1"


def test_prepare_web_and_epic_untouched():
    p = _run(co.prepare("web:1", "anything", "web", None))
    assert p.text == "anything" and p.anchor is None


def test_wa_send_splits_and_threads(monkeypatch):
    import shared
    sent = []

    async def fake_prepare(phone, message, channel, chat_id):
        return co.Prepared(message, {"id": "s1"},
                           {"channel": "slack", "chat_id": "D1", "msg_id": "100.1", "root": "100.1"})

    async def fake_raw(phone, msg, channel, chat_id, *, reply_to=None, session=None):
        sent.append((msg, reply_to))
        return f"ts{len(sent)}"
    monkeypatch.setattr(co, "prepare", fake_prepare)
    monkeypatch.setattr(shared, "_wa_send_raw", fake_raw)

    async def nosleep(_s):
        return None
    monkeypatch.setattr(shared.asyncio, "sleep", nosleep)
    body = "\n\n".join(("Paragraph %d " % i) + "word " * 120 for i in range(10))
    h = _run(shared.wa_send("u1", body, "slack", "D1"))
    assert h == "ts1" and len(sent) >= 2
    assert all(r == "100.1" for _m, r in sent)
    assert all(len(m) <= ms.limit_for("slack") for m, _r in sent)
    assert "".join(m for m, _ in sent).replace("\n", "").replace(" ", "") == body.replace("\n", "").replace(" ", "")


def test_wa_send_suppressed_status_sends_nothing(monkeypatch):
    import shared
    sent = []

    async def fake_prepare(phone, message, channel, chat_id):
        return co.Prepared(None)

    async def fake_raw(*a, **k):
        sent.append(a)
    monkeypatch.setattr(co, "prepare", fake_prepare)
    monkeypatch.setattr(shared, "_wa_send_raw", fake_raw)
    assert _run(shared.wa_send("u1", "🔍 still working on it", "slack", "D1")) is None
    assert sent == []


def test_approve_ack_becomes_reaction(monkeypatch):
    from v2.orchestration import session_ux as sux
    marked, sent = [], []

    async def fake_mark(sid, status, **kw):
        marked.append((sid, status))
        return True

    async def fake_wa_send(*a, **k):
        sent.append(a)
    monkeypatch.setattr(rs, "mark", fake_mark)
    _run(sux.react_or_send_ack(fake_wa_send, "u1", "✅ تمام، بلّشت", "whatsapp", "c", None, "s1"))
    assert marked == [("s1", rs.WORKING)] and sent == []

    async def no_reaction(sid, status, **kw):
        return False
    monkeypatch.setattr(rs, "mark", no_reaction)
    _run(sux.react_or_send_ack(fake_wa_send, "u1", "✅ تمام، بلّشت", "whatsapp", "c", None, "s1"))
    assert len(sent) == 1   # no reaction possible → the text ack still goes out




# ── Owner decision 2026-10-20: ONLY tech_support is non-technical ─────────

def test_level_for_unknown_user_is_technical(monkeypatch):
    import db
    aud._cache.clear()
    monkeypatch.setattr(db, "get_user_by_phone", lambda *a, **k: None)
    monkeypatch.setattr(db, "get_user", lambda *a, **k: None)
    assert aud.level_for("999000111", "t1") == aud.TECHNICAL


def test_level_for_lookup_failure_is_technical(monkeypatch):
    import db
    aud._cache.clear()

    def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(db, "get_user_by_phone", boom)
    monkeypatch.setattr(db, "get_user", boom)
    assert aud.level_for("999000222", "t1") == aud.TECHNICAL


def test_level_for_ignores_tenant_default(monkeypatch):
    import db
    aud._cache.clear()
    monkeypatch.setattr(db, "get_user_by_phone", lambda *a, **k: {"role": "owner", "tenant_id": "t1"})
    monkeypatch.setattr(db, "get_user", lambda *a, **k: None)
    monkeypatch.setattr(db, "get_tenant", lambda *a, **k: {"settings": {"default_tech_level": "plain"}},
                        raising=False)
    assert aud.level_for("999000333", "t1") == aud.TECHNICAL


def test_level_for_tech_support_is_plain(monkeypatch):
    import db
    aud._cache.clear()
    monkeypatch.setattr(db, "get_user_by_phone", lambda *a, **k: {"role": "tech_support"})
    monkeypatch.setattr(db, "get_user", lambda *a, **k: None)
    assert aud.level_for("999000444", "t1") == aud.NON_TECHNICAL


def test_plan_card_opener_rule_follows_audience(monkeypatch):
    from v2.orchestration import spec_orchestrator as so
    monkeypatch.setattr(aud, "is_technical", lambda *a, **k: True)
    assert so._opener_is_nontechnical("1", "t") is False
    monkeypatch.setattr(aud, "is_technical", lambda *a, **k: False)
    assert so._opener_is_nontechnical("1", "t") is True


def test_identity_language_no_role_is_technical(monkeypatch):
    import identity.language as lang
    import identity.permissions as perm
    monkeypatch.setattr(lang, "get_role", lambda *a: None)
    assert lang.get_user_language("1", "p") == "technical"
    monkeypatch.setattr(perm, "get_role", lambda *a: None)
    assert perm.get_language("1", "p") == "technical"
    monkeypatch.setattr(lang, "get_role", lambda *a: "owner")
    assert lang.get_user_language("1", "p") == "technical"
    monkeypatch.setattr(lang, "get_role", lambda *a: "tech_support")
    assert lang.get_user_language("1", "p") == "business"
