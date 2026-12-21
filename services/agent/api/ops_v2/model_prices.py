"""api/ops_v2/model_prices.py — models seen in prod without a price entry.

A model that is not in cost/pricing.py is booked at the $3/$15 unknown-model
default (Haiku 5.5 sat there for two weeks at ~30x its real price, 2026-10-27).
This feeds the Attention queue: every model with token rows in the last
7 days whose static price is missing (cost.pricing.has_explicit_price is
False). Models parked in pricing.PENDING_OWNER_PRICE are reported too, with
their reason, so a pending price is never silent. Model ids, counts and sums
only — no content.
"""
from __future__ import annotations

from api.ops_v2 import _common as c


def shape(rows: list[dict]) -> list[dict]:
    """Pure: [{model, calls, micros}] → the unpriced ones (most spend first)."""
    from cost import pricing  # noqa: PLC0415
    out = []
    for r in rows or []:
        model = (r.get("model") or "").strip()
        if not model or pricing.has_explicit_price(model):
            continue
        out.append({"model": model, "calls": int(r.get("calls") or 0),
                    "usd": round(int(r.get("micros") or 0) / 1e6, 2),
                    "pending": pricing.pending_price_reason(model)})
    out.sort(key=lambda x: (-x["usd"], -x["calls"], x["model"]))
    return out


def unpriced() -> list[dict]:
    rs = c.rows(
        "SELECT model, COUNT(*) AS calls, COALESCE(SUM(amount_micros), 0) AS micros FROM costs "
        "WHERE ts >= NOW() - INTERVAL '7 days' AND kind = 'tokens' "
        "AND COALESCE(model, '') <> '' GROUP BY 1",
        (), timeout_ms=8000)
    return shape(rs)


def unpriced_cached() -> list[dict]:
    return c.cached("model_prices:unpriced:7d", 300, unpriced)
