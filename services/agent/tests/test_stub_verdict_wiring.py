"""Per-todo stub-verdict computation at the _shadow_acceptance seam
(spec_3a0569, 2026-09-30).

Proves the finalize-feeding helper is fail-open: a detector error, a missing
diff, or a non-effect criterion all yield a safe result that NEVER fabricates
a stub block.
"""
from __future__ import annotations

import v2.orchestration.spec_pipeline_v2 as sp


def test_no_effect_criteria_returns_none(monkeypatch):
    # No criterion requires an effect → nothing to check → None (field omitted).
    v = sp._compute_stub_verdict(
        {"id": "s1"}, ["the endpoint returns 200"], {"milestones": []})
    assert v is None


def test_missing_diff_returns_none(monkeypatch):
    # Effect criterion present but no diff resolvable → None (never fabricate).
    monkeypatch.setattr(sp, "_todo_diff_text", lambda spec, result: "")
    v = sp._compute_stub_verdict(
        {"id": "s1"}, ["record the subscription"], {"milestones": []})
    assert v is None


def test_stub_diff_flags_is_stub(monkeypatch):
    diff = ("@@ +1\n"
            "+def handle(event):\n"
            "+    logger.info('got it')\n"
            "+    return None\n")
    monkeypatch.setattr(sp, "_todo_diff_text", lambda spec, result: diff)
    v = sp._compute_stub_verdict(
        {"id": "s1"}, ["record the subscription in the database"],
        {"milestones": []})
    assert v is not None and v["is_stub"] is True
    assert v["criterion"].startswith("record the subscription")


def test_real_impl_is_not_stub(monkeypatch):
    diff = ("@@ +1\n"
            "+def handle(event):\n"
            "+    cursor.execute('INSERT INTO subs VALUES (%s)', (event.id,))\n"
            "+    db.commit()\n")
    monkeypatch.setattr(sp, "_todo_diff_text", lambda spec, result: diff)
    v = sp._compute_stub_verdict(
        {"id": "s1"}, ["record the subscription in the database"],
        {"milestones": []})
    assert v is not None and v["is_stub"] is False


def test_detector_error_fails_open(monkeypatch):
    # Scenario (4): the detector raising must NOT crash / must fall back to None.
    monkeypatch.setattr(sp, "_todo_diff_text", lambda spec, result: "@@ +1\n+x")

    def _boom(*a, **k):
        raise RuntimeError("detector exploded")

    import v2.agents.stub_detector as _sd
    monkeypatch.setattr(_sd, "looks_like_stub", _boom)
    # criterion_requires_effect still works, diff present, but looks_like_stub
    # raises → helper swallows and returns None (today's behavior).
    v = sp._compute_stub_verdict(
        {"id": "s1"}, ["record the subscription"], {"milestones": []})
    assert v is None
