"""opscost 2026-11-12 — the cost explorer's REAL SQL against a real Postgres:
API totals == SUM(costs.amount_micros) for fixed fixtures, per day, in UTC and
GMT+3 (day-boundary rows 1 µs apart), every breakdown, drill-down rows, CSV.

Integration: needs OPSCOST_PG_DSN or DATABASE_URL (a scratch database — the test
creates and drops its own schema; synthetic fixtures only).
"""
from __future__ import annotations

import contextlib
import json
import os
import uuid
from datetime import timedelta

import pytest

pytestmark = pytest.mark.integration

_DSN = os.getenv("OPSCOST_PG_DSN") or os.getenv("DATABASE_URL")
if not _DSN:
    pytest.skip("OPSCOST_PG_DSN / DATABASE_URL not set — needs a real Postgres", allow_module_level=True)

import psycopg2  # noqa: E402
from psycopg2.extras import RealDictCursor  # noqa: E402

from api.ops_v2 import _common as c  # noqa: E402
from api.ops_v2 import cost_explorer as x  # noqa: E402
from api.ops_v2 import cost_rows as cr  # noqa: E402
from api.ops_v2 import costs as cube  # noqa: E402
from tests.test_opscost_2026_11_12 import SPEC_INI, _ts, fixture_rows  # noqa: E402

DDL = """
CREATE TABLE costs (id bigint PRIMARY KEY, ts timestamptz, tenant_id text, spec_id text, initiative_id text,
  stage text, model text, kind text DEFAULT 'tokens', amount_cents int, amount_micros bigint, metadata jsonb,
  input_tokens int, output_tokens int, cache_read_tokens int, cache_write_tokens int, project_stage text);
CREATE TABLE specs (id text PRIMARY KEY, ref_code text, user_message text, state text, initiative_id text,
  tenant_id text, pr_opened_at timestamptz, merged_at timestamptz);
CREATE TABLE todos (id text PRIMARY KEY, spec_id text);
CREATE TABLE milestones (id serial PRIMARY KEY, todo_id text, pr_url text);
CREATE TABLE tenants (id text PRIMARY KEY, name text);
CREATE TABLE initiatives (id text PRIMARY KEY, name text);
"""


@pytest.fixture(scope="module")
def pg():
    conn = psycopg2.connect(_DSN)
    conn.autocommit = True
    schema = "opscost_it_" + uuid.uuid4().hex[:8]
    with conn.cursor() as k:
        k.execute(f"CREATE SCHEMA {schema}")
        k.execute(f"SET search_path TO {schema}")
        k.execute(DDL)
        rows = fixture_rows()
        for r in rows:
            meta = {"entry": r["entry"]} if r["entry"] else {}
            if r["platform"]:
                meta["platform"] = "health_probe"
            k.execute("INSERT INTO costs (id, ts, tenant_id, spec_id, initiative_id, stage, model, amount_cents, "
                      "amount_micros, metadata, input_tokens, output_tokens) "
                      "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,10,5)",
                      (r["id"], r["ts"], r["tenant_id"], r["spec_id"], r["initiative_id"], r["stage"] or None,
                       r["model"], round(r["micros"] / 10_000), r["micros"], json.dumps(meta)))
        # one pre-070 row: cents only (the cents fallback)
        k.execute("INSERT INTO costs (id, ts, tenant_id, stage, model, amount_cents, amount_micros, metadata) "
                  "VALUES (99999, '2026-11-10T12:00:00Z', 't2', 'ask', 'old', 7, NULL, '{}')")
        rows.append({"id": 99999, "ts": _ts("2026-11-10T12:00:00"), "micros": 70_000, "tenant_id": "t2"})
        for sid, ini in SPEC_INI.items():
            k.execute("INSERT INTO specs VALUES (%s, %s, %s, %s, %s, 't1', NULL, NULL)",
                      (sid, "S-" + sid[-4:].upper(), "synthetic " + sid,
                       "failed" if sid == "spec_fail" else "completed", ini))
        k.execute("INSERT INTO todos VALUES ('td_a', 'spec_a'), ('td_b', 'spec_b')")
        k.execute("INSERT INTO milestones (todo_id, pr_url) VALUES ('td_a', 'https://github.com/o/r/pull/1'), "
                  "('td_a', 'https://github.com/o/r2/pull/9'), ('td_b', 'https://github.com/o/r/pull/2'), ('td_b', '')")
        k.execute("INSERT INTO tenants VALUES ('t1', 'Tenant One'), ('t2', 'Tenant Two')")
        k.execute("INSERT INTO initiatives VALUES ('ini_1', 'Project One')")

    class _Db:
        @contextlib.contextmanager
        def get_cursor(self):
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(f"SET search_path TO {schema}")
                yield cur
    yield conn, _Db(), rows, schema
    with conn.cursor() as k:
        k.execute(f"DROP SCHEMA {schema} CASCADE")
    conn.close()


@pytest.fixture
def db(pg, monkeypatch):
    conn, fake, rows, schema = pg
    monkeypatch.setattr(c, "_db", lambda: fake)
    monkeypatch.setattr(x, "enabled", lambda: True)
    c.clear_cache()
    return conn, rows, schema


def _truth(conn, schema, start, end, extra="") -> tuple[int, int]:
    with conn.cursor() as k:
        k.execute(f"SET search_path TO {schema}")
        k.execute("SELECT COALESCE(SUM(COALESCE(amount_micros, amount_cents::bigint * 10000)), 0), COUNT(*) "
                  f"FROM costs WHERE ts >= %s AND ts < %s {extra}", (start, end))
        m, n = k.fetchone()
    return int(m), int(n)


@pytest.mark.parametrize("tz", ["UTC", "+03:00"])
@pytest.mark.parametrize("day", ["2026-11-09", "2026-11-10", "2026-11-11"])
def test_api_day_total_equals_db_sum(db, tz, day):
    conn, rows, schema = db
    out = x.explorer(day, day, tz)
    w = out["window"]
    start, end = x.parse_window(day, day, tz)["start"], x.parse_window(day, day, tz)["end"]
    m, n = _truth(conn, schema, start, end)
    assert (out["total_micros"], out["calls"]) == (m, n)
    assert [r["key"] for r in out["by_day"]] == [day] and w["tz"] == ("UTC" if tz == "UTC" else "UTC+03:00")
    for dim in x.DIMS:
        assert sum(r["micros"] for r in out[f"by_{dim}"]) == m, dim
    # python reference (local_day) agrees with the SQL day bucketing
    off = 0 if tz == "UTC" else 180
    assert m == sum(r["micros"] for r in rows if x.local_day(r["ts"], off) == day)


def test_gmt3_and_utc_split_the_boundary_rows_differently(db):
    conn, _rows, schema = db
    utc = x.explorer("2026-11-09", "2026-11-10", "UTC")
    gmt3 = x.explorer("2026-11-09", "2026-11-10", "+03:00")
    du = {r["key"]: r["micros"] for r in utc["by_day"]}
    dg = {r["key"]: r["micros"] for r in gmt3["by_day"]}
    assert du != dg
    for out in (utc, gmt3):
        w = x.parse_window("2026-11-09", "2026-11-10", out["window"]["tz"].replace("UTC", "") or "UTC")
        assert out["total_micros"] == _truth(conn, schema, w["start"], w["end"])[0]


def test_filters_unattributed_and_pre070_cents(db):
    conn, _rows, schema = db
    w = x.parse_window("2026-11-08", "2026-11-12", "UTC")
    out = x.explorer("2026-11-08", "2026-11-12", "UTC", {"tenant_id": "t2"})
    assert out["total_micros"] == _truth(conn, schema, w["start"], w["end"], "AND tenant_id = 't2'")[0]
    un = x.explorer("2026-11-08", "2026-11-12", "UTC", {"unattributed": "1"})
    exp = _truth(conn, schema, w["start"], w["end"],
                 "AND COALESCE(tenant_id, '') = '' AND NOT COALESCE(metadata ? 'platform', false)")[0]
    assert un["total_micros"] == exp
    full = x.explorer("2026-11-08", "2026-11-12", "UTC")
    assert full["unattributed"]["micros"] == exp
    st = x.explorer("2026-11-08", "2026-11-12", "UTC", {"stage": x.NONE_KEY})
    assert st["total_micros"] == _truth(conn, schema, w["start"], w["end"], "AND COALESCE(stage, '') = ''")[0]
    old = x.explorer("2026-11-10", "2026-11-10", "UTC", {"model": "old"})
    assert old["total_micros"] == 70_000


def test_specs_labels_and_pr_links(db):
    out = x.explorer("2026-11-08", "2026-11-12", "UTC")
    a = next(r for r in out["by_spec"] if r["key"] == "spec_a")
    assert a["code"] == "S-EC_A" and a["prs"] == ["https://github.com/o/r/pull/1", "https://github.com/o/r2/pull/9"]
    assert out["averages"]["prs"] == 3
    assert {r["key"]: r.get("label") for r in out["by_tenant"]}["t1"] == "Tenant One"
    assert "overhead" in {r["key"] for r in out["by_class"]}       # spec_fail spend


def test_drilldown_rows_and_csv_equal_db(db):
    conn, _rows, schema = db
    w = x.parse_window("2026-11-10", "2026-11-10", "+03:00")
    m, n = _truth(conn, schema, w["start"], w["end"])
    seen, off = 0, 0
    while True:
        page = cr.rows_page("2026-11-10", None, "+03:00", {}, limit=50, offset=off)
        assert page["count"] == n and page["total_micros"] == m
        seen += sum(r["amount_micros"] for r in page["rows"])
        off += len(page["rows"])
        if not page["has_more"]:
            break
    assert seen == m and off == n
    body = "".join(cr.rows_csv("2026-11-10", None, "+03:00", {}))
    lines = body.strip().splitlines()[1:]
    assert len(lines) == n
    col = cr.ROW_COLS.index("amount_micros")
    assert sum(int(ln.split(",")[col]) for ln in lines) == m


def test_cube_sql_runs_and_keeps_unattributed(db):
    conn, _rows, schema = db
    sql, _ = cube.cube_sql("spec", None)
    raw = c.rows(sql, [_ts("2026-11-08T00:00:00"), _ts("2026-11-13T00:00:00")])
    assert raw[0]["key"] is None                      # the no-spec group can never fall past the LIMIT
    total = _truth(conn, schema, _ts("2026-11-08T00:00:00"), _ts("2026-11-13T00:00:00"))[0]
    assert sum(int(r["micros"]) for r in raw) + cube.other_bucket(raw, total)["usd"] * 1e6 == pytest.approx(total)
    assert timedelta(0) == timedelta(0)
