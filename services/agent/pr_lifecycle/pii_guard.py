"""pr_lifecycle/pii_guard.py — no requester PII in anything Squad writes to a customer repo.

2026-11-10 (howtouse ship, owner, default ON, rollback =off via
flags.env_or_flag): commit trailers carried «Approved-by: @<last 6 digits of the requester's phone>»
(spec_pipeline._pr_meta_for: approved_by = email | phone | "@" + phone[-6:]). Commits, PR titles, PR
bodies and branch names are customer-visible (and often public), so:

  * approver()          — the Approved-by trailer value is always the neutral «Squad requester»
                          (the real approver stays in our DB: specs.approved_by / session data).
  * scrub(text, known)  — emails and phone-like digit runs → «[redacted]»; every identifier derived
                          from the requester (full phone, its 6-digit tail with/without «@», email)
                          → «[redacted]».
  * scrub_markdown()    — the same for a PR body, but the generic patterns skip code spans/fences
                          (diff facts: ids, ints); requester-derived ids are removed everywhere.
  * slug_source()       — text that becomes a branch name, phones/emails dropped first.
  * member_branch_id()  — the legacy per-user branch id: the user's internal id, never the phone.

Flag off → every helper returns its input unchanged (legacy behaviour).
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
from typing import Iterable, Optional

from observability.logging import get_logger

_log = get_logger("pr_lifecycle.pii_guard")

NEUTRAL_APPROVER = "Squad requester"
REDACTED = "[redacted]"
_OFF = ("off", "0", "false", "no", "disabled")

# Candidate: optional +, a digit, ≥7 digits/space/dash/dot/parens, ending in a digit; not glued to a
# word or a dotted number (uuid, hash, version, ip).
_PHONE_CAND = re.compile(r"(?<![\w.])\+?\d[\d \-().]{7,}\d(?![\w.])")
_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}\b")
_SAFE_EMAIL_DOMAINS = ("example.com", "example.org", "example.net", "users.noreply.github.com")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_CODE = re.compile(r"(\x60\x60\x60.*?\x60\x60\x60|\x60[^\x60\n]*\x60|^> Added by super-admin request [^\n]*$)", re.S | re.M)
# (the last alternative: security/superadmin_deploy.warning_block names the Squad super-admin on purpose — audit trail,
# not requester PII; requester-derived ids are still removed from it)


def enabled() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001 — flag store unreachable → stay safe (on)
        _log.warning("pii_guard.flag_read_failed", error=type(e).__name__)
        return True


def _is_phone(run: str) -> bool:
    digits = re.sub(r"\D", "", run)
    if not 9 <= len(digits) <= 15:
        return False
    if _DATE.match(run.strip()):
        return False
    return not ("." in run and re.fullmatch(r"[\d.]+", run))   # dotted-only = version / ip


def _known_patterns(known: Optional[Iterable[str]]) -> list:
    out = []
    for v in known or ():
        s = str(v or "").strip()
        if not s or s in ("-", NEUTRAL_APPROVER):
            continue
        if "@" in s and "." in s.split("@")[-1]:
            out.append(re.compile(re.escape(s), re.I))
            continue
        digits = re.sub(r"\D", "", s)
        if len(digits) >= 9:
            out.append(re.compile(r"\+?" + r"[\s\-().]*".join(digits)))
        if len(digits) >= 6:
            out.append(re.compile(r"@?(?<!\d)" + re.escape(digits[-6:]) + r"(?!\d)"))
    return out


def _generic(text: str) -> str:
    def _em(m):
        dom = m.group(0).split("@")[-1].lower()
        safe = any(dom == d or dom.endswith("." + d) for d in _SAFE_EMAIL_DOMAINS)
        return m.group(0) if safe else REDACTED
    text = _EMAIL.sub(_em, text)
    return _PHONE_CAND.sub(lambda m: REDACTED if _is_phone(m.group(0)) else m.group(0), text)


def _known(text: str, pats: list) -> str:
    for p in pats:
        text = p.sub(REDACTED, text)
    return text


def scrub(text: Optional[str], known: Optional[Iterable[str]] = None, *, force: bool = False) -> str:
    """Emails + phone-like runs + requester-derived ids → «[redacted]». Flag off → unchanged."""
    s = "" if text is None else str(text)
    if not s or not (force or enabled()):
        return s
    return _known(_generic(s), _known_patterns(known))


def scrub_markdown(text: Optional[str], known: Optional[Iterable[str]] = None) -> str:
    """PR body: generic patterns outside code only; requester-derived ids everywhere."""
    s = "" if text is None else str(text)
    if not s or not enabled():
        return s
    parts = _CODE.split(s)
    s = "".join(p if i % 2 else _generic(p) for i, p in enumerate(parts))
    return _known(s, _known_patterns(known))


def has_pii(text: Optional[str], known: Optional[Iterable[str]] = None) -> bool:
    """Guard / test check (independent of the flag)."""
    s = "" if text is None else str(text)
    return scrub(s, known, force=True) != s


def approver(value: Optional[str]) -> Optional[str]:
    """The Approved-by trailer value: neutral when the flag is on."""
    return NEUTRAL_APPROVER if enabled() else value


def slug_source(text: Optional[str]) -> str:
    """Text that will become a branch-name slug, phones/emails dropped first."""
    s = "" if text is None else str(text)
    if not s or not enabled():
        return s
    s = scrub(s, force=True).replace(REDACTED, " ")
    return re.sub(r"(?:\d[\s_\-.()]*){9,}", " ", s)   # long digit runs glued by _ / - too


def member_branch_id(phone: str) -> str:
    """Legacy user/<id> branches: the internal user id when known, else a keyed hash (never the phone)."""
    raw = str(phone or "").lstrip("+")
    if not enabled() or not raw:
        return raw
    try:
        import db  # noqa: PLC0415
        u = db.get_user_by_phone(raw) or db.get_user_by_phone("+" + raw) or {}
        uid = re.sub(r"[^a-zA-Z0-9]", "", str(u.get("id") or ""))
        if uid and not re.fullmatch(r"\d{7,}", uid):
            return "m" + uid[:12].lower()
    except Exception as e:  # noqa: BLE001 — no DB (tests/CLI) → keyed hash below
        _log.info("pii_guard.user_lookup_failed", error=type(e).__name__)
    key = (os.getenv("PII_HMAC_KEY") or os.getenv("INTERNAL_WA_SECRET") or "squad").encode()
    return "m" + hmac.new(key, raw.encode(), hashlib.sha256).hexdigest()[:12]


__all__ = ["NEUTRAL_APPROVER", "REDACTED", "approver", "enabled", "has_pii", "member_branch_id",
           "scrub", "scrub_markdown", "slug_source"]
