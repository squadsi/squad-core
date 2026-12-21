"""scripts/backfill_spec_timestamps.py — R5.5 history backfill for
specs.started_at / finished_at / pr_opened_at (alembic 089).

Source of truth: session_events (v2/orchestration/transitions.py writes one
`spec.transition` / `milestone.transition` row per state change, since 2026-05-02):

  started_at    MIN(ts) of spec.transition  to_state = 'executing'
  finished_at   MAX(ts) of spec.transition  to_state ∈ SPEC_TERMINAL
                (only for specs whose CURRENT state is terminal)
  pr_opened_at  MIN(ts) of milestone.transition to_state = 'complete' for the
                spec's milestones that carry a pr_url (APPROXIMATION: the PR
                is opened at/just after the milestone completes)
  merged_at     NOT backfilled — no merge record exists in the DB (GitHub is
                the only source); stamped live from 089 on.

Safety: only fills NULL columns (never overwrites a live stamp), never touches
updated_at, batches of --batch spec ids per transaction, lock_timeout 2s and
statement_timeout 5s per batch, dry-run unless --apply.

Usage (inside the agent container):
    python scripts/backfill_spec_timestamps.py            # dry run: counts only
    python scripts/backfill_spec_timestamps.py --apply    # write
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

TERMINAL = (
    "completed", "partial_success", "failed", "cancelled", "expired",
    "rejected", "generation_failed", "no_changes_needed", "completed_unverified",
)

# One CTE per column; each UPDATE restricted to an explicit id batch.
SQL_STARTED = """
UPDATE specs s SET started_at = x.ts
FROM (SELECT payload->>'entity_id' AS spec_id, MIN(ts) AS ts
        FROM session_events
       WHERE event_type = 'spec.transition' AND payload->>'to_state' = 'executing'
         AND payload->>'entity_id' = ANY(%(ids)s)
       GROUP BY 1) x
WHERE s.id = x.spec_id AND s.started_at IS NULL
"""
SQL_FINISHED = """
UPDATE specs s SET finished_at = x.ts
FROM (SELECT payload->>'entity_id' AS spec_id, MAX(ts) AS ts
        FROM session_events
       WHERE event_type = 'spec.transition' AND payload->>'to_state' = ANY(%(terminal)s)
         AND payload->>'entity_id' = ANY(%(ids)s)
       GROUP BY 1) x
WHERE s.id = x.spec_id AND s.finished_at IS NULL AND s.state = ANY(%(terminal)s)
"""
SQL_PR_OPENED = """
UPDATE specs s SET pr_opened_at = x.ts
FROM (SELECT t.spec_id AS spec_id, MIN(e.ts) AS ts
        FROM milestones m
        JOIN todos t ON t.id = m.todo_id
        JOIN session_events e
          ON e.event_type = 'milestone.transition'
         AND e.payload->>'entity_id' = m.id
         AND e.payload->>'to_state' = 'complete'
       WHERE COALESCE(m.pr_url, '') <> ''
         AND t.spec_id = ANY(%(ids)s)
       GROUP BY 1) x
WHERE s.id = x.spec_id AND s.pr_opened_at IS NULL
"""
STEPS = (("started_at", SQL_STARTED), ("finished_at", SQL_FINISHED),
         ("pr_opened_at", SQL_PR_OPENED))


def batches(ids: list[str], size: int):
    size = max(1, int(size))
    for i in range(0, len(ids), size):
        yield ids[i:i + size]


def run(conn, *, apply: bool, batch: int = 200) -> dict:
    """Returns {column: rows} (would-be rows in dry run). Each batch is its
    own transaction; dry run rolls every batch back."""
    totals = {name: 0 for name, _ in STEPS}
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM specs ORDER BY id")
        ids = [r[0] for r in cur.fetchall()]
    conn.commit()
    for chunk in batches(ids, batch):
        with conn.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout = '2s'")
            cur.execute("SET LOCAL statement_timeout = '5s'")
            for name, sql in STEPS:
                cur.execute(sql, {"ids": chunk, "terminal": list(TERMINAL)})
                totals[name] += cur.rowcount or 0
        if apply:
            conn.commit()
        else:
            conn.rollback()
    totals["specs_scanned"] = len(ids)
    return totals


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--apply", action="store_true", help="write (default: dry run)")
    ap.add_argument("--batch", type=int, default=200)
    a = ap.parse_args(argv)
    import psycopg2  # noqa: PLC0415
    conn = psycopg2.connect(os.environ["DATABASE_URL"])
    try:
        totals = run(conn, apply=a.apply, batch=a.batch)
    finally:
        conn.close()
    mode = "APPLIED" if a.apply else "DRY-RUN (rolled back)"
    sys.stdout.write(f"{mode} {totals}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
