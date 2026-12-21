"""Web channel identity (2026-10-31 outage: "Squad doesn't work on the web").

The portal's "Talk to Squad" posts to /api/web/message, which hands off to the
/message loopback with phone="web:<users.id>". That key matched no users.phone /
id / wa_lid, so /message rejected EVERY web message as unknown_user (reply None)
and the portal waited forever — 0 assistant turns in web_events, ever.
"""
from __future__ import annotations

import asyncio
import os
import sys
from contextlib import contextmanager
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

USERS = [
    {"id": "user_5a44aa", "tenant_id": "tenant_a", "phone": "905300000001", "email": "o@a.io", "lang": "ar"},
    {"id": "user_portal_only", "tenant_id": "tenant_a", "phone": None, "email": "p@a.io"},
    {"id": "user_other", "tenant_id": "tenant_b", "phone": "905300000009", "email": "x@b.io"},
]


class _Cur:
    def __init__(self, log):
        self.log, self._rows = log, []

    def execute(self, sql, params=()):
        self.log.append((sql, params))
        col = None
        for c in ("phone", "id", "wa_lid"):
            if f"WHERE {c} = %s" in sql:
                col = c
        rows = [u for u in USERS if col and u.get(col) == params[0]]
        if "tenant_id = %s" in sql:
            rows = [u for u in rows if u["tenant_id"] == params[1]]
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


@pytest.fixture
def fake_db():
    import db
    log = []

    @contextmanager
    def _cursor(*a, **k):
        yield _Cur(log)

    with patch.object(db, "get_cursor", _cursor), \
         patch.object(db, "lookup_identity", lambda n: None):
        from identity import resolver
        resolver._cache.clear()
        yield log
        resolver._cache.clear()


def test_web_key_resolves_by_user_id(fake_db):
    import user_lookup
    u = user_lookup.get_user_by_phone("web:user_portal_only")
    assert u and u["id"] == "user_portal_only"
    # looked up by id only — never as a phone
    assert all("WHERE id = %s" in s for s, _ in fake_db)


def test_web_key_is_tenant_scoped(fake_db):
    import user_lookup
    assert user_lookup.get_user_by_phone("web:user_other", "tenant_a") is None
    assert user_lookup.get_user_by_phone("web:user_other", "tenant_b")["id"] == "user_other"


def test_bare_or_unknown_web_key_is_unknown(fake_db):
    import user_lookup
    assert user_lookup.get_user_by_phone("web:") is None
    assert user_lookup.get_user_by_phone("web:nobody") is None


def test_is_known_user_accepts_web_key(fake_db):
    from identity.resolver import get_user, get_user_lang, get_user_tenant_id, is_known_user
    assert is_known_user("web:user_5a44aa")
    assert get_user("web:user_5a44aa")["id"] == "user_5a44aa"
    assert get_user_tenant_id("web:user_5a44aa") == "tenant_a"
    assert get_user_lang("web:user_5a44aa") == "ar"
    assert not is_known_user("web:nobody")


def test_web_key_never_collapses_into_whatsapp_phone(fake_db):
    # The user HAS a WhatsApp phone; the web conversation must stay its own
    # session/thread key (replies go to web_events, not WhatsApp).
    from identity.resolver import canonical_phone
    assert canonical_phone("web:user_5a44aa") == "web:user_5a44aa"


def test_plain_phone_lookup_unchanged(fake_db):
    import user_lookup
    assert user_lookup.get_user_by_phone("905300000001")["id"] == "user_5a44aa"


# ── /api/web/message ───────────────────────────────────────────────────


class _Resp:
    status_code = 200

    def json(self):
        return {"reply": None}


def _run_web_message(monkeypatch, known: bool):
    from api import web_intake as wi
    posted, recorded = [], []
    monkeypatch.setattr(wi, "_web_user_known", lambda conv: known)
    monkeypatch.setattr(wi, "record_web_msg", lambda *a, **k: recorded.append(a))

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            posted.append(json)
            return _Resp()

    monkeypatch.setattr(wi.httpx, "AsyncClient", _Client)
    body = wi.WebMessageIn(text="hello squad")
    user = {"user_id": "user_5a44aa", "tenant_id": "tenant_a"}
    res = asyncio.run(wi.web_message(body, None, user))
    return res, posted, recorded




