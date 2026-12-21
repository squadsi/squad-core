"""test_projects_inventory_command — /project inventory + show inventory
(gating, permission, audience) and the charter-approval auto-enqueue."""
from __future__ import annotations

import asyncio
import json

import pytest

from commands.context import CommandContext
from commands.errors import UnknownCommand
from commands.handlers import project as P
from initiatives import inventory, store
from initiatives import inventory_store as istore

T = "tenant_aca"
INI = {"id": "ini_1", "tenant_id": T, "name": "Payments", "kind": "continuation",
       "status": "inventory_review", "charter_json": {}}
REPORT = {"version": 1, "capability": "Payments", "capability_label": "online payments",
          "repos": [{"repo_name": "acmev1", "label": "Acme Backend V1"}],
          "conflicts": [], "diff": {"first_run": True},
          "summary": {"repos_scanned": 1, "relevant_files": 1, "threshold": 0.5,
                      "components": [{"provider": "tamara", "app": "acmev1", "count": 1,
                                      "health": "working"}], "health": {"working": 1}},
          "items": [{"key": "k", "level": "file", "repo": "acmev1",
                     "file": "ACA.Services/Services/TamaraGatewayService.cs", "line": 17,
                     "providers": ["tamara"], "role": "integration", "relevance": 0.96,
                     "health": "working", "signals": []}], "stats": {}}


@pytest.fixture
def on(monkeypatch):
    import flags.service as fs
    monkeypatch.setattr(fs, "get", lambda key, tenant_id=None, user_id=None, default=None, **k:
                        "on" if key == "projects_mode" and tenant_id == T else default)
    monkeypatch.setattr(store, "get", lambda t, i: dict(INI) if (t, i) == (T, "ini_1") else None)
    monkeypatch.setattr(store, "resolve_cell", lambda *a: {"A": "u_owner", "C": [], "I": []})
    monkeypatch.setattr(store, "user_templates", lambda t, i, u: set())
    monkeypatch.setattr(istore, "running_run", lambda t, i: None)
    roles = {"u_owner": "owner", "u_tech": "developer", "u_ts": "tech_support"}
    monkeypatch.setattr(store, "get_user", lambda uid, t: {"id": uid, "tenant_id": T,
                                                          "role": roles.get(uid, "developer")})


def _ctx(uid):
    return CommandContext(tenant_id=T, user_id=uid, channel="slack", channel_user_id=uid,
                          channel_chat_id="c")


def test_parse_inventory_sub():
    assert P.parse("inventory ini_1 rerun") == ("inventory", "ini_1 rerun")
    assert P.parse("جرد ini_1") == ("inventory", "ini_1")


def test_inventory_enqueues_for_the_a_only(on, monkeypatch):
    calls = []
    monkeypatch.setattr(inventory, "schedule", lambda **k: calls.append(k) or {"id": "aj"})
    out = asyncio.run(P.cmd_project(_ctx("u_owner"), "inventory ini_1 rerun"))
    assert "Taking stock" in out.text and calls[0]["trigger"] == "rerun"
    assert calls[0]["tenant_id"] == T and calls[0]["requested_by"] == "u_owner"
    out = asyncio.run(P.cmd_project(_ctx("u_tech"), "inventory ini_1"))
    assert "can't be the decision-maker" in out.text and len(calls) == 1


def test_inventory_refuses_new_kind_kickoff_and_running(on, monkeypatch):
    monkeypatch.setattr(inventory, "schedule", lambda **k: pytest.fail("must not enqueue"))
    monkeypatch.setattr(store, "get", lambda t, i: dict(INI, kind="new"))
    assert "only for projects" in asyncio.run(P.cmd_project(_ctx("u_owner"), "inventory ini_1")).text
    monkeypatch.setattr(store, "get", lambda t, i: dict(INI, status="kickoff"))
    assert "Approve the project sheet" in asyncio.run(
        P.cmd_project(_ctx("u_owner"), "inventory ini_1")).text
    monkeypatch.setattr(store, "get", lambda t, i: dict(INI))
    monkeypatch.setattr(istore, "running_run", lambda t, i: {"id": 1})
    assert "already running" in asyncio.run(P.cmd_project(_ctx("u_owner"), "inventory ini_1")).text


def test_show_inventory_two_audiences(on, monkeypatch):
    from chat import cards  # the text renderers (cards off; with cards: a page card)
    monkeypatch.setattr(cards, "cards_enabled", lambda t: False)
    monkeypatch.setattr(istore, "get_run", lambda t, i, v=None: {"report_json": json.loads(
        json.dumps(REPORT))})
    tech = asyncio.run(P.cmd_project(_ctx("u_tech"), "show ini_1 inventory")).text
    plain = asyncio.run(P.cmd_project(_ctx("u_ts"), "show ini_1 inventory")).text
    assert "Tamara" in plain and "Acme Backend V1" in plain
    assert ".cs" not in plain and "Technical appendix" not in plain
    assert "TamaraGatewayService.cs:17" in tech and "Technical appendix" in tech


def test_show_inventory_when_none_or_running(on, monkeypatch):
    monkeypatch.setattr(istore, "get_run", lambda *a, **k: None)
    assert "No inventory yet" in asyncio.run(
        P.cmd_project(_ctx("u_owner"), "show ini_1 inventory")).text
    monkeypatch.setattr(istore, "running_run", lambda t, i: {"id": 3})
    assert "still running" in asyncio.run(
        P.cmd_project(_ctx("u_owner"), "show ini_1 inventory")).text


# ── charter approval → auto-enqueue (continuation only) ──────────────────

class _Cur:
    def __init__(self, script):
        self.script, self.sql, self._rows, self.rowcount = script, [], [], 1

    def execute(self, sql, params=None):
        self.sql.append((sql, params))
        self._rows = next((rows for sub, rows in self.script if sub in sql), [])

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _DB:
    def __init__(self, script):
        self.cur = _Cur(script)

    def get_cursor(self):
        import contextlib
        return contextlib.nullcontext(self.cur)


def _approve(monkeypatch, kind):
    pending = {"id": 9, "decision_type": "charter_approval", "status": "proposed",
               "raci_snapshot": {"A": "u1"}, "body": json.dumps({"version": 1, "goal": "g"})}
    db = _DB([("FROM initiatives WHERE id", [{"id": "ini_1", "kind": kind, "charter_json": {}}]),
              ("FROM decision_log WHERE id", [pending])])
    monkeypatch.setattr(store, "_db", lambda: db)
    monkeypatch.setattr(store, "_json", lambda v: v)
    calls = []
    monkeypatch.setattr(inventory, "schedule", lambda **k: calls.append(k) or {"id": "aj_9"})
    res = store.decide_charter(tenant_id=T, initiative_id="ini_1", decision_id=9, user_id="u1",
                               approve=True)
    return res, calls


def test_continuation_approval_enqueues_inventory(monkeypatch):
    res, calls = _approve(monkeypatch, "continuation")
    assert res["next_status"] == "inventory" and res["inventory_job"] == "aj_9"
    assert calls == [{"tenant_id": T, "initiative_id": "ini_1", "trigger": "auto",
                      "requested_by": "u1"}]


def test_new_project_approval_does_not(monkeypatch):
    res, calls = _approve(monkeypatch, "new")
    assert res["next_status"] == "planning" and calls == [] and res["inventory_job"] is None


def test_optin_fails_closed_when_flag_store_down(monkeypatch):
    import flags.service as fs
    from initiatives import flag

    def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(fs, "get", boom)
    monkeypatch.setattr(fs, "list_active", boom)
    monkeypatch.delenv("SQ_PROJECTS_OPTIN_USERS", raising=False)
    monkeypatch.setitem(flag._any_cache, "at", 0.0)
    assert flag.opted_in("u_alex") is False and flag.any_opted_in() is False
