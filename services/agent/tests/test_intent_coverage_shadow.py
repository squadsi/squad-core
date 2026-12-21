"""spec_03240438 (2026-07-25): a ticket-status bug was planned as "settings api
routes" and the frontend shipped nothing, yet the spec completed. The live
coverage gate only checks discovery-INVENTORY coverage (are the found components
in the plan) — both projects were planned, so it passed. What it never checks:
does the plan address the customer's LITERAL ask.

`intent_coverage` judges request-vs-todos but was dormant. This wires it LOG-ONLY
(shadow) after the inventory gate — measure the missed-ask rate + false positives
before it ever blocks or asks. These tests pin (a) the shadow is safe: flag-gated
default-OFF and can never mutate `result` (no block/regression), and (b) the
intent_coverage contract the wiring depends on.
"""
import pathlib

_ORCH = (pathlib.Path(__file__).resolve().parents[1]
         / "v2" / "orchestration" / "spec_orchestrator.py")
SRC = _ORCH.read_text()


def test_still_never_blocks_the_spec():
    # ACTIVE now means "surface + measure", NEVER "block". The call site must
    # still NOT assign back into `result`, and the method stays void + logs.
    assert "self._shadow_intent_coverage(" in SRC
    assert "result = self._shadow_intent_coverage" not in SRC
    seg = SRC[SRC.find("def _shadow_intent_coverage"):
              SRC.find("def _shadow_intent_coverage") + 3500]
    assert "-> None:" in seg and "_log.info" in seg


def test_emits_the_miss_as_a_measured_failure_cause():
    # the activation: a confident miss is emitted as failure_cause so it lands
    # in the self-backlog ledger (owner spec_generation/squad).
    seg = SRC[SRC.find("def _shadow_intent_coverage"):
              SRC.find("def _shadow_intent_coverage") + 3500]
    assert '"cause": "intent_coverage_miss"' in seg
    assert 'kind="failure_cause"' in seg


def test_shadow_runs_after_the_inventory_gate_and_only_when_ok():
    gate = SRC.find("_enforce_coverage_gate(\n")
    call = SRC.find("self._shadow_intent_coverage(")
    assert gate != -1 and call != -1 and gate < call, \
        "shadow must run after the inventory coverage gate"
    # only measures shippable specs
    pre = SRC[max(0, call - 200):call]
    assert 'if result.get("ok"):' in pre


def test_shadow_uses_a_cheap_validation_model_call():
    seg = SRC[SRC.find("def _shadow_intent_coverage"):
              SRC.find("def _shadow_intent_coverage") + 3000]
    assert '_get_litellm_model("validation")' in seg
    assert "_llm_structured_call" in seg
    assert "build_coverage_prompt(request, todos)" in seg


# ── the intent_coverage contract the wiring depends on ───────────────────────

def test_missed_asks_and_ambiguity_contract():
    from v2.agents.intent_coverage import is_ambiguous, missed_asks
    # high-confidence + genuinely missing → surfaced
    v_missing = {"covered": False, "confidence": 0.9,
                 "missing": ["admin can reply to the ticket"], "ambiguous": False}
    assert missed_asks(v_missing) == ["admin can reply to the ticket"]
    # covered → nothing
    assert missed_asks({"covered": True, "confidence": 0.9, "missing": []}) == []
    # below the confidence floor → suppressed (a false 'missing' wastes a re-do)
    assert missed_asks({"covered": False, "confidence": 0.1,
                        "missing": ["x"]}) == []
    # two readings + confident → ambiguous
    assert is_ambiguous({"ambiguous": True, "confidence": 0.9,
                         "readings": ["a", "b"]}) is True
    assert is_ambiguous({"ambiguous": False, "confidence": 0.9,
                         "readings": []}) is False
