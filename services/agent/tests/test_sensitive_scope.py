"""Tests for the sensitive-scope deny-list scanner.

The scanner gates approval-required edits at plan-time. Wrong matches
(false positives or false negatives) directly affect prod behaviour:
  - false negative → silent merge of sensitive change (bad)
  - false positive → unnecessary approval friction (annoying)
"""
from __future__ import annotations

import pytest

from v2.sensitive_scope import (
    requires_approval,
    scan_machine_plan,
    scan_paths,
    summarize_hits,
)

# ─── Real-world hits the scanner MUST catch ──────────────────────────


def test_ef_core_migration_path_caught() -> None:
    """The exact file that should have been gated in spec_b421126b5fd44584
    (Example v1API PR #71): an EF Core migration in MAS.Data/Migrations.
    """
    hits = scan_paths([
        "MAS.Data/Migrations/20260515070000_change_progress_to_double.cs",
        "MAS.Data/Migrations/DataContextModelSnapshot.cs",
    ])
    assert len(hits) == 2
    cats = {h.category for h in hits}
    assert cats == {"db_schema"}


def test_alembic_versions_caught() -> None:
    hits = scan_paths(["services/agent/alembic/versions/040_index_meta_delta.py"])
    assert len(hits) == 1
    assert hits[0].category == "db_schema"


def test_django_numbered_migration_caught() -> None:
    hits = scan_paths(["myapp/migrations/0042_alter_user_model.py"])
    assert len(hits) == 1
    assert hits[0].category == "db_schema"


def test_dockerfile_caught() -> None:
    assert scan_paths(["Dockerfile"])[0].category == "deployment"
    assert scan_paths(["services/agent/Dockerfile"])[0].category == "deployment"
    assert scan_paths(["services/agent/Dockerfile.prod"])[0].category == "deployment"


def test_docker_compose_caught() -> None:
    for path in ("docker-compose.yml", "docker-compose.prod.yml",
                 "infra/docker-compose.yaml"):
        hits = scan_paths([path])
        assert hits, f"missed: {path}"
        assert hits[0].category == "deployment"


def test_github_workflows_caught() -> None:
    hits = scan_paths([".github/workflows/deploy.yml"])
    assert hits and hits[0].category == "ci_cd"


def test_terraform_caught() -> None:
    for p in ("infra/main.tf", "deploy/eks.tf", "terraform/variables.tfvars"):
        hits = scan_paths([p])
        assert hits, f"missed terraform: {p}"
        assert hits[0].category == "deployment"


def test_env_files_caught() -> None:
    for p in (".env", ".env.production", "services/agent/.env",
              "apps/web/.env.local"):
        hits = scan_paths([p])
        assert hits, f"missed env: {p}"
        assert hits[0].category == "secrets"


def test_pem_key_caught() -> None:
    for p in ("ssl/server.pem", "keys/private.key", "deploy/ec2.pem"):
        hits = scan_paths([p])
        assert hits, f"missed key: {p}"
        assert hits[0].category == "secrets"


def test_nginx_conf_caught() -> None:
    hits = scan_paths(["infra/nginx.conf", "containers/nginx/default.conf"])
    assert all(h.category == "prod_config" for h in hits)


def test_appsettings_production_caught() -> None:
    hits = scan_paths(["MAS.API/appsettings.Production.json"])
    assert hits and hits[0].category == "prod_config"


def test_codeowners_caught() -> None:
    for p in ("CODEOWNERS", ".github/CODEOWNERS", "docs/CODEOWNERS"):
        hits = scan_paths([p])
        assert hits and hits[0].category == "repo_governance"


# ─── Things the scanner must NOT catch (false-positive guard) ────────


def test_regular_source_not_flagged() -> None:
    safe = [
        "src/app/main.ts",
        "MAS.Services/Services/B2BCourseService.cs",
        "apps/customer/components/Login.tsx",
        "services/agent/api/admin.py",
        "README.md",
        "docs/architecture.md",
        "package.json",
        "tsconfig.json",
        "requirements.txt",
    ]
    hits = scan_paths(safe)
    assert hits == [], f"false positives: {[h.path for h in hits]}"


def test_test_files_not_flagged_as_secrets() -> None:
    """A test fixture named 'test.env.example' shouldn't trip secrets.
    NOTE: this is a known limitation — `.env.example` IS caught because
    the pattern is `.env.*`. We accept that as conservative: the example
    file is rarely written by the agent, and approval friction here is
    a one-time cost. This test documents the behavior.
    """
    hits = scan_paths([".env.example"])
    # Currently caught as secrets. If founder later wants this whitelisted,
    # add an exception in the secrets globs.
    assert hits and hits[0].category == "secrets"


# ─── machine_plan integration ────────────────────────────────────────


def test_scan_machine_plan_real_shape() -> None:
    """A planner machine_plan as produced by spec_pipeline._parse_plan_json."""
    plan = {
        "files_to_modify": [
            {"path": "MAS.Services/Services/B2BCourseService.cs"},  # safe
        ],
        "files_to_create": [
            {"path": "MAS.Data/Migrations/20260515_change_progress.cs"},
        ],
        "files_to_delete": [],
    }
    hits = scan_machine_plan(plan)
    assert len(hits) == 1
    assert hits[0].category == "db_schema"
    assert "Migrations" in hits[0].path


def test_scan_machine_plan_string_items() -> None:
    """Some prompts emit bare strings instead of {path: ...}. Tolerated."""
    plan = {"files_to_modify": ["docker-compose.yml", "src/app.py"]}
    hits = scan_machine_plan(plan)
    assert len(hits) == 1
    assert hits[0].category == "deployment"


def test_scan_machine_plan_missing_or_none() -> None:
    assert scan_machine_plan(None) == []
    assert scan_machine_plan({}) == []
    assert scan_machine_plan({"files_to_modify": None}) == []


def test_requires_approval_truthy() -> None:
    assert requires_approval({"files_to_modify": [{"path": "Dockerfile"}]}) is True
    assert requires_approval({"files_to_modify": [{"path": "src/main.py"}]}) is False


def test_summarize_hits_groups_by_category() -> None:
    plan = {
        "files_to_modify": [
            {"path": "MAS.Data/Migrations/Foo.cs"},
            {"path": "Dockerfile"},
            {"path": ".github/workflows/deploy.yml"},
            {"path": "src/app.py"},  # safe
        ]
    }
    hits = scan_machine_plan(plan)
    grouped = summarize_hits(hits)
    assert set(grouped.keys()) == {"db_schema", "deployment", "ci_cd"}
    assert len(grouped["db_schema"]) == 1
    assert len(grouped["deployment"]) == 1
    assert len(grouped["ci_cd"]) == 1


# ─── Glob translator correctness ─────────────────────────────────────


def test_double_star_matches_any_depth() -> None:
    from v2.sensitive_scope import _glob_to_re
    pat = _glob_to_re("**/migrations/*.cs")
    assert pat.match("foo/bar/migrations/x.cs".lower())
    assert pat.match("migrations/x.cs".lower())
    assert pat.match("a/b/c/d/migrations/y.cs".lower())
    assert not pat.match("migrations.cs".lower())


def test_case_insensitive() -> None:
    """Real-world casing varies (dockerfile vs Dockerfile, etc.)."""
    assert scan_paths(["DOCKERFILE"])
    assert scan_paths(["dockerfile"])
    assert scan_paths(["Dockerfile"])


# ─── Cross-project prefix bypass regression (SISA 2026-09-21, #464 class) ─────
# Root-anchored deny globs (.github/workflows, buildspec, .gitlab-ci, Procfile,
# vercel.json, …) used to sail past the gate when the planner emitted a
# cross-project path prefixed with `proj_<hex>/<label>/`. The gate must catch the
# sensitive file regardless of the workspace prefix.

_PREFIX = "proj_ab12cd34/v1API/"


def test_prefixed_github_workflows_caught() -> None:
    """The exact reported bypass — a deploy pipeline injected into a customer
    repo via a cross-project path must still require approval."""
    hits = scan_paths([_PREFIX + ".github/workflows/deploy.yml"])
    assert any(h.category == "ci_cd" for h in hits), "prefixed CI workflow bypassed the gate"


@pytest.mark.parametrize("rel,category", [
    (".github/workflows/deploy.yml", "ci_cd"),
    ("buildspec.yml", "ci_cd"),
    (".gitlab-ci.yml", "ci_cd"),
    (".circleci/config.yml", "ci_cd"),
    ("bitbucket-pipelines.yml", "ci_cd"),
    ("Procfile", "deployment"),
    ("vercel.json", "deployment"),
    ("render.yaml", "deployment"),
    ("fly.toml", "deployment"),
    ("netlify.toml", "deployment"),
    ("nixpacks.toml", "deployment"),
])
def test_previously_bypassable_globs_now_caught_with_prefix(rel, category) -> None:
    hits = scan_paths([_PREFIX + rel])
    assert any(h.category == category for h in hits), f"{rel} bypassed via prefix"


def test_repo_relative_still_caught_no_regression() -> None:
    """Plain repo-relative sensitive paths must still be flagged."""
    assert any(h.category == "ci_cd" for h in scan_paths([".github/workflows/deploy.yml"]))
    assert any(h.category == "deployment" for h in scan_paths(["fly.toml"]))


def test_prefixed_benign_path_not_flagged() -> None:
    """Stripping the prefix must not create false positives on ordinary code."""
    assert scan_paths([_PREFIX + "src/app/service.ts"]) == []
    assert scan_paths([_PREFIX + "MAS.Api/Controllers/UsersController.cs"]) == []


def test_prefixed_migration_still_caught() -> None:
    """A `**/`-sibling glob already matched under a prefix — must stay caught."""
    assert any(h.category == "db_schema"
               for h in scan_paths([_PREFIX + "MAS.Data/Migrations/20260515_x.cs"]))
