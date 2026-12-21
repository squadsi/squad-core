"""flags/service.py — feature-flag reader/writer.

Reads cached in Redis (60s TTL). DB is source of truth. Falls back to
in-process cache if Redis is down. NEVER raises — bad-flag reads return
the caller's default.

Cache key shape: `flags:<scope>:<scope_id>:<key>`. Cache TTL 60s.
On `set_flag` / `invalidate`, the cache is cleared for affected keys.

Supports lookups under three scopes, in priority order:
    user > tenant > global

Each call walks scopes from most-specific to least, returning the first
hit. An expired flag is treated as unset.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Literal, Optional

import db

FlagScope = Literal["global", "tenant", "user"]


# ── Redis client (shared with identity/resolver.py pattern) ──────────────
_redis = None
_redis_available: Optional[bool] = None
_CACHE_TTL = 60  # seconds — fast enough for hot paths, slow enough for DB


def _get_redis():
    """Lazy-init Redis client with graceful fallback. Same pattern as
    identity/resolver._get_redis()."""
    global _redis, _redis_available
    if _redis_available is False:
        return None
    if _redis is not None:
        return _redis
    try:
        import redis  # type: ignore
        url = os.getenv("REDIS_URL", "redis://redis:6379/0")
        _redis = redis.from_url(
            url,
            decode_responses=True,
            socket_timeout=1,
            socket_connect_timeout=1,
        )
        _redis.ping()
        _redis_available = True
        return _redis
    except Exception as e:  # noqa: BLE001
        _redis_available = False
        print(f"[flags] Redis unavailable, using in-process cache: {e}", flush=True)
        return None


# ── In-process fallback cache: { (scope, scope_id, key) -> (value_str, expires_at_epoch) }
_local_cache: dict[tuple[str, str, str], tuple[Optional[str], float]] = {}


def _cache_key(scope: str, scope_id: str, key: str) -> str:
    return f"flags:{scope}:{scope_id}:{key}"


def _cache_get(scope: str, scope_id: str, key: str) -> tuple[bool, Optional[str]]:
    """Returns (hit, value). value of None = "tombstone" (no flag at this scope)."""
    r = _get_redis()
    if r is not None:
        try:
            raw = r.get(_cache_key(scope, scope_id, key))
            if raw is None:
                return False, None
            # We use literal "__none__" sentinel for misses so we can
            # cache "no flag at this scope" without re-querying DB.
            if raw == "__none__":
                return True, None
            return True, raw
        except Exception:
            pass

    # In-process fallback
    entry = _local_cache.get((scope, scope_id, key))
    if entry is None:
        return False, None
    val, expires = entry
    if time.time() > expires:
        _local_cache.pop((scope, scope_id, key), None)
        return False, None
    return True, val


def _cache_set(scope: str, scope_id: str, key: str, value: Optional[str]) -> None:
    r = _get_redis()
    payload = value if value is not None else "__none__"
    if r is not None:
        try:
            r.setex(_cache_key(scope, scope_id, key), _CACHE_TTL, payload)
            return
        except Exception:
            pass
    _local_cache[(scope, scope_id, key)] = (value, time.time() + _CACHE_TTL)


def _cache_clear(key: str, scope: Optional[str] = None, scope_id: Optional[str] = None) -> None:
    """Best-effort cache clear. If scope is given, clears only that scope;
    otherwise clears all known scopes for the key."""
    r = _get_redis()
    if r is not None:
        try:
            if scope and scope_id is not None:
                r.delete(_cache_key(scope, scope_id, key))
            else:
                # Pattern delete — small key space, safe.
                for pattern_scope in ("global", "tenant", "user"):
                    for k in r.scan_iter(match=f"flags:{pattern_scope}:*:{key}", count=1000):
                        r.delete(k)
        except Exception:
            pass
    # Local fallback: drop all matches by key
    for ck in [k for k in _local_cache.keys() if k[2] == key]:
        if scope is None or (ck[0] == scope and (scope_id is None or ck[1] == scope_id)):
            _local_cache.pop(ck, None)


# ── DB layer ─────────────────────────────────────────────────────────────

def _db_get(scope: str, scope_id: str, key: str) -> Optional[str]:
    """Read raw value at a specific scope. None if not set or expired."""
    try:
        with db.get_cursor() as cur:
            cur.execute(
                """
                SELECT value FROM feature_flags
                 WHERE key = %s AND scope = %s AND scope_id = %s
                   AND (expires_at IS NULL OR expires_at > now())
                 LIMIT 1
                """,
                (key, scope, scope_id),
            )
            row = cur.fetchone()
            return row["value"] if row else None
    except Exception as e:  # noqa: BLE001
        print(f"[flags] DB read failed for {scope}:{scope_id}:{key}: {e}", flush=True)
        return None


def _resolve(key: str, *, tenant_id: Optional[str], user_id: Optional[str]) -> Optional[str]:
    """Walk scopes most-specific → least, return first hit. None if no flag set."""
    # 1. user
    if user_id:
        hit, val = _cache_get("user", user_id, key)
        if not hit:
            val = _db_get("user", user_id, key)
            _cache_set("user", user_id, key, val)
        if val is not None:
            return val

    # 2. tenant
    if tenant_id:
        hit, val = _cache_get("tenant", tenant_id, key)
        if not hit:
            val = _db_get("tenant", tenant_id, key)
            _cache_set("tenant", tenant_id, key, val)
        if val is not None:
            return val

    # 3. global
    hit, val = _cache_get("global", "", key)
    if not hit:
        val = _db_get("global", "", key)
        _cache_set("global", "", key, val)
    return val


# ── Public API ───────────────────────────────────────────────────────────

def is_on(
    key: str,
    *,
    tenant_id: Optional[str] = None,
    user_id: Optional[str] = None,
    default: bool = False,
) -> bool:
    """Boolean check. Returns the flag's value if set, else `default`.

    Truthy values: 'true', '1', 'yes', 'on' (case-insensitive).
    Falsy values: 'false', '0', 'no', 'off'.
    Anything else falls back to default — guards against misconfigured flags.
    """
    raw = _resolve(key, tenant_id=tenant_id, user_id=user_id)
    if raw is None:
        return default
    norm = raw.strip().lower()
    if norm in ("true", "1", "yes", "on"):
        return True
    if norm in ("false", "0", "no", "off"):
        return False
    return default


def get(
    key: str,
    *,
    tenant_id: Optional[str] = None,
    user_id: Optional[str] = None,
    default: Any = None,
    parse_json: bool = False,
) -> Any:
    """Read a string flag (or JSON if parse_json=True). Returns `default` on miss
    or parse failure."""
    raw = _resolve(key, tenant_id=tenant_id, user_id=user_id)
    if raw is None:
        return default
    if parse_json:
        try:
            return json.loads(raw)
        except Exception:
            return default
    return raw


def env_or_flag(name: str, default: str, *, tenant_id: Optional[str] = None) -> str:
    """Rollback switch for a default-ON feature (owner rule 2026-11-09: every
    feature flag defaults ON; the flag exists only to turn it back off).

    Resolution: env `name` when set non-empty > feature_flags row with key
    `name` (user/tenant > global, cached 60s — no restart needed) > `default`.
    Returns the lower-cased value. Never raises.
    """
    raw = (os.getenv(name) or "").strip()
    if raw:
        return raw.lower()
    try:
        val = get(name, tenant_id=tenant_id, default=None)
    except Exception as e:  # noqa: BLE001 — a flag read must never break the caller
        from observability.logging import get_logger  # noqa: PLC0415 — lazy: no import cycle
        get_logger("flags").debug("env_or_flag_read_failed", flag=name, error=type(e).__name__)
        val = None
    val = str(val).strip().lower() if val is not None else ""
    return val or default


def set_flag(
    key: str,
    *,
    value: Any,
    scope: FlagScope = "global",
    scope_id: str = "",
    ttl_seconds: Optional[int] = None,
) -> None:
    """Upsert a flag. Booleans/dicts/lists are JSON-serialized.

    `ttl_seconds` schedules automatic expiry — useful for canary windows.
    Setting `value=None` deletes the flag at the given scope.
    """
    if value is None:
        try:
            with db.get_cursor() as cur:
                cur.execute(
                    "DELETE FROM feature_flags WHERE key=%s AND scope=%s AND scope_id=%s",
                    (key, scope, scope_id),
                )
        except Exception as e:  # noqa: BLE001
            print(f"[flags] DELETE failed for {scope}:{scope_id}:{key}: {e}", flush=True)
        _cache_clear(key, scope=scope, scope_id=scope_id)
        return

    # Normalize to string
    if isinstance(value, bool):
        value_str = "true" if value else "false"
    elif isinstance(value, (dict, list)):
        value_str = json.dumps(value)
    else:
        value_str = str(value)

    # Bind ttl as a real interval value to avoid string-concat parsing
    # quirks with psycopg2 (`(%s || ' seconds')::interval` was unreliable).
    if ttl_seconds:
        expires_clause = "now() + make_interval(secs => %s)"
        params: list[Any] = [key, scope, scope_id, value_str, int(ttl_seconds)]
    else:
        expires_clause = "NULL"
        params = [key, scope, scope_id, value_str]

    sql = f"""
        INSERT INTO feature_flags (key, scope, scope_id, value, expires_at)
        VALUES (%s, %s, %s, %s, {expires_clause})
        ON CONFLICT (key, scope, scope_id) DO UPDATE
           SET value = EXCLUDED.value,
               expires_at = EXCLUDED.expires_at,
               updated_at = now()
    """

    try:
        with db.get_cursor() as cur:
            cur.execute(sql, params)
    except Exception as e:  # noqa: BLE001
        print(f"[flags] set failed for {scope}:{scope_id}:{key}: {e}", flush=True)

    _cache_clear(key, scope=scope, scope_id=scope_id)


def invalidate(key: str, *, scope: Optional[FlagScope] = None, scope_id: Optional[str] = None) -> None:
    """Force a cache-clear for a flag. Call after admin-panel writes that
    bypass set_flag (e.g. direct SQL)."""
    _cache_clear(key, scope=scope, scope_id=scope_id)


def list_active(scope: Optional[FlagScope] = None) -> list[dict[str, Any]]:
    """Admin helper: return all currently-active flags, optionally filtered by scope."""
    try:
        with db.get_cursor() as cur:
            if scope:
                cur.execute(
                    """SELECT key, value, scope, scope_id, expires_at, updated_at
                       FROM feature_flags
                       WHERE scope=%s AND (expires_at IS NULL OR expires_at > now())
                       ORDER BY key, scope, scope_id""",
                    (scope,),
                )
            else:
                cur.execute(
                    """SELECT key, value, scope, scope_id, expires_at, updated_at
                       FROM feature_flags
                       WHERE expires_at IS NULL OR expires_at > now()
                       ORDER BY key, scope, scope_id"""
                )
            return [dict(r) for r in cur.fetchall()]
    except Exception:
        return []
