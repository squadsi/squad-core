"""card-sentences-i18n (S-AKXQ8J / spec_464cbc589aa74331, 2026-11-09): the final
card's fixed lines (header / "Step N is in this pull request" / 🔗 review line) are full
English sentences rendered ONCE through the language layer, pre-localized; English on
failure; the plan-time customer_summary is labelled as the plan."""
import asyncio
import re

import pytest

from tests import _card_s_akxq8j as F
from v2 import card_sentences as cs
from v2 import prelocalized as pl
from v2 import request_status as rs
from v2.contracts import card_replay as cr


@pytest.fixture(autouse=True)
def _sq_output_root_legacy_sq_owner_card_short(monkeypatch):
    pass


FRAGMENTS = ("pull requests are ready", "pull request is ready", "NOT safe to merge", "PRs are ready", "is in this pull request",
             "are in this pull request", "Review this pull request", "Review (⛔", "don't merge yet", "see contract problem",
             "What was fixed", "What the plan was", "steps done", "needs attention")


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    cs._CACHE.clear()
    monkeypatch.setattr("v2.translate_polish.arabic_dialect", lambda **kw: "levantine", raising=False)


def _render(lang, translate=None, outbound=None, channel="slack"):
    return asyncio.run(cr.render_card(results=F.results(), items=F.items(), todo_ids=F.TODO_IDS, lang=lang,
                                      channel=channel, translate=translate, outbound=outbound,
                                      customer_summary=F.SUMMARIES))


def test_translator_failure_keeps_english_without_sentinels():
    async def boom(text, lang):
        raise RuntimeError("layer down")
    out = _render("ar", translate=boom)
    text = "\n".join(out["posts"])
    assert "PRs are ready, but they are not safe to merge yet" in text   # English, whole sentence
    assert not any(c in text for c in "\u2061\u2062\u2064")


def test_english_reader_gets_the_legacy_lines_byte_for_byte():
    out = _render("en")
    s = out["summary"]
    assert cs.SLOT_START not in s and cs.ATTENTION not in s
    assert f"🔗 Review (⛔ don't merge yet — see contract problem 1 below): {F.PR_APP}" in s
    assert "_Steps 3–9 are in this pull request._" in s
    assert "*⚠️ Your 3 pull requests are ready — but NOT safe to merge yet: " in s


def test_localized_header_keeps_the_attention_status():
    out = _render("ar", translate=F.fake_translator("جملة", []))
    assert rs.classify(out["card"])[0] == rs.ATTENTION
    assert rs.classify(pl.strip(out["summary"]))[0] == rs.ATTENTION


def test_localize_is_noop_for_english_and_idempotent():
    s = "*⚠️ " + cs.ATTENTION + cs.slot("Your pull request is ready.") + "*"
    assert asyncio.run(cs.localize(s, "en")) == "*⚠️ " + cs.ATTENTION + "Your pull request is ready.*"
    once = asyncio.run(cs.localize(s, "ar", translate=F.fake_translator("جملة", [])))
    assert cs.SLOT_START not in once and pl.has(once)
    assert asyncio.run(cs.localize(once, "ar", translate=F.fake_translator("x", []))) == once
