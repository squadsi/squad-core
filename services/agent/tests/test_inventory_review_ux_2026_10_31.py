"""test_inventory_review_ux_2026_10_31 — the inventory review key-items card.

Owner live 2026-10-31 (Alex, blocked): the card was a raw numbered list of 10
file paths in English ("4. … Backend V1 · …/FunnelPaymentsController.cs — 💡 ➕
extend it"), "nothing is accepted in bulk", and ⏭️ Next / ✅ Finish review only
re-showed it. Now: grouped by product capability, in the user's language, ONE
primary action, finishing always allowed (undecided = Squad's recommendation,
said plainly), the next step stated; the project language follows the
conversation, not its last short Latin reply.

Synthetic fixtures only (no customer content).
"""
from __future__ import annotations

import asyncio

from initiatives import inventory_focus as ifc
from initiatives import lang as ilang

T, IID = "tenant_x", "ini_x1"
_FILES = [("Shop Backend V1", "API/Handlers/StripeWebhookHandler.cs", "webhook", "extend"),
          ("Shop Backend V1", "Services/PaymentsService.cs", "webhook", "extend"),
          ("Shop Main App", "src/app/payment/paypal/paypal.component.ts", "checkout_ui", "reuse"),
          ("Shop Backend V1", "API/Co…ller.cs", "integration", "extend"),
          ("Shop Backend V1", "API/Controllers/PaymentsController.cs", "webhook", "extend"),
          ("Shop Backend V1", "API/Commands/StripeWebhookCommand.cs", "webhook", "extend"),
          ("Shop Backend V1", "Services/IPayments.cs", "webhook", "extend"),
          ("Shop Backend V1", "Services/FunnelUpsellService.cs", "webhook", "extend"),
          ("Shop Backend V1", "Services/PaymentGateways.cs", "integration", "extend"),
          ("Shop Backend V1", "Services/PaypalPaymentService.cs", "integration", "extend")]


def _focus(**kw):
    return {"items": [{"n": i + 1, "key": f"k{i}", "file": f, "repo": r, "repo_title": r,
                       "role": ro, "health": "working", "proposed": p}
                      for i, (r, f, ro, p) in enumerate(_FILES)],
            "decisions": {}, "total": 411, **kw}


def test_groups_by_capability_at_most_five_and_short_repo_names():
    gs = ifc.groups(_focus())
    assert [g["key"] for g in gs] == ["stripe", "payment", "paypal", "upsell"]
    assert gs[0]["items"] == [1, 6] and 4 in gs[1]["items"]   # role-only file → payments core
    assert gs[2]["repos"] == ["Main App", "Backend V1"]
    many = _focus()
    for i, w in enumerate(("tamara", "tabby", "coupon", "invoice", "course", "email")):
        many["items"].append({"n": 11 + i, "key": f"m{i}", "file": f"x/{w}.ts", "repo": "Shop Main App",
                              "repo_title": "Shop Main App", "role": "service", "proposed": "reuse"})
    assert len(ifc.groups(many)) == ifc.MAX_GROUPS


def test_arabic_card_plain_words_no_paths_one_action_and_next_step():
    txt = ifc.render(_focus(), "ar").replace("\u200f", "")
    assert "💳 الدفع: Stripe" in txt and "PayPal" in txt and "Upsell" in txt
    assert "موجود بـ" in txt and "Main App" in txt and "Acad" not in txt
    assert "لقيت 411 جزء" in txt and "4 مجموعات" in txt
    for path in ("StripeWebhookHandler.cs", "paypal.component.ts", "Services/"):
        assert path not in txt
    assert "«✅ اعتمد توصيات Squad للكل»" in txt and "«✏️ غيّر واحد»" in txt and "«❓ سؤال»" in txt
    assert "أي شي ما بتغيّره بيمشي على توصية Squad" in txt
    assert "بعد ما تعتمد، Squad بيسكّر مراجعة الموجود وبيكمّل لـ*الخطة*" in txt
    assert "nothing is accepted in bulk" not in txt and "ما في قبول بالجملة" not in txt
    det = ifc.details(_focus(), "ar")
    assert "StripeWebhookHandler.cs" in det and "1️⃣ *Stripe*" in det


def test_accept_all_words_and_group_numbers():
    for w in ("اعتمد", "✅ اعتمد توصيات Squad للكل", "ok all", "OK", "موافق", "accept all",
              "approve", "تمام"):
        assert ifc.is_accept_all(w), w
    for w in ("1 extend", "2 ما نلمسه", "شو يعني", "done later please"):
        assert not ifc.is_accept_all(w), w
    f = _focus()
    got = ifc.parse_groups("3 ما نلمسه", f)
    assert got == {3: "avoid", 10: "avoid"}
    ifc.apply(f, got, user_id="u1")
    txt = ifc.render(f, "ar")
    assert "✅ قرارك: ⛔ ما نلمسه" in txt
    assert ifc.accept_rest(f, user_id="u1") == [1, 2, 4, 5, 6, 7, 8, 9]
    assert "✅ توصية Squad (معتمدة)" in ifc.render(f, "ar") and ifc.undecided(f) == []


def test_project_language_follows_the_conversation_not_its_last_short_reply():
    ini = {"charter_json": {"kickoff": {"lang": "en", "turns": [
        {"role": "user", "text": "العملاء"}, {"role": "squad", "text": "Which repo is the UI?"},
        {"role": "user", "text": "نحنا فعلا عنا كتير خطوات بالفانلز والمشكلة بترتيبها"},
        {"role": "user", "text": "Main App"}]}}}
    assert ilang.project(ini) == "ar"
    assert ilang.resolve(T, {"id": "u1", "lang": "en"}, ini) == "ar"
    assert ilang.project({"charter_json": {"kickoff": {"lang": "ar"}}}) == "ar"
    assert ilang.project({"charter_json": {"kickoff": {"turns": [
        {"role": "user", "text": "Please add a CSV export to the reports page"}]}}}) == "en"
    assert ilang.sticky("ar", "Main App") == "ar" and ilang.sticky("ar", "next") == "ar"
    assert ilang.sticky("ar", "ok all") == "ar"
    assert ilang.sticky("ar", "please switch everything to English now") == "en"
    assert ilang.sticky("en", "اعتمد") == "ar" and ilang.sticky("en", "ok") == "en"


def test_walk_buttons_on_the_key_items_card():
    from chat import cards
    from chat import guide_cards as gc
    st = {"topics": [{"kind": "summary"}, {"kind": "focus"}, {"kind": "dead"}], "idx": 1,
          "focus": _focus()}
    b = gc._walk_buttons(st)
    assert [x.key for x in b] == ["accept_all", "change", "ask", "details"]
    assert b[0].style == "primary" and b[1].needs_text and b[2].needs_text
    ar = [x.label for x in cards.localize_buttons(b, "ar")]
    assert ar == ["✅ اعتمد توصيات Squad للكل", "✏️ غيّر واحد", "❓ سؤال", "🔎 التفاصيل"]
    st["idx"] = 2
    assert [x.key for x in gc._walk_buttons(st)] == ["next", "done"]


def test_finished_lead_keeps_the_plain_default_line():
    from chat import guide_cards as gc
    txt = ("✅ سكّرنا المراجعة (قرار #9). 7 جزء صاروا كود المشروع، و0 انشالوا. الخطوة الجاية: "
           "التخطيط.\nℹ️ 8 من الأجزاء المهمة ماشيين على توصية Squad (ما غيّرتهم).")
    out = gc.finished_lead(txt, "ar")
    assert out.startswith("✅ خلصنا التشييك") and "ℹ️ 8 من الأجزاء المهمة" in out and "#9" not in out


def test_handle_accept_all_closes_the_review(monkeypatch):
    from initiatives import corrections, review, store
    from initiatives import review_state as rs
    rep = {"items": [{"key": f"k{i}", "file": f"src/StripeX{i}.ts", "repo": "a",
                      "repo_title": "Shop Main App", "role": "service", "health": "working",
                      "relevance": 0.9, "level": "file"} for i in range(4)],
           "summary": {"threshold": 0.5}, "version": 1}
    state = rs.new_state(rep, lang="ar", user_id="u1")
    ifc.attach(state, rep)
    state["idx"] = 1
    ini = {"id": IID, "status": "inventory_review", "charter_json": {"review": state}}
    monkeypatch.setattr(corrections, "overlaid_report", lambda t, i: (None, rep))
    monkeypatch.setattr(corrections, "is_accountable", lambda *a: True)
    monkeypatch.setattr(review, "save_state", lambda t, i, s: ini["charter_json"].update(review=s))
    monkeypatch.setattr(ifc, "record", lambda *a: 1)
    called = {}

    def fake_finish(**kw):
        called.update(kw)
        return "✅ سكّرنا المراجعة"
    monkeypatch.setattr(review, "finish_text", fake_finish)
    monkeypatch.setattr(store, "get", lambda t, i: ini)
    out = asyncio.run(review.handle(tenant_id=T, user={"id": "u1", "role": "owner"}, ini=ini,
                                    text="accept all", lang="ar"))
    assert out == ["✅ سكّرنا المراجعة"] and called["lang"] == "ar"
    f = ini["charter_json"]["review"]["focus"]
    assert ifc.undecided(f) == [] and all(d["default"] for d in f["decisions"].values())
