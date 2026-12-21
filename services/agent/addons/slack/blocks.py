"""addons/slack/blocks.py — render action-line messages as Slack Block Kit.

Every button carries its emoji as the `value`, so clicking it sends the
bare emoji to `/message` (the state machine branches on it). A single generic
action_id `sq_action` is used for multi-line buttons; the two-button inline
form keeps `approve_analysis`/`revise_analysis`. Parsing of the action
lines is core's (v2/action_buttons.py).
"""

from __future__ import annotations

from v2.action_buttons import (  # noqa: F401 — re-exported for the Slack package
    _ACTION_EMOJIS,
    _ACTION_LINE_RE,
    _CHOICE_EMOJIS,
    _CHOICE_LINE_RE,
    _INLINE_APPROVAL_RE,
    _INLINE_REJECT_FIRST_RE,
    CHOICE_BUTTONS,
    SESSION_VALUE_SEP,
    _extract_multiline_actions,
)

_MAX_BUTTON_LABEL = 75  # Slack hard limit on button text length.


def _button(label: str, value: str, style: str | None, action_id: str) -> dict:
    btn: dict = {
        "type": "button",
        "text": {"type": "plain_text", "text": (label or value)[:_MAX_BUTTON_LABEL]},
        "action_id": action_id,
        "value": value,
    }
    if style:
        btn["style"] = style
    return btn


def format_for_slack(text: str, session_id: str = "") -> dict:
    """
    Convert agent message to Slack Block Kit format.
    Returns: {"text": fallback, "blocks": [...]} or {"text": plain}.
    """
    # ── Pass 1: inline two-button form (✅ ... | ❌ ...) ──
    m = _INLINE_APPROVAL_RE.search(text)
    reject_first = False
    if not m:
        m = _INLINE_REJECT_FIRST_RE.search(text)
        reject_first = bool(m)

    if m:
        if reject_first:
            reject_label = m.group(1).strip()
            approve_label = m.group(2).strip()
        else:
            approve_label = m.group(1).strip()
            reject_label = m.group(2).strip()

        clean_text = (text[: m.start()] + text[m.end():]).strip()
        blocks = _body_sections(clean_text)
        blocks.append({"type": "divider"})
        # Approve/revise buttons carry the session_id in their `value`
        # field when one is provided. The Slack dispatchers pull that
        # value out and forward it to /message as the session_id, so
        # the click always acts on the session that RENDERED this
        # message — not on whatever happens to be the clicker's active
        # session. Closes the 2026-04-19 cross-session approval bug
        # where user X's approve click on user Y's task approved X's
        # own active task instead.
        _approve_value = session_id or "\u2705"
        _reject_value = session_id or "\u274c"
        blocks.append({
            "type": "actions",
            "elements": [
                _button(f"\u2705 {approve_label}", _approve_value, "primary", "approve_analysis"),
                _button(f"\u274c {reject_label}", _reject_value, "danger", "revise_analysis"),
            ],
        })
        fallback = _preview(clean_text)
        return {"text": fallback or approve_label, "blocks": blocks}

    # ── Pass 2: multi-line emoji action block at end of message ──
    found = _extract_multiline_actions(text)
    if found:
        actions, start_offset = found
        clean_text = text[:start_offset].rstrip()
        blocks = _body_sections(clean_text)
        blocks.append({"type": "divider"})
        elements = []
        for idx, (emoji, label, style) in enumerate(actions):
            display = f"{emoji} {label}".strip() if label else emoji
            # Per-button unique action_id. Slack rejects the entire
            # message with `invalid_blocks` when two buttons in the
            # same actions-row share an action_id, so we suffix each
            # one with its row index. The dispatcher normalises
            # "sq_action_0" / "sq_action_1" / ... back to "sq_action"
            # before forwarding, so downstream handlers see the same
            # family they always did. Seen live on 2026-04-20 — the
            # 3-button spec approval (✅ / 📝 / ❌) was silently
            # rejected by Slack; wa_send marked the session
            # `delivered_at` because our code never checked ok:true.
            _val = f"{emoji}{SESSION_VALUE_SEP}{session_id}" if session_id else emoji
            elements.append(_button(
                display, _val, style,
                action_id=f"sq_action_{idx}",
            ))
        blocks.append({"type": "actions", "elements": elements})
        fallback = _preview(clean_text)
        return {"text": fallback or actions[0][1] or actions[0][0], "blocks": blocks}

    # No actions detected — plain text.
    return {"text": text}


def _body_sections(body: str) -> list[dict]:
    """Split a message body into Slack section blocks (3000-char cap)."""
    blocks: list[dict] = []
    if not body:
        return blocks
    for chunk in _split_text(body, 2900):
        blocks.append({
            "type": "section",
            "text": {"type": "mrkdwn", "text": chunk},
        })
    return blocks


def format_pr_created(pr_url: str, files: list, diff_stat: str = "", cost: str = "") -> dict:
    """Format PR creation message with View PR button."""
    files_str = "\n".join(f"• `{f}`" for f in files[:10])

    blocks = [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": f"\u2705 *PR Created!*\n\n{files_str}"},
        },
    ]

    if diff_stat:
        blocks.append({
            "type": "section",
            "text": {"type": "mrkdwn", "text": f"```{diff_stat}```"},
        })

    if cost:
        blocks.append({
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": cost}],
        })

    blocks.append({
        "type": "actions",
        "elements": [
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "View PR"},
                "url": pr_url,
                "style": "primary",
            },
        ],
    })

    return {"text": f"PR Created: {pr_url}", "blocks": blocks}


def _preview(text: str) -> str:
    """Notification/fallback preview for a block message (Slack shows the
    blocks; this is the push-notification line). Cut at a word boundary."""
    from v2.message_split import truncate_at_boundary
    return truncate_at_boundary(text or "", 200, ellipsis="...")


def _split_text(text: str, max_len: int) -> list[str]:
    """Split text into chunks at paragraph/line/word boundaries, never inside
    a code fence (v2/message_split.py — the single splitter)."""
    from v2.message_split import split_message
    return split_message(text, max_len) or [text]
