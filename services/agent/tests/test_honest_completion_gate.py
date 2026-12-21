"""Honest-completion gate decision (spec_3a0569, 2026-09-30).

Piece 1: a real acceptance criterion with NO work item planned (coverage
verdict `not_planned`) → honest block. Piece 2: a persisted high-confidence
stub verdict on a critical criterion → block. Proves mode (off/shadow/apply)
and scope (critical/all) gating + fail-open discipline.
"""
from __future__ import annotations

import importlib

import pytest

import v2.orchestration.honest_completion_gate as hcg


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("SQ_HONEST_COMPLETION_SCOPE", raising=False)
    importlib.reload(hcg)
    yield
    importlib.reload(hcg)


# ── Piece 1: no work item planned → honest block (fleet-wide, near-zero FP) ──


def test_not_planned_criterion_blocks_when_apply(monkeypatch):
    importlib.reload(hcg)
    report = [
        {"criterion": "record the subscription", "verdict": "not_planned",
         "detail": "no work item was planned for this"},
        {"criterion": "verify signature", "verdict": "delivered"},
    ]
    v = hcg.evaluate(coverage_report=report, stub_hits=[])
    assert v["block"] is True
    assert v["unaddressed"] == ["record the subscription"]
    assert "no_work_item" in v["reasons"]
    assert "record the subscription" in v["cause"]


def test_delivered_and_partial_do_not_block(monkeypatch):
    importlib.reload(hcg)
    report = [
        {"criterion": "a", "verdict": "delivered"},
        {"criterion": "b", "verdict": "partial"},
        {"criterion": "c", "verdict": "unverified"},
    ]
    v = hcg.evaluate(coverage_report=report, stub_hits=[])
    assert v["block"] is False
    assert v["reasons"] == []


# ── Piece 2: effect-stub → block, scoped to critical paths first ─────────────


def test_stub_on_critical_criterion_blocks_by_default_scope(monkeypatch):
    importlib.reload(hcg)
    hits = [{
        "title": "process webhook",
        "criterion": "record the subscription and charge the customer",
        "reason": "the handler only logs and returns with no side effect",
    }]
    v = hcg.evaluate(coverage_report=[], stub_hits=hits, critical_spec=True)
    assert v["block"] is True
    assert "effect_stub" in v["reasons"]
    assert v["stub_blockers"]


def test_stub_on_noncritical_criterion_does_not_block_in_critical_scope(monkeypatch):
    importlib.reload(hcg)
    hits = [{
        "title": "sync cache",
        "criterion": "save the rendered page to the cache",
        "reason": "the handler only logs and returns with no side effect",
    }]
    v = hcg.evaluate(coverage_report=[], stub_hits=hits, critical_spec=False)
    assert v["block"] is False


def test_stub_widened_scope_blocks_any_path(monkeypatch):
    monkeypatch.setenv("SQ_HONEST_COMPLETION_SCOPE", "all")
    importlib.reload(hcg)
    hits = [{"title": "sync cache",
             "criterion": "save the rendered page to the cache",
             "reason": "no side effect"}]
    v = hcg.evaluate(coverage_report=[], stub_hits=hits, critical_spec=False)
    assert v["block"] is True


def test_mode_apply_blocks_when_set(monkeypatch):
    importlib.reload(hcg)
    report = [{"criterion": "record it", "verdict": "not_planned"}]
    v = hcg.evaluate(coverage_report=report, stub_hits=[])
    assert v["mode"] == "apply"
    assert v["block"] is True


# ── word-bounded critical classifier (fable review: over-classification) ─────


def test_word_bounded_critical_does_not_overclassify(monkeypatch):
    importlib.reload(hcg)
    for text in ("parse the request payload",
                 "store the author of the post",
                 "run the tokenizer over the text",
                 "render the billboard image"):
        v = hcg.decide_for_spec("", request_text=text)  # fail-open path
        assert v["block"] is False  # no crash; not critical
    # And the classifier itself:
    assert hcg._looks_critical("parse the request payload") is False
    assert hcg._looks_critical("store the author of the post") is False
    assert hcg._looks_critical("run the tokenizer over the text") is False
    assert hcg._looks_critical("render the billboard image") is False


def test_word_bounded_critical_still_catches_real_domains():
    assert hcg._looks_critical("charge the customer via stripe") is True
    assert hcg._looks_critical("record the subscription") is True
    assert hcg._looks_critical("verify the webhook signature") is True
    assert hcg._looks_critical("process the refund") is True
    assert hcg._looks_critical("issue an auth token") is True
    assert hcg._looks_critical("collect the payment") is True


def test_payload_author_stub_does_not_block_in_critical_scope(monkeypatch):
    importlib.reload(hcg)
    hits = [{"title": "store payload",
             "criterion": "save the request payload to disk",
             "reason": "the handler only logs and returns with no side effect"}]
    v = hcg.evaluate(coverage_report=[], stub_hits=hits, critical_spec=False)
    assert v["block"] is False


# ── P1-c: finalize recompute kills stale per-todo verdicts ───────────────────
# (2026-09-30 fable review). The per-todo `stub_verdict` is frozen off the diff
# at each todo's completion; a legit decomposition (skeleton todo, then real-
# write todo) or a stale is_stub surviving a redo must be re-checked against the
# spec's FINAL diff before it may block.

_REAL_FINAL_DIFF = """diff --git a/webhooks.py b/webhooks.py
@@ -1,2 +1,5 @@
+def handle(event):
+    logger.info("got %s", event.id)
+    cursor.execute("INSERT INTO subs (id) VALUES (%s)", (event.id,))
+    db.commit()
"""

_STILL_STUB_FINAL_DIFF = """diff --git a/Webhooks/Handler.cs b/Webhooks/Handler.cs
@@ -10,3 +10,6 @@ public class Handler
+    public Task HandleSubscriptionCreated(Event e)
+    {
+        _logger.LogInformation("got {Id}", e.Id);
+        return Task.CompletedTask;
+    }
"""


def test_recompute_drops_stale_hit_when_final_diff_is_real(monkeypatch):
    # Skeleton todo left is_stub=true, but the real write landed in the final
    # diff → recompute sees a real INSERT → hit is dropped (no block).
    monkeypatch.setattr(hcg, "_projects_for_hit", lambda sid, h: ["p1"])
    monkeypatch.setattr(hcg, "_final_diff_for_project",
                        lambda sid, pid: _REAL_FINAL_DIFF)
    hits = [{"title": "skeleton handler",
             "criterion": "record the subscription in the database",
             "reason": "log + return"}]
    kept = hcg.recompute_stub_hits("spec1", hits)
    assert kept == []


def test_recompute_keeps_hit_when_still_a_stub_in_final_diff(monkeypatch):
    monkeypatch.setattr(hcg, "_projects_for_hit", lambda sid, h: ["p1"])
    monkeypatch.setattr(hcg, "_final_diff_for_project",
                        lambda sid, pid: _STILL_STUB_FINAL_DIFF)
    hits = [{"title": "webhook handler",
             "criterion": "record the subscription in the database",
             "reason": "log + return"}]
    kept = hcg.recompute_stub_hits("spec1", hits)
    assert len(kept) == 1


def test_recompute_keeps_snapshot_when_no_final_diff(monkeypatch):
    # Fail-open: no resolvable final diff → can't clear → snapshot stands.
    monkeypatch.setattr(hcg, "_projects_for_hit", lambda sid, h: ["p1"])
    monkeypatch.setattr(hcg, "_final_diff_for_project", lambda sid, pid: "")
    hits = [{"title": "h", "criterion": "record the subscription", "reason": "x"}]
    assert len(hcg.recompute_stub_hits("spec1", hits)) == 1


def test_recompute_keeps_snapshot_when_project_unresolvable(monkeypatch):
    monkeypatch.setattr(hcg, "_projects_for_hit", lambda sid, h: [])
    hits = [{"title": "h", "criterion": "record the subscription", "reason": "x"}]
    assert len(hcg.recompute_stub_hits("spec1", hits)) == 1


def test_skeleton_then_write_decomposition_does_not_block_after_recompute(monkeypatch):
    importlib.reload(hcg)
    monkeypatch.setattr(hcg, "collect_stub_hits", lambda sid: [
        {"title": "A skeleton", "criterion": "charge the customer on renewal",
         "reason": "log + return"}])
    monkeypatch.setattr(hcg, "_projects_for_hit", lambda sid, h: ["p1"])
    monkeypatch.setattr(hcg, "_final_diff_for_project", lambda sid, pid: """@@ +1
+def charge(event):
+    stripe.charge(amount=event.amount, customer=event.cust)
+    return
""")
    import v2.orchestration.coverage_honesty as ch
    monkeypatch.setattr(ch, "build_report", lambda sid: [])
    v = hcg.decide_for_spec("spec1", request_text="charge the customer via stripe")
    assert v["block"] is False
    assert v["stub_blockers"] == []


def test_recompute_defensive_on_bad_hits(monkeypatch):
    assert hcg.recompute_stub_hits("", []) == []
    assert hcg.recompute_stub_hits("spec1", []) == []
    # A hit with no criterion is kept as-is (can't recompute a nameless hit).
    monkeypatch.setattr(hcg, "_projects_for_hit", lambda sid, h: ["p1"])
    kept = hcg.recompute_stub_hits("spec1", [{"title": "x", "criterion": ""}, None])
    assert len(kept) == 1


# ── fail-open discipline ─────────────────────────────────────────────────────


def test_evaluate_defensive_on_bad_shapes():
    v = hcg.evaluate(coverage_report=[None, "x", {"verdict": 5}], stub_hits=[42, None])
    assert v["block"] is False
    assert v["unaddressed"] == []
    assert v["stubs"] == []


def test_decide_for_spec_fail_open_on_error(monkeypatch):
    # No spec id + a broken coverage import path → non-blocking verdict.
    v = hcg.decide_for_spec("", request_text="stripe subscription webhook")
    assert v["block"] is False
    assert v.get("stubs") == []


def test_collect_stub_hits_fail_open_without_db():
    # No DB in unit context → [] (never fabricates a stub).
    assert hcg.collect_stub_hits("nonexistent-spec") == []
    assert hcg.collect_stub_hits("") == []


# ── finalize state transition (honest_state_from_verdict) ────────────────────


def test_unaddressed_criterion_makes_completed_an_honest_fail():
    # Scenario (1): a milestone with an unaddressed real criterion → NOT completed.
    verdict = {"block": True, "unaddressed": ["record the subscription"],
               "stub_blockers": []}
    assert hcg.honest_state_from_verdict("completed", verdict) == "failed"


def test_effect_stub_only_makes_completed_a_partial():
    # Scenario (2): a stub-only block downgrades to partial (code shipped).
    verdict = {"block": True, "unaddressed": [],
               "stub_blockers": [{"criterion": "charge the customer"}]}
    assert hcg.honest_state_from_verdict("completed", verdict) == "partial_success"


def test_non_block_verdict_leaves_completed_untouched():
    # Scenario (3)/(5): real impl / flag off → today's behavior (completed).
    assert hcg.honest_state_from_verdict(
        "completed", {"block": False, "unaddressed": [], "stub_blockers": []}) \
        == "completed"


def test_only_clean_completed_is_ever_adjusted():
    verdict = {"block": True, "unaddressed": ["x"], "stub_blockers": []}
    for st in ("partial_success", "failed", "no_changes_needed",
               "completed_unverified", "cancelled"):
        assert hcg.honest_state_from_verdict(st, verdict) == st


def test_state_transition_defensive_on_bad_verdict():
    assert hcg.honest_state_from_verdict("completed", None) == "completed"
    assert hcg.honest_state_from_verdict("completed", "x") == "completed"
