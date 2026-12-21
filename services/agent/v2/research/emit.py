"""External-grounding entry point — flag-gated, SHADOW-first. Never raises.

`SQ_EXTERNAL_RESEARCH`:
  * off    (default) → no-op. Zero cost, zero customer change.
  * shadow → trigger → (if knowledge-bound) research → validate → persist
             `research_findings` + log `[research] shadow …`. The customer message
             is byte-identical; this is the validation surface (classifier
             precision, citation/entailment integrity, cost) before apply.
  * apply  → (future) the validated recommendation feeds the spec re-draft.

All providers (search/fetch/synth/entail) are INJECTED — defaults are wired lazily
(brave + web_fetch + LLM synth) so importing this module never requires
httpx/litellm. The whole run is bounded by a HARD `asyncio.wait_for` deadline and
the agent's fixed budgets. Total — research must never break a spec.
"""
from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional

from v2.research.agent import ResearchContext, ResearchOutcome, run_research
from v2.research.entail import heuristic_entail
from v2.research.store import persist_research
from v2.research.trigger import decide

DEADLINE = float(os.getenv("SQ_RESEARCH_DEADLINE_SECONDS", "120"))


def mode() -> str:
    return os.getenv("SQ_EXTERNAL_RESEARCH", "off").strip().lower()


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(slots=True)
class Providers:
    search: Callable
    fetch: Callable
    synth: Callable
    entail: Callable = heuristic_entail


async def _default_llm_call(system: str, user: str) -> dict:
    """Prod synthesizer LLM call (lazy imports; never raises ⇒ {} on failure)."""
    try:
        import json as _json

        import litellm

        from claude_runner import _get_litellm_model, model_out_limit
        model, _ = _get_litellm_model("analysis")
        resp = await litellm.acompletion(
            model=model,
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": user}],
            max_tokens=model_out_limit(model), temperature=0,
        )
        txt = resp["choices"][0]["message"]["content"]
        return _json.loads(txt[txt.index("{"):txt.rindex("}") + 1])
    except Exception:
        return {}


def default_providers() -> Providers:
    """Lazy prod wiring (kept out of import path)."""
    from integrations.brave_search import brave_search
    from integrations.web_fetch import fetch_url
    from v2.research.synthesize import make_synth_fn

    async def _search(q):
        return await brave_search(q)

    async def _fetch(u):
        return await fetch_url(u)

    return Providers(search=_search, fetch=_fetch,
                     synth=make_synth_fn(_default_llm_call), entail=heuristic_entail)


async def run_research_shadow(
    *,
    tenant_id: Optional[str],
    spec_ref: Optional[str],
    request_text: str,
    draft: Optional[dict] = None,
    repo_hosts=(),
    providers: Optional[Providers] = None,
    now_iso: Optional[str] = None,
) -> Optional[ResearchOutcome]:
    """Flag-gated research run. Returns the outcome (shadow) or None. Never raises."""
    try:
        m = mode()
        if m == "off":
            return None
        decision = decide(request_text, draft, repo_hosts=repo_hosts)
        if not decision.knowledge_bound:
            return None
        P = providers or default_providers()
        questions = decision.seed_questions or [(request_text or "")[:120]]
        ctx = ResearchContext(questions=questions,
                              current_vendor=decision.current_vendor,
                              repo_hosts=list(repo_hosts))
        outcome = await asyncio.wait_for(
            run_research(ctx, search_fn=P.search, fetch_fn=P.fetch, synth_fn=P.synth,
                         entail_fn=P.entail, now_iso=now_iso or _utcnow_iso()),
            timeout=DEADLINE)
        persist_research(tenant_id, spec_ref, decision, outcome, mode=m)
        v = outcome.validated
        print(f"[research] {m} {spec_ref} kb={decision.knowledge_bound} "
              f"src={decision.source} vendor={decision.current_vendor} "
              f"attempts={outcome.attempts} in_stack={outcome.in_stack} "
              f"valid={v.recommendation_valid} ask={v.must_ask} "
              f"cross={v.crosses_threshold} dropped={len(v.dropped)}", flush=True)
        return outcome
    except Exception:
        return None


__all__ = ["mode", "Providers", "default_providers", "run_research_shadow"]
