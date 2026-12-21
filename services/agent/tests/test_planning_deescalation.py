"""Z-Cost-Now — planning_deescalation unit tests (pure contextvar logic)."""
import importlib

import pytest

pd = importlib.import_module("v2.orchestration.planning_deescalation")


@pytest.fixture()
def flag_on(monkeypatch):
    monkeypatch.setattr(pd, "enabled", lambda: True)


class TestAdjust:
    def test_noop_when_flag_off(self, monkeypatch):
        monkeypatch.setattr(pd, "enabled", lambda: False)
        tok = pd._plan_priority_var.set(0)
        try:
            assert pd.adjust("planning", 2) == 2
        finally:
            pd._plan_priority_var.reset(tok)

    def test_noop_on_rung_zero(self, flag_on):
        # rp=0 short-circuits before any flag/var read.
        assert pd.adjust("planning", 0) == 0

    def test_noop_for_execution_stage(self, flag_on):
        # Execution keeps the full ladder — three independent shots doctrine.
        tok = pd._plan_priority_var.set(0)
        try:
            assert pd.adjust("execution", 2) == 2
        finally:
            pd._plan_priority_var.reset(tok)

    def test_noop_when_no_rung_recorded(self, flag_on):
        assert pd.adjust("planning", 2) == 2

    def test_clamps_planning_to_plan_side_rung(self, flag_on):
        tok = pd._plan_priority_var.set(0)
        try:
            assert pd.adjust("planning", 2) == 0
            assert pd.adjust("analysis", 1) == 0
        finally:
            pd._plan_priority_var.reset(tok)

    def test_bad_plan_keeps_escalation(self, flag_on):
        tok = pd._plan_priority_var.set(2)
        try:
            assert pd.adjust("planning", 2) == 2
        finally:
            pd._plan_priority_var.reset(tok)

    def test_never_raises(self, monkeypatch):
        monkeypatch.setattr(
            pd, "enabled",
            lambda: (_ for _ in ()).throw(RuntimeError("boom")))
        assert pd.adjust("planning", 3) == 3


class TestSetForAttempt:
    def test_none_when_flag_off(self, monkeypatch):
        monkeypatch.setattr(pd, "enabled", lambda: False)
        assert pd.set_for_attempt(3, "PLAN_PARSE_FAILED") is None

    def test_none_on_first_attempt(self, flag_on):
        assert pd.set_for_attempt(1, "a perfectly fine plan " * 5) is None

    def test_valid_plan_pins_rung_zero(self, flag_on):
        # Execution failed, plan was sound → planning stays cheap.
        tok = pd.set_for_attempt(3, "Changes:\n- edit foo.py to add the coupon field validation")
        try:
            assert pd._plan_priority_var.get() == 0
        finally:
            pd.reset(tok)

    def test_bad_plan_escalates(self, flag_on):
        tok = pd.set_for_attempt(3, "PLAN_PARSE_FAILED: model emitted prose")
        try:
            assert pd._plan_priority_var.get() == 2
        finally:
            pd.reset(tok)

    def test_trivial_plan_counts_as_bad(self, flag_on):
        tok = pd.set_for_attempt(2, "stub")
        try:
            assert pd._plan_priority_var.get() == 1
        finally:
            pd.reset(tok)

    def test_reset_restores_default(self, flag_on):
        tok = pd.set_for_attempt(2, "PLAN_PARSE_FAILED")
        pd.reset(tok)
        assert pd._plan_priority_var.get() is None

    def test_reset_none_token_is_safe(self):
        pd.reset(None)


class TestEndToEnd:
    def test_execution_failure_scenario(self, flag_on):
        """The spec_cf2ea110 anatomy: sound plan, execution flaked, attempt 3
        re-plans — planning must stay rung 0 while execution stays rung 2."""
        sound_plan = "Changes:\n" + "- real edits with reasons\n" * 5
        tok = pd.set_for_attempt(3, sound_plan)
        try:
            assert pd.adjust("planning", 2) == 0
            assert pd.adjust("analysis", 2) == 0
            assert pd.adjust("execution", 2) == 2
        finally:
            pd.reset(tok)
