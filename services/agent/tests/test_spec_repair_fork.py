"""P4c — the request-side repair-first fork in _handle_new_message.

Invariant: spec-repair ON → enqueue run_spec_gen + ack + return "",
and the in-request generate_spec is NOT called. spec-repair OFF → the
fork is skipped entirely and the legacy in-request path runs (proven by
generate_spec being reached).

Hermetic: session_manager / projects / discovery / enqueue are mocked.
"""
from __future__ import annotations

import sys
import types

import pytest

from v2.orchestration.spec_orchestrator import SpecOrchestrator


@pytest.fixture(autouse=True)
def _stub_main_phone_lang(monkeypatch):
    """_handle_new_message does `from main import _phone_lang_cache` at CALL
    time. Importing the real `main` runs config.validate() → sys.exit(1) when
    DATABASE_URL is unset (CI), and SystemExit is a BaseException the
    orchestrator's `except Exception` guard doesn't catch. Provide a fake
    `main` with just that cache — but ONLY if a real `main` isn't already
    loaded, and ONLY for the test's duration (monkeypatch restores it), so it
    can't leak into other tests (e.g. test_security needs the real main.app)."""
    if "main" not in sys.modules:
        _fake = types.ModuleType("main")
        _fake._phone_lang_cache = {}
        monkeypatch.setitem(sys.modules, "main", _fake)
    yield


class _Rec:
    def __init__(self):
        self.sent = []

    async def __call__(self, phone, msg, channel=None, chat_id=None):
        self.sent.append(msg)


def _wire(monkeypatch):
    import v2.orchestration.spec_orchestrator as so

    sess = {"id": "sess_X", "phone": "p1", "channel": "whatsapp",
            "chat_id": "p1", "workspace_id": "ws", "data": {}}
    monkeypatch.setattr(so.session_manager, "create_session", lambda **k: sess)
    monkeypatch.setattr(so.session_manager, "add_message", lambda *a, **k: None)
    monkeypatch.setattr(so.session_manager, "update", lambda *a, **k: None)
    monkeypatch.setattr(so.session_manager, "close", lambda *a, **k: None)
    monkeypatch.setattr(so.session_manager, "get_session_by_id", lambda s: sess)

    # skip discovery so we reach the fork directly
    monkeypatch.setattr(SpecOrchestrator, "_discovery_enabled", lambda self: False)
    monkeypatch.setattr(SpecOrchestrator, "_get_user_projects",
                        lambda self, phone, tid: {"p1": {"name": "P1", "repos": {}}})

    # spy on the enqueue
    enq = {"n": 0, "args": None}

    async def _fake_enqueue(session_id, spec_request, tenant_id):
        enq["n"] += 1
        enq["args"] = (session_id, spec_request, tenant_id)
    monkeypatch.setattr("job_queue.enqueue.enqueue_spec_gen", _fake_enqueue)

    # spy on the in-request generator (legacy path) — must NOT run when ON
    gen = {"n": 0}

    def _fake_gen(**kw):
        gen["n"] += 1
        # return a not-ok result so the legacy path bails fast if reached
        return {"ok": False}
    monkeypatch.setattr("v2.agents.spec_generator.generate_spec", _fake_gen)
    return enq, gen


@pytest.mark.asyncio
async def test_flag_on_enqueues_acks_and_skips_inrequest(monkeypatch):
    enq, gen = _wire(monkeypatch)
    rec = _Rec()
    out = await SpecOrchestrator(rec)._handle_new_message(
        "p1", "add nationalId", "whatsapp", "p1", "t", "ws")
    assert out == ""                       # silent (worker will reply)
    assert enq["n"] == 1                   # enqueued exactly once
    assert enq["args"][1] == "add nationalId"   # spec_request passed through
    assert rec.sent and len(rec.sent) == 1      # ONE ack sent
    assert gen["n"] == 0                   # in-request generator NOT run


@pytest.mark.asyncio
async def test_fork_always_taken_direct(monkeypatch):
    enq, gen = _wire(monkeypatch)
    rec = _Rec()
    await SpecOrchestrator(rec)._handle_new_message(
        "p1", "add nationalId", "whatsapp", "p1", "t", "ws")
    assert enq["n"] == 1                   # fork ALWAYS taken now
    assert gen["n"] == 0                   # legacy in-request generator NOT run


@pytest.mark.asyncio
async def test_enqueue_failure_degrades_to_legacy(monkeypatch):
    enq, gen = _wire(monkeypatch)

    async def _boom(*a, **k):
        raise RuntimeError("redis down")
    monkeypatch.setattr("job_queue.enqueue.enqueue_spec_gen", _boom)
    rec = _Rec()
    await SpecOrchestrator(rec)._handle_new_message(
        "p1", "add nationalId", "whatsapp", "p1", "t", "ws")
    # enqueue raised → never drop the message, fall through to legacy
    assert gen["n"] == 1
