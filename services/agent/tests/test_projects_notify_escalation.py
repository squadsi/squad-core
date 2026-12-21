"""test_projects_notify_escalation — C/I delivery gating (shadow sends nothing
to customers) and the 24h escalation job on the durable queue (R8.4, R8.6)."""
from __future__ import annotations

import asyncio

import pytest

from initiatives import escalation, notify, store

T = "tenant_aca"


@pytest.fixture
def env(monkeypatch):
    m = {"v": "shadow"}
    import flags.service as fs
    monkeypatch.setattr(fs, "get", lambda key, tenant_id=None, user_id=None, default=None, **k:
                        m["v"] if key == "projects_mode" and tenant_id == T else default)
    monkeypatch.delenv("SQ_PROJECTS_OPTIN_USERS", raising=False)
    sent = []

    async def fake_deliver(approver, *, request=None, text="", reminder=False):
        sent.append((approver.user_id, text))
        return type("D", (), {"channel": "whatsapp"})()

    from v2 import approver_delivery
    monkeypatch.setattr(approver_delivery, "deliver", fake_deliver)
    return {"mode": m, "sent": sent}


U = {"id": "u1", "role": "owner", "lang": "ar", "name": "Alex", "email": "n@x", "phone": ""}
TS = {"id": "u3", "role": "tech_support", "lang": "en", "name": "Ali"}


def test_shadow_sends_to_opted_internal_user_in_their_language(env, monkeypatch):
    monkeypatch.setenv("SQ_PROJECTS_OPTIN_USERS", "u1")
    res = asyncio.run(notify.send(T, U, "hi", "مرحبا", kind="inform", tech_suffix="#7"))
    assert res["sent"] and env["sent"] == [("u1", "مرحبا\n#7")]


def test_on_plain_audience_gets_no_technical_suffix(env):
    env["mode"]["v"] = "on"
    asyncio.run(notify.send(T, TS, "Project approved", "x", kind="inform",
                            tech_suffix="decision #9"))
    assert env["sent"] == [("u3", "Project approved")]


def test_delivery_failure_never_raises(env, monkeypatch):
    env["mode"]["v"] = "on"

    async def boom(*a, **k):
        raise RuntimeError("all channels failed")

    from v2 import approver_delivery
    monkeypatch.setattr(approver_delivery, "deliver", boom)
    res = asyncio.run(notify.send(T, U, "a", "b", kind="inform"))
    assert not res["sent"] and "all channels failed" in res["error"]
    assert asyncio.run(notify.send(T, None, "a", "b", kind="inform"))["error"] == "no_recipient"


def test_schedule_enqueues_delayed_idempotent_job(monkeypatch):
    calls = []
    from job_queue import durable as dq
    monkeypatch.setattr(dq, "enqueue", lambda jt, payload, **kw: calls.append((jt, payload, kw))
                        or {"id": "aj_1"})
    monkeypatch.setenv("SQ_PROJECTS_ESCALATE_HOURS", "24")
    job = escalation.schedule(tenant_id=T, initiative_id="ini_1", decision_id=7,
                              asked_user="u1", step=0)
    jt, payload, kw = calls[0]
    assert job == {"id": "aj_1"} and jt == "initiative.escalate"
    assert kw["idempotency_key"] == "initiative.escalate:7:0" and kw["delay_s"] == 86400
    assert payload["asked_user"] == "u1" and kw["tenant_id"] == T
    assert escalation.schedule(tenant_id=T, initiative_id="i", decision_id=7, asked_user="u",
                               step=escalation.max_steps()) is None


def test_schedule_never_raises(monkeypatch):
    from job_queue import durable as dq

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(dq, "enqueue", boom)
    assert escalation.schedule(tenant_id=T, initiative_id="i", decision_id=1,
                               asked_user="u") is None


def test_handler_registered_on_durable_queue():
    from job_queue import durable_handlers  # noqa: F401
    from job_queue.durable_runner import handlers
    assert "initiative.escalate" in handlers()


class _Dec:
    def __init__(self, status="proposed", snap=None):
        self.row = {"id": 7, "status": status, "level": "initiative", "initiative_id": "ini_1",
                    "decision_type": "charter_approval", "title": "Project sheet v1",
                    "raci_snapshot": snap or {"A": "u1"}}


def _wire(monkeypatch, dec, target=("u_owner", "workspace_owner")):
    patches = []
    monkeypatch.setattr(store, "get_decision", lambda t, did: dec.row)
    monkeypatch.setattr(store, "escalation_target", lambda *a, **k: target)
    monkeypatch.setattr(store, "get", lambda t, iid: {"id": iid, "name": "Payments"})
    monkeypatch.setattr(store, "get_user", lambda uid, t: {"id": uid, "role": "owner",
                                                           "name": uid})
    monkeypatch.setattr(store, "update_snapshot",
                        lambda t, did, patch: (patches.append(patch),
                                               dec.row["raci_snapshot"].update(patch)))
    nxt = []
    monkeypatch.setattr(escalation, "schedule", lambda **kw: nxt.append(kw))
    return patches, nxt


def test_escalation_without_anyone_above_is_logged(env, monkeypatch):
    dec = _Dec()
    patches, nxt = _wire(monkeypatch, dec, target=(None, "none"))
    res = asyncio.run(escalation.escalate({"tenant_id": T, "decision_id": 7,
                                           "asked_user": "u1"}))
    assert res["outcome"] == "no_target" and nxt == []
    assert dec.row["raci_snapshot"]["escalations"][0]["source"] == "none"


def test_on_mode_escalation_messages_both(env, monkeypatch):
    env["mode"]["v"] = "on"
    _wire(monkeypatch, _Dec())
    asyncio.run(escalation.escalate({"tenant_id": T, "decision_id": 7, "asked_user": "u1"}))
    assert [u for u, _ in env["sent"]] == ["u_owner", "u1"]
    assert "24h" in env["sent"][0][1]
