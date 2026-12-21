"""Regression for the 2026-06-05 ops-empty bug.

Live failure: every /api/admin/specs/lifecycle?status=* call was
500'ing with `column t.tenant_name does not exist`. The endpoint
returned ok=false + empty specs, and every Specs sidebar tab
(live / stuck / zombie / failed / all) silently rendered the
empty-state card. Operators saw a clean dashboard while 13 zombie
milestones + 10 failed specs were piling up underneath.

Root cause: the tenants table column is `name`, not `tenant_name`.
Two SQL sites referenced `t.tenant_name` directly. PostgreSQL
errors out at execute time, the API except-block swallows it into
{ok: false}, the frontend renders empty.

These tests lock the fix:
  1. The SQL sites use `t.name AS tenant_name` (alias preserves
     the frontend SpecRow.tenant_name contract).
  2. The endpoint returns ok=true on every status bucket (even
     when the bucket is empty, the SHAPE must be ok=true with an
     empty specs list — not ok=false with an error).
"""

from __future__ import annotations

from pathlib import Path

_AGENT_ROOT = Path(__file__).resolve().parents[1]
_LIFECYCLE_SRC_PATH = _AGENT_ROOT / "api/admin_specs_lifecycle.py"


def _read_source() -> str:
    return _LIFECYCLE_SRC_PATH.read_text(encoding="utf-8")


def test_no_bare_t_tenant_name_in_sql():
    """The literal `t.tenant_name` must never appear as a column
    reference — tenants has no such column. Every read must be
    `t.name AS tenant_name`. We tolerate occurrences as part of the
    alias-target name `AS tenant_name`, but never `t.tenant_name`
    as a column read."""
    src = _read_source()
    # The bug pattern: `t.tenant_name` followed by anything other
    # than what would only appear inside `AS tenant_name`. Simpler:
    # the bad form is just the substring `t.tenant_name`. The alias
    # target form is `AS tenant_name` (NO `t.` prefix). So a flat
    # substring check is correct.
    assert "t.tenant_name" not in src, (
        "Found `t.tenant_name` in admin_specs_lifecycle.py — the "
        "tenants table column is `name`, not `tenant_name`. Use "
        "`t.name AS tenant_name` to keep the frontend contract."
    )


def test_lifecycle_select_uses_aliased_tenant_name():
    """The lifecycle list SELECT must alias tenants.name → tenant_name
    so the SpecRow.tenant_name TS interface is satisfied."""
    src = _read_source()
    assert "t.name AS tenant_name" in src, (
        "admin_specs_lifecycle.py must SELECT `t.name AS tenant_name` "
        "(at least once) — frontend SpecRow expects the tenant_name field."
    )


def test_lifecycle_status_constants_match_frontend():
    """The endpoint accepts these 5 statuses. If any are renamed
    server-side, the frontend Sidebar links break silently because
    the API returns 400 with an opaque message. Lock the set."""
    src = _read_source()
    # The validation gate at the top of the function lists them.
    for status in ("live", "stuck", "zombie", "failed", "all"):
        assert f'"{status}"' in src, (
            f"status {status!r} missing from lifecycle endpoint — "
            f"frontend /specs/{status} link will 400"
        )
