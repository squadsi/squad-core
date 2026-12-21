"""Merge analysis + planning into ONE agentic loop — the biggest cost lever
(2026-07-16). Analysis and planning are both READ-ONLY reasoning over the SAME
~27K context (vibe files + atlas grounding + design tokens + stack hints + URL
tracing). Today they run as TWO separate `run_unified_analysis` calls, so that
27K prefix is paid TWICE plus a DB round-trip (analysis text → todos.data →
re-read by the planner). The leaked lean agents (Cursor/Codex/Devin) run ONE
conversation — read, reason, plan in the same context.

When merged, the SEPARATE analysis call is skipped and the planner does the
analysis reasoning IN ITS OWN LOOP (combined prompt), then emits the plan. This
kills the duplicate context + the DB round-trip WITHOUT touching the
plan→execute boundary — the customer-approval checkpoint, the contract engine,
and the red→green oracle all still sit between the (now-fused) reading stages
and execution. Only the two READ-ONLY reasoning stages fuse.

Flag-gated (`merge_analysis_planning`, default ON since the 2026-07-18 lock-in; the flag is the kill switch).
Graduated scope: single-project todos merge on that flag alone; multi-project
todos merge only when `merge_analysis_planning_multiproject` is ALSO on (each
project then does its own analysis in-loop — still a cost win, N vs N+1 context
loads, at the cost of the shared cross-project analysis view). Prove
single-project first, then opt into multi-project. Never raises.
"""
from __future__ import annotations


def is_enabled(tenant_id: str = "") -> bool:
    """Live flag; default ON (locked in 2026-07-18 — prod ran it globally on
    a DB row since 07-17; this pins the live truth in code). The flag remains
    the kill switch; a flag-store hiccup falls back to the locked-in default.
    Never raises."""
    try:
        from flags import is_on
        return is_on("merge_analysis_planning", tenant_id=tenant_id or None, default=True)
    except Exception:
        return True


def _multiproject_enabled(tenant_id: str = "") -> bool:
    """Extend the merge to MULTI-project todos. On a multi-project todo the merge
    means each project's planner does its OWN analysis in-loop instead of the one
    shared per-todo analysis. Cost-wise that is still a WIN — N combined context
    loads vs (N+1) legacy (1 shared analysis + N plannings). The trade is that
    each project loses the shared CROSS-project analysis view (the contract
    engine still grounds cross-spec endpoints). Default OFF so multi-project is
    opt-in AFTER single-project is canary-proven. Never raises."""
    try:
        from flags import is_on
        return is_on("merge_analysis_planning_multiproject",
                     tenant_id=tenant_id or None, default=False)
    except Exception:
        return False


def should_merge(projects: list | None, tenant_id: str = "") -> bool:
    """Merge when the flag is on. Single-project todos always qualify. A
    multi-project todo qualifies only when the multiproject scope flag is ALSO on
    (each project then does its own analysis in-loop). Graduated: prove
    single-project first, then opt into multi-project. Never raises."""
    try:
        if not is_enabled(tenant_id):
            return False
        n = len(projects or [])
        if n <= 1:
            return True
        return _multiproject_enabled(tenant_id)
    except Exception:
        return False


# Appended to the PLANNER context when analysis+planning are fused, so the
# planner does the grounding the separate analysis stage used to do.
#
# Discipline modeled on Devin's planning mode (CL4R1T4S, Devin lines 55/57/77):
# *gather ALL context; call suggest_plan only when "you should know all the
# locations you will have to edit — don't forget any references"; before
# emitting, ask whether you've gathered all necessary context for a complete
# understanding.* The FIRST version of this prompt did the OPPOSITE ("the moment
# you can name the file(s), stop investigating") — which made the merged planner
# emit a vague/empty plan on hard todos (payment-success 2026-07-17 →
# PLAN_PARSE_FAILED). The cost win comes from ONE loop (no duplicate ~27K
# context), NOT from under-investigating — so ground fully, like Devin.
_MERGED_INSTRUCTIONS = (
    "\n\n## One pass: analyze, then plan — same conversation (ground EVERY file)\n"
    "No separate analysis step runs before you, so YOU must do the grounding. "
    "Read and search the code until you KNOW every concrete repo-relative file "
    "that must change AND every reference/caller your change affects — do not "
    "assume, verify by reading. Trace the callers of any symbol you modify so no "
    "dependent file is missed.\n"
    "Do NOT emit a plan until you can list every file to change by its exact "
    "repo-relative path. If you cannot name them all yet, keep reading and "
    "searching — more investigation beats an incomplete plan.\n"
    "Emit the plan ONLY as a structured `submit_plan` call whose "
    "`machine_plan.files_to_modify` / `files_to_create` / `files_to_delete` items "
    "each carry a REAL repo-relative `path`. A prose 'Changes:' block with no "
    "concrete file paths is INVALID and will be rejected — never emit one. If a "
    "required change genuinely cannot be expressed as a concrete diff, say so "
    "explicitly, or use the NO_CHANGES_NEEDED / ASK_USER / BLOCKED marker — never "
    "a vague plan."
)


def merged_planner_extra() -> str:
    """Instructions to append to the planner's context when the analysis stage
    is fused into it. Byte-stable so the cached prefix is unaffected."""
    return _MERGED_INSTRUCTIONS


def synthetic_skipped_analysis() -> dict:
    """The result the analysis seam returns when analysis is fused into planning
    (so downstream code that expects an analysis result sees a benign, ok shape
    and the planner is what actually reasons). Mirrors the ok=True analysis
    shape without any LLM call."""
    return {
        "ok": True,
        "analysis": "",
        "has_changes": True,
        "error": "",
        "rounds": 0,
        "tool_calls": 0,
        "model": "",
        "merged_into_planning": True,
    }
