"""commands/handlers/project_control.py — the project lifecycle commands
(owner requests 2026-10-26: stop a project now, cleanly, without touching the
tenant's other work; then end it for good / archive it).

  /project stop <project> [reason]      — = pause: immediate halt (no dispatch,
  /project pause <project> [reason]       no auto-approve; work in progress
                                          wound down; open PRs untouched)
  /project resume <project> [replan]    — continue (an executing project first
                                          re-checks its architecture decisions)
  /project terminate <project> [reason] — = cancel: the project ends for good
  /project cancel <project> [reason]      (asks to confirm first: card button,
                                          or '... confirm'); never resumed
  /project archive <project> [reason]   — hide a project that is not running
                                          (lists, portal, timelines, watcher,
                                          reminders, escalations); read-only
  /project unarchive <project>          — bring it back
  /projects archived                    — the archived projects

A or owner / super_admin (initiatives/control.py). The same actions are
buttons on the project status card (chat/ui kind "project_control"; Terminate
and Archive ask for a confirmation first) and on the portal project page. A
paused project's '/project resume' resumes it; otherwise '/project resume'
keeps reopening the kickoff discussion. Every action is idempotent.
"""
from __future__ import annotations

from commands.result import CommandResult
from observability.logging import get_logger

log = get_logger(__name__)

LABELS = {"pause": "⏸️ Stop", "resume": "▶️ Resume", "cancel": "🛑 Terminate",
          "archive": "📦 Archive", "unarchive": "📤 Unarchive"}
CHANGE_DECISION = "🔁 Change a decision"
_REPLAN = ("replan", "re-plan", "new-plan", "خطة-جديدة", "خطة")
CONFIRM_WORDS = ("confirm", "confirmed", "yes", "تأكيد", "أكيد", "اكيد", "نعم", "أكد", "اكد")
ARCHIVED_WORDS = ("archived", "archive", "مؤرشف", "مؤرشفة", "المؤرشفة", "الأرشيف", "ارشيف",
                  "أرشيف")


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def _ui_on(tenant_id: str) -> bool:
    try:
        from chat import cards  # noqa: PLC0415
        return cards.cards_enabled(tenant_id)
    except Exception as e:
        log.debug("project_control_ui_flag_failed", error=str(e)[:160])
        return False


def _tail(rest: str) -> str:
    return rest.split(" ", 1)[1].strip() if " " in (rest or "").strip() else ""


def _via(ctx) -> str:
    return (getattr(ctx, "meta", None) or {}).get("via") or "command"


# ── the card ─────────────────────────────────────────────────────────────

def buttons_for(tenant_id: str, ini: dict, user: dict) -> list:
    """Control (+ kind switch) buttons this user may press on this project."""
    from chat.cards import Button  # noqa: PLC0415
    from initiatives import control  # noqa: PLC0415
    from initiatives import kind_switch as ksw  # noqa: PLC0415
    out = []
    if control.may_control(tenant_id, ini, user):
        for act in control.actions_for(ini):
            out.append(Button(act, LABELS[act], style="danger" if act == "cancel" else ""))
    if control.is_archived(ini):
        return out          # read-only: no kind switch on an archived project
    if out and (ini.get("status") or "") not in control.TERMINAL and _has_decisions(tenant_id, ini):
        # 2026-10-27 owner: change an approved decision mid-project (pauses + replans)
        out.append(Button("change_decision", CHANGE_DECISION))
    if ksw.can_offer(tenant_id, ini, user):
        out.append(Button("switch", ksw.button_label(ini.get("kind") or "new")))
    if (ini.get("status") or "") not in control.TERMINAL:   # 2026-11-03 🗑️ remove a planned step
        from initiatives import owner_ask  # noqa: PLC0415
        out += owner_ask.step_button(tenant_id, ini, user)
    return out


def _has_decisions(tenant_id: str, ini: dict) -> bool:
    try:
        from initiatives import decision_change  # noqa: PLC0415
        return bool(decision_change.changeable(tenant_id, ini["id"]))
    except Exception as e:  # the card goes out without the button
        log.debug("project_control_decisions_check_failed", error=str(e)[:160])
        return False


def control_card(origin, ini: dict, user: dict, body: str = "") -> dict:
    from chat import ui  # noqa: PLC0415
    from initiatives import kind_switch as ksw  # noqa: PLC0415
    text = body or (f"📁 {ini.get('name')} — "
                    f"{ui.status_label(ini.get('status') or '', origin.lang, bool(ini.get('archived_at')))}")
    return ui.make(origin, "project_control", text, buttons_for(origin.tenant_id, ini, user),
                   {"iid": ini["id"], "to": ksw.other(ini.get("kind") or "new")})


def confirm_cancel_card(origin, ini: dict, reason: str = "") -> dict:
    """Terminate (= cancel) confirmation — the only way the button ends a
    project. 2026-10-26 (owner terminated a project with one tap): the button
    asks for the project's NAME typed as the next message (needs_text)."""
    from chat import ui  # noqa: PLC0415
    from chat.cards import Button  # noqa: PLC0415
    body = terminate_question(ini, origin.lang) + "\n" + _t(
        f"To be sure, tap 🛑 Terminate… and type the project's name: {ini.get('name')}",
        f"للتأكيد، اضغط 🛑 أنهيه… واكتب اسم المشروع: {ini.get('name')}", origin.lang)
    return ui.make(origin, "project_control", body,
                   [Button("cancel_yes", "🛑 Terminate…", style="danger", needs_text=True),
                    Button("keep", "↩️ Keep it")], {"iid": ini["id"], "reason": reason[:500]})


def _norm_name(s: str) -> str:
    import unicodedata  # noqa: PLC0415
    s = unicodedata.normalize("NFKC", s or "").casefold()
    s = s.strip().strip("\"'“”«»‘’`*_ .,!؟?:;-—–")
    return " ".join(s.split())


def name_matches(typed: str, name: str) -> bool:
    """The typed confirmation IS the project's name (case, quotes, spaces and
    end punctuation ignored — nothing else)."""
    want = _norm_name(name)
    return bool(want) and _norm_name(typed) == want


def split_name(text: str, name: str) -> tuple:
    """'<the name> wrong stack' -> (True, 'wrong stack'); else (False, text)."""
    words = (text or "").split()
    for k in range(len(words), 0, -1):
        if name_matches(" ".join(words[:k]), name):
            return True, " ".join(words[k:])
    return False, (text or "").strip()


def terminate_name_prompt(ini: dict, lang: str) -> str:
    return _t(f"🛑 To terminate “{ini.get('name')}”, type its name exactly as your next message: "
              f"{ini.get('name')}\nAnything else keeps the project. Type cancel to stop.",
              f"🛑 لتنهي «{ini.get('name')}»، اكتب اسمه بالضبط برسالتك الجاية: {ini.get('name')}"
              f"\nأي شي تاني بيخلّي المشروع متل ما هو. اكتب cancel لتلغي.", lang)


def name_mismatch_text(ini: dict, lang: str) -> str:
    return _t(f"↩️ That isn't the project's name — nothing was terminated. To terminate it, tap "
              f"🛑 Terminate… again and type: {ini.get('name')}",
              f"↩️ هاد مش اسم المشروع — ما انتهى شي. لتنهيه، اضغط 🛑 أنهيه… مرة تانية واكتب: "
              f"{ini.get('name')}", lang)


def confirm_archive_card(origin, ini: dict, reason: str = "") -> dict:
    from chat import ui  # noqa: PLC0415
    from chat.cards import Button  # noqa: PLC0415
    return ui.make(origin, "project_control",
                   _t(f"📦 Archive '{ini.get('name')}'? It disappears from your project lists, "
                      f"the portal, reminders and escalations and becomes read-only. You can "
                      f"bring it back any time: /project unarchive {ini['id']}",
                      f"📦 نأرشف «{ini.get('name')}»؟ بيختفي من قوائم المشاريع والبوابة "
                      f"والتذكيرات والتصعيد وبيصير للقراءة بس. فيك ترجّعه بأي وقت: "
                      f"/project unarchive {ini['id']}", origin.lang),
                   [Button("archive_yes", "📦 Yes, archive it", style="primary"),
                    Button("keep", "↩️ Keep it")], {"iid": ini["id"], "reason": reason[:500]})


def terminate_question(ini: dict, lang: str) -> str:
    return _t(f"🛑 Terminate '{ini.get('name')}' for good? Work in progress stops, it can't be "
              f"resumed afterwards (you can start a new project from it later). Open pull "
              f"requests stay as they are; decisions, costs and history are kept.",
              f"🛑 ننهي «{ini.get('name')}» نهائياً؟ الشغل الماشي بيوقف وما فيه يرجع يكمّل "
              f"بعدين (فيك تبدأ مشروع جديد منه لاحقاً). الـPRs المفتوحة بتضل متل ما هي؛ "
              f"القرارات والتكاليف والتاريخ محفوظين.", lang)


VERB = {"pause": "stop", "cancel": "terminate"}   # the names shown to people


def _hint(ini: dict, lang: str) -> str:
    from initiatives import control  # noqa: PLC0415
    acts = control.actions_for(ini)
    return " · ".join(f"/project {VERB.get(a, a)} {ini['id']}" for a in acts)


def with_controls(ctx, user: dict, ini: dict, text: str, lang: str) -> CommandResult:
    """/project status: the status text + the control / kind buttons."""
    from commands.handlers.project_kind import with_switch  # noqa: PLC0415
    btns = buttons_for(ctx.tenant_id, ini, user)
    if not any(b.key in LABELS for b in btns):
        return with_switch(ctx, user, ini, text, lang)
    if not _ui_on(ctx.tenant_id):
        return CommandResult.ok(f"{text}\n{_hint(ini, lang)}")
    from chat import ui  # noqa: PLC0415
    card = control_card(ui.origin_from_ctx(ctx, lang), ini, user)
    return CommandResult.ok(f"{text}\n\n" + ui.plain_text(card, numbered=False),
                            payload={"ui": card, "lead": text})


async def offer(origin, user: dict, ini: dict, prefix: str = "") -> str:
    """chat status: present the control card (falls back to the kind offer)."""
    from commands.handlers import project_kind  # noqa: PLC0415
    btns = buttons_for(origin.tenant_id, ini, user) if _ui_on(origin.tenant_id) else []
    if not any(b.key in LABELS for b in btns):
        return await project_kind.offer(origin, user, ini, prefix=prefix)
    try:
        from chat import ui  # noqa: PLC0415
        return await ui.present(origin, control_card(origin, ini, user), prefix=prefix)
    except Exception as e:
        log.warning("project_control_offer_failed", initiative_id=ini.get("id"),
                    error=str(e)[:200])
        return prefix


# ── texts ────────────────────────────────────────────────────────────────

def pause_text(ini: dict, res: dict, lang: str) -> str:
    wound = res.get("wound_down") or []
    stopped = sum(1 for w in wound if w.get("action") == "cancel")
    kept = sum(1 for w in wound if w.get("action") == "capture")
    en = [f"⏸️ '{ini.get('name')}' is stopped (paused). No new work starts and nothing is "
          f"auto-approved."]
    ar = [f"⏸️ «{ini.get('name')}» وقف (موقّف). ما في شغل جديد وما في موافقة تلقائية."]
    if stopped:
        en.append(f"Stopped {stopped} step(s) in progress — they start fresh on resume.")
        ar.append(f"وقّفت {stopped} خطوة كانت ماشية — بتبلّش من جديد لما نكمّل.")
    if kept:
        en.append(f"{kept} step(s) already have a pull request — left as it is.")
        ar.append(f"{kept} خطوة إلها PR — تركته متل ما هو.")
    en.append(f"Resume: /project resume {ini['id']}")
    ar.append(f"للمتابعة: /project resume {ini['id']}")
    return _t("\n".join(en), "\n".join(ar), lang)


def resume_text(ini: dict, res: dict, lang: str) -> str:
    iid = ini["id"]
    if res.get("replan"):
        return _t(f"🗺️ '{ini.get('name')}' continues with a NEW plan — I'm drafting it now; "
                  f"you approve it before anything runs.",
                  f"🗺️ «{ini.get('name')}» مكمّل بخطة جديدة — عم جهّزها هلّق؛ بتعتمدها قبل ما "
                  f"يمشي شي.", lang)
    if res.get("resumed"):
        return _t(f"▶️ '{ini.get('name')}' is running again ({res.get('status_after')}).",
                  f"▶️ «{ini.get('name')}» رجع يشتغل ({res.get('status_after')}).", lang)
    if res.get("held"):
        n = len(res["held"])
        return _t(f"🏗️ Before '{ini.get('name')}' runs again, {n} architecture decision(s) need "
                  f"your explicit answer (decision cards sent). It resumes by itself once "
                  f"they are answered.",
                  f"🏗️ قبل ما يرجع «{ini.get('name')}» يشتغل، في {n} قرار معماري بدهم جوابك "
                  f"(بعتّلك البطاقات). بيرجع لحاله لما تجاوبهم.", lang)
    if res.get("needs_replan"):
        return _t(f"🏗️ Your architecture answers change what the plan was built on, so "
                  f"'{ini.get('name')}' stays paused. Continue with a new plan: "
                  f"/project resume {iid} replan",
                  f"🏗️ أجوبتك المعمارية بتغيّر الأساس اللي انبنت عليه الخطة، فـ«{ini.get('name')}» "
                  f"بيضل موقّف. كمّل بخطة جديدة: /project resume {iid} replan", lang)
    return "—"


def cancel_text(ini: dict, res: dict, lang: str) -> str:
    if res.get("already"):
        return _t(f"🛑 '{ini.get('name')}' was already terminated — nothing changed.",
                  f"🛑 «{ini.get('name')}» منتهي من قبل — ما تغيّر شي.", lang)
    return _t(f"🛑 '{ini.get('name')}' is terminated — it has ended for good and can't be "
              f"resumed. No more work will run; open pull requests stay as they are. Its "
              f"decisions, costs and history are kept. Hide it from your lists: "
              f"/project archive {ini['id']}",
              f"🛑 «{ini.get('name')}» انتهى نهائياً وما فيه يرجع يكمّل. ما في شغل زيادة؛ الـPRs "
              f"المفتوحة بتضل متل ما هي. القرارات والتكاليف والتاريخ محفوظين. لتخفيه من "
              f"القوائم: /project archive {ini['id']}", lang)


def archive_text(ini: dict, res: dict, lang: str) -> str:
    if res.get("already"):
        return _t(f"📦 '{ini.get('name')}' is already archived — /project unarchive {ini['id']} "
                  f"brings it back.",
                  f"📦 «{ini.get('name')}» مؤرشف من قبل — /project unarchive {ini['id']} "
                  f"بيرجّعه.", lang)
    return _t(f"📦 '{ini.get('name')}' is archived — hidden from your project lists, the portal, "
              f"timelines, reminders and escalations, and read-only. Bring it back: "
              f"/project unarchive {ini['id']} · see archived projects: /project list archived",
              f"📦 «{ini.get('name')}» تأرشف — مخفي من قوائم المشاريع والبوابة والجداول والتذكيرات "
              f"والتصعيد، وللقراءة بس. لترجّعه: /project unarchive {ini['id']} · المشاريع "
              f"المؤرشفة: /project list archived", lang)


def unarchive_text(ini: dict, res: dict, lang: str) -> str:
    from chat import ui  # noqa: PLC0415
    if res.get("already"):
        return _t(f"'{ini.get('name')}' isn't archived — nothing changed.",
                  f"«{ini.get('name')}» مش مؤرشف — ما تغيّر شي.", lang)
    st = ui.status_label(res.get("status") or ini.get("status") or "", lang)
    return _t(f"📤 '{ini.get('name')}' is back in your projects ({st}).",
              f"📤 «{ini.get('name')}» رجع لمشاريعك ({st}).", lang)


def archived_list_text(rows: list, lang: str) -> str:
    from chat import ui  # noqa: PLC0415
    if not rows:
        return _t("📦 No archived projects.", "📦 ما في مشاريع مؤرشفة.", lang)
    lines = [_t(f"📦 *Archived projects* ({len(rows)})", f"📦 *المشاريع المؤرشفة* ({len(rows)})",
                lang)]
    for r in rows:
        day = str(r.get("archived_at") or "")[:10]
        lines.append(f"• {r['id']} — {r.get('name')} ({ui.status_label(r.get('status') or '', lang)}"
                     + (f", {day}" if day else "") + ")")
    lines.append(_t("Bring one back: /project unarchive <project>",
                    "لترجّع واحد: /project unarchive <المشروع>", lang))
    return "\n".join(lines)


# ── the commands ─────────────────────────────────────────────────────────

async def pause_cmd(ctx, user: dict, rest: str, lang: str) -> CommandResult:
    from commands.handlers.project import _ini_or_404, _sweep_cards  # noqa: PLC0415
    from initiatives import control, store  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    res = await control.pause(tenant_id=ctx.tenant_id, initiative_id=ini["id"], actor=user,
                              reason=_tail(rest)[:500], source=_via(ctx))
    _sweep_cards(ctx.tenant_id, ini["id"])
    return with_controls(ctx, user, store.get(ctx.tenant_id, ini["id"]) or ini,
                         pause_text(ini, res, lang), lang)


async def resume_paused(ctx, user: dict, ini: dict, rest: str, lang: str) -> CommandResult:
    from commands.handlers.project import _sweep_cards  # noqa: PLC0415
    from initiatives import control, store  # noqa: PLC0415
    replan = _tail(rest).lower().split(" ", 1)[0] in _REPLAN if _tail(rest) else False
    res = await control.resume(tenant_id=ctx.tenant_id, initiative_id=ini["id"], actor=user,
                               replan=replan, source=_via(ctx))
    _sweep_cards(ctx.tenant_id, ini["id"])
    return with_controls(ctx, user, store.get(ctx.tenant_id, ini["id"]) or ini,
                         resume_text(ini, res, lang), lang)


def split_confirm(tail: str) -> tuple:
    """'confirm wrong stack' -> (True, 'wrong stack'); 'wrong stack' -> (False, ...)."""
    first, _, more = (tail or "").strip().partition(" ")
    if first.lower().strip(".!") in CONFIRM_WORDS:
        return True, more.strip()
    return False, (tail or "").strip()


async def cancel_cmd(ctx, user: dict, rest: str, lang: str) -> CommandResult:
    """/project terminate | cancel — asks to confirm first (card or '... confirm')."""
    from commands.handlers.project import _ini_or_404, _sweep_cards  # noqa: PLC0415
    from initiatives import control, store  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    confirmed, reason = split_confirm(_tail(rest))
    if confirmed and not control.is_ended(ini):
        # 2026-10-26: "confirm" alone never ends a project — its name must follow
        confirmed, reason = split_name(reason, ini.get("name") or "")
        if not confirmed:
            log.info("project_terminate_name_mismatch", tenant_id=ctx.tenant_id,
                     initiative_id=ini["id"], via=_via(ctx))
    if not confirmed:
        if control.is_ended(ini):   # idempotent: nothing to confirm
            if not control.may_control(ctx.tenant_id, ini, user):
                raise store.StoreError("not_accountable")
            return CommandResult.ok(cancel_text(ini, {"already": True}, lang))
        if (ini.get("status") or "") in control.TERMINAL:
            raise store.StoreError(f"not_cancellable:{ini.get('status')}")
        if not control.may_control(ctx.tenant_id, ini, user):
            raise store.StoreError("not_accountable")
        if _ui_on(ctx.tenant_id):
            from chat import ui  # noqa: PLC0415
            card = confirm_cancel_card(ui.origin_from_ctx(ctx, lang), ini, reason)
            return CommandResult.ok(ui.plain_text(card, numbered=False),
                                    payload={"ui": card, "lead": ""})
        tail = f" {reason}" if reason else ""
        nm = ini.get("name") or ""
        return CommandResult.ok(terminate_question(ini, lang) + "\n" + _t(
            f"To confirm, type the project's name after confirm: /project terminate {nm} "
            f"confirm {nm}{tail}",
            f"للتأكيد، اكتب اسم المشروع بعد confirm: /project terminate {nm} confirm {nm}{tail}",
            lang))
    res = await control.cancel(tenant_id=ctx.tenant_id, initiative_id=ini["id"], actor=user,
                               reason=reason[:500], source=_via(ctx), verb="terminate")
    _sweep_cards(ctx.tenant_id, ini["id"])
    return CommandResult.ok(cancel_text(ini, res, lang))


async def archive_cmd(ctx, user: dict, rest: str, lang: str) -> CommandResult:
    from commands.handlers.project import _ini_or_404, _sweep_cards  # noqa: PLC0415
    from initiatives import control  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    _c, reason = split_confirm(_tail(rest))
    res = await control.archive(tenant_id=ctx.tenant_id, initiative_id=ini["id"], actor=user,
                                reason=reason[:500], source=_via(ctx))
    _sweep_cards(ctx.tenant_id, ini["id"])   # its open decision cards close (read-only)
    return CommandResult.ok(archive_text(ini, res, lang))


async def unarchive_cmd(ctx, user: dict, rest: str, lang: str) -> CommandResult:
    from commands.handlers.project import _ini_or_404  # noqa: PLC0415
    from initiatives import control, store  # noqa: PLC0415
    ini = _ini_or_404(ctx, rest)
    res = await control.unarchive(tenant_id=ctx.tenant_id, initiative_id=ini["id"], actor=user,
                                  source=_via(ctx))
    after = store.get(ctx.tenant_id, ini["id"]) or ini
    return with_controls(ctx, user, after, unarchive_text(ini, res, lang), lang)


def archived_cmd(ctx, lang: str) -> CommandResult:
    from initiatives import store  # noqa: PLC0415
    return CommandResult.ok(archived_list_text(store.list_archived(ctx.tenant_id), lang))


HANDLERS = {"pause": pause_cmd, "stop": pause_cmd, "cancel": cancel_cmd,
            "terminate": cancel_cmd, "archive": archive_cmd, "unarchive": unarchive_cmd}
