"""P2.2 — per-todo cumulative planning-round budget.

Guarantees:
- `used()` reads milestone.data.planning_rounds_total, defaults 0, never raises
  on bad shapes.
- `exhausted()` is True only once the cumulative rounds reach the ops-tunable
  budget.
- Default budget (400) is a behavioural no-op on current traffic (max observed
  planning rounds was 181).
"""
from v2 import planning_budget as pb


def test_used_defaults_and_bad_shapes():
    assert pb.used({}) == 0
    assert pb.used({"data": {}}) == 0
    assert pb.used({"data": {"planning_rounds_total": 150}}) == 150
    assert pb.used({"data": None}) == 0
    assert pb.used(None) == 0


def test_exhausted_against_budget(monkeypatch):
    monkeypatch.setattr(pb, "budget", lambda tenant_id="": 120)
    assert pb.exhausted({"data": {"planning_rounds_total": 130}}) is True
    assert pb.exhausted({"data": {"planning_rounds_total": 120}}) is True
    assert pb.exhausted({"data": {"planning_rounds_total": 119}}) is False
    assert pb.exhausted({}) is False


def test_default_budget_is_a_noop_on_current_traffic(monkeypatch):
    # No ops override → default 400, which is above the measured max (181), so
    # the entry gate never fires until the budget is tuned DOWN in ops.
    monkeypatch.setattr(pb, "budget", lambda tenant_id="": 400)
    assert pb.exhausted({"data": {"planning_rounds_total": 181}}) is False
    assert pb.exhausted({"data": {"planning_rounds_total": 400}}) is True
