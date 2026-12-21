"""ENFORCE decision for the consumer→producer route-existence check.

The engine + predicate are covered by test_route_existence.py. This covers the
thin enforce layer: the mode() flag gate (master route_existence AND
route_existence_enforce, env override, never-raise) and residual_route_catches
(forwards route_not_served catches, never raises → I1: never break finalize).
"""
from __future__ import annotations

import sys
import types

from v2 import route_existence_enforce as ree


def _fake_flags(monkeypatch, *, existence, enforce):
    import flags
    def fake_is_on(name, tenant_id=None, default=False):
        return {"route_existence": existence,
                "route_existence_enforce": enforce}.get(name, default)
    monkeypatch.setattr(flags, "is_on", fake_is_on)


def test_mode_off_when_master_detection_off(monkeypatch):
    _fake_flags(monkeypatch, existence=False, enforce=True)  # enforce meaningless w/o detection
    assert ree.mode("t") == "off"


def test_mode_off_when_enforce_flag_off(monkeypatch):
    _fake_flags(monkeypatch, existence=True, enforce=False)
    assert ree.mode("t") == "off"


def test_mode_apply_when_both_on(monkeypatch):
    _fake_flags(monkeypatch, existence=True, enforce=True)
    assert ree.mode("t") == "apply"


def test_env_unrecognized_falls_through_to_flags(monkeypatch):
    _fake_flags(monkeypatch, existence=True, enforce=True)
    assert ree.mode("t") == "apply"  # ignored env → flags decide


def test_mode_never_raises(monkeypatch):
    import flags
    def boom(*a, **k):
        raise RuntimeError("flag store down")
    monkeypatch.setattr(flags, "is_on", boom)
    # flag store down -> the registry defaults (detection on, enforce on since fix #4 2026-11-16)
    assert ree.mode("t") == "apply"


def _inject_check(monkeypatch, impl):
    fake = types.ModuleType("v2.contracts.contract_registry")
    fake.route_existence_check = impl
    monkeypatch.setitem(sys.modules, "v2.contracts.contract_registry", fake)


def test_residual_forwards_route_not_served_catches(monkeypatch):
    catch = {"reason": "route_not_served", "endpoint": "POST /api/courses/grantcertificatelist"}
    _inject_check(monkeypatch, lambda **kw: {"catches": [catch], "pooled": 332})
    out = ree.residual_route_catches(tenant_id="t", todo_diffs={}, todo_projects={})
    assert out == [catch]


def test_residual_empty_when_no_catches(monkeypatch):
    _inject_check(monkeypatch, lambda **kw: {"catches": [], "pooled": 10})
    assert ree.residual_route_catches(tenant_id="t", todo_diffs={}, todo_projects={}) == []


def test_residual_never_raises(monkeypatch):
    def boom(**kw):
        raise RuntimeError("atlas down")
    _inject_check(monkeypatch, boom)
    assert ree.residual_route_catches(tenant_id="t", todo_diffs={}, todo_projects={}) == []


# ── integration: through the REAL route_existence_check (pure producer_pool path,
# no DB/atlas) — pins the kwarg contract so a signature drift can't silently
# turn enforcement into a no-op (the swallow-and-return-[] failure class).
_TS_PROJ = {0: {"id": "p", "settings": {"languages": ["typescript"]}}}


def test_integration_mismatch_yields_route_not_served():
    # frontend POSTs /api/offers/publish; the producer only serves /api/offers/current
    # → resource `offers` exists at a DIFFERENT path → mismatch → route_not_served.
    diff = {"src/a.ts": "+this.http.post('/api/offers/publish', {});\n"}
    catches = ree.residual_route_catches(
        tenant_id="t", todo_diffs={0: diff}, todo_projects=_TS_PROJ,
        producer_pool=[{"path": "/api/offers/current"}])
    assert catches, "expected a route_not_served catch for the invented path"
    assert catches[0]["reason"] == "route_not_served"
    assert "/api/offers/publish" in catches[0]["endpoint"]


def test_integration_match_yields_no_catch():
    # frontend calls exactly what the producer serves → no catch.
    diff = {"src/a.ts": "+this.http.get('/api/offers/current');\n"}
    catches = ree.residual_route_catches(
        tenant_id="t", todo_diffs={0: diff}, todo_projects=_TS_PROJ,
        producer_pool=[{"path": "/api/offers/current"}])
    assert catches == []


# ── gate E: bounded consumer-realign re-do (repair, not just RED-hold) ──────────
_REDO_TODO = {"ok": True, "milestones": [
    {"project_id": "p_fe", "diff_per_file": {"a.ts": "+x"}}]}
_REDO_SPEC = {"edit_project_ids": ["p_fe", "p_be"]}
_REDO_PROJECTS = {"p_fe": {"id": "p_fe"}, "p_be": {"id": "p_be"}}


def _mismatch_check(**kw):
    return {"catches": [{"reason": "route_not_served",
                         "endpoint": "POST /api/offers/publish"}],
            "pool": ["/api/offers/current", "/api/offers"], "pooled": 2}


def test_redo_directive_names_real_routes_on_mismatch(monkeypatch):
    _fake_flags(monkeypatch, existence=True, enforce=True)
    _inject_check(monkeypatch, _mismatch_check)
    d = ree.redo_directive_for_todo(
        session={"tenant_id": "t"}, spec=_REDO_SPEC, todo={}, todo_result=_REDO_TODO,
        projects=_REDO_PROJECTS, attempt_no=1)
    assert d and "ROUTE_NOT_SERVED" in d
    assert "/api/offers/publish" in d          # the bad call named
    assert "/api/offers/current" in d          # the backend's real route offered
    assert "invent" in d.lower()               # anti-hallucination instruction


def test_redo_none_when_mode_off(monkeypatch):
    _fake_flags(monkeypatch, existence=True, enforce=False)  # enforce off
    _inject_check(monkeypatch, _mismatch_check)
    assert ree.redo_directive_for_todo(
        session={"tenant_id": "t"}, spec=_REDO_SPEC, todo={}, todo_result=_REDO_TODO,
        projects=_REDO_PROJECTS, attempt_no=1) is None


def test_redo_none_when_no_mismatch(monkeypatch):
    _fake_flags(monkeypatch, existence=True, enforce=True)
    _inject_check(monkeypatch, lambda **kw: {"catches": [], "pool": [], "pooled": 3})
    assert ree.redo_directive_for_todo(
        session={"tenant_id": "t"}, spec=_REDO_SPEC, todo={}, todo_result=_REDO_TODO,
        projects=_REDO_PROJECTS, attempt_no=1) is None


def test_redo_budget_exhausted_stops(monkeypatch):
    _fake_flags(monkeypatch, existence=True, enforce=True)
    _inject_check(monkeypatch, _mismatch_check)
    assert ree.redo_directive_for_todo(  # attempt_no beyond _MAX_REDOS
        session={"tenant_id": "t"}, spec=_REDO_SPEC, todo={}, todo_result=_REDO_TODO,
        projects=_REDO_PROJECTS, attempt_no=2) is None


def test_redo_none_when_todo_failed(monkeypatch):
    _fake_flags(monkeypatch, existence=True, enforce=True)
    _inject_check(monkeypatch, _mismatch_check)
    failed = {"ok": False, "milestones": _REDO_TODO["milestones"]}
    assert ree.redo_directive_for_todo(
        session={"tenant_id": "t"}, spec=_REDO_SPEC, todo={}, todo_result=failed,
        projects=_REDO_PROJECTS, attempt_no=1) is None


def test_redo_never_raises(monkeypatch):
    _fake_flags(monkeypatch, existence=True, enforce=True)
    def boom(**kw):
        raise RuntimeError("check down")
    _inject_check(monkeypatch, boom)
    assert ree.redo_directive_for_todo(
        session={"tenant_id": "t"}, spec=_REDO_SPEC, todo={}, todo_result=_REDO_TODO,
        projects=_REDO_PROJECTS, attempt_no=1) is None


def test_redo_none_when_no_consumer_diffs(monkeypatch):
    # a pure-producer todo (no diff_per_file consumer calls) must NOT be re-done
    _fake_flags(monkeypatch, existence=True, enforce=True)
    _inject_check(monkeypatch, _mismatch_check)  # even if the check WOULD fire
    empty = {"ok": True, "milestones": [{"project_id": "p_be"}]}  # no diff_per_file
    assert ree.redo_directive_for_todo(
        session={"tenant_id": "t"}, spec=_REDO_SPEC, todo={}, todo_result=empty,
        projects=_REDO_PROJECTS, attempt_no=1) is None


def test_redo_directive_is_recognized_by_the_redo_plumbing(monkeypatch):
    _fake_flags(monkeypatch, existence=True, enforce=True)
    _inject_check(monkeypatch, _mismatch_check)
    d = ree.redo_directive_for_todo(
        session={"tenant_id": "t"}, spec=_REDO_SPEC, todo={}, todo_result=_REDO_TODO,
        projects=_REDO_PROJECTS, attempt_no=1)
    from v2.orchestration import contract_redo as cr
    assert cr.is_contract_redo(d), "directive not seen as a contract redo → generic truncated retry"
    assert cr.is_gate_redo_directive(d), "directive not recognized as a gate directive"
    assert cr.is_gate_rejection(d), "rejected commit could be mislabeled 'complete'"
