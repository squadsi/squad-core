"""chat/render_text.py — Card -> text for every channel without native buttons
(web, CLI, webhook, and the text fallback of chat add-ons).

Two forms:
  text(card)           body + "Options: A · B" (typed equivalents).
  numbered_text(card)  body + "Reply *1* ✅ Approve · *2* ✏️ Change"; the numbers
                       map to the card in conversation_context.numbered_map
                       (chat/typed.py) — newest card wins, cleared on use.
Interactive button ids use ACTION_PREFIX ('sqa:<action id>:<key>') — never
trusted: a click is re-authorized against ui_actions like any other.
"""
from __future__ import annotations

from chat.cards import Card, t

ACTION_PREFIX = "sqa:"


def text(card: Card) -> str:
    """Body + what to reply (typed equivalents) — always usable without buttons."""
    from chat import card_layout  # noqa: PLC0415
    if card_layout.has_options(card.text):   # the shared layout lists the options itself
        return "\n".join(x for x in (card_layout.plain(card.text), card.footer) if x)
    labels = " · ".join(b.label for b in card.actions)
    hint = t(f"Options: {labels}", f"الخيارات: {labels}", card.lang) if labels else ""
    return "\n".join(x for x in (card.text, hint, card.footer) if x)


def numbered_items(card: Card) -> dict:
    """{"1": key, "2": key, …} in button order."""
    return {str(i): b.key for i, b in enumerate(card.actions[:9], start=1)}


def hint(card: Card) -> str:
    """'Reply *1* ✅ Approve · *2* ✏️ Change' / 'ردّ بـ *1* ✅ اعتمد · *2* ✏️ تعديل'."""
    opts = " · ".join(f"*{i}* {b.label}" for i, b in enumerate(card.actions[:9], start=1))
    if not opts:
        return ""
    return t(f"Reply {opts}", f"ردّ بـ {opts}", card.lang)


def numbered_text(card: Card) -> str:
    """Numbered text: body, the numbered options, the typed footer. A shared-layout
    card (chat/card_layout.py) numbers its own option lines — no second hint."""
    from chat import card_layout  # noqa: PLC0415
    if card_layout.has_options(card.text):
        return "\n\n".join(x for x in (card_layout.numbered_text(card.text), card.footer,
                                       t("Reply with the option's number.", "ردّ بـرقم الخيار.", card.lang)) if x)
    return "\n\n".join(x for x in (card.text.strip(), hint(card), card.footer) if x)


def pick_text(lang: str, rows: list) -> str:
    """Disambiguation: several open cards match a typed reply. rows = [(n, title), …]."""
    head = t("Which one do you mean?", "أيّا وحدة بتقصد؟", lang)
    body = "\n".join(f"*{n}* {title}" for n, title in rows)
    tail = t("Reply with the number.", "ردّ بالرقم.", lang)
    return f"{head}\n{body}\n{tail}"
