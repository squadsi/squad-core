"""W1 small-items #7 - honest acceptance line.

Prod (2026-10-19/20): 5 of 6 scored specs told the customer "0/N criteria met"
and were downgraded to partial_success although every todo shipped: finalize
scored the criteria while the todo rows were still pending (todo_state_reconcile
persists them later). Separately, criteria with no machine check (CI/CD that
only running the pipeline proves) must be reported as such, not as met/unmet."""
from __future__ import annotations

import pytest

from v2.orchestration import coverage_honesty as ch
from v2.orchestration import weighted_acceptance_scorer as was

pytestmark = pytest.mark.unit

CI = ["Pushing to main runs the tests and then deploys automatically",
      "A failing test stops the deployment",
      "The environment is configured for port 8000"]


def _items(verdict="delivered", verif="none", texts=CI):
    return [{"criterion": c, "verdict": verdict, "weight": "must", "verifiability": verif} for c in texts]


def test_all_unverifiable_delivered_is_not_reported_as_unmet():
    s = was.score_acceptance_matrix(_items())
    # not UNMET (no must_missing) — but never 'admit' either (success gate 2026-10-29)
    assert s["recommendation"] == "unverified" and s["must_missing"] == []
    assert s["weighted_pct"] == 0
    assert (s["verified"], s["unverifiable"], s["total"]) == (0, 3, 3)
    ar = was.customer_line(s, "ar")
    assert ("انتأكّد من 0/3" in ar or "تم التحقق من 0/3" in ar) and "3 ما بينفع يتحقّق منها إلا بعد التشغيل" in ar
    assert "غير مكتمل" not in ar and "مستوفاة" not in ar
    en = was.customer_line(s, "en")
    assert "0/3 verified; 3 can only be verified once it runs" in en
    assert "not complete" not in en and "met" not in en


def test_mixed_counts_verified_separately():
    items = _items(verif="falsifiable", texts=CI[:1]) + _items(texts=CI[1:])
    line = was.customer_line(was.score_acceptance_matrix(items), "en")
    assert line.startswith("📋 Acceptance criteria: 1/3 verified; 2 can only be verified once it runs")


def test_actually_failed_criterion_stays_an_honest_failure():
    items = _items(verdict="dropped", texts=CI[:1]) + _items(texts=CI[1:])
    s = was.score_acceptance_matrix(items)
    assert s["recommendation"] == "downgrade_partial"
    ar = was.customer_line(s, "ar")
    assert "معيار أساسي غير مكتمل" in ar and "0/3" in ar


def test_checkable_only_spec_keeps_the_original_line():
    s = was.score_acceptance_matrix(_items(verif="falsifiable", texts=CI[:2]))
    assert was.customer_line(s, "ar") == "📋 معايير القبول: 2/2 مستوفاة (موزونة 100%)."
    assert was.customer_line(s, "en", {"proven": 1}) == (
        "📋 Acceptance criteria: 2/2 met (weighted 100%), 1 proven red→green.")


@pytest.fixture
def fake_spec(monkeypatch):
    from v2 import spec as _spec
    todos = [
        {"id": "t1", "state": "pending", "data": {"title": "Add CI workflow"}},
        {"id": "t2", "state": "executing", "data": {"title": "Add EB config"}},
        {"id": "t3", "state": "pending", "data": {"title": "Never ran"}},
    ]
    milestones = {"t1": [{"status": "complete"}], "t2": [{"status": "failed"}], "t3": []}
    rollup = {"t1": "completed", "t2": "failed", "t3": "pending"}
    monkeypatch.setattr(_spec, "get_spec", lambda sid: {
        "acceptance_criteria": ["c1", "c2", "c3"],
        "analysis": {"acceptance_coverage": [
            {"criterion": "c1", "covered_by_todo_titles": ["Add CI workflow"]},
            {"criterion": "c2", "covered_by_todo_titles": ["Add EB config"]},
            {"criterion": "c3", "covered_by_todo_titles": ["Never ran"]},
        ]}})
    monkeypatch.setattr(_spec, "list_todos_for_spec", lambda sid: [dict(t) for t in todos])
    monkeypatch.setattr(_spec, "roll_up_todo_state", lambda tid: rollup[tid])
    monkeypatch.setattr(_spec, "list_milestones_for_todo", lambda tid: milestones[tid])
    return todos


def test_report_judges_unreconciled_todos_by_their_milestones(fake_spec):
    verdicts = {r["criterion"]: r["verdict"] for r in ch.build_report("spec_x")}
    assert verdicts == {"c1": "delivered", "c2": "dropped", "c3": "dropped"}


def test_terminal_rows_are_taken_as_is(fake_spec, monkeypatch):
    from v2 import spec as _spec
    fake_spec[0]["state"] = "failed"  # explicit terminal row wins over the rollup
    monkeypatch.setattr(_spec, "list_todos_for_spec", lambda sid: [dict(t) for t in fake_spec])
    verdicts = {r["criterion"]: r["verdict"] for r in ch.build_report("spec_x")}
    assert verdicts["c1"] == "dropped"


def test_shipped_nothing_rollup_is_not_stamped_delivered(fake_spec, monkeypatch):
    from v2 import spec as _spec
    monkeypatch.setattr(_spec, "list_milestones_for_todo", lambda tid: [{"status": "cancelled"}])
    verdicts = {r["criterion"]: r["verdict"] for r in ch.build_report("spec_x")}
    assert verdicts["c1"] == "dropped"
