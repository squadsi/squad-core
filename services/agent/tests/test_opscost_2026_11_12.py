"""opscost 2026-11-12 — Ops cost explorer (date range / day / GMT+3, recorded
amounts, every breakdown, drill-down, CSV) + recording fixes.

Synthetic fixtures only (no customer data); the DB is monkeypatched. The same
fixtures run against a real Postgres in test_opscost_pg_integration_2026_11_12.py.
"""
from __future__ import annotations

import csv
import io
import random
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import pytest

from api.ops_v2 import _common as c
from api.ops_v2 import cost_explorer as x
from api.ops_v2 import cost_rows as cr
from api.ops_v2 import costs as cube

UTC = timezone.utc


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=UTC)


# ── fixtures: ledger rows (what the costs table holds) ───────────────────

def fixture_rows(n: int = 600, seed: int = 7) -> list[dict]:
    """Deterministic synthetic ledger rows across 11-08 .. 11-12 UTC, incl. rows
    right at the UTC and GMT+3 midnights, unattributed rows, platform rows,
    rows without a stage and the new stages."""
    rnd = random.Random(seed)
    stages = ["planning", "execution", "discovery", "ask", "workspace_docs", "epic_analysis",
              "metadata", "atlas_summary", "spec_generation", "validation", ""]
    out = []
    base = _ts("2026-11-08T00:00:00")
    for i in range(n):
        ts = base + timedelta(seconds=rnd.randrange(0, 5 * 86400))
        spec = rnd.choice([None, None, "spec_a", "spec_b", "spec_c", "spec_fail"])
        tenant = rnd.choice(["t1", "t1", "t2", None]) if i % 37 else None
        out.append({"id": i + 1, "ts": ts, "tenant_id": tenant, "platform": i % 53 == 0 and tenant is None,
                    "initiative_id": rnd.choice([None, None, "ini_1"]), "spec_id": spec,
                    "stage": rnd.choice(stages), "model": rnd.choice(["sonnet", "haiku", "deepseek"]),
                    "entry": rnd.choice(["", "arq:run_indexing", "arq:success_gate_sweep", "durable:spec.todo"]),
                    "micros": rnd.randrange(0, 250_000)})
    # boundary rows: 1 µ$ apart around both midnights
    for k, s in enumerate(["2026-11-09T20:59:59.999999", "2026-11-09T21:00:00", "2026-11-09T23:59:59.999999",
                           "2026-11-10T00:00:00", "2026-11-10T20:59:59", "2026-11-10T21:00:00"]):
        out.append({"id": 10_000 + k, "ts": _ts(s), "tenant_id": "t1", "platform": False, "initiative_id": None,
                    "spec_id": "spec_a", "stage": "planning", "model": "sonnet", "entry": "", "micros": 1_000 + k})
    return out


SPEC_INI = {"spec_a": "ini_1", "spec_b": None, "spec_c": "ini_2", "spec_fail": None}


def brute_day_sums(rows: list[dict], offset_min: int, start: datetime, end: datetime) -> dict:
    d: dict[str, int] = defaultdict(int)
    for r in rows:
        if start <= r["ts"] < end:
            d[x.local_day(r["ts"], offset_min)] += r["micros"]
    return dict(d)


def fine_groups(rows: list[dict], win: dict, flt: dict | None = None) -> list[dict]:
    """Python model of x.fine_sql: the SAME grouping the SQL does."""
    flt = flt or {}
    g: dict[tuple, list] = {}
    for r in rows:
        if not (win["start"] <= r["ts"] < win["end"]):
            continue
        project = r["initiative_id"] or SPEC_INI.get(r["spec_id"] or "")
        if flt.get("tenant_id") and (r["tenant_id"] or "") != flt["tenant_id"]:
            continue
        if flt.get("stage") and r["stage"] != flt["stage"]:
            continue
        key = (x.local_day(r["ts"], win["offset_min"]), r["tenant_id"], r["platform"], project, r["spec_id"],
               r["stage"], r["model"], r["entry"])
        b = g.setdefault(key, [0, 0])
        b[0] += r["micros"]
        b[1] += 1
    return [{"day": k[0], "tenant_id": k[1], "platform": k[2], "project": k[3], "spec_id": k[4], "stage": k[5],
             "model": k[6], "entry": k[7], "micros": v[0], "calls": v[1]} for k, v in g.items()]


# ── window / timezone ────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,label,off", [
    ("UTC", "UTC", 0), ("", "UTC", 0), ("+03:00", "UTC+03:00", 180), ("GMT+3", "UTC+03:00", 180),
    ("-0530", "UTC-05:30", -330), ("+99:00", "UTC", 0), ("Asia/Nowhere", "UTC", 0), ("+00:00", "UTC", 0)])
def test_parse_tz(raw, label, off):
    assert x.parse_tz(raw) == (label, off)


def test_window_single_day_utc_and_gmt3():
    now = _ts("2026-11-12T10:00:00")
    w = x.parse_window("2026-11-09", "2026-11-09", "UTC", now)
    assert (w["start"], w["end"], w["days"], w["partial"]) == (_ts("2026-11-09T00:00:00"), _ts("2026-11-10T00:00:00"), 1, False)
    w3 = x.parse_window("2026-11-09", None, "+03:00", now)
    assert (w3["start"], w3["end"]) == (_ts("2026-11-08T21:00:00"), _ts("2026-11-09T21:00:00"))


def test_window_defaults_swaps_and_caps():
    now = _ts("2026-11-12T22:30:00")
    w = x.parse_window(None, None, "+03:00", now)          # 01:30 local on 11-13
    assert w["from"] == w["to"] == "2026-11-13" and w["partial"]
    w = x.parse_window("2026-11-11", "2026-11-01", "UTC", now)
    assert (w["from"], w["to"]) == ("2026-11-01", "2026-11-11")
    w = x.parse_window("2025-01-01", "2026-11-12", "UTC", now)
    assert w["days"] == x.MAX_DAYS and w["to"] == "2026-11-12"
    assert x.parse_window("garbage", "2026-11-10", "UTC", now)["from"] == "2026-11-10"


def test_day_boundary_follows_timezone():
    """21:30Z on 11-09 is 11-09 in UTC but 11-10 in GMT+3 (and 00:30 local)."""
    ts = _ts("2026-11-09T21:30:00")
    assert x.local_day(ts, 0) == "2026-11-09"
    assert x.local_day(ts, 180) == "2026-11-10"
    rows = fixture_rows()
    now = _ts("2026-11-12T10:00:00")
    for tz, off in (("UTC", 0), ("+03:00", 180)):
        for day in ("2026-11-09", "2026-11-10", "2026-11-11"):
            w = x.parse_window(day, day, tz, now)
            res = x.rollup(fine_groups(rows, w))
            exp = brute_day_sums(rows, off, w["start"], w["end"])
            assert res["total_micros"] == sum(exp.values())
            assert [r["key"] for r in res["by_day"]] == [day]
    w = x.parse_window("2026-11-10", "2026-11-10", "+03:00", now)
    ids = {r["id"] for r in rows if w["start"] <= r["ts"] < w["end"]}
    assert 10_001 in ids and 10_005 not in ids and 10_000 not in ids   # 21:00Z opens, next 21:00Z closes


# ── roll-up: every breakdown == the ledger sum (to the micro-dollar) ─────

@pytest.mark.parametrize("tz", ["UTC", "+03:00"])
def test_every_breakdown_sums_to_the_ledger_total(tz):
    rows = fixture_rows()
    w = x.parse_window("2026-11-08", "2026-11-12", tz, _ts("2026-11-13T12:00:00"))
    res = x.rollup(fine_groups(rows, w), {"spec_fail": "failed"})
    truth = sum(r["micros"] for r in rows if w["start"] <= r["ts"] < w["end"])
    assert res["total_micros"] == truth and res["calls"] == sum(1 for r in rows if w["start"] <= r["ts"] < w["end"])
    for dim in x.DIMS:
        assert sum(r["micros"] for r in res[f"by_{dim}"]) == truth, dim
        assert sum(r["calls"] for r in res[f"by_{dim}"]) == res["calls"], dim
    by_day = {r["key"]: r["micros"] for r in res["by_day"]}
    assert by_day == brute_day_sums(rows, w["offset_min"], w["start"], w["end"])
    for r in res["by_day"]:
        assert sum(r["class_micros"].values()) == r["micros"]


def test_unattributed_is_explicit_and_platform_is_not_unattributed():
    g = [{"day": "2026-11-09", "tenant_id": None, "platform": False, "spec_id": None, "stage": "metadata",
          "model": "m", "entry": "", "micros": 300, "calls": 1},
         {"day": "2026-11-09", "tenant_id": None, "platform": True, "spec_id": None, "stage": "routing",
          "model": "m", "entry": "", "micros": 200, "calls": 1},
         {"day": "2026-11-09", "tenant_id": "t1", "platform": False, "spec_id": "s1", "stage": "planning",
          "model": "m", "entry": "", "micros": 500, "calls": 2}]
    res = x.rollup(g)
    assert res["unattributed"] == {"usd": 0.0003, "micros": 300, "calls": 1, "share_pct": 30.0}
    keys = {r["key"]: r["micros"] for r in res["by_tenant"]}
    assert keys == {x.UNATTRIBUTED: 300, "platform": 200, "t1": 500}
    cls = {r["key"]: r["micros"] for r in res["by_class"]}
    assert cls == {"unattributed": 300, "overhead": 200, "billable": 500}
    proj = {r["key"] for r in res["by_project"]}
    assert proj == {x.UNATTRIBUTED, "~platform", "~standalone_spec"}


@pytest.mark.parametrize("stage,entry,spec,plat,feat", [
    ("workspace_docs", "arq:run_indexing", None, False, "workspace_docs"),
    ("epic_analysis", "", None, False, "epic_analysis"),
    ("discovery", "", None, False, "discovery"),
    ("ask", "", None, False, "/ask"),
    ("diagnosis", "", "s", False, "diagnosis"),
    ("planning", "durable:spec.todo", "s", False, "spec_pipeline"),
    ("analysis", "arq:run_indexing", None, False, "indexing"),
    ("atlas_embed", "", None, False, "indexing"),
    ("metadata", "arq:success_gate_sweep", None, False, "background"),
    ("spec_generation", "", None, False, "spec_draft"),
    ("classification", "", None, False, "chat"),
    ("routing", "", None, True, "platform"),
    ("weird", "", None, False, "other")])
def test_feature_mapping(stage, entry, spec, plat, feat):
    assert x.feature_of(stage, entry, spec, plat) == feat


def test_billable_vs_overhead():
    assert x.class_of("spec_pipeline", "t1", "completed") == "billable"
    assert x.class_of("spec_pipeline", "t1", "failed") == "overhead"
    assert x.class_of("workspace_docs", "t1", None) == "overhead"
    assert x.class_of("discovery", None, None) == "unattributed"
    assert x.class_of("platform", None, None) == "overhead"


def test_spec_averages_per_spec_and_per_pr():
    by_spec = [{"key": "s1", "micros": 3_000_000}, {"key": "s2", "micros": 1_000_000},
               {"key": "s3", "micros": 2_000_000}, {"key": "~no_spec", "micros": 9_000_000}]
    specs = {"s1": {"prs": ["u1", "u2"]}, "s2": {"prs": ["u3"]}, "s3": {"prs": []}}
    a = x.spec_averages(by_spec, specs)
    assert a["specs"] == 3 and a["spec_usd"] == 6.0 and a["avg_per_spec_usd"] == 2.0
    assert a["specs_with_pr"] == 2 and a["prs"] == 3
    assert a["avg_per_spec_with_pr_usd"] == 2.0 and a["avg_per_pr_usd"] == 1.3333


def test_where_sql_binds_every_filter_value():
    w = x.parse_window("2026-11-09", "2026-11-09", "UTC", _ts("2026-11-12T00:00:00"))
    flt = x.clean_filters({"tenant_id": "t1'; drop table costs; --", "stage": x.NONE_KEY, "bogus": "1",
                           "unattributed": "1"})
    sql, args = x.where_sql(w, flt)
    assert "drop table" not in sql and "bogus" not in sql
    assert args == [w["start"], w["end"], "t1'; drop table costs; --", ""]
    assert "metadata ? 'platform'" in sql
    fsql = x.fine_sql(sql)
    assert fsql.count("%s") == 1 + len(args) and "make_interval(mins => %s)" in fsql
    assert "amount_micros" in fsql and "cost_dollars" not in fsql


# ── explorer() end to end with the DB monkeypatched ──────────────────────

def _fake_db(monkeypatch, rows: list[dict]):
    """c.rows: answers the fine query from the Python model, specs/tenants from fixtures."""
    def fake_rows(sql, params=(), timeout_ms=0):
        if sql.startswith("SELECT ((c.ts"):
            off, start, end = params[0], params[1], params[2]
            win = {"start": start, "end": end, "offset_min": off}
            flt = {}
            if "COALESCE(c.tenant_id, '') = %s" in sql:
                flt["tenant_id"] = params[3]
            return fine_groups(rows, win, flt)
        if "FROM specs WHERE id = ANY" in sql:
            return [{"id": s, "ref_code": "S-" + s[-4:].upper(), "title": "synthetic " + s,
                     "state": "failed" if s == "spec_fail" else "completed", "pr_opened_at": None,
                     "merged_at": None} for s in params[0]]
        if "JOIN milestones" in sql:
            return [{"spec_id": "spec_a", "pr_url": "https://github.com/o/r/pull/1"},
                    {"spec_id": "spec_a", "pr_url": "https://github.com/o/r2/pull/9"},
                    {"spec_id": "spec_b", "pr_url": "https://github.com/o/r/pull/2"}]
        if "FROM tenants" in sql:
            return [{"id": "t1", "name": "Tenant One"}, {"id": "t2", "name": "Tenant Two"}]
        if "FROM initiatives" in sql:
            return [{"id": "ini_1", "name": "Project One"}]
        raise AssertionError(sql[:80])
    monkeypatch.setattr(c, "rows", fake_rows)
    monkeypatch.setattr(x, "enabled", lambda: True)
    c.clear_cache()


def test_rows_csv_streams_keyset_chunks(monkeypatch):
    calls = []
    batch = [{"id": i, "ts": _ts("2026-11-09T01:00:00") + timedelta(seconds=i), "tenant_id": None, "platform": False,
              "project": None, "spec_id": None, "spec_code": None, "spec_state": None, "stage": "ask", "model": "m",
              "entry": "", "input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0, "cache_write_tokens": 0,
              "amount_micros": 10, "outcome": "ok", "src": "x.y"} for i in range(3)]

    def fake_rows(sql, params=(), timeout_ms=0):
        calls.append((sql, params))
        return batch if len(calls) == 1 else []
    monkeypatch.setattr(c, "rows", fake_rows)
    body = "".join(cr.rows_csv("2026-11-09", None, "UTC", {}))
    lines = list(csv.reader(io.StringIO(body)))
    assert lines[0] == list(cr.ROW_COLS) and len(lines) == 4
    assert "(c.ts, c.id) > (%s, %s)" in calls[1][0] and calls[1][1][-3:-1] == [batch[-1]["ts"], 2]
    assert lines[1][cr.ROW_COLS.index("tenant_id")] == x.UNATTRIBUTED


# ── the old cube: LIMIT no longer hides spend ────────────────────────────

def test_cube_unattributed_sorts_first_and_other_bucket():
    sql, _ = cube.cube_sql("spec", None)
    assert "IS NULL DESC, 3 DESC" in sql and f"LIMIT {cube.CUBE_LIMIT}" in sql
    raw = [{"key": None, "micros": 100}] + [{"key": f"s{i}", "micros": 10} for i in range(cube.CUBE_LIMIT - 1)]
    o = cube.other_bucket(raw, 100 + 10 * (cube.CUBE_LIMIT - 1) + 5_000_000)
    assert o == {"usd": 5.0, "groups_hidden": True}
    assert cube.other_bucket(raw[:10], 10**9) == {"usd": 0.0, "groups_hidden": False}


def test_charge_books_peak_in_both_columns(monkeypatch):
    from cost import meter
    written = []

    class Cur:
        rowcount = 1

        def execute(self, sql, params=None):
            if "INSERT INTO costs" in sql:
                written.append(params)

    class Ctx:
        def __enter__(self):
            return Cur()

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(meter.db, "get_cursor", lambda *a, **k: Ctx())
    monkeypatch.setattr(meter, "_peak", lambda model: 2.0)
    monkeypatch.setattr(meter, "_attribute", lambda *a: ("s1", None, None, None, "t1", "planning", {}, {}))
    monkeypatch.setattr("flags.service.get", lambda *a, **k: None)
    cents = meter.charge(kind="tokens", model="openai/deepseek-v4-pro", input_tokens=200_000,
                         output_tokens=50_000, spec_id="s1", tenant_id="t1", stage="planning")
    row = written[0]
    micros, booked_cents = row[8], row[7]
    assert booked_cents == cents == round(micros / 10_000)
    assert micros > 0


# ── attribution: name the code path instead of "?" ───────────────────────

def test_caller_src_names_thread_entry_point_and_skips_sentry():
    from cost import attribution as at
    def mod(name: str, src: str) -> dict:
        ns = {"__name__": name, "at": at}
        exec(compile(src, f"<{name}>", "exec"), ns)  # noqa: S102 — synthetic frames with a module name
        return ns
    cr_ = mod("claude_runner", "def quick_llm(f):\n    return f()\n")
    se_ = mod("sentry_sdk.integrations.threading", "def wrapped_fn(f):\n    return f()\n")
    th_ = mod("threading", "def run():\n    return at.caller_src()\n")
    import functools
    import threading
    got: list = []
    work = functools.partial(cr_["quick_llm"], functools.partial(se_["wrapped_fn"], th_["run"]))
    pool = mod("concurrent.futures.thread", "def collect(out, f):\n    out.append(f())\n")
    t = threading.Thread(target=functools.partial(pool["collect"], got, work))  # only plumbing frames
    t.start()
    t.join(5)
    assert got == ["claude_runner.quick_llm (thread)"]
    mg = mod("v2.discovery.agent", "def go():\n    return at.caller_src()\n")
    assert mg["go"]() == "v2.discovery.agent.go"


# ── ledger views: the recorded amount is returned next to the re-pricing ─

def test_call_ledger_returns_recorded_amount(monkeypatch):
    from api import admin_costs
    row = {"id": 1, "ts": _ts("2026-11-12T02:00:00"), "model": "openai/deepseek-v4-pro", "stage": "planning",
           "spec_id": "", "tenant_id": "t1", "input_tokens": 1000, "output_tokens": 100, "cache_read_tokens": 0,
           "cache_write_tokens": 0, "amount_cents": 0, "amount_micros": 1716, "outcome": "ok"}

    class Cur:
        def execute(self, sql, params=None):
            assert "amount_micros" in sql

        def fetchall(self):
            return [row]

    class Ctx:
        def __enter__(self):
            return Cur()

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(admin_costs.db, "get_cursor", lambda *a, **k: Ctx())
    monkeypatch.setattr(admin_costs, "_recorded_view", lambda: True)
    out = admin_costs.call_ledger(days=1, limit=10)
    assert out["calls"][0]["amount_usd"] == 0.001716
    monkeypatch.setattr(admin_costs, "_recorded_view", lambda: False)
    assert "amount_usd" not in admin_costs.call_ledger(days=1, limit=10)["calls"][0]
