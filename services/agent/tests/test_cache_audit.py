"""Cache audit 2026-10-27 — prompt-cache breakpoint policy, Atlas cache-token
accounting, the v2 prompt-cache alert and the Quality "Prompt cache hit" KPI.

Synthetic messages / usage only — no prompts, no DB.
"""
from __future__ import annotations

import sys
import types

from v2.prompt_cache import (
    _apply_anthropic_cache_breakpoints,
    _apply_anthropic_cache_to_tools,
    _count_cache_control_in_messages,
    _count_cache_control_in_tools,
)

SONNET = "bedrock/global.anthropic.claude-sonnet-5-5"
TOOLS2 = [{"type": "function", "function": {"name": "read_file"}},
          {"type": "function", "function": {"name": "grep"}}]
TOOL1 = [{"type": "function", "function": {"name": "submit_metadata"}}]


def _marked(msg) -> bool:
    c = msg.get("content")
    return isinstance(c, list) and any(isinstance(b, dict) and b.get("cache_control") for b in c)


def _one_shot():
    return [{"role": "system", "content": "S" * 50}, {"role": "user", "content": "volatile task"}]


# ── breakpoint policy ────────────────────────────────────────────────

def test_one_shot_caches_system_only():
    out = _apply_anthropic_cache_breakpoints(_one_shot(), SONNET)
    assert _marked(out[0]) and not _marked(out[1])
    assert out[1]["content"] == "volatile task"          # untouched shape


def test_one_shot_with_single_submit_tool_still_one_shot():
    out = _apply_anthropic_cache_breakpoints(_one_shot(), SONNET, tools=TOOL1)
    assert not _marked(out[1])


def test_agent_loop_first_round_keeps_task_breakpoint():
    out = _apply_anthropic_cache_breakpoints(_one_shot(), SONNET, tools=TOOLS2)
    assert _marked(out[0]) and _marked(out[1])


def test_explicit_agentic_wins_both_ways():
    assert _marked(_apply_anthropic_cache_breakpoints(_one_shot(), SONNET, agentic=True)[1])
    assert not _marked(_apply_anthropic_cache_breakpoints(_one_shot(), SONNET, tools=TOOLS2,
                                                          agentic=False)[1])


def test_continuing_conversation_marks_task_and_last_tool():
    msgs = _one_shot() + [{"role": "assistant", "content": "", "tool_calls": []},
                          {"role": "tool", "tool_call_id": "a", "content": "r1"},
                          {"role": "assistant", "content": "", "tool_calls": []},
                          {"role": "tool", "tool_call_id": "b", "content": "r2"}]
    out = _apply_anthropic_cache_breakpoints(msgs, SONNET)
    assert _marked(out[0]) and _marked(out[1]) and _marked(out[-1]) and not _marked(out[3])
    assert _count_cache_control_in_messages(out) == 3


def test_hook_reentry_keeps_call_site_decision_and_max_four():
    # call site (engine) marks the task; the litellm hook re-applies without hints
    site = _apply_anthropic_cache_breakpoints(_one_shot(), SONNET, agentic=True)
    hook = _apply_anthropic_cache_breakpoints(site, SONNET, tools=TOOL1)
    assert _marked(hook[1])
    tools = _apply_anthropic_cache_to_tools(TOOLS2, SONNET)
    assert _count_cache_control_in_messages(hook) + _count_cache_control_in_tools(tools) <= 4


def test_reapply_is_stable():
    msgs = _one_shot()
    seen = set()
    for _ in range(4):
        msgs = _apply_anthropic_cache_breakpoints(msgs, SONNET)
        seen.add(_count_cache_control_in_messages(msgs))
    assert seen == {1}


def test_multi_block_system_gets_a_breakpoint_on_its_last_text_block():
    msgs = [{"role": "system", "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]},
            {"role": "user", "content": "t"}]
    out = _apply_anthropic_cache_breakpoints(msgs, SONNET)
    assert "cache_control" not in out[0]["content"][0] and out[0]["content"][1]["cache_control"]
    assert "cache_control" not in msgs[0]["content"][1]            # input not mutated


def test_non_anthropic_untouched():
    msgs = _one_shot()
    assert _apply_anthropic_cache_breakpoints(msgs, "openai/deepseek-v4-pro", agentic=True) is msgs


def test_unified_reexports_same_objects():
    from v2 import prompt_cache
    from v2.agents import unified
    assert unified._apply_anthropic_cache_breakpoints is prompt_cache._apply_anthropic_cache_breakpoints
    assert unified._is_anthropic_model is prompt_cache._is_anthropic_model


def test_litellm_hook_applies_policy(monkeypatch):
    from cost import litellm_hook
    seen = {}

    def fake(*a, **kw):
        seen.update(kw)
        return types.SimpleNamespace(choices=[])

    monkeypatch.setattr(litellm_hook, "_enforce_cap_enabled", lambda: False)
    monkeypatch.setattr(litellm_hook, "_resolve_creds", lambda m: None)
    wrapped = litellm_hook._wrap_completion(fake)
    wrapped(model=SONNET, messages=_one_shot(), tools=TOOL1)
    assert _marked(seen["messages"][0]) and not _marked(seen["messages"][1])
    assert seen["tools"][-1].get("cache_control")
    seen.clear()
    wrapped(model=SONNET, messages=_one_shot(), tools=TOOLS2)
    assert _marked(seen["messages"][1])


# ── cost accounting ──────────────────────────────────────────────────

def test_extract_usage_matches_meter_convention():
    """litellm folds cache read+write into prompt_tokens; the meter subtracts them."""
    from cost.litellm_hook import _extract_usage
    from cost.meter import micros_from_tokens
    usage = {"prompt_tokens": 1000 + 8000 + 1000, "completion_tokens": 100,
             "cache_read_input_tokens": 8000, "cache_creation_input_tokens": 1000}
    u = _extract_usage({"model": "x"}, types.SimpleNamespace(usage=usage))
    assert (u["input_tokens"], u["cache_read_tokens"], u["cache_write_tokens"]) == (10000, 8000, 1000)
    # plain 1000 must be priced once: total == plain-only call + cache parts
    full = micros_from_tokens(model="anthropic.claude-sonnet-4-6", input_tokens=10000, output_tokens=0,
                              cache_read_tokens=8000, cache_write_tokens=1000)
    plain = micros_from_tokens(model="anthropic.claude-sonnet-4-6", input_tokens=1000, output_tokens=0)
    assert full > plain and full < micros_from_tokens(model="anthropic.claude-sonnet-4-6",
                                                      input_tokens=10000, output_tokens=0)


def test_atlas_converse_input_includes_cache_tokens(monkeypatch):
    from atlas import llm_client
    charged = {}

    class FakeClient:
        def converse(self, **kw):
            return {"output": {"message": {"content": [{"text": "ok"}]}},
                    "usage": {"inputTokens": 100, "outputTokens": 5,
                              "cacheReadInputTokens": 900, "cacheWriteInputTokens": 50}}

    fake_emb = types.ModuleType("atlas.embeddings")
    fake_emb._get_client = lambda: FakeClient()
    monkeypatch.setitem(sys.modules, "atlas.embeddings", fake_emb)
    monkeypatch.setattr(llm_client, "_resolve_atlas_chain", lambda stage: [("anthropic.claude-x", "bedrock")])
    monkeypatch.setattr(llm_client, "_safe_log_decision", lambda **kw: None)
    import cost.meter as meter
    monkeypatch.setattr(meter, "charge", lambda **kw: charged.update(kw))
    text, usage = llm_client.invoke_text(stage="atlas_summary", system="s", user="u")
    assert text == "ok"
    assert charged["input_tokens"] == 1050 and charged["cache_read_tokens"] == 900
    assert usage["input_tokens"] == 1050


# ── the v2 cache alert + Quality KPI ────────────────────────────────

def test_cache_health_alerts_only_on_real_data():
    from api.ops_v2 import cache_health as ch
    none = ch.shape({}, {}, 50, 200_000)
    assert none["alert"] is False and none["hit_pct"] is None and none["measured"] is False
    small = ch.shape({"tin": 1000, "cr": 0, "cw": 1000, "n": 2}, {}, 50, 200_000)
    assert small["alert"] is False                      # too little traffic: no data, not "0 %"
    bad = ch.shape({"tin": 1_000_000, "cr": 300_000, "cw": 600_000, "n": 40}, {"cr": 1, "cw": 9}, 50, 200_000)
    assert bad["alert"] is True and bad["hit_pct"] == 30.0 and bad["other_cache_write_tokens"] == 9
    good = ch.shape({"tin": 1_000_000, "cr": 850_000, "cw": 100_000, "n": 40}, {}, 50, 200_000)
    assert good["alert"] is False and good["hit_pct"] == 85.0


def test_cache_health_query_scopes_agentic_anthropic(monkeypatch):
    from api.ops_v2 import _common as c
    from api.ops_v2 import cache_health as ch
    seen = {}

    def rows(sql, params=(), timeout_ms=0):
        seen["sql"], seen["params"] = sql, params
        return [{"agentic": True, "n": 3, "tin": 900_000, "cr": 100_000, "cw": 50_000}]

    monkeypatch.setattr(c, "rows", rows)
    h = ch.health()
    assert "anthropic" in seen["sql"] and tuple(seen["params"]) == ch.AGENTIC_STAGES
    assert h["alert"] is True and h["hit_pct"] == 11.1


def test_attention_item_for_prompt_cache():
    from api.ops_v2 import attention
    items = attention.build_items({"prompt_cache": [
        {"alert": True, "hit_pct": 30.0, "threshold_pct": 50.0, "input_tokens": 10, "cache_read_tokens": 3,
         "cache_write_tokens": 6, "calls": 4}]})
    (it,) = items
    assert it["kind"] == "prompt_cache" and it["severity"] == "warn" and "30.0%" in it["title"]
    assert "prompt_cache" in attention.SOURCES


def test_quality_kpi_measures_agent_loops():
    from api import admin_benchmark as ab
    seen = {}

    class Cur:
        def execute(self, sql, *a):
            seen["sql"] = sql

        def fetchone(self):
            return {"in_total": 1000, "cache_read": 800}

    assert ab._cache_hit_pct(Cur(), "{col} > now() - interval '1 day'") == 80.0
    for st in ("planning", "execution", "discovery"):
        assert f"'{st}'" in seen["sql"]
    assert "'analysis'" not in seen["sql"] and "bedrock_mantle/" in seen["sql"]


# ── application caches (audit 2026-10-27) ───────────────────────────

class _FakeRedis:
    def __init__(self, keys):
        self.store = dict.fromkeys(keys, "1")

    def scan_iter(self, match="*", count=0):
        import fnmatch
        return [k for k in list(self.store) if fnmatch.fnmatch(k, match)]

    def delete(self, *ks):
        for k in ks:
            self.store.pop(k, None)

    def keys(self, pat):  # must never be used
        raise AssertionError("KEYS used")


def test_resolver_invalidate_all_keeps_foreign_keys(monkeypatch):
    from identity import resolver
    r = _FakeRedis(["sq:once:x", "sq:slack:dedupe:y", "sq:gh_install_state:n", "sq:user:z",
                    "sq:user_projects:u", "sq:load_json:projects"])
    monkeypatch.setattr(resolver, "_get_redis", lambda: r)
    resolver.invalidate_cache()
    assert set(r.store) == {"sq:once:x", "sq:slack:dedupe:y", "sq:gh_install_state:n"}
    resolver.invalidate_cache("once:")          # explicit prefix still honoured
    assert "sq:once:x" not in r.store


def test_tenant_feature_expires_and_never_pins_failure(monkeypatch):
    import contextlib

    from v2 import feature_flags as ff
    state = {"val": True, "boom": True}

    class Cur:
        def execute(self, *a):
            if state["boom"]:
                raise RuntimeError("db down")

        def fetchone(self):
            return {"settings": {"features": {"x": state["val"]}}}

    fake_db = types.ModuleType("db")
    fake_db.get_cursor = lambda: contextlib.nullcontext(Cur())
    monkeypatch.setitem(sys.modules, "db", fake_db)
    ff.clear_cache()
    t = [1000.0]
    monkeypatch.setattr(ff.time, "monotonic", lambda: t[0])
    assert ff._get_tenant_feature("t1", "x") is False      # failure → False, not cached
    state["boom"] = False
    assert ff._get_tenant_feature("t1", "x") is True
    state["val"] = False
    assert ff._get_tenant_feature("t1", "x") is True       # within TTL
    t[0] += 61
    assert ff._get_tenant_feature("t1", "x") is False      # expired → fresh read
    ff.clear_cache()


def test_classify_cache_key_has_tenant_and_context():
    from v2 import classify_cache as cc
    a = cc._hash_key("+1", "fix login", "", "tenA", "p1|admin")
    assert a != cc._hash_key("+1", "fix login", "", "tenB", "p1|admin")
    assert a != cc._hash_key("+1", "fix login", "", "tenA", "p1,p2|admin")
    cc.put("+1", "fix login", {"k": 1}, tenant_id="tenA", ctx="c")
    assert cc.get("+1", "fix login", tenant_id="tenA", ctx="c") == {"k": 1}
    assert cc.get("+1", "fix login", tenant_id="tenB", ctx="c") is None






def test_greenfield_facts_cache_is_per_tenant(monkeypatch):
    import asyncio
    import time as _t

    from initiatives import greenfield as gf
    gf._facts_cache.clear()
    gf._facts_cache[("tenA", "o/r")] = (_t.monotonic(), {"known": True, "exists": True, "full": "o/r"})

    async def no_token(*a, **k):
        return ""

    monkeypatch.setattr(gf, "_token", no_token)
    assert asyncio.run(gf.repo_facts("o/r", tenant_id="tenA"))["exists"] is True
    assert asyncio.run(gf.repo_facts("o/r", tenant_id="tenB"))["known"] is False
    gf._facts_cache.clear()


def test_github_token_invalidate_pops_tuple_keys():
    from identity import github_token as gt
    gt._token_cache[("tA", "o1")] = ("x", 9e18)
    gt._token_cache[("tB", "o1")] = ("y", 9e18)
    gt.invalidate_cache("tA")
    assert ("tA", "o1") not in gt._token_cache and ("tB", "o1") in gt._token_cache
    gt._token_cache.pop(("tB", "o1"), None)


def test_atlas_tool_cache_key_has_workspace():
    from atlas import tools
    assert tools._cache_key("t", "atlas_lookup", {"q": 1}, "w1") != tools._cache_key("t", "atlas_lookup", {"q": 1}, "w2")


def test_pending_user_miss_not_cached(monkeypatch):
    from chat import pending
    pending._user_cache.clear()
    seq = iter([None, {"id": "u1"}])
    monkeypatch.setattr(pending.repo, "user_in_tenant", lambda *a, **k: next(seq))
    monkeypatch.setattr(pending, "_phones", lambda p: (p,))
    assert pending.resolve_user("t", "+1", "whatsapp") is None
    assert pending.resolve_user("t", "+1", "whatsapp") == {"id": "u1"}
    pending._user_cache.clear()


def test_db_cache_returns_copies(monkeypatch):
    import db
    db._cache_set("projects:p1", {"id": "p1", "name": "a"})
    p = db.get_by_id("projects", "p1")
    p["name"] = "zzz"
    assert db.get_by_id("projects", "p1")["name"] == "a"
    db._cache_invalidate("projects:")


def test_api_responses_are_no_store():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from security.headers import SecurityHeadersMiddleware
    app = FastAPI()
    app.add_middleware(SecurityHeadersMiddleware)

    @app.get("/api/x")
    def _x():
        return {"ok": 1}

    @app.get("/static/y")
    def _y():
        return {"ok": 1}

    c = TestClient(app)
    assert "no-store" in c.get("/api/x").headers["cache-control"]
    assert "cache-control" not in c.get("/static/y").headers
