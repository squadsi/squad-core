"""
v2/orchestration/user_intent.py — strict grammar parser for user
intents in the spec flow.

Grammar (English only, per user decision 2026-04-20):

    <input> ::= [<emoji>] [<keyword>] [<scope>] [<trailing-text>]

    <emoji>   ::= ✅ | 📝 | ❌
    <keyword> ::= approve | revise | cancel       (case-insensitive)
    <scope>   ::= "all"                           (default when omitted)
                | <point-list>                    (1-indexed, comma/space sep)
    <point-list> ::= <int> ("," | " ")* <int> ...

At least one of <emoji> or <keyword> must be present. When both are
present they must agree — ✅/approve, 📝/revise, ❌/cancel — or the
parser rejects with an error for the caller to surface.

Confirmation-phase (during spec_pending_confirmation state) uses a
thinner parser: only ✅ (confirm) / ❌ (cancel/back) are recognized
as intents; everything else is treated as feedback text that gets
appended to the in-flight buffer.

No inference, no emoji heuristics beyond the three. Anything that
doesn't match the grammar returns a ParsedIntent with action=""
and error populated — the caller replies with a clarifying nudge
instead of silently regenerating the spec (the 2026-04-19 bug
class).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# ─────────────────────────────────────────────────────────────────────
# Grammar constants
# ─────────────────────────────────────────────────────────────────────

EMOJI_APPROVE = "\u2705"   # ✅
EMOJI_REVISE  = "\U0001f4dd"  # 📝
EMOJI_CANCEL  = "\u274c"   # ❌

_EMOJI_TO_ACTION: dict[str, str] = {
    EMOJI_APPROVE: "approve",
    EMOJI_REVISE:  "revise",
    EMOJI_CANCEL:  "cancel",
}

_KEYWORD_TO_ACTION: dict[str, str] = {
    "approve": "approve",
    "revise":  "revise",
    "cancel":  "cancel",
    # Confirmation-phase synonyms.
    "confirm": "approve",
    "yes":     "approve",
    "no":      "cancel",
    "back":    "cancel",
    "stop":    "cancel",
}


# ─────────────────────────────────────────────────────────────────────
# Result type
# ─────────────────────────────────────────────────────────────────────


@dataclass
class ParsedIntent:
    """Outcome of parsing one user message in the spec flow.

    action:
      ""        — input didn't match the grammar; surface `error` to user
      "approve" — approve the scope
      "revise"  — revise the scope (feedback may follow / already present)
      "cancel"  — cancel session

    scope:
      "all"     — the whole spec
      "points"  — specific point numbers; see `points` field

    points: 1-indexed point numbers (validated by caller against todo count)
    feedback: trailing free text after the scope (revise only, optional)
    error: non-empty when action == "" — a user-facing message explaining
           why the input was rejected
    """
    action: str = ""
    scope: str = "all"
    points: list[int] = field(default_factory=list)
    feedback: str = ""
    error: str = ""


# ─────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────


_POINT_SEP = re.compile(r"[,\s]+")
_KEYWORD_WORDS = tuple(_KEYWORD_TO_ACTION.keys())


# Every leading glyph/shortcode that means each action — Slack delivers
# reactions as shortcodes (`:memo:`) and clients send pencil variants, none
# of which matched the bare Unicode form (2026-07-22: a `:memo:` revise click
# fell through to the new-task menu). Ordered longest-first so `:pencil2:`
# isn't shadowed by a prefix. Each maps back to the canonical action emoji.
_EMOJI_VARIANTS: tuple[tuple[str, str], ...] = tuple(sorted(
    [
        (EMOJI_APPROVE, EMOJI_APPROVE), ("✔️", EMOJI_APPROVE),
        ("✔", EMOJI_APPROVE), ("\U0001f44d", EMOJI_APPROVE),
        (":white_check_mark:", EMOJI_APPROVE), (":heavy_check_mark:", EMOJI_APPROVE),
        (":thumbsup:", EMOJI_APPROVE), (":+1:", EMOJI_APPROVE),
        (EMOJI_REVISE, EMOJI_REVISE), (":memo:", EMOJI_REVISE),
        ("✏️", EMOJI_REVISE), ("✏", EMOJI_REVISE),
        ("\U0001f58a️", EMOJI_REVISE), ("\U0001f58a", EMOJI_REVISE),
        (":pencil:", EMOJI_REVISE), (":pencil2:", EMOJI_REVISE),
        (":lower_left_ballpoint_pen:", EMOJI_REVISE), (":writing_hand:", EMOJI_REVISE),
        (EMOJI_CANCEL, EMOJI_CANCEL), (":x:", EMOJI_CANCEL),
        (":negative_squared_cross_mark:", EMOJI_CANCEL),
        ("\U0001f44e", EMOJI_CANCEL), (":thumbsdown:", EMOJI_CANCEL),
    ],
    key=lambda kv: -len(kv[0]),
))


def _strip_leading_emoji(text: str) -> tuple[str, str]:
    """Return (canonical_action_emoji, rest_of_text). Recognizes the bare
    Unicode form AND Slack shortcodes / pencil-and-checkmark variants, all
    normalized to the canonical ✅/📝/❌. "" when nothing matches."""
    text = text.lstrip()
    for glyph, canonical in _EMOJI_VARIANTS:
        if text.startswith(glyph):
            return canonical, text[len(glyph):].lstrip()
    return "", text


# Conversational synonyms that only count as a COMMAND when the message is
# essentially just that word. Live incident 2026-07-19 23:39Z: a revision
# comment "No need to do anything in the panel" cancelled the whole flow
# because its first token matched no→cancel. "no"/"yes"/"stop"/"back"
# followed by substantive text is prose, not a button press; the explicit
# words (approve/revise/cancel/confirm) still act regardless.
_SOFT_KEYWORDS = frozenset({"yes", "no", "back", "stop"})
_SOFT_MAX_REST_CHARS = 8   # allows "no thanks" / "yes please" / "no."


def _strip_leading_keyword(text: str) -> tuple[str, str]:
    """Return (keyword_action, rest). action is "" when the first token
    isn't a recognized keyword — or is a soft synonym followed by real
    prose (see _SOFT_KEYWORDS)."""
    text = text.lstrip()
    if not text:
        return "", text
    # Split on first whitespace.
    first, _, rest = text.partition(" ")
    first_clean = first.rstrip(":,.!").lower()
    action = _KEYWORD_TO_ACTION.get(first_clean)
    if action and first_clean in _SOFT_KEYWORDS and \
            len(rest.strip()) > _SOFT_MAX_REST_CHARS:
        return "", text
    if action:
        return action, rest.lstrip()
    return "", text


def _parse_scope(
    raw_scope: str, n_points: int,
) -> tuple[str, list[int], str, str]:
    """Extract scope (all / point-list) + trailing feedback text.

    Returns (scope_label, points, feedback, error). On invalid points
    (non-numeric, out-of-range), error is populated and the caller
    should surface it without dispatching.
    """
    raw = (raw_scope or "").strip()
    if not raw:
        return "all", [], "", ""

    # "all" (optionally followed by feedback)
    if raw.lower().startswith("all"):
        trailing = raw[3:].lstrip(" ,:").strip()
        return "all", [], trailing, ""

    # Point list: grab the leading run of digits + separators + digits.
    # Anything after the first non-[digit|separator] run is feedback.
    m = re.match(
        r"^([0-9]+(?:[,\s]+[0-9]+)*)(?:\s*[,:\-]\s*|\s+)?(.*)$",
        raw,
        re.DOTALL,
    )
    if not m:
        # No leading digit-run. If the first token still contains a DIGIT it's
        # a malformed scope attempt ("-2", "2x") → keep the strict error. Pure
        # PROSE ("also add newpanel") is FREE-TEXT FEEDBACK, scope defaults to
        # all (2026-07-22 incident: "📝 also add newpanel" errored with "could
        # not parse scope" → the revise never opened its window → the user's
        # note hit the new-task menu). "revise <prose>" = revise-all + note.
        first_token = raw.split()[0] if raw.split() else ""
        if any(ch.isdigit() for ch in first_token):
            return (
                "", [], "",
                f"Could not parse scope: {raw[:40]!r}. "
                f"Use 'all' or point numbers (e.g. '2' or '1,3').",
            )
        return "all", [], raw, ""
    nums_str = m.group(1)
    feedback = (m.group(2) or "").strip()

    points: list[int] = []
    for part in _POINT_SEP.split(nums_str):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit():
            return (
                "", [], "",
                f"Invalid point number: {part!r}.",
            )
        n = int(part)
        if n < 1 or n > n_points:
            return (
                "", [], "",
                f"Point {n} out of range. Valid points: 1-{n_points}.",
            )
        if n not in points:
            points.append(n)

    if not points:
        # Shouldn't happen given the regex matched digits, but be safe.
        return "all", [], feedback, ""
    return "points", points, feedback, ""


# Bare affirmations / acks. At an approval gate these mean "approve"/"ok",
# NOT "here is my change note". They must stay on the nudge path so a customer
# who meant approve is never channelled into a whole-plan revise whose prompt
# says "send ✅ to apply your change" (fable review 2026-09-09).
_BARE_AFFIRMATIONS: frozenset[str] = frozenset({
    "ok", "okay", "oki", "okey", "okey dokey", "k", "kk", "yes", "yep",
    "yeah", "yup", "sure", "fine", "good", "great", "cool", "nice",
    "perfect", "done", "go", "go ahead", "lgtm", "thanks", "thanx", "thx",
    "ty", "thank you", "sounds good", "\U0001f44c", "\U0001f44d",
    "\U0001f64f", "\U0001f197", "\U0001f4af",
    "تمام", "تمّام", "تمام تمام", "اوكي", "أوكي", "اوكيه", "اوك", "ماشي",
    "منيح", "حلو", "تمي", "شكرا", "شكراً", "يسلمو", "نعم", "اي", "أي", "اوكى",
})


def looks_like_revise_note(text: str) -> bool:
    """True when free text at an approval gate is a plausible 'here's what to
    change' note — i.e. NOT a bare affirmation/ack and not one-char noise. Used
    so a substantive note ('only backend') becomes revise feedback while 'ok' /
    'تمام' / '👌' keep the ✅/📝/❌ nudge (and never fire a whole-plan revise)."""
    t = (text or "").strip()
    if not t:
        return False
    t_norm = t.strip(" .!?،؛…").strip().lower()
    if not t_norm or t_norm in _BARE_AFFIRMATIONS:
        return False
    words = t_norm.split()
    if len(words) == 1 and len(t_norm) <= 3:   # a stray 1-3 char token = noise
        return False
    return True


# ─────────────────────────────────────────────────────────────────────
# Main entry point — spec_pending_approval phase
# ─────────────────────────────────────────────────────────────────────


def parse_user_intent(text: str, n_points: int) -> ParsedIntent:
    """Parse a user message while the spec is in pending_approval.

    Grammar: see module docstring. Strict; returns action="" with a
    user-facing error when the input doesn't match. The caller sends
    that error back to the user instead of acting on half-parsed
    input.
    """
    text = (text or "").strip()
    if not text:
        return ParsedIntent(
            error="Empty input. Send ✅ Approve / 📝 Revise / ❌ Cancel.",
        )

    emoji, after_emoji = _strip_leading_emoji(text)
    keyword_action, after_keyword = _strip_leading_keyword(after_emoji)

    emoji_action = _EMOJI_TO_ACTION.get(emoji, "")
    action = emoji_action or keyword_action

    if not action:
        return ParsedIntent(
            error=(
                "Send one of:\n"
                "  ✅ Approve [all | 1,3]\n"
                "  📝 Revise [all | 2] [optional feedback]\n"
                "  ❌ Cancel"
            ),
        )

    # Conflict: emoji and keyword both present but disagree.
    if emoji_action and keyword_action and emoji_action != keyword_action:
        return ParsedIntent(
            error=(
                "Pick one intent: ✅ Approve, 📝 Revise, or ❌ Cancel. "
                f"You sent both {emoji} and '{keyword_action}' which disagree."
            ),
        )

    # Everything after the emoji+keyword is scope+feedback.
    scope_raw = after_keyword

    # Cancel takes no scope — if user wrote "cancel all" or "cancel 2"
    # that's fine, semantically the same as cancel. Don't error.
    if action == "cancel":
        return ParsedIntent(action="cancel")

    scope, points, feedback, err = _parse_scope(scope_raw, n_points)
    if err:
        return ParsedIntent(error=err)

    return ParsedIntent(
        action=action,
        scope=scope,
        points=points,
        feedback=feedback,
    )


# ─────────────────────────────────────────────────────────────────────
# Confirmation-phase parser — only ✅ / ❌ matter; everything else
# is raw feedback text to append to the window buffer.
# ─────────────────────────────────────────────────────────────────────


def parse_confirmation(text: str) -> ParsedIntent:
    """Light parser used while waiting for the user to confirm an
    already-gathered intent. Only cares about ✅ / ❌ (and their
    keyword equivalents). Any other input returns action="" +
    feedback=full-text so the caller knows to append to the debounce
    window and extend the timer.
    """
    text = (text or "").strip()
    if not text:
        return ParsedIntent()

    emoji, rest = _strip_leading_emoji(text)
    if emoji in (EMOJI_APPROVE,):
        return ParsedIntent(action="approve")
    if emoji in (EMOJI_CANCEL,):
        return ParsedIntent(action="cancel")

    # Keyword check (confirm / yes / no / back / cancel / stop).
    kw, _ = _strip_leading_keyword(text)
    if kw == "approve":
        return ParsedIntent(action="approve")
    if kw == "cancel":
        return ParsedIntent(action="cancel")

    # Everything else is feedback text.
    return ParsedIntent(action="", feedback=text)


__all__ = [
    "ParsedIntent",
    "parse_user_intent",
    "parse_confirmation",
    "EMOJI_APPROVE",
    "EMOJI_REVISE",
    "EMOJI_CANCEL",
]
