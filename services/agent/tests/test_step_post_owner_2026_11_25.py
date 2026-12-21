"""step-post-owner / step-post-order (owner 2026-11-25, Acme follow-up spec_79a55c5f7c6e454f).

Live: the eight «⚙️ الخطوة N من 8» posts in the request thread were the planner's MSA brief with internals («نقاط إدارة»,
«توكن مستخدم بدور مدير», «حاسب الضريبة», «الخلفية», «نقطة عرض السعر») and arrived 2, 3, 6, 7, 4, 5, 8 (parallel layers)."""
from __future__ import annotations

import asyncio

import pytest

import shared
from v2 import owner_gate as og
from v2 import request_status as rs
from v2 import step_post_owner as spo
from v2 import todo_messages as tm
from v2 import translate_polish as tp

CUST_TS = "1795576078.061359"

# the live plan (titles / descriptions / «done when» exactly as stored on spec_79a55c5f7c6e454f's todos)
LIVE = [
    ("Main App: إنشاء طلب الدفع عند الضغط على «ادفع» فقط",
     "في صفحة الدفع بالتطبيق الرئيسي، يُنشأ طلب الدفع حالياً بمجرد فتح الصفحة (عند وجود بريد مُعبّأ مسبقاً أو بعد إدخال "
     "البريد) وقبل ضغط «ادفع». الإصلاح في مكانه: إزالة الاستدعاء التلقائي عند فتح الصفحة وإيقاف إنشاء الطلب عند إدخال "
     "البريد، وعرض نموذج بطاقة Stripe بوضع الدفع المؤجّل بالمبلغ والعملة القادمين من عرض السعر الموجود.",
     "فتح صفحة الدفع (مع بريد مُعبّأ أو بدونه) لا يُنشئ أي طلب دفع، ويُنشأ طلب واحد فقط عند الضغط على «ادفع» ويُعاد "
     "استعماله عند إعادة المحاولة."),
    ("V1: نموذج الكوبون (تاريخ البداية والمنتج) ونقاط إدارة الكوبونات",
     "نموذج الكوبون موجود ويحوي الكود ونوع الخصم والقيمة وحدّ الاستعمال وتاريخ الانتهاء والفانل. يلزم إكماله في مكانه "
     "بإضافة تاريخ البداية وربط اختياري بمنتج، وإضافة نقاط إدارة لإنشاء الكوبون وتعديله وعرض قائمته، محمية بنفس حماية "
     "نقاط إدارة الفانل الأخرى (توكن مستخدم بدور مدير). يُرفض الكوبون قبل تاريخ بدايته برسالة عربية واضحة عند تطبيقه في "
     "الدفع.",
     "يمكن إنشاء كوبون وتعديله وعرض قائمة الكوبونات بالكود ونوع الخصم وتاريخي البداية والنهاية وحدّ الاستعمال والفانل أو "
     "المنتج، ويُرفض الكوبون قبل بدايته برسالة عربية."),
    ("V1: ضريبة القيمة المضافة كإعداد على مستوى الأكاديمية",
     "الضريبة حالياً (تفعيل، نسبة، شاملة أو مضافة) محفوظة لكل فانل، والمطلوب أن تكون إعداداً للأكاديمية. إضافة إعداد "
     "أكاديمية للضريبة مع نقطتي قراءة وحفظ محميتين بتوكن مدير، وجعل حاسب الضريبة والإيصال وتقارير المبيعات تقرأ من هذا "
     "الإعداد.",
     "عند تفعيل الضريبة في إعدادات الأكاديمية تُحتسب على كل الفانلز بالنسبة والنمط المحددين، وعند تعطيلها (الافتراضي) "
     "تبقى المبالغ كما كانت تماماً."),
    ("V1: توسيع عرض السعر ليشمل الضريبة والمجموع",
     "نقطة عرض السعر عند فتح صفحة الدفع تعيد المبلغ والعملة والسطور ومفتاح Stripe، لكنها لا تأخذ الضريبة في الحساب.",
     "عرض السعر يعيد السعر والضريبة والمجموع بالعملة، ويطابق المجموع المبلغ الذي يُدفع فعلاً."),
    ("Main App: عرض السعر والضريبة والمجموع في صفحة الدفع",
     "في صفحة الدفع تُعرض للزبون بالعربية وبالعملة ثلاثة أسطر واضحة ومناسبة للموبايل.",
     "عند تفعيل الضريبة تعرض صفحة الدفع السعر والضريبة والمجموع بالعملة قبل الدفع، وعند تعطيلها لا يتغيّر العرض."),
    ("Main App: صفحة الكوبونات في لوحة التحكّم",
     "إضافة صفحة «الكوبونات» في لوحة التحكّم. (ملاحظة: GET /v1/funnel-coupons تُنشئه الخطوة 2 من هذا الطلب — غير "
     "موجود حالياً، لا تبحث عنه في الكود.)",
     "من لوحة التحكّم يمكن إنشاء كوبون وتعديله وتظهر قائمة الكوبونات بحقولها الكاملة."),
    ("Main App: إعداد الضريبة في إعدادات الأكاديمية",
     "إضافة قسم في إعدادات الأكاديمية لتفعيل ضريبة القيمة المضافة.",
     "يمكن لصاحب الأكاديمية تفعيل الضريبة وتحديد نسبتها ونمطها من الإعدادات، وتبقى القيم محفوظة بعد إعادة الفتح."),
    ("Main App: عرض الكوبونات ومبيعاتها وضريبتها في تقارير الفانل",
     "الخلفية ترجع أصلاً لكل كوبون عدد مرات الاستعمال والخصم والمبيعات، ومبلغ الضريبة في تقرير الإيراد. المطلوب عرضها "
     "في تقارير الفانل بلوحة التحكّم.",
     "تقرير الفانل يعرض لكل كوبون عدد مرات استعماله ومبيعاته، ويعرض مبلغ الضريبة في ملخص المبيعات."),
]
INTERNALS = ("نقاط إدارة", "نقطة إدارة", "توكن", "بدور مدير", "حاسب الضريبة", "الخلفية", "نقطة عرض السعر", "نقطتي",
             "GET ", "/v1/", "ملاحظة:", "في مكانه")
# the owner-register pass (one model call in production): MSA «done when» → Levantine
LEV = {
    LIVE[1][2]: "فيك تعمل كوبون وتعدّله وتشوف قائمة الكوبونات بالكود ونوع الخصم وتاريخ البداية والنهاية وحدّ الاستعمال "
                "والفانل أو المنتج، والكوبون بينرفض قبل ما يبلّش برسالة بالعربي.",
}
START_ORDER = [0, 1, 2, 5, 6, 3, 4, 7]      # live: 1,2 | 3,6 | 7,4 | 5 | 8  (0-based)


def _todo(i: int) -> dict:
    t, d, dw = LIVE[i]
    return {"id": f"todo_{i}", "description": d, "data": {"title": t, "done_when": dw}}


def _session(channel: str = "slack") -> dict:
    return {"id": "sess_79a55c5f", "phone": "U0ALEX", "channel": channel, "chat_id": "C0ACAD", "tenant_id": "t_acad",
            "data": {"anchor": {"root": CUST_TS, "msg_id": CUST_TS, "lang": "ar", "channel": channel},
                     "original_text": "بدّي حسّن صفحة الدفع بالفانلز، مع صفحة كوبونات بلوحة التحكم وضريبة"}}


_LOOP = asyncio.new_event_loop()


def run(coro):
    """One loop for the whole file; the background in-order releases are drained after every call."""
    out = _LOOP.run_until_complete(coro)
    _LOOP.run_until_complete(tm.drain())
    return out


@pytest.fixture()
def env(monkeypatch):
    monkeypatch.delenv("LOCAL_SHADOW_MODE", raising=False)
    monkeypatch.setattr(spo, "GATE", spo.OrderGate())
    store: dict = {}
    sent: list = []
    reactions: list = []

    async def load(tid):
        return dict(store.get(tid) or {})

    async def save(tid, rec):
        store[tid] = dict(rec)

    async def fake_raw(phone, chunk, channel, chat_id, *, reply_to=None, session=None):
        sent.append({"text": chunk, "reply_to": reply_to})
        return f"ts{len(sent)}"

    async def fake_slack(recipient, chat, ts, name, remove=False):
        reactions.append((ts, name, remove))
        return True

    async def fake_mark(*a, **k):
        return True

    async def fake_render(session, body):
        return body, "ar"

    async def no_divert(*a, **k):
        return False

    monkeypatch.setattr(tm, "_load_record", load)
    monkeypatch.setattr(tm, "_save_record", save)
    monkeypatch.setattr(tm, "_seed_sync", lambda spec_id: [])
    monkeypatch.setattr(tm, "_any_milestone_complete", lambda tid: True)
    monkeypatch.setattr(tm, "_CHUNK_GAP_S", 0)
    monkeypatch.setattr(tm, "_anchor_sync", lambda s: {"root": CUST_TS, "msg_id": CUST_TS, "lang": "ar"})
    monkeypatch.setattr(tm, "_render", fake_render)
    monkeypatch.setattr(tm, "_session_lang", lambda s: "ar")
    monkeypatch.setattr(shared, "_wa_send_raw", fake_raw)
    monkeypatch.setattr(rs, "_slack_reaction", fake_slack, raising=False)

    async def fake_any(recipient, channel, chat, msg_id, emoji):   # every channel goes through the adapter
        return await fake_slack(recipient, chat, msg_id, emoji)
    monkeypatch.setattr(rs, "_bridge_reaction", fake_any)
    monkeypatch.setattr(rs, "mark", fake_mark)
    monkeypatch.setattr(tp, "arabic_dialect", lambda **k: "levantine")
    monkeypatch.setattr(og, "_llm_rewrite", lambda lines, label: [LEV.get(x, x) for x in lines])
    from v2 import owner_minimal as om
    monkeypatch.setattr(om, "divert_session", no_divert)
    return {"store": store, "sent": sent, "reactions": reactions}


def _step_no(text: str) -> int:
    import re
    return int(re.match(r"^\S+ الخطوة (\d+) من 8", text).group(1))


# ── text ──────────────────────────────────────────────────────────────────────────────────────────────────────
def test_live_step_texts_have_no_internals():
    for i in range(8):
        title, body = spo.owner_parts(LIVE[i][0], LIVE[i][1], _todo(i))
        txt = title + " " + body
        assert not any(w in txt for w in INTERNALS), (i, txt)
        assert body and len(body) <= 245
        assert not title.startswith(("Main App", "V1"))


def test_done_when_wins_and_internal_nouns_said_plainly():
    title, body = spo.owner_parts(LIVE[1][0], LIVE[1][1], _todo(1))
    assert title == "الكوبون (تاريخ البداية والمنتج) وإدارة الكوبونات"
    assert body == LIVE[1][2]                     # the line the owner approved on the plan card


def test_description_without_done_when_drops_internal_sentences():
    d3 = spo.plain_sentence(LIVE[2][1])
    assert d3.startswith("الضريبة حالياً") and "توكن" not in d3 and "حاسب" not in d3
    d8 = spo.plain_sentence(LIVE[7][1])
    assert d8.startswith("المطلوب عرضها في تقارير الفانل") and "الخلفية" not in d8
    assert spo.plain_sentence(LIVE[5][1]) == "إضافة صفحة «الكوبونات» في لوحة التحكّم."
    assert spo.plain_sentence("Add admin endpoints protected by the admin token. Owners can create coupons.") == \
        "Owners can create coupons."


def test_register_pass_uses_owner_layer():
    got = run(spo.in_register([LIVE[1][2]], "levantine", rewrite=lambda ls, lb: [LEV.get(x, x) for x in ls]))
    assert got == [LEV[LIVE[1][2]]]
    assert run(spo.in_register([LIVE[1][2]], "msa", rewrite=lambda ls, lb: ["x"])) == [LIVE[1][2]]   # MSA reader


def test_live_step_post_in_owner_dialect(env):
    run(tm.start(_session(), "spec_79a55c5f", _todo(1), 1, 8))
    run(tm.start(_session(), "spec_79a55c5f", _todo(0), 0, 8))
    text = next(m["text"] for m in env["sent"] if _step_no(m["text"]) == 2)
    assert text == ("⚙️ الخطوة 2 من 8: الكوبون (تاريخ البداية والمنتج) وإدارة الكوبونات\n\n" + LEV[LIVE[1][2]])
    assert not any(w in text for w in INTERNALS)


# ── order ─────────────────────────────────────────────────────────────────────────────────────────────────────


def test_held_post_released_at_end_of_run(env):
    s = _session()
    run(tm.start(s, "spec_end", _todo(0), 0, 8))
    run(tm.start(s, "spec_end", _todo(3), 3, 8))       # steps 2, 3 never start (cancelled run)
    assert [_step_no(m["text"]) for m in env["sent"]] == [1]
    assert run(tm.flush("spec_end")) == 1
    assert [_step_no(m["text"]) for m in env["sent"]] == [1, 4]


def test_skipped_lower_step_releases_the_next(env):
    s = _session()
    run(tm.start(s, "spec_skip", _todo(0), 0, 8))
    run(tm.start(s, "spec_skip", _todo(2), 2, 8))
    run(tm.set_status(s, "spec_skip", "todo_1", 1, tm.SKIPPED, total=8, force=True))   # no post for step 2
    assert [_step_no(m["text"]) for m in env["sent"]] == [1, 3]


def test_gate_late_release_and_restart_seed():
    g = spo.OrderGate()
    g.seed("s", [0, 1])
    assert g.may_post("s", 2) and not g.may_post("s", 3)
    g.hold("s", {"idx": 3, "todo_id": "t3"}, now=1000.0)
    assert g.release("s", now=1001.0) == []
    assert [x["idx"] for x in g.release("s", now=1000.0 + spo.hold_max_s() + 1)] == [3]
