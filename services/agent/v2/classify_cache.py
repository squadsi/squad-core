"""
v2/classify_cache.py — Idempotency cache for brain classifications.

The same inbound text, sent twice within a short window, must return
the SAME classification decision. Without this cache, every call to
`brain.decide()` fires a fresh LLM round — and stochastic LLMs drift,
so users saw the same Arabic task classified as `new_task`, `feature`,
`approve`, and `unknown` across a handful of sends (2026-04-18
incident).

The cache is keyed on:
  * phone (canonical)
  * text (normalised — whitespace collapsed, leading/trailing stripped)
  * active session id at call time (so clarifications on an
    open session don't collide with a fresh send of the same
    words after the session closes)
  * time bucket (currently 5 min — configurable)

Storage: Redis if REDIS_URL is set; otherwise an in-process dict with
manual TTL. Multi-worker deploys always want Redis — an in-process
cache gives each worker a different view.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from typing import Any, Optional

# Bucket size in seconds. A cache hit only counts if the NEW request
# lands in the same bucket as the cached one, so two requests 4 min
# apart hit the cache, but two requests 6 min apart don't (they'd span
# bucket boundaries). This keeps the cache "recent-only" without a
# sliding TTL implementation.
_DEFAULT_BUCKET_SECONDS = int(os.getenv("CLASSIFY_CACHE_BUCKET_SECONDS", "300"))
_TTL_SECONDS = _DEFAULT_BUCKET_SECONDS * 2  # generous TTL; bucket gate is the real filter
_REDIS_URL = os.getenv("REDIS_URL", "")

# In-process fallback — only used when Redis is unavailable. Bounded so
# it can't grow unbounded on a busy single-worker deploy.
_INPROC_MAX = 2048
_inproc: dict[str, tuple[float, str]] = {}

# Cache version. Bump when the decision schema changes so stale entries
# from a previous version don't leak into new readers.
_CACHE_VERSION = "v3"  # v3 (2026-10-27): key carries tenant + project context


def _normalise(text: str) -> str:
    """Collapse whitespace and strip zero-width / control chars so
    cosmetic differences don't break cache hits. Slack often adds
    trailing whitespace or wraps the emoji with a variation selector."""
    if not text:
        return ""
    out = " ".join(text.split())
    # Drop common zero-width and variation selectors.
    out = out.replace("\u200c", "").replace("\u200d", "").replace("\ufe0f", "")
    return out.strip()


def _hash_key(phone: str, text: str, session_id: str, tenant_id: str = "", ctx: str = "") -> str:
    """Fingerprint that locates the cached entry. Short, collision-safe.
    tenant_id + ctx (the caller's project set / role) are part of the key: a
    phone in two tenants, or whose projects changed inside the bucket, must not
    get another context's decision (project_ids, reply_text) — cache audit
    2026-10-27."""
    body = f"{tenant_id}|{phone}|{session_id}|{ctx}|{_normalise(text)}"
    h = hashlib.sha1(body.encode("utf-8", errors="replace")).hexdigest()[:20]
    return h


def context(projects: Optional[list] = None, user_role: str = "") -> str:
    """Key context for brain.decide: the caller's project ids + role (no content)."""
    ids = sorted(str((p or {}).get("id") or "") for p in (projects or []) if isinstance(p, dict))
    return ",".join(ids) + "|" + (user_role or "")


def _current_bucket(now_ts: Optional[float] = None,
                    bucket_seconds: Optional[int] = None) -> int:
    """Return the integer bucket id for the current time."""
    now_ts = now_ts if now_ts is not None else time.time()
    bucket_seconds = bucket_seconds or _DEFAULT_BUCKET_SECONDS
    return int(now_ts // bucket_seconds)


# ── Redis-backed primary, in-proc fallback ───────────────────────────

def _redis_client():
    """Return an `Redis` client if REDIS_URL is configured, else None.
    Imported lazily so modules importing this don't pay the redis
    import cost when REDIS_URL is unset (tests, scripts)."""
    if not _REDIS_URL:
        return None
    try:
        import redis
    except Exception:
        return None
    try:
        return redis.Redis.from_url(_REDIS_URL, socket_timeout=1.5,
                                    decode_responses=True)
    except Exception as e:
        print(f"[classify_cache] redis connect failed: {e}", flush=True)
        return None


def _redis_get(key: str) -> Optional[str]:
    r = _redis_client()
    if r is None:
        return None
    try:
        return r.get(key)
    except Exception as e:
        print(f"[classify_cache] redis get failed: {e}", flush=True)
        return None


def _redis_set(key: str, value: str) -> None:
    r = _redis_client()
    if r is None:
        return
    try:
        r.set(key, value, ex=_TTL_SECONDS)
    except Exception as e:
        print(f"[classify_cache] redis set failed: {e}", flush=True)


def _inproc_get(key: str) -> Optional[str]:
    entry = _inproc.get(key)
    if entry is None:
        return None
    expires_at, value = entry
    if time.time() > expires_at:
        _inproc.pop(key, None)
        return None
    return value


def _inproc_set(key: str, value: str) -> None:
    if len(_inproc) >= _INPROC_MAX:
        # Simple FIFO eviction — drop the oldest 10% in one pass so
        # we don't thrash on every insert past the cap.
        drop = max(1, _INPROC_MAX // 10)
        for k in list(_inproc.keys())[:drop]:
            _inproc.pop(k, None)
    _inproc[key] = (time.time() + _TTL_SECONDS, value)


# ── Public API ───────────────────────────────────────────────────────

def get(phone: str, text: str, session_id: str = "",
        bucket_seconds: Optional[int] = None, *, tenant_id: str = "", ctx: str = "") -> Optional[dict]:
    """Return a cached classification dict if one exists in the current
    bucket, else None. Cache hits are logged at stdout so it's easy to
    spot from the agent logs."""
    if not phone or not text:
        return None
    bucket = _current_bucket(bucket_seconds=bucket_seconds)
    key = f"classify:{_CACHE_VERSION}:{bucket}:{_hash_key(phone, text, session_id, tenant_id, ctx)}"

    raw = _redis_get(key)
    if raw is None:
        raw = _inproc_get(key)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except Exception:
        return None
    print(
        f"[classify_cache] HIT phone={phone[-6:] if phone else '?'} "
        f"bucket={bucket} scope={data.get('scope_class')} routing={data.get('routing_class')}",
        flush=True,
    )
    return data


def put(phone: str, text: str, decision: dict, session_id: str = "",
        bucket_seconds: Optional[int] = None, *, tenant_id: str = "", ctx: str = "") -> None:
    """Store a classification for the current bucket. `decision` should
    be the dict form of the brain/classifier result; the caller is
    responsible for shape — we just serialize and stash."""
    if not phone or not text or not isinstance(decision, dict):
        return
    bucket = _current_bucket(bucket_seconds=bucket_seconds)
    key = f"classify:{_CACHE_VERSION}:{bucket}:{_hash_key(phone, text, session_id, tenant_id, ctx)}"
    try:
        raw = json.dumps(decision, ensure_ascii=False, default=str)
    except Exception as e:
        print(f"[classify_cache] serialise failed: {e}", flush=True)
        return
    _redis_set(key, raw)
    _inproc_set(key, raw)


def invalidate(phone: str, text: str, session_id: str = "",
               bucket_seconds: Optional[int] = None, *, tenant_id: str = "", ctx: str = "") -> None:
    """Remove the cached entry. Useful when the user explicitly corrects
    a classification (e.g., `/reroute <project>`) so the next call
    doesn't hand them back the wrong decision."""
    if not phone or not text:
        return
    bucket = _current_bucket(bucket_seconds=bucket_seconds)
    key = f"classify:{_CACHE_VERSION}:{bucket}:{_hash_key(phone, text, session_id, tenant_id, ctx)}"
    r = _redis_client()
    if r is not None:
        try:
            r.delete(key)
        except Exception:
            pass
    _inproc.pop(key, None)


def stats() -> dict[str, Any]:
    """Lightweight debug probe — surfaces whether Redis is hot and how
    big the in-proc fallback is. Safe to wire into /status."""
    return {
        "redis_configured": bool(_REDIS_URL),
        "redis_connected": _redis_client() is not None,
        "inproc_entries": len(_inproc),
        "bucket_seconds": _DEFAULT_BUCKET_SECONDS,
        "ttl_seconds": _TTL_SECONDS,
        "version": _CACHE_VERSION,
    }
