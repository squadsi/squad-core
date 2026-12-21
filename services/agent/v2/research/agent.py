"""External research agent — bounded orchestrator (current-vendor-first).

Flow: for each research question, SEARCH (Brave) → fetch the top authoritative
hits → hand the fetched docs to a synthesizer (LLM) that returns a cited
`ResearchResult` → VALIDATE (truth-not-transcription). Tries the customer's CURRENT
vendor first (up to N rounds); only if no validated in-stack solution emerges does
it widen to a proposal that may introduce a new vendor (which then ships inside the
customer-approved plan — never auto-committed). See EXTERNAL_RESEARCH_PLAN §3/§7.

ALL side effects are INJECTED (search_fn / fetch_fn / synth_fn / entail_fn / now_iso)
so this module is fully unit-testable without Brave, the network, or an LLM. The
prod adapter wires the real providers + the hard `asyncio.wait_for` deadline +
`cost.context.scope(stage="research")`. Bounded by fixed budgets — NO self-extension
(it spends real money on the open internet). Never raises.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

from v2.research.schema import OFFICIAL_DOCS_ALLOWLIST, ResearchResult, ValidatedResearch, etld1
from v2.research.validator import validate

# budgets (ops-env). NO max-extensions: a fixed ceiling, period.
MAX_SEARCHES = 6
MAX_FETCHES = 8
FETCH_PER_QUERY = 2
VENDOR_ATTEMPTS = 3

# search_fn(query) -> object with `.ok` and `.hits` (each hit has `.url`)
SearchFn = Callable[[str], Awaitable]
# fetch_fn(url) -> object with `.ok`, `.text`
FetchFn = Callable[[str], Awaitable]
# synth_fn(questions, fetched: dict[url,text], scope) -> ResearchResult
SynthFn = Callable[[list, dict, str], Awaitable]
EntailFn = Callable[[str, str], bool]


@dataclass(slots=True)
class ResearchContext:
    questions: list = field(default_factory=list)
    current_vendor: Optional[str] = None     # e.g. "aws" (detected from repo)
    repo_hosts: list = field(default_factory=list)


@dataclass(slots=True)
class ResearchOutcome:
    validated: ValidatedResearch
    queries: list = field(default_factory=list)
    sources_fetched: list = field(default_factory=list)
    attempts: int = 0
    in_stack: bool = False
    notes: str = ""


def _rank_hits(hits: list) -> list:
    """Authoritative-first: allowlisted-domain hits before the rest."""
    allow, rest = [], []
    for h in hits:
        (allow if etld1(getattr(h, "url", "")) in OFFICIAL_DOCS_ALLOWLIST else rest).append(h)
    return allow + rest


async def _gather(
    questions: list, vendor_prefix: str, *, search_fn: SearchFn, fetch_fn: FetchFn,
    budget: dict,
) -> tuple[dict, list, list]:
    """Search each question + fetch top authoritative hits, within the shared
    search/fetch budget. Returns (fetched{url:text}, queries[], sources[])."""
    fetched: dict = {}
    queries: list = []
    sources: list = []
    seen_urls: set = set()
    for q in questions:
        if budget["searches"] <= 0:
            break
        query = f"{vendor_prefix} {q}".strip()
        queries.append(query)
        budget["searches"] -= 1
        try:
            res = await search_fn(query)
        except Exception:
            continue
        if not getattr(res, "ok", False):
            continue
        picked = 0
        for hit in _rank_hits(getattr(res, "hits", []) or []):
            if picked >= FETCH_PER_QUERY or budget["fetches"] <= 0:
                break
            url = getattr(hit, "url", "")
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            budget["fetches"] -= 1
            try:
                fr = await fetch_fn(url)
            except Exception:
                continue
            if getattr(fr, "ok", False) and getattr(fr, "text", ""):
                fetched[url] = fr.text
                sources.append(url)
                picked += 1
    return fetched, queries, sources


async def run_research(
    ctx: ResearchContext,
    *,
    search_fn: SearchFn,
    fetch_fn: FetchFn,
    synth_fn: SynthFn,
    entail_fn: EntailFn,
    now_iso: str,
) -> ResearchOutcome:
    """Run the bounded, current-vendor-first research loop. Never raises."""
    budget = {"searches": MAX_SEARCHES, "fetches": MAX_FETCHES}
    all_queries: list = []
    all_sources: list = []
    last: Optional[ValidatedResearch] = None
    attempts = 0

    # scopes: up to N vendor-scoped rounds (early-stop on a valid in-stack
    # solution), then one OPEN round that may propose a new vendor.
    scopes: list = []
    if ctx.current_vendor:
        scopes += [(ctx.current_vendor, "in_stack")] * max(1, VENDOR_ATTEMPTS)
    scopes += [("", "open")]

    for vendor_prefix, scope in scopes:
        if budget["searches"] <= 0 and last is not None:
            break
        attempts += 1
        try:
            fetched, queries, sources = await _gather(
                ctx.questions, vendor_prefix,
                search_fn=search_fn, fetch_fn=fetch_fn, budget=budget)
            all_queries += queries
            all_sources += sources
            raw: ResearchResult = await synth_fn(ctx.questions, fetched, scope)
            v = validate(raw, fetched, entail_fn=entail_fn, now_iso=now_iso,
                         repo_hosts=ctx.repo_hosts)
        except Exception:
            continue
        last = v
        in_stack = (scope == "in_stack" and v.recommendation_valid
                    and "new_vendor" not in v.crosses_threshold)
        if in_stack:
            return ResearchOutcome(
                validated=v, queries=all_queries, sources_fetched=all_sources,
                attempts=attempts, in_stack=True, notes="valid in-stack solution")

    if last is None:
        last = ValidatedResearch(must_ask=True)
    return ResearchOutcome(
        validated=last, queries=all_queries, sources_fetched=all_sources,
        attempts=attempts, in_stack=False,
        notes="proposal (no in-stack solution)" if ctx.current_vendor else "proposal")


__all__ = ["ResearchContext", "ResearchOutcome", "run_research"]
