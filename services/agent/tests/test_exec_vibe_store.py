"""P1 harness fix: the executor must load its project constitution from the
tenant-aware DB vibe store (not the dead hardcoded FS path) when
exec-vibe-store / flag `exec_vibe_store` is on. Env wins; else per-tenant
flag; default OFF (staged founder-tenant -> fleet)."""
from __future__ import annotations

import claude_runner as cr


def test_env_on_wins(monkeypatch):
    assert cr._exec_vibe_store_on("tenant_x") is True


def test_falls_through_to_flag_when_env_unset(monkeypatch):
    import flags
    monkeypatch.setattr(flags, "is_on",
                        lambda key, tenant_id=None, default=False: key == "exec_vibe_store" and tenant_id == "t_on")
    assert cr._exec_vibe_store_on("t_on") is True
    assert cr._exec_vibe_store_on("t_other") is False


def test_default_off_never_raises(monkeypatch):
    import flags
    def _boom(*a, **k):
        raise RuntimeError("flag backend down")
    monkeypatch.setattr(flags, "is_on", _boom)
    assert cr._exec_vibe_store_on("t") is False   # degrades to OFF, no raise
