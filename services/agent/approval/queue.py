"""
approval/queue.py — Approval request queue backed by PostgreSQL.
"""
import json
import uuid
from datetime import datetime, timezone

from psycopg2.extras import Json

import db


def _row(row) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    if isinstance(d.get("payload"), str):
        d["payload"] = json.loads(d["payload"])
    if isinstance(d.get("result"), str):
        d["result"] = json.loads(d["result"])
    return d


# ── Public API ──────────────────────────────────────────────────────────

def create_request(requester: str, project_id: str, action: str, description: str, payload: dict) -> str:
    with db.get_cursor() as cur:
        cur.execute("""
            SELECT id FROM approvals
            WHERE status='pending' AND requester=%s AND project_id=%s AND action=%s
        """, (requester, project_id, action))
        existing = cur.fetchone()
        if existing:
            return existing["id"]

        rid = str(uuid.uuid4())[:8]
        cur.execute("""
            INSERT INTO approvals (id, requester, project_id, action, description, payload, status, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, 'pending', %s)
        """, (rid, requester, project_id, action, description,
              Json(payload), datetime.now(timezone.utc)))
        return rid


def get_request(rid: str) -> dict | None:
    with db.get_cursor() as cur:
        cur.execute("SELECT * FROM approvals WHERE id=%s", (rid,))
        return _row(cur.fetchone())


def update_status(rid: str, status: str, approver: str, result: dict = None):
    with db.get_cursor() as cur:
        cur.execute("""
            UPDATE approvals
            SET status=%s, approver=%s, resolved_at=%s, result=%s
            WHERE id=%s
        """, (status, approver, datetime.now(timezone.utc),
              Json(result) if result is not None else None, rid))


def get_pending() -> list[dict]:
    with db.get_cursor() as cur:
        cur.execute("SELECT * FROM approvals WHERE status='pending'")
        return [_row(r) for r in cur.fetchall()]


def find_by_pr_url(pr_url: str) -> dict | None:
    if not pr_url:
        return None
    pr_num = pr_url.rstrip("/").split("/")[-1]
    with db.get_cursor() as cur:
        cur.execute("SELECT * FROM approvals ORDER BY created_at DESC")
        for row in cur.fetchall():
            d = _row(row)
            stored = (d.get("payload") or {}).get("pr_url", "")
            if stored and (stored == pr_url or stored.rstrip("/").split("/")[-1] == pr_num):
                return d
            result = d.get("result") or {}
            if isinstance(result, dict):
                stored2 = result.get("pr_url", "")
                if stored2 and (stored2 == pr_url or stored2.rstrip("/").split("/")[-1] == pr_num):
                    return d
    return None


def update_field(rid: str, **fields):
    if not fields:
        return
    with db.get_cursor() as cur:
        cur.execute("SELECT * FROM approvals WHERE id=%s", (rid,))
        row = cur.fetchone()
        if not row:
            return
        d = _row(row)
        payload_keys = {"preview_url", "pending_preview", "preview_sent_at"}
        payload = d.get("payload") or {}
        for k, v in fields.items():
            if k in payload_keys:
                payload[k] = v
            else:
                d[k] = v
        d["payload"] = payload
        cur.execute("""
            UPDATE approvals SET payload=%s, status=%s, approver=%s, result=%s, resolved_at=%s
            WHERE id=%s
        """, (
            Json(d.get("payload", {})),
            d.get("status", "pending"),
            d.get("approver"),
            Json(d.get("result")) if d.get("result") is not None else None,
            d.get("resolved_at"),
            rid,
        ))


# Legacy compatibility shims
def _load() -> dict:
    with db.get_cursor() as cur:
        cur.execute("SELECT * FROM approvals")
        return {r["id"]: _row(r) for r in cur.fetchall()}


def _save(data: dict):
    for rid, item in data.items():
        with db.get_cursor() as cur:
            cur.execute("""
                INSERT INTO approvals
                    (id, requester, project_id, action, description, payload, status, approver, result, created_at, resolved_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (id) DO UPDATE SET
                    status=EXCLUDED.status, approver=EXCLUDED.approver,
                    result=EXCLUDED.result, resolved_at=EXCLUDED.resolved_at,
                    payload=EXCLUDED.payload
            """, (
                item.get("id", rid),
                item.get("requester", ""),
                item.get("project_id", ""),
                item.get("action", ""),
                item.get("description", ""),
                Json(item.get("payload", {})),
                item.get("status", "pending"),
                item.get("approver"),
                Json(item.get("result")) if item.get("result") is not None else None,
                item.get("created_at", datetime.now(timezone.utc)),
                item.get("resolved_at"),
            ))
