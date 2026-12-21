"""test_squadcode_artifacts — the customer-repo write filter.

Covers the deploy/CI/junk guard added 2026-09-09 after a spec added
.github/workflows/deploy-ebs.yml + .ebextensions/ + .DS_Store + .kiro/ to
Example/v1API and hijacked their Elastic Beanstalk deploy. A code fix must
never ADD deploy/CI/infra/junk to a customer repo. (The caller strips only
newly-ADDED such files, so a legitimately-edited pre-existing file is never
deleted; that new-vs-existing filter lives in claude_runner, not here.)
"""
from __future__ import annotations

from security import squadcode_artifacts as sa


def test_sensitive_deploy_paths_flagged():
    for p in [
        ".github/workflows/deploy-ebs.yml",
        ".github/workflows/squadcode-tests.yml",
        ".ebextensions/alb.config",
        ".platform/nginx/conf.d/upload.conf",
        ".kiro/specs/transcription-portal/design.md",
        ".vscode/settings.json",
        "backend/.vscode/settings.json",       # nested — must still catch
        ".idea/workspace.xml",
        ".DS_Store",
        "src/.DS_Store",                        # basename anywhere
        "buildspec.yml",
        "appspec.yml",
    ]:
        assert sa.is_sensitive_deploy_path(p), f"{p} should be sensitive"


def test_normal_code_files_not_sensitive():
    for p in [
        "MAS.Services/Services/APIService.cs",
        "src/app/main.ts",
        ".github/CODEOWNERS",          # .github alone is fine (not /workflows)
        ".github/ISSUE_TEMPLATE.md",
        "Dockerfile",                  # app Dockerfiles are legitimate
        "package.json",
        "README.md",
        "workflows/build.md",          # 'workflows' not under .github
    ]:
        assert not sa.is_sensitive_deploy_path(p), f"{p} should NOT be sensitive"


def test_sensitive_deploy_in_returns_the_subset():
    paths = [
        "src/app/fix.ts",
        ".github/workflows/deploy-ebs.yml",
        ".ebextensions/alb.config",
        ".DS_Store",
    ]
    stripped = sa.sensitive_deploy_in(paths)
    assert set(stripped) == {
        ".github/workflows/deploy-ebs.yml", ".ebextensions/alb.config", ".DS_Store",
    }
    assert "src/app/fix.ts" not in stripped


def test_secret_denylist_still_independent():
    # The always-on secret filter is unchanged and orthogonal.
    assert sa.is_denied_path(".env")
    assert sa.denied_in([".env", "src/app.ts"]) == [".env"]
    # A deploy path is NOT a "secret" — it's only caught by the deploy guard.
    assert not sa.is_denied_path(".github/workflows/deploy-ebs.yml")
