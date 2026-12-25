"""v2/request_status.py — request status as ONE emoji reaction on the
customer's original message, swapped as the request moves on.

Product-owner requirement (2026-10-20): no text bubbles for status/progress
("reading code", "working on it", heartbeats, "Revising", "Already
processing", "Spec approved... I'll send PRs as each todo completes", ...).
Instead the customer's own message carries one reaction that is replaced as
the state changes:

    👀 received → 🔍 understanding / reading code → 📝 plan ready →
    ⚙️ working → 🧪 verifying → ✅ done | ⚠️ needs attention | ❌ failed

Text stays ONLY for what the customer must read or act on: questions, the
plan for approval, the final result, an honest failure notice.

How it is wired: shared.wa_send asks classify() about every outbound text.
A pure-status text is turned into a reaction swap and NOT sent; a
result/plan/failure text is sent AND moves the reaction. If the reaction
cannot be placed (no anchor yet, legacy session, Slack app without
reactions:write) the text is sent exactly as before — never silence.

The catalogue below maps the exact status messages from the customer-journey
catalogue (~/scratch/cj/code-journey.md, i18n/strings.py keys) to states.

.
"""
from __future__ import annotations

import re
from typing import Optional

import channels as _channels
from observability.logging import get_logger

_log = get_logger("squadcode.request_status")

RECEIVED, UNDERSTANDING, PLAN_READY, WORKING, VERIFYING = (
    "received", "understanding", "plan_ready", "working", "verifying")
DONE, ATTENTION, FAILED = "done", "attention", "failed"
# Final state after the customer's PR(s) merged (v2/merged_final_state):
# SquadCode's responsibility ends at merge — technical readers see 🟣.
MERGED = "merged"
TERMINAL = frozenset({DONE, ATTENTION, FAILED, MERGED})
_RANK = {RECEIVED: 0, UNDERSTANDING: 1, PLAN_READY: 2, WORKING: 3,
         VERIFYING: 4, DONE: 5, ATTENTION: 5, FAILED: 5, MERGED: 6}

# The reaction for each status is the channel's (ChannelAdapter.status_reactions,
# declared by the chat add-on): core never names a platform. No table = no
# status reactions on that channel (the status is sent as text).


def reactions_for(channel: str) -> dict:
    """status -> reaction on `channel` ({} when its adapter shows no status reactions)."""
    return dict(_channels.attr(channel, "status_reactions", {}) or {})


# ── Catalogue ────────────────────────────────────────────────────────────
# (pattern, status-or-None, suppress_text). status None + suppress = pure
# noise that changes nothing ("📝 Got it — one moment…"): drop the bubble,
# keep the current reaction. Patterns match the START of the message.

def _i18n_variants(*keys: str) -> list[str]:
    try:
        from i18n.strings import STRINGS
    except Exception as e:  # noqa: BLE001
        _log.debug("status.i18n_unavailable", error=str(e)[:80])
        return []
    out: list[str] = []
    for k in keys:
        for v in (STRINGS.get(k) or {}).values():
            if isinstance(v, str) and v.strip():
                head = v.split("{", 1)[0].strip()
                if len(head) >= 4:
                    out.append(re.escape(head))
    return out


def _alt(parts: list[str]) -> str:
    return "(?:" + "|".join(parts) + ")" if parts else "(?!x)x"


def _build_catalogue() -> list[tuple[re.Pattern, Optional[str], bool, bool]]:
    """(regex, status, suppress, force) — force lets a revise move the
    reaction BACK from plan_ready to understanding."""
    rows: list[tuple[str, Optional[str], bool, bool]] = [
        # ── received ──
        (_alt(_i18n_variants("received_processing")), RECEIVED, True, False),
        # ── acks that change nothing ──
        (_alt(_i18n_variants("progress_reply_received")), None, True, False),
        (r"Already processing — please wait", None, True, False),
        (r"Still working on your previous request", None, True, False),
        (r"This is taking longer than it should on my side", None, True, False),
        (r"⏳ Still drafting your plan", None, True, False),
        (r"🔄 Refreshing the \*[^*\n]+\* code index", None, True, False),
        (r"🔗 PR: \S+\s*$", None, True, False),
        # ── understanding / reading code ──
        (r"🔍 [^\n?؟]{1,170}$", UNDERSTANDING, True, False),
        (_alt(_i18n_variants(
            "progress_reading_code", "progress_drafting_plan",
            "progress_almost_ready", "progress_still_working",
            "progress_still_working_2", "progress_still_working_3")),
         UNDERSTANDING, True, False),
        (r"✅ Got it — drafting your plan now", UNDERSTANDING, True, False),
        (_alt(_i18n_variants("spec_processing_ack")), UNDERSTANDING, True, False),
        (r"🔄 (?:Analysis|Plan generation) was interrupted\. Retrying", UNDERSTANDING, True, False),
        (_alt(_i18n_variants("revising_spec", "reanalyzing_correction")),
         UNDERSTANDING, True, True),
        # ── working ──
        (_alt(_i18n_variants("executing_changes", "executing_project")), WORKING, True, False),
        (r"✅ Spec approved\. Working through", WORKING, True, False),
        # v2/progress_i18n.py Arabic twins — same status as the English
        (r"✅ تمت الموافقة على الخطة — (?:أشتغل على|أحلّل)", WORKING, True, False),
        (r"(?:🔧 أعمل على|🔄 أعدّل|🔄 أعيد المحاولة على) \*", WORKING, True, False),
        (r"✅ (?:On it — started|تمام، بلّشت)\s*$", WORKING, True, False),
        (r"🚀 Executing \d+ milestone", WORKING, True, False),
        (r"═+ Todo \d+/\d+", WORKING, True, False),
        (r"(?:🔧 Running|🔄 Revising|🔄 Retrying) \*", WORKING, True, False),
        (r"(?:📥 Cloning|🔧 Preparing) \*", WORKING, True, False),
        (r"✅ (?:Cloned\. Starting|Ready\. Applying)", WORKING, True, False),
        (r"✏️ \[\d+\] Editing", WORKING, True, False),
        (r"📦 Committing \d+ file", WORKING, True, False),
        (r"⚙️ Working on \*", WORKING, True, False),
        (r"(?:🧪 Preflight|✅ Preflight build passed|🔧 Preflight #\d+)", WORKING, True, False),
        (r"🧱 Build failed \([^)]*attempt", WORKING, True, False),
        (r"🔧 \*[^*\n]+\* — \d+ todos will run", WORKING, True, False),
        (r"➡️ Moving on to Todo", WORKING, True, False),
        (r"✅ \*Step \d+ of \d+ done\*", WORKING, True, False),
        # ── verifying ──
        (r"✅ All code changes are done — running the final build", VERIFYING, True, False),
        (r"✅ Build check passed for \*", VERIFYING, True, False),
        (r"(?:✅ كل تعديلات الكود خلصت|✅ فحص البناء نجح لـ \*|⚡ تخطّيت فحص البناء لـ \*)", VERIFYING, True, False),
        (r"⚡ Skipping build check for \*", VERIFYING, True, False),
        # ── text the customer must read: keep it, move the reaction ──
        (r"(?:Here's my plan for:|هاي خطتي لـ:|Here's what I'll do for you:|\*Spec:\*)", PLAN_READY, False, True),
        (r"\*?(?:✅ Done — |✅ خلص — |ℹ️ Done — no code changes|🎉 \*[^*\n]+\* — PR opened)", DONE, False, False),
        # success gate (2026-10-29) cards — never ✅ without build/CI evidence
        (r"⚠️ (?:Build NOT verified|The build/CI check FAILED|CI turned red|"
         r"We are NOT marking|Squad is NOT marking|لم نتحقق من البناء|لم يُتحقَّق من البناء|فحص البناء/الـ CI فشل|"
         r"فحص الـ CI صار أحمر|ما منعتبر|Squad ما بيعتبر)", ATTENTION, False, False),
        (r"\*?⚠️ (?:Applied — but not yet verified|Partly done|Marked partial|"
         r"Please confirm|Your work is built|The fix was applied, but|"
         r"Your (?:\d+ )?pull requests? (?:is|are) ready — but NOT safe to merge|"
         r"Ready — but not safe to merge yet|جاهز — بس لسا ما بينفع تدمجه|"   # result_card.DRIFT_TITLE
         "\u2064\u2061\u2064)", ATTENTION, False, False),   # card_sentences.ATTENTION: localized header
        # 2026-11-03 ONE result card (v2/orchestration/result_card) titles
        (r"⛔ (?:لا تدمج هالـ PR|Do not merge this pull request)", ATTENTION, False, False),
        (r"⚠️ (?:انطبّق — راجعه قبل الدمج|Applied — review it before merging|انعمل جزء من الطلب)", ATTENTION, False, False),
        (r"\*?❌ (?:Couldn't finish|ما قدرنا نخلّص الطلب|ما قدر Squad يخلّص الطلب)", FAILED, False, False),   # result_card._AR_HEADS
        (r"I hit a problem on my side and couldn't finish", FAILED, False, False),
        (_alt(_i18n_variants("error_spec_failed", "error_spec_busy",
                             "error_spec_model_config", "error_spec_timeout")),
         FAILED, False, False),
    ]
    out = []
    for pat, st, sup, force in rows:
        try:
            out.append((re.compile(r"^\s*" + pat, re.S), st, sup, force))
        except re.error as e:
            _log.warning("status.bad_pattern", pattern=pat[:60], error=str(e)[:80])
    return out


_CATALOGUE: list = []
# A message that asks the customer something is NEVER a pure status bubble.
_DECISION_RE = re.compile(
    r"\bReply\b|\breply\b|\bSend [✅❌📝]|\?\s*$|؟|\?\n|رد ب|أرسل|ردّ ب")
_MAX_SUPPRESS_LEN = 1500


def classify(text: str) -> tuple[Optional[str], bool, bool]:
    """(status, suppress_text, force) for an outbound text. (None, False,
    False) = ordinary message, untouched."""
    global _CATALOGUE
    if not text or not text.strip():
        return None, False, False
    if not _CATALOGUE:
        _CATALOGUE = _build_catalogue()
    from v2 import prelocalized  # noqa: PLC0415 — markers / RTL marks never hide the start
    text = re.sub("[\u200e\u200f\u2066-\u2069]", "", prelocalized.strip(text))
    for rx, st, sup, force in _CATALOGUE:
        if rx.match(text):
            if sup and (len(text) > _MAX_SUPPRESS_LEN or _DECISION_RE.search(text)):
                return st, False, force
            return st, sup, force
    return None, False, False


def allowed(prev: Optional[str], new: str, force: bool = False) -> bool:
    """Monotone progress: a late heartbeat must not drag ✅ back to ⚙️."""
    if not new or prev == new:
        return False
    if prev is None:
        return True
    if new in TERMINAL:
        return True
    if prev in TERMINAL:
        return False
    if force:
        return True
    return _RANK.get(new, 0) > _RANK.get(prev, 0)


# Status placed on an inbound message BEFORE its session existed (the 👀 at
# intake): process-local, copied into the session by request_anchor.stamp.
_pending: dict[str, str] = {}


def _key(anchor: dict) -> str:
    return f"{anchor.get('channel')}|{anchor.get('chat_id')}|{anchor.get('msg_id')}"


def pending_status_for(anchor: dict) -> Optional[str]:
    return _pending.get(_key(anchor))




async def _bridge_reaction(recipient: str, channel: str, chat_id: str,
                           msg_id: str, emoji: str) -> bool:
    payload = {"to": recipient, "message_id": msg_id, "emoji": emoji,
               "channel": channel, "chat_id": chat_id or recipient}
    try:
        resp = await _channels.legacy_post("react", json=payload)
        return resp.status_code < 500 and bool((resp.json() or {}).get("ok"))
    except Exception as e:  # noqa: BLE001
        _log.debug("status.bridge_react_failed", channel=channel, error=str(e)[:120])
        return False


async def set_status(anchor: Optional[dict], status: str, *, recipient: str,
                     channel: str, chat_id: str | None,
                     session_id: str | None = None, force: bool = False) -> bool:
    """Swap the status reaction on the customer's original message.

    Returns True when the customer can SEE the status (placed now, or already
    showing / intentionally not regressed) — the caller may then drop the
    status text. False → the caller must send the text (no anchor, legacy
    bot-message anchor, missing scope, API failure)."""
    if not anchor or not anchor.get("msg_id"):
        return False
    channel = (channel or "web").lower()
    table = reactions_for(channel)
    if not table:
        return False
    key = _key(anchor)
    prev = anchor.get("status") or _pending.get(key)
    if prev == status or not allowed(prev, status, force):
        # Same state already showing, or a stale/regressing beat — nothing to
        # change, but the customer already sees a (newer) status.
        return bool(prev)
    msg_id = str(anchor["msg_id"])
    chat = str(anchor.get("chat_id") or chat_id or recipient)
    # the adapter swaps the reaction (one status reaction per message)
    ok = await _bridge_reaction(recipient, channel, chat, msg_id, table[status])
    if not ok:
        _log.info("status.reaction_unavailable", channel=channel, status=status)
        return False
    anchor["status"] = status
    _pending[key] = status
    if len(_pending) > 5000:
        _pending.clear()
    if session_id:
        try:
            import asyncio

            import db
            await asyncio.to_thread(
                db.update_v2_session, session_id, data={"anchor": {"status": status}})
        except Exception as e:  # noqa: BLE001
            _log.debug("status.persist_failed", error=str(e)[:120])
    _log.info("status.reaction_set", channel=channel, status=status, prev=prev or "-")
    return True


async def mark(session_id: str | None, status: str, *, force: bool = False) -> bool:
    """Explicit transition for code that knows the state but sends no text
    (e.g. discovery start → 🔍). Resolves the session's anchor itself."""
    if not session_id:
        return False
    try:
        import asyncio

        import db
        from v2 import request_anchor as _ra
        s = await asyncio.to_thread(db.get_v2_session_by_id, session_id)
        a = _ra.anchor_of(s) if s else None
        if not a:
            return False
        return await set_status(a, status, recipient=s.get("phone") or "",
                                channel=s.get("channel") or "", chat_id=s.get("chat_id"),
                                session_id=session_id, force=force)
    except Exception as e:  # noqa: BLE001
        _log.debug("status.mark_failed", error=str(e)[:120])
        return False
