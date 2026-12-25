"""2026-11-03 — ONE final result card per request, Alex 07:20.

Replay of Example Panel PR #75: an Arabic user got 4 messages for one result (an English
«Applied — but not yet verified» summary + English footer, a «⛔ لا تدمج» card naming the
internal reviewer, and the reproduce-unverified line twice, one copy «ما قدر NOT»).
Synthetic fixtures only.
"""
from __future__ import annotations

import ast
import asyncio
import pathlib
import re

import pytest

from v2.orchestration import result_card as rc
from v2.orchestration import spec_pipeline as sp
from v2.orchestration import success_gate as sg


@pytest.fixture(autouse=True)
def _sq_output_root_legacy_sq_owner_card_short(monkeypatch):
    pass


@pytest.fixture(autouse=True)
def _sq_output_root2_legacy_held_wording(monkeypatch):
    pass


PR = "https://github.com/Example-Academy/panel/pull/75"
RES = [{"ok": True, "pr_url": PR, "project_name": "Example Panel", "milestone_id": "",
        "files_changed": ["src/app/x.component.ts", "src/app/x.component.html"]}]
GATE = {"status": sg.BLOCKED, "positive": False, "prs": [{"url": PR}], "failing": [],
        "blockers": [{"kind": sg.JEV_FALSE_COMPLETION}, {"kind": sg.REPAIR_FAILED}],
        "reasons": []}
_BIDI = re.compile("[\u200e\u200f\u2060\u2063\u2066-\u2069\u202a-\u202e]")   # + prelocalized marks


@pytest.fixture(autouse=True)
def _flag(monkeypatch):
    pass


def _finalize_replay(lang: str) -> list:
    """The finalize sequence of spec_pipeline_v2: summary → hold card → reproduce line."""
    sent: list = []

    async def send(m):
        sent.append(m)

    async def run():
        summary = sp._format_final_summary(RES, unverified=True, build_gate=GATE)
        await send(rc.build(summary, gate=GATE, unverified=True, lang=lang))
        await sg.send_hold_card(GATE, lang, send)
        await rc.follow_up(send, "⚠️ " + rc.unverified_line(lang))
    asyncio.run(run())
    return sent


def _plain(s: str) -> str:
    return _BIDI.sub("", s)


@pytest.mark.parametrize("gate,unv,want", [
    (None, False, rc.MERGE_SAFE), (None, True, rc.REVIEW_FIRST),
    ({"status": sg.NO_CI, "positive": False}, False, rc.REVIEW_FIRST),
    ({"status": sg.AWAITING_CI, "positive": False}, False, rc.REVIEW_FIRST),
    ({"status": sg.CI_RED, "positive": False, "failing": [{"url": PR, "checks": ["build"]}]},
     False, rc.DO_NOT_MERGE),
    (GATE, False, rc.DO_NOT_MERGE),
    ({"status": sg.BLOCKED, "positive": False, "blockers": [{"kind": sg.REPAIR_FAILED}]}, False,
     rc.REVIEW_FIRST),
])
def test_one_verdict(gate, unv, want):
    assert rc.verdict(gate, unv) == want
    m = _plain(rc.build(sp._format_final_summary(RES, unverified=unv, build_gate=gate),
                        gate=gate, unverified=unv, lang="ar"))
    title = m.split("\n")[0]
    assert title.startswith({rc.MERGE_SAFE: "✅", rc.REVIEW_FIRST: "⚠️", rc.DO_NOT_MERGE: "⛔"}[want])
    if want == rc.DO_NOT_MERGE:
        assert "راجع وادمج" not in m and rc.no_merge_offer(gate)


def test_clean_success_arabic_card():
    m = _plain(rc.build(sp._format_final_summary(RES), lang="ar"))
    assert m.startswith("✅ خلص") and "شو صار" not in m and "🔗 راجع وادمج" in m


def test_scrub_internal_names():
    assert rc.scrub("المراجع الآلي (Jev) شكّ", "ar") == "المراجع الآلي شكّ"
    assert rc.scrub("Jev flagged it; Claude 3.5 and Bedrock said so", "en") == \
        "Squad's check flagged it; Squad's check and Squad's check said so"


def test_ratchet_no_internal_names_in_customer_strings():
    """Customer-facing tables / renders never name an internal tool, vendor or model."""
    rx = re.compile(r"\b(" + "|".join(rc.INTERNAL_NAMES) + r")\b")
    texts = [v for d in sg._BLOCKER_TEXT.values() for v in d.values()]
    statuses = (sg.CI_RED, sg.RED_AFTER_POSITIVE, sg.AWAITING_CI, sg.BLOCKED, sg.NO_CI)
    for st in statuses:
        v = {**GATE, "status": st, "failing": [{"url": PR, "checks": ["build"]}]}
        for lang in ("ar", "en"):
            texts += [sg.customer_message(v, lang), sg.summary_header(v, 1), sg.reviewer_note(v),
                      rc.build(sp._format_final_summary(RES, build_gate=v), gate=v,
                               unverified=True, critic=True, lang=lang)]
    texts += [x for t in rc._TITLE.values() for x in t[1:]] + [x for t in rc._REC.values() for x in t]
    # every string constant of the customer copy module (docstrings excluded)
    root = pathlib.Path(__file__).resolve().parents[1]
    for rel in ("v2/orchestration/failure_copy.py",):
        tree = ast.parse((root / rel).read_text())
        docs = {id(n.body[0].value) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef))
                and n.body and isinstance(n.body[0], ast.Expr)}
        texts += [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)
                  and isinstance(n.value, str) and id(n) not in docs]
    bad = sorted({rx.search(t).group(1) for t in texts if t and rx.search(t)})
    assert not bad, f"internal names in customer copy: {bad}"


def test_followups_are_folded_and_single_language():
    sent: list = []

    async def send(m):
        sent.append(m)
    asyncio.run(rc.follow_up(send, rc.critic_line("ar")))
    assert sent == []
    assert "NOT" not in rc.unverified_line("ar") and "Squad's check" not in rc.unverified_line("ar")
    assert not re.search("[\u0600-\u06ff]", rc.unverified_line("en"))


def test_card_is_prelocalized_and_status_classified():
    from v2 import prelocalized, request_status
    for lang in ("ar", "en"):
        card = _finalize_replay(lang)[0]
        assert prelocalized.has(card) and _plain(card).startswith("⛔")
        assert request_status.classify(card)[0] == request_status.ATTENTION
    rv = rc.build(sp._format_final_summary(RES, unverified=True), unverified=True, lang="ar")
    assert request_status.classify(rv)[0] == request_status.ATTENTION
    ok = rc.build(sp._format_final_summary(RES), lang="ar")
    assert request_status.classify(ok)[0] == request_status.DONE


def test_downgrade_notice_one_language():
    bi = ("⚠️ Marked partial — the delivered code doesn't yet meet all the acceptance criteria.\n"
          "⚠️ علّمناه ناقص — الكود المسلَّم لسا ما بيحقّق كل معايير القبول.")
    sent: list = []

    async def send(m):
        sent.append(m)
    asyncio.run(rc.notice(send, bi, "ar"))
    assert len(sent) == 1 and _plain(sent[0]) == "⚠️ علّمناه ناقص — الكود المسلَّم لسا ما بيحقّق كل معايير القبول."
    en = _plain(rc.one_lang(bi, "en"))
    assert en.startswith("⚠️ Marked partial") and "علّمناه" not in en
