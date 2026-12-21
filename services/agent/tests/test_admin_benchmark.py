"""Tests for the Squad Benchmark ops endpoint (2026-06-06).

Six metrics across three time windows. All numbers derived from
existing tables (specs / milestones / costs / todos) — no new
collection. This page answers "Is Squad getting better or worse
week-over-week?"

These tests lock the API contract + the source-level wiring (router
registration, terminal-state set, metric coverage). The actual SQL
runs against a real Postgres in integration; here we anchor on the
deterministic surface so frontend can rely on the payload shape.
"""

from __future__ import annotations

from pathlib import Path

_AGENT_ROOT = Path(__file__).resolve().parents[1]


def test_router_registers_under_admin_benchmark_prefix():
    """Single root endpoint mounted at /api/admin/benchmark.
    Frontend calls api('/api/admin/benchmark') — that path must
    resolve."""
    from api.admin_benchmark import router
    paths = sorted(r.path for r in router.routes)
    assert "/api/admin/benchmark" in paths, (
        f"expected /api/admin/benchmark in {paths}"
    )


def test_router_is_super_admin_protected():
    """Ops-only KPIs → super-admin gate (2026-07-01 ops-auth fix).

    Benchmark is an operator/ops surface, not a per-tenant customer surface,
    so it must be guarded by verify_super_admin (SQ_SUPER_ADMIN_EMAILS
    allowlist) — NOT verify_admin_token, which only means "a logged-in user"
    and would let any authenticated customer read ops KPIs.
    """
    src = (_AGENT_ROOT / "api/admin_benchmark.py").read_text(encoding="utf-8")
    assert "Depends(verify_super_admin)" in src, (
        "benchmark endpoint must be guarded by verify_super_admin"
    )
    # And the import must come from api.admin (the canonical guard).
    assert "from api.admin import verify_super_admin" in src


def test_six_metric_functions_exist():
    """The six metric functions exist as private helpers and the
    public benchmark_summary aggregates them. Source check —
    actually-executing the SQL needs a Postgres."""
    src = (_AGENT_ROOT / "api/admin_benchmark.py").read_text(encoding="utf-8")
    for fn_name in (
        "_specs_completed",
        "_approval_rate",
        "_cost_per_pr_cents",
        "_p50_lead_seconds",
        "_cache_hit_pct",
        "_contract_fire_rate",
    ):
        assert f"def {fn_name}" in src, (
            f"missing metric helper {fn_name} — keep the 6-metric "
            f"set in sync with the frontend's METRICS array"
        )


def test_three_windows_defined():
    """today / yday / week — frontend has hard-coded card cells for
    each, so the API must emit metrics for all three."""
    src = (_AGENT_ROOT / "api/admin_benchmark.py").read_text(encoding="utf-8")
    for window in ("today", "yday", "week"):
        assert f'"{window}"' in src, f"window {window!r} missing from _window_clauses"


def test_terminal_spec_states_match_canonical_set():
    """The terminal set drives approval_rate denominator + p50 lead
    time filter. Must BE the canonical set (v2/states.py, P0.2) so
    trends are apples-to-apples across every admin surface — the old
    local literal here went stale within hours of no_changes_needed
    shipping (missing generation_failed too)."""
    from api.admin_benchmark import _SPEC_TERMINAL
    from v2.states import SPEC_TERMINAL as expected
    assert _SPEC_TERMINAL is expected  # identity, not just equality
    assert set(_SPEC_TERMINAL) == set(expected), (
        f"terminal set drift: have {set(_SPEC_TERMINAL)}, "
        f"expected {expected}"
    )


def test_main_includes_benchmark_router():
    """Mounted through router_registry (squad-core: main.py mounts every core router from it)."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[1] / "router_registry.py").read_text(encoding="utf-8")
    assert "api.admin_benchmark:router" in src


def test_window_sql_uses_parameterised_column():
    """The window-clause builder is column-parameterised (.format(col=...))
    so the same fragment works against costs.ts AND specs.updated_at.
    Without this the helpers couldn't share code cleanly."""
    from api.admin_benchmark import _window_clauses
    clauses = _window_clauses()
    for name, sql in clauses.items():
        # Must contain a {col} placeholder.
        assert "{col}" in sql, (
            f"window {name!r} clause must use {{col}} placeholder, "
            f"got: {sql!r}"
        )
        # Must NOT have raw column references — those would break
        # cross-table reuse.
        assert "ts " not in sql.replace("{col}", "X")
        assert "updated_at " not in sql.replace("{col}", "X")
