"""inbox/memstore.py — in-memory twin of inbox.store.PgStore.

Same surface and semantics (UNIQUE (provider, dedupe_key), atomic claims,
stale-claim takeover, expiry, prune) for unit tests and DB-less dev runs.
`now` is injectable so tests can move time (a restart that lasted minutes).
"""
from __future__ import annotations

import threading
import time
from typing import Callable

_PENDING = ("received", "processing")


class MemStore:
    def __init__(self, now: Callable[[], float] = time.time):
        self.now = now
        self.rows: dict[int, dict] = {}
        self._keys: dict[tuple[str, str], int] = {}
        self._seq = 0
        self._lock = threading.Lock()
        self.fail_inserts = False            # simulate the DB being down

    # ── helpers ────────────────────────────────────────────────────────
    def _stale(self, r: dict, stale_s: int) -> bool:
        return r["status"] == "processing" and (r["claimed_at"] or 0) < self.now() - stale_s

    def _view(self, r: dict) -> dict:
        return {k: r[k] for k in ("id", "provider", "kind", "chat_key", "payload")}

    # ── PgStore surface ────────────────────────────────────────────────
    def insert(self, provider, kind, key, tenant_ref, chat_key, payload, status):
        if self.fail_inserts:
            raise ConnectionError("db down")
        with self._lock:
            if (provider, key) in self._keys:
                return None
            self._seq += 1
            now = self.now()
            self.rows[self._seq] = {
                "id": self._seq, "provider": provider, "kind": kind, "key": key,
                "tenant_ref": tenant_ref, "chat_key": chat_key or None, "payload": payload,
                "status": status, "attempts": 1 if status == "processing" else 0,
                "received_at": now, "claimed_at": now if status == "processing" else None,
                "processed_at": None, "last_error": None}
            self._keys[(provider, key)] = self._seq
            return self._seq

    def lookup(self, provider, key, stale_s):
        with self._lock:
            rid = self._keys.get((provider, key))
            if rid is None:
                return None
            r = self.rows[rid]
            return {"id": rid, "status": r["status"], "stale": self._stale(r, stale_s)}

    def claim(self, row_id, stale_s, max_attempts, after_s=0):
        with self._lock:
            r = self.rows.get(int(row_id))
            if not r or r["attempts"] >= max_attempts:
                return False
            if r["status"] == "received" or self._stale(r, stale_s):
                r.update(status="processing", claimed_at=self.now(), attempts=r["attempts"] + 1)
                return True
            return False

    def heartbeat(self, row_id):
        with self._lock:
            r = self.rows.get(int(row_id))
            if r and r["status"] == "processing":
                r["claimed_at"] = self.now()

    def release(self, row_id):
        with self._lock:
            r = self.rows.get(int(row_id))
            if r and r["status"] == "processing":
                r.update(status="received", claimed_at=None)

    def done(self, row_id):
        with self._lock:
            r = self.rows.get(int(row_id))
            if not r or r["status"] == "done":
                return False
            r.update(status="done", processed_at=self.now(), payload=None)
            return True

    def fail(self, row_id, error):
        with self._lock:
            r = self.rows.get(int(row_id))
            if r and r["status"] != "done":
                r.update(status="failed", processed_at=self.now(), payload=None,
                         last_error=(error or "")[:300])

    def _replayable(self, r, after_s, stale_s):
        return ((r["status"] == "received" and r["received_at"] < self.now() - after_s)
                or self._stale(r, stale_s))

    def pending(self, after_s, stale_s, max_age_s, max_attempts, limit):
        with self._lock:
            out = [self._view(r) for r in sorted(self.rows.values(), key=lambda r: r["id"])
                   if self._replayable(r, after_s, stale_s) and r["payload"] is not None
                   and r["attempts"] < max_attempts and r["received_at"] > self.now() - max_age_s]
            return out[:limit]

    def older_in_chat(self, chat_key, before_id, stale_s, max_age_s, max_attempts, limit=20):
        with self._lock:
            out = [self._view(r) for r in sorted(self.rows.values(), key=lambda r: r["id"])
                   if r["chat_key"] == chat_key and r["id"] < before_id
                   and (r["status"] == "received" or self._stale(r, stale_s))
                   and r["payload"] is not None and r["attempts"] < max_attempts
                   and r["received_at"] > self.now() - max_age_s]
            return out[:limit]

    def expire(self, max_age_s, stale_s, max_attempts):
        n = 0
        with self._lock:
            for r in self.rows.values():
                if r["status"] not in _PENDING:
                    continue
                old = r["received_at"] < self.now() - max_age_s
                spent = r["attempts"] >= max_attempts and (
                    r["status"] == "received" or self._stale(r, stale_s))
                if old or spent:
                    r.update(status="failed", processed_at=self.now(), payload=None,
                             last_error="attempts_exhausted" if r["attempts"] >= max_attempts
                             else "expired")
                    n += 1
        return n

    def prune(self, retention_days):
        with self._lock:
            cut = self.now() - retention_days * 86400
            gone = [i for i, r in self.rows.items()
                    if r["received_at"] < cut and r["status"] in ("done", "failed")]
            for i in gone:
                r = self.rows.pop(i)
                self._keys.pop((r["provider"], r["key"]), None)
            return len(gone)

    def stats(self, older_than_s, window_s):
        out: dict = {}
        with self._lock:
            for r in self.rows.values():
                s = out.setdefault(r["provider"], {"backlog": 0, "failed": 0})
                if r["status"] in _PENDING and r["received_at"] < self.now() - older_than_s:
                    s["backlog"] += 1
                if r["status"] == "failed" and (r["processed_at"] or 0) > self.now() - window_s:
                    s["failed"] += 1
        return out

