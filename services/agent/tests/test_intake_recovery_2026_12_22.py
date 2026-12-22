"""pytest #14853 run 2 (2026-12-22): a request whose intake died on a DB restart is retried by itself, and the same
request re-sent is never swallowed as «adding this to the same request» by the dead intake."""
from __future__ import annotations

import asyncio
import time

import pytest

from v2 import intake_recovery as ir


@pytest.fixture(autouse=True)
def _clean():
    ir._reset_for_tests()
    yield
    ir._reset_for_tests()


class OperationalError(Exception):
    pass


def test_infra_errors_are_recognised():
    assert ir.is_infra_error(OperationalError("x"))
    assert ir.is_infra_error(RuntimeError('connection to server at "postgres" (172.19.0.4), port 5432 failed: '
                                          "FATAL:  the database system is in recovery mode"))
    try:
        try:
            raise ConnectionResetError("peer")
        except ConnectionResetError as inner:
            raise ValueError("wrapped") from inner
    except ValueError as e:
        assert ir.is_infra_error(e)
    assert not ir.is_infra_error(KeyError("spec_id"))
    assert not ir.is_infra_error(ValueError("bad plan"))


REQ = "Implement pytest #14853: expose FixtureFunctionDefinition"


def _session(created, text=REQ, **data):
    return {"id": "s1", "state": "intake", "created_at": created, "data": data,
            "messages": [{"role": "user", "text": text}]}


def test_resent_request_restarts_a_crashed_intake():
    s = _session(time.time() - 600)
    assert not ir.should_restart(s, "p", "and also add docs")     # alive, a real follow-up joins
    ir.mark_failed("p", REQ, "OperationalError")
    assert ir.should_restart(s, "p", REQ)                          # crashed → start over
    assert ir.should_restart(s, "p", "Nothing happened, please start")
    fresh = _session(time.time() + 5)                              # the new session made by the retry
    assert not ir.should_restart(fresh, "p", "and also add docs")


def test_stamped_session_restarts_after_a_process_restart():
    s = _session(time.time() - 600, intake_failed_at=time.time() - 60)
    assert ir.should_restart(s, "p", "anything")


def test_identical_resend_with_no_live_handler_restarts():
    s = _session(time.time() - 300)
    with ir.live("p", REQ):                       # only this (re-sent) message is being handled
        assert ir.should_restart(s, "p", "  implement pytest #14853:   expose FixtureFunctionDefinition ")
        with ir.live("p", REQ):                   # the first one still runs → join, not restart
            assert not ir.should_restart(s, "p", REQ)
    assert not ir.should_restart({**s, "state": "pending_approval"}, "p", REQ)


def test_gate_exception_retry_then_proceeds():
    """Simulated gate/DB exception: the retry waits for the DB, runs again and proceeds."""
    calls, slept, oks = [], [], []
    probe_answers = iter([False, True, True, True])

    async def run():
        calls.append(1)
        if len(calls) == 1:
            raise OperationalError("server closed the connection unexpectedly")
        return "proceeded"

    async def sleep(s):
        slept.append(s)

    async def main():
        t = ir.schedule_retry(ir.key_of("p", REQ), run, delays=(15, 30, 60), sleep=sleep,
                              probe=lambda: next(probe_answers), on_ok=lambda: oks.append(1))
        again = ir.schedule_retry(ir.key_of("p", REQ), run, sleep=sleep, probe=lambda: True)
        assert again is t                        # one retry loop per request
        return await t

    assert asyncio.run(main()) == "ok"
    assert len(calls) == 2 and oks == [1]
    assert slept[:3] == [15, 5, 30]              # backoff + waiting for the DB to answer


def test_non_infra_error_stops_and_give_up_after_budget():
    async def sleep(s):
        return None

    async def bug():
        raise KeyError("x")
    assert asyncio.run(ir._loop("k", bug, delays=(1, 1), sleep=sleep, probe=lambda: True, on_ok=None,
                                on_give_up=None)) == "error"
    gave = []

    async def down():
        raise OperationalError("db down")

    async def give_up():
        gave.append(1)
    assert asyncio.run(ir._loop("k", down, delays=(1, 1), sleep=sleep, probe=lambda: True, on_ok=None,
                                on_give_up=give_up)) == "gave_up"
    assert gave == [1]


def test_off_switch(monkeypatch):
    monkeypatch.setenv("SQ_INTAKE_RETRY", "off")

    async def run():
        return None

    async def main():
        return ir.schedule_retry("k", run)
    assert asyncio.run(main()) is None


def test_user_texts():
    assert "saved" in ir.text_for(ir.RETRYING_TEXT, "en") and "No need to re-send" in ir.text_for(ir.RETRYING_TEXT, "en")
    assert ir.text_for(ir.RETRYING_TEXT, "ar").startswith("⚠️")

def test_first_index_gate_keeps_waiting_through_a_db_restart():
    from v2 import first_index_gate as fig
    n = {"reads": 0}

    def read(pids):
        n["reads"] += 1
        if n["reads"] <= 2:
            raise OperationalError("the database system is in recovery mode")
        return {}

    async def sleep(s):
        return None

    async def send(t):
        return None
    res = asyncio.run(fig.wait_for_first_index({"p1": {"name": "pytest"}}, send, read=read, sleep=sleep))
    assert n["reads"] == 3 and not res["timed_out"]


def test_spec_gen_infra_crash_reraises_for_the_retry():
    import inspect

    from v2.orchestration import spec_orchestrator as so
    src = inspect.getsource(so)
    i = src.index("spec_gen.crashed")
    j = src.index("_irec.is_infra_error(_gx)", i)
    k = src.index("_classify_spec_gen_error(_err_str)", i)
    assert j < k                      # an infra crash re-raises before the «try again» message is built
    assert "raise" in src[j:k]
    assert "live_for_phone(phone)" in src[j - 200:k]   # only when main's handler can retry it


def test_live_for_phone():
    from v2 import intake_recovery as ir
    ir._reset_for_tests()
    assert ir.live_for_phone("web:u1") is False
    with ir.live("web:u1", "hello"):
        assert ir.live_for_phone("web:u1") is True
        assert ir.live_for_phone("web:u2") is False
    assert ir.live_for_phone("web:u1") is False
