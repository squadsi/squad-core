"""chat/render_slack.py — Card → Slack Block Kit (CHAT-UX-PLAN.md §2.5).

  section(s)  the body (mrkdwn, escaped; split at ≤ 2900 chars per section)
  actions     block_id 'sqa:<id>'; one button per option:
              action_id 'sqa_<key>' (unique per row — Slack rejects
              duplicates), value '<id>:<key>' (never trusted: the click is
              re-authorized against ui_actions + RACI at click time)
  context     typed-command footer (technical roles) / status line

Closing a card (decided anywhere) replaces the actions row with a context
line ("✅ Approved by Alex · Slack · 21:04 UTC") on every delivered copy.
"""
from __future__ import annotations

from chat.cards import Card

ACTION_PREFIX = "sqa_"
BLOCK_PREFIX = "sqa:"
SELECT_ACTION = "sqa_sel"     # repo multi-select (its own changes are acked, ignored)
SELECT_BLOCK_PREFIX = "sqasel:"
SELECT_TYPES = ("multi_static_select", "static_select")
_SECTION_MAX = 2900
_MAX_SECTIONS = 40


def esc(text: str) -> str:
    """Slack mrkdwn control characters (& < >) — user text never forms links
    or mentions."""
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _chunks(text: str) -> list:
    # 2026-11-02 shared card layout; clean-links (11-06): a URL is a <url|label> link
    from chat import card_layout, links  # noqa: PLC0415
    text = (card_layout.mrkdwn_text(text) if card_layout.is_layout(text)
            else links.angle_line(text or "", esc) if links.enabled()
            else esc(text or "")).strip() or "—"
    out: list = []
    while text and len(out) < _MAX_SECTIONS:
        if len(text) <= _SECTION_MAX:
            out.append(text)
            break
        cut = text.rfind("\n", 0, _SECTION_MAX)
        if cut < _SECTION_MAX // 2:
            cut = _SECTION_MAX
        out.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return out


def body_blocks(text: str) -> list:
    return [{"type": "section", "text": {"type": "mrkdwn", "text": c}} for c in _chunks(text)]


def _context(text: str) -> dict:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": esc(text)[:2900]}]}


def actions_block(action_id: str, options: list) -> dict:
    elements = []
    for o in options[:5]:
        b = {"type": "button", "action_id": f"{ACTION_PREFIX}{o['key']}"[:255],
             "text": {"type": "plain_text", "text": o["label"][:75], "emoji": True},
             "value": f"{action_id}:{o['key']}"}
        if o.get("style") in ("primary", "danger"):
            b["style"] = o["style"]
        elements.append(b)
    return {"type": "actions", "block_id": f"{BLOCK_PREFIX}{action_id}"[:255],
            "elements": elements}


def select_block(action_id: str, select: dict) -> dict:
    """A multi_static_select (≤ 100 options) as a SECTION ACCESSORY — what is
    selected travels with the next button click in payload.state.values.

    2026-10-26 live bug: inside an ``actions`` block Slack answered
    ``invalid_blocks`` on every v2 repo card (chat.postMessage 12:45 / 17:04 /
    19:15 UTC) and the user only got the text fallback. A section accessory is
    the documented home of a message multi-select."""
    opts = [{"text": {"type": "plain_text", "text": o["label"][:75], "emoji": True},
             "value": str(o["value"])[:150]} for o in (select.get("options") or [])[:100]]
    init = set(select.get("initial") or [])
    el = {"type": "multi_static_select", "action_id": SELECT_ACTION,
          "placeholder": {"type": "plain_text", "text": (select.get("placeholder") or
                                                          "Choose")[:150]},
          "options": opts}
    chosen = [o for o in opts if o["value"] in init]
    if chosen:
        el["initial_options"] = chosen
    label = esc(select.get("label") or "📦 Repos")[:2900]
    return {"type": "section", "block_id": f"{SELECT_BLOCK_PREFIX}{action_id}"[:255],
            "text": {"type": "mrkdwn", "text": label}, "accessory": el}


def selected_values(payload: dict) -> "list | None":
    """The repo multi-select's values from a block_actions payload; None when
    Slack sent no state for it."""
    vals = ((payload or {}).get("state") or {}).get("values")
    if not isinstance(vals, dict):
        return None
    for els in vals.values():
        v = (els or {}).get(SELECT_ACTION) if isinstance(els, dict) else None
        if isinstance(v, dict):
            return [str(o.get("value") or "") for o in v.get("selected_options") or []]
    return None


def actions_blocks(action_id: str, options: list) -> list:
    """Slack shows at most 5 buttons per actions block: more options (guided
    decision cards, 2026-10-26) continue in a second block ('sqa:<id>:2' —
    the click is parsed from the button value, never the block id)."""
    out = [actions_block(action_id, options[:5])]
    for i in range(5, min(len(options), 25), 5):
        b = actions_block(action_id, options[i:i + 5])
        b["block_id"] = f"{BLOCK_PREFIX}{action_id}:{i // 5 + 1}"[:255]
        out.append(b)
    return out


def blocks(card: Card, action_id: str, *, status: str = "", select: "dict | None" = None) -> list:
    out = body_blocks(card.text)
    if select and select.get("options"):
        out.append(select_block(action_id, select))
    out.extend(actions_blocks(action_id, card.options()))
    if status:
        out.append(_context(status))
    if card.footer:
        out.append(_context(card.footer))
    return out


def open_blocks(body: str, action_id: str, options: list, *, status: str = "",
                footer: str = "") -> list:
    """Re-render an open card from what ui_actions stored (status line, e.g.
    '✏️ Waiting for your change')."""
    out = body_blocks(body)
    if options:   # an empty actions block is invalid_blocks on Slack
        out.extend(actions_blocks(action_id, options))
    if status:
        out.append(_context(status))
    if footer:
        out.append(_context(footer))
    return out


def closed_blocks(body: str, outcome: str) -> list:
    """The decided card: body kept, buttons gone, outcome line."""
    return body_blocks(body) + [_context(outcome)]


def parse_value(value: str) -> tuple:
    """'<id>:<key>' → (id, key); malformed → ('', '')."""
    aid, sep, key = (value or "").partition(":")
    if not sep or not aid.isalnum() or not (8 <= len(aid) <= 32) or not key \
            or not key.replace("_", "").isalnum() or len(key) > 32:
        return "", ""
    return aid, key
