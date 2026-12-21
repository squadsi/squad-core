"""test_plan_verifiability — SHADOW slice 1 of the plan↔verify fix.

The founder's root cause: acceptance criteria are prose never bound to a falsifiable check,
so `completed_unverified` is the default. This module grades a spec's criteria by
verifiability (falsifiable/weak/none) and computes whether the plan WOULD be admitted — in
SHADOW only (measures, never blocks). These tests pin the classifier + the admission rule.
"""
from __future__ import annotations

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from v2 import plan_verifiability as PV  # noqa: E402


class Classify(unittest.TestCase):
    def test_falsifiable_test_tier(self):
        for c in ("The endpoint returns 200 for a valid request",
                  "the unit test passes",
                  "assert the total equals 5"):
            self.assertEqual(PV.classify(c), PV.FALSIFIABLE, c)

    def test_weak_code_shape_tier(self):
        for c in ("A Rate field is added to the Lead table",
                  "the /api/leads route exists",
                  "a new migration is created"):
            self.assertEqual(PV.classify(c), PV.WEAK, c)

    def test_none_semantic_tier(self):
        for c in ("the lesson page shows the content clearly",
                  "the customer is satisfied with the result"):
            self.assertEqual(PV.classify(c), PV.NONE, c)

    def test_structured_dict_criterion(self):
        self.assertEqual(PV.classify({"criterion": "the test passes"}), PV.FALSIFIABLE)

    def test_empty_and_junk_are_none(self):
        for c in ("", "   ", None, 5, [], {}, {"criterion": ""}):
            self.assertEqual(PV.classify(c), PV.NONE, repr(c))

    def test_pathological_value_never_raises(self):
        # a criterion dict whose value explodes on str()/bool() must yield NONE, not raise.
        class Boom:
            def __str__(self): raise RuntimeError("boom")
            def __bool__(self): raise RuntimeError("boom")
        self.assertEqual(PV.classify({"criterion": Boom()}), PV.NONE)
        self.assertFalse(PV.verifiability_report([{"criterion": Boom()}])["falsifiable"])


class Report(unittest.TestCase):
    def test_counts_and_flags(self):
        r = PV.verifiability_report([
            {"criterion": "the test passes"},                  # falsifiable
            {"criterion": "a Rate field is added"},            # weak
            {"criterion": "the user is happy"},                # none
        ])
        self.assertEqual((r["total"], r["falsifiable"], r["weak"], r["none"]), (3, 1, 1, 1))
        self.assertTrue(r["has_prose_only"])
        self.assertFalse(r["all_falsifiable"])
        self.assertFalse(r["has_no_criteria"])

    def test_all_falsifiable(self):
        r = PV.verifiability_report(["the test passes", "returns 200"])
        self.assertTrue(r["all_falsifiable"] and not r["has_prose_only"])

    def test_empty_is_no_criteria(self):
        for ac in ([], None, "nope", [{"criterion": ""}]):
            r = PV.verifiability_report(ac)
            self.assertTrue(r["has_no_criteria"], repr(ac))


class Admission(unittest.TestCase):
    def test_no_criteria_rejected(self):
        v = PV.admission_verdict(PV.verifiability_report([]), risk="high")
        self.assertFalse(v["admit"])

    def test_all_falsifiable_high_admitted(self):
        v = PV.admission_verdict(PV.verifiability_report(["the test passes", "returns 200"]),
                                 risk="high")
        self.assertTrue(v["admit"])

    def test_any_prose_high_rejected(self):
        v = PV.admission_verdict(
            PV.verifiability_report(["the test passes", "the page looks nice"]), risk="high")
        self.assertFalse(v["admit"])

    def test_weak_rejected_at_high_but_admitted_at_low(self):
        rep = PV.verifiability_report(["a Rate field is added to the table"])  # weak
        self.assertFalse(PV.admission_verdict(rep, risk="high")["admit"])
        self.assertTrue(PV.admission_verdict(rep, risk="low")["admit"])

    def test_unknown_risk_defaults_to_falsifiable_floor(self):
        rep = PV.verifiability_report(["a Rate field is added"])  # weak
        self.assertFalse(PV.admission_verdict(rep, risk="banana")["admit"])


class ShadowMode(unittest.TestCase):
    def tearDown(self):
        pass

    def test_record_shadow_on_returns_report_never_raises(self):
        rep = PV.record_shadow(["the test passes", "the user is happy"],
                               spec_id="spec_x", request_type="bug")
        self.assertEqual(rep["total"], 2)
        # junk input must not raise even when on (returns a report, never throws)
        self.assertTrue(PV.record_shadow(None)["has_no_criteria"])
        PV.record_shadow(12345)        # no raise
        PV.record_shadow([object()])   # unclassifiable entry → no raise


class Gate(unittest.TestCase):
    """Slice 2 — the ENFORCEMENT gate. It must be DARK: off/shadow NEVER block,
    only apply blocks, only below the risk floor, and always fail-open."""

    def tearDown(self):
        pass

    # ── DARK: zero behaviour change unless the flag is explicitly `apply` ──
    def test_gate_dark_off_shadow_never_blocks(self):
        for m in ("off", "shadow"):
            # prose-only high-risk AND zero-criteria — the two cases apply WOULD
            # reject — must NOT block while off/shadow.
            self.assertFalse(PV.gate_decision(["the user is happy"], risk="high")["block"], m)
            self.assertFalse(PV.gate_decision([], risk="high")["block"], m)
            self.assertIsNone(PV.gate_plan_machine(
                {"acceptance_criteria": ["the user is happy"], "risk_level": "HIGH"}), m)

    def test_gate_default_off_is_dark(self):
        self.assertFalse(PV.gate_decision(["the user is happy"], risk="high")["block"])
        self.assertIsNone(PV.gate_plan_machine(
            {"acceptance_criteria": ["the user is happy"], "risk_level": "HIGH"}))

    def test_gate_apply_admits_all_falsifiable(self):
        self.assertFalse(
            PV.gate_decision(["the test passes", "returns 200"], risk="high")["block"])

    # ── fail-open: any error → never block ──
    def test_gate_fail_open_on_mode_error(self):
        def boom():
            raise RuntimeError("mode read exploded")
        self.assertFalse(
            PV.gate_decision(["anything"], risk="high", mode_fn=boom)["block"])

    def test_gate_plan_machine_fail_open_on_bad_input(self):
        class Bad:
            def get(self, *a, **k):
                raise RuntimeError("boom")
        self.assertIsNone(PV.gate_plan_machine(Bad()))
        self.assertIsNone(PV.gate_plan_machine(None))      # non-dict → proceed
        self.assertIsNone(PV.gate_plan_machine("nope"))


if __name__ == "__main__":
    unittest.main()
