"""
v2/feature_flags.py — Feature toggles for new behaviors.

All new features default to OFF (old behavior). Enable via:
  - Tenant settings in DB: UPDATE tenants SET settings = jsonb_set(settings, '{features}', '{"clarification": true}')
  - Admin panel: Ops page → Feature Flags
  - Env var override: SQUADCODE_FEATURES=clarification,scope_detection,echo_back

Each feature wraps existing code — the original function is NEVER modified.
Flip the flag OFF → instant rollback to old behavior.
"""

import os
import time

# Env var override: comma-separated feature names
_ENV_FEATURES = set(
    f.strip().lower()
    for f in os.getenv("SQUADCODE_FEATURES", "").split(",")
    if f.strip()
)

# All available features with descriptions
FEATURES = {
    "clarification": "Mid-analysis clarification — agent asks user when confused instead of burning rounds",
    "scope_detection": "Auto scope detection — suggest !task when !bug analysis reveals large scope",
    "echo_back": "Echo-back on revision — summarize what user corrected before re-analyzing",
    "revision_counter": "Revision counter — after 3 failed revisions, offer alternatives",
    "analysis_checkpoint": "Analysis checkpointing — save progress every 5 rounds for resume on crash",
    "original_language_feedback": "Preserve original language in feedback — include both Arabic and English",
    "two_phase_analysis": "Two-phase analysis — investigate with tools, then synthesize without tools (guarantees output)",
    # Scope-override fix (2026-06-24). Phase 1 detection + the migrated audit
    # toggle. Both default OFF; scope_contract is enabled per-tenant once the
    # downstream phases (scope-aware affects→role, ask-don't-override) land.
    "scope_contract": "Explicit-scope detection at intake — lock to the projects the user actually asked for; ask instead of silently fanning out",
    "cross_project_audit": "Cross-project audit — add-only safety net that pulls in genuinely-needed projects (the over-inclusion path; re-enable only once scope-aware)",
    # TypeSafe 'Jev' System-One decision model (2026-09-19). SHADOW ONLY: when on
    # (and TYPESAFE_API_KEY is set) the pipeline also asks Jev the same judgement
    # a classifier just made and LOGS agreement (JEV_SHADOW lines) — it decides
    # nothing. Measures Jev vs the live classifier before we ever let it act.
    "jev_shadow": "Jev shadow — log Jev's calibrated verdict next to a live classifier's (empty_completion) for agreement measurement; decides nothing",
    # ENFORCE (2026-09-20): promote Jev from shadow to DECIDING. Confidence-gated
    # (JEV_CONF_MIN, default 0.85) and fail-open, so on low confidence / any error
    # the live classifier stands. Every seam decides in the SAFE direction — adds
    # a read-first recovery, refuses a disguised no-op, fires the infra-takeover
    # approval gate, triggers a bounded repair, or corrects the failure ledger —
    # it never suppresses a live safeguard. Requires TYPESAFE_API_KEY.
    "jev_enforce": "Jev enforce — Jev's calibrated verdict DECIDES (confidence-gated, fail-open) at the read-first / no-diff / scope-intent / exec-result / empty-completion seams",
}

# Legacy bare env vars that pre-date this registry. Honored for backward
# compatibility so an existing prod override (e.g. the SQ_CROSS_PROJECT_AUDIT
# stop-gap) keeps working after the flag is migrated into the registry and the
# call site switches to is_enabled(). An explicit legacy value — true OR false —
# wins over everything, so `SQ_CROSS_PROJECT_AUDIT=false` reliably disables the
# audit even if a tenant/SQUADCODE_FEATURES tried to turn it on.
_LEGACY_ENV_ALIASES = {
    "cross_project_audit": "SQ_CROSS_PROJECT_AUDIT",
}

_TRUTHY = {"1", "true", "yes", "on"}


def _legacy_env_value(feature: str):
    """Return True/False if a legacy bare env var explicitly sets this feature,
    else None (not set → defer to the normal registry priority)."""
    var = _LEGACY_ENV_ALIASES.get(feature)
    if not var:
        return None
    raw = os.getenv(var)
    if raw is None or not raw.strip():
        return None
    return raw.strip().lower() in _TRUTHY


def is_enabled(feature: str, tenant_id: str = "") -> bool:
    """
    Check if a feature is enabled.

    Priority: legacy bare env var (explicit on/off) > SQUADCODE_FEATURES env
    list > tenant DB setting > default (OFF)
    """
    # Legacy bare-env override — an explicit true/false wins both ways so a
    # prod stop-gap can force a feature OFF regardless of other sources.
    legacy = _legacy_env_value(feature)
    if legacy is not None:
        return legacy

    # Env var override — always wins
    if feature in _ENV_FEATURES:
        return True

    # Tenant-specific setting
    if tenant_id:
        return _get_tenant_feature(tenant_id, feature)

    return False


# (tenant, feature) -> (monotonic_at, value). Was @lru_cache with NO expiry
# (cache audit 2026-10-27): a toggle never applied until every process
# restarted, and a DB error pinned False for the life of the process.
_TF_CACHE: dict[tuple[str, str], tuple[float, bool]] = {}
_TF_TTL_S = 60.0
_TF_MAX = 4096


def _get_tenant_feature(tenant_id: str, feature: str) -> bool:
    """Check tenant's feature flags from DB. Cached for 60 s per process;
    a failed read is never cached (last good value, else False)."""
    k = (tenant_id, feature)
    now = time.monotonic()
    hit = _TF_CACHE.get(k)
    if hit and now - hit[0] < _TF_TTL_S:
        return hit[1]
    try:
        import db as _db
        with _db.get_cursor() as cur:
            cur.execute(
                "SELECT settings FROM tenants WHERE id = %s LIMIT 1",
                (tenant_id,),
            )
            row = cur.fetchone()
        val = False
        if row:
            settings = row.get("settings") or {}
            features = settings.get("features") or {}
            val = bool(features.get(feature, False))
    except Exception:
        return hit[1] if hit else False
    if len(_TF_CACHE) >= _TF_MAX:
        _TF_CACHE.clear()
    _TF_CACHE[k] = (now, val)
    return val


def clear_cache():
    """Clear the tenant feature cache (call after settings change)."""
    _TF_CACHE.clear()


def get_all_features(tenant_id: str = "") -> dict:
    """Return all features with their enabled status."""
    return {
        name: {
            "enabled": is_enabled(name, tenant_id),
            "description": desc,
        }
        for name, desc in FEATURES.items()
    }
