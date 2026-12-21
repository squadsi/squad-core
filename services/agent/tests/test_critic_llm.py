"""Tests for the adversarial critic PANEL (S2) — pure aggregation + the panel
run with a fake LLM. No network, no model.
"""
from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from v2 import critic_llm as cl  # noqa: E402


def _run(coro):
    return asyncio.run(coro)


def test_prompt_is_adversarial_and_carries_context():
    s, u = cl.build_critic_prompt(criteria="C1: foo works", diff_summary="+ fix",
                                  redgreen_summary="inconclusive", lens=cl.LENSES[0])
    assert "REFUTE" in s and "NOT PROVEN" in s.upper()
    assert "C1: foo works" in u and "red_baseline" in u and "+ fix" in u


def test_normalize_defaults_to_unverified():
    assert cl.normalize_verdict({"verdict": "confirmed"})["verdict"] == "confirmed"
    assert cl.normalize_verdict({"verdict": "garbage"})["verdict"] == "unverified"
    assert cl.normalize_verdict("not a dict")["verdict"] == "unverified"
    assert cl.normalize_verdict({"verdict": "refuted", "test_that_would_prove": "t"})["test_hint"] == "t"


def test_aggregate_conservative():
    C = {"verdict": "confirmed"}
    R = {"verdict": "refuted"}
    U = {"verdict": "unverified"}
    assert cl.aggregate([C, C, C])["verdict"] == "confirmed"       # unanimous
    assert cl.aggregate([C, C, U])["verdict"] == "confirmed"       # majority, no refute
    assert cl.aggregate([C, C, R])["verdict"] == "refuted"         # one refute sinks it
    assert cl.aggregate([C, U, U])["verdict"] == "unverified"      # no majority
    assert cl.aggregate([U, U, U])["verdict"] == "unverified"
    assert cl.aggregate([C, R])["verdict"] == "refuted"            # tie refuted>=confirmed


def test_aggregate_collects_hints():
    vs = [{"verdict": "unverified", "test_that_would_prove": "add a RED test for /x"},
          {"verdict": "unverified"}]
    assert "add a RED test for /x" in cl.aggregate(vs)["missing_test_hints"]


# ── panel with a fake LLM ─────────────────────────────────────────────────
def _fake_llm(per_lens):
    async def call(system, user):
        for key, verdict in per_lens.items():
            if f"LENS — {key}" in user:
                return {"verdict": verdict, "reason": f"{key} says {verdict}"}
        return {"verdict": "unverified"}
    return call


def test_panel_all_unverified_is_unverified():
    call = _fake_llm({"red_baseline": "unverified", "addresses_intent": "unverified",
                      "discriminator": "unverified"})
    res = _run(cl.run_panel({"criteria": "c", "diff_summary": "d", "redgreen_summary": "r"}, call))
    assert res["verdict"] == "unverified" and res["n"] == 3


def test_panel_one_refute_sinks_it():
    call = _fake_llm({"red_baseline": "confirmed", "addresses_intent": "confirmed",
                      "discriminator": "refuted"})
    res = _run(cl.run_panel({"criteria": "c", "diff_summary": "d", "redgreen_summary": "r"}, call))
    assert res["verdict"] == "refuted"


def test_panel_proven_when_majority_and_no_refute():
    call = _fake_llm({"red_baseline": "confirmed", "addresses_intent": "confirmed",
                      "discriminator": "unverified"})
    res = _run(cl.run_panel({"criteria": "c", "diff_summary": "d", "redgreen_summary": "r"}, call))
    assert res["verdict"] == "confirmed"


# ── shadow gate: only on S1-unverified, only when enabled ─────────────────
def test_shadow_skips_when_off(monkeypatch):
    r = _run(cl.shadow_judge(spec_ctx={"spec_id": "s"}, s1_verdict="unverified",
                             call_llm=_fake_llm({})))
    assert r is None


def test_shadow_skips_when_s1_already_proven(monkeypatch):
    called = {"n": 0}

    async def call(s, u):
        called["n"] += 1
        return {"verdict": "unverified"}

    r = _run(cl.shadow_judge(spec_ctx={"spec_id": "s"}, s1_verdict="confirmed", call_llm=call))
    assert r is None and called["n"] == 0        # no LLM spent on an already-proven spec
