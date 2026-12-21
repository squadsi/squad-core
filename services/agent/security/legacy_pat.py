"""security/legacy_pat.py — retire the legacy raw GitHub PAT in tenant JSON.

ONBOARDING-CAPABILITY-LEVELS.md L0 #4: the legacy onboarding "github" step
stored a raw PAT in tenants.github_token (api/auth.py), later reused for
indexing. Writers (onboarding step, POST /api/settings/github-token, the
GitHub user-OAuth callback) no longer store new ones; the GitHub App
(installation tokens, short-lived, repo-scoped) is the only supported path.
The READ path (identity.github_token._get_tenant_pat, api.github_app
.get_token_for_tenant) stays for back-compat and logs a deprecation warning.

(default "off"). "on" re-enables writes
(incident escape hatch for a tenant that cannot install the App).
"""
from __future__ import annotations

from fastapi import HTTPException

from observability.logging import get_logger

_log = get_logger("security.legacy_pat")
_warned: set[str] = set()

MESSAGE = ("Personal access tokens are deprecated. Install the Squad GitHub App "
           "on your GitHub account or organisation instead.")


def accept_new_tenant_pat(tenant_id: str, token: str | None, *, source: str) -> bool:
    """True if a new tenant PAT may be stored. Never logs the token."""
    if not token:
        return False
    _log.warning("legacy_pat.write_refused", tenant=(tenant_id or "")[:24], source=source)
    return False


def refuse_new_tenant_pat_http(source: str) -> None:
    _log.warning("legacy_pat.write_refused", source=source)
    raise HTTPException(status_code=410, detail=MESSAGE)


def note_legacy_pat_read(tenant_id: str) -> None:
    if tenant_id not in _warned:
        _warned.add(tenant_id)
        _log.warning("legacy_pat.deprecated_read", tenant=(tenant_id or "")[:24])
