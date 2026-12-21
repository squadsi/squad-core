"""Integration: SpecOrchestrator.handle_spec_gen_job — the wired repair loop.

Proves the worker entrypoint runs the funnel end-to-end with the flag ON:
clean → ship+persist; under-covered → evidence re-pass repairs → ship;
unrepairable → ONE clarification. Flag OFF → untouched no-op.

generate_spec / persist / project-resolution / clarification are mocked so
the test is hermetic (no DB, no LLM).
"""
from __future__ import annotations

import sys
import types

import pytest

from v2.orchestration.spec_orchestrator import SpecOrchestrator


@pytest.fixture(autouse=True)
def _stub_main_phone_lang(monkeypatch):
    """handle_spec_gen_job does `from main import _phone_lang_cache` at CALL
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


class _Recorder:
    def __init__(self):
        self.sent = []

    async def __call__(self, phone, msg, channel=None, chat_id=None):
        self.sent.append(msg)


def _wire(monkeypatch, *, gen_results, session_data):
    """Patch the orchestrator's collaborators. gen_results is a list of
    generate_spec return dicts (one per call, in order)."""
    import v2.orchestration.spec_orchestrator as so

    # session
    sess = {"id": "sess_1", "phone": "p1", "channel": "whatsapp",
            "chat_id": "p1", "workspace_id": "ws1", "data": session_data}
    monkeypatch.setattr(so.session_manager, "get_session_by_id", lambda s: sess)
    monkeypatch.setattr(so.session_manager, "update", lambda *a, **k: None)
    monkeypatch.setattr(so.session_manager, "close", lambda *a, **k: None)
    monkeypatch.setattr(so.session_manager, "mark_delivered", lambda *a, **k: None)

    # generate_spec — return queued results in order
    calls = {"n": 0}

    def _fake_generate_spec(**kw):
        i = min(calls["n"], len(gen_results) - 1)
        calls["n"] += 1
        return gen_results[i]
    monkeypatch.setattr("v2.agents.spec_generator.generate_spec", _fake_generate_spec)

    # persist + approval render
    persisted = {}

    def _fake_persist(**kw):
        persisted.update(kw)
        return {"spec": {"id": "spec_1"}, "todos": kw.get("todos") or []}
    monkeypatch.setattr("v2.spec.persist_spec_bundle", _fake_persist)
    monkeypatch.setattr(
        "v2.orchestration.spec_approval_ui.format_spec_approval_message",
        lambda *a, **k: "APPROVAL_CARD",
    )

    # clarification emit — record the question
    clar = {}

    async def _fake_clar(self, **kw):
        clar.update(kw)
        return True
    monkeypatch.setattr(SpecOrchestrator, "_emit_grounded_clarification", _fake_clar)

    # projects + role
    monkeypatch.setattr(SpecOrchestrator, "_get_user_projects",
                        lambda self, phone, tid: {"p1": {"name": "P1", "repos": {}}})
    monkeypatch.setattr(SpecOrchestrator, "_resolve_role", lambda self, phone: "owner")
    # coerce is a no-op shim
    monkeypatch.setattr(so, "_coerce_todos_to_discovery_projects",
                        lambda *a, **k: None)

    return calls, persisted, clar


def _spec_ok(todos, coverage=None):
    return {"ok": True, "model": "m", "provider": "pr", "in_tokens": 1,
            "out_tokens": 1, "latency_ms": 1,
            "parsed": {"intent": "i", "todos": todos, "coverage": coverage or [],
                       "acceptance_criteria": [], "contracts": [],
                       "scope_hint": "targeted", "confidence": 0.9}}


def test_repair_funnel_is_always_enabled_direct(monkeypatch):
    from v2.validators import repair_enabled
    assert repair_enabled() is True


@pytest.mark.asyncio
async def test_clean_spec_persists_and_sends_approval(monkeypatch):
    rec = _Recorder()
    calls, persisted, clar = _wire(
        monkeypatch,
        gen_results=[_spec_ok([{"title": "do x", "edit_project_ids": ["p1"]}])],
        session_data={"discovery_affected_project_ids": ["p1"],
                      "discovery_component_inventory": []},
    )
    await SpecOrchestrator(rec).handle_spec_gen_job(
        session_id="sess_1", spec_request="add x", tenant_id="t")
    assert "APPROVAL_CARD" in rec.sent          # approval sent
    assert persisted.get("todos")               # spec persisted
    assert not clar                             # no clarification


@pytest.mark.asyncio
async def test_undercovered_then_repass_repairs_and_ships(monkeypatch):
    rec = _Recorder()
    inv = [{"component": "Login", "status": "missing",
            "evidence": ["p1/api/Login.cs"]}]
    # attempt 1: gap uncovered → blocks. attempt 2 (repass): covered → ships.
    bad = _spec_ok([], coverage=[])
    good = _spec_ok([{"title": "build login", "edit_project_ids": ["p1"]}],
                    coverage=[{"component": "Login",
                               "addressed_by_todo": "build login"}])
    calls, persisted, clar = _wire(
        monkeypatch, gen_results=[bad, good],
        session_data={"discovery_affected_project_ids": ["p1"],
                      "discovery_component_inventory": inv},
    )
    await SpecOrchestrator(rec).handle_spec_gen_job(
        session_id="sess_1", spec_request="add login", tenant_id="t")
    assert calls["n"] >= 2                       # a re-pass happened
    assert "APPROVAL_CARD" in rec.sent          # repaired → shipped
    assert not clar


@pytest.mark.asyncio
async def test_unrepairable_emits_one_clarification(monkeypatch):
    rec = _Recorder()
    inv = [{"component": "Login", "status": "missing",
            "evidence": ["p1/api/Login.cs"]}]
    bad = _spec_ok([], coverage=[])  # always under-covered, repass never fixes
    calls, persisted, clar = _wire(
        monkeypatch, gen_results=[bad],  # every call returns the bad spec
        session_data={"discovery_affected_project_ids": ["p1"],
                      "discovery_component_inventory": inv},
    )
    monkeypatch.setenv("SQ_SPEC_REPAIR_MAX_ATTEMPTS", "2")
    await SpecOrchestrator(rec).handle_spec_gen_job(
        session_id="sess_1", spec_request="add login", tenant_id="t")
    assert clar.get("questions")                # ONE clarification emitted
    assert len(clar["questions"]) == 1
    assert not persisted.get("todos")           # nothing shipped
