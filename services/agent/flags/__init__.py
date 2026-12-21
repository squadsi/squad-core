"""flags — feature-flag service.

Postgres is the source of truth (`feature_flags` table). Redis is the hot
cache (60s TTL); falls back to in-process dict if Redis is unavailable.

Resolution order (most specific wins):
    user-scoped → tenant-scoped → global → default

Boolean reads via `is_on(key, tenant_id=, user_id=)` returning bool.
String/json reads via `get(key, ..., default=)` for non-boolean flags
(model overrides, threshold tuning, etc).

Admins write via `set_flag(...)`.

Designed to be near-zero-cost: a hot path that hits a Redis cached value
is ~0.2ms; even Postgres miss is ~5ms.
"""
from flags.service import (  # noqa: F401
    FlagScope,
    env_or_flag,
    get,
    invalidate,
    is_on,
    list_active,
    set_flag,
)
