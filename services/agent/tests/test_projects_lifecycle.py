"""test_projects_lifecycle — /project stop | terminate | archive | unarchive
(owner request 2026-10-26): stop = pause, terminate = final cancel with a
confirmation, archive = hidden + read-only (refused while executing),
unarchive, /projects archived, permissions, idempotency, list filtering and
the project's queued escalation / reminder jobs cancelled on archive /
terminate."""
from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sys
import types

import pytest

from commands.handlers import project as P
from commands.handlers import project_control as PC
from initiatives import control, store
from tests.test_projects_control import ALEX, DEV, FakeDB, T, _coro, _ini
from tests.test_projects_timeline import INI, cmd_env, flags  # noqa: F401 — fixtures

ARCHIVED = "2026-10-26T12:00:00+00:00"


def _db(monkeypatch, ini, extra=()):
    fdb = FakeDB(list(extra) + [("FOR UPDATE", [ini]), ("INSERT INTO decision_log", [{"id": 400}]),
                                ("IS NULL RETURNING id", [{"id": ini["id"]}]),
                                ("NOT NULL RETURNING id", [{"id": ini["id"]}])])
    monkeypatch.setattr(store, "_db", lambda: fdb)
    monkeypatch.setattr(store, "_json", lambda v: v)
    monkeypatch.setattr(store, "update_snapshot", lambda *a, **k: None)
    monkeypatch.setattr(store, "resolve_cell", lambda *a: {"A": "u_alex", "I": ["u_dev"]})
    return fdb


@pytest.fixture
def jobs(monkeypatch):
    from job_queue import durable as dq
    got = []
    monkeypatch.setattr(dq, "cancel_for_initiative", lambda t, i, reason, job_types=(): got.append(
        (t, i, reason)) or [{"id": "aj_esc", "job_type": "initiative.escalate"}])
    return got


# ── parsing: stop / terminate / archive / unarchive + Arabic ─────────────

def test_parse_lifecycle_verbs_en_and_ar():
    assert P.parse("stop ini_1 wrong stack") == ("pause", "ini_1 wrong stack")
    assert P.parse("terminate ini_1") == ("terminate", "ini_1")
    assert P.parse("cancel ini_1") == ("cancel", "ini_1")
    assert P.parse("archive ini_1") == ("archive", "ini_1")
    assert P.parse("unarchive ini_1") == ("unarchive", "ini_1")
    for w in ("وقف", "أوقف"):
        assert P.parse(f"{w} ini_1") == ("pause", "ini_1"), w
    for w in ("إنهاء", "انهي"):
        assert P.parse(f"{w} ini_1") == ("terminate", "ini_1"), w
    for w in ("أرشفة", "أرشف"):
        assert P.parse(f"{w} ini_1") == ("archive", "ini_1"), w
    for sub in ("stop", "terminate", "archive", "unarchive"):
        assert sub in P._SUBS
    for sub in ("pause", "terminate", "archive", "unarchive"):
        assert sub in P._HANDLERS


def test_help_menu_lists_lifecycle_commands_en_and_ar():
    for usage in (P.USAGE_EN, P.USAGE_AR):
        for cmd in ("/project stop", "/project terminate", "/project archive",
                    "/project unarchive", "/project list archived"):
            assert cmd in usage, cmd
    assert "إنهاء" in P.USAGE_AR and "أرشفة" in P.USAGE_AR and "وقف" in P.USAGE_AR


def test_actions_for_lifecycle():
    assert control.actions_for(_ini("executing")) == ["pause", "cancel"]       # no archive
    assert control.actions_for(_ini("inventory")) == ["pause", "cancel"]
    assert control.actions_for(_ini("paused")) == ["resume", "cancel", "archive"]
    assert control.actions_for(_ini("planning")) == ["pause", "cancel", "archive"]
    assert control.actions_for(_ini("done")) == ["archive"]
    assert control.actions_for(_ini("cancelled")) == ["archive"]
    assert control.actions_for({**_ini("cancelled"), "archived_at": ARCHIVED}) == ["unarchive"]
    assert control.hidden({**_ini("paused"), "archived_at": ARCHIVED})
    assert control.hidden(_ini("cancelled")) and control.hidden(_ini("archived"))  # legacy
    assert not control.hidden(_ini("paused"))


# ── terminate (= cancel): final, confirmed, idempotent, jobs cancelled ───

def test_terminate_marks_cancelled_cancels_jobs_and_notifies_a_and_i(monkeypatch, jobs):
    fdb = _db(monkeypatch, _ini("paused"))
    monkeypatch.setattr(control, "stop_in_flight", lambda t, i, reason: [])
    from initiatives import inventory
    monkeypatch.setattr(inventory, "cancel_for", lambda t, i, reason="": None)
    from initiatives import notify
    sent = []
    monkeypatch.setattr(notify, "send", lambda t, u, en, ar, **k: _coro(sent.append(
        ((u or {}).get("id"), k.get("kind"), en)) or {"ok": True}))
    monkeypatch.setattr(notify, "record", lambda r: r)
    monkeypatch.setattr(store, "get_user", lambda uid, t: {"id": uid, "tenant_id": t})
    res = asyncio.run(control.cancel(tenant_id=T, initiative_id="ini_1", actor=ALEX,
                                     reason="wrong stack", verb="terminate"))
    assert fdb.sqls("SET status = 'cancelled'") and not fdb.sqls("SET status = 'archived'")
    assert fdb.sqls("SET status = 'superseded'")                  # open decisions withdrawn
    ins = [p for s, p in fdb.cur.sql if "INSERT INTO decision_log" in s][0]
    assert "project_cancel" in ins
    assert jobs == [(T, "ini_1", "project terminated (decision #400)")]
    assert res["jobs_cancelled"][0]["job_type"] == "initiative.escalate"
    # the actor (Alex = the A) is told by the reply; the I is notified
    assert [s[0] for s in sent] == ["u_dev"] and sent[0][1] == "project_cancelled"
    assert "terminated" in sent[0][2]


def test_terminate_is_idempotent_and_permissioned(monkeypatch, jobs):
    for st in ("cancelled", "archived"):          # 'archived' status = legacy cancelled
        fdb = _db(monkeypatch, _ini(st))
        res = asyncio.run(control.cancel(tenant_id=T, initiative_id="ini_1", actor=ALEX))
        assert res["already"] and not fdb.sqls("INSERT INTO decision_log") and not jobs
    _db(monkeypatch, _ini("done"))
    with pytest.raises(store.StoreError, match="not_cancellable:done"):
        asyncio.run(control.cancel(tenant_id=T, initiative_id="ini_1", actor=ALEX))
    _db(monkeypatch, _ini("executing"))
    monkeypatch.setattr(store, "resolve_cell", lambda *a: {"A": "u_alex"})
    with pytest.raises(store.StoreError, match="not_accountable"):
        asyncio.run(control.cancel(tenant_id=T, initiative_id="ini_1",
                                   actor={**DEV, "role": "senior_reviewer"}))
    _db(monkeypatch, {**_ini("paused"), "archived_at": ARCHIVED})
    with pytest.raises(store.StoreError, match="project_archived"):
        asyncio.run(control.cancel(tenant_id=T, initiative_id="ini_1", actor=ALEX))


def test_terminate_command_asks_to_confirm_first(monkeypatch):
    from commands.context import CommandContext
    ctx = CommandContext(tenant_id=T, user_id="u_alex", channel="whatsapp",
                         channel_user_id="+1", channel_chat_id="c")
    monkeypatch.setattr(store, "get", lambda t, i: _ini("executing"))
    monkeypatch.setattr(store, "resolve_cell", lambda *a: {"A": "u_alex"})
    monkeypatch.setattr(PC, "_ui_on", lambda t: False)
    calls = []
    monkeypatch.setattr(control, "cancel", lambda **kw: _coro(calls.append(kw) or {
        "decision_id": 9}))
    monkeypatch.setattr(P, "_sweep_cards", lambda *a: None)
    out = asyncio.run(PC.cancel_cmd(ctx, ALEX, "ini_1 wrong stack", "en"))
    assert not calls and "for good" in out.text
    assert "/project terminate The funnels confirm The funnels wrong stack" in out.text
    # 2026-10-26: "confirm" alone never ends it — the project's name must follow
    out = asyncio.run(PC.cancel_cmd(ctx, ALEX, "ini_1 confirm wrong stack", "en"))
    assert not calls and "for good" in out.text
    out = asyncio.run(PC.cancel_cmd(ctx, ALEX, "ini_1 confirm the Funnels wrong stack", "en"))
    assert calls and calls[0]["reason"] == "wrong stack" and calls[0]["verb"] == "terminate"
    assert "terminated" in out.text and "can't be" in out.text
    # with decision cards on: a confirmation card (Yes, terminate / Keep), nothing ended yet
    calls.clear()
    monkeypatch.setattr(PC, "_ui_on", lambda t: True)
    from chat import ui
    monkeypatch.setattr(ui, "make", lambda origin, kind, text, btns, data: {
        "kind": kind, "text": text, "keys": [b.key for b in btns], "data": data})
    monkeypatch.setattr(ui, "plain_text", lambda card, numbered=False: card["text"])
    out = asyncio.run(PC.cancel_cmd(ctx, ALEX, "ini_1 wrong stack", "en"))
    card = out.payload["ui"]
    assert not calls and card["keys"] == ["cancel_yes", "keep"]
    assert card["data"] == {"iid": "ini_1", "reason": "wrong stack"}
    # someone who may not control it gets no card
    monkeypatch.setattr(store, "resolve_cell", lambda *a: {"A": "u_other"})
    with pytest.raises(store.StoreError, match="not_accountable"):
        asyncio.run(PC.cancel_cmd(ctx, {**DEV, "role": "senior_reviewer"}, "ini_1", "en"))


def test_confirm_button_runs_terminate_with_reason(monkeypatch):
    from chat import ui
    from chat.ui import Origin
    seen = []

    async def fake_cmd(ctx, text):
        seen.append(text)
        return types.SimpleNamespace(text="ok", payload={})
    monkeypatch.setattr(P, "cmd_project", fake_cmd)
    monkeypatch.setattr(store, "get", lambda t, i: _ini("paused"))
    here = Origin(T, "u_alex", "slack", "u_alex", "c", "en")
    asyncio.run(ui._control_click(here, ALEX, {"iid": "ini_1", "reason": "wrong stack"},
                                  "cancel_yes"))
    asyncio.run(ui._control_click(here, ALEX, {"iid": "ini_1"}, "archive_yes"))
    asyncio.run(ui._control_click(here, ALEX, {"iid": "ini_1"}, "unarchive"))
    asyncio.run(ui._control_click(here, ALEX, {"iid": "ini_1"}, "pause"))
    assert seen == ["terminate ini_1 confirm wrong stack", "archive ini_1", "unarchive ini_1",
                    "pause ini_1"]


# ── archive / unarchive ──────────────────────────────────────────────────

def test_archive_records_decision_and_cancels_escalation_jobs(monkeypatch, jobs):
    fdb = _db(monkeypatch, _ini("paused"))
    monkeypatch.setattr(control, "_in_flight", lambda t, i: 0)
    res = asyncio.run(control.archive(tenant_id=T, initiative_id="ini_1", actor=ALEX,
                                      reason="old"))
    assert res["decision_id"] == 400 and res["status"] == "paused"
    up = fdb.sqls("SET archived_at = now()")
    assert up and "status" not in up[0].split("WHERE")[0].replace("updated_at", "")
    ins = [p for s, p in fdb.cur.sql if "INSERT INTO decision_log" in s][0]
    assert "project_archive" in ins
    assert jobs and jobs[0][:2] == (T, "ini_1")


def test_archive_refused_while_executing(monkeypatch, jobs):
    for st in ("executing", "inventory"):
        fdb = _db(monkeypatch, _ini(st))
        with pytest.raises(store.StoreError, match="archive_executing"):
            asyncio.run(control.archive(tenant_id=T, initiative_id="ini_1", actor=ALEX))
        assert not fdb.sqls("archived_at = now()") and not jobs
    _db(monkeypatch, _ini("planning"))
    monkeypatch.setattr(control, "_in_flight", lambda t, i: 2)    # steps still running
    with pytest.raises(store.StoreError, match="archive_executing"):
        asyncio.run(control.archive(tenant_id=T, initiative_id="ini_1", actor=ALEX))
    msg = P._refusal("archive_executing:executing", "en")
    assert "/project stop" in msg and "/project terminate" in msg
    assert "/project stop" in P._refusal("archive_executing:executing", "ar")


def test_archive_idempotent_and_permissioned(monkeypatch, jobs):
    fdb = _db(monkeypatch, {**_ini("done"), "archived_at": ARCHIVED})
    res = asyncio.run(control.archive(tenant_id=T, initiative_id="ini_1", actor=ALEX))
    assert res["already"] and not fdb.sqls("INSERT INTO decision_log") and not jobs
    _db(monkeypatch, _ini("done"))
    monkeypatch.setattr(store, "resolve_cell", lambda *a: {"A": "u_alex"})
    with pytest.raises(store.StoreError, match="not_accountable"):
        asyncio.run(control.archive(tenant_id=T, initiative_id="ini_1",
                                    actor={**DEV, "role": "senior_reviewer"}))
    with pytest.raises(store.StoreError, match="not_accountable"):
        asyncio.run(control.unarchive(tenant_id=T, initiative_id="ini_1",
                                      actor={**DEV, "role": "senior_reviewer"}))
    # the A (not owner) may
    monkeypatch.setattr(store, "resolve_cell", lambda *a: {"A": "u_dev"})
    monkeypatch.setattr(control, "_in_flight", lambda t, i: 0)
    _db(monkeypatch, _ini("done"))
    monkeypatch.setattr(store, "resolve_cell", lambda *a: {"A": "u_dev"})
    res = asyncio.run(control.archive(tenant_id=T, initiative_id="ini_1",
                                      actor={**DEV, "role": "senior_reviewer"}))
    assert res["decision_id"] == 400


def test_unarchive_restores_and_requeues_the_plan(monkeypatch):
    fdb = _db(monkeypatch, {**_ini("planning"), "archived_at": ARCHIVED})
    from initiatives import gates, plan_store
    monkeypatch.setattr(plan_store, "pending", lambda t, i, types=(): None)
    plans = []
    monkeypatch.setattr(gates, "schedule_plan", lambda t, i, **kw: plans.append(kw) or {
        "id": "aj_plan"})
    res = asyncio.run(control.unarchive(tenant_id=T, initiative_id="ini_1", actor=ALEX))
    assert fdb.sqls("SET archived_at = NULL") and res["jobs"] == {"plan": "aj_plan"}
    assert plans[0]["key"] == "unarchive:400"
    ins = [p for s, p in fdb.cur.sql if "INSERT INTO decision_log" in s][0]
    assert "project_unarchive" in ins
    fdb = _db(monkeypatch, _ini("planning"))                      # not archived: no-op
    res = asyncio.run(control.unarchive(tenant_id=T, initiative_id="ini_1", actor=ALEX))
    assert res["already"] and not fdb.sqls("INSERT INTO decision_log")


def test_pause_and_resume_refused_on_archived(monkeypatch):
    _db(monkeypatch, {**_ini("planning"), "archived_at": ARCHIVED})
    with pytest.raises(store.StoreError, match="project_archived"):
        asyncio.run(control.pause(tenant_id=T, initiative_id="ini_1", actor=ALEX))
    monkeypatch.setattr(store, "get", lambda t, i: {**_ini("paused"), "archived_at": ARCHIVED})
    with pytest.raises(store.StoreError, match="project_archived"):
        asyncio.run(control.resume(tenant_id=T, initiative_id="ini_1", actor=ALEX))


# ── read-only + list filtering ───────────────────────────────────────────

def test_archived_project_is_read_only_for_commands(cmd_env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(store, "get", lambda t, i: {**INI, "status": "paused",
                                                    "archived_at": ARCHIVED})
    for cmd in ("approve ini_1", "go ini_1", "change ini_1 more", "pause ini_1",
                "terminate ini_1 confirm", "resume ini_1", "rename ini_1 X"):
        out = asyncio.run(P.cmd_project(_ctx(), cmd))
        assert "archived" in out.text and "/project unarchive ini_1" in out.text, cmd
    assert P._archived_refusal(_ctx(), "ini_1", "en")
    assert "unarchive" in P._ARCHIVED_OK and "status" in P._ARCHIVED_OK


def test_lists_hide_archived_and_projects_archived_lists_them(cmd_env, monkeypatch):  # noqa: F811
    fdb = FakeDB([("archived_at IS NOT NULL", [{"id": "ini_9", "name": "Old funnels",
                                                 "status": "cancelled",
                                                 "archived_at": ARCHIVED}])])
    monkeypatch.setattr(store, "_db", lambda: fdb)
    store.list_for_tenant(T)
    assert "archived_at IS NULL" in fdb.cur.sql[-1][0] and T in fdb.cur.sql[-1][1]
    rows = store.list_archived(T)
    assert "archived_at IS NOT NULL" in fdb.cur.sql[-1][0] and rows[0]["id"] == "ini_9"
    out = asyncio.run(P.cmd_project(_ctx(), "list archived"))
    assert "Archived projects" in out.text and "ini_9" in out.text and "terminated" in out.text
    out = asyncio.run(P.cmd_projects(_ctx(), "archived"))
    assert "ini_9" in out.text
    # the cross-project sweeps skip archived projects too
    from initiatives import attach, greenfield, plan_store, touch_alerts
    for mod in (attach, greenfield, plan_store, touch_alerts):
        assert "archived_at IS NULL" in pathlib.Path(mod.__file__).read_text(), mod.__name__


def _ctx():
    from commands.context import CommandContext
    return CommandContext(tenant_id=T, user_id="u1", channel="whatsapp",
                          channel_user_id="+100", channel_chat_id="c")


# ── escalations / reminders / jobs ───────────────────────────────────────

@pytest.mark.parametrize("ini", [{**_ini("planning"), "archived_at": ARCHIVED},
                                 _ini("cancelled")])
def test_escalation_job_is_a_noop_for_archived_or_terminated(monkeypatch, ini):
    from initiatives import escalation, flag, notify
    monkeypatch.setattr(flag, "is_active", lambda t: True)
    monkeypatch.setattr(store, "get_decision", lambda t, d: {
        "id": d, "status": "proposed", "initiative_id": "ini_1", "decision_type": "plan_approval",
        "raci_snapshot": {}})
    monkeypatch.setattr(store, "get", lambda t, i: dict(ini))
    sent = []
    monkeypatch.setattr(notify, "send", lambda *a, **k: _coro(sent.append(a)))
    res = asyncio.run(escalation.escalate({"tenant_id": T, "decision_id": 7, "asked_user": "u1",
                                           "step": 0}))
    assert res["outcome"] == "project_hidden" and not sent


def test_cancel_for_initiative_only_queued_jobs_of_that_project(monkeypatch):
    import contextlib

    from job_queue import durable as dq
    fdb = FakeDB([("RETURNING id, job_type", [{"id": "aj_1", "job_type": "initiative.escalate"}])])
    monkeypatch.setattr(dq, "_cursor", lambda: contextlib.nullcontext(fdb.cur))
    rows = dq.cancel_for_initiative(T, "ini_1", reason="project archived")
    sql, params = fdb.cur.sql[-1]
    assert "status = 'queued'" in sql and "tenant_id = %s" in sql
    assert "job_type LIKE 'initiative.%%'" in sql and "payload->>'initiative_id' = %s" in sql
    assert params[1:] == (T, "ini_1") and rows == [{"id": "aj_1",
                                                    "job_type": "initiative.escalate"}]
    assert dq.cancel_for_initiative("", "ini_1", reason="x") == []


def test_stale_reminders_and_progress_skip_archived(monkeypatch):
    from initiatives import flag, memory, progress
    monkeypatch.setattr(flag, "is_active", lambda t: True)
    monkeypatch.setattr(memory, "stale_candidates", lambda t, k, i=None: [
        {"id": 5, "initiative_id": "ini_1", "title": "x", "raci_snapshot": {}}])
    monkeypatch.setattr(store, "get", lambda t, i: {**_ini("paused"), "archived_at": ARCHIVED})
    from initiatives import approvals
    asked = []
    monkeypatch.setattr(approvals, "ask", lambda *a, **k: asked.append(a), raising=False)
    assert asyncio.run(memory.flag_stale(T, ["k1"], reason="changed")) == [] and not asked
    monkeypatch.setattr(progress, "_epic_ids", lambda t, i: [18])
    monkeypatch.setattr(progress, "ledger", lambda e: {"events": [{"key": "a", "t": 1.0,
                                                                   "kind": "started"}],
                                                       "claimed": set()})
    out = asyncio.run(progress._flush(T, "ini_1", min_age_s=0, now=10.0, out={}))
    assert out["skipped"] == "archived"


def test_cards_of_an_archived_project_close(monkeypatch):
    from chat import actions
    monkeypatch.setattr(store, "get", lambda t, i: {**_ini("paused"), "archived_at": ARCHIVED})
    reason = actions._stale_reason(T, {"kind": "question", "initiative_id": "ini_1",
                                       "decision_id": 5, "subject_json": {"lang": "en"}},
                                   {"id": 5, "status": "proposed"})
    assert "archived" in reason


# ── portal: buttons + the control endpoint ───────────────────────────────





# ── migration 101 ────────────────────────────────────────────────────────

def _mig():
    path = (pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions"
            / "101_project_archive.py")
    stub = types.ModuleType("alembic")
    stub.op = types.SimpleNamespace()
    saved = sys.modules.get("alembic")
    sys.modules["alembic"] = stub
    try:
        spec = importlib.util.spec_from_file_location("mig101", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        if saved is not None:
            sys.modules["alembic"] = saved
        else:
            sys.modules.pop("alembic", None)


def test_migration_101_additive_and_status_check_grows():
    m = _mig()
    assert m.revision == "101" and m.down_revision == "100"
    assert set(m.OLD_STATUSES) < set(m.STATUSES) and "cancelled" in m.STATUSES
    assert "archived" in m.STATUSES                 # old code keeps working during the deploy
    for ddl in m.ALTERS:
        assert all("ADD COLUMN IF NOT EXISTS" in p for p in ddl.split(","))
        assert "NOT NULL" not in ddl.upper() and "DEFAULT" not in ddl.upper()
    assert "status = 'archived'" in m.LEGACY_CANCELLED
