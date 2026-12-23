"""Cost attribution (2026-10-26) — unit tests + CI guard.

Synthetic ids only. The CI guard part fails when:
  * a new module writes the costs ledger directly (INSERT INTO costs),
  * a new module charges / calls LiteLLM directly without being reviewed for
    attribution (add it to KNOWN_COST_WRITERS only once its entry point sets
    cost.context or passes tenant_id),
  * an arq job / cron is registered without the cost entry scope,
  * a cost is recorded with no tenant and no platform category (strict mode).
"""
from __future__ import annotations

import asyncio
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from cost import attribution as ca
from cost import context as cc

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    ca.clear_cache()
    monkeypatch.delenv("SQ_COST_ATTR_STRICT", raising=False)
    tok = cc._ctx.set(cc._EMPTY)
    yield
    cc._ctx.reset(tok)
    ca.clear_cache()


def _fake_lookup(monkeypatch, table: dict):
    calls = []

    def fetch(sql, args):
        calls.append((sql.split()[3] if "FROM" in sql else sql, args))
        for key, row in table.items():
            if key in sql and args[0] in row:
                return row[args[0]]
        return None
    monkeypatch.setattr(ca, "_fetch_one", fetch)
    return calls


_F = dict(spec_id=None, session_id=None, todo_id=None, project_id=None,
          tenant_id=None, stage=None, initiative_id=None)


# ── resolve() ──────────────────────────────────────────────────────────────

def test_context_fills_missing_fields():
    with cc.scope(tenant_id="tenant_t1", stage="planning", source="chat:slack"):
        out = ca.resolve(dict(_F))
    assert out["tenant_id"] == "tenant_t1"
    assert out["stage"] == "planning"
    assert out["_meta"]["entry"] == "chat:slack"
    assert "unattributed" not in out["_meta"]


def test_explicit_kwargs_win_over_context():
    with cc.scope(tenant_id="tenant_ctx"):
        out = ca.resolve(dict(_F, tenant_id="tenant_explicit"))
    assert out["tenant_id"] == "tenant_explicit"


def test_spec_derives_tenant_and_project(monkeypatch):
    _fake_lookup(monkeypatch, {"FROM specs": {"spec_x": {"tenant_id": "tenant_s",
                                                        "initiative_id": "ini_p"}}})
    out = ca.resolve(dict(_F, spec_id="spec_x"))
    assert out["tenant_id"] == "tenant_s"
    assert out["_spec_initiative_id"] == "ini_p"
    assert out["_meta"]["tenant_via"] == "join"


def test_session_and_initiative_and_project_derive_tenant(monkeypatch):
    _fake_lookup(monkeypatch, {
        "FROM v2_sessions": {"sess-1": {"tenant_id": "tenant_a"}},
        "FROM initiatives": {"ini_9": {"tenant_id": "tenant_b"}},
        "FROM projects": {"proj_7": {"tenant_id": "tenant_c"}},
    })
    assert ca.resolve(dict(_F, session_id="sess-1"))["tenant_id"] == "tenant_a"
    assert ca.resolve(dict(_F, initiative_id="ini_9"))["tenant_id"] == "tenant_b"
    assert ca.resolve(dict(_F, project_id="proj_7"))["tenant_id"] == "tenant_c"


def test_initiative_id_in_project_id_is_moved(monkeypatch):
    _fake_lookup(monkeypatch, {"FROM initiatives": {"ini_9": {"tenant_id": "tenant_b"}}})
    out = ca.resolve(dict(_F, project_id="ini_9"))
    assert out["project_id"] is None          # costs.project_id FK → projects only
    assert out["initiative_id"] == "ini_9"
    assert out["tenant_id"] == "tenant_b"


def test_lookup_is_cached(monkeypatch):
    calls = _fake_lookup(monkeypatch, {"FROM specs": {"spec_x": {"tenant_id": "t", "initiative_id": None}}})
    ca.resolve(dict(_F, spec_id="spec_x"))
    ca.resolve(dict(_F, spec_id="spec_x"))
    assert len(calls) == 1


def test_lookup_db_error_is_not_cached_and_never_raises(monkeypatch):
    def boom(sql, args):
        raise RuntimeError("db down")
    monkeypatch.setattr(ca, "_fetch_one", boom)
    out = ca.resolve(dict(_F, spec_id="spec_x"))
    assert out["_meta"]["unattributed"] is True
    assert ("spec", "spec_x") not in ca._cache


def test_platform_bucket():
    with cc.platform_scope("eval"):
        out = ca.resolve(dict(_F))
    assert out["tenant_id"] == cc.platform_tenant_id()
    assert out["_meta"]["platform"] == "eval"


def test_platform_never_overrides_a_tenant():
    with cc.scope(tenant_id="tenant_real"):
        with cc.platform_scope("eval"):
            out = ca.resolve(dict(_F))
    assert out["tenant_id"] == "tenant_real"
    assert "platform" not in out["_meta"]


def test_unattributed_is_named_and_counted():
    before = ca.COUNTERS["unattributed"]
    out = ca.resolve(dict(_F))
    assert out["tenant_id"] is None
    assert out["_meta"]["unattributed"] is True
    assert out["_meta"]["src"].startswith("test_cost_attribution.") or "test_" in out["_meta"]["src"]
    assert ca.COUNTERS["unattributed"] == before + 1


def test_strict_mode_raises(monkeypatch):
    monkeypatch.setenv("SQ_COST_ATTR_STRICT", "1")
    with pytest.raises(ca.UnattributedCost):
        ca.resolve(dict(_F))
    with cc.scope(tenant_id="tenant_ok"):
        ca.resolve(dict(_F))  # attributed → fine


# ── meter.charge integration (fake cursor) ────────────────────────────────

class _Cur:
    def __init__(self, log):
        self.log = log
        self.rowcount = 1

    def execute(self, sql, args=None):
        self.log.append((sql, args))

    def fetchone(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture()
def fake_db(monkeypatch):
    import contextlib

    import db
    log: list = []

    @contextlib.contextmanager
    def cursor():
        yield _Cur(log)
    monkeypatch.setattr(db, "get_cursor", cursor)
    return log


def _inserted(log):
    for sql, args in log:
        if "INSERT INTO costs" in sql:
            return sql, args
    raise AssertionError("no costs INSERT")


def test_charge_records_platform_row(fake_db):
    from cost.meter import charge
    with cc.platform_scope("health_probe"):
        charge(kind="tokens", model="bedrock/x", input_tokens=10, output_tokens=1, amount_cents=0)
    sql, args = _inserted(fake_db)
    assert args[4] == cc.platform_tenant_id()
    assert '"platform": "health_probe"' in args[13]


def test_charge_tags_spec_project(monkeypatch, fake_db):
    from cost.meter import charge
    _fake_lookup(monkeypatch, {"FROM specs": {"spec_p": {"tenant_id": "tenant_s", "initiative_id": "ini_p"}}})
    charge(spec_id="spec_p", kind="tokens", model="bedrock/x", input_tokens=10, amount_cents=0)
    sql, args = _inserted(fake_db)
    assert args[4] == "tenant_s"
    assert "initiative_id" in sql and args[16] == "ini_p"


def test_charge_strict_mode_is_the_ci_guard(monkeypatch, fake_db):
    """CI guard: a cost recorded with no tenant/platform context fails."""
    from cost.meter import charge
    monkeypatch.setenv("SQ_COST_ATTR_STRICT", "1")
    with pytest.raises(ca.UnattributedCost):
        charge(kind="tokens", model="bedrock/x", input_tokens=10, amount_cents=0)


def test_charge_unattributed_still_writes_row(fake_db):
    from cost.meter import charge
    charge(kind="tokens", model="bedrock/x", input_tokens=10, amount_cents=0)
    sql, args = _inserted(fake_db)
    assert args[4] is None
    assert '"unattributed": true' in args[13] and '"src"' in args[13]


# ── propagation: threads, pools, tasks ────────────────────────────────────

def test_thread_and_pool_inherit_billing_context():
    cc.install_thread_propagation()
    seen = {}
    with cc.scope(tenant_id="tenant_thr", spec_id="spec_thr"):
        t = threading.Thread(target=lambda: seen.setdefault("thread", cc.get().tenant_id))
        t.start()
        t.join()
        with ThreadPoolExecutor(max_workers=1) as ex:
            seen["pool"] = ex.submit(lambda: cc.get().spec_id).result()

        async def main():
            loop = asyncio.get_running_loop()
            a = await loop.run_in_executor(None, lambda: cc.get().tenant_id)
            b = await asyncio.create_task(asyncio.sleep(0, result=cc.get().tenant_id))
            return a, b
        seen["executor"], seen["task"] = asyncio.run(main())
    assert seen == {"thread": "tenant_thr", "pool": "spec_thr",
                    "executor": "tenant_thr", "task": "tenant_thr"}
    # a reused pool worker never keeps a previous task's context
    with ThreadPoolExecutor(max_workers=1) as ex:
        with cc.scope(tenant_id="tenant_1"):
            assert ex.submit(lambda: cc.get().tenant_id).result() == "tenant_1"
        assert ex.submit(lambda: cc.get().tenant_id).result() is None


def test_install_is_idempotent():
    cc.install_thread_propagation()
    assert cc.install_thread_propagation() is False


def test_isolated_undoes_updates():
    @cc.isolated
    async def handler(tid):
        cc.update(tenant_id=tid, source="chat:x")
        return cc.get().tenant_id

    async def loop_task():
        a = await handler("tenant_a")
        after = cc.get().tenant_id
        return a, after
    assert asyncio.run(loop_task()) == ("tenant_a", None)


# ── entry points ──────────────────────────────────────────────────────────

def test_job_attributed_reads_args():
    @cc.job_attributed(source="arq:test")
    async def job(ctx, session_id: str, project_dict: dict, tenant_id: str = ""):
        c = cc.get()
        return c.tenant_id, c.session_id, c.source

    assert asyncio.run(job({}, "sess-9", {"tenant_id": "tenant_pd"})) == (
        "tenant_pd", "sess-9", "arq:test")
    assert asyncio.run(job({}, "sess-9", {}, tenant_id="tenant_arg"))[0] == "tenant_arg"
    assert job._cost_attributed == "arq:test"


def test_ids_from_mapping_routes_initiative_and_nested():
    ids = cc.ids_from_mapping({"project_id": "ini_1", "attr": {"tenant_id": "t9", "spec_id": "s9"},
                               "milestone_id": "4", "text": "ignored"})
    assert ids == {"initiative_id": "ini_1", "tenant_id": "t9", "spec_id": "s9", "milestone_id": 4}


def test_durable_job_scope_from_row_metadata_and_payload():
    from job_queue.durable_runner import job_cost_scope
    job = {"job_type": "initiative.plan", "tenant_id": "", "project_id": None,
           "metadata": {"attr": {"tenant_id": "tenant_m", "spec_id": "spec_m"}},
           "payload": {"initiative_id": "ini_7"}}
    with job_cost_scope(job):
        c = cc.get()
        assert (c.tenant_id, c.spec_id, c.initiative_id, c.source) == (
            "tenant_m", "spec_m", "ini_7", "durable:initiative.plan")
    assert cc.get().tenant_id is None


def test_durable_enqueue_carries_attribution():
    from job_queue.durable import _attribution_for_job
    with cc.scope(tenant_id="tenant_e", spec_id="spec_e", session_id="sess_e"):
        attr = _attribution_for_job("", {"initiative_id": "ini_e", "note": "x"})
    assert attr == {"tenant_id": "tenant_e", "spec_id": "spec_e", "session_id": "sess_e",
                    "initiative_id": "ini_e"}


def test_durable_runner_handler_sees_job_context(monkeypatch):
    from job_queue import durable_runner as dr
    seen = {}

    async def handler(job, ctx):
        seen["tenant"] = cc.get().tenant_id
        seen["source"] = cc.get().source
        return None

    class Store:
        def __getattr__(self, name):
            return lambda *a, **k: True

    runner = dr.Runner(owner="owner", store=Store(), registry={"t.job": handler})

    async def settle(*a, **k):
        return None
    monkeypatch.setattr(runner, "_settle", settle, raising=False)

    async def hb(ctx, work):
        await work
    monkeypatch.setattr(runner, "_heartbeat", hb, raising=False)

    async def await_work(work, ctx):
        await work
        return "done"
    monkeypatch.setattr(runner, "_await_work", await_work, raising=False)
    job = {"id": "aj_1", "job_type": "t.job", "attempts": 1, "max_attempts": 3,
           "tenant_id": "tenant_job", "payload": {}, "metadata": {}}
    ctx = dr.JobContext(job, "owner", store=runner.store)
    asyncio.run(runner._execute(job, ctx))
    assert seen == {"tenant": "tenant_job", "source": "durable:t.job"}


def test_failure_callback_gets_snapshot_despite_skip_marker():
    """mark_skip_hook_charge pre-creates the billing tag; the completion wrapper
    must still merge the caller's ids into it (failed calls used to land with
    no tenant)."""
    from cost.explicit_charge import mark_skip_hook_charge
    from cost.litellm_hook import _BILLING_META_KEY, _read_billing, _wrap_completion
    captured = {}

    def fake_completion(**kwargs):
        captured.update(kwargs)
        return None
    wrapped = _wrap_completion(fake_completion)
    kw = {"model": "bedrock/x", "messages": []}
    mark_skip_hook_charge(kw)
    with cc.scope(tenant_id="tenant_f", spec_id="spec_f", source="chat:wa"):
        try:
            wrapped(**kw)
        except Exception:  # noqa: BLE001 — translation of a None response is irrelevant
            pass
    b = _read_billing(captured)
    assert b["tenant_id"] == "tenant_f" and b["spec_id"] == "spec_f"
    assert b["skip_hook_charge"] is True
    assert captured["metadata"][_BILLING_META_KEY]["source"] == "chat:wa"


# ── CI guard: static checks ───────────────────────────────────────────────

# Modules that record cost directly (meter.charge / explicit_charge) or call
# LiteLLM directly. Each was reviewed: it runs under an entry-point scope or
# passes tenant_id explicitly. A NEW module here must do the same — then add it.
KNOWN_COST_WRITERS = {
    "v2/journey/visual.py",      # on_finish: entry_scope("visual_review", tenant_id + spec_id) around the review
    "v2/single_agent/shadow.py",  # charge(): explicit tenant_id (request's tenant; shadow → platform tenant)
    "agent/ci/ratchet.py", "atlas/embeddings.py", "atlas/llm_client.py", "claude_runner.py",
    "eval/bedrock_client.py", "proactive/health_checks.py", "v2/agents/deep_analysis/agent.py",
    "v2/agents/diagnosis/agent.py", "v2/agents/diagnosis/signal.py",
    "v2/agents/dialogue_classifier.py", "v2/agents/discovery/agent.py",
    "v2/agents/discovery/scout.py", "v2/agents/qa/agent.py", "v2/agents/unified.py",
    "v2/api_client.py", "v2/brain_attempt.py", "v2/enhancements.py",
    "v2/orchestration/spec_pipeline_v2.py", "v2/po_audit.py", "v2/redgreen_generator.py",
    "api/admin_llm_providers.py", "v2/epics/analyze.py", "v2/hunter/runner.py",
    "v2/research/emit.py", "v2/tool_schemas.py",
    "v2/agents/spec_recovery.py",   # 0-cent spec_gen outcome row; passes tenant_id (deploy 4, 2026-11-08)
    "model_setup.py",   # preset smoke check: platform_scope("setup") around one probe call per model (2026-12-23)
}
_WRITER_RE = re.compile(
    r"from cost\.meter import[^\n]*\bcharge\b|meter\.charge\(|cost\.explicit_charge"
    r"|litellm\.(a?completion|a?embedding)\(")
_SKIP_DIRS = {"tests", "scripts", "alembic", "cost", "__pycache__", ".venv", "node_modules"}


def _py_files():
    for p in ROOT.rglob("*.py"):
        rel = p.relative_to(ROOT)
        if rel.parts and rel.parts[0] in _SKIP_DIRS:
            continue
        yield rel.as_posix(), p.read_text(encoding="utf-8", errors="ignore")


def test_only_the_meter_inserts_cost_rows():
    offenders = [rel for rel, src in _py_files() if "INSERT INTO costs" in src]
    assert offenders == [], f"cost rows must go through cost.meter.charge(): {offenders}"


def test_new_cost_writers_need_attribution_review():
    writers = {rel for rel, src in _py_files() if _WRITER_RE.search(src)}
    new = sorted(writers - KNOWN_COST_WRITERS)
    assert new == [], (
        f"new cost write path(s) {new}: make the entry point set cost.context "
        f"(entry_scope / job_attributed / platform_scope) or pass tenant_id, "
        f"then add to KNOWN_COST_WRITERS")


def test_every_arq_job_and_cron_has_a_cost_scope():
    from job_queue import worker
    fns = []
    for f in worker.WorkerSettings.functions:
        fns.append(getattr(f, "coroutine", f))
    for cj in worker.WorkerSettings.cron_jobs:
        fns.append(getattr(cj, "coroutine", cj))
    missing = sorted({getattr(f, "__name__", repr(f)) for f in fns
                      if not getattr(f, "_cost_attributed", None)
                      and not getattr(getattr(f, "__wrapped__", None), "_cost_attributed", None)})
    assert missing == [], f"arq jobs without cost.context.job_attributed: {missing}"


# ── Ops v2 shapes ─────────────────────────────────────────────────────────

def test_attribution_health_alert_threshold():
    from api.ops_v2 import costs
    h = costs.shape_attribution({"micros": 1_000_000, "no_tenant": 60_000, "no_tenant_calls": 3,
                                 "platform": 10_000},
                                [{"src": "v2.x.f", "entry": None, "stage": "metadata",
                                  "micros": 60_000, "calls": 3}], 5.0)
    assert h["unattributed_pct"] == 6.0 and h["alert"] is True
    assert h["top_paths"][0]["src"] == "v2.x.f"
    ok = costs.shape_attribution({"micros": 1_000_000, "no_tenant": 40_000}, [], 5.0)
    assert ok["alert"] is False


def test_project_grouping_names_not_project_buckets():
    from api.ops_v2 import costs
    rows, un = costs.shape("project", [
        {"key": "ini_1", "label": "P1", "micros": 500, "calls": 1},
        {"key": "~standalone_spec", "label": None, "micros": 300, "calls": 1},
        {"key": None, "label": None, "micros": 200, "calls": 2},
    ], 1000)
    assert [r["key"] for r in rows] == ["ini_1", "~standalone_spec"]
    assert rows[1]["not_project"] is True and rows[1]["label"].startswith("Standalone")
    assert un["share_pct"] == 20.0


def test_tenant_grouping_splits_platform():
    from api.ops_v2 import costs
    sql, _ = costs.cube_sql("tenant", None)
    assert "metadata ? 'platform'" in sql
    sql, _ = costs.cube_sql("project", None)
    assert "~standalone_spec" in sql and "~platform" in sql


def test_attention_lists_attribution_alert():
    from api.ops_v2 import attention
    items = attention.build_items({"cost_attribution": [{
        "unattributed_pct": 9.0, "threshold_pct": 5.0, "unattributed_usd": 1.2,
        "unattributed_calls": 4, "top_paths": [{"src": "v2.a.b"}]}]})
    assert items and items[0]["kind"] == "cost_attribution" and "v2.a.b" in items[0]["detail"]
