"""clarification/gate.py — main entry point for the clarification flow.

Two paths:
  1. Fresh message → `evaluate_fresh_message(text, ...)`
       - Heuristic confidence
       - If ≥ threshold: return Proceed(text)
       - Else: generate questions via cheap LLM, return Ask(...)
       - If round count would exceed max: return Abandon(...)
  2. Pending answer → `evaluate_answer(session, answer_text, ...)`
       - Combine original + history + new answer
       - Re-score
       - If ≥ threshold OR rounds == max: Proceed(combined_text)
       - Else: more questions → Ask(...)

Both paths NEVER raise; on internal error they fall back to Proceed
(better to attempt the spec than block the user).

Thresholds & caps configurable via feature flags:
  flags.get("clarification_threshold", default="0.7")
  flags.get("clarification_max_rounds", default="3")
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Union

from clarification import state
from clarification.confidence import score_confidence
from clarification.questions import generate_questions
from observability.logging import get_logger

_log = get_logger("squadcode.clarification.gate")

# ── Decision types (sum type via dataclasses) ────────────────────────────

@dataclass(frozen=True)
class Proceed:
    """Skip clarification — go straight to spec generation."""
    text: str
    confidence: float
    rounds_used: int = 0


@dataclass(frozen=True)
class Ask:
    """Ask the user one or more questions and pause until they answer."""
    questions: list[str]
    round_number: int
    confidence: float
    session_id: Optional[str] = None  # set after state.open_clarification


@dataclass(frozen=True)
class Abandon:
    """Max rounds exhausted; offer user best-effort or rephrase."""
    reason: str


Decision = Union[Proceed, Ask, Abandon]


# ── Tunables (read once per call from feature flags) ────────────────────

def _threshold(tenant_id: Optional[str]) -> float:
    """Below this score → ask questions. 0.55 default empirically catches
    'make it better' / vague-rebuilds without asking about already-clear
    requests like 'add OAuth to /signup'. Tunable per tenant."""
    try:
        from flags import get as _flag_get
        raw = _flag_get(
            "clarification_threshold",
            tenant_id=tenant_id,
            default="0.55",
        )
        return max(0.0, min(1.0, float(raw)))
    except Exception:
        return 0.55


def _max_rounds(tenant_id: Optional[str]) -> int:
    try:
        from flags import get as _flag_get
        raw = _flag_get("clarification_max_rounds", tenant_id=tenant_id, default="3")
        return max(1, min(5, int(raw)))
    except Exception:
        return 3


def _conversation_budget(tenant_id: Optional[str]) -> int:
    """Max clarification questions a user is asked across a WHOLE conversation
    (all sequential sessions) before the gate proceeds best-effort instead of
    opening yet another clarification. `max_rounds` caps ONE session; this caps
    the cumulative interrogation that caused the Example flood (11 questions /
    5 sessions / 39 min for one non-technical user). Tunable per tenant."""
    try:
        from flags import get as _flag_get
        raw = _flag_get(
            "clarification_conversation_budget", tenant_id=tenant_id, default="4")
        return max(1, min(20, int(raw)))
    except Exception as e:  # noqa: BLE001
        _log.debug("clarification.budget_flag_default", error=type(e).__name__)
        return 4


def _budget_window_min(tenant_id: Optional[str]) -> int:
    """Rolling window (minutes) over which the conversation budget is counted."""
    try:
        from flags import get as _flag_get
        raw = _flag_get(
            "clarification_budget_window_min", tenant_id=tenant_id, default="120")
        return max(5, min(1440, int(raw)))
    except Exception as e:  # noqa: BLE001
        _log.debug("clarification.window_flag_default", error=type(e).__name__)
        return 120


def is_enabled(tenant_id: Optional[str]) -> bool:
    """The gate is opt-in per tenant. Default off — explicit on via flag."""
    try:
        from flags import is_on
        return is_on("clarification_gate", tenant_id=tenant_id, default=False)
    except Exception:
        return False


# ── Path 1: fresh message ───────────────────────────────────────────────

async def evaluate_fresh_message(
    *,
    text: str,
    tenant_id: str,
    phone: str,
    workspace_id: str,
    channel: str,
    chat_id: str,
    project_id: Optional[str] = None,
) -> Decision:
    """Decide what to do with a brand-new user message."""
    # Defensive: if gate disabled, always proceed (no-op)
    if not is_enabled(tenant_id):
        return Proceed(text=text, confidence=1.0, rounds_used=0)

    threshold = _threshold(tenant_id)
    cr = score_confidence(text)

    if cr.score >= threshold:
        return Proceed(text=text, confidence=cr.score, rounds_used=0)

    # ── Conversation budget (2026-10-13 Example flood) ──────────────────
    # The per-session round cap does NOT bound a user re-clarified across
    # SEQUENTIAL sessions: each fresh message opens a new clar_ session
    # (supersede rule) asking 2-3 MORE questions, with no memory of how many
    # were already answered — one non-technical user got 11 questions / 5
    # sessions / 39 min. Once the cumulative count hits the budget, proceed
    # best-effort (discovery/spec-gen surface residual gaps as ASSUMPTIONS,
    # not more user questions) instead of interrogating again. Fail-open:
    # recent_question_count returns 0 on error, so a hiccup never blocks a
    # legitimate first clarification.
    budget = _conversation_budget(tenant_id)
    already = state.recent_question_count(
        phone, tenant_id, within_minutes=_budget_window_min(tenant_id))
    if already >= budget:
        _log.info("clarification.budget_reached_proceeding",
                  asked=already, budget=budget)
        return Proceed(text=text, confidence=cr.score, rounds_used=0)

    # Need clarification — generate questions
    qs = await generate_questions(
        text=text,
        missing=cr.missing,
        language="ar" if any(c >= "؀" and c <= "ۿ" for c in text) else "en",
        max_questions=2 if cr.score >= 0.4 else 3,
    )

    if not qs:
        # Question generator failed AND fallback was empty (shouldn't
        # happen with the current fallback list, but defend anyway).
        return Proceed(text=text, confidence=cr.score, rounds_used=0)

    sid = state.open_clarification(
        phone=phone, tenant_id=tenant_id, workspace_id=workspace_id,
        channel=channel, chat_id=chat_id,
        original_text=text, questions=qs, confidence=cr.score,
        project_id=project_id,
    )
    return Ask(
        questions=qs,
        round_number=1,
        confidence=cr.score,
        session_id=sid,
    )


# ── Path 2: user answered a pending question ───────────────────────────

async def evaluate_answer(
    *,
    session: dict,
    answer_text: str,
    tenant_id: str,
) -> Decision:
    """Process the user's answer to the open clarification round."""
    # ── Cancel escape (founder, 2026-07-03 evening) ──────────────────
    # "Cancel" as a clarification reply did NOTHING: every reply was
    # treated as an answer to re-score, and the Abandon type — designed
    # for exactly this — was never returned by anything. A cancel-intent
    # reply now abandons the clarification; the caller closes the
    # session and confirms to the customer.
    # 2026-10-31: a cancel PHRASE ("cancel — just a test", "وقف من فضلك",
    # "stop please") counts too — whole-word-only let it through as an
    # answer and the gate re-asked a NEW clarification (web chat).
    try:
        from v2.orchestration.text_intents import is_cancel_intent
        if is_cancel_intent(answer_text):
            return Abandon(reason="user_cancelled")
    except Exception:
        pass

    # Fix #5c: the answer to the ONE "extend the existing or build new?" question is final - never re-scored.
    from v2 import request_contradiction as _rcx  # noqa: PLC0415
    _cx = _rcx.on_answer(session, answer_text)
    if _cx is not None:
        return Proceed(text=_cx, confidence=1.0, rounds_used=int(session.get("clarification_round") or 1))
    # sq-external: the answer to the ONE "what is this external service?" question is final too (stored).
    from v2.external_services import intake as _xin  # noqa: PLC0415
    _xa = _xin.on_answer(session, answer_text)
    if _xa is not None:
        return Proceed(text=_xa, confidence=1.0, rounds_used=int(session.get("clarification_round") or 1))
    # Fix C: the answer to the ONE business-rule decision question is final too.
    from v2.business_rules import io as _bri  # noqa: PLC0415
    _bx = _bri.on_answer(session, answer_text)
    if _bx is not None:
        return Proceed(text=_bx, confidence=1.0, rounds_used=int(session.get("clarification_round") or 1))

    threshold = _threshold(tenant_id)
    max_rounds = _max_rounds(tenant_id)

    cur_round = int(session.get("clarification_round") or 1)

    # Build a probe from history + answer to re-score confidence
    combined_for_score = state.consume_clarified_text(session) + "\n" + answer_text
    cr = score_confidence(combined_for_score)

    # Cap reached: always proceed (don't loop forever) or abandon
    if cur_round >= max_rounds:
        # Don't change session state here — caller orchestrates the
        # transition (so we have one place that flips the row).
        return Proceed(
            text=combined_for_score,
            confidence=cr.score,
            rounds_used=cur_round,
        )

    if cr.score >= threshold:
        # Done — record final answer, no more questions
        state.record_answer_and_advance(
            session=session,
            answer=answer_text,
            next_questions=None,
            new_confidence=cr.score,
        )
        return Proceed(
            text=combined_for_score,
            confidence=cr.score,
            rounds_used=cur_round,
        )

    # More questions
    qs = await generate_questions(
        text=combined_for_score,
        missing=cr.missing,
        language="ar" if any(c >= "؀" and c <= "ۿ" for c in combined_for_score) else "en",
        max_questions=2,
    )

    if not qs:
        # Generator failed → bail out as Proceed so user isn't stuck
        return Proceed(text=combined_for_score, confidence=cr.score, rounds_used=cur_round)

    state.record_answer_and_advance(
        session=session,
        answer=answer_text,
        next_questions=qs,
        new_confidence=cr.score,
    )
    return Ask(
        questions=qs,
        round_number=cur_round + 1,
        confidence=cr.score,
        session_id=session["id"],
    )


# ── Slack/WhatsApp message formatter ────────────────────────────────────

def format_question_message(decision: Ask, language: str = "en") -> str:
    """Render an Ask decision as a single user-facing message body.

    Kept here (not in a UI module) so EVERY channel formats consistently.
    Slack-specific block-kit can wrap this if needed.

    Header/footer are localized via i18n keys (all 9 languages); the
    questions themselves are generated in the user's language upstream.
    """
    from i18n.strings import t
    header = t("clarification_header", language)
    footer = t("clarification_footer", language)

    lines = [header, ""]
    for i, q in enumerate(decision.questions, 1):
        lines.append(f"{i}. {q}")
    lines.append("")
    lines.append(footer)
    return "\n".join(lines)
