"""job_queue/bg_guard.py — a background job never loops on the same failure (loopfix 2026-11-10).

Incident: project "Super Agent" (Example) was re-indexed every 15 min for 2.5 days. The
drift sweep saw HEAD != index_meta.last_indexed_sha, enqueued a delta re-index, the delta
was empty (a commit with no indexable file), the SHA bump raised (tenant-less upsert vs
index_meta.tenant_id NOT NULL) and was swallowed, so the SHA never moved — and every run
still regenerated the workspace docs (2 Sonnet + ~60 Haiku calls). ~$10/day for nothing.

Generic guards, all tenants, every flag default ON; "off" in the flag store (no restart,
read through flags.env_or_flag, 60 s cache) or the env var = exact legacy behaviour:

  bg-index-fail-memo (a) the drift sweep remembers (project/repo, head SHA). An attempt
      that did not bring the index to that SHA is a failure of THAT SHA: the same SHA is
      not re-enqueued until its back-off passes (SQ_BG_BACKOFF_S, default 1h -> 6h -> 24h,
      then every 24h). A new HEAD SHA or a caught-up index resets it.
  docs-only-on-index-change (b) workspace docs / project context files (CLAUDE.md,
      AGENTS.md, SKILLS.md, REASONING.md) are regenerated only when the index actually
      changed — never after a failed or no-op index.
  bg-breaker (c) per project and job kind (index, docs): bg-breaker_FAILS
      consecutive failures (default 5), or more than SQ_BG_BREAKER_USD (default $2) of
      background spend in 24 h since the project's last useful background output, pauses
      that kind for the project (background triggers only: drift sweep, nightly refresh,
      doc regeneration — never a spec or a user-requested index) and sends ONE owner
      alert (ops channel) per pause. Cleared by the next useful output or by ops:
      bg_guard.clear_breaker(kind, project_id).
  bg-tenant-budget (d) background spend per tenant per UTC day (indexing / sweeps /
      docs / initiative background work; spec work is never counted): ONE owner alert at
      SQ_BG_TENANT_DAILY_USD (default $5); at 2x that, background re-index triggers for the
      tenant wait for the next UTC day (specs and user requests untouched).
  index-noop-stamp-tenant (e) the empty-delta SHA bump carries the tenant (and a
      tenant-less stamp advances the existing row) — the root cause above.

State lives in feature_flags rows (global scope, JSON) like provider_account_dead:
bg_memo:<pid>/<repo>, bg_fail:<kind>:<pid>, bg_out:<pid>, bg_breaker:<kind>:<pid>;
alert claims bg_alert:... (INSERT ... ON CONFLICT DO NOTHING).
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Iterable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.bg_guard")
_OFF = ("off", "false", "0", "no")
F_BACKOFF = "SQ_BG_BACKOFF_S"
F_BREAKER_FAILS = "SQ_BG_BREAKER_FAILS"
F_BREAKER_USD = "SQ_BG_BREAKER_USD"
F_BUDGET_USD = "SQ_BG_TENANT_DAILY_USD"

_DEFAULT_BACKOFF = "3600,21600,86400"
_STATE_TTL_S = 14 * 86400
# Background = arq crons/jobs + initiative background work, never spec / customer request work.
_BG_ENTRY_SQL = ("(c.metadata->>'entry' LIKE 'arq:%%' OR c.metadata->>'entry' LIKE 'durable:initiative.%%') "
                 "AND c.metadata->>'entry' NOT IN ('arq:run_spec_gen', 'arq:run_execution', "
                 "'arq:run_analysis', 'arq:run_repair') AND c.spec_id IS NULL")
_TODAY_SQL = "c.ts >= (date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')"


# ── flags ──────────────────────────────────────────────────────────────────

def _flag(name: str, default: str) -> str:
    try:
        from flags.service import env_or_flag  # noqa: PLC0415
        return env_or_flag(name, default)
    except Exception as e:  # noqa: BLE001 — a flag read never breaks a job
        _log.debug("bg_guard.flag_read_failed", flag=name, error=type(e).__name__)
        return default


def on(name: str) -> bool:
    return str(_flag(name, "on")).strip().lower() not in _OFF


def _num(name: str, default: float) -> float:
    try:
        return float(_flag(name, str(default)))
    except (TypeError, ValueError):
        _log.warning("bg_guard.flag_not_a_number", flag=name)
        return default


def backoff_schedule() -> list[float]:
    try:
        vals = [float(x) for x in str(_flag(F_BACKOFF, _DEFAULT_BACKOFF)).split(",") if x.strip()]
    except ValueError:
        _log.warning("bg_guard.backoff_invalid", flag=F_BACKOFF)
        vals = []
    return [v for v in vals if v > 0] or [3600.0, 21600.0, 86400.0]


def backoff_s(failures: int) -> float:
    """Wait after the n-th failure of the same SHA (n >= 1)."""
    sched = backoff_schedule()
    return sched[min(max(1, int(failures)), len(sched)) - 1]


# ── state store (feature_flags rows; tests swap in a dict) ────────────────

class _FlagStore:
    def get(self, key: str) -> Optional[dict]:
        try:
            from flags import service  # noqa: PLC0415
            val = service.get(key, parse_json=True)
        except Exception as e:  # noqa: BLE001
            _log.debug("bg_guard.state_read_failed", key=key, error=type(e).__name__)
            return None
        return val if isinstance(val, dict) else None

    def set(self, key: str, value: Optional[dict]) -> None:
        try:
            from flags import service  # noqa: PLC0415
            service.set_flag(key, value=value, ttl_seconds=_STATE_TTL_S if value is not None else None)
        except Exception as e:  # noqa: BLE001
            _log.warning("bg_guard.state_write_failed", key=key, error=type(e).__name__)

    def claim(self, key: str, ttl_s: int) -> bool:
        """Atomic once-only claim across processes."""
        try:
            import db  # noqa: PLC0415
            with db.get_cursor() as cur:
                cur.execute(
                    "INSERT INTO feature_flags (key, scope, scope_id, value, expires_at) "
                    "VALUES (%s, 'global', '', 'sent', now() + make_interval(secs => %s)) "
                    "ON CONFLICT (key, scope, scope_id) DO NOTHING RETURNING id", (key, int(ttl_s)))
                return cur.fetchone() is not None
        except Exception as e:  # noqa: BLE001
            _log.warning("bg_guard.claim_failed", key=key, error=type(e).__name__)
            return False


_store: Any = _FlagStore()


# ── (a) failed-SHA memo for the drift sweep ───────────────────────────────

def _job_in_flight(redis, project_id: str) -> bool:
    if redis is None:
        return False
    jid = f"indexing:{project_id[:12]}"
    try:
        return bool(redis.exists(f"arq:in-progress:{jid}") or redis.exists(f"arq:job:{jid}"))
    except Exception as e:  # noqa: BLE001
        _log.debug("bg_guard.inflight_check_failed", error=type(e).__name__)
        return False


def drift_decide(project_id: str, repo: str, head: str, *, now: Optional[float] = None,
                 redis=None) -> tuple[bool, str]:
    """For a repo the drift sweep found behind HEAD: enqueue a re-index now? -> (go, why)."""
    if not head:
        return True, "memo_off"
    t = time.time() if now is None else now
    key = f"bg_memo:{project_id}/{repo}"
    m = _store.get(key) or {}
    if m.get("sha") != head:
        _store.set(key, {"sha": head, "attempts": 0, "pending": True, "last_at": t, "next_at": 0})
        return True, "new_sha"
    if m.get("pending"):
        if _job_in_flight(redis, project_id):
            return False, "in_flight"
        n = int(m.get("attempts") or 0) + 1
        m.update(attempts=n, pending=False, failed_at=t,
                 next_at=float(m.get("last_at") or t) + backoff_s(n))
        _store.set(key, m)
        _log.warning("bg_guard.same_sha_failed", project=project_id[:16], repo=repo, sha=head[:12],
                     failures=n, retry_in_s=int(m["next_at"] - t))
    if t < float(m.get("next_at") or 0):
        return False, "backoff"
    m.update(pending=True, last_at=t)
    _store.set(key, m)
    return True, "retry"


def drift_caught_up(project_id: str, repo: str) -> None:
    """The index is at HEAD: forget any failure memo for the repo."""
    key = f"bg_memo:{project_id}/{repo}"
    if _store.get(key):
        _store.set(key, None)


# ── (b) docs only when the index changed ──────────────────────────────────

def index_changed(results: Iterable[dict]) -> bool:
    """True when at least one repo really (re)indexed something (not failed, not a no-op)."""
    return any(isinstance(r, dict) and r.get("ok") and not r.get("no_op") for r in (results or []))


def index_useful(results: Iterable[dict]) -> bool:
    """Breaker view: the run changed the index, or left it verifiably at HEAD (a no-op whose SHA
    is stored). A no-op that could not store its SHA is NOT useful — that was the silent loop."""
    return index_changed(results) or any(isinstance(r, dict) and r.get("ok") and r.get("at_head")
                                         for r in (results or []))


def docs_decision(project_id: str, results: list) -> tuple[bool, str]:
    """Regenerate the project context files + workspace docs after this index run?"""
    if not any(isinstance(r, dict) and r.get("ok") for r in (results or [])):
        return False, "index_failed"
    if not index_changed(results):
        return False, "index_unchanged"
    if not allowed("docs", project_id):
        return False, "breaker_open"
    return True, "index_changed"


# ── (c) circuit breaker ───────────────────────────────────────────────────

def breaker_state(kind: str, project_id: str) -> Optional[dict]:
    return _store.get(f"bg_breaker:{kind}:{project_id}") if project_id else None


def allowed(kind: str, project_id: str) -> bool:
    if not project_id:
        return True
    return breaker_state(kind, project_id) is None


def clear_breaker(kind: str, project_id: str) -> None:
    """Ops: resume the paused background job kind for the project. Restarts the spend window
    (else yesterday's spend re-trips the breaker on the next run)."""
    _store.set(f"bg_breaker:{kind}:{project_id}", None)
    _store.set(f"bg_fail:{kind}:{project_id}", None)
    _store.set(f"bg_out:{project_id}", {"at": time.time(), "kind": "cleared"})
    _log.info("bg_guard.breaker_cleared", kind=kind, project=project_id[:16])


def _since_output(project_id: str) -> float:
    st = _store.get(f"bg_out:{project_id}") or {}
    return max(float(st.get("at") or 0), time.time() - 86400)


def _usd(row) -> float:
    if not row:
        return 0.0
    return float((row.get("usd") if isinstance(row, dict) else row[0]) or 0)


def spend_without_output(project_id: str, tenant_id: str) -> float:
    """Background $ on the project in the last 24 h since its last useful background output."""
    if not project_id or not tenant_id:
        return 0.0
    try:
        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT COALESCE(SUM(COALESCE(c.amount_micros, c.amount_cents * 10000)), 0) / 1e6 AS usd "
                "FROM costs c WHERE c.tenant_id = %s AND c.ts >= to_timestamp(%s) AND c.project_id = %s AND "
                + _BG_ENTRY_SQL, (tenant_id, _since_output(project_id), project_id))
            return _usd(cur.fetchone())
    except Exception as e:  # noqa: BLE001
        _log.warning("bg_guard.spend_query_failed", error=type(e).__name__)
        return 0.0


def record(kind: str, project_id: str, tenant_id: str, *, ok: bool, produced: bool,
           error: str = "", project_name: str = "", spend: Optional[Callable[[str, str], float]] = None,
           send: Optional[Callable[[str], None]] = None) -> Optional[dict]:
    """Book one background run. Returns the breaker record when this run trips it."""
    if not project_id:
        return None
    if produced:
        _store.set(f"bg_out:{project_id}", {"at": time.time(), "kind": kind})
        if _store.get(f"bg_fail:{kind}:{project_id}"):
            _store.set(f"bg_fail:{kind}:{project_id}", None)
        if breaker_state(kind, project_id):
            clear_breaker(kind, project_id)
        return None
    fails = 0
    if not ok:
        st = _store.get(f"bg_fail:{kind}:{project_id}") or {}
        fails = int(st.get("n") or 0) + 1
        _store.set(f"bg_fail:{kind}:{project_id}", {"n": fails, "last_error": str(error or "")[:200],
                                                     "at": time.time()})
    if breaker_state(kind, project_id):
        return None
    limit_n = int(_num(F_BREAKER_FAILS, 5))
    limit_usd = _num(F_BREAKER_USD, 2.0)
    usd = (spend or spend_without_output)(project_id, tenant_id or "")
    if fails >= limit_n:
        why = f"{fails} failed runs in a row"
    elif usd > limit_usd:
        why = f"${usd:.2f} of background spend in 24 h with no useful output"
    else:
        return None
    rec = {"since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "reason": why,
           "failures": fails, "usd": round(usd, 2), "tenant_id": tenant_id or "",
           "last_error": str(error or "")[:200], "project": project_name or project_id}
    _store.set(f"bg_breaker:{kind}:{project_id}", rec)
    _log.warning("bg_guard.breaker_open", kind=kind, project=project_id[:16], reason=why)
    if _store.claim(f"bg_alert:breaker:{kind}:{project_id}:{rec['since'][:10]}", 7 * 86400):
        err = f" — last error: {rec['last_error'][:120]}" if rec["last_error"] else ""
        _alert(f"⛔ Background {kind} paused for project {rec['project']} ({(tenant_id or '')[:14]}): {why}{err}. "
               "Specs and user requests still run. It resumes by itself after the next useful run; "
               f"to resume now: bg_guard.clear_breaker('{kind}', '{project_id}').", send=send)
    return rec


# ── (d) per-tenant daily background budget ────────────────────────────────

def _day() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def tenant_background_usd(tenant_id: str) -> float:
    if not tenant_id:
        return 0.0
    try:
        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT COALESCE(SUM(COALESCE(c.amount_micros, c.amount_cents * 10000)), 0) / 1e6 AS usd "
                "FROM costs c WHERE c.tenant_id = %s AND " + _TODAY_SQL + " AND " + _BG_ENTRY_SQL, (tenant_id,))
            return _usd(cur.fetchone())
    except Exception as e:  # noqa: BLE001
        _log.warning("bg_guard.budget_query_failed", error=type(e).__name__)
        return 0.0


def budget_check(tenant_id: str, *, usd: Optional[float] = None,
                 send: Optional[Callable[[str], None]] = None) -> dict:
    """{usd, limit, over, hard} for the tenant today; alerts the owner once per day at the limit."""
    limit = _num(F_BUDGET_USD, 5.0)
    if not tenant_id or limit <= 0:
        return {"usd": 0.0, "limit": limit, "over": False, "hard": False}
    spent = tenant_background_usd(tenant_id) if usd is None else float(usd)
    over, hard = spent >= limit, spent >= 2 * limit
    if over and _store.claim(f"bg_alert:budget:{tenant_id}:{_day()}", 2 * 86400):
        _alert(f"💸 Background spend for tenant {tenant_id[:14]} reached ${spent:.2f} today "
               f"(daily budget ${limit:.2f}). At ${2 * limit:.2f} Squad stops background re-index "
               "triggers for this tenant until tomorrow (specs and user requests keep running). "
               f"Budget: {F_BUDGET_USD}.", send=send)
        _log.warning("bg_guard.budget_alert", tenant=tenant_id[:14], usd=round(spent, 2), limit=limit)
    return {"usd": round(spent, 2), "limit": limit, "over": over, "hard": hard}


def new_sha_while_open(project_id: str, heads: list) -> bool:
    """Breaker open, but a repo's HEAD is a commit the memo has not tried yet: new input gets ONE try."""
    return any(head and (_store.get(f"bg_memo:{project_id}/{repo}") or {}).get("sha") != head
                              for repo, head in (heads or []))


def background_index_allowed(project_id: str, tenant_id: str, *, budget: Optional[dict] = None,
                             heads: Optional[list] = None) -> tuple[bool, str]:
    """Gate for BACKGROUND re-index triggers (drift sweep, nightly refresh) only."""
    if not allowed("index", project_id) and not (heads and new_sha_while_open(project_id, heads)):
        return False, "breaker_open"
    b = budget if budget is not None else budget_check(tenant_id)
    if b.get("hard"):
        return False, "tenant_budget"
    return True, "ok"


def _budget_tenants() -> list:
    import db  # noqa: PLC0415
    with db.get_cursor() as cur:
        cur.execute("SELECT DISTINCT c.tenant_id FROM costs c WHERE " + _TODAY_SQL
                    + " AND c.tenant_id IS NOT NULL AND " + _BG_ENTRY_SQL)
        return [r["tenant_id"] if isinstance(r, dict) else r[0] for r in (cur.fetchall() or [])]


async def budget_sweep(ctx=None) -> dict:
    """Cron (15 min): budget check for every tenant with background spend today. Never raises."""
    try:
        import asyncio  # noqa: PLC0415

        from job_queue.cron_lock import try_acquire_cron_lock  # noqa: PLC0415
        if not try_acquire_cron_lock("bg_budget_sweep", ttl_seconds=600):
            return {"skipped": "leader_lock"}
        out = {}
        for tid in await asyncio.to_thread(_budget_tenants):
            out[tid[:14]] = (await asyncio.to_thread(budget_check, tid)).get("usd")
        _log.info("bg_budget_sweep", tenants=len(out), usd=out)
        return {"tenants": len(out)}
    except Exception as e:  # noqa: BLE001
        _log.warning("bg_budget_sweep_failed", error=type(e).__name__)
        return {"error": type(e).__name__}


# ── owner alert (internal ops channel, never a customer) ─────────────────

def _alert(text: str, *, send: Optional[Callable[[str], None]] = None) -> None:
    def _run() -> None:
        try:
            if send is not None:
                send(text)
                return
            import asyncio  # noqa: PLC0415

            from ops_notify import OpsEvent, _send_ops  # noqa: PLC0415
            asyncio.run(_send_ops(OpsEvent(event_type="bg_guard", reason=text)))
        except Exception as e:  # noqa: BLE001
            _log.warning("bg_guard.alert_failed", error=type(e).__name__)
    if send is not None:
        _run()
    else:
        threading.Thread(target=_run, daemon=True).start()


__all__ = ["allowed", "background_index_allowed",
           "backoff_s", "breaker_state", "budget_check", "budget_sweep", "clear_breaker", "docs_decision",
           "drift_caught_up", "drift_decide", "index_changed", "on", "record"]
