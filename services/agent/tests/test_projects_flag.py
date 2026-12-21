"""test_projects_flag — projects off | shadow | on, per tenant (R9.2)."""
from __future__ import annotations

import pytest

from initiatives import flag


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    pass


def _fake_get(values):
    def fake_get(key, tenant_id=None, user_id=None, default=None, **kw):
        assert key == "projects_mode"
        return values.get(user_id) or values.get(tenant_id) or default
    return fake_get


def test_default_is_on_for_a_tenant(monkeypatch):
    # 2026-11-09 flag cleanup: default ON for a tenant (prod: on for every active tenant; dormant
    # tenants are pinned off in the flag store). A tenant-less read stays off.
    import flags.service as fs
    monkeypatch.setattr(fs, "get", _fake_get({}))
    assert flag.mode() == "off"
    assert flag.mode("tenant_x") == "on"
    assert flag.is_on("tenant_x") and flag.is_active("tenant_x") and not flag.is_off("tenant_x")


def test_boolean_spelling_tolerated(monkeypatch):
    import flags.service as fs
    monkeypatch.setattr(fs, "get", _fake_get({"t1": "true"}))
    assert flag.mode("t1") == "on"
