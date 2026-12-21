"""api/ops_v2/cost_rows.py — drill-down rows + CSV export for the cost explorer.

  GET /api/admin/v2/costs/rows?from=&to=&tz=&[filters]&limit=&offset=
  GET /api/admin/v2/costs/export.csv?from=&to=&tz=&[filters]&kind=summary|rows

Same window, timezone and filters as api/ops_v2/cost_explorer.py; money is the
RECORDED amount of each row (amount_micros), never re-priced. Rows carry ids,
tokens, stage/model/entry — never prompt or message content.
"""
from __future__ import annotations

import csv
import io
from typing import Iterator, Optional

from api.ops_v2 import _common as c
from api.ops_v2 import cost_explorer as x

MAX_EXPORT_ROWS = 300_000
_CHUNK = 5000
_M = c.MICROS_SQL.replace("amount_", "c.amount_")

ROW_COLS = ("id", "ts_utc", "local_day", "tenant_id", "project", "spec_id", "spec_code", "stage",
            "feature", "class", "model", "entry", "input_tokens", "output_tokens", "cache_read_tokens",
            "cache_write_tokens", "amount_micros", "amount_usd", "outcome", "src")


def rows_sql(where: str, keyset: bool = False) -> str:
    more = " AND (c.ts, c.id) > (%s, %s)" if keyset else ""
    return (
        "SELECT c.id, c.ts, NULLIF(c.tenant_id, '') AS tenant_id, "
        "COALESCE(c.metadata ? 'platform', false) AS platform, "
        "COALESCE(NULLIF(c.initiative_id, ''), NULLIF(s.initiative_id, '')) AS project, "
        "NULLIF(c.spec_id, '') AS spec_id, s.ref_code AS spec_code, s.state AS spec_state, "
        "COALESCE(NULLIF(c.stage, ''), c.metadata->>'stage', '') AS stage, "
        "COALESCE(NULLIF(c.model, ''), c.kind) AS model, COALESCE(c.metadata->>'entry', '') AS entry, "
        "COALESCE(c.input_tokens, 0) AS input_tokens, COALESCE(c.output_tokens, 0) AS output_tokens, "
        "COALESCE(c.cache_read_tokens, 0) AS cache_read_tokens, "
        "COALESCE(c.cache_write_tokens, 0) AS cache_write_tokens, "
        f"{_M}::bigint AS amount_micros, COALESCE(c.metadata->>'outcome', 'ok') AS outcome, "
        "c.metadata->>'src' AS src "
        f"FROM costs c LEFT JOIN specs s ON s.id = c.spec_id WHERE {where}{more}")


def shape_row(r: dict, offset_min: int) -> dict:
    """Pure: one ledger row → the drill-down/CSV shape."""
    feat = x.feature_of(r.get("stage") or "", r.get("entry") or "", r.get("spec_id"), bool(r.get("platform")))
    m = int(r.get("amount_micros") or 0)
    return {"id": int(r["id"]), "ts_utc": r["ts"].isoformat() if r.get("ts") else None,
            "local_day": x.local_day(r["ts"], offset_min) if r.get("ts") else None,
            "tenant_id": "platform" if r.get("platform") else (r.get("tenant_id") or x.UNATTRIBUTED),
            "project": r.get("project") or "", "spec_id": r.get("spec_id") or "",
            "spec_code": r.get("spec_code") or "", "stage": r.get("stage") or "", "feature": feat,
            "class": x.class_of(feat, r.get("tenant_id"), r.get("spec_state")),
            "model": r.get("model") or "", "entry": r.get("entry") or "",
            "input_tokens": int(r.get("input_tokens") or 0), "output_tokens": int(r.get("output_tokens") or 0),
            "cache_read_tokens": int(r.get("cache_read_tokens") or 0),
            "cache_write_tokens": int(r.get("cache_write_tokens") or 0),
            "amount_micros": m, "amount_usd": c.usd(m), "outcome": r.get("outcome") or "ok",
            "src": r.get("src") or ""}


def rows_page(frm: Optional[str], to: Optional[str], tz: Optional[str], filters: Optional[dict],
              limit: int = 200, offset: int = 0, order: str = "cost") -> dict:
    """One page of the window's rows (most expensive first, or newest first)."""
    win = x.parse_window(frm, to, tz)
    flt = x.clean_filters(filters)
    where, args = x.where_sql(win, flt)
    limit, offset = max(1, min(int(limit), 1000)), max(0, int(offset))
    by = f"{_M} DESC, c.id DESC" if order == "cost" else "c.ts DESC, c.id DESC"
    raw = c.rows(rows_sql(where) + f" ORDER BY {by} LIMIT %s OFFSET %s", args + [limit + 1, offset],
                 timeout_ms=15000)
    tot = c.one(f"SELECT COUNT(*) AS n, SUM({_M})::bigint AS micros FROM costs c "
                f"LEFT JOIN specs s ON s.id = c.spec_id WHERE {where}", args, timeout_ms=15000) or {}
    return c.jsonable({"enabled": True, "window": win, "filters": flt, "limit": limit, "offset": offset,
                       "has_more": len(raw) > limit, "count": int(tot.get("n") or 0),
                       "total_micros": int(tot.get("micros") or 0), "total_usd": c.usd(tot.get("micros")),
                       "rows": [shape_row(r, win["offset_min"]) for r in raw[:limit]]})


def _csv(rows: list[list]) -> str:
    buf = io.StringIO()
    csv.writer(buf).writerows(rows)
    return buf.getvalue()


def summary_csv(res: dict) -> str:
    """Pure: explorer payload → one CSV with every breakdown (dimension,key,…)."""
    w = res.get("window") or {}
    out = [["# window", w.get("from"), w.get("to"), w.get("tz"), "basis", res.get("basis")],
           ["dimension", "key", "label", "spec_code", "usd", "micros", "calls", "share_pct", "prs"]]
    out.append(["total", "", "", "", res.get("total_usd"), res.get("total_micros"), res.get("calls"), 100, ""])
    for dim in x.DIMS:
        for r in res.get(f"by_{dim}") or []:
            out.append([dim, r["key"], r.get("label") or r.get("title") or "", r.get("code") or "",
                        r["usd"], r["micros"], r["calls"], r["share_pct"], " ".join(r.get("prs") or [])])
    return _csv(out)


def rows_csv(frm: Optional[str], to: Optional[str], tz: Optional[str], filters: Optional[dict]) -> Iterator[str]:
    """Every row of the window, oldest first, streamed in keyset chunks."""
    win = x.parse_window(frm, to, tz)
    where, args = x.where_sql(win, x.clean_filters(filters))
    yield _csv([list(ROW_COLS)])
    last, sent = None, 0
    while sent < MAX_EXPORT_ROWS:
        params = args + ([last[0], last[1]] if last else []) + [_CHUNK]
        chunk = c.rows(rows_sql(where, keyset=last is not None) + " ORDER BY c.ts, c.id LIMIT %s",
                       params, timeout_ms=20000)
        if not chunk:
            return
        yield _csv([[shape_row(r, win["offset_min"])[k] for k in ROW_COLS] for r in chunk])
        sent += len(chunk)
        last = (chunk[-1]["ts"], chunk[-1]["id"])
    yield f"# truncated at {MAX_EXPORT_ROWS} rows — narrow the window\n"
