"""Tests for v2.scope_contract — deterministic explicit-scope detection.

Runnable two ways:
  - pytest  services/agent/tests/test_scope_contract.py
  - python  services/agent/tests/test_scope_contract.py   (standalone runner)
"""
from __future__ import annotations

import os
import sys

# Allow `import v2.scope_contract` when run as a standalone script.
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from v2.scope_contract import (  # noqa: E402
    LockSource,
    ScopeLockKind,
    Surface,
    classify_project_surface,
    detect_scope_signal,
    resolve_scope_contract,
)

# Catalog mirroring the 2026-06-24 incident workspace.
BACKEND = {"id": "proj_27940e9af", "name": "Backend v1",
           "atlas_top_kinds": [("endpoint", 284), ("db_table", 73)]}
ADMIN = {"id": "proj_858f9245fd99", "name": "Admin Panel",
         "repos": ["admin-next"], "atlas_top_kinds": [("component", 40)]}
WEBSITE = {"id": "proj_2e9e9cc76", "name": "Website",
           "repos": ["angular-web"], "domain_urls": ["example.example.com"]}
PORTAL = {"id": "proj_7a66add3f9", "name": "Student Portal",
          "repos": ["portal-angular"]}
MISC = {"id": "proj_0a132aa24ec9", "name": "Shared Lib",
        "atlas_top_kinds": [("function", 12)]}
WORKSPACE = [BACKEND, ADMIN, WEBSITE, PORTAL, MISC]


def test_surface_classification():
    assert classify_project_surface(BACKEND) == Surface.BACKEND
    assert classify_project_surface(ADMIN) == Surface.ADMIN
    assert classify_project_surface(WEBSITE) == Surface.FRONTEND
    assert classify_project_surface(PORTAL) == Surface.FRONTEND


def test_the_incident_reply_locks_to_backend():
    # The exact reply that was overridden in prod.
    c = resolve_scope_contract(
        message="I only want the endpoints !",
        projects=WORKSPACE,
        explicit_user_reply=True,
    )
    assert c.lock_kind == ScopeLockKind.EXPLICIT_NARROW
    assert c.lock_source == LockSource.USER_EXPLICIT
    assert c.is_hard_lock()
    assert c.locked_project_ids == {"proj_27940e9af"}
    # Admin must NOT be in the lock — this is what the audit violated.
    assert "proj_858f9245fd99" not in c.locked_project_ids


def test_arabic_backend_only():
    c = resolve_scope_contract(
        message="بدي بس الباك", projects=WORKSPACE, explicit_user_reply=True
    )
    assert c.is_hard_lock()
    assert c.locked_project_ids == {"proj_27940e9af"}


def test_normal_feature_description_no_lock():
    # The original task text mentions landing page + admin as CONTEXT, but uses
    # no 'only/just' construct → must NOT lock or fan-control.
    msg = ("GET /v1/bundle-offer returns the active bundle deal, used on the "
           "landing page and the course picker header. All values must be "
           "configurable from the admin, nothing hardcoded on the frontend.")
    c = resolve_scope_contract(message=msg, projects=WORKSPACE)
    assert c.lock_kind == ScopeLockKind.NONE
    assert not c.is_hard_lock()
    assert not c.needs_clarification


def test_exclusion_locks_out_admin():
    c = resolve_scope_contract(
        message="add the api but don't touch the admin",
        projects=WORKSPACE,
        explicit_user_reply=True,
    )
    # 'only' construct on 'api' includes backend; admin explicitly excluded.
    assert Surface.ADMIN in c.excluded_surfaces
    assert "proj_858f9245fd99" not in c.locked_project_ids
    assert "proj_27940e9af" in c.locked_project_ids


def test_pure_exclusion_locks_complement():
    c = resolve_scope_contract(
        message="do everything without the frontend",
        projects=WORKSPACE,
        explicit_user_reply=True,
    )
    # frontend projects excluded; the rest locked.
    assert "proj_2e9e9cc76" not in c.locked_project_ids
    assert "proj_7a66add3f9" not in c.locked_project_ids
    assert "proj_27940e9af" in c.locked_project_ids


def test_narrowing_with_no_matching_project_asks():
    tiny = [BACKEND]  # no admin/frontend in workspace
    c = resolve_scope_contract(
        message="only the admin panel please",
        projects=tiny,
        explicit_user_reply=True,
    )
    assert c.needs_clarification
    assert not c.is_hard_lock()


def test_first_message_narrowing_is_inferred_not_hard():
    c = resolve_scope_contract(
        message="just the backend endpoints", projects=WORKSPACE,
        explicit_user_reply=False,
    )
    assert c.lock_kind == ScopeLockKind.EXPLICIT_NARROW
    assert c.lock_source == LockSource.INFERRED  # soft until user confirms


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
