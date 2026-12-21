"""initiatives/charter.py — the Project Charter (R3.2). Pure; unit-tested.

A charter has 5 sections — goal, scope in, scope out, initial decisions,
explicit assumptions (each with an impact) — plus the risks the kickoff
flagged. Every section is non-empty or an explicit "none" (NONE). Versions
are integers; each proposed version is ALSO a decision_log row
(decision_type charter_approval), so history is immutable there (R8.7).
"""
from __future__ import annotations

import re
from typing import Any

NONE = "none"
SECTIONS = ("goal", "scope_in", "scope_out", "decisions", "assumptions")
IMPACTS = ("high", "medium", "low")

_SPLIT = re.compile(r"\s*(?:\n|;|،|؛|\u2022|,)\s*")
_NONE_WORDS = {"none", "nothing", "no", "n/a", "na", "-", "لا", "لا شي", "لاشي", "ولا شي",
               "لا شيء", "ما في", "مافي", "لا يوجد"}


def is_none_answer(text: str) -> bool:
    t = (text or "").strip().lower().strip(".!؟?")
    return t in _NONE_WORDS


def split_items(text: Any, limit: int = 20) -> list[str]:
    """Free text (or a list) → clean list items. Bullets, new lines, ';',
    commas and the Arabic comma separate items."""
    if isinstance(text, (list, tuple)):
        raw = [str(x) for x in text]
    else:
        raw = _SPLIT.split(str(text or ""))
    out: list[str] = []
    for item in raw:
        s = re.sub(r"^\s*(?:[-*\u2022]|\d+[.)])\s*", "", item or "").strip()
        if s and not is_none_answer(s) and s not in out:
            out.append(s[:300])
        if len(out) >= limit:
            break
    return out


def _norm_assumptions(items: Any) -> list[dict]:
    out: list[dict] = []
    for a in items or []:
        if isinstance(a, dict):
            text = str(a.get("text") or "").strip()
            impact = str(a.get("impact") or "medium").strip().lower()
        else:
            text, impact = str(a or "").strip(), "medium"
        if not text or is_none_answer(text):
            continue
        out.append({"text": text[:300], "impact": impact if impact in IMPACTS else "medium",
                    "assumption": True})
    return out[:20]


def build(*, goal: str, scope_in: Any, scope_out: Any, decisions: Any = (),
          assumptions: Any = (), risks: Any = (), version: int = 1,
          kind: str = "continuation", repos: Any = (), summary: str = "",
          open_questions: Any = (), context_repos: Any = (), constraints: Any = ()) -> dict:
    """Assemble a normalised charter dict. Empty sections become [NONE].
    summary ("What I understood"), open_questions, context_repos (read-only)
    and constraints are optional extras (kickoff quality fix 2026-10-26)."""
    def _sec(v):
        items = split_items(v)
        return items or [NONE]
    assm = _norm_assumptions(assumptions)
    extra: dict = {}
    if (summary or "").strip():
        extra["summary"] = summary.strip()[:1200]
    oq = _list_items(open_questions)
    if oq:
        extra["open_questions"] = oq
    cons = _list_items(constraints)
    if cons:
        extra["constraints"] = cons
    ctx = [str(r) for r in (context_repos or []) if str(r or "").strip()][:20]
    if ctx:
        extra["context_repos"] = ctx
    return {
        "version": int(version),
        "kind": kind,
        "goal": (goal or "").strip()[:1000],
        "scope_in": _sec(scope_in),
        "scope_out": _sec(scope_out),
        "decisions": _sec(decisions),
        "assumptions": assm or [{"text": NONE, "impact": "low", "assumption": True}],
        "risks": split_items(risks) or [NONE],
        "repos": [str(r) for r in (repos or [])][:30],
        **extra,
    }


def _list_items(v: Any, limit: int = 12) -> list[str]:
    """Like split_items but a list keeps its items whole (commas inside a
    sentence never split a synthesised item)."""
    if isinstance(v, (list, tuple)):
        out = []
        for x in v:
            s = str(x or "").strip()
            if s and not is_none_answer(s) and s not in out:
                out.append(s[:400])
        return out[:limit]
    return split_items(v, limit)


def validate(charter: dict) -> list[str]:
    """Problems that block proposing the charter ([] = valid)."""
    problems: list[str] = []
    if not isinstance(charter, dict):
        return ["charter missing"]
    if not (charter.get("goal") or "").strip():
        problems.append("goal is empty")
    for sec in ("scope_in", "scope_out", "decisions"):
        v = charter.get(sec)
        if not isinstance(v, list) or not v:
            problems.append(f"{sec} is empty (write '{NONE}' explicitly)")
    if charter.get("scope_in") == [NONE]:
        problems.append("scope_in cannot be none")
    assm = charter.get("assumptions")
    if not isinstance(assm, list) or not assm:
        problems.append("assumptions is empty (write 'none' explicitly)")
    else:
        for a in assm:
            if not isinstance(a, dict) or not a.get("assumption") or a.get("impact") not in IMPACTS:
                problems.append("every assumption needs assumption=true and an impact")
                break
    if not isinstance(charter.get("version"), int) or charter["version"] < 1:
        problems.append("version must be >= 1")
    return problems


def _items(lines: list, values: list, bullet: str = "•") -> None:
    for v in values:
        lines.append(f"{bullet} {v}")


def render(charter: dict, lang: str = "en", *, technical: bool = True) -> str:
    """Customer-facing text. Plain words for everyone; technical roles also
    see the repo names."""
    ar = (lang or "").startswith("ar")

    def t(en: str, a: str) -> str:
        return a if ar else en

    none_word = t("none", "لا شي")

    def vals(sec):
        return [none_word if v == NONE else v for v in (charter.get(sec) or [])]

    lines = [t(f"📄 Project sheet — version {charter.get('version')}",
               f"📄 ورقة المشروع — النسخة {charter.get('version')}"), ""]
    if charter.get("summary"):
        lines.append(t("🧠 What I understood (please confirm):", "🧠 شو فهمت (أكّدلي):"))
        lines.append(charter["summary"])
        lines.append("")
    lines.append(t("🎯 Goal:", "🎯 الهدف:"))
    lines.append(charter.get("goal") or none_word)
    lines.append("")
    lines.append(t("✅ Included:", "✅ داخل المشروع:"))
    _items(lines, vals("scope_in"))
    lines.append(t("🚫 Not included (for now):", "🚫 مش داخل المشروع (حالياً):"))
    _items(lines, vals("scope_out"))
    lines.append(t("📌 Decisions so far:", "📌 قرارات لحد هلأ:"))
    _items(lines, vals("decisions"))
    if charter.get("constraints"):
        lines.append(t("📏 Constraints:", "📏 قيود:"))
        _items(lines, charter["constraints"])
    if charter.get("open_questions"):
        lines.append(t("❓ Open questions:", "❓ أسئلة مفتوحة:"))
        _items(lines, charter["open_questions"])
    lines.append(t("🤔 Assumptions (please check):", "🤔 افتراضات (تأكد منها):"))
    imp = {"high": t("high impact", "تأثير عالي"), "medium": t("medium impact", "تأثير متوسط"),
           "low": t("low impact", "تأثير قليل")}
    for a in charter.get("assumptions") or []:
        txt = none_word if a.get("text") == NONE else a.get("text")
        lines.append(f"• {txt}" + ("" if a.get("text") == NONE
                                   else f" ({imp.get(a.get('impact'), a.get('impact'))})"))
    lines.append(t("⚠️ Risks:", "⚠️ مخاطر:"))
    _items(lines, vals("risks"))
    if technical and charter.get("repos"):
        lines.append(t("📦 Repos: ", "📦 الريبوهات: ") + ", ".join(charter["repos"]))
    if charter.get("context_repos"):
        lines.append(t("🔎 Context (read-only, not changed): ", "🔎 سياق (قراءة فقط، ما رح يتغيّر): ")
                     + ", ".join(charter["context_repos"]))
    return "\n".join(lines)


def decision_items(charter: dict) -> list[str]:
    """The initial decisions that become decision_log rows on approval."""
    return [d for d in (charter.get("decisions") or []) if d and d != NONE]
