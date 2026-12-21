"""api/ops_v2/cost_explorer.py — Ops cost explorer: any day / date range, owner timezone.

  GET /api/admin/v2/costs/explorer?from=YYYY-MM-DD&to=YYYY-MM-DD&tz=UTC|+03:00
                                   [&tenant_id=&project=&spec_id=&stage=&model=&unattributed=1]

Owner ask (Alex 2026-11-12): "filter by date and see what we spent on day X —
and make sure the numbers are recorded correctly".

Money = the RECORDED ledger amount (costs.amount_micros, cents fallback for
pre-070 rows — _common.MICROS_SQL). Never re-priced from tokens: a row is
worth what the meter booked at call time (DeepSeek peak 2x, pricing rows that
changed later, ...). Every breakdown is rolled up in Python from ONE grouped
query (day x tenant x project x spec x stage x model x entry), so every
breakdown sums to the same total by construction; the unattributed bucket is
always its own row, never folded away and never cut by a LIMIT.

Day boundaries follow the chosen timezone (a fixed UTC offset: UTC or the
owner's GMT+3): day D = [D 00:00 local, D+1 00:00 local).

ops-cost-explorer (default on; "off" in the flag store = the previous cube
page, no restart).
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional

from api.ops_v2 import _common as c
from api.ops_v2.projects import PROJECT_OF_COST_SQL

MAX_DAYS = 92
UNATTRIBUTED = "~unattributed"
NONE_KEY = "~none"          # filter value that selects the EMPTY bucket of a dimension
_OFF = {"off", "false", "0", "no", "disabled"}
_TZ_RE = re.compile(r"^(?:UTC|GMT)?\s*([+-])(\d{1,2})(?::?(\d{2}))?$", re.I)
_M = c.MICROS_SQL.replace("amount_", "c.amount_")
# squad-core: the repo project of a row (costs.project_id, else its request's todos) comes
# first; a hosted initiative id is only a fallback for old rows.
_PROJECT = PROJECT_OF_COST_SQL

# Spec states whose spend produced nothing for the customer (cost audit 2026-11-10 §1d).
FAILED_SPEC_STATES = ("failed", "cancelled", "rejected", "no_changes_needed", "expired")


# ── window ────────────────────────────────────────────────────────────────

def parse_tz(tz: Optional[str]) -> tuple[str, int]:
    """'UTC' | '+03:00' | 'GMT+3' | '-0530' → (label, offset minutes). Unknown → UTC."""
    s = (tz or "").strip()
    if not s or s.upper() in ("UTC", "GMT", "Z"):
        return "UTC", 0
    m = _TZ_RE.match(s)
    if not m:
        return "UTC", 0
    mins = int(m.group(2)) * 60 + int(m.group(3) or 0)
    if mins > 14 * 60:
        return "UTC", 0
    off = -mins if m.group(1) == "-" else mins
    if off == 0:
        return "UTC", 0
    return f"UTC{'+' if off > 0 else '-'}{abs(off) // 60:02d}:{abs(off) % 60:02d}", off


def _d(s: Optional[str]) -> Optional[date]:
    """'YYYY-MM-DD' → date; anything else (or an impossible date) → None."""
    v = (s or "").strip()[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        return None
    try:
        return date.fromisoformat(v)
    except ValueError as e:
        c.log.debug("cost_explorer.bad_date", value=v, error=str(e)[:60])
        return None


def parse_window(frm: Optional[str], to: Optional[str], tz: Optional[str],
                 now: Optional[datetime] = None) -> dict:
    """Local dates [from, to] (inclusive) in tz → UTC instants [start, end).
    Default = today (local). Swapped bounds are put in order; at most MAX_DAYS."""
    label, off = parse_tz(tz)
    now = now or datetime.now(timezone.utc)
    today = (now + timedelta(minutes=off)).date()
    d0, d1 = _d(frm) or _d(to) or today, _d(to) or _d(frm) or today
    if d1 < d0:
        d0, d1 = d1, d0
    if (d1 - d0).days + 1 > MAX_DAYS:
        d0 = d1 - timedelta(days=MAX_DAYS - 1)
    shift = timedelta(minutes=off)
    start = datetime.combine(d0, time(0), tzinfo=timezone.utc) - shift
    end = datetime.combine(d1 + timedelta(days=1), time(0), tzinfo=timezone.utc) - shift
    return {"from": d0.isoformat(), "to": d1.isoformat(), "tz": label, "offset_min": off,
            "start": start, "end": end, "days": (d1 - d0).days + 1,
            "partial": end > now, "today": today.isoformat()}


def local_day(ts: datetime, offset_min: int) -> str:
    """The local calendar day of a UTC instant (the same rule the SQL uses)."""
    return (ts.astimezone(timezone.utc) + timedelta(minutes=offset_min)).date().isoformat()


# ── filters + the one grouped query ─────────────────────────────────────

FILTERS = {
    "tenant_id": "COALESCE(c.tenant_id, '')",
    "spec_id": "COALESCE(c.spec_id, '')",
    "stage": "COALESCE(NULLIF(c.stage, ''), c.metadata->>'stage', '')",
    "model": "COALESCE(NULLIF(c.model, ''), c.kind)",
    "project": f"COALESCE({_PROJECT}, NULLIF(c.initiative_id, ''), s.initiative_id, '')",
}


def clean_filters(raw: Optional[dict]) -> dict:
    out = {k: str(v).strip()[:120] for k, v in (raw or {}).items()
           if k in FILTERS and v is not None and str(v).strip()}
    if (raw or {}).get("unattributed") in (True, 1, "1", "true", "yes", "on"):
        out["unattributed"] = "1"
    return out


def where_sql(win: dict, filters: dict) -> tuple[str, list]:
    """WHERE for the window + filters (values always bound as params)."""
    sql, args = ["c.ts >= %s AND c.ts < %s"], [win["start"], win["end"]]
    for k, expr in FILTERS.items():
        v = filters.get(k)
        if v:
            sql.append(f"{expr} = %s")
            args.append("" if v in (NONE_KEY, UNATTRIBUTED) else v)
    if filters.get("unattributed"):
        sql.append("COALESCE(c.tenant_id, '') = '' AND NOT COALESCE(c.metadata ? 'platform', false)")
    return " AND ".join(sql), args


def fine_sql(where: str) -> str:
    """The ONE grouped query (first param = the tz offset in minutes)."""
    day = "((c.ts + make_interval(mins => %s)) AT TIME ZONE 'UTC')::date"
    return (
        f"SELECT {day} AS day, NULLIF(c.tenant_id, '') AS tenant_id, "
        "COALESCE(c.metadata ? 'platform', false) AS platform, "
        f"COALESCE({_PROJECT}, NULLIF(c.initiative_id, ''), NULLIF(s.initiative_id, '')) AS project, "
        "NULLIF(c.spec_id, '') AS spec_id, "
        "COALESCE(NULLIF(c.stage, ''), c.metadata->>'stage', '') AS stage, "
        "COALESCE(NULLIF(c.model, ''), c.kind) AS model, "
        "COALESCE(c.metadata->>'entry', '') AS entry, "
        f"SUM({_M})::bigint AS micros, COUNT(*) AS calls "
        "FROM costs c LEFT JOIN specs s ON s.id = c.spec_id "
        f"WHERE {where} GROUP BY 1, 2, 3, 4, 5, 6, 7, 8")


# ── classification (pure) ────────────────────────────────────────────────

_NAMED_STAGES = {"workspace_docs": "workspace_docs", "epic_analysis": "epic_analysis",
                 "discovery": "discovery", "ask": "/ask", "diagnosis": "diagnosis"}
_CHAT_STAGES = ("classification", "routing", "metadata", "conversation_summary", "translate", "reply_lang")


def feature_of(stage: str, entry: str, spec_id: Optional[str], platform: bool) -> str:
    """Product feature of a ledger row — the owner's buckets."""
    st, en = (stage or "").lower(), (entry or "").lower()
    if platform:
        return "platform"
    if st in _NAMED_STAGES:
        return _NAMED_STAGES[st]
    if spec_id:
        return "spec_pipeline"
    if "run_indexing" in en or st.startswith("atlas_"):
        return "indexing"
    if en.startswith(("arq:", "durable:", "cron:")):
        return "background"
    if st == "spec_generation":
        return "spec_draft"
    if st in _CHAT_STAGES:
        return "chat"
    return "other"


_OVERHEAD_FEATURES = {"platform", "workspace_docs", "indexing", "background"}


def class_of(feature: str, tenant_id: Optional[str], spec_state: Optional[str]) -> str:
    """billable | overhead | unattributed (spend of failed specs = overhead)."""
    if feature == "platform":
        return "overhead"
    if not tenant_id:
        return "unattributed"
    if feature in _OVERHEAD_FEATURES or (spec_state or "") in FAILED_SPEC_STATES:
        return "overhead"
    return "billable"


# ── roll-up (pure) ───────────────────────────────────────────────────────

DIMS = ("day", "tenant", "project", "spec", "stage", "feature", "model", "class")


def _add(d: dict, key: str, m: int, n: int) -> None:
    b = d.setdefault(key, [0, 0])
    b[0] += m
    b[1] += n


def _rows(d: dict, total: int) -> list[dict]:
    out = [{"key": k, "usd": c.usd(m), "micros": m, "calls": n,
            "share_pct": round(m * 100 / total, 1) if total else 0.0} for k, (m, n) in d.items()]
    return sorted(out, key=lambda r: (-r["micros"], r["key"]))


def keys_of(g: dict, spec_states: dict) -> dict:
    """One fine group → its key in every dimension."""
    tid, plat, sid = g.get("tenant_id"), bool(g.get("platform")), g.get("spec_id")
    feat = feature_of(g.get("stage") or "", g.get("entry") or "", sid, plat)
    project = g.get("project") or ("~platform" if plat else "~standalone_spec" if sid
                                   else "~tenant_level" if tid else UNATTRIBUTED)
    return {"day": str(g.get("day")), "tenant": "platform" if plat else (tid or UNATTRIBUTED),
            "project": project, "spec": sid or "~no_spec", "stage": g.get("stage") or "(none)",
            "feature": feat, "model": g.get("model") or "(none)",
            "class": class_of(feat, tid, spec_states.get(sid or ""))}


def rollup(fine: list[dict], spec_states: Optional[dict] = None) -> dict:
    """Fine groups → totals + every breakdown. Each breakdown sums to the total."""
    spec_states = spec_states or {}
    dims: dict[str, dict] = {k: {} for k in DIMS}
    day_class: dict[str, dict] = defaultdict(lambda: defaultdict(int))
    total = calls = 0
    for g in fine:
        m, n = int(g.get("micros") or 0), int(g.get("calls") or 0)
        total, calls = total + m, calls + n
        ks = keys_of(g, spec_states)
        for dim in DIMS:
            _add(dims[dim], ks[dim], m, n)
        day_class[ks["day"]][ks["class"]] += m
    out: dict = {"total_micros": total, "total_usd": c.usd(total), "calls": calls}
    out.update({f"by_{k}": _rows(v, total) for k, v in dims.items()})
    for r in out["by_day"]:
        r["classes"] = {k: c.usd(v) for k, v in day_class[r["key"]].items()}
        r["class_micros"] = dict(day_class[r["key"]])
    out["by_day"].sort(key=lambda r: r["key"])
    un = dims["tenant"].get(UNATTRIBUTED, [0, 0])
    out["unattributed"] = {"usd": c.usd(un[0]), "micros": un[0], "calls": un[1],
                           "share_pct": round(un[0] * 100 / total, 1) if total else 0.0}
    return out


def spec_averages(by_spec: list[dict], specs: dict) -> dict:
    """Per-spec and per-PR averages of the window's spend (in-window part of a
    spec only; PR = a distinct pull-request URL of the spec's milestones)."""
    sp = [r for r in by_spec if not r["key"].startswith("~")]
    usd = sum(r["micros"] for r in sp)
    with_pr = [r for r in sp if (specs.get(r["key"]) or {}).get("prs")]
    pr_urls = {u for r in with_pr for u in specs[r["key"]]["prs"]}
    pr_m = sum(r["micros"] for r in with_pr)
    return {"specs": len(sp), "spec_usd": c.usd(usd),
            "avg_per_spec_usd": c.usd(usd // len(sp)) if sp else None,
            "specs_with_pr": len(with_pr), "prs": len(pr_urls), "spec_with_pr_usd": c.usd(pr_m),
            "avg_per_spec_with_pr_usd": c.usd(pr_m // len(with_pr)) if with_pr else None,
            "avg_per_pr_usd": c.usd(pr_m // len(pr_urls)) if pr_urls else None}


# ── labels (names, spec code + title + PR links) ────────────────────────

def _labels(res: dict) -> None:
    tids = [r["key"] for r in res["by_tenant"] if not r["key"].startswith(("~", "platform"))]
    if tids:
        names = {x["id"]: x.get("name") for x in c.rows("SELECT id, name FROM tenants WHERE id = ANY(%s)", (tids,))}
        for r in res["by_tenant"]:
            r["label"] = names.get(r["key"])
    pids = [r["key"] for r in res["by_project"] if not r["key"].startswith("~")]
    if pids:
        names = {x["id"]: x.get("name") for x in c.rows(
            "SELECT id, name FROM projects WHERE id = ANY(%s) UNION ALL "
            "SELECT id, name FROM initiatives WHERE id = ANY(%s)", (pids, pids))}
        for r in res["by_project"]:
            r["label"] = names.get(r["key"])


def spec_info(ids: list[str]) -> dict:
    """spec_id → {code, title, state, prs[]} (ids, the Ops spec title, PR URLs)."""
    if not ids:
        return {}
    out = {r["id"]: {"code": r.get("ref_code"), "title": r.get("title"), "state": r.get("state"),
                     "pr_opened_at": r.get("pr_opened_at"), "merged_at": r.get("merged_at"), "prs": []}
           for r in c.rows("SELECT id, ref_code, left(user_message, 90) AS title, state, "
                           "pr_opened_at, merged_at FROM specs WHERE id = ANY(%s)", (ids,), timeout_ms=8000)}
    for r in c.rows("SELECT DISTINCT t.spec_id, m.pr_url FROM todos t JOIN milestones m ON m.todo_id = t.id "
                    "WHERE t.spec_id = ANY(%s) AND COALESCE(m.pr_url, '') <> ''", (ids,), timeout_ms=8000):
        if r["spec_id"] in out:
            out[r["spec_id"]]["prs"].append(r["pr_url"])
    for v in out.values():
        v["prs"].sort()
    return out


def explorer(frm: Optional[str] = None, to: Optional[str] = None, tz: Optional[str] = None,
             filters: Optional[dict] = None) -> dict:
    win = parse_window(frm, to, tz)
    flt = clean_filters(filters)
    where, args = where_sql(win, flt)
    fine = c.rows(fine_sql(where), [win["offset_min"]] + args, timeout_ms=15000)
    sids = sorted({g["spec_id"] for g in fine if g.get("spec_id")})
    specs = c.section("specs", lambda: spec_info(sids))
    specs_ok = specs if isinstance(specs, dict) and "error" not in specs else {}
    res = rollup(fine, {k: v.get("state") for k, v in specs_ok.items()})
    for r in res["by_spec"]:
        r.update(specs_ok.get(r["key"]) or {})
    res["averages"] = spec_averages(res["by_spec"], specs_ok)
    lab = c.section("labels", lambda: _labels(res))
    out = {"enabled": True, "window": win, "filters": flt, **res,
           "basis": "recorded ledger amounts (costs.amount_micros); never re-priced from tokens",
           "as_of": datetime.now(timezone.utc).isoformat()}
    for name, v in (("specs_error", specs), ("labels_error", lab)):
        if isinstance(v, dict) and "error" in v:
            out[name] = v["error"]
    return c.jsonable(out)


def explorer_cached(frm: Optional[str], to: Optional[str], tz: Optional[str], filters: Optional[dict]) -> dict:
    flt = clean_filters(filters)
    key = "costx:" + "|".join(str(x) for x in (frm, to, tz, sorted(flt.items())))
    return c.cached(key, 30, lambda: explorer(frm, to, tz, flt))
