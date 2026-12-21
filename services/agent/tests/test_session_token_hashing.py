"""test_session_token_hashing.py — W1: login-session tokens are stored hashed.

Audit S2: `sessions.token` held the raw cookie value, so read access to the
table (DB console, backups) == account takeover. Now only
sha256(raw_token) is persisted in `sessions.token_hash`; the cookie keeps the
raw token and every lookup/delete hashes it first.

No live DB: an in-memory fake cursor interprets the handful of `sessions`
statements api/auth.py + db.py issue, so these run in the unit suite.
"""
from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import pathlib
import re
import sys
import types
from contextlib import contextmanager

import pytest

from security import session_tokens
from security.session_tokens import (
    SESSION_TOKEN_HASH_DDL,
    hash_session_token,
    session_row_for_insert,
)

_AGENT = pathlib.Path(__file__).resolve().parent.parent


# ── In-memory fake of the `sessions` table ──────────────────────────────────

class _FakeSessionsCursor:
    def __init__(self, rows: list[dict]):
        self.rows = rows
        self._result: list[dict] = []
        self.rowcount = 0
        self.statements: list[tuple[str, tuple]] = []

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        self.statements.append((s, tuple(params or ())))
        m = re.match(r"INSERT INTO sessions \(([^)]*)\) VALUES", s)
        if m:
            cols = [c.strip() for c in m.group(1).split(",")]
            vals = list(params)
            # `created_at` is the literal NOW() in auth.create_session.
            if "created_at" in cols and len(vals) == len(cols) - 1:
                vals.insert(cols.index("created_at"), "now")
            row = dict(zip(cols, vals))
            self.rows.append(row)
            self._result = [row]
            self.rowcount = 1
            return
        m = re.match(r"SELECT \* FROM sessions WHERE (token_hash|token) = %s", s)
        if m:
            col = m.group(1)
            self._result = [dict(r) for r in self.rows if r.get(col) == params[0]]
            self.rowcount = len(self._result)
            return
        m = re.match(r"DELETE FROM sessions WHERE (token_hash|token) = %s", s)
        if m:
            col = m.group(1)
            before = len(self.rows)
            self.rows[:] = [r for r in self.rows if r.get(col) != params[0]]
            self.rowcount = before - len(self.rows)
            return
        raise AssertionError(f"unexpected SQL in fake: {s}")

    def fetchone(self):
        return self._result[0] if self._result else None


@pytest.fixture
def fake_db(monkeypatch):
    """Patch whatever `db` module auth.py will import with a fake cursor."""
    import db as real_db  # noqa: F401 — ensure importable / present
    rows: list[dict] = []
    cur = _FakeSessionsCursor(rows)

    @contextmanager
    def _get_cursor():
        yield cur

    monkeypatch.setattr(sys.modules["db"], "get_cursor", _get_cursor)
    return cur


# ── Hash helper ─────────────────────────────────────────────────────────────

def test_hash_is_sha256_hex_of_utf8():
    raw = "abc-DEF_123"
    assert hash_session_token(raw) == hashlib.sha256(raw.encode()).hexdigest()
    assert re.fullmatch(r"[0-9a-f]{64}", hash_session_token(raw))
    # Known vector: sha256("abc").
    assert hash_session_token("abc") == (
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )


@pytest.mark.parametrize("bad", ["", None])
def test_hash_rejects_empty(bad):
    with pytest.raises(ValueError):
        hash_session_token(bad)


def test_session_row_for_insert_drops_raw_token():
    row = session_row_for_insert({"id": "s1", "token": "RAW", "user_id": "u"})
    assert "token" not in row
    assert row["token_hash"] == hash_session_token("RAW")
    assert row["id"] == "s1" and row["user_id"] == "u"


# ── (a) DB stores the hash, never the raw token ─────────────────────────────

def test_create_session_stores_hash_not_raw(fake_db):
    from api import auth
    raw = auth.create_session("u1", "t1", "a@b.c", "A", "spark")
    assert len(fake_db.rows) == 1
    stored = fake_db.rows[0]
    assert stored["token_hash"] == hash_session_token(raw)
    assert "token" not in stored  # raw column not even written
    # The raw value appears nowhere in what was sent to the DB.
    for _sql, params in fake_db.statements:
        assert raw not in params
        assert all(raw not in str(p) for p in params)


def test_db_layer_create_session_hashes(monkeypatch):
    import db
    captured = {}

    def _insert(table, data):
        captured["table"], captured["data"] = table, data
        return dict(data)

    monkeypatch.setattr(db, "insert", _insert)
    db.create_session({"id": "s2", "token": "RAW2", "tenant_id": "t"})
    assert captured["table"] == "sessions"
    assert "token" not in captured["data"]
    assert captured["data"]["token_hash"] == hash_session_token("RAW2")


# ── (b) login -> get_session works with the raw cookie value ────────────────

def test_login_then_get_session_with_raw_cookie(fake_db):
    from api import auth
    raw = auth.create_session("u1", "t1", "a@b.c", "Alice", "spark")
    sess = auth.get_session(raw)
    assert sess is not None
    assert sess["user_id"] == "u1" and sess["tenant_id"] == "t1"
    assert sess["email"] == "a@b.c" and sess["plan"] == "spark"
    # The stored credential is never handed back to callers.
    assert "token_hash" not in sess and "token" not in sess
    # The lookup was by hash.
    sql, params = fake_db.statements[-1]
    assert "WHERE token_hash = %s" in sql
    assert params == (hash_session_token(raw),)


def test_get_current_user_reads_cookie_and_header(fake_db):
    from api import auth
    raw = auth.create_session("u1", "t1", "a@b.c", "Alice")

    def _req(headers):
        from starlette.requests import Request
        return Request({"type": "http", "method": "GET", "path": "/",
                        "headers": [(k.encode(), v.encode()) for k, v in headers]})

    assert auth.get_current_user(_req([("cookie", f"session={raw}")]))["user_id"] == "u1"
    assert auth.get_current_user(_req([("x-session-token", raw)]))["user_id"] == "u1"
    assert auth.get_current_user(_req([("cookie", "session=nope")])) is None


def test_get_session_wrong_or_empty_token(fake_db):
    from api import auth
    auth.create_session("u1", "t1", "a@b.c", "Alice")
    assert auth.get_session("not-the-token") is None
    assert auth.get_session("") is None
    assert auth.get_session(None) is None


# ── (c) a raw token stored directly in the DB does NOT authenticate ─────────

def test_raw_token_value_in_db_does_not_authenticate(fake_db):
    from api import auth
    raw = "legacy-raw-token-value-0123456789abcdefghijklmnop"
    # A pre-W1 style row (raw in `token`) AND a row whose hash column holds
    # the raw value — neither may log anyone in.
    fake_db.rows.append({"id": "legacy", "token": raw, "token_hash": None,
                         "user_id": "victim", "tenant_id": "t", "data": "{}"})
    fake_db.rows.append({"id": "rawhash", "token": None, "token_hash": raw,
                         "user_id": "victim", "tenant_id": "t", "data": "{}"})
    assert auth.get_session(raw) is None
    # Presenting a stolen HASH as the cookie doesn't work either.
    good = auth.create_session("u1", "t1", "a@b.c", "Alice")
    assert auth.get_session(hash_session_token(good)) is None


def test_db_layer_get_session_by_token_hashes(monkeypatch, fake_db):
    import db
    fake_db.rows.append({"id": "s", "token": "RAW", "token_hash": None,
                         "user_id": "victim"})
    assert db.get_session_by_token("RAW") is None
    fake_db.rows.append({"id": "s3", "token": None,
                         "token_hash": hash_session_token("RAW3"), "user_id": "u3"})
    assert db.get_session_by_token("RAW3")["user_id"] == "u3"
    assert db.get_session_by_token("") is None


# ── (d) logout deletes by hash ──────────────────────────────────────────────

def _logout(raw_cookie: str | None):
    from fastapi import Response
    from starlette.requests import Request

    from api import auth
    headers = [(b"cookie", f"session={raw_cookie}".encode())] if raw_cookie else []
    req = Request({"type": "http", "method": "POST", "path": "/auth/logout",
                   "headers": headers})
    return asyncio.run(auth.logout(req, Response()))


def test_logout_deletes_by_hash(fake_db):
    from api import auth
    raw = auth.create_session("u1", "t1", "a@b.c", "Alice")
    other = auth.create_session("u2", "t1", "b@b.c", "Bob")
    resp = _logout(raw)
    assert json.loads(resp.body) == {"ok": True}
    deletes = [(s, p) for s, p in fake_db.statements if s.startswith("DELETE")]
    assert deletes == [("DELETE FROM sessions WHERE token_hash = %s",
                        (hash_session_token(raw),))]
    assert auth.get_session(raw) is None          # revoked
    assert auth.get_session(other)["user_id"] == "u2"  # others untouched
    # Cookie is cleared.
    set_cookies = [v.decode() for k, v in resp.raw_headers if k == b"set-cookie"]
    assert any(c.startswith("session=") for c in set_cookies)


def test_logout_without_cookie_is_noop(fake_db):
    resp = _logout(None)
    assert json.loads(resp.body) == {"ok": True}
    assert not any(s.startswith("DELETE") for s, _ in fake_db.statements)


# ── Schema / migration consistency ──────────────────────────────────────────

def _load_migration_085():
    path = _AGENT / "alembic" / "versions" / "085_hash_session_tokens.py"
    fake_alembic = types.ModuleType("alembic")
    fake_alembic.op = types.SimpleNamespace(execute=lambda s: None)
    spec = importlib.util.spec_from_file_location("_mig085", path)
    mod = importlib.util.module_from_spec(spec)
    saved = sys.modules.get("alembic")
    sys.modules["alembic"] = fake_alembic
    try:
        spec.loader.exec_module(mod)
    finally:
        if saved is not None:
            sys.modules["alembic"] = saved
        else:
            sys.modules.pop("alembic", None)
    return mod


def test_alembic_085_matches_boot_ddl():
    mig = _load_migration_085()
    assert mig.revision == "085" and mig.down_revision == "084"
    assert tuple(mig._UPGRADE) == SESSION_TOKEN_HASH_DDL
    executed = []
    mig.op.execute = executed.append
    mig.upgrade()
    assert tuple(executed) == SESSION_TOKEN_HASH_DDL


def test_backfill_is_idempotent_and_hash_matches_python():
    update = SESSION_TOKEN_HASH_DDL[-1]
    # Only rows still holding a raw token are hashed, and the raw is nulled
    # in the same statement -> a second run touches nothing (no double hash).
    assert update.startswith("UPDATE sessions SET token_hash = ")
    assert "token = NULL" in update
    assert update.rstrip().endswith("WHERE token IS NOT NULL")
    # The SQL hash expression is sha256 over UTF-8 bytes, hex-encoded —
    # the same thing hash_session_token() computes.
    assert session_tokens.SQL_HASH_EXPR in update
    assert session_tokens.SQL_HASH_EXPR == (
        "encode(sha256(convert_to(token, 'UTF8')), 'hex')"
    )
    assert all("IF NOT EXISTS" in s for s in SESSION_TOKEN_HASH_DDL[:2])


def test_boot_schema_runs_ddl_and_survives_errors(monkeypatch):
    import db
    ran = []

    class _Cur:
        def execute(self, sql, params=None):
            ran.append(sql)
            if sql.startswith("CREATE UNIQUE INDEX"):
                raise RuntimeError("boom")

    @contextmanager
    def _gc():
        yield _Cur()

    monkeypatch.setattr(db, "get_cursor", _gc)
    session_tokens.ensure_session_token_schema()  # must not raise
    assert tuple(ran) == SESSION_TOKEN_HASH_DDL


def test_init_schema_calls_session_token_boot_ddl():
    src = (_AGENT / "db.py").read_text()
    body = src[src.index("def init_schema():"):src.index("def _run_init_schema_locked():")]
    assert "ensure_session_token_schema()" in body


def test_no_raw_token_sql_left():
    """No code path may read/write/delete sessions by the raw token column."""
    pat = re.compile(r"sessions\b[^\n]*\bWHERE\s+token\s*=|INSERT INTO sessions \([^)]*\btoken\b[,)]"
                     r"|ON CONFLICT \(token\)")
    offenders = []
    for py in _AGENT.rglob("*.py"):
        rel = py.relative_to(_AGENT).as_posix()
        if rel.startswith(("tests/", "alembic/", ".venv", "admin/")) or "node_modules" in rel:
            continue
        txt = py.read_text(errors="ignore")
        if pat.search(txt):
            offenders.append(rel)
    assert offenders == []
