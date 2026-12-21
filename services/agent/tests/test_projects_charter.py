"""test_projects_charter — charter sections, explicit none, versioned (R3.2)."""
from __future__ import annotations

from initiatives import charter as ch


def test_build_fills_every_section_or_explicit_none():
    c = ch.build(goal="Customers pay with Tamara", scope_in="Tamara checkout, refunds",
                 scope_out="", version=1)
    assert c["scope_in"] == ["Tamara checkout", "refunds"]
    assert c["scope_out"] == [ch.NONE] and c["decisions"] == [ch.NONE]
    assert c["assumptions"] == [{"text": ch.NONE, "impact": "low", "assumption": True}]
    assert ch.validate(c) == []


def test_assumptions_are_marked_and_have_impact():
    c = ch.build(goal="g", scope_in="a", scope_out="b",
                 assumptions=[{"text": "repos are current", "impact": "HIGH"}, "plain one",
                              {"text": "x", "impact": "weird"}])
    assert all(a["assumption"] is True for a in c["assumptions"])
    assert [a["impact"] for a in c["assumptions"]] == ["high", "medium", "medium"]


def test_validate_blocks_missing_goal_and_none_scope_in():
    c = ch.build(goal="", scope_in="", scope_out="x")
    probs = ch.validate(c)
    assert "goal is empty" in probs and "scope_in cannot be none" in probs
    assert ch.validate({"goal": "g"})  # sections missing
    bad = ch.build(goal="g", scope_in="a", scope_out="b")
    bad["assumptions"] = [{"text": "t", "impact": "high"}]  # not marked as assumption
    assert any("assumption" in p for p in ch.validate(bad))
    bad2 = ch.build(goal="g", scope_in="a", scope_out="b", version=0)
    assert any("version" in p for p in ch.validate(bad2))


def test_split_items_handles_bullets_arabic_comma_and_none():
    assert ch.split_items("- one\n- two\n3) three") == ["one", "two", "three"]
    assert ch.split_items("الدفع، الاسترجاع؛ التقارير") == ["الدفع", "الاسترجاع", "التقارير"]
    assert ch.split_items("none") == [] and ch.is_none_answer("لا شي")


def test_render_bilingual_and_audience():
    c = ch.build(goal="g", scope_in="a", scope_out="b", decisions="use Tamara",
                 repos=["v1API"], version=2)
    en = ch.render(c, "en")
    assert "version 2" in en and "use Tamara" in en and "v1API" in en
    plain = ch.render(c, "en", technical=False)
    assert "v1API" not in plain
    ar = ch.render(c, "ar")
    assert "ورقة المشروع" in ar and "النسخة 2" in ar


def test_decision_items_skip_none():
    assert ch.decision_items(ch.build(goal="g", scope_in="a", scope_out="b")) == []
    assert ch.decision_items(ch.build(goal="g", scope_in="a", scope_out="b",
                                      decisions="x, y")) == ["x", "y"]
