"""inbox/store.py — SQL for the durable inbound inbox (alembic 099).

Small functions on purpose: inbox.core reaches them through `STORE` and the
tests swap in an in-memory fake with the same surface. Every statement runs
in its own short transaction under lock/statement timeouts so the webhook ack
path (one INSERT) can never stall behind a lock.
"""
from __future__ import annotations

from typing import Any

_TIMEOUTS = ("SET LOCAL lock_timeout = '1s'", "SET LOCAL statement_timeout = '2s'")
_PENDING = "status IN ('received', 'processing')"
# A row is replayable when never claimed (received, past the live grace) or
# when its claim went stale (the owner died — heartbeats refresh claimed_at).
_REPLAYABLE = (
    "((status = 'received' AND received_at < now() - make_interval(secs => %(after)s)) "
    " OR (status = 'processing' AND claimed_at < now() - make_interval(secs => %(stale)s)))"
)


def _q(sql: str, params: Any = (), fetch: str = "") -> Any:
    import db  # noqa: PLC0415 — lazy: no DB import at module load (unit tests)
    with db.get_cursor() as cur:
        for s in _TIMEOUTS:
            cur.execute(s)
        cur.execute(sql, params)
        if fetch == "one":
            r = cur.fetchone()
            return dict(r) if r else None
        if fetch == "all":
            return [dict(r) for r in cur.fetchall()]
        return cur.rowcount


class PgStore:
    def insert(self, provider: str, kind: str, key: str, tenant_ref: str, chat_key: str,
               payload: str | None, status: str) -> int | None:
        """New row id, or None when (provider, key) already exists."""
        r = _q("INSERT INTO inbound_events (provider, kind, dedupe_key, tenant_ref, chat_key, "
               "payload, status, attempts, claimed_at) VALUES (%s, %s, %s, %s, %s, %s, %s, "
               "CASE WHEN %s = 'processing' THEN 1 ELSE 0 END, "
               "CASE WHEN %s = 'processing' THEN now() END) "
               "ON CONFLICT (provider, dedupe_key) DO NOTHING RETURNING id",
               (provider, kind, key, tenant_ref or None, chat_key or None, payload, status,
                status, status), fetch="one")
        return int(r["id"]) if r else None

    def lookup(self, provider: str, key: str, stale_s: int) -> dict | None:
        return _q("SELECT id, status, (status = 'processing' AND claimed_at < now() - "
                  "make_interval(secs => %s)) AS stale FROM inbound_events "
                  "WHERE provider = %s AND dedupe_key = %s", (stale_s, provider, key), fetch="one")

    def claim(self, row_id: int, stale_s: int, max_attempts: int, after_s: int = 0) -> bool:
        """received → processing (or take over a stale claim). Atomic: exactly
        one caller wins, across uvicorn workers."""
        return bool(_q("UPDATE inbound_events SET status = 'processing', claimed_at = now(), "
                       "attempts = attempts + 1 WHERE id = %(id)s AND attempts < %(max)s AND ("
                       "status = 'received' OR (status = 'processing' AND claimed_at < now() - "
                       "make_interval(secs => %(stale)s)))",
                       {"id": int(row_id), "max": max_attempts, "stale": stale_s}))

    def heartbeat(self, row_id: int) -> None:
        _q("UPDATE inbound_events SET claimed_at = now() WHERE id = %s AND status = 'processing'",
           (int(row_id),))

    def release(self, row_id: int) -> None:
        """A live owner gave up (handler error): back to received so the
        sender's retry (or the replayer, when a payload exists) can claim it."""
        _q("UPDATE inbound_events SET status = 'received', claimed_at = NULL "
           "WHERE id = %s AND status = 'processing'", (int(row_id),))

    def done(self, row_id: int) -> bool:
        return bool(_q("UPDATE inbound_events SET status = 'done', processed_at = now(), "
                       "payload = NULL WHERE id = %s AND status <> 'done'", (int(row_id),)))

    def fail(self, row_id: int, error: str) -> None:
        _q("UPDATE inbound_events SET status = 'failed', processed_at = now(), payload = NULL, "
           "last_error = %s WHERE id = %s AND status <> 'done'", ((error or "")[:300], int(row_id)))

    def pending(self, after_s: int, stale_s: int, max_age_s: int, max_attempts: int,
                limit: int) -> list[dict]:
        return _q("SELECT id, provider, kind, chat_key, payload FROM inbound_events WHERE "
                  + _REPLAYABLE + " AND payload IS NOT NULL AND attempts < %(max)s "
                  "AND received_at > now() - make_interval(secs => %(age)s) "
                  "ORDER BY id LIMIT %(lim)s",
                  {"after": after_s, "stale": stale_s, "max": max_attempts, "age": max_age_s,
                   "lim": limit}, fetch="all") or []

    def older_in_chat(self, chat_key: str, before_id: int, stale_s: int, max_age_s: int,
                      max_attempts: int, limit: int = 20) -> list[dict]:
        """Unfinished, claimable rows of the same chat that arrived earlier."""
        return _q("SELECT id, provider, kind, chat_key, payload FROM inbound_events WHERE "
                  "chat_key = %(chat)s AND id < %(id)s AND " + _PENDING + " AND ("
                  "status = 'received' OR claimed_at < now() - make_interval(secs => %(stale)s)) "
                  "AND payload IS NOT NULL AND attempts < %(max)s "
                  "AND received_at > now() - make_interval(secs => %(age)s) "
                  "ORDER BY id LIMIT %(lim)s",
                  {"chat": chat_key, "id": int(before_id), "stale": stale_s, "max": max_attempts,
                   "age": max_age_s, "lim": limit}, fetch="all") or []

    def expire(self, max_age_s: int, stale_s: int, max_attempts: int) -> int:
        """Give up on rows too old to replay, or out of attempts (→ failed)."""
        return int(_q("UPDATE inbound_events SET status = 'failed', processed_at = now(), "
                      "payload = NULL, last_error = CASE WHEN attempts >= %(max)s "
                      "THEN 'attempts_exhausted' ELSE 'expired' END WHERE " + _PENDING + " AND ("
                      "received_at < now() - make_interval(secs => %(age)s) OR (attempts >= %(max)s "
                      "AND (status = 'received' OR claimed_at < now() - make_interval(secs => %(stale)s))))",
                      {"age": max_age_s, "max": max_attempts, "stale": stale_s}) or 0)

    def prune(self, retention_days: int) -> int:
        return int(_q("DELETE FROM inbound_events WHERE received_at < now() - "
                      "make_interval(days => %s) AND status IN ('done', 'failed')",
                      (retention_days,)) or 0)

    def stats(self, older_than_s: int, window_s: int) -> dict:
        """backlog = unfinished rows older than older_than_s, per provider;
        failed = rows that failed in the last window_s."""
        rows = _q("SELECT provider, count(*) FILTER (WHERE " + _PENDING + " AND received_at < now() "
                  "- make_interval(secs => %(old)s)) AS backlog, count(*) FILTER (WHERE status = "
                  "'failed' AND processed_at > now() - make_interval(secs => %(win)s)) AS failed "
                  "FROM inbound_events WHERE received_at > now() - make_interval(days => 2) "
                  "GROUP BY provider", {"old": older_than_s, "win": window_s}, fetch="all") or []
        return {r["provider"]: {"backlog": int(r["backlog"]), "failed": int(r["failed"])} for r in rows}

