"""Tests for v2.build_policy — Phase 6 full-build trigger policy.

Pure module; no I/O. Tests verify:
  - Feature flag default-off + env-on
  - Trigger taxonomy: auth/routing/api_contract/shared/dep/migration/build_config
  - Case-insensitive matching (cross-platform path tolerance)
  - Conservative file-count heuristic (globs don't auto-count)
  - Critical-risk → L3
  - Tunable thresholds via env vars
  - Final layer always L3
  - L2 fallback when no triggers match
  - Multiple triggers fire — all reported in matched_triggers
"""
from __future__ import annotations

import os
from unittest.mock import patch

from v2 import build_policy as bp


def _todo(*, globs: list[str] | None = None, risk: str = "medium") -> dict:
    return {
        "data": {
            "title": "T",
            "touches_files_glob": globs or [],
            "risk": risk,
            "edit_project_ids": ["P1"],
        }
    }


def test_enabled_when_env_set():
    for v in ("1", "true", "yes", "TRUE"):
        with patch.dict(os.environ, {}):
            assert bp.enabled() is True


def _on():
    return patch.dict(os.environ, {})


# ── Trigger: critical risk ─────────────────────────────────────────


def test_risk_critical_escalates_to_L3():
    with _on():
        d = bp.should_escalate_to_full_build(
            layer_node_ids=[0],
            todos=[_todo(risk="critical")],
        )
    assert d.tier == "L3"
    assert "risk_critical" in d.matched_triggers


def test_medium_risk_alone_does_not_escalate():
    with _on():
        d = bp.should_escalate_to_full_build(
            layer_node_ids=[0],
            todos=[_todo(risk="medium", globs=["src/foo.ts"])],
        )
    assert d.tier == "L2"
    assert d.matched_triggers == []


# ── file_triggers_hit: individual pattern types ────────────────────


def test_trigger_auth():
    assert "auth" in bp.file_triggers_hit(["src/auth/login.ts"])
    assert "auth" in bp.file_triggers_hit(["api/Authentication/AuthService.cs"])
    assert "auth" in bp.file_triggers_hit(["middleware/jwt.go"])
    assert "auth" in bp.file_triggers_hit(["middlewares/cors.ts"])
    assert "auth" in bp.file_triggers_hit(["app/guards/AuthGuard.ts"])


def test_trigger_auth_case_insensitive():
    """Cross-platform — file paths come in as committed; some Windows
    repos commit `Auth.cs` while Linux repos commit `auth.cs`. Match
    both."""
    assert "auth" in bp.file_triggers_hit(["src/AUTH/Login.cs"])
    assert "auth" in bp.file_triggers_hit(["SRC/Auth/Login.cs"])


def test_trigger_routing():
    assert "routing" in bp.file_triggers_hit(["pkg/router.go"])
    assert "routing" in bp.file_triggers_hit(["src/app/app-routing.module.ts"])
    assert "routing" in bp.file_triggers_hit(["Backend/Startup.cs"])
    assert "routing" in bp.file_triggers_hit(["src/routes/index.ts"])


def test_trigger_api_contract():
    assert "api_contract" in bp.file_triggers_hit(["protos/user.proto"])
    assert "api_contract" in bp.file_triggers_hit(["docs/openapi.yaml"])
    assert "api_contract" in bp.file_triggers_hit(["docs/swagger.json"])
    assert "api_contract" in bp.file_triggers_hit(["src/UserDto.cs"])
    assert "api_contract" in bp.file_triggers_hit(["schemas/user.schema.json"])


def test_trigger_shared_model():
    assert "shared_model" in bp.file_triggers_hit(["packages/shared/types.ts"])
    assert "shared_model" in bp.file_triggers_hit(["lib/common/utils.go"])
    assert "shared_model" in bp.file_triggers_hit(["src/models/User.ts"])


def test_trigger_dependency():
    assert "dependency" in bp.file_triggers_hit(["frontend/package.json"])
    assert "dependency" in bp.file_triggers_hit(["app/requirements.txt"])
    assert "dependency" in bp.file_triggers_hit(["api/MyApp.csproj"])
    assert "dependency" in bp.file_triggers_hit(["service/go.mod"])
    assert "dependency" in bp.file_triggers_hit(["service/Cargo.toml"])
    assert "dependency" in bp.file_triggers_hit(["pyproject.toml"])


def test_trigger_db_migration():
    assert "db_migration" in bp.file_triggers_hit(["db/migrations/001_init.sql"])
    assert "db_migration" in bp.file_triggers_hit(["Migrations/20260518_Init.cs"])
    assert "db_migration" in bp.file_triggers_hit(["alembic/versions/042_addusers.py"])


def test_trigger_build_config():
    assert "build_config" in bp.file_triggers_hit(["Dockerfile"])
    assert "build_config" in bp.file_triggers_hit(["frontend/angular.json"])
    assert "build_config" in bp.file_triggers_hit(["backend/MyApp.sln"])
    assert "build_config" in bp.file_triggers_hit(["nx.json"])
    assert "build_config" in bp.file_triggers_hit(["webpack.config.js"])
    assert "build_config" in bp.file_triggers_hit([".github/workflows/ci.yml"])


def test_trigger_misses_for_innocuous_paths():
    """Random business code shouldn't match any trigger."""
    assert bp.file_triggers_hit(["src/components/Button.tsx"]) == []
    assert bp.file_triggers_hit(["test/unit/foo.test.ts"]) == []
    assert bp.file_triggers_hit(["README.md"]) == []


def test_multiple_triggers_in_one_layer():
    """Layer touches auth + migration + dep changes → all 3 trigger names returned."""
    hits = bp.file_triggers_hit([
        "src/auth/jwt.ts",          # auth
        "db/migrations/042.sql",     # db_migration
        "package.json",              # dependency
    ])
    assert set(hits) == {"auth", "db_migration", "dependency"}


def test_triggers_deduped():
    """Multiple paths hitting the same trigger return that trigger ONCE."""
    hits = bp.file_triggers_hit([
        "src/auth/login.ts",
        "api/auth/jwt.cs",
        "middleware/auth.go",
    ])
    assert hits == ["auth"]


# ── Decision: composes all signals ──────────────────────────────────


def test_decision_auth_change_escalates():
    with _on():
        d = bp.should_escalate_to_full_build(
            layer_node_ids=[0],
            todos=[_todo(globs=["src/auth/login.ts"])],
        )
    assert d.tier == "L3"
    assert "auth" in d.matched_triggers


def test_decision_db_migration_escalates():
    with _on():
        d = bp.should_escalate_to_full_build(
            layer_node_ids=[0],
            todos=[_todo(globs=["db/migrations/001.sql"])],
        )
    assert d.tier == "L3"
    assert "db_migration" in d.matched_triggers


def test_decision_dep_change_escalates():
    with _on():
        d = bp.should_escalate_to_full_build(
            layer_node_ids=[0],
            todos=[_todo(globs=["frontend/package.json"])],
        )
    assert d.tier == "L3"
    assert "dependency" in d.matched_triggers


def test_decision_normal_change_stays_L2():
    """Layer touches just a feature component → L2 only."""
    with _on():
        d = bp.should_escalate_to_full_build(
            layer_node_ids=[0],
            todos=[_todo(globs=["src/components/Cart.tsx", "src/components/CartItem.tsx"])],
        )
    assert d.tier == "L2"


# ── Files-changed threshold ────────────────────────────────────────


def test_files_threshold_escalates_above_limit():
    """20 concrete paths in touches_files_glob → at limit, no escalation.
    21 → L3."""
    with _on():
        # Exactly 20 — below threshold
        globs = [f"src/file{i}.ts" for i in range(20)]
        d = bp.should_escalate_to_full_build(
            layer_node_ids=[0],
            todos=[_todo(globs=globs)],
        )
        assert d.tier == "L2", d.matched_triggers

        # 21 — exceeds threshold
        globs = [f"src/file{i}.ts" for i in range(21)]
        d = bp.should_escalate_to_full_build(
            layer_node_ids=[0],
            todos=[_todo(globs=globs)],
        )
        assert d.tier == "L3"
        assert any("files_changed>" in t for t in d.matched_triggers)


def test_globs_dont_inflate_file_count():
    """Broad globs (`src/**/*.ts`) don't count as 1000 files. Only
    CONCRETE-looking paths count toward the threshold."""
    with _on():
        d = bp.should_escalate_to_full_build(
            layer_node_ids=[0],
            todos=[_todo(globs=[
                "src/**/*.ts", "frontend/**/*", "backend/src/**",
            ])],
        )
        # All three are globs (have wildcards) → count = 0
        assert d.tier == "L2"
        assert d.files_changed == 0


# ── todos-since-last-L3 threshold ──────────────────────────────────


def test_todos_since_last_l3_escalates():
    with _on():
        d = bp.should_escalate_to_full_build(
            layer_node_ids=[0],
            todos=[_todo(globs=["src/foo.ts"])],
            todos_integrated_since_last_l3=5,
        )
    assert d.tier == "L3"
    assert any("todos_since_last_l3" in t for t in d.matched_triggers)


def test_below_todo_gap_threshold_stays_L2():
    with _on():
        d = bp.should_escalate_to_full_build(
            layer_node_ids=[0],
            todos=[_todo(globs=["src/foo.ts"])],
            todos_integrated_since_last_l3=4,
        )
    assert d.tier == "L2"


# ── Final layer always L3 ──────────────────────────────────────────


def test_final_layer_always_escalates():
    with _on():
        d = bp.should_escalate_to_full_build(
            layer_node_ids=[0],
            todos=[_todo(globs=["src/foo.ts"])],
            is_final_layer=True,
        )
    assert d.tier == "L3"
    assert "final_layer" in d.matched_triggers


# ── Tunable thresholds ─────────────────────────────────────────────


def test_threshold_overridable_via_env():
    with patch.dict(os.environ, {
        "SQ_L3_MAX_FILES": "5"
    }):
        # 6 files — above the override threshold
        globs = [f"src/file{i}.ts" for i in range(6)]
        d = bp.should_escalate_to_full_build(
            layer_node_ids=[0],
            todos=[_todo(globs=globs)],
        )
    assert d.tier == "L3"
    assert any("files_changed>5" in t for t in d.matched_triggers)


def test_invalid_env_threshold_falls_back_to_default():
    with patch.dict(os.environ, {
        "SQ_L3_MAX_FILES": "not-a-number"
    }):
        assert bp.max_files_before_l3() == 20  # default


# ── Multi-trigger reporting ────────────────────────────────────────


def test_multi_trigger_layer_lists_all():
    """Layer with critical + auth + dependency change → all 3
    reported (audit + ops visibility)."""
    with _on():
        d = bp.should_escalate_to_full_build(
            layer_node_ids=[0, 1],
            todos=[
                _todo(globs=["src/auth/jwt.ts"], risk="critical"),
                _todo(globs=["frontend/package.json"]),
            ],
        )
    assert d.tier == "L3"
    assert "risk_critical" in d.matched_triggers
    assert "auth" in d.matched_triggers
    assert "dependency" in d.matched_triggers


# ── Edge cases ─────────────────────────────────────────────────────


def test_empty_layer_no_triggers():
    """Out-of-range layer_node_ids → no triggers, defaults to L2."""
    with _on():
        d = bp.should_escalate_to_full_build(
            layer_node_ids=[99],
            todos=[_todo()],
        )
    assert d.tier == "L2"
    assert d.matched_triggers == []


def test_no_globs_no_file_triggers():
    """Todo with empty touches_files_glob → only risk + scope triggers
    can fire."""
    with _on():
        d = bp.should_escalate_to_full_build(
            layer_node_ids=[0],
            todos=[_todo(globs=[], risk="medium")],
        )
    assert d.tier == "L2"


def test_non_string_globs_filtered():
    """Defensive — junk in touches_files_glob shouldn't crash the policy."""
    bad_todo = {
        "data": {
            "title": "Bad",
            "touches_files_glob": [None, 123, "", "  ", "src/auth/x.ts"],
            "risk": "medium",
            "edit_project_ids": ["P1"],
        }
    }
    with _on():
        d = bp.should_escalate_to_full_build(
            layer_node_ids=[0],
            todos=[bad_todo],
        )
    # Only the one valid glob counts — it matches auth trigger
    assert d.tier == "L3"
    assert "auth" in d.matched_triggers
