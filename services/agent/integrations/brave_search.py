"""Brave Search API client — the research agent's discovery primitive.

Web SEARCH (find the right doc) — distinct from `web_fetch` (read a known URL).
Required because allowlist + model-proposed URLs cannot discover answers the model
doesn't already know (e.g. a cloud feature shipped after its training cutoff).

Design:
  * NEVER raises (returns ok=False) — honors ممنوع الفشل; research must not break a spec.
  * The HTTP send is an injectable seam (`send=`), so the parse + orchestration
    logic is unit-testable WITHOUT httpx/network (httpx is lazy-imported only in
    the default sender).
  * Defense-in-depth egress: the query is sanitized + blocked here too, not only
    by the caller (see v2.research.egress).
  * Key + timeout + count are ops-configurable env (surfaced in the ops panel).

Cost: each call is one Brave query — the caller records it under
`cost.context.scope(stage="research")`.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

from v2.research.egress import is_safe_to_send, sanitize_query

BRAVE_ENDPOINT = "https://api.search.brave.com/res/v1/web/search"
BRAVE_TIMEOUT = float(os.getenv("SQ_BRAVE_TIMEOUT_S", "10"))
BRAVE_COUNT = int(os.getenv("SQ_BRAVE_COUNT", "5"))

# send(url, headers, params) -> (status_code, json_dict_or_None)
SendFn = Callable[[str, dict, dict], Awaitable[tuple]]


@dataclass(slots=True)
class SearchHit:
    url: str
    title: str = ""
    description: str = ""
    age: str = ""          # page_age / age (ISO-ish or human) when Brave provides it


@dataclass(slots=True)
class BraveResult:
    ok: bool
    query: str                                  # the SANITIZED query actually sent
    hits: list = field(default_factory=list)
    error: str = ""
    duration_ms: int = 0
    sanitized_reasons: list = field(default_factory=list)


def _parse_brave_json(data: dict) -> list:
    """Pure: Brave web-search JSON → [SearchHit]. Tolerant of shape drift."""
    hits: list = []
    if not isinstance(data, dict):
        return hits
    results = (((data.get("web") or {}).get("results")) or [])
    for r in results:
        if not isinstance(r, dict):
            continue
        url = (r.get("url") or "").strip()
        if not url:
            continue
        hits.append(SearchHit(
            url=url,
            title=(r.get("title") or "").strip(),
            description=(r.get("description") or "").strip(),
            age=(r.get("page_age") or r.get("age") or "").strip(),
        ))
    return hits


async def _default_send(url: str, headers: dict, params: dict) -> tuple:
    """Real HTTP send (httpx lazy-imported so the module loads without it)."""
    import httpx
    async with httpx.AsyncClient(timeout=BRAVE_TIMEOUT) as client:
        resp = await client.get(url, headers=headers, params=params)
        try:
            body = resp.json()
        except Exception:
            body = None
        return resp.status_code, body


async def brave_search(
    query: str,
    *,
    count: Optional[int] = None,
    freshness: Optional[str] = None,
    key: Optional[str] = None,
    send: Optional[SendFn] = None,
) -> BraveResult:
    """Run one Brave web search. Never raises."""
    t0 = time.perf_counter()
    clean, reasons = sanitize_query(query or "")

    def _done(ok, hits=None, error=""):
        return BraveResult(
            ok=ok, query=clean, hits=hits or [], error=error,
            duration_ms=int((time.perf_counter() - t0) * 1000),
            sanitized_reasons=reasons)

    if not is_safe_to_send(query or ""):
        return _done(False, error="query blocked by egress filter")
    api_key = key or os.getenv("BRAVE_SEARCH_API_KEY") or ""
    if not api_key:
        return _done(False, error="no BRAVE_SEARCH_API_KEY configured")

    headers = {"X-Subscription-Token": api_key, "Accept": "application/json",
               "Accept-Encoding": "gzip"}
    params = {"q": clean, "count": int(count or BRAVE_COUNT)}
    if freshness:
        params["freshness"] = freshness

    try:
        status, body = await (send or _default_send)(BRAVE_ENDPOINT, headers, params)
    except Exception as e:                       # never propagate
        return _done(False, error=f"search transport error: {type(e).__name__}")
    if status != 200 or body is None:
        return _done(False, error=f"search http {status}")
    return _done(True, hits=_parse_brave_json(body))


__all__ = ["brave_search", "SearchHit", "BraveResult", "BRAVE_ENDPOINT"]
