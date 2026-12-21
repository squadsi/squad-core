"""graft-adoption Phase 0 (shadow): the vibe-vs-atlas SHA-staleness probe must be
a safe no-op when off and must never raise. , default
OFF. Log-only — it never changes the prompt."""
from __future__ import annotations

import sys
import types

import best_practices.loaders as L


def test_shadow_noop_when_off(monkeypatch):
    # off → must not even touch the store
    called = {"n": 0}
    monkeypatch.setitem(sys.modules, "workspace.store",
                        types.SimpleNamespace(
                            read_file_meta=lambda *a: called.__setitem__("n", 1)))
    L.vibe_sha_shadow("t", "proj_x", True)
    assert called["n"] == 0


def test_shadow_no_pid_is_noop(monkeypatch):
    L.vibe_sha_shadow("t", "", True)   # no pid → returns before any work


def test_shadow_never_raises(monkeypatch):

    def _boom(*a, **k):
        raise RuntimeError("store down")
    monkeypatch.setitem(sys.modules, "workspace.store",
                        types.SimpleNamespace(read_file_meta=_boom))
    # a broken store must NOT propagate — shadow is best-effort
    L.vibe_sha_shadow("t", "proj_x", False)
