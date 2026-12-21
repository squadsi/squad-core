"""test_lock_semantics — Gate 3.5: Hybrid contract lock. A consumer commit locks
a contract; once locked, a producer re-pin is forbidden in strict (allowed +
logged in shadow). Pre-lock relock stays allowed.
"""
from v2.contracts import lock_semantics as ls


def _contract(locked=False):
    c = {"id": "c1", "endpoint": {"method": "POST", "path": "/x"},
         "producer": {"project_id": "be", "todo_idx": 0},
         "consumers": [{"project_id": "fe", "todo_idx": 1, "todo_id": "todo_fe"}]}
    if locked:
        c["consumer_locked"] = True
    return c


def test_is_locked():
    assert ls.is_locked(_contract(locked=True)) is True
    assert ls.is_locked(_contract(locked=False)) is False


def test_reconcile_allowed_when_unlocked():
    assert ls.reconcile_allowed(_contract(locked=False)) is True


def test_reconcile_blocked_when_locked():
    # direct enforcement: a consumer-locked contract can never be re-pinned
    assert ls.reconcile_allowed(_contract(locked=True)) is False


def test_is_consumer_matches_by_todo_id_and_idx():
    c = _contract()
    assert ls._is_consumer(c, "fe", 1, "todo_fe") is True
    assert ls._is_consumer(c, "fe", 9, "") is False        # wrong idx, no id
    assert ls._is_consumer(c, "be", 0, "") is False        # that's the producer


def test_calls_contract_route_precise():
    c = _contract()  # endpoint POST /x
    assert ls._calls_contract(c, {("POST", "/x")}) is True
    assert ls._calls_contract(c, {("GET", "/other")}) is False
    assert ls._calls_contract(c, set()) is False
