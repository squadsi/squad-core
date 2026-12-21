"""api/ops_v2/today.py — the Ops "Today" page for a squad-core install.

One payload, each section independent (a failing card never blanks the page):
health tiles, request KPIs, provider spend (your provider bills — no Squad
revenue / margin in self-host), what needs you (Attention), live requests.
"""
from __future__ import annotations

from datetime import datetime, timezone

from api.ops_v2 import _common as c

_LIVE = ("intake", "spec_generating", "spec_pending_approval", "executing", "analyzing", "planning")


def _health() -> list[dict]:
    tiles = []
    db_ok = c.one("SELECT 1 AS ok") is not None
    tiles.append({"key": "db", "label": "Postgres", "value": "ok" if db_ok else "down", "status": "ok" if db_ok else "danger"})
    try:
        from utils.once import _redis  # noqa: PLC0415
        r = _redis()
        ok = bool(r is not None and r.ping())
    except Exception:  # noqa: BLE001 — shown as a red tile, never raised
        c.log.info("ops_v2.today_redis_probe_failed")
        ok = False
    tiles.append({"key": "redis", "label": "Redis", "value": "ok" if ok else "down", "status": "ok" if ok else "warn"})
    import model_setup  # noqa: PLC0415
    cov = model_setup.coverage()
    tiles.append({"key": "models", "label": "Models", "value": "ready" if cov["complete"] else f"{len(cov['missing'])} stage(s) unset",
                  "status": "ok" if cov["complete"] else "danger"})
    import channels  # noqa: PLC0415
    tiles.append({"key": "channels", "label": "Channels", "value": ", ".join(a.name for a in channels.enabled_adapters()),
                  "status": "ok"})
    import githost  # noqa: PLC0415
    tiles.append({"key": "git", "label": "Git host", "value": githost.current().name, "status": "ok"})
    return tiles


def _kpis() -> dict:
    r = c.one(
        "SELECT COUNT(*) FILTER (WHERE state = ANY(%s)) AS live, "
        "COUNT(*) FILTER (WHERE state = 'spec_pending_approval') AS awaiting_approval, "
        "COUNT(*) FILTER (WHERE state = ANY(%s) AND updated_at < NOW() - INTERVAL '30 minutes') AS stuck, "
        "COUNT(*) FILTER (WHERE state IN ('failed', 'generation_failed') AND updated_at > NOW() - INTERVAL '24 hours') AS failed_24h, "
        "COUNT(*) FILTER (WHERE state IN ('completed', 'partial_success') AND updated_at::date = CURRENT_DATE) AS completed_today "
        "FROM v2_sessions", (list(_LIVE), list(_LIVE))) or {}
    return {k: int(v or 0) for k, v in r.items()}


def _money() -> dict:
    r = c.one(
        "SELECT COALESCE(SUM(amount_micros) FILTER (WHERE ts > NOW() - INTERVAL '24 hours'), 0) AS d, "
        "COALESCE(SUM(amount_micros) FILTER (WHERE ts >= date_trunc('month', NOW())), 0) AS m, "
        "COALESCE(SUM(amount_micros) FILTER (WHERE ts >= date_trunc('month', NOW()) AND spec_id IS NULL), 0) AS u "
        "FROM costs") or {}
    mtd = c.usd(r.get("m"))
    un = c.usd(r.get("u"))
    return {"spend_24h_usd": c.usd(r.get("d")), "cogs_mtd_usd": mtd, "revenue_mtd_usd": None, "net_mtd_usd": None,
            "margin_mtd_pct": None, "unattributed_mtd_usd": un,
            "unattributed_mtd_pct": round(100.0 * un / mtd, 1) if mtd else 0.0,
            "revenue_error": "self-hosted: your model provider bills you directly"}


def _live() -> list[dict]:
    rows = c.rows(
        "SELECT id, tenant_id, state, COALESCE(data->>'intent', LEFT(COALESCE(context_summary, ''), 80), '') AS title, "
        "EXTRACT(EPOCH FROM (NOW() - updated_at))::int AS idle_s FROM v2_sessions WHERE state = ANY(%s) "
        "ORDER BY updated_at DESC LIMIT 20", (list(_LIVE),))
    return [{**r, "tenant_name": ""} for r in rows]


def today() -> dict:
    from api.ops_v2 import attention as a  # noqa: PLC0415
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "health": c.section("health", _health),
        "kpis": c.section("kpis", _kpis),
        "money": c.section("money", _money),
        "attention": c.section("attention", a.attention_cached),
        "projects": [],
        "live": c.section("live", _live),
    }


def today_cached() -> dict:
    return c.cached("today", 10, today)
