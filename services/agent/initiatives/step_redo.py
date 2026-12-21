"""initiatives/step_redo.py — the owner's actions on ANY step PR (2026-11-03, owner on
acmev1 PR #80: "I can't do anything: if I press no-merge it continues and builds on junk").

  «🔁 أعد الخطوة مع ملاحظتي» (free-text note) — the step is redone with the note as a BINDING
     line of its brief: its PR is superseded (the janitor closes it, linking the new PR, when
     the redo opens one), status back to planned with a fresh spec. Nothing that depends on
     the step builds on the old PR (it never counts as merged).
  «⛔ وقّف الهدف» — the goal stops: the project is paused (initiatives/control.pause — the
     only goal running is the current one; ▶️ Resume on the status card continues it).

On: the PR-ready card (initiatives/progress.py, owner only), the merge-batch card and the
«merge it or not?» card (initiatives/no_merge.py), the Project page v2 step API
(POST …/steps/{spec_id}/redo, POST …/pause-goal). Owner-only (the project's A for
plan_approval, no_merge.may_decide); always a confirm card (✅ أكيد / ↩️ لا) before it acts.
(tenant > global > env, default on). Never raises from hooks.
"""
from __future__ import annotations

import asyncio
import json
import re

from observability.logging import get_logger

log = get_logger(__name__)

KIND = "step_redo"          # the confirm card (chat/ui kind)
EV = "step_redo_requested"
REDOABLE = ("pr_open", "blocked", "failed")
_PR_RX = re.compile(r"/pull/(\d+)")


def enabled(tenant_id: str = "") -> bool:
    raw = ""
    try:
        raw = ""
    except Exception as e:  # noqa: BLE001
        log.debug("step_redo_flag_read_failed", error=str(e)[:120])
    raw = (raw or "on" or "on").strip().lower()
    return raw not in ("off", "false", "0", "no")


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def may_decide(tenant_id: str, iid: str, user_id: str) -> bool:
    from initiatives import no_merge  # noqa: PLC0415
    return no_merge.may_decide(tenant_id, iid, user_id)


def _num(url: str) -> str:
    m = _PR_RX.search(url or "")
    return m.group(1) if m else ""


# ── buttons (PURE) ────────────────────────────────────────────────────────

REDO_LABEL = "🔁 Redo the step with my note"
PAUSE_LABEL = "⛔ Pause the goal"


def buttons(key_suffix: str = "", lang: str = "en", *, row: int = 0, pause: bool = True) -> list:
    """[🔁 redo (needs text), ⛔ pause] — keys rd<suffix> / pz."""
    from chat.cards import Button  # noqa: PLC0415
    out = [Button(f"rd{key_suffix}", _t(REDO_LABEL, "🔁 أعد الخطوة مع ملاحظتي", lang), "", True,
                  row)]
    if pause:
        out.append(Button("pz", _t(PAUSE_LABEL, "⛔ وقّف الهدف", lang), "danger", False, row))
    return out


def option_dicts(lang: str = "en") -> list:
    """The PR card's extra options (dicts, like progress.status_options)."""
    from dataclasses import asdict  # noqa: PLC0415
    return [asdict(b) for b in buttons("", lang)]


# ── the actions ───────────────────────────────────────────────────────────

def redo(tenant_id: str, iid: str, es_id: int, user: dict, note: str, *,
         channel: str = "") -> dict:
    """Redo the step with the owner's note as binding. {ok, why?, prs}. Never raises."""
    out: dict = {"ok": False}
    try:
        note = (note or "").strip()
        if not enabled(tenant_id):
            return {**out, "why": "disabled"}
        uid = str((user or {}).get("id") or "")
        if not may_decide(tenant_id, iid, uid):
            return {**out, "why": "not_owner"}
        if len(note) < 3:
            return {**out, "why": "no_note"}
        from initiatives import execution, plan_store, step_bounds  # noqa: PLC0415
        es = plan_store.epic_spec(tenant_id, int(es_id)) or {}
        if not es or es.get("initiative_id") != iid:
            return {**out, "why": "no_step"}
        if es.get("status") not in REDOABLE:
            return {**out, "why": "not_redoable"}
        prs = list(es.get("pr_urls") or [])
        from security.secret_redactor import redact_text  # noqa: PLC0415
        safe = redact_text(note)[:1500]
        step_bounds.record_superseded(es, f"redone by the owner with a note: {safe[:200]}")
        if es.get("status") in ("blocked", "failed"):
            try:
                from initiatives import step_bounds_held  # noqa: PLC0415
                step_bounds_held.close_parked_session(es, reason="owner redo with note")
            except Exception as e:  # noqa: BLE001
                log.debug("step_redo_close_parked_failed", error=str(e)[:120])
        refs = ", ".join(f"#{_num(u)}" for u in prs if _num(u)) or "-"
        brief = (f"{es.get('brief') or ''}\n\nOwner's note — BINDING (the previous attempt, PR "
                 f"{refs}, was rejected by the decision-maker; redo the step following this "
                 f"note, do not reuse that PR's approach): {safe}")
        n = plan_store._db().execute(
            "UPDATE epic_specs SET status = 'planned', spec_id = NULL, pr_urls = '[]'::jsonb, "
            "brief = %s, updated_at = now() WHERE id = %s AND status = ANY(%s)",
            (brief, int(es_id), list(REDOABLE)))
        if not n:
            return {**out, "why": "not_redoable"}
        plan_store.event(es["epic_id"], EV, {"epic_spec": int(es_id), "prs": prs, "by": uid,
                                             "note": safe[:600], "channel": channel})
        import db  # noqa: PLC0415
        db.execute("INSERT INTO audit_log (project_id, actor, actor_name, action, target, details, "
                   "channel, status) VALUES (%s, %s, %s, 'project.step_redo_with_note', %s, %s, "
                   "%s, 'ok')",
                   (iid, uid, str(user.get("name") or uid)[:120], str(es_id),
                    json.dumps({"tenant_id": tenant_id, "prs": prs}), channel or "chat"))
        plan_store.record_note(
            tenant_id=tenant_id, initiative_id=iid, user_id=uid,
            title=f"Redo «{str(es.get('title'))[:100]}» (PR {refs} rejected): {safe[:150]}"[:300],
            source=f"redo:{es_id}", decision_type="decision")
        execution.schedule_tick(tenant_id, iid, key=f"redo:{es_id}:{len(prs)}")
        log.warning("project_step_redo_with_note", tenant_id=tenant_id, initiative_id=iid,
                    epic_spec=int(es_id), prs=prs, channel=channel)
        return {"ok": True, "prs": prs, "step": str(es.get("title") or "")}
    except Exception as e:  # noqa: BLE001
        log.warning("step_redo_failed", epic_spec=es_id, error=str(e)[:300])
        return {**out, "why": "error"}


async def pause_goal(tenant_id: str, iid: str, user: dict, *, channel: str = "",
                     goal=None) -> dict:
    """⛔ the goal: the project is paused (control.pause). Never raises."""
    try:
        if not enabled(tenant_id):
            return {"ok": False, "why": "disabled"}
        if not may_decide(tenant_id, iid, str((user or {}).get("id") or "")):
            return {"ok": False, "why": "not_owner"}
        from initiatives import control, store  # noqa: PLC0415
        try:
            await control.pause(tenant_id=tenant_id, initiative_id=iid, actor=user,
                                reason=(f"⛔ goal {goal} paused by the owner from a step PR card"
                                        if goal else "⛔ goal paused by the owner from a step "
                                        "PR card"), source=f"step_card:{channel or 'chat'}")
        except store.StoreError as e:
            log.info("step_pause_goal_refused", initiative_id=iid, why=str(e)[:80])
            if "already_paused" in str(e):
                return {"ok": True, "already": True}
            return {"ok": False, "why": str(e)[:80]}
        return {"ok": True}
    except Exception as e:  # noqa: BLE001
        log.warning("step_pause_goal_failed", initiative_id=iid, error=str(e)[:300])
        return {"ok": False, "why": "error"}


# ── the confirm card + chat glue ──────────────────────────────────────────

def confirm_text(op: str, data: dict, lang: str) -> str:
    from chat import card_layout as cl  # noqa: PLC0415
    num = data.get("num") or ""
    if op == "redo":
        what = [_t(f"I redo the step following your note: «{str(data.get('note') or '')[:300]}»",
                   f"بعيد الخطوة حسب ملاحظتك: «{str(data.get('note') or '')[:300]}»", lang),
                _t(f"PR #{num} is superseded — I close it when the new PR opens; nothing builds on "
                   "it meanwhile.",
                   f"الـPR #{num} بينلغى — بسكّره لما ينفتح الجديد، وما في شي بينبنى عليه بالنص.",
                   lang)]
        title = _t("Redo the step with your note?", "أعيد الخطوة مع ملاحظتك؟", lang)
    else:
        what = [_t("The goal stops: nothing new starts until you press ▶️ Resume.",
                   "الهدف بيوقف: ما في شي جديد بيبلّش لحتى تكبس ▶️ كمّل.", lang)]
        title = _t("Pause the goal?", "أوقّف الهدف؟", lang)
    return cl.compose(cl.Layout(emoji="⚠️", lang=lang, project=data.get("project") or "",
                                goal=data.get("goal"), step=str(data.get("title") or ""),
                                title=title, what=what))


def confirm_buttons(op: str, lang: str) -> list:
    from chat.cards import Button  # noqa: PLC0415
    yes = (Button("yes", _t("✅ Yes — redo it", "✅ أكيد — أعدها", lang), "primary") if op == "redo"
           else Button("yes", _t("⛔ Yes — pause the goal", "⛔ أكيد — وقّف الهدف", lang), "danger"))
    return [yes, Button("no", _t("↩️ No", "↩️ لا", lang))]


async def ask_confirm(here, user: dict, op: str, data: dict) -> str:
    """Send the ✅ / ↩️ confirm card to the owner (his chat). Returns the reply line."""
    from chat import guide_cards, ui  # noqa: PLC0415
    lang = here.lang

    def build(origin):
        return ui.make(origin, KIND, confirm_text(op, data, origin.lang),
                       confirm_buttons(op, origin.lang), {**data, "op": op})
    res = await guide_cards.push(here.tenant_id, user, build, lang=lang, kind=KIND,
                                 fallback=confirm_text(op, data, lang),
                                 initiative_id=data.get("iid") or "")
    if not res.get("sent"):
        return _t("I couldn't show the confirm card — try again.",
                  "ما قدرت إبعت بطاقة التأكيد — جرّب كمان مرة.", lang)
    return _t("⚠️ Sure? Confirm on the card.", "⚠️ أكيد؟ أكّد عالبطاقة.", lang)


def _item(a: dict, key: str, data: dict) -> dict:
    """The step a PR-card button stands for: {iid, es, url, num, title, project, goal}."""
    prs = data.get("prs") or []
    m = re.match(r"^rd(\d+)$", key or "")
    if prs and m and 1 <= int(m.group(1)) <= len(prs):
        it = prs[int(m.group(1)) - 1]
    elif prs and len(prs) == 1:
        it = prs[0]
    else:
        it = {"es": data.get("es"), "url": data.get("url"), "title": data.get("title"),
              "number": _num(data.get("url") or "")}
    return {"iid": data.get("iid") or "", "es": int(it.get("es") or 0),
            "url": it.get("url") or "", "num": str(it.get("number") or _num(it.get("url") or "")),
            "title": it.get("title") or "", "project": data.get("project") or "",
            "goal": data.get("goal")}


async def consume_text(here, user: dict, a: dict, key: str, text: str) -> str:
    """The note after «🔁 أعد الخطوة مع ملاحظتي» (PR / no-merge / merge-batch card)."""
    lang = here.lang
    data = (a.get("subject_json") or {}).get("ui") or {}
    item = _item(a, key, data)
    if not item["iid"] or not item["es"]:
        return _t("That PR card is too old — open the project and press 🔁 there.",
                  "هالبطاقة قديمة — افتح المشروع واكبس 🔁 من هونيك.", lang)
    if not may_decide(here.tenant_id, item["iid"], user.get("id") or ""):
        return _t("Only the project's decision-maker can do this.",
                  "بس صاحب القرار بالمشروع بيقدر يعمل هيك.", lang)
    if (text or "").strip().lower() in ("cancel", "الغاء", "إلغاء"):
        return _t("↩️ OK — nothing changed.", "↩️ تمام — ما تغيّر شي.", lang)
    return await ask_confirm(here, user, "redo", {**item, "note": (text or "").strip()[:1500]})


async def pending_note(user: dict, a: dict, p: dict, text: str, phone: str, channel: str,
                       chat_id: str, lang: str) -> str:
    """chat/ui.consume_text: the next message after 🔁 on a (reusable, never claimed) PR card."""
    from chat.ui import Origin, session_key  # noqa: PLC0415
    subj = a.get("subject_json") or {}
    here = Origin(a.get("tenant_id") or "", user["id"], channel,
                  session_key(channel, user["id"], phone), chat_id, subj.get("lang") or lang)
    return await consume_text(here, user, a, p.get("key") or "", text)


async def entry_pause(here, user: dict, a: dict, data: dict) -> str:
    item = _item(a, "", data)
    if not may_decide(here.tenant_id, item["iid"], user.get("id") or ""):
        return _t("Only the project's decision-maker can do this.",
                  "بس صاحب القرار بالمشروع بيقدر يعمل هيك.", here.lang)
    return await ask_confirm(here, user, "pause", item)


async def click(here, user: dict, a: dict, key: str, data: dict) -> str:
    """✅ / ↩️ on the confirm card (claimed once by chat/ui)."""
    lang = here.lang
    if key != "yes":
        return _t("↩️ OK — nothing changed.", "↩️ تمام — ما تغيّر شي.", lang)
    if data.get("op") == "pause":
        res = await pause_goal(here.tenant_id, data.get("iid") or "", user, channel=here.channel,
                               goal=data.get("goal"))
        if res.get("ok"):
            return _t("⛔ The goal is paused — nothing new starts. ▶️ Resume on the project card "
                      "continues it.", "⛔ وقّفت الهدف — ما في شي جديد بيبلّش. ▶️ كمّل من بطاقة "
                      "المشروع بيرجّعه.", lang)
        return _why(res, lang)
    res = await asyncio.to_thread(redo, here.tenant_id, data.get("iid") or "", int(data.get("es") or 0),
                                  user, data.get("note") or "", channel=here.channel)
    if res.get("ok"):
        await _refresh_batch(here.tenant_id, data.get("iid") or "")
        return _t(f"🔁 OK — I redo «{res.get('step')}» with your note. PR #{data.get('num')} is "
                  "superseded; I close it when the new one opens.",
                  f"🔁 تمام — بعيد «{res.get('step')}» مع ملاحظتك. الـPR #{data.get('num')} انلغى، "
                  "وبسكّره لما ينفتح الجديد.", lang)
    return _why(res, lang)


def _why(res: dict, lang: str) -> str:
    return {"not_owner": _t("Only the project's decision-maker can do this.",
                            "بس صاحب القرار بالمشروع بيقدر يعمل هيك.", lang),
            "not_redoable": _t("That step has no open PR any more.",
                               "هالخطوة ما عاد عندها PR مفتوح.", lang),
            "no_note": _t("Write the note (what to do differently).",
                          "اكتب الملاحظة (شو لازم ينعمل غير).", lang),
            "disabled": _t("This isn't enabled here.", "هالشي مش مفعّل هون.", lang)}.get(
        res.get("why"), _t("I couldn't do it — try again.", "ما زبطت — جرّب كمان مرة.", lang))


async def _refresh_batch(tenant_id: str, iid: str) -> None:
    try:
        from initiatives import merge_batch_card  # noqa: PLC0415
        await merge_batch_card.refresh(tenant_id, iid)
    except Exception as e:  # noqa: BLE001
        log.debug("step_redo_batch_refresh_failed", error=str(e)[:160])


def prompt(lang: str) -> str:
    return _t("🔁 What should Squad do differently? Send your note as your next message — it "
              "becomes binding for this step. Type cancel to stop.",
              "🔁 شو لازم Squad يعمل غير؟ ابعت ملاحظتك برسالتك الجاية — بتصير مُلزمة لهالخطوة. "
              "اكتب cancel لتلغي.", lang)


def owner_options(tenant_id: str, iid: str, user_id: str, lang: str) -> list:
    """Extra PR-card options for the owner ([] for anyone else / flag off)."""
    try:
        if enabled(tenant_id) and may_decide(tenant_id, iid, user_id):
            return option_dicts(lang)
    except Exception as e:  # noqa: BLE001
        log.debug("step_redo_owner_options_failed", error=str(e)[:120])
    return []


__all__ = ["ask_confirm", "buttons", "click", "confirm_buttons", "confirm_text", "consume_text",
           "enabled", "entry_pause", "owner_options", "pause_goal", "prompt", "redo"]
