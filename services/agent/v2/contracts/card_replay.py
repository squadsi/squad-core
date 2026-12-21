"""v2/contracts/card_replay.py — render the FINAL result card offline, exactly the
way finalize composes it, for a replay on stored prod records (S-AKXQ8J, 2026-11-09).

No DB, no network, no LLM of its own: the caller passes the records and (optionally)
a translator. Path = spec_pipeline_v2 finalize:

  drift_explain.build(...)              → items (the contract problems)
  ctx_for(items, results, todo_ids, lang) → the render ctx (= prepare_finalize, no I/O)
  spec_pipeline._format_final_summary   → the English card with sentence slots
  card_sentences.localize               → slots in the reader's language (translate=)
  result_card.build                     → the ONE result card
  outbound stand-in                     → pre-localized spans kept, the rest through
                                          outbound= (the whole-card translate; tr/de)
  message_split.split_for_channel + channel_markup + chat.links → the posts

Example (prod container, read-only)::

    from v2.contracts import card_replay as cr, drift_explain as dx
    items = dx.build(residual=..., catches=..., contracts=spec["contracts"],
                     project_names={pid: name}, todo_ids=todo_ids, todo_diffs={})
    out = asyncio.run(cr.render_card(results=all_ms_results, items=items, todo_ids=todo_ids,
                                     lang="ar", channel="slack", translate=my_translate,
                                     customer_summary={"ms_…": "…"}))
    out["posts"]   # what each Slack post would carry

translate / outbound: async (text, lang) -> str. Leave translate=None to call the real
language layer (one LLM call), or pass a stub. Never raises into the caller's loop for
a bad record: errors surface as exceptions only from bad arguments.
"""
from __future__ import annotations

from typing import Any, Callable, Optional


def ctx_for(items: list, results: list, todo_ids: list, lang: str, *, level: str = "technical") -> dict:
    """drift_explain.prepare_finalize's ctx, without I/O (no reactions, no notes)."""
    from v2.contracts import drift_explain as _dx  # noqa: PLC0415
    pr_by_project: dict = {}
    for r in results or []:
        if isinstance(r, dict) and (r.get("pr_url") or "").strip() and r.get("project_id"):
            pr_by_project.setdefault(str(r["project_id"]), r["pr_url"].strip())
    order = [str(t) for t in (todo_ids or []) if t]
    blamed = [t for t in _dx._uniq(t for it in _dx._actionable(items) for t in it.get("blamed_todo_ids") or [])
              if t in order]
    honest = True
    return {"items": list(items or []), "level": level, "pr_by_project": pr_by_project,
            "explain": True, "honest": honest,
            "lang": lang, "card_lang": lang,
            "attention_steps": sorted(order.index(t) + 1 for t in blamed) if honest else []}


def _summary_fn(customer_summary: Any) -> Callable[[str], str]:
    if callable(customer_summary):
        return customer_summary
    table = dict(customer_summary or {})
    return lambda mid: str(table.get(mid) or "")


def outbound_posts(text: str, channel: str) -> list:
    """The posts one outbound text becomes on channel (split + markup + links)."""
    import channels as _channels  # noqa: PLC0415
    from chat import links as _links  # noqa: PLC0415
    from v2.channel_markup import to_channel  # noqa: PLC0415
    from v2.message_split import split_for_channel  # noqa: PLC0415
    posts = []
    adapter = _channels.adapter_for(channel)
    for chunk in split_for_channel(text, channel) or [text]:
        p = _links.guard(to_channel(chunk, channel))
        posts.append(adapter.format_links(p) if adapter is not None else p)
    return posts


async def render_card(*, results: list, items: Optional[list] = None, todo_ids: Optional[list] = None,
                      lang: str = "en", level: str = "technical", channel: str = "web",
                      translate: Optional[Callable] = None, outbound: Optional[Callable] = None,
                      customer_summary: Any = None, ctx: Optional[dict] = None,
                      gate: Optional[dict] = None) -> dict:
    """{"summary", "card", "text", "posts"} of the final card for results (all_ms_results rows:
    ok, pr_url, project_id, project_name, milestone_id, step_no, steps_total, files_changed)."""
    from v2 import card_sentences as _cs  # noqa: PLC0415
    from v2 import prelocalized as _pl  # noqa: PLC0415
    from v2.orchestration import result_card as _rc  # noqa: PLC0415
    from v2.orchestration import spec_pipeline as _sp  # noqa: PLC0415
    ctx = ctx if ctx is not None else (ctx_for(items or [], results, todo_ids or [], lang, level=level)
                                       if items else ({"items": [], "card_lang": lang} if _cs.wants(lang) else None))
    orig = _sp._milestone_customer_summary
    if customer_summary is not None:
        _sp._milestone_customer_summary = _summary_fn(customer_summary)
    try:
        summary = _sp._format_final_summary(list(results or []), contract_drift=ctx)
    finally:
        _sp._milestone_customer_summary = orig
    localized = await _cs.localize(summary, lang, translate=translate)
    card = _rc.build(localized, gate=gate, lang=lang)
    if outbound is not None:
        text = await _pl.render_around(card, lambda t: outbound(t, lang))
    else:
        text = _pl.strip(card)
    return {"summary": summary, "card": card, "text": text, "posts": outbound_posts(text, channel)}


__all__ = ["ctx_for", "outbound_posts", "render_card"]
