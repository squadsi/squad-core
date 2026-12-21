"""P2: structured, cumulative design state for the /feature loop.

Today a refine reply is appended to a flat `feature_history: list[str]` and
acked with a static "Noted". That is neither interactive nor cumulative — the
user never sees the design converge.

This module replaces that with a single structured, versioned design object
that every reply MUTATES, plus a re-render so the user watches "decided vs
open" firm up turn by turn. Pure + deterministic + unit-testable; the
orchestration glue lives in feature_design.py.

Stored on session.data as a JSON STRING (key `feature_design_state_json`) so
the db deep-merge (db Bug #10) can't half-merge a shrinking list — a scalar is
replaced wholesale.

Delta re-grounding (re-querying atlas when the user corrects a fact / adds new
scope) is the remaining P2 piece and is intentionally NOT here yet: it needs
atlas wiring + latency handling in the refine path. `classify_reply` already
tags `correct`/`add` so that hook has a clean place to land.
"""
from __future__ import annotations

import json
import re

STATE_KEY = "feature_design_state_json"

# Heuristic reply classification. build/cancel are handled by the caller's
# fast-path triggers; here we only split the *refinement* turns so each one
# mutates the structured design meaningfully.
_CORRECT_RE = re.compile(
    r"^(no|nope|actually|wrong|not\b)|(\bnot\b)|"
    r"(لا|لأ|مش|غلط|بالعكس|مو هيك|ليس)",
    re.IGNORECASE,
)
_ADD_RE = re.compile(
    r"\b(also|add|additionally|plus|and also)\b|"
    r"(كمان|أضف|اضف|زيد|وكمان|بالإضافة)",
    re.IGNORECASE,
)
# The user is confused by a question and wants it explained — NOT a refinement.
_CLARIFY_RE = re.compile(
    r"\b(i (don'?t|do not) understand|don'?t get (it|this)|didn'?t understand|"
    r"what do you mean|what does (this|that) mean|not sure what (you|this)|"
    r"can you (explain|clarify)|please (explain|clarify)|unclear|confused)\b|"
    r"(مش فاهم|مو فاهم|ما فهمت|شو يعني|شو القصد|شو المقصود|وضّحلي|وضّح|اشرحلي|"
    r"اشرح|مش واضح|ما عرفت شو)",
    re.IGNORECASE,
)
# An "add" that reads like a measurable rule → also an acceptance criterion.
_CRITERION_RE = re.compile(
    r"\b(should|must|shall|needs to|has to)\b|(يجب|لازم|بدها|ينبغي)",
    re.IGNORECASE,
)

# Tokens worth querying the atlas with (identifier-ish). Stopwords keep us from
# searching the atlas for "should"/"also".
_TERM_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,}")
_STOP = {
    "the", "and", "also", "add", "should", "must", "shall", "need", "needs",
    "has", "have", "use", "uses", "using", "with", "for", "this", "that",
    "make", "please", "already", "actually", "instead", "want", "would",
    "make", "change", "update", "feature", "design",
}


def extract_terms(text: str, limit: int = 2) -> list[str]:
    """Pure: pull the most identifier-like terms from a delta reply, to query
    the atlas with. Prefers Capitalized/CamelCase tokens, then longer ones."""
    toks = _TERM_RE.findall(text or "")
    cand = [t for t in toks if t.lower() not in _STOP]

    def _rank(t: str):
        cap = t[0].isupper() or any(c.isupper() for c in t[1:])
        return (cap, len(t))

    out: list[str] = []
    seen: set[str] = set()
    for t in sorted(cand, key=_rank, reverse=True):
        k = t.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(t)
        if len(out) >= limit:
            break
    return out


def classify_reply(text: str) -> str:
    """Tag a refine turn: 'clarify' | 'correct' | 'add' | 'refine'.

    (build/cancel are detected by the caller before this is ever reached.)
    'clarify' (user confused by a question) is checked FIRST so "I don't
    understand this question" gets explained, not recorded as a refinement.
    """
    t = (text or "").strip()
    if not t:
        return "refine"
    if _CLARIFY_RE.search(t):
        return "clarify"
    if _CORRECT_RE.search(t):
        return "correct"
    if _ADD_RE.search(t):
        return "add"
    return "refine"


def clarify_fallback(open_questions, lang: str) -> str:
    """Pure: deterministic clarify reply used when the LLM explanation is
    unavailable — re-list the open questions and ask which is unclear."""
    qs = "\n".join(f"• {q}" for q in (open_questions or []) if q) or "—"
    if (lang or "").startswith("ar"):
        return "هي الأسئلة المفتوحة — قللي أي وحدة مش واضحة وبشرحلك أكتر:\n" + qs
    return ("Here are the open questions — tell me which one is unclear and "
            "I'll explain it:\n" + qs)


def t(en: str, ar: str, lang: str) -> str:
    """Pick the localized string. Arabic when lang starts 'ar', else English.
    Single source for the /feature flow's bilingual messages."""
    return ar if (lang or "").startswith("ar") else en


def reply_language(text: str, threshold: float = 0.8) -> str:
    """Pure: decide the reply language from the message's script composition.

    Rule (per product spec): if >= `threshold` (default 80%) of the
    letters are Arabic → "ar"; if >= threshold are Latin → "en"; otherwise
    fall back to the dominant script. Counts letters only — digits,
    punctuation, emoji, and whitespace are ignored so an English sentence with
    a "100%" or an emoji still reads as English."""
    s = text or ""
    ar = sum(1 for c in s
             if 0x0600 <= ord(c) <= 0x06FF or 0x0750 <= ord(c) <= 0x077F)
    la = sum(1 for c in s if c.isascii() and c.isalpha())
    total = ar + la
    if total == 0:
        return "en"
    if ar / total >= threshold:
        return "ar"
    if la / total >= threshold:
        return "en"
    return "ar" if ar >= la else "en"


def seed_state(report, idea: str) -> dict:
    """Build the initial structured design from the kickoff DiscoveryReport."""
    plan = list(getattr(report, "plan", None) or [])
    flows = [(getattr(s, "title", "") or "").strip() for s in plan]
    criteria = [
        (getattr(s, "acceptance_check", "") or "").strip()
        for s in plan
        if (getattr(s, "acceptance_check", "") or "").strip()
    ]
    questions = [
        (getattr(q, "text", "") or "").strip()
        for q in (getattr(report, "questions", None) or [])
        if (getattr(q, "text", "") or "").strip()
    ]
    return {
        "version": 1,
        "idea": idea,
        "goal": (getattr(report, "summary", "") or "").strip(),
        "flows": [f for f in flows if f],
        "acceptance_criteria": criteria,
        "decisions": [],          # accumulated, classified refine turns
        "open_questions": questions,
        "round": 0,
    }


_BULLET_RE = re.compile(r"^\s*(?:[-*•·–—]|\d+[.)]|[٠-٩]+[.)])\s+")


def answer_segments(text: str) -> list[str]:
    """Split a reply into distinct answer segments when the user ENUMERATED
    several answers in one message (bullets / numbers / one per line).

    2026-06-21: the user answered all open questions in a single bulleted
    message, but apply_reply consumed only the FIRST open question — forcing him
    to send one message per question. When a reply carries >=2 non-empty lines,
    treat each as a separate answer so several open questions resolve at once.
    A single-line reply stays one answer (unchanged behaviour)."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if len(lines) >= 2:
        return [(_BULLET_RE.sub("", ln).strip() or ln) for ln in lines]
    t = (text or "").strip()
    return [t] if t else []


def apply_reply(state: dict, text: str, intent: str, *,
                evidence=None, grounded=None) -> dict:
    """Return a NEW state with one refine turn folded in. Pure.

    `evidence`/`grounded` carry the result of P2b delta re-grounding (the
    atlas lookup happens in the impure caller and is passed in here)."""
    s = json.loads(json.dumps(state))  # deep copy — never mutate the input
    txt = (text or "").strip()[:500]
    s["round"] = int(s.get("round", 0)) + 1
    s["version"] = int(s.get("version", 1)) + 1
    dec = {"round": s["round"], "kind": intent, "text": txt}
    if evidence is not None:
        dec["evidence"] = list(evidence)[:5]
    if grounded is not None:
        dec["grounded"] = bool(grounded)
    s.setdefault("decisions", []).append(dec)
    if intent == "add":
        # New scope becomes a flow; if it reads like a rule, also a criterion.
        s.setdefault("flows", []).append(txt)
        if _CRITERION_RE.search(txt):
            s.setdefault("acceptance_criteria", []).append(txt)
    # A direct answer resolves open question(s). One reply can answer SEVERAL
    # (the user enumerated them) — consume one question per answer-segment so
    # they aren't forced to send one message per question. 2026-06-21.
    if intent in ("refine", "correct") and s.get("open_questions"):
        _k = min(max(1, len(answer_segments(txt))), len(s["open_questions"]))
        s["open_questions"] = s["open_questions"][_k:]
    return s


def is_converged(state: dict) -> bool:
    """Design is build-ready-ish: no open questions left, and it has at least
    one flow or acceptance criterion to build against."""
    if state.get("open_questions"):
        return False
    return bool(state.get("flows") or state.get("acceptance_criteria"))


def render_state(state: dict, *, max_rounds: int, lang: str = "en") -> str:
    """Re-render the cumulative design (decided vs open) after a refine turn,
    localized to `lang` (en/ar) per the reply-language rule."""
    L = [t("💡 Updated design", "💡 التصميم المحدّث", lang)]
    goal = (state.get("goal") or "").strip()
    if goal:
        L += ["", goal]
    flows = state.get("flows") or []
    if flows:
        L += ["", t("✅ Flows:", "✅ الخطوات:", lang)] + \
            [f"  {i}. {f}" for i, f in enumerate(flows, 1)]
    crit = state.get("acceptance_criteria") or []
    if crit:
        L += ["", t("🎯 Acceptance:", "🎯 معايير القبول:", lang)] + \
            [f"  • {c}" for c in crit]
    decisions = state.get("decisions") or []
    if decisions:
        L += ["", t("📝 Refinements:", "📝 قرارات التنقيح:", lang)]
        # Customer line = the recorded decision only. The grounded/unverified
        # state is pipeline-internal (delta re-grounding) and is kept on `d` for
        # the build gate — but it MUST NOT surface to the customer. 2026-06-21:
        # the user answered the open questions and saw "⚠ غير مؤكَّد" on each,
        # reading it as "my answer didn't take". His answers were product/policy
        # decisions (not code-existence claims), so grounding can't confirm them
        # and the marker was both confusing and category-wrong.
        for d in decisions[-8:]:
            L.append(f"  • [{d.get('kind', '?')}] {d.get('text', '')}")
    openq = state.get("open_questions") or []
    if openq:
        L += ["", t("❓ Open:", "❓ مفتوح:", lang)] + [f"  • {q}" for q in openq]
    rnd = int(state.get("round", 0))
    if is_converged(state):
        L += ["", t(f"(round {rnd}/{max_rounds}) ✅ Looks complete — send \"build\".",
                    f"(جولة {rnd}/{max_rounds}) ✅ التصميم متكامل — اكتب «ابنيه».",
                    lang)]
    else:
        L += ["", t(f"(round {rnd}/{max_rounds}) Keep refining, or \"build\" / \"cancel\".",
                    f"(جولة {rnd}/{max_rounds}) كمّل التنقيح، أو «ابنيه»، أو «إلغاء».",
                    lang)]
    return "\n".join(L)


def load_state(data: dict) -> dict | None:
    raw = (data or {}).get(STATE_KEY)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def dump_state(state: dict) -> str:
    return json.dumps(state, ensure_ascii=False)
