"""2026-10-16 — observation no-op reclassify (founder: fix SquadCode's classification).

Acme spec_4d02c952: a step that merely DESCRIBED current/already-correct behavior
("the MCP server currently returns 401 + WWW-Authenticate on an unauthenticated GET")
hard-failed as planner_emitted_empty_plan → the customer saw "⚠️ did not fully succeed —
on our side". A conservative LLM judge reclassifies ONLY a confident observation to a
benign no-change; a real missed change stays VISIBLE.

Loads the module directly on py3.9 (the v2 package chain can't import there) with the
one v2 dependency + observability stubbed; imports normally in CI.
"""
from __future__ import annotations

import asyncio

try:
    from v2 import planner_block_noop as M
except Exception:  # noqa: BLE001 — py3.9 local: v2 package chain can't import (PEP-604)
    # Load the module file directly. Only the ONE v2 submodule it imports needs a stub
    # (observability imports fine on 3.9). SAVE + RESTORE sys.modules so stubbing the v2
    # package tree does NOT leak into other tests in the session (they'd break on it).
    import importlib.util
    import os
    import sys
    import types

    def _ie(e):
        e = (e or "").lower()
        return ("planner_emitted_empty_plan" in e or "empty machine_plan" in e
                or "machine_plan has no files" in e)

    _stub_names = ("v2", "v2.agents", "v2.agents.planning",
                   "v2.agents.planning.empty_plan_corrective")
    _saved = {_n: sys.modules.get(_n) for _n in _stub_names}
    try:
        for _n in ("v2", "v2.agents", "v2.agents.planning"):
            sys.modules[_n] = types.ModuleType(_n)
        _ec = types.ModuleType("v2.agents.planning.empty_plan_corrective")
        _ec.is_empty_plan_error = _ie  # type: ignore
        sys.modules["v2.agents.planning.empty_plan_corrective"] = _ec
        _AGENT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        _spec = importlib.util.spec_from_file_location(
            "planner_block_noop_ut", os.path.join(_AGENT, "v2", "planner_block_noop.py"))
        M = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(M)  # M captures is_empty_plan_error now
    finally:
        for _n, _v in _saved.items():  # restore — don't pollute the session
            if _v is None:
                sys.modules.pop(_n, None)
            else:
                sys.modules[_n] = _v


EMPTY = "planner_emitted_empty_plan: machine_plan has no files"


def test_is_candidate():
    assert M.is_candidate({"ok": False, "error": EMPTY, "pr_url": ""}) is True
    # shipped a PR → not a candidate
    assert M.is_candidate({"ok": False, "error": EMPTY, "pr_url": "http://x/pr/1"}) is False
    # succeeded → not a candidate
    assert M.is_candidate({"ok": True, "error": EMPTY}) is False
    # a prose planner block (not a TRUE empty plan) → NOT a candidate (stays a real gap)
    assert M.is_candidate({"ok": False, "error": "planner blocked: couldn't confirm file"}) is False
    assert M.is_candidate("not a dict") is False


def test_build_judge_prompt_is_conservative():
    s, u = M.build_judge_prompt(title="the server currently returns 401", detail="d")
    assert "no_change" in s and "change_missing" in s
    assert "CONSERVATIVE" in s or "conservative" in s
    assert "HIDES" in s or "hide" in s.lower()  # the anti-laundering instruction
    assert "currently returns 401" in u


def test_parse_verdict_defaults_to_visible_failure():
    assert M.parse_verdict({"verdict": "no_change"}) == M.NO_CHANGE
    assert M.parse_verdict({"verdict": "change_missing"}) == M.CHANGE_MISSING
    assert M.parse_verdict({"verdict": "unsure"}) == M.UNSURE
    # unknown / garbage → change_missing (never silently a no-change)
    assert M.parse_verdict({"verdict": "banana"}) == M.CHANGE_MISSING
    assert M.parse_verdict("not a dict") == M.CHANGE_MISSING
    assert M.parse_verdict({}) == M.CHANGE_MISSING


def _llm(verdict):
    async def _c(system, user):
        return {"verdict": verdict, "reason": "x"}
    return _c


def _run(coro):
    return asyncio.run(coro)  # fresh loop each call — works on 3.9 + CI's 3.11


def test_no_change_softens_only_on_on(monkeypatch):
    inp = [{"title": "the MCP server currently returns 401 + WWW-Authenticate"}]
    out = [{"ok": False, "error": EMPTY, "pr_url": ""}]
    n = _run(M.reclassify_observation_noops(inp, out, _llm("no_change")))
    assert n == 1
    assert out[0]["ok"] is True and out[0]["no_diff"] is True
    assert out[0]["no_changes"] is True and out[0]["error"] == ""
    assert "observation_noop" in out[0]["planner_block_noop"]


def test_change_missing_stays_visible(monkeypatch):
    out = [{"ok": False, "error": EMPTY, "pr_url": ""}]
    n = _run(M.reclassify_observation_noops([{"title": "add a /balance endpoint"}], out, _llm("change_missing")))
    assert n == 0 and out[0]["ok"] is False  # a real miss stays a failure


def test_unsure_stays_visible(monkeypatch):
    out = [{"ok": False, "error": EMPTY, "pr_url": ""}]
    n = _run(M.reclassify_observation_noops([{"title": "something"}], out, _llm("unsure")))
    assert n == 0 and out[0]["ok"] is False


def test_non_candidate_untouched(monkeypatch):
    out = [{"ok": False, "error": EMPTY, "pr_url": "http://x/pr/9"}]  # has a PR
    n = _run(M.reclassify_observation_noops([{"title": "x"}], out, _llm("no_change")))
    assert n == 0 and out[0]["ok"] is False


def test_llm_error_defaults_to_visible(monkeypatch):

    async def _err(system, user):
        raise RuntimeError("llm down")
    out = [{"ok": False, "error": EMPTY, "pr_url": ""}]
    n = _run(M.reclassify_observation_noops([{"title": "x"}], out, _err))
    assert n == 0 and out[0]["ok"] is False  # never softens on judge error
