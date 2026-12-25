"""db_rls.py — tenant context + RLS shadow instrumentation (DB-RLS-PLAN §2.4).

Milestone 1 (atlas + lessons). EVERYTHING here is OFF by default; with all
flags off db.get_cursor() behaves as before (no extra SQL).

* Ambient tenant scope: a ContextVar holding a small mutable *box* per
  request/job. tenant_scope(tid) sets it for a block; TenantScopeMiddleware
  installs a fresh box per HTTP request and api.context fills it once the
  tenant is resolved (a box, not a bare value, because FastAPI runs sync deps
  in a thread with a *copied* context — mutating the shared box survives).
  ''/whitespace/None all mean "no tenant"; the DB mirrors that with
  sq_current_tenant() = NULLIF(current_setting('squadcode.tenant_id', true), '').
* rls-tenant-context on → db.get_cursor runs
  SELECT set_config('squadcode.tenant_id', <scope>, true) (= SET LOCAL:
  transaction-scoped, safe with pooled / PgBouncer-transaction connections)
  as the first statement whenever a scope is set. Session-level SET is never
  used.
* db.get_ops_cursor(reason) is the only sanctioned cross-tenant path. Callers
  must be in OPS_ALLOWED_MODULES (enforced by tests/test_db_rls.py). Until a
  separate sq_ops DSN exists it uses the normal pool → behaviour unchanged.
* Shadow logging — default ON since 2026-11-09 (flagship3, owner 11:25: log-only,
  nothing blocks).
  rls_shadow=off (read once a minute, no restart). Env wins, then the row, then ON:
  a RealDictCursor subclass that, for the milestone-1 tables only, logs
  rls.would_block (statement on an RLS table with no tenant set and not via
  the ops cursor → RLS would return 0 rows / reject the write) and
  rls.would_filter (a fetched row whose tenant_id differs from the active
  tenant → RLS would hide it). Read-only: never changes SQL or results.
  Sampled per callsite; rls.shadow_summary every 10 min carries the counters.
"""
from __future__ import annotations

import contextvars
import functools
import inspect
import logging
import os
import re
import sys
import threading
import time
from contextlib import contextmanager
from typing import Optional

from psycopg2.extras import RealDictCursor

# ── tables enforced in milestone 1 ──────────────────────────────────────────
MILESTONE1_TABLES = (
    "project_atlas_links", "project_atlas", "atlas_topics",
    "lesson_events", "lessons",
)
_TABLE_RE = re.compile(
    r"\b(project_atlas_links|project_atlas|atlas_topics|lesson_events|lessons)\b",
    re.IGNORECASE,
)
_SET_TENANT_RE = re.compile(r"set_config\(\s*'squadcode\.tenant_id'", re.IGNORECASE)

# Modules allowed to call db.get_ops_cursor(). Extend deliberately + review.
OPS_ALLOWED_MODULES = frozenset({
    "api.admin",          # super-admin atlas overview / glossary endpoints
    "job_queue.worker",   # cross-tenant crons (tenant enumeration only)
    "tools.data",         # operator data deletion CLI (python -m tools.data delete)
})

_TRUTHY = {"1", "true", "yes", "on"}
_dbg = logging.getLogger("db.rls")  # swallowed best-effort errors → debug (never break a query)


def _norm(tenant_id) -> Optional[str]:
    """'' / whitespace / None → None (no tenant)."""
    if tenant_id is None:
        return None
    t = str(tenant_id).strip()
    return t or None


# ── ambient scope ───────────────────────────────────────────────────────────
class _Box:
    __slots__ = ("tenant_id",)

    def __init__(self, tenant_id=None):
        self.tenant_id = _norm(tenant_id)


_SCOPE: contextvars.ContextVar = contextvars.ContextVar("sq_tenant_scope", default=None)


def current_tenant() -> Optional[str]:
    box = _SCOPE.get()
    return box.tenant_id if box is not None else None


@contextmanager
def tenant_scope(tenant_id):
    """Run a block with an ambient tenant ('' / None = explicitly none)."""
    token = _SCOPE.set(_Box(tenant_id))
    try:
        yield
    finally:
        _SCOPE.reset(token)


def bind_request_tenant(tenant_id) -> None:
    """Fill the request box installed by TenantScopeMiddleware. No box → no-op
    (never leaks a tenant into an unrelated context)."""
    box = _SCOPE.get()
    if box is not None:
        box.tenant_id = _norm(tenant_id)


def job_tenant_scope(fn):
    """Decorator for arq jobs: scope the job to its tenant_id argument.
    functools.wraps keeps __name__/__qualname__ → arq job names unchanged."""
    sig = inspect.signature(fn)

    @functools.wraps(fn)
    async def _wrapped(*args, **kwargs):
        tid = None
        try:
            tid = sig.bind_partial(*args, **kwargs).arguments.get("tenant_id")
        except TypeError as e:
            _dbg.debug("job_tenant_scope bind failed: %s", e)
        with tenant_scope(tid):
            return await fn(*args, **kwargs)
    return _wrapped


class TenantScopeMiddleware:
    """Pure ASGI: every HTTP request gets its own empty tenant box."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        token = _SCOPE.set(_Box(None))
        try:
            return await self.app(scope, receive, send)
        finally:
            _SCOPE.reset(token)


SHADOW_DEFAULT = True   # flagship3 2026-11-09: on by default (log-only); env / rls_shadow row = rollback
_shadow_cache = {"value": SHADOW_DEFAULT, "at": -1e9}
_shadow_lock = threading.Lock()
_SHADOW_TTL = 60.0
# Set by db.py: () -> Optional[str], reads the global 'rls_shadow' flag row on a
# plain cursor (no recursion through ShadowCursor / get_cursor).
flag_reader = None  # replaced below with _read_shadow_flag


def _decision_actor():
    from security import decision_actor  # noqa: PLC0415 — late: db_rls loads before security
    return decision_actor


def shadow_enabled() -> bool:
    now = time.monotonic()
    if now - _shadow_cache["at"] < _SHADOW_TTL or flag_reader is None:
        return _shadow_cache["value"]
    if not _shadow_lock.acquire(blocking=False):
        return _shadow_cache["value"]
    try:
        _shadow_cache["at"] = now
        try:
            v = str(flag_reader() or "").strip().strip('"').lower()
            _shadow_cache["value"] = (v in _TRUTHY) if v else SHADOW_DEFAULT   # no row → default
        except Exception as e:  # keep the last value; a flag read never breaks a query
            _dbg.debug("rls_shadow flag read failed: %s", e)
    finally:
        _shadow_lock.release()
    return _shadow_cache["value"]


# ── shadow counters + logging ───────────────────────────────────────────────
_counts: dict = {}
_counts_lock = threading.Lock()
_last_summary = [time.monotonic()]
_SUMMARY_EVERY = 600.0
_LOG_FIRST_N = 3


def _log_every() -> int:
    """Sampling (2026-11-09: prod RLS tables ~54k statements/h → every 100th was ~540 lines/h).
    SQ_RLS_SHADOW_LOG_EVERY (default 1000): per callsite the first 3 + every Nth; exact counts
    ride the 10-min rls.shadow_summary."""
    try:
        return max(1, int(os.getenv("SQ_RLS_SHADOW_LOG_EVERY", "1000") or 1000))
    except ValueError as e:
        _dbg.debug("bad SQ_RLS_SHADOW_LOG_EVERY: %s", e)
        return 1000
_SKIP_BASENAMES = {"db_rls.py", "contextlib.py"}
_DB_PY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "db.py").replace("\\", "/")


def _callsite() -> str:
    f = sys._getframe(1)
    while f is not None:
        fn = f.f_code.co_filename.replace("\\", "/")
        if fn != _DB_PY and fn.rsplit("/", 1)[-1] not in _SKIP_BASENAMES and "/psycopg2/" not in fn:
            parts = fn.split("/")
            short = "/".join(parts[-2:]) if len(parts) >= 2 else fn
            return f"{short}:{f.f_lineno}:{f.f_code.co_name}"
        f = f.f_back
    return "?"


def _log(event: str, **kw) -> None:
    try:
        from observability.logging import get_logger
        get_logger("db.rls").warning(event, **kw)
    except Exception:
        _dbg.warning("%s %s", event, kw)


def _record(kind: str, table: str, site: str, **extra) -> None:
    key = (kind, table, site)
    with _counts_lock:
        n = _counts.get(key, 0) + 1
        _counts[key] = n
    if n <= _LOG_FIRST_N or n % _log_every() == 0:
        _log(f"rls.{kind}", table=table, callsite=site, count=n, **extra)
    maybe_summary()


def maybe_summary(force: bool = False) -> None:
    now = time.monotonic()
    if not force and now - _last_summary[0] < _SUMMARY_EVERY:
        return
    _last_summary[0] = now
    with _counts_lock:
        snap = dict(_counts)
    if not snap and not force:
        return
    totals: dict = {}
    for (kind, table, _site), n in snap.items():
        totals.setdefault(kind, {}).setdefault(table, 0)
        totals[kind][table] += n
    top = sorted(((n, f"{k}|{t}|{s}") for (k, t, s), n in snap.items()), reverse=True)[:15]
    _log("rls.shadow_summary", pid=os.getpid(), totals=totals, callsites=len(snap), top=top)


def shadow_counts() -> dict:
    with _counts_lock:
        return {"|".join(k): v for k, v in _counts.items()}


def reset_shadow_counts() -> None:
    with _counts_lock:
        _counts.clear()


class ShadowCursor(RealDictCursor):
    """RealDictCursor that (only while shadow is on) observes milestone-1 table
    access. Never alters SQL or results; internal errors are swallowed."""

    _sq_ops = None       # reason string when created by db.get_ops_cursor
    _sq_tenant = None    # tenant explicitly set on this cursor via set_config
    _sq_tables = ()

    def _sq_base_execute(self, query, vars=None):
        return super().execute(query, vars)

    def execute(self, query, vars=None):
        self._sq_tables = ()
        # 2026-10-29 (Phase 6 / 19): who changes a decision — the DB trigger
        # sq_decision_guard reads squad.actor (security/decision_actor.py)
        if isinstance(query, (str, bytes)) and _decision_actor().touches_decision_status(query):
            _decision_actor().stamp(self)
        if shadow_enabled():
            try:
                self._sq_observe(query, vars)
            except Exception as e:
                _dbg.debug("shadow observe failed: %s", e)
        return super().execute(query, vars)

    def _sq_observe(self, query, vars):
        q = query.decode("utf-8", "replace") if isinstance(query, (bytes, bytearray)) else query
        if not isinstance(q, str):
            return
        ql = q.lower()   # cheap pre-filter: most statements touch no RLS table and set no tenant
        if "atlas" not in ql and "lesson" not in ql and "set_config" not in ql:
            return
        if _SET_TENANT_RE.search(q):
            v = None
            if isinstance(vars, (tuple, list)) and vars:
                v = vars[0]
            elif isinstance(vars, dict) and vars:
                v = next(iter(vars.values()))
            self._sq_tenant = _norm(v)
            return
        tables = tuple(sorted({m.lower() for m in _TABLE_RE.findall(q)}))
        if not tables or self._sq_ops:
            return
        self._sq_tables = tables
        if self._effective_tenant() is None:
            site = _callsite()
            for t in tables:
                _record("would_block", t, site)

    def _effective_tenant(self):
        # Explicit set_config on this cursor wins; else the ambient scope that
        # get_cursor applies once rls-tenant-context is on.
        return self._sq_tenant or current_tenant()

    def _sq_check_rows(self, rows):
        try:
            tid = self._effective_tenant()
            if tid is None or not rows:
                return
            bad = 0
            for r in rows:
                rt = r.get("tenant_id") if hasattr(r, "get") else None
                if rt is not None and rt != tid:
                    bad += 1
            if bad:
                site = _callsite()
                for t in self._sq_tables:
                    _record("would_filter", t, site, rows=bad)
        except Exception as e:
            _dbg.debug("shadow row check failed: %s", e)

    def fetchone(self):
        r = super().fetchone()
        if r is not None and self._sq_tables:
            self._sq_check_rows((r,))
        return r

    def fetchmany(self, size=None):
        rs = super().fetchmany() if size is None else super().fetchmany(size)
        if self._sq_tables:
            self._sq_check_rows(rs)
        return rs

    def fetchall(self):
        rs = super().fetchall()
        if self._sq_tables:
            self._sq_check_rows(rs)
        return rs


def ops_caller(reason: str, depth: int = 3) -> str:  # ops_caller ← get_ops_cursor ← contextlib ← caller
    """Calling module of get_ops_cursor; logs (never raises) when it is not
    allow-listed. The static allow-list test is the hard gate."""
    try:
        mod = sys._getframe(depth).f_globals.get("__name__", "?")
    except Exception as e:
        _dbg.debug("ops caller lookup failed: %s", e)
        mod = "?"
    if mod not in OPS_ALLOWED_MODULES and not mod.startswith("tests") and mod != "__main__":
        _log("rls.ops_cursor_not_allowlisted", module=mod, reason=reason)
    return mod


# ── db.py hooks (kept here so db.py stays within its LOC ratchet) ────────────
def apply_scope(cur) -> None:
    """Called by db.get_cursor() on every new cursor. Flag off (default) or no
    scope → no statement at all. Else SET LOCAL via set_config(..., true)."""
    return


@contextmanager
def get_ops_cursor(reason: str):
    """db.get_ops_cursor — cross-tenant cursor (plan §2.4.3): crons that
    enumerate tenants, super-admin views. NEVER applies a tenant scope.
    Milestone 1: no separate sq_ops DSN is provisioned, so this uses the normal
    pool → identical behaviour to get_cursor() today."""
    import db
    if not reason or not str(reason).strip():
        raise ValueError("get_ops_cursor requires a reason")
    ops_caller(reason)
    conn = db._get_live_connection()
    cur = None
    try:
        cur = conn.cursor()
        if isinstance(cur, ShadowCursor):
            cur._sq_ops = str(reason)
        yield cur
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception as e:
            _dbg.debug("ops cursor rollback failed: %s", e)
        raise
    finally:
        if cur is not None:
            try:
                cur.close()
            except Exception as e:
                _dbg.debug("ops cursor close failed: %s", e)
        try:
            if not conn.closed:
                db.return_connection(conn)
            else:
                db._get_pool().putconn(conn, close=True)
        except Exception as e:
            _dbg.debug("ops cursor putconn failed: %s", e)


def _read_shadow_flag():
    """Global feature flag 'rls_shadow' on a PLAIN cursor (no ShadowCursor →
    no recursion). At most once a minute per process via shadow_enabled()."""
    import psycopg2.extensions as _ext

    import db
    conn = db._get_pool().getconn()
    try:
        c = conn.cursor(cursor_factory=_ext.cursor)
        try:
            c.execute("SELECT value FROM feature_flags WHERE key = 'rls_shadow' AND scope = 'global' "
                      "AND (expires_at IS NULL OR expires_at > now()) LIMIT 1")
            row = c.fetchone()
        finally:
            c.close()
            conn.rollback()
        return row[0] if row else None
    finally:
        db._get_pool().putconn(conn)


flag_reader = _read_shadow_flag


def init_schema_allowed() -> bool:
    """db.init_schema gate: True when the current login owns (or is a member of
    the owner of) public.tenants, or the table does not exist yet (fresh DB).
    Probe error → True (legacy behaviour)."""
    import db
    try:
        with db.get_cursor() as cur:
            cur.execute("SELECT pg_has_role(current_user, c.relowner, 'USAGE') AS ok, current_user AS who "
                        "FROM pg_class c WHERE c.oid = to_regclass('public.tenants')")
            row = cur.fetchone()
    except Exception as e:
        _dbg.warning("init_schema owner probe failed (%s) — running legacy init_schema", e)
        return True
    if row is None or row["ok"]:
        return True
    _log("init_schema.skipped_non_owner", login=row["who"])
    return False
