"""inbox/store.PgStore against a real Postgres (alembic 099 applied).

Integration: needs DATABASE_URL (CI integration job runs `alembic upgrade
head` first). Proves the SQL behind the in-memory twin: UNIQUE dedupe,
atomic claim, stale takeover, replay selection, expiry, prune.
"""
from __future__ import annotations

import os
import uuid

import pytest

pytestmark = pytest.mark.integration


@pytest.fixture
def pg():
    if not os.getenv("DATABASE_URL"):
        pytest.skip("DATABASE_URL not set")
    import db
    with db.get_cursor() as cur:
        cur.execute("SELECT to_regclass('inbound_events') AS t")
        if not (cur.fetchone() or {}).get("t"):
            pytest.skip("inbound_events missing (alembic 099 not applied)")
    from inbox.store import PgStore
    tag = uuid.uuid4().hex[:8]
    yield PgStore(), tag, db
    with db.get_cursor() as cur:
        cur.execute("DELETE FROM inbound_events WHERE dedupe_key LIKE %s", (f"%{tag}%",))


def _age(db, rid, col, secs):
    with db.get_cursor() as cur:
        cur.execute(f"UPDATE inbound_events SET {col} = now() - make_interval(secs => %s) "
                    "WHERE id = %s", (secs, rid))


def test_pg_dedupe_claim_replay_expire(pg):
    s, tag, db = pg
    rid = s.insert("slack", "event", f"evt:{tag}:1", "T", f"chat{tag}", "sqenc:v1:x", "received")
    assert rid and s.insert("slack", "event", f"evt:{tag}:1", "T", "c", None, "received") is None
    mine = lambda rows: [r["id"] for r in rows if r["id"] == rid]  # noqa: E731
    assert mine(s.pending(30, 180, 1800, 3, 500)) == []           # live grace
    _age(db, rid, "received_at", 60)
    assert mine(s.pending(30, 180, 1800, 3, 500)) == [rid]
    assert s.claim(rid, 180, 3) and not s.claim(rid, 180, 3)      # exactly one owner
    assert mine(s.pending(30, 180, 1800, 3, 500)) == []
    _age(db, rid, "claimed_at", 200)                               # owner died
    assert mine(s.pending(30, 180, 1800, 3, 500)) == [rid]
    rid2 = s.insert("slack", "event", f"evt:{tag}:2", "T", f"chat{tag}", "sqenc:v1:y", "received")
    assert [r["id"] for r in s.older_in_chat(f"chat{tag}", rid2, 180, 1800, 3)] == [rid]
    assert s.done(rid) and not s.done(rid)
    _age(db, rid2, "received_at", 4000)
    assert s.expire(1800, 180, 3) >= 1
    assert s.lookup("slack", f"evt:{tag}:2", 180)["status"] == "failed"


def test_pg_whatsapp_takeover_and_release(pg):
    s, tag, db = pg
    w = s.insert("whatsapp", "message", f"wamid.{tag}", "", "c", None, "processing")
    row = s.lookup("whatsapp", f"wamid.{tag}", 180)
    assert row["status"] == "processing" and row["stale"] is False
    s.release(w)
    assert s.lookup("whatsapp", f"wamid.{tag}", 180)["status"] == "received"
    assert s.claim(w, 180, 4)
    _age(db, w, "claimed_at", 200)
    assert s.lookup("whatsapp", f"wamid.{tag}", 180)["stale"] is True
