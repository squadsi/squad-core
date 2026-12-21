"""Slack add-on: one thread per project per chat — root / pointer / live-status machinery (moved from initiatives.threads; the scope + binding stay in core)."""
from __future__ import annotations

import asyncio
import time
from typing import Optional

from initiatives.threads import (  # noqa: F401 - shared core helpers
    _GONE,
    _UPD_GONE,
    FIRST_POST_GUARD_S,
    POINTER_EVERY_S,
    Posted,
    Scope,
    _attn,
    _attn_kind,
    _attn_ref,
    _bg,
    _cleaned,
    _effective,
    _lang,
    _live,
    _live_meta,
    _lock,
    _pointer_meta,
    _pointers,
    _raw,
    _t,
    apply_event,
    attention,
    claim_ping,
    cleanup_on,
    forget,
    get_row,
    insert_row,
    is_attention,
    live_on,
    live_text,
    log,
    one_line,
    open_count,
    ping_why_not,
    pointer_role,
    pointer_text,
    quiet_line,
    ready_prs_still_open,
    reroot_row,
    reroot_text,
    root_stale,
    root_text,
    state_items,
    top_level_allowed,
    update_row,
)


async def _slack_raw(token: str, method: str, body: dict) -> dict:
    from addons.slack import approver as approver_delivery  # noqa: PLC0415
    tok = _raw.set(True)
    try:
        return await approver_delivery._slack_raw(token, method, body=body)
    finally:
        _raw.reset(tok)


async def _dm_channel(token: str, user_ref: str) -> str:
    r = await _slack_raw(token, "conversations.open", {"users": user_ref})
    return ((r.get("channel") or {}).get("id") or "") if r.get("ok") else ""


async def _slack_root(token: str, sc: Scope, channel: str) -> Optional[dict]:
    row = await asyncio.to_thread(get_row, sc.tenant_id, sc.initiative_id, "slack", channel)
    if row:
        return row
    async with _lock((sc.tenant_id, sc.initiative_id, "slack", channel)):
        row = await asyncio.to_thread(get_row, sc.tenant_id, sc.initiative_id, "slack", channel)
        if row:
            return row
        from initiatives import store  # noqa: PLC0415
        ini = await asyncio.to_thread(store.get, sc.tenant_id, sc.initiative_id)
        if not ini:
            return None
        lang = _lang(sc, ini)
        text = await asyncio.to_thread(root_text, sc.tenant_id, ini, lang)
        r = await _slack_raw(token, "chat.postMessage",
                             {"channel": channel, "text": text, "unfurl_links": False})
        if not r.get("ok") or not r.get("ts"):
            log.warning("project_threads_root_failed", tenant_id=sc.tenant_id,
                        initiative_id=sc.initiative_id, error=r.get("error"))
            return None
        chan = r.get("channel") if isinstance(r.get("channel"), str) else channel
        row = await asyncio.to_thread(insert_row, tenant_id=sc.tenant_id, iid=sc.initiative_id,
                                      channel="slack", chat_id=chan, root_ts=r["ts"],
                                      status_text=text, lang=lang)
        if row and str(row.get("root_ts")) != str(r["ts"]):
            # another process made the root first — ours goes, theirs is used
            await _slack_raw(token, "chat.delete", {"channel": chan, "ts": r["ts"]})
        log.info("project_thread_root_created", tenant_id=sc.tenant_id,
                 initiative_id=sc.initiative_id, channel="slack", chat=chan[:3])
        return row


async def slack_prepare(token: str, body: Optional[dict], *, session: Optional[dict] = None,
                        override: bool = False) -> tuple:
    """(body, Posted|None): body with thread_ts = the project's root when a
    project scope is active. An explicit thread_ts is kept unless override
    (session chats: the request anchor is replaced by the project thread).
    Never raises — on any problem the body is returned unchanged."""
    try:
        if not isinstance(body, dict) or not token:
            return body, None
        if body.get("thread_ts") and not override:
            return body, None
        sc = _effective(session)
        if not sc:
            return body, None
        channel = str(body.get("channel") or "")
        if channel[:1] in ("U", "W"):
            channel = await _dm_channel(token, channel)
        if not channel:
            return body, None
        row = await _slack_root(token, sc, channel)
        if not row:
            return body, None
        att = is_attention(sc)
        # 2026-11-03 live pointer: only an owner-actionable event re-roots (a fresh
        # root is a top-level line too)
        # 2026-11-03 06:55 thread-only: never re-root — keep replying in the existing thread
        if att and top_level_allowed() and root_stale(row) and pointer_role(
                _attn_kind.get() or sc.kind, _attn.get() or str(body.get("text") or ""),
                True) == "post":
            row = await _reroot(token, sc, channel, row) or row
        out = dict(body, channel=channel, thread_ts=str(row["root_ts"]))
        out.pop("reply_broadcast", None)   # the pointer (below) makes it visible instead
        return out, Posted(sc, row, channel, token, attention=att,
                           text=_attn.get() or str(body.get("text") or ""),
                           kind=_attn_kind.get() or sc.kind, ref=_attn_ref.get())
    except Exception as e:  # the message goes out as before
        log.warning("project_threads_prepare_failed", error=str(e)[:300])
        return body, None


async def slack_after(posted: Optional[Posted], resp: Optional[dict]) -> bool:
    """After the post: status refresh + owner ping (background). True when the
    root is gone (the caller re-posts once — a new root is made)."""
    if not posted:
        return False
    resp = resp or {}
    if not resp.get("ok"):
        if resp.get("error") in _GONE:
            try:
                await asyncio.to_thread(forget, posted.row["id"])
            except Exception as e:
                log.warning("project_threads_forget_failed", error=str(e)[:200])
            return True
        return False
    _bg(_after_slack(posted, str(resp.get("ts") or "")), "after_slack")
    return False


async def _after_slack(p: Posted, ts: str) -> None:
    from initiatives import store  # noqa: PLC0415
    ini = await asyncio.to_thread(store.get, p.scope.tenant_id, p.scope.initiative_id)
    if not ini:
        return
    row = await asyncio.to_thread(get_row, p.scope.tenant_id, p.scope.initiative_id, "slack",
                                  p.channel) or p.row
    lang = row.get("lang") or _lang(p.scope, ini)
    text = await asyncio.to_thread(root_text, p.scope.tenant_id, ini, lang)
    if text != (row.get("status_text") or ""):
        r = await _slack_raw(p.token, "chat.update", {"channel": p.channel,
                                                      "ts": row["root_ts"], "text": text})
        if r.get("ok"):
            await asyncio.to_thread(update_row, row["id"], status_text=text)
    if not top_level_allowed():
        # 2026-11-03 06:55: thread-only — no pointer of any kind (live / collapsed)
        return
    # 2026-11-03: ONE live STATE pointer — every post refreshes it; only an
    # owner-actionable event may create / bump it
    if ts and not ping_why_not(p.channel, row):
        await _live_pointer(p, row, ini, lang, ts)
    return


async def _permalink(token: str, channel: str, ts: str) -> str:
    # chat.getPermalink is a GET method: arguments as query params
    r = await _slack_raw_params(token, "chat.getPermalink", {"channel": channel, "message_ts": ts})
    return (r.get("permalink") or "") if r.get("ok") else ""


async def _slack_raw_params(token: str, method: str, params: dict) -> dict:
    from addons.slack import approver as approver_delivery  # noqa: PLC0415
    tok = _raw.set(True)
    try:
        return await approver_delivery._slack_raw(token, method, params=params)
    finally:
        _raw.reset(tok)


async def _reroot(token: str, sc: Scope, channel: str, row: dict) -> Optional[dict]:
    """The root is buried (> 12 h old): a fresh root at the bottom of the chat,
    linking the previous thread; the project's messages continue there.
    Atomic across processes (root_ts compare-and-set). None on any problem.
    Thread-only → never: the current row is kept."""
    if not top_level_allowed():
        return row
    async with _lock((sc.tenant_id, sc.initiative_id, "slack", channel, "reroot")):
        cur = await asyncio.to_thread(get_row, sc.tenant_id, sc.initiative_id, "slack",
                                      channel) or row
        if str(cur.get("root_ts")) != str(row.get("root_ts")) or not root_stale(cur):
            return cur      # another sender re-rooted already
        from initiatives import store  # noqa: PLC0415
        ini = await asyncio.to_thread(store.get, sc.tenant_id, sc.initiative_id)
        if not ini:
            return None
        lang = cur.get("lang") or _lang(sc, ini)
        old_link = await _permalink(token, channel, str(cur["root_ts"]))
        status = await asyncio.to_thread(root_text, sc.tenant_id, ini, lang)
        r = await _slack_raw(token, "chat.postMessage", {
            "channel": channel, "text": reroot_text(status, old_link, lang),
            "unfurl_links": False, "unfurl_media": False})
        if not r.get("ok") or not r.get("ts"):
            log.warning("project_thread_reroot_failed", tenant_id=sc.tenant_id,
                        initiative_id=sc.initiative_id, error=r.get("error"))
            return None
        new = await asyncio.to_thread(reroot_row, cur["id"], str(cur["root_ts"]), str(r["ts"]),
                                      status)
        if not new:   # lost the race: ours goes, theirs is used
            await _slack_raw(token, "chat.delete", {"channel": channel, "ts": r["ts"]})
            return await asyncio.to_thread(get_row, sc.tenant_id, sc.initiative_id, "slack",
                                           channel)
        _pointers.pop(cur["id"], None)
        if cur.get("ping_ts"):
            # 2026-11-03: the live pointer survives a re-root (it is now above the new
            # root → the next actionable event re-posts it at the bottom and deletes it)
            await asyncio.to_thread(update_row, cur["id"], ping_ts=str(cur["ping_ts"]))
            new = dict(new, ping_ts=str(cur["ping_ts"]))
        log.info("project_thread_rerooted", tenant_id=sc.tenant_id,
                 initiative_id=sc.initiative_id, old_root=str(cur["root_ts"]),
                 new_root=str(r["ts"]))
        return new


async def _live_state(token: str, channel: str, rid: int, pts: str) -> dict:
    """The live pointer's state: this process's cache, else its Slack metadata."""
    mem = _live.get(rid) or {}
    if pts and mem.get("ts") == pts:
        return dict(mem.get("state") or {})
    if not pts:
        return {}
    r = await _slack_raw_params(token, "conversations.history", {
        "channel": channel, "latest": pts, "oldest": pts, "inclusive": "true", "limit": 1,
        "include_all_metadata": "true"})
    for m in (r.get("messages") or []) if r.get("ok") else []:
        if str(m.get("ts")) == str(pts):
            pl = (m.get("metadata") or {}).get("event_payload") or {}
            if isinstance(pl, dict):
                st = {k: pl[k] for k in ("prs", "link", "fail_at", "done_at", "note_at",
                                         "done_kind", "note") if k in pl}
                st["prs"] = [str(u) for u in st.get("prs") or [] if u] \
                    if isinstance(st.get("prs"), list) else []
                return st
    return {}


async def _scrolled(token: str, channel: str, pts: str) -> bool:
    """Newer top-level messages after the pointer (it scrolled away)? False
    when unknown (then it is updated in place — never a second pointer)."""
    r = await _slack_raw_params(token, "conversations.history", {
        "channel": channel, "oldest": pts, "limit": 3})
    if not r.get("ok"):
        log.info("project_thread_live_history_failed", error=r.get("error"))
        return False
    try:
        return any(str(m.get("ts") or "") != str(pts) and float(m.get("ts") or 0) > float(pts)
                   for m in r.get("messages") or [])
    except (TypeError, ValueError) as e:
        log.info("project_thread_live_ts_bad", error=str(e)[:120])
        return False


async def _prune_prs(tenant_id: str, iid: str, st: dict) -> dict:
    urls = list(st.get("prs") or [])
    if not urls:
        return st
    try:
        still = await asyncio.to_thread(ready_prs_still_open, tenant_id, iid, urls)
    except Exception as e:  # noqa: BLE001 — unknown → keep the list
        log.info("project_thread_live_prs_unknown", error=str(e)[:160])
        still = None
    return st if still is None else dict(st, prs=still)


async def _live_post(p: Posted, rid: int, text: str, meta: dict) -> str:
    if not top_level_allowed():   # 2026-11-03 thread-only: never a top-level pointer
        return ""
    pr = await _slack_raw(p.token, "chat.postMessage", {
        "channel": p.channel, "text": text, "metadata": meta, "unfurl_links": False,
        "unfurl_media": False})
    if not pr.get("ok") or not pr.get("ts"):
        log.warning("project_thread_live_pointer_failed", error=pr.get("error"))
        return ""
    pts = str(pr["ts"])
    await asyncio.to_thread(update_row, rid, ping_ts=pts)
    return pts


async def _live_pointer(p: Posted, row: dict, ini: dict, lang: str, ts: str) -> None:
    """ONE live STATE pointer per project + chat (2026-11-03). Every project
    post refreshes it in place; an owner-actionable event creates it, or —
    when newer top-level messages pushed it away — posts a fresh one and
    deletes the previous one (ours). Never two pointer lines of one project."""
    if not top_level_allowed():   # 2026-11-03 thread-only
        return
    sc = p.scope
    role = pointer_role(p.kind, p.text, p.attention)
    async with _lock((sc.tenant_id, sc.initiative_id, "slack", p.channel, "pointer")):
        cur = await asyncio.to_thread(get_row, sc.tenant_id, sc.initiative_id, "slack",
                                      p.channel) or row
        rid = int(cur["id"])
        pts = str(cur.get("ping_ts") or "")
        if not pts and role != "post":
            log.info("project_thread_pointer_skipped", reason="not_actionable",
                     kind=p.kind, initiative_id=sc.initiative_id)
            return
        now = time.time()
        st = await _live_state(p.token, p.channel, rid, pts)
        if p.attention:
            st = apply_event(st, p.kind, p.ref, p.text, now)
        if role == "post":
            st["link"] = await _permalink(p.token, p.channel, ts) or st.get("link") or ""
        st = await _prune_prs(sc.tenant_id, sc.initiative_id, st)
        n = await asyncio.to_thread(open_count, sc.tenant_id, sc.initiative_id)
        items = state_items(st, n, now, lang)
        name = ini.get("name") or ""
        text = live_text(name, items, str(st.get("link") or ""), lang)
        meta = _live_meta(sc.initiative_id, st, " · ".join(items) or quiet_line(lang))
        new_ts = ""
        if not pts:
            if not await asyncio.to_thread(claim_ping, rid, FIRST_POST_GUARD_S):
                log.info("project_thread_pointer_skipped", reason="another_process_posting",
                         initiative_id=sc.initiative_id)
                return
            new_ts = await _live_post(p, rid, text, meta)
        elif role == "post" and await _scrolled(p.token, p.channel, pts) \
                and await asyncio.to_thread(claim_ping, rid, POINTER_EVERY_S):
            new_ts = await _live_post(p, rid, text, meta)
            if new_ts:   # the previous pointer is ours (project_threads.ping_ts) → it goes
                d = await _slack_raw(p.token, "chat.delete", {"channel": p.channel, "ts": pts})
                if not d.get("ok"):
                    log.info("project_thread_live_old_delete_failed", error=d.get("error"))
        else:
            mem = _live.get(rid) or {}
            if mem.get("ts") == pts and mem.get("text") == text:
                return
            r = await _slack_raw(p.token, "chat.update", {"channel": p.channel, "ts": pts,
                                                          "text": text, "metadata": meta})
            if r.get("ok"):
                new_ts = pts
            else:
                log.warning("project_thread_live_update_failed", error=r.get("error"))
                if r.get("error") not in _UPD_GONE:
                    return
                if role == "post":     # deleted by someone → a fresh one
                    new_ts = await _live_post(p, rid, text, meta)
                else:
                    await asyncio.to_thread(update_row, rid, ping_ts=None)
                    _live.pop(rid, None)
                    return
        if not new_ts:
            return
        if len(_live) > 2000:
            _live.clear()
        _live[rid] = {"ts": new_ts, "state": st, "text": text}
        log.info("project_thread_live_pointer", tenant_id=sc.tenant_id,
                 initiative_id=sc.initiative_id, chat=p.channel[:1], role=role,
                 action="posted" if new_ts != pts else "updated", n_items=len(items))
        if cleanup_on() and rid not in _cleaned:
            await _cleanup_old(p, rid, name, new_ts)


async def _cleanup_old(p: Posted, rid: int, name: str, keep_ts: str) -> int:
    """project-ping-cleanup (default OFF): delete this project's older
    pointer messages in this chat (our sq_project_pointer metadata; bot
    messages only), keep the live one. Once per project+chat per process."""
    _cleaned.add(rid)
    r = await _slack_raw_params(p.token, "conversations.history", {
        "channel": p.channel, "limit": 200, "include_all_metadata": "true"})
    if not r.get("ok"):
        log.info("project_thread_cleanup_history_failed", error=r.get("error"))
        return 0
    head = f"📁 *{name}*"
    n = 0
    for m in r.get("messages") or []:
        md = m.get("metadata") or {}
        if md.get("event_type") != "sq_project_pointer" or not m.get("bot_id"):
            continue
        if str(m.get("ts")) == str(keep_ts):
            continue
        pl = md.get("event_payload") or {}
        iid = str(pl.get("iid") or "") if isinstance(pl, dict) else ""
        if iid != p.scope.initiative_id and (iid or not str(m.get("text") or "").startswith(head)):
            continue
        d = await _slack_raw(p.token, "chat.delete", {"channel": p.channel, "ts": str(m["ts"])})
        n += 1 if d.get("ok") else 0
    log.info("project_thread_pointer_cleanup", tenant_id=p.scope.tenant_id,
             initiative_id=p.scope.initiative_id, deleted=n)
    return n
