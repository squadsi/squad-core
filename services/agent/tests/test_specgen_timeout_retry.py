"""spec_gen timeout/crash → INTERNAL re-do, never a customer "resend" ask.

Founder rule (2026-07-05): an internal failure is re-executed internally;
it is never the customer's job to resend. Wall-clock timeout attempt 1
re-enqueues a fresh job (new _job_id — arq dedups on id — deferred past the
lock release); only the last attempt fails the session, with an apology that
explicitly says NOT to resend. The crash path mirrors this around arq's own
max_tries retry.
"""
import asyncio
import sys
import types

import pytest

from job_queue import worker as w


def test_reply_never_asks_for_resend():
    for retrying in (True, False):
        text = w._specgen_failure_reply(retrying=retrying)
        assert "resend" not in text.lower()
    assert "restarted" in w._specgen_failure_reply(retrying=True)
    assert "don't need to send it again" in w._specgen_failure_reply(retrying=False)


class _Recorder:
    def __init__(self):
        self.sent = []
        self.session_updates = []
        self.enqueued = []


def _install_stubs(monkeypatch, rec, pool):
    orch_mod = types.ModuleType("v2.orchestration.spec_orchestrator")

    class SpecOrchestrator:
        def __init__(self, _send):
            pass

        async def handle_spec_gen_job(self, **_kw):
            raise asyncio.TimeoutError()

    orch_mod.SpecOrchestrator = SpecOrchestrator
    monkeypatch.setitem(sys.modules, "v2.orchestration.spec_orchestrator", orch_mod)

    shared_mod = types.ModuleType("shared")

    async def wa_send(phone, text, channel=None, chat_id=None):
        rec.sent.append(text)

    shared_mod.wa_send = wa_send
    monkeypatch.setitem(sys.modules, "shared", shared_mod)

    db_mod = types.ModuleType("db")
    db_mod.get_v2_session_by_id = lambda sid: {
        "phone": "+10000000", "channel": "whatsapp", "chat_id": "+10000000"}
    db_mod.update_v2_session = (
        lambda sid, **kw: rec.session_updates.append(kw))
    monkeypatch.setitem(sys.modules, "db", db_mod)

    enq_mod = types.ModuleType("job_queue.enqueue")

    async def _get_pool():
        return pool

    enq_mod._get_pool = _get_pool
    enq_mod._retain_task = lambda t: t.cancel()
    monkeypatch.setitem(sys.modules, "job_queue.enqueue", enq_mod)


class _FakePool:
    def __init__(self, rec):
        self._rec = rec

    async def enqueue_job(self, fn, **kwargs):
        self._rec.enqueued.append((fn, kwargs))


def test_timeout_attempt1_reenqueues_internally(monkeypatch):
    rec = _Recorder()
    _install_stubs(monkeypatch, rec, _FakePool(rec))

    asyncio.run(w.run_spec_gen({}, "s" * 32, "do the thing", "t1", attempt=1))

    assert len(rec.enqueued) == 1
    fn, kw = rec.enqueued[0]
    assert fn == "run_spec_gen"
    assert kw["attempt"] == 2
    assert kw["_job_id"].endswith(":a2")     # fresh id — dodge arq id-dedupe
    assert kw["_defer_by"] == 10             # let `finally` release the lock
    assert len(rec.sent) == 1
    assert "restarted" in rec.sent[0]
    assert "resend" not in rec.sent[0].lower()
    assert rec.session_updates == []         # NOT failed — retry owns it


def test_timeout_last_attempt_fails_honestly(monkeypatch):
    rec = _Recorder()
    _install_stubs(monkeypatch, rec, _FakePool(rec))

    asyncio.run(w.run_spec_gen({}, "s" * 32, "do the thing", "t1",
                               attempt=w._SPEC_GEN_TIMEOUT_ATTEMPTS))

    assert rec.enqueued == []                # no third attempt
    assert len(rec.sent) == 1
    assert "resend" not in rec.sent[0].lower()
    assert "don't need to send it again" in rec.sent[0]
    assert {"state": "failed"} in rec.session_updates


def test_crash_first_try_retries_via_arq(monkeypatch):
    rec = _Recorder()
    _install_stubs(monkeypatch, rec, _FakePool(rec))
    orch = sys.modules["v2.orchestration.spec_orchestrator"]

    async def boom(self, **_kw):
        raise RuntimeError("kaput")

    orch.SpecOrchestrator.handle_spec_gen_job = boom

    with pytest.raises(RuntimeError):
        asyncio.run(w.run_spec_gen({"job_try": 1}, "s" * 32, "x", "t1"))

    assert len(rec.sent) == 1
    assert "restarted" in rec.sent[0]        # arq max_tries=2 → will retry
    assert rec.session_updates == []


def test_crash_last_try_fails_honestly(monkeypatch):
    rec = _Recorder()
    _install_stubs(monkeypatch, rec, _FakePool(rec))
    orch = sys.modules["v2.orchestration.spec_orchestrator"]

    async def boom(self, **_kw):
        raise RuntimeError("kaput")

    orch.SpecOrchestrator.handle_spec_gen_job = boom

    with pytest.raises(RuntimeError):
        asyncio.run(w.run_spec_gen({"job_try": 2}, "s" * 32, "x", "t1"))

    assert len(rec.sent) == 1
    assert "resend" not in rec.sent[0].lower()
    assert {"state": "failed"} in rec.session_updates
