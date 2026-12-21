"""v2/migration_owner.py — M4: ONE end-of-request owner card when a database change file
is still owed.

At finalize (success_gate.finalize_gate → v2/migration_check.end_check) every project of the
request with a PR is checked once over the request's own steps. When a database change file
is still owed — or a hand-written EF migration has no designer file / no [Migration]
attribute, or the model snapshot was not updated — the gate gets a needs_migration blocker
(the request is never reported done / ready) and the requester gets ONE card in the shared
layout (chat/card_layout.compose: title, context, what happened, files · why, recommendation,
the options each on its own line):

    🔁 Generate again    → confirm (second tap) → Squad re-checks out the PR branch, restores
                           the project, runs the stack's generator on the builder, commits an
                           ADDITIVE result to the SAME pull request and lifts the blocker;
                           destructive / empty / failed / merged → said plainly, nothing pushed.
    ✍️ I'll add it myself → confirm → recorded; no more alerts for it (the PR stays marked).

Languages (Alex 2026-11-08: "what if the messages are Turkish or German?"): EVERY customer text
here — card, evidence lines, button labels, confirmations, replies — is written ONCE in
English and rendered through the shared language layer (language_layer.translate_from_english)
into the request's STORED language (customer_outbound.session_lang: the request anchor's lang,
else the session's [lang:xx] tag — never re-detected from the card text). Any language the layer
supports; English on any failure; cached per (language, Arabic dialect, text). File paths travel as code spans,
so they stay verbatim. RTL languages (ar, fa, he, ur) get the RTL line marks + isolated Latin
runs; every other language is plain LTR. Texts sent through the normal outbound path are marked
pre-localized so they are never translated twice.

Owner-only (the workspace owner / admin — v2/repro_setting.is_owner, re-checked at every tap),
personal + single-use cards (chat/ui kind owner_request), audit_log with the real clicking user.
No internal tool / vendor names in any customer text. Never raises.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.migration_owner")

KIND = "owner_request"
OP = "migration"
GEN, SELF = "mig_gen", "mig_self"
SENT_PREFIX = "mig_card:"
CHOICE_PREFIX = "mig_owner:"
_RUNNING = set()
_SPEC_RUNNING = ("generating", "pending_approval", "approved", "revising", "executing")
RTL_LANGS = ("ar", "fa", "he", "ur")


def enabled() -> bool:
    return True


# ── languages: English once → the reader's language through the shared layer ──

def base_lang(lang: Any) -> str:
    return (str(lang or "en").strip().lower().replace("_", "-").split("-")[0]) or "en"


def is_rtl(lang: Any) -> bool:
    return base_lang(lang) in RTL_LANGS


_CACHE: dict = {}
_CACHE_MAX = 500


async def _layer_translate(text: str, lang: str) -> str:
    from v2.language_layer import translate_from_english  # noqa: PLC0415
    return await translate_from_english(text, lang)


def _reader_dialect(L: str) -> str:
    """The Arabic dialect the layer will render for the CURRENT reader ('' for non-Arabic).
    Same call the translator makes (translate_polish.lang_label → arabic_dialect(), reader
    from cost.context), so the cache key always matches the render it holds — a Levantine
    render is never served to an MSA reader or vice versa."""
    if L != "ar":
        return ""
    try:
        from v2 import translate_polish as _tp  # noqa: PLC0415
        return _tp.arabic_dialect()
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_owner.dialect_failed", error=type(e).__name__)
        return "msa"


async def render(text: str, lang: Any, *, translate: Optional[Callable] = None) -> str:
    """English → the reader's language, once, through the shared language layer (cached per
    (language, reader's Arabic dialect, text); English on any failure / empty answer).
    'en' → as is."""
    L = base_lang(lang)
    if not text or L == "en":
        return text
    key = (L, _reader_dialect(L), text)
    if key in _CACHE:
        return _CACHE[key]
    try:
        out = await (translate or _layer_translate)(text, L)
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_owner.translate_failed", lang=L, error=type(e).__name__)
        out = ""
    out = out if isinstance(out, str) and out.strip() else text
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.clear()
    _CACHE[key] = out
    return out


_LEAD = re.compile(r"^([^\w\s]+)\s+(.+)$", re.UNICODE)
_NUMBERED = re.compile(r"^\s*(\d+)[.)]\s*(.+?)\s*$")


async def render_labels(labels: list, lang: Any, *, translate: Optional[Callable] = None) -> list:
    """Button labels in the reader's language: ONE layer call for the whole set, the leading
    emoji kept outside the translation; any mismatch → the English labels."""
    if base_lang(lang) == "en" or not labels:
        return list(labels)
    parts = []
    for lab in labels:
        m = _LEAD.match(lab)
        parts.append((m.group(1), m.group(2)) if m else ("", lab))
    src = "\n".join(f"{i}. {words}" for i, (_e, words) in enumerate(parts, start=1))
    out = await render(src, lang, translate=translate)
    got: dict = {}
    for ln in (out or "").splitlines():
        m = _NUMBERED.match(ln)
        if m:
            got[int(m.group(1))] = m.group(2)
    if out == src or sorted(got) != list(range(1, len(parts) + 1)):
        return list(labels)
    return [(f"{e} {got[i]}" if e else got[i]) for i, (e, _w) in enumerate(parts, start=1)]


def finish(text: str, lang: Any) -> str:
    """A rendered card body → the channel-neutral layout text: markdown/code markers cleaned
    (paths stay verbatim), RTL marks + isolated Latin runs for RTL languages only."""
    from chat import card_layout as cl  # noqa: PLC0415
    lines = [cl.clean(ln).rstrip() for ln in (text or "").split("\n")]
    if is_rtl(lang):
        return "\n".join(cl.rtl_line(ln) for ln in lines)
    return "\n".join(cl.strip_bidi(ln) for ln in lines)


def _pre(text: str) -> str:
    """Already in the reader's language → never translated again by the outbound path."""
    from v2 import prelocalized  # noqa: PLC0415
    return prelocalized.mark(text)


# ── the card (English, from facts) ────────────────────────────────────────

def _code(text: str, paths: list) -> str:
    """Every known path as a code span (the language layer never translates code)."""
    ps = sorted({p for p in paths if p}, key=len, reverse=True)
    if not ps:
        return text
    rx = re.compile("(?<!\x60)(" + "|".join(re.escape(p) for p in ps) + ")(?!\x60)")
    return rx.sub(lambda m: "\x60" + m.group(1) + "\x60", text)


def why_line(e: dict) -> str:
    return f"{e.get('path') or ''} · {e.get('why') or 'changes the data model'}"


def _pr_ref(url: str) -> str:
    m = re.search(r"github\.com/[^/\s]+/([^/\s]+)/pull/(\d+)", url or "")
    return f"{m.group(1)} · PR #{m.group(2)}" if m else ""


def warning_lines(item: dict) -> list:
    out = []
    from v2 import migration_integrity as _mi  # noqa: PLC0415
    for w in item.get("warnings") or []:
        if w.get("kind") not in ("designer_missing", "snapshot_not_updated", "backdated"):
            out += _mi.summary([{"kind": w.get("kind"), "path": ", ".join(w.get("paths") or []),
                                 "detail": w.get("detail") or ""}])
            continue
        paths = ", ".join(w.get("paths") or [])
        k = w.get("kind")
        if k == "designer_missing":
            out.append("Written by hand without its designer file, so the database update may "
                       f"skip it: {paths}")
        elif k == "snapshot_not_updated":
            out.append("The database model snapshot was not updated with it.")
        elif k == "backdated":
            out.append(f"Its date is older than the newest existing one: {paths}")
    return out


def _paths(payload: dict) -> list:
    out = []
    for i in payload.get("items") or []:
        out += [str(e.get("path") or "") for e in i.get("entity") or []]
        for w in i.get("warnings") or []:
            out += [str(p) for p in w.get("paths") or []]
    return out


CHOOSE_LABELS = ("🔁 Generate again", "✍️ I'll add it myself")
CHOOSE_EFFECTS = ("Squad creates the database change file on the same pull request",
                  "you add it; no more alerts about it")
CONFIRM_LABELS = {GEN: ("✅ Yes — generate it", "↩️ No"), SELF: ("✅ Yes — I'll add it", "↩️ No")}


CONFIRM_EFFECTS = {GEN: ("Squad adds the file to the same pull request", "nothing changes"),
                   SELF: ("recorded; no more alerts about it", "nothing changes")}


def one_tap_on() -> bool:
    """migration-owner-one-tap (default on): one tap = recorded + the card closed '✓ chosen';
    no confirm card. Rollback = flag row off (the 2026-11-08 two-step flow)."""
    return True


def _options_block(labels, effects) -> str:
    """The options block — never a header over lines that only repeat the buttons."""
    if not any(effects):
        return ""
    return "Your options:\n" + "\n".join(f"{lab} — {eff}" if eff else lab
                                         for lab, eff in zip(labels, effects))


def card_english(payload: dict, *, buttons: bool = True) -> str:
    """PURE. The whole card in English (shared layout), paths as code spans."""
    body = card_body_english(payload, buttons=buttons)
    opts = _options_block(CHOOSE_LABELS, CHOOSE_EFFECTS) if buttons else ""
    return body + ("\n\n" + opts if opts else "")


def card_body_english(payload: dict, *, buttons: bool = True) -> str:
    """PURE. The card WITHOUT its options block (English)."""
    from chat import card_layout as cl  # noqa: PLC0415
    from v2.migration_check import REASON_EN  # noqa: PLC0415
    items = payload.get("items") or []
    owed = any(i.get("owed") for i in items)
    refs = " · ".join(r for r in (_pr_ref(i.get("pr_url") or "") for i in items) if r)
    what = [("This request changes the data model, but its pull request has no database change "
             "file for it.") if owed else
            "The database change file in this request needs a check before merging."]
    fail = next((i.get("failure") for i in items if i.get("failure")), "")
    if fail:   # card layout keeps 3 'what' lines: the tool's own line rides the reason's bullet
        line = next((i.get("error_line") for i in items if i.get("error_line")), "")
        what.append("Squad tried to create it automatically and couldn't: "
                    f"{REASON_EN.get(fail, REASON_EN['other'])}."
                    + (" What the tool said: \x60" + line.replace("\x60", "'") + "\x60" if line else ""))
    draft = " The pull request stays a draft until then." if any(i.get("draft") for i in items) else ""
    what.append(("Until it's there, the request is not marked done." if owed else
                 "Until it's fixed, the request is not marked done.") + draft)
    files = [why_line(e) for i in items for e in i.get("entity") or []][:6]
    warns = [w for i in items for w in warning_lines(i)][:4]
    sections = []
    if files:
        sections.append(("Files:", [f"• {f}" for f in files]))
    if warns:
        sections.append(("Also check:", [f"• {w}" for w in warns]))
    if not buttons:
        rec = ("Your workspace owner can ask Squad to generate it again. Don't merge before it's "
               "there.")
    elif owed:
        rec = ("Generate it again: Squad prepares the project and adds the file to the same pull "
               "request. Don't merge before it's there.")
    else:
        rec = ("Review the hand-written database change file before merging, or let Squad "
               "generate it again.")
    body = cl.compose(cl.Layout(emoji="⚠️", lang="en", title="Database change file needed",
                                project=refs, what=what, sections=sections, rec=rec))
    return _code(body, _paths(payload))


def confirm_english(choice: str, payload: dict) -> str:
    return confirm_body_english(choice, payload) + "\n\n" + _options_block(CONFIRM_LABELS[choice],
                                                                         CONFIRM_EFFECTS[choice])


def confirm_body_english(choice: str, payload: dict) -> str:
    from chat import card_layout as cl  # noqa: PLC0415
    refs = " · ".join(r for r in (_pr_ref(i.get("pr_url") or "") for i in payload.get("items") or []) if r)
    if choice == GEN:
        title = "Generate the database change file?"
        what = ["Squad prepares the project, creates the file and adds it to the same pull request. "
                "If it would remove or rename data, nothing is added and I tell you."]
    else:
        title = "Will you add the database change file yourself?"
        what = ["I record it and stop alerting about it. The pull request stays marked until the "
                "file is there."]
    return cl.compose(cl.Layout(emoji="⚠️", lang="en", title=title, project=refs, what=what))


async def _options(labels, effects, lang: Any, translate: Optional[Callable] = None) -> tuple:
    """(options block, labels) in the reader's language from ONE layer call over the header,
    the labels and their effects — the block and the real buttons always say the same thing
    (the layer alone keeps button labels in English)."""
    src = ["Your options:", *labels, *[e for e in effects if e]]
    got = await render_labels(src, lang, translate=translate)
    head, labs = got[0], got[1:1 + len(labels)]
    effs = iter(got[1 + len(labels):])
    eff = [next(effs) if e else "" for e in effects]
    if not any(eff):   # never a header over bare labels that only repeat the buttons
        return ("", labs)
    return (head + "\n" + "\n".join(f"{lb} — {e}" if e else lb for lb, e in zip(labs, eff)), labs)


async def card_text(payload: dict, lang: Any, *, buttons: bool = True,
                    translate: Optional[Callable] = None) -> str:
    """The card in the reader's language: the English body → ONE layer render; the options
    block from the same render as the buttons; layout marks last."""
    if base_lang(lang) == "en":
        return finish(card_english(payload, buttons=buttons), lang)
    body = await render(card_body_english(payload, buttons=buttons), lang, translate=translate)
    if buttons:
        opts = (await _options(CHOOSE_LABELS, CHOOSE_EFFECTS, lang, translate))[0]
        body += ("\n\n" + opts) if opts else ""
    return finish(body, lang)


async def confirm_text(choice: str, payload: dict, lang: Any,
                       translate: Optional[Callable] = None) -> str:
    if base_lang(lang) == "en":
        return finish(confirm_english(choice, payload), lang)
    body = await render(confirm_body_english(choice, payload), lang, translate=translate)
    opts = (await _options(CONFIRM_LABELS[choice], CONFIRM_EFFECTS[choice], lang, translate))[0]
    return finish(body + ("\n\n" + opts if opts else ""), lang)


async def choose_buttons(lang: Any, translate: Optional[Callable] = None) -> list:
    from chat.cards import Button  # noqa: PLC0415
    labs = (await _options(CHOOSE_LABELS, CHOOSE_EFFECTS, lang, translate))[1]
    return [Button(GEN, labs[0], "primary"), Button(SELF, labs[1])]


async def confirm_buttons(choice: str, lang: Any, translate: Optional[Callable] = None) -> list:
    from chat.cards import Button  # noqa: PLC0415
    labs = (await _options(CONFIRM_LABELS[choice], CONFIRM_EFFECTS[choice], lang, translate))[1]
    return [Button("yes", labs[0], "primary"), Button("no", labs[1])]


# ── where the card goes (the request's stored language) ──────────────────────

def _session_for_spec(spec_id: str) -> dict:
    import db  # noqa: PLC0415
    with db.get_cursor() as cur:
        cur.execute("SELECT id, tenant_id, phone, channel, chat_id, data, context_summary "
                    "FROM v2_sessions WHERE data->>'spec_id' = %s ORDER BY created_at DESC LIMIT 1",
                    (spec_id,))
        r = cur.fetchone()
        return dict(r) if r else {}


def origin_for(spec_id: str, fallback_lang: str = "en") -> Optional[dict]:
    """{tenant_id, user, origin(dict), thread_ts} of the request's requester, or None. The
    language is the request's stored one — customer_outbound.session_lang (anchor lang, else the
    session's [lang:xx] tag), else the caller's persisted reply language."""
    try:
        s = _session_for_spec(spec_id)
        if not s:
            return None
        d = s.get("data") if isinstance(s.get("data"), dict) else json.loads(s.get("data") or "{}")
        s = {**s, "data": d}
        anc = d.get("anchor") if isinstance(d.get("anchor"), dict) else {}
        from v2.customer_outbound import session_lang  # noqa: PLC0415
        lang = session_lang(s, anc)
        if lang == "en" and not (anc.get("lang") or "") and fallback_lang:
            lang = fallback_lang
        import db  # noqa: PLC0415
        tid = str(s.get("tenant_id") or "")
        user = db.get_user_by_phone(str(s.get("phone") or ""), tid) or {}
        if not user.get("id"):
            return None
        ch = str(anc.get("channel") or s.get("channel") or "web")
        import channels as _channels  # noqa: PLC0415
        o = {"tenant_id": tid, "user_id": str(user["id"]), "channel": ch,
             "phone": _channels.registry.session_key(ch, str(user["id"]), str(s.get("phone") or "")),
             "chat_id": str(anc.get("chat_id") or s.get("chat_id") or ""), "lang": lang}
        return {"tenant_id": tid, "user": user, "origin": o, "thread_ts": str(anc.get("root") or ""),
                "session_id": str(s.get("id") or "")}
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_owner.origin_failed", error=type(e).__name__)
        return None


def _is_owner(tenant_id: str, user: dict) -> bool:
    from v2 import repro_setting  # noqa: PLC0415
    return repro_setting.is_owner(tenant_id, user)


def _sig(payload: dict) -> str:
    keep = [{k: i.get(k) for k in ("project_id", "entity", "migrations", "warnings")}
            for i in payload.get("items") or []]
    return hashlib.sha1(json.dumps(keep, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _analysis(spec_id: str) -> dict:
    from v2.spec import get_spec  # noqa: PLC0415
    a = (get_spec(spec_id) or {}).get("analysis")
    return a if isinstance(a, dict) else {}


def _mark(spec_id: str, key: str, value: dict) -> None:
    from v2.spec import update_spec  # noqa: PLC0415
    update_spec(spec_id, analysis={key: value})
AUTO_TRIES = 2
AUTO_FAILED_EN = ("I couldn't finish the database part of this request on my own yet, so its pull request "
                  "stays a draft for now. I'll keep it marked until it's done.")
_AUTO_TASKS: set = set()


def auto_repair_on(tenant_id: str = "") -> bool:
    return True


async def auto_repair(spec_id: str, send: Optional[Callable] = None, *, run: Optional[Callable] = None,
                      tries: int = AUTO_TRIES) -> str:
    """Squad's own repair, quietly (notify=False), up to «tries» times. 'fixed' / 'nothing' / 'failed' (one plain
    line sent). Never raises."""
    try:
        if run is None:
            from v2 import migration_followup as _mf  # noqa: PLC0415
            run = _mf.run
        out: dict = {}
        for n in range(max(1, tries)):
            out = await run(spec_id, "", actor="system", trigger="auto", notify=False) or {}
            if out.get("error") == "nothing_owed":
                _log.info("migration_owner.auto_nothing_owed", spec_id=spec_id[:16])
                return "nothing"
            res = out.get("results") or []
            if res and all(r.get("ok") for r in res):
                _log.info("migration_owner.auto_fixed", spec_id=spec_id[:16], tries=n + 1,
                          how=[r.get("how") for r in res])
                return "fixed"
            if out.get("error") == "already_running":
                await asyncio.sleep(60)
        _log.warning("migration_owner.auto_failed", spec_id=spec_id[:16], error=out.get("error") or "",
                     why=[r.get("why") for r in out.get("results") or []])
        if send is not None:
            await send(AUTO_FAILED_EN)
        return "failed"
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_owner.auto_repair_failed", error=type(e).__name__)
        return "failed"


def _auto_repair_start(spec_id: str, send: Callable, payload: Optional[dict] = None) -> str:
    """Background repair (finalize never waits on the builder), once per evidence: a later sweep over the same
    evidence neither repairs again nor re-sends the line. Returns 'auto' / 'suppressed'."""
    try:
        sig = _sig(payload or {"spec_id": spec_id})
        if (_analysis(spec_id).get(SENT_PREFIX + "auto") or {}).get("sig") == sig:
            _log.info("migration_owner.auto_suppressed", spec_id=spec_id[:16])
            return "suppressed"
        _mark(spec_id, SENT_PREFIX + "auto", {"sig": sig, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    except Exception as e:  # noqa: BLE001 — never block the repair on the dedup record
        _log.debug("migration_owner.auto_dedup_failed", error=type(e).__name__)
    try:
        t = asyncio.get_running_loop().create_task(auto_repair(spec_id, send))
        _AUTO_TASKS.add(t)
        t.add_done_callback(_AUTO_TASKS.discard)
    except RuntimeError as e:
        _log.warning("migration_owner.auto_no_loop", error=str(e)[:80])
    return "auto"


async def surface(payload: Optional[dict], lang: str, send: Callable,
                  *, origin_of: Callable = origin_for, present: Optional[Callable] = None,
                  translate: Optional[Callable] = None) -> str:
    """ONE surface for the request. card on → the owner card (dedup per evidence, never
    again after «I'll add it myself»); card off → the M3 English message (the outbound path
    renders it once). Returns what was done. Never raises."""
    try:
        if not payload or not payload.get("items"):
            return ""
        spec_id = str(payload.get("spec_id") or "")
        if spec_id and auto_repair_on(str(payload.get("tenant_id") or "")):
            return _auto_repair_start(spec_id, send, payload)   # Squad fixes it, no card
        if not payload.get("card"):
            from v2 import migration_check as mc  # noqa: PLC0415
            ev = [e for i in payload["items"] for e in i.get("entity") or []]
            fail = next((i.get("failure") for i in payload["items"] if i.get("failure")), "")
            await send(mc.message_failed(ev, fail) if fail else mc.message_owed(ev))
            _log.info("migration_owner.message_sent", spec_id=spec_id[:16], projects=len(payload["items"]))
            return "message"
        an = await asyncio.to_thread(_analysis, spec_id) if spec_id else {}
        items = [i for i in payload["items"]
                 if (an.get(CHOICE_PREFIX + str(i.get("project_id"))) or {}).get("choice") != SELF]
        if not items:
            _log.info("migration_owner.card_suppressed", spec_id=spec_id[:16], why="owner_self")
            return "suppressed"
        payload = {**payload, "items": items}
        sig = _sig(payload)
        if (an.get(SENT_PREFIX + "card") or {}).get("sig") == sig:
            _log.info("migration_owner.card_suppressed", spec_id=spec_id[:16], why="already_sent")
            return "suppressed"
        o = await asyncio.to_thread(origin_of, spec_id, lang)
        lang = (o or {}).get("origin", {}).get("lang") or lang
        owner = bool(o) and await asyncio.to_thread(_is_owner, o["tenant_id"], o["user"])
        if not owner:
            await send(_pre(await card_text(payload, lang, buttons=False, translate=translate)))
            how = "text"
        else:
            from chat import ui  # noqa: PLC0415
            here = ui.Origin.of(o["origin"])
            btns = await choose_buttons(lang, translate=translate)
            data = {"op": OP, "stage": "choose", "spec_id": spec_id, "items": items,
                    "thread_ts": o.get("thread_ts") or "", "session_id": o.get("session_id") or ""}
            card = ui.make(here, KIND, await card_text(payload, lang, translate=translate), btns, data)
            txt = await (present or ui.present)(here, card, thread_ts=o.get("thread_ts") or "")
            if txt:
                await send(_pre(txt))
            how = "card"
        if spec_id:
            await asyncio.to_thread(_mark, spec_id, SENT_PREFIX + "card",
                                    {"sig": sig, "how": how, "lang": base_lang(lang),
                                     "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        _log.info("migration_owner.card_sent", spec_id=spec_id[:16], how=how, projects=len(items),
                  owed=sum(1 for i in items if i.get("owed")), lang=base_lang(lang))
        return how
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_owner.surface_failed", error=type(e).__name__)
        return ""


# ── the taps (initiatives/owner_ask.route_click → here) ──────────────────────

NOT_OWNER = "Only the workspace owner can do this."


def _audit(tenant_id: str, user: dict, what: str, details: dict, channel: str, spec_id: str) -> None:
    try:
        from security import audit  # noqa: PLC0415
        uid = str((user or {}).get("id") or "")
        audit.record(f"migration.owner_{what}", tenant_id=tenant_id, actor=uid or "unknown",
                     actor_name=str((user or {}).get("name") or uid)[:120], target=spec_id,
                     channel=channel or "chat", details=details)
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_owner.audit_failed", error=type(e).__name__)


async def click(here, user: dict, a: dict, key: str, data: dict) -> str:
    """A tap on the choose / confirm card (the card was claimed once by chat/ui). The card's
    stored language (here.lang) is the reader's."""
    lang = here.lang
    spec_id = str(data.get("spec_id") or "")
    if not enabled():
        return await render("This isn't enabled here.", lang)
    if not await asyncio.to_thread(_is_owner, here.tenant_id, user):
        _audit(here.tenant_id, user, "refused", {"key": key, "why": "not_owner"}, here.channel, spec_id)
        return await render(NOT_OWNER, lang)
    from chat import ui  # noqa: PLC0415
    thread = str(data.get("thread_ts") or "")
    if data.get("stage") == "choose" and key in (GEN, SELF) and one_tap_on():
        # one tap = recorded (chat/ui already closed the card '✓ <label> · <who>'); no confirm card
        return await _decide(here, user, data, key, spec_id, lang)
    if data.get("stage") == "choose" and key in (GEN, SELF):
        btns = await confirm_buttons(key, lang)
        card = ui.make(here, KIND, await confirm_text(key, data, lang), btns,
                       {**data, "stage": "confirm", "choice": key})
        return await ui.present(here, card, thread_ts=thread)
    if data.get("stage") != "confirm":
        return await render("This button isn't valid any more.", lang)
    choice = str(data.get("choice") or "")
    if key != "yes":
        btns = await choose_buttons(lang)
        card = ui.make(here, KIND, await card_text(data, lang), btns,
                       {**data, "stage": "choose", "choice": ""})
        await ui.present(here, card, thread_ts=thread)
        return await render("↩️ OK — nothing changed.", lang)
    return await _decide(here, user, data, choice, spec_id, lang)


async def _decide(here, user: dict, data: dict, choice: str, spec_id: str, lang: str) -> str:
    """The owner's choice, recorded once (audit + spec.analysis); 🔁 starts the follow-up."""
    projects = [str(i.get("project_id") or "") for i in data.get("items") or []]
    _audit(here.tenant_id, user, "choice", {"choice": choice, "projects": projects}, here.channel, spec_id)
    _log.warning("migration_owner.choice", spec_id=spec_id[:16], choice=choice,
                 actor=str(user.get("id") or "")[:24], projects=len(projects))
    if choice == SELF:
        at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for pid in projects:
            await asyncio.to_thread(_mark, spec_id, CHOICE_PREFIX + pid,
                                    {"choice": SELF, "actor": str(user.get("id") or ""), "at": at})
        return await render("✍️ OK — you'll add the database change file yourself. No more alerts "
                            "about it; the pull request stays marked until it's there.", lang)
    if choice == GEN:
        if spec_id in _RUNNING:
            return await render("⏳ Already generating it — I'll post the result here.", lang)
        _RUNNING.add(spec_id)
        from v2 import migration_followup as _mf  # noqa: PLC0415
        job = (_mf.from_card(here, user, data) if _mf.enabled() else _generate_and_report(here, user, data))
        task = asyncio.get_running_loop().create_task(job)
        _BG.add(task)
        task.add_done_callback(_BG.discard)
        return await render("🔁 On it — preparing the project and creating the database change "
                            "file. I'll post the result here.", lang)
    return await render("This button isn't valid any more.", lang)


_BG: set = set()


async def _generate_and_report(here, user: dict, data: dict) -> None:
    spec_id = str(data.get("spec_id") or "")
    lang = here.lang
    try:
        results = []
        for item in data.get("items") or []:
            results.append(await regenerate(spec_id, item, here.tenant_id))
        _audit(here.tenant_id, user, "generate_result",
               {"results": [{k: r.get(k) for k in ("project_id", "ok", "why", "files", "sha")}
                            for r in results]}, here.channel, spec_id)
        await _post(here, finish(await render(_code(result_text(results), [
            f for r in results for f in r.get("files") or []]), lang), lang),
            str(data.get("thread_ts") or ""))
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_owner.generate_failed", error=type(e).__name__)
        await _post(here, await render("⚠️ Generating the database change file failed — nothing "
                                       "was changed.", lang), str(data.get("thread_ts") or ""))
    finally:
        _RUNNING.discard(spec_id)


_WHY = {
    "pr_merged": "the pull request is already merged — add it in a new request",
    "pr_closed": "the pull request is closed",
    "running": "the request is still running — try again when it ends",
    "no_workspace": "I couldn't check out the pull request",
    "empty": "there is nothing to add — the database model already matches",
    "push_failed": "I couldn't push it to the pull request",
    "no_project": "I can't find this project any more",
    "not_sound": "the generated file failed Squad's checks, so it wasn't added",
}


def result_text(results: list) -> str:
    """PURE. The English reply after a 🔁 Generate again run (rendered by the caller)."""
    from v2.migration_check import REASON_EN  # noqa: PLC0415
    lines = []
    for r in results or []:
        ref = _pr_ref(r.get("pr_url") or "") or str(r.get("project_id") or "")
        if r.get("ok") and r.get("how") == "nothing_needed":   # the generator found no change
            lines.append(f"✅ {ref}: the database change files are already complete — nothing to add.")
            continue
        if r.get("ok"):
            files = ", ".join(r.get("files") or [])
            lines.append(f"✅ {ref}: added the database change file ({files}). Review it before merging.")
            trimmed = sorted({str(t.get("table") or "") for t in r.get("trimmed_ops") or []} - {""})
            if trimmed:
                lines.append(f"   It covers only this request's tables; {len(trimmed)} older difference(s) between "
                             f"the code and the database history on other tables ({', '.join(trimmed[:4])}"
                             f"{' …' if len(trimmed) > 4 else ''}) were left out — they were already there "
                             f"before this request.")
            continue
        why = r.get("why") or "other"
        lines.append(f"⚠️ {ref}: not added — {_WHY.get(why) or REASON_EN.get(why, REASON_EN['other'])}.")
    return "\n".join(lines) or "Nothing to do."


async def _post(here, text: str, thread_ts: str = "") -> None:
    """Plain text (already in the reader's language) in the card's chat. Never raises."""
    try:
        import channels as _channels  # noqa: PLC0415
        await _channels.send_text(here.phone or here.user_id, text, channel=here.channel or "web",
                                  chat_id=here.chat_id or None, reply_to=thread_ts or None,
                                  tenant_id=here.tenant_id or None)
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_owner.post_failed", error=type(e).__name__)


# ── 🔁 Generate again: the PR branch, the builder, the same pull request ─────

def _changed_lines(patch: str) -> str:
    """PURE. Only the added / removed lines of a unified diff (context lines are not the change)."""
    return "\n".join(ln[1:] for ln in str(patch or "").splitlines()
                     if ln[:1] in "+-" and not ln.startswith(("+++", "---")))


def _pr_patches(tenant_id: str, pr_url: str) -> dict:
    """{file: patch} of the pull request (GitHub files API, ≤ 3 pages). {} on any failure."""
    m = re.search(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)", pr_url or "")
    if not m:
        return {}
    try:
        from initiatives import bounds_modify as bm  # noqa: PLC0415
        httpx, h, ok = bm._gh(tenant_id, m.group(1))
        if not ok:
            return {}
        out: dict = {}
        for page in (1, 2, 3):
            r = httpx.get(f"https://api.github.com/repos/{m.group(1)}/pulls/{m.group(2)}/files",
                          params={"per_page": 100, "page": page}, headers=h, timeout=20)
            if r.status_code != 200:
                break
            rows = r.json() or []
            out.update({str(f.get("filename") or ""): str(f.get("patch") or "") for f in rows
                        if isinstance(f, dict)})
            if len(rows) < 100:
                break
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_owner.pr_patches_failed", error=type(e).__name__)
        return {}


def scope_trim(ws: str, bodies: list, item: dict, tenant_id: str, *,
               pr_diffs: Optional[Callable] = None) -> list:
    """migration-scope-trim on the 🔁 / follow-up path (sq-advisor-migration 2026-11-18): the
    step path (migration_check._run_step) already trims EF ops on tables the change never
    mentions, but 'generate again' classified the WHOLE 'dotnet ef migrations add' output, so
    pre-existing model↔snapshot drift on unrelated tables still made a new-table migration
    'destructive' (Example «Advisor», v1API#452). Same rule here: the change = the PR's
    added/removed lines + the request's entity evidence; tables this migration creates are
    always in scope. Trims the body files in place; returns the trimmed ops. Never raises."""
    from v2 import migration_autogen as ma  # noqa: PLC0415
    trimmed: list = []
    try:
        ev = item.get("entity") or []
        srcs = {}
        for bf in bodies:
            with open(os.path.join(ws, bf), encoding="utf-8", errors="replace") as fh:
                srcs[bf] = fh.read()
        # cheap pre-check with the evidence alone (a SUPERSET of what the PR diff would trim):
        # nothing to trim → no network call
        if not any(ma.trim_out_of_scope(s, ma.mentioned_names({}, ev))[1] for s in srcs.values()):
            return []
        patches = (pr_diffs or _pr_patches)(tenant_id, str(item.get("pr_url") or "")) or {}
        mentioned = ma.mentioned_names({f: _changed_lines(p) for f, p in patches.items()}, ev)
        for bf, src in srcs.items():
            new, trim = ma.trim_out_of_scope(src, mentioned)
            if trim:
                with open(os.path.join(ws, bf), "w", encoding="utf-8") as fh:
                    fh.write(new)
                trimmed += trim
        if trimmed:
            _log.warning("migration_owner.scope_trimmed", n=len(trimmed), patches=len(patches),
                         tables=sorted({t["table"] for t in trimmed})[:8])
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_owner.scope_trim_failed", error=type(e).__name__)
    return trimmed


def _git(cwd: str, *args: str, timeout: int = 120):
    from workspace.safe_subprocess import safe_run  # noqa: PLC0415
    return safe_run(["git", *args], cwd=cwd, deadline_seconds=timeout)


def _spec_state(spec_id: str) -> str:
    from v2.spec import get_spec  # noqa: PLC0415
    return str((get_spec(spec_id) or {}).get("state") or "")


def _pr_state(tenant_id: str, url: str) -> dict:
    from initiatives import pr_auto_reopen as par  # noqa: PLC0415
    return par._state(tenant_id, url) or {}


async def regenerate(spec_id: str, item: dict, tenant_id: str, *, run_builder: Optional[Callable] = None,
                     ensure_ws: Optional[Callable] = None, push: Optional[Callable] = None,
                     get_project: Optional[Callable] = None, pr_state: Optional[Callable] = None,
                     spec_state: Optional[Callable] = None, workspace: str = "",
                     commit_note: str = "owner: generate again",
                     pr_diffs: Optional[Callable] = None) -> dict:
    """Re-run the generator for one project of the request on its PR branch. Never raises."""
    from v2 import migration_autogen as ma  # noqa: PLC0415
    from v2 import migration_check as mc  # noqa: PLC0415
    pid = str(item.get("project_id") or "")
    out: dict = {"project_id": pid, "pr_url": item.get("pr_url") or "", "ok": False}
    try:
        if (spec_state or _spec_state)(spec_id) in _SPEC_RUNNING:
            return {**out, "why": "running"}
        st = await asyncio.to_thread(pr_state or _pr_state, tenant_id, out["pr_url"])
        if st.get("merged"):
            return {**out, "why": "pr_merged"}
        if st.get("state") == "closed":
            return {**out, "why": "pr_closed"}
        import db  # noqa: PLC0415
        project = (get_project or db.get_project)(pid) or {}
        branch = str(item.get("branch") or "")
        if not project or not branch:
            return {**out, "why": "no_project" if not project else "no_workspace"}
        project = {**project, "tenant_id": project.get("tenant_id") or tenant_id}
        from v2 import workspace_pool  # noqa: PLC0415
        from v2.orchestration import spec_pipeline_v2 as sp2  # noqa: PLC0415
        ws = workspace or workspace_pool.workspace_path(spec_id, pid)
        if not await (ensure_ws or sp2._lheavy_ensure_workspace)(
                spec_id=spec_id, project_id=pid, project=project, branch=branch, force=True):
            return {**out, "why": "no_workspace"}
        stack = str(item.get("stack") or "ef")
        paths = [str(e.get("path") or "") for e in item.get("entity") or []]
        ef_proj, ef_startup, dj_app = "", "", ""
        if stack == "ef":
            ef_proj, ef_startup = ma.resolve_ef_projects(ws, paths)
        elif stack == "django":
            dj_app = ma.resolve_django_app(ws, paths)
        name = "Squad_database_change_" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M")
        cmd = ma.build_migration_command(stack, name=name, ef_project=ef_proj,
                                         ef_startup=ef_startup, django_app=dj_app)
        if not cmd:
            return {**out, "why": "other"}
        if run_builder is None:
            from v2.tools.local_tools import _run_via_builder as run_builder  # noqa: PLC0415
        restore = (await asyncio.to_thread(mc.ensure_restored, ws, ef_proj, ef_startup, run_builder)
                   if stack == "ef" else {"ran": False})
        before = ma.list_migration_files(ws, stack)
        from v2 import migration_designtime as _dt  # noqa: PLC0415
        _dt.purge_leftovers(ws, lambda a, **k: _git(ws, *a[1:]))
        if stack == "ef":   # one retry with a temporary factory
            run, dt_info = await asyncio.to_thread(_dt.run_with_fallback, run_builder, cmd, ws, 600,
                                                   ef_project=ef_proj, ef_startup=ef_startup,
                                                   changed_paths=paths)
            out["designtime"] = dt_info.get("fallback") or ""
        else:
            run = await asyncio.to_thread(run_builder, cmd, ws, 600)
        rc = run[0] if run else -1
        new = sorted(ma.list_migration_files(ws, stack) - before)
        bodies = [f for f in new if ma.is_migration_body(f, stack)]
        dirs = sorted({os.path.dirname(f) for f in new if os.path.dirname(f)})

        def _undo():
            if dirs:
                _git(ws, "checkout", "--", *dirs)
                _git(ws, "clean", "-fd", "--", *dirs)

        if rc != 0:
            _undo()
            klass = mc.classify_failure(rc, run[1] if run else "", run[2] if run else "",
                                        timed_out=bool(run and run[3]), ran=bool(run),
                                        assets_missing=bool(restore.get("still_missing")))
            tl = mc.tail(run[1] if run else "", run[2] if run else "", ws)
            _log.warning("migration_owner.generate_failed", spec_id=spec_id[:16], rc=rc,
                         failure_class=klass, tail=tl[-1500:])
            return {**out, "why": klass, "error_line": mc.error_line(tl)}
        if not bodies:
            _undo()
            return {**out, "why": "empty"}
        trimmed = (scope_trim(ws, bodies, item, tenant_id, pr_diffs=pr_diffs)
                   if stack == "ef" and ma.scope_trim_on() else [])
        if trimmed:
            out["trimmed_ops"] = trimmed[:20]
        classes, destructive_ops = [], []
        for bf in bodies:
            try:
                with open(os.path.join(ws, bf), encoding="utf-8", errors="replace") as fh:
                    src = fh.read()
                classes.append(ma.classify_migration(src, stack))
                if stack == "ef":
                    destructive_ops += [{"op": op, "table": t} for _s, _e, op, t
                                        in ma.ef_statements(ma._ef_up_body(src))
                                        if ma._EF_DESTRUCTIVE.search("migrationBuilder." + op)]
            except OSError as oe:
                _log.debug("migration_owner.body_read_failed", error=type(oe).__name__)
                classes.append("additive")
        if "destructive" in classes or "additive" not in classes:
            _undo()
            if "destructive" in classes:
                _log.warning("migration_owner.destructive_not_committed", spec_id=spec_id[:16],
                             ops=destructive_ops[:8], trimmed=len(trimmed))
            return {**out, "why": "destructive" if "destructive" in classes else "empty",
                    "destructive_ops": destructive_ops[:8]}
        _git(ws, "add", "--", *dirs)
        staged = [ln.strip() for ln in (_git(ws, "diff", "--cached", "--name-only").stdout or "").splitlines()
                  if ln.strip()]
        if _dt.leftover_factories(staged) or any(not any(s.startswith(d + "/") for d in dirs) for s in staged):
            _git(ws, "reset", "-q")
            _undo()
            _log.error("migration_owner.unexpected_staged", files=staged[:8])
            return {**out, "why": "other"}
        from v2 import migration_check as _mc  # noqa: PLC0415
        integ = _mc.integrity(ws, lambda a, **k: _git(ws, *a[1:]))
        if integ:
            _git(ws, "reset", "-q")
            _undo()
            _log.warning("migration_owner.generated_not_sound", kinds=[p.get("kind") for p in integ][:6])
            return {**out, "why": "not_sound", "integrity": integ}
        r = _git(ws, *__import__("branding").git_identity(), "commit",
                 "-m", __import__("branding").commit_subject(f"add the database change file ({commit_note})", "feat"),
                 timeout=300)
        sha = (_git(ws, "rev-parse", "HEAD").stdout or "").strip()
        if getattr(r, "returncode", 1) != 0 or not sha:
            _undo()
            return {**out, "why": "other"}
        ok, err = await (push or sp2._lheavy_push_branch)(spec_id=spec_id, project_id=pid,
                                                          project=project, branch=branch,
                                                          expected_commit_sha=sha)
        if not ok:
            _log.warning("migration_owner.push_failed", spec_id=spec_id[:16], error=str(err)[:200])
            return {**out, "why": "push_failed"}
        from v2.orchestration import success_gate as sg  # noqa: PLC0415
        sg.clear_blocker(spec_id, mc.NEEDS_MIGRATION, pid)
        texts = []
        for bf in bodies:
            try:
                with open(os.path.join(ws, bf), encoding="utf-8", errors="replace") as fh:
                    texts.append(fh.read(400_000))
            except OSError as oe:
                _log.debug("migration_owner.body_reread_failed", error=type(oe).__name__)
        from v2 import migration_autogen as _ma2  # noqa: PLC0415
        up = "\n".join(_ma2._ef_up_body(t) if stack == "ef" else t for t in texts)
        tables = sorted(set(re.findall(r"CreateTable\s*\(\s*name:\s*\"(\w+)\"", up)))
        ops = sorted(set(re.findall(r"migrationBuilder\.([A-Z]\w*)", up)))
        mc.save_record(spec_id, pid, "owner_regen", {"stack": stack, "action": "generated_additive",
                                                     "migrations_added": bodies[:8], "integrity": [],
                                                     "columns": mc.columns_of("\n".join(texts)),
                                                     "created_tables": tables[:20], "up_ops": ops[:20],
                                                     "snapshot_touched": True, "todo_index": 999,
                                                     "trimmed_ops": trimmed[:20],
                                                     "sha": sha[:12], "branch": branch})
        out.update(created_tables=tables[:20], up_ops=ops[:20])
        _log.warning("migration_owner.generated", spec_id=spec_id[:16], project=pid[:20],
                     bodies=bodies[:5], sha=sha[:12])
        return {**out, "ok": True, "files": [os.path.basename(b) for b in bodies][:4], "sha": sha[:12],
                "paths": new[:12]}
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_owner.regenerate_failed", error=type(e).__name__)
        return {**out, "why": "other"}


__all__ = ["surface", "click", "card_text", "card_english", "confirm_text", "regenerate",
           "result_text", "render", "render_labels", "finish", "is_rtl", "base_lang",
           "choose_buttons", "confirm_buttons", "origin_for", "why_line", "GEN", "SELF", "OP"]
