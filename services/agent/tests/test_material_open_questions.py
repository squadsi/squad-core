"""test_material_open_questions — 2026-09-27 (founder: "ليه ما بعت الاسئلة").

A CONFIDENT discovery report can still carry genuinely blocking product-fork
questions that spec_gen then silently GUESSES on — building on an unconfirmed
assumption and failing a milestone downstream (spec_ff0173…: 3 grounded questions
at confidence 1.0 → the "alert on payment/renewal failure" milestone looped empty
22× → stall-failed; the Stripe core shipped on an unconfirmed platform-vs-per-
academy account guess).

`SpecOrchestrator._has_material_open_questions` makes the discovery-stage gate
ALSO ask when discovery grounded MULTIPLE (>=2) forks — while ONE incidental
question on a confident report still stays internal (preserving the 2026-07-03
"ليش صاير يسأل كتير" fix). Pure.
"""
from __future__ import annotations

import os

from v2.orchestration.spec_orchestrator import SpecOrchestrator

_material = SpecOrchestrator._has_material_open_questions


def test_two_or_more_grounded_questions_is_material():
    assert _material(["Which Stripe account — platform or per-academy?",
                      "Auto-create products, or link manually?"]) is True
    assert _material(["q1?", "q2?", "q3?"]) is True


def test_single_question_stays_internal():
    # the 2026-07-03 case: one incidental question on a confident report must
    # NOT interrogate the customer — spec_gen's own duplicate/confidence guard owns it.
    assert _material(["Just the one detail — which page?"]) is False


def test_empty_or_none_is_not_material():
    assert _material([]) is False
    assert _material(None) is False


def test_blank_questions_do_not_count():
    # sanitized-away questions (empty / whitespace) are not real forks.
    assert _material(["", "   ", None]) is False
    assert _material(["real fork one?", "   "]) is False  # only 1 real → internal
