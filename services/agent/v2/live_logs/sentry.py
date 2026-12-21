"""v2/live_logs/sentry.py — Sentry error-tracker ingestion into the incident ledger.

Error TRACKERS (Sentry / Rollbar / Bugsnag) are a far better source for the
customer error-ledger than raw CloudWatch log lines: they hand us already-grouped
exceptions with a stable issue id, a real title, a stack-trace culprit, a count,
and first/last-seen — exactly the columns the /errors page wants. Here we pull a
connected project's Sentry issues into the SAME `log_incidents` table the customer
sees, so the table + the one-tap "Solve" work identically regardless of source.

The customer connects their OWN Sentry via a read-only auth token (Squad never
reaches into their infra — it only calls Sentry's API with the token they paste).

off | shadow (record incidents, take no action) | on.
Everything is best-effort and never raises. Reads only.
"""
from __future__ import annotations

from typing import Any, Optional

from observability.logging import get_logger

from .incidents import upsert_incident

_log = get_logger("squadcode.live_logs.sentry")

_DEFAULT_HOST = "https://sentry.io"
_FETCH_LIMIT = 25
# Sentry status -> our ledger status. Workflow states (queued/fixing) are owned by
# the customer in SquadCode and are preserved by upsert's reopen CASE.
_STATUS_MAP = {
    "unresolved": "new",
    "resolved": "fixed",
    "ignored": "ignored",
    "muted": "ignored",
}


def ingest_mode() -> str:
    """off | shadow | on. Default `shadow`: record Sentry issues as incidents but
    take no autonomous action (the customer triggers a fix via Solve). No-op for
    any tenant that hasn't connected Sentry. Override ."""
    return "on"


# ── Pure mapping (unit-tested) ────────────────────────────────────────────
def issue_to_fields(issue: dict) -> dict:
    """Map one Sentry issue JSON → incident fields. Pure.

    Uses the Sentry issue id as a stable fingerprint (re-seeing the same issue
    bumps the SAME row, never a new one)."""
    iid = str(issue.get("id") or "").strip()
    meta = issue.get("metadata") or {}
    if not isinstance(meta, dict):
        meta = {}
    title = (issue.get("title") or meta.get("value")
             or issue.get("culprit") or "Sentry issue").strip()
    typ = (meta.get("type") or "").strip()
    value = (meta.get("value") or "").strip()
    culprit = (issue.get("culprit") or "").strip()
    permalink = (issue.get("permalink") or "").strip()
    parts = []
    head = f"{typ}: {value}".strip(": ").strip()
    if head:
        parts.append(head)
    if culprit:
        parts.append(f"at {culprit}")
    if permalink:
        parts.append(permalink)
    sample = "\n".join(parts)[:2000]
    raw_count = str(issue.get("count") or "0").strip()
    count = int(raw_count) if raw_count.isdigit() else 0
    status = _STATUS_MAP.get((issue.get("status") or "unresolved").strip().lower(), "new")
    return {
        "fingerprint": f"sentry:{iid}" if iid else "",
        "title": title[:140],
        "sample": sample,
        "level": (issue.get("level") or "error")[:16],
        "count": max(count, 1),
        "status": status,
        "permalink": permalink,
    }


def _host(host: Optional[str]) -> str:
    return (host or _DEFAULT_HOST).strip().rstrip("/") or _DEFAULT_HOST


# ── Sentry REST API (read-only; injectable client for tests) ──────────────
def validate_token(token: str, org: str, *, host: Optional[str] = None,
                   client: Any = None) -> dict:
    """Prove the token works by listing the org's projects. Returns
    {ok, projects:[{slug,name}]} or {ok:False, error}. Never raises."""
    import httpx
    url = f"{_host(host)}/api/0/organizations/{org}/projects/"
    close = False
    try:
        if client is None:
            client = httpx.Client(timeout=20)
            close = True
        r = client.get(url, headers={"Authorization": f"Bearer {token}"})
        if r.status_code in (401, 403):
            return {"ok": False, "error": "invalid token or missing scope"}
        if r.status_code >= 400:
            return {"ok": False, "error": f"sentry returned {r.status_code}"}
        data = r.json() or []
        projects = [{"slug": p.get("slug"), "name": p.get("name")}
                    for p in data if isinstance(p, dict)]
        return {"ok": True, "projects": projects}
    except Exception as e:  # noqa: BLE001
        _log.warning("sentry.validate_failed", error=type(e).__name__)
        return {"ok": False, "error": type(e).__name__}
    finally:
        if close and client is not None:
            try:
                client.close()
            except Exception as e:  # noqa: BLE001
                _log.debug("sentry.client_close_failed", error=type(e).__name__)


def fetch_issues(token: str, org: str, project: str, *, host: Optional[str] = None,
                 query: str = "is:unresolved", limit: int = _FETCH_LIMIT,
                 client: Any = None) -> list[dict]:
    """Fetch a project's issues from the Sentry API. Read-only. Never raises."""
    import httpx
    url = f"{_host(host)}/api/0/projects/{org}/{project}/issues/"
    close = False
    try:
        if client is None:
            client = httpx.Client(timeout=20)
            close = True
        r = client.get(url, params={"query": query, "limit": limit, "statsPeriod": "14d"},
                       headers={"Authorization": f"Bearer {token}"})
        if r.status_code >= 400:
            _log.warning("sentry.fetch_non2xx", status=r.status_code)
            return []
        data = r.json()
        return data if isinstance(data, list) else []
    except Exception as e:  # noqa: BLE001
        _log.warning("sentry.fetch_failed", error=type(e).__name__)
        return []
    finally:
        if close and client is not None:
            try:
                client.close()
            except Exception as e:  # noqa: BLE001
                _log.debug("sentry.client_close_failed", error=type(e).__name__)


# ── Ingest (upsert each issue into the shared ledger) ─────────────────────
def poll_entries(entries: list, *, client: Any = None) -> dict:
    """For each {tenant_id, project_id, token, org, project, host} entry, fetch its
    Sentry issues and upsert them as incidents (source='sentry'). Respects
    sentry-ingest (off → no-op). Never raises."""
    mode = ingest_mode()
    if mode == "off":
        return {"mode": "off", "scanned": 0, "recorded": 0}
    scanned = recorded = 0
    for e in (entries or []):
        try:
            token = e.get("token")
            org = e.get("org")
            project = e.get("project")
            pid = str(e.get("project_id") or "")
            tid = str(e.get("tenant_id") or "")
            if not (token and org and project and pid):
                continue
            scanned += 1
            for issue in fetch_issues(token, org, project, host=e.get("host"), client=client):
                f = issue_to_fields(issue)
                if not f["fingerprint"]:
                    continue
                if upsert_incident(
                    tid, pid,
                    {"sample": f["sample"], "level": f["level"], "count": f["count"]},
                    source="sentry", fingerprint=f["fingerprint"], title=f["title"],
                    accumulate_count=False,
                ):
                    recorded += 1
        except Exception as ex:  # noqa: BLE001
            _log.warning("sentry.poll_entry_failed", error=type(ex).__name__)
    _log.info("sentry.poll", mode=mode, scanned=scanned, recorded=recorded)
    return {"mode": mode, "scanned": scanned, "recorded": recorded}


_MIGRATED = False


def _migrate_once() -> None:
    """Encrypt any legacy plaintext Sentry secrets once per process."""
    global _MIGRATED
    if _MIGRATED:
        return
    _MIGRATED = True
    try:
        from webhooks.integrations import migrate_plaintext_secrets
        migrate_plaintext_secrets()
    except Exception as e:  # noqa: BLE001 — never block polling on the migration
        _log.warning("sentry.secret_migration_failed", error=type(e).__name__)


def load_sentry_entries() -> list[dict]:
    """Read connected Sentry integrations from the DB into poll entries. The token
    lives in integrations.secret; org/project/host/tenant_id in integrations.extra.
    Never raises."""
    import json
    entries: list[dict] = []
    try:
        _migrate_once()
        import db
        with db.get_cursor() as cur:
            cur.execute("SELECT external_key, project_id, secret, extra "
                        "FROM integrations WHERE platform = 'sentry'")
            rows = cur.fetchall()
        for r in rows:
            r = dict(r)
            extra = r.get("extra") or {}
            if isinstance(extra, str):
                try:
                    extra = json.loads(extra)
                except Exception as e:  # noqa: BLE001
                    _log.debug("sentry.extra_parse_failed", error=type(e).__name__)
                    extra = {}
            from security.secret_box import decrypt
            entries.append({
                "project_id": r.get("project_id") or r.get("external_key") or "",
                "token": decrypt(r.get("secret")),
                "org": extra.get("org"),
                "project": extra.get("project"),
                "host": extra.get("host"),
                "tenant_id": extra.get("tenant_id") or "",
            })
    except Exception as e:  # noqa: BLE001
        _log.warning("sentry.load_entries_failed", error=type(e).__name__)
    return entries


def run_poll_cycle() -> dict:
    """One poll across all Sentry-connected projects. Respects sentry-ingest.
    SYNCHRONOUS (httpx.Client) — call via asyncio.to_thread. Never raises."""
    if ingest_mode() == "off":
        return {"mode": "off", "scanned": 0, "recorded": 0, "skipped": "mode_off"}
    try:
        return poll_entries(load_sentry_entries())
    except Exception as e:  # noqa: BLE001
        _log.warning("sentry.poll_cycle_failed", error=type(e).__name__)
        return {"mode": ingest_mode(), "scanned": 0, "recorded": 0, "error": type(e).__name__}


__all__ = [
    "ingest_mode", "issue_to_fields", "validate_token", "fetch_issues",
    "poll_entries", "load_sentry_entries", "run_poll_cycle",
]
