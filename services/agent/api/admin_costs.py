"""api/admin_costs.py — Bedrock cost monitor for Squad ops.

Mounted at /api/admin/cost/*. Operator-only (verify_super_admin).
Reads from the `costs` table — single source of truth for every LLM
completion (populated by cost/litellm_hook.py on every successful
litellm.completion via the `cost_control` snapshot pattern).

Pre-2026-05-01 this read from `token_usage` UNION `llm_decisions`,
which were two parallel cost-tracking tables that were:
  * duplicated effort (3 different writers per call site)
  * missing `cache_read_tokens` / `cache_write_tokens` columns, so
    the UI had no visibility into Anthropic prompt-cache savings
  * inconsistent on stage attribution — token_usage tagged stage on
    some calls only; llm_decisions used `task_type` (different name)

`costs` captures all of that uniformly. Migrating reduces duplication
without losing any visibility (and gains cache-savings reporting).

This is INTERNAL ops — customers never see this panel.
"""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

import db
from api.admin import verify_super_admin
from api.model_provider_field import require_provider
from api.ops_audit import audited

router = APIRouter(prefix="/api/admin/cost", tags=["admin-cost"])


# ─────────────────────────────────────────────────────────────────────
# Helpers — single source of truth: the `costs` table
# ─────────────────────────────────────────────────────────────────────


def _costs_sql(extra_where: str = "") -> str:
    """Build a SELECT against `costs` with the canonical column shape.

    Output columns (stable, used by every endpoint below):
      model, stage, spec_id, todo_id, tenant_id, project_id,
      input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
      cost_usd, created_at

    `stage` comes from metadata->>'stage' since stage isn't a top-level
    column in the costs table (only metadata is). cost_usd is derived
    from amount_cents/100 for backwards-compat with consumers.

    `extra_where` is appended verbatim — pass parameterised conditions
    via the caller's cursor.execute(params).
    """
    sql = """
        SELECT
            model,
            COALESCE(metadata->>'stage', '')          AS stage,
            COALESCE(spec_id, '')                      AS spec_id,
            COALESCE(todo_id, '')                      AS todo_id,
            COALESCE(tenant_id, '')                    AS tenant_id,
            COALESCE(project_id, '')                   AS project_id,
            COALESCE(input_tokens, 0)                  AS input_tokens,
            COALESCE(output_tokens, 0)                 AS output_tokens,
            COALESCE(cache_read_tokens, 0)             AS cache_read_tokens,
            COALESCE(cache_write_tokens, 0)            AS cache_write_tokens,
            -- Precise cost: prefer the un-rounded micro-dollar column
            -- (dollars×1e6, written since migration 070). Pre-070 rows have
            -- amount_micros=NULL → fall back to the rounded cents so historical
            -- totals are unchanged. This one expression makes EVERY rollup that
            -- reads _costs_sql (overview / spec / models / customer) precise —
            -- amount_cents rounded sub-cent calls to 0 and undercounted ~1.9x.
            COALESCE(
                amount_micros::numeric / 1000000,
                COALESCE(amount_cents, 0)::numeric / 100
            )                                          AS cost_usd,
            ts                                         AS created_at
        FROM costs
        WHERE kind = 'tokens'
    """
    if extra_where:
        # Caller's WHERE either continues the existing one or adds AND-chained
        # filters. We always have `kind='tokens'` baseline so the union with
        # additional filters is just AND-chained.
        if extra_where.lstrip().upper().startswith("WHERE"):
            sql += " AND " + extra_where.lstrip()[5:].lstrip()
        else:
            sql += " " + extra_where
    return sql


def _recorded_view() -> bool:
    """ops-cost-explorer on → ledger views also return the RECORDED amount
    (the UI shows it instead of today's re-pricing; cost audit 2026-11-12)."""
    return True


# ─────────────────────────────────────────────────────────────────────
# Endpoints
# ─────────────────────────────────────────────────────────────────────


@router.get("/spec/{spec_id}", dependencies=[Depends(verify_super_admin)])
def spec_detail(spec_id: str) -> dict[str, Any]:
    """Per-spec breakdown — every LLM call associated with one spec_id."""
    if not spec_id:
        raise HTTPException(status_code=400, detail="spec_id required")
    base_sql = _costs_sql("AND spec_id = %s")
    out: dict[str, Any] = {"spec_id": spec_id}
    with db.get_cursor() as cur:
        cur.execute(
            f"""
            SELECT COUNT(*)                       AS calls,
                   SUM(input_tokens)              AS in_tok,
                   SUM(output_tokens)             AS out_tok,
                   SUM(cache_read_tokens)         AS cache_read,
                   SUM(cost_usd)                  AS usd,
                   MIN(created_at)                AS first_call,
                   MAX(created_at)                AS last_call
              FROM ({base_sql}) AS u
            """,
            (spec_id,),
        )
        r = cur.fetchone() or {}
    from cost.pricing import cost_dollars
    in_tot = int(r.get("in_tok") or 0)
    out["totals"] = {
        "calls":       int(r.get("calls") or 0),
        "in_tokens":   in_tot,
        "out_tokens":  int(r.get("out_tok") or 0),
        "cache_read":  int(r.get("cache_read") or 0),
        "total_usd":   float(r.get("usd") or 0),  # legacy ledger
        "cache_pct":   (round(int(r.get("cache_read") or 0) * 100 / in_tot, 1)
                        if in_tot else 0.0),
        "first_call":  r["first_call"].isoformat() if r.get("first_call") else None,
        "last_call":   r["last_call"].isoformat() if r.get("last_call") else None,
    }
    # Per-stage / model — also compute real_dollars per (stage, model)
    # so the spec-detail row shows accurate sub-cent figures.
    with db.get_cursor() as cur:
        cur.execute(
            f"""
            SELECT stage, model, COUNT(*) AS calls,
                   SUM(input_tokens)       AS in_tok,
                   SUM(output_tokens)      AS out_tok,
                   SUM(cache_read_tokens)  AS cache_read,
                   SUM(cache_write_tokens) AS cache_write,
                   SUM(cost_usd)           AS usd
              FROM ({base_sql}) AS u
             GROUP BY stage, model
             ORDER BY stage, usd DESC NULLS LAST
            """,
            (spec_id,),
        )
        total_real_spec = 0.0
        rows_by_sm = []
        for r in cur.fetchall():
            rd = cost_dollars(
                r["model"] or "",
                int(r["in_tok"] or 0),
                int(r["out_tok"] or 0),
                int(r["cache_read"] or 0),
                int(r["cache_write"] or 0),
            )
            total_real_spec += rd
            rows_by_sm.append({
                "stage": r["stage"], "model": r["model"],
                "calls": int(r["calls"]),
                "in_tokens":  int(r["in_tok"] or 0),
                "out_tokens": int(r["out_tok"] or 0),
                "cache_read": int(r["cache_read"] or 0),
                "usd": float(r["usd"] or 0),                    # recorded (amount_micros)
                "real_dollars": round(rd, 6),                   # re-priced at TODAY's rates
            })
            if _recorded_view():
                rows_by_sm[-1]["recorded_usd"] = round(float(r["usd"] or 0), 6)
        out["by_stage_model"] = rows_by_sm
        out["totals"]["real_dollars"] = round(total_real_spec, 6)

    # Spec metadata for header
    with db.get_cursor() as cur:
        cur.execute(
            "SELECT s.id, s.user_message, s.state, s.created_at, "
            "       v.tenant_id, v.phone "
            "FROM specs s LEFT JOIN v2_sessions v ON s.session_id = v.id "
            "WHERE s.id = %s",
            (spec_id,),
        )
        r = cur.fetchone()
    out["spec"] = dict(r) if r else None
    if out["spec"] and out["spec"].get("created_at"):
        out["spec"]["created_at"] = out["spec"]["created_at"].isoformat()
    return out


@router.get("/models", dependencies=[Depends(verify_super_admin)])
def model_comparison(days: int = 30) -> list[dict[str, Any]]:
    """Per-model summary used by the Models tab."""
    days = max(1, min(int(days), 365))
    base_sql = _costs_sql(f"AND ts > NOW() - INTERVAL '{days} days'")
    with db.get_cursor() as cur:
        cur.execute(
            f"""
            SELECT model,
                   COUNT(*)                       AS calls,
                   SUM(input_tokens)              AS in_tok,
                   SUM(output_tokens)             AS out_tok,
                   SUM(cache_read_tokens)         AS cache_read,
                   SUM(cost_usd)                  AS usd,
                   AVG(cost_usd)                  AS avg_usd
              FROM ({base_sql}) AS u
             GROUP BY model
             ORDER BY usd DESC NULLS LAST
            """
        )
        return [
            {"model": r["model"],
             "calls": int(r["calls"]),
             "in_tokens":  int(r["in_tok"] or 0),
             "out_tokens": int(r["out_tok"] or 0),
             "cache_read": int(r["cache_read"] or 0),
             "cache_pct":  (round((r["cache_read"] or 0) * 100 / r["in_tok"], 1)
                            if r["in_tok"] else 0.0),
             "usd":     float(r["usd"] or 0),
             "avg_usd": float(r["avg_usd"] or 0),
             # Latency was zeroed in the legacy UNION too — keep field
             # for UI compatibility, fill 0 until we add a latency
             # column to costs.
             "avg_latency_ms": 0}
            for r in cur.fetchall()
        ]


@router.get("/specs", dependencies=[Depends(verify_super_admin)])
def spec_list(days: int = 30, limit: int = 200) -> list[dict[str, Any]]:
    """All specs in the period sorted by total cost."""
    days = max(1, min(int(days), 365))
    limit = max(1, min(int(limit), 1000))
    base_sql = _costs_sql(
        f"AND spec_id <> '' AND ts > NOW() - INTERVAL '{days} days'"
    )
    with db.get_cursor() as cur:
        cur.execute(
            f"""
            SELECT spec_id, tenant_id, COUNT(*) AS calls,
                   SUM(input_tokens)        AS in_tok,
                   SUM(output_tokens)       AS out_tok,
                   SUM(cache_read_tokens)   AS cache_read,
                   SUM(cost_usd)            AS usd,
                   MIN(created_at)          AS first_call,
                   MAX(created_at)          AS last_call
              FROM ({base_sql}) AS u
             GROUP BY spec_id, tenant_id
             ORDER BY usd DESC NULLS LAST
             LIMIT %s
            """,
            (limit,),
        )
        rows = [
            {"spec_id": r["spec_id"], "tenant_id": r["tenant_id"],
             "calls": int(r["calls"]),
             "in_tokens":  int(r["in_tok"] or 0),
             "out_tokens": int(r["out_tok"] or 0),
             "cache_read": int(r["cache_read"] or 0),
             "usd": float(r["usd"] or 0),
             "first_call": r["first_call"].isoformat() if r.get("first_call") else None,
             "last_call":  r["last_call"].isoformat()  if r.get("last_call")  else None}
            for r in cur.fetchall()
        ]
    return rows


@router.get("/calls", dependencies=[Depends(verify_super_admin)])
def call_ledger(
    days: int = 7,
    limit: int = 100,
    offset: int = 0,
    model: Optional[str] = None,
    stage: Optional[str] = None,
    spec_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
) -> dict[str, Any]:
    """Per-LLM-call ledger — one row per LLM call, newest first.

    Founder mandate 2026-05-20: EVERY LLM call (any stage, any caller)
    must be visible to ops with model / date / tokens-in / tokens-out /
    cached-or-not. This endpoint backs the Costs panel "Calls" tab.

    Unlike the aggregate endpoints above, this returns RAW per-call
    rows straight from `costs` WHERE kind='tokens'. Sub-cent calls and
    failure-telemetry rows are included (the meter persists 0-cent
    token rows as of 2026-05-20) so the ledger has no silent gaps.

    The `ix_costs_kind` index on costs(kind, ts) serves this query
    shape (kind equality + ts range + ts-desc sort) directly.

    Filters (all optional, AND-combined): model, stage, spec_id,
    tenant_id. Pagination via limit (≤1000) + offset; `has_more` is
    computed by over-fetching one row instead of a COUNT(*).
    """
    from cost.pricing import cost_dollars

    days = max(1, min(int(days), 365))
    limit = max(1, min(int(limit), 1000))
    offset = max(0, int(offset))

    conds = ["kind = 'tokens'", f"ts > NOW() - INTERVAL '{days} days'"]
    params: list[Any] = []
    if model:
        conds.append("model = %s")
        params.append(model)
    if stage:
        conds.append("COALESCE(stage, metadata->>'stage', '') = %s")
        params.append(stage)
    if spec_id:
        conds.append("spec_id = %s")
        params.append(spec_id)
    if tenant_id:
        conds.append("tenant_id = %s")
        params.append(tenant_id)
    where = " AND ".join(conds)

    with db.get_cursor() as cur:
        cur.execute(
            f"""
            SELECT id, ts, model,
                   COALESCE(stage, metadata->>'stage', '')  AS stage,
                   COALESCE(spec_id, '')                    AS spec_id,
                   COALESCE(tenant_id, '')                  AS tenant_id,
                   COALESCE(input_tokens, 0)                AS input_tokens,
                   COALESCE(output_tokens, 0)               AS output_tokens,
                   COALESCE(cache_read_tokens, 0)           AS cache_read_tokens,
                   COALESCE(cache_write_tokens, 0)          AS cache_write_tokens,
                   COALESCE(amount_cents, 0)                AS amount_cents,
                   COALESCE(amount_micros, COALESCE(amount_cents, 0)::bigint * 10000) AS amount_micros,
                   COALESCE(metadata->>'outcome', 'ok')     AS outcome
              FROM costs
             WHERE {where}
             ORDER BY ts DESC
             LIMIT %s OFFSET %s
            """,
            (*params, limit + 1, offset),
        )
        rows = cur.fetchall()

    has_more = len(rows) > limit
    rows = rows[:limit]
    recorded = _recorded_view()
    calls: list[dict[str, Any]] = []
    for r in rows:
        cr = int(r["cache_read_tokens"] or 0)
        cw = int(r["cache_write_tokens"] or 0)
        calls.append({
            "id":            int(r["id"]),
            "ts":            r["ts"].isoformat() if r.get("ts") else None,
            "model":         r["model"] or "",
            "stage":         r["stage"] or "",
            "spec_id":       r["spec_id"] or "",
            "tenant_id":     r["tenant_id"] or "",
            "input_tokens":  int(r["input_tokens"] or 0),
            "output_tokens": int(r["output_tokens"] or 0),
            "cache_read_tokens":  cr,
            "cache_write_tokens": cw,
            "cached":        cr > 0,
            "outcome":       r["outcome"] or "ok",
            "cost_usd":      int(r["amount_cents"] or 0) / 100,        # legacy ledger
            "real_dollars":  round(cost_dollars(
                r["model"] or "",
                int(r["input_tokens"] or 0),
                int(r["output_tokens"] or 0),
                cr, cw,
            ), 6),
        })
        if recorded:  # what the meter BOOKED (peak / old prices included) — the ledger truth
            calls[-1]["amount_usd"] = round(int(r["amount_micros"] or 0) / 1_000_000, 6)
    return {
        "days":     days,
        "limit":    limit,
        "offset":   offset,
        "count":    len(calls),
        "has_more": has_more,
        "calls":    calls,
    }


# ─────────────────────────────────────────────────────────────────────
# Pricing CRUD
# ─────────────────────────────────────────────────────────────────────


@router.get("/pricing", dependencies=[Depends(verify_super_admin)])
def list_pricing() -> list[dict[str, Any]]:
    with db.get_cursor() as cur:
        cur.execute(
            "SELECT model_id, provider, "
            "       input_per_1m_usd::float  AS input_per_1m_usd, "
            "       output_per_1m_usd::float AS output_per_1m_usd, "
            "       cache_read_per_1m_usd::float AS cache_read_per_1m_usd, "
            "       notes, updated_at "
            "FROM model_pricing ORDER BY provider, model_id"
        )
        return [
            {**dict(r),
             "updated_at": r["updated_at"].isoformat() if r.get("updated_at") else None}
            for r in cur.fetchall()
        ]


class PricingIn(BaseModel):
    model_id: str
    provider: str | None = None  # required — no default provider (400 when missing)
    input_per_1m_usd: float = Field(..., ge=0)
    output_per_1m_usd: float = Field(..., ge=0)
    cache_read_per_1m_usd: float = Field(0, ge=0)
    notes: str = ""


@router.put("/pricing/{model_id:path}", dependencies=[Depends(verify_super_admin), Depends(audited("costs.pricing_set"))])
def upsert_pricing(model_id: str, body: PricingIn) -> dict[str, Any]:
    """Create-or-update one pricing row. URL-encoded model_id.

    Conflict target is (model_id, provider) — migration 053 widened the
    PK so the same model can carry a bedrock AND a direct-provider price.
    ON CONFLICT (model_id) errors at plan time against that PK ("no
    unique constraint matching"), which 500'd EVERY pricing upsert since
    053 shipped (found 2026-07-13 fixing the grok-4.5 cache rate).
    """
    body.provider = require_provider(body.provider)
    with db.get_cursor() as cur:
        cur.execute(
            "INSERT INTO model_pricing "
            "(model_id, provider, input_per_1m_usd, output_per_1m_usd, "
            " cache_read_per_1m_usd, notes, updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s, NOW()) "
            "ON CONFLICT (model_id, provider) DO UPDATE SET "
            "  input_per_1m_usd = EXCLUDED.input_per_1m_usd, "
            "  output_per_1m_usd = EXCLUDED.output_per_1m_usd, "
            "  cache_read_per_1m_usd = EXCLUDED.cache_read_per_1m_usd, "
            "  notes = EXCLUDED.notes, "
            "  updated_at = NOW()",
            (model_id, body.provider, body.input_per_1m_usd,
             body.output_per_1m_usd, body.cache_read_per_1m_usd, body.notes),
        )
    # Bust the in-process cache so the new rate takes effect immediately.
    db._pricing_cache_at = 0.0
    return {"ok": True, "model_id": model_id}


@router.delete("/pricing/{model_id:path}", dependencies=[Depends(verify_super_admin), Depends(audited("costs.pricing_delete"))])
def delete_pricing(model_id: str) -> dict[str, Any]:
    with db.get_cursor() as cur:
        cur.execute("DELETE FROM model_pricing WHERE model_id = %s", (model_id,))
    db._pricing_cache_at = 0.0
    return {"ok": True}


@router.post("/backfill-micros", dependencies=[Depends(verify_super_admin)])
def backfill_micros(batch: int = 5000) -> dict[str, Any]:
    """Backfill `costs.amount_micros` for pre-migration-070 rows.

    New rows write amount_micros at charge time (precise, un-rounded). Rows
    written before 070 have amount_micros=NULL and the rollups fall back to
    the rounded amount_cents for them — so HISTORICAL per-spec/overview
    figures still under-count. This recomputes the precise micro-dollar cost
    from the STORED tokens (cost_dollars × 1e6 — the exact same math the
    meter and /cost/calls' real_dollars use) and fills it in.

    Idempotent + batched: only touches amount_micros IS NULL rows, so
    re-running never double-writes. Call repeatedly until `remaining` == 0.
    Non-token rows (preview/build/smoke/misc) are whole cents → filled in one
    exact statement (1¢ = 10_000 micro-$).
    """
    from cost.pricing import cost_dollars
    batch = max(1, min(int(batch), 20000))
    token_updated = 0
    with db.get_cursor() as cur:
        # Whole-cent kinds: exact, single statement (no pricing needed).
        cur.execute(
            "UPDATE costs SET amount_micros = COALESCE(amount_cents, 0) * 10000 "
            "WHERE amount_micros IS NULL AND kind <> 'tokens'"
        )
        # Token rows: recompute precisely from stored tokens, in a batch.
        cur.execute(
            """
            SELECT id, model,
                   COALESCE(input_tokens, 0)        AS i,
                   COALESCE(output_tokens, 0)       AS o,
                   COALESCE(cache_read_tokens, 0)   AS cr,
                   COALESCE(cache_write_tokens, 0)  AS cw
              FROM costs
             WHERE kind = 'tokens' AND amount_micros IS NULL AND model IS NOT NULL
             LIMIT %s
            """,
            (batch,),
        )
        rows = cur.fetchall() or []
        for r in rows:
            micros = int(round(cost_dollars(
                r["model"], int(r["i"]), int(r["o"]),
                int(r["cr"]), int(r["cw"]),
            ) * 1_000_000))
            cur.execute(
                "UPDATE costs SET amount_micros = %s WHERE id = %s",
                (micros, r["id"]),
            )
            token_updated += 1
        cur.execute(
            "SELECT COUNT(*) AS c FROM costs "
            "WHERE kind = 'tokens' AND amount_micros IS NULL AND model IS NOT NULL"
        )
        remaining = int((cur.fetchone() or {}).get("c") or 0)
    return {"token_rows_updated": token_updated, "remaining": remaining}
