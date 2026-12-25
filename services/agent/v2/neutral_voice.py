"""v2/neutral_voice.py — plan step text never opens in the first person plural.

squad-core is built by one person and speaks in a neutral voice (tests/test_no_we_our_user_text.py pins its own
strings). Model-written plan text can still slip: the judges' live copy (25 Dec 2026) showed an Arabic step titled
«منضيف رابط الخدمة…» («we're adding…»). The spec prompt asks for a verbal noun or an imperative; this is the
deterministic net behind it: a step's title / customer label / done-when / description that OPENS with a
first-person-plural verb is rewritten to the verbal noun («منضيف X» → «إضافة X», «Let's add X» → «Add X»).
Only the opening is touched, and only for known verbs; anything else is left as written. PURE, never raises.
"""
from __future__ import annotations

import re

from observability.logging import get_logger

_log = get_logger("squadcode.neutral_voice")

# first-person-plural stem (after the ن prefix) → verbal noun
_AR_VERBS = {
    "ضيف": "إضافة", "ضيّف": "إضافة", "عدل": "تعديل", "عدّل": "تعديل", "نشئ": "إنشاء", "حدث": "تحديث",
    "حدّث": "تحديث", "صلح": "إصلاح", "صلّح": "إصلاح", "كتب": "كتابة", "غير": "تغيير", "غيّر": "تغيير",
    "شيل": "إزالة", "حذف": "حذف", "بني": "بناء", "ربط": "ربط", "وثق": "توثيق", "وثّق": "توثيق", "عرض": "عرض",
    "نظف": "تنظيف", "نظّف": "تنظيف", "نقل": "نقل", "رتب": "ترتيب", "رتّب": "ترتيب", "حسن": "تحسين",
    "حسّن": "تحسين", "طبق": "تطبيق", "طبّق": "تطبيق", "ستخدم": "استخدام", "ختبر": "اختبار", "دعم": "دعم",
    "جهز": "تجهيز", "جهّز": "تجهيز", "فعل": "تفعيل", "فعّل": "تفعيل", "صحح": "تصحيح", "صحّح": "تصحيح",
    "رجع": "إرجاع", "رجّع": "إرجاع", "سجل": "تسجيل", "سجّل": "تسجيل", "حفظ": "حفظ", "منع": "منع",
    "تحقق": "التحقق من", "خلي": "جعل", "خلّي": "جعل", "عمل": "عمل", "ساوي": "عمل", "سوي": "عمل",
    "ضمن": "ضمان", "وحد": "توحيد", "وحّد": "توحيد", "فصل": "فصل", "حول": "تحويل", "حوّل": "تحويل",
}
# optional future particle, then the plural-prefixed verb: «رح نضيف», «سنضيف», «منضيف», «بنضيف», «نضيف»
_AR_OPEN = re.compile(r"^(\s*(?:[-*•]\s*|\d+[.)]\s*)?)(?:(?:رح|راح|ح|سوف|حن)\s+)?(?:من|بن|سن|لن|ن)(\S+)(\s*)")
_AR_LEAD = re.compile(r"^(\s*)(?:خلّينا|خلينا|دعنا|لنقم\s+ب)\s*")
_EN_OPEN = re.compile(r"^(\s*)(?:we(?:'ll| will| are going to|'re going to| need to| should| can)?|let'?s|let us)\s+(\w)",
                      re.I)


def neutral(text: str) -> str:
    """PURE. The text with a first-person-plural opening rewritten (English and Arabic); unchanged otherwise."""
    s = str(text or "")
    if not s.strip():
        return s
    try:
        m = _AR_LEAD.match(s)
        if m:
            s = m.group(1) + s[m.end():]
        m = _AR_OPEN.match(s)
        if m:
            stem = m.group(2).rstrip("،,:")
            noun = _AR_VERBS.get(stem) or _AR_VERBS.get(stem.replace("ّ", ""))
            if noun:
                return m.group(1) + noun + (m.group(3) or " ") + s[m.end():]
        m = _EN_OPEN.match(s)
        if m:
            return m.group(1) + m.group(2).upper() + s[m.end():]
    except Exception as e:  # noqa: BLE001 — never block a plan over wording
        _log.warning("neutral_voice.failed", error=type(e).__name__)
        return str(text or "")
    return s


def neutral_todo(t: dict) -> dict:
    """The todo dict (copied) with its customer-visible openings in the neutral voice."""
    if not isinstance(t, dict):
        return t
    out = dict(t)
    for k in ("title", "customer_label", "done_when", "description"):
        if isinstance(out.get(k), str):
            out[k] = neutral(out[k])
    if isinstance(out.get("data"), dict):
        d = dict(out["data"])
        for k in ("title", "customer_label", "done_when"):
            if isinstance(d.get(k), str):
                d[k] = neutral(d[k])
        out["data"] = d
    return out


__all__ = ["neutral", "neutral_todo"]
