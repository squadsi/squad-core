"""sq-chat-todos-restore (owner 2026-11-22 09:58 UTC): the minimal owner chat (03933319) went too far — it hid the
step / todo progress DURING the work. She only wanted the talk AFTER the work cut. owner-chat-todos-visible
(default on): while the request works (plan approved → steps → PR opened) every progress post reaches the chat as
before 03933319; once finalize builds the result (mark_finished) or the spec is final, only the short final message,
the merge line and questions reach the chat — the rest goes to the PR comment.
"""
import asyncio

import pytest

from v2 import owner_minimal as om

SSO = "https://github.com/Acme/sso/pull/56"
APP = "https://github.com/Acme/acmeapp/pull/141"


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    pass


def _run(c):
    return asyncio.run(c)


class Env:
    def __init__(self, monkeypatch, spec):
        from v2 import request_anchor as ra
        self.diverted = []
        self.spec = spec
        monkeypatch.setattr(ra, "resolve_session_sync", lambda r, c, ch: {"id": "s1", "tenant_id": "t1"})
        monkeypatch.setattr(om, "live_spec", lambda s: self.spec or None)
        monkeypatch.setattr(om, "divert", lambda sp, text, where="chat", **k: self.diverted.append((where, text)) or True)
        monkeypatch.setattr(om, "pr_urls_of", lambda sp: [SSO])


WORKING = {"id": "spec_1", "state": "executing", "session_id": "s1", "analysis": {}}
SETTLING = {"id": "spec_1", "state": "executing", "session_id": "s1",
            "analysis": {"owner_minimal": {"finished_at": 1.0}}}
DONE = {"id": "spec_1", "state": "completed_unverified", "session_id": "s1", "analysis": {}}

STEP = "⚙️ الخطوة 1 من 2: تصليح تسجيل الدخول بـ sso"
DURING = [STEP, "✅ الخطوة 1 من 2 خلصت — ⚠️ في طلب ما بيطابق الـAPI", "🔗 فتحنا طلب الدمج sso#56",
          "📋 الخطوات:\n✅ 1. تسجيل الدخول\n⏳ 2. التطبيق"]
AFTER = ["⏳ الشغل خلص — عم نعمل الفحوصات الأخيرة", "⏳ CI passed, but sso#56 stays a draft",
         "🧭 رحلات المستخدم: 0/2 ✅", "ما قدرنا نتأكد إنّ التصليح بيحلّ المشكلة.", "♻️ رجعنا كمّلنا الطلب بعد إعادة التشغيل"]


@pytest.mark.parametrize("text", DURING)
def test_progress_during_work_reaches_the_chat(monkeypatch, text):
    env = Env(monkeypatch, dict(WORKING))
    for ch in ("slack", "whatsapp", "telegram"):
        assert _run(om.gate("u1", text, ch, "C1")) == text
    assert env.diverted == []


def test_approved_not_yet_executing_is_also_during_work(monkeypatch):
    env = Env(monkeypatch, {**WORKING, "state": "approved"})
    assert _run(om.gate("u1", STEP, "slack", "C1")) == STEP
    assert env.diverted == []


@pytest.mark.parametrize("spec", [SETTLING, DONE])
@pytest.mark.parametrize("text", AFTER)
def test_post_finish_follow_ups_go_to_the_pr(monkeypatch, spec, text):
    env = Env(monkeypatch, dict(spec))
    assert _run(om.gate("u1", text, "slack", "C1")) is None
    assert env.diverted == [("chat", text)]


def test_questions_still_reach_the_chat_after_finish(monkeypatch):
    env = Env(monkeypatch, dict(DONE))
    q = "بدّك ندمج sso#56 هلّق؟"
    assert _run(om.gate("u1", q, "slack", "C1")) == q
    assert env.diverted == []


def test_finished_is_pure_on_state_and_mark():
    assert not om.finished(WORKING)
    assert not om.finished({**WORKING, "state": "approved"})
    assert om.finished(SETTLING)
    for st in ("completed", "completed_unverified", "partial_success", "failed", "no_changes_needed", "cancelled"):
        assert om.finished({**WORKING, "state": st})
    assert om.finished({**WORKING, "analysis": '{"owner_minimal": {"finished_at": 5}}'})   # jsonb as text


# ── step posts (todo_messages bypasses wa_send) ─────────────────────────────
def _step_env(monkeypatch, spec):
    import shared
    raw, diverted = [], []
    monkeypatch.setattr(om, "live_spec", lambda s: spec)
    monkeypatch.setattr(om, "divert", lambda sp, text, where="chat", **k: diverted.append((where, text)) or True)

    async def wa_raw(*a, **k):
        raw.append((a, k))
        return "ts1"
    monkeypatch.setattr(shared, "_wa_send_raw", wa_raw)
    monkeypatch.delenv("LOCAL_SHADOW_MODE", raising=False)
    return raw, diverted


def test_step_post_during_work_reaches_the_chat_in_the_request_thread(monkeypatch):
    from v2 import todo_messages as tm
    raw, diverted = _step_env(monkeypatch, dict(WORKING))
    monkeypatch.setattr(tm, "_anchor_sync", lambda s: {"root": "1700000000.1"})
    out = _run(tm._send_text({"id": "s1", "phone": "u1", "channel": "slack", "chat_id": "D1", "tenant_id": "t1"}, STEP))
    assert out == "ts1"
    assert diverted == []
    assert len(raw) == 1 and raw[0][0][1] == STEP and raw[0][1]["reply_to"] == "1700000000.1"


def test_step_post_after_finish_goes_to_the_pr(monkeypatch):
    from v2 import todo_messages as tm
    raw, diverted = _step_env(monkeypatch, dict(DONE))
    out = _run(tm._send_text({"id": "s1", "phone": "u1", "channel": "slack", "chat_id": "D1", "tenant_id": "t1"}, STEP))
    assert out is None and raw == [] and diverted == [("step", STEP)]


# ── the final stays short ───────────────────────────────────────────────────
def test_final_message_stays_short():
    t = om.final_message([SSO, APP], held=True, reason_kinds=["journey_failed", "awaiting_ci"], lang="ar",
                         dialect="levantine")
    assert t.splitlines() == ["⚠️ خلص بس بدّه مراجعة", f"• {SSO}", f"• {APP}", "رحلة المستخدم فشلت — التفاصيل بالـPR"]
    assert om.final_message([SSO], held=False, lang="ar").splitlines() == ["✅ خلص", f"• {SSO}"]


# ── the mark: set at finalize, cleared when the same spec executes again ────
class Store:
    def __init__(self, an):
        self.spec = {"id": "spec_1", "state": "executing", "analysis": an}

    def get(self, sid):
        return self.spec

    def upd(self, sid, analysis=None, **k):
        self.spec["analysis"] = {**self.spec["analysis"], **(analysis or {})}


def test_mark_and_clear_finished_keep_the_rest_of_the_state():
    s = Store({"owner_minimal": {"pending": [{"h": "x"}]}, "other": 1})
    om.mark_finished("spec_1", get_spec=s.get, update_spec=s.upd)
    assert om.finished(s.spec)
    assert s.spec["analysis"]["owner_minimal"]["pending"] == [{"h": "x"}] and s.spec["analysis"]["other"] == 1
    om.clear_finished("spec_1", get_spec=s.get, update_spec=s.upd)
    assert not om.finished(s.spec)
    assert s.spec["analysis"]["owner_minimal"] == {"pending": [{"h": "x"}]}


def test_clear_without_mark_writes_nothing():
    s = Store({})
    calls = []
    om.clear_finished("spec_1", get_spec=s.get, update_spec=lambda *a, **k: calls.append(a))
    assert calls == []


def test_mark_never_raises():
    def boom(*a, **k):
        raise RuntimeError("db down")
    om.mark_finished("spec_1", get_spec=boom, update_spec=boom)
    om.clear_finished("spec_1", get_spec=boom, update_spec=boom)


def test_finalize_marks_before_the_result_card_and_executes_clear():
    import inspect

    from v2.orchestration import spec_orchestrator, spec_pipeline, spec_pipeline_v2
    src = inspect.getsource(spec_pipeline_v2._finalize_per_todo_pipeline_v2_body)
    assert src.index(".mark_finished(_spec_id_for_gate)") < src.index("_rcs.open_box(")
    assert src.index("_open_pr_after_final_approval_with_retry(") < src.index(".mark_finished(")   # PRs open first
    assert ".clear_finished(" in inspect.getsource(spec_pipeline)
    assert ".clear_finished(" in inspect.getsource(spec_orchestrator)
