"""Haiku 5.5 price catch-up job (alembic 103 companion) — idempotent.

Alembic 103 recomputes every Haiku 5.5 costs row at predeploy time, but the
OLD containers keep writing rows at the $3/$15 fallback until the new image
takes over. Run this once after the deploy to re-price that gap with the SAME
math (103.amounts). Touches only costs.amount_micros / amount_cents of Haiku
5.5 token rows whose value differs; batches of 1000, lock_timeout 3s with
retries, statement_timeout 60s. Prints counts and $ totals only.

    docker exec -w /app current-agent-1 python scripts/backfill_haiku55_prices.py [--dry-run]
"""
from __future__ import annotations

import importlib.util
import os
import pathlib
import sys
import time

_MIG = pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions" / "103_haiku55_official_price.py"


def _mig():
    spec = importlib.util.spec_from_file_location("mig103", _MIG)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)  # type: ignore[union-attr]
    return m


def plan(rows, amounts) -> list[tuple[int, int, int]]:
    """Pure: [(id, in, out, cr, cw, micros, cents)] → [(id, new_micros, new_cents)] that differ."""
    out = []
    for rid, i, o, cr, cw, old_m, old_c in rows:
        m, c = amounts(i, o, cr, cw)
        if old_m != m or old_c != c:
            out.append((int(rid), int(m), int(c)))
    return out


def main(argv: list[str]) -> int:
    import psycopg2  # noqa: PLC0415
    dry = "--dry-run" in argv
    mig = _mig()
    conn = psycopg2.connect(os.environ["DATABASE_URL"],
                            options="-c lock_timeout=3s -c statement_timeout=60s")
    conn.autocommit = True
    cur = conn.cursor()

    def totals(label):
        cur.execute("SELECT COUNT(*), COALESCE(SUM(amount_micros), 0) FROM costs WHERE model ILIKE %s",
                    (mig._MODEL_LIKE,))
        n, s = cur.fetchone()
        print(f"[haiku55] {label}: rows={n} usd={int(s) / 1e6:.4f}", flush=True)

    totals("before")
    cur.execute("SELECT id FROM costs WHERE model ILIKE %s ORDER BY id", (mig._MODEL_LIKE,))
    ids = [r[0] for r in cur.fetchall()]
    changed = 0
    for n in range(0, len(ids), mig._BATCH):
        cur.execute("SELECT id, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, "
                    "amount_micros, amount_cents FROM costs WHERE id = ANY(%s) AND model ILIKE %s "
                    "AND kind = 'tokens'", (ids[n:n + mig._BATCH], mig._MODEL_LIKE))
        upd = plan(cur.fetchall(), mig.amounts)
        if upd and not dry:
            for attempt in range(5):
                try:
                    cur.execute("UPDATE costs SET amount_micros = v.m, amount_cents = v.c FROM "
                                "unnest(%s::bigint[], %s::bigint[], %s::bigint[]) AS v(id, m, c) "
                                "WHERE costs.id = v.id",
                                ([u[0] for u in upd], [u[1] for u in upd], [u[2] for u in upd]))
                    break
                except psycopg2.errors.LockNotAvailable:
                    time.sleep(1.5 * (attempt + 1))
            else:
                print("[haiku55] gave up on a batch after 5 lock timeouts", flush=True)
                return 1
        changed += len(upd)
        time.sleep(0.1)
    print(f"[haiku55] candidates={len(ids)} {'would_update' if dry else 'updated'}={changed}", flush=True)
    totals("after")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
