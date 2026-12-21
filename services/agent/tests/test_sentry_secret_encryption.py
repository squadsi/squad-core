"""L3: Sentry credentials encrypted at rest (security/secret_box.py)."""
from __future__ import annotations

import contextlib
import json
import pathlib

import pytest

pytestmark = pytest.mark.unit

TOKEN = "sntrys_live_token_value_0123456789"


@pytest.fixture()
def keys(monkeypatch):
    monkeypatch.delenv("SQ_INTEGRATION_SECRET_KEY", raising=False)
    monkeypatch.delenv("SESSION_SECRET", raising=False)
    monkeypatch.setenv("ADMIN_JWT_SECRET", "jwt-secret-for-test")


class FakeDB:
    def __init__(self):
        self.rows: dict[tuple[str, str], dict] = {}

    @contextlib.contextmanager
    def cursor(self, *a, **k):
        yield _Cur(self)


class _Cur:
    def __init__(self, db):
        self.db, self._res, self.rowcount = db, [], 0

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        if s.startswith("INSERT INTO integrations"):
            platform, ext, pid, secret, extra, _ts = params
            self.db.rows[(platform, ext)] = {"platform": platform, "external_key": ext, "project_id": pid,
                                            "secret": secret, "extra": extra.adapted, "connected_at": ""}
        elif s.startswith("SELECT * FROM integrations"):
            self._res = [dict(r) for r in self.db.rows.values()]
        elif s.startswith("SELECT project_id, secret FROM integrations WHERE platform=%s AND external_key=%s"):
            r = self.db.rows.get(params)
            self._res = [dict(r)] if r else []
        elif s.startswith("SELECT platform, external_key, secret, extra FROM integrations WHERE platform = ANY"):
            self._res = [dict(r) for r in self.db.rows.values() if r["platform"] in params[0]]
        elif s.startswith("SELECT external_key, project_id, secret, extra FROM integrations WHERE platform = 'sentry'"):
            self._res = [dict(r) for r in self.db.rows.values() if r["platform"] == "sentry"]
        elif s.startswith("UPDATE integrations SET secret=%s, extra=%s"):
            secret, extra, platform, ext, old = params
            r = self.db.rows.get((platform, ext))
            self.rowcount = 0
            if r and r["secret"] == old:
                r["secret"], r["extra"] = secret, extra.adapted
                self.rowcount = 1
        else:
            raise AssertionError(s[:90])

    def fetchone(self):
        return self._res[0] if self._res else None

    def fetchall(self):
        return self._res


@pytest.fixture()
def fdb(monkeypatch, keys):
    import db
    import webhooks.integrations as wi
    f = FakeDB()
    # other suites may swap sys.modules["db"]; patch every live reference
    monkeypatch.setattr(db, "get_cursor", f.cursor)
    monkeypatch.setattr(wi.db, "get_cursor", f.cursor)
    return f


def test_roundtrip_and_idempotent(keys):
    from security import secret_box as sb
    c = sb.encrypt(TOKEN)
    assert c.startswith("sqenc:v1:") and TOKEN not in c
    assert sb.encrypt(c) == c
    assert sb.decrypt(c) == TOKEN
    assert sb.decrypt("legacy-plaintext") == "legacy-plaintext"
    assert sb.decrypt("") == "" and sb.encrypt("") == ""


def test_wrong_or_missing_key_never_raises_or_echoes(keys, monkeypatch, capsys):
    from security import secret_box as sb
    c = sb.encrypt(TOKEN)
    monkeypatch.setenv("ADMIN_JWT_SECRET", "rotated")
    assert sb.decrypt(c) == ""
    monkeypatch.delenv("ADMIN_JWT_SECRET")
    assert sb.decrypt(c) == ""
    with pytest.raises(sb.SecretBoxUnavailable):
        sb.encrypt(TOKEN)
    out = capsys.readouterr()
    assert TOKEN not in out.out + out.err


def test_adding_dedicated_key_keeps_old_rows_readable(keys, monkeypatch):
    from security import secret_box as sb
    old = sb.encrypt(TOKEN)
    monkeypatch.setenv("SQ_INTEGRATION_SECRET_KEY", "dedicated")
    new = sb.encrypt(TOKEN)
    assert sb.decrypt(old) == TOKEN and sb.decrypt(new) == TOKEN


def test_sentry_rows_stored_encrypted_read_plain(fdb):
    from webhooks.integrations import get_all, resolve_project, set_integration
    set_integration("sentry", "sentry:o:p", "p1", TOKEN, {"org": "o", "auth_token": TOKEN})
    set_integration("jira", "J", "p1", "jira-secret", {"x": 1})
    raw = fdb.rows[("sentry", "sentry:o:p")]
    assert raw["secret"].startswith("sqenc:v1:") and raw["extra"]["auth_token"].startswith("sqenc:v1:")
    assert TOKEN not in json.dumps(raw)
    assert fdb.rows[("jira", "J")]["secret"] == "jira-secret"  # other platforms untouched
    allr = get_all()
    assert allr["sentry"]["sentry:o:p"]["secret"] == TOKEN
    assert allr["sentry"]["sentry:o:p"]["auth_token"] == TOKEN
    assert resolve_project("sentry", "sentry:o:p") == ("p1", TOKEN)


def test_migration_is_idempotent(fdb):
    from psycopg2.extras import Json

    from webhooks.integrations import migrate_plaintext_secrets
    fdb.rows[("sentry", "a")] = {"platform": "sentry", "external_key": "a", "project_id": "p", "secret": TOKEN,
                                 "extra": {"auth_token": TOKEN}, "connected_at": ""}
    fdb.rows[("aws", "b")] = {"platform": "aws", "external_key": "b", "project_id": "p",
                              "secret": "arn:aws:iam::1:role/x", "extra": {}, "connected_at": ""}
    assert Json  # imported for parity with production adapter
    first = migrate_plaintext_secrets()
    assert first["encrypted"] == 1 and first["scanned"] == 1
    assert fdb.rows[("sentry", "a")]["secret"].startswith("sqenc:v1:")
    assert fdb.rows[("aws", "b")]["secret"] == "arn:aws:iam::1:role/x"
    second = migrate_plaintext_secrets()
    assert second["encrypted"] == 0


def test_migration_without_key_skips(fdb, monkeypatch):
    from webhooks.integrations import migrate_plaintext_secrets
    monkeypatch.delenv("ADMIN_JWT_SECRET")
    fdb.rows[("sentry", "a")] = {"platform": "sentry", "external_key": "a", "project_id": "p", "secret": TOKEN,
                                 "extra": {}, "connected_at": ""}
    assert migrate_plaintext_secrets()["skipped_no_key"] == 1
    assert fdb.rows[("sentry", "a")]["secret"] == TOKEN


def test_poller_reads_decrypted_token(fdb):
    import v2.live_logs.sentry as s
    from webhooks.integrations import set_integration
    set_integration("sentry", "sentry:o:p", "p1", TOKEN, {"org": "o", "project": "p", "tenant_id": "t"})
    s._MIGRATED = False
    entries = s.load_sentry_entries()
    assert entries and entries[0]["token"] == TOKEN


def test_register_webhook_does_not_echo_secret():
    src = (pathlib.Path(__file__).resolve().parents[1] / "webhooks" / "connector.py").read_text()
    body = src.split("async def sentry_register_webhook", 1)[1].split("async def ", 1)[0]
    assert '"secret": secret}' not in body
