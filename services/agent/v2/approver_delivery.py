"""v2/approver_delivery.py — reach an approver on the channel they actually use.

Owner complaint 2026-10-21: "when a request needs super-admin approval, the
super-admin does NOT get a private message on Slack". Root causes (see the
fix commit): identity.approvers.pick_channel queried a non-existent column
(slack_user_map.user_id; the real column is squadcode_user_id) so Slack was
never picked; open_gate rebuilt every Approver with phone="" so the WhatsApp
branch always raised; only email (SES) was left. Nothing ever DMed anyone on
Slack, and a failure on the single picked channel was final.

This module is the one multi-channel sender
default on; off -> the legacy single-channel adapter in v2/approval_channels):

  1. Slack DM in the REQUEST TENANT's workspace (that tenant's bot token):
     Slack user id from slack_user_map (tenant-scoped, by user id or same
     email), every candidate checked with users.info so deleted / bot accounts
     are skipped; else users.lookupByEmail. conversations.open -> chat.postMessage
     with the summary in the approver's language + Approve / Reject buttons
     (action ids ACTION_APPROVE / ACTION_REJECT, value = request_id).
  2. WhatsApp by phone (direct POST to the WA service; non-2xx = failure).
  3. Email (SES) if the approver has an address.

Each channel is tried in order; the first success wins; every failure is logged
and the next channel is tried. ApproverUnreachable (all channels failed)
carries the per-channel errors so the caller can tell the requester — never a
silent drop.

Mappings are READ only. Nothing here writes slack_user_map.
"""
from __future__ import annotations

import dataclasses
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

import channels as _channels
from identity.approvers import Approver
from observability.logging import get_logger

_log = get_logger("squadcode.approver_delivery")

REMINDER_FLAG = "SQ_APPROVER_REMINDER_MINUTES"
ACTION_PREFIX = "sq_apprdm_"
ACTION_APPROVE = "sq_apprdm_approve"
ACTION_REJECT = "sq_apprdm_reject"
TEST_VALUE_PREFIX = "test:"
# Self-test approval card (approver_dm_actions.send_selftest_dm): real card
# format, decision recorded, NO side effect (no session / resume / deploy).
SELFTEST_VALUE_PREFIX = "selftest:"
GATE_KIND_SELFTEST = "sq_selftest"
_OFF = ("0", "off", "false", "no", "disabled")
_ARABIC = re.compile(r"[\u0600-\u06FF]")


def reminder_minutes() -> int:
    """SQ_APPROVER_REMINDER_MINUTES (default 30). <=0 disables reminders."""
    try:
        return int((os.getenv(REMINDER_FLAG, "30") or "30").strip())
    except ValueError:
        _log.debug("approver_delivery.suppressed", exc_info=True)
        return 30


# ─── Result types ────────────────────────────────────────────────────


@dataclass
class Delivery:
    """Where one approver was reached."""
    user_id: str
    name: str
    channel: str               # 'slack' | 'whatsapp' | 'email'
    target: str = ""           # slack user id / phone / email
    dm_channel: str = ""       # Slack DM channel id (for later chat.update)
    ts: str = ""               # Slack message ts
    attempts: Optional[list] = None  # earlier failed channels, "ch: error"

    def to_dict(self) -> dict:
        d = dataclasses.asdict(self)
        d["at"] = datetime.now(timezone.utc).isoformat()
        return d


class ApproverUnreachable(RuntimeError):
    """Every channel failed for this approver. .errors = ["ch: why", ...]."""

    def __init__(self, approver: Approver, errors: list[str]):
        self.approver = approver
        self.errors = list(errors)
        super().__init__(
            f"approver {approver.user_id} unreachable: " + ("; ".join(errors) or "no channel available"))


# ─── Language + rendering ────────────────────────────────────────────


def text_lang(text: str) -> str:
    return "ar" if len(_ARABIC.findall(text or "")) >= 3 else "en"


def approver_lang(approver: Approver, request: Any = None) -> str:
    """The approver's language: users.lang when explicitly set to a non-default
    value, else the language the request itself was written in (same team)."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("SELECT lang FROM users WHERE id = %s", (approver.user_id,))
            row = cur.fetchone() or {}
            lang = (row.get("lang") or "").strip().lower()
            if lang and lang != "en":
                return "ar" if lang.startswith("ar") else "en"
    except Exception:
        _log.debug("approver_delivery.suppressed", exc_info=True)
        pass
    desc = getattr(request, "todo_description", "") if request is not None else ""
    return text_lang(desc)


def render_approver_text(request: Any, lang: str, *, reminder: bool = False) -> str:
    """Approver-facing summary. English reuses the gate's canonical renderer."""
    from v2.approval_gate import _format_approver_message, _group_hits_by_category
    if lang != "ar":
        body = _format_approver_message(request)
        return ("🔔 *Reminder — approval still pending*\n\n" + body) if reminder else body
    who = request.requested_by_email or request.requested_by_user_id or "مستخدم"
    head = "🔔 *تذكير — طلب الموافقة لسا مستني ردك*\n\n" if reminder else ""
    if (request.gate_kind or "sensitive_scope") == "finalize_build":
        summary = (request.verdict or {}).get("summary") or "جاهز"
        return (
            f"{head}*مراجعة البناء — Squad*\n\n"
            f"الشغل على هالطلب خلص:\n> {request.todo_description}\n\n"
            f"📦 {summary}\n\n"
            f"نشغّل جولة البناء (build + فحص العقود) قبل فتح الـ PR؟\n"
            f"اضغط *موافقة* لتشغيلها أو *رفض* لفتح الـ PR مباشرة — "
            f"أو اكتب `approve {request.ref_code}` / `deny {request.ref_code}`."
        )
    lines = []
    for label, paths in _group_hits_by_category(request.scope_hits).items():
        lines.append(f"  • *{label}*")
        for p in paths[:5]:
            lines.append(f"      - `{p}`")
        if len(paths) > 5:
            lines.append(f"      - …و {len(paths) - 5} كمان")
    return (
        f"{head}*طلب موافقة — Squad*\n\n"
        f"*{who}* عم يشتغل على:\n> {request.todo_description}\n\n"
        f"خطة الوكيل بتلمس أجزاء حساسة وبتحتاج موافقتك قبل ما نكمل:\n"
        + "\n".join(lines) + "\n\n"
        f"اضغط *موافقة* أو *رفض* تحت، أو اكتب `approve {request.ref_code}` "
        f"/ `deny {request.ref_code}`.\n\n"
        f"_طلب العميل موقّف لحد ما ترد._"
    )


_EMAIL_LABEL = {"ar": "بالإيميل", "en": "by email"}


def _ch_label(channel: str, lang: str) -> str:
    """Where an approval request went, for the requester ("on <channel>" / "by email")."""
    ar = lang == "ar"
    if channel == "email":
        return _EMAIL_LABEL["ar" if ar else "en"]
    if not channel:
        return ""
    name = _channels.label(channel)
    return f"على {name}" if ar else f"on {name}"


def notified_summary(deliveries: list[dict], lang: str) -> str:
    """Requester-facing: who got the request and where.
    ar: "📨 بعتت طلب الموافقة لـ @Alex بالخاص على Slack"."""
    parts = [f"@{d.get('name') or 'admin'} {_ch_label(d.get('channel', ''), lang)}"
             for d in deliveries or []]
    if not parts:
        return ""
    if lang == "ar":
        return "📨 بعتت طلب الموافقة لـ " + " و ".join(parts)
    return "📨 Sent the approval request to " + ", ".join(parts)


# ─── Slack primitives ────────────────────────────────────────────────


def _valid_phone(phone: str) -> str:
    p = (phone or "").strip().lstrip("+")
    return p if p.isdigit() and 7 <= len(p) <= 18 else ""






# ─── Orchestration ───────────────────────────────────────────────────


def hydrate(approver: Approver) -> Approver:
    """Fill phone / email / name from users when the snapshot dropped them
    (open_gate used to rebuild every approver with phone='')."""
    if approver.phone and approver.email and approver.name:
        return approver
    row: dict = {}
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("SELECT email, name, phone FROM users WHERE id = %s", (approver.user_id,))
            row = cur.fetchone() or {}
    except Exception:
        _log.debug("approver_delivery.suppressed", exc_info=True)
        row = {}
    email = approver.email or (row.get("email") or "").strip()
    return dataclasses.replace(
        approver,
        phone=approver.phone or (row.get("phone") or "").strip(),
        email=email,
        name=approver.name or (row.get("name") or "").strip() or (email.split("@")[0] if email else "approver"),
    )


def channel_plan(approver: Approver, prefer: str = "", **_legacy) -> list[str]:
    """Installed chat add-ons that can reach a person (send_to_person), in
    SQ_CHANNELS order; `prefer` (the user's last-used channel) first. The web
    outbox is always the last resort (deliver())."""
    plan = [a.name for a in _channels.enabled_adapters()
            if not a.mirror and type(a).send_to_person is not _channels.ChannelAdapter.send_to_person]
    if prefer and prefer in plan:
        plan.remove(prefer)
        plan.insert(0, prefer)
    return plan


def approval_card(text: str, request_id: str, lang: str, *, ref_code: str = ""):
    """Channel-neutral approval card. Text channels show the typed equivalents
    (`approve <ref>` / `deny <ref>`); add-ons render real buttons."""
    from chat.cards import Button, Card  # noqa: PLC0415
    yes, no = ("✅ موافقة", "⛔ رفض") if lang == "ar" else ("✅ Approve", "⛔ Reject")
    footer = f"approve {ref_code} / deny {ref_code}" if ref_code else ""
    return Card(kind="approval", text=text, lang=lang, footer=footer,
                actions=[Button("approve", yes, "primary"), Button("reject", no, "danger")])


async def deliver(approver: Approver, *, request: Any = None, text: str = "",
                  reminder: bool = False, card: Any = None, action_id: str = "",
                  prefer: str = "", **_legacy: Any) -> Delivery:
    """Reach one approver: every installed chat add-on that can reach a person
    (prefer first), then the web outbox (admin UI / `squad chat`). Raises
    ApproverUnreachable with every channel's error when nothing worked.
    Old keyword arguments (blocks / slack_text / whatsapp_*) are ignored —
    add-ons render the card themselves."""
    a = hydrate(approver)
    tenant_id = a.tenant_id or (getattr(request, "tenant_id", "") if request is not None else "")
    if tenant_id and a.tenant_id != tenant_id:
        a = dataclasses.replace(a, tenant_id=tenant_id)
    lang = approver_lang(a, request)
    if request is not None:
        body = render_approver_text(request, lang, reminder=reminder)
        card = approval_card(body, request.request_id, lang, ref_code=request.ref_code)
        action_id = action_id or (ACTION_PREFIX + request.request_id)
    else:
        body = text
    person = {"user_id": a.user_id, "name": a.name, "email": a.email, "phone": a.phone,
              "tenant_id": tenant_id}
    errors: list[str] = []
    for ch in channel_plan(a, prefer):
        adapter = _channels.adapter_for(ch)
        try:
            d = await adapter.send_to_person(tenant_id=tenant_id, person=person, text=body,
                                             card=card, action_id=action_id) if adapter else None
        except Exception as e:  # noqa: BLE001 — try the next channel
            d = None
            errors.append(f"{ch}: {str(e)[:200]}")
            _log.warning("approver_delivery.channel_failed", user_id=a.user_id,
                         tenant_id=tenant_id, channel=ch, error=str(e)[:200])
            continue
        if d:
            _log.info("approver_delivery.sent", user_id=a.user_id, tenant_id=tenant_id,
                      channel=ch, reminder=reminder, failed_before=errors)
            return Delivery(user_id=a.user_id, name=a.name, channel=ch, target=str(d.get("target") or ""),
                            dm_channel=str(d.get("chat_id") or ""), ts=str(d.get("ts") or ""),
                            attempts=errors or None)
        errors.append(f"{ch}: not reachable")
    # Core: the web outbox (admin UI and the CLI read it by recipient).
    to = (a.phone or "").strip() or a.user_id
    card_dict = None
    if card is not None:
        from chat import render_text  # noqa: PLC0415
        card_dict = {"kind": getattr(card, "kind", ""), "action_id": action_id,
                     "options": [{"key": b.key, "label": b.label} for b in getattr(card, "actions", [])],
                     "footer": getattr(card, "footer", "")}
        body = render_text.text(card)
    mid = await _channels.send_text(to, body, channel="web", card=card_dict, tenant_id=tenant_id or None,
                                    kind="approval", reminder=reminder)
    if mid:
        _log.info("approver_delivery.sent", user_id=a.user_id, tenant_id=tenant_id, channel="web",
                  reminder=reminder, failed_before=errors)
        return Delivery(user_id=a.user_id, name=a.name, channel="web", target=to, ts=str(mid),
                        attempts=errors or None)
    errors.append("web: outbox disabled (SQ_CHANNELS)")
    _log.error("approver_delivery.unreachable", user_id=a.user_id, tenant_id=tenant_id, errors=errors)
    raise ApproverUnreachable(a, errors)


async def close_dm_cards(request: Any, outcome_text: str, *, skip_ts: str = "") -> int:
    """After a decision, re-render every approver's delivered card with the
    outcome (no buttons) through the add-on that delivered it. Best-effort;
    returns #updated. Web-outbox deliveries need nothing (the outcome is a
    new message)."""
    n = 0
    for d in getattr(request, "deliveries", None) or []:
        if d.get("ts") == skip_ts:
            continue
        adapter = _channels.adapter_for(d.get("channel") or "")
        if adapter is None or not _channels.registry.has_hook(d.get("channel") or "", "update_card"):
            continue
        try:
            ok = await adapter.update_card(tenant_id=getattr(request, "tenant_id", "") or "", delivery=d,
                                           text=outcome_text, closed_line=outcome_text)
            n += 1 if ok else 0
        except Exception as e:  # noqa: BLE001
            _log.warning("approver_delivery.close_failed", channel=d.get("channel"), error=type(e).__name__)
    return n
