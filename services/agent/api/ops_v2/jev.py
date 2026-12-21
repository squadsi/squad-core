"""api/ops_v2/jev.py — Quality & Jev: what the Jev judge decided (GET /api/admin/v2/jev).

READ-ONLY on jev_calls (Projects table; allow-listed in tests/test_projects_guards.py).
Counts and token-priced cost per decision type / outcome / mode — never the
evidence or the question text.
"""
from __future__ import annotations

from typing import Optional

from api.ops_v2 import _common as c


def _price() -> tuple[float, float]:
    try:
        from initiatives import costs  # noqa: PLC0415
        p = costs.jev_price()
        return float(p[0]), float(p[1])
    except Exception as e:  # noqa: BLE001
        c.log.warning("ops_v2.jev_price_fallback", error=type(e).__name__)
        return 0.042, 0.0


def usd_for(tokens_in: int, tokens_out: int, price: tuple[float, float]) -> float:
    return round((int(tokens_in or 0) * price[0] + int(tokens_out or 0) * price[1]) / 1_000_000, 4)


def summary(rng: Optional[str] = None) -> dict:
    key, start, end = c.parse_range(rng)
    price = _price()

    def by(col: str) -> list[dict]:
        rs = c.rows(
            f"SELECT COALESCE({col}::text, '—') AS k, COUNT(*) AS calls, "
            "COALESCE(SUM(tokens_in), 0) AS tin, COALESCE(SUM(tokens_out), 0) AS tout, "
            "COUNT(*) FILTER (WHERE error IS NOT NULL AND error <> '') AS errors, "
            "AVG(latency_ms) AS avg_ms, AVG(confidence) AS avg_conf "
            f"FROM jev_calls WHERE created_at >= %s AND created_at < %s GROUP BY 1 ORDER BY 2 DESC LIMIT 50",
            (start, end))
        return [{"key": r["k"], "calls": int(r["calls"]), "errors": int(r["errors"]),
                 "usd": usd_for(r["tin"], r["tout"], price),
                 "avg_ms": round(float(r["avg_ms"]), 0) if r["avg_ms"] is not None else None,
                 "avg_confidence": round(float(r["avg_conf"]), 3) if r["avg_conf"] is not None else None}
                for r in rs]

    def matrix() -> list[dict]:
        rs = c.rows(
            "SELECT COALESCE(decision_type, '—') AS t, COALESCE(mode, '—') AS m, COALESCE(outcome, '—') AS o, "
            "COUNT(*) AS n FROM jev_calls WHERE created_at >= %s AND created_at < %s "
            "GROUP BY 1, 2, 3 ORDER BY 4 DESC LIMIT 200", (start, end))
        return [{"decision_type": r["t"], "mode": r["m"], "outcome": r["o"], "n": int(r["n"])} for r in rs]

    def daily() -> list[dict]:
        rs = c.rows(
            "SELECT date_trunc('day', created_at)::date AS d, COUNT(*) AS n, "
            "COUNT(*) FILTER (WHERE error IS NOT NULL AND error <> '') AS e "
            "FROM jev_calls WHERE created_at >= %s AND created_at < %s GROUP BY 1 ORDER BY 1", (start, end))
        return [{"day": r["d"], "calls": int(r["n"]), "errors": int(r["e"])} for r in rs]

    def totals() -> dict:
        r = c.one("SELECT COUNT(*) AS n, COALESCE(SUM(tokens_in), 0) AS tin, COALESCE(SUM(tokens_out), 0) AS tout, "
                  "COUNT(*) FILTER (WHERE error IS NOT NULL AND error <> '') AS e, "
                  "COUNT(DISTINCT tenant_id) AS tenants FROM jev_calls WHERE created_at >= %s AND created_at < %s",
                  (start, end)) or {}
        n = int(r.get("n") or 0)
        return {"calls": n, "errors": int(r.get("e") or 0), "tenants": int(r.get("tenants") or 0),
                "usd": usd_for(r.get("tin") or 0, r.get("tout") or 0, price),
                "error_pct": round(100.0 * int(r.get("e") or 0) / n, 1) if n else None}

    return {
        "range": {"key": key, "from": start, "to": end},
        "price_per_1m_usd": list(price),
        "totals": c.section("totals", totals),
        "by_type": c.section("by_type", lambda: by("decision_type")),
        "by_outcome": c.section("by_outcome", lambda: by("outcome")),
        "by_mode": c.section("by_mode", lambda: by("mode")),
        "matrix": c.section("matrix", matrix),
        "daily": c.section("daily", daily),
    }
