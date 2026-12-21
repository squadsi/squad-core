"""Safer Discovery dialogue classifier.

Critical change vs the prior version:
    ambiguous != confirm

For code-execution workflows, uncertainty must keep the customer in
dialogue. The classifier now exposes a `safe_to_proceed: bool` that
the orchestrator uses as the actual decision pivot — not the intent
label alone.

New intent: `answer` — when the Discovery report had open questions
and the customer's reply looks like an answer (not a directive),
the orchestrator should treat it as additional context for the
next step, NOT a green light to ship.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Literal, Optional

_log = logging.getLogger("squadcode.dialogue_classifier")

Intent = Literal[
    "confirm", "refine", "redirect", "abort", "question", "answer", "ambiguous",
]


@dataclass(frozen=True, slots=True)
class DialogueDecision:
    intent: Intent
    feedback_text: str = ""
    answers: tuple[str, ...] = ()
    confidence: float = 0.0
    safe_to_proceed: bool = False


# ─────────────────────────────────────────────────────────────────────
# Fast path — regex shortcuts. Only the cleanest signals match here.
# Everything else falls through to the LLM classifier.
# ─────────────────────────────────────────────────────────────────────

_CONFIRM = [
    r"^\s*(?:✅\s*)?(?:go|yes|yep|ok|okay|sure|continue|proceed|do it|start|run it|ship it)\s*[.!؟?]*\s*$",
    r"^\s*(?:✅\s*)?(?:نعم|أجل|اوكي|أوكي|تمام|ابدأ|ابدا|انطلق|فعلا|طيب|حسنا|تفضل|اكمل|كمل)\s*[.!؟?]*\s*$",
    r"^\s*(?:✅\s*)?(?:evet|tamam|olur|devam|başla)\s*[.!؟?]*\s*$",
    r"^\s*(?:✅\s*)?(?:sí|si|claro|adelante|continúa|hazlo)\s*[.!؟?]*\s*$",
]
_ABORT = [
    r"^\s*(?:❌\s*)?/cancel\s*$",
    r"^\s*(?:❌\s*)?(?:cancel|stop|abort|kill|drop|forget it|nevermind|never mind)\s*[.!؟?]*\s*$",
    r"^\s*(?:❌\s*)?(?:لا|الغاء|إلغاء|اوقف|أوقف|توقف|انسى|دعك)\s*[.!؟?]*\s*$",
]

_QUESTION_HINT = re.compile(
    r"\?|؟|why|how|what|ليش|لماذا|كيف|شو|ما ",
    re.IGNORECASE,
)
_REFINE_HINT = re.compile(
    r"\b(skip|except|don't|do not|without|instead|change|add|remove|"
    r"ابدأ من|لا تلمس|بدون|غير|عدّل|شيل|ضيف)\b",
    re.IGNORECASE,
)


def fast_classify(
    text: str, *, pending_questions: bool = False,
) -> Optional[DialogueDecision]:
    s = (text or "").strip()
    if not s:
        return DialogueDecision("ambiguous", confidence=0.0, safe_to_proceed=False)

    # If Discovery asked questions, a bare yes/no is often an
    # ANSWER to one of the questions, not an approval to proceed.
    # The orchestrator should keep the conversation open.
    if pending_questions and s.lower() in {
        "yes", "no", "نعم", "لا", "evet", "hayır",
    }:
        return DialogueDecision(
            "answer", answers=(s,), confidence=0.9, safe_to_proceed=False,
        )

    for pat in _ABORT:
        if re.match(pat, s, flags=re.IGNORECASE):
            return DialogueDecision(
                "abort", confidence=0.99, safe_to_proceed=False,
            )

    for pat in _CONFIRM:
        if re.match(pat, s, flags=re.IGNORECASE):
            return DialogueDecision(
                "confirm", confidence=0.99, safe_to_proceed=True,
            )

    if _QUESTION_HINT.search(s):
        return DialogueDecision(
            "question", feedback_text=s, confidence=0.8, safe_to_proceed=False,
        )

    if _REFINE_HINT.search(s):
        return DialogueDecision(
            "refine", feedback_text=s, confidence=0.75, safe_to_proceed=False,
        )

    return None


# ─────────────────────────────────────────────────────────────────────
# LLM path
# ─────────────────────────────────────────────────────────────────────

_PROMPT = """\
Classify the customer's reply to a Squad Discovery Report.

Return ONE JSON object only:
{
  "intent": "confirm" | "refine" | "redirect" | "abort" | "question" | "answer" | "ambiguous",
  "feedback_text": "verbatim adjustment/question, empty if none",
  "answers": ["verbatim answers to pending questions"],
  "confidence": 0.0,
  "safe_to_proceed": true|false
}

Law:
- ambiguous MUST have safe_to_proceed=false.
- question MUST have safe_to_proceed=false.
- answer MUST have safe_to_proceed=false (an answer feeds context;
  it does NOT ship the plan).
- refine/redirect MUST have safe_to_proceed=false unless the reply
  explicitly says to proceed AFTER the adjustment.
- abort MUST have safe_to_proceed=false.
- confirm MUST have safe_to_proceed=true.
- Preserve customer words. Do not translate, paraphrase, or summarize.

Examples:
- "looks good, go for it" → intent=confirm, safe_to_proceed=true
- "but also add validation on the rate field" → intent=refine, feedback_text="but also add validation on the rate field", safe_to_proceed=false
- "actually do it for the leads page instead" → intent=redirect, feedback_text="actually do it for the leads page instead", safe_to_proceed=false
- "what does the rate field do?" → intent=question, feedback_text="what does the rate field do?", safe_to_proceed=false
- "the rate is 0-100" (in reply to a discovery question about rate range) → intent=answer, answers=["the rate is 0-100"], safe_to_proceed=false
- "cancel" / "❌" / "stop" → intent=abort, safe_to_proceed=false
- "ok" alone with no pending question → intent=ambiguous, safe_to_proceed=false
"""


async def classify_dialogue_reply(
    text: str,
    *,
    language: str = "en",
    discovery_questions: Optional[list[str]] = None,
    discovery_summary: str = "",
    discovery_plan: Optional[list[str]] = None,
    user_name: str = "",
    user_role: str = "",
    tenant_id: str = "",
    workspace_id: str = "",
    timeout_s: float = 10.0,
) -> DialogueDecision:
    """Classify a reply. Tries fast-path regex first; falls back to
    a small LLM call. Never raises — failures degrade to ambiguous
    (safe_to_proceed=False)."""
    pending = bool(discovery_questions)
    fast = fast_classify(text, pending_questions=pending)
    if fast is not None:
        return fast

    try:
        return await asyncio.wait_for(
            _llm_classify(
                text,
                language=language,
                discovery_questions=discovery_questions or [],
                discovery_summary=discovery_summary,
                discovery_plan=discovery_plan or [],
                user_name=user_name,
                user_role=user_role,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
            ),
            timeout=timeout_s,
        )
    except asyncio.TimeoutError:
        _log.warning("dialogue_classifier.timeout text_len=%d", len(text or ""))
        return DialogueDecision("ambiguous", confidence=0.0, safe_to_proceed=False)
    except Exception as exc:  # noqa: BLE001
        _log.warning("dialogue_classifier.failed error=%s", str(exc)[:200])
        return DialogueDecision("ambiguous", confidence=0.0, safe_to_proceed=False)


async def _llm_classify(
    text: str,
    *,
    language: str,
    discovery_questions: list[str],
    discovery_summary: str,
    discovery_plan: list[str],
    user_name: str = "",
    user_role: str = "",
    tenant_id: str = "",
    workspace_id: str = "",
) -> DialogueDecision:
    import litellm

    from claude_runner import _get_litellm_model, _safe_temperature
    from cost import context as _cost_ctx_dc

    model, _provider = _get_litellm_model("classification")
    context = {
        "language": language,
        "summary": (discovery_summary or "")[:1200],
        "questions": discovery_questions[:5],
        "plan": discovery_plan[:10],
        "caller": (
            f"{user_name} ({user_role})"
            if (user_name or user_role) else ""
        ),
        "tenant_id": tenant_id,
        "workspace_id": workspace_id,
        "reply": text,
    }
    # Cost-stage attribution (2026-05-18). Scope merges with parent
    # context (tenant_id from spec_orchestrator stays). Without this,
    # dialogue-classifier LLM calls land in the `unknown` bucket.
    with _cost_ctx_dc.scope(
        stage="dialogue_classification",
        tenant_id=tenant_id or None,
    ):
        # ── 2026-05-25 explicit-charge (Option B) ──
        import time as _t_dc  # noqa: PLC0415

        from claude_runner import _get_litellm_fallback, _glm_kwargs, model_out_limit
        from cost.explicit_charge import (  # noqa: PLC0415
            charge_completion,
            mark_skip_hook_charge,
        )
        _messages = [
            {"role": "system", "content": "Output JSON only."},
            {
                "role": "user",
                "content": _PROMPT + "\n\nContext:\n"
                + json.dumps(context, ensure_ascii=False),
            },
        ]
        # ── harvest W3.1 — walk the classification chain on transient errors.
        # Was a bare acompletion: a 429 on the primary bubbled straight to the
        # ambiguous fallback instead of trying the next model. Same walk pattern
        # as qa/discovery/deep_analysis; permanent errors + exhausted chain
        # re-raise (the caller degrades to ambiguous, as before).
        _retryable = (
            "serviceunavailable", "service unavailable", "503",
            "throttlingexception", "modelerrorexception",
            "internalservererror", "internal server error", "502", "504",
            "gateway timeout", "connection reset", "connection refused",
            "ratelimiterror", "rate limit", "rate_limit", "429",
            "overloaded", "engine_overloaded", "too many requests",
        )
        _attempt_model, _attempt_provider = model, _provider
        resp = None
        for _attempt_idx in range(4):
            try:
                _dc_kwargs = {
                    "model": _attempt_model,
                    "messages": _messages,
                    # Kimi K2 thinking variants 400 on temperature != 1.0;
                    # _safe_temperature pins kimi-k2* to 1.0, others to 0.
                    "temperature": _safe_temperature(_attempt_model, 0.0),
                    "max_tokens": model_out_limit(_attempt_model),
                }
                # Inject api_base/api_key for direct providers when the chain
                # walks to deepseek/moonshot/zhipu (same seam the executor uses).
                _dc_kwargs.update(
                    _glm_kwargs(_attempt_model, _attempt_provider, "classification"))
                mark_skip_hook_charge(_dc_kwargs)
                _t0_dc = _t_dc.perf_counter()
                resp = await litellm.acompletion(**_dc_kwargs)
                charge_completion(
                    kwargs=_dc_kwargs, resp=resp,
                    latency_ms=int((_t_dc.perf_counter() - _t0_dc) * 1000),
                )
                break
            except Exception as _dc_exc:  # noqa: BLE001
                if not any(f in str(_dc_exc).lower() for f in _retryable):
                    raise
                _next_model, _next_provider = _get_litellm_fallback(
                    _attempt_model, "classification")
                if not _next_model:
                    raise
                _log.warning(
                    "dialogue_classifier.fallback %s -> %s: %s",
                    _attempt_model, _next_model, str(_dc_exc)[:160],
                )
                _attempt_model, _attempt_provider = _next_model, _next_provider
    return parse_decision(resp.choices[0].message.content or "")


def parse_decision(raw: str) -> DialogueDecision:
    s = (raw or "").strip()
    if s.startswith("```"):
        lines = s.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        s = "\n".join(lines).strip()

    try:
        data = json.loads(s)
    except Exception:
        return DialogueDecision("ambiguous", confidence=0.0, safe_to_proceed=False)

    intent = str(data.get("intent") or "ambiguous").lower()
    if intent not in {
        "confirm", "refine", "redirect", "abort", "question", "answer", "ambiguous",
    }:
        intent = "ambiguous"

    answers_raw = data.get("answers") or []
    if not isinstance(answers_raw, list):
        answers_raw = []

    safe = bool(data.get("safe_to_proceed"))
    # Enforce the law server-side regardless of model output:
    if intent in {"ambiguous", "question", "answer", "abort"}:
        safe = False
    if intent == "confirm":
        safe = True

    return DialogueDecision(
        intent=intent,  # type: ignore[arg-type]
        feedback_text=str(data.get("feedback_text") or "").strip(),
        answers=tuple(str(x).strip() for x in answers_raw if str(x).strip()),
        confidence=float(data.get("confidence") or 0.0),
        safe_to_proceed=safe,
    )
