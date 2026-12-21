"""External research agent — bounded current-vendor-first orchestration (fakes)."""
from __future__ import annotations

import asyncio

import v2.research.agent as agent
from v2.research.agent import ResearchContext, run_research
from v2.research.schema import Finding, ResearchResult

NOW = "2026-06-28"
AWS = "https://docs.aws.amazon.com/cf"
MS = "https://learn.microsoft.com/cf"
CF = "https://developers.cloudflare.com/saas"


def _run(coro):
    return asyncio.run(coro)


class _Hit:
    def __init__(self, url): self.url = url


class _SearchRes:
    def __init__(self, hits, ok=True): self.ok = ok; self.hits = hits


class _FetchRes:
    def __init__(self, text, ok=True): self.ok = ok; self.text = text


def _search(mapping):
    async def f(query):
        for key, urls in mapping.items():
            if key in query:
                return _SearchRes([_Hit(u) for u in urls])
        return _SearchRes([])
    return f


def _fetch(docs):
    async def f(url):
        return _FetchRes(docs[url]) if url in docs else _FetchRes("", ok=False)
    return f


def _synth(by_scope):
    async def f(questions, fetched, scope):
        r = by_scope(scope) if callable(by_scope) else by_scope
        return r
    return f


_DOCS = {
    AWS: "CloudFront SaaS Manager issues on-demand certs at scale",
    MS: "managed certificate issuance scales to many hostnames",
    CF: "Cloudflare for SaaS handles thousands of custom hostnames",
}


def _instack_result(scope=None):
    return ResearchResult(
        recommended_approach="Use AWS CloudFront SaaS Manager",
        recommended_from_finding_ids=["f1", "f2"],
        findings=[
            Finding("f1", "c", AWS, _DOCS[AWS], "best_practice", source_date="2025-06"),
            Finding("f2", "c", MS, _DOCS[MS], "best_practice", source_date="2025-06"),
        ])


def _cloudflare_result(scope=None):
    return ResearchResult(
        recommended_approach="Adopt Cloudflare for SaaS",
        recommended_from_finding_ids=["f1", "f2"],
        findings=[
            Finding("f1", "c", CF, _DOCS[CF], "best_practice", source_date="2025-06"),
            Finding("f2", "c", MS, _DOCS[MS], "best_practice", source_date="2025-06"),
        ])


def test_in_stack_solution_early_stops():
    agent.MAX_SEARCHES, agent.VENDOR_ATTEMPTS = 6, 3
    ctx = ResearchContext(questions=["scale custom domains"], current_vendor="aws",
                          repo_hosts=["aws.amazon.com"])
    out = _run(run_research(
        ctx, search_fn=_search({"scale custom domains": [AWS, MS]}),
        fetch_fn=_fetch(_DOCS), synth_fn=_synth(_instack_result),
        entail_fn=lambda *_: True, now_iso=NOW))
    assert out.in_stack and out.attempts == 1
    assert out.validated.recommendation_valid
    assert out.validated.recommended_approach == "Use AWS CloudFront SaaS Manager"
    assert "new_vendor" not in out.validated.crosses_threshold


def test_new_vendor_is_not_in_stack_then_proposes():
    agent.MAX_SEARCHES, agent.VENDOR_ATTEMPTS = 6, 1
    ctx = ResearchContext(questions=["scale custom domains"], current_vendor="aws",
                          repo_hosts=["aws.amazon.com"])
    out = _run(run_research(
        ctx, search_fn=_search({"scale custom domains": [CF, MS]}),
        fetch_fn=_fetch(_DOCS), synth_fn=_synth(_cloudflare_result),
        entail_fn=lambda *_: True, now_iso=NOW))
    assert not out.in_stack and out.attempts == 2          # vendor round + open round
    assert "new_vendor" in out.validated.crosses_threshold and out.validated.must_ask


def test_budget_caps_searches():
    agent.MAX_SEARCHES = 1
    agent.VENDOR_ATTEMPTS = 3
    ctx = ResearchContext(questions=["q one", "q two", "q three"], current_vendor="aws",
                          repo_hosts=["aws.amazon.com"])
    out = _run(run_research(
        ctx, search_fn=_search({"q one": [AWS]}), fetch_fn=_fetch(_DOCS),
        synth_fn=_synth(_instack_result), entail_fn=lambda *_: True, now_iso=NOW))
    assert len(out.queries) == 1                            # only 1 search spent total
    agent.MAX_SEARCHES = 6                                  # restore


def test_never_raises_on_search_error():
    agent.MAX_SEARCHES, agent.VENDOR_ATTEMPTS = 6, 3
    async def _boom(q):
        raise RuntimeError("brave down")
    ctx = ResearchContext(questions=["x"], current_vendor=None, repo_hosts=[])
    out = _run(run_research(
        ctx, search_fn=_boom, fetch_fn=_fetch({}),
        synth_fn=_synth(ResearchResult()), entail_fn=lambda *_: True, now_iso=NOW))
    assert out.validated is not None and not out.in_stack  # degraded, no exception


def test_greenfield_no_vendor_proposes_directly():
    agent.MAX_SEARCHES, agent.VENDOR_ATTEMPTS = 6, 3
    ctx = ResearchContext(questions=["add SAML SSO"], current_vendor=None, repo_hosts=[])
    out = _run(run_research(
        ctx, search_fn=_search({"add SAML SSO": [MS, AWS]}), fetch_fn=_fetch(_DOCS),
        synth_fn=_synth(_instack_result), entail_fn=lambda *_: True, now_iso=NOW))
    assert out.attempts == 1 and not out.in_stack          # single open round
