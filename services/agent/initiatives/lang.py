"""initiatives/lang.py — the ONE language rule for every Projects message.

Owner 2026-10-27: an Arabic owner got the "architecture answered" notice and
the project status card in English — callers of initiatives.notify.send
passed no language (default "en") and users.lang is 'en' by column default.

Every user-facing Projects message (notify kinds, guide pushes, status /
timeline / progress cards, background jobs) resolves its language here:

  1. the user's preferred language — users.lang when it is set to anything
     but the column default 'en' (the default can't tell "chose English"
     from "never chose");
  2. the project's language — the language its kickoff (or inventory
     review / repo wait) was held in (charter_json.kickoff.lang, ...);
  3. the language the user last wrote in (conversation_context.lang);
  4. the caller's hint (e.g. the language of the request being answered);
  5. 'en'.

Returns 'ar' or 'en' (the two copies every message is written in).
Never raises.
"""
from __future__ import annotations

import json
import re
from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)


def norm(lang: str) -> str:
    """'ar' / 'en' / '' (unknown)."""
    lg = str(lang or "").strip().lower()
    if not lg:
        return ""
    return "ar" if lg.startswith("ar") else "en"


def preferred(user: Optional[dict]) -> str:
    """users.lang when explicitly non-default; '' otherwise."""
    lg = str((user or {}).get("lang") or "").strip().lower()
    if not lg or lg == "en":
        return ""
    return norm(lg)


def _charter(ini: Optional[dict]) -> dict:
    cj = (ini or {}).get("charter_json") or {}
    if isinstance(cj, str):
        try:
            cj = json.loads(cj)
        except (ValueError, TypeError) as e:
            log.debug("projects_lang_charter_unparsable", error=str(e)[:120])
            cj = {}
    return cj if isinstance(cj, dict) else {}


_AR_RX = re.compile(r"[\u0600-\u06FF\u0750-\u077F]")
_LAT_RX = re.compile(r"[A-Za-z]")
_LAT_WORD_RX = re.compile(r"[A-Za-z][A-Za-z'’.-]*")


def of_turns(turns) -> str:
    """The language a conversation was held in: the user's turns, by letters
    (Arabic vs Latin, summed). '' when they wrote nothing. PURE.

    2026-10-31: Alex's kickoff was five Arabic answers and a last «Main App»;
    kickoff.lang followed the LAST message → 'en', so the whole project
    (inventory review cards included) went out in English."""
    ar = la = 0
    for t in turns or []:
        if not isinstance(t, dict) or t.get("role") not in ("user", "owner", None):
            continue
        txt = str(t.get("text") or "")
        ar += len(_AR_RX.findall(txt))
        la += len(_LAT_RX.findall(txt))
    if not ar and not la:
        return ""
    return "ar" if ar >= la * 0.5 else "en"


def sticky(prev: str, text: str) -> str:
    """The reply language for one message in a conversation held in prev: a
    short Latin-only reply («ok», «next», «Main App», «PayPal») never flips an
    Arabic conversation; any Arabic reply, or a real English sentence, does.
    PURE."""
    from v2.feature_design_state import reply_language  # noqa: PLC0415
    prev = norm(prev)
    if not any(c.isalpha() for c in text or ""):
        return prev or "en"
    new = reply_language(text)
    if not prev or new == prev:
        return new
    if new == "en" and not _AR_RX.search(text or "") and len(_LAT_WORD_RX.findall(text)) <= 3:
        return prev
    return new


def project(ini: Optional[dict]) -> str:
    """The project's language (kickoff, else inventory review, else the
    greenfield repo wait); '' when the project never said. The kickoff's
    language is the one its conversation was held in (of_turns) — its stored
    lang only when it has no turns."""
    cj = _charter(ini)
    ko = cj.get("kickoff")
    if isinstance(ko, dict):
        lg = of_turns([t for t in ko.get("turns") or [] if isinstance(t, dict)
                       and t.get("role") == "user"])
        if lg:
            return lg
    for k in ("kickoff", "review", "greenfield"):
        part = cj.get(k)
        lg = norm((part or {}).get("lang") if isinstance(part, dict) else "")
        if lg:
            return lg
    return ""


def last_used(tenant_id: str, user_id: str) -> str:
    """The language the user last wrote to us in; '' when unknown."""
    if not tenant_id or not user_id:
        return ""
    try:
        from chat import repo  # noqa: PLC0415
        return norm((repo.ctx_get(tenant_id, user_id) or {}).get("lang") or "")
    except Exception as e:  # noqa: BLE001 — a language is never worth an error
        log.debug("projects_lang_ctx_failed", error=str(e)[:120])
        return ""


def resolve(tenant_id: str, user: Optional[dict], ini: Optional[dict] = None, *,
            initiative_id: str = "", hint: str = "") -> str:
    """'ar' | 'en' for a message to user about project ini (or
    initiative_id, looked up). Never raises."""
    lg = preferred(user)
    if lg:
        return lg
    if ini is None and initiative_id and tenant_id:
        try:
            from initiatives import store  # noqa: PLC0415
            ini = store.get(tenant_id, initiative_id)
        except Exception as e:  # noqa: BLE001
            log.debug("projects_lang_project_failed", error=str(e)[:120])
            ini = None
    lg = project(ini) or last_used(tenant_id, (user or {}).get("id") or "") or norm(hint)
    return lg or "en"


def _base(lang) -> str:
    return (str(lang or "").strip().lower().replace("_", "-").split("-")[0])


def stored_any(tenant_id: str, user: Optional[dict], ini: Optional[dict] = None, *,
               initiative_id: str = "", hint: str = "") -> str:
    """The reader's STORED language in any language (flagship3 2026-11-09): users.lang when
    set to anything but the column default, the project's kickoff / review language as
    stored, the language the user last wrote in (conversation_context), the hint — the
    first that is neither '' nor 'en'; else resolve() (ar / en). Base code ('pt', 'tr', …).
    Never raises."""
    try:
        cands = [(user or {}).get("lang")]
        if ini is None and initiative_id and tenant_id:
            try:
                from initiatives import store  # noqa: PLC0415
                ini = store.get(tenant_id, initiative_id)
            except Exception as e:  # noqa: BLE001
                log.debug("projects_lang_any_project_failed", error=str(e)[:120])
        cj = _charter(ini)
        for k in ("kickoff", "review", "greenfield"):
            part = cj.get(k)
            cands.append((part or {}).get("lang") if isinstance(part, dict) else "")
        if tenant_id and (user or {}).get("id"):
            try:
                from chat import repo  # noqa: PLC0415
                cands.append((repo.ctx_get(tenant_id, user["id"]) or {}).get("lang"))
            except Exception as e:  # noqa: BLE001
                log.debug("projects_lang_any_ctx_failed", error=str(e)[:120])
        cands.append(hint)
        for c in cands:
            b = _base(c)
            if b and b not in ("en", "ar") and re.fullmatch(r"[a-z]{2,3}", b):
                return b
    except Exception as e:  # noqa: BLE001
        log.debug("projects_lang_any_failed", error=str(e)[:120])
    return resolve(tenant_id, user, ini, initiative_id=initiative_id, hint=hint)


# ── typed commands are never shown where a button does the job ───────────

_CMD = r"(?<![\w/<])/(?:project|projects)\b"
_CMD_RX = re.compile(_CMD)
# "(or /project)" / "(أو /project)" — an aside, dropped whole
_ASIDE_RX = re.compile(r"\s*\((?:or|أو)?\s*" + _CMD + r"[^)]*\)")
# sentence ends (Latin + Arabic punctuation), keeping the mark
_SENT_RX = re.compile(r"(?<=[.!?؟])\s+")
_DANGLING_RX = re.compile(r"\s*(?:Reply|Type|ردّ|رد|اكتب)\s*:?\s*$")


def strip_typed(text: str) -> str:
    """Drop every sentence that tells the user to TYPE a /project command
    (with an id, or the project's name scrubbed in) — the card's buttons
    carry the action. Lines without a command are untouched. PURE."""
    if not text or not _CMD_RX.search(text):
        return text or ""
    out = []
    for line in text.split("\n"):
        if not _CMD_RX.search(line):
            out.append(line)
            continue
        line = _ASIDE_RX.sub("", line)
        if not _CMD_RX.search(line):
            out.append(line)
            continue
        kept = " ".join(s for s in _SENT_RX.split(line) if not _CMD_RX.search(s)).rstrip()
        kept = _DANGLING_RX.sub("", kept).rstrip()
        if kept.endswith((":", "：")):
            kept = kept[:-1].rstrip() + "."
        if kept:
            out.append(kept)
    return "\n".join(out).strip("\n")
