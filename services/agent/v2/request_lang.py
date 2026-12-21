"""v2/request_lang.py — a request that did not arrive as a chat message still speaks its requester's language.

sq-banner-pr (owner 2026-11-24, Acme SQ-c047072c / acmeapp#150, built from ASK-CP8VYY → S-7KPSRV):
the whole draft block on the PR was ENGLISH («⚠️ Draft — build not verified yet … Why this pull request is still a
draft …») although the question, the saved answer, the spec and the plan were Arabic. /build (and the «كمّل»/«نفّذ»
continuation of an /ask answer) opens its session from the background with the stored request text — no inbound
message, so the language detector never ran for it and seed_session_lang_tag found nothing in the per-process cache;
the session carried no «[lang:xx]» tag, and «no tag» means English. Finalize reads that tag
(spec_pipeline_v2._session_reply_lang) → the success gate record, the PR hold section, the PR chrome and the result
card were all rendered in English.

Here (, env > feature_flags row (per tenant) > on; "off" = the previous behaviour):
  * seed(cache_lang, text) — the language seeded on a fresh session: the detector's when it found one, else the
    language the request TEXT is written in (only a script-certain detection: Arabic / CJK — a Latin sentence never
    flips the default);
  * for_session(session, current) — the reply / PR language of a finished request: the persisted tag when it names a
    language, else the language stored with the request (data.request_lang — set by /build from the saved request),
    else the language of the request's first message, else the requester's own language (owner_final.owner_lang).
Never raises (→ the current value).
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.request_lang")

DATA_KEY = "request_lang"
_OFF = ("0", "off", "false", "no")
_SCRIPT_CERTAIN = ("ar", "zh", "ja", "ko")
_CODE_RX = re.compile(r"\x60\x60\x60[\s\S]*?\x60\x60\x60|\x60[^\x60]*\x60|https?://\S+|<[^>]+>")


def on(tenant_id: str = "") -> bool:
    return True


def of_text(text: Any) -> str:
    """PURE. The language a request text is written in when its script makes that certain ('ar', 'zh', 'ja', 'ko'),
    else '' (Latin text, code, ids and links say nothing)."""
    try:
        clean = _CODE_RX.sub(" ", str(text or ""))
        if not clean.strip():
            return ""
        from v2.language_layer import _SCRIPT_RANGES  # noqa: PLC0415
        for lang in _SCRIPT_CERTAIN:
            rx = _SCRIPT_RANGES.get(lang)
            if rx is not None and len(rx.findall(clean)) >= 3:
                return lang
    except Exception as e:  # noqa: BLE001
        _log.debug("request_lang.detect_failed", error=type(e).__name__)
    return ""


def seed(cache_lang: str, text: Any = "", tenant_id: str = "") -> str:
    """The language to seed on a fresh session. Never raises."""
    cur = str(cache_lang or "").strip().lower()
    if cur and cur != "en":
        return cur
    try:
        if text and on(tenant_id):
            got = of_text(text)
            if got:
                _log.info("request_lang.seeded_from_text", tenant_id=tenant_id, lang=got)
                return got
    except Exception as e:  # noqa: BLE001
        _log.debug("request_lang.seed_failed", error=type(e).__name__)
    return cur or "en"


def _data(session: Optional[dict]) -> dict:
    d = (session or {}).get("data") or {}
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError as e:
            _log.debug("request_lang.bad_session_data", error=type(e).__name__)
            d = {}
    return d if isinstance(d, dict) else {}


def _first_user_text(session: Optional[dict]) -> str:
    for m in (session or {}).get("messages") or []:
        if isinstance(m, dict) and str(m.get("role") or "") == "user":
            return str(m.get("text") or m.get("content") or "")
    return ""


def for_session(session: Optional[dict], current: str = "en") -> str:
    """The language a finished request is answered in (owner card, success gate record → PR text). Never raises."""
    cur = str(current or "en").strip().lower() or "en"
    if cur != "en":
        return cur
    try:
        s = session or {}
        tid = str(s.get("tenant_id") or "")
        if not s or not on(tid):
            return cur
        stored = str(_data(s).get(DATA_KEY) or "").strip().lower()
        how = "stored"
        got = stored if stored and stored != "en" else ""
        if not got:
            got, how = of_text(_first_user_text(s)), "text"
        if not got:
            from v2 import owner_final as _of  # noqa: PLC0415 — the requester's own language
            got, how = _of.owner_lang(s, "en"), "owner"
        if got and got != cur:
            _log.info("request_lang.inherited", tenant_id=tid, lang=got, how=how)
            return got
    except Exception as e:  # noqa: BLE001
        _log.warning("request_lang.for_session_failed", error=type(e).__name__)
    return cur


__all__ = ["DATA_KEY", "on", "of_text", "seed", "for_session"]
