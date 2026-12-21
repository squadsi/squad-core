"""Regression suite for the 2026-06-24 scope-override fix (Phases 2–3).

Locks the invariant: explicit user scope is NEVER silently overridden. The
add-only cross-project audit and the URL-coverage gate must NOT pull a project
the user excluded back into scope, and the validator must reconcile demoted
context projects without demanding a covering todo for them.

Runnable two ways:
  - pytest  services/agent/tests/test_scope_lock_enforcement.py
  - python  services/agent/tests/test_scope_lock_enforcement.py   (standalone)
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from v2.agents.spec_generator import (  # noqa: E402
    _audit_url_coverage,
    _build_cross_project_audit_prompt,
    _enforce_scope_lock,
    _validate_spec_json,
)

BACKEND = "proj_backend"
ADMIN = "proj_admin"
WEBSITE = "proj_web"

PROJECTS = [
    {"id": BACKEND, "name": "Backend v1",
     "domain_urls": ["api.example.com"]},
    {"id": ADMIN, "name": "Admin Panel"},
    {"id": WEBSITE, "name": "Website",
     "domain_urls": ["www.example.com"]},
]
KNOWN = {BACKEND, ADMIN, WEBSITE}


def _incident_spec() -> dict:
    """A spec that over-included admin + website as edit (the bug)."""
    return {
        "intent": "Add 3 bundle-offer endpoints",
        "scope_hint": "feature",
        "projects": {
            BACKEND: {"role": "edit", "why": "endpoints live here",
                      "expected_change": "add 3 endpoints", "reference_value": ""},
            ADMIN: {"role": "edit", "why": "values are configurable here",
                    "expected_change": "add a config form", "reference_value": ""},
            WEBSITE: {"role": "edit", "why": "data is shown here",
                      "expected_change": "render the bundle", "reference_value": ""},
        },
        "todos": [
            {"id": "t_backend", "title": "Add endpoints",
             "description": "Add 3 bundle-offer endpoints",
             "edit_project_ids": [BACKEND]},
            {"id": "t_admin", "title": "Admin form",
             "description": "Add bundle config form to admin",
             "edit_project_ids": [ADMIN]},
            {"id": "t_web", "title": "Render bundle",
             "description": "Show the bundle on the landing page",
             "edit_project_ids": [WEBSITE]},
        ],
    }


def test_enforce_demotes_locked_out_edit_to_reference():
    d = _incident_spec()
    _enforce_scope_lock(d, {BACKEND})
    assert d["projects"][BACKEND]["role"] == "edit"
    assert d["projects"][ADMIN]["role"] == "reference"
    assert d["projects"][WEBSITE]["role"] == "reference"
    assert set(d["_scope_lock_demoted"]) == {ADMIN, WEBSITE}


def test_enforce_drops_orphan_todos_for_demoted_projects():
    d = _incident_spec()
    _enforce_scope_lock(d, {BACKEND})
    titles = [t["title"] for t in d["todos"]]
    # The backend todo survives; the admin + website-only todos are dropped.
    assert "Add endpoints" in titles
    assert "Admin form" not in titles
    assert "Render bundle" not in titles
    assert len(d["_scope_lock_dropped_todos"]) == 2


def test_enforce_keeps_shared_todo_minus_locked_pid():
    # A todo editing BOTH backend and admin keeps backend, drops admin.
    d = _incident_spec()
    d["todos"] = [
        {"id": "t_shared", "title": "Shared change",
         "description": "Touch backend and admin together",
         "edit_project_ids": [BACKEND, ADMIN]},
    ]
    _enforce_scope_lock(d, {BACKEND})
    shared = d["todos"][0]
    assert shared["edit_project_ids"] == [BACKEND]
    assert "Shared change" == shared["title"]  # not dropped — still covers backend


def test_enforce_noop_without_lock():
    d = _incident_spec()
    before = {pid: e["role"] for pid, e in d["projects"].items()}
    _enforce_scope_lock(d, set())
    after = {pid: e["role"] for pid, e in d["projects"].items()}
    assert before == after


def test_validator_reference_projects_no_covering_todo_rejection():
    # Plan regression #6: a demoted (reference) project must produce ZERO
    # covering-todo rejections from the post-loop edit-coverage gate.
    d = _incident_spec()
    ok, reason = _validate_spec_json(d, KNOWN, scope_lock={BACKEND})
    assert "spec_edit_project_without_todo" not in reason, reason
    assert ok, f"expected valid spec after lock reconciliation, got: {reason}"
    # Final affected (edit) set ⊆ lock — the invariant.
    edit_pids = {pid for pid, e in d["projects"].items()
                 if e.get("role") == "edit"}
    assert edit_pids == {BACKEND}


def test_validator_without_lock_unchanged_baseline():
    # Sanity: with NO lock, a normal single-edit-project spec validates — we
    # didn't break the happy path. (A 3-edit-project spec legitimately fails
    # with multi_project_requires_contracts; that baseline is unchanged and
    # is exactly what the scope lock collapses away in the test above.)
    d = _incident_spec()
    d["projects"][ADMIN]["role"] = "reference"
    d["projects"][WEBSITE]["role"] = "reference"
    d["todos"] = [t for t in d["todos"] if t["id"] == "t_backend"]
    ok, reason = _validate_spec_json(d, KNOWN, scope_lock=None)
    assert ok, reason
    # The multi-project contract gate is what fires WITHOUT a lock on the full
    # incident spec — confirm that pre-existing behavior is intact.
    full = _incident_spec()
    ok2, reason2 = _validate_spec_json(full, KNOWN, scope_lock=None)
    assert not ok2 and "multi_project_requires_contracts" in reason2


def test_audit_prompt_puts_latest_scope_first_and_untruncated():
    # A long original message with the narrowing reply appended LAST must not
    # lose the reply to head-truncation, and must label it authoritative.
    long_original = "build the bundle feature. " * 200  # > 2000 chars
    narrowing = "ACTUALLY I only want the endpoints, nothing else."
    message = long_original + "\n\nUser feedback on the full spec: " + narrowing
    prompt = _build_cross_project_audit_prompt(
        message=message, parsed=_incident_spec(), projects=PROJECTS,
        scope_lock={BACKEND},
    )
    assert "CURRENT SCOPE (most recent user instruction" in prompt
    assert narrowing in prompt                      # the reply survived
    assert "LOCKED SCOPE" in prompt
    assert BACKEND in prompt
    # CURRENT SCOPE block appears before the FULL MESSAGE background block.
    assert prompt.index("CURRENT SCOPE") < prompt.index("FULL MESSAGE")


def test_url_coverage_respects_lock():
    # The user referenced the website URL in the original message, but locked
    # scope to the backend. URL-coverage must NOT force the website in.
    spec = {
        "todos": [
            {"id": "t1", "description": "add endpoints",
             "project_ids": [BACKEND]},
        ],
    }
    msg = "see https://www.example.com/bundles — only the endpoints please"
    missing, matched = _audit_url_coverage(
        msg, spec, PROJECTS, scope_lock={BACKEND},
    )
    assert WEBSITE not in missing


def test_url_coverage_without_lock_still_flags_missing():
    spec = {
        "todos": [
            {"id": "t1", "description": "add endpoints",
             "project_ids": [BACKEND]},
        ],
    }
    msg = "see https://www.example.com/bundles and add the bundle feature"
    missing, matched = _audit_url_coverage(msg, spec, PROJECTS, scope_lock=None)
    # Without a lock, the website URL is still flagged as uncovered.
    assert WEBSITE in missing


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
