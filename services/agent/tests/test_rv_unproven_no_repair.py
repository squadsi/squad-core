"""green→green (repro never reproduced the bug) must NOT trigger a repair pass
on an already-open PR by default — it ships honestly as unverified."""
import pytest

from v2 import reproduce_verify as rv


class _P:
    def __init__(self, verdict, old, new, detail=""):
        self.verdict, self.old_passed, self.new_passed = verdict, old, new
        self.test_path, self.detail = "t.cs", detail


def test_green_green_is_unproven_by_default(monkeypatch):
    g = rv.gate_from_proof(_P(rv.INCONCLUSIVE, True, True))
    assert g.action == rv.GATE_UNPROVEN
    assert g.action in rv._GATE_ACTIONS


@pytest.mark.parametrize("old,new", [(False, False)])
def test_red_red_still_repairs(monkeypatch, old, new):
    assert rv.gate_from_proof(_P(rv.INCONCLUSIVE, old, new)).action == rv.GATE_REPAIR


def test_contradictory_still_repairs(monkeypatch):
    assert rv.gate_from_proof(_P(rv.CONTRADICTORY, True, False)).action == rv.GATE_REPAIR


def test_confirmed_still_verified():
    assert rv.gate_from_proof(_P(rv.CONFIRMED, False, True)).action == rv.GATE_VERIFIED
