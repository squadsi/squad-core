"""Project-level cost (2026-10-26, alembic 100) — owner ask: "in Ops I see cost
per spec — how do I see cost per project?".

Pins: the Squad's planning LLM calls carry costs.initiative_id (project_scope /
project_attributed / durable initiative.* jobs), the rollup = planning (tagged
rows + priced Jev calls) + execution (project specs, counted once), the SAME
total drives the budget cap, and money is only shown to billing roles.
"""
from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sys
import types

import cost.context as ctx

T, I = "tenant_x", "ini_abc"


# ── billing context ─────────────────────────────────────────────────────

def test_project_scope_sets_and_restores():
    tok = ctx.set_context(spec_id=None, tenant_id=None, stage="routing")
    try:
        with ctx.project_scope(tenant_id=T, initiative_id=I, project_stage="kickoff",
                               milestone_id="7"):
            c = ctx.get()
            assert (c.initiative_id, c.tenant_id, c.project_stage, c.milestone_id) == \
                (I, T, "kickoff", 7)
            with ctx.scope(stage="metadata"):   # quick_llm's own scope keeps the project
                assert ctx.get().initiative_id == I and ctx.get().stage == "metadata"
        assert ctx.get().initiative_id is None and ctx.get().stage == "routing"
    finally:
        ctx.reset(tok)


def test_project_scope_without_initiative_is_not_attributed():
    with ctx.project_scope(tenant_id=T, initiative_id="", project_stage="plan"):
        assert ctx.get().initiative_id is None and ctx.get().project_stage is None


def test_project_attributed_decorator():
    seen = {}

    @ctx.project_attributed("review", lambda *a, **kw: {"tenant_id": kw["tenant_id"],
                                                         "initiative_id": kw["ini"]["id"]})
    async def handle(*, tenant_id, ini):
        await asyncio.sleep(0)
        seen["in"] = ctx.get().initiative_id
        seen["thread"] = await asyncio.to_thread(lambda: ctx.get().initiative_id)
        return "ok"

    @ctx.project_attributed("review", lambda *a, **kw: 1 / 0)
    async def broken_resolver():
        return ctx.get().initiative_id

    assert asyncio.run(handle(tenant_id=T, ini={"id": I})) == "ok"
    assert seen == {"in": I, "thread": I}
    assert ctx.get().initiative_id is None
    assert asyncio.run(broken_resolver()) is None   # resolver error → unattributed, runs


# ── meter writes the attribution columns ───────────────────────────────

class _Cur:
    def __init__(self, log, fail_attr=False):
        self.log, self.fail_attr = log, fail_attr

    def execute(self, sql, params=None):
        if self.fail_attr and "initiative_id" in sql and "INSERT" in sql:
            e = Exception("column initiative_id does not exist")
            e.pgcode = "42703"
            raise e
        self.log.append((sql, params))

    def fetchone(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _db(log, fail_attr=False):
    return types.SimpleNamespace(get_cursor=lambda: _Cur(log, fail_attr))


def _inserts(log):
    return [(s, p) for s, p in log if "INSERT INTO costs" in s]


def test_charge_in_project_scope_writes_initiative(monkeypatch):
    from cost import meter
    log = []
    monkeypatch.setattr(meter, "db", _db(log))
    monkeypatch.setattr(meter, "_ATTR_COLUMNS_OK", True)
    with ctx.project_scope(tenant_id=T, initiative_id=I, project_stage="plan", milestone_id=3):
        meter.charge(kind="tokens", model="bedrock/global.anthropic.claude-haiku-5-5",
                     input_tokens=1000, output_tokens=500, stage="metadata")
    (sql, params), = _inserts(log)
    assert "initiative_id, milestone_id, feature_id, project_stage" in sql
    assert params[-4:] == (I, 3, None, "plan")
    assert params[4] == T          # tenant filled from the project scope
    assert params[0] is None       # not a spec row


def test_charge_without_project_uses_legacy_insert(monkeypatch):
    from cost import meter
    log = []
    monkeypatch.setattr(meter, "db", _db(log))
    meter.charge(spec_id="spec_1", tenant_id=T, kind="tokens", model="x", input_tokens=10,
                 output_tokens=10)
    (sql, params), = _inserts(log)
    assert "initiative_id" not in sql and "SAVEPOINT" not in " ".join(s for s, _ in log)


def test_charge_falls_back_when_columns_missing(monkeypatch):
    from cost import meter
    log = []
    monkeypatch.setattr(meter, "db", _db(log, fail_attr=True))
    monkeypatch.setattr(meter, "_ATTR_COLUMNS_OK", True)
    meter.charge(tenant_id=T, kind="tokens", model="x", input_tokens=10, output_tokens=10,
                 initiative_id=I, project_stage="kickoff")
    ins = _inserts(log)
    assert len(ins) == 1 and "initiative_id" not in ins[0][0]   # row NOT lost
    assert any("ROLLBACK TO SAVEPOINT" in s for s, _ in log)
    assert meter._ATTR_COLUMNS_OK is False


# ── rollup ──────────────────────────────────────────────────────────────

class FakeDB:
    """Routes the rollup's queries by SQL shape."""

    def __init__(self):
        self.calls = []

    def fetch_one(self, sql, args=()):
        self.calls.append(sql)
        if "FROM initiatives" in sql:
            return {"id": I, "tenant_id": T, "name": "Funnels", "status": "executing",
                    "kind": "continuation", "created_at": "2026-10-25",
                    "cost_tracked_since": "2026-10-26 10:00:00+00"} if args[1] == T else None
        return None

    def fetch_all(self, sql, args=()):
        self.calls.append(sql)
        if "UNION SELECT es.spec_id" in sql and "AS spec_id" in sql and "ANY" not in sql:
            return [{"spec_id": "spec_a"}, {"spec_id": "spec_b"}]
        if "project_stage" in sql:
            return [{"stage": "kickoff", "milestone_id": None, "day": "2026-10-26",
                     "micros": 400_000, "calls": 10},
                    {"stage": "checkin", "milestone_id": 11, "day": "2026-10-26",
                     "micros": 100_000, "calls": 1}]
        if "FROM jev_calls" in sql:
            return [{"decision_type": "planning_ready", "day": "2026-10-26",
                     "tin": 1_000_000, "tout": 0, "calls": 1}]
        if "FROM costs WHERE spec_id = ANY" in sql:
            return [{"spec_id": "spec_a", "day": "2026-10-26", "micros": 2_000_000, "calls": 30},
                    {"spec_id": "spec_b", "day": "2026-10-25", "micros": 500_000, "calls": 5}]
        if "FROM specs WHERE id = ANY" in sql:
            return [{"id": "spec_a", "title": "A", "state": "completed", "milestone_id": 11,
                     "feature_id": 4, "created_at": "x"},
                    {"id": "spec_b", "title": "B", "state": "failed", "milestone_id": None,
                     "feature_id": None, "created_at": "y"}]
        if "es.phase_id" in sql:
            return [{"spec_id": "spec_b", "phase_id": 11}]
        if "FROM epic_phases" in sql:
            return [{"id": 11, "title": "Foundation", "order_idx": 0, "status": "active",
                     "epic_id": 4, "feature": "F"}]
        return []


def test_summary_planning_plus_execution(monkeypatch):
    from initiatives import costs
    monkeypatch.setattr(costs, "_db", lambda: FakeDB())
    monkeypatch.setattr(costs, "budget_cents", lambda: 1000)
    monkeypatch.setenv("SQ_JEV_PRICE_PER_1M_USD", "3,15")
    s = costs.summary(T, I)
    # planning = 0.40 + 0.10 LLM + 1M Jev in-tokens × $3 = $3.50; execution = $2.50
    assert s["planning_llm_usd"] == 0.5 and s["jev_usd"] == 3.0
    assert s["planning_usd"] == 3.5 and s["execution_usd"] == 2.5 and s["total_usd"] == 6.0
    assert s["spent_cents"] == 600 and s["budget"] == {"cap_cents": 1000, "spent_cents": 600,
                                                       "pct": 60.0}
    assert s["tracked_since"].startswith("2026-10-26")
    (m,) = s["milestones"]
    assert m["planning_usd"] == 0.1 and m["execution_usd"] == 2.5 and m["specs"] == 2
    assert [x["spec_id"] for x in s["specs"]] == ["spec_a", "spec_b"]
    assert {x["stage"] for x in s["planning_by_stage"]} == {"kickoff", "checkin", "jev"}
    assert len(s["trend"]) == 30
    assert costs.summary("other_tenant", I) is None
    for k in ("SQ_JEV_PRICE_PER_1M_USD", "SQ_JEV_PRICE_IN_PER_M", "SQ_JEV_PRICE_OUT_PER_M"):
        monkeypatch.delenv(k, raising=False)
    s = costs.summary(T, I, detail=False)
    # official price: 1M Jev in-tokens × $0.042, output free
    assert s["jev_usd"] == 0.042 and s["jev_price_per_1m_usd"] == [0.042, 0.0]


def test_planning_query_never_double_counts_spec_rows(monkeypatch):
    from initiatives import costs
    db = FakeDB()
    monkeypatch.setattr(costs, "_db", lambda: db)
    monkeypatch.setattr(costs, "budget_cents", lambda: None)
    costs.summary(T, I, detail=False)
    plan_sql = next(s for s in db.calls if "project_stage" in s)
    assert "COALESCE(spec_id, '') = ''" in plan_sql


def test_jev_price_env(monkeypatch):
    from initiatives import costs
    for k in ("SQ_JEV_PRICE_IN_PER_M", "SQ_JEV_PRICE_OUT_PER_M"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SQ_JEV_PRICE_PER_1M_USD", "1,2")
    assert costs.jev_micros(1_000_000, 1_000_000) == 3_000_000
    monkeypatch.setenv("SQ_JEV_PRICE_PER_1M_USD", "junk")
    assert costs.jev_price() == (0.042, 0.0)


def test_jev_price_official_default_and_split(monkeypatch):
    from initiatives import costs
    for k in ("SQ_JEV_PRICE_PER_1M_USD", "SQ_JEV_PRICE_IN_PER_M", "SQ_JEV_PRICE_OUT_PER_M"):
        monkeypatch.delenv(k, raising=False)
    assert costs.jev_price() == (0.042, 0.0)
    # $42 per billion input tokens; output tokens are free
    assert costs.jev_micros(1_000_000_000, 5_000_000) == 42_000_000
    monkeypatch.setenv("SQ_JEV_PRICE_IN_PER_M", "0.05")
    assert costs.jev_price() == (0.05, 0.0)
    monkeypatch.setenv("SQ_JEV_PRICE_OUT_PER_M", "0.1")
    monkeypatch.setenv("SQ_JEV_PRICE_IN_PER_M", "bad")
    assert costs.jev_price() == (0.042, 0.1)
    monkeypatch.setenv("SQ_JEV_PRICE_PER_1M_USD", "1,2")  # combined wins
    assert costs.jev_price() == (1.0, 2.0)


def test_overview_groups_by_tenant(monkeypatch):
    from initiatives import costs

    class DB:
        def fetch_all(self, sql, args=()):
            if "FROM initiatives i" in sql:
                return [{"id": I, "tenant_id": T, "name": "P", "status": "executing",
                         "kind": "new", "created_at": "c", "cost_tracked_since": None,
                         "tenant_name": "Acme"}]
            if "FROM costs WHERE initiative_id = ANY" in sql and "GROUP BY 1" in sql:
                return [{"initiative_id": I, "micros": 1_000_000, "week": 1_000_000,
                         "last_ts": "2026-10-26"}]
            if "FROM jev_calls" in sql:
                return []
            if "UNION" in sql:
                return [{"spec_id": "s1", "initiative_id": I}]
            if "FROM costs WHERE spec_id = ANY" in sql:
                return [{"spec_id": "s1", "micros": 4_000_000, "week": 0, "last_ts": "2026-10-20"}]
            return []
    monkeypatch.setattr(costs, "_db", lambda: DB())
    monkeypatch.setattr(costs, "budget_cents", lambda: 2000)
    out = costs.overview()
    (t,) = out["tenants"]
    (p,) = t["projects"]
    assert t["tenant_name"] == "Acme" and t["total_usd"] == 5.0
    assert (p["planning_usd"], p["execution_usd"], p["last_7d_usd"]) == (1.0, 4.0, 1.0)
    assert p["budget_pct"] == 25.0 and p["specs"] == 1


def test_budget_cap_uses_project_total(monkeypatch):
    from initiatives import costs, plan_store
    monkeypatch.setattr(costs, "spent_cents", lambda t, i: 4242)
    assert plan_store.spent_cents(T, I) == 4242

    def boom(t, i):
        raise RuntimeError("db blip")
    monkeypatch.setattr(costs, "spent_cents", boom)
    monkeypatch.setattr(plan_store, "spec_spent_cents", lambda t, i: 77)
    assert plan_store.spent_cents(T, I) == 77      # the cap never disappears


# ── who sees money ──────────────────────────────────────────────────────

def test_sees_billing_roles():
    from initiatives import costs
    assert costs.sees_billing({"role": "owner"}) and costs.sees_billing({"role": "super_admin"})
    for r in ("reviewer", "senior_reviewer", "feature_enabler", "tech_support", ""):
        assert not costs.sees_billing({"role": r})
    assert not costs.sees_billing(None)


def test_cost_line():
    from initiatives import costs
    c = {"total_usd": 6.0, "planning_usd": 3.5, "execution_usd": 2.5, "cap_usd": 10.0,
         "pct": 60.0}
    assert costs.cost_line(c) == ("💸 Cost so far: $6.00 of $10.00 budget (60%) "
                                  "(planning $3.50 · execution $2.50)")
    assert "التكلفة" in costs.cost_line(c, "ar")
    assert costs.cost_line({**c, "cap_usd": None}).startswith("💸 Cost so far: $6.00 (")
    assert costs.cost_line_for(T, I, {"role": "reviewer"}) == ""




def test_timeline_render_cost_only_when_asked():
    from initiatives import timeline
    tl = {"name": "P", "status": "planning",
          "progress": {"milestones_total": 0, "milestones_done": 0},
          "blockers": [], "time": {"elapsed_h": 0},
          "cost": {"total_usd": 1.25, "planning_usd": 1.25, "execution_usd": 0.0,
                   "cap_usd": None, "pct": None}}
    assert "Cost so far" not in timeline.render(tl, "en")
    assert "💸 Cost so far: $1.25" in timeline.render(tl, "en", show_cost=True)


# ── durable jobs attribute their LLM calls ──────────────────────────────

def test_durable_initiative_jobs_scope():
    from job_queue import durable_handlers as dh
    job = {"payload": {"tenant_id": T, "initiative_id": I}}
    with dh._project_cost(job, types.SimpleNamespace(payload=None), "inventory"):
        assert (ctx.get().initiative_id, ctx.get().project_stage) == (I, "inventory")
    assert ctx.get().initiative_id is None
    src = pathlib.Path(dh.__file__).read_text()
    for stage in ("inventory", "plan", "execution", "attach", "greenfield", "memory",
                  "escalation"):
        assert f'_project_cost(job, ctx, "{stage}")' in src


def test_entry_points_are_attributed():
    from initiatives import gates, kickoff, review
    for fn in (kickoff.start, kickoff.kickoff_reply, kickoff.redraft, kickoff.reissue_sheet,
               kickoff.apply_change, review.handle, review.open_chat, review.review_reply,
               gates.draft_plan, gates.detail_milestone):
        assert hasattr(fn, "__wrapped__"), fn.__name__
    assert kickoff._ids_session({"tenant_id": T, "data": {"initiative_id": I}}) == \
        {"tenant_id": T, "initiative_id": I}
    assert gates._ids_milestone(T, {"id": I}, {"id": 5, "epic_id": 2}) == \
        {"tenant_id": T, "initiative_id": I, "milestone_id": 5, "feature_id": 2}


# ── migration ───────────────────────────────────────────────────────────

_MIG = (pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions"
        / "100_project_costs.py")


def _load_mig():
    stub = types.ModuleType("alembic")
    stub.op = types.SimpleNamespace()
    saved = sys.modules.get("alembic")
    sys.modules["alembic"] = stub
    try:
        spec = importlib.util.spec_from_file_location("mig100", _MIG)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        if saved is not None:
            sys.modules["alembic"] = saved
        else:
            sys.modules.pop("alembic", None)


def test_migration_100_additive_and_lock_safe():
    m = _load_mig()
    assert (m.revision, m.down_revision) == ("100", "099")
    versions = sorted(p.name[:3] for p in _MIG.parent.glob("[0-9][0-9][0-9]_*.py"))
    assert versions.count("100") == 1
    assert m._LOCK_TIMEOUT == "3s"
    for ddl in m.ALTERS:
        assert "ADD COLUMN IF NOT EXISTS" in ddl and "DEFAULT" not in ddl.upper()
        assert "NOT NULL" not in ddl.upper()
    for _name, ddl in m.CONCURRENT_INDEXES:
        assert "CONCURRENTLY IF NOT EXISTS" in ddl and "WHERE initiative_id IS NOT NULL" in ddl


# ── derivable backfill (scripts/backfill_project_costs.py) ─────────────

def _bf():
    path = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "backfill_project_costs.py"
    spec = importlib.util.spec_from_file_location("bf100", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_backfill_attributes_only_window_and_mention():
    bf = _bf()
    assert bf.keywords("The funnels in acmeco", "MVP: an academy owner builds a funnel") ==         ["funnel", "acmeco", "academy"]
    ini = {"id": I, "name": "The funnels in acme", "goal": "",
           "charter_json": {"kickoff": {"turns": [
               {"role": "customer", "at": "2026-10-26T07:00:00+00:00"},
               {"role": "squad", "at": "2026-10-26T07:00:40+00:00"},
               {"role": "squad", "at": "2026-10-26T07:01:00+00:00"}]}}}
    jobs = [{"job_type": "initiative.plan", "started_at": "2026-10-26T09:05:38+00:00",
             "completed_at": "2026-10-26T09:06:16+00:00"}]
    rows = [
        {"id": 1, "ts": "2026-10-26T07:00:20+00:00", "input_tokens": 10, "output_tokens": 5},
        {"id": 2, "ts": "2026-10-26T09:06:15+00:00", "input_tokens": 20, "output_tokens": 7},
        {"id": 3, "ts": "2026-10-26T09:06:00+00:00", "input_tokens": 30, "output_tokens": 9},
        {"id": 4, "ts": "2026-10-26T08:00:00+00:00", "input_tokens": 40, "output_tokens": 9},
    ]
    twins = [
        {"created_at": "2026-10-26T07:00:21+00:00", "input_tokens": 10, "output_tokens": 5,
         "response_raw": '{"understanding": {"goal": "a 3-5 step funnel"}}'},
        {"created_at": "2026-10-26T09:06:15+00:00", "input_tokens": 20, "output_tokens": 7,
         "response_raw": '{"summary": "Build the funnel MVP"}'},
        # in the plan window but about something else → stays unattributed
        {"created_at": "2026-10-26T09:06:00+00:00", "input_tokens": 30, "output_tokens": 9,
         "response_raw": '{"intent": "status"}'},
        # mentions the project but outside every window → stays unattributed
        {"created_at": "2026-10-26T08:00:00+00:00", "input_tokens": 40, "output_tokens": 9,
         "response_raw": "funnel"},
    ]
    assert bf.plan(ini, jobs, rows, twins) == [(1, "kickoff"), (2, "plan")]
