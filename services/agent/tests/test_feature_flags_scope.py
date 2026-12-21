"""Tests for the feature_flags registry migration (2026-06-24 scope fix).

Verifies the legacy bare env var SQ_CROSS_PROJECT_AUDIT still controls the
migrated `cross_project_audit` flag — so the prod stop-gap
(SQ_CROSS_PROJECT_AUDIT=false) keeps forcing the audit OFF after the call site
moved to is_enabled(), and an explicit value wins over every other source.

Runnable:
  - pytest  services/agent/tests/test_feature_flags_scope.py
  - python  services/agent/tests/test_feature_flags_scope.py
"""
from __future__ import annotations

import importlib
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


def _reload_flags(env: dict):
    """Reload v2.feature_flags with a controlled env (it snapshots
    SQUADCODE_FEATURES at import time)."""
    for k in ("SQ_CROSS_PROJECT_AUDIT", "SQUADCODE_FEATURES"):
        os.environ.pop(k, None)
    os.environ.update(env)
    import v2.feature_flags as ff
    return importlib.reload(ff)


def test_legacy_false_forces_audit_off():
    ff = _reload_flags({"SQ_CROSS_PROJECT_AUDIT": "false"})
    assert ff.is_enabled("cross_project_audit") is False


def test_legacy_true_enables_audit():
    ff = _reload_flags({"SQ_CROSS_PROJECT_AUDIT": "true"})
    assert ff.is_enabled("cross_project_audit") is True


def test_legacy_false_wins_over_squadcode_features():
    # Even if someone lists it in SQUADCODE_FEATURES, an explicit legacy
    # false (the stop-gap) must win.
    ff = _reload_flags({
        "SQ_CROSS_PROJECT_AUDIT": "false",
        "SQUADCODE_FEATURES": "cross_project_audit,scope_contract",
    })
    assert ff.is_enabled("cross_project_audit") is False


def test_unset_legacy_defaults_off():
    ff = _reload_flags({})
    assert ff.is_enabled("cross_project_audit") is False


def test_scope_contract_flag_off_by_default():
    ff = _reload_flags({})
    assert ff.is_enabled("scope_contract") is False


def test_scope_contract_enabled_via_features_env():
    ff = _reload_flags({"SQUADCODE_FEATURES": "scope_contract"})
    assert ff.is_enabled("scope_contract") is True


def test_registry_lists_new_flags():
    ff = _reload_flags({})
    assert "scope_contract" in ff.FEATURES
    assert "cross_project_audit" in ff.FEATURES


def _run_standalone() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"  PASS  {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"  FAIL  {t.__name__}: {e}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"  ERROR {t.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(_run_standalone())
