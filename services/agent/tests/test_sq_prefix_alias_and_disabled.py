"""/sq-X works on EVERY channel + dark commands answer honestly (2026-07-19).

Incident: a customer learned "/sq-ask" from Slack (the manifest forces the
sq- namespace there) and typed it on WhatsApp → "❌ unknown command:
/sq-ask. Try /help." — an advertised command reading as broken product.
Two fixes pinned here:

  1. Dispatcher accepts the `sq-` alias on every channel (strips it when
     the bare name is registered; genuinely unknown names still error).
  2. A registered-but-dark command (flag off) renders an honest
     "isn't available on your workspace yet", never "unknown command"
     and never the ref-code "couldn't find X. Check the code" text.
"""
import asyncio

import pytest

from commands import dispatcher as d
from commands.context import CommandContext
from commands.errors import CommandDisabled, render_error_text
from commands.registry import CommandSpec


def _ctx(channel="whatsapp"):
    return CommandContext(
        tenant_id="t1", user_id="u1", channel=channel,
        channel_user_id="+100", channel_chat_id="+100",
        message_id="m1", locale="en", meta={},
    )


class _Actor:
    tenant_id = "t1"
    user_id = "u1"


class _Auth:
    async def resolve(self, channel, channel_user_id, meta=None):
        return _Actor()

    async def has_scope(self, actor, scope):
        return True


class _Services:
    auth = _Auth()


def _spec(name, handler):
    return CommandSpec(
        name=name, description="", scope="tenant_member",
        args=["text"], optional_args={"text"}, freetext_param="text",
        handler=handler, channels=None,
    )


def _wire(monkeypatch, specs):
    monkeypatch.setattr(d, "get_services", lambda: _Services())
    monkeypatch.setattr(d, "lookup", lambda name: specs.get(name))


def test_sq_prefix_resolves_on_any_channel(monkeypatch):
    async def handler(ctx, text=""):
        from commands.result import CommandResult
        return CommandResult.ok(f"answered: {text}")

    _wire(monkeypatch, {"ask": _spec("ask", handler)})

    result = asyncio.run(d.dispatch("/sq-ask why is prod slow", _ctx("whatsapp")))
    assert result is not None
    assert "answered: why is prod slow" in result.text


def test_genuinely_unknown_sq_command_still_errors(monkeypatch):
    _wire(monkeypatch, {})
    result = asyncio.run(d.dispatch("/sq-bogus", _ctx()))
    assert result is not None
    assert "unknown command" in result.text


def test_dark_command_answers_honestly(monkeypatch):
    async def dark_handler(ctx, text=""):
        raise CommandDisabled("ask")

    _wire(monkeypatch, {"ask": _spec("ask", dark_handler)})

    for raw in ("/ask hello", "/sq-ask hello"):
        result = asyncio.run(d.dispatch(raw, _ctx()))
        assert result is not None
        assert "isn't available on your workspace yet" in result.text
        assert "unknown" not in result.text.lower()
        assert "check the code" not in result.text.lower()


def test_disabled_message_offers_a_working_path():
    text = render_error_text(CommandDisabled("analyze"))
    assert "/analyze" in text
    assert "normal message" in text
