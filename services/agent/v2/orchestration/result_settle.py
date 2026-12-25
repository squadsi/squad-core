"""v2/orchestration/result_settle.py — the ONE final result card goes out AFTER the checks.

Owner, 2026-11-21 (Advisor follow-up: superagent#58 · v1API#461): the result card «⚠️ انطبّق — راجعه قبل
الدمج» + «💡 توصيتي …» was sent at finalize while the user-journey check and v1API's CI were still running; the
journey verdict then arrived 11 minutes later as a lone line, and «📋 معايير القبول …» came as its own post.
A verdict written mid-run is not a verdict.

result-card-settled (default on; env > feature_flags row; off = the previous behaviour):
  * finalize no longer sends the card on the spot: open_box() collects it (and every state notice / the
    acceptance line that used to be a separate post: tail) and dispatch() runs once at the end of finalize;
  * nothing still running (journey, CI) → the ONE final card now, its notices inside;
  * something still running → ONE short «⏳ the work is done — final checks running» card (what runs, which PRs,
    "you get one final card when they finish, don't merge before"), the card is stored on the spec
    (analysis[KEY]) and maybe_send() sends it ONCE, rebuilt with the gate as it stands then, when the last check
    ends: journey.finish (instead of its lone line), success_gate.resolve_spec (instead of its own late message)
    and the 2-minute sweep — which also sends a card that waited longer than SQ_RESULT_CARD_MAX_WAIT_S;
  * quiet re-runs never send; the send is claimed once across processes.
Never raises into finalize.
"""
from __future__ import annotations

import os
import re
import time
from typing import Any, Awaitable, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.result_settle")

KEY = "result_card_held"
_OFF = ("0", "off", "false", "no")
_FRONT = re.compile(r"\.(?:tsx|jsx|vue|svelte|html?|cshtml|razor|dart|css|scss|less|xaml)$"
                    r"|(?:^|/)(?:pages|components|views|screens|templates|widgets)/", re.I)


def enabled(tenant_id: str = "") -> bool:
    return True


def hold_cap_on(tenant_id: str = "") -> bool:
    """final-hold-cap (default on; owner 2026-11-22, spec_6683ad14 / spec_5f5dc846): with
    owner-chat-minimal the held final is the ONLY thing the requester gets after the work — no ⏳ card — so a
    hung / killed journey kept the thread silent for 45 minutes (10:07 → 10:53; 13:01 → never before the stop).
    On: the hold is capped at SQ_FINAL_HOLD_CAP_S (600 s) and the send claim is short-lived, so a worker that dies
    between claim and send never loses the final (the sweep retries it from the spec row after a restart)."""
    return True


def hold_cap_s() -> int:
    try:
        return max(60, int(os.getenv("SQ_FINAL_HOLD_CAP_S", "600") or 600))
    except ValueError as e:
        _log.debug("result_settle.hold_cap_unreadable", error=type(e).__name__)
        return 600


def max_wait_s() -> int:
    try:
        base = max(300, int(os.getenv("SQ_RESULT_CARD_MAX_WAIT_S", "2700") or 2700))
    except ValueError as e:
        _log.debug("result_settle.max_wait_unreadable", error=type(e).__name__)
        base = 2700
    return min(base, hold_cap_s()) if hold_cap_on() else base


def claim_ttl_s() -> int:
    """The cross-process send claim. Cap on: 15 min (sent_at on the spec is the lasting once-only mark; a claim
    left by a worker killed mid-send expires and the sweep sends the final). Off: 7 days, as before."""
    return 900 if hold_cap_on() else 7 * 86400


def _an(spec: Optional[dict]) -> dict:
    import json  # noqa: PLC0415
    a = (spec or {}).get("analysis") or {}
    if isinstance(a, str):
        try:
            a = json.loads(a)
        except ValueError as e:
            _log.debug("result_settle.analysis_unreadable", error=type(e).__name__)
            return {}
    return a if isinstance(a, dict) else {}


# ── PURE ──────────────────────────────────────────────────────────────────
def pending(an: Optional[dict], gate: Optional[dict] = None, now: Optional[float] = None) -> list:
    """What still runs: 'journey' (a fresh running journey record), 'ci' (the gate waits for CI / its repair)."""
    from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    an = an or {}
    out: list = []
    j = an.get("journey") if isinstance(an.get("journey"), dict) else (gate or {}).get("journey")
    if isinstance(j, dict) and j.get("status") == "running" and _prg._fresh(j.get("at"), now):
        out.append("journey")
    g = an.get(sg.GATE_KEY) if isinstance(an.get(sg.GATE_KEY), dict) else (gate or {})
    if str((g or {}).get("status") or "") in (sg.AWAITING_CI, sg.AUTOFIX_RUNNING):
        out.append("ci")
    from v2.orchestration import final_no_wait as _fnw  # noqa: PLC0415 — Squad's deferred build
    if _fnw.builds_pending(an, now):
        out.append("build")
    return out


def ci_waiting_refs(gate: Optional[dict]) -> list:
    """PR refs (repo#n) whose own CI row is still pending."""
    from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
    return [_prg.pr_ref(str(p.get("url"))) for p in (gate or {}).get("prs") or []
            if isinstance(p, dict) and p.get("url") and str(p.get("verdict") or "") == "pending"]


def change_surface(results: Any) -> str:
    """'page' when a changed file is a page / UI file, else 'server' (back-end, agent, worker …)."""
    for r in results or []:
        fc = r.get("files_changed") if isinstance(r, dict) else None
        names = list(fc.keys()) if isinstance(fc, dict) else list(fc or [])
        if any(_FRONT.search(str(f)) for f in names):
            return "page"
    return "server"


_PROG = {
    "en": {"title": "⏳ The work is done — the final checks are running",
           "prs": "Pull requests opened as drafts: {prs}.",
           "run": "Running now: {what}.", "journey": "the user-journey check on a local copy",
           "ci": "CI on {prs}", "ci_any": "CI", "and": " and ", "sep": ", ",
           "wait": "You get ONE final card with the result and Squad's recommendation when they finish "
                   "(at most {mins} minutes). Don't merge before it."},
    "levantine": {"title": "⏳ الشغل خلص — عم تنعمل الفحوصات الأخيرة",
                  "prs": "طلبات الدمج انفتحت كمسودة: {prs}.",
                  "run": "شغّالين هلق: {what}.", "journey": "تجربة رحلة المستخدم على نسخة محلية",
                  "ci": "الـ CI على {prs}", "ci_any": "الـ CI", "and": " و", "sep": "، ",
                  "wait": "رح توصلك بطاقة وحدة فيها النتيجة وتوصية Squad لما يخلصوا (بحدّ أقصى {mins} دقيقة). "
                          "لا تدمج قبلها."},
    "msa": {"title": "⏳ اكتمل العمل — تجري الفحوصات الأخيرة",
            "prs": "فُتحت طلبات الدمج كمسودات: {prs}.",
            "run": "يجري الآن: {what}.", "journey": "تجربة مسار المستخدم على نسخة محلية",
            "ci": "فحوصات CI على {prs}", "ci_any": "فحوصات CI", "and": " و", "sep": "، ",
            "wait": "ستصلك بطاقة واحدة فيها النتيجة وتوصية Squad عند انتهائها (خلال {mins} دقيقة على الأكثر). "
                    "لا تدمج قبلها."},
}


def progress_card(gate: Optional[dict], running: list, lang: str = "en", dialect: str = "",
                  mins: Optional[int] = None) -> str:
    """PURE. The short «final checks running» card. Arabic: fixed Levantine / MSA lines; another Arabic dialect →
    English slots (card_truth.finish renders them in the reader's dialect); other languages → English (the
    outbound layer translates it once)."""
    from chat import card_layout as cl  # noqa: PLC0415
    from v2 import card_sentences as _cs  # noqa: PLC0415
    from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
    ar = str(lang or "").lower().startswith("ar")
    key = (dialect if dialect in ("levantine", "msa") else "slot") if ar else "en"
    t = _PROG["en" if key == "slot" else key]
    sl = _cs.slot if key == "slot" else (lambda x: x)
    refs = [_prg.pr_ref(str(p.get("url"))) for p in (gate or {}).get("prs") or []
            if isinstance(p, dict) and p.get("url")]
    what = []
    if "journey" in running:
        what.append(t["journey"])
    if "ci" in running:
        w = ci_waiting_refs(gate)
        what.append(t["ci"].format(prs=t["sep"].join(w)) if w else t["ci_any"])
    bullets = [sl(t["prs"].format(prs=t["sep"].join(refs)))] if refs else []
    if what:
        bullets.append(sl(t["run"].format(what=t["and"].join(what))))
    bullets.append(sl(t["wait"].format(mins=int(mins or max_wait_s() // 60))))
    title = sl(t["title"])
    lines = [title, ""] + [f"• {b}" for b in bullets]
    return "\n".join(cl.rtl_line(x) if x.strip() else x for x in lines) if ar else "\n".join(lines)


# ── the box: finalize's card, sent once at the end of finalize ──────────────
def open_box(msg: str, *, gate: Optional[dict], unverified: bool, critic: bool, lang: str, results: Any = None,
             n_pr: int = 0, tenant_id: str = "") -> Optional[dict]:
    """None = flag off / no PR (the caller sends the card as before)."""
    if n_pr <= 0 or not msg or not enabled(tenant_id):
        return None
    prs: list = []
    for r in results or []:
        u = str(r.get("pr_url") or "") if isinstance(r, dict) else ""
        if u and u not in prs:
            prs.append(u)
    return {"msg": msg, "gate": gate, "unverified": bool(unverified), "critic": bool(critic), "lang": lang or "en",
            "surface": change_surface(results), "tail": [], "tenant_id": tenant_id, "prs": prs}


async def notice(box: Optional[dict], send: Callable[[str], Awaitable[Any]], text: str, lang: str) -> None:
    """A state notice: a bullet of the ONE card (box), else its own message as before (result_card.notice)."""
    from v2.orchestration import result_card as _rc  # noqa: PLC0415
    if box is None:
        await _rc.notice(send, text, lang)
        return
    from v2 import prelocalized as _pl  # noqa: PLC0415
    line = _pl.strip(_rc.one_lang(text, lang)).strip()
    if line and line not in box["tail"]:
        box["tail"].append(line)


async def tail_or_send(box: Optional[dict], send: Callable[[str], Awaitable[Any]], text: str) -> None:
    if box is None:
        await send(text)
    elif text and text.strip() and text.strip() not in box["tail"]:
        box["tail"].append(text.strip())


def _record(box: dict) -> dict:
    return {"msg": box["msg"], "unverified": box["unverified"], "critic": box["critic"], "lang": box["lang"],
            "surface": box["surface"], "tail": list(box["tail"])[:8], "at": time.time(),
            "prs": list(box.get("prs") or [])[:10]}


def details(rec: dict, gate: Optional[dict]) -> str:
    """The whole result card, slot markers removed, no LLM pass — what goes on the PR."""
    from v2 import card_sentences as _cs  # noqa: PLC0415
    from v2.orchestration import result_card as _rc  # noqa: PLC0415
    card = _rc.build(rec.get("msg") or "", gate=gate, unverified=bool(rec.get("unverified")),
                     critic=bool(rec.get("critic")), lang=rec.get("lang") or "en", tail=rec.get("tail") or [],
                     surface=rec.get("surface") or "")
    return str(card or "").replace(_cs.SLOT_START, "").replace(_cs.SLOT_END, "")


def _minimal(tenant_id: str = "") -> bool:
    from v2 import owner_minimal as _om  # noqa: PLC0415
    return _om.enabled(tenant_id)


async def _deliver(rec: dict, gate: Optional[dict], session: Optional[dict], spec_id: str, send: Callable,
                   tenant_id: str = "", get_spec: Optional[Callable] = None,
                   update_spec: Optional[Callable] = None) -> None:
    """The final: owner-chat-minimal on → the card goes to the PR and the owner gets the short final message;
    off → the ONE card as before."""
    if _minimal(tenant_id):
        from v2 import owner_minimal as _om  # noqa: PLC0415
        await _om.send_final(spec_id=spec_id, rec=rec, session=session, send=send, details=details(rec, gate),
                             prs=rec.get("prs") or None, get_spec=get_spec, update_spec=update_spec)
        return
    await send(await final_card(rec, gate, session))


async def final_card(rec: dict, gate: Optional[dict], session: Optional[dict]) -> str:
    from v2.orchestration import card_truth as _ct  # noqa: PLC0415
    from v2.orchestration import result_card as _rc  # noqa: PLC0415
    card = _rc.build(rec.get("msg") or "", gate=gate, unverified=bool(rec.get("unverified")),
                     critic=bool(rec.get("critic")), lang=rec.get("lang") or "en", tail=rec.get("tail") or [],
                     surface=rec.get("surface") or "")
    return await _ct.finish(card, session)


def _dialect(session: Optional[dict]) -> str:
    try:
        from v2 import translate_polish as _tp  # noqa: PLC0415
        s = session or {}
        uid, tid = str(s.get("phone") or ""), str(s.get("tenant_id") or "")
        d = _tp.arabic_dialect(user_id=uid, tenant_id=tid)
        if not _tp.stored_dialect(user_id=uid, tenant_id=tid):
            d = _tp.CARD_DEFAULT_DIALECT
        return d
    except Exception as e:  # noqa: BLE001
        _log.debug("result_settle.dialect_failed", error=type(e).__name__)
        return "levantine"


async def dispatch(box: Optional[dict], *, spec_id: str, session: Optional[dict],
                   send: Callable[[str], Awaitable[Any]], after: Optional[Callable[[], Awaitable[Any]]] = None,
                   get_spec: Optional[Callable] = None, update_spec: Optional[Callable] = None) -> str:
    """End of finalize. 'sent' (the final card now) | 'held' (progress card; the final one follows) | ''."""
    if box is None:
        return ""
    state = ""
    try:
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        rec = _record(box)
        _spec_now = get_spec(spec_id) if spec_id else None
        an = _an(_spec_now) if spec_id else {}
        running = pending(an, box.get("gate")) if spec_id else []
        tid = str(box.get("tenant_id") or "")
        from v2.orchestration import final_no_wait as _fnw  # noqa: PLC0415
        early = _fnw.early_sent(an, _spec_now or {}) if spec_id and _fnw.on(tid) else None
        if not early and running and spec_id and _fnw.on(tid):   # CI on a PR → armed, not sent now
            early = await _fnw.ci_arm_late(spec_id, rec, session, get_spec=get_spec, update_spec=update_spec)
        if early:
            # the short final already went out when the PRs opened — the long card goes to the PR,
            # the final is never sent twice; a changed verdict comes later as ONE follow-up line.
            if _minimal(tid):
                import asyncio  # noqa: PLC0415

                from v2 import owner_minimal as _om  # noqa: PLC0415

                # «Result sent to the requester» only when the early final WAS the result; a «⏳ still
                # finishing» final means the verdict follows (final_ready.followup) — say that instead
                from v2.orchestration import final_ready as _fr  # noqa: PLC0415
                _where = "result_pending" if _fr.waiting(early) else "result"
                await asyncio.to_thread(_om.divert, get_spec(spec_id) or {"id": spec_id}, details(rec, box.get("gate")),
                                        _where, get_spec=get_spec, update_spec=update_spec)
            update_spec(spec_id, analysis={KEY: {**rec, "sent_at": float(early.get("final_at") or time.time()),
                                                 "early": True, "nowait": True}})
            state = "sent"
        elif running and _fnw.on(tid):
            # nothing after the code holds the final — send it now; checks report on the PR
            await _deliver(rec, box.get("gate"), session, spec_id, send, tid, get_spec, update_spec)
            state = "sent"
            _cur = get_spec(spec_id) or {}
            held_now, _k = _fnw.real_hold(_an(_cur), rec.get("prs") or [])
            update_spec(spec_id, analysis={KEY: {**rec, "sent_at": time.time(), "nowait": True},
                                           _fnw.KEY: {**_fnw.fresh_state(_an(_cur), _cur), "sent_at": time.time(),
                                                      "held_at_send": bool(held_now or rec.get("unverified")),
                                                      "prs": list(rec.get("prs") or [])[:10]}})
        elif running:
            update_spec(spec_id, analysis={KEY: rec})
            if not _minimal(tid):   # no ⏳ card in the owner's chat — the final follows
                from v2.orchestration import card_truth as _ct  # noqa: PLC0415
                g = an.get("success_gate") or box.get("gate") or {}
                await send(await _ct.finish(progress_card(g, running, rec["lang"], _dialect(session)), session))
            elif rec.get("unverified"):   # never silence while the unverified card is held
                await send_held_line(spec_id, rec, session, send_text=send, get_spec=get_spec,
                                     update_spec=update_spec)
            state = "held"
        else:
            await _deliver(rec, box.get("gate"), session, spec_id, send, tid, get_spec, update_spec)
            state = "sent"
            if spec_id:
                update_spec(spec_id, analysis={KEY: {**rec, "sent_at": time.time()}})
        _log.info("result_settle.dispatched", spec_id=str(spec_id)[:16], state=state, running=",".join(running),
                  tail=len(rec["tail"]), early=bool(early))
        if spec_id and _fnw.on(tid):
            _fnw.finalize_done(spec_id, tid, get_spec=get_spec, update_spec=update_spec)   # then the deferred builds
            await __import__("v2.orchestration.final_ci_gate", fromlist=["_"]).tick(   # CI done?
                spec_id, get_spec=get_spec, update_spec=update_spec)
            if not running:
                await _fnw.followup(spec_id, get_spec=get_spec, update_spec=update_spec)
    except Exception as e:  # noqa: BLE001 — never lose the card: send it as before
        _log.warning("result_settle.dispatch_failed", error=type(e).__name__)
        if not state:
            try:
                await _deliver(_record(box), box.get("gate"), session, spec_id, send, str(box.get("tenant_id") or ""))
                state = "sent"
            except Exception as e2:  # noqa: BLE001
                _log.warning("result_settle.fallback_send_failed", error=type(e2).__name__)
    if after is not None:
        try:
            await after()
        except Exception as e:  # noqa: BLE001
            _log.warning("result_settle.after_failed", error=type(e).__name__)
    return state


# ── sq-merge-safety: a held / diverted unverified card still leaves ONE honest owner line ──
_HELD = {
    "en": "⚠️ The change is ready in the pull requests, but it is not confirmed yet that it builds and works — "
          "Squad keeps checking and will tell you",
    "levantine": "⚠️ التعديل جاهز بطلبات الدمج بس لسّا ما انتأكّد إنه بينبني ويشتغل — Squad رح يكمّل الفحص ويخبرك",
    "msa": "⚠️ التعديل جاهز في طلبات الدمج، لكن لم يُتأكَّد بعد من أنه يُبنى ويعمل — سيواصل Squad الفحص ويبلغك",
}


def held_line_on(tenant_id: str = "") -> bool:
    """held-card-line (default on; owner 2026-11-25: the held card «⚠️ Applied — but not yet verified…» was
    English and went to the PR — her chat got no honest word). "off" = silence as before."""
    return True


def held_line(lang: str = "en", dialect: str = "") -> str:
    """PURE. The one fixed honest line (owner's language / dialect; other languages → English, rendered once)."""
    if str(lang or "").lower().startswith("ar"):
        return _HELD["msa"] if dialect == "msa" else _HELD["levantine"]
    return _HELD["en"]


async def send_held_line(spec_id: str, rec: Optional[dict], session: Optional[dict], *,
                         send: Optional[Callable] = None, send_text: Optional[Callable] = None,
                         get_spec: Optional[Callable] = None,
                         update_spec: Optional[Callable] = None, claim: Optional[Callable] = None) -> bool:
    """ONE honest short line when the result card is held / diverted while unverified: once per request (claimed
    across processes + stamped on the card record), the request's own thread, the owner's language; the database
    line (lane A) appended when it applies. → sent. Never raises."""
    try:
        rec = rec if isinstance(rec, dict) else {}
        if not spec_id or not rec.get("unverified"):
            return False
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        spec = get_spec(spec_id) or {}
        tid = str(spec.get("tenant_id") or (session or {}).get("tenant_id") or "")
        if not held_line_on(tid):
            return False
        an = _an(spec)
        cur = an.get(KEY) if isinstance(an.get(KEY), dict) else {}
        if cur.get("owner_line_at"):
            return False
        from v2.orchestration import success_gate as sg  # noqa: PLC0415
        g = an.get(sg.GATE_KEY) if isinstance(an.get(sg.GATE_KEY), dict) else {}
        if sg.is_quiet(g):
            return False
        if claim is None:
            from utils.once import claim_once as claim  # noqa: PLC0415
        if not claim(f"held_card_line:{spec_id}", 7 * 86400):
            return False
        from v2 import owner_db_note as _odn  # noqa: PLC0415
        from v2 import owner_minimal as _om  # noqa: PLC0415
        lang, dialect = _om.lang_dialect(session, str(rec.get("lang") or ""))
        prs = list(rec.get("prs") or []) or _om.pr_urls_of(spec)
        text = _odn.append(held_line(lang, dialect), spec_id=spec_id, an=an, prs=prs, lang=lang, dialect=dialect,
                           update_spec=update_spec)
        target = g if g.get("phone") else {"phone": str((session or {}).get("phone") or spec.get("phone") or "-"),
                                          "channel": (session or {}).get("channel") or spec.get("channel"),
                                          "chat_id": (session or {}).get("chat_id")}
        with _om.allow(_om.FINAL):
            if send_text is not None:     # finalize's own request-bound sender (the request's thread)
                await send_text(text)
            else:
                await sg._send(target, text, send, spec=spec, where="held_card_line")
        now_rec = _an(get_spec(spec_id) or spec).get(KEY)
        update_spec(spec_id, analysis={KEY: {**(now_rec if isinstance(now_rec, dict) else rec),
                                             "owner_line_at": time.time()}})
        has_db = len(text.splitlines()) > 1
        _log.info("result_settle.held_line_sent", spec_id=spec_id[:16], lang=lang, dialect=dialect, db=has_db)
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("result_settle.held_line_failed", spec_id=str(spec_id)[:16], error=type(e).__name__)
        return False


def held_unsent(an: Optional[dict]) -> bool:
    rec = (an or {}).get(KEY)
    return isinstance(rec, dict) and not rec.get("sent_at") and enabled()


def settled_gate(an: dict) -> dict:
    """The gate as it stands now: the stored record + blockers + journey + per-PR holds (pure decide)."""
    from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    g = dict(an.get(sg.GATE_KEY) or {})
    g["blockers"] = sg.blockers_of(an)
    if isinstance(an.get("journey"), dict):
        g["journey"] = an["journey"]
    holds = []
    for p in g.get("prs") or []:
        if isinstance(p, dict) and p.get("url"):
            d = _prg.decide(an, pr_url=str(p["url"]), project_id=str(p.get("project_id") or ""))
            holds.append({"url": p["url"], "project_id": p.get("project_id"), "ready": d["ready"],
                          "reasons": d["reasons"], "failed": None})
    g["draft_holds"] = holds
    return g


def fresh_verdict(spec_id: str, verdict: Optional[dict], get_spec: Optional[Callable] = None) -> dict:
    """journey.finish: the gate record as it stands NOW (v1API#461's CI went green at 18:13; the journey ended at
    18:20 and re-wrote «the build/CI check is still running» from finalize's 18:08 verdict). Flag off → as given."""
    v = dict(verdict or {})
    try:
        if not enabled():
            return v
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        rec = _an(get_spec(spec_id)).get("success_gate") or {}
        v.update({k: rec[k] for k in ("status", "positive", "prs", "failing", "reasons") if k in rec})
    except Exception as e:  # noqa: BLE001
        _log.debug("result_settle.fresh_verdict_failed", error=type(e).__name__)
    return v


async def maybe_send(spec_id: str, *, force: bool = False, send: Optional[Callable] = None,
                     get_spec: Optional[Callable] = None, update_spec: Optional[Callable] = None,
                     claim: Optional[Callable] = None, session: Optional[dict] = None) -> bool:
    """Send the held final card once nothing runs any more (force: the wait is over). Never raises."""
    claimed = False
    try:
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        from v2.orchestration import success_gate as sg  # noqa: PLC0415
        spec = get_spec(spec_id) or {}
        an = _an(spec)
        rec = an.get(KEY)
        if not isinstance(rec, dict) or rec.get("sent_at") or not enabled(str(spec.get("tenant_id") or "")):
            return False
        g = an.get(sg.GATE_KEY) or {}
        if sg.is_quiet(g):
            return False
        running = pending(an)
        if running and not force:
            return False
        if claim is None:
            from utils.once import claim_once as claim  # noqa: PLC0415
        if not claim(f"result_settle:{spec_id}", claim_ttl_s()):
            return False
        claimed = True
        if session is None:
            try:
                import db  # noqa: PLC0415
                session = db.get_v2_session_by_id(str(spec.get("session_id") or "")) or {}
            except Exception as e:  # noqa: BLE001
                _log.debug("result_settle.session_failed", error=type(e).__name__)
                session = {}
        gate = settled_gate(an)
        hold = bool(g) and not g.get("positive") and sg.mode() == "on"
        tid = str(spec.get("tenant_id") or "")
        if _minimal(tid):   # the card → the PR, the short final → the request's thread

            async def _anchored(text: str) -> None:
                await sg._send(g, text, send, spec=spec, where="result_card")
            await _deliver(rec, gate if hold else None, session, spec_id, _anchored, tid, get_spec, update_spec)
        else:
            card = await final_card(rec, gate if hold else None, session)
            await sg._send(g, card, send, spec=spec, where="result_card")
        update_spec(spec_id, analysis={KEY: {**rec, "sent_at": time.time(), "forced": bool(force and running)}})
        _log.info("result_settle.sent", spec_id=spec_id[:16], forced=bool(force and running),
                  running=",".join(running))
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("result_settle.send_failed", spec_id=str(spec_id)[:16], error=type(e).__name__)
        if claimed and hold_cap_on():   # a failed send must not burn the once-claim
            try:
                from utils.once import release  # noqa: PLC0415
                release(f"result_settle:{spec_id}")
            except Exception as e2:  # noqa: BLE001
                _log.debug("result_settle.release_failed", error=type(e2).__name__)
        return False


async def after_journey(spec_id: str, rec: dict, gate_rec: dict, *, get_spec: Optional[Callable] = None) -> None:
    """journey.finish: the held card goes out now (it carries the journey line); no held card (or it already went
    out on a forced send) → the journey's own one line, as before."""
    try:
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        spec = get_spec(spec_id) or {}
        held = _an(spec).get(KEY)
        if isinstance(held, dict) and not held.get("sent_at") and enabled(str(spec.get("tenant_id") or "")):
            await maybe_send(spec_id)
            return
        from v2.orchestration import final_no_wait as _fnw  # noqa: PLC0415 — one line if it changed
        if await _fnw.followup(spec_id, get_spec=get_spec) == "sent":
            return   # the ONE follow-up line is the journey's news in the thread; its table is on the PR
        from v2.journey import verdict as vd  # noqa: PLC0415
        from v2.orchestration import success_gate as sg  # noqa: PLC0415
        if __import__("v2.orchestration.final_ci_gate", fromlist=["_"]).on(str(spec.get("tenant_id") or "")):
            import asyncio  # noqa: PLC0415 — the journey's line goes to the PR, never the chat

            from v2 import owner_minimal as _om  # noqa: PLC0415
            await asyncio.to_thread(_om.divert, spec, vd.card_line(rec, str(gate_rec.get("lang") or "en")), "journey")
            return
        await sg._send(gate_rec, vd.card_line(rec, str(gate_rec.get("lang") or "en")), None, spec=spec,
                       where="journey")
    except Exception as e:  # noqa: BLE001
        _log.warning("result_settle.after_journey_failed", error=type(e).__name__)


_SQL_HELD = ("SELECT id FROM specs WHERE analysis ? 'result_card_held' "
             "AND (analysis->'result_card_held'->>'sent_at') IS NULL "
             "AND updated_at > NOW() - INTERVAL '2 days' ORDER BY updated_at ASC LIMIT 30")


async def sweep_once(*, fetch_rows: Optional[Callable] = None, now: Optional[float] = None, **kw) -> dict:
    """success_gate_sweep: every held card whose checks ended (a missed trigger) or whose wait is over."""
    out = {"scanned": 0, "sent": 0}
    if not enabled():
        return out
    try:
        if fetch_rows is None:
            import db  # noqa: PLC0415

            def fetch_rows():
                return db.fetch_all(_SQL_HELD) or []
        rows = fetch_rows()
        get_spec = kw.pop("get_spec", None)
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        now = time.time() if now is None else now
        for r in rows:
            out["scanned"] += 1
            sid = str(r.get("id") or "")
            rec = _an(get_spec(sid)).get(KEY) or {}
            late = now - float(rec.get("at") or now) > max_wait_s()
            if await maybe_send(sid, force=late, get_spec=get_spec, **kw):
                out["sent"] += 1
    except Exception as e:  # noqa: BLE001
        _log.warning("result_settle.sweep_failed", error=type(e).__name__)
    return out


__all__ = ["KEY", "after_journey", "held_line", "held_line_on", "send_held_line", "claim_ttl_s", "hold_cap_on", "hold_cap_s", "change_surface", "ci_waiting_refs", "details", "dispatch", "enabled",
           "final_card",
           "fresh_verdict", "held_unsent", "max_wait_s", "maybe_send", "notice", "open_box", "pending",
           "progress_card", "settled_gate", "sweep_once", "tail_or_send"]
