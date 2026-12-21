"""Soft keywords (no/yes/stop/back) with prose are FEEDBACK, not commands.

Live incident 2026-07-19 23:39Z: after 📝 revise, the customer's comment
"No need to do anything in the panel" hit parse_confirmation, matched
no→cancel on the first token, and the whole flow answered
"Cancelled. Spec kept as-is." A revision instruction murdered by a
keyword map.
"""
from v2.orchestration.user_intent import parse_confirmation


def test_no_with_prose_is_feedback_not_cancel():
    p = parse_confirmation("No need to do anything in the panel")
    assert p.action == ""                      # NOT cancel
    assert "No need to do anything" in (p.feedback or "")


def test_yes_with_prose_is_feedback_not_approve():
    p = parse_confirmation("yes but first change the threshold to 95")
    assert p.action == ""


def test_bare_soft_words_still_act():
    assert parse_confirmation("no").action == "cancel"
    assert parse_confirmation("No.").action == "cancel"
    assert parse_confirmation("no thanks").action == "cancel"
    assert parse_confirmation("yes").action == "approve"
    assert parse_confirmation("yes please").action == "approve"
    assert parse_confirmation("stop").action == "cancel"


def test_explicit_keywords_act_even_with_text():
    assert parse_confirmation("cancel this plan entirely please").action == "cancel"
    assert parse_confirmation("approve and go ahead with everything").action == "approve"
