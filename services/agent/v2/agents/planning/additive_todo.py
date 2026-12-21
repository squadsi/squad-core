"""v2/agents/planning/additive_todo.py — the "net-new" scaffold path (Slice 1).

2026-10-15. Audit of the last 20 specs (founder): Squad reliably MODIFIES
existing code but thrashes and FAILS on todos that must CREATE something that
does not exist yet — a new endpoint, a new model field (→ migration), a new
page/template. Evidence: the failing todo in spec after spec was the net-new one
(984af46a0 "add field to MAS_DEF_Course" 24 rounds/0 files; e4a920d5 "trainer
model+endpoint" 66-round clarification loop; c2a6d1a7 "create email template" 13
rounds exhausted), while modify-existing siblings completed.

ROOT: the whole pipeline is grounding-first ("find the existing code and edit
it") + a strong duplicate-prevention guardrail ("don't rebuild what exists").
When the thing is genuinely NEW there's no code to anchor on, so the planner
asks "do you want me to add it?" (it was already asked for) or the executor reads
forever and writes nothing. Creation is an orphan.

This module is the FIX's first slice: detect an additive todo and inject a
SCAFFOLD-FROM-SIBLING directive — build the new piece by copying the nearest
analogous EXISTING artifact, migration-aware, and STOP researching once one
example is seen. Pure + advisory (adds guidance, never blocks / removes). Model
forcing (run additive todos on a strong executor model) is a deliberate Slice 2
follow-up, kept out of here.
"""
from __future__ import annotations

import re

# Intent to CREATE something new (English + the Arabic this customer base uses).
# `complete`/`fix`/`update`/`أكمل`/`عدّل`/`أصلح` are deliberately ABSENT — those
# are modify-in-place, the path that already works. fable R1: BARE `new`/`جديد`
# are deliberately ABSENT too — "new" is an adjective ("include the new field",
# "new-line") not a creation verb, and `جديد` substring-matches `تجديد` (renewal)
# / "the new field" in a modify todo. Only explicit creation verbs qualify.
_ADDITIVE_VERB = re.compile(
    r"\b(?:add|adds|adding|create|creates|creating|introduce|introduces|"
    r"scaffold|set\s+up\s+a\s+new|build\s+a\s+new|implement\s+a\s+new)\b"
    r"|إضاف|اضاف|أضف|اضف|إنشاء|انشاء|أنشئ|انشئ|استحداث",
    re.I | re.U,
)

# A concrete code artifact the new thing would be (so "add a note to the docs"
# doesn't trip it). English + Arabic.
_ARTIFACT = re.compile(
    r"\b(?:endpoint|route|api|field|column|property|attribute|model|entity|"
    r"table|migration|schema|page|screen|view|component|dialog|dto|template|"
    r"service|controller|method|handler|form)\b"
    r"|حقل|عمود|خاصيّ?ة|موديل|نموذج|جدول|صفح|قالب|عنصر|خدمة|مدخل",
    re.I | re.U,
)

# A MODIFY-in-place marker: the todo targets code that ALREADY exists, so the
# scaffold-from-NEW directive must not fire (it would re-open the duplicate-
# endpoint regression the reuse_existing guardrail prevents — spec_e7e2c5).
_EXISTING_MARKER = re.compile(
    r"\b(?:existing|already\s+exist|in\s+place)\b|الموجود|الحالي|القائم|بالمكان",
    re.I | re.U,
)


def is_additive_todo(text: str) -> bool:
    """True when the todo CREATES a net-new code artifact (not a modify/fix of
    existing code). Needs an explicit creation verb AND a concrete artifact noun,
    and must NOT name existing code (modify-in-place). Detect on the TODO TITLE /
    original_text ONLY — never the plan/executor_brief, which routinely says "add
    a null check in the method" on a pure modify todo (fable R1). Pure; never
    raises."""
    t = str(text or "")
    if not t.strip():
        return False
    if _EXISTING_MARKER.search(t):
        return False
    return bool(_ADDITIVE_VERB.search(t) and _ARTIFACT.search(t))


# The binding directive. It does NOT fight the duplicate-prevention guardrail
# (still "find a sibling / don't duplicate a real existing one") — it redirects
# that same instinct toward CREATING by analogy instead of looping/asking.
_SCAFFOLD_DIRECTIVE = (
    "## This todo CREATES something NET-NEW — scaffold it, don't hunt for it\n"
    "Part of this work adds a piece that does NOT exist yet (a new endpoint / "
    "model field / table / page / template). Discovery grounds you in EXISTING "
    "code, so when you can't find the new thing that is EXPECTED — the request "
    "already asked you to build it. Do NOT loop re-reading, and do NOT ask the "
    "customer whether to add it. BUILD it:\n"
    "1. Find the NEAREST analogous EXISTING artifact in this repo — a sibling "
    "endpoint / model property / page / template that does the same KIND of "
    "thing. Read ONE such example, not ten.\n"
    "2. CREATE the new piece by copying that sibling's structure, folder, naming "
    "and conventions. Don't invent a shape from scratch; don't duplicate a real "
    "existing one either — mirror the pattern for the NEW name.\n"
    "3. A model / entity / table change REQUIRES a database migration — open the "
    "latest existing migration, copy its convention, and add one for this change.\n"
    "4. Make the edits NOW. Once you've seen ONE working example you have enough "
    "— stop researching and write the files."
)


def scaffold_directive() -> str:
    """The scaffold-from-sibling executor directive. Empty string when the slice
    is killed via additive-scaffold off (env kill-switch, default on)."""
    return _SCAFFOLD_DIRECTIVE


def additive_scaffold_block(text: str) -> list[str]:
    """Executor-prompt lines to inject for an additive todo, else []. The one
    call the pipeline makes — keeps the detector + flag + directive together so
    both executor entry points stay one line each. Pure; never raises."""
    if not is_additive_todo(text):
        return []
    d = scaffold_directive()
    return ["", d, ""] if d else []


__all__ = ["is_additive_todo", "scaffold_directive", "additive_scaffold_block"]
