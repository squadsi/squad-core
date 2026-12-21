"""Reuse a valid plan on the FIRST retry instead of re-deriving it on the
expensive escalated model (2026-07-18 cost dig). Flag-OFF by default; only
attempt 2 with a valid stored plan reuses — attempt 1 and 3+ re-plan.
"""
import flags
from v2.orchestration import retry_reuse_plan as rrp

_GOOD = "files_to_modify: src/app/checkout.ts — add gateway handling for all 6 providers ..."


def test_flag_default_off(monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda k, **kw: False)
    assert rrp.enabled() is False
    assert rrp.should_reuse(2, _GOOD) is False        # off ⇒ never reuse


def test_reuse_on_attempt_2_with_valid_plan(monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda k, **kw: True)
    assert rrp.should_reuse(2, _GOOD) is True


def test_no_reuse_on_attempt_1(monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda k, **kw: True)
    assert rrp.should_reuse(1, _GOOD) is False         # first pass has no prior plan


def test_no_reuse_on_attempt_3_replans(monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda k, **kw: True)
    # attempt 3 deliberately re-plans (the plan-may-be-wrong shot)
    assert rrp.should_reuse(3, _GOOD) is False


def test_no_reuse_when_plan_empty(monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda k, **kw: True)
    assert rrp.should_reuse(2, "") is False
    assert rrp.should_reuse(2, "   ") is False


def test_no_reuse_when_plan_was_the_failure(monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda k, **kw: True)
    # a prior plan that itself failed/escaped must NOT be reused — re-plan
    for bad in ("PLAN_PARSE_FAILED: no machine plan",
                "NO_CHANGES_NEEDED",
                "ASK_USER: which gateway?",
                "BLOCKED: missing credentials"):
        assert rrp.should_reuse(2, bad) is False


def test_is_valid_stored_plan():
    assert rrp.is_valid_stored_plan(_GOOD) is True
    assert rrp.is_valid_stored_plan("") is False
    assert rrp.is_valid_stored_plan("short") is False
    assert rrp.is_valid_stored_plan("x" * 39) is False     # under the length floor


def test_plan_result_shape_is_clean():
    r = rrp.plan_result_from(_GOOD)
    assert r["plan_text"] == _GOOD
    assert r["error"] == "" and r["no_diff"] is False
    assert r["ask_user"] is False and r["blocked"] is False
    assert r["reused_prior_plan"] is True


def test_never_raises(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("flags down")
    monkeypatch.setattr(flags, "is_on", boom)
    # 2026-07-18 lock-in: a flag-store failure falls back to the locked-in
    # default (ON), never to the pre-lock-in legacy behavior.
    assert rrp.enabled() is True
    assert rrp.should_reuse(2, _GOOD) is True
    assert rrp.is_valid_stored_plan(None) is False
