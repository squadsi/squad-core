"""Customer streaming — durable store + ATOMIC per-spec seq (P1 step 2).

Persists curated `CustomerEvent`s to `customer_events`, assigning a per-spec
monotonic `seq` ATOMICALLY via an upsert-and-bump (`INSERT … ON CONFLICT DO
UPDATE … RETURNING`). This single round-tripped statement is row-locked, so
parallel todos + multiple workers cannot race it — unlike an in-memory
counter or `MAX(seq)+1`.

The durable log is what makes the rest possible:
  * chat catch-up after a deploy/restart (`latest()` → one collapsed
    message),
  * web SSE replay (`events_since(after_seq)`),
  * zombie visibility (no new row for N min ⇒ surface "still working").

Every function NEVER raises into the caller — streaming persistence must
never break a spec. Failures return None/[] and are swallowed.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from typing import Optional

import db as _db
from v2.streaming.curate import CustomerEvent


def _cell(row, key, idx):
    """Read a column from a dict-cursor row or a tuple row."""
    if isinstance(row, dict):
        return row.get(key)
    return row[idx]


def _alloc_seq(cur, tenant_id: str, spec_ref: str) -> int:
    """Atomically allocate the next per-spec seq (upsert + bump under the
    row lock). Returns 1 for the first event of a spec."""
    cur.execute(
        """
        INSERT INTO spec_stream_state (spec_ref, tenant_id, next_seq)
        VALUES (%s, %s, 1)
        ON CONFLICT (spec_ref) DO UPDATE
            SET next_seq = spec_stream_state.next_seq + 1,
                updated_at = now()
        RETURNING next_seq
        """,
        (spec_ref, tenant_id),
    )
    row = cur.fetchone()
    return int(_cell(row, "next_seq", 0))


def persist_event(
    tenant_id: str, spec_ref: str, draft: CustomerEvent,
) -> Optional[CustomerEvent]:
    """Allocate seq, stamp `at`, insert, and return the event with both set.
    None on any failure (never breaks the spec)."""
    if not draft or not spec_ref or not tenant_id:
        return None
    try:
        si = draft.step.get("i") if isinstance(draft.step, dict) else None
        sn = draft.step.get("n") if isinstance(draft.step, dict) else None
        at = datetime.now(timezone.utc).isoformat()
        with _db.get_cursor() as cur:
            seq = _alloc_seq(cur, tenant_id, spec_ref)
            cur.execute(
                """
                INSERT INTO customer_events
                    (tenant_id, spec_ref, seq, phase, label, level, pct,
                     step_i, step_n, at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (tenant_id, spec_ref, seq, draft.phase, draft.label,
                 draft.level, draft.pct, si, sn, at),
            )
        return replace(draft, seq=seq, at=at)
    except Exception:
        return None


def _row_to_event(spec_ref: str, r) -> CustomerEvent:
    si = _cell(r, "step_i", 5)
    sn = _cell(r, "step_n", 6)
    step = {"i": si, "n": sn} if si is not None and sn is not None else None
    at = _cell(r, "at", 7)
    return CustomerEvent(
        spec_ref=spec_ref,
        seq=int(_cell(r, "seq", 0)),
        phase=str(_cell(r, "phase", 1)),
        label=str(_cell(r, "label", 2)),
        level=str(_cell(r, "level", 3) or "info"),
        pct=_cell(r, "pct", 4),
        step=step,
        at=str(at) if at is not None else "",
    )


def events_since(
    tenant_id: str, spec_ref: str, after_seq: int = 0, limit: int = 200,
) -> list[CustomerEvent]:
    """Replay (web SSE): all events for this spec with seq > after_seq, in
    order. Tenant-scoped. [] on failure."""
    if not tenant_id or not spec_ref:
        return []
    out: list[CustomerEvent] = []
    try:
        with _db.get_cursor() as cur:
            cur.execute(
                """
                SELECT seq, phase, label, level, pct, step_i, step_n, at
                FROM customer_events
                WHERE tenant_id = %s AND spec_ref = %s AND seq > %s
                ORDER BY seq ASC LIMIT %s
                """,
                (tenant_id, spec_ref, int(after_seq), int(limit)),
            )
            for r in cur.fetchall() or []:
                out.append(_row_to_event(spec_ref, r))
    except Exception:
        return []
    return out


def latest(tenant_id: str, spec_ref: str) -> Optional[CustomerEvent]:
    """Chat catch-up: the CURRENT collapsed state (highest seq) — NOT the
    historical sequence (you can't replay a chat thread without re-sending).
    None on failure / no events."""
    if not tenant_id or not spec_ref:
        return None
    try:
        with _db.get_cursor() as cur:
            cur.execute(
                """
                SELECT seq, phase, label, level, pct, step_i, step_n, at
                FROM customer_events
                WHERE tenant_id = %s AND spec_ref = %s
                ORDER BY seq DESC LIMIT 1
                """,
                (tenant_id, spec_ref),
            )
            r = cur.fetchone()
        return _row_to_event(spec_ref, r) if r else None
    except Exception:
        return None


__all__ = ["persist_event", "events_since", "latest"]
