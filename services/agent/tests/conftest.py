"""
conftest.py — Test fixtures for SquadCode

DB-backed fixtures use a REAL PostgreSQL database, but only one whose name
ends in _test (see tests/db_safety.py). The repo .env is never loaded.
Uses REAL GitHub API where needed.
No mocks unless absolutely necessary.
"""

import os
import sys

import pytest


# ── sys.modules stub isolation (2026-06-20, extended 2026-07-10) ────────
# Some tests stub fake modules into sys.modules so no-DB CI import chains
# resolve, or so an in-memory FakeDB backs the SQL seams:
#   * `main`  — a fake with only `_phone_lang_cache` (orchestrator import);
#     left in place, test_security does `main.app` → AttributeError.
#   * `db`, `v2.spec`, `v2.brain`,
#     `v2.orchestration.session_manager` — test_spec_pipeline_v2._setup_test
#     swaps these to FakeDB-backed stubs via a PLAIN (non-monkeypatch)
#     assignment and never restores them. Left in place, a later test that
#     does `import db as _db; monkeypatch.setattr(_db, "fetch_one", ...)`
#     patches the FAKE, while code holding the real reference reads the
#     unpatched real module (test-order pollution that stranded
#     test_terminal_write_guarantee's guard writes in the FULL suite).
# This autouse fixture snapshots and restores every such entry around every
# test so a stub can never bleed across tests.
# Static admin token source (2026-11-09): prod reads ADMIN_WEB_TOKEN from
# Secrets Manager (security/admin_static_secret.py). The legacy suites
# monkeypatch the env var, so every test reads it from the env unless it opts
# back in (tests/test_admin_token_from_secrets_2026_11_09.py clears this).
@pytest.fixture(autouse=True)
def _admin_static_secret_env_source(monkeypatch):
    import security.admin_static_secret as _ass

    monkeypatch.setattr(_ass, "_SOURCE_OVERRIDE", "env")
    _ass.reset()
    yield
    _ass.reset()


_ISOLATED_SYS_MODULES = (
    "main",
    "db",
    "v2.spec",
    "v2.brain",
    "v2.orchestration.session_manager",
)


@pytest.fixture(autouse=True)
def _isolate_main_module():
    _saved = {name: sys.modules.get(name, None) for name in _ISOLATED_SYS_MODULES}
    try:
        yield
    finally:
        for name, mod in _saved.items():
            if mod is not None:
                sys.modules[name] = mod
            else:
                sys.modules.pop(name, None)


@pytest.fixture(autouse=True)
def _gate_guard_open(request, monkeypatch):
    """2026-10-29: the project gate invariant (initiatives/gate_guard.py) reads
    decision_log and FAILS CLOSED without a database. The many tick / driver /
    finalize tests fake the DB without a decision_log, so for them the project
    has no open decision. Tests marked `gate_guard` (tests/test_gate_invariant_
    2026_10_29.py) exercise the real guard against their own fakes."""
    if request.node.get_closest_marker("gate_guard"):
        yield
        return
    try:
        from initiatives import gate_guard
    except Exception:  # noqa: BLE001 — a test env without the package
        yield
        return
    monkeypatch.setattr(gate_guard, "blocking", lambda tenant_id, initiative_id: [])
    monkeypatch.setattr(gate_guard, "blocking_for_epic", lambda epic_id, epic_spec_id=None: [])
    yield


@pytest.fixture(autouse=True)
def _capacity_valve_off(monkeypatch):
    """2026-11-02: the project capacity valve reads the REAL host MemAvailable; on a
    busy CI/dev box near 1.2 GB it tripped mid-suite and held cap=1 (module state,
    30 min) for later tick tests. Tests run with the valve off; the valve's own tests
    (test_projects_capacity_valve.py) delenv it in their fixture."""
    yield


@pytest.fixture(autouse=True)
def _decision_owner_ctx(request):
    """2026-10-29 Phase 6 / 19 (security/decision_actor.py): the test process
    counts as the service, and every test acts as an owner's own channel event
    (the DB guard sq_decision_guard would otherwise refuse the decisions the
    tests make on a real *_test database). Tests marked decision_guard
    exercise the real actor rules."""
    try:
        from security import decision_actor as _da
    except Exception:  # noqa: BLE001 — a test env without the package
        yield
        return
    _da.mark_service("pytest")
    if request.node.get_closest_marker("decision_guard"):
        yield
        return
    tok = _da._OWNER.set("owner:pytest:test")
    try:
        yield
    finally:
        _da._OWNER.reset(tok)


@pytest.fixture(autouse=True)
def _route_truth_off(request, monkeypatch):
    """2026-10-29: the route-truth contract check (v2/contracts/route_truth.py)
    downloads repo sources from GitHub. Legacy contract-status unit tests run
    without it unless marked route_truth (tests/test_phase1_honesty_*)."""
    if not request.node.get_closest_marker("route_truth"):
        monkeypatch.setenv("SQ_ROUTE_TRUTH", "off")
    if not request.node.get_closest_marker("halt_watch"):
        monkeypatch.setenv("SQ_HALT_WATCH", "off")       # no background DB poller in unit tests
    if not request.node.get_closest_marker("goal_run"):
        monkeypatch.setenv("SQ_GOAL_RUN", "off")         # never clone/run a stack in unit tests
    try:
        from initiatives import halt
        halt.clear()
    except Exception:  # noqa: BLE001
        pass
    yield


@pytest.fixture(autouse=True)
def _inbox_memstore():
    """Durable inbound inbox (inbox/core): an in-memory store per test (never
    the real DB from unit tests; rows can't leak across tests)."""
    from inbox import core
    from inbox.memstore import MemStore

    core._reset_for_tests(MemStore())
    yield
    core._reset_for_tests(MemStore())


@pytest.fixture(autouse=True)
def _once_memory_reset():
    """utils.once falls back to an in-process dict without Redis: claims never leak between tests."""
    from utils import once
    once._mem.clear()
    yield
    once._mem.clear()


# Never load the repo .env: tests must not pick up real credentials or a real
# DATABASE_URL. DB-backed tests only run against a database whose name ends in
# "_test" (CI: squadcode_test); any other DATABASE_URL is removed from the
# environment here, before test modules are collected, so they all skip.
from tests.db_safety import enforce_test_database  # noqa: E402

DATABASE_URL = enforce_test_database()

# Only import DB deps when DATABASE_URL is available
_psycopg2 = None
_RealDictCursor = None
if DATABASE_URL:
    import psycopg2 as _psycopg2
    from psycopg2.extras import RealDictCursor as _RealDictCursor


# ═══════════════════════════════════════════════════════════════════════════
# Database Fixtures
# ═══════════════════════════════════════════════════════════════════════════

@pytest.fixture(autouse=True)
def _chat_addon_profiles():
    """Platform behaviour (threads, markup, reactions, limits ...) lives in the
    chat add-ons' ChannelAdapter capabilities, not in core. The suite tests
    those behaviours with the add-on PROFILES installed — transport-less
    (no Slack/WhatsApp/Telegram API is ever called), so core still falls back
    to text exactly as with a real add-on that cannot reach anyone."""
    from addons.slack.adapter import SlackAdapter
    from addons.telegram.adapter import TelegramAdapter
    from addons.whatsapp.adapter import WhatsAppAdapter
    from channels import registry as _creg
    from channels.base import ChannelAdapter

    async def _none(self, *a, **k):
        return None

    async def _false(self, *a, **k):
        return False

    async def _empty(self, *a, **k):
        return []

    def _profile(cls):
        stubs = {"send": _none}
        for hook, stub in (("present_card", _none), ("update_card", _false), ("send_to_person", _none),
                           ("person_handles", _empty)):
            if getattr(cls, hook) is not getattr(ChannelAdapter, hook):   # only hooks the add-on implements
                stubs[hook] = stub
        return type(cls.__name__ + "Profile", (cls,), stubs)()

    _creg._reset_for_tests()
    for cls in (SlackAdapter, WhatsAppAdapter, TelegramAdapter):
        _creg.register(_profile(cls))
    yield
    _creg._reset_for_tests()


@pytest.fixture(scope="session")
def db_connection():
    """Session-scoped database connection."""
    if not DATABASE_URL:
        pytest.skip("DATABASE_URL not set (or not a *_test database)")
    conn = _psycopg2.connect(DATABASE_URL, cursor_factory=_RealDictCursor)
    yield conn
    conn.close()


@pytest.fixture(scope="function")
def db_cursor(db_connection):
    """Function-scoped cursor with automatic rollback."""
    cur = db_connection.cursor()
    yield cur
    db_connection.rollback()  # Rollback after each test
    cur.close()


@pytest.fixture(scope="function")
def clean_test_data(db_cursor):
    """Clean test data before each test. Safe against missing tables/columns."""
    cleanup_queries = [
        "DELETE FROM tenants WHERE id LIKE 'test_%'",
        "DELETE FROM users WHERE id LIKE 'test_%'",
        "DELETE FROM workspaces WHERE id LIKE 'test_%'",
        "DELETE FROM projects WHERE id LIKE 'test_%'",
        "DELETE FROM memberships WHERE id LIKE 'test_%'",
        "DELETE FROM code_index WHERE project_id LIKE 'test_%'",
        "DELETE FROM index_meta WHERE project_id LIKE 'test_%'",
    ]
    for q in cleanup_queries:
        try:
            db_cursor.execute(q)
        except Exception:
            db_cursor.connection.rollback()
    db_cursor.connection.commit()
    yield
    db_cursor.execute("DELETE FROM audit_log WHERE tenant_id LIKE 'test_%'")
    db_cursor.execute("DELETE FROM tasks WHERE tenant_id LIKE 'test_%'")
    db_cursor.execute("DELETE FROM memberships WHERE tenant_id LIKE 'test_%'")
    db_cursor.execute("DELETE FROM sessions WHERE tenant_id LIKE 'test_%'")
    db_cursor.execute("DELETE FROM integrations WHERE tenant_id LIKE 'test_%'")
    db_cursor.execute("DELETE FROM projects WHERE tenant_id LIKE 'test_%'")
    db_cursor.execute("DELETE FROM workspaces WHERE tenant_id LIKE 'test_%'")
    db_cursor.execute("DELETE FROM users WHERE tenant_id LIKE 'test_%'")
    db_cursor.execute("DELETE FROM tenants WHERE id LIKE 'test_%'")
    db_cursor.execute("DELETE FROM code_index WHERE project_id LIKE 'test_%'")
    db_cursor.execute("DELETE FROM index_meta WHERE project_id LIKE 'test_%'")
    db_cursor.connection.commit()


@pytest.fixture
def test_tenant(db_cursor, clean_test_data):
    """Create a test tenant."""
    db_cursor.execute("""
        INSERT INTO tenants (id, name, plan, status, github_token)
        VALUES ('test_tenant_001', 'Test Tenant', 'enterprise', 'active', %s)
        RETURNING *
    """, (os.getenv("GITHUB_TOKEN"),))
    tenant = dict(db_cursor.fetchone())
    db_cursor.connection.commit()
    return tenant


@pytest.fixture
def test_user(db_cursor, test_tenant):
    """Create a test user."""
    db_cursor.execute("""
        INSERT INTO users (id, tenant_id, phone, email, name, role)
        VALUES ('test_user_001', %s, '905551234567', 'test@example.com', 'Test User', 'admin')
        RETURNING *
    """, (test_tenant["id"],))
    user = dict(db_cursor.fetchone())
    db_cursor.connection.commit()
    return user


@pytest.fixture
def test_workspace(db_cursor, test_tenant):
    """Create a test workspace."""
    db_cursor.execute("""
        INSERT INTO workspaces (id, tenant_id, name)
        VALUES ('test_workspace_001', %s, 'Test Workspace')
        RETURNING *
    """, (test_tenant["id"],))
    workspace = dict(db_cursor.fetchone())
    db_cursor.connection.commit()
    return workspace


@pytest.fixture
def test_project(db_cursor, test_tenant, test_workspace):
    """Create a test project with a real GitHub repo."""
    db_cursor.execute("""
        INSERT INTO projects (id, tenant_id, workspace_id, name, repos, allowed_tools, requires_approval)
        VALUES ('test_project_001', %s, %s, 'Test Project',
                '{"test-repo": "octocat/Hello-World"}'::jsonb,
                '["read_file", "search_codebase"]'::jsonb,
                '["create_pull_request"]'::jsonb)
        RETURNING *
    """, (test_tenant["id"], test_workspace["id"]))
    project = dict(db_cursor.fetchone())
    db_cursor.connection.commit()
    return project


@pytest.fixture
def test_membership(db_cursor, test_tenant, test_user, test_project):
    """Create a test membership."""
    db_cursor.execute("""
        INSERT INTO memberships (tenant_id, user_id, project_id, role)
        VALUES (%s, %s, %s, 'developer')
        RETURNING *
    """, (test_tenant["id"], test_user["id"], test_project["id"]))
    membership = dict(db_cursor.fetchone())
    db_cursor.connection.commit()
    return membership


# ═══════════════════════════════════════════════════════════════════════════
# API Client Fixture
# ═══════════════════════════════════════════════════════════════════════════

@pytest.fixture
def api_client():
    """FastAPI test client."""
    from fastapi.testclient import TestClient

    from main import app
    return TestClient(app)


@pytest.fixture
def admin_headers():
    """Headers for admin API calls."""
    token = os.getenv("ADMIN_WEB_TOKEN", "test-admin-token")
    return {"X-Admin-Token": token}


@pytest.fixture
def stub_model_resolver(monkeypatch):
    """squad-core has no hidden default model: an unconfigured stage raises
    ModelNotConfigured. Unit tests whose LLM call is stubbed further down use
    this fixture to resolve every stage to a fake model (no network)."""
    import claude_runner

    monkeypatch.setattr(claude_runner, "_get_litellm_model", lambda task_type="execution": ("test/unit-model", "unit_test"))
    return "test/unit-model"


@pytest.fixture(autouse=True)
def _restore_httpx_after_local_githost():
    """A test that selects SQ_GIT_HOST=local installs githost.rest_shim on httpx; undo it afterwards."""
    yield
    import sys as _sys
    if "httpx" in _sys.modules and getattr(_sys.modules["httpx"], "_sq_local_shim", False):
        from githost import rest_shim
        rest_shim.uninstall()
    if "githost" in _sys.modules:
        _sys.modules["githost"]._CACHE.clear()
