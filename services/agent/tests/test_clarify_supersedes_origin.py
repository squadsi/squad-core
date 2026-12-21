"""test_clarify_supersedes_origin.py — a clarification session REPLACES its
origin session, never sits beside it.

2026-07-02 (twice in one day): a task session + its clarification session
were both open in the panel for one user. Three sites emit grounded
clarifications; only the ambiguity path closed its origin. These pins
require EVERY successful emission to close the session it came from.
"""
from __future__ import annotations

import inspect


def _src():
    from v2.orchestration import spec_orchestrator as sp
    return inspect.getsource(sp)


def test_every_emit_site_closes_its_origin():
    src = _src()
    # count emitter CALLS (exclude the def)
    calls = src.count("._emit_grounded_clarification(")
    assert calls >= 3
    # each call block must be followed by an origin close within its
    # success handling — pin per known site:
    # 1) ambiguity path (already closed pre-fix)
    amb = src.split("_amb_emitted = await self._emit_grounded_clarification", 1)[1][:1200]
    assert 'session_manager.close(sid, "failed")' in amb
    # 2) discovery under-grounded / no-gap path
    disc = src.split("if (_needs_clar or (_no_gap and _weak) or self._has_material_open_questions(_clar_questions)) and _clar_questions:", 1)[1][:1600]
    assert 'session_manager.close(sid, "cancelled")' in disc
    assert "superseded" in disc
    # 3) repair-funnel clarify path
    rep = src.split('if outcome.action == "clarify":', 1)[1][:1600]
    assert "_clar_emitted" in rep          # success is checked, not assumed
    assert 'session_manager.close(sid, "cancelled")' in rep
    assert "superseded" in rep


def test_failed_emission_never_closes_origin():
    src = _src()
    disc = src.split("if (_needs_clar or (_no_gap and _weak) or self._has_material_open_questions(_clar_questions)) and _clar_questions:", 1)[1][:1600]
    # the close lives INSIDE the `if _emitted:` guard
    assert disc.index("if _emitted:") < disc.index('session_manager.close(sid, "cancelled")')
    rep = src.split('if outcome.action == "clarify":', 1)[1][:1600]
    assert rep.index("if _clar_emitted:") < rep.index('session_manager.close(sid, "cancelled")')
