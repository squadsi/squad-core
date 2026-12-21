"""
v2/intent_router.py — LLM-driven intent classification for inbound user messages.

Replaces the rule-based parsers (parse_approval, _should_skip_ack,
_looks_like_approval_grammar) with a single multilingual classifier
that reads the message in CONTEXT of the conversation and current
pipeline state. Why this exists:

  - Regex parsers required users to type `✅ Approve [all | 1,3]` —
    natural replies like "yeah do it" or "أعتمد" or "looks good ship"
    didn't parse. The founder spent today's session escalating about
    exactly this surface.
  - Skip-ack keyword lists drift across languages.
  - Work-state messages were "ignored" — the LLM never even read them,
    so users couldn't ask status questions or add scope mid-flight.

This module wraps `v2.brain.classify` (which already handles model
selection, escalation, structured-output parsing, llm_decisions audit
log) so we get all of that for free.

Defense in depth — the classifier never runs alone:
  1. Try the LLM classifier (the light-tier stage model; ~200-500ms).
  2. If confidence < CONFIDENCE_THRESHOLD or the call fails, fall back
     to the existing `parse_approval()` rule-based parser.
  3. If THAT also fails, return Intent.OTHER and let the caller surface
     a helpful prompt.

Every classification is metric'd (`intent_classified_total{intent,
source}`) and audit-logged. No silent magic — operators can chart
intent distribution + LLM-vs-fallback rate from /metrics.
"""
from __future__ import annotations

import json as _json
import os
from dataclasses import dataclass, field
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.intent_router")

# Confidence below this → fall back to the rule-based parser. The LLM
# is good but it's not perfect on edge cases (one-word replies, mixed
# languages, sarcasm). The rule parser is a safety net, not a primary.
_CONFIDENCE_THRESHOLD = float(os.getenv("INTENT_CONFIDENCE_THRESHOLD", "0.75"))

# Hard cap on the LLM classifier round-trip. Inbound message handling
# already has Stage 1's V2_DISPATCH_TIMEOUT cap; this is an inner
# bound so we don't burn 5s on classification when the user is
# waiting on a heartbeat.
_INTENT_TIMEOUT_S = float(os.getenv("INTENT_CLASSIFY_TIMEOUT_S", "4"))


# ─────────────────────────────────────────────────────────────────────
# Intent vocabulary
# ─────────────────────────────────────────────────────────────────────
# Stable string constants — easier than an Enum for JSON round-trips
# and external tooling. Don't add intents without bumping the prompt.
INTENT_APPROVE       = "approve"        # proceed with current proposal as-is
INTENT_APPROVE_SOME  = "approve_some"   # proceed with specific points (extract scope)
INTENT_REVISE        = "revise"         # change the proposal
INTENT_CANCEL        = "cancel"         # stop / abandon
INTENT_QUESTION      = "question"       # asking about the task / why / how
INTENT_STATUS        = "status"         # "what's happening / where are we"
INTENT_SCOPE_ADD     = "scope_add"      # add MORE work to current task
INTENT_NEW_TASK      = "new_task"       # fresh request unrelated to current
INTENT_OTHER         = "other"          # chitchat, unclear, no actionable

ALL_INTENTS = (
    INTENT_APPROVE, INTENT_APPROVE_SOME, INTENT_REVISE, INTENT_CANCEL,
    INTENT_QUESTION, INTENT_STATUS, INTENT_SCOPE_ADD, INTENT_NEW_TASK,
    INTENT_OTHER,
)

# Source tag — recorded on every IntentResult so we can chart
# LLM-vs-fallback rate and tune the confidence threshold.
SOURCE_LLM      = "llm"
SOURCE_FALLBACK = "rule_fallback"
SOURCE_FORCED   = "forced_button"  # button click bypassed classification


@dataclass
class IntentResult:
    """Output of a single intent classification call."""
    intent: str = INTENT_OTHER
    confidence: float = 0.0
    scope: str = ""              # "all" | "1,3" | ""
    points: list[int] = field(default_factory=list)  # parsed scope numbers
    feedback: str = ""           # extracted revise / scope_add text
    question: str = ""           # extracted question (intent=question)
    reason: str = ""             # one-sentence why
    source: str = SOURCE_LLM
    raw: str = ""                # raw LLM output for debugging
    latency_ms: int = 0
    error: str = ""
    # Phase 1 scope-override fix (2026-06-24). Structured explicit-scope signal
    # resolved deterministically alongside the LLM intent. None when the
    # `scope_contract` feature flag is off or no project catalog was supplied.
    # Type: v2.scope_contract.ScopeContract | None (kept loose to avoid an
    # import cycle at module load).
    scope_contract: Optional[object] = None

    def is_actionable(self) -> bool:
        """True if the orchestrator should dispatch on this intent.
        OTHER + low-confidence are not actionable; caller should ask
        for clarification or run the rule-based fallback."""
        return self.intent != INTENT_OTHER and self.confidence >= _CONFIDENCE_THRESHOLD


# ─────────────────────────────────────────────────────────────────────
# LLM prompt
# ─────────────────────────────────────────────────────────────────────
# Kept short so the round-trip stays under ~500ms. Sonnet/Haiku 4.x
# handle multilingual + JSON output reliably without verbose examples.

_SYSTEM_PROMPT = """You are an intent classifier for Squad, a developer agent that builds features for non-technical product owners.

The user sent a message during an active task. Classify their intent based on the conversation state and the message itself.

Output EXACTLY this JSON object (no markdown fences, no commentary):

{
  "intent": "approve | approve_some | revise | cancel | question | status | scope_add | new_task | other",
  "confidence": 0.0-1.0,
  "scope": "all | <comma-separated point numbers> | ",
  "feedback": "<extracted revision/scope-add text>",
  "question": "<the user's question if intent=question>",
  "reason": "<one short sentence>"
}

Intent definitions:
- approve       — user wants to proceed with the current proposal as-is. ("yes", "go ahead", "ship it", "looks good", "✅", "موافق", "تمام")
- approve_some  — proceed with specific items only. Extract the numbers into "scope". ("approve 1 and 3", "ship just A", "✅ 1,2")
- revise        — user wants the current proposal changed. Put the change request in "feedback". ("change X", "no, do Y", "make it shorter", "📝 ...")
- cancel        — stop/abandon current task. ("cancel", "stop", "kill it", "❌", "إلغاء")
- question      — asking about the task, the agent's reasoning, or how something works. Put their question in "question".
- status        — "what's the status / where are we / how long" — a specific subset of question.
- scope_add     — user wants MORE of the CURRENT task's work included: another project/component/surface of the SAME feature, or an extra related change. ("also fix the login button", "while you're at it, add Y", "the website too", "الويب سايت ايضا", "backend as well", "و الموبايل كمان"). Put the added surface in "feedback".
- new_task      — a DIFFERENT, unrelated request. The user has moved on to another feature/problem that shares nothing with the current task.
- other         — chitchat, unclear, no clear actionable intent.

Rules:
1. Multilingual: handle Arabic, Turkish, Spanish, French, Portuguese, German, Persian, Chinese natively. Don't mistranslate.
2. Confidence: 1.0 = unambiguous (✅, "approve all"), 0.5 = ambiguous, 0.0 = no idea. Be honest — low confidence triggers a fallback.
3. Bare digit strings: "1", "1,3", "2 5" almost always mean approve_some at a parked gate. Set scope accordingly.
4. Free-form text without an explicit approval/cancel keyword that mentions the current task is usually revise.
5. If the message is clearly a fresh task (long, describes a new problem, no relation to current) → new_task.
6. CRITICAL — "also / too / as well / كمان / ايضا / أيضًا" + a project, surface, or component name is ALWAYS scope_add on the SAME task, NEVER new_task. A short phrase naming a project the current spec touches (e.g. "the website too", "الويب سايت ايضا", "and the frontend") means "widen the current spec to that project" — it is scope_add (or revise if it corrects what's proposed), and MUST NOT be classified new_task. new_task requires an unmistakably UNRELATED request, not an addition to what's on screen.
7. Output ONLY the JSON. Start with { and end with }."""


def _build_user_prompt(
    *,
    text: str,
    state: str,
    task_summary: str,
    last_messages: list[dict],
    available_points: int,
    lang: str,
) -> str:
    """Compose the user-side prompt with task context."""
    _hist_lines: list[str] = []
    for msg in (last_messages or [])[-3:]:  # at most last 3 turns
        _role = msg.get("role", "")
        _content = (msg.get("content") or "")[:200]
        if _role and _content:
            _hist_lines.append(f"  {_role}: {_content}")
    _hist_str = "\n".join(_hist_lines) if _hist_lines else "  (none)"

    return (
        f"Conversation state: {state or 'unknown'}\n"
        f"User language: {lang or 'unknown'}\n"
        f"Available approval points: {available_points if available_points > 0 else 'n/a'}\n"
        f"Task summary: {task_summary or '(empty)'}\n"
        f"Recent messages:\n{_hist_str}\n"
        f"\n--- New user message ---\n{text}\n"
        f"--- End ---"
    )


def _parse_scope_to_points(scope: str, max_point: int = 99) -> list[int]:
    """Parse 'scope' field into integer list. Robust to commas/spaces."""
    if not scope or scope == "all":
        return []
    points: list[int] = []
    import re
    for tok in re.split(r"[,\s]+", scope.strip()):
        if not tok:
            continue
        try:
            n = int(tok)
            if 1 <= n <= max_point:
                points.append(n)
        except ValueError:
            continue
    return points


# ─────────────────────────────────────────────────────────────────────
# Public entry point
# ─────────────────────────────────────────────────────────────────────


def classify_intent(
    text: str,
    *,
    state: str = "",
    task_summary: str = "",
    last_messages: Optional[list[dict]] = None,
    lang: str = "",
    available_points: int = 0,
    session_id: str = "",
    phone: str = "",
    tenant_id: str = "",
) -> IntentResult:
    """Classify a user message into a structured intent.

    The caller is responsible for deciding what to do with the result —
    this function just extracts intent + scope + feedback. Use
    `result.is_actionable()` to gate the rule-based fallback.

    Args:
      text:              the user's message (already trimmed/normalized)
      state:             current session state — gives the LLM context
                         about whether this is a parked gate, work
                         state, or fresh-message surface
      task_summary:      one-line description of the active task; helps
                         the LLM tell "new_task" from "revise" / "scope_add"
      last_messages:     last 3 turns (each {role, content}) for context
      lang:              user's UI language code — feeds the prompt
      available_points:  if state is a parked gate, how many numbered
                         points the user can approve/revise; lets the
                         LLM ground the scope field
      session_id, phone, tenant_id: forwarded to brain.classify for
                         llm_decisions audit
    """
    from observability.metrics import intent_classified_total

    text = (text or "").strip()
    if not text:
        return IntentResult(
            intent=INTENT_OTHER, confidence=0.0,
            reason="empty input", source=SOURCE_LLM,
        )

    user_prompt = _build_user_prompt(
        text=text, state=state, task_summary=task_summary,
        last_messages=last_messages or [], available_points=available_points,
        lang=lang,
    )

    # ── Primary: LLM call via the existing brain infra ─────────────
    import time
    _t0 = time.monotonic()
    try:
        from claude_runner import _get_litellm_model, model_out_limit
        from v2.brain import classify as _brain_classify
        _ir_model, _ = _get_litellm_model("routing")
        # Intent classification emits a tiny JSON ({intent, confidence,
        # reason}) — a few hundred tokens. Requesting the model's FULL
        # output budget (model_out_limit → 64000 for haiku, 128000 for
        # kimi) is both wasteful AND trips Bedrock's per-model request
        # ceiling: several inference profiles (haiku-4.5-classic,
        # nova-pro) reject a requested max_tokens > 10000 with
        # "The maximum tokens you requested exceeds the model limit of
        # 10000" — a 400 that fails the ENTIRE routing chain and blocks
        # the message from being classified at all (observed since
        # 2026-06-08; surfaces as "revision failed" / message ignored).
        # Cap at a classification-appropriate size, never above the
        # model's own limit.
        _routing_max = min(model_out_limit(_ir_model), 2000)
        result = _brain_classify(
            system_prompt=_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            kind="intent_router",
            task_type="routing",       # Uses the routing model tier
            session_id=session_id,
            phone=phone,
            tenant_id=tenant_id,
            max_tokens=_routing_max,
        )
    except Exception as _e:
        _log.warning(
            "intent_router.classify_exception",
            error=str(_e),
            phone_suffix=(phone or "")[-6:],
        )
        intent_classified_total.labels(
            intent=INTENT_OTHER, source=SOURCE_FALLBACK,
        ).inc()
        return IntentResult(
            intent=INTENT_OTHER, confidence=0.0,
            reason=f"llm exception: {_e}",
            source=SOURCE_FALLBACK, error=str(_e),
            latency_ms=int((time.monotonic() - _t0) * 1000),
        )

    _latency_ms = int((time.monotonic() - _t0) * 1000)

    # `brain.classify` returns the parsed JSON dict directly on success
    # or {} on total failure (after escalation). Treat {} as "fall back".
    if not result:
        intent_classified_total.labels(
            intent=INTENT_OTHER, source=SOURCE_FALLBACK,
        ).inc()
        _log.warning(
            "intent_router.brain_returned_empty",
            phone_suffix=(phone or "")[-6:],
            latency_ms=_latency_ms,
        )
        return IntentResult(
            intent=INTENT_OTHER, confidence=0.0,
            reason="brain.classify returned empty",
            source=SOURCE_FALLBACK,
            latency_ms=_latency_ms,
            error="brain_empty",
        )

    intent = (result.get("intent") or INTENT_OTHER).strip().lower()
    if intent not in ALL_INTENTS:
        # LLM made up a value — coerce to other and fall back.
        _log.warning(
            "intent_router.unknown_intent_value",
            value=intent,
            phone_suffix=(phone or "")[-6:],
        )
        intent = INTENT_OTHER

    try:
        confidence = float(result.get("confidence", 0.0))
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = max(0.0, min(1.0, confidence))

    scope = (result.get("scope") or "").strip()
    points = _parse_scope_to_points(scope, max_point=max(available_points, 99))
    feedback = (result.get("feedback") or "").strip()
    question = (result.get("question") or "").strip()
    reason = (result.get("reason") or "").strip()

    # Defensive: if intent is approve_some but no points parsed, treat
    # as plain approve (LLM said "approve a few" without naming any).
    if intent == INTENT_APPROVE_SOME and not points:
        intent = INTENT_APPROVE

    out = IntentResult(
        intent=intent,
        confidence=confidence,
        scope=scope,
        points=points,
        feedback=feedback,
        question=question,
        reason=reason,
        source=SOURCE_LLM,
        raw=_json.dumps(result)[:1000],
        latency_ms=_latency_ms,
    )

    intent_classified_total.labels(intent=out.intent, source=out.source).inc()
    _log.info(
        "intent_router.classified",
        intent=out.intent,
        confidence=out.confidence,
        scope=out.scope or "",
        latency_ms=out.latency_ms,
        phone_suffix=(phone or "")[-6:],
        state=state,
    )
    return out


# ─────────────────────────────────────────────────────────────────────
# Rule-based fallback adapter
# ─────────────────────────────────────────────────────────────────────


def fallback_via_parse_approval(text: str, total_projects: int) -> IntentResult:
    """Convert the existing parse_approval() output into an IntentResult.

    Used by callers when the LLM classifier returns low confidence or
    fails — the rule parser is the safety net.
    """
    from observability.metrics import intent_classified_total
    from v2.orchestration.spec_approval import parse_approval

    try:
        appr = parse_approval(text or "", total_projects=total_projects)
    except Exception as _e:
        intent_classified_total.labels(
            intent=INTENT_OTHER, source=SOURCE_FALLBACK,
        ).inc()
        return IntentResult(
            intent=INTENT_OTHER, confidence=0.0,
            reason=f"fallback parse_approval crashed: {_e}",
            source=SOURCE_FALLBACK, error=str(_e),
        )

    # Map ApprovalResult.action to our intent vocabulary.
    action = appr.action
    if action == "approve_all":
        intent = INTENT_APPROVE
        scope = "all"
        points: list[int] = list(appr.approved_indices)
    elif action == "approve_some":
        intent = INTENT_APPROVE_SOME
        points = list(appr.approved_indices)
        scope = ",".join(str(p) for p in points)
    elif action == "cancel":
        intent = INTENT_CANCEL
        scope = ""
        points = []
    elif action == "revise":
        intent = INTENT_REVISE
        scope = ""
        points = []
    else:
        intent = INTENT_OTHER
        scope = ""
        points = []

    intent_classified_total.labels(
        intent=intent, source=SOURCE_FALLBACK,
    ).inc()
    return IntentResult(
        intent=intent,
        confidence=0.7 if intent != INTENT_OTHER else 0.0,
        scope=scope,
        points=points,
        feedback=appr.revision_text or "",
        reason="rule_fallback parse_approval",
        source=SOURCE_FALLBACK,
    )


# ─────────────────────────────────────────────────────────────────────
# Phase 1 scope-override fix — deterministic scope contract at intake
# ─────────────────────────────────────────────────────────────────────


def _maybe_resolve_scope_contract(
    *,
    text: str,
    projects: Optional[list[dict]],
    tenant_id: str,
    is_user_reply: bool,
):
    """Resolve a ScopeContract from the message + project catalog, gated by the
    `scope_contract` feature flag. Pure/deterministic — NO extra LLM call. Never
    raises; on any error returns None so intent classification is unaffected.

    `is_user_reply=True` marks the message as a direct reply during an active
    task/gate (e.g. "I only want the endpoints!") → an explicit narrowing is a
    HARD lock that downstream stages may NOT silently override.
    """
    if not projects:
        return None
    try:
        from v2.feature_flags import is_enabled
        if not is_enabled("scope_contract", tenant_id):
            return None
        from v2.scope_contract import resolve_scope_contract
        contract = resolve_scope_contract(
            message=text,
            projects=projects,
            explicit_user_reply=is_user_reply,
        )
        try:
            from observability.metrics import scope_lock_total
            _src = "user_explicit" if is_user_reply else "inferred"
            if contract.is_hard_lock():
                scope_lock_total.labels(event="hard_lock", source=_src).inc()
            elif contract.needs_clarification:
                scope_lock_total.labels(
                    event="needs_clarification", source=_src,
                ).inc()
            elif contract.lock_kind.value != "none":
                scope_lock_total.labels(event="detected", source=_src).inc()
        except Exception:  # noqa: BLE001 — metrics must never break routing
            pass
        return contract
    except Exception as _e:  # noqa: BLE001
        _log.warning(
            "intent_router.scope_contract_failed",
            error=str(_e),
            tenant_suffix=(tenant_id or "")[-6:],
        )
        return None


# ─────────────────────────────────────────────────────────────────────
# Combined entry — LLM first, fallback on low confidence / failure
# ─────────────────────────────────────────────────────────────────────


def classify_with_fallback(
    text: str,
    *,
    state: str = "",
    task_summary: str = "",
    last_messages: Optional[list[dict]] = None,
    lang: str = "",
    available_points: int = 0,
    session_id: str = "",
    phone: str = "",
    tenant_id: str = "",
    projects: Optional[list[dict]] = None,
    is_user_reply: bool = False,
) -> IntentResult:
    """One-stop classifier with built-in fallback.

    Try the LLM. If confidence ≥ threshold AND intent is actionable,
    return it. Otherwise, run parse_approval() as the safety net and
    return that.

    Callers in the orchestrator should always call THIS function, not
    `classify_intent` directly — keeps the fallback discipline in one
    place.

    When the `scope_contract` flag is on and `projects` is supplied, the
    returned IntentResult also carries a deterministic `.scope_contract`
    (the explicit-scope signal) so the orchestrator can ASK instead of
    silently fanning out, and thread the lock into spec generation.
    """
    primary = classify_intent(
        text=text,
        state=state,
        task_summary=task_summary,
        last_messages=last_messages,
        lang=lang,
        available_points=available_points,
        session_id=session_id,
        phone=phone,
        tenant_id=tenant_id,
    )

    # Resolve the scope contract ONCE; attach to whichever result we return.
    _contract = _maybe_resolve_scope_contract(
        text=text, projects=projects, tenant_id=tenant_id,
        is_user_reply=is_user_reply,
    )

    if primary.is_actionable():
        primary.scope_contract = _contract
        return primary

    # LLM was unsure or said "other" — try the rule parser. If it
    # finds a strong intent, use it. Otherwise stick with the LLM's
    # OTHER classification (the orchestrator will surface a prompt).
    fb = fallback_via_parse_approval(text, total_projects=available_points or 1)
    if fb.intent != INTENT_OTHER:
        _log.info(
            "intent_router.fallback_used",
            llm_intent=primary.intent,
            llm_confidence=primary.confidence,
            fallback_intent=fb.intent,
            phone_suffix=(phone or "")[-6:],
        )
        fb.scope_contract = _contract
        return fb

    primary.scope_contract = _contract
    return primary
