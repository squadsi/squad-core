"""addons/whatsapp/render.py — Card -> WhatsApp interactive payload (official
providers: Cloud API / 360dialog). Reply buttons (≤ 3, title ≤ 20 chars) or a
list (≤ 10 rows). Button id = 'sqa:<action id>:<key>' (≤ 256 bytes) — never
trusted: the click is re-authorized against ui_actions like any other.

The numbered-text form (what unofficial providers and the 24h-window fallback
show) is core: chat/render_text.numbered_text. Re-exported here for add-ons.
"""
from __future__ import annotations

from chat.cards import Card, t
from chat.render_text import ACTION_PREFIX, hint, numbered_items, pick_text  # noqa: F401 - re-exports
from chat.render_text import numbered_text as text  # noqa: F401 - re-export

BUTTON_TITLE_MAX = 20
LIST_TITLE_MAX = 24
BODY_MAX = 1024
MAX_BUTTONS = 3
MAX_ROWS = 10


def _clip(s: str, n: int) -> str:
    s = (s or "").strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def interactive(card: Card, action_id: str) -> dict:
    """Provider-neutral interactive spec consumed by a WhatsApp bridge.
    body > 1024 chars -> the bridge sends the body as text first and the
    buttons under the short prompt."""
    btns = [{"id": f"{ACTION_PREFIX}{action_id}:{b.key}",
             "title": _clip(b.label, BUTTON_TITLE_MAX if len(card.actions) <= MAX_BUTTONS
                            else LIST_TITLE_MAX)}
            for b in card.actions[:MAX_ROWS]]
    return {
        "type": "button" if len(btns) <= MAX_BUTTONS else "list",
        "body": "\n\n".join(x for x in (card.text.strip(), card.footer) if x),
        "prompt": t("Your decision:", "قرارك:", card.lang),
        "list_button": t("Options", "الخيارات", card.lang),
        "buttons": btns,
    }
