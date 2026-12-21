"""fusha3-squad (owner 2026-11-18, acmeapp#135): Arabic PR text (draft notice, hold text, journey
section) is wholly MSA; server error strings, commands and ids stay verbatim in code spans — never partly
translated."""
import asyncio
import re

import pytest

from v2 import pr_text_verbatim as pvt
from v2 import product_register as preg
from v2.journey import verdict as vd
from v2.orchestration import pr_ready_gate as prg

URL = "https://github.com/Acme/acmeapp/pull/135"
ERR = "HTTP 400: A non-empty request body is required.; command"
DETAIL = ("2 of 2 user journeys failed — first: owner-setup-funnel: setup-add-thank-you-step: "
          "POST /v1/funnels/1/steps → " + ERR)
RS = [{"kind": "journey_failed", "detail": DETAIL}, {"kind": prg.UNVERIFIED, "build": "toggle_off"}]
# what the live PR body carried (acmeapp#135, 2026-11-18)
LIVE_BAD = ("Pull request `acmeapp#135` يبقى في حالة مسودة لأن مسارًا من مسارات المستخدم فشل (فشل مساران — "
            "الأول: owner-setup-funnel: setup-add-thank-you-step: `POST /v1/funnels/1/steps` → HTTP 400: "
            "A non-empty request نص الرسالة is مطلوب.; أمر).\nالتالي: راجع الصفوف على هذه pull request.")
REC = {"status": "failed", "items": 2, "passed": 0, "stack": {"schema": "model", "tables": 443},
       "business_rules": {"rules": [{"id": "BR-1", "text": "The thank-you page shows a back button.",
                                     "level": "must", "test": "journey"}]},
       "rows": [{"ok": False, "actor": "owner", "journey": "owner-setup-funnel", "label": "", "key": "",
                 "title": "Owner builds a funnel with a thank-you page", "failed_step": "setup-add-thank-you-step",
                 "reason": "POST /v1/funnels/1/steps → " + ERR,
                 "steps": [{"id": "setup-add-thank-you-step", "ok": False, "detail": "x"}]},
                {"ok": False, "actor": "visitor", "journey": "visitor-thank-you-back-button", "label": "", "key": "",
                 "title": "Visitor reaches the thank-you page", "failed_step": "(owner)",
                 "reason": "not walked: the owner journey failed at setup-add-thank-you-step", "steps": []}]}
T = "`"
B = T


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    pass


def _run(c):
    return asyncio.run(c)


def _no_mix(text: str) -> None:
    """Arabic prose: no Arabic inside code, no run of 3 English words outside code."""
    assert not any(pvt.has_arabic(x) for x in pvt.spans(text)), text
    assert not re.search(r"[A-Za-z]+(?:[ \t]+[A-Za-z]+){2,}", pvt.prose(text)), pvt.prose(text)


# ── protect_detail ────────────────────────────────────────────────────────────
def test_protect_detail_wraps_error_tail_call_and_ids():
    out = pvt.protect_detail(DETAIL)
    assert T + ERR + T in out
    assert T + "POST /v1/funnels/1/steps" + T in out and T + "owner-setup-funnel" + T in out
    assert T + "setup-add-thank-you-step" + T in out


def test_protect_detail_stops_at_the_closing_paren_and_keeps_existing_code():
    out = pvt.protect_detail("x (GET /a → HTTP 404: Not Found); rest `keep me` here")
    assert "`HTTP 404: Not Found`); rest `keep me` here" in out and "`GET /a`" in out


@pytest.mark.parametrize("s", ["error TS2304: Cannot find name 'x'", "NullReferenceException: Object reference"])
def test_protect_detail_other_error_shapes(s):
    assert pvt.spans(pvt.protect_detail("build: " + s)) == [s]


def test_unbalanced_backtick_is_neutralised():
    out = pvt.protect_detail("say `hi")
    assert T not in out and "'hi" in out


# ── post-check ────────────────────────────────────────────────────────────────
def test_problems_catch_the_live_135_text():
    src = "\n".join(prg.sentences(URL, RS))
    bad = pvt.problems(src, LIVE_BAD)
    assert "span_lost" in bad and "error_fragment" in bad and "english_run" in bad


def test_problems_catch_arabic_inside_a_code_span():
    assert "arabic_in_code" in pvt.problems(T + ERR + T, "خطأ: `HTTP 400: نص مطلوب`")


def test_clean_msa_passes():
    src = "Pull request `a#1` stays a draft because `" + ERR + "`."
    out = "يبقى طلب الدمج `a#1` مسودةً بسبب `" + ERR + "`."
    assert pvt.problems(src, out) == []


def test_restore_puts_back_changed_spans_and_terms_become_msa():
    src = "A `" + ERR + "` and `a#1`."
    out = pvt.restore(src, "أ `HTTP 400: نص مطلوب` و`a#1`.")
    assert pvt.spans(out) == [ERR, "a#1"]
    assert pvt.msa_terms("Pull request `a#1` على هذه pull request") == "طلب الدمج `a#1` على طلب الدمج هذا"


# ── hold sentences / PR body ─────────────────────────────────────────────────
def test_english_hold_source_carries_the_error_in_code():
    s = "\n".join(prg.sentences(URL, RS))
    assert T + ERR + T in s and "`acmeapp#135`" in s


def test_msa_fallback_is_wholly_msa_with_verbatim_error():
    s = "\n".join(prg.sentences_msa(URL, RS))
    assert s.startswith("يبقى طلب الدمج `acmeapp#135`")
    assert T + ERR + T in s
    _no_mix(s)
    assert not preg.is_dialect(s), preg.markers(s)


def _after_gate(monkeypatch, translate):
    secs = []
    monkeypatch.setattr(prg, "enabled", lambda *_a: True)
    monkeypatch.setattr(prg, "decide", lambda *_a, **_k: {"ready": False, "reasons": RS})
    holds = _run(prg.apply_after_gate("spec_x", {"prs": [{"url": URL, "project_id": "p"}]}, lang="ar",
                                      get_spec=lambda _s: {"tenant_id": "t1"}, failed=lambda *_a: None,
                                      translate=translate,
                                      apply=lambda u, d, section="": secs.append(section) or {}))
    assert holds and secs
    return secs[0].split("_Squad marks this pull request", 1)[1]


# ── journey section / card (d) ───────────────────────────────────────────────
def test_journey_section_arabic_is_msa_with_verbatim_errors():
    rec = dict(REC, i18n={"lang": "ar", "t": {
        vd.codeify("Owner — Owner builds a funnel with a thank-you page"): "المالك — ينشئ المالك قمعًا بصفحة شكر (" + B + "thank-you" + B + ")",
        # a mixed rendering (the live #135 kind) is never used — the verbatim Arabic reason is shown instead
        vd.codeify(vd.short_reason(REC["rows"][0], 160)): "`setup-add-thank-you-step`: A non-empty request نص الرسالة",
        vd.codeify("The thank-you page shows a back button."): "تعرض صفحة الشكر (" + B + "thank-you" + B + ") زر رجوع."}})
    sec = vd.section(rec, "ar")
    assert "مسارات المستخدم: 0/2 ✅" in sec and "أول إخفاق:" in sec
    assert T + ERR + T in sec and "User journeys" not in sec and "Business rules" not in sec
    assert "المالك — ينشئ المالك قمعًا بصفحة شكر (" + B + "thank-you" + B + ")" in sec and "الزائر — `visitor-thank-you-back-button`" in sec
    assert "نص الرسالة" not in sec and "تعرض صفحة الشكر (" + B + "thank-you" + B + ") زر رجوع." in sec and "`BR-1`" in sec
    body = sec.replace(vd.SECTION_START, "").replace(vd.SECTION_END, "")
    body = re.sub(r"</?details>|</?summary>", "", body)
    _no_mix(body)
    assert not preg.is_dialect(body), preg.markers(body)


def test_journey_section_english_unchanged():
    sec = vd.section(REC, "en")
    assert "### 🧭 User journeys" in sec and "**0/2 ✅** — 2 ❌" in sec


def test_journey_card_line_arabic_never_mixes():
    line = vd.card_line(REC, "ar")
    assert "`owner-setup-funnel`" in line and T + ERR + T in line
    _no_mix(line)
    assert vd.card_line(REC, "en").startswith("🧭 User journeys: 0/2 ✅ — first ❌")


def test_reason_ar_needs_ui_and_prose():
    assert vd.reason_ar({"needs_ui": ["productId"], "reason": "x"}).startswith("لا يوجد عنصر في الواجهة")
    assert vd.reason_ar({"reason": "the page timed out while loading"}) == "`the page timed out while loading`"


def test_i18n_ar_rejects_lost_spans_and_english_runs():
    en = "POST /v1/a → HTTP 400: Bad thing happened here"
    c = vd.codeify(en)
    good = "فشل الطلب " + " ".join("`" + x + "`" for x in pvt.spans(c))
    assert vd.i18n_ar({"i18n": {"lang": "ar", "t": {c: good}}}, en) == good
    assert vd.i18n_ar({"i18n": {"lang": "ar", "t": {c: "فشل Bad thing happened"}}}, en) == ""
    assert vd.i18n_ar({"i18n": {"lang": "fr", "t": {c: good}}}, en) == ""
