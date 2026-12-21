"""commands/handlers/help.py — auto-generated /help.

Single source of truth: whatever's registered shows up here. No
separate help string to keep in sync. Arabic users get the Arabic heading and
descriptions (DESC_AR, keyed by command name — tests/test_ar_button_labels.py
fails when a registered command has none); the commands themselves stay
English (they are typed).
"""
from __future__ import annotations

import logging

from ..context import CommandContext
from ..registry import all_specs, register_handler
from ..result import CommandResult


@register_handler(
    name="help",
    description="Show available commands",
    scope="tenant_member",
)
async def cmd_help(ctx: CommandContext) -> CommandResult:
    ar = help_lang(ctx).startswith("ar")
    lines = ["*الأوامر*" if ar else "*Commands*", ""]
    for spec in all_specs():
        # Filter by channel — don't expose admin commands on consumer
        # channels. `()` means "all channels".
        if spec.channels and ctx.channel not in spec.channels:
            continue
        # Flag-dark commands stay hidden.
        _vis = getattr(spec.handler, "sq_visible", None)
        if _vis is not None and not _vis(ctx):
            continue
        # Build a one-line signature: /name <required> [optional]
        sig_parts = [f"/{spec.name}"]
        for arg in spec.args:
            if arg in spec.optional_args:
                sig_parts.append(f"[{arg}]")
            else:
                sig_parts.append(f"<{arg}>")
        sig = " ".join(sig_parts)
        desc = (DESC_AR.get(spec.name) if ar else "") or spec.description
        lines.append(f"`{sig}` — {desc}")
    return CommandResult.ok("\n".join(lines))


_log = logging.getLogger(__name__)

# 2026-10-26 (owner): Arabic users see Arabic — /help included.
DESC_AR = {
    "analyze": "ابحث بالكود عن جواب سؤال — بينحفظ لترجعله",
    "ask": "اسأل سؤال عن مساحة عملك — جواب مفيد وبينحفظ",
    "build": "حوّل تحليل محفوظ لـPR (مثلاً /build AN-XXXX)",
    "cancel": "وقّف مهمة ماشية (مثلاً /cancel S-A4F2H7)",
    "epic": "حوّل مستند/PRD لخطة بناء على مراحل (تحليل ← موافقة ← بناء)",
    "feature": "صمّم ميزة جديدة سوا، وبعدين سلّمها للبناء",
    "find": "دوّر بالسجلات (logs) المربوطة، مثلاً /find timeout error last 2h",
    "help": "اعرض الأوامر",
    "hunter": "دوّر بريبو على أخطاء مثبتة (فحص ← فرز ← إثبات)",
    "incidents": "مشاكل السجلات المفتوحة (للأدمن) — /incidents [new|fixing|fixed|ignored]",
    "link": "اربط تطبيق دردشة تاني بحسابك (/link telegram)",
    "list": "آخر 10 مهام إلك",
    "project": "بلّش مشروع وأدره (نقاش البداية، ورقة المشروع، مين بيقرّر)",
    "projects": "مشاريعك وشو ناطرك",
    "prs": "الـPRs القديمة من Squad — سكّرها، خلّيها، أو حوّلها لطلب جديد",
    "retry": "أعد تشغيل مرحلة فشلت (مثلاً /retry S-A4F2H7.M3)",
    "skip": "تخطّى مرحلة وكمّل (مثلاً /skip S-A4F2H7.M3)",
    "status": "شغلك: المهمة الحالية (أو وحدة بالكود / مشروع بالاسم)",
}


def help_lang(ctx: CommandContext) -> str:
    """The reader's language: the context locale, else the user's saved language."""
    if (ctx.locale or "en").startswith("ar"):
        return "ar"
    if not ctx.user_id:
        return "en"
    try:
        from initiatives import store  # noqa: PLC0415
        return ((store.get_user(ctx.user_id, ctx.tenant_id) or {}).get("lang") or "en").lower()
    except Exception as e:  # noqa: BLE001 — English help beats no help
        _log.debug("help_lang_failed: %s", str(e)[:120])
        return "en"
