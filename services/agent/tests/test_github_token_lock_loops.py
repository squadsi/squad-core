"""2026-10-29: the installation-token lock must not be shared across event loops.

After the 2026-10-28 outage restarts the worker's Acme lock kept a waiter
from another loop; every later contended get_installation_token raised
"<Lock> is bound to a different event loop" until the worker restarted.
"""
import asyncio

from api import github_app as gh


def _poison_on_other_loop(iid: int):
    """Hold the lock on loop A and leave a waiter on it; never finish loop A
    (the stuck thread / dead loop of the incident)."""
    loop_a = asyncio.new_event_loop()

    async def hold():
        lock = gh._get_token_lock(iid)
        await lock.acquire()
        loop_a.create_task(lock.acquire())  # waiter bound to loop A
        await asyncio.sleep(0)
        return lock

    lock = loop_a.run_until_complete(hold())
    return loop_a, lock


def test_lock_is_per_loop_and_stable_within_a_loop():
    async def two():
        return gh._get_token_lock(7), gh._get_token_lock(7), gh._get_token_lock(8)

    a1, a2, b = asyncio.run(two())
    assert a1 is a2 and a1 is not b
    c1, _, _ = asyncio.run(two())
    assert c1 is not a1


def test_lock_left_on_another_loop_does_not_poison_this_loop():
    loop_a, poisoned = _poison_on_other_loop(4242)
    try:
        assert poisoned.locked()

        async def use():
            lock = gh._get_token_lock(4242)
            assert lock is not poisoned
            # contended path (a second waiter) must work on this loop
            await lock.acquire()
            waiter = asyncio.ensure_future(lock.acquire())
            await asyncio.sleep(0)
            lock.release()
            await asyncio.wait_for(waiter, 1)
            lock.release()
            return True

        assert asyncio.run(use())
    finally:
        for t in asyncio.all_tasks(loop_a):
            t.cancel()
        loop_a.run_until_complete(asyncio.sleep(0))
        loop_a.close()


def test_cache_miss_fetch_works_after_poisoned_loop(monkeypatch):
    iid = 4343
    loop_a, _ = _poison_on_other_loop(iid)
    gh._token_cache.pop(iid, None)

    class _Resp:
        status_code = 201

        @staticmethod
        def json():
            return {"token": "ghs_test", "expires_at": "2099-01-01T00:00:00Z", "permissions": {}}

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **k):
            return _Resp()

    monkeypatch.setattr(gh, "generate_app_jwt", lambda: "jwt")
    monkeypatch.setattr(gh.httpx, "AsyncClient", lambda *a, **k: _Client())
    import v2.contracts.app_permissions as ap
    monkeypatch.setattr(ap, "remember", lambda *a, **k: None)
    try:
        assert asyncio.run(gh.get_installation_token(iid)) == "ghs_test"
    finally:
        gh._token_cache.pop(iid, None)
        for t in asyncio.all_tasks(loop_a):
            t.cancel()
        loop_a.run_until_complete(asyncio.sleep(0))
        loop_a.close()
