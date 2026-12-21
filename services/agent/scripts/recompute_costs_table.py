"""scripts/recompute_costs_table.py — recompute amount_cents on every
historical `costs` row using the current pricing.py table.

Why this exists: the 1¢-floor bug + missing-model prices made the
historical ledger 30× over-reported. After we fix pricing.py
(2026-05-15 Phase 1) every NEW row charges correctly, but old rows
still show the buggy numbers. This script fixes the historical view
so the admin dashboard's "spend in the last X days" reflects reality.

Idempotent: run as many times as you like; each run recomputes from
the persisted token counts. Tokens are immutable history; pricing
table drift is the only thing the script reacts to.

DRY-RUN by default — pass --apply to actually write.

Usage (inside the agent container):

    # Preview the change
    docker exec current-agent-1 python /app/scripts/recompute_costs_table.py

    # Apply
    docker exec current-agent-1 python /app/scripts/recompute_costs_table.py --apply

    # Apply only to rows from a specific date range
    docker exec current-agent-1 python /app/scripts/recompute_costs_table.py --apply --since 2026-05-01
"""
from __future__ import annotations

import argparse
import os
import sys


def _setup_path() -> None:
    """Make `import db` + `from cost.pricing import price_for_model` work
    when this script is run from /app or from the repo root."""
    here = os.path.dirname(os.path.abspath(__file__))
    agent_root = os.path.dirname(here)
    if agent_root not in sys.path:
        sys.path.insert(0, agent_root)


def main() -> int:
    _setup_path()
    parser = argparse.ArgumentParser(description="Recompute costs.amount_cents from token counts + current pricing")
    parser.add_argument("--apply", action="store_true",
                        help="Actually UPDATE rows. Without this it's a dry-run preview.")
    parser.add_argument("--since", type=str, default="",
                        help="Only touch rows with ts >= this date (YYYY-MM-DD).")
    parser.add_argument("--batch-size", type=int, default=500)
    args = parser.parse_args()

    import db
    from cost.meter import _cents_from_tokens

    where = []
    params: list = []
    if args.since:
        where.append("ts >= %s::date")
        params.append(args.since)
    # Only touch kind='tokens' rows — preview/build/smoke charges aren't
    # token-based, recomputing would zero them out incorrectly.
    where.append("kind = 'tokens'")
    where_sql = " AND ".join(where)

    with db.get_cursor() as cur:
        cur.execute(f"SELECT COUNT(*) AS n FROM costs WHERE {where_sql}", params)
        total = cur.fetchone()["n"]

    print(f"[recompute] {total} 'tokens' rows match the filter")
    if total == 0:
        return 0

    changed = 0
    delta_cents = 0
    seen_models: dict[str, tuple[int, int]] = {}  # model → (old, new) totals

    offset = 0
    while True:
        with db.get_cursor() as cur:
            cur.execute(
                f"""
                SELECT id, model, amount_cents,
                       COALESCE(input_tokens, 0)        AS input_tokens,
                       COALESCE(output_tokens, 0)       AS output_tokens,
                       COALESCE(cache_read_tokens, 0)   AS cache_read_tokens,
                       COALESCE(cache_write_tokens, 0)  AS cache_write_tokens
                FROM costs
                WHERE {where_sql}
                ORDER BY id
                LIMIT %s OFFSET %s
                """,
                params + [args.batch_size, offset],
            )
            rows = cur.fetchall() or []

        if not rows:
            break

        # Re-compute and stage updates.
        updates: list[tuple[int, str]] = []  # (new_cents, id)
        for r in rows:
            old = int(r["amount_cents"] or 0)
            new = _cents_from_tokens(
                model=r["model"] or "",
                input_tokens=int(r["input_tokens"]),
                output_tokens=int(r["output_tokens"]),
                cache_read_tokens=int(r["cache_read_tokens"]),
                cache_write_tokens=int(r["cache_write_tokens"]),
            )
            if new != old:
                changed += 1
                delta_cents += (new - old)
                mt = seen_models.setdefault(r["model"] or "?", (0, 0))
                seen_models[r["model"] or "?"] = (mt[0] + old, mt[1] + new)
                updates.append((new, r["id"]))

        if args.apply and updates:
            with db.get_cursor() as cur:
                for new, rid in updates:
                    cur.execute(
                        "UPDATE costs SET amount_cents = %s WHERE id = %s",
                        (new, rid),
                    )

        offset += args.batch_size
        if offset % 5000 == 0 or offset >= total:
            print(f"[recompute] scanned {min(offset, total)}/{total} "
                  f"(changed so far: {changed})")

    # Summary
    print()
    print("=" * 80)
    print(f"Rows scanned:  {total}")
    print(f"Rows changed:  {changed}")
    print(f"Total delta:   {delta_cents:+d} cents  (${delta_cents/100:+.2f})")
    print("=" * 80)
    print()
    print(f"{'model':50s} | {'old_$':>10s} | {'new_$':>10s} | {'delta':>10s}")
    print("-" * 90)
    for m, (old_t, new_t) in sorted(seen_models.items(), key=lambda x: -abs(x[1][0] - x[1][1]))[:20]:
        print(f"  {m[:48]:48s} | ${old_t/100:>8.2f} | ${new_t/100:>8.2f} | ${(new_t-old_t)/100:>+8.2f}")
    print()
    if args.apply:
        print("✅ Applied. Old amount_cents overwritten.")
    else:
        print("ℹ️  DRY RUN. Re-run with --apply to commit.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
