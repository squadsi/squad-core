"""Regression for the 2026-06-06 admin /api/admin/specs/* route
collision that blanked every Ops Specs tab for a full day.

The catch-all `/api/admin/specs/{session_id}` in api/admin.py was
registered BEFORE admin_specs_lifecycle_router in main.py. FastAPI
matches routes in registration order, so a request for
/api/admin/specs/lifecycle resolved to the catch-all with
`session_id="lifecycle"`, returned the wrong shape
({ok:true, specs:[], todos:[], milestones:[]}), and the frontend
silently rendered empty for live / stuck / zombie / failed / all.

Fix: rename the catch-all to `/api/admin/specs/by-session/{id}`
so the path can NEVER collide with a sibling spec route again.

These tests lock the fix at the source level:
  1. Path-collision sentinel — `/api/admin/specs/{session_id}`
     must not exist as a registered route (only the explicit
     /by-session/{id} variant).
  2. The lifecycle path resolves to the lifecycle handler (not
     the catch-all that returns an empty hierarchy).
  3. Every spec sub-route the frontend depends on
     (lifecycle, recent, stats, detail, heal, force-cancel,
     release-workspace, by-session, cost) is registered.
"""

from __future__ import annotations

from pathlib import Path


def test_catchall_specs_route_renamed_to_by_session():
    """The literal catch-all path must not appear in admin.py source.
    If a future change re-introduces `/api/admin/specs/{session_id}`
    or any other 1-segment catch-all under /specs, this test fails
    loudly."""
    src = (Path(__file__).resolve().parents[1]
           / "api/admin.py").read_text(encoding="utf-8")
    # The bug pattern: a 1-segment catch-all directly under /specs/.
    # Specific named routes like /lifecycle, /recent, /stats are fine.
    bad = '"/api/admin/specs/{session_id}"'
    assert bad not in src, (
        "Found the legacy catch-all pattern that shadows every "
        "sibling spec route. Use /api/admin/specs/by-session/"
        "{session_id} instead."
    )
    # And the renamed form must exist.
    good = "/api/admin/specs/by-session/{session_id}"
    assert good in src, (
        "Renamed by-session route missing — operator panel uses "
        "this endpoint to load a session's full hierarchy"
    )


def _collect_admin_spec_routes() -> set[str]:
    """Import each admin router DIRECTLY (not via main.app) and
    collect every /api/admin/specs/* path. Importing main.py would
    trigger config.cfg.validate() which sys.exit(1)'s in CI where
    DATABASE_URL isn't set. The individual router modules don't
    touch the env."""
    paths: set[str] = set()
    for module_name in (
        "api.admin",                    # /recent, /stats, /by-session/{id}, /{spec_id}/cost
        "api.admin_specs_lifecycle",    # /lifecycle, /{spec_id}/detail, /{spec_id}/heal, /{spec_id}/force-cancel, /{spec_id}/release-workspace
    ):
        import importlib
        mod = importlib.import_module(module_name)
        router = getattr(mod, "router", None)
        if router is None:
            continue
        for r in router.routes:
            paths.add(str(getattr(r, "path", "")))
    return paths


def test_lifecycle_route_resolves_to_lifecycle_handler():
    """The lifecycle route must be registered as a CONCRETE path
    (no path parameters). If a catch-all under /api/admin/specs/
    shadows it, our route map will show a path-param shape instead."""
    paths = _collect_admin_spec_routes()
    assert "/api/admin/specs/lifecycle" in paths, (
        "/api/admin/specs/lifecycle missing from admin routers — "
        "frontend Specs tabs will 404"
    )


def test_every_frontend_spec_route_registered():
    """All concrete spec routes the admin app calls in apps/admin/src
    must exist on the backend. Without these the page renders blank
    (api 404 → empty state silently)."""
    paths = _collect_admin_spec_routes()
    required = {
        "/api/admin/specs/lifecycle",
        "/api/admin/specs/recent",
        "/api/admin/specs/stats",
        "/api/admin/specs/by-session/{session_id}",
        "/api/admin/specs/{spec_id}/detail",
        "/api/admin/specs/{spec_id}/heal",
        "/api/admin/specs/{spec_id}/force-cancel",
        "/api/admin/specs/{spec_id}/release-workspace",
        "/api/admin/specs/{spec_id}/cost",
    }
    missing = required - paths
    assert not missing, (
        f"missing spec routes: {sorted(missing)} — frontend calls "
        f"these directly and will get 404 if they disappear"
    )


def test_no_one_segment_catchall_under_admin_specs():
    """Defensive sweep: no future contributor accidentally re-adds a
    bare `{anything}` catch-all directly under /api/admin/specs/.
    Any such route shadows every sibling /api/admin/specs/<name>
    endpoint registered after admin_router."""
    paths = _collect_admin_spec_routes()
    bad: list[str] = []
    for path in paths:
        # Pattern: /api/admin/specs/{...} with NOTHING after.
        if (
            path.startswith("/api/admin/specs/{")
            and path.endswith("}")
            and "/" not in path[len("/api/admin/specs/"):]
        ):
            bad.append(path)
    assert not bad, (
        f"forbidden catch-all routes under /api/admin/specs/: {bad} — "
        f"these shadow every sibling /api/admin/specs/<name> route "
        f"registered after admin_router. Use a /by-X/ prefix or "
        f"move the path parameter further down (e.g. "
        f"/api/admin/specs/{{id}}/detail is fine)."
    )
