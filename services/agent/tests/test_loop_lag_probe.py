"""test_loop_lag_probe.py — P0.5 event-loop lag probe basics."""
import asyncio


def test_noop_outside_event_loop(monkeypatch):
    """Calling without a running loop must not raise or mark started."""
    import observability.loop_lag as ll
    monkeypatch.setattr(ll, "_started", False)
    ll.start_loop_lag_probe()
    assert ll._started is False


def test_starts_once_inside_loop(monkeypatch):
    import observability.loop_lag as ll
    monkeypatch.setattr(ll, "_started", False)

    async def scenario():
        ll.start_loop_lag_probe()
        assert ll._started is True
        tasks_after_first = {t.get_name() for t in asyncio.all_tasks()}
        ll.start_loop_lag_probe()  # idempotent — no second task
        tasks_after_second = [t for t in asyncio.all_tasks()
                              if t.get_name() == "loop_lag_probe"]
        assert "loop_lag_probe" in tasks_after_first
        assert len(tasks_after_second) == 1
        for t in tasks_after_second:
            t.cancel()

    asyncio.run(scenario())
