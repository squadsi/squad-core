"""v2/translate_polish.py — customer-card translation quality (deploy 4b, 2026-11-08).

Incident: the Arabic M4 owner card (prod translator) shipped an English word mid-sentence
("… قبل merging …"). Two fixes on v2/language_layer.translate_from_english:

  translate-polish (default on): for script languages (ar, fa, ur, he, zh, ja, ko, ru,
    uk, hi, th) a post-translate check finds LEFTOVER plain English words — not inside
    protected spans (paths, ids, code, URLs), not ALLCAPS / CamelCase / with digits, not a
    kept technical term or tool name — and patches them deterministically: ONE small LLM
    call maps word -> target-language word (JSON), substituted at Latin word boundaries.
    Any failure = the translation as it was (never worse).
  ar-dialect-pref (default on): Arabic is rendered in the reader's stored dialect —
    flag store key SQ_AR_DIALECT (user scope = the session's phone/user id, then tenant,
    then global): levantine | gulf | egyptian | maghrebi | msa. Nothing stored = Modern
    Standard Arabic. The reader is read from cost.context (session_id / tenant_id), which
    every customer send path already carries.

.
"""
from __future__ import annotations

import contextvars
import json
import re
from typing import Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.translate_polish")
_OFF = ("off", "false", "0", "no")

SCRIPT_LANGS = frozenset({"ar", "fa", "ur", "he", "zh", "ja", "ko", "ru", "uk", "hi", "th"})
DIALECTS = {
    "levantine": "Levantine Arabic (Jordan / Palestine / Syria / Lebanon spoken dialect)",
    "gulf": "Gulf Arabic (spoken Khaleeji dialect)",
    "egyptian": "Egyptian Arabic (spoken dialect)",
    "maghrebi": "Maghrebi Arabic (spoken Darija)",
    "msa": "Modern Standard Arabic",
}
# Kept in English on purpose (the translator prompts say so) — never "leftovers".
KEEP = frozenset("""
api endpoint endpoints controller service services model models dto interface migration migrations
schema table tables column columns index query foreign key primary constraint cache middleware
repository enum null true false async await backend frontend crud rest graphql route request
response git github gitlab docker npm nuget pip alembic redis postgres pytest slack whatsapp
telegram json yaml html css javascript typescript python dotnet csharp java php ruby kotlin swift
react angular vue node next django flask laravel spring approve cancel retry execute pull push
commit branch main master
""".split())
_WORD_RX = re.compile(r"(?<![\w./\\-])[A-Za-z][a-z]{2,}(?:'[a-z]+)?(?![\w/\\-]|\.\w)")
_JSON_RX = re.compile(r"\{.*\}", re.S)
_NON_ASCII_LETTER = re.compile(r"[^\W\d_A-Za-z]")
_LATIN = re.compile(r"[A-Za-z]")
_TOKEN_SPLIT = re.compile(r"[^a-z0-9]+")


def _base(lang: str) -> str:
    return (str(lang or "en").strip().lower().replace("_", "-").split("-")[0]) or "en"


# ── dialect ─────────────────────────────────────────────────────────────────

_reader_cache: dict = {}


def _reader() -> tuple:
    """(user_id, tenant_id) of the current request, from cost.context."""
    try:
        from cost import context as _cc  # noqa: PLC0415
        c = _cc.get()
        sid, tenant = getattr(c, "session_id", None) or "", getattr(c, "tenant_id", None) or ""
    except Exception as e:  # noqa: BLE001
        _log.debug("translate_polish.no_context", error=type(e).__name__)
        return "", ""
    if not sid:
        return "", tenant
    if sid not in _reader_cache:
        user = ""
        try:
            import db  # noqa: PLC0415
            row = db.fetch_one("SELECT phone, tenant_id FROM v2_sessions WHERE id::text = %s", (sid,)) or {}
            user, tenant = row.get("phone") or "", tenant or row.get("tenant_id") or ""
        except Exception as e:  # noqa: BLE001
            _log.debug("translate_polish.session_lookup_failed", error=type(e).__name__)
        if len(_reader_cache) > 2000:
            _reader_cache.clear()
        _reader_cache[sid] = (user, tenant)
    return _reader_cache[sid]


_alias_cache: dict = {}


def _user_aliases(user_id: str, tenant_id: str = "") -> list:
    """users.id / email of the user a session phone (or Slack-mapped phone) belongs to
    (card-one-post 2026-11-18: SQ_AR_DIALECT stored on the user id never reached
    a card whose session only knew the phone). Read-only, cached; [] on any error."""
    key = (str(user_id), str(tenant_id))
    if key in _alias_cache:
        return _alias_cache[key]
    out: list = []
    try:
        import db  # noqa: PLC0415
        rows = db.fetch_all("SELECT id, email FROM users WHERE (phone = %s OR id = %s OR email = %s)"
                            + (" AND tenant_id = %s" if tenant_id else "") + " LIMIT 3",
                            (user_id, user_id, user_id) + ((tenant_id,) if tenant_id else ())) or []
        for r in rows:
            for v in (r.get("id"), r.get("email")):
                if v and str(v) != str(user_id) and str(v) not in out:
                    out.append(str(v))
    except Exception as e:  # noqa: BLE001
        _log.debug("translate_polish.alias_lookup_failed", error=type(e).__name__)
    if len(_alias_cache) > 2000:
        _alias_cache.clear()
    _alias_cache[key] = out
    return out


# card-one-post (2026-11-18): ONE dialect per card. The product's fixed Arabic lines are Levantine;
# for a reader with NO stored SQ_AR_DIALECT the card's layer-rendered sentences used MSA next to them
# (Fusha + Levantine in one card). card_sentences sets this for the duration of one card render.
CARD_DEFAULT_DIALECT = "levantine"
_CARD_DIALECT: contextvars.ContextVar = contextvars.ContextVar("sq_card_dialect", default="")


def card_dialect_override(dialect: str):
    """Set the dialect the translator uses for the current card render; returns the reset token."""
    return _CARD_DIALECT.set(dialect if dialect in DIALECTS else "")


def reset_card_dialect(token) -> None:
    try:
        _CARD_DIALECT.reset(token)
    except Exception as e:  # noqa: BLE001
        _log.debug("translate_polish.reset_card_dialect_failed", error=type(e).__name__)


# product-text-register (fusha2-squad 2026-11-18): text Squad writes INTO a repository / PR (How to
# use, draft hold, …) is product text — Arabic there is Modern Standard Arabic, never the reader's chat
# dialect. v2/product_register.product_text() sets this for the duration of such a render.
_PRODUCT_TEXT: contextvars.ContextVar = contextvars.ContextVar("sq_product_text", default=False)


def product_text_scope(on: bool = True):
    """Mark the current render as product text (Arabic → MSA); returns the reset token."""
    return _PRODUCT_TEXT.set(bool(on))


def reset_product_text(token) -> None:
    try:
        _PRODUCT_TEXT.reset(token)
    except Exception as e:  # noqa: BLE001
        _log.debug("translate_polish.reset_product_text_failed", error=type(e).__name__)


def in_product_text() -> bool:
    return bool(_PRODUCT_TEXT.get())


def stored_dialect(*, user_id: str = "", tenant_id: str = "", lookup: Optional[Callable] = None) -> str:
    """The reader's STORED dialect key, '' when none is stored (arabic_dialect says 'msa' for both)."""
    return arabic_dialect(user_id=user_id, tenant_id=tenant_id, lookup=lookup, _none="")


def arabic_dialect(*, user_id: str = "", tenant_id: str = "", lookup: Optional[Callable] = None,
                   _none: str = "msa") -> str:
    """Stored dialect key for the reader ('msa' when none / flag off)."""
    if _PRODUCT_TEXT.get():
        return _none
    if not (user_id or tenant_id) and _CARD_DIALECT.get():
        return _CARD_DIALECT.get()
    if not (user_id or tenant_id):
        user_id, tenant_id = _reader()
    real_store = lookup is None
    try:
        if lookup is None:
            from flags import service  # noqa: PLC0415
            lookup = service.get
        val = lookup("SQ_AR_DIALECT", tenant_id=tenant_id or None, user_id=user_id or None)
        if not val and user_id and real_store:   # the session carries a phone; the dialect is stored on users.id / email
            for alias in _user_aliases(user_id, tenant_id):
                val = lookup("SQ_AR_DIALECT", tenant_id=tenant_id or None, user_id=alias)
                if val:
                    break
    except Exception as e:  # noqa: BLE001
        _log.debug("translate_polish.dialect_lookup_failed", error=type(e).__name__)
        val = None
    key = str(val or "").strip().strip('"').lower()
    if key in DIALECTS:
        return key
    if _none == "msa":
        # owner-one-register (owner 2026-11-19): nothing stored → the chat register of the
        # product's own fixed Arabic lines (Levantine), never MSA translations next to them.
        return CARD_DEFAULT_DIALECT
    return _none


def lang_label(lang: str, default: str) -> str:
    """The translator's target-language name; Arabic carries the reader's dialect."""
    if _base(lang) != "ar":
        return default
    return DIALECTS[arabic_dialect()]


# ── leftover English ────────────────────────────────────────────────────────

def leftover_words(translated: str, protected_values: list, lang: str) -> list:
    """Plain English words left in a script-language translation (pure)."""
    if _base(lang) not in SCRIPT_LANGS or not translated:
        return []
    # only a REAL translation is polished: a translator fallback (English text) is left alone
    if len(_NON_ASCII_LETTER.findall(translated)) <= len(_LATIN.findall(translated)):
        return []
    shielded = set(_TOKEN_SPLIT.split(" ".join(str(v) for v in protected_values or []).lower()))
    out: list = []
    for m in _WORD_RX.finditer(translated):
        w = m.group(0)
        lw = w.lower()
        if lw in KEEP or lw in shielded:
            continue
        if any(c.isupper() for c in w[1:]):
            continue   # CamelCase / ALLCAPS identifiers
        if lw not in (x.lower() for x in out):
            out.append(w)
    return out[:20]


def _ask_llm(words: list, label: str) -> dict:
    from claude_runner import _get_litellm_model, model_out_limit, quick_llm  # noqa: PLC0415
    model, _ = _get_litellm_model("metadata")
    raw = quick_llm(messages=[
        {"role": "system", "content": (
            f"Translate each English word or phrase into {label} as it would read inside a short "
            "customer message. Reply with ONE JSON object mapping each input exactly to its "
            "translation, nothing else.")},
        {"role": "user", "content": json.dumps(words, ensure_ascii=False)}],
        task_type="metadata", max_tokens=model_out_limit(model)) or ""
    m = _JSON_RX.search(raw)
    return json.loads(m.group(0)) if m else {}


def patch_leftovers(translated: str, protected_values: list, lang: str, *,
                    ask: Optional[Callable] = None) -> str:
    """Replace leftover English words (see leftover_words). Never raises; any failure =
    the input unchanged."""
    words = leftover_words(translated, protected_values, lang)
    if not words:
        return translated
    script = re.compile(r"[^\x00-\x7F]")
    try:
        mapping = (ask or _ask_llm)(words, lang_label(lang, lang))
    except Exception as e:  # noqa: BLE001
        _log.warning("translate_polish.patch_failed", lang=lang, words=len(words), error=type(e).__name__)
        return translated
    out, done = translated, []
    for w in words:
        rep = str((mapping or {}).get(w) or "").strip()
        if not rep or not script.search(rep) or len(rep) > 60:
            continue
        out = re.sub(rf"(?<![\w./\\-]){re.escape(w)}(?![\w/\\-])", rep, out)
        done.append(w)
    _log.info("translate_polish.patched", lang=lang, found=len(words), patched=len(done))
    return out
