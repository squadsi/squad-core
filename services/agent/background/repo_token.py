"""background/repo_token.py — tenant-scoped GitHub token for repo jobs.

S1/L1 (ONBOARDING-CAPABILITY-LEVELS.md "Token fallback can cross tenants"):
background/jobs.py used to fall back to the platform get_github_token() when a
tenant's App token failed. Resolution is now strictly tenant-scoped:

  1. the tenant's GitHub App installation token (matching the repo owner);
  2. the tenant's own PAT, only if one is explicitly configured
     (legacy tenants.github_token; deprecated, see api/auth.py);
  3. nothing → raise RepoAccessError with an honest, actionable message
     (required=True) or return None (required=False: caller indexes public
     repos unauthenticated and private ones fail per repo).

The platform credential (GITHUB_TOKEN env / operator PAT) is never used for a
tenant's repo.
"""
from __future__ import annotations

from observability.logging import get_logger

_log = get_logger("background.repo_token")


class RepoAccessError(ValueError):
    """No tenant-scoped GitHub credential can reach the repo."""


async def resolve_tenant_repo_token(tenant_id: str, full_repo: str = "", *,
                                    required: bool = True) -> str | None:
    if not tenant_id:
        raise RepoAccessError("repo job without a tenant — refusing to resolve a GitHub token")
    token = None
    try:
        from api.github_app import get_token_for_tenant
        # get_token_for_tenant = this tenant's installations, then this
        # tenant's own PAT (if configured). Tenant-scoped by construction.
        token = await get_token_for_tenant(tenant_id, repo_full_name=full_repo or None)
    except Exception as e:
        _log.warning("repo_token.app_token_failed", tenant=tenant_id[:24], repo=full_repo[:80],
                     error=f"{type(e).__name__}: {str(e)[:160]}")
    if not token:
        from identity.github_token import _get_tenant_pat
        token = _get_tenant_pat(tenant_id) or None
        if token:
            _log.warning("repo_token.legacy_pat_used", tenant=tenant_id[:24])
    if token:
        return token
    if required:
        raise RepoAccessError(
            f"No GitHub access for {full_repo or 'this workspace'}: the Squad GitHub App is not "
            f"installed on the repo owner's account (or its token could not be minted), and no "
            f"tenant token is configured. Install the GitHub App on that account and retry."
        )
    _log.warning("repo_token.none", tenant=tenant_id[:24], repo=full_repo[:80])
    return None
