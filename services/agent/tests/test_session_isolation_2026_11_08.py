"""Session isolation (deploy 3, Alex 2026-11-08 14:00) — synthetic fixtures only.

Reproduces S-9ZMQFN / session 60103c05:
  * 13:17:39 request posted in channel C0CA (root R); session S anchored there;
  * 13:29:57 a DIFFERENT request typed top-level in the DM D0B2 → legacy routing
    returned S (per-person lookup) and main overwrote S.chat_id with the DM;
  * 13:32:14 the final card resolved no thread (anchor chat != session chat) →
    posted top-level in the DM.
and the reviewer notice that went to an email over WhatsApp, counted sent=1, to
the requester herself.
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import db  # noqa: E402
from addons.slack import approver as slack_api
from v2 import request_anchor as ra  # noqa: E402
from v2 import session_isolation as iso  # noqa: E402

CH, DM, R = "C0CAFIXTURE1", "D0B2FIXTURE1", "1794143859.298489"
T_DM = "1794144597.112361"          # the 13:29:57 top-level DM message
USER, TEN = "user_fixture_owner", "tenant_fixture"
_T0 = dt.datetime(2026, 11, 8, 13, 17, 40, tzinfo=dt.timezone.utc)


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    for f in (iso.ROUTING_FLAG, iso.WRITE_ONCE_FLAG, ra.GUARD_FLAG):
        monkeypatch.delenv(f, raising=False)
    tok = ra._inbound.set(None)
    stok = ra._session_ctx.set("")
    yield
    ra._inbound.reset(tok)
    ra._session_ctx.reset(stok)


def _sess(sid, chat, root, state="spec_executing_parallel", minutes=0, chan="slack"):
    return {"id": sid, "phone": USER, "owner_phone": USER, "contributors": [USER], "tenant_id": TEN,
            "channel": chan, "chat_id": chat, "thread_ts": root, "state": state,
            "created_at": _T0 + dt.timedelta(minutes=minutes), "updated_at": _T0,
            "data": {"anchor": {"channel": chan, "chat_id": chat, "msg_id": root, "root": root}}}


_TERM = ("completed", "expired", "failed", "cancelled", "closed")


class _Cur:
    """Evaluates the active-session / create probes over Python rows."""

    def __init__(self, rows, log):
        self.rows, self.log, self._out = rows, log, []

    def execute(self, sql, params=()):
        self.log.append((sql, tuple(params)))
        p = list(params)
        if sql.lstrip().startswith("INSERT INTO v2_sessions"):
            cols = sql.split("(", 1)[1].split(")", 1)[0].replace(" ", "").split(",")
            row = dict(zip(cols, p))
            if hasattr(row.get("data"), "adapted"):
                row["data"] = row["data"].adapted
            row["created_at"] = _T0 + dt.timedelta(hours=1)
            self.rows.append(row)
            self._out = [row]
            return
        if "SELECT channel, chat_id FROM v2_sessions WHERE id" in sql:
            self._out = [r for r in self.rows if r["id"] == p[0]]
            return
        active = [r for r in self.rows if r["state"] not in _TERM and r["tenant_id"] == p[0]
                  and USER in (r["phone"], r.get("owner_phone"))]
        if "initiative_id' = %s" in sql:
            active = [r for r in active if r["channel"] == "slack" and (
                r.get("thread_ts") == p[-2] or (r.get("data") or {}).get("initiative_id") == p[-1])]
        elif "thread_ts = %s" in sql:
            active = [r for r in active if r["channel"] == "slack" and r.get("thread_ts") == p[-1]]
        self._out = sorted(active, key=lambda r: r["created_at"], reverse=True)[:1]

    def fetchone(self):
        return self._out[0] if self._out else None

    def fetchall(self):
        return list(self._out)


@pytest.fixture
def fakedb(monkeypatch):
    rows, log = [], []

    @contextlib.contextmanager
    def _gc(*a, **k):
        yield _Cur(rows, log)
    monkeypatch.setattr(db, "get_cursor", _gc)
    return rows, log


# ── 3. thread guard ──
def _diverged():
    s = _sess("60103c05", DM, R)
    s["data"]["anchor"]["chat_id"] = CH          # session.chat moved to the DM, anchor in channel
    return s




# ── 4. reviewer notice ────────────────────────────────────────────────────
def _prn_env(monkeypatch, targets, requester_ids, deliver_raises=None):
    import identity.resolver as res
    import identity.reviewer_assignment as rass
    from v2.orchestration import pr_review_notify as prn
    from v2.orchestration import reviewer_route as rr
    monkeypatch.setattr(rass, "get_pr_notification_targets", lambda *a, **k: targets)
    monkeypatch.setattr(res, "get_user", lambda ph: {"id": USER, "role": "owner", "name": "N",
                                                     "email": "owner@fixture.test"})
    monkeypatch.setattr(rr, "requester_identities", lambda *a, **k: set(requester_ids))
    monkeypatch.setattr(rr, "linked_identities", lambda keys, t: {rr._norm(k) for k in keys if k})
    from identity.approvers import Approver

    def _resolve(key, tenant):
        if "@" in key:
            return Approver(user_id="", role="", email=key, name="r", phone="", primary_channel="email",
                            tenant_id=tenant)
        return Approver(user_id=key, role="reviewer", email="", name="r", phone="", primary_channel="slack",
                        tenant_id=tenant)
    monkeypatch.setattr(rr, "_resolve", _resolve)
    import v2.approver_delivery as ad
    monkeypatch.setattr(slack_api, "_mapped_slack_ids", lambda *a, **k: [])
    calls = []

    async def _deliver(a, text="", **k):
        calls.append(a)
        if deliver_raises:
            raise deliver_raises
        return ad.Delivery(user_id=a.user_id, name=a.name, channel="slack", target="U1")
    monkeypatch.setattr(ad, "deliver", _deliver)

    async def _wa(*a, **k):
        raise AssertionError("legacy wa_send must not be used")
    kw = dict(spec_id="spec_f", ms_rows=[{"pr_url": "https://x/1", "project_id": "p"}], projects={},
              get_spec=lambda s: {"tenant_id": TEN, "workspace_id": "w", "phone": USER}, wa_send=_wa)
    return prn, kw, calls
