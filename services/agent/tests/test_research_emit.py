"""Flag-gated research entry point — off=no-op, shadow=run+persist, never raises."""
from __future__ import annotations

import asyncio
import os

from v2.research.emit import Providers, run_research_shadow
from v2.research.schema import Finding, ResearchResult

NOW = "2026-06-28"
AWS = "https://docs.aws.amazon.com/x"


class _Hit:
    def __init__(self, url): self.url = url


class _SR:
    def __init__(self, hits): self.ok = True; self.hits = hits


class _FR:
    def __init__(self, text): self.ok = True; self.text = text


class _Env:
    def __init__(self, val): self.val = val

    def __enter__(self):
        self.prev = os.environ.get("SQ_EXTERNAL_RESEARCH")
        if self.val is None:
            os.environ.pop("SQ_EXTERNAL_RESEARCH", None)
        else:
            os.environ["SQ_EXTERNAL_RESEARCH"] = self.val

    def __exit__(self, *a):
        if self.prev is None:
            os.environ.pop("SQ_EXTERNAL_RESEARCH", None)
        else:
            os.environ["SQ_EXTERNAL_RESEARCH"] = self.prev


def _providers(calls):
    async def search(q):
        calls.append(("search", q))
        return _SR([_Hit(AWS)])

    async def fetch(u):
        calls.append(("fetch", u))
        return _FR("SaaS Manager issues on-demand certificates at scale")

    async def synth(questions, fetched, scope):
        calls.append(("synth", scope))
        return ResearchResult(
            recommended_approach="Use AWS CloudFront SaaS Manager",
            recommended_from_finding_ids=["f1"],
            findings=[Finding("f1", "SaaS Manager issues certs at scale", AWS,
                              "SaaS Manager issues on-demand certificates at scale",
                              "best_practice", source_date="2025-06")])

    return Providers(search=search, fetch=fetch, synth=synth)


def test_off_is_hard_noop():
    calls = []
    with _Env(None):
        out = asyncio.run(run_research_shadow(
            tenant_id="t", spec_ref="S", request_text="Add SAML SSO",
            providers=_providers(calls), now_iso=NOW))
    assert out is None and calls == []


def test_not_knowledge_bound_skips_research():
    calls = []
    with _Env("shadow"):
        out = asyncio.run(run_research_shadow(
            tenant_id="t", spec_ref="S", request_text="change the button color",
            providers=_providers(calls), now_iso=NOW))
    assert out is None and calls == []          # trigger didn't fire ⇒ no search


def test_shadow_runs_and_returns_outcome():
    calls = []
    with _Env("shadow"):
        out = asyncio.run(run_research_shadow(
            tenant_id="t", spec_ref="S-1", request_text="Add SAML SSO login",
            repo_hosts=["aws.amazon.com"], providers=_providers(calls), now_iso=NOW))
    assert out is not None
    assert any(c[0] == "search" for c in calls) and any(c[0] == "synth" for c in calls)


def test_pipeline_wiring_is_safe():
    """Source-pin: the spec_orchestrator call is env-gated, after the draft,
    fire-and-forget, and guarded — so default (off) is a literal no-op."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[1]
           / "v2/orchestration/spec_orchestrator.py").read_text()
    i_parsed = src.index('parsed = result.get("parsed")')
    i_call = src.index("run_research_shadow(")
    assert i_call > i_parsed, "research must run AFTER the draft (parsed)"
    block = src[i_parsed:i_call + 200]
    assert 'os.getenv("SQ_EXTERNAL_RESEARCH"' in block   # env-gated before import
    assert "asyncio.create_task(" in block               # fire-and-forget (no spec delay)
    assert "try:" in block and "except Exception:" in block


def test_never_raises_on_provider_explosion():
    async def boom_search(q):
        raise RuntimeError("brave down")
    P = Providers(search=boom_search, fetch=boom_search, synth=boom_search)
    with _Env("shadow"):
        out = asyncio.run(run_research_shadow(
            tenant_id="t", spec_ref="S", request_text="integrate Stripe webhooks",
            providers=P, now_iso=NOW))
    # agent swallows per-scope errors → an outcome (degraded), no exception
    assert out is None or out.validated is not None
