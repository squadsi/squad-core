"""api/ops_v2/_common.py — shared helpers for the Ops v2 endpoints.

Every Ops v2 route is super-admin only (router-level Depends(verify_super_admin),
see api/ops_v2/__init__.py). Reads run in short transactions with a statement
timeout so an operator page can never stall the primary; each section of an
aggregate payload fails on its own (`{"error": ...}`) instead of blanking the
whole page — the UI renders an explicit error state, never zeros.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

READ_TIMEOUT_MS = 5000
_MICROS = "COALESCE(amount_micros, COALESCE(amount_cents, 0)::bigint * 10000)"
MICROS_SQL = _MICROS


def _db():
    import db  # noqa: PLC0415 — late import: tests monkeypatch db
    return db


def rows(sql: str, params: Any = (), timeout_ms: int = READ_TIMEOUT_MS) -> list[dict]:
    """Read-only SELECT under a statement timeout → list of plain dicts."""
    with _db().get_cursor() as cur:
        cur.execute(f"SET LOCAL statement_timeout = '{int(timeout_ms)}ms'")
        cur.execute(sql, params or ())
        return [dict(r) for r in (cur.fetchall() or [])]


def one(sql: str, params: Any = (), timeout_ms: int = READ_TIMEOUT_MS) -> Optional[dict]:
    r = rows(sql, params, timeout_ms)
    return r[0] if r else None


def write(sql: str, params: Any = ()) -> list[dict]:
    """A short write (operator action) under lock/statement timeouts. Returns
    RETURNING rows ([] when none)."""
    with _db().get_cursor() as cur:
        cur.execute("SET LOCAL lock_timeout = '2s'")
        cur.execute("SET LOCAL statement_timeout = '5s'")
        cur.execute(sql, params or ())
        if cur.description is None:  # no RETURNING
            return []
        return [dict(r) for r in (cur.fetchall() or [])]


def jsonable(v: Any) -> Any:
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, dict):
        return {k: jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [jsonable(x) for x in v]
    return v


def section(name: str, fn: Callable[[], Any]) -> Any:
    """Run one part of an aggregate payload; on failure return an error marker
    (logged with the section name, never the data)."""
    try:
        return jsonable(fn())
    except Exception as e:  # noqa: BLE001 — one failing card must not blank the page
        log.warning("ops_v2.section_failed", section=name, error=type(e).__name__,
                    detail=str(e)[:200])
        return {"error": f"{type(e).__name__}: {str(e)[:160]}"}


def usd(micros: Any) -> float:
    return round(int(micros or 0) / 1_000_000, 4)


# ── time ranges ─────────────────────────────────────────────────────────────

RANGES = ("24h", "7d", "30d", "mtd")


def parse_range(rng: Optional[str], now: Optional[datetime] = None) -> tuple[str, datetime, datetime]:
    """'24h' | '7d' | '30d' | 'mtd' (default) → (key, start, end), UTC."""
    now = now or datetime.now(timezone.utc)
    key = (rng or "mtd").strip().lower()
    if key not in RANGES:
        key = "mtd"
    if key == "24h":
        start = now - timedelta(hours=24)
    elif key == "7d":
        start = now - timedelta(days=7)
    elif key == "30d":
        start = now - timedelta(days=30)
    else:
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return key, start, now


def range_days(start: datetime, end: datetime) -> float:
    return max((end - start).total_seconds() / 86400.0, 1 / 24)


# ── tiny TTL cache (per process) ────────────────────────────────────────────

_CACHE: dict[str, tuple[float, Any]] = {}
_LOCK = threading.Lock()


def cached(key: str, ttl_s: float, fn: Callable[[], Any]) -> Any:
    now = time.monotonic()
    with _LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] < ttl_s:
            return hit[1]
    val = fn()
    with _LOCK:
        _CACHE[key] = (now, val)
        if len(_CACHE) > 256:
            for k in sorted(_CACHE, key=lambda k: _CACHE[k][0])[:64]:
                _CACHE.pop(k, None)
    return val


def clear_cache() -> None:
    with _LOCK:
        _CACHE.clear()


# ── privacy helpers ─────────────────────────────────────────────────────────

def mask_phone(phone: Optional[str]) -> str:
    """'+966512345342' → '+9665•••••342'. Short / empty values are fully masked."""
    p = (phone or "").strip()
    if len(p) <= 4:
        return "•" * len(p)
    head = p[:5] if p.startswith("+") else p[:4]
    return head + "•" * max(len(p) - len(head) - 3, 3) + p[-3:]


# ── audit ───────────────────────────────────────────────────────────────────

def operator(request) -> str:
    """Email of the super-admin session, else 'admin_token' (break-glass / CLI)."""
    try:
        tok = request.cookies.get("session") if request is not None else None
        if tok:
            from api.auth import get_session  # noqa: PLC0415
            s = get_session(tok)
            if s:
                return str(s.get("email") or s.get("user_id") or "admin")
    except Exception as e:  # noqa: BLE001
        log.debug("ops_v2.operator_lookup_failed", error=type(e).__name__)
    try:
        from security.admin_credentials import service_actor  # noqa: PLC0415
        svc = service_actor(request) if request is not None else None
        if svc:
            return svc
    except Exception as e:  # noqa: BLE001
        log.debug("ops_v2.service_actor_failed", error=type(e).__name__)
    return "admin_token"


def audit(actor: str, action: str, target: str, details: dict, tenant_id: str = "") -> Optional[int]:
    """audit_log row for an Ops v2 action (same columns as the lifecycle
    actions). Returns the row id, or None when the write failed — the caller
    refuses the action rather than act unaudited."""
    # Prod audit_log columns (verified by api/admin_specs_lifecycle._audit):
    # actor, action, target, details, channel, timestamp — tenant goes in details.
    body = dict(details or {})
    if tenant_id:
        body["tenant_id"] = tenant_id
    body["surface"] = "ops_v2"
    try:
        r = write(
            "INSERT INTO audit_log (actor, action, target, details, channel, timestamp) "
            "VALUES (%s, %s, %s, %s::jsonb, 'ops', NOW()) RETURNING id",
            (actor[:200], action[:100], target[:200], json.dumps(jsonable(body))),
        )
        return int(r[0]["id"]) if r else None
    except Exception as e:  # noqa: BLE001
        log.warning("ops_v2.audit_failed", action=action, error=type(e).__name__)
        return None


def audit_failed(audit_id: Optional[int], error: str) -> None:
    """Mark an action's audit row failed (the action did not take effect)."""
    if not audit_id:
        return
    try:
        write("UPDATE audit_log SET status = 'failed', details = details || jsonb_build_object('error', %s::text) "
              "WHERE id = %s", (error[:200], int(audit_id)))
    except Exception as e:  # noqa: BLE001
        log.warning("ops_v2.audit_mark_failed", error=type(e).__name__)
