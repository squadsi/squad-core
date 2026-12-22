"""chat/router.py — the plain-language hook in main._handle_v2_message (P3).

Runs AFTER the pending-input / card-reply capture and the /command
pre-check, BEFORE language detection and the spec orchestrator:

    pending input / card reply  (chat.pending)
    /command                    (commands dispatcher)
    → THIS: intent router       (chat.intents → chat.resolver → chat.ui)
    spec flow                   (default — unchanged)

per tenant (feature_flags tenant > global, then env):
  off     nothing (no classification, no log)
  shadow  DEFAULT — rules only (no Jev, no LLM, no DB), one log line
          'chat_intent_shadow' (intent / confidence / decision — never the
          text); the message continues exactly as today. Customer tenants.
  on      route: Projects intents are answered / asked with buttons; tasks
          (the default) continue unchanged. Needs decision cards
 and Projects visible to the user; else = shadow.
          Internal tenant only.

An active interactive session owns plain replies (kickoff / review / spec
work): the router stays out — except a high-confidence status question
about a named project during a spec session, answered read-only.
"""
from __future__ import annotations

import contextvars
from typing import Optional

from chat import cards, intents
from observability.logging import get_logger

log = get_logger(__name__)

MODES = ("off", "shadow", "on")
# Set while a "🛠 It's a task" message is re-run through the v2 pipeline.
BYPASS: contextvars.ContextVar = contextvars.ContextVar("chat_router_bypass", default=False)
_DONE = ("done", "cancelled", "archived")


def mode(tenant_id: str) -> str:
    if not tenant_id:
        return "off"
    raw = ""
    try:
        raw = ""
    except Exception as e:  # flag store down → env
        log.debug("chat_router_flag_read_failed", error=repr(e))
    raw = (raw or "on" or "").strip().lower()
    if raw in ("on", "true", "1", "yes", "enforce"):
        return "on"
    if raw in ("off", "false", "0", "no"):
        return "off"
    return "shadow"


def _shadow(tenant_id: str, channel: str, v: intents.Verdict, m: str, why: str = "") -> None:
    if v.is_project or v.signal:
        log.info("chat_intent_shadow", tenant_id=tenant_id, channel=channel, mode=m, why=why,
                 decision=intents.decision(v), **intents.describe(v))


def jev_seam(text: str, evidence: dict, tenant_id: str) -> dict:
    """jev.decide seam 'chat.intent' (decision type chat_intent, shadow by
    default — logged as a durable jev_calls row, never acted on unless the
    type is enforced). Only reached from _route_on: chat-nl-router on AND
    Projects visible to the user (flag.user_live) AND a weak signal."""
    from v2 import jev  # noqa: PLC0415
    ev = [f"message: {(text or '')[:600]}",
          f"workspace projects: {', '.join((evidence.get('names') or [])[:20]) or 'none'}",
          f"user has open decision cards: {bool(evidence.get('open_cards'))}",
          f"user has a current project: {bool(evidence.get('context'))}"]
    return jev.decide(intents.JEV_TYPE, "chat message intent", ev, kind="choice",
                      question="Which one label fits the message best? Most messages are "
                               "tasks; pick a project_* label only when the user clearly "
                               "talks about a Squad project.",
                      criteria={"choices": list(intents.INTENTS)}, tenant_id=tenant_id,
                      seam="chat.intent", timeout=6.0)


def will_take(tenant_id: str, text: str) -> bool:
    """Cheap pre-check for main's '📥 received' ack: True when the router
    will most likely answer this message itself. Never raises."""
    try:
        if not text or text.lstrip().startswith("/") or mode(tenant_id) != "on" \
                or not cards.cards_enabled(tenant_id):
            return False
        v = intents.rules(text)
        return v.is_project and v.confidence >= intents.HIGH
    except Exception as e:
        log.debug("chat_router_will_take_failed", error=str(e)[:160])
        return False


def evidence(tenant_id: str, user_id: str) -> dict:
    from chat import repo  # noqa: PLC0415
    from initiatives import store  # noqa: PLC0415
    projects = store.list_for_tenant(tenant_id, limit=50)
    try:
        acts = [a for a in repo.open_for_user(tenant_id, user_id) if a.get("kind") in cards.A_KINDS]
    except Exception as e:
        log.debug("chat_router_open_cards_failed", error=str(e)[:160])
        acts = []
    try:
        cur = (repo.ctx_get(tenant_id, user_id) or {}).get("current_project_id") or ""
    except Exception as e:
        log.debug("chat_router_ctx_failed", error=str(e)[:160])
        cur = ""
    live = [p for p in projects if (p.get("status") or "") not in _DONE]
    return {"projects": projects, "names": [p.get("name") or "" for p in projects],
            "open_cards": acts, "context": bool(cur) or bool(live), "current": cur}


async def maybe_route(*, phone: str, text: str, channel: str, chat_id: str,
                      tenant_id: str) -> Optional[str]:
    """Reply text when the router answered (\"\" = answered with a Slack card),
    None = the message continues exactly as before. Never raises."""
    if BYPASS.get() or not text or not tenant_id or text.lstrip().startswith("/"):
        return None
    try:
        from v2.external_services import intake as _xin  # noqa: PLC0415 — sq-external: «ضيف خدمة خارجية …»
        hit = await _xin.maybe_typed(tenant_id=tenant_id, phone=phone, channel=channel, text=text)
        if hit is not None:
            return hit
        hit = await _pr_triage(phone=phone, text=text, channel=channel, chat_id=chat_id,
                               tenant_id=tenant_id)
        if hit is not None:
            return hit
        m = mode(tenant_id)
        if m == "off":
            return None
        if m == "shadow" or not cards.cards_enabled(tenant_id):
            _shadow(tenant_id, channel, intents.rules(text), m)
            return None
        from chat import pending  # noqa: PLC0415
        from initiatives import flag  # noqa: PLC0415
        user = pending.resolve_user(tenant_id, phone, channel)
        if not user or not flag.user_live(tenant_id, user["id"]):
            _shadow(tenant_id, channel, intents.rules(text), m, "no_projects_user")
            return None
        from security import decision_actor  # noqa: PLC0415 — Phase 6 / 19
        with decision_actor.as_owner(user["id"], channel):   # the user's own message
            return await _route_on(user, phone=phone, text=text, channel=channel,
                                   chat_id=chat_id, tenant_id=tenant_id)
    except Exception as e:
        log.warning("chat_router_failed", tenant_id=tenant_id, error=str(e)[:300])
        return None


def plan_card_pending(phone: str, tenant_id: str, *, get_active=None) -> bool:
    """A plan card (or its revision confirm / a planning question) waits for this user in an open request: a
    «drop / remove / change step N» message is a plan tweak for THAT request. Never raises."""
    try:
        if get_active is None:
            from v2.orchestration import session_manager  # noqa: PLC0415
            get_active = session_manager.get_active_session
        s = get_active(phone, tenant_id) or {}
        from v2.states import is_awaiting_human  # noqa: PLC0415
        st = str(s.get("state") or "")
        return bool(st) and (is_awaiting_human(st) or st in ("revising", "spec_revising", "generating"))
    except Exception as e:  # noqa: BLE001
        log.debug("plan_card_pending_failed", error=type(e).__name__)
        return False


async def _pr_triage(*, phone: str, text: str, channel: str, chat_id: str,
                     tenant_id: str) -> Optional[str]:
    """2026-11-01: «نضّف الـPRs» opens the stale-PR card; «سكّر 3» / «خلّيه 3» /
    «حوّل 3» answer the person's open one (initiatives/pr_triage.py). Exact short
    phrases only (rules, no LLM), whatever the router mode. None = not ours."""
    from initiatives import no_merge, owner_ask, pr_triage  # noqa: PLC0415
    cleanup = pr_triage.is_cleanup_phrase(text)
    nomerge = no_merge.is_phrase(text)   # 2026-11-02 «اعتبر الخطوة خلصت بلا merge»
    # 2026-11-03 (Alex 11:16): «شيل الـtests من PR #N» / «شيل الخطوة N» — owner-only, confirm card
    ownreq = owner_ask.is_phrase(text) and owner_ask.enabled(tenant_id)
    if ownreq and (owner_ask.parse(text) or {}).get("op") == "drop_step" and plan_card_pending(phone, tenant_id):
        # pytest #14853 run 2: «Drop step 5 …» while the PLAN card waited for the user went to the goal-level
        # owner ask («Which project? Open it first») — a pending plan card owns «drop / remove / change step N»
        log.info("chat_intent", tenant_id=tenant_id, channel=channel, decision="plan_tweak_pending_card")
        return None
    if not cleanup and not nomerge and not ownreq and not pr_triage.parse_typed(text):
        return None
    from chat import pending, ui  # noqa: PLC0415
    from initiatives import flag  # noqa: PLC0415
    user = pending.resolve_user(tenant_id, phone, channel)
    # the 🔬 repro toggle is a workspace setting (its owner may not use Projects)
    repro = ownreq and (owner_ask.parse(text) or {}).get("op") == "repro"
    if not user or (not repro and not flag.user_live(tenant_id, user["id"])) \
            or not cards.cards_enabled(tenant_id):
        return None
    lang = "ar" if intents.is_arabic(text) else "en"
    origin = ui.Origin(tenant_id, user["id"], channel, ui.session_key(channel, user["id"], phone),
                       chat_id or phone, lang)
    if ownreq:
        log.info("chat_intent", tenant_id=tenant_id, channel=channel, decision="owner_request")
        hit = await owner_ask.maybe_typed(origin, user, text)
        if hit is not None:
            return hit
    if nomerge:
        log.info("chat_intent", tenant_id=tenant_id, channel=channel, decision="no_merge")
        return await no_merge.maybe_typed(origin, user, text)
    if cleanup:
        log.info("chat_intent", tenant_id=tenant_id, channel=channel, decision="pr_triage")
        return await pr_triage.on_demand(origin, user)
    return await pr_triage.maybe_typed(origin, user, text)


async def _route_on(user: dict, *, phone, text, channel, chat_id, tenant_id) -> Optional[str]:
    from chat import ui  # noqa: PLC0415
    from initiatives import store as istore  # noqa: PLC0415
    from v2.orchestration import session_manager  # noqa: PLC0415
    user = istore.get_user(user["id"], tenant_id) or user   # the full row (role, tenant)
    ev = evidence(tenant_id, user["id"])
    lang = "ar" if intents.is_arabic(text) else "en"
    origin = ui.Origin(tenant_id, user["id"], channel, ui.session_key(channel, user["id"], phone),
                       chat_id or phone, lang)
    active = session_manager.get_active_session(phone, tenant_id)
    if active:
        from initiatives import kickoff  # noqa: PLC0415
        v = intents.rules(text, names=ev["names"], has_context=ev["context"],
                          has_open_cards=bool(ev["open_cards"]))
        state = active.get("state") or ""
        if state in (kickoff.PROJECT_KICKOFF, kickoff.PROJECT_REVIEW) or \
                v.intent not in ("project_status", "project_timeline") or \
                v.confidence < intents.HIGH:
            _shadow(tenant_id, channel, v, "on", "active_session")
            return None
        # read-only exception: a named project's status during a spec session
        from chat import resolver  # noqa: PLC0415
        r = resolver.resolve(tenant_id, user["id"], v.slots.get("ref") or "",
                             intent="status", projects=ev["projects"])
        if r.status != "resolved" or r.via not in ("name", "fuzzy", "id"):
            _shadow(tenant_id, channel, v, "on", "active_session_unresolved")
            return None
        log.info("chat_intent", tenant_id=tenant_id, channel=channel, decision="route_readonly",
                 **intents.describe(v))
        if v.intent == "project_timeline":
            return await ui.run_op(origin, user, r.project, "timeline")
        return await ui.project_status_text(origin, user, r.project)
    held = await _interrupted(origin, user, phone=phone, text=text, ev=ev)
    if held is not None:
        return held
    v = await intents.classify(text, tenant_id=tenant_id, evidence=ev, jev=jev_seam)
    d = intents.decision(v, has_context=ev["context"])
    log.info("chat_intent", tenant_id=tenant_id, channel=channel, decision=d, user_id=user["id"],
             **intents.describe(v))
    if d == "task":
        return None
    if d == "ask":
        return await ui.present(origin, ui.ask_card(origin, v.intent, v.slots, text))
    return await handle(origin, user, v, text, ev)


async def _interrupted(origin, user: dict, *, phone: str, text: str, ev: dict) -> Optional[str]:
    """Single consumer (2026-10-26, eb921c6d → 89936372): when the user's Projects
    chat was killed while its question was open, the next plain message is NOT
    dispatched to the task pipeline silently — one card asks (answer for the
    project / it's a task). A clear project command still goes through."""
    from initiatives import kickoff  # noqa: PLC0415
    hit = kickoff.interrupted_chat(origin.tenant_id, phone)
    if not hit:
        return None
    v = intents.rules(text, names=ev["names"], has_context=ev["context"],
                      has_open_cards=bool(ev["open_cards"]))
    if v.is_project and v.confidence >= intents.HIGH:
        return None
    from chat import guide_cards, ui  # noqa: PLC0415
    log.info("chat_intent", tenant_id=origin.tenant_id, channel=origin.channel,
             decision="interrupted_project_chat", user_id=user["id"],
             initiative_id=hit["initiative"]["id"])
    return await ui.present(origin, guide_cards.interrupted_card(origin, hit, text))


_OPS = {"project_status": "status", "project_continue": "continue",
        "project_timeline": "timeline"}


async def handle(origin, user: dict, v: intents.Verdict, text: str, ev: dict) -> Optional[str]:
    from chat import resolver, ui  # noqa: PLC0415
    lang = origin.lang
    if v.intent == "project_new":
        return await ui.confirm_new(origin, v.slots, text)
    if v.intent == "project_list":   # "مشاريعي" / "my projects" → the Projects home
        from chat import guide_cards  # noqa: PLC0415
        return await ui.present(origin, guide_cards.home_card(origin, user,
                                                              ev.get("projects")))
    if v.intent == "project_waiting":
        return ui.my_work_text(origin)
    if v.intent == "project_next":   # 2026-10-26 guided flow: stage + the one next step
        from chat import guide_cards  # noqa: PLC0415
        return await guide_cards.what_next(origin, user, v.slots.get("ref") or "",
                                           projects=ev.get("projects"))
    if v.intent in ("project_status", "project_continue", "project_timeline"):
        op = _OPS[v.intent]
        r = resolver.resolve(origin.tenant_id, origin.user_id, v.slots.get("ref") or "",
                             intent="status" if op == "timeline" else op,
                             projects=ev.get("projects"))
        if r.status == "resolved":
            return await ui.run_op(origin, user, r.project, op)
        if r.status == "ambiguous":
            return await ui.present(origin, ui.disambig_card(origin, r.candidates, op))
        return await ui.present(origin, ui.menu_card(origin, not_found=True))
    if v.intent == "project_decide":
        return await _decide(origin, user, v, ev)
    return None


async def _decide(origin, user: dict, v: intents.Verdict, ev: dict) -> Optional[str]:
    """'approve the plan' / 'change the plan: …' outside a card → the open
    card (same ActionRouter click: re-authorized, idempotent)."""
    from chat import actions, typed  # noqa: PLC0415
    from chat.cards import t  # noqa: PLC0415
    key = v.slots.get("key") or "approve"
    acts = ev.get("open_cards") or []
    if v.slots.get("kind"):
        acts = [a for a in acts if a.get("kind") == v.slots["kind"]] or acts
    acts = [a for a in acts if cards.option(a.get("options_json") or [], key)]
    if not acts:
        return t("Nothing is waiting for your decision right now.",
                 "ما في شي ناطر قرارك هلّق.", origin.lang)
    if len(acts) > 1:
        return await typed._word(origin.tenant_id, user, key, origin.phone, origin.channel,
                                 origin.chat_id)
    a = acts[0]
    text = (v.slots.get("text") or "").strip()
    if key == "change" and text:
        a2, opt, u, dec, refusal = await actions._load_checked(origin.tenant_id, a["id"], key,
                                                                user["id"])
        if refusal is not None:
            return refusal.reply
        res = await actions.decide(origin.tenant_id, a2, u, key=key, text=text,
                                   channel=origin.channel, chat_id=origin.chat_id,
                                   channel_user_id=origin.phone)
        return res.reply
    res = await actions.click(tenant_id=origin.tenant_id, user_id=user["id"], action_id=a["id"],
                              key=key, channel=origin.channel, chat_id=origin.chat_id,
                              channel_user_id=origin.phone)
    return res.reply


async def command_route(ctx, user: dict, text: str):
    """'/squad <free text>' on Slack (and '/project nl <text>'): the same
    router in command mode. Tasks are not started from a slash command (no
    spec session in a slash reply) — the user is asked to send it as a DM."""
    from chat import ui  # noqa: PLC0415
    from chat.cards import t  # noqa: PLC0415
    from commands.result import CommandResult  # noqa: PLC0415
    lang = "ar" if intents.is_arabic(text) else "en"
    origin = ui.origin_from_ctx(ctx, lang)
    ev = evidence(ctx.tenant_id, user["id"])
    v = await intents.classify(text, tenant_id=ctx.tenant_id, evidence=ev, jev=jev_seam)
    d = intents.decision(v, has_context=ev["context"])
    log.info("chat_intent", tenant_id=ctx.tenant_id, channel=ctx.channel, decision=d,
             via="command", **intents.describe(v))
    if d == "route" and v.intent in ("project_list",):
        from chat import guide_cards  # noqa: PLC0415
        return CommandResult.ok("", payload={"ui": guide_cards.home_card(origin, user,
                                                                          ev["projects"])})
    if d == "route" and v.intent == "project_new":
        s, err = await ui._resolved_slots(origin, v.slots)
        if err:
            s["repos"], s["repo_ids"], s["repo_names"] = None, None, None
        return CommandResult.ok("", payload={"ui": ui.confirm_card(origin, s, text)})
    if d == "route" and v.intent in ("project_status", "project_continue", "project_timeline"):
        from chat import resolver  # noqa: PLC0415
        op = _OPS[v.intent]
        r = resolver.resolve(ctx.tenant_id, user["id"], v.slots.get("ref") or "",
                             intent="status" if op == "timeline" else op,
                             projects=ev["projects"])
        if r.status == "resolved":
            return CommandResult.ok(await ui.run_op(origin, user, r.project, op))
        if r.status == "ambiguous":
            return CommandResult.ok("", payload={"ui": ui.disambig_card(origin, r.candidates, op)})
        return CommandResult.ok("", payload={"ui": ui.menu_card(origin, not_found=True)})
    if d == "route" and v.intent == "project_waiting":
        return CommandResult.ok(ui.my_work_text(origin))
    if d == "route" and v.intent == "project_next":
        from chat import guide_cards  # noqa: PLC0415
        out = await guide_cards.what_next(origin, user, v.slots.get("ref") or "",
                                          projects=ev["projects"])
        return CommandResult.ok(out, payload={"presented": True})
    if d == "route" and v.intent == "project_decide":
        return CommandResult.ok((await _decide(origin, user, v, ev)) or "✅")
    if d == "ask" and v.intent == "project_new":
        return CommandResult.ok("", payload={"ui": ui.confirm_card(origin, v.slots, text)})
    return CommandResult.ok(t(
        "That sounds like a task — send it to me as a message in our DM and I'll start it. "
        "(Or: /project · /squad status)",
        "هاي بتبين مهمة — ابعتلي ياها كرسالة بالمحادثة الخاصة وببلّش فيها. "
        "(أو: /project · /squad status)", lang))
