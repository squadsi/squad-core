"""Owner rule 2026-11-08 15:01 (forensic-reuse-closedplan): a message continues a request ONLY
when typed inside its thread. Replays the 14:43 Example case (#1749 / S-ERR43N / #1750) with
synthetic fixtures."""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import inspect
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import db  # noqa: E402
from v2 import request_anchor as ra  # noqa: E402
from v2 import request_scope as rs  # noqa: E402
from v2 import session_isolation as iso  # noqa: E402

DM, ROOT, OTHER = "D0AQFIXTURE", "1794148982.095319", "1794149500.000100"
U, T = "user_fixture_em", "tenant_fixture_em"
ORIG = "ai-draft must map the AI answer onto shortDescription, courseInfo, courseGoals, courseTargets"
REPLY = "no, this task is in the Super Agent"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for f in (rs.INFLIGHT_FLAG, rs.ANCHOR_FLAG, rs.SUPERSEDE_FLAG, rs.SUGGEST_FLAG, iso.ROUTING_FLAG,
              iso.LEGACY_ROUTING_FLAG):
        monkeypatch.delenv(f, raising=False)
    tok = ra._inbound.set(None)
    yield
    ra._inbound.reset(tok)


def _intake(**data):
    now = dt.datetime.now(dt.timezone.utc)
    d = {"anchor": {"channel": "slack", "chat_id": DM, "root": ROOT, "msg_id": ROOT}}
    d.update(data)
    return {"id": "1352a70c", "phone": U, "tenant_id": T, "channel": "slack", "chat_id": DM,
            "thread_ts": ROOT, "state": "intake", "created_at": now, "updated_at": now, "data": d,
            "messages": [{"role": "user", "text": ORIG, "ts": now.isoformat()}]}


@pytest.fixture
def store(monkeypatch):
    rows = {}

    def _get(sid):
        return rows.get(sid)

    def _upd(sid, **kw):
        r = rows.setdefault(sid, {"id": sid, "data": {}})
        for k, v in kw.items():
            if k == "data":
                r.setdefault("data", {}).update(v)
            else:
                r[k] = v
        return r
    monkeypatch.setattr(db, "get_v2_session_by_id", _get)
    monkeypatch.setattr(db, "update_v2_session", _upd)
    return rows


# ── supersede check before the plan card ──────────────────────────────────
def _env(monkeypatch, store, s, questions=0):
    store[s["id"]] = s
    cancelled, enq = [], []
    monkeypatch.setattr(rs, "open_questions_in_thread", lambda x: questions)
    monkeypatch.setattr(rs, "cancel_open_specs", lambda sid, why: cancelled.append(why) or 1)
    import job_queue.enqueue as je

    async def _enq(sid, text, tenant):
        enq.append(text)
    monkeypatch.setattr(je, "enqueue_spec_gen", _enq)
    return cancelled, enq


# ── top-level message while #1750 awaits clarification ───────────────────
class _Cur:
    def __init__(self, rows, log):
        self.rows, self.log, self.out = rows, log, []

    def execute(self, sql, params=()):
        self.log.append(sql)
        p = list(params)
        rows = [r for r in self.rows if r["state"] == "awaiting_clarification"]
        if "data->'anchor'->>'root' = %s" in sql:
            rows = [r for r in rows if r["thread_ts"] == p[-1]]
        self.out = rows[:1]

    def fetchone(self):
        return self.out[0] if self.out else None
