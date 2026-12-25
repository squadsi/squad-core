"""owner-no-chores + owner chat never hands the owner a build / test / verify chore, and an
Arabic message never carries a stray English word or broken italics (owner 2026-11-24, Example spec_7df7bf39 ·
v1API#468: «ابنيه وجرّب التغيير…», «لازم يتراجع ويتأكّد إنه بيبني»; ASK-CP8VYY: «… from there»)."""
from __future__ import annotations

import asyncio

import pytest

from v2 import owner_dialect_guard as dg
from v2 import owner_no_chores as nc


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    monkeypatch.setenv("SQ_AR_DIALECT", "levantine")
    monkeypatch.setattr(nc, "_asked_command", lambda: False)


# ── the live case, word for word ──────────────────────────────────────────────
LIVE_CARD = ("⚠️ انطبّق — راجعه قبل الدمج\n"
             "ابنيه وجرّب التغيير على بيئة تجريبية (نادِ على الـ API يلّي تغيّر أو استعمل الميزة يلّي بتعتمد عليه) "
             "قبل الدمج — وخبّرنا شو بتشوف ومنصلّح على هالأساس.\n"
             "🔗 https://github.com/Example-Academy/v1API/pull/468")
LIVE_SG = ("⚠️ ما منعتبر هالطلب منتهي بنجاح:\n• ما انثبت الإصلاح\n"
           "الـ PR مفتوح للمراجعة، بس لازم يتراجع ويتأكّد إنه بيبني قبل الدمج.")


def test_live_card_lines_become_one_honest_line():
    out, n = nc.scrub(LIVE_CARD + "\n" + LIVE_SG)
    assert n >= 3
    assert "ابنيه" not in out and "يتراجع" not in out and "خبّرنا شو بتشوف" not in out
    assert out.count(nc.STATUS["lev"]) == 1
    assert "https://github.com/Example-Academy/v1API/pull/468" in out and "ما انثبت الإصلاح" in out
    assert nc.count(out) == 0


@pytest.mark.parametrize("txt,lang", [
    ("Build it and try the real page before merging — tell us what you see and we fix from that.", "en"),
    ("Build it and try the real page before merging — reply with what you see and it gets fixed from that.", "en"),
    ("ابنيه وجرّب الصفحة الحقيقية قبل الدمج — وردّ بشو بتشوف وبينصلّح على هالأساس.", "lev"),
    ("The PR is open for review but must be built and tested by hand before merging.", "en"),
    ("What you need to do: build and test it before merging — details on the PR", "en"),
    ("Please turn on the build check for this workspace.", "en"),
    ("لا يوجد دليل — يجب اختباره يدويًا قبل الدمج.", "msa"),
    ("جرّب الصفحة الحقيقية أو ابعتلنا الخطأ.", "lev"),
    ("ابني الفرع وشغّل اختباراته قبل الدمج", "lev"),
    ("Birleştirmeden önce kendiniz derleyip test edin.", "tr"),
    ("Bitte bauen und testen Sie es vor dem Mergen selbst.", "de"),
    ("Compilez-le et testez-le vous-même avant de fusionner.", "fr"),
    ("Compílalo y pruébalo tú mismo antes de fusionar.", "es"),
])
def test_chore_removed_in_every_language(txt, lang):
    out, n = nc.scrub(txt)
    assert n >= 1, txt
    assert nc.count(out) == 0
    assert nc.STATUS[lang] in out


@pytest.mark.parametrize("txt", [
    "Review the pull request and merge it when you are happy with it.",
    "راجع الـ PR وادمجه لما تكون مرتاح عليه.",
    "ردّ بأي تعديل لتنقيح التصميم، أو اكتب «ابنيه» لمّا تجهز.",
    "Squad keeps it a draft until its own build of this change passes.",
    "منخلّيه مسودة لحد ما ينجح البناء عنا",
    "I'll build the login page next.",
    "✅ Done — PR v1API#468 is ready. The build passed in Squad's sandbox.",
    "هل بدك نضيف زر التصدير بصفحة التقارير؟",
    "Run \x60/build ASK-CP8VYY\x60 to continue.",
])
def test_not_a_chore_stays(txt):
    out, n = nc.scrub(txt)
    assert n == 0 and out == txt


def test_status_lines_and_squad_lines_are_never_chores():
    from v2.orchestration import hold_no_chores as h
    for s in nc.STATUS.values():
        assert nc.count(s) == 0, s
    for k in list(h._SQUAD) + ["x"]:
        for lg in ("en", "ar", "lev"):
            assert nc.count(h.squad_next(k, lg)) == 0, (k, lg)
    for pair in list(nc.REC.values()) + list(nc.SG_TAIL.values()):
        for s in pair:
            assert nc.count(s) == 0, s


def test_scrub_is_idempotent_and_never_empty():
    once, _ = nc.scrub(LIVE_CARD)
    twice, n = nc.scrub(once)
    assert n == 0 and twice == once
    out, n = nc.scrub("Build it yourself.")
    assert n == 1 and out.strip() == nc.STATUS["en"]


def test_legacy_templates_are_detected():
    """Every chore template the product had is caught by the last-mile guard (the old wording, flags off)."""
    from v2.orchestration import pr_ready_gate as prg
    from v2.orchestration import result_card as rc
    olds = [rc._REC[rc.REVIEW_FIRST][0], rc._REC[rc.REVIEW_FIRST][1], rc._REC_FIT["server"][1], rc._REC_FIT["page"][0],
            prg._NEXT_LEV[prg.UNVERIFIED], prg._NEXT_LEV["build_oom"], prg._NEXT_LEV["redgreen_not_built"]]
    for s in olds:
        assert nc.count(s) >= 1, s


def test_slack_and_telegram_payloads():
    body = {"channel": "C1", "text": "Build it yourself before merging.",
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": LIVE_CARD}},
                       {"type": "actions", "elements": [{"type": "button", "text": {"type": "plain_text",
                                                                                   "text": "Test it yourself"}}]}]}
    out = nc.payload(body)
    assert nc.count(out["text"]) == 0 and nc.count(out["blocks"][0]["text"]["text"]) == 0
    assert out["blocks"][1]["elements"][0]["text"]["text"] == "Test it yourself"    # a button label is not prose
    tg = {"chat_id": 1, "parse_mode": "HTML", "text": "<i>Done here, all good. Build it yourself before merging.</i>"}
    assert nc.payload(tg)["text"] == tg["text"]     # cutting would leave <i> open → Telegram refuses; unchanged
    tg2 = {"chat_id": 1, "parse_mode": "HTML", "text": "<b>Done.</b>\nBuild it yourself before merging."}
    assert nc.count(nc.payload(tg2)["text"]) == 0


# ── dialect guard ─────────────────────────────────────────────────────────────
def test_leak_words_keeps_names_refs_links_code():
    assert dg.leaks("هل قصدك تلغي البني from there؟") == [(0, ["from", "there"])]
    keep = "⚠️ الـ PR v1API#468 جاهز — راجع Studyportal و Auth Server على https://x.y/z وبـ \x60main\x60 و «draft»"
    assert dg.leaks(keep) == []
    assert dg.leaks("عم نشتغل على superagent هلق", ("superagent",)) == []
    assert dg.leaks("Done: the build passed on main") == []          # an English line is not a leak


def test_drop_stray_and_markdown():
    out = asyncio.run(dg.guard("_هل قصدك تلغي الشي from there؟", use_model=False))
    assert out == "هل قصدك تلغي الشي؟"
    out = asyncio.run(dg.guard("_ لازم نعمل merge لـ \x60main\x60 بعدين _", lang="ar", use_model=False))
    assert out == "_لازم نعمل دمج لـ \x60main\x60 بعدين_"
    assert dg.fix_markdown("• *بند* أول _مائل_ و snake_case_name") == ("• *بند* أول _مائل_ و snake_case_name", 0)
    assert dg.fix_markdown("* bullet with *bold*")[1] == 0


def test_model_rewrite_used_and_validated():
    calls = []

    def fake(lines, label):
        calls.append((lines, label))
        return [ln.replace("from there", "من هونيك") for ln in lines]
    out = asyncio.run(dg.guard("هل قصدك تلغي البني from there؟", lang="ar", rewrite=fake))
    assert out == "هل قصدك تلغي البني من هونيك؟" and calls

    def bad(lines, label):
        return ["there" + ln for ln in lines]      # still English → rejected → deterministic drop
    out = asyncio.run(dg.guard("هل قصدك تلغي البني from there؟", lang="ar", rewrite=bad))
    assert "there" not in out and "from" not in out


def test_rewrite_keeps_methods_identifiers_literals():
    s = "• المالك بيحفظه عبر (طلب PUT)، والـ payload فيه الحقل bannerConfig. نص فاضي أو null بيشيل البانر."

    def mangles(lines, label):          # a model that also «translates» PUT / null → rejected for that line
        return [ln.replace("payload", "البيانات المرسلة").replace("\u27e60\u27e7", "بوت") for ln in lines]
    assert asyncio.run(dg.guard(s, lang="ar", rewrite=mangles)).count("PUT") == 1

    def good(lines, label):
        return [ln.replace("payload", "البيانات المرسلة") for ln in lines]
    out = asyncio.run(dg.guard(s, lang="ar", rewrite=good))
    assert "PUT" in out and "bannerConfig" in out and "null" in out and "payload" not in out
    assert dg.leaks("هل قصدك تلغي البني from there.") == [(0, ["from", "there"])]   # a word before «.» is read too


def test_live_ask_clarifier_there_and_doubled_italics():
    """ASK-CP8VYY 10:57 / 10:58: «_جاوبني مرة وحدة وبكمّل من  there.__» — a doubled closing marker hid the word."""
    assert dg.fix_markdown("_جاوبني مرة وحدة وبكمّل من  there.__")[0] == "_جاوبني مرة وحدة وبكمّل من there._"

    def fake(lines, label):
        return [ln.replace("من there", "من هون") for ln in lines]
    out = asyncio.run(dg.guard("_جاوبني مرة وحدة وبكمّل من  there.__", lang="ar", rewrite=fake))
    assert out == "_جاوبني مرة وحدة وبكمّل من هون._"


@pytest.mark.parametrize("txt,n", [
    ("الخطوة الجاية: تأكّد يدوياً إن التطبيق بيستخدم الرابط الجديد بالضبط؛", 1),
    ("وإذا ما كان، فالإضافة هلق بتحتاج استدعاء API يدوي أو بناء شاشة جديدة.", 0),   # a description, no task
    ("3. ولّد ملف التغيير بدل كتابة SQL يدويًا.", 0),
])
def test_manual_needs_a_task_verb(txt, n):
    assert nc.count(txt) == n


def test_owner_gate_flags_stray_word_for_its_rewrite():
    from v2 import owner_gate as og
    masked, _ = og._mask("تمام\nهل قصدك تلغي البني from there؟", ())
    assert 1 in og.off_register_lines(masked, "ar", "levantine")


def test_last_mile_runs_both(monkeypatch):
    monkeypatch.setattr(dg, "_og", dg._og)
    out = asyncio.run(dg.last_mile("الـ PR مفتوح للمراجعة، بس لازم يتراجع ويتأكّد إنه بيبني قبل الدمج.\n"
                                   "هل قصدك تلغي البني from there؟", None))
    assert "يتراجع" not in out and "there" not in out and nc.STATUS["lev"] in out
