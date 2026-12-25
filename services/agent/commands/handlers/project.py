"""commands/handlers/project.py — /project: Squad "Projects" (Phase 1).

  /project new [continuation|new] <name> [: goal] [repos=a,b]  (a = Squad repo name /
      number / id, or the GitHub repo: owner/name, a github.com URL, or a unique bare name)
  /project list
  /project show <id>          — status + latest project sheet + who decides
  /project resume <id>        — reopen the kickoff discussion
  /project approve <id>       — the A approves the pending project sheet
  /project change <id> <text> — ask for a change → next version
  /project comment <id> <text>— a C adds a note before the decision
  /project raci <id>          — who is R / A / C / I
  /project assign <id> <user email|id> <owner|lead|contributor|viewer>
  /project rename <id> <name> · /project goal <id> <text>   (owner / lead)
  /project ask <id> <question>      — log an open question for its decision-maker
  /project answer <id> <decision#> <answer>
  /project inventory <id> [rerun]   — (re)run the inventory sweep (Phase 2a)
  /project show <id> inventory      — the inventory report (plain summary for
                                      everyone + technical appendix for technical roles;
                                      WhatsApp: short summary + 'tech <page>' pages)
  /project review <id>              — the second discussion: walk the inventory with
                                      Squad, correct it in your own words (Phase 2b)
  /project correct <id> <item> <exclude|include|alive|dead|partial|keep|primary N|note> [note]
                                    — one correction (item = #n of the review topic,
                                      c<N> conflict, provider name, atlas key or path)
  /project confirm <id> · /project reject <id> — yes / no to proposed corrections
  /project done-review <id>         — close the review: confirmed list = the project's
                                      code; status → planning
  /project code <id>                — the project's code map
  /project touches <repo/path>      — which projects own this file
  /project kind <id> <continuation|new> — change the kind until execution starts
                                    (A or owner / super_admin; project_kind.py)
  /project repo <id> [owner/name | check] — Phase 5: a NEW build's repo. No argument
                                    → the "create an empty repo on GitHub" card;
                                    owner/name → connect that repo; check → look now
                                    (initiatives/greenfield.py)

(initiatives/flag.py): tenant off → the command behaves
exactly as if it did not exist (UnknownCommand, hidden from /help); shadow →
only explicitly opted internal users see it; on → everyone in the tenant.
"""
from __future__ import annotations

import asyncio
import os
import re
from typing import Optional

from commands.context import CommandContext
from commands.errors import InvalidState, NotFound, UnknownCommand
from commands.registry import register_handler
from commands.result import CommandResult
from observability.logging import get_logger

log = get_logger(__name__)

_KIND_WORDS = {"new": "new", "greenfield": "new", "جديد": "new",
               "continuation": "continuation", "continue": "continuation",
               "existing": "continuation", "استكمال": "continuation", "استمرار": "continuation"}
_SUBS = ("new", "create", "list", "show", "resume", "approve", "change", "comment", "raci",
         "assign", "rename", "goal", "ask", "answer", "inventory", "help", "review", "correct",
         "confirm", "reject", "done-review", "code", "touches",
         # Phase 3 (commands/handlers/project_exec.py)
         "plan", "go", "status", "attach",
         # 2026-10-26: change the kind after creation (commands/handlers/project_kind.py)
         "kind",
         # CHAT-UX P3: the /project menu card; '/squad <free text>' → intent router
         "menu", "nl",
         # Phase 4
         "timeline", "handoff",
         # 2026-10-26: rewrite the sheet from the whole kickoff (project_redraft.py)
         "redraft",
         # Phase 5: a new build's repo (initiatives/greenfield.py)
         "repo",
         # 2026-10-26: stop / end a project (commands/handlers/project_control.py)
         "pause", "cancel",
         # 2026-10-26: lifecycle — stop (= pause), terminate (= cancel), archive / unarchive
         "stop", "terminate", "archive", "unarchive",
         # progress updates (commands/handlers/project_notify.py) — was missing here,
         # so '/project notify …' fell through to the help text
         "notify",
         # 2026-10-26: a clarifying question was taken as an answer → reopen the
         # kickoff while the sheet is unapproved (project_clarify.py)
         "reopen",
         # 2026-10-31: the Discovery stage — show the brief / skip it / next phase
         # (initiatives/discovery_flow.py)
         "discovery",
         # 2026-11-01: owner-signed ops tickets (security/owner_override.py) and the
         # owner-approved deploy override (reliability/deploy_guard.py) were wired into
         # _HANDLERS but never listed here, so parse() answered both with the help text
         # (tests/test_project_parse_subs.py now asserts every _HANDLERS key parses)
         "override", "deploy-override")
_AR_SUBS = {"استكشاف": "discovery", "الاستكشاف": "discovery", "جديد": "new", "انشاء": "new", "إنشاء": "new", "قائمة": "list", "عرض": "show",
            "كمل": "resume", "موافق": "approve", "اعتمد": "approve", "تعديل": "change",
            "ملاحظة": "comment", "جرد": "inventory", "راجع": "review", "مراجعة": "review",
            "صحح": "correct", "صحّح": "correct", "أكد": "confirm", "اكد": "confirm",
            "ارفض": "reject", "كود": "code", "خطة": "plan", "الخطة": "plan", "يلا": "go",
            "ابدأ": "go", "وضع": "status", "الوضع": "status", "اربط": "attach",
            "نوع": "kind", "النوع": "kind", "جدول": "timeline", "الجدول": "timeline",
            "تايملاين": "timeline", "موعد": "timeline", "استلام": "handoff",
            "تسليم": "handoff", "ملخص": "handoff", "ريبو": "repo", "الريبو": "repo",
            "مستودع": "repo", "صياغة": "redraft", "إعادة-فتح": "reopen",
            "اعادة-فتح": "reopen", "وقف": "pause", "وقّف": "pause",
            "أوقف": "pause", "اوقف": "pause", "إيقاف": "pause", "ايقاف": "pause",
            "إلغاء": "cancel", "الغاء": "cancel", "ألغي": "cancel", "الغي": "cancel",
            "إنهاء": "terminate", "انهاء": "terminate", "انهي": "terminate",
            "أنهي": "terminate", "إنهي": "terminate", "انهِ": "terminate", "أنهِ": "terminate",
            "أرشفة": "archive", "ارشفة": "archive", "أرشف": "archive", "ارشف": "archive",
            "أرشيف": "archive", "استرجاع": "unarchive", "استرجع": "unarchive",
            "فك-الأرشفة": "unarchive", "الغاء-الأرشفة": "unarchive"}
_SUB_ALIASES = {"next": "status", "checkin": "go", "start": "go",
                "done_review": "done-review", "donereview": "done-review",
                "finish-review": "done-review", "touching": "touches", "corrections": "confirm",
                "eta": "timeline", "dates": "timeline", "schedule": "timeline",
                "brief": "handoff", "takeover": "handoff",
                "rewrite": "redraft", "re-draft": "redraft", "regenerate": "redraft",
                "re-open": "reopen",
                "repository": "repo", "repos": "repo",
                "stop": "pause", "hold": "pause", "freeze": "pause", "unpause": "resume",
                "unfreeze": "resume", "abort": "cancel", "end": "terminate",
                "restore": "unarchive", "un-archive": "unarchive"}


def parse_new(body: str) -> dict:
    """'[kind] <name> [: goal] [repos=a,b] [--quick]' → {kind, name, goal, repos,
    quick}. Pure. --quick (2026-10-31) = never enter Discovery."""
    from initiatives import discovery as _disc  # noqa: PLC0415 — pure helpers
    body, quick = _disc.strip_quick(body or "")
    out = _parse_new(body)
    if quick:
        out["quick"] = True
    return out


def _parse_new(body: str) -> dict:
    s = (body or "").strip()
    repos: list[str] = []
    m = re.search(r"\brepos\s*=\s*(\S+)", s, re.I)
    if m:
        repos = [r for r in re.split(r"[,،]", m.group(1)) if r.strip()]
        s = (s[:m.start()] + s[m.end():]).strip()
    kind = "continuation"
    first, _, rest = s.partition(" ")
    if first.lower() in _KIND_WORDS:
        kind, s = _KIND_WORDS[first.lower()], rest.strip()
    name, goal = s, ""
    from chat import intents  # noqa: PLC0415 — pure helpers
    body = intents.strip_request_lead(s)
    if body != s or "\n" in s or intents.clean_name(s) != s.strip()[:120]:
        # 2026-10-26 (owner): "/project new بدي اعمل مشروع جديد في اكاديميات\n
        # Acme Funnels\n…" — the request / WHERE words / extra lines are
        # never the name (same parser as the chat paths)
        name, goal = intents.split_name_goal(body)
        return {"kind": kind, "name": name.strip()[:200], "goal": goal.strip(), "repos": repos}
    for sep in (":", " — ", " - ", "—"):
        if sep in s:
            name, goal = s.split(sep, 1)
            break
    return {"kind": kind, "name": name.strip()[:200], "goal": goal.strip(), "repos": repos}


def kind_explicit(body: str) -> bool:
    """Did '/project new …' name the kind (new / continuation / …)?"""
    first = re.sub(r"\brepos\s*=\s*\S+", "", body or "", flags=re.I).strip().split(" ", 1)[0]
    return first.lower() in _KIND_WORDS


def parse(text: str) -> tuple[str, str]:
    """'/project <sub> <rest>' body → (sub, rest). Unknown sub → ('help', '')."""
    s = (text or "").strip()
    if not s:
        return "menu", ""
    first, _, rest = s.partition(" ")
    sub = first.lower()
    sub = _AR_SUBS.get(first, sub)
    sub = _SUB_ALIASES.get(sub, sub)
    if sub == "create":
        sub = "new"
    return (sub, rest.strip()) if sub in _SUBS else ("help", "")


USAGE_EN = ("Projects — agree on a project before any work starts. <project> = its name or "
            "id.\n"
            "• /project new <name>: <goal> [repos=<repo>,…]  (add 'new' before the name for a "
            "brand-new build; a repo = its Squad name or number, or GitHub owner/name)\n"
            "• /project list · /project show <project> · /project resume <project>\n"
            "• /project approve <project> · /project change <project> <what to change>\n"
            "• /project comment <project> <note> · /project raci <project>\n"
            "• /project assign <project> <owner|lead|contributor|viewer|A> <person> — role "
            "first; A = hand the decision-maker role over\n"
            "• /project handoff <project> — the handoff brief (goal, decisions, progress, "
            "next steps)\n"
            "• /project timeline <project> — progress, blockers and the expected dates\n"
            "• /project inventory <project> · /project show <project> inventory\n"
            "• /project review <project> · /project correct <project> <item> "
            "<exclude|include|alive|dead>\n"
            "• /project confirm <project> · /project done-review <project> · "
            "/project code <project>\n"
            "• /project plan <project> · /project go <project> · /project status <project> · "
            "/project attach <project> <spec>\n"
            "• /project kind <project> <continuation|new> — existing code or a new build\n"
            "• /project repo <project> [owner/name] — a new build's repo: create an empty one "
            "on GitHub, or connect one\n"
            "• /project redraft <project> — rewrite the project sheet from the whole kickoff "
            "chat\n"
            "• /project reopen <project> [question] — I wrote the sheet although you asked a "
            "question: withdraw it (unapproved), answer you, ask the open question again\n"
            "• /project notify <project> all|prs|gates|digest|off — which progress updates you "
            "get\n"
            "• /project stop <project> [reason] — stop now: nothing new starts, work in "
            "progress stops, open PRs stay (same as /project pause); continue: /project resume "
            "<project> [replan]\n"
            "• /project terminate <project> [reason] — end a project for good (asks to confirm; "
            "it can't be resumed; decisions, costs and history are kept)\n"
            "• /project archive <project> · /project unarchive <project> — hide a project that "
            "isn't running (read-only, no reminders) / bring it back; /project list archived "
            "lists them\n"
            "  (stop / terminate / archive: the project's decision-maker or a workspace owner)")
USAGE_AR = ("المشاريع — منتفق على المشروع قبل ما يبلّش أي شغل. <المشروع> = اسمه أو رقمه.\n"
            "• /project new <الاسم>: <الهدف> [repos=<ريبو>,…]  (اكتب new قبل الاسم لو بناء جديد "
            "كلياً؛ الريبو = اسمه أو رقمه بـSquad، أو owner/name على GitHub)\n"
            "• /project list · /project show <المشروع> · /project resume <المشروع>\n"
            "• /project approve <المشروع> · /project change <المشروع> <شو بدك تغيّر>\n"
            "• /project comment <المشروع> <ملاحظة> · /project raci <المشروع>\n"
            "• /project assign <المشروع> <owner|lead|contributor|viewer|A> <الشخص> — الدور "
            "أول؛ A = تسليم دور صاحب القرار\n"
            "• /project handoff <المشروع> — ملخص التسليم (الهدف، القرارات، التقدم، الخطوات "
            "الجاية)\n"
            "• /project timeline <المشروع> — التقدم والعوائق والمواعيد المتوقعة\n"
            "• /project inventory <المشروع> · /project show <المشروع> inventory\n"
            "• /project review <المشروع> · /project correct <المشروع> <البند> "
            "<exclude|include|alive|dead>\n"
            "• /project confirm <المشروع> · /project done-review <المشروع> · "
            "/project code <المشروع>\n"
            "• /project plan <المشروع> · /project go <المشروع> · /project status <المشروع> · "
            "/project attach <المشروع> <spec>\n"
            "• /project kind <المشروع> <continuation|new> — كود موجود أو بناء جديد\n"
            "• /project repo <المشروع> [owner/name] — ريبو البناء الجديد: أنشئ واحد فاضي على "
            "GitHub، أو اربط واحد\n"
            "• /project redraft <المشروع> — إعادة كتابة ورقة المشروع من كل محادثة الانطلاق\n"
            "• /project reopen <المشروع> [سؤالك] — كتبت الورقة مع إنك سألت سؤال: بسحبها (قبل "
            "الاعتماد)، بجاوبك، وبرجع بسأل السؤال المفتوح\n"
            "• /project notify <المشروع> all|prs|gates|digest|off — أي تحديثات تقدّم بتوصلك\n"
            "• /project stop <المشروع> [السبب] (أو «وقف») — وقّف هلّق: ما في شغل جديد، الشغل "
            "الماشي بيوقف، الـPRs بتضل (متل /project pause)؛ للمتابعة: /project resume <المشروع> "
            "[replan]\n"
            "• /project terminate <المشروع> [السبب] (أو «إنهاء») — إنهاء المشروع نهائياً "
            "(بيطلب تأكيد؛ ما بيرجع يكمّل؛ القرارات والتكاليف والتاريخ محفوظين)\n"
            "• /project archive <المشروع> (أو «أرشفة») · /project unarchive <المشروع> — "
            "خبّي مشروع مش شغّال (للقراءة بس، بلا تذكيرات) / رجّعه؛ /project list archived "
            "بيعرضهم\n"
            "  (الإيقاف والإنهاء والأرشفة: صاحب القرار أو صاحب المساحة)")


def _lang(text: str) -> str:
    try:
        from v2.feature_design_state import reply_language  # noqa: PLC0415
        return reply_language(text or "") if any(c.isalpha() for c in text or "") else "en"
    except Exception as e:
        log.debug("project_cmd_lang_failed", error=str(e)[:120])
        return "en"


_AR_LETTER = re.compile(r"[\u0600-\u06ff]")


def _cmd_lang(user: dict, text: str, detected: str) -> str:
    """2026-10-27 (owner): '/project change Acme Funnels قرار قاعدة البيانات'
    got an ENGLISH picker — a Latin project name outvoted his Arabic. The
    user's explicit language wins; else any Arabic word in the command → Arabic;
    else what the text reads as."""
    try:
        from initiatives import lang as ilang  # noqa: PLC0415
        pref = ilang.preferred(user)
        if pref:
            return pref
    except Exception as e:  # never break a command over the language
        log.debug("project_cmd_pref_lang_failed", error=str(e)[:120])
    if _AR_LETTER.search(text or ""):
        return "ar"
    return detected


def _t(en: str, ar: str, lang: str) -> str:
    return ar if lang.startswith("ar") else en


def _precheck(ctx: CommandContext) -> bool:
    """Pre-auth gate (dispatcher): as if unregistered when the tenant is off,
    or in shadow with nobody opted in (the user isn't resolved yet here)."""
    if not ctx.tenant_id:
        return True
    from initiatives import flag  # noqa: PLC0415
    m = flag.mode(ctx.tenant_id)
    if m == "shadow":
        return flag.any_opted_in()
    return m == "on"


def _visible(ctx: CommandContext) -> bool:
    from initiatives import flag  # noqa: PLC0415
    return bool(ctx.tenant_id) and flag.user_live(ctx.tenant_id, ctx.user_id)


@register_handler(
    name="project",
    description="Start and manage a project (kickoff, project sheet, who decides)",
    scope="tenant_member",
    freetext=True,
)
async def cmd_project(ctx: CommandContext, text: str = "") -> CommandResult:
    if not _visible(ctx):
        raise UnknownCommand("project")
    from initiatives import store  # noqa: PLC0415
    lang = _lang(text)
    user = store.get_user(ctx.user_id, ctx.tenant_id)
    if not user:
        raise UnknownCommand("project")
    lang = _cmd_lang(user, text, lang)
    sub, rest = parse(text)
    if sub in ("menu", "nl"):
        return await _menu_or_nl(ctx, user, sub, rest, lang)
    handler = _HANDLERS.get(sub)
    if handler is None:
        return CommandResult.ok(_t(USAGE_EN, USAGE_AR, lang))
    if sub in _REF_SUBS:
        rest, early = await _resolve_ref(ctx, user, sub, rest, lang)
        if early is not None:
            return early
    if sub not in _ARCHIVED_OK:
        refusal = _archived_refusal(ctx, rest, lang)
        if refusal:
            return CommandResult.ok(refusal)
    if sub in _DECIDING_SUBS:
        refusal = _typed_role_refusal(ctx, user, sub, rest, lang)
        if refusal:
            return CommandResult.ok(refusal)
    try:
        res = await handler(ctx, user, rest, lang)
    except store.StoreError as e:
        log.info("project_cmd_refused", sub=sub, tenant_id=ctx.tenant_id, error=str(e))
        return CommandResult.ok(_refusal(str(e), lang))
    if sub in _DECIDING_SUBS:
        _sweep_cards(ctx.tenant_id, rest)
    return _no_ids(ctx, res)


def _no_ids(ctx: CommandContext, res: CommandResult) -> CommandResult:
    """2026-10-26: internal 'ini_…' ids are never shown — names instead (the
    typed commands accept names; ambiguous names ask with buttons)."""
    try:
        from initiatives import guide  # noqa: PLC0415
        if res is not None and "ini_" in (res.text or ""):
            res.text = guide.scrub_ids(res.text, tenant_id=ctx.tenant_id)
        lead = (res.payload or {}).get("lead") if res is not None else ""
        if lead and "ini_" in lead:
            res.payload["lead"] = guide.scrub_ids(lead, tenant_id=ctx.tenant_id)
    except Exception as e:  # never break a reply over the scrub
        log.debug("project_cmd_scrub_failed", error=str(e)[:160])
    return res


# alembic 101: an archived project is read-only — only these answer.
_ARCHIVED_OK = ("show", "status", "timeline", "code", "touches", "list", "help", "archive",
                "unarchive", "new", "create", "raci")


def _archived_refusal(ctx: CommandContext, rest: str, lang: str) -> str:
    iid = (rest or "").split(" ", 1)[0].strip()
    if not iid.startswith("ini_"):
        return ""
    try:
        from initiatives import store  # noqa: PLC0415
        ini = store.get(ctx.tenant_id, iid)
    except Exception as e:  # never block a command on the extra check
        log.debug("project_archived_check_failed", error=str(e)[:200])
        return ""
    if not ini or not ini.get("archived_at"):
        return ""
    log.info("project_cmd_archived_refused", tenant_id=ctx.tenant_id, initiative_id=iid)
    return _t(f"📦 '{ini.get('name')}' is archived — read-only. Bring it back first: "
              f"/project unarchive {iid}",
              f"📦 «{ini.get('name')}» مؤرشف — للقراءة بس. رجّعه أول: /project unarchive {iid}",
              lang)


# Typed decisions close the decision cards too (CHAT-UX P1): "/project approve
# <id>" typed on WhatsApp removes the buttons from the Slack card.
_DECIDING_SUBS = ("approve", "change", "answer", "go")


def _typed_role_refusal(ctx: CommandContext, user: dict, sub: str, rest: str, lang: str) -> str:
    """CHAT-UX P1 follow-up: a typed decision runs the SAME workspace-role
    check as a card click (chat.actions.authorize — R8.9: the RACI A never
    above the global role). Only where decision cards are on, so tenants
    without cards (customers in Projects shadow) keep today's behaviour.
    '' = allowed / nothing to check."""
    try:
        from chat import cards as _cards  # noqa: PLC0415
        if not _cards.cards_enabled(ctx.tenant_id):
            return ""
        from initiatives import gates, raci, store  # noqa: PLC0415
        iid = (rest or "").split(" ", 1)[0].strip()
        if not iid:
            return ""
        dec = None
        if sub == "answer":
            parts = rest.split(" ", 2)
            if len(parts) >= 2 and parts[1].lstrip("#").isdigit():
                dec = store.get_decision(ctx.tenant_id, int(parts[1].lstrip("#")))
        else:
            dec = store.pending_charter(ctx.tenant_id, iid) or gates.pending_gate(
                ctx.tenant_id, iid)
        if not dec:
            return ""
        dtype = dec.get("decision_type") or "open_question"
        if raci.role_allows(user.get("role") or "", "A", dtype):
            return ""
        log.info("project_cmd_role_refused", sub=sub, tenant_id=ctx.tenant_id,
                 user_id=user.get("id"), decision_type=dtype)
        return _refusal("not_accountable", lang)
    except Exception as e:  # never block a command on the extra check
        log.debug("project_typed_role_check_failed", error=str(e)[:200])
        return ""


def _sweep_cards(tenant_id: str, rest: str) -> None:
    iid = (rest or "").split(" ", 1)[0].strip()
    if not iid:
        return
    try:
        from chat import actions as _chat_actions  # noqa: PLC0415
        _chat_actions.schedule_sweep(tenant_id, iid)
    except Exception as e:  # never break the command on a card refresh
        log.debug("project_card_sweep_failed", error=str(e)[:200])


# ── CHAT-UX P3: no ids needed — the project resolver (chat/resolver.py) ──
# Verbs whose argument is just the project (+ an optional keyword tail).
_REF_ONLY = ("show", "status", "resume", "plan", "raci", "code", "inventory", "review",
             "done-review", "approve", "go", "timeline", "handoff", "redraft", "unarchive")
# Verbs with a project then free text.
_REF_TEXT = ("change", "comment", "ask", "answer", "rename", "goal", "assign", "correct",
             "confirm", "reject", "attach", "kind", "repo", "notify", "pause",
             "cancel", "stop", "terminate", "archive", "discovery")
_REF_SUBS = _REF_ONLY + _REF_TEXT
# 2026-10-27 (owner): verbs that CHANGE a project — an ended (done / cancelled)
# project never ties with a live one of that name, and is never offered in a
# "which project?" picker while a live candidate exists.
_MUTATING = ("approve", "go", "change", "answer", "comment", "ask", "rename", "goal", "assign",
             "correct", "confirm", "reject", "attach", "kind", "repo", "notify", "pause",
             "cancel", "stop", "terminate", "resume", "redraft", "review", "done-review",
             "inventory", "discovery")
_REF_TAIL = re.compile(r"\s+((?:inventory|جرد|draft|redraft|جهز|جهّز|rerun|again|restart|replan|"
                       r"re-plan)\b.*)$",
                       re.I)


def _ui_on(ctx) -> bool:
    try:
        from chat import cards as _cards  # noqa: PLC0415
        return _cards.cards_enabled(ctx.tenant_id)
    except Exception as e:
        log.debug("project_ui_flag_failed", error=str(e)[:160])
        return False


def _ui_result(card: dict, lead: str = "") -> CommandResult:
    from chat import ui  # noqa: PLC0415
    text = "\n\n".join(x for x in (lead, ui.plain_text(card, numbered=False)) if x)
    return CommandResult.ok(text, payload={"ui": card, "lead": lead})


async def _menu_or_nl(ctx, user, sub, rest, lang) -> CommandResult:
    if not _ui_on(ctx):
        if sub == "menu":
            return CommandResult.ok(_t(USAGE_EN, USAGE_AR, lang))
        return CommandResult.not_found(_t(USAGE_EN, USAGE_AR, lang))
    from chat import ui  # noqa: PLC0415
    if sub == "menu" or not rest.strip():
        # 2026-10-26: ONE entry point — "/project" alone == "/projects" == "مشاريعي"
        # == "what's next": the Projects home card
        return await projects_home(ctx, user, lang)
    from chat import router  # noqa: PLC0415
    return await router.command_route(ctx, user, rest)


async def _resolve_ref(ctx, user, sub: str, rest: str, lang: str) -> tuple:
    """(rest with the project id first, None) or (rest, an early reply).
    Explicit 'ini_…' ids and tenants without cards: unchanged."""
    first = (rest or "").split(" ", 1)[0].strip()
    if first.startswith("ini_"):
        from chat import resolver  # noqa: PLC0415
        resolver.remember(ctx.tenant_id, user["id"], first)
        return rest, None
    if not _ui_on(ctx):
        return _resolve_ref_text(ctx, user, sub, rest, lang)
    from chat import resolver, ui  # noqa: PLC0415
    from initiatives import store  # noqa: PLC0415
    projects = (store.list_archived(ctx.tenant_id, limit=50) if sub == "unarchive"
                else store.list_for_tenant(ctx.tenant_id, limit=50))
    decide = sub in ("approve", "go", "change", "answer")
    live = sub in _MUTATING
    if sub in _REF_ONLY:
        m = _REF_TAIL.search(rest or "")
        ref, tail = ((rest[:m.start()], m.group(1)) if m else (rest, ""))
        ini, _t2 = resolver.split_leading_name(ref, projects, prefer_live=live)
        r = (resolver.Resolution("resolved", ini, [ini], 1.0, "name") if ini and not _t2 else
             resolver.resolve(ctx.tenant_id, user["id"], ref, intent=sub, projects=projects,
                              prefer_open_gate=decide))
    else:
        ini, tail = resolver.split_leading_name(rest, projects, prefer_live=live)
        tied = resolver.leading_name_ties(rest, projects, prefer_live=live) if not ini else []
        if ini:
            r = resolver.Resolution("resolved", ini, [ini], 1.0, "name")
        elif tied:   # two projects with that name: ask, never guess
            r = resolver.Resolution("ambiguous", None, tied, 1.0, "name")
            tail = resolver.strip_leading_name(rest, tied[0].get("name") or "")
        else:
            tail = rest
            r = resolver.resolve(ctx.tenant_id, user["id"], "", intent=sub, projects=projects,
                                 prefer_open_gate=decide)
    if live:
        r = _live_only(r)
    if r.status == "resolved":
        resolver.remember(ctx.tenant_id, user["id"], r.project["id"])
        return f"{r.project['id']} {tail}".strip(), None
    origin = ui.origin_from_ctx(ctx, lang)
    if r.status == "ambiguous" and r.candidates:
        return rest, _ui_result(ui.disambig_card(origin, r.candidates, "cmd", rest=tail, verb=sub))
    return rest, _ui_result(ui.menu_card(origin, not_found=True))


def _live_only(r):
    """Mutating commands: ended projects drop out of an ambiguous pick while a
    live one is there; one live candidate left → it (2026-10-27)."""
    from chat import resolver  # noqa: PLC0415
    if r.status != "ambiguous" or not r.candidates:
        return r
    live = [c for c in r.candidates if not resolver.is_done(c)]
    if len(live) == 1:
        return resolver.Resolution("resolved", live[0], live, r.score, r.via or "name")
    if live:
        return resolver.Resolution("ambiguous", None, live, r.score, r.via)
    return r


def _resolve_ref_text(ctx, user, sub: str, rest: str, lang: str) -> tuple:
    """Tenants without cards: project NAMES work too (2026-10-26 — messages
    never show ids any more); an ambiguous name answers with the choices as
    text, never a silent guess."""
    from chat import resolver  # noqa: PLC0415
    from initiatives import store  # noqa: PLC0415
    projects = (store.list_archived(ctx.tenant_id, limit=50) if sub == "unarchive"
                else store.list_for_tenant(ctx.tenant_id, limit=50))
    if sub in _REF_ONLY:
        m = _REF_TAIL.search(rest or "")
        ref, tail = ((rest[:m.start()], m.group(1)) if m else (rest, ""))
        r = resolver.resolve(ctx.tenant_id, user["id"], ref, intent=sub, projects=projects,
                             current="", open_gates=[])
    else:
        live = sub in _MUTATING
        ini, tail = resolver.split_leading_name(rest, projects, prefer_live=live)
        tied = resolver.leading_name_ties(rest, projects, prefer_live=live) if not ini else []
        r = (resolver.Resolution("resolved", ini, [ini], 1.0, "name") if ini else
             resolver.Resolution("ambiguous", None, tied, 1.0, "name") if tied else
             resolver.Resolution("none"))
    if sub in _MUTATING:
        r = _live_only(r)
    if r.status == "resolved" and r.via in ("name", "fuzzy", "id", "only"):
        return f"{r.project['id']} {tail}".strip(), None
    if r.status == "ambiguous" and r.candidates and (rest or "").strip():
        rows = "\n".join(f"• {c.get('name')} ({c.get('status')})" for c in r.candidates)
        return rest, CommandResult.ok(_t(f"Which project do you mean?\n{rows}",
                                         f"أيّا مشروع بتقصد؟\n{rows}", lang))
    return rest, None


cmd_project.sq_precheck = _precheck
cmd_project.sq_visible = _visible


async def projects_home(ctx: CommandContext, user: dict, lang: str) -> CommandResult:
    """The Projects home card (chat/guide_cards.home_card) in the user's language."""
    from chat import guide_cards, ui  # noqa: PLC0415
    from initiatives import guide  # noqa: PLC0415
    origin = ui.origin_from_ctx(ctx, guide.lang_for(ctx.tenant_id, user, fallback=lang))
    return _ui_result(guide_cards.home_card(origin, user))


@register_handler(
    name="projects",
    description="Your projects and what is waiting for you",
    scope="tenant_member",
)
async def cmd_projects(ctx: CommandContext, which: str = "") -> CommandResult:
    """`/projects` — an ALIAS of `/project` (owner 2026-10-26: one entry
    point): the same Projects home card. Hidden from /help. Was: (CHAT-UX P0).
    P3: the projects card (one button per project → its status) where
    decision cards are on; else = `/project list`. Archived projects are
    never listed; `/projects archived` lists only them (alembic 101)."""
    from commands.handlers.project_control import ARCHIVED_WORDS  # noqa: PLC0415
    if (which or "").strip().lower() in ARCHIVED_WORDS:
        return await cmd_project(ctx, "list archived")
    if _ui_on(ctx) and _visible(ctx):
        from chat import ui  # noqa: PLC0415
        from initiatives import store  # noqa: PLC0415
        u = store.get_user(ctx.user_id, ctx.tenant_id)
        if u:
            return await projects_home(ctx, u, _lang(which or ""))
    return await cmd_project(ctx, "list")


cmd_projects.sq_precheck = _precheck
# one entry point: /projects keeps working but /help only shows /project
cmd_projects.sq_visible = lambda ctx: False


def _refusal(err: str, lang: str) -> str:
    if err == "execution_started":
        return _t("⚠️ The project kind can't change once work has started.",
                  "⚠️ ما بينفع يتغيّر نوع المشروع بعد ما بلّش الشغل.", lang)
    if err == "already_paused":
        return _t("⏸️ This project is already paused — /project resume <project> continues it.",
                  "⏸️ هالمشروع موقّف أصلاً — /project resume <المشروع> بيكمّله.", lang)
    if err == "project_paused":
        return _t("⏸️ This project is paused — resume it first: /project resume <project>.",
                  "⏸️ هالمشروع موقّف — كمّله أول: /project resume <المشروع>.", lang)
    if err.startswith("not_paused:"):
        return _t(f"This project isn't paused (it is {err.split(':', 1)[1]}).",
                  f"هالمشروع مش موقّف (وضعه {err.split(':', 1)[1]}).", lang)
    if err == "project_archived":
        return _t("📦 This project is archived — read-only. Bring it back first: "
                  "/project unarchive <project>.",
                  "📦 هالمشروع مؤرشف — للقراءة بس. رجّعه أول: /project unarchive <المشروع>.",
                  lang)
    if err.startswith("archive_executing:"):
        return _t("⚠️ This project is still running, so it can't be archived. Stop it first "
                  "(/project stop <project>) or end it (/project terminate <project>), then "
                  "archive it.",
                  "⚠️ هالمشروع لسا شغّال، فما بينفع يتأرشف. وقّفه أول (/project stop <المشروع>) "
                  "أو أنهيه (/project terminate <المشروع>)، وبعدين أرشفه.", lang)
    if err.startswith(("not_pausable:", "not_cancellable:")):
        return _t(f"⚠️ A project that is {err.split(':', 1)[1]} can't be changed any more.",
                  f"⚠️ مشروع وضعه {err.split(':', 1)[1]} ما بينفع نغيّره.", lang)
    if err == "replan_needs_executing":
        return _t("⚠️ 'replan' is for a project that was paused while running — just "
                  "/project resume <project>.",
                  "⚠️ «replan» بس لمشروع توقّف وهو شغّال — استعمل /project resume <المشروع>.",
                  lang)
    if err == "brief_open":   # 2026-10-31: initiatives/discovery.py
        return _t("🔎 Discovery isn't finished — the Product Brief has to be approved before any "
                  "plan.",
                  "🔎 الاستكشاف ما خلص — لازم ينعتمد ملخّص المنتج قبل أي خطة.", lang)
    if err == "start_questions_open":   # 2026-10-29: initiatives/start_check.py
        return _t("🧭 Before the project sheet can be approved, a decision on the card is "
                  "needed (what already exists / one of your own rules). Answer it first.",
                  "🧭 قبل ما تنعتمد ورقة المشروع في قرار عالكرت لازم ينحسم (الموجود أصلاً / "
                  "قاعدة من قواعدك). جاوبه أول.", lang)
    if err == "plan_drops_open":   # 2026-10-29: initiatives/plan_diff.py
        return _t("🧾 The new plan dropped things the earlier plan had — decide on the card "
                  "what to keep and what to drop first; then the plan can be approved.",
                  "🧾 الخطة الجديدة طيّرت شغلات كانت بالخطة قبلها — قرّر عالكرت شو منرجّع وشو "
                  "منشيل أول، وبعدها بتنعتمد الخطة.", lang)
    if err == "focus_undecided":   # 2026-10-29: initiatives/inventory_focus.py
        return _t("🎯 The key items of the inventory still need a decision each before the "
                  "review can close.",
                  "🎯 أهم أجزاء الجرد لسا بدها قرارك على كل واحد قبل ما تتسكّر المراجعة.", lang)
    if err == "questions_open":   # 2026-10-27: no ids, no typed command
        return _t("🏗️ A few questions still need your answer before the plan — one at a time. "
                  "You'll get the plan right after the last one.",
                  "🏗️ في أسئلة لسا بدها جوابك قبل الخطة — سؤال سؤال. بتوصلك الخطة مباشرة بعد "
                  "آخر واحد.", lang)
    if err == "not_accountable":
        return _t("⚠️ Your role can't be the decision-maker here. Ask your workspace owner or "
                  "an admin to do this; you can be added to the project as a contributor.",
                  "⚠️ دورك ما بيسمح تكون صاحب القرار هون. اطلب من صاحب المساحة أو أدمن "
                  "يعملها؛ وفيك تنضاف للمشروع كمساهم.", lang)
    return "⚠️ " + err


def _ini_or_404(ctx, ref: str) -> dict:
    from initiatives import store  # noqa: PLC0415
    iid = (ref or "").split(" ", 1)[0].strip()
    ini = store.get(ctx.tenant_id, iid) if iid else None
    if not ini:
        raise NotFound(iid or "project")
    return ini


async def _bg(coro, what: str) -> None:
    try:
        await coro
    except Exception as e:  # never crash the dispatcher on a bg failure
        log.warning("project_cmd_bg_failed", what=what, error=str(e)[:300])


def _phone_and_ws(ctx) -> tuple[str, str]:
    # Slack sessions are keyed by the SquadCode user id (2026-05-11: per
    # channel, per tenant) — the kickoff chat must open where the user's
    # Slack DM replies land, also for a real slash command (CHAT-UX P3).
    from channels.registry import session_key  # noqa: PLC0415
    from commands.handlers.analysis import _resolve_phone  # noqa: PLC0415
    from initiatives import store  # noqa: PLC0415
    phone = session_key(ctx.channel, ctx.user_id, _resolve_phone(ctx) or ctx.channel_user_id)
    repos = store.tenant_repos(ctx.tenant_id)
    return phone, (repos[0]["workspace_id"] if repos else "")


async def _start_kickoff(ctx, user, ini, lang, resume=False) -> None:
    from initiatives import kickoff  # noqa: PLC0415
    from shared import wa_send  # noqa: PLC0415
    phone, ws = _phone_and_ws(ctx)
    await kickoff.start(tenant_id=ctx.tenant_id, user=user, initiative=ini, phone=phone,
                        workspace_id=ws, channel=ctx.channel,
                        chat_id=ctx.channel_chat_id or ctx.channel_user_id, wa_send=wa_send,
                        lang=lang, resume=resume)


async def _new(ctx, user, rest, lang) -> CommandResult:
    p = parse_new(rest)
    if not p["name"]:
        if _ui_on(ctx):
            from chat import ui  # noqa: PLC0415
            return _ui_result(ui.menu_card(ui.origin_from_ctx(ctx, lang)))
        return CommandResult.ok(_t("Usage: /project new <name>: <goal>",
                                   "الاستخدام: /project new <الاسم>: <الهدف>", lang))
    if _ui_on(ctx):
        # CHAT-UX P3: no kind keyword needed (repo has code → continuation,
        # empty repo / no repo → new, unknown → ask), repos optional (asked
        # with buttons), GitHub names accepted.
        from chat import ui  # noqa: PLC0415
        origin = ui.origin_from_ctx(ctx, lang)
        out = await ui.proceed_new(origin, user, {
            "name": p["name"], "goal": p["goal"],
            "repos": p["repos"] or None, "kind": p["kind"] if kind_explicit(rest) else ""})
        return CommandResult.ok(out, payload={"presented": True})
    return await _create(ctx, user, p, lang)


async def _create(ctx, user, p: dict, lang: str) -> CommandResult:
    from initiatives import discovery as _disc  # noqa: PLC0415
    from initiatives import store  # noqa: PLC0415
    # 2026-10-31: '--quick' (or «تخطّى الاستكشاف» in the request) = no Discovery stage
    name, q1 = _disc.strip_quick(p.get("name") or "")
    goal, q2 = _disc.strip_quick(p.get("goal") or "")
    quick = bool(p.get("quick") or q1 or q2 or _disc.SKIP_WORDS_RX.search(goal or ""))
    p = {**p, "name": name or p.get("name") or "", "goal": goal}
    if (ctx.meta or {}).get("via") != "chat_ui" and not p.get("force"):
        clash = _name_clash_text(ctx, p, lang)
        if clash:
            return CommandResult.ok(clash)
    ini = store.create(tenant_id=ctx.tenant_id, name=p["name"], kind=p["kind"], creator=user,
                       goal=p["goal"], repo_refs=p["repos"])
    ini["charter_json"] = {}
    if quick:
        from initiatives import discovery_flow  # noqa: PLC0415
        discovery_flow.mark_quick(ctx.tenant_id, ini["id"], reason="quick")
        ini["charter_json"] = {"discovery": {"quick": True, "stage": "skipped"}}
    if p.get("restart_from"):
        _seed_restart(ctx, user, ini, p, lang)
    asyncio.create_task(_bg(_start_kickoff(ctx, user, ini, lang), "kickoff_start"))
    text = _t(f"✅ Project “{ini['name']}” created. Starting the kickoff…",
              f"✅ انعمل مشروع «{ini['name']}». عم يبلّش نقاش البداية…", lang)
    if p["kind"] == "new" and not p["repos"] and (ctx.meta or {}).get("via") != "chat_ui":
        from chat import ui  # noqa: PLC0415 — Phase 5: the repo comes after the sheet
        hint = ui.greenfield_hint(ui.origin_from_ctx(ctx, lang), ini["id"])
        text = "\n".join(x for x in (text, hint) if x)
    return CommandResult.ok(text, payload={"initiative_id": ini["id"]})


def _seed_restart(ctx, user: dict, ini: dict, p: dict, lang: str) -> None:
    """➕ Start again from an ended project: the kickoff starts with the old
    project's answers, and both decision logs link the two. Never raises."""
    try:
        from initiatives import guide, store  # noqa: PLC0415
        old = store.get(ctx.tenant_id, p["restart_from"])
        if not old:
            return
        seed = guide.restart_seed(old, kind=p["kind"], lang=lang, has_repos=bool(p["repos"]))
        store.save_kickoff(ctx.tenant_id, ini["id"], seed)
        ini["charter_json"] = {"kickoff": seed}
        guide.link_restart(ctx.tenant_id, ini, old, user,
                           seeded=[k for k in guide._SEED_KEYS if seed.get(k)])
    except Exception as e:  # the project still starts, just without the old answers
        log.warning("project_restart_seed_failed", error=str(e)[:200])


def _name_clash_text(ctx, p: dict, lang: str) -> str:
    """Typed '/project new X' (no cards) when X already exists — the choices
    as text ('' = no clash). The card path asks with buttons (chat/guide_cards)."""
    try:
        from initiatives import guide  # noqa: PLC0415
        hits = guide.similar_projects(ctx.tenant_id, p.get("name") or "")
    except Exception as e:
        log.debug("project_new_clash_check_failed", error=str(e)[:160])
        return ""
    if not hits:
        return ""
    old = hits[0]
    nm = old.get("name") or ""
    return _t(f"📁 You already have a project called “{nm}” ({old.get('status')}). "
              f"Continue it: /project resume {nm} · or pick another name: /project new "
              "<another name>: <goal> · or replace it: end it with /project terminate "
              f"{nm}, then /project archive {nm}.",
              f"📁 عندك مشروع اسمه «{nm}» ({old.get('status')}). كمّل فيه: /project resume "
              f"{nm} · أو اختار اسم تاني: /project new <اسم تاني>: <الهدف> · أو استبدله: "
              f"أنهيه بـ /project terminate {nm}، وبعدين /project archive {nm}.", lang)


async def _list(ctx, user, rest, lang) -> CommandResult:
    from commands.handlers import project_control  # noqa: PLC0415
    from initiatives import store  # noqa: PLC0415
    if (rest or "").strip().lower() in project_control.ARCHIVED_WORDS:
        return project_control.archived_cmd(ctx, lang)
    rows = store.list_for_tenant(ctx.tenant_id)
    if not rows:
        return CommandResult.ok(_t("No projects yet. Start one: /project new <name>: <goal>",
                                   "ما في مشاريع لسا. ابدأ واحد: /project new <الاسم>: <الهدف>",
                                   lang))
    lines = [f"• {r['id']} — {r['name']} ({r['status']}, v{r['charter_version']})" for r in rows]
    return CommandResult.ok("\n".join(lines))


async def _show(ctx, user, rest, lang) -> CommandResult:
    from initiatives import charter as ch  # noqa: PLC0415
    from initiatives import store  # noqa: PLC0415
    from initiatives.notify import is_plain_audience  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    if rest.split()[1:2] in (["inventory"], ["جرد"]):
        return _show_inventory(ctx, user, ini, rest, lang)
    versions = (ini.get("charter_json") or {}).get("versions") or []
    cell = store.resolve_cell(ctx.tenant_id, "initiative", ini["id"], "charter_approval")
    a = store.get_user(cell.get("A") or "", ctx.tenant_id) or {}
    head = _t(f"📁 {ini['name']} — status: {ini['status']}. Decides: {a.get('name') or '—'}",
              f"📁 {ini['name']} — الحالة: {ini['status']}. صاحب القرار: {a.get('name') or '—'}",
              lang)
    if ini.get("status") in ("executing", "done"):  # Phase 3: customers see "next goal" (R2.4)
        from initiatives import plan as pl  # noqa: PLC0415
        from initiatives import plan_store  # noqa: PLC0415
        ms = plan_store.tree(ctx.tenant_id, ini["id"])
        nxt = plan_store.next_milestone(ms)
        specs = (nxt or {}).get("specs") or []
        head += "\n" + pl.next_goal_text(nxt, sum(1 for s in specs
                                                  if s.get("status") in plan_store.DONE),
                                         len(specs), lang)
    if not versions:
        return CommandResult.ok(head + "\n" + _t("No project sheet yet — /project resume "
                                                 + ini["id"], "لسا ما في ورقة مشروع — "
                                                 "/project resume " + ini["id"], lang))
    body = ch.render(versions[-1], lang, technical=not is_plain_audience(user))
    return CommandResult.ok(head + "\n\n" + body)


async def _resume(ctx, user, rest, lang) -> CommandResult:
    ini = _ini_or_404(ctx, rest)
    if ini["status"] == "paused":  # 2026-10-26: un-pause (project_control.py)
        from commands.handlers.project_control import resume_paused  # noqa: PLC0415
        return await resume_paused(ctx, user, ini, rest, lang)
    if ini["status"] not in ("draft", "kickoff"):
        raise InvalidState(_t("the kickoff for this project is finished",
                              "نقاش البداية لهالمشروع خلص", lang))
    asyncio.create_task(_bg(_start_kickoff(ctx, user, ini, lang, resume=True), "kickoff_resume"))
    return CommandResult.ok(_t("↩️ Picking up where it left off…", "↩️ عم كمّل من وين وقف الشغل…",
                               lang))


async def _approve(ctx, user, rest, lang) -> CommandResult:
    from initiatives import approvals, kickoff, store  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    # 2026-10-31: the Product Brief / the next phase (initiatives/discovery_flow.py)
    from initiatives import discovery_flow  # noqa: PLC0415
    if discovery_flow.pending_brief(ctx.tenant_id, ini["id"]):
        return CommandResult.ok(await discovery_flow.approve_brief(ctx.tenant_id, ini, user, lang))
    if discovery_flow.pending_phase(ctx.tenant_id, ini["id"]):
        return CommandResult.ok(await discovery_flow.start_next_phase(ctx.tenant_id, ini, user,
                                                                      lang))
    pending = store.pending_charter(ctx.tenant_id, ini["id"])
    if not pending:
        from initiatives import gates  # noqa: PLC0415 — Phase 3 gates (plan/check-in/done)
        msg = await gates.approve(ctx.tenant_id, ini, user, lang,  # «… attested»
                                  attested=__import__("v2.done_honesty", fromlist=["_"]).is_attest(rest))
        return CommandResult.ok(msg or _t("Nothing is waiting for approval on this project.",
                                          "ما في شي مستني اعتماد بهالمشروع.", lang))
    res = store.decide_charter(tenant_id=ctx.tenant_id, initiative_id=ini["id"],
                               decision_id=pending["id"], user_id=user["id"], approve=True)
    state = (ini.get("charter_json") or {}).get("kickoff") or {}
    if state:
        state["stage"] = "approved"
        store.save_kickoff(ctx.tenant_id, ini["id"], state)
    asyncio.create_task(_bg(approvals.inform_after(
        tenant_id=ctx.tenant_id, initiative=ini, decision_id=pending["id"],
        decider_id=user["id"], approved=True, lang=lang), "inform_after"))
    return CommandResult.ok(kickoff.approved_text(ini, res, lang))


async def _change(ctx, user, rest, lang) -> CommandResult:
    from initiatives import store  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    note = rest.split(" ", 1)[1].strip() if " " in rest else ""
    if not note:
        return await _change_ask(ctx, user, ini, lang)
    if __import__("initiatives.pr_triage", fromlist=["_"]).is_cleanup_phrase(note):   # «نضّف»
        from commands.handlers.prs import triage_result  # noqa: PLC0415 — 2026-11-01
        return await triage_result(ctx, user, lang, initiative_id=ini["id"])
    # 2026-10-31: ✏️ on the Product Brief (or "change the brief first" on a phase demo)
    from initiatives import discovery_flow  # noqa: PLC0415
    if discovery_flow.pending_brief(ctx.tenant_id, ini["id"]):
        from commands.handlers.project_clarify import maybe_clarify  # noqa: PLC0415
        res = await maybe_clarify(ctx, user, ini, discovery_flow.pending_brief(
            ctx.tenant_id, ini["id"]), note, lang, "change")
        if res is not None:
            return res
        return CommandResult.ok(await discovery_flow.change_brief(ctx.tenant_id, ini, user, note,
                                                                  lang))
    if discovery_flow.pending_phase(ctx.tenant_id, ini["id"]):
        return CommandResult.ok(await discovery_flow.revise_for_phase(ctx.tenant_id, ini, user,
                                                                      note, lang))
    # 2026-10-27 owner: "/project change <project> <topic>" reopens an APPROVED
    # decision (initiatives/decision_change.py) — explicitly ("قرار …" / "decision …"),
    # or when nothing waits at a gate and the words name a decided topic
    # 2026-11-02: 🗑️ احذفهم on the goal card writes its own cleanup note — never a
    # question back / a decision reopen (initiatives/dead_review.py)
    if (getattr(ctx, "meta", None) or {}).get("key") != "dead_rm":
        res = await _change_decision(ctx, user, ini, note, lang)
        if res is not None:
            return res
        # 2026-10-26: a question about the sheet / plan is answered, not redrafted
        from commands.handlers.project_clarify import gate_decision, maybe_clarify  # noqa: PLC0415
        res = await maybe_clarify(ctx, user, ini, gate_decision(ctx.tenant_id, ini["id"]), note,
                                  lang, "change")
        if res is not None:
            return res
    pending = store.pending_charter(ctx.tenant_id, ini["id"])
    if not pending:
        from initiatives import gates  # noqa: PLC0415 — Phase 3 gates (plan/check-in/done)
        msg = await gates.change(ctx.tenant_id, ini, user, note, lang)
        if msg:
            return CommandResult.ok(msg)
    if not pending or not store.may_decide(pending, user["id"]):
        return CommandResult.ok(_t("Only the decision-maker can change a sheet waiting for "
                                   "approval. Use /project comment to add a note.",
                                   "بس صاحب القرار بقدر يعدّل ورقة مستنية اعتماد. استعمل "
                                   "/project comment لتضيف ملاحظة.", lang))
    asyncio.create_task(_bg(_apply_change(ctx, user, ini, note, lang), "change"))
    return CommandResult.ok(_t("✏️ Noted — preparing the next version…",
                               "✏️ تمام — عم جهّز النسخة الجاية…", lang))


async def _change_ask(ctx, user, ini, lang) -> CommandResult:
    """'/project change <project>' with nothing after the name: the approved
    decisions to pick from (🔁 card) when nothing waits at a gate, else ONE
    question in words — never a typed command template (2026-10-27)."""
    from initiatives import gates, store  # noqa: PLC0415
    name = ini.get("name") or ""
    try:
        from initiatives import control  # noqa: PLC0415
        from initiatives import decision_change as dc  # noqa: PLC0415
        waiting = (store.pending_charter(ctx.tenant_id, ini["id"])
                   or gates.pending_gate(ctx.tenant_id, ini["id"]))
        items = [] if waiting else dc.changeable(ctx.tenant_id, ini["id"])
        if items and _ui_on(ctx) and control.may_control(ctx.tenant_id, ini, user):
            from chat import ui  # noqa: PLC0415
            return _ui_result(dc.pick_card(ui.origin_from_ctx(ctx, lang), ini, items))
    except Exception as e:  # the question below still works
        log.warning("project_change_ask_failed", tenant_id=ctx.tenant_id, error=str(e)[:160])
    return CommandResult.ok(_t(f"What would you like to change in “{name}”? Tell me in a "
                               "sentence — a decision (e.g. “the database”) or the plan.",
                               f"شو بدك تغيّر بـ«{name}»؟ قلّي بجملة — قرار (مثلاً «قاعدة "
                               "البيانات») أو شي بالخطة.", lang))


async def _change_decision(ctx, user, ini, note, lang) -> Optional[CommandResult]:
    """None = not a decision change (the gate's change runs as before)."""
    from initiatives import decision_change as dc  # noqa: PLC0415
    from initiatives import gates, store  # noqa: PLC0415
    explicit, topic = dc.wants_decision(note)
    if not explicit and (store.pending_charter(ctx.tenant_id, ini["id"])
                         or gates.pending_gate(ctx.tenant_id, ini["id"])):
        return None
    items = dc.changeable(ctx.tenant_id, ini["id"])
    hits = dc.match(items, topic)
    if not explicit and not hits:
        return None
    if len(hits) == 1:
        try:
            res = await dc.reopen(ctx.tenant_id, ini, hits[0]["id"], user, source="command",
                                  lang=lang)
        except store.StoreError as e:
            log.info("project_decision_reopen_refused", tenant_id=ctx.tenant_id,
                     error=str(e)[:80])
            return CommandResult.ok(dc.refusal_text(str(e), lang) or _refusal(str(e), lang))
        _sweep_cards(ctx.tenant_id, ini["id"])
        return CommandResult.ok(dc.reopened_text(ini, res, lang))
    if not items:
        return CommandResult.ok(_t("There's no approved decision to change yet.",
                                   "ما في قرار معتمد لنغيّره لسّا.", lang))
    from initiatives import control  # noqa: PLC0415
    if not control.may_control(ctx.tenant_id, ini, user):
        return CommandResult.ok(_refusal("not_accountable", lang))
    pool = hits or items
    if _ui_on(ctx):
        from chat import ui  # noqa: PLC0415
        return _ui_result(dc.pick_card(ui.origin_from_ctx(ctx, lang), ini, pool))
    rows = "\n".join(f"• {dc.label_of(i, lang)}: {i['text'][:90]}" for i in pool[:dc.MAX_PICK])
    return CommandResult.ok(_t(f"Which decision?\n{rows}", f"أيّا قرار؟\n{rows}", lang))


async def _apply_change(ctx, user, ini, note, lang) -> None:
    from initiatives import kickoff  # noqa: PLC0415
    from shared import wa_send  # noqa: PLC0415
    phone, _ws = _phone_and_ws(ctx)
    await kickoff.apply_change(ini=ini, user=user, text=note, lang=lang, phone=phone,
                               channel=ctx.channel,
                               chat_id=ctx.channel_chat_id or ctx.channel_user_id,
                               wa_send=wa_send)


async def _discovery(ctx, user, rest, lang) -> CommandResult:
    """/project discovery <project> [show | skip | next] — 2026-10-31."""
    from initiatives import discovery as D  # noqa: PLC0415
    from initiatives import discovery_flow  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    words = rest.split(" ", 1)[1].strip().lower() if " " in rest else "show"
    if words.startswith(("skip", "تخط", "تخطى", "تخطّى")):
        return CommandResult.ok(await discovery_flow.skip(ctx.tenant_id, ini, user,
                                                          reason="command", lang=lang))
    if words.startswith(("next", "الجاية", "التالية")):
        msg = await discovery_flow.start_next_phase(ctx.tenant_id, ini, user, lang)
        return CommandResult.ok(msg or _t("No next phase is waiting.", "ما في مرحلة جاية ناطرة.",
                                          lang))
    st = D.state_of(ini)
    if not st:
        return CommandResult.ok(_t("This project has no Discovery stage.",
                                   "هالمشروع ما فيه مرحلة استكشاف.", lang))
    return CommandResult.ok(discovery_flow.render_full(st, lang) + "\n\n🔗 "
                            + D.portal_link(ini["id"]))


async def _comment(ctx, user, rest, lang) -> CommandResult:
    from initiatives import kickoff_state as ks  # noqa: PLC0415
    from initiatives import store  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    note = rest.split(" ", 1)[1].strip() if " " in rest else ""
    if not note:
        return CommandResult.ok("/project comment <id> <note>")
    state = (ini.get("charter_json") or {}).get("kickoff") or {}
    ks.add_turn(state, "consult", note, user["id"])
    store.save_kickoff(ctx.tenant_id, ini["id"], state)
    pending = store.pending_charter(ctx.tenant_id, ini["id"])
    if pending:
        comments = list((pending.get("raci_snapshot") or {}).get("comments") or [])
        comments.append({"user_id": user["id"], "text": note[:1000], "at": ks.now_iso()})
        store.update_snapshot(ctx.tenant_id, pending["id"], {"comments": comments[-30:]})
    return CommandResult.ok(_t("📝 Thanks — your note is attached for the decision-maker.",
                               "📝 شكراً — ملاحظتك انضافت لصاحب القرار.", lang))


async def _raci(ctx, user, rest, lang) -> CommandResult:
    from initiatives import raci, store  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    names: dict = {}
    lines = [_t(f"Who decides — {ini['name']}:", f"مين بيقرر — {ini['name']}:", lang)]
    for dtype in raci.DECISION_TYPES:
        cell = store.resolve_cell(ctx.tenant_id, "initiative", ini["id"], dtype)
        for uid in [cell.get("A")] + cell["C"] + cell["I"]:
            if uid and uid not in names:
                names[uid] = (store.get_user(uid, ctx.tenant_id) or {}).get("name") or uid
        lines.append(f"• {dtype}: A={names.get(cell.get('A'), '—')}; R=Squad; "
                     f"C={', '.join(names.get(u, u) for u in cell['C']) or '—'}; "
                     f"I={', '.join(names.get(u, u) for u in cell['I']) or '—'}")
    return CommandResult.ok("\n".join(lines))


async def _assign(ctx, user, rest, lang) -> CommandResult:
    # Phase 4 (R8.8): '<role> <person>' or '<person> <role>'; role A /
    # accountable = the owner template AND the A moves (takeover). The swap
    # is logged (decision 'handoff') and the new person gets the brief.
    from initiatives import handoff, raci, store  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    parsed = handoff.parse_assign(rest.split(" ", 1)[1] if " " in rest.strip() else "")
    if not parsed:
        return CommandResult.ok("/project assign <id> <owner|lead|contributor|viewer|A> "
                                "<email|user id>")
    cell = store.resolve_cell(ctx.tenant_id, "initiative", ini["id"], "charter_approval")
    from identity.permissions import ROLE_PERMISSIONS  # noqa: PLC0415
    if cell.get("A") != user["id"] and "assign_roles" not in ROLE_PERMISSIONS.get(
            user.get("role") or "", ()):
        return CommandResult.ok(_refusal("not_accountable", lang))
    who = parsed["who"]
    target = store.find_user(ctx.tenant_id, who)
    if not target:
        raise NotFound(who)
    template = parsed["template"]
    try:
        res = await handoff.assign(tenant_id=ctx.tenant_id, ini=ini, actor=user, target=target,
                                   template=template, replace_a=parsed["replace_a"], lang=lang,
                                   source=(getattr(ctx, "meta", None) or {}).get("via")
                                   or "command")
        plan = res["plan"]
    except raci.RaciError as e:
        log.info("project_assign_refused", initiative_id=ini["id"], error=str(e))
        return CommandResult.ok(_t("⚠️ That would leave a decision without exactly one "
                                   "decision-maker.", "⚠️ هالشي بيخلّي قرار بدون صاحب قرار "
                                   "واحد بالضبط.", lang))
    moved = sum(1 for n in plan.notes if "A moves" in n)
    brief = res.get("brief") or {}
    sent = (_t(" I sent them the handoff brief.", " بعتتلّه ملخّص الاستلام.", lang)
            if brief.get("sent") else "")
    return CommandResult.ok(_t(f"✅ {target.get('name') or who} is now {template} "
                               f"on {ini['name']}" + (f" ({moved} decision(s) moved to them)"
                                                      if moved else "") + "." + sent,
                               f"✅ {target.get('name') or who} صار {template} بـ"
                               f"{ini['name']}." + sent, lang))


async def _edit(ctx, user, rest, lang, field: str) -> CommandResult:
    from initiatives import store  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    value = rest.split(" ", 1)[1].strip() if " " in rest else ""
    if not value:
        return CommandResult.ok(f"/project {field if field == 'goal' else 'rename'} <id> <text>")
    if not store.can_edit(ctx.tenant_id, ini["id"], user):
        return CommandResult.ok(_refusal("not_accountable", lang))
    store.update_fields(tenant_id=ctx.tenant_id, initiative_id=ini["id"],
                        **{field: value[:200] if field == "name" else value})
    return CommandResult.ok(_t("✅ Updated.", "✅ تم التعديل.", lang))


async def _rename(ctx, user, rest, lang) -> CommandResult:
    """/project rename <project> <new name> — A-only, logged in the decision log
    (initiatives/rename.py, 2026-10-26; was owner/lead with no log)."""
    from initiatives import rename, store  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    value = rest.split(" ", 1)[1].strip() if " " in rest else ""
    if not value:
        return CommandResult.ok(rename.refusal("empty_name", lang))
    try:
        res = rename.rename(tenant_id=ctx.tenant_id, initiative_id=ini["id"], new_name=value,
                            user=user, source="command")
    except store.StoreError as e:
        log.info("project_rename_refused", tenant_id=ctx.tenant_id, initiative_id=ini["id"],
                 error=str(e)[:80])
        return CommandResult.ok(rename.refusal(str(e), lang))
    return CommandResult.ok(rename.done_text(res, lang))


async def _goal(ctx, user, rest, lang) -> CommandResult:
    return await _edit(ctx, user, rest, lang, "goal")


async def _ask(ctx, user, rest, lang) -> CommandResult:
    from initiatives import approvals  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    q = rest.split(" ", 1)[1].strip() if " " in rest else ""
    if not q:
        return CommandResult.ok("/project ask <id> <question>")
    did = await approvals.ask_open_question(tenant_id=ctx.tenant_id, initiative=ini,
                                            question=q, asked_by=user["id"], lang=lang)
    return CommandResult.ok(_t(f"❓ Logged as open question #{did} and sent to the "
                               "decision-maker.", f"❓ انسجل كسؤال مفتوح #{did} وانبعت لصاحب "
                               "القرار.", lang))


async def _answer(ctx, user, rest, lang) -> CommandResult:
    from initiatives import store  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    parts = rest.split(" ", 2)
    if len(parts) < 3 or not parts[1].lstrip("#").isdigit():
        return CommandResult.ok("/project answer <id> <decision#> <answer>")
    # 2026-10-26: a question back ("why …?", "ليش …؟") is answered, never saved
    from commands.handlers.project_clarify import maybe_clarify  # noqa: PLC0415
    res = await maybe_clarify(ctx, user, ini, store.get_decision(
        ctx.tenant_id, int(parts[1].lstrip("#"))), parts[2].strip(), lang, "answer")
    if res is not None:
        return res
    store.answer_question(tenant_id=ctx.tenant_id, initiative_id=ini["id"],
                          decision_id=int(parts[1].lstrip("#")), user_id=user["id"],
                          answer=parts[2].strip())
    return CommandResult.ok(_t("✅ Answer saved as a decision.", "✅ انحفظ جوابك كقرار.", lang))


def _show_inventory(ctx, user, ini, rest, lang) -> CommandResult:
    from initiatives import corrections  # noqa: PLC0415
    from initiatives import inventory_report as rep  # noqa: PLC0415
    from initiatives import inventory_store as istore  # noqa: PLC0415
    from initiatives.notify import is_plain_audience  # noqa: PLC0415
    parts = rest.split()
    tech_page = None
    if len(parts) > 2 and parts[2].lower() in ("tech", "technical", "تقني"):
        tech_page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1
        parts = parts[:2]
    version = int(parts[2].lstrip("v")) if len(parts) > 2 and parts[2].lstrip("v").isdigit() \
        else None
    run, report = corrections.overlaid_report(ctx.tenant_id, ini["id"], version)
    if not run or not report:
        running = istore.running_run(ctx.tenant_id, ini["id"])
        return CommandResult.ok(_t(
            "The inventory is still running — I'll tell you when it's ready." if running else
            f"No inventory yet. Start it: /project inventory {ini['id']}",
            "الجرد لسا شغّال — رح خبّرك لما يجهز." if running else
            f"ما في جرد لسا. ابدأه: /project inventory {ini['id']}", lang))
    if lang.startswith("ar") and report.get("capability_label_ar"):
        report["capability_label"] = report["capability_label_ar"]
    technical = not is_plain_audience(user)
    if tech_page is None and version is None and _ui_on(ctx):
        # 2026-10-26: a readable, paginated card + "⬅️ Back to next step"
        from chat import guide_cards, ui  # noqa: PLC0415
        return _ui_result(guide_cards.page_card(ui.origin_from_ctx(ctx, lang), user, ini,
                                                "inventory"))
    if tech_page is not None:
        if not technical:
            return CommandResult.ok(rep.render_plain(report, lang))
        return CommandResult.ok(rep.render_tech_page(report, tech_page))
    return CommandResult.ok(rep.render(report, technical=technical, lang=lang))


def _may_run_inventory(ctx, user, ini) -> bool:
    from identity.permissions import ROLE_PERMISSIONS  # noqa: PLC0415
    from initiatives import store  # noqa: PLC0415
    cell = store.resolve_cell(ctx.tenant_id, "initiative", ini["id"], "charter_approval")
    return (cell.get("A") == user["id"]
            or bool(store.user_templates(ctx.tenant_id, ini["id"], user["id"])
                    & {"owner", "lead"})
            or "assign_roles" in ROLE_PERMISSIONS.get(user.get("role") or "", ()))


async def _inventory(ctx, user, rest, lang) -> CommandResult:
    from initiatives import inventory  # noqa: PLC0415
    from initiatives import inventory_store as istore  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    if ini.get("kind") != "continuation":
        return CommandResult.ok(_t("An inventory is only for projects that continue existing "
                                   "work.", "الجرد بس للمشاريع اللي بتكمّل على شغل موجود.", lang))
    if ini.get("status") in ("draft", "kickoff"):
        return CommandResult.ok(_t("Approve the project sheet first — the inventory starts "
                                   "right after.", "اعتمد ورقة المشروع أول — الجرد بيبلّش "
                                   "بعدها مباشرة.", lang))
    if not _may_run_inventory(ctx, user, ini):
        return CommandResult.ok(_refusal("not_accountable", lang))
    if istore.running_run(ctx.tenant_id, ini["id"]):
        return CommandResult.ok(_t("The inventory is already running — I'll tell you when it's "
                                   "ready.", "الجرد شغّال هلّق — رح خبّرك لما يجهز.", lang))
    rerun = "rerun" in rest.split()[1:] or "اعادة" in rest or "إعادة" in rest
    job = inventory.schedule(tenant_id=ctx.tenant_id, initiative_id=ini["id"],
                             trigger="rerun" if rerun else "manual", requested_by=user["id"])
    if not job:
        return CommandResult.ok(_t("⚠️ I couldn't start the inventory right now — try again "
                                   "in a minute.", "⚠️ ما قدرت بلّش الجرد هلّق — جرّب كمان "
                                   "دقيقة.", lang))
    return CommandResult.ok(_t("🔎 Taking stock of what already exists in your code — I'll "
                               f"message you when it's ready (/project show {ini['id']} "
                               "inventory).", "🔎 عم جرد الموجود بكودك — رح بعتلك لما يجهز "
                               f"(/project show {ini['id']} inventory).", lang))


# ── Phase 2b: the second discussion, corrections, code map ──────────────

async def _review(ctx, user, rest, lang) -> CommandResult:
    from initiatives import review  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    tail = rest.split(" ", 1)[1].strip() if " " in rest else ""
    if tail and tail.lower() not in ("restart", "again", "من الأول"):
        msgs = await review.handle(tenant_id=ctx.tenant_id, user=user, ini=ini, text=tail,
                                   lang=lang)
    else:
        msgs = await review.open_chat(ctx=ctx, user=user, ini=ini, lang=lang,
                                      restart=bool(tail))
    return CommandResult.ok("\n\n".join(msgs))


async def _correct(ctx, user, rest, lang) -> CommandResult:
    from initiatives import corrections, review  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    parts = rest.split(" ", 3)
    usage = (f"/project correct {ini['id']} <#n|c<N>|provider|path> "
             "<exclude|include|alive|dead|partial|keep|primary N|note> [note]")
    if len(parts) < 3:
        return CommandResult.ok(usage)
    run, report = corrections.overlaid_report(ctx.tenant_id, ini["id"])
    if not report:
        return CommandResult.ok(_t("No inventory yet.", "ما في جرد لسا.", lang))
    corr, err = review.build_correction(parts[1], parts[2], parts[3].strip() if len(parts) > 3
                                        else "", report, review.load_state(ini))
    if not corr:
        msg = {"verb": usage,
               "not_found": _t(f"I couldn't find '{parts[1]}' in the inventory.",
                               f"ما لقيت «{parts[1]}» بالجرد.", lang) + "\n" + usage,
               "too_many": _t(f"'{parts[1]}' matches too many parts — be more specific.",
                              f"«{parts[1]}» بيطابق أجزاء كتير — حدّد أكتر.", lang)}
        return CommandResult.ok(msg.get(err or "verb", usage))
    is_a = corrections.is_accountable(ctx.tenant_id, ini["id"], user["id"])
    ids = corrections.record(tenant_id=ctx.tenant_id, initiative_id=ini["id"], corrections=[corr],
                             actor_id=user["id"], source="review:command", active=is_a,
                             report=report)
    label = corr["label_ar"] if lang.startswith("ar") else corr["label_en"]
    if is_a:
        return CommandResult.ok(_t(f"✅ Saved as decision #{ids[0]}: {label}",
                                   f"✅ انحفظ كقرار #{ids[0]}: {label}", lang))
    await review._ask_a(ctx.tenant_id, ini, ids, [corr], lang)
    return CommandResult.ok(_t(f"📝 Proposed (#{ids[0]}): {label} — waiting for the "
                               "decision-maker to confirm.",
                               f"📝 اقتراح (#{ids[0]}): {label} — مستني صاحب القرار يأكده.", lang))


async def _confirm(ctx, user, rest, lang, approve: bool = True) -> CommandResult:
    from initiatives import corrections, review  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    ids = [int(x.lstrip("#")) for x in rest.split()[1:] if x.lstrip("#").isdigit()]
    pend = corrections.pending(ctx.tenant_id, ini["id"])
    if not pend:
        return CommandResult.ok(_t("No corrections are waiting.", "ما في تصحيحات مستنية.", lang))
    run, report = corrections.overlaid_report(ctx.tenant_id, ini["id"])
    res = corrections.decide(tenant_id=ctx.tenant_id, initiative_id=ini["id"], user_id=user["id"],
                             approve=approve, decision_ids=ids or None, report=report)
    st = review.load_state(ini)
    if st.get("pending"):
        st["pending"] = [d for d in st["pending"] if d not in res["decided"]]
        review.save_state(ctx.tenant_id, ini["id"], st)
    n = len(res["decided"])
    return CommandResult.ok(_t(f"✅ {n} correction(s) {'saved' if approve else 'dropped'}.",
                               f"✅ {n} تصحيح {'انحفظ' if approve else 'انلغى'}.", lang))


async def _reject(ctx, user, rest, lang) -> CommandResult:
    return await _confirm(ctx, user, rest, lang, approve=False)


async def _done_review(ctx, user, rest, lang) -> CommandResult:
    from initiatives import review  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    return CommandResult.ok(review.finish_text(tenant_id=ctx.tenant_id, user=user, ini=ini,
                                               lang=lang))


async def _code(ctx, user, rest, lang) -> CommandResult:
    from initiatives import code_map  # noqa: PLC0415
    from initiatives.notify import is_plain_audience  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    rows = code_map.code_list(ctx.tenant_id, ini["id"])
    s = code_map.code_summary(rows)
    if not rows:
        return CommandResult.ok(_t("No code is linked to this project yet.",
                                   "ما في كود مربوط بهالمشروع لسا.", lang))
    st = s["by_status"]
    lines = [_t(f"🗂 Code of '{ini['name']}': {s['total']} part(s) — {st.get('confirmed', 0)} "
                f"confirmed, {st.get('proposed', 0)} still proposed"
                + (f", {s['stale']} gone from the code (stale)" if s["stale"] else "") + ".",
                f"🗂 كود «{ini['name']}»: {s['total']} جزء — {st.get('confirmed', 0)} مؤكد، "
                f"{st.get('proposed', 0)} لسا مقترح"
                + (f"، {s['stale']} اختفى من الكود" if s["stale"] else "") + ".", lang)]
    for repo, n in sorted(s["by_repo"].items(), key=lambda kv: -kv[1])[:12]:
        lines.append(f"• {repo}: {n}")
    if not is_plain_audience(user):
        for r in [x for x in rows if x.get("atlas_state") == "stale"][:10]:
            lines.append(f"  ⚠ stale: {r.get('repo_name')}/{r.get('file_path')} "
                         f"<{str(r.get('item_name'))[:60]}>")
        lines.append(f"GET /api/initiatives/{ini['id']}/code")
    return CommandResult.ok("\n".join(lines))


async def _touches(ctx, user, rest, lang) -> CommandResult:
    from initiatives import code_map  # noqa: PLC0415
    ref = rest.strip()
    if not ref:
        return CommandResult.ok("/project touches <repo/path | path | atlas key>")
    repo, path = "", ref
    if "/" in ref and not ref.startswith("ak1_"):
        head, tail = ref.split("/", 1)
        from initiatives import store  # noqa: PLC0415
        names = {r["name"].lower() for r in store.tenant_repos(ctx.tenant_id)}
        if head.lower() in names:
            repo, path = head, tail
    rows = code_map.projects_touching(ctx.tenant_id, path="" if ref.startswith("ak1_") else path,
                                      repo=repo, key=ref if ref.startswith("ak1_") else "")
    if not rows:
        return CommandResult.ok(_t("No project owns that.", "ما في مشروع بيملك هالشي.", lang))
    by: dict = {}
    for r in rows:
        by.setdefault((r["initiative_id"], r["name"], r["status"]), []).append(r)
    lines = [_t("Projects that own it:", "المشاريع اللي بتملكه:", lang)]
    for (iid, name, status), its in by.items():
        lines.append(f"• {name} ({iid}, {status}): {len(its)} part(s) — "
                     + ", ".join(sorted({x['file_path'] for x in its})[:3]))
    return CommandResult.ok("\n".join(lines))


_HANDLERS = {"review": _review, "correct": _correct, "confirm": _confirm, "reject": _reject,
             "done-review": _done_review, "code": _code, "touches": _touches,
             "inventory": _inventory, "rename": _rename, "goal": _goal, "ask": _ask, "answer": _answer, "new": _new, "list": _list, "show": _show, "resume": _resume,
             "approve": _approve, "change": _change, "comment": _comment, "raci": _raci,
             "assign": _assign, "discovery": _discovery}
from commands.handlers.project_exec import HANDLERS as _EXEC_HANDLERS  # noqa: E402

_HANDLERS.update(_EXEC_HANDLERS)
from commands.handlers.project_timeline import HANDLERS as _TL_HANDLERS  # noqa: E402

_HANDLERS.update(_TL_HANDLERS)
from commands.handlers.project_kind import HANDLERS as _KIND_HANDLERS  # noqa: E402

_HANDLERS.update(_KIND_HANDLERS)
from commands.handlers.project_redraft import HANDLERS as _REDRAFT_HANDLERS  # noqa: E402

_HANDLERS.update(_REDRAFT_HANDLERS)
from commands.handlers.project_control import HANDLERS as _CONTROL_HANDLERS  # noqa: E402
from commands.handlers.project_repo import HANDLERS as _REPO_HANDLERS  # noqa: E402

_HANDLERS.update(_REPO_HANDLERS)
from commands.handlers.project_notify import HANDLERS as _NOTIFY_HANDLERS  # noqa: E402

_HANDLERS.update(_NOTIFY_HANDLERS)
_HANDLERS.update(_CONTROL_HANDLERS)
from commands.handlers.project_clarify import HANDLERS as _CLARIFY_HANDLERS  # noqa: E402

_HANDLERS.update(_CLARIFY_HANDLERS)
from reliability.deploy_guard import HANDLERS as _DEPLOY_HANDLERS  # noqa: E402

_HANDLERS.update(_DEPLOY_HANDLERS)     # 2026-10-29 Phase 6 / 20: owner-approved deploy override
