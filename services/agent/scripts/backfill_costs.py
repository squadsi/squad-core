"""scripts/backfill_costs.py — recompute cost_usd on every historical row.

Run once after deploying the cost-tracking feature so the admin Costs
panel can show pre-existing data alongside new rows. Re-runnable: it
just overwrites cost_usd from the current model_pricing rates.

Usage (inside the agent container):

    sudo docker exec current-agent-1 python /app/scripts/backfill_costs.py

Tables backfilled:
  1. token_usage    — agentic-stage rows (analysis/planning/execution)
  2. llm_decisions  — brain/gate/routing rows

Also derives session_id / spec_id / tenant_id on token_usage rows where
those columns were added in 2026-04 — joins through v2_sessions when the
phone/timestamp match.
"""
from __future__ import annotations

import os
import sys

# When run via `docker exec ... python /app/scripts/backfill_costs.py`
# the working dir is /app and `db` lives at /app/db.py.
sys.path.insert(0, "/app")

import db  # noqa: E402


def backfill_token_usage() -> int:
    """Recompute cost_usd on every token_usage row."""
    pricing = db._load_pricing()
    print(f"[backfill] loaded {len(pricing)} pricing rows")
    total = 0
    updated = 0
    skipped_unknown_model = set()
    with db.get_cursor() as cur:
        cur.execute(
            "SELECT id, model, input_tokens, output_tokens FROM token_usage "
            "ORDER BY id"
        )
        rows = cur.fetchall()
    for r in rows:
        total += 1
        cost = db.compute_cost_usd(
            r["model"], r["input_tokens"], r["output_tokens"]
        )
        if cost <= 0:
            # Either zero tokens or unknown model. Track unknowns so we
            # can extend model_pricing.
            key = (r["model"] or "").split("/", 1)[-1]
            if key and key not in pricing:
                skipped_unknown_model.add(key)
            continue
        with db.get_cursor() as cur2:
            cur2.execute(
                "UPDATE token_usage SET cost_usd = %s WHERE id = %s",
                (float(cost), r["id"]),
            )
        updated += 1
    print(
        f"[backfill] token_usage: scanned={total}  updated={updated}"
    )
    if skipped_unknown_model:
        print(
            f"[backfill] WARN unknown models in token_usage (no pricing): "
            f"{sorted(skipped_unknown_model)}"
        )
    return updated


def backfill_llm_decisions() -> int:
    """Recompute cost_usd on every llm_decisions row."""
    total = 0
    updated = 0
    skipped = set()
    with db.get_cursor() as cur:
        cur.execute(
            "SELECT id, model, input_tokens, output_tokens FROM llm_decisions "
            "ORDER BY id"
        )
        rows = cur.fetchall()
    for r in rows:
        total += 1
        cost = db.compute_cost_usd(
            r["model"], r["input_tokens"], r["output_tokens"]
        )
        if cost <= 0:
            key = (r["model"] or "").split("/", 1)[-1]
            if key:
                skipped.add(key)
            continue
        with db.get_cursor() as cur2:
            cur2.execute(
                "UPDATE llm_decisions SET cost_usd = %s WHERE id = %s",
                (float(cost), r["id"]),
            )
        updated += 1
    print(
        f"[backfill] llm_decisions: scanned={total}  updated={updated}"
    )
    if skipped:
        print(
            f"[backfill] WARN unknown models in llm_decisions: "
            f"{sorted(skipped)}"
        )
    return updated


def derive_token_usage_session_links() -> int:
    """Best-effort: where token_usage.session_id is empty but phone matches
    exactly one v2_sessions row created within ±1h of the token_usage row,
    set session_id, spec_id, and tenant_id from that session."""
    with db.get_cursor() as cur:
        cur.execute(
            """
            UPDATE token_usage tu
               SET session_id = sub.session_id,
                   spec_id    = sub.spec_id,
                   tenant_id  = sub.tenant_id
              FROM (
                SELECT tu2.id AS tu_id,
                       s.id AS session_id,
                       COALESCE(s.data->>'spec_id', '') AS spec_id,
                       COALESCE(s.tenant_id, '')       AS tenant_id
                  FROM token_usage tu2
                  JOIN v2_sessions s
                    ON s.phone = tu2.phone
                   AND s.created_at BETWEEN tu2.created_at - INTERVAL '1 hour'
                                        AND tu2.created_at + INTERVAL '1 hour'
                 WHERE tu2.session_id = ''
                   AND tu2.phone <> ''
              ) AS sub
             WHERE tu.id = sub.tu_id
            """
        )
        rc = cur.rowcount
    print(f"[backfill] token_usage session_id derived: {rc}")
    return rc


def main() -> None:
    print(f"[backfill] DATABASE_URL set: {bool(os.environ.get('DATABASE_URL'))}")
    backfill_token_usage()
    backfill_llm_decisions()
    derive_token_usage_session_links()
    print("[backfill] done")


if __name__ == "__main__":
    main()
