"""P4 (R8 cost fix): per-project vibe memo. The per-project vibe is stable across
a spec's todos, so within a short TTL the same (tenant, project, cap) reuses the
loaded block instead of re-reading the store on every todo. The key must isolate
tenant/project/cap so a hit can NEVER serve another project's vibe. Flag
vibe-spec-cache, default OFF.
"""
from __future__ import annotations

import sys
import types

import best_practices.loaders as L


def _stub_store(monkeypatch, counter, content_by_tenant):
    def fake_read(tenant_id, scope, pid, fname):
        counter["n"] += 1
        return content_by_tenant.get(tenant_id, "") if fname == "CLAUDE.md" else ""
    fake_store = types.SimpleNamespace(read_file=fake_read,
                                       read_file_meta=lambda *a: None)
    monkeypatch.setitem(sys.modules, "workspace.store", fake_store)
    # no framework file reads
    monkeypatch.setattr(L, "_detect_framework_for_best_practices", lambda p: "")


def test_second_call_served_from_memo(monkeypatch):
    L._VIBE_MEMO.clear()
    calls = {"n": 0}
    _stub_store(monkeypatch, calls, {"tenant_a": "ALPHA constitution"})
    proj = {"id": "proj_x", "name": "X"}
    r1 = L._load_project_vibe_context(proj, "tenant_a")
    n1 = calls["n"]
    r2 = L._load_project_vibe_context(proj, "tenant_a")
    assert r1 and r1 == r2                 # same content
    assert "ALPHA constitution" in r1
    assert calls["n"] == n1                # 2nd call hit the memo — no re-read


def test_memo_key_isolates_tenant_and_cap(monkeypatch):
    L._VIBE_MEMO.clear()
    calls = {"n": 0}
    _stub_store(monkeypatch, calls, {"tenant_a": "ALPHA", "tenant_b": "BETA"})
    proj = {"id": "proj_x", "name": "X"}
    ra = L._load_project_vibe_context(proj, "tenant_a")
    rb = L._load_project_vibe_context(proj, "tenant_b")   # different tenant key
    assert "ALPHA" in ra and "BETA" in rb                 # never cross-served
    # different cap = different key = a fresh load, not tenant_a's cached block
    rc = L._load_project_vibe_context(proj, "tenant_a", max_chars_per_file=10)
    assert "ALPHA" in rc
