"""v2/orchestration/text_intents.py — approval/rejection/cancel word
matching (multi-lingual, unicode-safe).

Extracted VERBATIM from the frozen session_orchestrator_v2 in excellence
P0.3 so live consumers (spec_orchestrator cancel-during-generation, the
review flows) stop borrowing from a deleted module. Pure — no I/O.
"""
from __future__ import annotations

import unicodedata as _ud_action

_ACTION_PUNCT_TRIM = "!. \t\u200b"


def _strip_arabic_diacritics(s: str) -> str:
    """Remove Arabic tashkeel (combining marks) so نَعَم and نعم match."""
    return "".join(c for c in s if _ud_action.category(c) != "Mn")


def _normalize_action(text: str) -> str:
    """Unicode-safe normalization for session-action word matching."""
    if not text:
        return ""
    s = _ud_action.normalize("NFKC", text).strip().casefold()
    s = _strip_arabic_diacritics(s)
    return s.rstrip(_ACTION_PUNCT_TRIM)


_APPROVAL_WORDS: frozenset[str] = frozenset({
    # English
    "yes", "y", "ok", "okay", "approve", "approved",
    "proceed", "go", "ship", "yep", "yeah",
    # Arabic
    "نعم",            # na'am — yes
    "موافق",          # muwāfiq — agreed
    "تمام",           # tamām — ok (also Turkish)
    "طيب",            # ṭayyib — ok/good
    "حسنا", "حسن",    # ḥasanan — ok
    "ماشي",           # māshī — ok (colloquial)
    "اوك", "أوك",     # ok (transliterated)
    "اجل", "أجل",     # ajal — yes
    # Turkish
    "evet", "tamam", "olur", "onayla", "onaylandı", "peki",
    # Spanish
    "sí", "si", "vale", "aprobado", "adelante",
    # French
    "oui", "approuvé", "approuve", "d'accord", "daccord",
})

_REJECT_WORDS: frozenset[str] = frozenset({
    # English
    "no", "n", "nope", "reject", "rejected", "nah",
    # Arabic
    "لا",             # lā — no
    "كلا",            # kallā — no/not at all
    "ارفض", "أرفض",   # arfuḍ — I reject
    "رفض",            # rafḍ — rejected
    "مش", "مو",       # colloquial "not"
    # Turkish
    "hayır", "hayir", "reddet", "reddedildi", "yok",
    # Spanish (note: "no" already in English set)
    "rechazar", "rechazado",
    # French
    "non", "refuser", "refusé", "refuse",
})

_CANCEL_WORDS: frozenset[str] = frozenset({
    # English
    "cancel", "stop", "abort", "quit",
    # Arabic
    "إلغاء", "الغاء", "إلغ", "ألغي", "الغي",
    "توقف", "اوقف", "أوقف",
    "وقف", "بطل",     # wa''if / baṭṭil — stop (Levantine; diacritics stripped)
    "الغيه", "ألغيه", "الغيها", "ألغيها",
    "كنسل", "كانسل",  # kansil — transliterated
    # Turkish
    "iptal", "dur", "durdur", "vazgeç", "vazgec",
    # Spanish
    "cancelar", "parar", "detener", "abortar",
    # French
    "annuler", "arrêter", "arreter",
})


def _is_approval(text: str) -> bool:
    """True if the message is an approval (✅ prefix or a plain approval word).

    Whole-message match only for words — 'yes please fix' is NOT approval,
    preventing false positives on feedback that happens to contain 'yes'.
    """
    if not text:
        return False
    if text.strip().startswith("\u2705"):
        return True
    return _normalize_action(text) in _APPROVAL_WORDS


def _is_rejection(text: str) -> bool:
    """True if the message is a rejection (❌ prefix or a plain reject word)."""
    if not text:
        return False
    if text.strip().startswith("\u274c"):
        return True
    return _normalize_action(text) in _REJECT_WORDS


def _is_cancel(text: str) -> bool:
    """True if the message is a cancel/stop command (EN/AR/TR/ES/FR)."""
    if not text:
        return False
    return _normalize_action(text) in _CANCEL_WORDS


# ── Cancel INTENT (whole-message word OR a short cancel phrase) ──────────
# 2026-10-31 (web chat): "cancel — this was only a test" typed while Squad
# was asking a clarifying question was NOT a cancel (whole-message match
# only) → it was scored as the ANSWER, the gate proceeded and the grounded
# discovery path opened a NEW clarification. A reply that LEADS with a cancel
# word and then only adds filler ("please", "it", "the request", "من فضلك")
# or an explanation after a separator ("cancel — …", "stop, …", "وقف، …") is
# a cancel too. A cancel word followed by real content ("stop the timer at
# zero", "وقف التايمر") stays an answer.
_CANCEL_PHRASES: tuple[tuple[str, ...], ...] = (
    ("never", "mind"), ("nevermind",), ("forget", "it"), ("forget", "about", "it"),
    ("call", "it", "off"),
    ("انسى", "الموضوع"), ("انسى",), ("لا", "تكمل"),
)
_CANCEL_PREFIX = frozenset({
    "no", "please", "pls", "ok", "okay", "just", "actually", "hey", "squad",
    "لا", "خلص", "بس", "طيب", "يا", "رجاء", "لو", "سمحت",
})
_CANCEL_FILLER = frozenset({
    "please", "pls", "it", "this", "that", "now", "all", "everything", "request",
    "task", "thanks", "thank", "you", "ok", "the", "my", "for", "pleaseee",
    "الطلب", "طلبي", "هاد", "هاذا", "هذا", "هيك", "خلص", "كلو", "كله", "كل", "شي",
    "لو", "سمحت", "من", "فضلك", "رجاء", "هلق", "هلا", "الان", "الموضوع", "الشغل", "شكرا",
    "يا", "squad",
})
_CANCEL_SEPARATORS = frozenset("—–-:;,.!،؛")
_ALEF = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه"})


def _intent_tokens(text: str) -> list[str]:
    import re  # noqa: PLC0415
    s = _ud_action.normalize("NFKC", text or "").strip().casefold()
    s = _strip_arabic_diacritics(s).translate(_ALEF).replace("\u0640", "")  # tatweel
    # in-word hyphens stay inside the token ("stop-loss" is content, not "stop -")
    return re.findall(r"[\w']+(?:-[\w']+)*|[—–\-:;,.!،؛]", s)


_CANCEL_WORDS_NORM = frozenset(w.translate(_ALEF) for w in _CANCEL_WORDS)
_CANCEL_PREFIX = frozenset(w.translate(_ALEF) for w in _CANCEL_PREFIX)
_CANCEL_FILLER = frozenset(w.translate(_ALEF) for w in _CANCEL_FILLER)


def is_cancel_intent(text: str) -> bool:
    """True if the reply means "cancel / stop this" (see block comment).

    Superset of _is_cancel: every bare cancel word still matches. Used where a
    reply would otherwise be consumed as an ANSWER (clarification, kickoff).
    Conservative on content: a cancel word followed by anything other than
    filler (and no separator right after it) is NOT a cancel."""
    if not text:
        return False
    if _is_cancel(text):
        return True
    toks = _intent_tokens(text)
    while toks and toks[0] in _CANCEL_SEPARATORS:
        toks = toks[1:]
    if len(toks) > 40:   # a paragraph is an answer, not a cancel
        return False
    i = 0
    # up to two leading politeness/negation words ("no, cancel", "لا خلص وقف")
    for _ in range(2):
        if i < len(toks) and toks[i] in _CANCEL_PREFIX and not _lead_at(toks, i):
            i += 1
            while i < len(toks) and toks[i] in _CANCEL_SEPARATORS:
                i += 1
    n = _lead_at(toks, i)
    if not n:
        return False
    rest = toks[i + n:]
    if not rest or rest[0] in _CANCEL_SEPARATORS:
        return True
    return all(t in _CANCEL_FILLER or t in _CANCEL_SEPARATORS for t in rest)


def _lead_at(toks: list[str], i: int) -> int:
    """Length of the cancel word/phrase starting at toks[i] (0 = none)."""
    if i >= len(toks):
        return 0
    for ph in _CANCEL_PHRASES:
        ph_n = tuple(w.translate(_ALEF) for w in ph)
        if tuple(toks[i:i + len(ph_n)]) == ph_n:
            return len(ph_n)
    return 1 if toks[i] in _CANCEL_WORDS_NORM else 0
