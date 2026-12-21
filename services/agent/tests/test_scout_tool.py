"""test_scout_tool.py — discovery scout sub-agent (A+++ 3.2, 2026-07-19).

The scout is a bounded READ-ONLY sub-LLM digest tool: the main discovery
model delegates a focused investigation; the scout runs the named
searches + file reads through the SAME per-project read-only closures,
makes exactly ONE cheap LLM call (classification chain, max_tokens=2000)
and returns only the digest. Pins:

1. Flag semantics — `scout_tool` maps "discovery" → on, EVERYTHING else
   (including truthy booleans) → off. Default off.
2. Flag-off = tool absent from the offered tool list + no gateway runner
   (zero behavior change; a scout call would be gateway-blocked).
3. Flag-on wiring — schema appended, runner attached to the gateway.
4. Read-only enforcement — SCOUT_ALLOWED_TOOLS ⊆ READ_ONLY_TOOLS and
   `_resolve_read_only_tool` refuses a write tool even when the raw
   per-project pool contains one.
5. Bounded reads/searches — ≤ SCOUT_MAX_READS reads, ≤ SCOUT_MAX_SEARCHES
   searches per invocation regardless of how many the model asks for.
6. Digest truncation — result never exceeds SCOUT_DIGEST_MAX_CHARS even
   when the provider ignores max_tokens.
7. Metering — the one LLM call flows through the explicit-charge path
   inside cost.context.scope(stage="scout").
8. Fail-open — errors inside the scout (and inside the runner, at the
   gateway) come back as "scout error: ..." tool-result strings; the
   loop never sees a raise.
9. Wiring invariants — agent.py offers via scout.maybe_offer_scout_tool;
   tool_gateway.py dispatches SCOUT_TOOL_NAME to scout_runner.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from v2.agents.discovery import scout
from v2.agents.discovery.models import DiscoverySessionState, WorkspaceProject
from v2.agents.discovery.tool_gateway import (
    READ_ONLY_TOOLS,
    SCOUT_TOOL_NAME,
    DiscoveryToolGateway,
)

_AGENT_ROOT = Path(__file__).parent.parent


# ── Fixtures / fakes ─────────────────────────────────────────────────

class FakeTool:
    def __init__(self, name: str, response: str = "data"):
        self.name = name
        self._response = response
        self.calls: list[dict] = []

    def invoke(self, args: dict) -> str:
        self.calls.append(dict(args))
        return self._response


def _mk_state(pids=("proj_a",), budget=10):
    return DiscoverySessionState(
        workspace_projects=[WorkspaceProject(id=p) for p in pids],
        tool_budget=budget,
    )


def _mk_gateway(pids=("proj_a",), extra_tools=(), scout_runner=None):
    read = FakeTool(
        "read_full_file", "   1 | def login():\n   2 |     return ok\n"
    )
    search = FakeTool("search_codebase", "📄 src/auth/login.py:30 def login")
    pool = {t.name: t for t in (read, search, *extra_tools)}
    gw = DiscoveryToolGateway(
        tools=[read, search],
        state=_mk_state(pids),
        project_default_repos={p: "repo1" for p in pids},
        project_tools={p: dict(pool) for p in pids},
        scout_runner=scout_runner,
    )
    return gw, read, search


def _fake_resp(content: str):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
    )


def _patch_llm(monkeypatch, content="ANSWER: fine\nGAPS: none"):
    """Patch the model resolution + the LLM seam; returns the seam's
    captured kwargs list."""
    import claude_runner

    monkeypatch.setattr(
        claude_runner, "_get_litellm_model",
        lambda task_type="execution": ("openai/fake-cheap", "fake"),
    )
    captured: list[dict] = []

    async def _fake_acompletion(**kwargs):
        captured.append(kwargs)
        return _fake_resp(content)

    monkeypatch.setattr(scout, "_acompletion", _fake_acompletion)
    return captured


def _patch_charge(monkeypatch):
    """No-op the explicit-charge writer, recording the billing stage
    that was active at charge time."""
    import cost.explicit_charge as ec
    from cost import context as cost_ctx

    charges: list[dict] = []

    def _fake_charge_completion(*, kwargs, resp, latency_ms=None, **_kw):
        charges.append({
            "stage": cost_ctx.get().stage,
            "model": kwargs.get("model"),
            "max_tokens": kwargs.get("max_tokens"),
        })

    monkeypatch.setattr(ec, "charge_completion", _fake_charge_completion)
    return charges


def _scout_call(args: dict, call_id="tc1"):
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(
            name=SCOUT_TOOL_NAME, arguments=json.dumps(args),
        ),
    )


# ── 1+2: flag semantics / flag-off = tool absent ─────────────────────

def test_scout_mode_default_off(monkeypatch):
    import flags
    monkeypatch.setattr(
        flags, "get",
        lambda key, tenant_id=None, user_id=None, default=None, parse_json=False: default,
    )
    assert scout.scout_mode("t1") == "off"


def test_scout_mode_only_discovery_enables(monkeypatch):
    import flags
    for raw, expected in [
        ("discovery", "discovery"),
        ("DISCOVERY ", "discovery"),
        ("off", "off"),
        ("on", "off"),       # truthy boolean is NOT a valid mode
        ("true", "off"),
        ("execution", "off"),
        ("", "off"),
        (None, "off"),
    ]:
        monkeypatch.setattr(
            flags, "get",
            lambda key, tenant_id=None, user_id=None, default=None,
            parse_json=False, _raw=raw: _raw,
        )
        assert scout.scout_mode("t1") == expected, raw


def test_scout_mode_flag_lookup_failure_is_off(monkeypatch):
    import flags

    def _boom(*a, **kw):
        raise RuntimeError("flags service down")

    monkeypatch.setattr(flags, "get", _boom)
    assert scout.scout_mode("t1") == "off"


def test_flag_off_tool_not_offered(monkeypatch):
    monkeypatch.setattr(scout, "scout_mode", lambda tid="": "off")
    gw, _, _ = _mk_gateway()
    agent = SimpleNamespace(
        _tenant_workspace_ids=lambda: ("t1", "w1"), projects=[],
    )
    tools = [{"type": "function", "function": {"name": "read_file"}}]
    out = scout.maybe_offer_scout_tool(
        gateway=gw, agent=agent, litellm_tools=tools,
    )
    assert out == tools
    assert not any(
        t.get("function", {}).get("name") == SCOUT_TOOL_NAME for t in out
    )
    assert gw.scout_runner is None


def test_flag_off_gateway_blocks_scout_call():
    """Even if a model hallucinates a scout call with no runner wired,
    the gateway blocks it like any non-read-only tool — no raise."""
    gw, _, _ = _mk_gateway(scout_runner=None)
    msgs = asyncio.run(gw.run_batch([_scout_call({"question": "q"})]))
    assert len(msgs) == 1
    assert "blocked non-read-only tool: scout" in msgs[0]["content"]


# ── 3: flag-on wiring ────────────────────────────────────────────────

def test_flag_on_offers_schema_and_attaches_runner(monkeypatch):
    monkeypatch.setattr(scout, "scout_mode", lambda tid="": "discovery")
    gw, _, _ = _mk_gateway()
    agent = SimpleNamespace(
        _tenant_workspace_ids=lambda: ("t1", "w1"),
        projects=[WorkspaceProject(id="proj_a")],
    )
    tools = [{"type": "function", "function": {"name": "read_file"}}]
    out = scout.maybe_offer_scout_tool(
        gateway=gw, agent=agent, litellm_tools=tools,
    )
    names = [t["function"]["name"] for t in out]
    assert names == ["read_file", SCOUT_TOOL_NAME]
    assert gw.scout_runner is not None
    assert callable(gw.scout_runner)
    # Schema is the OpenAI function shape the loop feeds litellm.
    assert scout.SCOUT_TOOL_SCHEMA["type"] == "function"
    assert (
        scout.SCOUT_TOOL_SCHEMA["function"]["parameters"]["required"]
        == ["question"]
    )


def test_flag_on_wiring_failure_falls_open(monkeypatch):
    """A broken agent object can't kill discovery — the offer helper
    swallows (and logs) and returns the tool list unchanged."""
    monkeypatch.setattr(scout, "scout_mode", lambda tid="": "discovery")
    gw, _, _ = _mk_gateway()

    class _BrokenAgent:
        def _tenant_workspace_ids(self):
            raise RuntimeError("boom")

    tools = [{"type": "function", "function": {"name": "read_file"}}]
    out = scout.maybe_offer_scout_tool(
        gateway=gw, agent=_BrokenAgent(), litellm_tools=tools,
    )
    assert out == tools
    assert gw.scout_runner is None


# ── 4: read-only enforcement ─────────────────────────────────────────

def test_scout_allowlist_is_subset_of_read_only_tools():
    assert scout.SCOUT_ALLOWED_TOOLS <= READ_ONLY_TOOLS
    for forbidden in ("write_file", "edit_file", "delete_file", "run_command"):
        assert forbidden not in scout.SCOUT_ALLOWED_TOOLS


def test_scout_cannot_resolve_write_tool_even_when_pool_has_one():
    write = FakeTool("write_file", "wrote!")
    gw, _, _ = _mk_gateway(extra_tools=(write,))
    # The raw per-project pool DOES contain the write tool (V1 pools do).
    assert "write_file" in gw.project_tools["proj_a"]
    # The scout's resolver refuses it — read-only by construction.
    assert scout._resolve_read_only_tool(gw, "write_file", "proj_a") is None
    # And resolves an allowlisted read tool fine.
    assert scout._resolve_read_only_tool(gw, "read_full_file", "proj_a") is not None


def test_scout_run_never_invokes_write_tool(monkeypatch):
    write = FakeTool("write_file", "wrote!")
    gw, read, search = _mk_gateway(extra_tools=(write,))
    _patch_llm(monkeypatch)
    _patch_charge(monkeypatch)
    digest = asyncio.run(scout.run_scout(
        args={
            "question": "map the login flow",
            "project_id": "proj_a",
            "paths": ["src/auth/login.py"],
            "search_queries": ["login"],
        },
        gateway=gw,
        projects=[WorkspaceProject(id="proj_a")],
    ))
    assert not digest.startswith("scout error:")
    assert write.calls == []
    assert len(read.calls) == 1
    assert len(search.calls) == 1


# ── 5: bounded reads / searches ──────────────────────────────────────

def test_scout_caps_reads_and_searches(monkeypatch):
    gw, read, search = _mk_gateway()
    _patch_llm(monkeypatch)
    _patch_charge(monkeypatch)
    digest = asyncio.run(scout.run_scout(
        args={
            "question": "survey everything",
            "project_id": "proj_a",
            "paths": [f"src/file_{i}.py" for i in range(40)],
            "search_queries": [f"term{i}" for i in range(12)],
        },
        gateway=gw,
        projects=[WorkspaceProject(id="proj_a")],
    ))
    assert not digest.startswith("scout error:")
    assert len(read.calls) == scout.SCOUT_MAX_READS
    assert len(search.calls) == scout.SCOUT_MAX_SEARCHES
    assert f"files_read={scout.SCOUT_MAX_READS}" in digest


def test_scout_requires_question_and_targets(monkeypatch):
    gw, _, _ = _mk_gateway()
    _patch_llm(monkeypatch)
    _patch_charge(monkeypatch)
    no_q = asyncio.run(scout.run_scout(
        args={"paths": ["a.py"]}, gateway=gw, projects=[],
    ))
    assert no_q.startswith("scout error:")
    no_targets = asyncio.run(scout.run_scout(
        args={"question": "q"}, gateway=gw, projects=[],
    ))
    assert no_targets.startswith("scout error:")


# ── 6: digest truncation ─────────────────────────────────────────────

def test_digest_truncated_at_char_cap(monkeypatch):
    gw, _, _ = _mk_gateway()
    _patch_llm(monkeypatch, content="X" * (scout.SCOUT_DIGEST_MAX_CHARS * 3))
    _patch_charge(monkeypatch)
    digest = asyncio.run(scout.run_scout(
        args={"question": "q", "project_id": "proj_a", "paths": ["a.py"]},
        gateway=gw,
        projects=[],
    ))
    assert len(digest) <= scout.SCOUT_DIGEST_MAX_CHARS
    assert digest.endswith("[scout digest truncated at cap]")


def test_llm_call_carries_2000_token_cap(monkeypatch):
    gw, _, _ = _mk_gateway()
    captured = _patch_llm(monkeypatch)
    _patch_charge(monkeypatch)
    asyncio.run(scout.run_scout(
        args={"question": "q", "project_id": "proj_a", "paths": ["a.py"]},
        gateway=gw,
        projects=[],
    ))
    assert len(captured) == 1, "exactly ONE LLM call per scout invocation"
    assert captured[0]["max_tokens"] == scout.SCOUT_DIGEST_MAX_TOKENS == 2000


# ── 7: metering ──────────────────────────────────────────────────────

def test_scout_call_metered_with_stage_scout(monkeypatch):
    gw, _, _ = _mk_gateway()
    _patch_llm(monkeypatch)
    charges = _patch_charge(monkeypatch)
    asyncio.run(scout.run_scout(
        args={"question": "q", "project_id": "proj_a", "paths": ["a.py"]},
        gateway=gw,
        projects=[],
    ))
    assert len(charges) == 1
    assert charges[0]["stage"] == "scout"
    assert charges[0]["model"] == "openai/fake-cheap"
    assert charges[0]["max_tokens"] == 2000


def test_scout_scope_merges_with_parent_context(monkeypatch):
    """stage flips to 'scout' for the sub-call but the parent discovery
    scope's tenant/spec attribution carries over — admin cost views see
    scout spend under the same spec."""
    from cost import context as cost_ctx

    gw, _, _ = _mk_gateway()
    _patch_llm(monkeypatch)

    seen: list[tuple] = []

    import cost.explicit_charge as ec

    def _capture(*, kwargs, resp, latency_ms=None, **_kw):
        ctx = cost_ctx.get()
        seen.append((ctx.stage, ctx.tenant_id, ctx.spec_id))

    monkeypatch.setattr(ec, "charge_completion", _capture)

    async def _in_discovery_scope():
        with cost_ctx.scope(stage="discovery", tenant_id="t9", spec_id="spec9"):
            return await scout.run_scout(
                args={"question": "q", "project_id": "proj_a", "paths": ["a.py"]},
                gateway=gw,
                projects=[],
            )

    asyncio.run(_in_discovery_scope())
    assert seen == [("scout", "t9", "spec9")]


# ── 8: fail-open ─────────────────────────────────────────────────────

def test_llm_failure_returns_error_string_one_attempt_only(monkeypatch):
    import claude_runner

    gw, _, _ = _mk_gateway()
    monkeypatch.setattr(
        claude_runner, "_get_litellm_model",
        lambda task_type="execution": ("openai/fake-cheap", "fake"),
    )
    attempts: list[int] = []

    async def _boom(**kwargs):
        attempts.append(1)
        raise RuntimeError("503 upstream sad")

    monkeypatch.setattr(scout, "_acompletion", _boom)
    _patch_charge(monkeypatch)
    digest = asyncio.run(scout.run_scout(
        args={"question": "q", "project_id": "proj_a", "paths": ["a.py"]},
        gateway=gw,
        projects=[],
    ))
    assert digest.startswith("scout error:")
    assert len(attempts) == 1, "no fallback chain walk — bounded-cost contract"


def test_unexpected_exception_never_raises(monkeypatch):
    """Even a broken gateway (attribute errors deep inside) comes back
    as a tool-result string."""
    digest = asyncio.run(scout.run_scout(
        args={"question": "q", "paths": ["a.py"]},
        gateway=object(),  # no .state / .project_tools — will explode inside
        projects=[],
    ))
    assert isinstance(digest, str)
    assert digest.startswith("scout error:")


def test_gateway_dispatch_fail_open_and_budget_count():
    async def _bad_runner(args):
        raise RuntimeError("runner exploded")

    gw, _, _ = _mk_gateway(scout_runner=_bad_runner)
    msgs = asyncio.run(gw.run_batch([_scout_call({"question": "q"})]))
    assert len(msgs) == 1
    assert msgs[0]["content"].startswith("scout error:")
    assert gw.state.tool_calls_made == 1  # scout counts against the budget


def test_gateway_dispatch_returns_digest_and_harvests_paths():
    async def _runner(args):
        assert args["question"] == "map it"
        return "SCOUT DIGEST\nKEY FILES: src/auth/login.py — the entrypoint"

    gw, _, _ = _mk_gateway(scout_runner=_runner)
    msgs = asyncio.run(gw.run_batch([_scout_call({"question": "map it"})]))
    assert len(msgs) == 1
    assert msgs[0]["name"] == SCOUT_TOOL_NAME
    assert "SCOUT DIGEST" in msgs[0]["content"]
    # Digest-cited paths are grounded for the report validator, same
    # rule as grep-surfaced paths.
    assert "src/auth/login.py" in gw.state.searched_file_paths


def test_gateway_budget_exhaustion_stubs_scout_calls():
    async def _runner(args):
        return "SCOUT DIGEST"

    gw, _, _ = _mk_gateway(scout_runner=_runner)
    gw.state.tool_calls_made = gw.state.tool_budget  # exhausted
    msgs = asyncio.run(gw.run_batch([_scout_call({"question": "q"})]))
    assert "tool budget exhausted" in msgs[0]["content"]


# ── 9: wiring invariants (source-level, submit-tool test style) ──────

def _read(rel_path: str) -> str:
    return (_AGENT_ROOT / rel_path).read_text()


def test_agent_offers_scout_via_flag_gated_helper():
    src = _read("v2/agents/discovery/agent.py")
    assert "maybe_offer_scout_tool" in src
    assert "from .scout import maybe_offer_scout_tool" in src


def test_gateway_dispatches_scout_to_runner():
    src = _read("v2/agents/discovery/tool_gateway.py")
    assert "SCOUT_TOOL_NAME = \"scout\"" in src
    assert "self.scout_runner" in src
    # Dispatch is conditional on a wired runner — flag-off keeps the
    # blocked-tool behavior byte-identical.
    assert "name == SCOUT_TOOL_NAME and self.scout_runner is not None" in src


def test_scout_llm_rides_classification_stage():
    """The scout resolves its model through the existing cheap
    `classification` stage chain — no new stage invented."""
    src = _read("v2/agents/discovery/scout.py")
    assert '_get_litellm_model("classification")' in src
