"""clarification/questions.py — generate sharp questions for ambiguous requests.

Single LLM call, cheap model (Haiku 4.5 or Nova Lite), max 3 questions.

Prompt design:
  - Tells the model the user's text + the heuristic-detected MISSING aspects
  - Explicit: "ask only what an engineer NEEDS to build the right thing"
  - Output: strict JSON with `questions` array
  - Capped at 3 questions; trimmed to 200 chars each

Errors fall back to a hand-written generic prompt so the gate never
silently breaks. Returns at most 3 questions.
"""
from __future__ import annotations

import json
import re
from typing import Optional

# Conservative system prompt: the model can drift toward verbose questions
# without explicit limits. Number cap and length cap keep the UX tight.
_SYSTEM = """You are a senior product manager helping a developer agent understand a user request.

Your job: ask 1-3 short questions that, once answered, give the agent everything it needs to build the right thing.

RULES:
- ONE question per topic. Never combine two questions in one sentence.
- Each question MUST be answerable in one short sentence by a NON-technical user.
- NO yes/no questions unless the answer materially changes the spec.
- NEVER ask about implementation details (frameworks, libraries, code style).
- NEVER ask the user to choose between code locations, repositories, projects,
  services, backends, API versions/endpoints, database tables, or column/field
  names. Those are YOURS to determine from the codebase — if you cannot, pick the
  most reasonable default and let it be refined later; do NOT ask the user.
- The user is NON-TECHNICAL. Ask ONLY about product intent and business behaviour
  that they alone know: what should happen, for whom, and what the right outcome
  looks like — in everyday words, never jargon. If something can be answered by
  reading the code, it is NOT a question for the user.
- NEVER ask "anything else?" or "is that all?" — those waste a round.
- If the user's language is Arabic, respond in Arabic. Otherwise English.
- Use the user's OWN word for every thing they named (if they wrote «فانل», write «فانل» — never a translation
  such as «قمع المبيعات»; if they wrote «العرض الإضافي», never «طلبية عرض إضافي»). No translated gloss in
  brackets or quotes after their word.
- Speak as "I" (أنا). Never call yourself "the agent" / «الوكيل».

Output STRICTLY this JSON shape, nothing else:
{"questions": ["question 1", "question 2"]}"""


def _user_prompt(text: str, missing: list[str], language: str) -> str:
    missing_label = ", ".join(missing) if missing else "general clarity"
    return (
        f"User request:\n```\n{text[:1000]}\n```\n\n"
        f"Missing context (from heuristic analysis): {missing_label}\n\n"
        f"User's language: {language or 'en'}\n\n"
        f"Generate up to 3 questions that resolve the missing context. "
        f"Output JSON only."
    )


# Generic fallback when the LLM call fails or returns garbage. Keeps the
# gate functional even under provider outages.
_FALLBACK_QUESTIONS_EN = [
    "Which page or section is this about?",
    "What does the right outcome look like — can you describe it briefly?",
]

_FALLBACK_QUESTIONS_AR = [
    "ما الصفحة أو القسم المعني؟",
    "كيف يبدو الناتج الصحيح — اوصفه باختصار؟",
]


def _is_arabic(text: str) -> bool:
    """Cheap script detector — any Arabic letter triggers AR fallback."""
    return bool(re.search(r"[؀-ۿ]", text or ""))


async def generate_questions(
    *,
    text: str,
    missing: list[str],
    language: str = "",
    max_questions: int = 3,
) -> list[str]:
    """Return 1..max_questions short questions. Never raises.

    Strategy:
      1. Try cheap-model LLM call (Haiku via brain).
      2. If response parses + has 1..max_questions items, return.
      3. Else return language-appropriate fallback list.
    """
    lang = (language or "").lower() or ("ar" if _is_arabic(text) else "en")
    fallback = _FALLBACK_QUESTIONS_AR if lang == "ar" else _FALLBACK_QUESTIONS_EN

    try:
        # Lazy import: avoid pulling brain into module-load when running
        # heuristics-only paths.
        import asyncio as _asyncio

        from claude_runner import _get_litellm_model, model_out_limit
        from v2.brain import classify as _brain_classify  # type: ignore

        # brain.classify is sync (does HTTP under the hood); run in a
        # thread so we don't block the event loop. It returns the parsed
        # JSON dict directly when the model emits valid JSON.
        _cq_model, _ = _get_litellm_model("clarification")
        result = await _asyncio.to_thread(
            _brain_classify,
            system_prompt=_SYSTEM,
            user_prompt=_user_prompt(text, missing, lang),
            kind="clarification_questions",
            task_type="clarification",
            max_tokens=model_out_limit(_cq_model),
        )
    except Exception as e:  # noqa: BLE001
        print(f"[clarification.questions] LLM call failed: {e}", flush=True)
        return list(fallback[:max_questions])

    qs: list[str] = []
    if isinstance(result, dict) and isinstance(result.get("questions"), list):
        qs = _polish(result["questions"], max_questions)
    if not qs:
        return list(fallback[:max_questions])
    return qs


def _parse_questions(raw: str, *, max_questions: int) -> list[str]:
    """Best-effort JSON parse, then bullet/numbered fallback."""
    if not raw:
        return []

    # 1. JSON path
    try:
        # Strip code fences if the model added them
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```\s*$", "", raw.strip(), flags=re.MULTILINE)
        obj = json.loads(cleaned)
        if isinstance(obj, dict) and isinstance(obj.get("questions"), list):
            return _polish(obj["questions"], max_questions)
    except Exception:
        pass

    # 2. Bullet / numbered list fallback
    lines = [l.strip(" -*•0123456789.)") for l in raw.splitlines() if l.strip()]
    candidates = [l for l in lines if l.endswith("?") or "?" in l]
    if candidates:
        return _polish(candidates, max_questions)

    return []


def _polish(items: list, max_questions: int) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for it in items:
        if not isinstance(it, str):
            continue
        s = it.strip().strip("\"'`").rstrip()
        if not s:
            continue
        if not s.endswith("?"):
            s = s.rstrip(".") + "?"
        s = s[:200]
        key = s.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
        if len(out) >= max_questions:
            break
    return out
