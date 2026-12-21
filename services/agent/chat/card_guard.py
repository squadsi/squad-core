"""chat/card_guard.py — an interactive card gets the same owner guards as plain chat text.

Owner 2026-11-24 (acmev1#156): the migration card reached her Slack with class names, file paths,
«تايب أوف», «pull request» / «model» and a button «✍️ I'll ضيف it myself» — cards are posted by chat/ui.present
straight to Block Kit, past shared._wa_send_raw where the owner guards run. Flag on (default):
  * card text: owner_internals.sanitize (not for a «page» the owner asked to open — those are the details by
    request), owner_dialect_guard.guard, owner_vocab.align (Squad never «الوكيل»);
  * Arabic button labels: stray English words dropped (owner_dialect_guard._drop_line).
Never raises; on any error the card goes out as it came in.
"""
from __future__ import annotations

from observability.logging import get_logger

log = get_logger("chat.card_guard")

_ON_REQUEST = ("page",)      # the owner tapped «details»: the technical page is what she asked for


def on(tenant_id: str = "") -> bool:
    return True


async def owner_safe(origin, p: dict) -> dict:
    """The card payload with guarded text and labels. Never raises."""
    try:
        tid = str(getattr(origin, "tenant_id", "") or "")
        lang = str(getattr(origin, "lang", "") or "")
        if not isinstance(p, dict) or not on(tid):
            return p
        from v2 import owner_dialect_guard as _dg  # noqa: PLC0415
        from v2 import owner_internals as _oi  # noqa: PLC0415
        from v2 import owner_vocab as _ov  # noqa: PLC0415
        text = str(p.get("text") or "")
        if str(p.get("kind") or "") not in _ON_REQUEST:
            text = await _oi.sanitize_for(text, None, recipient=str(getattr(origin, "phone", "") or ""),
                                          channel=str(getattr(origin, "channel", "") or ""),
                                          chat_id=str(getattr(origin, "chat_id", "") or "") or None) or ""
        text = await _dg.guard(text, lang=lang, tenant_id=tid)
        text = _ov.align(text, "")
        opts = []
        for o in p.get("options") or []:
            lab = str((o or {}).get("label") or "")
            if lang.startswith("ar") and _dg._AR_RX.search(lab):
                lab = _dg._drop_line(lab, ())
            opts.append({**o, "label": lab})
        return {**p, "text": text, "options": opts}
    except Exception as e:  # noqa: BLE001
        log.warning("card_guard.failed", error=type(e).__name__)
        return p
