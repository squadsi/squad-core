"""cost/attribution.py — resolve WHO a cost row belongs to, at record time.

2026-10-26 cost-attribution fix. Ops v2 showed 29% of the month's cost with
no tenant and 98% with no project. Every costs row now resolves, in order:

  1. explicit charge() kwargs
  2. the billing context (cost.context — set at entry points, carried across
     asyncio tasks, threads and durable jobs)
  3. deterministic joins on OUR OWN tables, never a guess:
        session_id  → v2_sessions.tenant_id
        spec_id     → specs.tenant_id, specs.initiative_id
                      (else epic_specs → epics.initiative_id)
        initiative  → initiatives.tenant_id
        project_id  → projects.tenant_id
  4. the context's platform category → platform_tenant_id() + metadata.platform
  5. otherwise the row is UNATTRIBUTED: it is still written (a cost is never
     lost), tagged metadata.unattributed=true + metadata.src=<module.function>
     of the caller, and counted — Ops v2 alerts when the 24h share > 5%.
     Under SQ_COST_ATTR_STRICT=1 (CI guard tests) it raises instead.

Lookups are cached per process (ids never change owner). Never reads or logs
content — only ids.
"""
from __future__ import annotations

import os
import sys
import threading
import time
from typing import Any, Optional

from cost import context as _cc

_TTL_S = 600.0
_NEG_TTL_S = 60.0
_MAX = 8192
_cache: dict[tuple[str, str], tuple[float, Optional[dict]]] = {}
_lock = threading.Lock()

# Process-local counters (tests + debug).
COUNTERS = {"attributed": 0, "derived": 0, "platform": 0, "unattributed": 0}

# Frames skipped when naming the caller of an unattributed row (plumbing).
_SKIP_PREFIXES = ("cost.", "litellm", "v2.brain", "claude_runner", "v2.api_client",
                  "concurrent.", "threading", "asyncio", "functools", "contextlib",
                  "openai", "httpx", "anyio", "sentry_sdk")
# Pure-plumbing frames: never a useful name even as a fallback.
_GENERIC_PREFIXES = ("cost.", "concurrent.", "threading", "asyncio", "functools", "contextlib", "sentry_sdk",
                     "litellm", "openai", "httpx", "anyio")


class UnattributedCost(RuntimeError):
    """Strict mode (CI guard): a cost with no tenant and no platform category."""


def strict() -> bool:
    return os.getenv("SQ_COST_ATTR_STRICT", "").strip().lower() in {"1", "true", "on", "yes"}


def _cache_get(kind: str, key: str):
    with _lock:
        hit = _cache.get((kind, key))
    if hit is None or time.monotonic() > hit[0]:
        return False, None
    return True, hit[1]


def _cache_put(kind: str, key: str, val: Optional[dict]) -> None:
    with _lock:
        if len(_cache) >= _MAX:
            _cache.clear()
        _cache[(kind, key)] = (time.monotonic() + (_TTL_S if val else _NEG_TTL_S), val)


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def _fetch_one(sql: str, args: tuple) -> Optional[dict]:
    import db  # noqa: PLC0415
    with db.get_cursor() as cur:
        cur.execute("SET LOCAL statement_timeout = '2s'")
        cur.execute(sql, args)
        row = cur.fetchone()
    return dict(row) if row else None


_SQL = {
    "spec": ("SELECT s.tenant_id, COALESCE(NULLIF(s.initiative_id, ''), "
             "(SELECT e.initiative_id FROM epic_specs es JOIN epics e ON e.id = es.epic_id "
             "WHERE es.spec_id = s.id AND COALESCE(e.initiative_id, '') <> '' LIMIT 1)) "
             "AS initiative_id FROM specs s WHERE s.id = %s"),
    "session": "SELECT tenant_id FROM v2_sessions WHERE id = %s",
    "initiative": "SELECT tenant_id FROM initiatives WHERE id = %s",
    "project": "SELECT tenant_id FROM projects WHERE id = %s",
}


def lookup(kind: str, key: str) -> Optional[dict]:
    """Cached id → {tenant_id[, initiative_id]} lookup. Never raises."""
    if not key or kind not in _SQL:
        return None
    ok, val = _cache_get(kind, key)
    if ok:
        return val
    try:
        val = _fetch_one(_SQL[kind], (key,))
    except Exception as e:  # noqa: BLE001 — attribution is enrichment
        _log().debug("attribution_lookup_failed", kind=kind, error=type(e).__name__)
        return None   # not cached: a DB blip must not pin a miss
    _cache_put(kind, key, val)
    return val


def caller_src(depth_limit: int = 40) -> str:
    """module.function of the first frame outside the cost/LLM plumbing —
    names the code path of an unattributed row. Never content."""
    try:
        f = sys._getframe(1)
    except ValueError as e:
        _log().debug("caller_src_unavailable", error=str(e)[:60])
        return "?"
    n, fallback = 0, ""
    while f is not None and n < depth_limit:
        mod = f.f_globals.get("__name__", "") or ""
        if mod and not mod.startswith(_SKIP_PREFIXES) and mod != __name__:
            return f"{mod}.{f.f_code.co_name}"[:120]
        if mod and not mod.startswith(_GENERIC_PREFIXES) and mod != __name__:
            fallback = f"{mod}.{f.f_code.co_name}"   # keeps the OUTERMOST LLM entry point
        f = f.f_back
        n += 1
    # An executor thread's stack holds only LLM plumbing: name the outermost
    # LLM entry point (e.g. claude_runner.quick_llm) instead of "?" (opscost 2026-11-12).
    return f"{fallback} (thread)"[:120] if fallback else "?"


def resolve(fields: dict) -> dict:
    """Resolve a charge()'s attribution. 'fields' holds spec_id, session_id,
    todo_id, project_id, tenant_id, stage, initiative_id (any may be None).
    Returns a NEW dict with those keys resolved, plus:
      '_spec_initiative_id' — the spec's project (when the row has none),
      '_meta'               — keys to merge into costs.metadata."""
    out = dict(fields)
    meta: dict[str, Any] = {}
    c = _cc.get()

    # 2. the context fills what the caller left empty
    for k in ("spec_id", "session_id", "todo_id", "project_id", "tenant_id", "stage"):
        if not out.get(k) and getattr(c, k, None):
            out[k] = getattr(c, k)
    if c.source:
        meta["entry"] = str(c.source)[:80]
    for _tk, _tv in (getattr(c, "tags", None) or ()):
        meta[str(_tk)] = _tv
    for k in ("spec_id", "session_id", "todo_id", "project_id", "tenant_id"):
        if out.get(k) == "":
            out[k] = None

    # costs.project_id is an FK to projects — an initiative id goes to its column
    pid = out.get("project_id")
    if pid and str(pid).startswith("ini_"):
        out["initiative_id"] = out.get("initiative_id") or pid
        out["project_id"] = None

    derived = False
    # 3. deterministic joins on our own tables
    if out.get("session_id") and not out.get("tenant_id"):
        r = lookup("session", str(out["session_id"])) or {}
        if r.get("tenant_id"):
            out["tenant_id"], derived = r["tenant_id"], True
    # Only when the tenant is missing: a spec row's PROJECT is already joined at
    # read time (Ops v2 cube / initiatives.costs via specs.initiative_id), so
    # an attributed row costs no extra query on the hot path.
    if out.get("spec_id") and not out.get("tenant_id"):
        r = lookup("spec", str(out["spec_id"])) or {}
        if not out.get("tenant_id") and r.get("tenant_id"):
            out["tenant_id"], derived = r["tenant_id"], True
        if not (out.get("initiative_id") or c.initiative_id) and r.get("initiative_id"):
            out["_spec_initiative_id"] = r["initiative_id"]
    ini = out.get("initiative_id") or c.initiative_id
    if ini and not out.get("tenant_id"):
        r = lookup("initiative", str(ini)) or {}
        if r.get("tenant_id"):
            out["tenant_id"], derived = r["tenant_id"], True
    if out.get("project_id") and not out.get("tenant_id"):
        r = lookup("project", str(out["project_id"])) or {}
        if r.get("tenant_id"):
            out["tenant_id"], derived = r["tenant_id"], True
    if derived:
        COUNTERS["derived"] += 1
        meta["tenant_via"] = "join"

    # 4. the explicit platform bucket
    if not out.get("tenant_id") and c.platform:
        out["tenant_id"] = _cc.platform_tenant_id()
        meta["platform"] = str(c.platform)[:60]
        COUNTERS["platform"] += 1
    elif out.get("tenant_id"):
        COUNTERS["attributed"] += 1

    # 5. genuinely unattributed — still recorded, but named and counted
    if not out.get("tenant_id"):
        COUNTERS["unattributed"] += 1
        src = caller_src()
        meta["unattributed"] = True
        meta["src"] = src
        if strict():
            raise UnattributedCost(f"cost recorded with no tenant/platform context (src={src})")
        _warn_unattributed(src)
    out["_meta"] = meta
    return out


_last_warn: dict[str, float] = {}


def _warn_unattributed(src: str) -> None:
    now = time.monotonic()
    if now - _last_warn.get(src, -1e9) < 600:
        return
    _last_warn[src] = now
    _log().warning("cost_unattributed", src=src)


def _log():
    from observability.logging import get_logger  # noqa: PLC0415
    return get_logger("cost.attribution")
