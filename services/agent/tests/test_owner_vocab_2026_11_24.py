"""Owner chat in the owner's own words + plan from the whole request + no English lines left in a translated card
(owner 2026-11-24, spec_6c22aa7fa587461c). , spec-request-full, translate-mixed-lines."""
import asyncio

import pytest

from v2 import owner_vocab as ov

OWNER = ("*بدّي حسّن صفحة الدفع بالفانلز.*\n*٢. العرض الإضافي جنب الطلب (order bump)*\n"
         "*٣. الكوبونات* صفحة باللوحة أعمل منها كوبون\n• على أيّا فانل أو منتج بيصلح.")
CLARIFIER = (":thinking_face: سؤال سريع، خلّينا نعمل هالشي صح:\n\n"
             "1. لما الزبون يستخدم كوبون ويختار كمان العرض الإضافي ('طلبية عرض إضافي')، الخصم لازم ينطبق بس على "
             "المنتج الأساسي؟\n"
             "2. بالنسبة لكوبون ينطبق على 'منتج'، لازم يشتغل لما هاد المنتج ينباع بأي قمع المبيعات، ولا بس "
             "بالقمع المبيعات اللي تختارها؟\n\nجاوب باختصار، والوكيل رح يكمل الباقي.")


@pytest.fixture(autouse=True)
def _flags_on(monkeypatch):
    monkeypatch.setattr(ov, "on", lambda tenant_id="": True)


def test_owner_forms_found():
    f = ov.owner_forms(OWNER)
    assert f["funnel"][0] == "فانل" and f["order_bump"][0] == "عرض إضافي" and f["coupon"][0] == "كوبون"


def test_clarifier_uses_owner_words():
    out = ov.align(CLARIFIER, OWNER)
    assert "قمع" not in out and "بأي فانل،" in out and "بالفانل اللي" in out
    assert "طلبية" not in out and "('" not in out and "'منتج'" not in out
    assert "الوكيل" not in out and "وأنا بكمّل الباقي" in out


def test_msa_footer_and_proclitics():
    out = ov.align("_أجب باختصار، والوكيل سيكمل الباقي._\nللقمع ولقمع المبيعات والقمعات كلها هنا", OWNER)
    assert "وأنا سأكمل الباقي" in out
    assert "للفانل" in out and "ولفانل" in out and "والفانلز" in out


def test_owner_own_rendering_is_kept():
    owner = "بدّي عدّل القمع تبع المبيعات"
    assert ov.align("رح عدّل القمع هلّق، وبعدين القمع التاني", owner) == "رح عدّل القمع هلّق، وبعدين القمع التاني"


def test_no_owner_text_only_self_reference():
    out = ov.align(CLARIFIER, "")
    assert "قمع المبيعات" in out and "الوكيل" not in out


def test_code_link_and_english_lines_untouched():
    txt = "شوف \x60القمع\x60 هون\nhttps://x.y/قمع المبيعات/\nThe agent will continue"
    assert ov.align(txt, OWNER) == txt


def test_flag_off_is_identity(monkeypatch):
    monkeypatch.setattr(ov, "on", lambda tenant_id="": False)
    assert ov.for_session(CLARIFIER, {"data": {"original_text": OWNER}}) == CLARIFIER


def test_for_session_reads_owner_text():
    s = {"id": "clar_x", "tenant_id": "t", "data": {"original_text": OWNER}}
    assert "قمع" not in ov.for_session(CLARIFIER, s)
    s2 = {"id": "clar_y", "tenant_id": "t", "data": "{}", "messages": [{"role": "user", "text": OWNER}]}
    assert "قمع" not in ov.for_session(CLARIFIER, s2)


def test_last_mile_applies_vocab(monkeypatch):
    from v2 import owner_dialect_guard as g

    async def _guard(text, **_k):
        return text
    monkeypatch.setattr(g, "guard", _guard)
    monkeypatch.setattr(g, "names_for", lambda tid: ())
    s = {"id": "clar_z", "tenant_id": "", "data": {"original_text": OWNER}}
    out = asyncio.run(g.last_mile(CLARIFIER, s))
    assert "قمع" not in out and "الوكيل" not in out


def test_i18n_clarifier_frame_has_no_agent_word():
    from i18n.strings import t
    assert "الوكيل" not in t("clarification_footer", "ar") and "الوكيل" not in t("clarification_header", "ar")


# ── spec-request-full ──────────────────────────────────────────────────────────────────────────────────────────
FULL = "أ" * 20 + " " + "طلب طويل جداً " * 140          # > 500 chars
ANSWERED = FULL + "\n> ١. الخصم على المنتج الأساسي بس."


def _session(seed: str):
    return {"id": "clar_1", "tenant_id": "t", "data": {"original_text": FULL},
            "messages": [{"role": "user", "text": seed}, {"role": "user", "text": ANSWERED}]}


def test_spec_request_keeps_full_clarified_text(monkeypatch):
    from v2 import request_scope as rs
    monkeypatch.setattr(rs, "_full_on", lambda tenant_id="": True)
    monkeypatch.setattr(rs, "with_followups", lambda s, t: t)
    monkeypatch.setattr(rs, "_followups", lambda s: [])
    out = rs.spec_request_for(_session(FULL[:500]), ANSWERED)
    assert out.strip() == ANSWERED.strip()


def test_spec_request_short_reply_gets_full_original(monkeypatch):
    from v2 import request_scope as rs
    monkeypatch.setattr(rs, "_full_on", lambda tenant_id="": True)
    monkeypatch.setattr(rs, "with_followups", lambda s, t: t)
    monkeypatch.setattr(rs, "_followups", lambda s: [])
    s = {"id": "c", "tenant_id": "t", "data": {"original_text": FULL},
         "messages": [{"role": "user", "text": FULL[:500]}, {"role": "user", "text": "نعم"}]}
    assert rs.spec_request_for(s, "نعم").strip() == FULL.strip()


def test_spec_request_flag_off_previous_behaviour(monkeypatch):
    from v2 import request_scope as rs
    monkeypatch.setattr(rs, "_full_on", lambda tenant_id="": False)
    monkeypatch.setattr(rs, "with_followups", lambda s, t: t)
    monkeypatch.setattr(rs, "_followups", lambda s: [])
    assert rs.spec_request_for(_session(FULL[:500]), ANSWERED).strip() == FULL[:500].strip()


def test_seed_text_not_cut(monkeypatch):
    from clarification import state
    from v2 import request_scope as rs
    monkeypatch.setattr(rs, "_full_on", lambda tenant_id="": True)
    assert state._seed_text(FULL, "t") == FULL
    monkeypatch.setattr(rs, "_full_on", lambda tenant_id="": False)
    assert len(state._seed_text(FULL, "t")) == 500


# ── translate-mixed-lines ──────────────────────────────────────────────────────────────────────────────────────
CARD = ("هاي خطتي لـ: تحسين صفحة الدفع بالفانلز\n"
        ":dart: Will change: Acme Main App (Acme/acmeapp)\n"
        "I'll do 2 things:\n"
        "  1. :hammer_and_wrench: عرض السعر والمجموع بالعملة عند فتح الصفحة — Acme Main App\n"
        "     ⚠️ Heads up: this one's higher-risk.\n"
        "     Done when: أول ما تنفتح صفحة الدفع بيطلع السعر\n"
        "  2. :hammer_and_wrench: الكوبون على المنتج الأساسي بس وعلى فانلز معيّنة، والخصم بيبيّن قبل الدفع، والمجموع "
        "بيتحدّث عطول، والرسائل كلها بالعربي ومفهومة للزبون عالموبايل، وما بينسحب من الزبون مرّتين أبداً\n"
        "Reply ✅ to go, 📝 to tweak, or ❌ to cancel.")


def test_english_lines_found():
    from v2.language_layer import english_lines
    assert english_lines(CARD, "ar") == [1, 2, 4, 7]


def test_mixed_card_english_lines_translated(monkeypatch):
    from v2 import language_layer as ll
    assert ll._already_in_target(ll._protect_code(CARD)[0], "ar")
    monkeypatch.setattr(ll, "_mixed_lines_on", lambda: True)
    seen = []
    real = ll._translate_from_english_raw

    async def fake(text, lang):
        if ll._already_in_target(ll._protect_code(text)[0], lang):
            return await real(text, lang)
        seen.append(text)
        return "\n".join("مترجم" for _ in text.split("\n"))
    monkeypatch.setattr(ll, "_translate_from_english_raw", fake)
    out = asyncio.run(real(CARD, "ar"))
    lines = out.split("\n")
    assert lines[0] == CARD.split("\n")[0] and lines[3] == CARD.split("\n")[3]
    assert lines[1] == lines[2] == lines[4] == lines[7] == "مترجم"
    assert len(seen) == 1 and "I'll do 2 things:" in seen[0]


def test_mixed_flag_off_keeps_card(monkeypatch):
    from v2 import language_layer as ll
    monkeypatch.setattr(ll, "_mixed_lines_on", lambda: False)
    assert asyncio.run(ll._translate_from_english_raw(CARD, "ar")) == CARD


# ── step-plain-text ────────────────────────────────────────────────────────────────────────────────────────────
def test_step_plain_uses_done_when(monkeypatch):
    from v2 import step_plain as sp
    monkeypatch.setattr(sp, "on", lambda tenant_id="": True)
    todo = {"id": "todo_x", "data": {"done_when": "فتح صفحة الدفع ما بينشئ أي طلب دفع، بس عند «ادفع»."}}
    t, d = sp.for_owner("Checkout-pane: إنشاء طلب الدفع عند «ادفع»",
                        "بيناديوا beginCheckout() وبينشئوا PaymentIntent قبل الدفع.", todo)
    assert t == "إنشاء طلب الدفع عند «ادفع»" and d == todo["data"]["done_when"]


def test_step_plain_strips_code_without_done_when(monkeypatch):
    from v2 import step_plain as sp
    monkeypatch.setattr(sp, "on", lambda tenant_id="": True)
    _t, d = sp.for_owner("عرض السعر", "عقد apply-coupon مش متطابق بين الفرونت (funnelSession + couponCode) والباك "
                         "وسعر العرض بيظهر (+{{bumpAmount}}) بلا عملة.", {})
    assert not sp.code_terms(d) and "مش متطابق" in d and "(" not in d


def test_step_plain_keeps_plain_text_and_flag_off(monkeypatch):
    from v2 import step_plain as sp
    monkeypatch.setattr(sp, "on", lambda tenant_id="": True)
    assert sp.for_owner("Backend only", "رسالة «صار في مشكلة» تبقى.", {}) == ("Backend only", "رسالة «صار في مشكلة» تبقى.")
    monkeypatch.setattr(sp, "on", lambda tenant_id="": False)
    assert sp.for_owner("Checkout-pane: عرض", "beginCheckout() هون", {}) == ("Checkout-pane: عرض", "beginCheckout() هون")


# ── serial-topo-order ──────────────────────────────────────────────────────────────────────────────────────────
def test_serial_order_respects_declared_prerequisite(monkeypatch):
    from v2 import dag_builder as db_
    edges = {1: {0, 4}, 2: {0, 1}, 3: {0, 1, 2}, 6: {5}}
    order = db_.serial_order(10, edges)
    assert order == [0, 4, 1, 2, 3, 5, 6, 7, 8, 9]


# ── migration-auto-repair / card-owner-guards ───────────────────────────────────────────────────────────────
def test_migration_auto_repair_fixes_quietly_no_message():
    from v2 import migration_owner as mo
    sent, calls = [], []

    async def run(spec_id, project_id, **k):
        calls.append(k)
        return {"results": [{"ok": True, "how": "handwrite"}]}

    async def send(t):
        sent.append(t)
    assert asyncio.run(mo.auto_repair("spec_x", send, run=run)) == "fixed"
    assert sent == [] and calls[0]["notify"] is False and calls[0]["trigger"] == "auto"


def test_migration_auto_repair_retries_then_one_plain_line():
    from v2 import migration_owner as mo
    sent, n = [], []

    async def run(spec_id, project_id, **k):
        n.append(1)
        return {"results": [{"ok": False, "why": "build_failed"}]}

    async def send(t):
        sent.append(t)
    assert asyncio.run(mo.auto_repair("spec_x", send, run=run)) == "failed"
    assert len(n) == mo.AUTO_TRIES and sent == [mo.AUTO_FAILED_EN]
    assert "[" not in sent[0] and "migration" not in sent[0].lower() and "Designer" not in sent[0]


def test_surface_auto_never_sends_a_card(monkeypatch):
    from v2 import migration_owner as mo
    monkeypatch.setattr(mo, "auto_repair_on", lambda *a, **k: True)
    started = []
    monkeypatch.setattr(mo, "_auto_repair_start", lambda sid, send, payload=None: started.append(sid) or "auto")
    sent = []

    async def send(t):
        sent.append(t)
    got = asyncio.run(mo.surface({"spec_id": "spec_x", "card": True, "items": [{"project_id": "p", "owed": False}]},
                                 "ar", send))
    assert got == "auto" and started == ["spec_x"] and sent == []


def test_card_guard_cleans_text_and_labels(monkeypatch):
    import flags.service as fs
    from chat import ui
    monkeypatch.setattr(fs, "env_or_flag", lambda name, default, **k: "on")
    from v2 import owner_dialect_guard as g

    async def _guard(text, **_k):
        return text
    monkeypatch.setattr(g, "guard", _guard)
    o = ui.Origin(tenant_id="", user_id="u", channel="slack", phone="", chat_id="D1", lang="ar")
    p = {"kind": "owner_request", "text": "جاوب باختصار، والوكيل رح يكمل الباقي.", "options": [{"key": "a", "label": "✍️ I'll ضيف it myself"}]}
    from chat import card_guard
    out = asyncio.run(card_guard.owner_safe(o, p))
    assert "الوكيل" not in out["text"] and " it " not in out["options"][0]["label"]



def test_auto_repair_once_per_evidence(monkeypatch):
    from v2 import migration_owner as mo
    store = {}
    monkeypatch.setattr(mo, "_analysis", lambda sid: dict(store))
    monkeypatch.setattr(mo, "_mark", lambda sid, k, v: store.__setitem__(k, v))
    ran = []

    async def fake(spec_id, send):
        ran.append(spec_id)
        return "fixed"
    monkeypatch.setattr(mo, "auto_repair", fake)
    payload = {"spec_id": "spec_x", "items": [{"project_id": "p", "owed": False}]}

    async def go():
        a = mo._auto_repair_start("spec_x", None, payload)
        await asyncio.sleep(0)
        b = mo._auto_repair_start("spec_x", None, payload)
        return a, b
    assert asyncio.run(go()) == ("auto", "suppressed") and ran == ["spec_x"]



# ── journey-test-config ────────────────────────────────────────────────────────────────────────────────────────
def test_journey_unconfigured_secret_is_not_a_code_bug(monkeypatch):
    from v2.journey import self_repair as sr
    monkeypatch.setattr(sr, "_flag", lambda name, default="on", tenant_id="": "on")
    det = ("POST /v1/funnel-payments/apply-coupon → HTTP 500: Stripe:Funnel:SecretKey is not configured for mode "
           "'test'.")
    p = sr.parse_step(det)
    assert sr.unconfigured_secret(p) == "Stripe:Funnel:SecretKey"
    rec = {"rows": [{"journey": "j1", "actor": "owner", "ok": False,
                     "steps": [{"id": "s1", "ok": False, "detail": det}]}]}
    tri = sr.triage(rec, pr_repos={"acmev1"}, back_repos={"acmev1"})
    assert tri[0]["category"] == sr.UNCONF
    new, dropped = sr.rewrite([{"id": "j1", "actor": "owner", "steps": [{"id": "s1"}]}], tri)
    assert new == [] and dropped[0]["action"] == "dropped"


def test_journey_real_500_stays_code_bug(monkeypatch):
    from v2.journey import self_repair as sr
    monkeypatch.setattr(sr, "_flag", lambda name, default="on", tenant_id="": "on")
    for det in ("POST /x → HTTP 500: Object reference not set to an instance of an object.",
                "POST /x → HTTP 500: Coupon:Name is not configured"):
        rec = {"rows": [{"journey": "j1", "actor": "owner", "ok": False, "steps": [{"id": "s1", "ok": False,
                                                                                    "detail": det}]}]}
        assert sr.triage(rec, pr_repos={"x"}, back_repos={"x"})[0]["category"] == sr.CODE



# ── mig-ready-gated ────────────────────────────────────────────────────────────────────────────────────────────
def test_migration_fix_does_not_mark_ready_while_other_holds(monkeypatch):
    import flags.service as fs
    import v2.spec as vspec
    from v2 import migration_followup as mf
    from v2.orchestration import pr_ready_gate as prg
    from v2.orchestration import success_gate as sg
    monkeypatch.setattr(fs, "env_or_flag", lambda name, default, **k: "on")
    monkeypatch.setattr(vspec, "get_spec", lambda sid: {"id": sid, "analysis": {}})
    monkeypatch.setattr(sg, "_analysis", lambda sp: {})
    monkeypatch.setattr(prg, "decide", lambda an, **k: {"ready": False, "reasons": [{"kind": "journey_failed"}]})
    assert mf._gate_allows_ready({"id": "s"}, {"pr_url": "u", "project_id": "p"}) is False
    monkeypatch.setattr(prg, "decide", lambda an, **k: {"ready": False, "reasons": [{"kind": "needs_migration"}]})
    assert mf._gate_allows_ready({"id": "s"}, {"pr_url": "u", "project_id": "p"}) is True
