"""RLS milestone 1 — unit tests (no database). See db_rls.py / DB-RLS-PLAN.md."""
import ast
import asyncio
import os
import pathlib
import types

import pytest

import db_rls

AGENT = pathlib.Path(__file__).resolve().parents[1]


# ── ambient scope ────────────────────────────────────────────────────────────
def test_scope_normalises_empty_and_nests():
    assert db_rls.current_tenant() is None
    with db_rls.tenant_scope("  t1 "):
        assert db_rls.current_tenant() == "t1"
        with db_rls.tenant_scope(""):
            assert db_rls.current_tenant() is None
        with db_rls.tenant_scope("   "):
            assert db_rls.current_tenant() is None
        assert db_rls.current_tenant() == "t1"
    assert db_rls.current_tenant() is None


def test_bind_without_request_box_is_noop():
    db_rls.bind_request_tenant("leak")
    assert db_rls.current_tenant() is None


def test_middleware_box_survives_threaded_dependency():
    seen = {}

    async def inner(scope, receive, send):
        # FastAPI runs sync deps via a thread with a COPIED context.
        await asyncio.to_thread(db_rls.bind_request_tenant, "tA")
        seen["after_dep"] = db_rls.current_tenant()
        seen["in_thread"] = await asyncio.to_thread(db_rls.current_tenant)

    mw = db_rls.TenantScopeMiddleware(inner)
    asyncio.run(mw({"type": "http"}, None, None))
    assert seen == {"after_dep": "tA", "in_thread": "tA"}
    assert db_rls.current_tenant() is None


def test_middleware_requests_are_isolated():
    seen = []

    async def inner(scope, receive, send):
        seen.append(db_rls.current_tenant())
        db_rls.bind_request_tenant(scope["t"])

    mw = db_rls.TenantScopeMiddleware(inner)

    async def both():
        await mw({"type": "http", "t": "a"}, None, None)
        await mw({"type": "http", "t": "b"}, None, None)
    asyncio.run(both())
    assert seen == [None, None]


def test_job_decorator_scopes_and_keeps_name():
    @db_rls.job_tenant_scope
    async def my_job(ctx, session_id, tenant_id, attempt=1):
        return db_rls.current_tenant()

    assert my_job.__name__ == "my_job" and my_job.__qualname__.endswith("my_job")
    assert asyncio.run(my_job({}, "s", "tX")) == "tX"
    assert asyncio.run(my_job({}, session_id="s", tenant_id="tY")) == "tY"
    assert db_rls.current_tenant() is None


def test_worker_job_names_unchanged():
    os.environ.setdefault("ADMIN_WEB_TOKEN", "x")
    from job_queue import worker
    fns = {getattr(f, "name", None): f for f in worker.WorkerSettings.functions}
    for name, raw in (("run_spec_gen", worker.run_spec_gen), ("relink_workspace_job", worker.relink_workspace_job)):
        f = fns[name]
        assert asyncio.iscoroutinefunction(f.coroutine)
        assert f.coroutine.__wrapped__ is raw  # job_tenant_scope around the original
    assert worker.run_spec_gen.__qualname__ == "run_spec_gen"  # in-process callers untouched


# ── db.get_cursor applies SET LOCAL only when flag on + scope set ────────────
class _FakeCur:
    def __init__(self, log):
        self.log = log

    def execute(self, q, p=None):
        self.log.append((q, p))

    def close(self):
        pass


class _FakeConn:
    closed = False

    def __init__(self):
        self.log = []

    def cursor(self):
        return _FakeCur(self.log)

    def commit(self):
        self.log.append(("COMMIT", None))

    def rollback(self):
        self.log.append(("ROLLBACK", None))


@pytest.fixture
def fake_db(monkeypatch):
    import db
    conn = _FakeConn()
    monkeypatch.setattr(db, "_get_live_connection", lambda: conn)
    monkeypatch.setattr(db, "return_connection", lambda c: None)
    return db, conn


def _sets(conn):
    return [p for q, p in conn.log if "set_config('squadcode.tenant_id'" in str(q)]


def test_ops_cursor_never_applies_scope(fake_db, monkeypatch):
    db, conn = fake_db
    with db_rls.tenant_scope("tA"):
        with db.get_ops_cursor("test:ops") as cur:
            cur.execute("SELECT 1")
    assert _sets(conn) == []
    with pytest.raises(ValueError):
        with db.get_ops_cursor(""):
            pass


# ── shadow detection logic ───────────────────────────────────────────────────
def _fake_cursor(ops=None, tenant=None):
    o = types.SimpleNamespace(_sq_ops=ops, _sq_tenant=tenant, _sq_tables=())
    o._effective_tenant = lambda: db_rls.ShadowCursor._effective_tenant(o)
    o._sq_check_rows = lambda rows: db_rls.ShadowCursor._sq_check_rows(o, rows)
    return o


@pytest.fixture
def shadow_on(monkeypatch):
    db_rls.reset_shadow_counts()
    yield
    db_rls.reset_shadow_counts()


def _observe(c, q, v=None):
    db_rls.ShadowCursor._sq_observe(c, q, v)


def test_shadow_would_block_without_tenant(shadow_on):
    c = _fake_cursor()
    _observe(c, "SELECT * FROM project_atlas WHERE id=%s", (1,))
    _observe(c, "SELECT * FROM specs")  # not a milestone-1 table
    counts = db_rls.shadow_counts()
    assert len(counts) == 1
    (k, n), = counts.items()
    assert k.startswith("would_block|project_atlas|") and "test_db_rls.py" in k and n == 1


def test_shadow_explicit_set_config_and_scope_and_ops_are_clean(shadow_on):
    c = _fake_cursor()
    _observe(c, "SELECT set_config('squadcode.tenant_id', %s, true)", ("tA",))
    _observe(c, "SELECT * FROM lessons")
    with db_rls.tenant_scope("tB"):
        _observe(_fake_cursor(), "DELETE FROM lesson_events WHERE id=1")
    _observe(_fake_cursor(ops="cron:x"), "SELECT DISTINCT tenant_id FROM project_atlas")
    assert db_rls.shadow_counts() == {}


def test_shadow_empty_set_config_is_no_tenant(shadow_on):
    c = _fake_cursor()
    _observe(c, "SELECT set_config('squadcode.tenant_id', %s, true)", ("",))
    _observe(c, "SELECT * FROM atlas_topics")
    assert any(k.startswith("would_block|atlas_topics|") for k in db_rls.shadow_counts())


def test_shadow_would_filter_cross_tenant_rows(shadow_on):
    c = _fake_cursor(tenant="tA")
    _observe(c, "SELECT a.*, l.* FROM project_atlas a JOIN project_atlas_links l ON true")
    assert c._sq_tables == ("project_atlas", "project_atlas_links")
    c._sq_check_rows([{"tenant_id": "tA"}, {"tenant_id": "tB"}, {"x": 1}])
    keys = db_rls.shadow_counts()
    assert {k.split("|")[0] for k in keys} == {"would_filter"}
    assert {k.split("|")[1] for k in keys} == {"project_atlas", "project_atlas_links"}


def test_shadow_flag_reader_cached_and_fail_safe(monkeypatch):
    calls = []

    def reader():
        calls.append(1)
        return "on"
    monkeypatch.setattr(db_rls, "flag_reader", reader)
    monkeypatch.setitem(db_rls._shadow_cache, "at", -1e9)
    assert db_rls.shadow_enabled() is True
    assert db_rls.shadow_enabled() is True
    assert len(calls) == 1  # cached for _SHADOW_TTL

    def boom():
        raise RuntimeError("db down")
    monkeypatch.setattr(db_rls, "flag_reader", boom)
    monkeypatch.setitem(db_rls._shadow_cache, "at", -1e9)
    assert db_rls.shadow_enabled() is True  # keeps last value, never raises
    monkeypatch.setitem(db_rls._shadow_cache, "value", False)


def test_summary_line(shadow_on, monkeypatch):
    logged = []
    monkeypatch.setattr(db_rls, "_log", lambda ev, **kw: logged.append((ev, kw)))
    _observe(_fake_cursor(), "SELECT 1 FROM lessons")
    db_rls.maybe_summary(force=True)
    ev, kw = logged[-1]
    assert ev == "rls.shadow_summary" and kw["totals"] == {"would_block": {"lessons": 1}}


# ── static guards ────────────────────────────────────────────────────────────
def _py_files():
    for p in AGENT.rglob("*.py"):
        rel = p.relative_to(AGENT).as_posix()
        if rel.startswith(("tests/", "alembic/", ".venv", "venv/")) or "/site-packages/" in rel:
            continue
        yield rel, p


def test_ops_cursor_callers_allowlisted():
    bad = []
    for rel, p in _py_files():
        src = p.read_text(encoding="utf-8", errors="replace")
        if "get_ops_cursor" not in src or rel == "db.py":
            continue
        mod = rel[:-3].replace("/", ".")
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.Call):
                f = node.func
                name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
                if name == "get_ops_cursor":
                    if mod not in db_rls.OPS_ALLOWED_MODULES:
                        bad.append(f"{rel}:{node.lineno}")
                    elif not node.args or not isinstance(node.args[0], ast.Constant) \
                            or not str(node.args[0].value).strip():
                        bad.append(f"{rel}:{node.lineno} (reason must be a literal)")
    assert not bad, f"get_ops_cursor outside allow-list: {bad}"


def test_no_session_level_tenant_set():
    import re
    pat = re.compile(r"set_config\(\s*'squadcode\.tenant_id'\s*,[^)]*,\s*false\s*\)"
                     r"|\bSET\s+(SESSION\s+)?squadcode\.tenant_id", re.IGNORECASE)
    hits = [rel for rel, p in _py_files() if pat.search(p.read_text(encoding="utf-8", errors="replace"))]
    assert not hits, f"session-level tenant SET (must be SET LOCAL / is_local=true): {hits}"


def test_init_schema_atlas_topics_policy_has_check_and_nullif():
    src = (AGENT / "db.py").read_text()
    i = src.index("CREATE POLICY atlas_topics_tenant_isolation")
    block = src[i:i + 400]
    assert "WITH CHECK" in block and "NULLIF(current_setting('squadcode.tenant_id', true), '')" in block


def test_shadow_sampling_and_prefilter(monkeypatch):
    monkeypatch.setenv("SQ_RLS_SHADOW_LOG_EVERY", "1000")
    db_rls.reset_shadow_counts()
    logged = []
    monkeypatch.setattr(db_rls, "_log", lambda ev, **kw: logged.append(ev))
    c = _fake_cursor()
    for _ in range(2500):
        _observe(c, "SELECT * FROM lessons WHERE id=1")
    assert sum(1 for e in logged if e == "rls.would_block") == 3 + 2      # first 3 + #1000, #2000
    assert list(db_rls.shadow_counts().values()) == [2500]                  # exact count kept
    c2 = _fake_cursor()
    _observe(c2, "SELECT * FROM specs WHERE id=1")                          # pre-filter: no RLS table
    assert c2._sq_tables == ()
    _observe(c2, "SELECT * FROM PROJECT_ATLAS")                             # case-insensitive
    assert c2._sq_tables == ("project_atlas",)
    db_rls.reset_shadow_counts()
