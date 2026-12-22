"""v2/orchestration/confirm_prompts.py - the gate confirm prompts ("approve
the whole plan?" / "I'll revise ...") rendered natively in the session's
language.

2026-10-21 (session 94ea0801): the English prompt was machine-translated on
the way out; its trailing "(auto-confirms in 7s)" line hid the button lines
from the action-tail detector, so the LLM translated the body and left
"✅ Confirm" / "❌ Back" in English inside an Arabic message. Arabic is now
written here directly (the outbound translator skips text already in the
target language), and the button lines are always the LAST lines so Slack
renders them as buttons with localized labels.
"""
from __future__ import annotations


def lang_of(session: dict) -> str:
    """Session reply language; 'en' on any error (never blocks the prompt)."""
    try:
        from . import session_manager
        return session_manager.reply_lang((session or {}).get("phone", ""), session=session)
    except Exception as e:  # noqa: BLE001
        from observability.logging import get_logger
        get_logger("squadcode.confirm_prompts").debug("confirm_prompts.lang_failed", error=str(e)[:120])
        return "en"


def _ar(lang: str) -> bool:
    return (lang or "").lower().startswith("ar")


def _points(points) -> tuple[str, str]:
    p = [str(x) for x in (points or [])]
    return ", ".join(p), "، ".join(p)


def spec_prompt(lang: str, *, action: str, scope: str, points, feedback: str = "", explicit: bool = False) -> str:
    """Prompt for the spec gate (_open_confirmation_window). explicit = the owner asked for the revision (📝 /
    keyword) WITH a note: feedback_window fires it after the short debounce, so the card says so (pytest #14853
    run 3: «Nothing changes until you confirm» — and the revision started 7 s later, before the ✅)."""
    en_pts, ar_pts = _points(points)
    whole = scope == "all"
    note = (feedback or "").strip()
    if _ar(lang):
        label = "الخطة كاملة" if whole else f"الخطوة {ar_pts}"
        if action == "revise" and not note:
            return (f"*خلّينا نعدّل {label}.*\n"
                    "اكتب شو بدك تغيّر، وبعدين ابعت ✅ لتطبيقه.\n"
                    "_(ما رح يتغيّر شي قبل ما تأكّد. ابعت ❌ للإلغاء.)_")
        if action == "revise" and explicit:
            where = "" if whole else f" ({label})"
            return (f"*تمام — رح عدّل الخطة{where}:*\n"
                    f"_“{note}”_\n"
                    "ببلّش خلال ثواني — إذا عندك تفاصيل إضافية اكتبها هلّق، ابعت ✅ لنبلّش فوراً، أو ❌ لتبقى الأمور "
                    "كما هي.")
        if action == "revise":
            where = "" if whole else f" ({label})"
            return (f"*تمام — رح عدّل الخطة{where}:*\n"
                    f"_“{note}”_\n"
                    "ابعت ✅ للتطبيق، أو ❌ لتبقى الأمور كما هي.\n"
                    "_(ما رح يتغيّر شي قبل ما تأكّد.)_")
        outcome = "ابدأ العمل" if action == "approve" else "متابعة"
        return (f"*نبدأ بتنفيذ {label}؟*\n"
                "إذا عندك تفاصيل إضافية اكتبها الآن، وإلا بيتأكّد تلقائياً خلال 7 ثوانٍ.\n"
                f"  ✅ تأكيد — {outcome}\n"
                "  ❌ رجوع — بدون تغيير")
    label = "the whole plan" if whole else f"step {en_pts}"
    if action == "revise" and not note:
        return (f"*Let's update {label}.*\n"
                "Tell me what you'd like to change, then send ✅ to apply it.\n"
                "_(Nothing changes until you confirm. Send ❌ to cancel.)_")
    if action == "revise" and explicit:
        where = "" if whole else f" ({label})"
        return (f"*Got it — I'll revise the plan{where}:*\n"
                f"_“{note}”_\n"
                "I'll start in a few seconds — add more detail now, send ✅ to start right away, or ❌ to keep things "
                "as they are.")
    if action == "revise":
        where = "" if whole else f" ({label})"
        return (f"*Got it — I'll revise the plan{where}:*\n"
                f"_“{note}”_\n"
                "Send ✅ to apply, or ❌ to keep things as they are.\n"
                "_(Nothing changes until you confirm.)_")
    verb, outcome = ("Approve", "start the work") if action == "approve" else (action.title(), "proceed")
    return (f"*{verb} {label}?*\n"
            "Reply with more detail now — otherwise it auto-confirms in 7s.\n"
            f"  ✅ Confirm — {outcome}\n"
            "  ❌ Back — keep things as they are")


def stage_prompt(lang: str, *, stage: str, action: str, scope: str, points,
                 feedback: str = "") -> str:
    """Prompt for the analyses / plans gates (_handle_pipeline_gate)."""
    en_pts, ar_pts = _points(points)
    whole = scope == "all" or not en_pts
    note = (feedback or "").strip()
    if _ar(lang):
        subject = "التحليلات" if stage == "analyses" else "الخطط"
        label = subject + ("" if whole else f" (الخطوة {ar_pts})")
        if action == "revise" and not note:
            return (f"*خلّينا نعدّل {label}.*\n"
                    "اكتب شو بدك تغيّر، وبعدين ابعت ✅ لتطبيقه.\n"
                    "_(ما رح يتغيّر شي قبل ما تأكّد. ابعت ❌ للإلغاء.)_")
        if action == "revise":
            return (f"*تمام — رح عدّل {label}:*\n"
                    f"_“{note}”_\n"
                    "ابعت ✅ للتطبيق، أو ❌ لتبقى الأمور كما هي.\n"
                    "_(ما رح يتغيّر شي قبل ما تأكّد.)_")
        return (f"*نعتمد {label} ونبدأ؟*\n"
                "إذا عندك تفاصيل إضافية اكتبها الآن، وإلا بيتأكّد تلقائياً خلال 7 ثوانٍ.\n"
                "  ✅ تأكيد — ابدأ العمل\n"
                "  ❌ رجوع — بدون تغيير")
    subject = "analyses" if stage == "analyses" else "plans"
    scope_txt = "" if whole else f" (step {en_pts})"
    if action == "revise" and not note:
        return (f"*Let's update the {subject}{scope_txt}.*\n"
                "Tell me what you'd like to change, then send ✅ to apply it.\n"
                "_(Nothing changes until you confirm. Send ❌ to cancel.)_")
    if action == "revise":
        return (f"*Got it — I'll revise the {subject}{scope_txt}:*\n"
                f"_“{note}”_\n"
                "Send ✅ to apply, or ❌ to keep things as they are.\n"
                "_(Nothing changes until you confirm.)_")
    verb = "Approve" if action == "approve" else action.title()
    return (f"*{verb} the {subject}{scope_txt}?*\n"
            "Reply with more detail now — otherwise it auto-confirms in 7s.\n"
            "  ✅ Confirm\n"
            f"  ❌ Back — keep the {subject} as they are")
