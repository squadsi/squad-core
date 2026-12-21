"""W1 — v2 cross-tenant isolation (audit v2-core S2 + S3).

No database: db.get_cursor / identity lookups are monkeypatched with small
in-memory fakes. No assertions on captured stdout/log output.

Proves:
  * S2: a tenant-A OWNER can no longer read/act on a tenant-B v2 session
    (chat button gate + HTTP kill/spec routes → denied / 403 / 404); an owner
    still acts inside their own tenant; a platform super-admin
    (SQ_SUPER_ADMIN_EMAILS) still crosses tenants; a tenant-row
    `super_admin` role alone does NOT.
  * S3: phone-keyed v2 session lookup/creation is tenant-scoped — the same
    phone in two tenants resolves to each tenant's own session, and a
    lookup without a tenant fails closed.
  * Alembic 086 DDL == boot DDL.
"""
from __future__ import annotations

import asyncio
import importlib.util
import pathlib
from contextlib import contextmanager

import pytest

# Imported at module level ON PURPOSE: conftest's _isolate_main_module pops
# `db` / `v2.orchestration.session_manager` after any test that first
# imported them, so a lazy import here would leave session_manager bound to a
# stale `db` while the fixture patches a fresh one (test-order pollution).
import db  # noqa: E402
from v2.orchestration import session_manager  # noqa: E402

pytestmark = pytest.mark.unit

_AGENT = pathlib.Path(__file__).resolve().parents[1]
SUPER_EMAIL = "platform.boss@example.com"
PHONE = "15550001111"          # registered in BOTH tenants
OWNER_A = "15550002222"        # owner of tenant A only
OWNER_B = "15550003333"        # owner of tenant B only
SUPER = "15550009999"          # platform super-admin (email allow-listed)
FAKE_SUPER = "15550008888"     # role=super_admin row in tenant A, NOT allow-listed

USERS = [
    {"id": OWNER_A, "phone": OWNER_A, "tenant_id": "t_a", "role": "owner", "email": "a@a.example"},
    {"id": OWNER_B, "phone": OWNER_B, "tenant_id": "t_b", "role": "owner", "email": "b@b.example"},
    {"id": PHONE, "phone": PHONE, "tenant_id": "t_a", "role": "tech_support", "email": ""},
    {"id": PHONE + "-b", "phone": PHONE, "tenant_id": "t_b", "role": "tech_support", "email": ""},
    {"id": SUPER, "phone": SUPER, "tenant_id": "t_super", "role": "owner", "email": SUPER_EMAIL},
    {"id": FAKE_SUPER, "phone": FAKE_SUPER, "tenant_id": "t_a", "role": "super_admin", "email": "x@a.example"},
]

SESSIONS = [
    {"id": "sess-a", "phone": PHONE, "owner_phone": PHONE, "contributors": [PHONE],
     "tenant_id": "t_a", "state": "spec_pending_approval"},
    {"id": "sess-b", "phone": PHONE, "owner_phone": PHONE, "contributors": [PHONE],
     "tenant_id": "t_b", "state": "spec_pending_approval"},
]
SESS_B = SESSIONS[1]


def _user_by_phone(phone, tenant_id=""):
    for u in USERS:  # oldest-first, like user_lookup's deterministic pick
        if u["phone"] == phone and (not tenant_id or u["tenant_id"] == tenant_id):
            return dict(u)
    return None


@pytest.fixture()
def identity(monkeypatch):
    """Identity lookups without a DB or Redis."""
    monkeypatch.setenv("SQ_SUPER_ADMIN_EMAILS", SUPER_EMAIL)
    from identity import resolver
    monkeypatch.setattr(db, "get_user_by_phone", _user_by_phone)
    monkeypatch.setattr(resolver, "get_user", lambda phone: _user_by_phone(phone))
    monkeypatch.setattr(resolver, "canonical_phone", lambda phone: phone)
    monkeypatch.setattr(resolver, "get_user_tenant_id",
                        lambda phone: (_user_by_phone(phone) or {}).get("tenant_id"))
    monkeypatch.setattr(resolver, "get_user_projects", lambda phone: {})
    monkeypatch.setattr(resolver, "load_json", lambda name: {})


# ── Fake cursor over SESSIONS ─────────────────────────────────────────────

class _Cursor:
    def __init__(self, log):
        self.log = log
        self._rows = []

    def execute(self, sql, params=()):
        self.log.append((sql, tuple(params)))
        flat = " ".join(sql.split())
        if flat.startswith("INSERT INTO v2_sessions"):
            sid, phone, tenant_id = params[0], params[1], params[2]
            self._rows = [{"id": sid, "phone": phone, "tenant_id": tenant_id, "state": "intake"}]
            return
        if "FROM v2_sessions" not in flat:
            self._rows = []
            return
        if "tenant_id = %s" in flat:
            tenant_id, phone = params[0], params[1]
        else:  # unscoped probe — what the pre-W1 code ran
            tenant_id, phone = None, params[0]
        self._rows = [dict(s) for s in SESSIONS
                      if s["phone"] == phone and (tenant_id is None or s["tenant_id"] == tenant_id)]
        self._rows.reverse()  # newest first: the tenant-B row was created last

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


@pytest.fixture()
def fake_db(monkeypatch):
    log: list = []

    @contextmanager
    def _gc(*_a, **_k):
        yield _Cursor(log)

    monkeypatch.setattr(db, "get_cursor", _gc)
    return log


# ── S3: phone lookups are tenant-scoped ──────────────────────────────────

def test_same_phone_two_tenants_resolves_each_tenants_own_session(fake_db):
    assert db.get_active_v2_session(PHONE, "t_a")["id"] == "sess-a"
    assert db.get_active_v2_session(PHONE, "t_b")["id"] == "sess-b"
    assert all("tenant_id = %s" in sql for sql, _ in fake_db)


@pytest.mark.parametrize("tenant", [None, ""])
def test_active_lookup_without_tenant_fails_closed(fake_db, tenant):
    assert db.get_active_v2_session(PHONE, tenant) is None
    assert fake_db == []  # never queried unscoped


def test_session_manager_lookup_without_tenant_fails_closed(fake_db):
    assert session_manager.get_active_session(PHONE) is None
    assert fake_db == []


def test_create_returns_only_own_tenants_existing_session(fake_db):
    assert db.create_v2_session(PHONE, "t_a")["id"] == "sess-a"
    assert db.create_v2_session(PHONE, "t_b")["id"] == "sess-b"
    fresh = db.create_v2_session(PHONE, "t_c")  # no t_c session → INSERT, not a foreign row
    assert fresh["tenant_id"] == "t_c" and fresh["id"] not in ("sess-a", "sess-b")


@pytest.mark.parametrize("tenant", [None, ""])
def test_create_without_tenant_fails_closed(fake_db, tenant):
    with pytest.raises(ValueError):
        db.create_v2_session(PHONE, tenant)
    assert fake_db == []


def test_reply_lang_without_tenant_resolves_tenant_not_unscoped(fake_db, identity):
    session_manager.active_session_lang(PHONE)
    assert fake_db and all("tenant_id = %s" in sql for sql, _ in fake_db)
    assert fake_db[0][1][0] == "t_a"  # the sender's own (resolved) tenant


def test_resolve_inbound_tenant(identity):
    from security.v2_tenant_scope import resolve_inbound_tenant
    assert resolve_inbound_tenant(PHONE, "t_slack") == "t_slack"   # channel tenant wins
    assert resolve_inbound_tenant(OWNER_B) == "t_b"                # user record
    assert resolve_inbound_tenant("19990000000") == ""             # unknown → fail closed


def test_orchestrator_entry_without_tenant_fails_closed(monkeypatch):
    from v2.orchestration.spec_orchestrator import SpecOrchestrator

    def _boom(*_a, **_k):
        raise AssertionError("v2 session touched without a tenant")

    monkeypatch.setattr(session_manager, "get_active_session", _boom)
    monkeypatch.setattr(session_manager, "create_session", _boom)
    orch = SpecOrchestrator.__new__(SpecOrchestrator)
    out = asyncio.run(orch.handle_message(PHONE, "fix the login bug", "whatsapp", PHONE, "", ""))
    assert out == ""


def test_brain_history_without_tenant_fails_closed(fake_db):
    from v2.orchestration.brain_routing import _fetch_recent_history_for_brain
    assert _fetch_recent_history_for_brain(PHONE, "") == []
    assert fake_db == []


# ── S2: owner is a tenant admin, not a platform admin ────────────────────

def test_owner_cannot_act_on_other_tenants_session(identity):
    from security.v2_tenant_scope import can_act_on_v2_session
    assert can_act_on_v2_session(SESS_B, OWNER_A, "t_a") is False
    # Even claiming the target tenant doesn't help: OWNER_A has no t_b row.
    assert can_act_on_v2_session(SESS_B, OWNER_A, "t_b") is False


def test_owner_can_act_inside_own_tenant(identity):
    from security.v2_tenant_scope import can_act_on_v2_session
    assert can_act_on_v2_session(SESS_B, OWNER_B, "t_b") is True
    assert can_act_on_v2_session(SESS_B, PHONE, "t_b") is True      # session's own phone


def test_tenant_row_super_admin_role_is_not_platform_wide(identity):
    from security.v2_tenant_scope import can_act_on_v2_session, is_chat_super_admin
    assert is_chat_super_admin(FAKE_SUPER) is False
    assert can_act_on_v2_session(SESS_B, FAKE_SUPER, "t_a") is False


def test_platform_super_admin_crosses_tenants(identity):
    from security.v2_tenant_scope import can_act_on_v2_session, is_chat_super_admin
    assert is_chat_super_admin(SUPER) is True
    assert can_act_on_v2_session(SESS_B, SUPER, "t_super") is True


def test_tenantless_session_reachable_only_by_super_admin(identity):
    from security.v2_tenant_scope import can_act_on_v2_session
    orphan = {"id": "s0", "phone": PHONE, "tenant_id": ""}
    assert can_act_on_v2_session(orphan, PHONE, "") is False
    assert can_act_on_v2_session(orphan, SUPER, "t_super") is True


@pytest.fixture()
def orch(identity, monkeypatch):
    import audit.logger
    from v2.orchestration.spec_orchestrator import SpecOrchestrator
    monkeypatch.setattr(audit.logger, "log", lambda **_k: None)
    o = SpecOrchestrator.__new__(SpecOrchestrator)
    o._get_session = lambda sid: dict(SESS_B) if sid == "sess-b" else None
    return o


def _resolve(o, phone, tenant):
    return asyncio.run(o._resolve_target_session("sess-b", phone, tenant))


def test_button_gate_denies_other_tenants_owner(orch):
    assert _resolve(orch, OWNER_A, "t_a") == (None, "")


def test_button_gate_denies_when_clicker_tenant_empty(orch):
    # Pre-W1 an empty clicker tenant skipped the tenant comparison entirely.
    assert _resolve(orch, OWNER_A, "") == (None, "")


def test_button_gate_denies_fake_super_admin_role(orch):
    assert _resolve(orch, FAKE_SUPER, "t_a") == (None, "")


def test_button_gate_allows_own_tenant_owner_and_platform_super_admin(orch):
    sess, deny = _resolve(orch, OWNER_B, "t_b")
    assert deny is None and sess["id"] == "sess-b"
    sess, deny = _resolve(orch, SUPER, "t_super")
    assert deny is None and sess["id"] == "sess-b"


# ── HTTP: tenant-A owner vs tenant-B sessions/specs ──────────────────────

WEB_SESSIONS = {
    "s-owner-a": {"email": "a@a.example", "tenant_id": "t_a"},
    "s-super": {"email": SUPER_EMAIL, "tenant_id": "t_super"},
}


@pytest.fixture()
def http(monkeypatch, fake_db):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import api.admin as admin
    import api.auth
    monkeypatch.setenv("SQ_SUPER_ADMIN_EMAILS", SUPER_EMAIL)
    monkeypatch.setattr(api.auth, "get_session", lambda tok: WEB_SESSIONS.get(tok))
    # S1: these sessions model tenant OWNERS (no DB in unit tests).
    import security.admin_roles as _ar
    _ar.clear_cache()
    monkeypatch.setattr(_ar, "_lookup_tenant_role", lambda uid, tid, email: "owner")
    monkeypatch.setattr(admin, "load_json", lambda name: {})
    app = FastAPI()
    app.include_router(admin.router)

    def client(session):
        c = TestClient(app, raise_server_exceptions=False)
        c.cookies.set("session", session)
        return c
    return client


def _kill_cursor_rows(sql, params):
    flat = " ".join(sql.split())
    if "UPDATE v2_sessions" not in flat:
        return []
    sid = params[0]
    tenant = params[1] if "tenant_id = %s" in flat else None
    return [{"id": s["id"]} for s in SESSIONS
            if s["id"] == sid and (tenant is None or s["tenant_id"] == tenant)]


def test_http_owner_cannot_kill_other_tenants_session(http, monkeypatch):
    monkeypatch.setattr(_Cursor, "execute", lambda self, sql, params=():
                        (self.log.append((sql, params)),
                         setattr(self, "_rows", _kill_cursor_rows(sql, params))))
    assert http("s-owner-a").post("/api/sessions/sess-b/kill").status_code == 404
    assert http("s-owner-a").post("/api/sessions/sess-a/kill").status_code == 200


def test_http_owner_session_list_is_tenant_scoped(http, fake_db, monkeypatch):
    monkeypatch.setattr(_Cursor, "execute", lambda self, sql, params=():
                        (self.log.append((sql, params)), setattr(self, "_rows", [])))
    r = http("s-owner-a").get("/api/sessions")
    assert r.status_code == 200
    sql, params = fake_db[-1]
    assert "WHERE tenant_id = %s" in sql and params[0] == "t_a"


def test_http_owner_cannot_read_other_tenants_spec(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import api.specs as specs
    from api.auth import require_auth
    spec_b = {"id": "spec-b", "tenant_id": "t_b", "session_id": "sess-b"}
    monkeypatch.setattr(specs.db, "fetch_one",
                        lambda sql, params: {"id": "spec-b"} if params == ("spec-b", "t_b") else None)
    monkeypatch.setattr(specs._v2_spec, "get_spec", lambda sid: dict(spec_b))
    app = FastAPI()
    app.include_router(specs.router)
    app.dependency_overrides[require_auth] = lambda: {"tenant_id": "t_a", "email": "a@a.example"}
    assert TestClient(app).get("/api/specs/spec-b").status_code == 404


def test_tenant_owner_cannot_mint_super_admin_email_user(http):
    body = {"phone": "15557770000", "name": "x", "role": "tech_support", "email": SUPER_EMAIL}
    assert http("s-owner-a").post("/api/users", json=body).status_code == 403


# ── Migration ↔ boot DDL ─────────────────────────────────────────────────

def test_alembic_086_matches_boot_ddl():
    path = _AGENT / "alembic" / "versions" / "086_v2_sessions_tenant_phone_index.py"
    spec = importlib.util.spec_from_file_location("_mig086", path)
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)
    from security.v2_tenant_scope import V2_SESSION_TENANT_INDEX_DDL
    assert mig.revision == "086" and mig.down_revision == "085"
    assert tuple(mig._UPGRADE) == V2_SESSION_TENANT_INDEX_DDL
