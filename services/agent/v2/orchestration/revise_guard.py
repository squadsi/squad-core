"""v2/orchestration/revise_guard.py — a revise must never destroy the spec
(2026-07-22 incident).

A customer revise ("exclude Admin Panel! it should be Student portal b2b
dashboard supervision") regenerated an 8-todo cross-project spec into ONE
literal "Placeholder — awaiting clarification" todo — and it sailed to the
approval card, because the revise path (a) never shows the generator the
draft it is revising, and (b) checks only `result.ok`, never the QUALITY of
what came back. This module fixes both, deterministically:

- `build_draft_context` — the current draft (todo titles, projects,
  done_whens) injected into the revise prompt, so revising is a DELTA over
  the draft, not amnesiac regeneration from the original message.
- `evaluate` — post-regen guard: reject placeholder-shaped todos always;
  reject silent hollowing (todo count collapses without reduction intent in
  the feedback). Rejection happens BEFORE the old spec is superseded, so the
  customer keeps the good plan and gets an honest message instead of a stub.

Pure functions, no I/O, never raises (callers wrap anyway). A++ 3.1 rail 4
("customer revise must stick"), delivered at the seam it broke on.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from v2.orchestration.premise_guard import DRAFT_NEVER_BUILT_RULE

# A todo that is an admission, not a work item. Matched on title+description,
# case-insensitive. Arabic tokens cover the fleet's dominant customer language.
_PLACEHOLDER_RE = re.compile(
    r"placeholder|awaiting clarif|pending clarif|to be determined|\btbd\b"
    r"|needs? clarification|قيد التوضيح|بانتظار التوضيح",
    re.IGNORECASE,
)

# Feedback tokens that legitimately shrink a spec ("exclude X", "only the
# API", "just do 1"). English + Arabic.
_REDUCTION_RE = re.compile(
    r"\bonly\b|\bjust\b|exclude|remove|drop|cancel|without|\bskip\b"
    r"|فقط|بس|بدون|احذف|شيل|الغ",
    re.IGNORECASE,
)

_MIN_REAL_DESCRIPTION_CHARS = 25
_SHRINK_PRIOR_MIN = 4          # guard only kicks in for real multi-todo specs
_SHRINK_KEEP_FRACTION = 0.25   # keeping ≤25% of todos = hollowed


def _todo_text(todo: dict) -> str:
    return f"{todo.get('title') or ''} {todo.get('description') or ''}".strip()


def placeholder_todo_indexes(todos: list[dict]) -> list[int]:
    """Indexes of todos that are placeholders: matching the admission
    patterns, or too short to be a real work item."""
    out = []
    for i, t in enumerate(todos or []):
        if not isinstance(t, dict):
            out.append(i)
            continue
        text = _todo_text(t)
        if _PLACEHOLDER_RE.search(text) or len(text) < _MIN_REAL_DESCRIPTION_CHARS:
            out.append(i)
    return out


def evaluate(
    prior_todos: list[dict], new_todos: list[dict], feedback: str
) -> Optional[str]:
    """None = the revised spec may replace the draft. Otherwise a reason code:

    - "placeholder_todos": the regen emitted admission-stubs — ALWAYS reject;
      a placeholder must never reach an approval card.
    - "empty": regen produced no todos at all.
    - "hollowed": todo count collapsed (≥4 → ≤25%) with no reduction intent
      in the feedback — the model lost the plot, not the user narrowing.
    """
    live_prior = [
        t for t in (prior_todos or [])
        if isinstance(t, dict) and (t.get("state") or "") != "cancelled"
    ]
    new_todos = new_todos or []
    if not new_todos:
        return "empty"
    if placeholder_todo_indexes(new_todos):
        return "placeholder_todos"
    if (
        len(live_prior) >= _SHRINK_PRIOR_MIN
        and len(new_todos) <= max(1, int(len(live_prior) * _SHRINK_KEEP_FRACTION))
        and not _REDUCTION_RE.search(feedback or "")
    ):
        return "hollowed"
    return None


def build_draft_context(
    todos: list[dict], project_names_by_id: dict[str, str],
    max_todos: int = 20, max_chars_each: int = 220,
) -> str:
    """The CURRENT DRAFT block for the revise prompt. Bounded so a giant spec
    cannot blow the prompt: 20 todos × 220 chars."""
    lines = [
        "CURRENT DRAFT SPEC — you are REVISING this plan. Apply the user's "
        "feedback as a DELTA: keep every todo the feedback does not mention, "
        "modify or remove only what it names. Do NOT start from scratch.",
        # 2026-10-29 spec_982def7f: the delta framing leaked into the briefs
        # ("modify the proposed report", "move the table") — the draft was
        # never built, so those artefacts exist nowhere (premise_guard).
        DRAFT_NEVER_BUILT_RULE,
    ]
    for i, t in enumerate((todos or [])[:max_todos], 1):
        if not isinstance(t, dict):
            continue
        pids = t.get("edit_project_ids") or t.get("project_ids") or []
        pnames = ", ".join(project_names_by_id.get(str(p), str(p)) for p in pids)
        desc = _todo_text(t)[:max_chars_each]
        lines.append(f"{i}. [{pnames or 'unrouted'}] {desc}")
    if len(todos or []) > max_todos:
        lines.append(f"(+{len(todos) - max_todos} more todos — keep them too)")
    return "\n".join(lines) + "\n"


def rejection_message(
    reason: str, prior_count: int, new_count: int, project_names: list[str],
) -> str:
    """Honest customer-facing text on guard rejection. The old plan is KEPT;
    the user is told why and how to phrase a revise that will land — including
    the exact project names, because unresolvable names ('b2b dashboard') are
    how revises go to nothing."""
    what = {
        "placeholder_todos": (
            "the revised plan came back with placeholder items instead of "
            "real work"
        ),
        "empty": "the revised plan came back empty",
        "hollowed": (
            f"the revised plan collapsed from {prior_count} steps to "
            f"{new_count} without you asking to remove that much"
        ),
    }.get(reason, "the revised plan failed a safety check")
    plist = " · ".join(sorted(project_names)) if project_names else "—"
    return (
        f"⚠️ I kept your previous plan — {what}, so I didn't apply it.\n\n"
        f"Try the revise again in one message, naming exactly what changes. "
        f"Projects I can route work to: {plist}.\n"
        f"Reply 📝 with the new wording, ✅ to approve the previous plan "
        f"as-is, or ❌ to cancel."
    )


__all__ = [
    "evaluate",
    "placeholder_todo_indexes",
    "build_draft_context",
    "rejection_message",
]
