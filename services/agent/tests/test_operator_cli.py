"""First operator + the CLI channel (squad chat / squad run)."""
from __future__ import annotations

import asyncio
import importlib.util
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[3]


def _cli():
    spec = importlib.util.spec_from_file_location("squad_cli", ROOT / "cli" / "squad.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_operator_conversation_key_is_the_web_channel_key():
    import operators
    assert operators.conversation_key("usr_1") == "web:usr_1"


def test_operator_needs_a_real_email():
    import operators
    with pytest.raises(ValueError):
        operators.ensure_operator("not-an-email")


def test_cli_maps_y_n_e_and_numbers_to_card_options():
    cli = _cli()
    card = {"action_id": "a1", "options": [{"key": "approve", "label": "✅"}, {"key": "change", "label": "✏️"},
                                           {"key": "reject", "label": "⛔"}]}
    assert cli._pick(card, "") == ("approve", False)
    assert cli._pick(card, "Y") == ("approve", False)
    assert cli._pick(card, "n") == ("reject", False)
    assert cli._pick(card, "e") == ("change", True)
    assert cli._pick(card, "3") == ("reject", False)
    assert cli._pick(card, "maybe") == ("", False)


def test_cli_spots_pr_links():
    cli = _cli()
    p = cli.Printer()
    p.show({"id": "m1", "created_at": 1.0, "text": "PR opened: https://github.com/o/r/pull/12 ✅"})
    assert p.prs == ["https://github.com/o/r/pull/12"]


def test_inbound_seam_requires_the_engine_handler(monkeypatch):
    from channels import inbound
    monkeypatch.setattr(inbound, "_HANDLER", None)
    with pytest.raises(RuntimeError):
        asyncio.run(inbound.submit(sender="web:u", text="hi"))
    seen = {}

    async def handler(**kw):
        seen.update(kw)
        return {"reply": "ok"}
    inbound.set_handler(handler)
    assert asyncio.run(inbound.submit(sender="web:u", text="hi", tenant_id="t")) == {"reply": "ok"}
    assert seen["channel"] == "web" and seen["chat_id"] == "web:u"


def test_web_and_cli_senders_resolve_to_their_squad_user(monkeypatch):
    from commands.auth import DefaultAuthService
    from identity import resolver
    monkeypatch.setattr(resolver, "get_user", lambda k: {"id": "usr_1", "tenant_id": "tenant_default"}
                        if k == "web:usr_1" else None)
    monkeypatch.setattr(resolver, "get_user_by_id", lambda k: None)
    a = asyncio.run(DefaultAuthService().resolve("web", "web:usr_1", {"verified_tenant_id": "tenant_default"}))
    assert a.user_id == "usr_1" and a.tenant_id == "tenant_default"
    assert asyncio.run(DefaultAuthService().resolve("web", "web:usr_x", {})) is None
    # another tenant is never borrowed
    assert asyncio.run(DefaultAuthService().resolve("web", "web:usr_1", {"verified_tenant_id": "t2"})) is None


def test_chat_api_says_how_to_create_the_operator(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import operators
    from api import chat_cli
    from api.admin import verify_admin_token
    app = FastAPI()
    app.include_router(chat_cli.router)
    app.dependency_overrides[verify_admin_token] = lambda: True
    monkeypatch.setattr(operators, "get_operator", lambda email="": None)
    r = TestClient(app).get("/api/chat/whoami")
    assert r.status_code == 409 and "squad admin create" in r.json()["detail"]


def test_cli_follows_a_still_finishing_final():
    cli = _cli()
    assert cli.still_finishing("⏳ Squad is still finishing this\n• https://github.com/o/r/pull/1")
    assert not cli.still_finishing("✅ Done — r#1 ready to merge")
    assert not cli.still_finishing("⚠️ Update: not verified")
    a = cli.main.__code__.co_consts  # the flag exists with a default
    assert any("final verdict" in str(x) for x in a)


def test_cli_output_is_line_buffered_when_redirected(monkeypatch):
    """`squad run ... > run.log`: lines reach the file as they happen (live 2026-12-22: the
    log stayed empty for the whole run and was lost when the follower was killed)."""
    import io
    import sys

    cli = _cli()
    out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    assert not out.line_buffering
    monkeypatch.setattr(sys, "stdout", out)
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    assert out.line_buffering
