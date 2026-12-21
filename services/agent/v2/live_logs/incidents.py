"""v2/live_logs/incidents.py — the log-error incident queue (Observability P0).

A durable, deduped ledger of error CLASSES pulled from a project's connected
logs. The signal engine (`extract_signals`) already groups recurring errors by a
normalized pattern; each pattern becomes ONE incident row, and re-seeing it just
bumps count + last_seen (never a new row). A super-admin/technician browses the
queue and — later — triggers a Squad fix from it.

Shadow-first: log-incidents gates the sweep — `off` (default, do nothing),
`shadow` (record incidents, take NO action), `on` (P1+ routing). Reads are always
allowed. Everything here is best-effort and never raises.
"""
from __future__ import annotations

import hashlib
import time
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.live_logs.incidents")

_VALID_STATUS = {"new", "queued", "fixing", "fixed", "ignored", "snoozed"}
_SWEEP_WINDOW_MS = 30 * 60 * 1000   # look back 30 min per sweep
_SWEEP_SCAN_LIMIT = 400             # provider read cap per project
_TOP_SIGNALS = 8                    # incidents recorded per project per sweep
# Only TRUE errors become incidents — warnings are noise for a triage queue.
# Opt warnings back in
_INCIDENT_LEVELS = {"error", "err", "fatal", "critical", "crit"}


def _incident_worthy(level: str) -> bool:
    return (level or "error").strip().lower() in _INCIDENT_LEVELS


# ── Pure helpers (unit-tested) ───────────────────────────────────────────
def incident_fingerprint(project_id: str, pattern: str) -> str:
    """Stable dedupe key for an error class within a project. Pure."""
    basis = f"{(project_id or '').strip()}\n{(pattern or '').strip().lower()}"
    return hashlib.sha1(basis.encode("utf-8")).hexdigest()[:16]


def title_from_signal(signal: dict) -> str:
    """A short human title from a signal's normalized pattern. Pure."""
    pat = (signal.get("pattern") or signal.get("sample") or "").strip()
    pat = " ".join(pat.split())
    return pat[:140] or "Unclassified error"


# ── Persistence (best-effort; never raises) ──────────────────────────────
def upsert_incident(tenant_id: str, project_id: str, signal: dict,
                    *, source: str = "aws", fingerprint: Optional[str] = None,
                    title: Optional[str] = None, accumulate_count: bool = True) -> Optional[str]:
    """Insert a new incident or bump an existing one (by fingerprint). Returns
    the fingerprint, or None on failure. Never raises.

    `fingerprint`/`title` let an error-TRACKER source (e.g. Sentry) pass a stable
    issue id + its own grouped title instead of deriving them from a log pattern.
    `accumulate_count=False` makes re-seen counts REPLACE (the tracker already
    holds the authoritative total) rather than add (log sweeps see per-window
    deltas, so they accumulate)."""
    try:
        import db
        fp = fingerprint or incident_fingerprint(
            project_id, signal.get("pattern") or signal.get("sample") or "")
        title = title if title is not None else title_from_signal(signal)
        sample = (signal.get("sample") or "")[:2000]
        level = (signal.get("level") or "error")[:16]
        inc = int(signal.get("count") or 1)
        count_expr = ("log_incidents.count + EXCLUDED.count"
                      if accumulate_count else "EXCLUDED.count")
        with db.get_cursor() as cur:
            cur.execute(
                f"""
                INSERT INTO log_incidents
                    (tenant_id, project_id, fingerprint, source, title, sample, level, count, status)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'new')
                ON CONFLICT (tenant_id, project_id, fingerprint) DO UPDATE SET
                    count      = {count_expr},
                    last_seen  = NOW(),
                    updated_at = NOW(),
                    sample     = EXCLUDED.sample,
                    level      = EXCLUDED.level,
                    -- a resolved/ignored class that RE-APPEARS reopens as new
                    status     = CASE WHEN log_incidents.status IN ('fixed','ignored')
                                      THEN 'new' ELSE log_incidents.status END
                """,
                (tenant_id or "", project_id, fp, source, title, sample, level, inc))
        return fp
    except Exception as e:  # noqa: BLE001 — ledger writes must never break a sweep
        _log.warning("incidents.upsert_failed", error=type(e).__name__)
        return None


def list_incidents(tenant_id: Optional[str], *, status: str = "", project_id: str = "",
                   limit: int = 100) -> list[dict]:
    """List incidents, newest-active first. tenant_id None = super-admin (all).
    Never raises."""
    try:
        import db
        clauses, params = [], []
        if tenant_id:
            clauses.append("tenant_id = %s"); params.append(tenant_id)
        if status:
            clauses.append("status = %s"); params.append(status)
        if project_id:
            clauses.append("project_id = %s"); params.append(project_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(max(1, min(500, limit)))
        with db.get_cursor() as cur:
            cur.execute(
                f"""SELECT id, tenant_id, project_id, fingerprint, source, title, sample,
                          level, count, status, spec_id, pr_url, first_seen, last_seen
                    FROM log_incidents {where}
                    ORDER BY (status='new') DESC, last_seen DESC
                    LIMIT %s""",
                tuple(params))
            return [_row_to_dict(dict(r)) for r in cur.fetchall()]
    except Exception as e:  # noqa: BLE001
        _log.warning("incidents.list_failed", error=type(e).__name__)
        return []


def set_status(incident_id: int, status: str, *, tenant_id: Optional[str] = None,
               spec_id: str = "", pr_url: str = "") -> bool:
    """Move an incident to a new status (tenant-guarded when tenant_id given).
    Never raises."""
    if status not in _VALID_STATUS:
        return False
    try:
        import db
        sets = ["status = %s", "updated_at = NOW()"]
        params: list[Any] = [status]
        if spec_id:
            sets.append("spec_id = %s"); params.append(spec_id)
        if pr_url:
            sets.append("pr_url = %s"); params.append(pr_url)
        where = ["id = %s"]; params.append(incident_id)
        if tenant_id:
            where.append("tenant_id = %s"); params.append(tenant_id)
        with db.get_cursor() as cur:
            cur.execute(f"UPDATE log_incidents SET {', '.join(sets)} "
                        f"WHERE {' AND '.join(where)}", tuple(params))
            return cur.rowcount > 0
    except Exception as e:  # noqa: BLE001
        _log.warning("incidents.set_status_failed", error=type(e).__name__)
        return False


def get_incident(incident_id: int, *, tenant_id: Optional[str] = None) -> Optional[dict]:
    """Fetch one incident (tenant-guarded when tenant_id given). Never raises."""
    try:
        import db
        where = ["id = %s"]; params: list[Any] = [incident_id]
        if tenant_id:
            where.append("tenant_id = %s"); params.append(tenant_id)
        with db.get_cursor() as cur:
            cur.execute(f"""SELECT id, tenant_id, project_id, fingerprint, source, title,
                                   sample, level, count, status, spec_id, pr_url,
                                   first_seen, last_seen
                            FROM log_incidents WHERE {' AND '.join(where)}""", tuple(params))
            row = cur.fetchone()
        return _row_to_dict(dict(row)) if row else None
    except Exception as e:  # noqa: BLE001
        _log.warning("incidents.get_failed", error=type(e).__name__)
        return None


def _row_to_dict(r: dict) -> dict:
    for k in ("first_seen", "last_seen"):
        if r.get(k) is not None:
            r[k] = str(r[k])
    return r


# ── Sweep: pull error signals from a project's logs → the ledger ──────────
def scan_project(project: dict, project_id: str, *, now_ms: int,
                 window_ms: int = _SWEEP_WINDOW_MS, client_factory: Any = None) -> list[dict]:
    """Read the project's recent logs and return the top error signals (as dicts).
    Independent of the diagnosis mode-gate. Never raises."""
    try:
        from .resolve import build_project_source
        from .sources import LogQuery, extract_signals
        src = build_project_source(project, project_id, client_factory=client_factory)
        if src is None:
            return []
        q = LogQuery(filter_text="", since_ms=now_ms - window_ms, until_ms=now_ms,
                     limit=_SWEEP_SCAN_LIMIT, level_floor="error")
        lines = src.query(q)
        return [d for d in (s.as_dict() for s in extract_signals(lines, top=_TOP_SIGNALS))
                if _incident_worthy(d.get("level", ""))]
    except Exception as e:  # noqa: BLE001
        _log.warning("incidents.scan_failed", project=project_id[:16], error=type(e).__name__)
        return []


def sweep_projects(entries: list, *, now_ms: Optional[int] = None) -> dict:
    """Shadow ingest: for each {tenant_id, project_id, project} entry, scan its
    logs and upsert incidents. Respects log-incidents (off → no-op). Returns a
    summary. Never raises. (Routing/auto-fix is P1 — this only records.)"""
    now_ms = now_ms or int(time.time() * 1000)
    scanned = recorded = 0
    for e in (entries or []):
        try:
            proj = e.get("project") or {}
            pid = str(e.get("project_id") or proj.get("id") or "")
            tid = str(e.get("tenant_id") or proj.get("tenant_id") or "")
            if not pid:
                continue
            scanned += 1
            for sig in scan_project(proj, pid, now_ms=now_ms):
                if upsert_incident(tid, pid, sig):
                    recorded += 1
        except Exception as ex:  # noqa: BLE001
            _log.warning("incidents.sweep_entry_failed", error=type(ex).__name__)
    _log.info("incidents.sweep", mode="on", scanned=scanned, recorded=recorded)
    return {"mode": "on", "scanned": scanned, "recorded": recorded}


_SWEEP_LOCK_KEY = 0x51061C1   # stable bigint key for the pg advisory sweep lock


def run_sweep_cycle() -> dict:
    """One periodic sweep across ALL connected projects, single-instance-guarded
    by a Postgres advisory lock (only one worker sweeps per cycle). Respects
    log-incidents (off → no-op). Also runs the Sentry poll,
    under the same advisory lock. SYNCHRONOUS (boto3/httpx) — call via
    asyncio.to_thread from the event loop. Never raises."""
    from .sentry import ingest_mode as _sentry_mode
    from .sentry import run_poll_cycle as _sentry_poll
    sentry_off = _sentry_mode() == "off"
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s) AS got", (_SWEEP_LOCK_KEY,))
            row = cur.fetchone()
            got = bool(row.get("got") if isinstance(row, dict) else (row[0] if row else False))
            if not got:
                return {"mode": "on", "scanned": 0, "recorded": 0, "skipped": "not_leader"}
            try:
                res: dict = {"mode": "off", "scanned": 0, "recorded": 0}
                from identity.resolver import load_json

                from .resolve import project_log_binding
                projects = load_json("projects") or {}
                entries = [
                    {"tenant_id": (proj.get("tenant_id") or ""), "project_id": pid, "project": proj}
                    for pid, proj in projects.items()
                    if isinstance(proj, dict) and project_log_binding(proj).get("provider")
                ]
                res = sweep_projects(entries)
                sentry_res: dict = {"skipped": "mode_off"}
                if not sentry_off:
                    sentry_res = _sentry_poll()
                return {**res, "sentry": sentry_res,
                        "recorded": (res.get("recorded", 0) or 0) + (sentry_res.get("recorded", 0) or 0)}
            finally:
                cur.execute("SELECT pg_advisory_unlock(%s)", (_SWEEP_LOCK_KEY,))
    except Exception as e:  # noqa: BLE001 — a background sweep must never crash the loop
        _log.warning("incidents.sweep_cycle_failed", error=type(e).__name__)
        return {"mode": "on", "scanned": 0, "recorded": 0, "error": type(e).__name__}


__all__ = [
    "incident_fingerprint", "title_from_signal",
    "upsert_incident", "list_incidents", "set_status", "get_incident",
    "scan_project", "sweep_projects", "run_sweep_cycle",
]
