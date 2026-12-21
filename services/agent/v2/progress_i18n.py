"""v2/progress_i18n.py — the pipeline's customer-facing progress / status /
clarification lines, BUILT in the reader's language (progress-localized,
default on).

Owner report 2026-11-03 (Alex, Acme funnels project, epic 31 / step 120):
an Arabic project thread still showed English lines between the Arabic ones —
«✅ Spec approved. Working through 3 todos. …», «🔧 Running *Acme Main
App* — todo 1/3: …», «❓ *Acme Main App* (todo 3/3) — planner needs
clarification: …». Project steps run in headless 'epic:' sessions whose
messages go to the epic sink (shared.wa_send → epic_events) BEFORE the
outbound translate pass, so an English template reached the thread as-is.
And every todo start was announced twice: «⚙️ الخطوة 1 من 3: …» (the per-todo
message, v2/todo_messages.py) and «🔧 Running … todo 1/3: …».

Now:
  * every template below is written in Arabic and English (the two languages
    of every Projects message, initiatives/lang.py); the Arabic text is
    marked pre-localized (v2/prelocalized.py) so no later pass re-translates
    it; English stays byte-for-byte the legacy text (and stays unmarked, so
    the outbound pass still translates it for any other language);
  * the reader's language: the project's language for an 'epic:' session
    (v2.epics.driver.epic_lang), else the request's language
    (customer_outbound.session_lang);
  * ONE line per todo start: with per-todo messages on, the «🔧 Running»
    milestone line is not sent for a todo whose «⚙️ الخطوة N من M» message
    was just posted (start_line_needed).


start lines. Pure helpers; never raise.
"""
from __future__ import annotations

from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.progress_i18n")

AR = "ar"


def enabled() -> bool:
    return True


# ── the reader's language ────────────────────────────────────────────────

def lang_for(session: Optional[dict] = None, *, phone: str = "", fallback: str = "en") -> str:
    """The language of the person who reads this session's pipeline lines:
    the project's language for an 'epic:' session, else the request's
    language, else fallback. Flag off → 'en'. Never raises."""
    phone = str(phone or (session or {}).get("phone") or "")
    lang = ""
    try:
        if phone.startswith("epic:"):
            from v2.epics.driver import epic_lang  # noqa: PLC0415
            lang = epic_lang(phone)
        if not lang and session:
            from v2.customer_outbound import session_lang  # noqa: PLC0415
            lang = session_lang(session)
            if lang == "en" and fallback and fallback != "en":
                lang = ""   # an untagged session says nothing — keep the caller's language
    except Exception as e:  # noqa: BLE001
        _log.debug("progress_i18n.lang_failed", error=str(e)[:120])
    return (lang or fallback or "en").strip().lower()[:2] or "en"


def _ar(lang: str) -> bool:
    return (lang or "").lower().startswith(AR)


def _step(idx: int, total: int) -> str:
    from v2.todo_messages import step_label  # noqa: PLC0415 — «الخطوة N من M», one wording
    return step_label(idx, total, AR) if total else f"الخطوة {int(idx) + 1}"


def ar_count(n: int) -> str:
    """Arabic count of steps: خطوة واحدة / خطوتين / 3 خطوات / 11 خطوة."""
    n = int(n or 0)
    if n == 1:
        return "خطوة واحدة"
    if n == 2:
        return "خطوتين"
    if 3 <= n <= 10:
        return f"{n} خطوات"
    return f"{n} خطوة"


def _out(text_ar: str) -> str:
    from v2 import prelocalized  # noqa: PLC0415
    return prelocalized.mark(text_ar)


# ── templates (English = the legacy text, byte for byte) ─────────────────

_ACTION_AR = {"🔧 Running": "🔧 أعمل على", "🔄 Revising": "🔄 أعدّل",
              "🔄 Retrying": "🔄 أعيد المحاولة على"}


def spec_approved(total: int, lang: str) -> str:
    if _ar(lang):
        return _out(f"✅ تمت الموافقة على الخطة — أشتغل على {ar_count(total)} وحدة وحدة، "
                    "وبيوصلك الـ PR بعد ما تخلص كل خطوة.")
    return (f"✅ Spec approved. Working through {total} todo{'s' if total != 1 else ''}. "
            "I'll send you the PR(s) as each todo completes.")


def spec_approved_analyzing(total: int, lang: str) -> str:
    if _ar(lang):
        return _out(f"✅ تمت الموافقة على الخطة — أحلّل {ar_count(total)} وحدة وحدة، "
                    "وبتشوف كل وحدة أول ما تخلص.")
    return (f"✅ Spec approved. Analyzing {total} todo{'s' if total != 1 else ''} one at a time — "
            "you'll see each one as it lands.")


def running(action: str, pname: str, idx: int, total: int, title: str, lang: str) -> str:
    if _ar(lang):
        verb = _ACTION_AR.get((action or "").strip(), "🔧 أعمل على")
        return _out(f"{verb} *{pname}* — {_step(idx, total)}: {title}")
    return f"{action} *{pname}* — todo {idx + 1}/{total}: {title}"


def blocked(pname: str, idx: int, total: int, err: str, lang: str) -> str:
    if _ar(lang):
        return _out(f"❌ *{pname}* — {_step(idx, total)} توقّفت: {err}")
    return f"❌ *{pname}* — todo {idx + 1}/{total} blocked: {err}"


def crashed(pname: str, idx: int, total: int, err: str, lang: str) -> str:
    if _ar(lang):
        return _out(f"❌ *{pname}* — {_step(idx, total)} تعطّلت: {err}")
    return f"❌ *{pname}* — todo {idx + 1}/{total} crashed: {err}"


REPLY_HINT_EN = ("\n\n_Reply with your answer and I'll continue this todo with it, "
                 "or send ❌ to cancel._")
REPLY_HINT_AR = "\n\n_ردّ بجوابك وبكمّل هالخطوة فيه، أو ابعت ❌ للإلغاء._"


def clarification(pname: str, idx: int, total: int, question: str, lang: str,
                  parked: bool = True) -> str:
    """The planner's question about one todo (planner_park)."""
    if _ar(lang):
        step = _step(idx, total)
        return _out(f"❓ *{pname or 'هالمشروع'}* ({step}) — محتاج توضيح قبل ما كمّل التخطيط:\n"
                    f"{question}" + (REPLY_HINT_AR if parked else ""))
    step = f"todo {int(idx) + 1}" + (f"/{total}" if total else "")
    return (f"❓ *{pname or 'this project'}* ({step}) — planner needs clarification:\n"
            f"{question}" + (REPLY_HINT_EN if parked else ""))


def replan_ack(pname: str, idx: int, lang: str) -> str:
    if _ar(lang):
        return _out(f"✅ وصلني — عم أعيد تخطيط *{pname}* ({_step(idx, 0)}) حسب جوابك.")
    return f"✅ Got it — re-planning *{pname}* (todo {idx + 1}) with your answer."


def resume_failed(lang: str) -> str:
    if _ar(lang):
        return _out("⚠️ سجّلت جوابك بس ما قدرت كمّل تلقائياً. ابعت ❌ للإلغاء، "
                    "أو استنّى — المراجعة التلقائية رح تعيد المحاولة.")
    return ("⚠️ I recorded your answer but couldn't resume automatically. "
            "Send ❌ to cancel, or wait — the recovery sweep will retry.")


def attempt_failed(pname: str, idx: int, total: int, attempt: int, of: int, title: str,
                   err: str, tail: str, lang: str) -> str:
    """Serial chain: one attempt failed, an automatic retry follows."""
    block = f"```\n{tail[-1500:]}\n```\n" if tail else ""
    if _ar(lang):
        return _out(f"❌ *{pname}* — {_step(idx, total)} ما زبطت (المحاولة {attempt}/{of}): "
                    f"_{title}_\n\n*السبب:* {err[:300]}\n" + block
                    + "\n🔄 عم أعيد المحاولة تلقائياً مع الخطأ كملاحظة...")
    return (f"❌ *{pname}* — todo {idx + 1}/{total} failed (attempt {attempt}/{of}): _{title}_\n\n"
            f"*Reason:* {err[:300]}\n" + block + "\n🔄 Auto-retrying with the error as feedback...")


def retries_exhausted(pname: str, idx: int, total: int, attempts: int, title: str, err: str,
                      tail: str, next_title: str, base: str, lang: str) -> str:
    """Serial chain: automatic retries are used up — the owner decides."""
    has_next = idx + 1 < total
    code = [f"```\n{tail[-1200:]}\n```"] if tail else []
    if _ar(lang):
        lines = [f"❌ *{pname}* — {_step(idx, total)} ما زبطت بعد {attempts} محاولات: _{title}_", "",
                 f"*آخر سبب:* {err[:300]}", *code, "",
                 "*خلصت المحاولات التلقائية — شو بتحب نعمل؟*",
                 f"  • ابعت ملاحظة (توجيه محدد) — بعيد {_step(idx, 0)} مرة كمان"]
        if has_next:
            lines.append(f"  • ردّ *skip* — نكمّل بـ{_step(idx + 1, 0)}"
                         + (f": _{next_title}_" if next_title else "") + f" من `{base or 'main'}`")
        lines.append("  • ردّ *cancel* — نلغي باقي الخطوات")
        return _out("\n".join(lines))
    lines = [f"❌ *{pname}* — todo {idx + 1}/{total} failed after {attempts} attempts: _{title}_", "",
             f"*Last reason:* {err[:300]}", *code, "",
             "*Auto-retry exhausted — what do you want to do?*",
             f"  • Send feedback (specific guidance) — I'll re-run todo {idx + 1} one more time"]
    if has_next:
        lines.append(f"  • Reply *skip* — continue with todo {idx + 2}"
                     + (f": _{next_title}_" if next_title else "") + f" from `{base or 'main'}`")
    lines.append("  • Reply *cancel* — abort the remaining todos")
    return "\n".join(lines)


def todo_done_preview(pname: str, ref_tag: str, idx: int, total: int, title: str,
                      next_title: str, preview_url: str, branch: str, lang: str) -> str:
    """Serial chain with the preview gate: one todo done, the owner approves the next."""
    t, nt = title.strip()[:60], next_title.strip()[:50]
    if _ar(lang):
        head = f"✅ *{pname}*{ref_tag} — {_step(idx, total)} خلصت: _{t}_\n\n"
        if preview_url:
            return _out(head + f"🔗 المعاينة: {preview_url}\n\nردّ *ok* للموافقة والانتقال لـ"
                        f"{_step(idx + 1, 0)} (_\"{nt}\"_)، أو ابعت ملاحظتك وبصلّحها.")
        return _out(head + f"_(ما في معاينة — الفرع `{branch}` جاهز.)_\n\nردّ *ok* للانتقال لـ"
                    f"{_step(idx + 1, 0)} (_\"{nt}\"_)، أو ابعت ملاحظتك للتعديل.")
    head = f"✅ *{pname}*{ref_tag} — todo {idx + 1}/{total} done: _{t}_\n\n"
    if preview_url:
        return head + (f"🔗 Preview: {preview_url}\n\nReply *ok* to approve and continue to todo {idx + 2} "
                       f"(_\"{nt}\"_), or send feedback and I'll fix it.")
    return head + (f"_(No preview available — branch `{branch}` is ready.)_\n\n"
                   f"Reply *ok* to continue to todo {idx + 2} (_\"{nt}\"_), or send feedback to revise.")


def preview_reply_ack(intent: str, failure_recovery: bool, idx: int, total: int, lang: str) -> str:
    """The returned reply to the owner's ok / feedback on a preview-gated todo."""
    if _ar(lang):
        if intent == "approved":
            return _out(f"⏭️ عم نتخطّى الخطوة اللي ما زبطت — ونبلّش {_step(idx, total)}..."
                        if failure_recovery else f"✅ تمام — عم نبلّش {_step(idx, total)}...")
        verb = "عم أعيد" if failure_recovery else "عم أعدّل"
        return _out(f"🔄 وصلني — {verb} {_step(idx, total)} حسب ملاحظتك...")
    if intent == "approved":
        return (f"⏭️ Skipping the failed todo — starting todo {idx + 1}/{total}..."
                if failure_recovery else f"✅ Approved — starting todo {idx + 1}/{total}...")
    verb = "retrying" if failure_recovery else "revising"
    return f"🔄 Got it — {verb} todo {idx + 1}/{total} with your feedback..."


def cancelled_before(idx: int, lang: str) -> str:
    if _ar(lang):
        return _out(f"❌ انلغى — وقفت قبل {_step(idx, 0)}.")
    return f"❌ Cancelled — stopping before todo {idx + 1}."


def build_broke(layer: int, lang: str) -> str:
    if _ar(lang):
        return _out(f"⚠️ البناء انكسر بعد الطبقة {layer}. تعديلات هالطبقة ما بتنبني — وقفت قبل "
                    "الخطوات الجاية؛ ما انرفع شي مكسور، وانسجّل لفريقنا.")
    return (f"⚠️ Build broke after layer {layer}. The layer's changes don't compile — pausing "
            "before running the next steps; nothing broken was pushed, and it's logged for our team.")


def retry_budget_used(used: int, limit: int, idx: int, total: int, lang: str) -> str:
    rest = total - idx - 1
    if _ar(lang):
        return _out(f"⚠️ خلصت المحاولات المسموحة لهالخطة ({used}/{limit}) بالخطوات اللي قبل. "
                    f"{_step(idx, total)} ما رح تنعاد تلقائياً، ولا الـ {rest} الباقية. "
                    "صلّح السبب الأساسي وابعت طلب جديد.")
    return (f"⚠️ Per-spec retry budget consumed ({used}/{limit}) across earlier todos. "
            f"Todo {idx + 1}/{total} won't auto-retry and the remaining {rest} won't either. "
            "Fix the underlying issue and send a fresh task.")


def build_passed(name: str, lang: str) -> str:
    if _ar(lang):
        return _out(f"✅ فحص البناء نجح لـ *{name}* — عم افتح الـ PR…")
    return f"✅ Build check passed for *{name}* — opening your pull request…"


def build_skipped(name: str, lang: str) -> str:
    if _ar(lang):
        return _out(f"⚡ تخطّيت فحص البناء لـ *{name}* (مطفي بالإعدادات) — عم افتح الـ PR مباشرة…")
    return f"⚡ Skipping build check for *{name}* (off in settings) — opening your pull request directly…"


def final_build(lang: str) -> str:
    if _ar(lang):
        return _out("✅ كل تعديلات الكود خلصت — عم شغّل فحص البناء الأخير قبل ما افتح الـ PR…")
    return "✅ All code changes are done — running the final build check before opening your pull request…"


_TEMPLATES = {
    "cancelled_before": cancelled_before, "build_broke": build_broke,
    "retry_budget_used": retry_budget_used, "build_passed": build_passed,
    "build_skipped": build_skipped, "final_build": final_build,
    "spec_approved": spec_approved, "spec_approved_analyzing": spec_approved_analyzing,
    "running": running, "blocked": blocked, "crashed": crashed,
    "clarification": clarification, "replan_ack": replan_ack, "resume_failed": resume_failed,
    "attempt_failed": attempt_failed, "retries_exhausted": retries_exhausted,
    "todo_done_preview": todo_done_preview, "preview_reply_ack": preview_reply_ack,
}


def say(session: Optional[dict], kind: str, **kw):
    """Template kind, built in the language of session's reader."""
    return _TEMPLATES[kind](**kw, lang=lang_for(session))


# ── one line per todo start ──────────────────────────────────────────────

def start_line_needed(idx: int, todo_id: str = "") -> bool:
    """False when this todo's start was already announced by its per-todo
    message («⚙️ الخطوة N من M», v2/todo_messages.start) in this task — the
    «🔧 Running … todo N/M» milestone line would announce the same start
    again. Flag off / per-todo messages off / no announced todo → True."""
    try:
        from v2 import todo_messages as _tm  # noqa: PLC0415
        cur = _tm.current()
        if not cur or not cur.get("announced") or int(cur.get("idx", -1)) != int(idx):
            return True
        return bool(todo_id and cur.get("todo_id") and str(cur["todo_id"]) != str(todo_id))
    except Exception as e:  # noqa: BLE001
        _log.debug("progress_i18n.start_check_failed", error=str(e)[:120])
        return True


__all__ = ["enabled", "lang_for", "say", "start_line_needed", "ar_count",
           "spec_approved", "spec_approved_analyzing", "running", "blocked", "crashed",
           "clarification", "replan_ack", "resume_failed", "attempt_failed", "retries_exhausted",
           "todo_done_preview", "preview_reply_ack", "cancelled_before", "build_broke",
           "retry_budget_used", "build_passed", "build_skipped", "final_build",
           "REPLY_HINT_EN", "REPLY_HINT_AR"]
