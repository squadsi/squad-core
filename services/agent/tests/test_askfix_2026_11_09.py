"""askfix 2026-11-09 — /ask (and the other async commands) reply where they were issued, in the
question's language; the anchor fallback skips stale parked sessions; the QA / deep-analysis /
discovery force-emit round never sends tool_choice="none".

Live case ASK-ZMGHRF (forensic-ask-2026-11-09): an English /sq-ask in Alex's Slack DM
(D0B2XF1HEKC) at 12:41 was answered INSIDE thread 1794149202.512909 of the day-old
clarification session clar_97231e551b9896f6 (awaiting_clarification, Arabic) and translated to
Arabic. All data below is synthetic (same shape, made-up ids).
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import inspect
import json
from types import SimpleNamespace

import pytest

import db
from v2 import command_reply as cr
from v2 import request_anchor as ra

TEN = "tenant_fixture_aa43"
USER = "user_fixture_5a44"
SLACK_U = "U0FIXTURE"
DM = "D0FIXTUREDM"
STALE_ROOT = "1794149202.512909"
NOW = dt.datetime.now(dt.timezone.utc)

_PARAMS_MARK = "make_interval"


def _stale_clar(**over) -> dict:
    s = {"id": "clar_fixture_stale", "tenant_id": TEN, "phone": USER, "owner_phone": USER,
         "channel": "slack", "chat_id": DM, "state": "awaiting_clarification",
         "thread_ts": STALE_ROOT, "context_summary": "[lang:ar]",
         "created_at": NOW - dt.timedelta(hours=28), "updated_at": NOW - dt.timedelta(hours=14),
         "data": {"anchor": {"channel": "slack", "chat_id": DM, "msg_id": STALE_ROOT,
                             "root": STALE_ROOT, "lang": "ar"}}}
    s.update(over)
    return s


class _Cur:
    """Evaluates resolve_session_sync's SELECT the way Postgres would (only the predicates the
    code can emit); any other statement returns nothing."""

    def __init__(self, rows, log):
        self.rows, self.log, self._out = rows, log, []

    def execute(self, sql, params=()):
        self.log.append((sql, tuple(params)))
        p = list(params)
        if "FROM v2_sessions" not in sql or "updated_at > now() - interval '48 hours'" not in sql:
            self._out = []
            return
        recipient, _r2, channel, chat = p[:4]
        rest = p[4:]
        out = [r for r in self.rows if recipient in (r["phone"], r.get("owner_phone"))
               and r["channel"] == channel and r["chat_id"] == chat
               and r["updated_at"] > NOW - dt.timedelta(hours=48)]
        if "channel = %s AND thread_ts = %s" in sql:   # isolation filter: (channel, root)
            rest = rest[1:]
        if "thread_ts = %s" in sql:
            root, rest = rest[0], rest[1:]
            out = [r for r in out if r.get("thread_ts") == root]
        if "to_timestamp(%s)" in sql:
            since, rest = rest[0], rest[1:]
            out = [r for r in out if r["created_at"].timestamp() >= since]
        if _PARAMS_MARK in sql:
            states, secs, rest = rest[0], rest[1], rest[2:]
            out = [r for r in out if not (r["state"] in states and
                                          r["updated_at"] < NOW - dt.timedelta(seconds=secs))]
        terminal = rest[0]
        out.sort(key=lambda r: (r["state"] not in terminal, r["updated_at"]), reverse=True)
        self._out = out[:1]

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
    monkeypatch.setattr(db, "get_v2_session_by_id",
                        lambda sid: next((dict(r) for r in rows if r["id"] == sid), None))
    return rows, log


@pytest.fixture(autouse=True)
def _clean_ctx(monkeypatch):
    import flags
    monkeypatch.setattr(flags, "env_or_flag",
                        lambda name, default, **k: (__import__("os").getenv(name) or default).lower())
    yield


# ── slack capture (wa_send → prepare → _slack_send → chat.postMessage) ─────────────────────
def _slack_env(monkeypatch, level="technical"):
    import api.slack_oauth as so
    import shared
    from v2 import customer_outbound as co
    rendered = []

    async def _render(m, **k):
        rendered.append(k.get("lang"))
        return m
    monkeypatch.setattr(co._aud, "render", _render)
    monkeypatch.setattr(co._aud, "level_for", lambda *a, **k: level)
    monkeypatch.setattr(shared, "_slack_send_token_sync", lambda u, c: ("xoxb-fixture", TEN))

    async def _nofresh(t):
        return None
    monkeypatch.setattr(so, "ensure_fresh_slack_token", _nofresh)
    looked_up = []
    monkeypatch.setattr(db, "get_active_v2_session",
                        lambda *a, **k: looked_up.append(a) or _stale_clar())
    posted = []

    class _R:
        def __init__(self, d):
            self._d = d

        def json(self):
            return self._d

    class _C:
        async def post(self, url, headers=None, json=None, **k):
            if "chat.postMessage" in url:
                posted.append(dict(json))
            return _R({"ok": True, "ts": "1794228199.973139",
                       "channel": (json or {}).get("channel")})
    monkeypatch.setattr(shared, "_get_wa_client", lambda: _C())
    return posted, rendered, looked_up


# ── /ask end to end (handler → QA → wa_send) ───────────────────────────────────────────────
def _ask_env(monkeypatch, stored_lang="ar"):
    from commands.handlers import analysis as an
    from v2 import analysis_store
    from v2.agents import qa as qa_pkg
    seen = {}

    class _QA:
        def __init__(self, *, message, projects, language, send_heartbeat, caller):
            seen["qa_lang"] = language

        async def run(self):
            return SimpleNamespace(ok=True, qa=SimpleNamespace(answerable=True, answer="x"))

    monkeypatch.setattr(qa_pkg, "QAAgent", _QA)
    monkeypatch.setattr(qa_pkg, "render_qa",
                        lambda rep, language, projects: f"ANSWER[{language}] success_url / cancel_url")
    monkeypatch.setattr(analysis_store, "create_analysis", lambda **k: {"ref_code": "ASK-FIXT01"})
    monkeypatch.setattr(an, "_resolve_phone", lambda ctx: USER)
    monkeypatch.setattr(an, "_proj_list_for", lambda ph, t: [{"id": "p1", "workspace_id": "ws"}])
    monkeypatch.setattr(an, "_lang", lambda ph: stored_lang)
    return seen


def _run_ask(question: str, *, inbound_thread: str = "", inbound_msg: str = ""):
    from commands.context import CommandContext
    from commands.handlers.analysis import cmd_ask
    ctx = CommandContext(tenant_id=TEN, user_id="u1", channel="slack", channel_user_id=SLACK_U,
                         channel_chat_id=DM)

    async def _go():
        if inbound_msg:
            ra.bind_inbound("slack", DM, inbound_msg, inbound_thread or None)
        res = await cmd_ask(ctx, question)
        me = asyncio.current_task()
        await asyncio.gather(*[t for t in asyncio.all_tasks() if t is not me])
        return res
    return asyncio.run(_go())


















# ── scope rules (unit) ───────────────────────────────────────────────────────────────────────
def _in_scope(fn, command="build", lang="en"):
    async def _go():
        cr.begin(command, "slack", DM, lang)
        return fn()
    return asyncio.run(_go())


def test_command_never_uses_bound_or_fallback_foreign_session(fakedb):
    rows, _ = fakedb
    rows.append(_stale_clar(updated_at=NOW - dt.timedelta(minutes=5)))   # fresh, not stale

    def _f():
        ra.bind_session("clar_fixture_stale")
        return ra.resolve_session_sync(USER, "slack", DM)
    assert _in_scope(_f) is None
    assert ra.resolve_session_sync(USER, "slack", DM)["id"] == "clar_fixture_stale"   # legacy


def test_build_own_new_session_is_used(fakedb):
    rows, _ = fakedb
    rows.append(_stale_clar(updated_at=NOW - dt.timedelta(minutes=5)))

    def _f():
        rows.append(_stale_clar(id="spec_session_new", state="awaiting_approval",
                                created_at=dt.datetime.now(dt.timezone.utc),
                                updated_at=NOW - dt.timedelta(minutes=1), data={},
                                thread_ts=None))
        return ra.resolve_session_sync(USER, "slack", DM)
    assert _in_scope(_f)["id"] == "spec_session_new"


def test_resolve_for_send_in_scope_without_session_is_top_level(fakedb):
    assert _in_scope(lambda: ra.resolve_for_send(None, "slack", DM)) is None


def test_scope_does_not_leak_to_caller(fakedb):
    async def _go():
        async def _child():
            cr.begin("ask", "slack", DM, "en")
        await asyncio.create_task(_child())
        return cr.current()
    assert asyncio.run(_go()) is None


# ── anchor-fallback-skip-stale ────────────────────────────────────────────────────────────
def test_fallback_skips_stale_parked_session(fakedb):
    rows, _ = fakedb
    rows.append(_stale_clar())
    assert ra.resolve_session_sync(USER, "slack", DM) is None


@pytest.mark.parametrize("state", ["awaiting_clarification", "waiting_for_continue_or_new"])
def test_fallback_keeps_recent_parked_session(fakedb, state):
    rows, _ = fakedb
    rows.append(_stale_clar(state=state, updated_at=NOW - dt.timedelta(minutes=30)))
    assert ra.resolve_session_sync(USER, "slack", DM)["id"] == "clar_fixture_stale"


def test_fallback_keeps_old_working_session(fakedb):
    rows, _ = fakedb
    rows.append(_stale_clar(state="executing"))
    assert ra.resolve_session_sync(USER, "slack", DM)["id"] == "clar_fixture_stale"


def test_bound_stale_session_still_threads_its_own_sends(fakedb):
    rows, _ = fakedb
    rows.append(_stale_clar())

    async def _go():
        ra.bind_session("clar_fixture_stale")
        return ra.resolve_session_sync(USER, "slack", DM)
    assert asyncio.run(_go())["id"] == "clar_fixture_stale"


def test_stale_predicate_not_added_for_in_thread_inbound(fakedb):
    rows, log = fakedb
    rows.append(_stale_clar())

    async def _go():
        ra.bind_inbound("slack", DM, "1794230000.000300", STALE_ROOT)   # reply IN the clar thread
        return ra.resolve_session_sync(USER, "slack", DM)
    assert asyncio.run(_go())["id"] == "clar_fixture_stale"
    assert _PARAMS_MARK not in log[-1][0]


# ── question language ────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("text,lang", [
    ("كيف بشتغل تسجيل الدخول؟", "ar"),
    ("How does login work?", "en"),
    ("How does the تسجيل page work for new users today?", "en"),        # stray Arabic word
    ("Giriş sayfası neden çalışmıyor?", "tr"),
    ("Bu ayar için hangi dosya var?", "tr"),
    ("12345 ?!", ""),
])
def test_question_lang(text, lang):
    assert cr.question_lang(text) == lang


def test_reply_lang_question_beats_stored(monkeypatch):
    from commands.handlers import analysis as an
    monkeypatch.setattr(an, "_lang", lambda ph: "ar")
    assert an._reply_lang(override="", query="Where is the cancel URL?", phone=USER) == "en"
    assert an._reply_lang(override="", query="???", phone=USER) == "ar"     # stored fallback


# ── [slack.command] received carries the command name ────────────────────────────────────────


# ── qa-no-toolchoice-none ─────────────────────────────────────────────────────────────────
_ANSWER = json.dumps({"summary": "Stripe URLs are configured in SSO settings.",
                      "findings": [], "confidence": 0.8,
                      "qa": {"answerable": True, "answer": "They come from SSO settings.",
                             "refusal_reason": ""}})


def _msg(content="", tool_calls=None):
    m = SimpleNamespace(content=content, tool_calls=tool_calls or [])
    m.model_dump = lambda: {"role": "assistant", "content": content,
                            "tool_calls": [{"id": t.id, "type": "function",
                                            "function": {"name": t.function.name,
                                                         "arguments": t.function.arguments}}
                                           for t in (tool_calls or [])] or None}
    return SimpleNamespace(choices=[SimpleNamespace(message=m)])


def _tool_call():
    return SimpleNamespace(id="call_1", type="function",
                           function=SimpleNamespace(name="read_file",
                                                    arguments='{"path": "x"}'))


def _qa_env(monkeypatch, script):
    """Run QAAgent with a Bedrock-like fake LLM (rejects tool_choice='none' exactly as litellm
    does) whose replies follow 'script'. The first round is forced (deadline already passed)."""
    import litellm

    import claude_runner
    from cost import explicit_charge
    from v2.agents.qa import agent as qa_agent
    calls = []

    async def _acompletion(**kw):
        calls.append(kw.get("tool_choice"))
        if kw.get("tool_choice") == "none":
            raise litellm.UnsupportedParamsError(
                message="Bedrock doesn't support tool_choice=none", model=kw["model"],
                llm_provider="bedrock")
        return script[min(len(calls) - 1, len(script) - 1)]
    monkeypatch.setattr(litellm, "acompletion", _acompletion)
    monkeypatch.setattr(qa_agent, "DEADLINE_SECONDS", -1.0)
    monkeypatch.setattr(claude_runner, "_get_litellm_model",
                        lambda stage: ("bedrock/global.anthropic.claude-sonnet-5-5", "bedrock"))
    monkeypatch.setattr(claude_runner, "_glm_kwargs", lambda *a, **k: {})
    monkeypatch.setattr(explicit_charge, "charge_completion", lambda **k: None)
    rep = asyncio.run(qa_agent.QAAgent(message="Where do the Stripe URLs come from?",
                                       projects=[], language="en", caller="/ask").run())
    return rep, calls


def test_qa_forced_final_round_never_sends_none(monkeypatch):
    rep, calls = _qa_env(monkeypatch, [_msg(_ANSWER)])
    assert calls and "none" not in calls
    assert calls[0] == "auto"
    assert rep.qa.answerable is True


def test_qa_defiant_forced_round_is_reforced(monkeypatch):
    rep, calls = _qa_env(monkeypatch, [_msg("", [_tool_call()]), _msg(_ANSWER)])
    assert "none" not in calls and len(calls) == 2
    assert rep.qa.answerable is True


def test_deep_and_discovery_never_none():
    from v2.agents.deep_analysis import agent as deep
    from v2.agents.discovery.agent import _force_emit_tool_choice
    from v2.agents.qa import agent as qa
    for mod in (deep, qa):
        src = inspect.getsource(mod)
        assert '_tc = "none" if force_emit_next' not in src
        assert "round_tool_choice(_attempt_model, _forced_round)" in src
    for m in ("bedrock/us.anthropic.claude-sonnet-5", "openai/deepseek-v4-pro", ""):
        assert _force_emit_tool_choice(m) == "auto"
