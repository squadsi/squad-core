"""fix/per-todo-messages (2026-10-21) — one threaded message per todo during
execution with the FULL todo text; the todo's status is ONE swapped reaction
on THAT message (never on the customer's message); recovery reuses it."""
from __future__ import annotations

import asyncio

import pytest

import shared
from v2 import request_status as rs
from v2 import todo_messages as tm

CUST_TS = "1792556766.429119"
T1 = ("التحويل الكامل لـ McpOAuthStore إلى الذاكرة فقط بدل Redis، مع الإبقاء على "
      "نفس الواجهة وعدم كسر تدفّق OAuth الحالي")
T2 = "إزالة إعداد Redis من Program.cs وكل الاعتماديات المرتبطة به"


@pytest.fixture()
def env(monkeypatch):
    monkeypatch.delenv("LOCAL_SHADOW_MODE", raising=False)
    store: dict = {}
    sent: list = []
    reactions: list = []
    bridge: list = []
    state = {"react_ok": True}

    async def load(tid):
        return dict(store.get(tid) or {})

    async def save(tid, rec):
        store[tid] = dict(rec)

    monkeypatch.setattr(tm, "_load_record", load)
    monkeypatch.setattr(tm, "_save_record", save)
    monkeypatch.setattr(tm, "_any_milestone_complete", lambda tid: False)
    monkeypatch.setattr(tm, "_CHUNK_GAP_S", 0)
    monkeypatch.setattr(tm, "_anchor_sync", lambda s: {"root": CUST_TS, "msg_id": CUST_TS,
                                                        "lang": "ar"})

    async def fake_raw(phone, chunk, channel, chat_id, *, reply_to=None, session=None):
        sent.append({"text": chunk, "reply_to": reply_to, "channel": channel})
        return f"ts{len(sent)}"

    async def fake_slack(recipient, chat, ts, name, remove=False):
        reactions.append((ts, name, remove))
        return state["react_ok"]

    async def fake_bridge(recipient, channel, chat, msg_id, emoji):
        bridge.append((msg_id, emoji))
        return state["react_ok"]

    async def fake_render(session, body):
        return body, "ar"

    async def fake_mark(*a, **k):
        return True

    monkeypatch.setattr(shared, "_wa_send_raw", fake_raw)
    monkeypatch.setattr(rs, "_slack_reaction", fake_slack, raising=False)
    async def fake_any(recipient, channel, chat, msg_id, emoji):   # every channel goes through the adapter
        if channel == "slack":
            return await fake_slack(recipient, chat, msg_id, emoji)
        return await fake_bridge(recipient, channel, chat, msg_id, emoji)
    monkeypatch.setattr(rs, "_bridge_reaction", fake_any)
    monkeypatch.setattr(rs, "mark", fake_mark)
    monkeypatch.setattr(tm, "_render", fake_render)
    return {"store": store, "sent": sent, "reactions": reactions, "bridge": bridge,
            "state": state}


def _session(channel="slack"):
    return {"id": "sess-e0153239", "phone": "U1", "channel": channel, "chat_id": "D0B2",
            "tenant_id": "t1", "data": {"anchor": {"root": CUST_TS, "msg_id": CUST_TS,
                                                   "lang": "ar", "channel": channel}}}


def _todo(i, text):
    return {"id": f"todo_{i}", "description": text}


def run(coro):
    return asyncio.run(coro)


def _added(env, ts):
    return [n for (t, n, rm) in env["reactions"] if t == ts and not rm]


def _removed(env, ts):
    return [n for (t, n, rm) in env["reactions"] if t == ts and rm]


# ── sequential ───────────────────────────────────────────────────────────


def test_reactions_target_todo_message_never_customer_message(env):
    s = _session()
    run(tm.start(s, "spec_1", _todo(0, T1), 0, 2))
    run(tm.finish(s, "spec_1", _todo(0, T1), 0, 2, {"ok": False, "error": "x"}))
    assert env["reactions"]
    assert all(ts == "ts1" for (ts, _n, _r) in env["reactions"])
    assert not any(ts == CUST_TS for (ts, _n, _r) in env["reactions"])


# ── parallel (DAG) ───────────────────────────────────────────────────────

def test_parallel_todos_each_get_their_own_message(env):
    s = _session()

    async def flow():
        await asyncio.gather(tm.start(s, "spec_p", _todo(0, T1), 0, 2),
                             tm.start(s, "spec_p", _todo(1, T2), 1, 2))
        await asyncio.gather(
            tm.finish(s, "spec_p", _todo(1, T2), 1, 2, {"ok": True, "milestones": [{"ok": True}]}),
            tm.finish(s, "spec_p", _todo(0, T1), 0, 2, {"ok": False}))
    run(flow())
    assert len(env["sent"]) == 2
    ts0, ts1 = env["store"]["todo_0"]["ts"], env["store"]["todo_1"]["ts"]
    assert ts0 != ts1
    assert _added(env, ts0)[-1] == "x"
    assert _added(env, ts1)[-1] == "white_check_mark"


def test_restarting_todo_does_not_post_twice(env):
    s = _session()

    async def flow():
        await asyncio.gather(*[tm.start(s, "spec_p", _todo(0, T1), 0, 1) for _ in range(3)])
    run(flow())
    assert len(env["sent"]) == 1


# ── failure / manual / skipped ───────────────────────────────────────────


def test_manual_step_shows_raised_hand(env):
    s = _session()
    run(tm.start(s, "spec_1", _todo(0, T1), 0, 1))
    parked = {"ok": False, "milestones": [{"ok": False, "awaiting_approval": True}]}
    run(tm.finish(s, "spec_1", _todo(0, T1), 0, 1, parked))
    assert _added(env, "ts1")[-1] == "raised_hand"
    assert tm.status_for_result({"ok": True, "manual_step": True}) == tm.MANUAL
    assert tm.status_for_result({}, {"data": {"kind": "manual"}}) == tm.MANUAL


def test_skipped_status(env):
    assert tm.status_for_result({"ok": True, "note": "no executable milestones",
                                 "milestones": []}, any_complete=False) == tm.SKIPPED
    assert tm.status_for_result({"ok": True, "note": "no executable milestones",
                                 "milestones": []}, any_complete=True) == tm.DONE
    s = _session()
    run(tm.start(s, "spec_1", _todo(0, T1), 0, 1))
    run(tm.set_status(s, "spec_1", "todo_0", 0, tm.SKIPPED, total=1, force=True))
    assert _added(env, "ts1")[-1] == "black_right_pointing_double_triangle_with_vertical_bar"


def test_terminal_is_not_regressed_by_late_beat(env):
    s = _session()
    run(tm.start(s, "spec_1", _todo(0, T1), 0, 1))
    run(tm.finish(s, "spec_1", _todo(0, T1), 0, 1, {"ok": True, "milestones": [{"ok": True}]}))
    n = len(env["reactions"])
    assert run(tm.set_status(s, "spec_1", "todo_0", 0, tm.VERIFYING)) is False
    assert len(env["reactions"]) == n


def test_finish_posts_message_for_todo_that_never_started(env):
    s = _session()
    run(tm.finish(s, "spec_1", _todo(0, T1), 0, 1,
                  {"ok": True, "note": "no executable milestones", "milestones": []}))
    assert len(env["sent"]) == 1 and T1 in env["sent"][0]["text"]
    assert env["store"]["todo_0"]["status"] in (tm.SKIPPED, tm.DONE)


def test_manual_step_todo_posted_with_hand(env):
    todo = {"id": "todo_1", "description": "Set the Redis connection string in the hosting console",
            "data": {"manual_step": True}}
    run(tm.finish(_session(), "spec_1", todo, 1, 2,
                  {"ok": True, "note": "no executable milestones", "milestones": []}))
    assert env["sent"][0]["text"].startswith("✋ الخطوة 2 من 2: Set the Redis")
    assert env["store"]["todo_1"]["status"] == tm.MANUAL
    assert _added(env, "ts1") == ["raised_hand"]


def test_todo_text_strips_ids_keeps_full_text():
    t = tm.todo_text({"description": "First line " + "word " * 300 + "\n\nSecond paragraph"})
    assert "…" not in t and t.endswith("Second paragraph") and "\n\n" in t


# ── recovery ─────────────────────────────────────────────────────────────


def test_close_out_marks_recorded_results_only(env):
    s = _session()
    run(tm.start(s, "spec_1", _todo(0, T1), 0, 3))
    run(tm.start(s, "spec_1", _todo(1, T2), 1, 3))
    completed = [{"idx": 0, "ok": False, "error": "e"}, {"idx": 0, "ok": False, "error": "e2"}]
    n = run(tm.close_out(s, "spec_1", ["todo_0", "todo_1", "todo_2"], completed,
                         exclude_idx=2, total=3))
    assert n == 1
    assert env["store"]["todo_0"]["status"] == tm.FAILED
    assert env["store"]["todo_1"]["status"] == tm.WORKING     # still running → untouched


def test_mark_current_uses_bound_todo(env):
    s = _session()

    async def flow():
        await tm.start(s, "spec_1", _todo(0, T1), 0, 1)
        await tm.mark_current(tm.VERIFYING)
    run(flow())
    assert _added(env, "ts1") == ["gear", "test_tube"]


# ── other channels / fallbacks ───────────────────────────────────────────

def test_whatsapp_reaction_on_todo_message(env, monkeypatch):
    import identity.resolver as _ir
    monkeypatch.setattr(_ir, "is_known_user", lambda p: True)
    s = _session("whatsapp")
    run(tm.start(s, "spec_1", _todo(0, T1), 0, 1))
    run(tm.finish(s, "spec_1", _todo(0, T1), 0, 1, {"ok": True, "milestones": [{"ok": True}]}))
    assert env["bridge"] == [("ts1", "⚙️"), ("ts1", "✅")]
    assert env["sent"][0]["reply_to"] == CUST_TS


def test_telegram_terminal_text_fallback_when_reaction_unavailable(env):
    env["state"]["react_ok"] = False
    s = _session("telegram")
    run(tm.start(s, "spec_1", _todo(0, T1), 0, 2))
    run(tm.finish(s, "spec_1", _todo(0, T1), 0, 2, {"ok": True, "milestones": [{"ok": True}]}))
    assert [m["text"] for m in env["sent"]][-1] == "✅ الخطوة 1 من 2"
    assert env["store"]["todo_0"]["status"] == tm.DONE


def test_step_label_languages():
    assert tm.step_label(0, 2, "ar") == "الخطوة 1 من 2"
    assert tm.step_label(1, 3, "en") == "Step 2 of 3"
    assert tm.step_label(0, 1, "xx") == "Step 1 of 1"
    assert tm.compose("x", 0, 2, "en") == "⚙️ Step 1 of 2: x"


def test_step_message_is_not_a_status_bubble():
    # the per-todo message must never be swallowed by the status catalogue
    for lang in ("ar", "en"):
        st, sup, _f = rs.classify(tm.compose(T1, 0, 2, lang))
        assert not sup


def test_render_is_audience_aware(monkeypatch):
    from v2 import audience as aud
    seen = {}

    async def fake_render(text, *, lang="en", level=aud.TECHNICAL, project_names=()):
        seen.update(text=text, lang=lang, level=level)
        return "PLAIN " + text

    monkeypatch.setattr(aud, "level_for", lambda phone, tenant=None: aud.NON_TECHNICAL)
    monkeypatch.setattr(aud, "render", fake_render)
    out, lang = run(tm._render(_session(), T1))
    assert out == "PLAIN " + T1 and lang == "ar"
    assert seen["level"] == aud.NON_TECHNICAL and seen["text"] == T1
