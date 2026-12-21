"""Race guard: a 2nd inbound message while a P4c repair-loop spec-gen is
running for the session must be de-duplicated, not start a 2nd loop. The
decision lives in SpecOrchestrator._spec_gen_in_flight (pure, static)."""
import datetime as dt
import time

from v2.orchestration.spec_orchestrator import SpecOrchestrator

in_flight = SpecOrchestrator._spec_gen_in_flight


def test_not_generating_is_not_in_flight():
    assert in_flight({"state": "spec_pending_approval"}) is False
    assert in_flight({"state": ""}) is False
    assert in_flight({}) is False


def test_generating_recent_is_in_flight():
    assert in_flight({"state": "spec_generating", "updated_at": time.time()}) is True


def test_generating_datetime_recent_is_in_flight():
    assert in_flight(
        {"state": "spec_generating", "updated_at": dt.datetime.utcnow()}
    ) is True


def test_generating_stale_is_not_in_flight(monkeypatch):
    # Worker likely crashed — don't lock the customer out forever.
    monkeypatch.setenv("SQ_SPEC_GENERATING_TTL_SEC", "60")
    stale = time.time() - 600
    assert in_flight({"state": "spec_generating", "updated_at": stale}) is False


def test_generating_unknown_timestamp_assumes_in_flight():
    # No parseable timestamp → conservative: treat as in-flight (the worker
    # clears the state on every terminal outcome anyway).
    assert in_flight({"state": "spec_generating"}) is True
    assert in_flight({"state": "spec_generating", "updated_at": "weird"}) is True
