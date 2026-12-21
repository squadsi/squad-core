"""chat/ui.py — interactive cards that are NOT gate decisions (CHAT-UX P3).

  menu            /project with no args: 🆕 New project · 📂 My projects · 📊 Status
                  (also "I couldn't find that project": 🆕 Start it · 📂 My projects)
  projects_list   /projects: one button per project (→ its status) + 🆕 New project
  intent_confirm  "I want a new project: …" → what Squad understood:
                  ✅ Start · ✏️ Change · 🔁 kind · 🛠 It's a task
  intent_ask      medium confidence: 📁 Start a project · 🛠 It's a task (· 📊 Status)
  disambig        several projects match: up to 3 project buttons + 📂 Other…
  repo_pick       repos not given (v2, hotfix 2026-10-26): projects span several
                  repos → Slack: a multi-select of ALL tenant repos (≤ 100),
                  pre-selected by relevance to name + goal, + ✅ Use selected ·
                  🔎 All repos · 🆕 No repo yet · ✏️ Type names; WhatsApp /
                  Telegram / text: the numbered full list, reply "7,8" / names /
                  all / none / ok. Typed names (comma-separated, fuzzy) also
                  answer an open card without a click — old v1 cards included.
  kind_pick       repo code unknown: 🔁 Existing code · 🧱 New build
  repo_create     Phase 5 — a NEW project without a repo: create an empty repo on
                  GitHub (deep link + App access link) · 🔄 I created it — check
                  again · ✏️ Use another repo (initiatives/greenfield.py)
  timeline        Phase 4 (/project timeline, "when will X be done?"): progress +
                  blockers + Squad vs human time + date range; 🚧 Blockers ·
                  📊 Status (· ✅ Approve <gate> when a gate waits for this user —
                  the same /project approve handler + checks as a decision card)

Same ui_actions rows / callback ids ('sqa:<id>:<key>') as the decision
cards, so one Slack click handler and one WhatsApp numbered map serve both.
They are PERSONAL (actor_user_id = the user who asked; anybody else's click
is refused), SINGLE-USE (claim open → used; a second tap says "already
used"), carry no decision_id and no initiative_id (the gate sweep never
touches them), and every follow-up re-checks Projects visibility.

Rendering: Slack → Block Kit posted in the chat (the copy is closed after a
click); WhatsApp / Telegram → numbered text + numbered_map (flag
chat-buttons-wa), else plain text with the typed alternatives.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

import channels as _channels
from chat import cards, render_text, repo
from chat.cards import Button, Card, t
from observability.logging import get_logger

log = get_logger(__name__)

# 2026-10-26 guided flow (chat/guide_cards.py): guide · inv_decision ·
# review_step · page · name_clash · clash_confirm
GUIDE_KINDS = ("guide", "inv_decision", "review_step", "page", "name_clash", "clash_confirm")
UI_KINDS = ("menu", "projects_list", "intent_confirm", "intent_ask", "disambig", "repo_pick",
            "kind_pick", "kind_switch", "timeline", "repo_create", "progress",
            "project_control", "decision_change", "pr_triage", "no_merge",
            "merge_batch", "step_redo", "owner_request") + GUIDE_KINDS
# Reusable (never claimed / closed): the 📊 Project status button on a
# progress card (initiatives/progress.py) works every time it is tapped; a
# decision card's ❓ / 🔎 and a page's ◀️ ▶️ ⬅️ never use the card up (its
# options claim it themselves — chat/guide_cards.decide).
REUSABLE_KINDS = ("progress", "inv_decision", "page", "pr_triage", "no_merge", "merge_batch")
MAX_PROJECT_BUTTONS = 4
MAX_REPO_BUTTONS = 4      # v1 repo_pick cards (still open in chats) — keys r1..r4
MAX_REPO_SELECT = 100     # Slack multi_static_select limit
REPO_PICK_V = 2
_DONE = ("done", "cancelled", "archived")
_STATUS_EN = {"draft": "being set up", "kickoff": "kickoff discussion", "review": "code review",
              "inventory": "taking stock of the code", "inventory_review": "decisions on the code",
              "correction": "decisions on the code",
              "planning": "planning", "executing": "in progress", "done": "done ✅",
              "cancelled": "terminated 🛑", "paused": "paused ⏸️", "archived": "terminated 🛑",
              "discovery": "discovery 🔎"}
_STATUS_AR = {"draft": "عم نجهّزه", "kickoff": "نقاش البداية", "review": "مراجعة الكود",
              "inventory": "عم نجرد الكود", "inventory_review": "قرارات عالكود",
              "correction": "قرارات عالكود",
              "planning": "تخطيط", "executing": "شغّال", "done": "خلص ✅",
              "cancelled": "منتهي 🛑", "paused": "موقّف ⏸️", "archived": "منتهي 🛑",
              "discovery": "استكشاف 🔎"}
_GATE_EN = {"charter": "project sheet", "plan": "plan", "checkin": "check-in",
            "milestone_done": "goal done?", "spec_no_pr": "question", "spec_retry": "question",
            "spec_fix": "question", "spec_hold": "question", "spec_run": "question",
            "stale_decision":
            "old decision", "question": "question", "qchoice": "question", "replan": "plan change"}
_GATE_AR = {"charter": "ورقة المشروع", "plan": "الخطة", "checkin": "جلسة قبل الهدف",
            "milestone_done": "خلص الهدف؟", "spec_no_pr": "سؤال", "spec_retry": "سؤال",
            "spec_fix": "سؤال", "spec_hold": "سؤال", "spec_run": "سؤال",
            "stale_decision": "قرار قديم",
            "question": "سؤال", "qchoice": "سؤال", "replan": "تغيير الخطة"}


@dataclass
class Origin:
    """Where the conversation is: the chat a card goes to and the session
    identity on that channel (Slack: the Squad user id; WhatsApp /
    Telegram: the phone). Sessions stay per channel (2026-05-11)."""
    tenant_id: str
    user_id: str
    channel: str
    phone: str
    chat_id: str
    lang: str = "en"

    def as_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def of(cls, d: dict) -> "Origin":
        d = d or {}
        return cls(**{k: str(d.get(k) or "") for k in ("tenant_id", "user_id", "channel",
                                                         "phone", "chat_id")},
                   lang=str(d.get("lang") or "en"))


def origin_from_ctx(ctx, lang: str = "en") -> Origin:
    """CommandContext → Origin. The session key follows the channel adapter
    (channels.session_key: user id on add-ons that key sessions by user)."""
    ch = ctx.channel or "web"
    phone = _channels.registry.session_key(ch, ctx.user_id, ctx.channel_user_id or ctx.user_id)
    return Origin(ctx.tenant_id, ctx.user_id, ch, phone or ctx.user_id,
                  ctx.channel_chat_id or ctx.channel_user_id or "", lang or "en")


# ── building ─────────────────────────────────────────────────────────────

def _clip(s: str, n: int = 28) -> str:
    s = re.sub(r"\s+", " ", (s or "").strip())
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def make(origin: Origin, kind: str, body: str, buttons: list, data: Optional[dict] = None) -> dict:
    """Create the ui_actions row; returns the card payload (JSON-safe)."""
    seen: set = set()   # a key twice = Slack rejects the blocks (duplicate action_id)
    options = [asdict(b) for b in cards.localize_buttons(buttons, origin.lang)
               if not (b.key in seen or seen.add(b.key))]
    if "ini_" in (body or ""):   # 2026-10-26: names, never internal ids
        from initiatives import guide  # noqa: PLC0415
        body = guide.scrub_ids(body, tenant_id=origin.tenant_id, lang=origin.lang)
    aid = repo.create_action(
        tenant_id=origin.tenant_id, actor_user_id=origin.user_id, kind=kind, initiative_id="",
        decision_id=None, options=options,
        subject={"body": body[:6000], "lang": origin.lang, "ui": data or {},
                 "origin": origin.as_dict()})
    log.info("chat_ui_card", tenant_id=origin.tenant_id, user_id=origin.user_id, kind=kind,
             action_id=aid, channel=origin.channel, n=len(options))
    return {"action_id": aid, "kind": kind, "text": body, "options": options,
            "lang": origin.lang, "origin": origin.as_dict()}


def _card_obj(p: dict) -> Card:
    return Card(kind=p.get("kind") or "menu", text=p.get("text") or "",
                actions=[Button(**o) for o in p.get("options") or []], lang=p.get("lang") or "en")


def session_key(channel: str, user_id: str, handle: str) -> str:
    """Conversation key for a sender (see channels.registry.session_key)."""
    return _channels.registry.session_key(channel, user_id, handle)


def is_shared_chat(origin_or_channel, chat_id: str = "") -> bool:
    """True when the chat is a group/channel on an add-on (personal cards are
    never posted there; replies there are ephemeral)."""
    if isinstance(origin_or_channel, Origin):
        return _channels.registry.is_shared_chat(origin_or_channel.channel, origin_or_channel.chat_id)
    return _channels.registry.is_shared_chat(origin_or_channel or "", chat_id)




def plain_text(p: dict, *, numbered: bool) -> str:
    c = _card_obj(p)
    if numbered:
        return render_text.numbered_text(c)
    labels = " · ".join(b.label for b in c.actions)
    return "\n\n".join(x for x in (c.text, t(f"Options: {labels}", f"الخيارات: {labels}",
                                               c.lang) if labels else "") if x)


async def present(origin: Origin, p: dict, prefix: str = "", *, thread_ts: str = "") -> str:
    """Show a card in origin's chat. A chat add-on with real buttons
    (ChannelAdapter.present_card) posts it → ''. Otherwise (web, CLI, no
    add-on, add-on failed): numbered text (and the numbered map) → returned
    for the caller to send."""
    if "ini_" in (prefix or ""):
        prefix = __import__("initiatives.guide", fromlist=["_"]).scrub_ids(prefix, tenant_id=origin.tenant_id)
    p = await __import__("chat.card_guard", fromlist=["_"]).owner_safe(origin, p)   # card-owner-guards
    adapter = _channels.adapter_for(origin.channel)
    if adapter is None or not _channels.registry.has_hook(origin.channel, "present_card") or not origin.chat_id             or is_shared_chat(origin):
        # never post a personal card into a shared chat: text only
        return _text_fallback(origin, p, prefix)
    try:
        d = await adapter.present_card(origin=origin.as_dict(), card=_card_obj(p), action_id=p["action_id"],
                                       prefix=prefix, thread_ts=thread_ts, select=p.get("select"))
    except Exception as e:  # noqa: BLE001 — the text fallback below
        log.warning("chat_ui_card_post_error", channel=origin.channel, kind=p.get("kind"), error=str(e)[:200])
        d = None
    if d:
        repo.add_delivery(p["action_id"], {**d, "channel": d.get("channel") or origin.channel, "ui": True})
        return ""
    return _text_fallback(origin, p, prefix)






def _text_fallback(origin: Origin, p: dict, prefix: str) -> str:
    """No buttons could be shown: the card as text that says how to reply —
    a card's own fallback (the repo picker's numbered list) or the numbered
    options (+ the numbered map, so "2" works) where typed numbers are on."""
    if p.get("fallback"):
        return "\n\n".join(x for x in (prefix, p["fallback"]) if x)
    numbered = cards.wa_buttons_enabled(origin.tenant_id) and bool(p.get("options"))
    if numbered:
        try:
            from chat import typed  # noqa: PLC0415
            repo.ctx_set_numbered(origin.tenant_id, origin.user_id,
                                  typed.card_map(p["action_id"], _card_obj(p), origin.channel))
            repo.add_delivery(p["action_id"], {"channel": origin.channel, "numbered": True,
                                               "target": origin.phone, "ui": True})
        except Exception as e:
            log.warning("chat_ui_numbered_map_failed", error=str(e)[:200])
            numbered = False
    return "\n\n".join(x for x in (prefix, plain_text(p, numbered=numbered)) if x)




# ── texts: project status, my work ───────────────────────────────────────

def status_label(status: str, lang: str, archived: bool = False) -> str:
    out = (_STATUS_AR if (lang or "en").startswith("ar") else _STATUS_EN).get(
        status or "", status or "—")
    if archived:   # alembic 101: archived is orthogonal to the status
        out += " · " + t("archived 📦", "مؤرشف 📦", lang)
    return out


def gate_label(kind: str, lang: str) -> str:
    return (_GATE_AR if (lang or "en").startswith("ar") else _GATE_EN).get(kind or "", kind or "")


def _open_cards(tenant_id: str, user_id: str) -> list:
    try:
        return [a for a in repo.open_for_user(tenant_id, user_id)
                if a.get("kind") in cards.A_KINDS or a.get("kind") == "consult"]
    except Exception as e:
        log.debug("chat_ui_open_cards_failed", error=str(e)[:160])
        return []


def _projects(tenant_id: str, user_id: str) -> list:
    from initiatives import store  # noqa: PLC0415
    rows = store.list_for_tenant(tenant_id, limit=50)
    return sorted(rows, key=lambda p: ((p.get("status") or "") in _DONE,
                                       p.get("created_by") != user_id))


def _ctx(origin: Origin):
    from commands.context import CommandContext  # noqa: PLC0415
    return CommandContext(tenant_id=origin.tenant_id, user_id=origin.user_id,
                          channel=origin.channel or "web",
                          channel_user_id=origin.phone or origin.user_id,
                          channel_chat_id=origin.chat_id or origin.phone or origin.user_id,
                          message_id="", meta={"verified_tenant_id": origin.tenant_id,
                                               "via": "chat_ui"})


async def project_status_text(origin: Origin, user: dict, ini: dict) -> str:
    """Read-only status of one project (never mutates state)."""
    lang = origin.lang
    lines: list = []
    try:
        from commands.handlers import project_exec  # noqa: PLC0415
        from initiatives import plan_store  # noqa: PLC0415
        if plan_store.tree(origin.tenant_id, ini["id"]):
            res = await project_exec.status_cmd(_ctx(origin), user, ini["id"], lang)
            lines.append(res.text)
    except Exception as e:
        log.debug("chat_ui_status_tree_failed", error=str(e)[:200])
    if not lines:
        lines.append(f"📁 {ini.get('name')} — {status_label(ini.get('status') or '', lang)}")
        if (ini.get("status") or "") in ("draft", "kickoff"):
            try:
                from initiatives import store  # noqa: PLC0415
                pc = store.pending_charter(origin.tenant_id, ini["id"])
            except Exception as e:
                log.debug("chat_ui_pending_charter_failed", error=str(e)[:160])
                pc = None
            if not pc:
                lines.append(t(f"💬 The kickoff is still open — say \"continue the {ini.get('name')} "
                               "kickoff\" to pick it up.",
                               f"💬 نقاش البداية لسا مفتوح — قول «كمّل نقاش مشروع {ini.get('name')}» "
                               "لنكمّل.", lang))
    try:
        from initiatives import greenfield  # noqa: PLC0415 — Phase 5
        if greenfield.waiting(ini):
            slug = greenfield.wait_state(ini).get("slug") or ""
            # no typed command, no id (2026-10-27) — the repo card has the steps
            lines.append(t(f"📦 Waiting for the project's repo on GitHub (suggested name: {slug}).",
                           f"📦 ناطرين ريبو المشروع على GitHub (الاسم المقترح: {slug}).", lang))
    except Exception as e:
        log.debug("chat_ui_greenfield_status_failed", error=str(e)[:160])
    mine = [a for a in _open_cards(origin.tenant_id, origin.user_id)
            if a.get("initiative_id") == ini["id"]]
    for a in mine[:3]:
        lines.append(t(f"⏳ Waiting for you: {gate_label(a.get('kind'), lang)} — tap the card's "
                       "buttons.",
                       f"⏳ ناطرك: {gate_label(a.get('kind'), lang)} — اكبس على أزرار البطاقة.",
                       lang))
    return "\n".join(x for x in lines if x)


def my_work_text(origin: Origin, *, spec_text: str = "") -> str:
    """Combined /status: my specs (as before) + my projects + what's waiting
    for me. Callers only add the project parts where Projects is visible."""
    lang = origin.lang
    parts = [spec_text] if spec_text else []
    try:
        projects = [p for p in _projects(origin.tenant_id, origin.user_id)
                    if (p.get("status") or "") not in _DONE][:6]
    except Exception as e:
        log.debug("chat_ui_projects_failed", error=str(e)[:200])
        projects = []
    waiting = _open_cards(origin.tenant_id, origin.user_id)
    by_ini: dict = {}
    for a in waiting:
        by_ini.setdefault(a.get("initiative_id") or "", []).append(a)
    if projects:
        rows = [t("📁 *Your projects*", "📁 *مشاريعك*", lang)]
        for p in projects:
            w = by_ini.get(p["id"]) or []
            tail = (" · ⏳ " + t(f"{gate_label(w[0].get('kind'), lang)} waiting for you",
                                 f"{gate_label(w[0].get('kind'), lang)} ناطرك", lang)) if w else ""
            rows.append(f"• {p.get('name')} — {status_label(p.get('status') or '', lang)}{tail}")
        parts.append("\n".join(rows))
    if waiting:
        names = {p["id"]: p.get("name") for p in projects}
        rows = [t(f"⏳ *Waiting for you* ({len(waiting)})", f"⏳ *ناطرك* ({len(waiting)})", lang)]
        for a in waiting[:6]:
            nm = names.get(a.get("initiative_id") or "") or ""
            rows.append(f"• {gate_label(a.get('kind'), lang)}" + (f" — {nm}" if nm else ""))
        rows.append(t("Tap the buttons on the card, or reply approve / change (WhatsApp: the "
                      "card's number).", "اكبس على أزرار البطاقة، أو ردّ approve / change "
                      "(واتساب: رقم الخيار).", lang))
        parts.append("\n".join(rows))
    elif projects or not spec_text:
        parts.append(t("Nothing is waiting for your decision. 🎉", "ما في شي ناطر قرارك. 🎉",
                       lang))
    return "\n\n".join(x for x in parts if x)


# ── cards ────────────────────────────────────────────────────────────────

def menu_card(origin: Origin, *, head: str = "", not_found: bool = False) -> dict:
    lang = origin.lang
    if not_found:
        body = head or t("I couldn't find that project.", "ما لقيت هالمشروع.", lang)
        btns = [Button("new", "🆕 Start it as a new project", "primary", True),
                Button("list", "📂 My projects")]
    else:
        body = head or t("📁 Projects — what would you like to do? (Or just tell me in your own "
                         "words.)", "📁 المشاريع — شو بدك تعمل؟ (أو احكيلي بكلامك.)", lang)
        btns = [Button("new", "🆕 New project", "primary", True), Button("list", "📂 My projects"),
                Button("status", "📊 Status")]
    return make(origin, "menu", body, btns)


def projects_card(origin: Origin) -> dict:
    lang = origin.lang
    rows = _projects(origin.tenant_id, origin.user_id)
    waiting = _open_cards(origin.tenant_id, origin.user_id)
    wait_by = {a.get("initiative_id"): a for a in waiting}
    if not rows:
        return make(origin, "projects_list", t(
            "No projects yet. Start one — tell me what it is, or tap below.",
            "ما في مشاريع لسا. ابدأ واحد — احكيلي شو هو، أو اكبس تحت.", lang),
            [Button("new", "🆕 New project", "primary", True)], {"ids": []})
    lines = [t("📂 *Your projects*", "📂 *مشاريعك*", lang)]
    for p in rows[:12]:
        w = wait_by.get(p["id"])
        tail = (" · ⏳ " + t(f"{gate_label(w.get('kind'), lang)} waiting for you",
                             f"{gate_label(w.get('kind'), lang)} ناطرك", lang)) if w else ""
        lines.append(f"• {p.get('name')} — {status_label(p.get('status') or '', lang)}{tail}")
    live = [p for p in rows if (p.get("status") or "") not in _DONE] or rows
    shown = live[:MAX_PROJECT_BUTTONS]
    btns = [Button(f"p{i}", "📁 " + _clip(p.get("name") or p["id"], 24))
            for i, p in enumerate(shown, start=1)]
    btns.append(Button("new", "🆕 New project", "", True))
    lines.append(t("Tap a project for its status.", "اكبس على مشروع لتشوف وضعه.", lang))
    return make(origin, "projects_list", "\n".join(lines), btns,
                {"ids": [p["id"] for p in shown]})


def disambig_card(origin: Origin, candidates: list, op: str, rest: str = "",
                  verb: str = "") -> dict:
    lang = origin.lang
    shown = candidates[:3]
    names = [p.get("name") or "" for p in shown]
    btns = [Button(f"p{i}", "📁 " + _pick_label(p, lang, names.count(p.get("name") or "") > 1))
            for i, p in enumerate(shown, start=1)]
    btns.append(Button("other", "📂 Other…"))
    body = t("Which project do you mean?", "أيّا مشروع بتقصد؟", lang)
    if len(set(names)) < len(names):   # same names: tell them apart (status · date)
        body += "\n" + "\n".join(f"{i}. {_pick_label(p, lang, True, 60)}"
                                 for i, p in enumerate(shown, start=1))
    return make(origin, "disambig", body, btns,
                {"ids": [p["id"] for p in shown], "op": op, "rest": rest[:2000], "verb": verb})


def _pick_label(p: dict, lang: str, detail: bool, n: int = 24) -> str:
    """A project button label; identical names get status + start date so
    the buttons never look the same (2026-10-26)."""
    name = p.get("name") or ""
    if not detail:
        return _clip(name or t("Untitled", "بلا اسم", lang), n)
    from initiatives import guide  # noqa: PLC0415
    tail = " · ".join(x for x in (status_label(p.get("status") or "", lang),
                                  guide.date_label(p, lang)) if x)
    return _clip(f"{_clip(name, max(10, n - len(tail) - 3))} · {tail}", n + 30)


def _kind_line(kind: str, lang: str) -> str:
    if kind == "new":
        return t("a new build", "بناء جديد", lang)
    if kind == "continuation":
        return t("continues the code that's already in the repo",
                 "بيكمّل على الكود الموجود بالريبو", lang)
    return t("I'll check the repo", "رح أتأكد من الريبو", lang)


def confirm_card(origin: Origin, slots: dict, text: str = "") -> dict:
    lang = origin.lang
    repos = slots.get("repos")
    repo_line = ", ".join(slots.get("repo_names") or repos or []) if repos else (
        t("none (a new build)", "ما في (بناء جديد)", lang) if repos == [] else
        t("I'll ask you", "رح إسألك", lang))
    body = "\n".join([
        t("📁 *New project* — here's what I understood:", "📁 *مشروع جديد* — هيك فهمت:", lang),
        t(f"• Name: {slots.get('name') or '—'}", f"• الاسم: {slots.get('name') or '—'}", lang),
        t(f"• Goal: {slots.get('goal') or '—'}", f"• الهدف: {slots.get('goal') or '—'}", lang),
        t(f"• Repo: {repo_line}", f"• الريبو: {repo_line}", lang),
        t(f"• Kind: {_kind_line(slots.get('kind') or '', lang)}",
          f"• النوع: {_kind_line(slots.get('kind') or '', lang)}", lang),
        t("Start the kickoff?", "نبلّش نقاش البداية؟", lang)])
    other = "🧱 New build" if slots.get("kind") != "new" else "🔁 Existing code"
    btns = [Button("start", "✅ Start", "primary"), Button("edit", "✏️ Change", "", True),
            Button("kind", other), Button("task", "🛠 It's a task")]
    return make(origin, "intent_confirm", body, btns, {"slots": slots, "text": text[:4000]})


def ask_card(origin: Origin, intent: str, slots: dict, text: str) -> dict:
    lang = origin.lang
    if intent == "project_new":
        body = t("Start a project, or is this a task?", "نبلّش مشروع، ولا هي مهمة؟", lang)
        btns = [Button("project", "📁 Start a project", "primary"),
                Button("task", "🛠 It's a task")]
    else:
        body = t("Do you mean one of your projects, or is this a task?",
                 "بتقصد واحد من مشاريعك، ولا هي مهمة؟", lang)
        btns = [Button("status", "📊 Project status", "primary"), Button("task", "🛠 It's a task")]
    return make(origin, "intent_ask", body, btns,
                {"intent": intent, "slots": slots, "text": text[:4000]})


# ── repo picker (v2: several repos per project) ──────────────────────────

_STOP = {"the", "and", "for", "with", "into", "from", "that", "this", "our", "your", "app",
         "apps", "project", "projects", "new", "repo", "repos", "build", "make", "add", "page",
         "feature", "features", "system", "service", "work", "update", "improve", "fix", "all"}
_ALL_WORDS = {"all", "all repos", "all of them", "all repositories", "everything", "الكل",
              "كلهم", "كلها", "كل الريبوهات", "كل الريبو"}
_NONE_WORDS = {"none", "no repo", "no repo yet", "no repos", "without repo", "ما في",
               "ما في ريبو", "بدون ريبو", "بلا ريبو", "لا ريبو"}
_OK_WORDS = {"ok", "okay", "yes", "use selected", "use them", "these", "تمام", "اوكي", "ماشي",
             "نعم", "اي"}
REPO_DIGITS_MAX_AGE_H = 6     # a bare "7,8" / "ok" only answers a fresh numbered card
REPO_NAMES_MAX_AGE_H = 48     # typed names answer an open card (any version) this long


def _n(s: str) -> str:
    return re.sub(r"[\W_]+", "", (s or "").lower())


def _words(text: str) -> set:
    out: set = set()
    for w in re.findall(r"[^\W_]+", (text or "").lower()):
        if len(w) < 3 or w in _STOP:
            continue
        out.add(w)
        if len(w) > 4 and w.endswith("s"):
            out.add(w[:-1])
    return out


def related_why(repos: list, name: str, goal: str = "") -> dict:
    """{0-based repo index: [the words of the project's name / goal it
    matched]} — WHY a repo is pre-selected (shown on the card, 2026-10-26). A
    word that matches more than half of the repos (the company name:
    'Acme …') says nothing and is ignored."""
    keys = [" ".join([_n(r.get("name") or "")] + [_n(g.split("/")[-1])
                                                  for g in r.get("github") or []])
            for r in repos]
    lim = max(1, len(repos) // 2)
    out: dict = {}
    for w in sorted(_words(f"{name} {goal}"), key=lambda x: (-len(x), x)):
        hit = [i for i, k in enumerate(keys) if w in k]
        if hit and (len(hit) <= lim or len(repos) <= 2):
            for i in hit:
                ws = out.setdefault(i, [])
                # "funnels" and "funnel" are one reason
                if not any(w in x or x in w for x in ws):
                    ws.append(w)
    return out


def related_repos(repos: list, name: str, goal: str = "") -> list:
    """0-based indices of the repos that look related to the project's name +
    goal (related_why)."""
    return sorted(related_why(repos, name, goal))


def _why_text(words: list, lang: str) -> str:
    return t("matches " + ", ".join(f"“{w}”" for w in words[:3]),
             "فيه " + "، ".join(f"«{w}»" for w in words[:3]), lang)


def repo_card(origin: Origin, slots: dict, *, head: str = "") -> Optional[dict]:
    from initiatives import store  # noqa: PLC0415
    lang = origin.lang
    repos = store.tenant_repos(origin.tenant_id)[:MAX_REPO_SELECT]
    if not repos:
        return None
    why = related_why(repos, slots.get("name") or "", slots.get("goal") or "")
    pre = sorted(why)
    ids = [r["project_id"] for r in repos]
    multi = _channels.registry.capability(origin.channel, "multi_select") and not is_shared_chat(origin)
    # numbered: digits ("7,8") answer the card on every channel — on Slack too,
    # where the text fallback (post failed) is the numbered list (2026-10-26)
    data = {"slots": slots, "v": REPO_PICK_V, "all_ids": ids,
            "names": [r["name"] for r in repos], "pre": [ids[i] for i in pre],
            "numbered": True}
    name = slots.get("name") or ""
    head_lines = [head] if head else []
    head_lines.append(t(f"📦 Which repos is \"{name}\" for? A project can use several.",
                        f"📦 لأيّا ريبوهات مشروع «{name}»؟ المشروع ممكن يستعمل أكتر من ريبو.",
                        lang))
    pre_names = ", ".join(f"{repos[i]['name']} ({_why_text(why[i], lang)})" for i in pre)
    numbered = list(head_lines)
    numbered += [f"*{i}* 📦 {r['name']}" + (f" ✓ — {_why_text(why[i - 1], lang)}"
                                           if i - 1 in why else "")
                 for i, r in enumerate(repos, start=1)]
    if pre:
        numbered.append(t("✓ = pre-selected because the project's name or goal mentions it — "
                          "reply *ok* to use those.",
                          "✓ = اخترته مبدئياً لأنه اسم المشروع أو هدفه بيذكره — ردّ بـ *ok* "
                          "لتستعملهن.", lang))
    numbered.append(t("Reply with the numbers (e.g. 7,8) or the names, comma-separated · *all* "
                      "= 🔎 all repos, Squad finds what's related · *none* = 🆕 No repo yet.",
                      "ردّ بالأرقام (مثلاً 7,8) أو الأسماء مفصولة بفواصل · *all* = 🔎 كل "
                      "الريبوهات وSquad بيلاقي اللي إله علاقة · *none* = 🆕 ما في ريبو لسّا.", lang))
    if multi:
        lines = list(head_lines)
        if pre:
            lines.append(t(f"I pre-selected what looks related: {pre_names}.",
                           f"اخترت مبدئياً اللي شكله إله علاقة: {pre_names}.", lang))
        lines.append(t("Adjust the list, then press ✅ Use selected — or 🔎 All repos and Squad "
                       "finds what's related, or 🆕 No repo yet. You can also just type the "
                       "names, comma-separated.",
                       "عدّل القائمة واضغط ✅ استعمل المختار — أو 🔎 كل الريبوهات وSquad بيلاقي "
                       "اللي إله علاقة، أو 🆕 ما في ريبو لسّا. فيك كمان تكتب الأسماء مفصولة "
                       "بفواصل.", lang))
        btns = [Button("use", "✅ Use selected", "primary"),
                Button("all", "🔎 All repos — let Squad find what's related"),
                Button("none", "🆕 No repo yet"), Button("other", "✏️ Type names", "", True)]
    else:
        lines, btns = numbered, []
        if _channels.registry.capability(origin.channel, "inline_buttons"):   # real buttons under the list
            if pre:
                btns.append(Button("use", f"✅ Use the {len(pre)} suggested", "primary", row=1))
            btns += [Button("all", "🔎 All repos", "", row=2),
                     Button("none", "🆕 No repo yet", "", row=2),
                     Button("other", "✏️ Type names", "", True, row=3)]
    p = make(origin, "repo_pick", "\n".join(lines), btns, data)
    if multi:
        p["select"] = {"placeholder": t("Choose repos", "اختار الريبوهات", lang),
                       "label": t("📦 *Repos*", "📦 *الريبوهات*", lang),
                       "options": [{"value": f"r{i}", "label": _clip(r["name"], 75)}
                                   for i, r in enumerate(repos, start=1)],
                       "initial": [f"r{i + 1}" for i in pre]}
        # never only "Options: ✅ Use selected · …" — the numbered list + how to reply
        p["fallback"] = "\n".join(numbered)
    return p


def _split_refs(text: str) -> list:
    s = re.sub(r"^\s*(?:repos?|use|ريبو|الريبو)\s*[:：-]?\s*", "", text or "", flags=re.I)
    parts = [x.strip(" .!*\"'\x60") for x in
             re.split(r"\s*(?:,|،|;|\n|\+|&|\band\b|\s+و\s+)\s*", s, flags=re.I)]
    parts = [x for x in parts if x]
    if len(parts) == 1 and re.fullmatch(r"\d{1,3}(?:\s+\d{1,3})+", parts[0]):
        parts = parts[0].split()
    return parts


def _match_one(tok: str, repos: list, strict: bool) -> list:
    """Repos a typed token means (several = ambiguous, none = unknown)."""
    import difflib  # noqa: PLC0415
    k = _n(tok)
    if not k:
        return []
    keys = [[_n(r.get("name") or "")] + [_n(g) for g in r.get("github") or []]
            + [_n(g.split("/")[-1]) for g in r.get("github") or []] for r in repos]
    exact = [r for r, ks in zip(repos, keys) if k in ks or k == _n(r.get("project_id") or "")]
    if exact:
        return exact[:1]
    if not strict and len(k) >= 3:
        part = [r for r, ks in zip(repos, keys) if any(k in x for x in ks if x)]
        if part:
            return part
    names = [_n(r.get("name") or "") for r in repos]
    close = difflib.get_close_matches(k, names, n=2, cutoff=0.85 if strict else 0.7)
    return [repos[names.index(c)] for c in close]


def parse_repo_reply(text: str, repos: list, *, digits: bool, strict: bool) -> Optional[dict]:
    """A typed answer to a repo card → {'mode': 'all'|'none'|'ok'|'ids', 'ids',
    'bad', 'ambiguous', 'digits'}; None when it is not a repo answer at all."""
    s = (text or "").strip()
    low = re.sub(r"\s+", " ", s.lower().strip(" .!*،,؟?"))
    if not low:
        return None
    if low in _ALL_WORDS:
        return {"mode": "all", "ids": [], "bad": [], "ambiguous": {}, "digits": False}
    if low in _NONE_WORDS:
        return {"mode": "none", "ids": [], "bad": [], "ambiguous": {}, "digits": False}
    if low in _OK_WORDS:
        return {"mode": "ok", "ids": [], "bad": [], "ambiguous": {}, "digits": True}
    ids: list = []
    bad: list = []
    amb: dict = {}
    used_digits = False
    for tok in _split_refs(s):
        if tok.isdigit():
            used_digits = True
            if digits and 1 <= int(tok) <= len(repos):
                rid = repos[int(tok) - 1]["project_id"]
                if rid not in ids:
                    ids.append(rid)
            else:
                bad.append(tok)
            continue
        m = _match_one(tok, repos, strict)
        if len(m) == 1:
            if m[0]["project_id"] not in ids:
                ids.append(m[0]["project_id"])
        elif m:
            amb[tok] = [r["name"] for r in m[:6]]
        else:
            bad.append(tok)
    if not ids and not bad and not amb:
        return None
    return {"mode": "ids", "ids": ids, "bad": bad, "ambiguous": amb, "digits": used_digits}


def _card_repos(tenant_id: str, data: dict) -> list:
    """The repos in the order the card showed them (v2: stored; v1: today's)."""
    from initiatives import store  # noqa: PLC0415
    fresh = store.tenant_repos(tenant_id)
    if data.get("v") != REPO_PICK_V:
        return fresh
    by_id = {r["project_id"]: r for r in fresh}
    return [by_id.get(i) or {"project_id": i, "name": n, "github": []}
            for i, n in zip(data.get("all_ids") or [], data.get("names") or [])]


def _selected_ids(data: dict, selected: Optional[list]) -> list:
    """Slack multi-select values ('r7') → repo ids; None (no state sent) →
    the pre-selection the user saw."""
    if selected is None:
        return list(data.get("pre") or [])
    all_ids = data.get("all_ids") or []
    out: list = []
    for v in selected:
        v = str(v or "")
        if v.startswith("r") and v[1:].isdigit() and 1 <= int(v[1:]) <= len(all_ids):
            rid = all_ids[int(v[1:]) - 1]
            if rid not in out:
                out.append(rid)
    return out


def _repo_choice_slots(tenant_id: str, data: dict, mode: str, ids: list) -> dict:
    from initiatives import store  # noqa: PLC0415
    slots = dict(data.get("slots") or {})
    if mode == "none":
        slots.update(repos=[], repo_ids=[], repo_names=[], kind=slots.get("kind") or "new")
    elif mode == "all":
        every = [r["project_id"] for r in store.tenant_repos(tenant_id)][:MAX_REPO_SELECT]
        slots.update(repos=every, repo_ids=None, repo_names=None, all_repos=True,
                     kind=slots.get("kind") or "continuation")
    else:
        slots.update(repos=list(ids), repo_ids=None, repo_names=None)
    return slots


def _repo_reply_problem(ch: dict, lang: str) -> str:
    parts = []
    if ch["bad"]:
        parts.append(t(f"I couldn't match: {', '.join(ch['bad'][:5])}.",
                       f"ما قدرت لاقي: {', '.join(ch['bad'][:5])}.", lang))
    for tok, names in list(ch["ambiguous"].items())[:3]:
        parts.append(t(f"\"{tok}\" could be: {', '.join(names)}.",
                       f"«{tok}» ممكن يكون: {', '.join(names)}.", lang))
    parts.append(t("Send the repo names again, comma-separated — or *all*, or *none*. Type cancel "
                   "to stop.",
                   "ابعت أسماء الريبوهات مرة تانية مفصولة بفواصل — أو *all*، أو *none*. اكتب "
                   "cancel لتلغي.", lang))
    return " ".join(parts)


async def _apply_repo_choice(here: Origin, user: dict, a: dict, data: dict, ch: dict,
                             channel: str, label: str) -> str:
    """Claim the card, close its copies, continue the new-project flow."""
    if not repo.claim(a["id"], user_id=user["id"], option=ch["mode"], channel=channel):
        return t("This menu was already used — type /project for a fresh one.",
                 "هالقائمة انستعملت — اكتب /project لقائمة جديدة.", here.lang)
    await _close_copy(here.tenant_id, a, label, user.get("name") or "")
    ids = list(data.get("pre") or []) if ch["mode"] == "ok" else ch["ids"]
    mode = "ids" if ch["mode"] == "ok" else ch["mode"]
    log.info("chat_ui_repo_choice", tenant_id=here.tenant_id, action_id=a["id"], mode=mode,
             n=len(ids), channel=channel)
    return await proceed_new(here, user, _repo_choice_slots(here.tenant_id, data, mode, ids))


async def maybe_repo_reply(tenant_id: str, user: dict, text: str, phone: str, channel: str,
                           chat_id: str) -> Optional[str]:
    """A plain message that answers the user's newest open repo card without a
    click: repo names (comma-separated; strict match), 'all', 'none' — and on a
    fresh numbered card '7,8' / 'ok'. Anything else → None (not ours)."""
    s = (text or "").strip()
    if not s or s.startswith("/") or len(s) > 400:
        return None
    acts = [a for a in repo.open_for_user(tenant_id, user["id"]) if a.get("kind") == "repo_pick"]
    if not acts:
        return None
    a = acts[0]
    age_h = 0.0
    if a.get("created_at"):
        try:
            ts = a["created_at"]
            ts = ts if isinstance(ts, datetime) else datetime.fromisoformat(str(ts))
            ts = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
            age_h = (datetime.now(timezone.utc) - ts).total_seconds() / 3600
        except (TypeError, ValueError) as e:
            log.debug("chat_ui_repo_card_age_failed", error=str(e)[:120])
    if age_h > REPO_NAMES_MAX_AGE_H:
        return None
    subj = a.get("subject_json") or {}
    data = subj.get("ui") or {}
    fresh = data.get("v") == REPO_PICK_V and age_h <= REPO_DIGITS_MAX_AGE_H
    ch = parse_repo_reply(s, _card_repos(tenant_id, data),
                          digits=fresh and bool(data.get("numbered")), strict=True)
    if not ch or ch["bad"] or ch["ambiguous"]:
        return None
    if ch["mode"] == "ok" and not (fresh and data.get("pre")):
        return None
    if ch["digits"]:
        from chat import typed  # noqa: PLC0415
        if repo.spec_waiting_for(tenant_id, phone) or typed._session_busy(tenant_id, phone):
            return None
    from initiatives import flag  # noqa: PLC0415
    from initiatives import store as istore  # noqa: PLC0415
    full = istore.get_user(user["id"], tenant_id)
    if not full or not flag.user_live(tenant_id, user["id"]):
        return None
    lang = subj.get("lang") or "en"
    here = Origin(tenant_id, user["id"], channel, _channels.registry.session_key(channel, user["id"], phone),
                  chat_id, lang)
    label = {"all": "🔎 All repos", "none": "🆕 No repo yet"}.get(ch["mode"], "📦 " + s[:60])
    return await _apply_repo_choice(here, full, a, data, ch, channel, label)


def kind_card(origin: Origin, slots: dict) -> dict:
    lang = origin.lang
    body = t(f"Does \"{slots.get('name')}\" continue code that already exists in the repo, or is "
             "it a brand-new build?",
             f"مشروع «{slots.get('name')}» بيكمّل على كود موجود بالريبو، ولا بناء جديد كلياً؟", lang)
    return make(origin, "kind_pick", body, [Button("cont", "🔁 Existing code", "primary"),
                                            Button("new", "🧱 New build")], {"slots": slots})


# ── new project flow ─────────────────────────────────────────────────────

def _repo_size(full: str) -> Optional[int]:
    """GitHub repo size in KB (0 = empty repo); None = unknown. Sync."""
    import httpx  # noqa: PLC0415

    from identity.github_token import get_github_token_for_repo  # noqa: PLC0415
    tok = get_github_token_for_repo(full)
    if not tok:
        return None
    r = httpx.get(f"https://api.github.com/repos/{full}", timeout=6,
                  headers={"Authorization": f"Bearer {tok}",
                           "Accept": "application/vnd.github+json"})
    if r.status_code != 200:
        return None
    return int((r.json() or {}).get("size") or 0)


TINY_REPO_KB = 8


async def _trivial_only(full: str) -> bool:
    """A tiny repo whose root is only README / LICENSE / .gitignore (Phase 5)."""
    try:
        from initiatives import greenfield  # noqa: PLC0415
        f = await greenfield.repo_facts(full)
        return bool(f.get("known") and f.get("exists") and f.get("empty"))
    except Exception as e:
        log.debug("chat_ui_trivial_check_failed", error=str(e)[:160])
        return False


async def detect_kind(repos: list) -> str:
    """'new' when every repo is empty, 'continuation' when any has code,
    '' when unknown (→ ask). repos = store.resolve_repo_refs rows."""
    if not repos:
        return "new"
    sizes = []
    for r in repos:
        for full in (r.get("github") or [])[:3]:
            try:
                sizes.append(await asyncio.wait_for(asyncio.to_thread(_repo_size, full), 8))
            except Exception as e:
                log.info("chat_ui_repo_size_failed", error=str(e)[:160])
                sizes.append(None)
            if sizes[-1] and sizes[-1] <= TINY_REPO_KB and await _trivial_only(full):
                sizes[-1] = 0           # Phase 5: README / LICENSE only = an empty repo
            if sizes[-1]:
                return "continuation"   # one repo with code is enough
    if any(s for s in sizes if s):
        return "continuation"
    if sizes and all(s == 0 for s in sizes):
        return "new"
    return ""


def _resolve_repos(tenant_id: str, refs: list) -> tuple:
    """(rows, error_text)."""
    from initiatives import store  # noqa: PLC0415
    try:
        return store.resolve_repo_refs(tenant_id, refs), ""
    except store.StoreError as e:
        log.info("chat_ui_repo_refs_rejected", tenant_id=tenant_id, error=str(e)[:160])
        return [], str(e)


async def _resolved_slots(origin: Origin, slots: dict) -> tuple:
    """Fill repo_ids / repo_names and kind when the repos are known.
    Returns (slots, error_text)."""
    s = dict(slots)
    if s.get("repos") and not s.get("repo_ids"):
        rows, err = _resolve_repos(origin.tenant_id, s["repos"])
        if err:
            return s, err
        s["repo_ids"] = [r["project_id"] for r in rows]
        s["repo_names"] = [r["name"] for r in rows]
        if not s.get("kind"):
            s["kind"] = await detect_kind(rows)
    return s, ""


async def confirm_new(origin: Origin, slots: dict, text: str) -> str:
    """NL 'I want a new project …' → the confirm card (what I understood)."""
    slots = _clean_slots(slots)
    s, err = await _resolved_slots(origin, slots)
    prefix = ""
    if err:
        prefix = t(f"⚠️ I couldn't match \"{', '.join(slots.get('repos') or [])}\" to your "
                   "repos — I'll ask you which one.",
                   f"⚠️ ما قدرت لاقي «{', '.join(slots.get('repos') or [])}» بين ريبوهاتك — "
                   "رح إسألك أيّا واحد.", origin.lang)
        s["repos"], s["repo_ids"], s["repo_names"] = None, None, None
    return await present(origin, confirm_card(origin, s, text), prefix=prefix)


def _clean_slots(slots: dict) -> dict:
    """Every creation path ends here or in proceed_new: a name that still carries
    the request / WHERE words / several lines (owner 2026-10-26: «في اكاديميات
    Acme Funnels يقدر») is re-parsed — never stored as is."""
    s = dict(slots or {})
    if (s.get("name") or "").strip():
        from chat import intents  # noqa: PLC0415
        s["name"] = intents.clean_name(s["name"])
    return s


def _sanitize_name(name: str) -> str:
    return re.sub(r"\s*(?::|—|–| - )\s*", " ", name or "").strip()[:120]


async def proceed_new(origin: Origin, user: dict, slots: dict) -> str:
    """Repos → kind → create + kickoff, asking with buttons where unclear."""
    lang = origin.lang
    s = _clean_slots(slots)
    if (s.get("name") or "").strip():
        from chat import guide_cards  # noqa: PLC0415 — same / similar name exists?
        clash = await guide_cards.check_clash(origin, user, s)
        if clash is not None:
            return clash
    if not (s.get("name") or "").strip():
        return t("What should the project be called? Tell me its name and goal in one message, "
                 "e.g. \"Notes export: export notes to CSV\".",
                 "شو اسم المشروع؟ ابعتلي الاسم والهدف برسالة وحدة، مثلاً «تصدير الملاحظات: "
                 "تصدير الملاحظات لـ CSV».", lang)
    if s.get("repos") is None and not s.get("repo_ids"):
        card = repo_card(origin, s)
        if card:
            return await present(origin, card)
        s["repos"], s["repo_ids"], s["repo_names"] = [], [], []
    s, err = await _resolved_slots(origin, s)
    if err:
        card = repo_card(origin, {**s, "repos": None, "repo_ids": None}, head=t(
            f"⚠️ {err}.", f"⚠️ {err}.", lang))
        return await present(origin, card) if card else "⚠️ " + err
    if not s.get("kind"):
        s["kind"] = "new" if not s.get("repo_ids") else await detect_kind(
            _resolve_repos(origin.tenant_id, s["repo_ids"])[0])
    if not s.get("kind"):
        return await present(origin, kind_card(origin, s))
    return await create_project(origin, user, s)


async def create_project(origin: Origin, user: dict, s: dict) -> str:
    """The SAME path as '/project new' (store.create + kickoff)."""
    from commands.handlers import project as P  # noqa: PLC0415
    res = await P._create(_ctx(origin), user, {
        "kind": s["kind"], "name": _sanitize_name(s["name"]), "goal": s.get("goal") or "",
        "repos": list(s.get("repo_ids") or []),
        **({"restart_from": s["restart_from"]} if s.get("restart_from") else {})}, origin.lang)
    iid = (res.payload or {}).get("initiative_id") or ""
    m = re.match(r"ini_[A-Za-z0-9_\-]+", iid) or re.search(r"\bini_[A-Za-z0-9_\-]+",
                                                            res.text or "")
    if m:
        from chat import resolver  # noqa: PLC0415
        resolver.remember(origin.tenant_id, origin.user_id, m.group(0))
        log.info("chat_ui_project_created", tenant_id=origin.tenant_id, initiative_id=m.group(0),
                 kind=s["kind"], repos=len(s.get("repo_ids") or []), channel=origin.channel,
                 all_repos=bool(s.get("all_repos")))
        out = t(f"✅ Project \"{s['name']}\" created ({_kind_line(s['kind'], origin.lang)}). "
                "Starting the kickoff…",
                f"✅ أنشأنا مشروع «{s['name']}» ({_kind_line(s['kind'], origin.lang)}). عم نبلّش "
                "نقاش البداية…", origin.lang)
        n = len(s.get("repo_ids") or [])
        if s.get("all_repos"):
            out += "\n" + t(f"🔎 All {n} repos linked — the inventory sweeps them all and "
                            "finds what's related.",
                            f"🔎 ربطنا كل الريبوهات ({n}) — الجرد بيمرق عليهن كلهن وبيلاقي "
                            "اللي إله علاقة.", origin.lang)
        elif s.get("repo_names"):
            out += "\n" + t(f"📦 Repos: {', '.join(s['repo_names'])}",
                            f"📦 الريبوهات: {', '.join(s['repo_names'])}", origin.lang)
        elif s["kind"] == "new":
            out += "\n" + greenfield_hint(origin, m.group(0))
        return out
    return res.text or ""


def greenfield_hint(origin: Origin, iid: str) -> str:
    """Phase 5: a new build created without a repo — say when the repo comes."""
    try:
        from initiatives import greenfield  # noqa: PLC0415
        if not greenfield.live(origin.tenant_id, origin.user_id):
            return ""
    except Exception as e:
        log.debug("chat_ui_greenfield_flag_failed", error=str(e)[:160])
        return ""
    return t(f"📦 No repo yet — once we agree on the project sheet I'll walk you through "
             f"creating an empty one on GitHub (or now: /project repo {iid}).",
             f"📦 ما في ريبو لسا — لما نتفق على ورقة المشروع بمشيك خطوة خطوة لتنشئ واحد فاضي "
             f"على GitHub (أو هلّق: /project repo {iid}).", origin.lang)


async def repo_card_click(here: Origin, user: dict, data: dict, key: str) -> str:
    """🔄 I created it — check again (Phase 5)."""
    from initiatives import greenfield, store  # noqa: PLC0415
    lang = here.lang
    ini = store.get(here.tenant_id, data.get("iid") or "")
    if not ini:
        return t("That project isn't there any more.", "هالمشروع ما عاد موجود.", lang)
    if store.initiative_repos(here.tenant_id, ini["id"]):
        return t("✅ This project already has its repo.", "✅ هالمشروع إله ريبو.", lang)
    if not greenfield.may_connect(here.tenant_id, ini, user):
        return t("Only the project's decision-maker or a workspace admin can connect its repo.",
                 "بس صاحب قرار المشروع أو أدمن المساحة بيقدر يربط الريبو.", lang)
    chk = await greenfield.check(here.tenant_id, ini, by=user["id"], source="button")
    if chk["found"]:
        return greenfield.connected_text(ini, chk["result"], lang)
    return await greenfield.present_card(here, ini, prefix=greenfield.not_found_text(
        ini, chk, lang))


async def repo_card_text(here: Origin, user: dict, data: dict, text: str) -> str:
    """✏️ Use another repo: the typed 'owner/name' (or a GitHub URL)."""
    from initiatives import greenfield, store  # noqa: PLC0415
    lang = here.lang
    ini = store.get(here.tenant_id, data.get("iid") or "")
    if not ini:
        return t("That project isn't there any more.", "هالمشروع ما عاد موجود.", lang)
    if not greenfield.may_connect(here.tenant_id, ini, user):
        return t("Only the project's decision-maker or a workspace admin can connect its repo.",
                 "بس صاحب قرار المشروع أو أدمن المساحة بيقدر يربط الريبو.", lang)
    full = (text or "").strip().split()[0] if (text or "").strip() else ""
    if "/" not in full:
        return t("Send it as owner/name (e.g. MyOrg/my-app) — or tap 🔄 on the card.",
                 "ابعته بصيغة owner/name (مثلاً MyOrg/my-app) — أو اكبس 🔄 عالبطاقة.", lang)
    res = await greenfield.connect(here.tenant_id, ini, full, by=user["id"], source="typed")
    return greenfield.connected_text(ini, res, lang)


# ── running a project op on a resolved project ───────────────────────────

async def run_op(origin: Origin, user: dict, ini: dict, op: str, rest: str = "",
                 verb: str = "") -> str:
    from chat import resolver  # noqa: PLC0415
    resolver.remember(origin.tenant_id, origin.user_id, ini["id"])
    if op == "next":
        from chat import guide_cards  # noqa: PLC0415 — "what's next" on a picked project
        return await guide_cards.present_next(origin, user, ini)
    if op == "status":
        text = await project_status_text(origin, user, ini)
        from commands.handlers import project_control  # noqa: PLC0415
        return await project_control.offer(origin, user, ini, prefix=text)
    if op == "timeline":
        from initiatives import flag  # noqa: PLC0415
        if flag.timeline_live(origin.tenant_id, origin.user_id):
            from commands.handlers import project_timeline as PT  # noqa: PLC0415
            text, _tl = PT.timeline_text(origin.tenant_id, ini, user, origin.lang)
            return await present(origin, PT.timeline_card(origin, ini, user, text))
        op = "status"
    if op == "continue":
        if (ini.get("status") or "") in ("draft", "kickoff"):
            from commands.handlers import project as P  # noqa: PLC0415
            res = await P._resume(_ctx(origin), user, ini["id"], origin.lang)
            return res.text
        return await project_status_text(origin, user, ini)
    if op == "cmd" and verb:
        from commands.handlers import project as P  # noqa: PLC0415
        res = await P.cmd_project(_ctx(origin), f"{verb} {ini['id']} {rest}".strip())
        if (res.payload or {}).get("ui"):
            return await present(origin, res.payload["ui"])
        return res.text
    return await project_status_text(origin, user, ini)


# ── run the original message as a task (🛠 It's a task) ──────────────────

async def _run_task(origin: Origin, text: str) -> None:
    import shared  # noqa: PLC0415
    from chat import router  # noqa: PLC0415
    from main import _handle_v2_message  # noqa: PLC0415 — the same v2 pipeline
    tok = router.BYPASS.set(True)
    try:
        res = await _handle_v2_message(origin.phone, text, origin.channel, origin.chat_id,
                                       explicit_tenant_id=origin.tenant_id)
    finally:
        router.BYPASS.reset(tok)
    if res:
        await shared.wa_send(origin.phone, res, origin.channel, origin.chat_id)


def run_task(origin: Origin, text: str) -> None:
    from chat import actions  # noqa: PLC0415
    log.info("chat_ui_run_as_task", tenant_id=origin.tenant_id, user_id=origin.user_id,
             channel=origin.channel)
    actions._bg(_run_task(origin, text), "ui_run_task")


# ── clicks ───────────────────────────────────────────────────────────────

def _pending(origin: Origin, a: dict, key: str, channel: str, chat_id: str) -> None:
    exp = datetime.now(timezone.utc) + timedelta(minutes=cards.PENDING_TTL_MIN)
    repo.ctx_set_pending(origin.tenant_id, origin.user_id, {
        "ui": True, "action_id": a["id"], "key": key, "kind": a.get("kind"),
        "channel": channel, "chat": chat_id, "lang": origin.lang, "expires_at": exp.isoformat()})


def _prompt(key: str, kind: str, lang: str) -> str:
    if (kind in ("progress", "no_merge", "merge_batch") and key.startswith("rd")) or (kind == "project_control" and key == "rm_step"): return __import__("initiatives.owner_ask", fromlist=["_"]).prompt_for(kind, key, lang)  # noqa: E501
    if kind == "review_step" and key == "change":   # 2026-10-31 key-items card
        return t("✏️ Which group, and what should Squad do with it? Send it as your next message "
                 "— e.g. «2 don't touch», «3 use as is», «1 build on it». The other groups keep "
                 "Squad's recommendation. Type cancel to stop.",
                 "✏️ أيّا مجموعة، وشو بدك Squad يعمل فيها؟ ابعتها برسالتك الجاية — مثلاً «2 ما "
                 "نلمسه»، «3 نستعمله متل ما هو»، «1 نطوّره». باقي المجموعات بتضل على توصية Squad. "
                 "اكتب cancel لتلغي.", lang)
    if kind == "review_step" and key == "ask":
        return t("❓ What would you like to know? Send your question as your next message — "
                 "nothing gets decided until you press a button. Type cancel to stop.",
                 "❓ شو بدك تعرف؟ ابعت سؤالك برسالتك الجاية — ما في شي بينحسم لحتى تضغط زر. "
                 "اكتب cancel لتلغي.", lang)
    if kind == "inv_decision":
        return t("❓ What would you like to know? Send your question as your next message — "
                 "nothing gets decided until you pick an option. Type cancel to stop.",
                 "❓ شو بدك تعرف؟ ابعت سؤالك برسالتك الجاية — ما في شي بينحسم لحتى تختار. "
                 "اكتب cancel لتلغي.", lang)
    if kind == "name_clash":
        return t("✏️ What should the new project be called? Send the name as your next message. "
                 "Type cancel to stop.",
                 "✏️ شو اسم المشروع الجديد؟ ابعت الاسم برسالتك الجاية. اكتب cancel لتلغي.", lang)
    if kind == "repo_create":
        return t("✏️ Which repo should this project use? Send it as owner/name (e.g. "
                 "MyOrg/my-app) or its GitHub link. Type cancel to stop.",
                 "✏️ أيّا ريبو لهالمشروع؟ ابعته بصيغة owner/name (مثلاً MyOrg/my-app) أو رابطه "
                 "على GitHub. اكتب cancel لتلغي.", lang)
    if kind == "repo_pick":
        return t("✏️ Which repos? Send the names, comma-separated (e.g. FunnelsBack, Funnels "
                 "Front) — or *all*, or *none*. Type cancel to stop.",
                 "✏️ أيّا ريبوهات؟ ابعت الأسماء مفصولة بفواصل (مثلاً FunnelsBack, Funnels Front) "
                 "— أو *all*، أو *none*. اكتب cancel لتلغي.", lang)
    if key == "rename":
        return t("✏️ What should the project be called? Send the new name as your next message. "
                 "Type cancel to stop.",
                 "✏️ شو الاسم الجديد للمشروع؟ ابعته برسالتك الجاية. اكتب cancel لتلغي.", lang)
    if key == "edit":
        return t("✏️ Send the corrected project in one message: its name, what it should do, "
                 "and the repo. Type cancel to stop.",
                 "✏️ ابعت المشروع مصحّح برسالة وحدة: الاسم، شو لازم يعمل، والريبو. اكتب cancel "
                 "لتلغي.", lang)
    return t("🆕 Tell me about the project in one message: its name, what it should do, and the "
             "repo (optional). E.g. \"Notes export: export notes to CSV. Repo: my-app\". Type "
             "cancel to stop.",
             "🆕 احكيلي عن المشروع برسالة وحدة: الاسم، شو لازم يعمل، والريبو (اختياري). مثلاً "
             "«تصدير الملاحظات: تصدير لـ CSV. Repo: my-app». اكتب cancel لتلغي.", lang)


def _refused(text: str, state: str = "refused"):
    from chat.actions import ClickResult  # noqa: PLC0415
    return ClickResult(False, text, state, ephemeral=True)


async def _close_copy(tenant_id: str, a: dict, label: str, who: str) -> None:
    from chat import actions  # noqa: PLC0415
    line = f"✓ {label}" + (f" · {who}" if who else "")
    try:
        await actions.update_copies(tenant_id, [a], outcome=lambda x: line)
    except Exception as e:
        log.debug("chat_ui_close_failed", error=str(e)[:160])


async def click(*, tenant_id: str, user_id: str, a: dict, key: str, channel: str,
                chat_id: str = "", channel_user_id: str = "", selected: Optional[list] = None):
    """One click / numbered reply on a UI card. Never raises. selected = the
    Slack multi-select values sent with the click (repo_pick ✅ Use selected)."""
    from chat.actions import ClickResult  # noqa: PLC0415
    from initiatives import flag  # noqa: PLC0415
    from initiatives import store as istore  # noqa: PLC0415
    subj = a.get("subject_json") or {}
    lang = subj.get("lang") or "en"
    if a.get("tenant_id") != tenant_id:
        return _refused("This button isn't valid here. / هالزر مش صالح هون.", "invalid")
    opt = cards.option(a.get("options_json") or [], key)
    if not opt:
        return _refused(t("This button isn't valid any more.", "هالزر ما عاد صالح.", lang),
                        "invalid")
    if not user_id or user_id != a.get("actor_user_id"):
        return _refused(t("This menu was opened by someone else — type /project for your own.",
                          "هالقائمة لحدا تاني — اكتب /project لتفتح تبعك.", lang))
    if a.get("state") != "open" or a.get("is_expired"):
        return _refused(t("This menu was already used — type /project for a fresh one.",
                          "هالقائمة انستعملت — اكتب /project لقائمة جديدة.", lang), "already")
    user = istore.get_user(user_id, tenant_id)
    if not user or (not flag.user_live(tenant_id, user_id) and a.get("kind") != "owner_request"):
        return _refused(t("Projects isn't enabled for you in this workspace.",
                          "المشاريع مش مفعّلة إلك بهالمساحة.", lang))
    o = Origin.of(subj.get("origin") or {})
    here = Origin(tenant_id, user_id, channel or o.channel,
                  _channels.registry.session_key(channel or o.channel, user_id, channel_user_id or o.phone),
                  chat_id or o.chat_id, lang)
    data = dict(subj.get("ui") or {})
    if a.get("kind") == "repo_pick" and key == "use":
        data["_use"] = _selected_ids(data, selected)
        if not data["_use"]:   # nothing chosen: the card stays open
            return _refused(t("Pick at least one repo in the list first — or press 🔎 All repos "
                              "/ 🆕 No repo yet.",
                              "اختار ريبو واحد عالأقل من القائمة — أو اضغط 🔎 كل الريبوهات / "
                              "🆕 ما في ريبو لسّا.", lang), "empty")
    if opt.get("needs_text"):
        _pending(here, a, key, channel, chat_id)
        log.info("chat_ui_pending_text", tenant_id=tenant_id, action_id=a["id"], key=key)
        prompt = _prompt(key, a.get("kind") or "", lang)
        if a.get("kind") in ("project_control", "clash_confirm") and key in ("cancel_yes", "yes"):
            from chat import name_confirm  # noqa: PLC0415
            prompt = name_confirm.prompt(tenant_id, data, lang) or prompt
        return ClickResult(True, prompt, "pending_text",
                           ephemeral=is_shared_chat(channel, chat_id))
    if a.get("kind") in REUSABLE_KINDS or (a.get("kind") == "review_step" and key == "details"):
        try:
            reply = await _do(here, o, user, a, key, data)
        except Exception as e:
            log.warning("chat_ui_click_failed", tenant_id=tenant_id, action_id=a["id"], key=key,
                        error=str(e)[:300])
            return _refused(t("Something went wrong — try again.", "صار خطأ — جرّب كمان مرة.",
                              lang), "error")
        log.info("chat_ui_click", tenant_id=tenant_id, action_id=a["id"], kind=a.get("kind"),
                 key=key, channel=channel, user_id=user_id)
        return ClickResult(True, reply, "done",
                           ephemeral=is_shared_chat(channel, chat_id))
    claimed = repo.claim(a["id"], user_id=user_id, option=key, channel=channel)
    if not claimed:
        return _refused(t("This menu was already used — type /project for a fresh one.",
                          "هالقائمة انستعملت — اكتب /project لقائمة جديدة.", lang), "already")
    claimed["deliveries_json"] = claimed.get("deliveries_json") or a.get("deliveries_json")
    claimed["subject_json"] = claimed.get("subject_json") or subj
    await _close_copy(tenant_id, claimed, opt.get("label") or key, user.get("name") or "")
    try:
        reply = await _do(here, o, user, a, key, data)
    except Exception as e:
        log.warning("chat_ui_click_failed", tenant_id=tenant_id, action_id=a["id"], key=key,
                    error=str(e)[:300])
        return _refused(t("Something went wrong — nothing was changed. Try again.",
                          "صار خطأ — ما تغيّر شي. جرّب كمان مرة.", lang), "error")
    log.info("chat_ui_click", tenant_id=tenant_id, action_id=a["id"], kind=a.get("kind"), key=key,
             channel=channel, user_id=user_id)
    return ClickResult(True, reply, "done",
                       ephemeral=is_shared_chat(channel, chat_id))


async def _pick(here: Origin, user: dict, data: dict, key: str) -> Optional[dict]:
    from initiatives import store  # noqa: PLC0415
    ids = data.get("ids") or []
    if key.startswith("p") and key[1:].isdigit() and 1 <= int(key[1:]) <= len(ids):
        return store.get(here.tenant_id, ids[int(key[1:]) - 1])
    return None


async def _do(here: Origin, o: Origin, user: dict, a: dict, key: str, data: dict) -> str:
    kind = a.get("kind")
    lang = here.lang
    if kind in GUIDE_KINDS:
        from chat import guide_cards  # noqa: PLC0415
        return await guide_cards.do(here, o, user, a, key, data)
    if (kind in ("menu", "projects_list") and key == "list") or (
            kind == "disambig" and key == "other"):
        return await present(here, projects_card(here))
    if kind == "menu" and key == "status":
        return my_work_text(here)
    if kind in ("projects_list", "disambig") and key.startswith("p"):
        ini = await _pick(here, user, data, key)
        if not ini:
            return t("That project isn't there any more.", "هالمشروع ما عاد موجود.", lang)
        if kind == "projects_list":
            return await run_op(here, user, ini, "status")
        return await run_op(here, user, ini, data.get("op") or "status", data.get("rest") or "",
                            data.get("verb") or "")
    if kind == "intent_confirm":
        slots = dict(data.get("slots") or {})
        if key == "start":
            return await proceed_new(here, user, slots)
        if key == "kind":
            slots["kind"] = "continuation" if slots.get("kind") == "new" else "new"
            return await present(here, confirm_card(here, slots, data.get("text") or ""))
        if key == "task":
            run_task(o, data.get("text") or "")
            return t("🛠 OK — I'll treat it as a task.", "🛠 تمام — رح اعتبرها مهمة.", lang)
    if kind == "intent_ask":
        if key == "task":
            run_task(o, data.get("text") or "")
            return t("🛠 OK — I'll treat it as a task.", "🛠 تمام — رح اعتبرها مهمة.", lang)
        if key == "project":
            from chat import intents  # noqa: PLC0415
            slots = data.get("slots") or intents.extract_new(data.get("text") or "",
                                                             data.get("text") or "")
            return await confirm_new(here, slots, data.get("text") or "")
        if key == "status":
            from chat import resolver  # noqa: PLC0415
            r = resolver.resolve(here.tenant_id, here.user_id,
                                 (data.get("slots") or {}).get("ref") or "", intent="status")
            if r.status == "resolved":
                return await run_op(here, user, r.project, "status")
            if r.candidates:
                return await present(here, disambig_card(here, r.candidates, "status"))
            return await present(here, projects_card(here))
    if kind == "repo_pick":
        slots = dict(data.get("slots") or {})
        ids = data.get("repo_ids") or []
        if key in ("none", "all", "use"):   # v2 card (and 'none' on v1)
            mode = {"use": "ids"}.get(key, key)
            slots = _repo_choice_slots(here.tenant_id, data, mode, data.get("_use") or [])
            log.info("chat_ui_repo_choice", tenant_id=here.tenant_id, action_id=a["id"],
                     mode=mode, n=len(slots.get("repos") or []), channel=here.channel)
        elif key.startswith("r") and key[1:].isdigit() and 1 <= int(key[1:]) <= len(ids):
            slots.update(repos=[ids[int(key[1:]) - 1]], repo_ids=None, repo_names=None)
        return await proceed_new(here, user, slots)
    if kind == "timeline":
        from commands.handlers import project as P  # noqa: PLC0415
        from commands.handlers import project_timeline as PT  # noqa: PLC0415
        from initiatives import store  # noqa: PLC0415
        ini = store.get(here.tenant_id, data.get("iid") or "")
        if not ini:
            return t("That project isn't there any more.", "هالمشروع ما عاد موجود.", lang)
        if key == "blockers":
            return PT.blockers_text(here.tenant_id, ini, user, lang)
        if key == "approve":
            res = await P.cmd_project(_ctx(here), f"approve {ini['id']}")
            return res.text
        return await run_op(here, user, ini, "status")
    if kind == "kind_switch" and key == "redraft":
        from commands.handlers import project as P  # noqa: PLC0415
        res = await P.cmd_project(_ctx(here), f"redraft {data.get('iid')}")
        return res.text
    if kind == "kind_switch" and key == "switch":
        from commands.handlers import project as P  # noqa: PLC0415
        res = await P.cmd_project(_ctx(here), f"kind {data.get('iid')} {data.get('to')}")
        return res.text
    if kind == "project_control":
        return await _control_click(here, user, data, key)
    if kind in ("no_merge", "merge_batch", "step_redo", "owner_request") or (kind == "progress" and key in ("pz", "rmt")):  # + 🔁 / ⛔ / 🧹  # noqa: E501
        return await __import__("initiatives.owner_ask", fromlist=["_"]).route_click(here, user, a, key, data)
    if kind == "pr_triage":   # 2026-11-01: 🗑️ / 📌 / 🔁 on a stale Squad PR
        return await __import__("initiatives.pr_triage", fromlist=["_"]).click(here, user, a, key, data)
    if kind == "decision_change":   # 2026-10-27: 🔁 change an approved decision
        from initiatives import decision_change  # noqa: PLC0415
        return await decision_change.ui_do(here, user, data, key)
    if kind == "repo_create":
        return await repo_card_click(here, user, data, key)
    if kind == "progress":
        from initiatives import store  # noqa: PLC0415
        ini = store.get(here.tenant_id, data.get("iid") or "")
        if not ini:
            return t("That project isn't there any more.", "هالمشروع ما عاد موجود.", lang)
        return await run_op(here, user, ini, "status")
    if kind == "kind_pick":
        slots = dict(data.get("slots") or {})
        slots["kind"] = "new" if key == "new" else "continuation"
        return await proceed_new(here, user, slots)
    return t("OK.", "تمام.", lang)


async def _control_click(here: Origin, user: dict, data: dict, key: str) -> str:
    """The project status card's ⏸️ Pause / ▶️ Resume / 🛑 Cancel (+ kind
    switch). Cancel asks for a confirmation card first."""
    from commands.handlers import project as P  # noqa: PLC0415
    from commands.handlers import project_control as PC  # noqa: PLC0415
    from initiatives import store  # noqa: PLC0415
    iid = data.get("iid") or ""
    ini = store.get(here.tenant_id, iid)
    if not ini:
        return t("That project isn't there any more.", "هالمشروع ما عاد موجود.", here.lang)
    if key == "cancel":      # 🛑 Terminate -> confirm first
        return await present(here, PC.confirm_cancel_card(here, ini, data.get("reason") or ""))
    if key == "archive":     # 📦 Archive -> confirm first
        return await present(here, PC.confirm_archive_card(here, ini, data.get("reason") or ""))
    if key == "keep":
        return t("↩️ OK — the project stays as it is.", "↩️ تمام — المشروع بضل متل ما هو.",
                 here.lang)
    if key == "change_decision":   # 🔁 → which approved decision (initiatives/decision_change.py)
        from initiatives import decision_change  # noqa: PLC0415
        items = decision_change.changeable(here.tenant_id, iid)
        if not items:
            return t("There's no approved decision to change yet.",
                     "ما في قرار معتمد لنغيّره لسّا.", here.lang)
        return await present(here, decision_change.pick_card(here, ini, items))
    verb = {"pause": "pause", "resume": "resume", "cancel_yes": "terminate",
            "archive_yes": "archive", "unarchive": "unarchive", "switch": "kind"}.get(key)
    if not verb:
        return t("OK.", "تمام.", here.lang)
    tail = (data.get("to") or "") if verb == "kind" else ""
    if verb == "terminate":
        tail = f"confirm {data.get('reason') or ''}".strip()
    elif verb == "archive":
        tail = (data.get("reason") or "").strip()
    res = await P.cmd_project(_ctx(here), f"{verb} {iid} {tail}".strip())
    if (res.payload or {}).get("ui"):
        return await present(here, res.payload["ui"], prefix=(res.payload or {}).get("lead") or "")
    return res.text


async def consume_text(tenant_id: str, user: dict, p: dict, text: str, phone: str,
                       channel: str, chat_id: str) -> Optional[str]:
    """The next message after a needs_text UI button (New project / Change /
    Other repo). Single-use: the card is claimed now."""
    from chat import intents  # noqa: PLC0415
    from initiatives import store as istore  # noqa: PLC0415
    aid = p.get("action_id") or ""
    repo.ctx_clear_pending(tenant_id, user["id"], aid)
    user = istore.get_user(user["id"], tenant_id) or user   # the full row (role, tenant)
    a = repo.get_action(aid) if aid else None
    lang = p.get("lang") or "en"
    if not a or a.get("tenant_id") != tenant_id or a.get("actor_user_id") != user["id"]:
        return None
    if a.get("kind") in GUIDE_KINDS:
        from chat import guide_cards  # noqa: PLC0415
        subj = a.get("subject_json") or {}
        here = Origin(tenant_id, user["id"], channel, _channels.registry.session_key(channel, user["id"], phone),
                      chat_id, subj.get("lang") or lang)
        if a.get("state") != "open" or a.get("is_expired"):
            return t("This menu was already used — type /project for a fresh one.",
                     "هالقائمة انستعملت — اكتب /project لقائمة جديدة.", here.lang)
        out = await guide_cards.consume_text(here, user, a, p.get("key") or "", text)
        if out is not None:
            return out
    if a.get("kind") in ("project_control", "clash_confirm") and \
            (p.get("key") or "") in ("cancel_yes", "yes"):
        from chat import name_confirm  # noqa: PLC0415
        return await name_confirm.consume(tenant_id, user, a, p, text, phone, channel, chat_id,
                                          lang)
    if (a.get("kind") in ("progress", "no_merge", "merge_batch") and (p.get("key") or "").startswith("rd")) or (a.get("kind") == "project_control" and p.get("key") == "rm_step"):  # 🔁 note / 🗑️ step number  # noqa: E501
        return await __import__("initiatives.owner_ask", fromlist=["_"]).pending_text(user, a, p, text, phone, channel, chat_id, lang)
    if a.get("kind") == "repo_pick" and a.get("state") == "open" and not a.get("is_expired"):
        # several names, fuzzy; a miss asks again and keeps the card open
        subj = a.get("subject_json") or {}
        data = subj.get("ui") or {}
        lang = subj.get("lang") or lang
        ch = parse_repo_reply(text, _card_repos(tenant_id, data),
                              digits=bool(data.get("numbered")), strict=False)
        here = Origin(tenant_id, user["id"], channel, _channels.registry.session_key(channel, user["id"], phone),
                      chat_id, lang)
        if not ch or ch["bad"] or ch["ambiguous"] or (ch["mode"] == "ok" and not data.get("pre")):
            ch = ch or {"bad": [text.strip()[:60]], "ambiguous": {}}
            _pending(here, a, p.get("key") or "other", channel, chat_id)
            return _repo_reply_problem({"bad": ch.get("bad") or [], "ambiguous":
                                        ch.get("ambiguous") or {}}, lang)
        return await _apply_repo_choice(here, user, a, data, ch, channel, "✏️ " + text[:60])
    if not repo.claim(aid, user_id=user["id"], option=p.get("key") or "", channel=channel):
        return t("This menu was already used — type /project for a fresh one.",
                 "هالقائمة انستعملت — اكتب /project لقائمة جديدة.", lang)
    subj = a.get("subject_json") or {}
    here = Origin(tenant_id, user["id"], channel, _channels.registry.session_key(channel, user["id"], phone),
                  chat_id, subj.get("lang") or lang)
    opt = cards.option(a.get("options_json") or [], p.get("key") or "") or {}
    await _close_copy(tenant_id, a, opt.get("label") or "", user.get("name") or "")
    if a.get("kind") == "repo_pick":
        slots = dict((subj.get("ui") or {}).get("slots") or {})
        slots.update(repos=[text.strip()], repo_ids=None, repo_names=None)
        return await proceed_new(here, user, slots)
    if a.get("kind") == "repo_create":
        return await repo_card_text(here, user, subj.get("ui") or {}, text)
    v = intents.rules(text)
    slots = v.slots if v.intent == "project_new" and v.slots.get("name") else \
        intents.extract_new(text, text)
    log.info("chat_ui_text_consumed", tenant_id=tenant_id, action_id=aid, kind=a.get("kind"))
    return await confirm_new(here, slots, text)
