"""test_intentfix_defect_brief_2026_11_04 — intentfix F3 (root-cause case C2).

A continuation / defect project gets a DEFECT discovery brief: each phase-1 AC is
the owner's own symptom + "reproduce it, then show it fixed"; numbers only if the
owner wrote them. validate_brief in defect mode accepts a numberless AC and
rejects invented numbers. defect-brief off → exact legacy brief.

The C2 fixture is Squad's OWN stored brief prompt (rc_replay), not customer code;
everything else is synthetic.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
from pathlib import Path

import pytest

from initiatives import defect_brief as DB
from initiatives import discovery as D
from initiatives import discovery_flow as F
from initiatives import discovery_research as R

# The C2 stored prompt carries a customer's own words → kept OUT of the repo (ops replay
# fixture); the C2 round-trip tests skip when it is not present. Everything else is synthetic.
FIX = Path(os.getenv("SQ_INTENTFIX_C2_FIXTURE",
                     str(Path.home() / "projects" / "sq-tools" / "fixtures" / "intentfix_c2_brief_inputs.json")))


@pytest.fixture(autouse=True)
def _flags_default(monkeypatch):
    pass


def _c2() -> tuple:
    if not FIX.exists():
        pytest.skip("ops-only C2 replay fixture not present")
    fx = json.loads(FIX.read_text(encoding="utf-8"))
    inp = DB.parse_brief_prompt(fx["prompt_txt"])
    system = inp.pop("stored_system")
    user = fx["prompt_txt"].partition("\n=====\n")[2].strip("\n")
    return inp, system, user, fx["kind"]


def _brief(acs: list, **over) -> dict:
    b = {"title": "t", "problem": "the owner's reported problems", "target_users": ["owner"],
         "non_goals": ["no new features"], "decisions": [],
         "phases": [{"n": 1, "name": "fix", "goal": "g", "scope": ["the editor"],
                     "acceptance": acs}],
         "screens": [{"name": "editor", "purpose": "p", "blocks": ["a", "b", "c", "d"]}]}
    b.update(over)
    return D.normalize_brief(b)


# ── detector ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "التوليد مش شغال", "الزر ما بيشتغل", "الصفحة لا تعمل", "فيه مشكلة بالدفع", "فيه مشاكل كثيرة",
    "الترتيب غلط", "في خطأ بالحفظ", "إصلاح الربط", "صلّح الزر", "الربط غير صحيح",
    "the button is broken", "there's a bug in checkout", "login doesn't work",
    "the order is wrong", "please fix the export", "the page crashes"])
def test_detector_hits(text):
    assert DB.reports_problems([text])


@pytest.mark.parametrize("text", [
    "بدي صفحة حجز متل Calendly", "إضافة خطوات جديدة للفانل", "مصلحة العميل أولاً",
    "خطاب ترحيب للعملاء", "booking like Calendly with reminders", "add a prefix to invoices"])
def test_detector_quiet_on_feature_requests(text):
    assert not DB.reports_problems([text])


def test_symptom_lines_keep_listed_owner_items():
    texts = ["Shop: fix checkout and fix the cart",
             "Problems:\n1- the cart is wrong after refresh\n2) checkout doesn't work\n"
             "on mobile\n3- add a gift card"]
    assert DB.symptom_lines(texts) == ["1- the cart is wrong after refresh",
                                       "2) checkout doesn't work on mobile"]
    assert DB.symptom_lines(["the export is broken"]) == ["the export is broken"]


# ── numbers ─────────────────────────────────────────────────────────────

def test_invented_numbers():
    owner = ["١- الربط غلط\n٢- بدي 3 خطوات بالفانل بس"]
    assert DB.invented_numbers({"text": "ينجح 9 من 10 محاولات", "measure": ""}, owner) == ["9", "10"]
    assert DB.invented_numbers({"text": "تظهر ٩/١٠", "measure": "100%"}, owner) == ["9", "10", "100", "%"]
    assert DB.invented_numbers({"text": "الفانل فيه 3 خطوات", "measure": ""}, owner) == []
    # list markers are not owner numbers; numbers inside names (V1) are not numbers
    assert DB.invented_numbers("2 خطوات", owner) == ["2"]
    assert DB.invented_numbers("on Backend V1 the link works", owner) == []
    assert DB.invented_numbers("نسبة النجاح بالمئة كاملة", owner) == ["%"]


def test_validate_brief_defect_mode():
    owner = ["1- linking of the steps is wrong\n2- AI step generation doesn't work"]
    ok = _brief([{"text": "linking of the steps is wrong — reproduce it on the existing product, "
                          "then show it fixed", "measure": "the same steps link in the order set"},
                 {"text": "AI step generation doesn't work — reproduce, then show it fixed",
                  "measure": "generated steps appear in the editor"}])
    assert D.validate_brief(ok, defect_texts=owner) == []
    bad = _brief([ok["phases"][0]["acceptance"][0],
                  {"text": "generation succeeds 9/10 tries", "measure": ""}])
    errs = D.validate_brief(bad, defect_texts=owner)
    assert len(errs) == 1 and "P1-AC2" in errs[0] and "never wrote" in errs[0]
    # other structural checks still apply
    assert "no explicit non-goals" in D.validate_brief(_brief(ok["phases"][0]["acceptance"],
                                                              non_goals=[]), defect_texts=owner)
    # legacy (no defect_texts): a numberless AC is still "not measurable"
    numberless = _brief([{"text": "linking is fixed", "measure": ""},
                         {"text": "generation is fixed", "measure": ""}])
    assert any("not measurable" in e for e in D.validate_brief(numberless))
    assert D.validate_brief(numberless, defect_texts=owner) == []


def test_c2_defect_prompt_carries_owner_symptoms():
    inp, _, user, kind = _c2()
    system, prompt = DB.replay_messages(**inp, kind=kind)
    assert system == DB.DEFECT_BRIEF_SYSTEM
    for rule in ("owner's own symptom", "reproduce it on the existing product, then show it fixed",
                 "Numbers ONLY if the owner wrote them", "NO invented phases",
                 "\"decisions\": []", "no tests Squad cannot run"):
        assert rule in system
    assert prompt.startswith(user)
    block = prompt[len(user):]
    assert "MODE: DEFECT / CONTINUATION" in block
    for owner_line in ("توليد الخطوات بالذكاء الاصطناعي لا يعمل كما يجب ولا يتم استخدام قدرات "
                       "Magic Block على اكمل وجه",
                       "ربط وتسلسل الخطوات غير صحيح وفيه مشاكل كثيرة",
                       "الدفع لا يعمل بشكل صحيح"):
        assert owner_line in block
    assert "او وضع رقم مخصص" in block                       # the wrapped P3 line stays whole
    assert "تحسين الفانلز للأكمي" not in block           # the charter summary is not a symptom
    # the prod (Haiku) AC is rejected, the owner's symptom AC accepted
    _, errs = DB.replay_validate({**_brief([]), "phases": [{"n": 1, "scope": ["s"], "acceptance": [
        {"text": "توليد 3 خطوات مرتبة في 9 من أصل 10 محاولات", "measure": ""},
        {"text": "ربط وتسلسل الخطوات غير صحيح — نعيد إظهار المشكلة ثم نُظهر أنها اختفت",
         "measure": "الخطوات تظهر بالترتيب الذي اختاره صاحب الفانل"}]}]},
        texts=inp["texts"], kind=kind)
    assert len(errs) == 1 and "P1-AC1" in errs[0] and "9" in errs[0]


# ── draft_brief seam (fake llm) ─────────────────────────────────────────

def _numberless_ok() -> dict:
    return {"problem": "p", "target_users": ["owner"], "non_goals": ["no new features"],
            "phases": [{"n": 1, "scope": ["editor"], "acceptance": [
                {"text": "the cart is wrong after refresh — reproduce it, then show it fixed",
                 "measure": "the cart shows the same items after refresh"},
                {"text": "checkout doesn't work — reproduce it, then show it fixed",
                 "measure": "checkout reaches the thank-you page"}]}],
            "screens": [{"name": "cart", "blocks": ["a", "b", "c", "d"]}]}


def _invented() -> dict:
    b = _numberless_ok()
    b["phases"][0]["acceptance"][1] = {"text": "checkout succeeds in 49/50 sessions", "measure": "98%"}
    return b


KW = {"name": "Shop", "texts": ["1- the cart is wrong after refresh\n2- checkout doesn't work"],
      "intent": {}, "matrix": [], "inv": [], "lang": "en"}


def test_draft_brief_defect_repairs_invented_numbers():
    calls = []

    def llm(system, prompt):
        calls.append((system, prompt))
        return _invented() if len(calls) == 1 else _numberless_ok()
    b, errs = asyncio.run(R.draft_brief(llm=llm, kind="continuation", **KW))
    assert errs == [] and len(calls) == 2
    assert all(s == DB.DEFECT_BRIEF_SYSTEM for s, _ in calls)
    assert "MODE: DEFECT" in calls[0][1] and "never wrote" in calls[1][1]
    assert b["phases"][0]["acceptance"][1]["text"].startswith("checkout doesn't work")


def test_draft_brief_greenfield_unchanged():
    calls = []

    def llm(system, prompt):
        calls.append((system, prompt))
        return {}
    kw = dict(KW, texts=["booking like Calendly"])
    asyncio.run(R.draft_brief(llm=llm, kind="new", **kw))
    assert calls == [(R.BRIEF_SYSTEM, R.brief_prompt(**kw))]


def test_discovery_flow_passes_kind():
    assert 'kind=ini.get("kind")' in inspect.getsource(F._brief)


def test_defect_mode_phase_may_have_one_symptom_ac():
    """Replay 2026-11-04 (C2, Haiku 2/3): a deferred phase with ONE owner-symptom AC was
    rejected by the green-field 'at least 2' rule → a repair round to invent a 2nd AC."""
    from initiatives.discovery import validate_brief
    b = {"problem": "p", "target_users": ["u"], "non_goals": ["n"], "screens": ["s"],
         "phases": [{"n": 1, "scope": ["x"], "acceptance": [{"id": "P1-AC1", "text": "the save button works again"},
                                                             {"id": "P1-AC2", "text": "links between pages are right"}]},
                    {"n": 2, "scope": ["y"], "acceptance": [{"id": "P2-AC1", "text": "consultations can be sold"}]}]}
    assert not [e for e in validate_brief(b, defect_texts=["the save button is broken"]) if "at least" in e]
    assert [e for e in validate_brief(b) if "at least 2" in e]
