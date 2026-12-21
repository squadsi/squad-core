"""test_projects_command — /project parsing + projects gating (R1.3, R9.2)."""
from __future__ import annotations

import asyncio

import pytest

from commands.context import CommandContext
from commands.errors import UnknownCommand
from commands.handlers import project as P
from initiatives import store

T = "tenant_aca"


@pytest.fixture
def mode(monkeypatch):
    m = {"v": "off"}
    import flags.service as fs
    monkeypatch.setattr(fs, "get", lambda key, tenant_id=None, user_id=None, default=None, **k:
                        m["v"] if key == "projects_mode" and tenant_id == T else default)
    monkeypatch.delenv("SQ_PROJECTS_OPTIN_USERS", raising=False)
    return m


def _ctx(user_id="u1", tenant=T):
    return CommandContext(tenant_id=tenant, user_id=user_id, channel="whatsapp",
                          channel_user_id="+100", channel_chat_id="c")


def test_parse_new_kinds_goal_and_repos():
    assert P.parse_new("Payments: customers pay with Tamara") == {
        "kind": "continuation", "name": "Payments", "goal": "customers pay with Tamara",
        "repos": []}
    p = P.parse_new("new Loyalty — points for buyers repos=v1API,Website")
    assert p["kind"] == "new" and p["name"] == "Loyalty" and p["repos"] == ["v1API", "Website"]
    assert P.parse_new("جديد الدفع: الدفع بتمارا")["kind"] == "new"


def test_parse_subcommands():
    assert P.parse("create Payments") == ("new", "Payments")
    assert P.parse("approve ini_1") == ("approve", "ini_1")
    # CHAT-UX P3: /project with no args = the menu card (usage text where cards are off)
    assert P.parse("") == ("menu", "") and P.parse("dance") == ("help", "")
    assert P.parse("موافق ini_1") == ("approve", "ini_1")


def test_precheck_skips_when_tenant_unknown_pre_auth(mode):
    assert P._precheck(_ctx(tenant="")) is True


def test_on_lists_and_refuses_unaccountable_creator(mode, monkeypatch):
    mode["v"] = "on"
    monkeypatch.setattr(store, "get_user", lambda uid, t: {"id": uid, "tenant_id": T,
                                                          "role": "tech_support"})
    monkeypatch.setattr(store, "list_for_tenant", lambda t: [])
    out = asyncio.run(P.cmd_project(_ctx(), "list"))
    assert "No projects yet" in out.text
    monkeypatch.setattr(store, "tenant_repos", lambda t: [])
    out = asyncio.run(P.cmd_project(_ctx(), "new Payments: pay"))
    assert "can't be the decision-maker" in out.text


def test_user_of_other_tenant_is_invisible(mode, monkeypatch):
    mode["v"] = "on"
    monkeypatch.setattr(store, "get_user", lambda uid, t: None)
    with pytest.raises(UnknownCommand):
        asyncio.run(P.cmd_project(_ctx(), "list"))


