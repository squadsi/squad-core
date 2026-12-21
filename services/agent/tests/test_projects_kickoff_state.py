"""test_projects_kickoff_state — the kickoff discussion rules (R3.1)."""
from __future__ import annotations

from initiatives import charter as ch
from initiatives import kickoff_state as ks


def _answer(st, text):
    ks.add_turn(st, "user", text)
    ks.apply_answer(st, text)


def test_continuation_asks_all_slots_in_order_new_skips_existing():
    st = ks.new_state(kind="continuation", lang="en")
    order = []
    while ks.next_question(st):
        ks.ask(st)
        order.append(st["pending"])
        _answer(st, "something")
    assert order == ["goal", "users", "existing", "scope_in", "scope_out", "constraints"]
    st2 = ks.new_state(kind="new", lang="ar", idea="الدفع بتمارا")
    assert st2["slots"]["goal"] == "الدفع بتمارا"
    q = ks.ask(st2)
    assert st2["pending"] == "users" and "مين" in q


def test_no_draft_before_question_challenge_and_risks():
    st = ks.new_state(kind="continuation", lang="en")
    st["slots"] = {"goal": "pay", "scope_in": ["a"], "scope_out": ["b"]}
    assert not ks.requirements_met(st)          # nothing asked yet
    st["asked"] = ["q"]
    assert not ks.requirements_met(st)          # no challenge / alternative
    ks.ensure_alternative(st)
    assert not ks.requirements_met(st)          # no risks
    ks.risk_rules(st)
    assert ks.requirements_met(st)
    assert not ks.ready_to_draft(st)            # slots still unasked
    assert ks.ready_to_draft(st, forced=True)   # explicit "draft"


def test_challenges_measure_nothing_out_too_big_and_contradiction():
    st = ks.new_state(kind="new", lang="en")
    st["slots"] = {"goal": "better payments",
                   "scope_in": ["Tamara", "Stripe", "refunds", "reports", "invoices", "coupons"],
                   "scope_out": [ch.NONE]}
    new = ks.challenge_rules(st)
    assert any("measure" in c for c in new)
    assert any("leaving nothing out" in c for c in new)
    assert any(a.startswith("Alternative") for a in st["alternatives"])
    st["slots"]["scope_out"] = ["refunds"]
    new2 = ks.challenge_rules(st)
    assert any("contradictory" in c for c in new2)
    assert st["contradictions"][-1] == {"source": "rules", "item": "refunds"}
    assert ks.challenge_rules(st) == []  # no repeats


def test_risk_rules_keywords_and_kind_risk_always_present():
    st = ks.new_state(kind="continuation", lang="en")
    st["slots"] = {"goal": "customers pay with Tamara", "constraints": "deadline next week"}
    risks = ks.risk_rules(st)
    assert any("Payments" in r for r in risks) and any("timing" in r for r in risks)
    assert any("inventory" in r for r in risks)
    st_new = ks.new_state(kind="new", lang="ar")
    assert any("تعارض" in r for r in ks.risk_rules(st_new))


def test_unsure_answers_become_assumptions_with_impact():
    st = ks.new_state(kind="continuation", lang="en")
    ks.ask(st)
    _answer(st, "not sure yet")
    c = ks.charter_from(st)
    assert any("best guess" in a["text"] and a["impact"] == "high" for a in c["assumptions"])
    assert any("selected repos" in a["text"] for a in c["assumptions"])


def test_charter_from_versions_and_decisions():
    st = ks.new_state(kind="continuation", lang="en")
    st["slots"] = {"goal": "g", "scope_in": ["a"], "scope_out": ["b"], "users": "customers",
                   "constraints": "use Tamara"}
    st["charter_version"] = 2
    c = ks.charter_from(st, repos=["v1API"])
    assert c["version"] == 3 and c["repos"] == ["v1API"]
    assert "Main users: customers" in c["decisions"] and "Must respect: use Tamara" in c["decisions"]
    assert ch.validate(c) == []


def test_words():
    assert ks.is_approve("Approve") and ks.is_approve("موافق")
    assert not ks.is_approve("approve but change the goal")
    assert ks.is_cancel("إلغاء") and ks.is_draft_request("اكتب الورقة") and ks.is_skip("skip")


def test_merge_llm_is_bounded_and_never_overwrites_answered_slots():
    st = ks.new_state(kind="new", lang="en")
    st["slots"]["goal"] = "mine"
    shown = ks.merge_llm(st, {"challenges": ["c1", "c2", "c3", "c4"], "risks": ["r1"],
                              "slots": {"goal": "llm goal", "scope_out": "x, y", "bogus": "z"},
                              "assumptions": [{"text": "a", "impact": "low"}, "junk"]})
    assert st["slots"]["goal"] == "mine" and st["slots"]["scope_out"] == ["x", "y"]
    assert "bogus" not in st["slots"] and len(st["challenges"]) == 3 and "r1" in shown
    assert ks.merge_llm(st, "not a dict") == []


def test_merge_llm_replaces_the_slot_this_turn_filled_from_raw_text():
    st = ks.new_state(kind="new", lang="en")
    st["slots"]["scope_in"] = ["Tag model"]
    st["pending"] = "scope_out"
    long = ("Keep it small. A separate Tag model with create, list and delete. "
            "Leave OUT: tag rename, auth, pagination, a UI.")
    _answer(st, long)
    assert len(st["slots"]["scope_out"]) > 3  # raw fallback: the whole reply, split
    ks.merge_llm(st, {"slots": {"scope_out": ["tag rename", "auth", "pagination", "UI"],
                                "scope_in": ["something else"]}})
    assert st["slots"]["scope_out"] == ["tag rename", "auth", "pagination", "UI"]
    assert st["slots"]["scope_in"] == ["Tag model"]  # answered earlier → kept
    assert "_raw_slot" not in st
    assert ks.scope_overlap(st) == []
    # next turn without a raw fill: the earlier slot is not overwritten
    ks.merge_llm(st, {"slots": {"scope_out": ["x"]}})
    assert st["slots"]["scope_out"] == ["tag rename", "auth", "pagination", "UI"]


def test_merge_llm_raw_kept_when_llm_silent_and_override_on_change():
    st = ks.new_state(kind="new", lang="en")
    st["pending"] = "scope_out"
    _answer(st, "auth, billing")
    ks.merge_llm(st, {})  # LLM down / no slot → the raw answer stays
    assert st["slots"]["scope_out"] == ["auth", "billing"] and "_raw_slot" not in st
    ks.merge_llm(st, {"slots": {"scope_out": "auth"}}, override=True)  # explicit change
    assert st["slots"]["scope_out"] == ["auth"]


def test_transcript_bounded():
    st = ks.new_state(kind="new", lang="en")
    for i in range(100):
        ks.add_turn(st, "user", f"m{i}")
    assert len(st["turns"]) == 60 and st["turns"][-1]["text"] == "m99"
