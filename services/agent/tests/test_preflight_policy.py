"""Resolution table for the customer-controlled preflight toggle.

Rule:
  1. project.settings.preflight_enabled (bool) wins
  2. tenant.settings.preflight_enabled  (bool) wins next
  3. True (safe default — existing behavior preserved)

The DB call is monkey-patched per-test so these run offline.
"""
from __future__ import annotations

from typing import Any

import pytest

# ── Helpers ────────────────────────────────────────────────────────────


class _Cur:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self._row = row

    def execute(self, *_a, **_kw) -> None:
        return None

    def fetchone(self) -> dict[str, Any] | None:
        return self._row

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def _patch_tenant_settings(monkeypatch, settings: dict | None):
    """Stub `db.get_cursor()` so the resolver sees `settings` for any tenant."""
    import types

    fake_db = types.SimpleNamespace(
        get_cursor=lambda: _Cur({"settings": settings} if settings is not None else None)
    )
    monkeypatch.setitem(__import__("sys").modules, "db", fake_db)


# ── Project override wins ──────────────────────────────────────────────


def test_project_override_true_overrides_tenant_false(monkeypatch):
    from v2.preflight_policy import is_preflight_enabled

    _patch_tenant_settings(monkeypatch, {"preflight_enabled": False})
    project = {"tenant_id": "t1", "settings": {"preflight_enabled": True}}
    assert is_preflight_enabled(project=project, tenant_id="t1") is True


def test_project_override_false_overrides_tenant_true(monkeypatch):
    from v2.preflight_policy import is_preflight_enabled

    _patch_tenant_settings(monkeypatch, {"preflight_enabled": True})
    project = {"tenant_id": "t1", "settings": {"preflight_enabled": False}}
    assert is_preflight_enabled(project=project, tenant_id="t1") is False


# ── Tenant default applied when project says nothing ───────────────────


def test_tenant_off_with_no_project_override(monkeypatch):
    from v2.preflight_policy import is_preflight_enabled

    _patch_tenant_settings(monkeypatch, {"preflight_enabled": False})
    project = {"tenant_id": "t1", "settings": {}}
    assert is_preflight_enabled(project=project, tenant_id="t1") is False


def test_tenant_on_with_no_project_override(monkeypatch):
    from v2.preflight_policy import is_preflight_enabled

    _patch_tenant_settings(monkeypatch, {"preflight_enabled": True})
    project = {"tenant_id": "t1", "settings": {}}
    assert is_preflight_enabled(project=project, tenant_id="t1") is True


# ── Defaults — both silent → ON ────────────────────────────────────────


def test_default_on_when_nothing_set(monkeypatch):
    from v2.preflight_policy import is_preflight_enabled

    _patch_tenant_settings(monkeypatch, {})
    project = {"tenant_id": "t1", "settings": {}}
    assert is_preflight_enabled(project=project, tenant_id="t1") is True


def test_default_on_when_tenant_row_missing(monkeypatch):
    from v2.preflight_policy import is_preflight_enabled

    _patch_tenant_settings(monkeypatch, None)  # tenant row not found
    project = {"tenant_id": "t-missing", "settings": {}}
    assert is_preflight_enabled(project=project, tenant_id="t-missing") is True


# ── Type-safety — non-bool values are ignored ──────────────────────────


def test_non_bool_project_value_falls_through_to_tenant(monkeypatch):
    """Operator typed "true" as a string — don't treat that as truthy.
    Fall through to the tenant default."""
    from v2.preflight_policy import is_preflight_enabled

    _patch_tenant_settings(monkeypatch, {"preflight_enabled": False})
    project = {"tenant_id": "t1", "settings": {"preflight_enabled": "true"}}
    assert is_preflight_enabled(project=project, tenant_id="t1") is False


def test_non_bool_tenant_value_falls_through_to_default(monkeypatch):
    from v2.preflight_policy import is_preflight_enabled

    _patch_tenant_settings(monkeypatch, {"preflight_enabled": "1"})
    project = {"tenant_id": "t1", "settings": {}}
    assert is_preflight_enabled(project=project, tenant_id="t1") is True


# ── Failure mode — DB exception is non-fatal, returns safe default ─────


def test_db_failure_returns_safe_default(monkeypatch):
    """If tenants.settings can't be read (DB down, transient), fall back
    to True so we don't silently disable preflight on infra hiccups."""
    import types

    def _boom():
        raise RuntimeError("connection refused")

    monkeypatch.setitem(
        __import__("sys").modules,
        "db",
        types.SimpleNamespace(get_cursor=_boom),
    )
    from v2.preflight_policy import is_preflight_enabled

    project = {"tenant_id": "t1", "settings": {}}
    assert is_preflight_enabled(project=project, tenant_id="t1") is True


# ── Edge — empty/missing tenant_id ─────────────────────────────────────


def test_no_tenant_id_returns_default(monkeypatch):
    """If tenant_id wasn't threaded through, don't crash and don't try
    to read the DB with an empty key."""
    from v2.preflight_policy import is_preflight_enabled

    project = {"settings": {}}
    assert is_preflight_enabled(project=project, tenant_id="") is True


def test_no_project_returns_default(monkeypatch):
    """Defensive: caller passed `project=None`. Don't crash."""
    from v2.preflight_policy import is_preflight_enabled

    assert is_preflight_enabled(project=None, tenant_id="") is True


# ── Integration smoke — call site uses the resolver ────────────────────


def test_finalize_callsite_uses_resolver():
    """Spec pipeline finalize MUST consult is_preflight_enabled before
    invoking the build. Catches a future refactor that drops the gate."""
    import inspect

    from v2.orchestration import spec_pipeline_v2
    src = inspect.getsource(spec_pipeline_v2)
    assert "is_preflight_enabled" in src, (
        "finalize must call is_preflight_enabled before _lheavy_run_preflight"
    )
