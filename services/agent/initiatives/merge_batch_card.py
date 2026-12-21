"""initiatives/merge_batch_card.py — ONE "PRs waiting for your merge" card per project.

Forensics 2026-11-02 (PROJECT-SLOWNESS-FORENSICS, ini_677e5dfb8a): the
project's longest wait was the owner's merge (PR #68: 351.8 min overnight);
each PR had its own card, buried in the thread between progress lines. Owner
(Alex) approved 2026-11-02 04:45 UTC a batched merge card:

  * ONE card per project, to the A (plan_approval), listing every OPEN PR of
    the project's steps (epic_specs 'pr_open' with PR urls, every repo of the
    project) with a review link (<pr>/files) and a merge link (<pr>), in the
    person's / project's language (initiatives/lang.resolve, like every
    project card);
  * sent the first time the open set is non-empty; afterwards ALWAYS edited in
    place (same Slack ts / Telegram message id) — right away when a NEW PR
    joins the open set, otherwise at most once per REFRESH_S (6 h): merged /
    closed PRs drop off on that refresh. When the set becomes empty the card
    is edited (right away) to one "all merged" line; the next PR starts a new
    card.
  * NO auto-merge, no merge buttons — links only.

Cheap: runs at the end of the project tick (initiatives/execution.run, under
the tick lock) on DB state only — epic_specs.status / pr_urls (merge state is
synced by initiatives/merge_sync → merge_synced), the per-PR merge events
(progress_event kind pr_merged), zombie PRs Squad closed (zombie_pr_closed)
and PRs closed from the stale-PR triage (pr_triage_items). No GitHub call.
State (card ref, last update, PR set) = the latest epic_events row of kind
EV_STATE (the same append-only outbox initiatives/progress.py uses); a row is
written only when the card is sent / edited (or an edit failed).

Project threads: the first card goes through progress.deliver inside the
project's thread scope, as an attention event (top-level pointer).
WhatsApp text can't be edited: there a new PR / "all merged" re-sends, the
6 h refresh does nothing.

Kill switch: (default on). Rollback:
project-merge-batch-card off → no card, no state written (the per-PR cards
of initiatives/progress.py are unchanged either way). Never raises.
"""
from __future__ import annotations

import json
import time
from typing import Any, Optional

from initiatives import flag, threads
from observability.logging import get_logger

log = get_logger(__name__)

EV_STATE = "merge_batch_card"
REFRESH_S = 6 * 3600
MAX_LINES = 15
EDIT_FAILS_RESEND = 3      # an edit failing this often in a row → a fresh card
SEND_RETRY_S = 3600        # an unreachable owner: the next send attempt waits this long
OPEN = ("pr_open",)
_OFF = ("off", "0", "false", "no", "disabled")
_TRIAGE_CLOSED = ("closed", "closing", "converted")
# Slack chat.update errors that never succeed on retry (the card is gone)
_EDIT_GONE = {"message_not_found", "cant_update_message", "channel_not_found",
              "edit_window_closed", "not_in_channel", "is_archived"}


def enabled() -> bool:
    return True


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def _db():
    import db  # noqa: PLC0415 — late import: tests monkeypatch db
    return db


# ── PURE ─────────────────────────────────────────────────────────────────

def pr_key(url: str) -> Optional[tuple]:
    from v2.epics import merge_watch  # noqa: PLC0415
    p = merge_watch.parse_pr_url(url or "")
    return (p[0].lower(), int(p[1])) if p else None


def review_url(url: str) -> str:
    return (url or "").rstrip("/") + "/files"


def _clean(s: str, n: int = 80) -> str:
    s = " ".join(str(s or "").replace("<", "").replace(">", "").replace("&", "+").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def open_prs(ms: list, gone: Optional[set] = None) -> list:
    """Every open PR of the project's steps: [{url, repo, number, title, goal}]
    in project order, one per PR (pr_key), minus the gone ones (merged /
    closed per DB)."""
    gone_keys = {pr_key(u) for u in gone or () if pr_key(u)}
    out, seen = [], set()
    for m in ms or []:
        for es in m.get("specs") or []:
            if es.get("status") not in OPEN:
                continue
            for u in es.get("pr_urls") or []:
                k = pr_key(u)
                if not k or k in seen or k in gone_keys:
                    continue
                seen.add(k)
                repo = u.split("/pull/")[0].rstrip("/").rsplit("/", 1)[-1] or k[0]
                out.append({"url": u, "repo": repo, "number": k[1], "es": int(es.get("id") or 0),
                            "title": es.get("title") or "", "goal": int(m.get("n") or 0)})
    return out


def _age(first_seen: Optional[float], now: float, lang: str) -> str:
    h = int(max(0.0, now - (now if first_seen is None else float(first_seen))) // 3600)
    if h < 1:
        return ""
    if h < 48:
        return _t(f" · ⏳ {h} h", f" · ⏳ {h} س", lang)
    return _t(f" · ⏳ {h // 24} d", f" · ⏳ {h // 24} يوم", lang)


def card_text(ini: dict, prs: list, lang: str, *, seen: Optional[dict] = None,
              now: Optional[float] = None, waiting: Optional[dict] = None,
              confirm: Optional[dict] = None) -> str:
    """The card: project, every PR with review + merge links. Links only —
    nothing here merges."""
    from chat import card_layout as cl  # noqa: PLC0415 — 2026-11-02 shared card layout
    now = time.time() if now is None else now
    seen = seen or {}
    name = _clean((ini or {}).get("name") or (ini or {}).get("id") or "", 120)
    n = len(prs)
    items = []
    for i, p in enumerate(prs[:MAX_LINES], start=1):
        title = _clean(p.get("title"), 60)
        items.append(f"{i}. {p['repo']} #{p['number']}" + (f" — {title}" if title else "")
                     + _age(seen.get(p["url"], now), now, lang))
        items.append(_t(f"   Review: {review_url(p['url'])}",
                        f"   مراجعة: {review_url(p['url'])}", lang))
        items.append(_t(f"   Merge: {p['url']}", f"   دمج: {p['url']}", lang))
        if waiting is not None:   # 2026-11-02 (owner): who really waits for this merge
            w = (waiting or {}).get(p["url"]) or []
            items.append(_t(f"   ⏳ Waiting for it: {', '.join(w[:2])}", f"   ⏳ ناطرينه: {'، '.join(w[:2])}",
                            lang) if w else _t("   Nothing waits for this PR.",
                                               "   ما في شي بيستنّى هالـPR.", lang))
    if n > MAX_LINES:
        items.append(_t(f"…and {n - MAX_LINES} more.", f"…و{n - MAX_LINES} كمان.", lang))
    goals = sorted({int(p.get("goal") or 0) for p in prs if p.get("goal")})
    return cl.compose(cl.Layout(
        emoji="🔀", lang=lang, project=name, goal=goals[0] if len(goals) == 1 else None,
        title=_t(f"PRs waiting for your merge ({n})", f"PRs ناطرة دمجك ({n})", lang),
        what=[_t(f"{n} PR(s) are ready; nothing merges without you.",
                 f"{n} PR جاهزين، وما في شي بيندمج بلاك.", lang)] + _confirm_what(prs, confirm, lang),
        sections=[(_t("To merge:", "للدمج:", lang), items)],
        rec=_rec(prs, waiting, lang)))


def _rec(prs: list, waiting: Optional[dict], lang: str) -> str:
    """2026-11-02 (owner): never "I continue after each merge" when nothing downstream needs
    these PRs' files."""
    if waiting is not None and not any((waiting or {}).get(p["url"]) for p in prs):
        return _t("Nothing is waiting for these PRs — merge them when you like, or ⏭️ mark the "
                  "step done without merging.",
                  "ما في شي بيستنّى هالـPR — ادمجه وقت ما بدك، أو ⏭️ اعتبر الخطوة خلصت بلا merge.",
                  lang)
    return _t("Merge them on GitHub in this order — I continue after each merge.",
              "ادمجهم على GitHub بهالترتيب — بكمّل بعد كل دمج.", lang)


def _confirm_what(prs: list, confirm: Optional[dict], lang: str) -> list:
    if not confirm or not (1 <= int(confirm.get("n") or 0) <= len(prs)):
        return []
    from initiatives import no_merge  # noqa: PLC0415
    num = prs[int(confirm["n"]) - 1]["number"]
    return no_merge._warn_lines(confirm.get("warn"), lang) + [
        no_merge._confirm_line(num, confirm.get("mode") or "close", lang)]


def done_text(ini: dict, lang: str) -> str:
    name = _clean((ini or {}).get("name") or (ini or {}).get("id") or "", 120)
    return f"📁 {name}\n" + _t("✅ All PRs merged — nothing is waiting for your merge.",
                               "✅ كل الـ PRs اندمجت — ما في شي ناطر دمجك.", lang)


def decide(urls: list, state: Optional[dict], now: float) -> str:
    """send | edit | done | '' — what this tick does with the card.
      send  no live card yet (first PR, or the last card said "all merged");
      edit  a NEW PR joined or one left the set (now), or the last update is ≥ REFRESH_S old
            (the refresh: merged / closed PRs drop off, ages move on);
      done  the set became empty while the card still lists PRs (now)."""
    st = state or {}
    cur, prev = set(urls), set((st.get("prs") or {}).keys())
    live = bool((st.get("card") or {}).get("channel")) and not st.get("empty")
    if not cur:
        return "done" if live and prev else ""
    if not live:
        return "send"
    if cur - prev:
        return "edit"
    if prev - cur:   # merged / closed PRs drop off at once (a silent edit — the card stays true)
        return "edit"
    if now - float(st.get("t") or 0) >= REFRESH_S:
        return "edit"
    return ""


# ── DB (no GitHub) ───────────────────────────────────────────────────────

def _load(v: Any) -> dict:
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError as e:
            log.debug("project_merge_card_bad_state", error=str(e)[:80])
            return {}
    return v if isinstance(v, dict) else {}


def last_state(eids: list) -> dict:
    from initiatives import plan_store  # noqa: PLC0415
    rows = plan_store.events_for(eids, EV_STATE)
    return _load(rows[-1].get("data_json")) if rows else {}


def gone(tenant_id: str, eids: list, urls: list) -> set:
    """PR urls (of the candidates) the DB already knows are merged / closed."""
    if not urls or not eids:
        return set()
    out: set = set()
    try:
        rows = _db().fetch_all(
            "SELECT data_json->>'url' AS url FROM epic_events WHERE epic_id = ANY(%s) AND ("
            "kind = 'zombie_pr_closed' OR (kind = 'progress_event' AND "
            "data_json->>'kind' = 'pr_merged'))", ([int(e) for e in eids],))
        out |= {r.get("url") for r in rows or [] if r.get("url")}
        rows = _db().fetch_all(
            "SELECT pr_url FROM pr_triage_items WHERE tenant_id = %s AND pr_url = ANY(%s) "
            "AND state = ANY(%s)", (tenant_id, list(urls), list(_TRIAGE_CLOSED)))
        out |= {r.get("pr_url") for r in rows or [] if r.get("pr_url")}
    except Exception as e:  # noqa: BLE001 — unknown → the step state decides
        log.warning("project_merge_card_gone_failed", error=str(e)[:200])
    return out


def _record(anchor: int, data: dict) -> None:
    from initiatives import plan_store  # noqa: PLC0415
    plan_store.event(int(anchor), EV_STATE, data)


# ── delivery (progress.py's helpers) ─────────────────────────────────────

def _owner(tenant_id: str, iid: str) -> Optional[dict]:
    from initiatives import progress  # noqa: PLC0415
    for user, letter in progress.recipients(tenant_id, iid):
        if letter == "A":
            return user
    return None


async def _send(tenant_id: str, user: dict, text: str, line: str) -> dict:
    from initiatives import progress  # noqa: PLC0415
    # 2026-11-03: the merge-batch summary only updates the live pointer (each ready PR
    # card already bumped it)
    with threads.attention(line, kind="prs_waiting"):
        return await progress.deliver(tenant_id, user, text)


async def edit(tenant_id: str, card: dict, text: str, opts: Optional[list] = None,
               ui_data: Optional[dict] = None) -> str:
    """Edit the card in place (same ref). ok | retry | gone | no_edit
    (text channel). Never raises."""
    ch = card.get("channel") or ""
    if card.get("action_id"):      # 2026-11-02: the ui card with ⏭️ buttons (initiatives/no_merge)
        return await _edit_ui(tenant_id, card, text, opts or [], ui_data)
    try:
        import channels as _channels  # noqa: PLC0415
        adapter = _channels.adapter_for(ch)
        if adapter is None or not _channels.registry.has_hook(ch, "update_card"):
            return "no_edit"       # a text channel: the follow-up line says it
        if not card.get("chat_id") or not card.get("ts"):
            return "gone"
        ok = await adapter.update_card(tenant_id=tenant_id, delivery=card, text=text)
        return "ok" if ok else "retry"
    except Exception as e:  # noqa: BLE001 — transient: the next tick tries again
        log.warning("project_merge_card_edit_failed", channel=ch, error=type(e).__name__)
        return "retry"


async def _edit_ui(tenant_id: str, card: dict, text: str, opts: list,
                   ui_data: Optional[dict] = None) -> str:
    from dataclasses import asdict  # noqa: PLC0415

    from chat import actions, cards, repo  # noqa: PLC0415
    try:
        lang = card.get("lang") or "ar"
        o = [asdict(b) for b in cards.localize_buttons(opts, lang)]
        if not repo.refresh_card(card["action_id"], body=text, options=o, ui=ui_data):
            return "gone"
        fresh = repo.get_action(card["action_id"])
        if not fresh or (o and fresh.get("is_expired")):
            return "gone"
        if o:
            await actions.update_copies(tenant_id, [fresh], status="")
        else:
            await actions.update_copies(tenant_id, [fresh], outcome=lambda _x: text.split("\n")[-1])
            repo.claim(card["action_id"], user_id=card.get("user_id") or "", option="done",
                       channel=card.get("channel") or "web")
        return "ok"
    except Exception as e:  # noqa: BLE001
        log.warning("project_merge_card_ui_edit_failed", error=type(e).__name__)
        return "retry"


async def _send_ui(tenant_id: str, user: dict, iid: str, ini: dict, prs: list, lang: str,
                   text: str, waiting: dict) -> dict:
    """The merge card as a personal ui card (⏭️ «بلا merge» per PR — initiatives/no_merge)."""
    from chat import guide_cards, ui  # noqa: PLC0415
    from initiatives import no_merge  # noqa: PLC0415
    made: dict = {}

    def build(origin):
        made["p"] = ui.make(origin, no_merge.KIND_BATCH, text,
                            no_merge.batch_buttons(prs, origin.lang),
                            ui_data(iid, ini, prs, waiting))
        return made["p"]
    res = await guide_cards.push(tenant_id, user, build, lang=lang, kind=no_merge.KIND_BATCH,
                                 fallback=text, initiative_id=iid)
    if not res.get("sent"):
        raise RuntimeError(res.get("error") or "not_sent")
    return {"channel": res.get("channel") or "", "action_id": (made.get("p") or {}).get("action_id")}


def ui_data(iid: str, ini: dict, prs: list, waiting: Optional[dict]) -> dict:
    from initiatives import no_merge  # noqa: PLC0415
    return {"iid": iid, "ini": {"id": iid, "name": (ini or {}).get("name") or ""},
            "prs": [no_merge.item_of({"id": p.get("es"), "title": p.get("title")}, p["url"])
                    for p in prs], "waiting": waiting or {}}


def waiting_map(prs: list, ms: list) -> dict:
    """url -> titles of not-done steps that wait for that PR's step (initiatives/no_merge)."""
    from initiatives import no_merge  # noqa: PLC0415
    every = [s for m in ms or [] for s in m.get("specs") or []]
    out = {}
    for p in prs:
        es = next((s for s in every if p["url"] in (s.get("pr_urls") or [])), None)
        out[p["url"]] = [d.get("title") for d in no_merge.waiting_on(es, every)] if es else []
    return out


# ── the tick hook ────────────────────────────────────────────────────────

@threads.scoped(iid_arg="iid")
async def refresh(tenant_id: str, iid: str, *, ms: Optional[list] = None,
                  now: Optional[float] = None) -> dict:
    """Send / edit the project's merge card when due. Never raises."""
    out: dict = {"action": ""}
    try:
        return await _refresh(tenant_id, iid, ms=ms, now=time.time() if now is None else now,
                              out=out)
    except Exception as e:  # noqa: BLE001 — the card never breaks the tick
        log.warning("project_merge_card_failed", tenant_id=tenant_id, initiative_id=iid,
                    error=str(e)[:300])
        out["error"] = str(e)[:200]
        return out


async def _refresh(tenant_id: str, iid: str, *, ms: Optional[list], now: float,
                   out: dict) -> dict:
    from initiatives import plan_store, progress, store  # noqa: PLC0415
    eids = [e["id"] for e in plan_store.epics_of(tenant_id, iid)]
    if not eids:
        return out
    ms = plan_store.tree(tenant_id, iid) if ms is None else ms
    cand = open_prs(ms)
    prs = open_prs(ms, gone(tenant_id, eids, [p["url"] for p in cand])) if cand else []
    st = last_state(eids)
    urls = [p["url"] for p in prs]
    action = decide(urls, st, now)
    out["open"] = len(prs)
    from initiatives import no_merge  # noqa: PLC0415 — 2026-11-02 ⏭️ «بلا merge» on the card
    ui_on = no_merge.enabled(tenant_id)
    old_plain = ui_on and urls and (st.get("card") or {}).get("channel") and \
        not (st.get("card") or {}).get("action_id") and not st.get("empty")
    if old_plain:
        action = "upgrade"     # the live text card gets the buttons: a fresh ui card replaces it
    if not action:
        return out
    ini = store.get(tenant_id, iid) or {"id": iid}
    if ini.get("archived_at"):
        out["skipped"] = "archived"
        return out
    user = _owner(tenant_id, iid)
    if not user:
        out["skipped"] = "no_owner"
        return out
    if progress.mode_for(ini, user["id"]) == "off" or not flag.user_live(tenant_id, user["id"]):
        out["skipped"] = "muted"
        return out
    lang = progress._user_lang(tenant_id, user, ini)
    prev_seen = dict(st.get("prs") or {})
    seen = {u: float(prev_seen.get(u, now)) for u in urls}
    waiting = waiting_map(prs, ms) if ui_on else None
    text = (done_text(ini, lang) if action == "done"
            else card_text(ini, prs, lang, seen=seen, now=now, waiting=waiting))
    opts = no_merge.batch_buttons(prs, lang) if ui_on and action != "done" else []
    if action == "upgrade":
        await edit(tenant_id, dict(st.get("card") or {}), _t(
            "↪️ This card moved: the new one below has ⏭️ «without merge» per PR.",
            "↪️ هالبطاقة انبدلت: الجديدة تحت فيها ⏭️ «بلا merge» لكل PR.", lang))
        action = "resend"
    card = dict(st.get("card") or {})
    new_pr = bool(set(urls) - set(prev_seen))
    if action == "edit" and card.get("user_id") and card["user_id"] != user["id"]:
        action = "resend"        # the A changed: the new A gets their own card
    if action in ("edit", "done"):
        r = await (edit(tenant_id, card, text, opts, ui_data(iid, ini, prs, waiting)) if ui_on
                   else edit(tenant_id, card, text))
        out["edit"] = r
        if r == "no_edit":       # WhatsApp: a new PR / all merged re-sends; a refresh doesn't
            if not (new_pr or action == "done"):
                _record(eids[0], {**st, "prs": seen, "t": now})
                out["action"] = "refresh_skipped"
                return out
            action = "resend"
        elif r == "retry":
            fails = int(st.get("edit_fails") or 0) + 1
            if fails < EDIT_FAILS_RESEND:
                _record(eids[0], {**st, "edit_fails": fails})
                out["action"] = "edit_retry"
                return out
            action = "resend"
        elif r == "gone":
            action = "resend"
        if action == "resend" and not urls and r != "no_edit":
            # nothing left to list and the old card can't be edited: close the cycle
            _record(eids[0], {"card": card, "prs": {}, "t": now, "empty": True,
                              "action": "done_unsent", "edit_fails": 0})
            out["action"] = "done_unsent"
            return out
    if action in ("send", "resend"):
        failed_t = st.get("send_failed_t")
        if failed_t is not None and now - float(failed_t) < SEND_RETRY_S:
            out["action"] = "send_backoff"
            return out
        line = (_t("✅ All PRs merged", "✅ كل الـ PRs اندمجت", lang) if not urls else
                _t(f"🔀 {len(prs)} PR(s) waiting for your merge",
                   f"🔀 {len(prs)} PR ناطرة دمجك", lang))
        try:
            d = (await _send_ui(tenant_id, user, iid, ini, prs, lang, text, waiting or {})
                 if ui_on and urls else await _send(tenant_id, user, text, line))
        except Exception as e:  # noqa: BLE001 — unreachable: retried after SEND_RETRY_S
            log.warning("project_merge_card_send_failed", initiative_id=iid, error=str(e)[:200])
            _record(eids[0], {**st, "send_failed_t": now})
            out["action"] = "send_failed"
            return out
        card = {"channel": d.get("channel") or "", "chat_id": d.get("chat_id") or "",
                "ts": d.get("ts") or "", "lang": lang, "user_id": user["id"],
                **({"action_id": d["action_id"]} if d.get("action_id") else {})}
    _record(eids[0], {"card": card, "prs": seen, "t": now, "empty": not urls,
                      "action": action, "edit_fails": 0})
    out["action"] = action
    log.info("project_merge_card", tenant_id=tenant_id, initiative_id=iid, action=action,
             open=len(prs), channel=card.get("channel") or "", new_pr=new_pr)
    return out
