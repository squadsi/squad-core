"""sq-output-root3 (owner, 2026-11-19) — the last three wording leftovers of the live Advisor card (32d67b9f).

  _الخطوات 1 و2 موجودة بهاد طلب الدمج._                     <- «بهاد طلب الدمج» → «بطلب الدمج هاد»
  ℹ️ في 2 من الروابط بين الخدمات ما قدرنا نفحصها تلقائياً …
  *🔀 ترتيب الدمج والنشر*                                    <- glued to the line above (no blank line)
  • 3. ادمج v1API#452 في `main`: هاد بينادي على POST /api/advisor/chat، واللي superagent#57 بضيفه.
                                                              <- model wording: «بضيفه» (1st person), «واللي»

The group line and every merge-order line are now written from fixed per-language templates
; the model never words them.
"""
from __future__ import annotations

import asyncio
import re

import pytest

from v2 import card_sentences as cs
from v2 import fixed_sentences as fx
from v2 import owner_gate as og
from v2.orchestration import failure_copy as fc
from v2.orchestration import manual_steps as man
from v2.orchestration import merge_plan as mp

SA = "https://github.com/acme/superagent/pull/57"
V1 = "https://github.com/acme/v1API/pull/452"
SP = "https://github.com/acme/Studyportal/pull/256"
PRS = [
    {"url": V1, "repo": "acme/v1API", "base": "main", "head": "sq/advisor-api", "service": "Backend v1",
     "project_id": "p_v1", "files": ["MAS.APII/Controllers/AdvisorController.cs",
                                     "MAS.Data/Migrations/20261118161423_Squad_database_change.cs"]},
    {"url": SA, "repo": "acme/superagent", "base": "main", "head": "sq/advisor-agent", "service": "Super Agent",
     "project_id": "p_sa", "files": ["app/api/advisor.py"]},
    {"url": SP, "repo": "acme/Studyportal", "base": "main", "head": "sq/advisor-ui", "service": "Student Portal",
     "project_id": "p_sp", "files": ["src/app/advisor/advisor.service.ts", "src/app/advisor/advisor.component.html"]},
]
ROWS = [{"producer_pr": SA, "consumer_pr": V1, "endpoint": "POST /api/advisor/chat"},
        {"producer_pr": V1, "consumer_pr": SP, "endpoint": "POST /api/advisor/messages"}]


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    pass


def _plan():
    return mp.build(PRS, contract_rows=ROWS, strict=True)


def _english():
    return [re.sub(r"^\d+\.\s", "", x) for x in mp.lines(_plan())]


def test_advisor_merge_order_levantine_fixed_text():
    got = [fx.render(x, "ar", "levantine") for x in _english()]
    assert got == [
        "ادمج superagent#57 أول شي: بيضيف `POST /api/advisor/chat` يلّي v1API#452 بينادي عليه.",
        "بعد ما تدمج superagent#57، انشر Super Agent قبل ما تدمج v1API#452.",
        "ادمج v1API#452: بينادي على `POST /api/advisor/chat` يلّي superagent#57 بيضيفه.",
        "بعد ما تدمج v1API#452، انشر Backend v1 قبل ما تدمج Studyportal#256.",
        "ادمج Studyportal#256: بينادي على `POST /api/advisor/messages` يلّي v1API#452 بيضيفه.",
    ]
    for line in got:   # never the 1st person «بضيفه», never a second clause «واللي»
        assert "بضيفه" not in line and "واللي" not in line


def test_advisor_merge_order_msa_and_other_dialects():
    msa = [fx.render(x, "ar", "msa") for x in _english()]
    assert msa[0] == "ادمج superagent#57 أولاً: يضيف `POST /api/advisor/chat` الذي يستدعيه v1API#452."
    assert msa[2] == "ادمج v1API#452: يستدعي `POST /api/advisor/chat` الذي يضيفه superagent#57."
    assert msa[1] == "بعد دمج superagent#57، انشر Super Agent قبل دمج v1API#452."
    for d in ("egyptian", "gulf"):
        assert all(fx.render(x, "ar", d) for x in _english())
    assert fx.render(_english()[0], "ar", "maghrebi") is None     # no templates → the model, as before
    assert fx.render(_english()[0], "tr", "") is None


def test_non_default_branch_is_named():
    assert fx.render("Merge v1API#452 into `develop`: it calls POST /x, which superagent#57 adds.", "ar",
                     "levantine") == "ادمج v1API#452 على `develop`: بينادي على `POST /x` يلّي superagent#57 بيضيفه."


@pytest.mark.parametrize("nums,want", [
    ([1, 2], "الخطوات 1 و2 موجودة بطلب الدمج هاد."),
    ([3, 4, 5, 6], "الخطوات 3–6 موجودة بطلب الدمج هاد."),
    ([2], "الخطوة 2 موجودة بطلب الدمج هاد."),
    ([1, 3, 5], "الخطوات 1، 3 و5 موجودة بطلب الدمج هاد."),
])
def test_group_line_levantine(nums, want):
    line = fc.group_line({"lang": "ar"}, [{"step_no": n} for n in nums])
    src = cs.strip(line).strip("_")
    assert fx.render(src, "ar", "levantine") == want
    assert "بهاد طلب" not in want


def test_group_line_msa():
    assert fx.render("Steps 1 and 2 are in this pull request.", "ar", "msa") == "الخطوات 1 و2 موجودة في طلب الدمج هذا."


def test_other_merge_plan_sentences():
    L = "levantine"
    assert fx.render("These pull requests do not depend on each other, so merge them in any order: a#1, b#2.", "ar", L) \
        == "طلبات الدمج هدول ما بيعتمدوا على بعض، فادمجهم بأي ترتيب: a#1، b#2."
    assert fx.render("Merge b#2: a#1 has the database change file, so it goes first.", "ar", L) \
        == "ادمج b#2: a#1 فيه ملف تغيير قاعدة البيانات، فبيندمج قبله."
    assert fx.render("Merge b#2 into `main`: its step builds on the step in a#1.", "ar", L) \
        == "ادمج b#2: خطوته مبنية على الخطوة يلّي بـ a#1."
    assert fx.render("Merge b#2: it is the app side, so it goes after the server side.", "ar", L)
    assert fx.render("Merge b#2: b#2 is built on top of a#1's branch.", "ar", L) == "ادمج b#2: مبني فوق فرع a#1."
    assert "الفرع الرئيسي" in fx.render("b#2 is stacked on a#1: merge a#1 first. Squad then moves b#2 onto the main "
                                       "branch by itself and tells you. Do not merge b#2 into a#1's branch.", "ar", L)
    assert fx.render(mp.lines({"n": 2, "cycle": True, "steps": [], "strict": True})[-1], "ar", L)
    # anything that is not one of our sentences → the model
    assert fx.render("Merge b#2: something new.", "ar", L) is None
    assert fx.render("Merge b#2 first: it calls POST /x, which a#1 adds.", "ar", L) is None
    assert fx.render("Hello there.", "ar", L) is None


def test_localize_writes_the_block_without_the_model(monkeypatch):
    from v2 import translate_polish as tp
    monkeypatch.setattr(tp, "arabic_dialect", lambda **k: "levantine")
    monkeypatch.setattr(tp, "stored_dialect", lambda **k: "levantine")
    calls = []

    async def translate(text, lang):
        calls.append(text)
        return "ترجمة"

    block = mp.card_block(_plan(), lang="ar", held=True)
    group = fc.group_line({"lang": "ar"}, [{"step_no": 1}, {"step_no": 2}])
    out = asyncio.run(cs.localize(group + "\n\n" + block, "ar", translate=translate))
    plain = re.sub("[\u2060-\u2069\u200e\u200f]", "", cs.strip(out))
    assert calls == []
    assert "_الخطوات 1 و2 موجودة بطلب الدمج هاد._" in plain
    assert "• 1. ادمج superagent#57 أول شي: بيضيف `POST /api/advisor/chat` يلّي v1API#452 بينادي عليه." in plain
    assert "• 3. ادمج v1API#452: بينادي على `POST /api/advisor/chat` يلّي superagent#57 بيضيفه." in plain


def test_gate_this_pull_request_order():
    src = "_الخطوات 1 و2 موجودة بهاد \u2068طلب الدمج\u2069._"
    out, n = og.arabic_terms(src, dialect="levantine")
    assert n and "بهاد" not in out and re.sub("[\u2066-\u2069]", "", out) == "_الخطوات 1 و2 موجودة بطلب الدمج هاد._"
    out, _ = og.arabic_terms("الخطوة 2 موجودة بهذا طلب الدمج.", dialect="msa")
    assert out == "الخطوة 2 موجودة في طلب الدمج هذا."
