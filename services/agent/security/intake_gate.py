"""security/intake_gate.py — deny-by-default intake (incident 2026-11-29).

Only people an owner/admin explicitly added to a tenant are served. A Slack
workspace member who is NOT a member of the tenant gets ONE polite refusal
(per 24 h, in their language) and the tenant owner gets ONE notification
("X tried to use Squad — add them?"). Nobody is auto-created, and an identity
mapping that points at a missing / other-tenant / disabled user row is never
served.

Why: 2026-11-29 two Acme Slack members who were never added (Muhamed
Hassan, Ranim Jredah) were served as another member (Abood): admin add_user ->
slack_reconcile_for_email repointed every ORPHAN slack_user_map row in the
tenant to the newly added user (cc164b96, 2026-06-02). And the Slack path still
auto-created an active tech_support user for any workspace member with an email.

(default on; "off" in the flag store or env =
previous behaviour, rollback only). WhatsApp / Telegram were already deny-by-
default (/message rejects unknown_user; Telegram needs a verified link to an
existing member) — this module is the shared refusal/notice + the membership rule; the Slack
gate itself lives in the Slack add-on (addons/slack/intake.py).
Never raises.
"""
from __future__ import annotations

import re
from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)

BLOCKED_PREFIX = "blocked_"          # sentinel squadcode_user_id written by incident containment
INACTIVE_STATUSES = ("disabled", "inactive", "blocked", "removed", "suspended", "deleted")
_AR = re.compile(r"[\u0600-\u06FF]")

REFUSAL = {
    "en": ("Hi{name} — I'm Squad. You're not a member of this workspace's Squad yet, so I can't "
           "take requests from you. I've let the workspace owner know; once they add you, just "
           "send your request again."),
    "ar": ("أهلاً{name} — أنا Squad. لسّا ما انضفت كعضو بـ Squad لهالمساحة، فما بقدر آخد طلبات "
           "منك. بلّغت صاحب المساحة، وبس يضيفك ابعت طلبك من جديد."),
}
OWNER_NOTICE = {
    "en": ("🔒 {who} tried to use Squad{where} but is not a member of this workspace, so I did not "
           "act on it and told them politely.\nAdd them? Admin panel → Team → Add user{email_hint}. "
           "If you don't know them, no action is needed."),
    "ar": ("🔒 {who} حاول يستخدم Squad{where} بس هو مش عضو بهالمساحة، فما نفّذت شي وبلّغته بلطف.\n"
           "بدك تضيفه؟ لوحة الإدارة ← الفريق ← إضافة مستخدم{email_hint}. إذا ما بتعرفه، ما في شي "
           "لازم تعمله."),
}


def members_only(tenant_id: str = "") -> bool:
    """intake-members-only rollback switch — default ON."""
    return True


def is_live_member_row(row: dict, tenant_id: str) -> bool:
    """A slack_user_map candidate is servable only when it points at a REAL,
    active user row of THIS tenant (never an orphan / sentinel / foreign row)."""
    if not row:
        return False
    uid = str(row.get("uid") or "")
    if not uid or uid.startswith(BLOCKED_PREFIX):
        return False
    if str(row.get("utenant") or "") != str(tenant_id or ""):
        return False
    return str(row.get("ustatus") or "active").strip().lower() not in INACTIVE_STATUSES


def lang_for(text: str = "", fallback: str = "en") -> str:
    if text and _AR.search(text):
        return "ar"
    return "ar" if (fallback or "").lower().startswith("ar") else "en"


def refusal_text(text: str = "", name: str = "") -> str:
    """Refusal in the sender's language; both Arabic and English when we have
    no text to tell (button / slash / identity lookups)."""
    nm = (" " + name) if name else ""
    if text:
        return REFUSAL[lang_for(text)].format(name=nm)
    return REFUSAL["ar"].format(name=nm) + "\n\n" + REFUSAL["en"].format(name=nm)


def owner_notice_lang(tenant_id: str, owner: Optional[dict]) -> str:
    """'ar' | 'en' | 'both'. users.lang is 'en' by column default (add_user
    writes it), so it only counts when explicitly non-default; else the
    language the owner last wrote in. Unknown → both copies, Arabic first
    (2026-11-29: Alex, who writes Arabic, got the notice in English)."""
    try:
        from initiatives import lang as ilang  # noqa: PLC0415
        lg = ilang.preferred(owner) or ilang.last_used(tenant_id, (owner or {}).get("id") or "")
        lg = ilang.norm(lg)
        if lg in ("ar", "en"):
            return lg
    except Exception as e:  # noqa: BLE001
        log.debug("intake_gate.owner_lang_failed", error=str(e)[:160])
    return "both"


def owner_notice_text(lang: str, *, who: str, channel_id: str = "", email: str = "") -> str:
    """The owner notice — ONLY ever sent for a genuinely unknown sender (a
    member whose Slack email matches is relinked and served, never reported)."""
    hint = f" ({email})" if email else ""
    pub = bool(channel_id) and not channel_id.startswith("D")

    def one(lg: str) -> str:
        where = ((f" in <#{channel_id}>" if lg == "en" else f" بـ <#{channel_id}>") if pub else "")
        return OWNER_NOTICE[lg].format(who=who, where=where, email_hint=hint)
    if lang in ("ar", "en"):
        return one(lang)
    return one("ar") + "\n\n" + one("en")


def _claim(key: str) -> bool:
    try:
        from utils.once import claim_once  # noqa: PLC0415
        return bool(claim_once(key, ttl_s=86400))
    except Exception as e:  # noqa: BLE001 — no throttle store → still refuse (never serve)
        log.warning("intake_gate.claim_failed", error=str(e)[:160])
        return True
