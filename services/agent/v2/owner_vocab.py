"""v2/owner_vocab.py — owner chat speaks in the owner's own words.

Owner, 2026-11-24 (spec_6c22aa7fa587461c): she wrote «فانل / الفانلز», «العرض الإضافي (order bump)» and
«صفحة الدفع»; the clarifier — written in English by discovery and machine-translated downstream — came back as
«بأي قمع المبيعات», «('طلبية عرض إضافي')» and «جاوب باختصار، والوكيل رح يكمل الباقي». An owner reads those as
somebody else's product: a translation of her own word, a quoted gloss, and «the agent» talking about itself.

Rules (all tenants, all channels; flag default ON, "off" = the previous behaviour):
  1. align(): for each known product concept (funnel, order bump, checkout page, coupon, dashboard), when the owner's
     request uses one form of it, every other Arabic rendering of the same concept in the outgoing text is replaced by
     the owner's form (the proclitic و/ف/ب/ل/ك and the article ال are kept);
  2. a quoted gloss in brackets right after a term — «العرض الإضافي ('طلبية عرض إضافي')» — is dropped, and straight
     quotes around a short Arabic term are removed («'منتج'» → «منتج»);
  3. Squad never calls itself «الوكيل» in owner chat: «والوكيل رح يكمل / سيكمل الباقي» → «وأنا بكمّل / سأكمل
     الباقي», any other «الوكيل» → «Squad».
Only lines written in Arabic are touched; lines with code spans or links are left alone.
PURE functions; never raise (on any error the text goes out as it came in).
"""
from __future__ import annotations

import json
import re
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.owner_vocab")

_OFF = ("0", "off", "false", "no")
_AR = "\u0600-\u06FF"
_LET = "\u0621-\u064A\u066E-\u06D3\u06FA-\u06FF"    # letters only: «،» / «؟» end a word
_TASHKEEL = re.compile("[\u064B-\u0652\u0670\u0640]")


def on(tenant_id: str = "") -> bool:
    return "on" not in _OFF


def _norm(s: str) -> str:
    s = _TASHKEEL.sub("", s or "")
    return s.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا").replace("ى", "ي")


# concept → (owner forms (indefinite, definite) — the first one found in the owner's text wins,
#            other renderings (indefinite, definite) — replaced by the owner's form)
# A rendering is never replaced when the owner used that very rendering herself.
_CONCEPTS: tuple = (
    ("funnel",
     (("فانل", "الفانل"), ("فانلز", "الفانلز"), ("فنل", "الفنل"), ("قمع", "القمع")),
     (("قمع المبيعات", "القمع المبيعات"), ("قمع مبيعات", "القمع المبيعات"), ("قمعات المبيعات", "القمعات المبيعات"),
      ("مسار المبيعات", "المسار المبيعات"), ("مسار مبيعات", "مسار المبيعات"), ("مسار التحويل", "مسار التحويل"),
      ("قمعات", "القمعات"), ("قمع", "القمع"))),
    ("order_bump",
     (("عرض إضافي", "العرض الإضافي"), ("عرض اضافي", "العرض الاضافي"), ("أوردر بامب", "الأوردر بامب"),
      ("اوردر بامب", "الاوردر بامب")),
     (("طلبية عرض إضافي", "طلبية العرض الإضافي"), ("طلبية عرض اضافي", "طلبية العرض الاضافي"),
      ("عرض الطلب الإضافي", "عرض الطلب الإضافي"), ("عرض زيادة الطلب", "عرض زيادة الطلب"),
      ("زيادة الطلب", "زيادة الطلب"), ("أوردر بامب", "الأوردر بامب"), ("اوردر بامب", "الاوردر بامب"))),
    ("checkout",
     (("صفحة الدفع", "صفحة الدفع"),),
     (("صفحة الخروج", "صفحة الخروج"), ("صفحة السداد", "صفحة السداد"), ("صفحة إتمام الشراء", "صفحة إتمام الشراء"),
      ("صفحة اتمام الشراء", "صفحة اتمام الشراء"))),
    ("coupon",
     (("كوبون", "الكوبون"), ("كوبونات", "الكوبونات")),
     (("قسيمة خصم", "قسيمة الخصم"), ("قسائم الخصم", "قسائم الخصم"), ("قسيمة", "القسيمة"), ("قسائم", "القسائم"))),
    ("dashboard",
     (("لوحة التحكم", "لوحة التحكم"),),
     (("لوحة القيادة", "لوحة القيادة"), ("لوحة الإدارة", "لوحة الإدارة"), ("لوحة الادارة", "لوحة الادارة"))),
)
_PLURAL = frozenset({"قمعات", "قمعات المبيعات", "قسائم", "قسائم الخصم"})
_OWNER_PLURAL = {"فانل": "فانلز", "فنل": "فنلز", "قمع": "قمعات", "كوبون": "كوبونات"}
_OWNER_SINGULAR = {v: k for k, v in _OWNER_PLURAL.items()}
_PROCLITICS = ("وب", "ول", "فب", "فل", "وك", "و", "ف", "ب", "ل", "ك")


def _present(text_norm: str, form: tuple) -> bool:
    for f in form:
        if re.search(f"(?<![{_LET}])(?:{'|'.join(_PROCLITICS)})?{re.escape(_norm(f))}(?![{_LET}])", text_norm):
            return True
    return False


def owner_forms(owner_text: str) -> dict:
    """PURE. concept → (indefinite, definite) form the owner used in her request ({} when none)."""
    n = _norm(owner_text or "")
    out = {}
    for concept, owner, _other in _CONCEPTS:
        for form in owner:
            if _present(n, form):
                out[concept] = form
                break
    return out


def _variants(indef: str, definite: str) -> list:
    """[(surface, proclitic, definite?)] — every way the rendering can be glued in Arabic."""
    out = []
    for p in ("",) + _PROCLITICS:
        out.append((p + indef, p, False))
        if definite == indef:
            continue
        if definite.startswith("ال") and p.endswith("ل"):
            out.append((p + "ل" + definite[2:], p, True))       # ل + ال → لل
        else:
            out.append((p + definite, p, True))
    return out


def _render(owner: tuple, proclitic: str, definite: bool, plural: bool) -> str:
    indef, deff = owner
    if plural and indef in _OWNER_PLURAL:
        indef = _OWNER_PLURAL[indef]
        deff = "ال" + indef
    elif not plural and indef in _OWNER_SINGULAR:      # she wrote «الفانلز»: one funnel is «الفانل», not «الفانلز»
        indef = _OWNER_SINGULAR[indef]
        deff = "ال" + indef
    word = deff if definite else indef
    if definite and word.startswith("ال") and proclitic.endswith("ل"):
        return proclitic + "ل" + word[2:]
    return proclitic + word


_GLOSS = re.compile(r"\s*\(\s*['\"«“‘]([^()'\"«»“”‘’\n]{1,40})['\"»”’]\s*\)")
_SQUOTE = re.compile(f"['‘]([{_AR}][{_AR} ]{{0,30}}[{_AR}]|[{_AR}])['’]")
_AGENT_FINISH = re.compile("(?:و\\s*)?الوكيل\\s+(رح\\s+|راح\\s+|ح|س|ب)?(?:ي)?كمّ?ل\\s+الباقي")
_AGENT = re.compile(f"(?<![{_LET}])(و|ف|ب|ك)?الوكيل(?![{_LET}])")


def _finish(m: re.Match) -> str:
    return "وأنا سأكمل الباقي" if (m.group(1) or "") == "س" else "وأنا بكمّل الباقي"


def _is_ar_line(line: str) -> bool:
    return len(re.findall(f"[{_AR}]", line)) >= 4


def align(text: Optional[str], owner_text: str = "") -> Optional[str]:
    """PURE. text in the owner's own words (see the module doc). Never raises."""
    if not text or not isinstance(text, str):
        return text
    try:
        forms = owner_forms(owner_text) if owner_text else {}
        owner_norm = _norm(owner_text or "")
        out = []
        for line in text.split("\n"):
            if not _is_ar_line(line) or "\x60" in line or "://" in line:
                out.append(line)
            else:
                out.append(_align_line(line, forms, owner_norm))
        return "\n".join(out)
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_vocab.align_failed", error=type(e).__name__)
        return text


def _align_line(line: str, forms: dict, owner_norm: str) -> str:
    s = line
    for concept, _owner, others in _CONCEPTS:
        own = forms.get(concept)
        if not own:
            continue
        for other in others:
            if _present(owner_norm, other) or _norm(other[0]) == _norm(own[0]):
                continue                    # the owner used this very rendering herself: it is her word
            plural = other[0] in _PLURAL
            for surface, proc, definite in sorted(_variants(*other), key=lambda v: -len(v[0])):
                rx = re.compile(f"(?<![{_LET}]){re.escape(surface)}(?![{_LET}])")
                s = rx.sub(lambda _m, p=proc, d=definite, pl=plural: _render(own, p, d, pl), s)
    s = _GLOSS.sub("", s)                   # «العرض الإضافي ('طلبية عرض إضافي')» → «العرض الإضافي»
    s = _SQUOTE.sub(r"\1", s)               # «'منتج'» → «منتج»
    s = _AGENT_FINISH.sub(_finish, s)       # Squad never calls itself «the agent»
    s = _AGENT.sub(lambda m: (m.group(1) or "") + "Squad", s)
    try:   # no «أفضل تخمين … يحتاجان تأكيداً», «أنا متأكد تقريباً», «من رقم المرجع:» in owner chat
        from v2 import plan_card_owner as _pco  # noqa: PLC0415
        s = _pco.scrub_line(s)
    except Exception as e:  # noqa: BLE001
        _log.debug("owner_vocab.plan_scrub_failed", error=type(e).__name__)
    return s


# pr-body-owner-vocab (Alex 2026-11-24, spec_6c22aa7fa587461c): the PR bodies of her funnel request said «القمع» /
# «قمع البيع العام» / «لأحد القمع» while she wrote «الفانلز» — the chat was aligned, the PR was not.
# A PR body is markdown: code spans, links, HTML comments and tables' code cells are never touched; the Arabic prose
# between them is aligned like a chat line.
_PROTECT = re.compile(r"(\x60[^\x60\n]*\x60|<!--.*?-->|https?://\S+|\[[^\]\n]*\]\([^)\n]*\))")


def pr_on(tenant_id: str = "") -> bool:
    return "on" not in _OFF and on(tenant_id)


def align_prose(text: Optional[str], owner_text: str = "") -> Optional[str]:
    """PURE. align() for markdown: only the prose between code spans / links / HTML comments. Never raises."""
    if not text or not isinstance(text, str) or not owner_text:
        return text
    try:
        forms = owner_forms(owner_text)
        if not forms:
            return text
        owner_norm = _norm(owner_text)
        out = []
        for line in text.split("\n"):
            if not _is_ar_line(line):
                out.append(line)
                continue
            parts = _PROTECT.split(line)
            out.append("".join(p if (i % 2 or not _is_ar_line(p)) else _align_terms(p, forms, owner_norm)
                               for i, p in enumerate(parts)))
        return "\n".join(out)
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_vocab.align_prose_failed", error=type(e).__name__)
        return text


def _align_terms(s: str, forms: dict, owner_norm: str) -> str:
    """The concept terms only (a PR body keeps its quotes and never says «الوكيل» anyway)."""
    for concept, _owner, others in _CONCEPTS:
        own = forms.get(concept)
        if not own:
            continue
        for other in others:
            if _present(owner_norm, other) or _norm(other[0]) == _norm(own[0]):
                continue
            plural = other[0] in _PLURAL
            for surface, proc, definite in sorted(_variants(*other), key=lambda v: -len(v[0])):
                rx = re.compile(f"(?<![{_LET}]){re.escape(surface)}(?![{_LET}])")
                s = rx.sub(lambda _m, p=proc, d=definite, pl=plural: _render(own, p, d, pl), s)
    return s


def owner_text_of(session: Optional[dict]) -> str:
    """The owner's own request text of a session ('' when unknown). Never raises."""
    try:
        if not isinstance(session, dict):
            return ""
        d = session.get("data") or {}
        if isinstance(d, str):
            d = json.loads(d)
        for k in ("original_text", "discovery_message"):
            v = (d or {}).get(k)
            if isinstance(v, str) and v.strip():
                return v
        msgs = session.get("messages") or []
        if isinstance(msgs, str):
            msgs = json.loads(msgs)
        for m in msgs:
            if isinstance(m, dict) and m.get("role") == "user" and (m.get("text") or "").strip():
                return str(m.get("text"))
    except Exception as e:  # noqa: BLE001
        _log.debug("owner_vocab.owner_text_failed", error=type(e).__name__)
    return ""


def for_session(text: Optional[str], session: Optional[dict]) -> Optional[str]:
    """The outbound hook (owner_dialect_guard.last_mile, every sender). Never raises."""
    if not text or not isinstance(text, str):
        return text
    try:
        tid = str((session or {}).get("tenant_id") or "") if isinstance(session, dict) else ""
        if not on(tid):
            return text
        out = align(text, owner_text_of(session))
        if out != text:
            _log.info("owner_vocab.aligned", sid=str((session or {}).get("id") or "")[:12])
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_vocab.for_session_failed", error=type(e).__name__)
        return text


__all__ = ["align", "align_prose", "for_session", "on", "pr_on", "owner_forms", "owner_text_of"]
