"""api/ops_v2/costs.py — the ONE cost cube every Ops v2 money view reads.

  GET /api/admin/v2/costs?group=tenant|project|spec|stage|model&range=24h|7d|30d|mtd
                          [&tenant_id=…]

COGS = the costs ledger (amount_micros, cents fallback pre-070) — the same rows
/cost/spec/{id}, the portal and the project budget cap read. Project = the
row's own costs.initiative_id (planning work, alembic 100) else its spec's
specs.initiative_id (execution). Jev decisions are not in the ledger; they are
priced from jev_calls tokens (initiatives.costs.jev_micros) and shown as their
own line. Revenue = charged builds (fix_events with a PaymentIntent) + active
retainer MRR prorated to the window (api/billing_portal_router.compute_margins
— nominal plan price, not the Stripe invoice).

The UNATTRIBUTED share is always returned: rows with no tenant, and for the
chosen grouping rows with no key (e.g. no project). It is never folded away.

Cost attribution (2026-10-26): truly internal spend is recorded under the
platform bucket (costs.metadata.platform=<category>, tenant = the internal
workspace) and shows as its own "Platform · <category>" rows. In the project
grouping, rows that are NOT project work are named buckets — standalone specs
(a spec outside any project), tenant-level work (indexing, chat, discovery …)
and platform — so "unattributed" there means the same as for tenants: a row we
cannot tie to anyone, i.e. a bug. attribution_health() = the 24 h unattributed
share (alert > SQ_COST_UNATTRIBUTED_ALERT_PCT, default 5%) + its top code paths
(costs.metadata.src / entry, ids and names only).
"""
from __future__ import annotations

import os
from datetime import datetime
from typing import Any, Optional

from api.ops_v2 import _common as c

GROUPS = ("tenant", "project", "spec", "stage", "model")
CUBE_LIMIT = 200
_M = c.MICROS_SQL.replace("amount_", "c.amount_")

# Not-project buckets of the project grouping (keys start with "~").
NOT_PROJECT_LABELS = {
    "~platform": "Platform (internal)",
    "~standalone_spec": "Standalone specs (no project)",
    "~tenant_level": "Tenant-level work (no spec / project)",
}
_PLATFORM_ROW = "(c.metadata ? 'platform')"
_PROJECT_KEY = (
    "COALESCE(NULLIF(c.initiative_id, ''), NULLIF(s.initiative_id, ''), "
    f"CASE WHEN {_PLATFORM_ROW} THEN '~platform' "
    "WHEN COALESCE(c.spec_id, '') <> '' THEN '~standalone_spec' "
    "WHEN COALESCE(c.tenant_id, '') <> '' THEN '~tenant_level' END)")

# group → (key SQL, label SQL, joins)
_GROUP_SQL = {
    "tenant": (f"CASE WHEN {_PLATFORM_ROW} THEN 'platform:' || (c.metadata->>'platform') "
               "ELSE NULLIF(c.tenant_id, '') END",
               f"COALESCE(MAX(CASE WHEN {_PLATFORM_ROW} THEN 'Platform · ' || (c.metadata->>'platform') END), "
               "MAX(t.name))",
               "LEFT JOIN tenants t ON t.id = c.tenant_id"),
    "project": (_PROJECT_KEY, "MAX(i.name)",
                "LEFT JOIN specs s ON s.id = c.spec_id "
                "LEFT JOIN initiatives i ON i.id = COALESCE(NULLIF(c.initiative_id, ''), s.initiative_id)"),
    "spec": ("NULLIF(c.spec_id, '')", "MAX(left(s.user_message, 90))",
             "LEFT JOIN specs s ON s.id = c.spec_id"),
    "stage": ("COALESCE(NULLIF(c.stage, ''), 'project:' || NULLIF(c.project_stage, ''))", "NULL", ""),
    "model": ("COALESCE(NULLIF(c.model, ''), c.kind)", "NULL", ""),
}


def cube_sql(group: str, tenant_id: Optional[str]) -> tuple[str, list]:
    """Pure: the grouped SELECT for one grouping (tested for shape)."""
    key, label, joins = _GROUP_SQL[group]
    where = "c.ts >= %s AND c.ts < %s"
    args: list[Any] = []
    if tenant_id:
        where += " AND c.tenant_id = %s"
    extra = ""
    if group in ("project", "spec"):
        extra = ", MAX(c.tenant_id) AS tenant_id, MAX(tt.name) AS tenant_name"
        joins += " LEFT JOIN tenants tt ON tt.id = c.tenant_id"
    sql = (f"SELECT {key} AS key, {label} AS label, SUM({_M}) AS micros, COUNT(*) AS calls{extra} "
           f"FROM costs c {joins} WHERE {where} GROUP BY 1 "
           # the no-key (unattributed) group sorts FIRST so the LIMIT can never cut it
           f"ORDER BY ({key}) IS NULL DESC, 3 DESC NULLS LAST LIMIT {CUBE_LIMIT}")
    return sql, args


def shape(group: str, raw: list[dict], total_micros: int) -> tuple[list[dict], dict]:
    """Pure: grouped rows → (rows with usd + share, the unattributed bucket)."""
    out, unattributed = [], {"usd": 0.0, "calls": 0, "share_pct": 0.0}
    for r in raw:
        m = int(r.get("micros") or 0)
        share = round(m * 100 / total_micros, 1) if total_micros else 0.0
        if not r.get("key"):
            unattributed = {"usd": c.usd(m), "calls": int(r.get("calls") or 0), "share_pct": share}
            continue
        row = {"key": r["key"], "label": (r.get("label") or NOT_PROJECT_LABELS.get(r["key"])
                                          or r["key"]), "usd": c.usd(m),
               "calls": int(r.get("calls") or 0), "share_pct": share}
        if str(r["key"]).startswith("~"):
            row["not_project"] = True
        if str(r["key"]).startswith("platform:"):
            row["platform"] = True
        if "tenant_id" in r:
            row["tenant_id"] = r.get("tenant_id")
            row["tenant_name"] = r.get("tenant_name")
        out.append(row)
    return out, unattributed


def other_bucket(raw: list[dict], total_micros: int) -> dict:
    """Pure: the groups past CUBE_LIMIT as ONE explicit row, so the table + the
    unattributed + "other" always add up to the total (cost audit 2026-11-12:
    30d by-spec showed $402 of $681 — 79 USD of specs fell past the LIMIT)."""
    if len(raw) < CUBE_LIMIT:
        return {"usd": 0.0, "groups_hidden": False}
    rest = max(int(total_micros) - sum(int(r.get("micros") or 0) for r in raw), 0)
    return {"usd": c.usd(rest), "groups_hidden": True}


def _revenue(start: datetime, end: datetime, cogs_by_tenant: dict, names: dict,
             unattributed_usd: float) -> dict:
    """No billing in squad-core: revenue / margin is not tracked."""
    return {"available": False, "revenue_usd": 0.0, "by_tenant": {}}


def _jev_usd(start: datetime, end: datetime, tenant_id: Optional[str]) -> float:
    from initiatives import costs as pc  # noqa: PLC0415
    sql = ("SELECT SUM(COALESCE(tokens_in, 0)) AS tin, SUM(COALESCE(tokens_out, 0)) AS tout "
           "FROM jev_calls WHERE created_at >= %s AND created_at < %s")
    args: list[Any] = [start, end]
    if tenant_id:
        sql += " AND tenant_id = %s"
        args.append(tenant_id)
    r = c.one(sql, args) or {}
    return c.usd(pc.jev_micros(r.get("tin"), r.get("tout")))


def cube(group: str = "tenant", rng: str = "mtd", tenant_id: Optional[str] = None) -> dict:
    group = group if group in GROUPS else "tenant"
    key, start, end = c.parse_range(rng)
    tid = (tenant_id or "").strip() or None
    base = [start, end] + ([tid] if tid else [])

    def _totals():
        where = "ts >= %s AND ts < %s" + (" AND tenant_id = %s" if tid else "")
        return c.one(
            f"SELECT SUM({c.MICROS_SQL}) AS micros, COUNT(*) AS calls, "
            f"SUM(CASE WHEN tenant_id IS NULL OR tenant_id = '' THEN {c.MICROS_SQL} ELSE 0 END) AS no_tenant, "
            f"SUM(CASE WHEN COALESCE(initiative_id, '') = '' AND COALESCE(spec_id, '') = '' "
            f"THEN {c.MICROS_SQL} ELSE 0 END) AS no_spec_no_project, "
            f"SUM(CASE WHEN metadata ? 'platform' THEN {c.MICROS_SQL} ELSE 0 END) AS platform "
            f"FROM costs WHERE {where}", base, timeout_ms=8000) or {}

    totals_raw = c.section("totals", _totals)
    out: dict = {"group": group, "range": {"key": key, "from": start.isoformat(), "to": end.isoformat(),
                                           "days": round(c.range_days(start, end), 2)},
                 "tenant_id": tid}
    if isinstance(totals_raw, dict) and "error" in totals_raw:
        out["error"] = totals_raw["error"]
        return out
    total_m = int(totals_raw.get("micros") or 0)
    sql, _ = cube_sql(group, tid)
    raw = c.section("cube", lambda: c.rows(sql, base, timeout_ms=8000))
    if isinstance(raw, dict):
        out["error"] = raw["error"]
        return out
    grouped, unattributed = shape(group, raw, total_m)
    out["other"] = other_bucket(raw, total_m)
    no_tenant = int(totals_raw.get("no_tenant") or 0)
    out["totals"] = {
        "cogs_usd": c.usd(total_m), "calls": int(totals_raw.get("calls") or 0),
        "no_tenant_usd": c.usd(no_tenant),
        "no_tenant_pct": round(no_tenant * 100 / total_m, 1) if total_m else 0.0,
        "no_spec_no_project_usd": c.usd(int(totals_raw.get("no_spec_no_project") or 0)),
        "platform_usd": c.usd(int(totals_raw.get("platform") or 0)),
    }
    out["rows"] = grouped
    out["unattributed"] = unattributed
    out["jev_usd"] = c.section("jev", lambda: _jev_usd(start, end, tid))
    out["attribution"] = c.section("attribution", attribution_health_cached)

    def _daily():
        where = "ts >= %s AND ts < %s" + (" AND tenant_id = %s" if tid else "")
        return [{"day": str(r["day"]), "usd": c.usd(r["micros"])} for r in c.rows(
            f"SELECT (ts AT TIME ZONE 'UTC')::date AS day, SUM({c.MICROS_SQL}) AS micros "
            f"FROM costs WHERE {where} GROUP BY 1 ORDER BY 1", base, timeout_ms=8000)]
    out["daily"] = c.section("daily", _daily)

    def _rev():
        names = {r["id"]: r.get("name") for r in c.rows("SELECT id, name FROM tenants")}
        by_t = ({r["key"]: r["usd"] for r in grouped if not r.get("platform")}
                if group == "tenant" else
                {r["tenant_id"]: float(c.usd(r["micros"])) for r in c.rows(
                    f"SELECT tenant_id, SUM({c.MICROS_SQL}) AS micros FROM costs "
                    f"WHERE ts >= %s AND ts < %s AND tenant_id IS NOT NULL AND tenant_id <> '' "
                    f"AND NOT COALESCE(metadata ? 'platform', false) "
                    f"GROUP BY 1", [start, end], timeout_ms=8000)})
        # Platform COGS is not any customer's: it joins the non-tenant COGS.
        m = _revenue(start, end, by_t, names,
                     c.usd(no_tenant + int(totals_raw.get("platform") or 0)))
        if tid:
            m["tenants"] = [t for t in m.get("tenants", []) if t.get("tenant_id") == tid]
        return m
    margins = c.section("revenue", _rev)
    out["revenue"] = margins
    if group == "tenant" and isinstance(margins, dict) and "tenants" in margins:
        by = {t["tenant_id"]: t for t in margins["tenants"]}
        for r in grouped:
            t = by.get(r["key"]) or {}
            r["revenue_usd"] = t.get("revenue_usd", 0.0)
            r["margin_pct"] = t.get("margin_pct")
            r["plan"] = t.get("plan")
    return out


def cube_cached(group: str, rng: str, tenant_id: Optional[str]) -> dict:
    return c.cached(f"costs:{group}:{rng}:{tenant_id or ''}", 30, lambda: cube(group, rng, tenant_id))


# ── Attribution health (24 h) ─────────────────────────────────────────────

def alert_threshold_pct() -> float:
    try:
        return float(os.getenv("SQ_COST_UNATTRIBUTED_ALERT_PCT", "5") or 5)
    except ValueError:
        c.log.warning("bad SQ_COST_UNATTRIBUTED_ALERT_PCT — using 5")
        return 5.0


def shape_attribution(tot: dict, top: list[dict], threshold: float) -> dict:
    """Pure: 24 h totals + top unattributed paths → the health block."""
    total = int(tot.get("micros") or 0)
    no_t = int(tot.get("no_tenant") or 0)
    share = round(no_t * 100 / total, 1) if total else 0.0
    return {
        "window": "24h", "cogs_usd": c.usd(total), "unattributed_usd": c.usd(no_t),
        "unattributed_pct": share, "unattributed_calls": int(tot.get("no_tenant_calls") or 0),
        "platform_usd": c.usd(int(tot.get("platform") or 0)),
        "threshold_pct": threshold, "alert": bool(total) and share > threshold,
        "top_paths": [{"src": r.get("src") or "(untagged: before 2026-10-26 fix)",
                       "entry": r.get("entry"), "stage": r.get("stage"),
                       "usd": c.usd(r.get("micros")), "calls": int(r.get("calls") or 0)}
                      for r in top],
    }


def attribution_health() -> dict:
    """Trailing-24 h unattributed share (no tenant, not platform) + its top code
    paths. Counts / totals / module names only — never content."""
    tot = c.one(
        f"SELECT SUM({c.MICROS_SQL}) AS micros, "
        f"SUM(CASE WHEN COALESCE(tenant_id, '') = '' THEN {c.MICROS_SQL} ELSE 0 END) AS no_tenant, "
        f"COUNT(*) FILTER (WHERE COALESCE(tenant_id, '') = '') AS no_tenant_calls, "
        f"SUM(CASE WHEN metadata ? 'platform' THEN {c.MICROS_SQL} ELSE 0 END) AS platform "
        f"FROM costs WHERE ts >= NOW() - INTERVAL '24 hours'", (), timeout_ms=8000) or {}
    top = c.rows(
        f"SELECT metadata->>'src' AS src, metadata->>'entry' AS entry, stage, "
        f"SUM({c.MICROS_SQL}) AS micros, COUNT(*) AS calls FROM costs "
        f"WHERE ts >= NOW() - INTERVAL '24 hours' AND COALESCE(tenant_id, '') = '' "
        f"GROUP BY 1, 2, 3 ORDER BY 4 DESC NULLS LAST LIMIT 10", (), timeout_ms=8000)
    return shape_attribution(tot, top, alert_threshold_pct())


def attribution_health_cached() -> dict:
    return c.cached("costs:attribution:24h", 60, attribution_health)
