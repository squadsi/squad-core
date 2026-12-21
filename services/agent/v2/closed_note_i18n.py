"""v2/closed_note_i18n.py — the closed-plan note in the request's STORED language
.

Before: session_isolation.closed_note / session_ux.closed_card_note were hard-coded
English + one Arabic dialect string, so a Turkish or German requester who tapped a button
on a closed plan got English (or whatever the per-message detector guessed from an emoji).

Now (same pattern as the M4 migration card, v2/migration_owner): the note is composed ONCE
in English — keeping the same-thread wording "I have N questions for you first, here in this
thread" — and rendered once through the shared language layer
(v2/language_layer.translate_from_english) into the request's stored language
(customer_outbound.session_lang: the request anchor's lang, else the session's [lang:xx] tag;
never re-detected from the click). That layer is deploy 4b's path, so the note gets the same
treatment as every customer card: leftover English words patched and
Arabic in the reader's stored dialect (ar-dialect-pref / flag store SQ_AR_DIALECT,
user > tenant > global, none = MSA). The reader is the CLOSED request's session (cost.context
is scoped to it for the one translate call). English on any failure. The rendered note is
marked pre-localized so the outbound path never translates it twice. Never raises.

Rollback: closed-note-i18n off (legacy wording).
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.closed_note_i18n")

_CACHE: dict = {}
_CACHE_MAX = 300


def enabled() -> bool:
    return True


def stored_lang(session: Optional[dict]) -> str:
    try:
        from v2.customer_outbound import session_lang  # noqa: PLC0415
        return session_lang(session or {}) or "en"
    except Exception as e:  # noqa: BLE001
        _log.warning("closed_note_i18n.lang_failed", error=type(e).__name__)
        return "en"


async def _layer_translate(text: str, lang: str) -> str:
    from v2.language_layer import translate_from_english  # noqa: PLC0415 — d4b polish + dialect
    return await translate_from_english(text, lang)


async def render(en_text: str, lang: Any, *, tenant_id: str = "", user_id: str = "",
                 session_id: str = "", translate: Optional[Callable] = None) -> str:
    """English note -> the reader's language (pre-localized), English on failure / 'en'."""
    from cost import context as _cc  # noqa: PLC0415
    from v2 import migration_owner as _mo
    from v2 import prelocalized as _pl
    from v2 import translate_polish as _tp
    L = _mo.base_lang(lang)
    if not en_text or L == "en":
        return en_text
    dialect = ""
    if L == "ar":
        try:
            dialect = _tp.arabic_dialect(user_id=user_id, tenant_id=tenant_id)
        except Exception as e:  # noqa: BLE001
            _log.debug("closed_note_i18n.dialect_failed", error=type(e).__name__)
            dialect = "msa"
    key = (L, dialect, en_text)
    if key in _CACHE:
        return _CACHE[key]
    token = None
    try:
        token = _cc.update(session_id=session_id or None, tenant_id=tenant_id or None)
        out = await (translate or _layer_translate)(en_text, L)
    except Exception as e:  # noqa: BLE001
        _log.warning("closed_note_i18n.translate_failed", lang=L, error=type(e).__name__)
        out = ""
    finally:
        if token is not None:
            _cc.reset(token)
    if not isinstance(out, str) or not out.strip() or out.strip() == en_text.strip():
        return en_text   # not cached: the outbound path may still localise it
    res = _pl.mark(_mo.finish(_pl.strip(out), L))
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.clear()
    _CACHE[key] = res
    _log.info("closed_note_i18n.rendered", lang=L, dialect=dialect or None)
    return res


async def note_for(session: dict, en_text: str, *, tenant_id: str = "",
                   translate: Optional[Callable] = None) -> str:
    s = session or {}
    return await render(en_text, stored_lang(s), tenant_id=tenant_id or str(s.get("tenant_id") or ""),
                        user_id=str(s.get("phone") or ""), session_id=str(s.get("id") or ""),
                        translate=translate)


__all__ = ["enabled", "stored_lang", "render", "note_for"]
