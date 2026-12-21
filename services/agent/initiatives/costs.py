"""initiatives/costs.py — project-level cost (Ops "Projects" view, budget cap,
portal + /project cost line).

ONE total per project, used everywhere (Ops, portal, chat, the budget cap in
execution.tick via plan_store.spent_cents):

  planning  = the Squad's own work for the project
      * costs rows tagged with the project (alembic 100: costs.initiative_id,
        written by cost.meter.charge inside cost.context.project_scope —
        kickoff turns, sheet drafts/redrafts, inventory, review
        interpretation, plan drafts, check-ins, milestone verdicts …) that are
        NOT spec rows (a spec row is counted once, through its spec)
      * Jev decisions for the project (jev_calls.initiative_id + tokens; Jev
        is not in the costs ledger → priced here at read time, see jev_price())
  execution = every spec the project ran: specs.initiative_id, epic_specs of
      the project's epics (a retried epic-spec keeps the failed attempt), and
      any spec row tagged with the project — summed from the SAME costs rows
      the per-spec cost pages show (amount_micros, cents fallback pre-070).

History: Jev calls and specs are fully derivable for every project. Planning
LLM calls made before alembic 100 were never tagged (empty billing context) —
initiatives.cost_tracked_since marks "not attributed before <date>".

Read-only; every query is tenant-scoped and index-backed (ix_costs_spec_ts,
ix_costs_initiative_ts, ix_jev_calls_initiative).
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from observability.logging import get_logger

log = get_logger(__name__)

# project_stage values (cost.context.project_scope) → label
STAGE_LABELS = {
    "kickoff": "Kickoff & project sheet",
    "discovery": "Discovery (research + Product Brief)",
    "review": "Inventory review",
    "inventory": "Inventory",
    "plan": "Plan drafts",
    "checkin": "Milestone check-ins",
    "execution": "Execution ticks (verdicts, merge watch)",
    "attach": "Spec attach",
    "greenfield": "New-build setup",
    "memory": "Decision memory",
    "escalation": "Escalations",
    "jev": "Jev decisions",
    # 2026-10-29 phases 1 / 4 / 6: the checks Squad runs for the project
    "goal_run": "Real runs (end-of-goal checks)",
    "design_check": "Design checks",
    "ops_pr": "Squad-team PR checks",
    "other": "Other planning",
}

_MICROS_SQL = "COALESCE(amount_micros, COALESCE(amount_cents, 0)::bigint * 10000)"


def _db():
    import db  # noqa: PLC0415 — late import: tests monkeypatch db
    return db


# Official Jev price (typesafe.ai, docs.typesafe.ai/models.md — jev-1.13 /
# jev-1.14, long context included): $0.042 per 1M INPUT tokens ($42 per
# billion); OUTPUT tokens are free.
JEV_PRICE_IN_PER_1M_USD = 0.042
JEV_PRICE_OUT_PER_1M_USD = 0.0


def _price_env(name: str) -> Optional[float]:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return None
    try:
        v = float(raw)
    except ValueError:
        log.warning("jev_price_invalid", var=name, raw=raw[:40])
        return None
    if v >= 0:
        return v
    log.warning("jev_price_invalid", var=name, raw=raw[:40])
    return None


def jev_price() -> tuple[float, float]:
    """(input, output) USD per 1M Jev tokens. Jev is not priced by any model
    table. Precedence: SQ_JEV_PRICE_PER_1M_USD="in,out" (both, when valid) →
    SQ_JEV_PRICE_IN_PER_M / SQ_JEV_PRICE_OUT_PER_M (each independently) →
    the official price (0.042 in, 0 out)."""
    raw = (os.getenv("SQ_JEV_PRICE_PER_1M_USD") or "").strip()
    if raw:
        try:
            a, b = (float(x) for x in raw.split(",", 1))
        except ValueError:
            log.warning("jev_price_invalid", var="SQ_JEV_PRICE_PER_1M_USD", raw=raw[:40])
        else:
            if a >= 0 and b >= 0:
                return a, b
            log.warning("jev_price_invalid", var="SQ_JEV_PRICE_PER_1M_USD", raw=raw[:40])
    pin = _price_env("SQ_JEV_PRICE_IN_PER_M")
    pout = _price_env("SQ_JEV_PRICE_OUT_PER_M")
    return (JEV_PRICE_IN_PER_1M_USD if pin is None else pin,
            JEV_PRICE_OUT_PER_1M_USD if pout is None else pout)


def jev_micros(tokens_in: Any, tokens_out: Any) -> int:
    pin, pout = jev_price()
    return int(round(int(tokens_in or 0) * pin + int(tokens_out or 0) * pout))


def usd(micros: Any) -> float:
    return round(int(micros or 0) / 1_000_000, 4)


def budget_cents() -> Optional[int]:
    from initiatives import plan_store  # noqa: PLC0415
    return plan_store.budget_cents()


# ── spec membership ──────────────────────────────────────────────────────

def project_spec_ids(tenant_id: str, initiative_id: str) -> list[str]:
    """Every spec this project ran (see module doc)."""
    rows = _db().fetch_all(
        "SELECT s.id AS spec_id FROM specs s WHERE s.tenant_id = %s AND s.initiative_id = %s "
        "UNION SELECT es.spec_id FROM epic_specs es JOIN epics e ON e.id = es.epic_id "
        " WHERE e.tenant_id = %s AND e.initiative_id = %s AND es.spec_id IS NOT NULL "
        "UNION SELECT DISTINCT c.spec_id FROM costs c WHERE c.initiative_id = %s "
        " AND c.tenant_id = %s AND COALESCE(c.spec_id, '') <> ''",
        (tenant_id, initiative_id, tenant_id, initiative_id, initiative_id, tenant_id))
    return sorted({r.get("spec_id") for r in rows or []} - {None, ""})


# ── one project ──────────────────────────────────────────────────────────

def _planning_rows(tenant_id: str, initiative_id: str) -> list[dict]:
    return _db().fetch_all(
        "SELECT COALESCE(project_stage, 'other') AS stage, milestone_id, "
        f"date_trunc('day', ts) AS day, SUM({_MICROS_SQL}) AS micros, COUNT(*) AS calls "
        "FROM costs WHERE initiative_id = %s AND (tenant_id = %s OR tenant_id IS NULL) "
        "AND COALESCE(spec_id, '') = '' GROUP BY 1, 2, 3",
        (initiative_id, tenant_id)) or []


def _jev_rows(tenant_id: str, initiative_id: str) -> list[dict]:
    return _db().fetch_all(
        "SELECT decision_type, date_trunc('day', created_at) AS day, "
        "SUM(COALESCE(tokens_in, 0)) AS tin, SUM(COALESCE(tokens_out, 0)) AS tout, "
        "COUNT(*) AS calls FROM jev_calls WHERE initiative_id = %s "
        "AND (tenant_id = %s OR tenant_id IS NULL) GROUP BY 1, 2",
        (initiative_id, tenant_id)) or []


def _spec_rows(spec_ids: list[str]) -> list[dict]:
    if not spec_ids:
        return []
    return _db().fetch_all(
        f"SELECT spec_id, date_trunc('day', ts) AS day, SUM({_MICROS_SQL}) AS micros, "
        "COUNT(*) AS calls FROM costs WHERE spec_id = ANY(%s) GROUP BY 1, 2",
        (spec_ids,)) or []


def _day(v: Any) -> str:
    return str(v)[:10] if v is not None else ""


def _add(acc: dict, key: str, micros: int, calls: int, **extra) -> None:
    b = acc.setdefault(key, {"micros": 0, "calls": 0, **extra})
    b["micros"] += micros
    b["calls"] += calls


def summary(tenant_id: str, initiative_id: str, *, detail: bool = True,
            trend_days: int = 30) -> Optional[dict]:
    """The cost of one project. None when it isn't this tenant's project."""
    ini = _db().fetch_one(
        "SELECT * FROM initiatives WHERE id = %s AND tenant_id = %s",
        (initiative_id, tenant_id))
    if not ini:
        return None
    spec_ids = project_spec_ids(tenant_id, initiative_id)
    by_stage: dict[str, dict] = {}
    by_day: dict[str, int] = {}
    ms_plan: dict[int, int] = {}
    planning_llm = 0
    for r in _planning_rows(tenant_id, initiative_id):
        m = int(r.get("micros") or 0)
        planning_llm += m
        _add(by_stage, r.get("stage") or "other", m, int(r.get("calls") or 0))
        by_day[_day(r.get("day"))] = by_day.get(_day(r.get("day")), 0) + m
        if r.get("milestone_id"):
            ms_plan[int(r["milestone_id"])] = ms_plan.get(int(r["milestone_id"]), 0) + m
    jev_total = 0
    jev_by_type: dict[str, dict] = {}
    for r in _jev_rows(tenant_id, initiative_id):
        m = jev_micros(r.get("tin"), r.get("tout"))
        jev_total += m
        _add(jev_by_type, r.get("decision_type") or "?", m, int(r.get("calls") or 0))
        by_day[_day(r.get("day"))] = by_day.get(_day(r.get("day")), 0) + m
    if jev_by_type:
        by_stage["jev"] = {"micros": jev_total,
                           "calls": sum(b["calls"] for b in jev_by_type.values())}
    per_spec: dict[str, dict] = {}
    for r in _spec_rows(spec_ids):
        m = int(r.get("micros") or 0)
        _add(per_spec, r["spec_id"], m, int(r.get("calls") or 0))
        by_day[_day(r.get("day"))] = by_day.get(_day(r.get("day")), 0) + m
    execution = sum(s["micros"] for s in per_spec.values())
    planning = planning_llm + jev_total
    total = planning + execution
    cap = budget_cents()
    spent_c = int(round(total / 10_000))
    out: dict = {
        "initiative_id": initiative_id, "tenant_id": tenant_id, "name": ini.get("name"),
        "status": ini.get("status"), "kind": ini.get("kind"),
        "created_at": str(ini.get("created_at") or ""),
        "tracked_since": str(ini.get("cost_tracked_since") or "") or None,
        "total_micros": total, "total_usd": usd(total), "spent_cents": spent_c,
        "planning_usd": usd(planning), "planning_llm_usd": usd(planning_llm),
        "jev_usd": usd(jev_total), "execution_usd": usd(execution),
        "specs_count": len(spec_ids),
        "budget": {"cap_cents": cap, "spent_cents": spent_c,
                   "pct": (round(spent_c * 100 / cap, 1) if cap else None)},
        "jev_price_per_1m_usd": list(jev_price()),
    }
    if not detail:
        return out
    out["planning_by_stage"] = sorted(
        ({"stage": k, "label": STAGE_LABELS.get(k, k), "usd": usd(b["micros"]),
          "calls": b["calls"]} for k, b in by_stage.items()), key=lambda x: -x["usd"])
    out["jev_by_type"] = sorted(
        ({"decision_type": k, "usd": usd(b["micros"]), "calls": b["calls"]}
         for k, b in jev_by_type.items()), key=lambda x: -x["usd"])
    meta = {r["id"]: r for r in (_db().fetch_all(
        "SELECT id, left(user_message, 140) AS title, state, milestone_id, feature_id, "
        "created_at FROM specs WHERE id = ANY(%s)", (spec_ids,)) if spec_ids else [])}
    phase_of = {r["spec_id"]: r["phase_id"] for r in _db().fetch_all(
        "SELECT es.spec_id, es.phase_id FROM epic_specs es JOIN epics e ON e.id = es.epic_id "
        "WHERE e.tenant_id = %s AND e.initiative_id = %s AND es.spec_id IS NOT NULL",
        (tenant_id, initiative_id)) or []}
    specs = []
    for sid in spec_ids:
        m = meta.get(sid) or {}
        ps = per_spec.get(sid) or {"micros": 0, "calls": 0}
        specs.append({"spec_id": sid, "title": m.get("title") or "", "state": m.get("state"),
                      "milestone_id": m.get("milestone_id") or phase_of.get(sid),
                      "usd": usd(ps["micros"]), "calls": ps["calls"],
                      "created_at": str(m.get("created_at") or "")})
    specs.sort(key=lambda s: -s["usd"])
    out["specs"] = specs
    phases = _db().fetch_all(
        "SELECT p.id, p.title, p.order_idx, p.status, e.id AS epic_id, e.title AS feature "
        "FROM epic_phases p JOIN epics e ON e.id = p.epic_id "
        "WHERE e.tenant_id = %s AND e.initiative_id = %s ORDER BY e.id, p.order_idx",
        (tenant_id, initiative_id)) or []
    ms = []
    for i, p in enumerate(phases, 1):
        pid = int(p["id"])
        mine = [s for s in specs if s.get("milestone_id") and int(s["milestone_id"]) == pid]
        ex = sum(int((per_spec.get(s["spec_id"]) or {}).get("micros") or 0) for s in mine)
        pl = ms_plan.get(pid, 0)
        ms.append({"milestone_id": pid, "n": i, "title": p.get("title"),
                   "feature": p.get("feature"), "status": p.get("status"),
                   "planning_usd": usd(pl), "execution_usd": usd(ex), "usd": usd(pl + ex),
                   "specs": len(mine)})
    out["milestones"] = ms
    today = datetime.now(timezone.utc).date()
    out["trend"] = [{"day": d, "usd": usd(by_day.get(d, 0))}
                    for d in ((today - timedelta(days=k)).isoformat()
                              for k in range(trend_days - 1, -1, -1))]
    out["first_day"] = min((d for d in by_day if d), default=None)
    return out


def spent_cents(tenant_id: str, initiative_id: str) -> int:
    """The project's total in cents (planning + execution) — the budget cap."""
    s = summary(tenant_id, initiative_id, detail=False)
    return int((s or {}).get("spent_cents") or 0)


# ── all projects (Ops list) ─────────────────────────────────────────────

def overview(tenant_id: Optional[str] = None) -> dict:
    """Per tenant → per project totals (Ops "Projects" view). Bounded: a few
    grouped queries over attributed rows + the project specs only."""
    db = _db()
    where, args = ("WHERE i.tenant_id = %s", (tenant_id,)) if tenant_id else ("", ())
    inis = db.fetch_all(
        "SELECT i.id, i.tenant_id, i.name, i.status, i.kind, i.created_at, "
        "i.cost_tracked_since, t.name AS tenant_name FROM initiatives i "
        f"LEFT JOIN tenants t ON t.id = i.tenant_id {where} ORDER BY i.created_at DESC "
        "LIMIT 500", args) or []
    ids = [r["id"] for r in inis]
    cap = budget_cents()
    if not ids:
        return {"tenants": [], "budget_cap_cents": cap, "jev_price_per_1m_usd": list(jev_price())}
    week = datetime.now(timezone.utc) - timedelta(days=7)
    plan = {r["initiative_id"]: r for r in db.fetch_all(
        f"SELECT initiative_id, SUM({_MICROS_SQL}) AS micros, "
        f"SUM(CASE WHEN ts >= %s THEN {_MICROS_SQL} ELSE 0 END) AS week, "
        "MAX(ts) AS last_ts FROM costs WHERE initiative_id = ANY(%s) "
        "AND COALESCE(spec_id, '') = '' GROUP BY 1", (week, ids)) or []}
    jev = {r["initiative_id"]: r for r in db.fetch_all(
        "SELECT initiative_id, SUM(COALESCE(tokens_in, 0)) AS tin, "
        "SUM(COALESCE(tokens_out, 0)) AS tout, "
        "SUM(CASE WHEN created_at >= %s THEN COALESCE(tokens_in, 0) ELSE 0 END) AS wtin, "
        "SUM(CASE WHEN created_at >= %s THEN COALESCE(tokens_out, 0) ELSE 0 END) AS wtout, "
        "MAX(created_at) AS last_ts FROM jev_calls WHERE initiative_id = ANY(%s) GROUP BY 1",
        (week, week, ids)) or []}
    links = db.fetch_all(
        "SELECT id AS spec_id, initiative_id FROM specs WHERE initiative_id = ANY(%s) "
        "UNION SELECT es.spec_id, e.initiative_id FROM epic_specs es "
        "JOIN epics e ON e.id = es.epic_id WHERE e.initiative_id = ANY(%s) "
        "AND es.spec_id IS NOT NULL "
        "UNION SELECT DISTINCT spec_id, initiative_id FROM costs WHERE initiative_id = ANY(%s) "
        "AND COALESCE(spec_id, '') <> ''", (ids, ids, ids)) or []
    specs_of: dict[str, set] = {}
    for r in links:
        specs_of.setdefault(r["initiative_id"], set()).add(r["spec_id"])
    all_specs = sorted({s for v in specs_of.values() for s in v})
    spec_cost = {r["spec_id"]: r for r in (db.fetch_all(
        f"SELECT spec_id, SUM({_MICROS_SQL}) AS micros, "
        f"SUM(CASE WHEN ts >= %s THEN {_MICROS_SQL} ELSE 0 END) AS week, MAX(ts) AS last_ts "
        "FROM costs WHERE spec_id = ANY(%s) GROUP BY 1", (week, all_specs)) if all_specs
        else [])}
    tenants: dict[str, dict] = {}
    for i in inis:
        iid = i["id"]
        p, j = plan.get(iid) or {}, jev.get(iid) or {}
        sids = specs_of.get(iid) or set()
        ex = sum(int((spec_cost.get(s) or {}).get("micros") or 0) for s in sids)
        exw = sum(int((spec_cost.get(s) or {}).get("week") or 0) for s in sids)
        pl = int(p.get("micros") or 0) + jev_micros(j.get("tin"), j.get("tout"))
        plw = int(p.get("week") or 0) + jev_micros(j.get("wtin"), j.get("wtout"))
        total = pl + ex
        spent_c = int(round(total / 10_000))
        lasts = [x for x in [p.get("last_ts"), j.get("last_ts")]
                 + [(spec_cost.get(s) or {}).get("last_ts") for s in sids] if x]
        row = {"initiative_id": iid, "name": i.get("name"), "status": i.get("status"),
               "kind": i.get("kind"), "created_at": str(i.get("created_at") or ""),
               "tracked_since": str(i.get("cost_tracked_since") or "") or None,
               "total_usd": usd(total), "planning_usd": usd(pl), "execution_usd": usd(ex),
               "last_7d_usd": usd(plw + exw), "specs": len(sids), "spent_cents": spent_c,
               "budget_pct": round(spent_c * 100 / cap, 1) if cap else None,
               "last_activity": str(max(lasts)) if lasts else None}
        t = tenants.setdefault(i["tenant_id"], {
            "tenant_id": i["tenant_id"], "tenant_name": i.get("tenant_name") or i["tenant_id"],
            "total_usd": 0.0, "planning_usd": 0.0, "execution_usd": 0.0, "projects": []})
        t["projects"].append(row)
        for k in ("total_usd", "planning_usd", "execution_usd"):
            t[k] = round(t[k] + row[k], 4)
    out = sorted(tenants.values(), key=lambda t: -t["total_usd"])
    for t in out:
        t["projects"].sort(key=lambda r: -r["total_usd"])
    return {"tenants": out, "budget_cap_cents": cap, "jev_price_per_1m_usd": list(jev_price())}


# ── customer-facing line ─────────────────────────────────────────────────

def sees_billing(member: Optional[dict]) -> bool:
    """Roles that already see billing: the portal Billing page is gated by
    verify_admin_token → security.admin_roles.ADMIN_ROLES (owner, super_admin)."""
    from security.admin_roles import ADMIN_ROLES  # noqa: PLC0415
    return bool(member) and (member.get("role") or "") in ADMIN_ROLES


def customer_cost(s: Optional[dict]) -> Optional[dict]:
    """The small block customers with billing access see."""
    if not s:
        return None
    cap = (s.get("budget") or {}).get("cap_cents")
    return {"total_usd": s["total_usd"], "planning_usd": s["planning_usd"],
            "execution_usd": s["execution_usd"], "cap_usd": (cap / 100) if cap else None,
            "pct": (s.get("budget") or {}).get("pct"), "tracked_since": s.get("tracked_since")}


def cost_line(c: Optional[dict], lang: str = "en") -> str:
    if not c:
        return ""
    ar = (lang or "en").startswith("ar")
    tot = "$" + f"{c['total_usd']:.2f}"
    pl = "$" + f"{c['planning_usd']:.2f}"
    ex = "$" + f"{c['execution_usd']:.2f}"
    split = f" (تخطيط {pl} · تنفيذ {ex})" if ar else f" (planning {pl} · execution {ex})"
    if c.get("cap_usd"):
        cap = "$" + f"{c['cap_usd']:.2f}"
        pct = f"{(c.get('pct') or 0):.0f}%"
        head = (f"💸 التكلفة لهلّق: {tot} من ميزانية {cap} ({pct})" if ar else
                f"💸 Cost so far: {tot} of {cap} budget ({pct})")
    else:
        head = f"💸 التكلفة لهلّق: {tot}" if ar else f"💸 Cost so far: {tot}"
    return head + split


def cost_line_for(tenant_id: str, initiative_id: str, member: Optional[dict],
                  lang: str = "en") -> str:
    """'' unless the member sees billing; never raises (enrichment only)."""
    try:
        if not sees_billing(member):
            return ""
        return cost_line(customer_cost(summary(tenant_id, initiative_id, detail=False)), lang)
    except Exception as e:  # cost line is enrichment, never a blocker
        log.warning("project_cost_line_failed", initiative_id=initiative_id, error=str(e)[:160])
        return ""
